"""Tests for strategies/proper_barrier (Proper Betting x Symmetric Triple-Barrier)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from harness.models import OrderIntent, Side
from strategies.proper_barrier import (
    BarrierConfig,
    backtest_symmetric_barrier,
    effective_cost_edge,
    proper_bet_signal,
    propose_intent,
)


def test_proper_bet_signal_antisymmetry():
    for rule in ("brier", "log", "spherical"):
        pos = proper_bet_signal(0.65, 0.50, rule=rule)
        neg = proper_bet_signal(0.35, 0.50, rule=rule)
        assert pos > 0
        assert pytest.approx(pos, rel=1e-9) == -neg
        assert proper_bet_signal(0.50, 0.50, rule=rule) == 0.0


def test_no_bet_zone_rejects_below_cost_edge():
    cfg = BarrierConfig(
        barrier_pct=0.02,
        round_trip_fee_bps=11.0,
        slippage_bps=10.0,
        expected_funding_bps=3.0,
        safety_margin=1.2,
    )
    # total cost = 24 bps = 0.0024; breakeven edge = 0.0024 / 0.04 = 0.06; * 1.2 = 0.072
    assert pytest.approx(effective_cost_edge(cfg), rel=1e-6) == 0.072

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    # Edge 0.05 <= 0.072 -> No-Bet Zone
    assert propose_intent(0.55, cfg, idempotency_key="pb-001", now=now) is None
    assert propose_intent(0.45, cfg, idempotency_key="pb-002", now=now) is None


def test_propose_intent_returns_valid_order_intent_contract():
    cfg = BarrierConfig(symbol="BTCUSDT", max_notional_usd=100.0, rule="brier")
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    long_intent = propose_intent(0.70, cfg, idempotency_key="pb-long-1", now=now)
    assert isinstance(long_intent, OrderIntent)
    assert long_intent.side == Side.BUY
    assert long_intent.symbol == "BTCUSDT"
    # Brier: 2 * (0.70 - 0.50) = 0.40 -> $40.00
    assert long_intent.notional_usd == 40.0
    # Strict JSON round-trip contract
    assert OrderIntent.from_json(long_intent.to_json()) == long_intent

    short_intent = propose_intent(0.25, cfg, idempotency_key="pb-short-1", now=now)
    assert isinstance(short_intent, OrderIntent)
    assert short_intent.side == Side.SELL
    assert short_intent.notional_usd == 50.0


def test_backtest_symmetric_barrier_hits_tp_and_sl():
    cfg = BarrierConfig(
        barrier_pct=0.02,
        max_hold_bars=5,
        round_trip_fee_bps=10.0,
        slippage_bps=10.0,
        expected_funding_bps=0.0,
        safety_margin=1.0,
        max_notional_usd=100.0,
    )
    # Trade 1: enters at 100 (p=0.75 -> BUY $50), hits +2% at bar 2 (102.5) -> +$50*(0.02 - 0.002) = +$0.90
    # Trade 2: enters at 102 (p=0.25 -> SELL $50), price rises to 105 (hits -2% SL) -> -$50*(0.02 + 0.002) = -$1.10
    closes = [100.0, 101.0, 102.5, 102.0, 105.0, 104.0]
    p_ups = [0.75, 0.50, 0.50, 0.25, 0.50, 0.50]

    res = backtest_symmetric_barrier(closes, p_ups, cfg)
    assert res.total_trades == 2
    assert res.win_rate_pct == 50.0
    assert pytest.approx(res.total_pnl_usd, abs=0.02) == -0.20


def test_config_validation_rejects_invalid_params():
    with pytest.raises(ValueError):
        BarrierConfig(barrier_pct=0.0).validate()
    with pytest.raises(ValueError):
        BarrierConfig(safety_margin=0.8).validate()


def test_regime_aware_model_suppresses_counter_trend_and_applies_funding_tilt():
    import math
    from strategies.proper_barrier import predict_barrier_up_prob, validate_brier_edge

    # Strong uptrend -> regime="trend_up", should NOT short (p_up > 0.5)
    uptrend = [100.0 * (1.003 ** i) for i in range(60)]
    est_up = predict_barrier_up_prob(uptrend)
    assert est_up.regime == "trend_up"
    assert est_up.p_up > 0.5

    # Strong downtrend -> regime="trend_down", should NOT catch falling knife (p_up < 0.5)
    downtrend = [100.0 * (0.997 ** i) for i in range(60)]
    est_dn = predict_barrier_up_prob(downtrend)
    assert est_dn.regime == "trend_down"
    assert est_dn.p_up < 0.5

    # Extreme positive funding tilts p_up downward
    est_fr = predict_barrier_up_prob(uptrend, funding_rate=0.001)
    assert est_fr.funding_tilt < 0.0
    assert est_fr.p_up < est_up.p_up

    # Mean-reverting oscillating series should pass walk-forward Brier gate
    osc = [100.0 + math.sin(i * 0.55) * 3.0 for i in range(180)]
    report = validate_brier_edge(osc, barrier_pct=0.02, max_hold_bars=12)
    assert report.samples >= 10
    assert report.brier_gap > 0.0
    assert report.passed is True
