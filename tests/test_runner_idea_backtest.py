"""Offline tests for the runner-idea backtest: costs, funding, barriers, causality, parsers."""
from __future__ import annotations

import math
import random

import pytest

from scripts import backtest_runner_ideas as bt
from scripts.fetch_history import months, parse_binance_funding, parse_binance_klines
from strategies.proper_barrier import idea_backtest as ib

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


def test_funding_charge_sign_and_window():
    tape = ib.FundingTape([(T0 + 8 * H, 0.001), (T0 + 16 * H, -0.0005)])
    # long held over the +0.1% settlement pays it
    assert tape.charge(1, T0, T0 + 8 * H) == pytest.approx(-0.001)
    # entering exactly at the settlement does not pay it; leaving exactly at it does
    assert tape.charge(1, T0 + 8 * H, T0 + 9 * H) == 0.0
    assert tape.charge(-1, T0, T0 + 16 * H) == pytest.approx(0.001 - 0.0005)
    assert tape.last_rate(T0 + 8 * H - 1) == 0.0
    assert tape.last_rate(T0 + 10 * H) == 0.001


def test_barrier_exit_costs_and_timeout():
    cfg = ib.SimConfig(barrier_pct=0.02, max_hold_bars=5)
    tape = ib.FundingTape([])
    up = bars_from([100, 100.5, 101, 102.1, 99])
    j, gross, fund = ib.simulate_one(up, tape, 0, 1, cfg)
    assert j == 3 and gross == pytest.approx(0.021)
    flat = bars_from([100, 100.1, 100.2, 99.9, 100.3, 100.4, 50])
    j, gross, _ = ib.simulate_one(flat, tape, 0, -1, cfg)
    assert j == 5 and gross == pytest.approx(-0.004)
    trades = ib.run_sides("x", "S", up, tape, [1, 0, 0, 0, 0], cfg)
    assert len(trades) == 1
    t = trades[0]
    assert t.cost == pytest.approx(2 * (0.00055 + 0.0005))
    assert t.net == pytest.approx(t.gross - t.cost + t.funding)


def test_unfinished_trade_is_dropped():
    cfg = ib.SimConfig(max_hold_bars=50)
    assert ib.simulate_one(bars_from([100, 100.5, 101]), ib.FundingTape([]), 0, 1, cfg) is None


def test_model_path_is_causal():
    closes = walk(600, seed=3)
    tape = ib.FundingTape([(T0 + k * 8 * H, 0.0001) for k in range(80)])
    cfg = ib.SimConfig()
    a = ib.model_path(bars_from(closes), tape, cfg)
    changed = closes[:400] + [c * 1.5 for c in closes[400:]]
    b = ib.model_path(bars_from(changed), tape, cfg)
    for xs, ys in zip(a, b):
        assert xs[:400] == ys[:400]


def test_hour_drift_finds_planted_effect_and_is_causal():
    rng = random.Random(5)
    closes, p = [], 100.0
    n = 24 * 500
    for k in range(n):
        hour_of_open = k % 24
        drift = 0.003 if hour_of_open == 14 else 0.0
        p *= math.exp(drift - 0.003 / 24 + rng.gauss(0, 0.004))
        closes.append(p)
    bars = bars_from(closes)
    cfg = ib.SimConfig(warmup_days=200)
    f = ib.build_features(bars, ib.FundingTape([]), cfg)
    start = 24 * 200
    sides = ib.sides_hour_drift(f, cfg, start)
    assert all(s == 0 for s in sides[:start])
    # the bar that opens at 14:00 UTC is the one entered at the 13:xx bar's close
    assert all(sides[i] == 1 for i in range(start, n) if f.hour_next[i] == 14)
    trades = ib.run_sides("4a", "S", bars, ib.FundingTape([]), sides, cfg, hold=1)
    at14 = [t for t in trades if f.hour_next[t.entry_idx] == 14]
    assert len(at14) > 250 and sum(t.gross for t in at14) / len(at14) > 0.002
    # changing the future does not change earlier decisions
    later = closes[: n - 300] + [c * 0.5 for c in closes[n - 300:]]
    f2 = ib.build_features(bars_from(later), ib.FundingTape([]), cfg)
    assert ib.sides_hour_drift(f2, cfg, start)[: n - 300] == sides[: n - 300]


def test_logistic_recovers_direction():
    rng = random.Random(2)
    xs, ys = [], []
    for _ in range(800):
        x = rng.gauss(0, 1)
        xs.append([1.0, x])
        ys.append(1 if rng.random() < 1 / (1 + math.exp(-1.5 * x)) else 0)
    w = ib.fit_logistic(xs, ys, ridge=0.1)
    assert 1.0 < w[1] < 2.2 and abs(w[0]) < 0.3


def test_funding_contrarian_side_and_crowded_filter():
    n = 24 * 40
    closes = walk(n, seed=9)
    rates = [(T0 + k * 8 * H, 0.0001) for k in range(n // 8)]
    rates[100] = (rates[100][0], 0.003)  # one extreme positive settlement
    tape = ib.FundingTape(rates)
    cfg = ib.SimConfig(warmup_days=5)
    bars = bars_from(closes)
    f = ib.build_features(bars, tape, cfg)
    sides = ib.build_all_sides(bars, tape, f, cfg, 24 * 5)
    i = 100 * 8  # close time of bar 799 is the settlement time
    assert f.funding_z[i - 1] is not None and f.funding_z[i - 1] > 2
    assert sides["3a_funding_contrarian"][0][i - 1] == -1
    assert all(s <= 0 for k, s in enumerate(sides["3b_model_skip_crowded"][0]) if f.funding_z[k] and f.funding_z[k] > 2)


def test_binance_parsers_header_and_microseconds():
    text = "open_time,open,high,low,close,volume\n1609459200000,1,2,0.5,1.5,10\n"
    assert parse_binance_klines(text) == [(1609459200000, 1.0, 2.0, 0.5, 1.5)]
    micro = "1735689600000000,1,2,0.5,1.5,10,0,0,0,0,0,0\n"
    assert parse_binance_klines(micro)[0][0] == 1735689600000
    fund = "calc_time,funding_interval_hours,last_funding_rate\n1609459200004,8,0.0001\n"
    assert parse_binance_funding(fund) == [(1609459200004, 0.0001)]
    assert months("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]


def test_synthetic_report_runs_and_is_labelled(tmp_path, capsys):
    assert bt.main(["--synthetic", "--out", str(tmp_path)]) == 0
    md = (tmp_path / "report.md").read_text()
    assert "SYNTHETIC PRICES" in md
    import json
    rep = json.loads((tmp_path / "report.json").read_text())
    assert rep["synthetic"] is True
    for name in bt.IDEA_VARIANTS:
        assert "verdict" in rep["oos"][name]
    # on a driftless random walk nothing should pass the pre-registered test
    assert not any(rep["oos"][name]["verdict"]["worth_adding"] for name in bt.IDEA_VARIANTS)


def test_load_symbol_fills_gaps(tmp_path):
    (tmp_path / "X_1h.csv").write_text("ts,open,high,low,close\n"
                                       f"{T0},1,1,1,10\n{T0 + 3 * H},1,1,1,11\n")
    (tmp_path / "X_funding.csv").write_text(f"ts,rate\n{T0},0.0001\n")
    bars, tape, filled = bt.load_symbol(tmp_path, "X")
    assert [b.close for b in bars] == [10, 10, 10, 11] and filled == 2
    assert tape.last_rate(T0) == 0.0001
