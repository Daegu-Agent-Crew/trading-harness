"""exchange.py — ExchangeAdapter 계약 + Paper 시뮬레이션 (P0-5 · P0-7)

Paper / BybitTestnet / BybitLive 3종 예정. 이 모듈은 '전략 중립' 계약만 정의한다:
- submit(intent, client_order_id): 주문 송신 → 즉시 체결(Fill) 또는 AdapterError.
- order_report(client_order_id): 주문 상태 5분류(FILLED/PARTIALLY_FILLED/OPEN/
  CANCELED/REJECTED). None 은 '거래소가 그 주문을 모른다'는 권위적 판정.
- cancel_order(client_order_id): 취소 요청 → CancelAck(accepted, reason).
  취소는 요청이지 확정이 아니다 — 확정은 order_report 가 CANCELED/FILLED 를
  돌려줄 때뿐이다(P0-7 Cancel-Confirm 루프).
- order_status(client_order_id): 체결 조회 하위 호환 — 체결분이 있으면 Fill, 없으면 None.

오류 분류(P0): AdapterError 는 code(거래소 retCode)를 실어 보내고, error_class 는
errors.classify_error 로 계산된다 — 재시도 여부는 어댑터가 아니라 분류기가 정한다.

PaperAdapter 는 CI·로컬 단위 테스트 전용 — 동기적·결정론적, 네트워크 없음.
기본 동작(즉시 전량 체결)은 기존 테스트 계약 그대로이고, P0-7 검증용으로
open_keys / partial_fill_keys / stubborn_cancel_keys / reject_cancel_keys 를 끼운다.
키는 실행 환경 시크릿만 사용 — 리포 반영 금지 (CI gitleaks 상시 차단).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from harness.errors import ErrorClass, classify_error
from harness.models import OrderIntent, Side

FILL_FIELDS = (
    "client_order_id",
    "symbol",
    "side",
    "notional_usd",
    "fill_price",
    "filled_qty",
)


class AdapterError(RuntimeError):
    """어댑터 송신 실패. code 는 거래소 retCode, error_class 는 P0 분류 결과."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        code: int | str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)
        numeric: int | None = None
        if code is not None:
            try:
                numeric = int(code)
            except (TypeError, ValueError):
                numeric = None
        self.code = numeric
        self.error_class: ErrorClass = classify_error(
            numeric, message=message, retryable_hint=self.retryable
        )


@dataclass(frozen=True)
class Fill:
    """체결 영수증 — 페어 상태 머신·보고의 공통 증거. 부분 체결이면 체결분만 담는다."""

    client_order_id: str
    symbol: str
    side: Side
    notional_usd: float
    fill_price: float
    filled_qty: float

    def to_json(self) -> str:
        payload = {name: getattr(self, name) for name in FILL_FIELDS}
        payload["side"] = Side(self.side).value
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "Fill":
        data = json.loads(raw)
        extra = set(data) - set(FILL_FIELDS)
        missing = set(FILL_FIELDS) - set(data)
        if extra or missing:
            raise ValueError("fill_fields_mismatch")
        return cls(
            client_order_id=data["client_order_id"],
            symbol=data["symbol"],
            side=Side(data["side"]),
            notional_usd=data["notional_usd"],
            fill_price=data["fill_price"],
            filled_qty=data["filled_qty"],
        )


class OrderState(str, Enum):
    """주문 상태 5분류 (P0-7) — OPEN·PARTIALLY_FILLED 는 '아직 살아 있는 주문'."""

    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    OPEN = "OPEN"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


TERMINAL_ORDER_STATES = frozenset(
    {OrderState.FILLED, OrderState.CANCELED, OrderState.REJECTED}
)
LIVE_ORDER_STATES = frozenset({OrderState.OPEN, OrderState.PARTIALLY_FILLED})


@dataclass(frozen=True)
class OrderReport:
    """거래소 주문 스냅샷 — 상태·체결분·요청분. 잔량은 requested - filled 로 계산한다."""

    client_order_id: str
    state: OrderState
    symbol: str
    side: Side
    filled_qty: float
    avg_price: float
    requested_notional_usd: float
    reason: str | None = None

    @property
    def filled_notional_usd(self) -> float:
        return float(self.filled_qty) * float(self.avg_price)

    @property
    def remaining_notional_usd(self) -> float:
        return max(
            0.0, float(self.requested_notional_usd) - self.filled_notional_usd
        )

    @property
    def is_live(self) -> bool:
        return self.state in LIVE_ORDER_STATES

    def to_fill(self) -> Fill | None:
        """체결분이 있으면 Fill, 없으면 None — 상태가 REJECTED 여도 부분 체결은 증거다."""
        if self.filled_qty <= 0.0:
            return None
        return Fill(
            client_order_id=self.client_order_id,
            symbol=self.symbol,
            side=Side(self.side),
            notional_usd=self.filled_notional_usd,
            fill_price=float(self.avg_price),
            filled_qty=float(self.filled_qty),
        )


@dataclass(frozen=True)
class CancelAck:
    """취소 요청 응답 — accepted 는 '요청이 접수됐다'일 뿐 취소 확정이 아니다."""

    client_order_id: str
    accepted: bool
    reason: str | None = None


class ExchangeAdapter(Protocol):
    """어댑터 계약 — 구현: PaperAdapter(현재) / BybitTestnet·BybitLive(P0-7+)."""

    def submit(self, intent: OrderIntent, client_order_id: str) -> Fill: ...

    def order_status(self, client_order_id: str) -> Fill | None: ...

    def order_report(self, client_order_id: str) -> OrderReport | None: ...

    def cancel_order(self, client_order_id: str) -> CancelAck: ...


@dataclass
class _PaperOrder:
    """Paper 내부 주문 기록 — 거래소처럼 '살아 있는 주문'을 유지한다."""

    client_order_id: str
    intent: OrderIntent
    state: OrderState
    filled_notional_usd: float
    avg_price: float
    reason: str | None = None
    reduce_only: bool = False
    requested_notional_usd: float | None = None

    @property
    def filled_qty(self) -> float:
        return float(self.filled_notional_usd) / float(self.avg_price)


class PaperAdapter:
    """Paper 시뮬레이션 어댑터 — 동기·결정론적, 체결가 고정.

    - submit: 기본은 즉시 전량 체결(Fill). fail_keys 는 송신 거부(규제 차단·10024
      시뮬레이션, failure_codes 로 retCode 지정), open_keys 는 OPEN 미체결,
      partial_fill_keys 는 지정 비율만 체결 + 잔량 OPEN.
    - order_report: 위 상태를 그대로 5분류로 돌려준다.
    - cancel_order: 기본은 접수 후 CANCELED 확정. stubborn_cancel_keys 는
      '접수는 됐는데 상태가 안 바뀌는' 거래소 불일치, reject_cancel_keys 는
      취소 요청 자체 거부(주문 유지) 시뮬레이션.
    - 체결 레지스트리는 프로세스 메모리: 재시작하면 비운다. 영속 재개는
      pairs 저장소 상태(LEG1_FILLED·rollback_pending) 기반으로만 수행한다.
    - fail_keys 등은 공개 set/dict — 테스트가 실패 경로를 주입·해제한다.
    """

    def __init__(
        self,
        *,
        fill_price: float = 1.0,
        fail_keys: set[str] | None = None,
        retryable_failures: bool = False,
        failure_codes: dict[str, int] | None = None,
        open_keys: set[str] | None = None,
        partial_fill_keys: dict[str, float] | None = None,
        stubborn_cancel_keys: set[str] | None = None,
        reject_cancel_keys: set[str] | None = None,
        rejected_keys: set[str] | None = None,
    ) -> None:
        price = float(fill_price)
        if not math.isfinite(price) or price <= 0.0:
            raise ValueError("fill_price_not_positive")
        self.fill_price = price
        self.fail_keys: set[str] = set(fail_keys or ())
        self.retryable_failures = bool(retryable_failures)
        self.failure_codes: dict[str, int] = dict(failure_codes or {})
        self.open_keys: set[str] = set(open_keys or ())
        self.partial_fill_keys: dict[str, float] = dict(partial_fill_keys or {})
        for key, ratio in self.partial_fill_keys.items():
            value = float(ratio)
            if not 0.0 < value < 1.0:
                raise ValueError("partial_fill_ratio_out_of_bounds:" + str(key))
        self.stubborn_cancel_keys: set[str] = set(stubborn_cancel_keys or ())
        self.reject_cancel_keys: set[str] = set(reject_cancel_keys or ())
        self.rejected_keys: set[str] = set(rejected_keys or ())
        self._orders: dict[str, _PaperOrder] = {}
        self._submitted: list[str] = []

    # -- 조회 -------------------------------------------------------------

    @property
    def submitted_order_ids(self) -> tuple[str, ...]:
        """송신 순서 기록 — 롤백 즉시성·무송신 검증용."""
        return tuple(self._submitted)

    def _order(self, client_order_id: str) -> _PaperOrder | None:
        return self._orders.get(client_order_id)

    def _report(self, order: _PaperOrder) -> OrderReport:
        return OrderReport(
            client_order_id=order.client_order_id,
            state=order.state,
            symbol=order.intent.symbol,
            side=Side(order.intent.side),
            filled_qty=order.filled_qty,
            avg_price=order.avg_price,
            requested_notional_usd=(
                float(order.requested_notional_usd)
                if order.requested_notional_usd is not None
                else float(order.intent.notional_usd)
            ),
            reason=order.reason,
        )

    # -- 송신·취소 --------------------------------------------------------

    def submit(
        self,
        intent: OrderIntent,
        client_order_id: str,
        *,
        reduce_only: bool = False,
        base_qty: float | None = None,
        take_profit_pct: float | None = None,
        stop_loss_pct: float | None = None,
    ) -> Fill:
        """Paper 송신. base_qty 를 주면 기초자산 수량 기준으로 체결한다(헤지·청산용).

        reduce_only 는 기록만 한다(Paper 는 포지션을 모델링하지 않음) — 호출자가
        청산 주문에 플래그를 실었는지 검증하는 용도. TP/SL 은 Paper 에서 무시.
        """
        intent.validate()
        key = intent.idempotency_key
        if key in self.fail_keys:
            message = "paper_reject:" + key
            if self.retryable_failures:
                message = "paper_timeout:" + key
            raise AdapterError(
                message,
                retryable=self.retryable_failures,
                code=self.failure_codes.get(key),
            )
        requested = float(intent.notional_usd)
        if base_qty is not None:
            qty = float(base_qty)
            if not math.isfinite(qty) or qty <= 0.0:
                raise AdapterError("paper_base_qty_not_positive", retryable=False, code=110004)
            requested = qty * self.fill_price
        if key in self.rejected_keys:
            # 접수 후 거래소가 비동기로 REJECTED 확정 — 살아 있는 주문이 아니다.
            order = _PaperOrder(
                client_order_id=client_order_id,
                intent=intent,
                state=OrderState.REJECTED,
                filled_notional_usd=0.0,
                avg_price=self.fill_price,
                reason="paper_async_reject",
            )
        elif key in self.open_keys:
            order = _PaperOrder(
                client_order_id=client_order_id,
                intent=intent,
                state=OrderState.OPEN,
                filled_notional_usd=0.0,
                avg_price=self.fill_price,
            )
        elif key in self.partial_fill_keys:
            ratio = float(self.partial_fill_keys[key])
            order = _PaperOrder(
                client_order_id=client_order_id,
                intent=intent,
                state=OrderState.PARTIALLY_FILLED,
                filled_notional_usd=requested * ratio,
                avg_price=self.fill_price,
            )
        else:
            order = _PaperOrder(
                client_order_id=client_order_id,
                intent=intent,
                state=OrderState.FILLED,
                filled_notional_usd=requested,
                avg_price=self.fill_price,
            )
        order.reduce_only = bool(reduce_only)
        order.requested_notional_usd = requested
        self._orders[client_order_id] = order
        self._submitted.append(client_order_id)
        fill = self._report(order).to_fill()
        return fill if fill is not None else Fill(
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=Side(intent.side),
            notional_usd=0.0,
            fill_price=self.fill_price,
            filled_qty=0.0,
        )

    def is_reduce_only(self, client_order_id: str) -> bool:
        """송신 시 reduce_only 플래그가 실렸는지 — 청산 경로 검증용."""
        order = self._order(client_order_id)
        return bool(order is not None and order.reduce_only)

    def order_report(self, client_order_id: str) -> OrderReport | None:
        order = self._order(client_order_id)
        return self._report(order) if order is not None else None

    def order_status(self, client_order_id: str) -> Fill | None:
        order = self._order(client_order_id)
        if order is None:
            return None
        return self._report(order).to_fill()

    def cancel_order(self, client_order_id: str) -> CancelAck:
        order = self._order(client_order_id)
        if order is None:
            return CancelAck(client_order_id, False, "order_not_found")
        if order.state in TERMINAL_ORDER_STATES:
            return CancelAck(client_order_id, False, "order_already_terminal:" + order.state.value)
        key = order.intent.idempotency_key
        if key in self.reject_cancel_keys:
            return CancelAck(client_order_id, False, "paper_cancel_rejected")
        if key in self.stubborn_cancel_keys:
            return CancelAck(client_order_id, True, "paper_cancel_ack_stale")
        order.state = OrderState.CANCELED
        order.reason = "paper_cancelled"
        return CancelAck(client_order_id, True, "paper_cancel_confirmed")


def submit_order(
    adapter: "ExchangeAdapter",
    intent: OrderIntent,
    client_order_id: str,
    *,
    reduce_only: bool = False,
    base_qty: float | None = None,
    **extra,
) -> Fill:
    """어댑터 송신 공통 경로 — 기본값이 아닌 옵션만 키워드로 넘긴다.

    reduce_only: 청산 주문(롤백·브레이커·시간 만료 청산)에 붙인다. 포지션이 이미
      닫혔으면 거래소가 주문을 거부해, 반대 방향 포지션이 새로 열리지 않는다.
    base_qty: 기초자산 수량 지정(헤지 레그·롤백). 달러 금액을 가격으로 나누면
      레그마다 다른 가격·수량 내림 때문에 수량이 어긋난다.
    옵션을 하나도 쓰지 않으면 submit(intent, client_order_id) 그대로 부른다
    (옵션을 모르는 단순 어댑터와의 호환).
    """
    kwargs = {k: v for k, v in extra.items() if v is not None}
    if reduce_only:
        kwargs["reduce_only"] = True
    if base_qty is not None:
        kwargs["base_qty"] = float(base_qty)
    if not kwargs:
        return adapter.submit(intent, client_order_id)
    return adapter.submit(intent, client_order_id, **kwargs)
