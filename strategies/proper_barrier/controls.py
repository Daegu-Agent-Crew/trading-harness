"""controls.py — rules around the predictive paper model that the model itself cannot change.

Pure functions and frozen settings only: no I/O, no clock, no randomness.  The paper
runner (scripts/run_predictive_barrier_paper.py) feeds them numbers from its ledger and
obeys the verdict before the model is even asked for a decision.

Three layers, mirroring "offline AI + lightweight online executor + deterministic
guardrails" (see docs/PREDICTIVE-GUARDRAILS.md):

* Alpha-decay watch (online monitor): compares the model's recent Brier score with the
  better of the base model and a coin flip.  When the model falls behind, new entries
  pause while learning continues; they resume only once the model is ahead again by
  a margin (hysteresis, so the switch does not flap on noise).
* Regime gate: the same comparison restricted to forecasts made in one regime
  (trend_up / trend_down / range).  A regime where the model has been losing to the
  reference is sat out.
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


@dataclass(frozen=True)
class ControlConfig:
    # alpha-decay watch
    watch_window: int = 50
    watch_min_samples: int = 30
    watch_pause_margin: float = 0.0  # pause when model Brier > reference + this
    watch_resume_margin: float = 0.002  # resume only when model Brier < reference - this
    # regime gate
    regime_window: int = 60
    regime_min_samples: int = 20
    regime_margin: float = 0.0  # sit out when regime Brier > regime reference + this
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
        for value in (self.watch_pause_margin, self.watch_resume_margin, self.regime_margin):
            if not (math.isfinite(value) and 0.0 <= value < COIN_BRIER):
                raise ValueError("control_margin_invalid")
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
    reference: float  # min(base, coin): what the model has to beat
    skill: float  # reference - model; positive = model is ahead


@dataclass(frozen=True)
class WatchVerdict:
    paused: bool
    changed: bool
    reason: str
    window: BrierWindow | None


def brier_window(rows: Sequence[tuple[int, float, float]]) -> BrierWindow | None:
    """rows = (outcome, registered p_model, p_base) of resolved forecasts."""
    if not rows:
        return None
    k = len(rows)
    model = sum((y - p) ** 2 for y, p, _ in rows) / k
    base = sum((y - q) ** 2 for y, _, q in rows) / k
    reference = min(base, COIN_BRIER)
    return BrierWindow(k, round(model, 6), round(base, 6), round(reference, 6), round(reference - model, 6))


def alpha_watch(window: BrierWindow | None, was_paused: bool, cfg: ControlConfig) -> WatchVerdict:
    """Hysteresis switch on recent forecast quality.  Learning is never paused, only entries."""
    if window is None or window.n < cfg.watch_min_samples:
        return WatchVerdict(was_paused, False, "watch_insufficient_samples", window)
    if not was_paused and window.skill < -cfg.watch_pause_margin:
        return WatchVerdict(True, True, "alpha_decay_pause", window)
    if was_paused and window.skill > cfg.watch_resume_margin:
        return WatchVerdict(False, True, "alpha_recovered", window)
    return WatchVerdict(was_paused, False, "alpha_decay_pause" if was_paused else "alpha_ok", window)


def regime_blocked(window: BrierWindow | None, cfg: ControlConfig) -> bool:
    """Sit out a regime where the model has recently been worse than the reference."""
    if window is None or window.n < cfg.regime_min_samples:
        return False
    return window.model > window.reference + cfg.regime_margin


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
