"""proper_barrier/strategy.py — Proper Betting (arXiv:2607.06166) for Crypto Perp.

Maps binary strictly proper scoring rule betting s_G(p, q) = grad G(p) - grad G(q)
onto USDT perpetual futures via symmetric TP/SL Triple-Barrier binarization.
Strictly adheres to trading-harness plugin boundaries (returns OrderIntent only).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Sequence

from harness.models import OrderIntent, Side

ScoringRule = Literal["brier", "log", "spherical"]

_PROB_EPS = 0.02


@dataclass(frozen=True)
class BarrierConfig:
    strategy_id: str = "proper_barrier_v1"
    symbol: str = "BTCUSDT"
    rule: ScoringRule = "brier"
    barrier_pct: float = 0.02
    max_hold_bars: int = 24
    round_trip_fee_bps: float = 11.0
    slippage_bps: float = 10.0
    expected_funding_bps: float = 3.0
    safety_margin: float = 1.2
    max_notional_usd: float = 100.0
    min_notional_usd: float = 5.0
    max_slippage_bps: int = 25
    intent_ttl_seconds: int = 60

    def validate(self) -> "BarrierConfig":
        if not 0.002 <= self.barrier_pct <= 0.20:
            raise ValueError("barrier_pct_out_of_bounds")
        if self.max_hold_bars < 1:
            raise ValueError("max_hold_bars_invalid")
        if self.round_trip_fee_bps < 0 or self.slippage_bps < 0 or self.expected_funding_bps < 0:
            raise ValueError("cost_bps_negative")
        if self.safety_margin < 1.0:
            raise ValueError("safety_margin_below_one")
        if self.max_notional_usd <= 0 or self.min_notional_usd <= 0:
            raise ValueError("notional_bounds_invalid")
        if self.min_notional_usd > self.max_notional_usd:
            raise ValueError("min_notional_exceeds_max")
        if self.rule not in ("brier", "log", "spherical"):
            raise ValueError("unsupported_scoring_rule")
        return self


@dataclass(frozen=True)
class BacktestSummary:
    rule: str
    total_trades: int
    win_rate_pct: float
    total_pnl_usd: float
    roi_pct: float
    trimmed_roi_pct: float
    sharpe: float
    max_drawdown_usd: float
    avg_hold_bars: float


def _clip_prob(p: float, eps: float = _PROB_EPS) -> float:
    if not math.isfinite(p) or not 0.0 <= p <= 1.0:
        raise ValueError("probability_out_of_bounds")
    return min(max(p, eps), 1.0 - eps)


def proper_bet_signal(p_up: float, q_base: float = 0.5, rule: ScoringRule = "brier") -> float:
    """Compute s_G(p, q) = grad G(p) - grad G(q) for binary event Y in {0, 1}.

    Positive value => long (BUY), negative value => short (SELL).
    """
    p = _clip_prob(p_up)
    q = _clip_prob(q_base)
    if rule == "brier":
        return 2.0 * (p - q)
    if rule == "log":
        return math.log(p / (1.0 - p)) - math.log(q / (1.0 - q))
    if rule == "spherical":
        sp = (2.0 * p - 1.0) / math.hypot(p, 1.0 - p)
        sq = (2.0 * q - 1.0) / math.hypot(q, 1.0 - q)
        return sp - sq
    raise ValueError(f"unsupported_rule: {rule}")


def total_friction_pct(cfg: BarrierConfig) -> float:
    """Total expected round-trip cost as decimal fraction (fee + slippage + funding)."""
    return (cfg.round_trip_fee_bps + cfg.slippage_bps + cfg.expected_funding_bps) / 10_000.0


def effective_cost_edge(cfg: BarrierConfig) -> float:
    """Minimum |p_up - q_base| required to clear round-trip friction on symmetric ±B barrier.

    For symmetric payoff ±B and cost C:
      E[r] = (2p - 1) * B - C > 0  <=>  p - 0.5 > C / (2B)
    Multiplied by cfg.safety_margin for the No-Bet Zone threshold.
    """
    cfg.validate()
    cost_pct = total_friction_pct(cfg)
    breakeven_edge = cost_pct / (2.0 * cfg.barrier_pct)
    return breakeven_edge * cfg.safety_margin


def propose_intent(
    p_up: float,
    cfg: BarrierConfig,
    idempotency_key: str,
    now: datetime | None = None,
    q_base: float = 0.5,
) -> OrderIntent | None:
    """Convert predicted barrier-up probability into a validated OrderIntent or None (No-Bet Zone)."""
    cfg.validate()
    _clip_prob(p_up)
    _clip_prob(q_base)

    edge = abs(p_up - q_base)
    if edge <= effective_cost_edge(cfg):
        return None

    sig = proper_bet_signal(p_up, q_base=q_base, rule=cfg.rule)
    if sig == 0.0:
        return None

    # Normalize signal magnitude to [0, 1] scale for notional sizing
    if cfg.rule == "brier":
        strength = min(abs(sig), 1.0)
    elif cfg.rule == "spherical":
        strength = min(abs(sig) / math.sqrt(2.0), 1.0)
    else:  # log
        strength = min(abs(sig) / 3.0, 1.0)

    notional = round(strength * cfg.max_notional_usd, 2)
    if notional < cfg.min_notional_usd:
        return None

    ts = now if now is not None else datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    expires = (ts + timedelta(seconds=cfg.intent_ttl_seconds)).isoformat()

    intent = OrderIntent(
        strategy_id=cfg.strategy_id,
        symbol=cfg.symbol,
        side=Side.BUY if sig > 0 else Side.SELL,
        notional_usd=notional,
        max_slippage_bps=cfg.max_slippage_bps,
        expires_at=expires,
        idempotency_key=idempotency_key,
    )
    return intent.validate()


def backtest_symmetric_barrier(
    closes: Sequence[float],
    p_up_series: Sequence[float],
    cfg: BarrierConfig,
    q_base: float = 0.5,
    baseline_max_margin: bool = False,
) -> BacktestSummary:
    """Run a non-overlapping symmetric Triple-Barrier backtest on close prices.

    If baseline_max_margin=True, replaces Proper Betting sizing with fixed max_notional_usd
    whenever outside the No-Bet Zone (for direct comparison against the paper's baseline).
    """
    cfg.validate()
    n = len(closes)
    if n != len(p_up_series) or n < 3:
        raise ValueError("series_length_invalid")

    cost_pct = total_friction_pct(cfg)
    edge_min = effective_cost_edge(cfg)

    pnls: list[float] = []
    notionals: list[float] = []
    holds: list[int] = []

    i = 0
    while i < n - 1:
        p_up = p_up_series[i]
        edge = abs(p_up - q_base)
        if edge <= edge_min:
            i += 1
            continue

        if baseline_max_margin:
            direction = 1.0 if p_up >= q_base else -1.0
            notional = cfg.max_notional_usd
        else:
            sig = proper_bet_signal(p_up, q_base=q_base, rule=cfg.rule)
            if sig == 0.0:
                i += 1
                continue
            direction = 1.0 if sig > 0 else -1.0
            if cfg.rule == "brier":
                strength = min(abs(sig), 1.0)
            elif cfg.rule == "spherical":
                strength = min(abs(sig) / math.sqrt(2.0), 1.0)
            else:
                strength = min(abs(sig) / 3.0, 1.0)
            notional = round(strength * cfg.max_notional_usd, 2)
            if notional < cfg.min_notional_usd:
                i += 1
                continue

        entry = closes[i]
        end_idx = min(i + cfg.max_hold_bars, n - 1)
        exit_idx = end_idx
        gross_ret = direction * ((closes[end_idx] - entry) / entry)

        for j in range(i + 1, end_idx + 1):
            move = direction * ((closes[j] - entry) / entry)
            if move >= cfg.barrier_pct:
                gross_ret = cfg.barrier_pct
                exit_idx = j
                break
            if move <= -cfg.barrier_pct:
                gross_ret = -cfg.barrier_pct
                exit_idx = j
                break

        net_pnl = notional * (gross_ret - cost_pct)
        pnls.append(net_pnl)
        notionals.append(notional)
        holds.append(exit_idx - i)
        i = exit_idx + 1

    if not pnls:
        return BacktestSummary(
            rule="max_margin" if baseline_max_margin else cfg.rule,
            total_trades=0,
            win_rate_pct=0.0,
            total_pnl_usd=0.0,
            roi_pct=0.0,
            trimmed_roi_pct=0.0,
            sharpe=0.0,
            max_drawdown_usd=0.0,
            avg_hold_bars=0.0,
        )

    tot_pnl = sum(pnls)
    tot_notional = sum(notionals)
    roi = (tot_pnl / tot_notional) * 100.0 if tot_notional > 0 else 0.0

    if len(pnls) > 10:
        paired = sorted(zip(pnls, notionals), key=lambda x: x[0])
        trimmed = paired[3:-3]
        t_pnl = sum(x[0] for x in trimmed)
        t_not = sum(x[1] for x in trimmed)
        trimmed_roi = (t_pnl / t_not) * 100.0 if t_not > 0 else 0.0
    else:
        trimmed_roi = roi

    mean_p = tot_pnl / len(pnls)
    var_p = sum((x - mean_p) ** 2 for x in pnls) / len(pnls)
    std_p = math.sqrt(var_p)
    sharpe = (mean_p / std_p) * math.sqrt(252.0) if std_p > 1e-12 else 0.0

    cum = 0.0
    peak = 0.0
    mdd = 0.0
    for x in pnls:
        cum += x
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > mdd:
            mdd = dd

    win_rate = sum(1 for x in pnls if x > 0) / len(pnls) * 100.0
    avg_hold = sum(holds) / len(holds)

    return BacktestSummary(
        rule="max_margin" if baseline_max_margin else cfg.rule,
        total_trades=len(pnls),
        win_rate_pct=round(win_rate, 1),
        total_pnl_usd=round(tot_pnl, 2),
        roi_pct=round(roi, 2),
        trimmed_roi_pct=round(trimmed_roi, 2),
        sharpe=round(sharpe, 2),
        max_drawdown_usd=round(mdd, 2),
        avg_hold_bars=round(avg_hold, 1),
    )
