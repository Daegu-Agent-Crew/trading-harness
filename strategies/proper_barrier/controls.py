"""controls.py — rules around the predictive paper model that the model itself cannot change.

Pure functions and frozen settings only: no I/O, no clock, no randomness.  The paper
runner (scripts/run_predictive_barrier_paper.py) feeds them numbers from its ledger and
obeys the verdict before the model is even asked for a decision.

Three layers, mirroring "offline AI + lightweight online executor + deterministic
guardrails" (see docs/PREDICTIVE-GUARDRAILS.md):

* Alpha-decay watch (online monitor): a paired test of the model's recent *live*
  forecasts against a coin flip and against the base model.  New entries pause only
  when the model is significantly worse than either (t below ``watch_pause_t``) while
  learning continues, and resume once it is no longer clearly worse (t above
  ``watch_resume_t``).  Warm-up replay forecasts are not judged: they come from a model
  that is still learning from its prior, so they say nothing about decay.
* Regime gate: the same test restricted to live forecasts made in one regime
  (trend_up / trend_down / range).  A regime where the model is significantly worse
  is sat out.
* Kill switches (deterministic guardrails): a losing streak freezes entries for a
  cooldown, and a daily loss limit closes the position and freezes entries until the
  next UTC day.  ControlConfig is frozen, stored with the paper book and never part
  of what the offline re-validation may tune.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Sequence

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
COIN_BRIER = 0.25
T_CAP = 99.0  # keeps the t statistic finite (and JSON-safe) when every forecast scores the same
# Settings of the first (v1) watch.  A book that still carries exactly these defaults is
# upgraded to the significance test; a book with other values must start a new DB.
LEGACY_V1_DEFAULTS = {"watch_pause_margin": 0.0, "watch_resume_margin": 0.002, "regime_margin": 0.0}


@dataclass(frozen=True)
class ControlConfig:
    # alpha-decay watch (live forecasts only)
    watch_window: int = 50
    watch_min_samples: int = 30
    watch_pause_t: float = -2.0  # pause when the worse of t(vs coin), t(vs base) drops below this
    watch_resume_t: float = -1.0  # resume when it rises above this
    watch_overlap: float = 4.0  # forecasts per independent sample (overlapping 24h labels)
    # regime gate (live forecasts only)
    regime_window: int = 60
    regime_min_samples: int = 20
    regime_block_t: float = -2.0  # sit out a regime when its worse t drops below this
    # kill switches
    max_consecutive_losses: int = 3
    loss_streak_cooldown_bars: int = 24
    daily_loss_limit_pct: float = 0.02  # of starting capital, realized + unrealized

    def validate(self) -> "ControlConfig":
        if self.watch_window < 1 or self.regime_window < 1:
            raise ValueError("control_window_invalid")
        if not 1 <= self.watch_min_samples <= self.watch_window:
            raise ValueError("watch_min_samples_invalid")
        if not 1 <= self.regime_min_samples <= self.regime_window:
            raise ValueError("regime_min_samples_invalid")
        for value in (self.watch_pause_t, self.watch_resume_t, self.regime_block_t):
            if not (math.isfinite(value) and value < 0.0):
                raise ValueError("control_t_threshold_invalid")
        if not self.watch_resume_t > self.watch_pause_t:
            raise ValueError("watch_resume_t_must_exceed_pause_t")
        if not (math.isfinite(self.watch_overlap) and self.watch_overlap >= 1.0):
            raise ValueError("watch_overlap_invalid")
        if self.max_consecutive_losses < 1 or self.loss_streak_cooldown_bars < 1:
            raise ValueError("loss_streak_settings_invalid")
        if not (math.isfinite(self.daily_loss_limit_pct) and 0.0 < self.daily_loss_limit_pct < 0.05):
            # must bite before the 5% drawdown halt, otherwise it would never matter
            raise ValueError("daily_loss_limit_pct_out_of_range")
        return self


@dataclass(frozen=True)
class BrierWindow:
    n: int
    model: float
    base: float
    skill_vs_coin: float  # 0.25 - model Brier; positive = model is ahead
    skill_vs_base: float  # base Brier - model Brier
    t_vs_coin: float  # paired t of the skill, standard error widened for overlap
    t_vs_base: float

    @property
    def worst_t(self) -> float:
        return min(self.t_vs_coin, self.t_vs_base)


@dataclass(frozen=True)
class WatchVerdict:
    paused: bool
    changed: bool
    reason: str
    window: BrierWindow | None


def _paired_t(diffs: Sequence[float], overlap: float) -> float:
    k = len(diffs)
    mean = sum(diffs) / k
    if k < 2:
        return 0.0
    var = sum((d - mean) ** 2 for d in diffs) / (k - 1)
    se = math.sqrt(var * overlap / k)
    if se == 0.0:
        return 0.0 if mean == 0.0 else math.copysign(T_CAP, mean)
    return max(-T_CAP, min(T_CAP, mean / se))


def brier_window(rows: Sequence[tuple[int, float, float]], overlap: float = 4.0) -> BrierWindow | None:
    """rows = (outcome, registered p_model, p_base) of resolved forecasts.

    Each comparison is paired per forecast, and each reference is tested on its own.
    Comparing against min(base, coin) would always pick whichever reference got lucky
    in this window, a bar the model cannot be expected to clear even with real skill.
    """
    if not rows:
        return None
    k = len(rows)
    model_sq = [(y - p) ** 2 for y, p, _ in rows]
    base_sq = [(y - q) ** 2 for y, _, q in rows]
    model = sum(model_sq) / k
    base = sum(base_sq) / k
    t_coin = _paired_t([COIN_BRIER - m for m in model_sq], overlap)
    t_base = _paired_t([b - m for b, m in zip(base_sq, model_sq)], overlap)
    return BrierWindow(k, round(model, 6), round(base, 6), round(COIN_BRIER - model, 6), round(base - model, 6),
                       round(t_coin, 4), round(t_base, 4))


def alpha_watch(window: BrierWindow | None, was_paused: bool, cfg: ControlConfig) -> WatchVerdict:
    """Hysteresis switch on evidence of decay.  Learning is never paused, only entries.

    Pause needs the model to be *significantly* worse than a coin or the base model;
    noise around "no better than a coin" is left to the action rule, whose ambiguity
    term already refuses to trade on an edge smaller than the model's own uncertainty.
    """
    if window is None or window.n < cfg.watch_min_samples:
        # No evidence either way: nothing to pause on.  This also releases a pause carried
        # over from a book whose old watch had judged warm-up replays.
        return WatchVerdict(False, was_paused, "watch_insufficient_samples", window)
    if not was_paused and window.worst_t < cfg.watch_pause_t:
        return WatchVerdict(True, True, "alpha_decay_pause", window)
    if was_paused and window.worst_t > cfg.watch_resume_t:
        return WatchVerdict(False, True, "alpha_recovered", window)
    return WatchVerdict(was_paused, False, "alpha_decay_pause" if was_paused else "alpha_ok", window)


def regime_blocked(window: BrierWindow | None, cfg: ControlConfig) -> bool:
    """Sit out a regime where the model is significantly worse than a coin or the base model."""
    if window is None or window.n < cfg.regime_min_samples:
        return False
    return window.worst_t < cfg.regime_block_t


def loss_streak(net_pnls_newest_first: Sequence[float]) -> int:
    streak = 0
    for pnl in net_pnls_newest_first:
        if pnl < 0:
            streak += 1
        else:
            break
    return streak


def loss_streak_blocked(streak: int, last_exit_ms: int | None, now_ms: int, cfg: ControlConfig) -> bool:
    """Freeze entries for the cooldown after the trade that reached the streak limit.

    After the cooldown one new trade is allowed; if it loses too the streak is still at
    or above the limit and the freeze starts again from that exit.  A win resets it.
    """
    if streak < cfg.max_consecutive_losses or last_exit_ms is None:
        return False
    return now_ms - last_exit_ms < cfg.loss_streak_cooldown_bars * HOUR_MS


def utc_day(now_ms: int) -> str:
    """Trading day key.  UTC 00:00 = 09:00 KST, the exchange's own daily boundary."""
    return time.strftime("%Y-%m-%d", time.gmtime(now_ms // 1000))


def daily_loss_breached(equity_usd: float, day_start_equity_usd: float, capital_usd: float,
                        cfg: ControlConfig) -> bool:
    """Boundary inclusive, like harness.risk.drawdown_triggered: exactly -limit trips it."""
    for value in (equity_usd, day_start_equity_usd, capital_usd):
        if not math.isfinite(value):
            raise ValueError("daily_loss_input_not_finite")
    if capital_usd <= 0:
        raise ValueError("daily_loss_capital_not_positive")
    return (equity_usd - day_start_equity_usd) / capital_usd <= -cfg.daily_loss_limit_pct + 1e-12
