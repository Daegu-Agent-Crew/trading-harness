"""revalidate.py — offline walk-forward re-validation of the predictive model's learning settings.

Pure functions only: no I/O, no clock, no randomness.  The paper runner keeps every
closed hourly bar it has seen; every ``every_bars`` bars it hands the stored past
closes to ``revalidate`` and only swaps in new settings when they survive an
out-of-sample test.

What may be tuned: only the two knobs that govern *how fast the model learns*
(``prior_precision`` and ``forget_calm``).  Guardrails (controls.ControlConfig),
costs, barrier, sizing and the action rule are never candidates.

Procedure
---------
1. Each candidate setting is replayed from its prior over the stored closes exactly
   as the runner learns live (sense -> resolve -> forget -> predict), so every
   forecast is made before its outcome exists.
2. Forecasts are scored every ``step`` bars (consecutive labels share most of their
   future path) and split into ``folds`` consecutive time blocks.
3. Walk-forward selection: for block k, the candidate with the best Brier on blocks
   0..k-1 is picked and scored on block k.  The mean of those block-k scores is the
   honest out-of-sample score of "re-tune and swap" (``oos_select``).  It is compared
   with simply keeping the current settings over the same blocks (``oos_current``).
4. A swap happens only if the candidate that is best over the whole history differs
   from the current one, ``oos_select`` beats ``oos_current`` by ``min_improvement``,
   and the chosen candidate beats both the base model and a coin on the newest block.
Otherwise nothing changes.  Picking the in-sample winner without step 3 is exactly
the overfitting this module exists to prevent.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from typing import Sequence

from strategies.proper_barrier.model import SignalEstimate, predict_barrier_up_prob
from strategies.proper_barrier.predictive import (ModelState, PredictiveConfig, barrier_outcome, forget,
                                                  predict_from_estimate, resolve, sensory_step)

COIN_BRIER = 0.25
TUNABLE = ("prior_precision", "forget_calm")
_TREND_HORIZON = 24  # predict_barrier_up_prob default


@dataclass(frozen=True)
class RevalidationConfig:
    enabled: bool = True
    every_bars: int = 24
    min_history: int = 300
    max_history: int = 1000
    folds: int = 4
    step: int = 4
    min_fold_samples: int = 8
    min_improvement: float = 0.002
    prior_precision_grid: tuple[float, ...] = (10.0, 20.0, 40.0)
    forget_calm_grid: tuple[float, ...] = (0.99, 0.995, 0.999)

    def validate(self) -> "RevalidationConfig":
        if self.every_bars < 1 or self.step < 1 or self.min_fold_samples < 1:
            raise ValueError("revalidation_counts_invalid")
        if self.folds < 3:
            raise ValueError("revalidation_needs_three_folds")
        if not 0 < self.min_history <= self.max_history:
            raise ValueError("revalidation_history_bounds_invalid")
        if not (math.isfinite(self.min_improvement) and self.min_improvement >= 0):
            raise ValueError("revalidation_min_improvement_invalid")
        if not self.prior_precision_grid or not all(math.isfinite(q) and q > 0 for q in self.prior_precision_grid):
            raise ValueError("prior_precision_grid_invalid")
        if not self.forget_calm_grid or not all(0.0 < f <= 1.0 for f in self.forget_calm_grid):
            raise ValueError("forget_calm_grid_invalid")
        return self


@dataclass
class Replay:
    state: ModelState
    scored: list[tuple[int, int, float, float]]  # (bar index, outcome, registered p_model, p_base)


@dataclass(frozen=True)
class RevalidationReport:
    status: str  # "swap" | "keep" | "insufficient_history" | "insufficient_samples"
    reason: str
    bars: int
    samples: int
    current: dict
    chosen: dict | None = None
    oos_select: float | None = None
    oos_current: float | None = None
    oos_base: float | None = None
    last_fold_chosen: float | None = None
    last_fold_reference: float | None = None
    candidates: dict | None = None  # label -> Brier over all scored blocks

    def to_dict(self) -> dict:
        return asdict(self)


def params_of(cfg: PredictiveConfig) -> dict:
    return {name: getattr(cfg, name) for name in TUNABLE}


def _label(params: dict) -> str:
    return ",".join(f"{k}={params[k]:g}" for k in TUNABLE)


def precompute_estimates(closes: Sequence[float], lookback: int) -> list[SignalEstimate]:
    """Base-model estimates per bar from strictly past closes; identical for every candidate."""
    need = max(lookback, _TREND_HORIZON) + 2
    return [predict_barrier_up_prob(closes[max(0, t + 1 - need):t + 1], lookback=lookback)
            for t in range(len(closes))]


def replay(closes: Sequence[float], cfg: PredictiveConfig, estimates: Sequence[SignalEstimate], *,
           barrier_pct: float, max_hold_bars: int) -> Replay:
    """Learn through ``closes`` from the prior exactly like the runner's warm-up does."""
    state = ModelState.initial(cfg)
    start = cfg.lookback + 2
    window = cfg.lookback + 2
    pending: list[tuple[int, float, tuple, float, float, str]] = []
    scored: list[tuple[int, int, float, float]] = []
    for t in range(start, len(closes)):
        sensory_step(state, closes[max(0, t + 1 - window):t + 1], cfg)
        still = []
        for idx, entry, x, p_base, p_model, regime in pending:
            elapsed = t - idx
            outcome = barrier_outcome(entry, closes[t], elapsed, barrier_pct=barrier_pct,
                                      max_hold_bars=max_hold_bars)
            if outcome is None:
                still.append((idx, entry, x, p_base, p_model, regime))
                continue
            resolve(state, x, p_base, p_model, outcome, weight=1.0 / max(1, elapsed), regime=regime)
            scored.append((idx, outcome, p_model, p_base))
        pending = still
        forget(state, cfg)
        pred = predict_from_estimate(state, estimates[t])
        pending.append((t, closes[t], pred.features, pred.p_base, pred.p_model, pred.regime))
    scored.sort()
    return Replay(state, scored)


def _brier(rows: Sequence[tuple[int, int, float, float]], col: int = 2) -> float:
    return sum((r[1] - r[col]) ** 2 for r in rows) / len(rows)


def _folds(rows: list, k: int) -> list[list]:
    size = len(rows) // k
    blocks = [rows[i * size:(i + 1) * size] for i in range(k - 1)]
    blocks.append(rows[(k - 1) * size:])
    return blocks


def candidate_configs(current: PredictiveConfig, rcfg: RevalidationConfig) -> list[PredictiveConfig]:
    seen, out = set(), []
    for cfg in [current] + [replace(current, prior_precision=q, forget_calm=f)
                            for q in rcfg.prior_precision_grid for f in rcfg.forget_calm_grid]:
        key = _label(params_of(cfg))
        if key in seen:
            continue
        try:
            cfg.validate()
        except ValueError:
            continue  # e.g. forget_calm below forget_shock
        seen.add(key)
        out.append(cfg)
    return out


def revalidate(closes: Sequence[float], current: PredictiveConfig, rcfg: RevalidationConfig, *,
               barrier_pct: float, max_hold_bars: int) -> tuple[RevalidationReport, ModelState | None,
                                                                PredictiveConfig | None]:
    """Return (report, replayed state to adopt, settings to adopt); the last two only on a swap."""
    rcfg.validate()
    closes = list(closes)[-rcfg.max_history:]
    cur = params_of(current)
    if len(closes) < rcfg.min_history:
        return RevalidationReport("insufficient_history", "need_more_stored_bars", len(closes), 0, cur), None, None
    estimates = precompute_estimates(closes, current.lookback)
    start = current.lookback + 2
    runs: dict[str, tuple[PredictiveConfig, Replay]] = {}
    for cfg in candidate_configs(current, rcfg):
        runs[_label(params_of(cfg))] = (cfg, replay(closes, cfg, estimates, barrier_pct=barrier_pct,
                                                    max_hold_bars=max_hold_bars))
    cur_key = _label(cur)
    # Resolution depends only on prices, so every candidate scores the same bars.
    blocks_by = {}
    for key, (_, run) in runs.items():
        rows = [r for r in run.scored if (r[0] - start) % rcfg.step == 0]
        blocks_by[key] = _folds(rows, rcfg.folds)
    sample_count = sum(len(b) for b in blocks_by[cur_key])
    if min(len(b) for b in blocks_by[cur_key]) < rcfg.min_fold_samples:
        return (RevalidationReport("insufficient_samples", "too_few_resolved_forecasts_per_block", len(closes),
                                   sample_count, cur), None, None)

    def pooled(key: str, idx: range) -> list:
        return [r for i in idx for r in blocks_by[key][i]]

    def best(idx: range) -> str:
        # Ties go to the current settings: no change without evidence.
        return min(sorted(runs), key=lambda k: (round(_brier(pooled(k, idx)), 9), k != cur_key))

    folds = rcfg.folds
    oos_rows = []
    for k in range(1, folds):
        oos_rows.extend(blocks_by[best(range(k))][k])
    tested = range(1, folds)
    oos_select = _brier(oos_rows)
    oos_current = _brier(pooled(cur_key, tested))
    oos_base = _brier(pooled(cur_key, tested), col=3)
    chosen_key = best(range(folds))
    last = blocks_by[chosen_key][folds - 1]
    last_chosen = _brier(last)
    last_ref = min(_brier(last, col=3), COIN_BRIER)
    table = {k: round(_brier(pooled(k, range(folds))), 6) for k in sorted(runs)}
    chosen_cfg, chosen_run = runs[chosen_key]
    common = dict(bars=len(closes), samples=sample_count, current=cur, chosen=params_of(chosen_cfg),
                  oos_select=round(oos_select, 6), oos_current=round(oos_current, 6), oos_base=round(oos_base, 6),
                  last_fold_chosen=round(last_chosen, 6), last_fold_reference=round(last_ref, 6),
                  candidates=table)
    if chosen_key == cur_key:
        return RevalidationReport("keep", "current_settings_still_best", **common), None, None
    if oos_select > oos_current - rcfg.min_improvement:
        return RevalidationReport("keep", "retuning_does_not_beat_current_out_of_sample", **common), None, None
    if last_chosen >= last_ref:
        return RevalidationReport("keep", "chosen_settings_lose_to_reference_on_newest_block", **common), None, None
    return RevalidationReport("swap", "passed_walk_forward", **common), chosen_run.state, chosen_cfg
