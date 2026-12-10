"""single.py — 단일 레그(방향성) 주문의 단일 진입점.

페어가 아닌 방향성 전략(proper_barrier 등)도 PairExecutor 와 같은 게이트를 거쳐야
한다. 이전에는 실매매 러너가 adapter.submit 을 직접 불러 HALT 파일 확인 외의
안전장치(브레이커 동결·만료·리스크·필터·영속 멱등)를 모두 건너뛰었다.

게이트 순서(코드가 강제, 건너뛸 수 없음):
    HALT.lock → breaker.check_entry(단계 동결) → 만료 → risk → filters
    → SubmissionGate 영속 예약(신규만 송신) → 어댑터 송신 → 상태 확정

닫힘 실패 규칙
- 같은 idempotency_key 재제출: 재송신 없이 거래소 상태 조회(reconcile)만 한다.
- 송신 후 주문 상태를 확인할 수 없으면(조회 결과 없음·재시도형 오류 뒤 조회 없음)
  '체결 0'으로 단정하지 않는다 — HALT.lock 을 걸고 OrderStateUnknownError 를 올린다.
  실제로 체결된 포지션을 하네스가 모르는 채 다음 진입을 하는 일을 막는다.
- 재시도 불가 오류(잔고 부족·규제 등)로 거래소가 주문을 모르면 노출이 없으므로
  rejected 로 돌려준다(HALT 없음).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from harness.breaker import CircuitBreaker, HaltLock, HaltLockError
from harness.engine import (
    AccountState,
    DuplicateIntentError,
    EngineResult,
    SubmissionGate,
    expiry_rejection,
    risk_rejection,
)
from harness.errors import ErrorClass, ErrorEvent, classify_adapter_error
from harness.exchange import AdapterError, Fill, OrderReport, submit_order
from harness.filters import AllowAllFilter, FilterDecision
from harness.idempotency import IntentConflictError
from harness.models import OrderIntent
from harness.risk import MAX_LEVERAGE, SYMBOL_WEIGHT_CAP


class OrderStateUnknownError(RuntimeError):
    """송신했는데 체결 여부를 확인할 수 없음 — HALT.lock 이 이미 걸린 상태로 올라온다."""

    def __init__(self, message: str, *, client_order_id: str) -> None:
        super().__init__(message)
        self.client_order_id = client_order_id


@dataclass(frozen=True)
class SingleResult:
    """단일 주문 결과 — executed(체결분 있음)·unfilled(접수됐지만 체결 0)·rejected."""

    status: str
    fill: Fill | None = None
    report: OrderReport | None = None
    client_order_id: str | None = None
    is_new: bool = False
    rejected_by: str | None = None
    rule_id: str | None = None
    reason: str | None = None
    error_class: ErrorClass | None = None

    @property
    def executed(self) -> bool:
        return self.status == "executed"


def _from_engine(result: EngineResult) -> SingleResult:
    return SingleResult(
        status=result.status,
        rejected_by=result.rejected_by,
        rule_id=result.rule_id,
        reason=result.reason,
        error_class=result.error_class,
    )


class DirectionalEngine:
    """방향성(단일 레그) 진입·청산의 유일한 송신 경로."""

    def __init__(
        self,
        *,
        breaker: CircuitBreaker,
        gate: SubmissionGate,
        adapter: object,
        halt: HaltLock,
        filters: object | None = None,
        symbol_cap: float = SYMBOL_WEIGHT_CAP,
        max_leverage: float = MAX_LEVERAGE,
        clock: Callable[[], datetime] | None = None,
        alert: Callable[[ErrorEvent], None] | None = None,
    ) -> None:
        from pathlib import Path

        if not isinstance(breaker, CircuitBreaker):
            raise TypeError("circuit_breaker_required")
        if not isinstance(gate, SubmissionGate):
            raise TypeError("submission_gate_required")
        if not isinstance(halt, HaltLock):
            raise TypeError("halt_lock_required")
        if Path(halt.path).expanduser().resolve() != Path(breaker.halt.path).expanduser().resolve():
            raise ValueError("engine_halt_must_match_breaker_halt")
        if filters is not None and not hasattr(filters, "decide"):
            raise TypeError("entry_filter_required")
        cap = float(symbol_cap)
        if not 0.0 < cap <= 1.0:
            raise ValueError("engine_symbol_cap_out_of_range")
        lev = float(max_leverage)
        if not math.isfinite(lev) or lev <= 0.0:
            raise ValueError("engine_max_leverage_invalid")
        self._breaker = breaker
        self._gate = gate
        self._adapter = adapter
        self._halt = halt
        self._filters = filters if filters is not None else AllowAllFilter()
        self._symbol_cap = cap
        self._max_leverage = lev
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._alert = alert

    # -- 공개 API ---------------------------------------------------------

    def run_entry(
        self,
        intent: OrderIntent,
        account: AccountState,
        **submit_options,
    ) -> SingleResult:
        """신규 진입 — 모든 게이트 통과 후에만 송신. submit_options 는 TP/SL 등."""
        intent.validate()
        if not isinstance(account, AccountState):
            raise TypeError("account_state_required")
        account.validate()

        self._check_halt()
        self._breaker.check_entry()

        expired = expiry_rejection((intent,), self._clock())
        if expired is not None:
            return _from_engine(expired)

        rejection = risk_rejection(
            (intent,),
            account,
            symbol_cap=self._symbol_cap,
            max_leverage=self._max_leverage,
        )
        if rejection is not None:
            return _from_engine(rejection)

        decision = self._filters.decide(intent)
        if not isinstance(decision, FilterDecision):
            raise TypeError("filter_decision_required")
        if not decision.allowed:
            return SingleResult(
                status="rejected",
                rejected_by="filter",
                rule_id=decision.rule_id,
                reason=decision.reason,
            )
        return self._send(intent, reduce_only=False, **submit_options)

    def run_exit(self, intent: OrderIntent, *, base_qty: float | None = None) -> SingleResult:
        """청산(reduce-only) — 진입 동결·리스크·필터와 무관하게 허용한다.

        노출을 줄이는 주문만 나가므로 브레이커 동결 중에도 막지 않는다. HALT.lock 은
        사람 개입 신호이므로 청산도 멈춘다(사람이 직접 처리).
        """
        intent.validate()
        self._check_halt()
        return self._send(intent, reduce_only=True, base_qty=base_qty)

    # -- 내부 -------------------------------------------------------------

    def _check_halt(self) -> None:
        if self._halt.exists():
            info = self._halt.payload() or {}
            raise HaltLockError(
                "halt_lock_engaged:"
                + str(info.get("reason", "unknown"))
                + ":"
                + str(self._halt.path)
            )

    def _send(self, intent: OrderIntent, *, reduce_only: bool, **options) -> SingleResult:
        try:
            reservation = self._gate.reserve(intent)
            client_order_id, is_new = reservation.client_order_id, True
        except DuplicateIntentError as exc:
            client_order_id, is_new = exc.client_order_id, False
        except IntentConflictError:
            # 같은 키에 다른 내용(예: 같은 봉에서 펀딩비가 바뀌어 금액이 달라진 재제안).
            # 키가 '봉당 1회' 경계이므로 송신하지 않는다.
            return SingleResult(
                status="rejected",
                rejected_by="idempotency",
                rule_id="key_reused_with_different_payload",
                reason=intent.idempotency_key,
            )

        if not is_new:
            # 재제출 — 재송신 금지, 거래소 상태로만 조정한다.
            report = self._adapter.order_report(client_order_id)
            if report is None:
                return SingleResult(
                    status="rejected",
                    rejected_by="idempotency",
                    rule_id="duplicate_intent_not_on_exchange",
                    reason=intent.idempotency_key,
                    client_order_id=client_order_id,
                )
            return self._result(report, client_order_id, is_new=False)

        try:
            submit_order(
                self._adapter,
                intent,
                client_order_id,
                reduce_only=reduce_only,
                **options,
            )
        except AdapterError as exc:
            error_class = classify_adapter_error(exc)
            report = self._adapter.order_report(client_order_id)
            if report is not None:
                return self._result(report, client_order_id, is_new=True)
            if error_class is ErrorClass.NON_RETRYABLE:
                # 거래소가 거부했고 주문도 모른다 — 노출 없음.
                self._emit(ErrorEvent(
                    error_class=error_class,
                    message=str(exc),
                    code=getattr(exc, "code", None),
                    strategy_id=intent.strategy_id,
                    symbol=intent.symbol,
                    idempotency_key=intent.idempotency_key,
                ))
                return SingleResult(
                    status="rejected",
                    rejected_by="exchange",
                    rule_id="exchange_rejected",
                    reason=str(exc),
                    client_order_id=client_order_id,
                    error_class=error_class,
                )
            # 타임아웃 등 — 송신됐는지 모른다. 재송신하지 않고 사람에게 넘긴다.
            self._unknown(intent, client_order_id, "submit_error_state_unknown:" + str(exc))

        report = self._adapter.order_report(client_order_id)
        if report is None:
            self._unknown(intent, client_order_id, "order_state_unknown_after_submit")
        return self._result(report, client_order_id, is_new=True)

    def _result(self, report: OrderReport, client_order_id: str, *, is_new: bool) -> SingleResult:
        fill = report.to_fill()
        return SingleResult(
            status="executed" if fill is not None else "unfilled",
            fill=fill,
            report=report,
            client_order_id=client_order_id,
            is_new=is_new,
            reason=report.reason,
        )

    def _unknown(self, intent: OrderIntent, client_order_id: str, reason: str) -> None:
        self._halt.engage(
            "order_state_unknown",
            namespace=self._gate_namespace(),
            stage="DIRECTIONAL",
            details={"client_order_id": client_order_id, "reason": reason},
        )
        self._emit(ErrorEvent(
            error_class=ErrorClass.NON_RETRYABLE,
            message=reason,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            idempotency_key=intent.idempotency_key,
        ))
        raise OrderStateUnknownError(reason, client_order_id=client_order_id)

    def _gate_namespace(self) -> str:
        store = getattr(self._gate, "_store", None)
        return str(getattr(store, "namespace", "unknown"))

    def _emit(self, event: ErrorEvent) -> None:
        if self._alert is not None:
            self._alert(event)
