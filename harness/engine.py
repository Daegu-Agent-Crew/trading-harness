"""engine.py — 주문 경유점 (P0 · P0-7, HARNESS-PLAN v2)

AI·전략 계층은 OrderIntent 만 제안할 수 있다. engine 이 검증(계약·필터·리스크·멱등)을
전부 통과시킨 뒤에만 exchange 어댑터로 실행을 넘긴다. 전 주문 자동 로그 태깅.

P0-4: 멱등성 2계층 — 메모리 1차 게이트(IdempotencyGuard)와 영속 예약 게이트
(SubmissionGate)가 idempotency_key → client_order_id 를 수여한다. 신규 예약
(is_new=True)만 송신 권한, 재제출은 기존 ID 로 거래소 조정(reconcile) 경로만
허용 — Double-fill 차단.

P0-5: 원자적 페어 상태 머신은 harness/pair.py 의 PairExecutor.
P0-6: 2단계 서킷브레이커·HALT.lock 은 harness/breaker.py.

P0-7 Engine.run — 단일 진입점 (이 파일의 Engine):
    HALT.lock 확인 → breaker.check_entry(단계 동결) → risk → filters → PairExecutor
순서를 코드가 강제한다. PairExecutor 는 Engine 이 발급한 1회용 AdmissionToken
없이는 실행을 거부하므로, 크론이 상태 머신만 직접 부르는 경로가 없다.
RollbackFailedError(그리고 취소 확정 실패)가 나면 Engine 이 같은 호출 안에서
HALT.lock 을 즉시 생성한다 — 재진입을 물리적으로 차단하고 사람만 해제한다.

(PairExecutor 와의 순환 import 를 피하려고 pair/breaker 타입은 TYPE_CHECKING 으로
선언하고 실제 import 는 Engine 생성·실행 시점에 한다.)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Iterable, Mapping

from harness.errors import ErrorClass, ErrorEvent
from harness.filters import AllowAllFilter, BlockedLedger, FilterDecision
from harness.idempotency import DurableIntentStore, Reservation
from harness.models import OrderIntent, intent_expired, is_usdt_pair
from harness.risk import MAX_LEVERAGE, SYMBOL_WEIGHT_CAP, leverage_violation, symbol_weight_violation
from harness.shadow import ShadowTracker

if TYPE_CHECKING:  # pragma: no cover - 타입 전용 (순환 import 회피)
    from harness.breaker import CircuitBreaker
    from harness.pair import PairExecutor, PairResult, PairSpec


class DuplicateIntentError(RuntimeError):
    """동일 idempotency_key 재제출 — Double-fill 방지 차단.

    client_order_id 속성에 기존 예약 ID 를 싣는다: 재송신은 금지되고,
    동일 ID 로 거래소 상태 조회·조정(reconcile)만 허용된다.
    """

    def __init__(self, message: str, client_order_id: str | None = None) -> None:
        super().__init__(message)
        self.client_order_id = client_order_id


class IdempotencyGuard:
    """idempotency_key 중복 제출 차단 (메모리 1차 게이트).

    단일 프로세스 전제 — 재시작 간 보존·client_order_id 매핑은 P0-4 영속화에서.
    검증된 OrderIntent 만 받는다(계약 검증은 호출자 책임).
    """

    def __init__(self) -> None:
        self._seen: set = set()

    def register(self, intent: OrderIntent) -> bool:
        """신규 키면 기록 후 True, 이미 제출된 키면 False (차단)."""
        key = intent.idempotency_key
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def blocks(self, intent: OrderIntent) -> bool:
        """차단 여부만 조회 — 기록하지 않는다 (사전 점검용)."""
        return intent.idempotency_key in self._seen

    def __len__(self) -> int:
        return len(self._seen)


class SubmissionGate:
    """P0-4 송신 예약 게이트 — idempotency_key → client_order_id 영속 수여.

    엔진 송신 경로의 멱등 단계: 검증 통과 인텐트에 대해 영속 저장소가
    client_order_id 를 정확히 1회 수여한다. 수여는 송신 전에 커밋되며,
    신규 예약(Reservation.is_new=True)만 어댑터 송신 권한이다.

    - 재제출(같은 키·같은 페이로드): DuplicateIntentError — 기존 ID 로
      거래소 상태 조정(reconcile)만 가능, 재송신 금지 (Double-fill 차단).
    - 키 재사용(같은 키·다른 페이로드): IntentConflictError 전파 —
      조용한 재시도로 해석하지 않는다.
    - 저장소 장애: 그대로 전파 — 메모리 게이트로 폴백하지 않는다(닫힘 실패).
    - 계약 검증·만료·리스크·필터 게이트는 호출자(엔진)가 먼저 통과시킨다.

    두 페어 레그는 서로 다른 idempotency_key 인텐트여야 한다 —
    하나의 키로 두 레그를 수여하지 않는다.
    """

    def __init__(self, store: DurableIntentStore) -> None:
        if not isinstance(store, DurableIntentStore):
            raise TypeError("durable_store_required")
        self._store = store

    def reserve(self, intent: OrderIntent) -> Reservation:
        """인텐트에 client_order_id 수여 — 신규만 송신 허용, 재제출은 차단."""
        intent.validate()
        reservation = self._store.reserve(intent)
        if not reservation.is_new:
            raise DuplicateIntentError(
                "duplicate idempotency_key: " + intent.idempotency_key,
                client_order_id=reservation.client_order_id,
            )
        return reservation


# --- P0-7 단일 진입점 -------------------------------------------------------


@dataclass(frozen=True)
class AccountState:
    """Engine 리스크 게이트 입력 — 호출자(크론·운영)가 제공하는 계좌 진실.

    exposure_usd 는 심볼별 현재 노출(총액). 페어 레그는 각각 독립 주문이므로
    각 레그를 따로 상한 검사한다(헤지 순노출 상계는 P1 이후 범위).
    """

    equity_usd: float
    exposure_usd: Mapping[str, float] = field(default_factory=dict)
    leverage: float = 1.0

    def validate(self) -> "AccountState":
        equity = float(self.equity_usd)
        if not math.isfinite(equity) or equity <= 0.0:
            raise ValueError("account_equity_not_positive")
        lev = float(self.leverage)
        if not math.isfinite(lev) or lev <= 0.0:
            raise ValueError("account_leverage_not_positive")
        for symbol, exposure in self.exposure_usd.items():
            if not is_usdt_pair(symbol):
                raise ValueError("account_exposure_symbol_not_usdt_pair:" + str(symbol))
            value = float(exposure)
            if not math.isfinite(value) or value < 0.0:
                raise ValueError("account_exposure_invalid:" + str(symbol))
        return self


def risk_rejection(
    intents: Iterable[OrderIntent],
    account: AccountState,
    *,
    symbol_cap: float = SYMBOL_WEIGHT_CAP,
    max_leverage: float = MAX_LEVERAGE,
) -> "EngineResult | None":
    """리스크 게이트 (Engine·DirectionalEngine 공용) — 레버리지·심볼 비중 상한."""
    if leverage_violation(account.leverage, max_leverage):
        return EngineResult(
            status="rejected",
            rejected_by="risk",
            rule_id="risk_leverage_cap",
            reason="leverage>" + str(max_leverage),
        )
    for leg in intents:
        exposure = float(account.exposure_usd.get(leg.symbol, 0.0))
        if symbol_weight_violation(
            float(leg.notional_usd), exposure, account.equity_usd, symbol_cap
        ):
            return EngineResult(
                status="rejected",
                rejected_by="risk",
                rule_id="risk_symbol_weight_cap",
                reason=leg.symbol,
            )
    return None


def expiry_rejection(
    intents: Iterable[OrderIntent], now: datetime
) -> "EngineResult | None":
    """만료 게이트 — expires_at 이 지난 인텐트는 예약·송신 없이 거절한다."""
    for leg in intents:
        if intent_expired(leg, now):
            return EngineResult(
                status="rejected",
                rejected_by="expiry",
                rule_id="intent_expired",
                reason=leg.idempotency_key + ":" + leg.expires_at,
            )
    return None


@dataclass(frozen=True)
class EngineResult:
    """Engine.run 결과 — 실행(executed) 또는 게이트 거절(rejected)."""

    status: str
    pair_result: "PairResult | None" = None
    rejected_by: str | None = None
    rule_id: str | None = None
    reason: str | None = None
    error_class: ErrorClass | None = None

    @property
    def executed(self) -> bool:
        return self.status == "executed"


class Engine:
    """단일 진입점 — HALT → 브레이커 동결 → risk → filters → PairExecutor.

    게이트 순서는 코드에 고정되어 있으며 어떤 게이트도 건너뛸 수 없다.
    - HALT.lock 존재: HaltLockError (물리 차단이 진입 첫 단계)
    - 브레이커 STAGE1/2/SETTLED: EntryFrozenError
    - 리스크 위반: EngineResult(status="rejected", rejected_by="risk") — 예약·송신 0건
    - 필터 거절: EngineResult(status="rejected", rejected_by="filter") — 예약·송신 0건.
      blocked_ledger 를 달았으면 rule_id 가 (P1) 자동 카운트되고, shadow_tracker
      를 달았으면 같은 거절이 Paper 전용 북에 shadow 체결된다(P1 shadow_outcome)
      — 두 원장 쓰기 실패 모두 그대로 전파(조용한 미기록 금지, 닫힘 실패).
    - RollbackFailedError: HALT.lock 즉시 생성 후 재상향 (P0-7 필수 경계)
    - CancelUnconfirmedError: 살아 있을 수 있는 주문 — HALT.lock 후 재상향(닫힘 실패)
    """

    def __init__(
        self,
        *,
        breaker: "CircuitBreaker",
        pairs: "PairExecutor",
        halt: "object",
        filters: object | None = None,
        symbol_cap: float = SYMBOL_WEIGHT_CAP,
        max_leverage: float = MAX_LEVERAGE,
        alert: Callable[[ErrorEvent], None] | None = None,
        blocked_ledger: BlockedLedger | None = None,
        shadow_tracker: ShadowTracker | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        from harness.breaker import CircuitBreaker, HaltLock
        from harness.pair import PairExecutor
        from pathlib import Path

        if not isinstance(breaker, CircuitBreaker):
            raise TypeError("circuit_breaker_required")
        if not isinstance(pairs, PairExecutor):
            raise TypeError("pair_executor_required")
        if not isinstance(halt, HaltLock):
            raise TypeError("halt_lock_required")
        if Path(halt.path).expanduser().resolve() != Path(breaker.halt.path).expanduser().resolve():
            # 서로 다른 lock 파일을 보면 '진입 차단'과 '브레이커 동결'이 어긋난다.
            raise ValueError("engine_halt_must_match_breaker_halt")
        if filters is not None and not hasattr(filters, "decide"):
            raise TypeError("entry_filter_required")
        if blocked_ledger is not None and not isinstance(blocked_ledger, BlockedLedger):
            raise TypeError("blocked_ledger_required")
        if shadow_tracker is not None and not isinstance(shadow_tracker, ShadowTracker):
            raise TypeError("shadow_tracker_required")
        cap = float(symbol_cap)
        if not 0.0 < cap <= 1.0:
            raise ValueError("engine_symbol_cap_out_of_range")
        lev = float(max_leverage)
        if not math.isfinite(lev) or lev <= 0.0:
            raise ValueError("engine_max_leverage_invalid")
        self._breaker = breaker
        self._pairs = pairs
        self._halt = halt
        self._filters = filters if filters is not None else AllowAllFilter()
        self._symbol_cap = cap
        self._max_leverage = lev
        self._alert = alert
        self._blocked_ledger = blocked_ledger
        self._shadow_tracker = shadow_tracker
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # -- 공개 API ---------------------------------------------------------

    def run(self, spec: "PairSpec", account: AccountState) -> EngineResult:
        """페어 1건의 유일한 실행 경로 — 게이트 순서 고정."""
        from harness.breaker import HaltLockError

        spec.validate()
        if not isinstance(account, AccountState):
            raise TypeError("account_state_required")
        account.validate()

        # 1) HALT.lock — 어떤 게이트보다 먼저, 파일 존재만으로 차단.
        if self._halt.exists():
            info = self._halt.payload() or {}
            raise HaltLockError(
                "halt_lock_engaged:"
                + str(info.get("reason", "unknown"))
                + ":"
                + str(self._halt.path)
            )

        # 2) 브레이커 진입 동결 (STAGE1/2/SETTLED). check_entry 도 lock 을 재확인한다.
        self._breaker.check_entry()

        # 2.5) 만료 — 아직 시작 안 한 페어만. 시작된 페어는 헤지·롤백을 끝까지 이어간다.
        if not self._pairs.has_record(spec):
            expired = expiry_rejection((spec.leg1, spec.leg2), self._clock())
            if expired is not None:
                return expired

        # 3) risk — 레버리지 상한, 심볼 비중 상한. 위반이면 예약 전에 거절.
        rejection = self._risk_rejection(spec, account)
        if rejection is not None:
            return rejection

        # 4) filters — 거절 시 예약·송신 없음 (rule_id 로 자동 태깅).
        for intent in (spec.leg1, spec.leg2):
            decision = self._filters.decide(intent)
            if not isinstance(decision, FilterDecision):
                raise TypeError("filter_decision_required")
            if not decision.allowed:
                if self._blocked_ledger is not None:
                    # P1 blocked_count 자동 집계 — 실패는 전파(미집계 은폐 금지).
                    self._blocked_ledger.record_rejection(decision, intent)
                if self._shadow_tracker is not None:
                    # P1 shadow_outcome — 거절 안 했을 때 가상 손익. Paper 전용
                    # 북에 shadow 송신(Paper 로그 매칭). 원장 장애는 전파(닫힘 실패).
                    self._shadow_tracker.record_rejection(decision, intent)
                return EngineResult(
                    status="rejected",
                    rejected_by="filter",
                    rule_id=decision.rule_id,
                    reason=decision.reason,
                )

        # 5) PairExecutor — Engine 발급 1회용 통행증. 롤백/취소 확정 실패는 HALT.
        from harness.pair import (
            CancelUnconfirmedError,
            RollbackFailedError,
            _issue_admission_token,
            pair_id_for,
        )

        token = _issue_admission_token(pair_id_for(self._pairs.namespace, spec), spec.to_json())
        try:
            result = self._pairs.execute_pair(spec, admission=token)
        except RollbackFailedError as exc:
            self._engage_halt(
                "rollback_failed",
                {"pair_id": exc.pair_id, "reason": str(exc)},
            )
            self._emit_alert(
                ErrorEvent(
                    error_class=exc.error_class,
                    message=str(exc),
                    pair_id=exc.pair_id,
                )
            )
            raise
        except CancelUnconfirmedError as exc:
            self._engage_halt(
                "cancel_unconfirmed",
                {"client_order_id": exc.client_order_id, "state": exc.state},
            )
            self._emit_alert(
                ErrorEvent(
                    error_class=ErrorClass.NON_RETRYABLE,
                    message=str(exc),
                    symbol=None,
                )
            )
            raise
        return EngineResult(
            status="executed",
            pair_result=result,
            error_class=result.error_class,
        )

    # -- 내부 -------------------------------------------------------------

    def _risk_rejection(
        self, spec: "PairSpec", account: AccountState
    ) -> EngineResult | None:
        return risk_rejection(
            (spec.leg1, spec.leg2),
            account,
            symbol_cap=self._symbol_cap,
            max_leverage=self._max_leverage,
        )

    def _engage_halt(self, reason: str, details: dict) -> None:
        self._halt.engage(
            reason,
            namespace=self._pairs.namespace,
            stage="ENGINE",
            details=details,
        )

    def _emit_alert(self, event: ErrorEvent) -> None:
        if self._alert is not None:
            self._alert(event)
