"""Offline tests for the alpha-decay watch, regime gate, walk-forward re-validation and
kill switches around the predictive barrier paper runner."""
from __future__ import annotations

import json
import math
from dataclasses import fields

import pytest

from scripts.run_predictive_barrier_paper import PredictiveBook, main
from scripts.run_proper_barrier_paper import HOUR_MS, MarketFrame
from strategies.proper_barrier import BarrierConfig
from strategies.proper_barrier import controls as ct
from strategies.proper_barrier import predictive as pm
from strategies.proper_barrier import revalidate as rv
from strategies.proper_barrier.model import SignalEstimate

NOW = 1_800_000_000_000  # 2027-01-15 08:00 UTC
RISING = tuple(100 * 1.003 ** i * (1 + 0.004 * (-1) ** i) for i in range(199))
FALLING = tuple(100 * 0.997 ** i * (1 + 0.004 * (-1) ** i) for i in range(199))
SINE = tuple(100 + math.sin(i * 0.45) * 3 for i in range(199))
QUIET_WATCH = ct.ControlConfig(watch_pause_t=-99.5, watch_resume_t=-99.0)  # isolates the other gates
KILL_ONLY = dict(watch_pause_t=-99.5, watch_resume_t=-99.0, regime_block_t=-99.5)  # only kill switches block


def frame(closes=SINE, *, at=NOW, mark=None):
    mark = closes[-1] if mark is None else mark
    return MarketFrame("BTCUSDT", at, at, closes, mark * 0.9999, mark * 1.0001, mark, 0.0)


@pytest.fixture
def fixed_estimate(monkeypatch):
    """Force the base model's estimate (and regime) everywhere, replays included."""
    value = {"p": 0.5, "regime": "range"}

    def fake(*_args, **_kwargs):
        return SignalEstimate(value["p"], value["regime"], 0.0, 0.0, 0.0)

    monkeypatch.setattr(pm, "predict_barrier_up_prob", fake)
    monkeypatch.setattr(rv, "predict_barrier_up_prob", fake)
    return value


def book(tmp_path, *, notional=100, ccfg=None, rcfg=None, **pcfg):
    return PredictiveBook(tmp_path / "g.db", BarrierConfig(max_notional_usd=notional), 1000,
                          pm.PredictiveConfig(**pcfg), ccfg, rcfg or rv.RevalidationConfig(enabled=False))


# ------------------------------------------------------------ alpha-decay watch

def _rows(n, outcome, p_model, p_base):
    return [(outcome, p_model, p_base)] * n


def _noisy(n, p_model, p_base):
    """Alternating outcomes so every comparison has spread and a finite t."""
    return [(i % 2, p_model if i % 2 else 1 - p_model, p_base) for i in range(n)]


def test_brier_window_tests_each_reference_on_its_own():
    w = ct.brier_window(_rows(10, 1, 0.7, 0.9))
    assert w.model == pytest.approx(0.09) and w.base == pytest.approx(0.01)
    assert w.skill_vs_coin == pytest.approx(0.16) and w.skill_vs_base == pytest.approx(-0.08)
    assert w.t_vs_coin == ct.T_CAP and w.t_vs_base == -ct.T_CAP  # no spread -> capped, finite
    assert w.worst_t == -ct.T_CAP
    assert ct.brier_window([]) is None


def test_brier_window_does_not_judge_against_the_luckier_reference():
    # Model beats a coin and the base on every forecast, but the old min(base, coin) bar
    # would have compared it with whichever happened to score better.
    w = ct.brier_window(_noisy(40, 0.6, 0.5))
    assert w.skill_vs_coin > 0 and w.skill_vs_base > 0 and w.worst_t > 0


def test_paired_t_widens_for_overlapping_labels_and_stays_finite():
    rows = [(1, 0.6, 0.5)] * 20 + [(0, 0.6, 0.5)] * 20
    one = ct.brier_window(rows, overlap=1.0).t_vs_coin
    four = ct.brier_window(rows, overlap=4.0).t_vs_coin
    assert one < 0 and four == pytest.approx(one / 2, rel=1e-3)
    assert ct.brier_window([(1, 0.6, 0.5)], overlap=4.0).t_vs_coin == 0.0  # one sample says nothing
    assert json.dumps(ct.brier_window(_rows(5, 1, 0.1, 0.5)).__dict__)  # JSON-safe even at the cap


def test_alpha_watch_pauses_only_on_significant_decay_with_hysteresis():
    cfg = ct.ControlConfig(watch_min_samples=5, watch_pause_t=-2.0, watch_resume_t=-1.0)
    clearly_worse = ct.brier_window(_noisy(40, 0.3, 0.5))  # wrong side every time
    def at(t):  # a window whose worst t is exactly t
        return ct.BrierWindow(40, 0.25, 0.25, 0.0, 0.0, t, 5.0)
    v = ct.alpha_watch(clearly_worse, False, cfg)
    assert v.paused and v.changed and v.reason == "alpha_decay_pause"
    assert not ct.alpha_watch(at(-1.5), False, cfg).paused  # noise around a coin is not decay
    v = ct.alpha_watch(at(-1.5), True, cfg)
    assert v.paused and not v.changed  # hysteresis: stays paused between the two bars
    v = ct.alpha_watch(at(-0.9), True, cfg)
    assert not v.paused and v.changed and v.reason == "alpha_recovered"
    # Without enough live samples there is nothing to judge: never paused.
    few = ct.brier_window(_rows(3, 1, 0.1, 0.5))
    assert ct.alpha_watch(few, False, cfg).paused is False
    v = ct.alpha_watch(few, True, cfg)
    assert v.paused is False and v.changed is True
    assert ct.alpha_watch(None, True, cfg).paused is False


def test_regime_gate_needs_samples_and_significant_loss():
    cfg = ct.ControlConfig(regime_min_samples=20)
    assert not ct.regime_blocked(ct.brier_window(_noisy(19, 0.3, 0.5)), cfg)
    assert ct.regime_blocked(ct.brier_window(_noisy(20, 0.3, 0.5)), cfg)
    assert not ct.regime_blocked(ct.brier_window(_noisy(20, 0.6, 0.5)), cfg)
    assert not ct.regime_blocked(ct.BrierWindow(20, 0.26, 0.25, -0.01, -0.01, -1.5, -1.5), cfg)
    assert not ct.regime_blocked(None, cfg)


def test_control_config_rejects_t_thresholds_that_cannot_work():
    for bad in (dict(watch_pause_t=0.5), dict(watch_resume_t=-3.0), dict(regime_block_t=float("nan")),
                dict(watch_overlap=0.5)):
        with pytest.raises(ValueError):
            ct.ControlConfig(**bad).validate()


# --------------------------------------------------------------- kill switches

def test_loss_streak_cooldown_expires_and_win_resets():
    cfg = ct.ControlConfig(max_consecutive_losses=3, loss_streak_cooldown_bars=24)
    assert ct.loss_streak([-1, -2, -3, 5, -1]) == 3
    assert ct.loss_streak([2, -1, -1]) == 0
    assert ct.loss_streak_blocked(3, NOW, NOW + 23 * HOUR_MS, cfg)
    assert not ct.loss_streak_blocked(3, NOW, NOW + 24 * HOUR_MS, cfg)
    assert not ct.loss_streak_blocked(2, NOW, NOW + 1, cfg)
    assert not ct.loss_streak_blocked(3, None, NOW, cfg)


def test_daily_loss_boundary_inclusive_and_day_turns_at_utc_midnight():
    cfg = ct.ControlConfig(daily_loss_limit_pct=0.02)
    assert ct.daily_loss_breached(980.0, 1000.0, 1000.0, cfg)  # exactly -2%
    assert not ct.daily_loss_breached(980.01, 1000.0, 1000.0, cfg)
    with pytest.raises(ValueError):
        ct.daily_loss_breached(float("nan"), 1000.0, 1000.0, cfg)
    midnight = 1_800_057_600_000  # 2027-01-16 00:00 UTC = 09:00 KST
    assert ct.utc_day(midnight - 1) == "2027-01-15" and ct.utc_day(midnight) == "2027-01-16"


def test_control_config_rejects_limits_that_would_never_bite():
    with pytest.raises(ValueError, match="daily_loss_limit_pct_out_of_range"):
        ct.ControlConfig(daily_loss_limit_pct=0.05).validate()
    with pytest.raises(ValueError, match="loss_streak_settings_invalid"):
        ct.ControlConfig(max_consecutive_losses=0).validate()
    with pytest.raises(ValueError):
        ct.ControlConfig(watch_min_samples=99, watch_window=50).validate()


def test_revalidation_can_never_touch_guardrails():
    tunable = set(rv.TUNABLE)
    assert tunable <= {f.name for f in fields(pm.PredictiveConfig)}
    assert not tunable & {f.name for f in fields(ct.ControlConfig)}
    base = pm.PredictiveConfig()
    for cand in rv.candidate_configs(base, rv.RevalidationConfig()):
        changed = {f.name for f in fields(pm.PredictiveConfig) if getattr(cand, f.name) != getattr(base, f.name)}
        assert changed <= tunable


# ------------------------------------------------------------ regime belief

def test_regime_offset_learns_only_the_regime_that_was_wrong():
    cfg = pm.PredictiveConfig()
    state = pm.ModelState.initial(cfg)
    x = (1.0, 0.0, 0.0, 0.0, 0.0)
    for _ in range(10):
        pm.resolve(state, x, 0.5, 0.5, 1, regime="trend_up")
    assert state.regime_offset["trend_up"] > 0
    assert state.regime_offset["range"] == 0 and state.regime_offset["trend_down"] == 0
    up = pm.predict_from_estimate(state, SignalEstimate(0.5, "trend_up", 0, 0, 0))
    flat = pm.predict_from_estimate(state, SignalEstimate(0.5, "range", 0, 0, 0))
    assert up.p_point > flat.p_point > 0.5  # shared bias moved too, the regime offset adds to it
    # The offset starts with a stronger prior than the shared weights.
    assert cfg.regime_prior_precision > cfg.prior_precision


def test_state_saved_before_regime_offsets_loads_neutral():
    state = pm.ModelState.initial(pm.PredictiveConfig())
    old = state.to_dict()
    del old["regime_offset"], old["regime_precision"]
    loaded = pm.ModelState.from_dict(old)
    assert loaded.regime_offset == {r: 0.0 for r in pm.REGIMES}
    assert pm.predict(loaded, SINE).p_model == pm.predict(state, SINE).p_model


# --------------------------------------------------------------- re-validation

def _rcfg(**kw):
    return rv.RevalidationConfig(**{**dict(min_history=150, folds=3, step=1, min_fold_samples=5), **kw})


def test_replay_matches_runner_warm_up(tmp_path):
    b = book(tmp_path)
    b.tick(frame(), NOW)
    live = b.model_state()
    rep = rv.replay(SINE, pm.PredictiveConfig(), rv.precompute_estimates(SINE, 48), barrier_pct=0.02,
                    max_hold_bars=24)
    assert rep.state.weights == pytest.approx(live.weights)
    assert rep.state.regime_offset == pytest.approx(live.regime_offset)
    assert rep.state.resolved == live.resolved


def test_revalidation_waits_for_history():
    report, state, cfg = rv.revalidate(SINE[:100], pm.PredictiveConfig(), _rcfg(), barrier_pct=0.02,
                                       max_hold_bars=24)
    assert report.status == "insufficient_history" and state is None and cfg is None


def test_revalidation_swaps_only_when_retuning_wins_out_of_sample(fixed_estimate):
    report, state, cfg = rv.revalidate(RISING, pm.PredictiveConfig(), _rcfg(), barrier_pct=0.02,
                                       max_hold_bars=24)
    assert report.status == "swap" and report.reason == "passed_walk_forward"
    assert report.oos_select < report.oos_current
    assert report.last_fold_chosen < report.last_fold_reference
    assert cfg.prior_precision != 20.0 or cfg.forget_calm != 0.995
    assert state.resolved > 0 and state.weights[0] > 0  # replayed state learned the drift


def test_revalidation_keeps_settings_when_nothing_beats_the_reference(fixed_estimate):
    report, state, cfg = rv.revalidate(SINE, pm.PredictiveConfig(), _rcfg(), barrier_pct=0.02,
                                       max_hold_bars=24)
    assert report.status == "keep" and state is None and cfg is None


def test_candidate_grid_skips_settings_that_break_the_model():
    cands = rv.candidate_configs(pm.PredictiveConfig(forget_shock=0.995), rv.RevalidationConfig())
    assert all(c.forget_calm >= c.forget_shock for c in cands)
    assert len(cands) == 3 * 2  # grid without forget_calm 0.99; the current setting is already in it


# ----------------------------------------------------------------- paper book

def _as_live_and_wrong(b):
    """Rewrite the resolved warm-up forecasts as confident, wrong *live* forecasts.

    The online model corrects itself too fast on a toy series to decay for real, so the
    test plants the evidence the gates are meant to react to."""
    b.db.execute("UPDATE predictions SET source='live', p_model=CASE outcome WHEN 1 THEN 0.2 ELSE 0.8 END "
                 "WHERE status='RESOLVED'")
    b.db.commit()


def test_cold_start_does_not_judge_warm_up_replays(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8  # constantly wrong on a sine wave
    b = book(tmp_path, min_resolved=0, ccfg=ct.ControlConfig(regime_block_t=-99.5))
    first = b.tick(frame(), NOW)
    assert first["reason"] != "alpha_decay_pause" and first["controls"]["alpha_paused"] is False
    assert first["controls"]["watch_n"] == 0
    assert b.db.execute("SELECT COUNT(*) FROM predictions WHERE source!='live' AND status='RESOLVED'").fetchone()[0] > 30


def test_alpha_pause_blocks_entries_but_learning_continues(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8  # constantly wrong on a sine wave
    b = book(tmp_path, min_resolved=0, ccfg=ct.ControlConfig(regime_block_t=-99.5))
    b.tick(frame(), NOW)
    _as_live_and_wrong(b)
    at = NOW + HOUR_MS
    paused = b.tick(frame(SINE[1:] + (SINE[0],), at=at), at)
    assert paused["action"] == "WAIT" and paused["reason"] == "alpha_decay_pause"
    assert paused["controls"]["alpha_paused"] is True and paused["controls"]["watch_t_vs_coin"] < -2
    assert paused["learning"]["bars_processed"] == 1
    trades_before = b.db.execute("SELECT COUNT(*) FROM trades WHERE entry_ms>=?", (at,)).fetchone()[0]
    assert trades_before == 0
    decided = b.db.execute("SELECT decision FROM predictions WHERE bar_ms=?", (at,)).fetchone()[0]
    assert decided == "alpha_decay_pause"


def test_regime_sit_out_blocks_losing_regime(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    b = book(tmp_path, min_resolved=0, ccfg=QUIET_WATCH)
    assert b.tick(frame(), NOW)["controls"]["regime_blocked"] is False  # replays are not judged
    _as_live_and_wrong(b)
    at = NOW + HOUR_MS
    result = b.tick(frame(SINE[1:] + (SINE[0],), at=at), at)
    assert result["reason"] == "regime_sit_out:range" and result["controls"]["regime_worst_t"] < -2
    assert result["controls"]["regime_blocked"] is True and result["action"] == "WAIT"


def test_losing_streak_freezes_entries_for_cooldown(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    b = book(tmp_path, min_resolved=0, ccfg=ct.ControlConfig(**KILL_ONLY))
    for k in range(3):
        at = NOW + k * HOUR_MS
        assert b.tick(frame(RISING, at=at), at)["action"] == "OPEN"
        stop = b.tick(frame(RISING, at=at, mark=RISING[-1] * 0.97), at + 60_000)
        assert stop["reason"] == "stop_loss_mark"
    frozen = b.tick(frame(RISING, at=NOW + 3 * HOUR_MS), NOW + 3 * HOUR_MS)
    assert frozen["reason"] == "loss_streak_cooldown" and frozen["controls"]["loss_streak"] == 3
    later = NOW + 27 * HOUR_MS  # 24 h after the third loss
    assert b.tick(frame(RISING, at=later), later)["action"] == "OPEN"


def test_daily_loss_limit_closes_and_freezes_until_next_utc_day(tmp_path, fixed_estimate):
    fixed_estimate["p"] = 0.8
    b = book(tmp_path, notional=200, min_resolved=0, ccfg=ct.ControlConfig(daily_loss_limit_pct=0.002, **KILL_ONLY))
    assert b.tick(frame(RISING), NOW)["action"] == "OPEN"
    hit = b.tick(frame(RISING, mark=RISING[-1] * 0.984), NOW + 60_000)  # inside the 2% stop
    assert hit["action"] == "CLOSE" and hit["reason"] == "daily_loss_limit"
    assert hit["day"]["pnl_today_usd"] <= -2.0 and hit["open"] is False
    same_day = NOW + HOUR_MS
    blocked = b.tick(frame(RISING, at=same_day), same_day)
    assert blocked["reason"] == "daily_loss_limit" and blocked["controls"]["daily_loss_tripped"] is True
    next_day = 1_800_057_600_000 + HOUR_MS  # 01:00 UTC the next day
    assert b.tick(frame(RISING, at=next_day), next_day)["action"] == "OPEN"
    assert b.halted() is False  # a daily stop is not the 5% halt


def test_runner_revalidation_swaps_settings_and_keeps_guardrails(tmp_path, fixed_estimate):
    ccfg = ct.ControlConfig(max_consecutive_losses=2)
    b = book(tmp_path, ccfg=ccfg, rcfg=_rcfg(every_bars=24))
    result = b.tick(frame(RISING), NOW)
    assert result["revalidation"]["status"] == "swap"
    assert result["active_params"] != rv.params_of(pm.PredictiveConfig())
    assert b.active_pcfg().ambiguity_k == pm.PredictiveConfig().ambiguity_k
    assert b.ccfg == ccfg
    row = b.db.execute("SELECT status, report FROM revalidations").fetchone()
    assert row["status"] == "swap" and json.loads(row["report"])["oos_select"] < json.loads(row["report"])["oos_current"]
    # Not due again until 24 bars later; the swapped settings keep learning live bars.
    nxt = b.tick(frame(RISING, at=NOW + HOUR_MS), NOW + HOUR_MS)
    assert nxt["revalidation"]["status"] == "not_due" and nxt["learning"]["bars_processed"] == 1
    assert nxt["active_params"] == result["active_params"]


def test_bars_are_stored_and_history_is_the_newest_contiguous_run(tmp_path):
    b = book(tmp_path)
    b.tick(frame(), NOW)
    assert b.stored_history() == list(SINE)
    later = NOW + 300 * HOUR_MS  # gap longer than the feed window
    b.tick(frame(SINE, at=later), later)
    assert b.stored_history() == list(SINE)  # older run is not stitched on


def test_book_made_before_guardrails_upgrades_in_place(tmp_path):
    path = tmp_path / "old.db"
    b = PredictiveBook(path, BarrierConfig(), 1000)
    b.tick(frame(), NOW)
    cfg = json.loads(b.db.execute("SELECT cfg FROM config").fetchone()[0])
    del cfg["controls"], cfg["revalidation"], cfg["predictive"]["regime_prior_precision"]
    state = json.loads(b.db.execute("SELECT state FROM model").fetchone()[0])
    del state["regime_offset"], state["regime_precision"]
    b.db.execute("UPDATE config SET cfg=?", (json.dumps(cfg, sort_keys=True),))
    b.db.execute("UPDATE model SET state=?", (json.dumps(state),))
    b.db.commit()
    b.db.close()
    upgraded = PredictiveBook(path, BarrierConfig(), 1000)
    assert upgraded.upgraded is True
    assert upgraded.tick(frame(SINE[1:] + (SINE[0],), at=NOW + HOUR_MS), NOW + HOUR_MS)["learning"]["bars_processed"] == 1
    upgraded.db.close()
    with pytest.raises(ValueError, match="config_changed"):
        PredictiveBook(path, BarrierConfig(), 1000, ccfg=ct.ControlConfig(max_consecutive_losses=5))


def test_book_from_the_first_watch_upgrades_and_drops_its_stale_pause(tmp_path):
    path = tmp_path / "v1.db"
    b = PredictiveBook(path, BarrierConfig(), 1000)
    b.tick(frame(), NOW)
    cfg = json.loads(b.db.execute("SELECT cfg FROM config").fetchone()[0])
    for key in ("watch_pause_t", "watch_resume_t", "watch_overlap", "regime_block_t"):
        del cfg["controls"][key]
    cfg["controls"].update(ct.LEGACY_V1_DEFAULTS)
    b.db.execute("UPDATE config SET cfg=?", (json.dumps(cfg, sort_keys=True),))
    b.db.execute("INSERT OR REPLACE INTO controls VALUES (?,?)", ("BTCUSDT", json.dumps({"alpha_paused": True, "changed_bar_ms": NOW})))
    b.db.commit()
    b.db.close()
    upgraded = PredictiveBook(path, BarrierConfig(), 1000)
    assert upgraded.upgraded is True
    at = NOW + HOUR_MS
    result = upgraded.tick(frame(SINE[1:] + (SINE[0],), at=at), at)
    assert result["controls"]["alpha_paused"] is False  # judged on warm-up replays, so released
    upgraded.db.close()
    # A v1 book whose margins were changed by hand is a different experiment: new DB.
    cfg["controls"]["watch_resume_margin"] = 0.01
    old = PredictiveBook(tmp_path / "v1b.db", BarrierConfig(), 1000)
    old.db.execute("UPDATE config SET cfg=?", (json.dumps(cfg, sort_keys=True),))
    old.db.commit()
    old.db.close()
    with pytest.raises(ValueError, match="config_changed"):
        PredictiveBook(tmp_path / "v1b.db", BarrierConfig(), 1000)


def test_main_passes_guardrail_flags(tmp_path, monkeypatch):
    from scripts import run_predictive_barrier_paper as mod
    monkeypatch.setattr(mod, "fetch_frame", lambda symbol, now_ms: frame(at=now_ms))
    log = tmp_path / "g.jsonl"
    db = tmp_path / "g.db"
    assert main(["--once", "--db", str(db), "--log", str(log), "--daily-loss-pct", "0.01",
                 "--max-loss-streak", "4", "--no-revalidation"]) == 0
    record = json.loads(log.read_text().splitlines()[-1])
    assert record["revalidation"] == {"status": "disabled"}
    assert {"block", "alpha_paused", "loss_streak", "daily_loss_tripped"} <= set(record["controls"])
    saved = json.loads(PredictiveBook(db, BarrierConfig(max_notional_usd=50), 1000,
                                      pm.PredictiveConfig(),
                                      ct.ControlConfig(daily_loss_limit_pct=0.01, max_consecutive_losses=4),
                                      rv.RevalidationConfig(enabled=False)).db.execute("SELECT cfg FROM config").fetchone()[0])
    assert saved["controls"]["daily_loss_limit_pct"] == 0.01 and saved["controls"]["max_consecutive_losses"] == 4


def test_new_modules_have_no_network_or_order_paths():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    source = "".join((root / "strategies/proper_barrier" / name).read_text()
                     for name in ("controls.py", "revalidate.py"))
    for forbidden in ("urllib", "harness.bybit", "submit_order", "BYBIT_API", "api_key", "os.environ", "import random"):
        assert forbidden not in source
