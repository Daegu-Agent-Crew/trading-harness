"""경계값 테스트 — CI가 실전 자금을 지키는 최소 안전망 (게시판 제안: 코드보다 먼저 고정).

HARNESS-PLAN P0-2가 지정한 4개 경계:
1) 원금 -5% 트리거 (drawdown_triggered)
2) 심볼 20% 비중 상한 (symbol_weight_violation)
3) 비-USDT 거부 (OrderIntent.validate / is_usdt_pair)
4) 중복 주문 차단 (IdempotencyGuard)
+ OrderIntent JSON 계약(P0-3): 라운드트립·필드 집합 고정·값 경계.
경계 포함/제외 의미가 중요한 테스트는 주석으로 명시한다.
"""
import json

import pytest

from harness.engine import IdempotencyGuard
from harness.models import IntentValidationError, OrderIntent, Side, is_usdt_pair
from harness.risk import drawdown_triggered, leverage_violation, symbol_weight_violation


def make_intent(**overrides) -> OrderIntent:
    """유효한 기본 인텐트 — overrides 로 경계값을 끼워 넣는다."""
    base = dict(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side="buy",
        notional_usd=100.0,
        max_slippage_bps=50,
        expires_at="2026-12-31T00:00:00+00:00",
        idempotency_key="fc-20261203-0001",
    )
    base.update(overrides)
    return OrderIntent(**base)


class TestUsdtBoundary:
    """경계 3: 비-USDT 심볼은 계약 단계에서 거부된다."""

    @pytest.mark.parametrize("symbol", ["BTCUSDT", "ETHUSDT", "1000PEPEUSDT"])
    def test_usdt_pairs_accepted(self, symbol):
        assert is_usdt_pair(symbol)

    @pytest.mark.parametrize(
        "symbol",
        ["BTCUSD", "BTCKRW", "BTCUSDT8", "btcusdt", "USDT", "BTC-USDT", "", "BTC"],
    )
    def test_non_usdt_rejected(self, symbol):
        assert not is_usdt_pair(symbol)

    def test_intent_rejects_non_usdt_symbol(self):
        with pytest.raises(IntentValidationError, match="symbol_not_usdt_pair"):
            make_intent(symbol="BTCUSD").validate()

    def test_intent_accepts_usdt_symbol(self):
        assert make_intent(symbol="ETHUSDT").validate().symbol == "ETHUSDT"


class TestDrawdownBoundary:
    """경계 1: 원금 -5% — 정확히 -5%(950/1000)에서 트리거, 그 위(950.01)는 통과."""

    def test_triggers_at_exactly_minus_5pct(self):
        assert drawdown_triggered(950.0, 1000.0) is True

    def test_not_triggered_just_above_boundary(self):
        assert drawdown_triggered(950.01, 1000.0) is False

    def test_triggers_on_deeper_loss(self):
        assert drawdown_triggered(900.0, 1000.0) is True

    def test_not_triggered_on_gain(self):
        assert drawdown_triggered(1050.0, 1000.0) is False

    def test_wiped_equity_triggers(self):
        assert drawdown_triggered(0.0, 1000.0) is True

    def test_invalid_initial_capital_raises(self):
        with pytest.raises(ValueError):
            drawdown_triggered(950.0, 0.0)
        with pytest.raises(ValueError):
            drawdown_triggered(950.0, -1000.0)


class TestSymbolWeightBoundary:
    """경계 2: 심볼 비중 20% — 정확히 20%(200/1000)는 허용, 20% 초과는 위반."""

    def test_allowed_at_exactly_20pct(self):
        # 기존 150 + 신규 50 = 200 / equity 1000 = 정확히 상한 -> 허용
        assert symbol_weight_violation(50.0, 150.0, 1000.0) is False

    def test_violated_just_above_20pct(self):
        assert symbol_weight_violation(50.01, 150.0, 1000.0) is True

    def test_violated_deeply(self):
        assert symbol_weight_violation(500.0, 0.0, 1000.0) is True

    def test_zero_equity_raises(self):
        with pytest.raises(ValueError):
            symbol_weight_violation(50.0, 150.0, 0.0)

    def test_negative_exposure_raises(self):
        with pytest.raises(ValueError):
            symbol_weight_violation(50.0, -1.0, 1000.0)


class TestLeverageCap:
    def test_allowed_at_exactly_3x(self):
        assert leverage_violation(3.0) is False

    def test_violated_just_above_3x(self):
        assert leverage_violation(3.01) is True


class TestDuplicateOrderBlocking:
    """경계 4: 동일 idempotency_key 재제출은 차단 — Double-fill 방지."""

    def test_duplicate_key_blocked(self):
        guard = IdempotencyGuard()
        first = make_intent(idempotency_key="fc-0001").validate()
        replay = make_intent(idempotency_key="fc-0001", symbol="ETHUSDT").validate()
        assert guard.register(first) is True
        assert guard.register(replay) is False

    def test_distinct_keys_allowed(self):
        guard = IdempotencyGuard()
        assert guard.register(make_intent(idempotency_key="fc-0001").validate()) is True
        assert guard.register(make_intent(idempotency_key="fc-0002").validate()) is True
        assert len(guard) == 2

    def test_peek_does_not_register(self):
        guard = IdempotencyGuard()
        intent = make_intent(idempotency_key="fc-0001").validate()
        assert guard.blocks(intent) is False
        assert len(guard) == 0

    def test_empty_key_rejected_by_contract(self):
        with pytest.raises(IntentValidationError, match="idempotency_key"):
            make_intent(idempotency_key="").validate()


class TestOrderIntentContract:
    """P0-3: 7필드 JSON 계약 — 라운드트립·엄격 필드 매칭·값 경계."""

    def test_side_enum_values(self):
        assert {member.value for member in Side} == {"buy", "sell"}

    def test_json_roundtrip(self):
        intent = make_intent(side="sell", symbol="ETHUSDT").validate()
        restored = OrderIntent.from_json(intent.to_json())
        assert restored == intent

    def test_expires_at_z_suffix_accepted(self):
        make_intent(expires_at="2026-12-31T00:00:00Z").validate()

    def test_extra_field_rejected(self):
        payload = json.loads(make_intent().validate().to_json())
        payload["take_profit"] = 999
        with pytest.raises(IntentValidationError, match="intent_fields_mismatch"):
            OrderIntent.from_json(json.dumps(payload))

    def test_missing_field_rejected(self):
        payload = json.loads(make_intent().validate().to_json())
        del payload["max_slippage_bps"]
        with pytest.raises(IntentValidationError, match="intent_fields_mismatch"):
            OrderIntent.from_json(json.dumps(payload))

    def test_invalid_json_rejected(self):
        with pytest.raises(IntentValidationError, match="intent_json_invalid"):
            OrderIntent.from_json("not-json{")

    def test_invalid_side_rejected(self):
        with pytest.raises(IntentValidationError, match="side_invalid"):
            make_intent(side="long").validate()

    @pytest.mark.parametrize("bps", [0, -1, 501, 10000])
    def test_slippage_out_of_bounds_rejected(self, bps):
        with pytest.raises(IntentValidationError, match="slippage"):
            make_intent(max_slippage_bps=bps).validate()

    def test_slippage_upper_bound_allowed(self):
        make_intent(max_slippage_bps=500).validate()

    @pytest.mark.parametrize("notional", [0, -10.5])
    def test_non_positive_notional_rejected(self, notional):
        with pytest.raises(IntentValidationError, match="notional"):
            make_intent(notional_usd=notional).validate()

    def test_infinite_notional_rejected(self):
        with pytest.raises(IntentValidationError, match="notional"):
            make_intent(notional_usd=float("inf")).validate()

    def test_non_iso_expires_at_rejected(self):
        with pytest.raises(IntentValidationError, match="expires_at"):
            make_intent(expires_at="tomorrow").validate()

    def test_empty_strategy_id_rejected(self):
        with pytest.raises(IntentValidationError, match="strategy_id"):
            make_intent(strategy_id="").validate()
