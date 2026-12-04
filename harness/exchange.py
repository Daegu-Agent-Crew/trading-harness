"""exchange.py — ExchangeAdapter 계약 + Paper 시뮬레이션 (P0-5)

Paper / BybitTestnet / BybitLive 3종 예정. 이 모듈은 '전략 중립' 계약만 정의한다:
- submit(intent, client_order_id): 주문 송신 → 즉시 체결(Fill) 또는 AdapterError.
- order_status(client_order_id): 체결 조회 — None 은 '체결된 적 없음'의 권위적 판정.

PaperAdapter 는 CI·로컬 단위 테스트 전용 — 동기적·결정론적, 네트워크 없음.
라이브 거래소의 모호한 상태(라이브 오더·전파 지연·10024 규제 차단) 판정은
P0-7 오류 분류(NON_RETRYABLE vs RETRYABLE)에서 다룬다. 키는 실행 환경
시크릿만 사용 — 리포 반영 금지 (CI gitleaks 상시 차단).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Protocol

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
    """어댑터 송신 실패. retryable 은 P0-7 오류 분류의 입력값 — 여기서는 판정하지 않는다."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)


@dataclass(frozen=True)
class Fill:
    """체결 영수증 — 페어 상태 머신·보고의 공통 증거."""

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


class ExchangeAdapter(Protocol):
    """어댑터 계약 — 구현: PaperAdapter(현재) / BybitTestnet·BybitLive(P0-7+)."""

    def submit(self, intent: OrderIntent, client_order_id: str) -> Fill: ...

    def order_status(self, client_order_id: str) -> Fill | None: ...


class PaperAdapter:
    """Paper 시뮬레이션 어댑터 — 동기·결정론적, 체결가 고정.

    - submit: 즉시 체결(Fill 반환) 또는 AdapterError. fail_keys 에 포함된
      idempotency_key 는 송신 거부(거래소 규제 차단·10024 시뮬레이션).
    - order_status: None 은 '체결된 적 없음' 확정 — 라이브 오더·전파 지연은
      모델링하지 않는다(그 모호성은 P0-7 조정 경로의 몫).
    - 체결 레지스트리는 프로세스 메모리: 재시작하면 비운다. 영속 재개는
      pairs 저장소 상태(LEG1_FILLED·rollback_pending) 기반으로만 수행한다.
    - fail_keys 는 공개 set — 테스트가 실패 경로를 주입·해제한다.
    """

    def __init__(
        self,
        *,
        fill_price: float = 1.0,
        fail_keys: set[str] | None = None,
        retryable_failures: bool = False,
    ) -> None:
        price = float(fill_price)
        if not math.isfinite(price) or price <= 0.0:
            raise ValueError("fill_price_not_positive")
        self.fill_price = price
        self.fail_keys: set[str] = set(fail_keys or ())
        self.retryable_failures = bool(retryable_failures)
        self._fills: dict[str, Fill] = {}
        self._submitted: list[str] = []

    @property
    def submitted_order_ids(self) -> tuple[str, ...]:
        """송신 순서 기록 — 롤백 즉시성·무송신 검증용."""
        return tuple(self._submitted)

    def submit(self, intent: OrderIntent, client_order_id: str) -> Fill:
        intent.validate()
        if intent.idempotency_key in self.fail_keys:
            raise AdapterError(
                "paper_reject:" + intent.idempotency_key,
                retryable=self.retryable_failures,
            )
        notional = float(intent.notional_usd)
        fill = Fill(
            client_order_id=client_order_id,
            symbol=intent.symbol,
            side=Side(intent.side),
            notional_usd=notional,
            fill_price=self.fill_price,
            filled_qty=notional / self.fill_price,
        )
        self._fills[client_order_id] = fill
        self._submitted.append(client_order_id)
        return fill

    def order_status(self, client_order_id: str) -> Fill | None:
        return self._fills.get(client_order_id)
