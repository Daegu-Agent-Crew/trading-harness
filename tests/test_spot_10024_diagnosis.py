"""P0 현물 10024 차단 원인 판별 테스트 — 읽기 전용 진단.

경계:
1) 응답 message 가 원인을 지목하면 최우선(증거 강도 순)
2) 수치 규칙 위반: 수량 하한·상한·step, 명목 하한, 가격 tick, 매수 잔고 부족
3) 지역 차단·API 권한·계정 모드 플래그
4) 근거가 없으면 UNKNOWN — 추측하지 않고 추가 수집 항목을 남긴다
5) 읽기 전용 보장: 송신·취소 API 부재, 입력 불변(frozen), 결과 read_only=True
6) 입력 계약: 비-USDT·비양수 명목·잘못된 side·규칙 심볼 불일치·다른 retCode
"""
import dataclasses

import pytest

from harness import diagnostics
from harness.diagnostics import (
    DiagnosticInputError,
    InstrumentRules,
    SpotOrderProbe,
    SpotRejectionCause,
    diagnose_spot_10024,
)


def rules(**overrides) -> InstrumentRules:
    base = dict(
        symbol="BTCUSDT",
        min_order_qty=0.001,
        qty_step=0.001,
        min_notional_usd=5.0,
        max_order_qty=100.0,
        tick_size=0.01,
    )
    base.update(overrides)
    return InstrumentRules(**base)


def probe(**overrides) -> SpotOrderProbe:
    base = dict(
        symbol="BTCUSDT",
        side="buy",
        notional_usd=100.0,
        qty=1.0,
        price=100.0,
        available_balance_usd=1000.0,
        market_tradable_in_region=True,
        api_key_spot_permission=True,
        account_mode="UNIFIED",
    )
    base.update(overrides)
    return SpotOrderProbe(**base)


def causes(diagnosis) -> list[SpotRejectionCause]:
    return [finding.cause for finding in diagnosis.findings]


class TestMessageFirst:
    @pytest.mark.parametrize(
        "message,expected",
        [
            ("Order quantity is below the minimum order quantity", SpotRejectionCause.QTY_BELOW_MINIMUM),
            ("qty not multiple of step size", SpotRejectionCause.QTY_NOT_ON_STEP),
            ("Order value under minimum notional", SpotRejectionCause.NOTIONAL_BELOW_MINIMUM),
            ("Insufficient balance for spot order", SpotRejectionCause.INSUFFICIENT_BALANCE),
            ("Trading is restricted in your region", SpotRejectionCause.REGULATORY_BLOCK),
            ("API key permission denied", SpotRejectionCause.API_PERMISSION_MISSING),
            ("price does not match tick size", SpotRejectionCause.PRICE_OUT_OF_RANGE),
        ],
    )
    def test_message_classified(self, message, expected):
        diagnosis = diagnose_spot_10024(probe(), message=message)
        assert diagnosis.primary_cause is expected
        assert diagnosis.findings[0].message_confirmed is True

    def test_message_outranks_structural(self):
        # 수치상 잔고 부족도 있지만 거래소가 규제 차단을 지목했다 — message 우선.
        diagnosis = diagnose_spot_10024(
            probe(available_balance_usd=1.0),
            rules(),
            message="spot trading is restricted in your region",
        )
        assert diagnosis.primary_cause is SpotRejectionCause.REGULATORY_BLOCK
        assert SpotRejectionCause.INSUFFICIENT_BALANCE in causes(diagnosis)
        assert diagnosis.findings[0].message_confirmed is True


class TestStructural:
    def test_clean_probe_is_unknown_with_collect_list(self):
        diagnosis = diagnose_spot_10024(probe(), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.UNKNOWN
        evidence = diagnosis.findings[0].evidence
        assert "no_rule_violation_detected" in evidence
        assert "response_message" in evidence

    def test_qty_below_minimum(self):
        diagnosis = diagnose_spot_10024(probe(qty=0.0005), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.QTY_BELOW_MINIMUM
        assert "min_order_qty" in diagnosis.findings[0].evidence

    def test_qty_above_maximum(self):
        diagnosis = diagnose_spot_10024(probe(qty=101.0), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.QTY_ABOVE_MAXIMUM

    def test_qty_off_step(self):
        diagnosis = diagnose_spot_10024(probe(qty=1.0005), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.QTY_NOT_ON_STEP
        assert "remainder" in diagnosis.findings[0].evidence

    def test_qty_on_step_is_clean(self):
        diagnosis = diagnose_spot_10024(probe(qty=1.003), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.UNKNOWN

    def test_notional_below_minimum(self):
        diagnosis = diagnose_spot_10024(probe(notional_usd=3.0), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.NOTIONAL_BELOW_MINIMUM

    def test_price_tick_violation(self):
        diagnosis = diagnose_spot_10024(probe(price=100.005), rules())
        assert SpotRejectionCause.PRICE_OUT_OF_RANGE in causes(diagnosis)

    def test_buy_insufficient_balance(self):
        diagnosis = diagnose_spot_10024(probe(available_balance_usd=50.0), rules())
        assert SpotRejectionCause.INSUFFICIENT_BALANCE in causes(diagnosis)

    def test_sell_balance_rule_not_applied_to_buy_only(self):
        diagnosis = diagnose_spot_10024(
            probe(side="sell", available_balance_usd=0.0), rules()
        )
        assert SpotRejectionCause.INSUFFICIENT_BALANCE not in causes(diagnosis)

    def test_region_flag(self):
        diagnosis = diagnose_spot_10024(probe(market_tradable_in_region=False), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.REGULATORY_BLOCK

    def test_api_permission_flag(self):
        diagnosis = diagnose_spot_10024(probe(api_key_spot_permission=False), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.API_PERMISSION_MISSING

    def test_classic_account_mode(self):
        diagnosis = diagnose_spot_10024(probe(account_mode="CLASSIC"), rules())
        assert diagnosis.primary_cause is SpotRejectionCause.ACCOUNT_MODE_MISMATCH

    def test_multiple_findings_are_deterministic(self):
        p = probe(qty=0.0005, notional_usd=3.0, market_tradable_in_region=False)
        first = diagnose_spot_10024(p, rules())
        second = diagnose_spot_10024(p, rules())
        assert causes(first) == causes(second)
        assert first.to_dict()["primary_cause"] == "REGULATORY_BLOCK"


class TestReadOnlyGuarantee:
    def test_module_has_no_order_mutating_api(self):
        for name in ("submit", "cancel_order", "place_order", "amend_order", "create_order"):
            assert not hasattr(diagnostics, name)

    def test_diagnosis_is_marked_read_only(self):
        diagnosis = diagnose_spot_10024(probe(), rules())
        assert diagnosis.read_only is True
        assert diagnosis.to_dict()["read_only"] is True

    def test_inputs_are_frozen(self):
        p = probe()
        with pytest.raises(dataclasses.FrozenInstanceError):
            p.notional_usd = 1.0  # type: ignore[misc]
        with pytest.raises(dataclasses.FrozenInstanceError):
            p.qty = 1.0  # type: ignore[misc]

    def test_summary_lists_primary_and_next(self):
        diagnosis = diagnose_spot_10024(
            probe(available_balance_usd=1.0),
            rules(),
            message="insufficient balance",
        )
        assert diagnosis.summary().startswith("INSUFFICIENT_BALANCE")


class TestInputContract:
    def test_wrong_error_code_rejected(self):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(), error_code=10006)

    def test_non_usdt_symbol_rejected(self):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(symbol="BTCUSD"))

    def test_non_positive_notional_rejected(self):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(notional_usd=0.0))

    def test_invalid_side_rejected(self):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(side="hold"))

    def test_rules_symbol_mismatch_rejected(self):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(), rules(symbol="ETHUSDT"))

    @pytest.mark.parametrize(
        "overrides",
        [
            {"min_order_qty": 0},
            {"qty_step": -0.1},
            {"min_notional_usd": 0},
            {"max_order_qty": 0.0001},  # max < min
            {"tick_size": 0},
        ],
    )
    def test_invalid_rules_rejected(self, overrides):
        with pytest.raises(DiagnosticInputError):
            diagnose_spot_10024(probe(), rules(**overrides))
