"""Tests for the pre-registered v2 backtest: costs, wider barrier, v2 signals, causality, verdict gates."""
from __future__ import annotations

import json
import math
import random

import pytest

from scripts import backtest_runner_ideas_v2 as btv2
from strategies.proper_barrier import idea_backtest as ib
from strategies.proper_barrier import idea_backtest_v2 as v2

T0 = 1_609_459_200_000  # 2021-01-01 00:00 UTC
H = ib.HOUR_MS


def bars_from(closes, t0=T0):
    return [ib.Bar(t0 + k * H, c, c, c, c) for k, c in enumerate(closes)]


def walk(n, seed=1, sd=0.006):
    rng = random.Random(seed)
    p, out = 100.0, []
    for _ in range(n):
        p *= math.exp(rng.gauss(0, sd))
        out.append(p)
    return out


def spike_tape(n_bars: int, spike_at: int = 100, rate: float = 0.003) -> ib.FundingTape:
    """Flat 0.01% funding with one extreme settlement at settlement index ``spike_at``."""
    rates = [(T0 + k * 8 * H, 0.0001) for k in range(n_bars // 8)]
    rates[spike_at] = (rates[spike_at][0], rate)
    return ib.FundingTape(rates)


def test_cost_models_and_config_are_frozen():
    assert round(v2.TAKER_COSTS.round_trip * 1e4, 2) == 21.0
    assert round(v2.MAKER_COSTS.round_trip * 1e4, 2) == 8.0
    cfg = v2.v2_config(v2.TAKER_COSTS, warmup_days=200)
    assert (cfg.barrier_pct, cfg.max_hold_bars, cfg.warmup_days) == (0.035, 72, 200)
    assert v2.V2_VARIANTS == ("V2-1a", "V2-1b", "V2-1c", "V2-2a", "V2-2b", "V2-2c")
    assert round(v2.ALPHA / len(v2.V2_VARIANTS), 4) == 0.0083
    assert v2.settings()["maker_is_upper_bound"] is True


def test_wider_barrier_rejects_two_percent_and_times_out_at_72():
    cfg = v2.v2_config(v2.TAKER_COSTS)
    tape = ib.FundingTape([])
    # +2% is inside the +/-3.5% barrier; the +3.6% bar closes it
    bars = bars_from([100, 102.0, 102.5, 103.6])
    j, gross, _ = ib.simulate_one(bars, tape, 0, 1, cfg)
    assert j == 3 and gross == pytest.approx(0.036)
    # a +2% plateau never reaches 3.5%: exits at the 72-bar timeout
    plateau = bars_from([100] + [102.0] * 80)
    j, gross, _ = ib.simulate_one(plateau, tape, 0, 1, cfg)
    assert j == 72 and gross == pytest.approx(0.02)
    # one bar earlier there is still no exit
    assert ib.simulate_one(plateau[:72], tape, 0, 1, cfg) is None


def test_extreme_long_sides_use_only_the_extreme_window():
    n = 24 * 60
    closes = walk(n, seed=4)
    tape = spike_tape(n)
    cfg = v2.v2_config(v2.TAKER_COSTS, warmup_days=5)
    f = ib.build_features(bars_from(closes), tape, cfg)
    sides = v2.extreme_long_sides(f)
    assert set(sides) == {0, 1}  # long or flat, never short
    i = 100 * 8 - 1  # bar whose close is the settlement time
    assert f.funding_z[i] is not None and f.funding_z[i] >= 2
    assert sides[i] == 1
    assert all(s == 1 for s, z in zip(sides, f.funding_z) if v2.is_extreme(z))
    assert all(s == 0 for s, z in zip(sides, f.funding_z) if not v2.is_extreme(z))


def test_momentum_sides_follow_prior_24_bars():
    n = 24 * 60
    closes = [100.0] * n
    for k in range(n - 30, n):  # rising into the extreme bar
        closes[k] = 100.0 + (k - (n - 31)) * 0.1
    closes[100 * 8 - 1] = closes[100 * 8 - 2] + 1.0  # keep the spike bar inside the rise
    tape = spike_tape(n)
    cfg = v2.v2_config(v2.TAKER_COSTS, warmup_days=5)
    bars = bars_from(closes)
    f = ib.build_features(bars, tape, cfg)
    sides = v2.extreme_momentum_sides(bars, f)
    i = 100 * 8 - 1
    assert v2.is_extreme(f.funding_z[i])
    assert sides[i] == 1
    # a flat 24-bar window at an extreme yields no entry
    flat = bars_from([100.0] * n)
    f_flat = ib.build_features(flat, tape, cfg)
    assert v2.is_extreme(f_flat.funding_z[i])
    assert v2.extreme_momentum_sides(flat, f_flat)[i] == 0


def test_crowd_filter_and_extreme_gate():
    n = 24 * 40
    closes = walk(n, seed=9)
    tape = spike_tape(n)
    cfg = v2.v2_config(v2.TAKER_COSTS, warmup_days=5)
    f = ib.build_features(bars_from(closes), tape, cfg)
    kept = v2.model_skip_crowded(f)
    gated = v2.model_at_extremes(f)
    for i, (side, z) in enumerate(zip(f.model_side, f.funding_z)):
        crowded = z is not None and side * z >= v2.FUNDING_Z_CROWDED
        assert kept[i] == (0 if (side and crowded) else side)
        assert gated[i] == (side if v2.is_extreme(z) else 0)
    # a long into a strongly positive z is dropped, a short into it survives
    assert v2.model_skip_crowded(FakeFeatures([1, -1], [2.5, 2.5])) == [0, -1]
    assert v2.model_skip_crowded(FakeFeatures([1, -1], [None, None])) == [1, -1]


class FakeFeatures:
    """Minimal stand-in carrying only the fields the v2 signals read."""

    def __init__(self, model_side, funding_z):
        self.model_side = model_side
        self.funding_z = funding_z


def test_causality_changing_the_future_does_not_change_past_signals():
    n = 900
    closes = walk(n, seed=3)
    tape = spike_tape(n, spike_at=60)
    cfg_t = v2.v2_config(v2.TAKER_COSTS)
    cfg_m = v2.v2_config(v2.MAKER_COSTS)
    bars = bars_from(closes)
    sides = v2.build_v2_sides(bars, ib.build_features(bars, tape, cfg_t), ib.build_features(bars, tape, cfg_m))

    cut = 600
    changed = closes[:cut] + [c * 1.7 for c in closes[cut:]]
    bars2 = bars_from(changed)
    sides2 = v2.build_v2_sides(bars2, ib.build_features(bars2, tape, cfg_t),
                               ib.build_features(bars2, tape, cfg_m))
    for name in v2.V2_VARIANTS:
        assert sides[name][:cut] == sides2[name][:cut], name


def test_oos_trades_drop_entries_before_the_start():
    cfg = v2.v2_config(v2.TAKER_COSTS)
    tape = ib.FundingTape([])
    bars = bars_from([100, 101, 102, 103, 104, 105, 106])
    sides = [1, 1, 1, 1, 1, 1, 1]
    everything = v2.oos_trades("V2-2a", "S", bars, tape, sides, cfg, 0)
    assert len(everything) == 1  # one position, held to the end
    assert v2.oos_trades("V2-2a", "S", bars, tape, sides, cfg, 3) == []


def pool(trades, mean, p, years=("2022", "2023", "2024")):
    return {"trades": trades, "mean_net_bps": mean, "p_value": p, "t_stat": 0.0, "win_rate": 0.5,
            "total_return_pct": 0.0, "max_drawdown_pct": 0.0,
            "by_year": {y: {"trades": 10, "mean_net_bps": 5.0, "sum_net_pct": 0.5} for y in years}}


def test_verdict_gates_trade_count_significance_and_reference():
    spec = v2.SPEC_BY_NAME["V2-1a"]
    per = {"BTCUSDT": {"mean_net_bps": 4.0}, "ETHUSDT": {"mean_net_bps": 2.0}}
    assert btv2.v2_verdict(spec, pool(99, 50.0, 0.0001), per, None, None)["edge_after_costs"] is False
    good = btv2.v2_verdict(spec, pool(150, 10.0, 0.0001), per, None, None)
    assert good["edge_after_costs"] is True and good["worth_adding"] is True
    assert good["reference_mean_net_bps"] == v2.ROUND1_MODEL_BPS
    # significance gate is the Bonferroni one, not 0.05
    assert btv2.v2_verdict(spec, pool(150, 10.0, 0.01), per, None, None)["edge_after_costs"] is False
    # one losing symbol fails the verdict
    assert btv2.v2_verdict(spec, pool(150, 10.0, 0.0001), {"BTCUSDT": {"mean_net_bps": 4.0},
                                                          "ETHUSDT": {"mean_net_bps": -1.0}}, None,
                           None)["edge_after_costs"] is False
    # fewer than 60% positive years fails the verdict
    bad_years = pool(150, 10.0, 0.0001, years=("2022",))
    bad_years["by_year"] = {"2022": {"trades": 10, "mean_net_bps": -1.0, "sum_net_pct": -0.1},
                            "2023": {"trades": 10, "mean_net_bps": 1.0, "sum_net_pct": 0.1}}
    assert btv2.v2_verdict(spec, bad_years, per, None, None)["edge_after_costs"] is False
    # not beating the reference blocks "worth adding"
    ref = pool(400, 20.0, 0.0001)
    weaker = btv2.v2_verdict(spec, pool(150, 10.0, 0.0001), per, ref, None)
    assert weaker["beats_reference"] is False and weaker["worth_adding"] is False


def test_year_share_gate_counts_only_positive_years():
    spec = v2.SPEC_BY_NAME["V2-1a"]
    per = {"BTCUSDT": {"mean_net_bps": 4.0}, "ETHUSDT": {"mean_net_bps": 2.0}}
    mixed = pool(150, 10.0, 0.0001)
    mixed["by_year"] = {"2022": {"trades": 10, "mean_net_bps": 5.0, "sum_net_pct": 0.5},
                        "2023": {"trades": 10, "mean_net_bps": -5.0, "sum_net_pct": -0.5},
                        "2024": {"trades": 10, "mean_net_bps": 5.0, "sum_net_pct": 0.5}}
    v = btv2.v2_verdict(spec, mixed, per, None, None)
    assert v["positive_year_share"] == 0.67 and v["edge_after_costs"] is True


def test_synthetic_v2_report_runs_and_is_labelled(tmp_path):
    assert btv2.main(["--synthetic", "--synthetic-hours", "9000", "--out", str(tmp_path)]) == 0
    md = (tmp_path / "report.md").read_text()
    assert "SYNTHETIC PRICES" in md and "MAKER CAVEAT" in md and "UPPER BOUND" in md
    rep = json.loads((tmp_path / "report.json").read_text())
    assert rep["synthetic"] is True
    assert rep["prereg"] == "docs/RUNNER-IDEAS-PREREG-V2.md"
    for name in v2.V2_VARIANTS:
        assert "verdict" in rep["oos"][name]
        assert rep["oos"][name]["verdict"]["bonferroni_alpha"] == 0.0083
    # on a driftless random walk nothing may pass the pre-registered test
    assert not any(rep["oos"][name]["verdict"]["worth_adding"] for name in v2.V2_VARIANTS)
    assert set(rep["diagnostics"]["forward"]) == {"24", "72"}
