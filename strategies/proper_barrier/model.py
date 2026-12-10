"""model.py — Regime-aware calibrated probability model & Walk-Forward Brier Gate.

Resolves Limitation 1 of the baseline 3h fade signal:
1. Trend Regime Filter (24h slope z-score): suppresses counter-trend fade during strong trends.
2. Range Mean-Reversion (3h return z-score): active only in range/chop regimes (|trend_z| <= 1.5).
3. Funding-Rate Contrarian Tilt: penalizes crowded longs/shorts when |funding_rate| is elevated.
4. Walk-Forward Brier Score Gate: verifies out-of-sample Brier Score > naive 0.5 baseline
   on historical symmetric ±B% barrier resolutions before allowing live execution.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class SignalEstimate:
    p_up: float
    regime: str  # "trend_up" | "trend_down" | "range"
    trend_z: float
    fade_z: float
    funding_tilt: float


@dataclass(frozen=True)
class BrierGateReport:
    samples: int
    model_brier: float
    baseline_brier: float
    brier_gap: float
    passed: bool


def predict_barrier_up_prob(
    closes: Sequence[float],
    *,
    funding_rate: float = 0.0,
    lookback: int = 48,
    short_horizon: int = 3,
    trend_horizon: int = 24,
) -> SignalEstimate:
    """Estimate P(hit +B% before -B%) strictly causally from past closes & funding rate."""
    min_len = max(lookback, trend_horizon) + 2
    if len(closes) < min_len:
        return SignalEstimate(
            p_up=0.5,
            regime="range",
            trend_z=0.0,
            fade_z=0.0,
            funding_tilt=0.0,
        )

    recent = closes[-lookback:]
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    mean_r = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / len(rets)) + 1e-8

    r_short = (closes[-1] - closes[-1 - short_horizon]) / closes[-1 - short_horizon]
    fade_z = r_short / (vol * math.sqrt(short_horizon))

    r_trend = (closes[-1] - closes[-1 - trend_horizon]) / closes[-1 - trend_horizon]
    trend_z = r_trend / (vol * math.sqrt(trend_horizon))

    # 1. Regime classification & trend/fade logit
    if trend_z > 1.5:
        regime = "trend_up"
        # Strong uptrend: suppress counter-trend shorting, lean mildly with momentum
        logit = 0.22 * min(trend_z - 1.0, 2.5)
    elif trend_z < -1.5:
        regime = "trend_down"
        # Strong downtrend: suppress knife-catching, lean mildly with momentum
        logit = 0.22 * max(trend_z + 1.0, -2.5)
    else:
        regime = "range"
        # Range/chop: apply damped short-horizon mean reversion
        damping = max(0.0, 1.0 - abs(trend_z) / 1.8)
        logit = -0.35 * fade_z * damping

    # 2. Funding-rate contrarian tilt (8h funding rate, e.g., +0.0005 = +0.05%)
    funding_tilt = 0.0
    if math.isfinite(funding_rate) and abs(funding_rate) > 0.0002:
        # Crowded longs (+funding) -> mild downward tilt; crowded shorts -> upward tilt
        excess = abs(funding_rate) - 0.0002
        funding_tilt = -math.copysign(min(excess * 400.0, 0.35), funding_rate)
        logit += funding_tilt

    # 3. Calibrated probability clamped conservatively to [0.28, 0.72]
    p_raw = 1.0 / (1.0 + math.exp(-logit))
    p_up = min(max(p_raw, 0.28), 0.72)

    return SignalEstimate(
        p_up=round(p_up, 6),
        regime=regime,
        trend_z=round(trend_z, 4),
        fade_z=round(fade_z, 4),
        funding_tilt=round(funding_tilt, 4),
    )


def validate_brier_edge(
    closes: Sequence[float],
    *,
    barrier_pct: float = 0.02,
    max_hold_bars: int = 24,
    lookback: int = 48,
    min_samples: int = 10,
    min_brier_gap: float = 0.0,
) -> BrierGateReport:
    """Walk-forward Brier Score check against naive q=0.5 on resolved historical barriers.

    Only uses strictly past closes[:i+1] to predict the outcome of bar i -> [i+1 .. i+max_hold_bars].
    Passes iff samples >= min_samples and (model_brier - baseline_brier) > min_brier_gap.
    """
    n = len(closes)
    start = lookback + 2
    end = n - max_hold_bars
    if end <= start:
        return BrierGateReport(0, -0.25, -0.25, 0.0, False)

    model_scores: list[float] = []
    base_scores: list[float] = []

    i = start
    while i < end:
        entry = closes[i]
        outcome: int | None = None
        for j in range(i + 1, i + max_hold_bars + 1):
            ret = (closes[j] - entry) / entry
            if ret >= barrier_pct:
                outcome = 1
                break
            if ret <= -barrier_pct:
                outcome = 0
                break
        if outcome is None:
            # Time expiry: classify by sign of terminal move
            outcome = 1 if closes[i + max_hold_bars] >= entry else 0

        est = predict_barrier_up_prob(closes[: i + 1], lookback=lookback)
        model_scores.append(-((outcome - est.p_up) ** 2))
        base_scores.append(-((outcome - 0.5) ** 2))
        # Step by 4 bars to reduce overlapping-label autocorrelation
        i += 4

    samples = len(model_scores)
    if samples == 0:
        return BrierGateReport(0, -0.25, -0.25, 0.0, False)

    m_brier = sum(model_scores) / samples
    b_brier = sum(base_scores) / samples
    gap = m_brier - b_brier
    passed = samples >= min_samples and gap > min_brier_gap

    return BrierGateReport(
        samples=samples,
        model_brier=round(m_brier, 6),
        baseline_brier=round(b_brier, 6),
        brier_gap=round(gap, 6),
        passed=passed,
    )
