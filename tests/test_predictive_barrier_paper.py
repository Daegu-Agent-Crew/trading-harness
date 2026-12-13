"""Offline tests for the predictive-processing barrier paper runner and its internal model."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from scripts.run_predictive_barrier_paper import ENGINE, PredictiveBook, main
from scripts.run_proper_barrier_paper import HOUR_MS, MarketFrame, PaperBook
from strategies.proper_barrier import BarrierConfig
from strategies.proper_barrier import predictive as pm
from strategies.proper_barrier.model import SignalEstimate, predict_barrier_up_prob

NOW = 1_800_000_000_000
ROOT = Path(__file__).resolve().parent.parent


RISING = tuple(100 * 1.003 ** i * (1 + 0.004 * (-1) ** i) for i in range(199))
FALLING = tuple(100 * 0.997 ** i * (1 + 0.004 * (-1) ** i) for i in range(199))


def sine_closes(offset: int = 0, n: int = 199) -> tuple[float, ...]:
    return tuple(100 + math.sin((i + offset) * 0.45) * 3 for i in range(n))


def frame(closes=None, *, at=NOW, mark=None, funding=0.0, quote_ms=None):
    closes = closes or sine_closes()
    last = closes[-1]
    mark = last if mark is None else mark
    return MarketFrame("BTCUSDT", at if quote_ms is None else quote_ms, at, closes,
                       mark * 0.9999, mark * 1.0001, mark, funding)


@pytest.fixture
def fixed_estimate(monkeypatch):
    """Force the base model's estimate so trading paths are deterministic."""
    value = {"p": 0.5}

    def fake(*_args, **_kwargs):
        return SignalEstimate(value["p"], "range", 0.0, 0.0, 0.0)

    monkeypatch.setattr(pm, "predict_barrier_up_prob", fake)
    return value


def book(tmp_path, *, notional=100, **pcfg):
    return PredictiveBook(tmp_path / "pred.db", BarrierConfig(max_notional_usd=notional), 1000,
                          pm.PredictiveConfig(**pcfg))


# ---------------------------------------------------------------- internal model

def test_prior_belief_reproduces_base_model_and_moderation_is_humbler():
    state = pm.ModelState.initial(pm.PredictiveConfig())
    closes = sine_closes()
    pred = pm.predict(state, closes, funding_rate=0.0004)
    base = predict_barrier_up_prob(closes, funding_rate=0.0004)
    assert pred.p_base == base.p_up
    assert pred.p_point == pytest.approx(base.p_up, abs=1e-5)
    # Averaging over weight uncertainty pulls the forecast toward 0.5.
    assert abs(pred.p_model - 0.5) < abs(pred.p_point - 0.5)
    assert pred.logit_sd > 0 and pred.p_sd > 0


def test_surprising_outcome_moves_belief_more_than_expected_one():
    x = (1.0, pm.logit(0.8), 0.0, 0.0, 0.0)
    expected, surprising = (pm.ModelState.initial(pm.PredictiveConfig()) for _ in range(2))
    a = pm.resolve(expected, x, 0.8, 0.8, 1)
    b = pm.resolve(surprising, x, 0.8, 0.8, 0)
    shift = lambda s: abs(s.weights[1] - 1.0)
    assert shift(surprising) > 3 * shift(expected)
    assert b.surprise_model > pm.LN2 > a.surprise_model
    assert all(q > 20 for q in surprising.precision[:2])  # evidence raised confidence
    assert surprising.resolved == 1


def test_confident_belief_moves_less_than_uncertain_one():
    x = (1.0, 0.5, 0.0, 0.0, 0.0)
    loose = pm.ModelState.initial(pm.PredictiveConfig(prior_precision=2.0))
    firm = pm.ModelState.initial(pm.PredictiveConfig(prior_precision=200.0))
    pm.resolve(loose, x, 0.5, 0.5, 1)
    pm.resolve(firm, x, 0.5, 0.5, 1)
    assert loose.weights[0] > 10 * firm.weights[0] > 0


def test_overlap_weight_discounts_update():
    x = (1.0, 0.0, 0.0, 0.0, 0.0)
    full, discounted = (pm.ModelState.initial(pm.PredictiveConfig()) for _ in range(2))
    pm.resolve(full, x, 0.5, 0.5, 1)
    pm.resolve(discounted, x, 0.5, 0.5, 1, weight=1 / 24)
    assert 0 < discounted.weights[0] < full.weights[0] / 10
    with pytest.raises(ValueError, match="weight_out_of_range"):
        pm.resolve(full, x, 0.5, 0.5, 1, weight=0)


def test_forgetting_relaxes_precision_faster_under_volatility_shock():
    cfg = pm.PredictiveConfig()
    calm, shocked = (pm.ModelState.initial(cfg) for _ in range(2))
    calm.precision = [120.0] * 5
    shocked.precision = [120.0] * 5
    shocked.z2_ewma = 3.0
    pm.forget(calm, cfg)
    pm.forget(shocked, cfg)
    assert 20 < shocked.precision[0] < calm.precision[0] < 120


def test_sensory_error_detects_unexpected_volatility():
    cfg = pm.PredictiveConfig()
    state = pm.ModelState.initial(cfg)
    quiet = [100 * math.exp(0.001 * ((-1) ** i)) for i in range(60)]
    assert pm.sensory_step(state, quiet, cfg) is None  # first bar only calibrates
    calm = pm.sensory_step(state, quiet + [quiet[-1] * math.exp(0.001)], cfg)
    assert abs(calm.z) < 1.5
    jumpy = quiet + [quiet[-1] * math.exp(0.001)]
    for k in range(6):
        jumpy.append(jumpy[-1] * math.exp(0.02 * (-1) ** k))
        err = pm.sensory_step(state, jumpy, cfg)
    assert err.surprise > calm.surprise
    assert pm.volatility_shock(state, cfg)


def test_barrier_label_matches_walk_forward_brier_labelling():
    assert pm.barrier_outcome(100, 102, 3, barrier_pct=0.02, max_hold_bars=24) == 1
    assert pm.barrier_outcome(100, 98, 3, barrier_pct=0.02, max_hold_bars=24) == 0
    assert pm.barrier_outcome(100, 101, 3, barrier_pct=0.02, max_hold_bars=24) is None
    assert pm.barrier_outcome(100, 100, 24, barrier_pct=0.02, max_hold_bars=24) == 1
    assert pm.barrier_outcome(100, 99.9, 24, barrier_pct=0.02, max_hold_bars=24) == 0


def _pred(p, sd):
    return pm.Prediction((1.0, 0.0, 0.0, 0.0, 0.0), 0.5, p, p, 0.0, sd, "range")


def test_free_energy_acts_only_when_edge_survives_ambiguity():
    cfg = pm.PredictiveConfig(min_resolved=5)
    state = pm.ModelState.initial(cfg)
    kw = dict(barrier_pct=0.02, friction_pct=0.0024)
    assert pm.decide(state, _pred(0.7, 0.01), cfg, **kw).reason == "model_still_learning"
    state.resolved = 5
    long = pm.decide(state, _pred(0.7, 0.01), cfg, **kw)
    assert long.action == "long" and long.g_long < 0 < long.g_short
    assert 0.5 < long.p_conservative < 0.7 and long.expected_return > 0
    unsure = pm.decide(state, _pred(0.7, 0.3), cfg, **kw)
    assert unsure.action == "flat" and unsure.reason == "ambiguity_exceeds_edge"
    short = pm.decide(state, _pred(0.3, 0.01), cfg, **kw)
    assert short.action == "short" and short.g_short < 0
    assert pm.decide(state, _pred(0.52, 0.0), cfg, **kw).reason == "no_edge_after_costs"
    state.z2_ewma = 20.0  # a surprising market inflates ambiguity
    assert pm.decide(state, _pred(0.7, 0.01), cfg, **kw).action == "flat"


def test_model_state_round_trip_and_rejects_corruption():
    state = pm.ModelState.initial(pm.PredictiveConfig())
    state.variance, state.resolved = 1e-4, 7
    assert pm.ModelState.from_dict(json.loads(json.dumps(state.to_dict()))) == state
    bad = state.to_dict()
    bad["precision"][0] = -1
    with pytest.raises(ValueError):
        pm.ModelState.from_dict(bad)


# ---------------------------------------------------------------- paper book

def test_warm_up_registers_forecasts_before_their_outcomes(tmp_path):
    b = book(tmp_path)
    result = b.tick(frame(), NOW)
    assert result["mode"] == "PUBLIC_PAPER_ONLY" and result["engine"] == ENGINE
    assert result["learning"]["bars_processed"] == 199 - 50
    assert result["resolved_total"] > 50
    rows = b.db.execute("SELECT * FROM predictions WHERE status='RESOLVED'").fetchall()
    closes = sine_closes()
    for row in rows:
        assert row["resolved_bar_ms"] > row["bar_ms"]  # never settled by its own bar
        k = 198 - (NOW - row["bar_ms"]) // HOUR_MS
        assert row["entry_close"] == closes[k]
    live = b.db.execute("SELECT * FROM predictions WHERE bar_ms=?", (NOW,)).fetchone()
    assert live["status"] == "PENDING" and live["source"] == "live"
    replay_decisions = {r[0] for r in b.db.execute("SELECT decision FROM predictions WHERE source='replay'")}
    assert replay_decisions == {"replay"}  # history is learned from, never traded


def test_restart_does_not_relearn_same_bar(tmp_path):
    b = book(tmp_path)
    b.tick(frame(), NOW)
    before = b.model_state()
    again = b.tick(frame(), NOW + 30_000)
    assert again["learning"]["bars_processed"] == 0
    assert again["reason"] == "bar_already_evaluated"
    b.db.close()
    b = book(tmp_path)
    assert b.tick(frame(), NOW + 60_000)["learning"]["bars_processed"] == 0
    assert b.model_state() == before


def test_next_bar_scores_sensory_error_and_learns_once(tmp_path):
    b = book(tmp_path)
    b.tick(frame(), NOW)
    nxt = b.tick(frame(sine_closes(1), at=NOW + HOUR_MS), NOW + HOUR_MS)
    assert nxt["learning"]["bars_processed"] == 1
    assert nxt["sensory"]["predicted_sd"] > 0 and math.isfinite(nxt["sensory"]["surprise"])
    assert b.db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 150


def test_model_learns_bias_the_base_model_misses(tmp_path, fixed_estimate):
    b = book(tmp_path)
    result = b.tick(frame(RISING), NOW)
    assert result["weights"]["bias"] > 0.3
    assert result["p_model"] > 0.55 > result["p_base"]
    assert result["rolling_surprise_model"] < result["rolling_surprise_base"]
    assert result["model_beats_base"] is True


def test_opens_long_only_on_fresh_forecast_and_records_expected_pnl(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    b = book(tmp_path, min_resolved=0)
    opened = b.tick(frame(RISING), NOW)
    assert opened["action"] == "OPEN" and opened["decision"] == "long"
    assert opened["g_long"] < 0 and opened["open_side"] == "buy"
    trade = b.db.execute("SELECT * FROM trades").fetchone()
    assert 5 <= trade["notional"] <= 100 and trade["expected_net_pnl"] > 0
    stop = b.tick(frame(RISING, mark=RISING[-1] * 0.97), NOW + 60_000)
    assert stop["action"] == "CLOSE" and stop["reason"] == "stop_loss_mark"
    closed = b.db.execute("SELECT * FROM trades").fetchone()
    assert closed["pnl_error"] == pytest.approx(closed["net_pnl"] - closed["expected_net_pnl"])
    # Same bar: no re-entry on a stale forecast.
    assert b.tick(frame(RISING, quote_ms=NOW + 90_000), NOW + 90_000)["action"] == "WAIT"
    assert b.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def test_opens_short_when_belief_points_down(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.2
    b = book(tmp_path, min_resolved=0)
    result = b.tick(frame(FALLING), NOW)
    assert result["action"] == "OPEN" and result["open_side"] == "sell"
    adverse = b.tick(frame(FALLING, mark=FALLING[-1] * 1.03), NOW + 60_000)
    assert adverse["reason"] == "stop_loss_mark" and adverse["realized_est_usd"] < 0


def test_waits_while_model_is_still_learning(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    result = book(tmp_path, min_resolved=10_000).tick(frame(), NOW)
    assert result["action"] == "WAIT" and result["reason"] == "model_still_learning"


def test_drawdown_latches_halt(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    b = PredictiveBook(tmp_path / "pred.db", BarrierConfig(max_notional_usd=200), 1000,
                       pm.PredictiveConfig(min_resolved=0))
    assert b.tick(frame(RISING), NOW)["action"] == "OPEN"
    result = b.tick(frame(RISING, mark=10), NOW + 1)
    assert result["halted"] is True and result["open"] is False
    with pytest.raises(RuntimeError, match="paper_book_halted"):
        b.tick(frame(RISING), NOW + 2)


def test_stale_quote_leaves_model_and_book_untouched(tmp_path):
    b = book(tmp_path)
    with pytest.raises(ValueError, match="stale_quote"):
        b.tick(frame(quote_ms=NOW - 61_000), NOW)
    assert b.db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
    assert b.model_state().resolved == 0


def test_gap_longer_than_feed_voids_unsettleable_forecasts(tmp_path):
    b = book(tmp_path)
    b.tick(frame(), NOW)
    pending = b.db.execute("SELECT COUNT(*) FROM predictions WHERE status='PENDING'").fetchone()[0]
    later = NOW + 300 * HOUR_MS
    result = b.tick(frame(sine_closes(300), at=later), later)
    assert result["learning"]["gap"] is True
    assert result["learning"]["voided"] == pending > 0


def test_refuses_existing_paper_runner_db_and_config_changes(tmp_path):
    shared = tmp_path / "shared.db"
    PaperBook(shared, BarrierConfig(), 1000).db.close()
    with pytest.raises(ValueError, match="db_belongs_to_other_runner"):
        PredictiveBook(shared, BarrierConfig(), 1000)
    path = tmp_path / "pred.db"
    PredictiveBook(path, BarrierConfig(), 1000).db.close()
    with pytest.raises(ValueError, match="config_changed"):
        PredictiveBook(path, BarrierConfig(), 1000, pm.PredictiveConfig(ambiguity_k=2.0))
    with pytest.raises(ValueError, match="max_notional_exceeds_symbol_cap"):
        PredictiveBook(tmp_path / "x.db", BarrierConfig(max_notional_usd=300), 1000)


def test_tick_never_uses_network_or_order_paths(tmp_path, monkeypatch):
    from scripts import run_proper_barrier_paper as base_mod

    def boom(*_args, **_kwargs):
        raise AssertionError("network used during tick")

    monkeypatch.setattr(base_mod.urllib.request, "urlopen", boom)
    book(tmp_path).tick(frame(), NOW)
    source = (ROOT / "scripts/run_predictive_barrier_paper.py").read_text()
    source += (ROOT / "strategies/proper_barrier/predictive.py").read_text()
    for forbidden in ("harness.bybit", "submit_order", "BYBIT_API", "api_key", "DirectionalEngine", "os.environ"):
        assert forbidden not in source


def test_main_once_writes_jsonl(tmp_path, monkeypatch, capsys):
    from scripts import run_predictive_barrier_paper as mod
    monkeypatch.setattr(mod, "fetch_frame", lambda symbol, now_ms: frame(at=now_ms))
    log = tmp_path / "pred.jsonl"
    assert main(["--once", "--db", str(tmp_path / "p.db"), "--log", str(log)]) == 0
    record = json.loads(log.read_text().splitlines()[-1])
    assert record["mode"] == "PUBLIC_PAPER_ONLY" and record["engine"] == ENGINE
    assert 0 < record["p_model"] < 1
