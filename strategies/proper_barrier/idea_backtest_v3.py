"""idea_backtest_v3.py — pre-registered third-round tests: breadth, flow events, carry.

Rules, costs, thresholds and the pass/fail test are frozen in docs/RUNNER-IDEAS-PREREG-V3.md
before this module was first run on real prices. Pure standard library: no I/O, no clock, no
network. The execution engine (bars, funding tape, barrier simulation, taker costs, summary
statistics) is the round-1 module, so v3 numbers stay comparable with rounds 1 and 2.

Round 1 (docs/RUNNER-IDEAS-PREREG.md) failed all seven variants; round 2 (PREREG-V2) failed all
six, but left three questions: the |z|>=2 funding-extreme long had 466 trades at +16.78 bps on
two symbols only (underpowered), funding extremes were followed by positive returns on both
signs, and every idea so far was a direction bet.

  V3-1  funding-extreme long on 10 symbols, split into the negative and positive extreme
  V3-2  crash + taker-sell spike (flow), and open-interest collapse, followed by a bounce
  V3-3  market-neutral cross-sectional funding carry, 8h vs 24h with a rank band
"""
from __future__ import annotations

import bisect
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from strategies.proper_barrier.idea_backtest import (HOUR_MS, Bar, CostModel, FundingTape, SimConfig, Trade,
                                                     run_sides, summarize)

# --------------------------------------------------------------------------- frozen settings

V3_BARRIER_PCT = 0.035
V3_MAX_HOLD_BARS = 72
FUNDING_WINDOW = 90  # settlements (30 days at 8h)
FUNDING_Z_EXTREME = 2.0

TAKER_COSTS = CostModel(fee_per_side=0.00055, slip_per_side=0.0005)  # 21 bps round trip
ONE_SIDE_COST = TAKER_COSTS.fee_per_side + TAKER_COSTS.slip_per_side  # 10.5 bps per unit traded

# V3-2a crash + taker-sell spike
CRASH_R4 = -0.04
CRASH_R24 = -0.05
CRASH_VOL_MULT = 3.0
CRASH_TAKER_BUY_MAX = 0.45
VOL_WINDOW = 24
SENSITIVITY_HOLD_BARS = 24  # reporting only, never judged

# V3-2b open-interest collapse
OI_DROP_4H = -0.03
OI_PRICE_R4 = -0.02

# V3-3 cross-sectional carry
CARRY_LEGS = 2
CARRY_WEIGHT = 0.25  # per leg, of equity; four legs -> gross 100%, net 0
CARRY_REBALANCE_HOURS = (8, 24)
CARRY_BAND = 3  # keep a held leg while it stays inside the top/bottom 3
MIN_UNIVERSE = 6

ALPHA = 0.05
MIN_OBS = 100
MIN_SYMBOL_SHARE = 0.6
MIN_YEAR_SHARE = 0.6

V3_VARIANTS = ("V3-1a", "V3-1b", "V3-1c", "V3-2a", "V3-2b", "V3-3a", "V3-3b")
BONFERRONI = ALPHA / len(V3_VARIANTS)


@dataclass(frozen=True)
class VariantSpec:
    name: str
    family: str  # "funding" | "event" | "carry"
    signal: str
    unit: str  # "trade" | "rebalance period"
    reference: str | None
    note: str


VARIANT_SPECS: tuple[VariantSpec, ...] = (
    VariantSpec("V3-1a", "funding", "extreme_long_abs", "trade", "V2-2a",
                "long on every bar with |funding z|>=2, +/-3.5% / 72 bars, 21bp taker"),
    VariantSpec("V3-1b", "funding", "extreme_long_negative", "trade", "V3-1a",
                "long only on the negative extreme (z<=-2)"),
    VariantSpec("V3-1c", "funding", "extreme_long_positive", "trade", "V3-1a",
                "long only on the positive extreme (z>=2)"),
    VariantSpec("V3-2a", "event", "crash_bounce", "trade", None,
                "long at a bar closing <=-4% over 4h and <=-5% over 24h with 3x volume and "
                "taker buy share <=45%, +/-3.5% / 72 bars, 21bp"),
    VariantSpec("V3-2b", "event", "oi_collapse_bounce", "trade", None,
                "long when open interest falls >=3% in 4h with price down >=2%, "
                "+/-3.5% / 72 bars, 21bp"),
    VariantSpec("V3-3a", "carry", "carry_8h", "rebalance period", None,
                "short top-2 / long bottom-2 by last settled funding, rebalanced every 8h, 25% per leg"),
    VariantSpec("V3-3b", "carry", "carry_24h_band", "rebalance period", "V3-3a",
                "same basket every 24h with a top/bottom-3 retention band (less turnover)"),
)
SPEC_BY_NAME = {s.name: s for s in VARIANT_SPECS}

# Round-2 reference numbers (docs/runner-ideas-v2/report.json, commit 0d601d1) fixed here so the
# v3 verdict can point at them without re-running v2.
ROUND2_EXTREME_LONG_BPS = 16.78
ROUND2_EXTREME_LONG_TRADES = 466


def settings() -> dict:
    return {"barrier_pct": V3_BARRIER_PCT, "max_hold_bars": V3_MAX_HOLD_BARS,
            "funding_window_settlements": FUNDING_WINDOW, "funding_z_extreme": FUNDING_Z_EXTREME,
            "taker_round_trip_bps": round(TAKER_COSTS.round_trip * 1e4, 1),
            "one_side_cost_bps": round(ONE_SIDE_COST * 1e4, 1),
            "crash": {"r4": CRASH_R4, "r24": CRASH_R24, "vol_mult": CRASH_VOL_MULT,
                      "taker_buy_max": CRASH_TAKER_BUY_MAX, "vol_window": VOL_WINDOW},
            "sensitivity_hold_bars": SENSITIVITY_HOLD_BARS,
            "oi": {"drop_4h": OI_DROP_4H, "price_r4": OI_PRICE_R4},
            "carry": {"legs": CARRY_LEGS, "weight": CARRY_WEIGHT, "rebalance_hours": list(CARRY_REBALANCE_HOURS),
                      "band": CARRY_BAND, "min_universe": MIN_UNIVERSE},
            "variants": [asdict(s) for s in VARIANT_SPECS],
            "bonferroni_alpha": round(BONFERRONI, 6),
            "min_observations": MIN_OBS, "min_symbol_share": MIN_SYMBOL_SHARE,
            "min_year_share": MIN_YEAR_SHARE}


def v3_config(warmup_days: int = 365) -> SimConfig:
    return SimConfig(barrier_pct=V3_BARRIER_PCT, max_hold_bars=V3_MAX_HOLD_BARS, warmup_days=warmup_days,
                     costs=TAKER_COSTS, funding_window=FUNDING_WINDOW)


# --------------------------------------------------------------------------- series container

@dataclass
class FlowSeries:
    """Hourly bars plus the archive's flow columns and the hourly open-interest series."""

    symbol: str
    bars: list[Bar]
    volume: list[float] = field(default_factory=list)
    taker_buy: list[float] = field(default_factory=list)
    oi: list[float | None] = field(default_factory=list)

    def __post_init__(self) -> None:
        n = len(self.bars)
        if not self.volume:
            self.volume = [0.0] * n
        if not self.taker_buy:
            self.taker_buy = [0.0] * n
        if not self.oi:
            self.oi = [None] * n
        if not (len(self.volume) == len(self.taker_buy) == len(self.oi) == n):
            raise ValueError(f"{self.symbol}: flow/oi length mismatch with bars")

    def close(self, i: int) -> float:
        return self.bars[i].close


def oos_index(items: list[Bar], start_ts: int) -> int:
    return next((i for i, b in enumerate(items) if b.ts >= start_ts), len(items))


def funding_z_series(bars: list[Bar], tape: FundingTape, window: int = FUNDING_WINDOW) -> list[float | None]:
    """Funding z at each bar close, using only settlements at or before that close."""
    return [tape.zscore(b.close_ts, window) for b in bars]


# --------------------------------------------------------------------------- V3-1 funding extremes

def extreme_long_sides(zs: list[float | None], *, sign: str = "abs", threshold: float = FUNDING_Z_EXTREME) -> list[int]:
    """Long where the funding z is extreme; sign picks abs / negative / positive extremes."""
    out = []
    for z in zs:
        if z is None:
            out.append(0)
        elif sign == "abs":
            out.append(1 if abs(z) >= threshold else 0)
        elif sign == "negative":
            out.append(1 if z <= -threshold else 0)
        elif sign == "positive":
            out.append(1 if z >= threshold else 0)
        else:
            raise ValueError(sign)
    return out


def forward_returns(bars: list[Bar], idx: list[int], horizon: int) -> list[float]:
    """Close-to-close return over `horizon` bars from each index (indices with no room dropped)."""
    n = len(bars)
    return [bars[i + horizon].close / bars[i].close - 1.0 for i in idx if i + horizon < n]


def mean_t(xs: list[float]) -> dict:
    n = len(xs)
    if n == 0:
        return {"n": 0, "mean_bps": 0.0, "t": 0.0}
    mean = sum(xs) / n
    if n < 2:
        return {"n": n, "mean_bps": round(mean * 1e4, 2), "t": 0.0}
    var = sum((x - mean) ** 2 for x in xs) / (n - 1)
    t = mean / math.sqrt(var / n) if var > 0 else 0.0
    return {"n": n, "mean_bps": round(mean * 1e4, 2), "t": round(t, 2)}


def welch_t(a: list[float], b: list[float]) -> dict:
    """Welch two-sided t on mean(a) - mean(b); returns the difference in bps and the p value."""
    if len(a) < 2 or len(b) < 2:
        return {"diff_bps": None, "t": None, "p_two_sided": None}
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    va = sum((x - ma) ** 2 for x in a) / (len(a) - 1)
    vb = sum((x - mb) ** 2 for x in b) / (len(b) - 1)
    se = math.sqrt(va / len(a) + vb / len(b))
    diff = ma - mb
    if se <= 0:
        return {"diff_bps": round(diff * 1e4, 2), "t": None, "p_two_sided": None}
    t = diff / se
    return {"diff_bps": round(diff * 1e4, 2), "t": round(t, 2), "p_two_sided": round(math.erfc(abs(t) / math.sqrt(2)), 4)}


def extreme_split(bars_by_symbol: dict[str, list[Bar]], z_by_symbol: dict[str, list[float | None]], start: int,
                  *, threshold: float = FUNDING_Z_EXTREME, horizons: tuple[int, ...] = (24, 72)) -> dict:
    """Frequency and forward return of the negative vs positive extreme (required diagnostic)."""
    neg_all: list[float] = []
    pos_all: list[float] = []
    per_symbol: dict[str, dict] = {}
    per_year: dict[str, dict] = {}
    for sym, bars in bars_by_symbol.items():
        zs = z_by_symbol[sym]
        neg_idx = [i for i in range(start, len(bars)) if zs[i] is not None and zs[i] <= -threshold]
        pos_idx = [i for i in range(start, len(bars)) if zs[i] is not None and zs[i] >= threshold]
        valid = sum(1 for i in range(start, len(bars)) if zs[i] is not None)
        entry = {"bars": valid,
                 "negative": {"bars": len(neg_idx), "share": round(len(neg_idx) / valid, 4) if valid else 0.0},
                 "positive": {"bars": len(pos_idx), "share": round(len(pos_idx) / valid, 4) if valid else 0.0}}
        for label, idx in (("negative", neg_idx), ("positive", pos_idx)):
            for h in horizons:
                entry[label][f"fwd{h}h"] = mean_t(forward_returns(bars, idx, h))
            entry[label]["count_by_year"] = _count_by_year(bars, idx)
        per_symbol[sym] = entry
        for h in horizons:
            f_neg, f_pos = forward_returns(bars, neg_idx, h), forward_returns(bars, pos_idx, h)
            neg_all += f_neg
            pos_all += f_pos
            per_year.setdefault(f"fwd{h}h", {})[sym] = welch_t(f_neg, f_pos)
    pooled = {}
    for h in horizons:
        f_neg = [x for sym in bars_by_symbol for x in forward_returns(bars_by_symbol[sym],
                [i for i in range(start, len(bars_by_symbol[sym])) if z_by_symbol[sym][i] is not None
                 and z_by_symbol[sym][i] <= -threshold], h)]
        f_pos = [x for sym in bars_by_symbol for x in forward_returns(bars_by_symbol[sym],
                [i for i in range(start, len(bars_by_symbol[sym])) if z_by_symbol[sym][i] is not None
                 and z_by_symbol[sym][i] >= threshold], h)]
        pooled[f"fwd{h}h"] = {"negative": mean_t(f_neg), "positive": mean_t(f_pos),
                              "negative_minus_positive": welch_t(f_neg, f_pos)}
    return {"threshold": threshold, "horizons": list(horizons), "per_symbol": per_symbol,
            "per_symbol_tests": per_year, "pooled": pooled}


def _count_by_year(bars: list[Bar], idx: list[int]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i in idx:
        y = str(datetime.fromtimestamp(bars[i].ts / 1000, tz=timezone.utc).year)
        out[y] = out.get(y, 0) + 1
    return out


# --------------------------------------------------------------------------- V3-2a crash events

def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 else 0.5 * (s[mid - 1] + s[mid])


def crash_events(series: FlowSeries, start: int, *, r4: float = CRASH_R4, r24: float = CRASH_R24,
                 vol_mult: float = CRASH_VOL_MULT, taker_buy_max: float = CRASH_TAKER_BUY_MAX,
                 window: int = VOL_WINDOW) -> list[int]:
    """Bar indices of a crash + taker-sell spike. Every input is known at that bar's close."""
    out = []
    bars = series.bars
    for i in range(max(window, 24), len(bars)):
        if i < start:
            continue
        vol = series.volume[i]
        if vol <= 0:
            continue
        move4 = bars[i].close / bars[i - 4].close - 1.0
        if move4 > r4:
            continue
        if bars[i].close / bars[i - 24].close - 1.0 > r24:
            continue
        if vol < vol_mult * _median(series.volume[i - window:i]):
            continue
        if series.taker_buy[i] / vol > taker_buy_max:
            continue
        out.append(i)
    return out


# --------------------------------------------------------------------------- V3-2b open-interest collapse

def oi_drop_events(series: FlowSeries, start: int, *, oi_drop: float = OI_DROP_4H,
                   price_r4: float = OI_PRICE_R4) -> list[int]:
    """Bar indices where open interest collapses while price falls (long liquidations)."""
    out = []
    bars = series.bars
    for i in range(4, len(bars)):
        if i < start:
            continue
        now, prev = series.oi[i], series.oi[i - 4]
        if now is None or prev is None or prev <= 0:
            continue
        if now / prev - 1.0 > oi_drop:
            continue
        if bars[i].close / bars[i - 4].close - 1.0 > price_r4:
            continue
        out.append(i)
    return out


def event_sides(events: list[int], n: int) -> list[int]:
    sides = [0] * n
    for i in events:
        sides[i] = 1
    return sides


# --------------------------------------------------------------------------- V3-3 cross-sectional carry

@dataclass(frozen=True)
class CarryPeriod:
    ts: int  # rebalance time (close of the bar that ends there)
    ts_next: int
    shorts: tuple[str, ...]
    longs: tuple[str, ...]
    price_pnl: float  # on equity
    funding_pnl: float
    cost: float
    turnover: float  # sum |w_new - w_old|
    net: float
    spread: float = 0.0  # mean funding rate of the short legs minus the long legs, per settlement
    contrib: dict[str, float] = field(default_factory=dict)  # per-symbol net contribution (price + funding - cost)

    def to_dict(self) -> dict:
        return asdict(self)


def rebalance_grid(start_ts: int, end_ts: int, hours: int) -> list[int]:
    """Rebalance times on a UTC grid of `hours`, from the first one at/after start_ts."""
    step = hours * HOUR_MS
    t = (start_ts + step - 1) // step * step
    out = []
    while t < end_ts:
        out.append(t)
        t += step
    return out


class PriceLookup:
    """Close price at a bar-close time, built once per symbol."""

    def __init__(self, bars: list[Bar]) -> None:
        self.times = [b.close_ts for b in bars]
        self.closes = [b.close for b in bars]

    def at(self, ts: int) -> float | None:
        k = bisect.bisect_left(self.times, ts)
        if k < len(self.times) and self.times[k] == ts:
            return self.closes[k]
        return None


def carry_targets(rates: dict[str, float | None], *, legs: int = CARRY_LEGS, prev: dict[str, float] | None = None,
                  band: int | None = None, weight: float = CARRY_WEIGHT,
                  min_universe: int = MIN_UNIVERSE) -> dict[str, float]:
    """Target weights: short the highest funding, long the lowest.

    With `band` and `prev` (hysteresis) a leg already held is kept while its symbol stays in the
top/bottom `band` ranks, so a rank blip does not pay another round trip. Empty dict = skip the
period (too few symbols with a funding value).
    """
    universe = [s for s, r in rates.items() if r is not None]
    if len(universe) < min_universe:
        return {}
    ranked = sorted(universe, key=lambda s: (-rates[s], s))  # highest funding first
    if band and prev:
        held_short = [s for s in ranked if prev.get(s, 0.0) < 0]
        held_long = [s for s in ranked if prev.get(s, 0.0) > 0]
        chosen_short = [s for s in held_short if s in ranked[:band]][:legs]
        chosen_long = [s for s in held_long if s in ranked[-band:]][:legs]
        used = set(chosen_short) | set(chosen_long)
        for s in ranked:  # fill open short slots from the highest funding
            if len(chosen_short) == legs:
                break
            if s not in used:
                chosen_short.append(s)
                used.add(s)
        for s in reversed(ranked):  # fill open long slots from the lowest funding
            if len(chosen_long) == legs:
                break
            if s not in used:
                chosen_long.append(s)
                used.add(s)
    else:
        chosen_short, chosen_long = ranked[:legs], ranked[-legs:]
    weights = {s: -weight for s in chosen_short}
    weights.update({s: weight for s in chosen_long if s not in chosen_short})
    return weights


def carry_backtest(prices: dict[str, PriceLookup], tapes: dict[str, FundingTape], start_ts: int, end_ts: int, *,
                   hours: int, band: int | None = None, legs: int = CARRY_LEGS,
                   weight: float = CARRY_WEIGHT, cost_side: float = ONE_SIDE_COST,
                   min_universe: int = MIN_UNIVERSE) -> list[CarryPeriod]:
    """Simulate the market-neutral funding carry on a fixed rebalance grid."""
    grid = rebalance_grid(start_ts, end_ts, hours)
    periods: list[CarryPeriod] = []
    prev: dict[str, float] = {}
    for ts, ts_next in zip(grid, grid[1:]):
        rates = {s: tapes[s].last_rate(ts) for s in prices}
        weights = carry_targets(rates, legs=legs, prev=prev, band=band, min_universe=min_universe)
        if not weights:
            continue
        if any(prices[s].at(ts) is None or prices[s].at(ts_next) is None for s in weights):
            continue  # a held symbol lost its bar: skip the period rather than invent a price
        turnover = sum(abs(weights.get(s, 0.0) - prev.get(s, 0.0))
                       for s in set(weights) | set(prev))
        cost = cost_side * turnover
        price_pnl = 0.0
        funding_pnl = 0.0
        contrib: dict[str, float] = {}
        for sym in set(weights) | set(prev):
            sym_cost = cost_side * abs(weights.get(sym, 0.0) - prev.get(sym, 0.0))
            contrib[sym] = -sym_cost
        for sym, w in weights.items():
            p0, p1 = prices[sym].at(ts), prices[sym].at(ts_next)
            price_pnl += w * (p1 / p0 - 1.0)
            side = 1 if w > 0 else -1
            leg_funding = tapes[sym].charge(side, ts, ts_next) * abs(w)
            funding_pnl += leg_funding
            contrib[sym] += w * (p1 / p0 - 1.0) + leg_funding
        spread = 0.0
        if weights:
            short_rates = [rates[s] for s, w in weights.items() if w < 0]
            long_rates = [rates[s] for s, w in weights.items() if w > 0]
            if short_rates and long_rates:
                spread = sum(short_rates) / len(short_rates) - sum(long_rates) / len(long_rates)
        periods.append(CarryPeriod(ts=ts, ts_next=ts_next,
                                   shorts=tuple(sorted(s for s, w in weights.items() if w < 0)),
                                   longs=tuple(sorted(s for s, w in weights.items() if w > 0)),
                                   price_pnl=price_pnl, funding_pnl=funding_pnl, cost=cost,
                                   turnover=turnover, net=price_pnl + funding_pnl - cost,
                                   spread=spread, contrib=contrib))
        prev = weights
    return periods


def annualise(net: list[float], per_year: float) -> dict:
    """Annualised return, Sharpe (zero risk-free) and max drawdown from per-period net returns."""
    n = len(net)
    if n == 0:
        return {"periods": 0, "annual_return_pct": 0.0, "sharpe": 0.0, "max_drawdown_pct": 0.0}
    mean = sum(net) / n
    var = sum((x - mean) ** 2 for x in net) / (n - 1) if n > 1 else 0.0
    sd = math.sqrt(var)
    eq = peak = 1.0
    dd = 0.0
    for x in net:
        eq *= 1.0 + x
        peak = max(peak, eq)
        dd = max(dd, 1.0 - eq / peak)
    years = n / per_year
    return {"periods": n, "annual_return_pct": round(((eq ** (1.0 / years)) - 1.0) * 100, 2) if years > 0 else 0.0,
            "sharpe": round(mean / sd * math.sqrt(per_year), 2) if sd > 0 else 0.0,
            "max_drawdown_pct": round(dd * 100, 2)}


def summarise_periods(periods: list[CarryPeriod]) -> dict:
    """Trade-style summary of the per-period net returns, so the common gate applies unchanged."""
    nets = [p.net for p in periods]
    s = summarize(nets).to_dict()
    s["mean_price_bps"] = round(sum(p.price_pnl for p in periods) / len(periods) * 1e4, 2) if periods else 0.0
    s["mean_cost_bps"] = round(sum(p.cost for p in periods) / len(periods) * 1e4, 2) if periods else 0.0
    s["mean_turnover"] = round(sum(p.turnover for p in periods) / len(periods), 3) if periods else 0.0
    s["mean_gross_bps"] = round((sum(p.price_pnl + p.funding_pnl for p in periods) / len(periods)) * 1e4, 2) \
        if periods else 0.0
    s["mean_spread_bps"] = round(sum(abs(p.spread) for p in periods) / len(periods) * 1e4, 2) if periods else 0.0
    return s


def carry_by_year(periods: list[CarryPeriod]) -> dict:
    buckets: dict[str, list[float]] = {}
    for p in periods:
        y = str(datetime.fromtimestamp(p.ts / 1000, tz=timezone.utc).year)
        buckets.setdefault(y, []).append(p.net)
    return {y: {"periods": len(v), "mean_net_bps": round(sum(v) / len(v) * 1e4, 2),
                "sum_net_pct": round(sum(v) * 100, 2)} for y, v in sorted(buckets.items())}


def run_variant_trades(name: str, symbol: str, series: FlowSeries, tape: FundingTape, sides: list[int],
                       cfg: SimConfig, start: int, *, hold: int | None = None) -> list[Trade]:
    return [t for t in run_sides(name, symbol, series.bars, tape, sides, cfg, hold=hold) if t.entry_idx >= start]
