"""idea_backtest_v2.py — pre-registered second-round tests of two lessons from round 1.

Rules, costs and the pass/fail test are frozen in docs/RUNNER-IDEAS-PREREG-V2.md before
this module was first run on real prices. Pure standard library: no I/O, no clock, no network.

Round 1 (docs/RUNNER-IDEAS-PREREG.md) failed all seven variants: no variant produced a
gross edge above the 21 bps taker round trip, and funding extremes were followed by
positive 24h returns on both sides (so the contrarian short was the wrong direction).

Two lessons are tested here, six variants in total (Bonferroni alpha = 0.05 / 6):
  Experiment 1 — cost and holding-period axis (V2-1a, V2-1b, V2-1c)
    Keep the same predictive model, widen the barrier to +/-3.5% and the hold to 72 bars,
    and test whether the longer hold clears 21 bps (taker) or only 8 bps (maker).
    V2-1c adds the round-1 3b crowd-avoidance filter on top of the maker model.
  Experiment 2 — direction after a funding extreme |z| >= 2 (V2-2a, V2-2b, V2-2c)
    V2-2a buys unconditionally at an extreme (long bias), V2-2b follows the prior 24-bar
    return, V2-2c splits the model's own trades into the extreme and non-extreme windows.

The execution engine (bars, funding tape, barriers, costs, model replay, statistics) is
the round-1 module; this module only adds the v2 signals and settings so the two rounds
stay comparable.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Sequence

from strategies.proper_barrier.idea_backtest import (Bar, CostModel, Features, FundingTape, SimConfig, Trade,
                                                    build_features, run_sides)

# --------------------------------------------------------------------------- frozen settings

V2_BARRIER_PCT = 0.035
V2_MAX_HOLD_BARS = 72
FUNDING_Z_EXTREME = 2.0
FUNDING_Z_CROWDED = 1.5
MOMENTUM_BARS = 24
FUNDING_WINDOW = 90  # settlements (30 days at 8h)

TAKER_COSTS = CostModel(fee_per_side=0.00055, slip_per_side=0.0005)  # 21 bps round trip
# Maker: 2 bps fee + 2 bps conservative fill slippage per side. UPPER BOUND only — a
# close-bar backtest cannot see unfilled limit orders or adverse selection (pre-reg note).
MAKER_COSTS = CostModel(fee_per_side=0.0002, slip_per_side=0.0002)  # 8 bps round trip

V2_VARIANTS = ("V2-1a", "V2-1b", "V2-1c", "V2-2a", "V2-2b", "V2-2c")
ALPHA = 0.05
MIN_TRADES = 100
MIN_YEAR_SHARE = 0.6


@dataclass(frozen=True)
class VariantSpec:
    name: str
    signal: str
    costs: str  # "taker" | "maker": the cost model the variant was simulated with
    reference: str | None  # variant whose mean net bps must be beaten
    filter_of: str | None  # variant whose trades this one filters (for removed-trade stats)
    note: str
    legacy_ref_bps: float | None = None  # round-1 number to beat when no v2 reference exists


# Round-1 out-of-sample means (docs/runner-ideas/report.json, commit d98c361), fixed here so
# the v2 verdict can compare against them without re-running round 1.
ROUND1_MODEL_BPS = -10.34
ROUND1_CONTRARIAN_BPS = -11.91

VARIANT_SPECS: tuple[VariantSpec, ...] = (
    VariantSpec(name="V2-1a", signal="model_alone", costs="taker", reference=None, filter_of=None,
                note="predictive model alone, +/-3.5% / 72 bars, 21bp taker", legacy_ref_bps=ROUND1_MODEL_BPS),
    VariantSpec(name="V2-1b", signal="model_alone", costs="maker", reference="V2-1a", filter_of=None,
                note="predictive model alone, +/-3.5% / 72 bars, 8bp maker (upper bound)"),
    VariantSpec(name="V2-1c", signal="model_skip_crowded", costs="maker", reference="V2-1b", filter_of="V2-1b",
                note="V2-1b model skipping trades that run with |z|>=1.5 funding crowding"),
    VariantSpec(name="V2-2a", signal="extreme_long", costs="taker", reference=None, filter_of=None,
                note="long whenever |funding z|>=2, +/-3.5% / 72 bars, 21bp",
                legacy_ref_bps=ROUND1_CONTRARIAN_BPS),
    VariantSpec(name="V2-2b", signal="extreme_momentum", costs="taker", reference="V2-2a", filter_of=None,
                note="at |funding z|>=2 follow the prior 24-bar return, +/-3.5% / 72 bars, 21bp"),
    VariantSpec(name="V2-2c", signal="model_at_extremes", costs="taker", reference="V2-1a", filter_of="V2-1a",
                note="V2-1a model entering only while |funding z|>=2 (split against |z|<2)"),
)

SPEC_BY_NAME = {s.name: s for s in VARIANT_SPECS}
COSTS = {"taker": TAKER_COSTS, "maker": MAKER_COSTS}


def v2_config(costs: CostModel, warmup_days: int = 365) -> SimConfig:
    """Round-1 execution engine configured for v2 (wider barrier, longer hold, given costs)."""
    return SimConfig(barrier_pct=V2_BARRIER_PCT, max_hold_bars=V2_MAX_HOLD_BARS, warmup_days=warmup_days,
                     costs=costs, funding_window=FUNDING_WINDOW)


def settings() -> dict:
    return {"barrier_pct": V2_BARRIER_PCT, "max_hold_bars": V2_MAX_HOLD_BARS,
            "funding_window_settlements": FUNDING_WINDOW, "funding_z_extreme": FUNDING_Z_EXTREME,
            "funding_z_crowded": FUNDING_Z_CROWDED, "momentum_bars": MOMENTUM_BARS,
            "taker_round_trip_bps": round(TAKER_COSTS.round_trip * 1e4, 1),
            "maker_round_trip_bps": round(MAKER_COSTS.round_trip * 1e4, 1),
            "maker_is_upper_bound": True,
            "variants": [asdict(s) for s in VARIANT_SPECS],
            "bonferroni_alpha": round(ALPHA / len(V2_VARIANTS), 4),
            "min_trades": MIN_TRADES, "min_positive_year_share": MIN_YEAR_SHARE}


# --------------------------------------------------------------------------- v2 signals

def is_extreme(z: float | None) -> bool:
    """Funding z at or beyond +/-2: the round-1 diagnostic window that motivated experiment 2."""
    return z is not None and abs(z) >= FUNDING_Z_EXTREME


def extreme_long_sides(f: Features) -> list[int]:
    """V2-2a: long on every bar whose funding z is extreme, flat otherwise."""
    return [1 if is_extreme(z) else 0 for z in f.funding_z]


def extreme_momentum_sides(bars: Sequence[Bar], f: Features, *, k: int = MOMENTUM_BARS) -> list[int]:
    """V2-2b: at an extreme, trade in the direction of the prior k-bar return (0 if exactly flat)."""
    n = len(bars)
    sides = [0] * n
    for i in range(k, n):
        if not is_extreme(f.funding_z[i]):
            continue
        move = bars[i].close - bars[i - k].close
        sides[i] = 1 if move > 0 else -1 if move < 0 else 0
    return sides


def model_skip_crowded(f: Features, *, z_crowded: float = FUNDING_Z_CROWDED) -> list[int]:
    """V2-1c: round-1 3b — drop model trades that run with the crowded funding side."""
    out = []
    for i, side in enumerate(f.model_side):
        z = f.funding_z[i]
        crowded = z is not None and side * z >= z_crowded
        out.append(0 if (side and crowded) else side)
    return out


def model_at_extremes(f: Features) -> list[int]:
    """V2-2c: the model's own trades, kept only on bars with extreme funding."""
    return [s if is_extreme(f.funding_z[i]) else 0 for i, s in enumerate(f.model_side)]


def build_v2_sides(bars: Sequence[Bar], f_taker: Features, f_maker: Features) -> dict[str, list[int]]:
    """All six variants' per-bar sides. Model replay differs with costs, so two feature sets are passed."""
    return {"V2-1a": list(f_taker.model_side),
            "V2-1b": list(f_maker.model_side),
            "V2-1c": model_skip_crowded(f_maker),
            "V2-2a": extreme_long_sides(f_taker),
            "V2-2b": extreme_momentum_sides(bars, f_taker),
            "V2-2c": model_at_extremes(f_taker)}


def oos_trades(name: str, symbol: str, bars: Sequence[Bar], tape: FundingTape, sides: Sequence[int],
               cfg: SimConfig, oos_start: int) -> list[Trade]:
    """Run one variant and keep only trades entered out of sample."""
    return [t for t in run_sides(name, symbol, bars, tape, sides, cfg) if t.entry_idx >= oos_start]


def reprised_nets(trades: Sequence[Trade], costs: CostModel) -> list[float]:
    """Re-price the same fills at another cost model (reporting only, never judged)."""
    return [t.gross - costs.round_trip + t.funding for t in trades]


def forward_return_buckets(series: dict[str, tuple[Sequence[Bar], FundingTape, int]],
                           feats: dict[str, Features], starts: dict[str, int],
                           *, horizons: Sequence[int] = (24, 72), step: int = 8) -> dict[str, dict]:
    """Funding-z bucket vs forward return at each horizon (diagnostic, not a verdict input)."""
    edges = ((-99, -2, "z<=-2"), (-2, -1, "-2<z<=-1"), (-1, 1, "-1<z<1"), (1, 2, "1<=z<2"), (2, 99, "z>=2"))
    buckets: dict[str, dict[str, list[float]]] = {str(h): {} for h in horizons}
    for sym, (bars, _, _) in series.items():
        f = feats[sym]
        for h in horizons:
            for i in range(starts[sym], len(bars) - h, step):
                z = f.funding_z[i]
                if z is None:
                    continue
                fwd = bars[i + h].close / bars[i].close - 1.0
                for lo, hi, label in edges:
                    if lo < z <= hi:
                        buckets[str(h)].setdefault(label, []).append(fwd)
                        break
    return {h: {label: {"n": len(xs), "mean_bps": round(sum(xs) / len(xs) * 1e4, 1)}
                for label, xs in table.items() if xs}
            for h, table in buckets.items()}


def filled_features(bars: Sequence[Bar], tape: FundingTape, costs: CostModel, warmup_days: int = 365) -> Features:
    """Features for one cost model (model replay depends on barriers and fees)."""
    return build_features(bars, tape, v2_config(costs, warmup_days))
