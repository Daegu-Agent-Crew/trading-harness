"""models.py — 데이터 계약 (P0, HARNESS-PLAN v2)

OrderIntent: AI·전략 계층이 주문을 제안할 수 있는 유일한 형식.
필드 7개 고정: strategy_id, symbol, side, notional_usd, max_slippage_bps, expires_at, idempotency_key
- 계약 밖 필드·위반 값은 전부 IntentValidationError 로 거부 (AI 계층 경계 고정)
- 실행 가능 여부(만료·리스크·멱등) 판정은 engine 담당 — models 는 형식·값 경계만

PairState: PENDING -> LEG1_FILLED -> HEDGED 원자적 페어 상태 머신의 상태 정의.
종착역: HEDGED(헤지 완료) / ROLLED_BACK(2차 실패 후 청산) / ABORTED(1차 미체결 중단).
전이 강제·롤백 실행은 pair.py·engine/exchange 담당 (P0-5).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

QUOTE_ASSET = "USDT"
BASE_ASSET_MAX_LEN = 20
MAX_SLIPPAGE_BPS = 500
MAX_STRATEGY_ID_LEN = 64
MAX_IDEMPOTENCY_KEY_LEN = 64

INTENT_FIELDS = (
    "strategy_id",
    "symbol",
    "side",
    "notional_usd",
    "max_slippage_bps",
    "expires_at",
    "idempotency_key",
)


class IntentValidationError(ValueError):
    """OrderIntent 계약 위반 — 거부 사유 코드가 message 로 로그 태깅된다."""


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class PairState(str, Enum):
    PENDING = "PENDING"
    LEG1_FILLED = "LEG1_FILLED"
    HEDGED = "HEDGED"
    ROLLED_BACK = "ROLLED_BACK"
    ABORTED = "ABORTED"


def is_usdt_pair(symbol: str) -> bool:
    """USDT 인용 심볼만 허용 (RISK-RULES: 비-USDT 거부). 예: BTCUSDT O / BTCUSD·BTCKRW X."""
    if not isinstance(symbol, str) or len(symbol) <= len(QUOTE_ASSET):
        return False
    if not symbol.endswith(QUOTE_ASSET):
        return False
    base = symbol[: len(symbol) - len(QUOTE_ASSET)]
    if not 1 <= len(base) <= BASE_ASSET_MAX_LEN:
        return False
    if not base.isalnum():
        return False
    return base == base.upper()


def _parse_expires_at(value) -> datetime:
    if not isinstance(value, str):
        raise IntentValidationError("expires_at_not_string")
    if not value:
        raise IntentValidationError("expires_at_empty")
    candidate = value
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        raise IntentValidationError("expires_at_not_iso8601") from None


def expires_at_utc(value: str) -> datetime:
    """expires_at → UTC aware datetime. 시간대 없는 값은 UTC 로 해석한다."""
    moment = _parse_expires_at(value)
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def intent_expired(intent: "OrderIntent", now: datetime) -> bool:
    """만료 판정 — now >= expires_at 이면 만료. now 는 시간대가 있어야 한다."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now_must_be_timezone_aware")
    return now >= expires_at_utc(intent.expires_at)


@dataclass
class OrderIntent:
    """주문 제안 계약 — 이 7필드 외에 AI 계층이 줄 수 있는 것은 없다."""

    strategy_id: str
    symbol: str
    side: Side
    notional_usd: float
    max_slippage_bps: int
    expires_at: str
    idempotency_key: str

    def validate(self) -> "OrderIntent":
        """계약 경계 검사. 통과 시 self 반환(체이닝), 위반 시 IntentValidationError."""
        if not isinstance(self.strategy_id, str) or not self.strategy_id.strip():
            raise IntentValidationError("strategy_id_empty")
        if len(self.strategy_id) > MAX_STRATEGY_ID_LEN:
            raise IntentValidationError("strategy_id_too_long")
        if not is_usdt_pair(self.symbol):
            raise IntentValidationError("symbol_not_usdt_pair")
        try:
            self.side = Side(self.side)
        except ValueError:
            raise IntentValidationError("side_invalid") from None
        if isinstance(self.notional_usd, bool) or not isinstance(self.notional_usd, (int, float)):
            raise IntentValidationError("notional_not_number")
        if not math.isfinite(float(self.notional_usd)):
            raise IntentValidationError("notional_not_finite")
        if not float(self.notional_usd) > 0.0:
            raise IntentValidationError("notional_not_positive")
        if isinstance(self.max_slippage_bps, bool) or not isinstance(self.max_slippage_bps, int):
            raise IntentValidationError("slippage_not_integer")
        if not 1 <= self.max_slippage_bps <= MAX_SLIPPAGE_BPS:
            raise IntentValidationError("slippage_out_of_bounds")
        _parse_expires_at(self.expires_at)
        if not isinstance(self.idempotency_key, str):
            raise IntentValidationError("idempotency_key_not_string")
        if not self.idempotency_key or any(ch.isspace() for ch in self.idempotency_key):
            raise IntentValidationError("idempotency_key_invalid")
        if len(self.idempotency_key) > MAX_IDEMPOTENCY_KEY_LEN:
            raise IntentValidationError("idempotency_key_too_long")
        return self

    def to_json(self) -> str:
        """검증된 인텐트의 정식 JSON 직렬화 (전송·로그·재생용)."""
        payload = {name: getattr(self, name) for name in INTENT_FIELDS}
        payload["side"] = Side(self.side).value
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "OrderIntent":
        """정식 JSON -> OrderIntent. 필드 집합 엄격 매칭 — 추가·누락 모두 거부."""
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            raise IntentValidationError("intent_json_invalid") from None
        if not isinstance(data, dict):
            raise IntentValidationError("intent_json_not_object")
        extra = set(data) - set(INTENT_FIELDS)
        missing = set(INTENT_FIELDS) - set(data)
        if extra or missing:
            raise IntentValidationError("intent_fields_mismatch")
        try:
            side = Side(data["side"])
        except ValueError:
            raise IntentValidationError("side_invalid") from None
        intent = cls(
            strategy_id=data["strategy_id"],
            symbol=data["symbol"],
            side=side,
            notional_usd=data["notional_usd"],
            max_slippage_bps=data["max_slippage_bps"],
            expires_at=data["expires_at"],
            idempotency_key=data["idempotency_key"],
        )
        return intent.validate()
