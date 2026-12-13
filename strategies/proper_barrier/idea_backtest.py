"""idea_backtest.py — offline walk-forward tests of three ideas for the predictive runner.

Pure standard library: no I/O, no clock, no network. The script
scripts/backtest_runner_ideas.py feeds it real hourly bars and settled funding
history (scripts/fetch_history.py) and writes the report.

Ideas under test (rules fixed in docs/RUNNER-IDEAS-PREREG.md before any real data
was seen):
  2. meta-labelling: a plain 24h breakout proposes trades, the existing predictive
     model (2a) or a walk-forward logistic meta-model (2b) decides whether to take them
  3. funding skew: contrarian entries when the settled funding rate is extreme
     against its own last 30 days (3a), or skipping model trades that go with the
     crowded side (3b)
  4. time of day: an hour-of-day drift rule refitted each month (4a), and the model
     trading only at busy hours (4b) or only outside them (4c)
Baselines: buy-and-hold and the current predictive model alone.

Execution model (all strategies): one position per symbol, entered at a bar close,
closed at the first later close that is +/-B away or after H bars (same close-based
rule as the runner), taker fee + slippage on both sides, and the funding actually
settled while the position was open.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Callable, Sequence

from strategies.proper_barrier.model import predict_barrier_up_prob
from strategies.proper_barrier.predictive import (ModelState, PredictiveConfig, barrier_outcome, decide, forget,
                                                  logit, predict_from_estimate, resolve, sensory_step)

HOUR_MS = 3_600_000
MONTH_BARS = 720
ACTIVE_HOURS_UTC = frozenset({0, 1, 2, 13, 14, 15, 7, 23})  # Asia open, US open, last hour before 00/08/16 funding


@dataclass(frozen=True)
class Bar:
    ts: int  # open time, ms UTC
    open: float
    high: float
    low: float
    close: float

    @property
    def close_ts(self) -> int:
        return self.ts + HOUR_MS


@dataclass(frozen=True)
class CostModel:
    fee_per_side: float = 0.00055  # same VIP-0 taker assumption as the paper runners
    slip_per_side: float = 0.0005  # same modelled slippage as the paper runners

    @property
    def round_trip(self) -> float:
        return 2.0 * (self.fee_per_side + self.slip_per_side)


@dataclass(frozen=True)
class SimConfig:
    barrier_pct: float = 0.02
    max_hold_bars: int = 24
    warmup_days: int = 365  # everything before this is in-sample / training only
    costs: CostModel = field(default_factory=CostModel)
    breakout_bars: int = 24
    funding_window: int = 90  # settlements (30 days at 8h)
    funding_z_entry: float = 2.0
    funding_z_crowded: float = 1.5
    hour_t_min: float = 2.0
    meta_min_events: int = 150
    meta_ridge: float = 1.0


class FundingTape:
    """Settled funding history. Long pays ``rate * notional`` at each settlement when rate > 0."""

    def __init__(self, events: Sequence[tuple[int, float]]) -> None:
        clean = sorted({int(t): float(r) for t, r in events if math.isfinite(float(r))}.items())
        self.times = [t for t, _ in clean]
        self.rates = [r for _, r in clean]
        self._prefix = [0.0]
        for r in self.rates:
            self._prefix.append(self._prefix[-1] + r)

    def last_rate(self, ts: int) -> float:
        k = bisect.bisect_right(self.times, ts) - 1
        return self.rates[k] if k >= 0 else 0.0

    def charge(self, side: int, entry_ts: int, exit_ts: int) -> float:
        """Funding P&L per unit notional for settlements in (entry_ts, exit_ts]."""
        lo = bisect.bisect_right(self.times, entry_ts)
        hi = bisect.bisect_right(self.times, exit_ts)
        return -side * (self._prefix[hi] - self._prefix[lo])

    def zscore(self, ts: int, window: int) -> float | None:
        hi = bisect.bisect_right(self.times, ts)
        lo = max(0, hi - window)
        if hi - lo < window // 3:
            return None
        xs = self.rates[lo:hi]
        mean = sum(xs) / len(xs)
        sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / len(xs))
        if sd < 1e-9:
            return 0.0
        return (xs[-1] - mean) / sd


@dataclass(frozen=True)
class Trade:
    strategy: str
    symbol: str
    entry_idx: int
    exit_idx: int
    entry_ts: int  # entry time = close time of the entry bar
    side: int
    gross: float
    funding: float
    cost: float
    net: float


def simulate_one(bars: Sequence[Bar], tape: FundingTape, i: int, side: int, cfg: SimConfig, *,
                 hold: int | None = None) -> tuple[int, float, float] | None:
    """(exit index, gross, funding) of one trade entered at close i, or None if it never closes."""
    entry = bars[i].close
    n = len(bars)
    for j in range(i + 1, n):
        if hold is not None:
            if j - i < hold:
                continue
        else:
            move = (bars[j].close - entry) / entry
            if abs(move) < cfg.barrier_pct and j - i < cfg.max_hold_bars:
                continue
        gross = side * (bars[j].close - entry) / entry
        return j, gross, tape.charge(side, bars[i].close_ts, bars[j].close_ts)
    return None


def run_sides(name: str, symbol: str, bars: Sequence[Bar], tape: FundingTape, sides: Sequence[int],
              cfg: SimConfig, *, hold: int | None = None) -> list[Trade]:
    """One position at a time; enter on a non-zero side while flat."""
    trades: list[Trade] = []
    i = 0
    n = len(bars)
    cost = cfg.costs.round_trip
    while i < n - 1:
        side = sides[i]
        if side == 0:
            i += 1
            continue
        res = simulate_one(bars, tape, i, side, cfg, hold=hold)
        if res is None:
            break
        j, gross, fund = res
        trades.append(Trade(name, symbol, i, j, bars[i].close_ts, side, gross, fund, cost, gross - cost + fund))
        i = j  # may re-enter at the exit close
    return trades


# --------------------------------------------------------------------------- features

@dataclass
class Features:
    p_model: list[float]
    trend_z: list[float]
    fade_z: list[float]
    model_side: list[int]
    breakout: list[int]
    funding_z: list[float | None]
    vol_ratio: list[float]
    hour_next: list[int]  # UTC hour of the bar that follows bar i (= hour of the close time)
    ret: list[float]  # log return of bar i (close i-1 -> close i)


def model_path(bars: Sequence[Bar], tape: FundingTape, cfg: SimConfig,
               pcfg: PredictiveConfig | None = None) -> tuple[list[float], list[float], list[float], list[int]]:
    """Replay the predictive runner causally: p_model, trend_z, fade_z and its own action per bar."""
    pcfg = (pcfg or PredictiveConfig()).validate()
    closes = [b.close for b in bars]
    n = len(closes)
    state = ModelState.initial(pcfg)
    need = max(pcfg.lookback, 24) + 2
    friction = cfg.costs.round_trip + 0.0003  # the runner's friction: fees + slippage + 3 bps expected funding
    p_out = [0.5] * n
    tz = [0.0] * n
    fz = [0.0] * n
    act = [0] * n
    pending: list[tuple[int, float, tuple, float, float, str]] = []
    for t in range(need, n):
        sensory_step(state, closes[t + 1 - need:t + 1], pcfg)
        still = []
        for idx, entry, x, p_base, p_model, regime in pending:
            elapsed = t - idx
            outcome = barrier_outcome(entry, closes[t], elapsed, barrier_pct=cfg.barrier_pct,
                                      max_hold_bars=cfg.max_hold_bars)
            if outcome is None:
                still.append((idx, entry, x, p_base, p_model, regime))
                continue
            resolve(state, x, p_base, p_model, outcome, weight=1.0 / max(1, elapsed), regime=regime)
        pending = still
        forget(state, pcfg)
        est = predict_barrier_up_prob(closes[t + 1 - need:t + 1], funding_rate=tape.last_rate(bars[t].close_ts),
                                      lookback=pcfg.lookback)
        pred = predict_from_estimate(state, est)
        pending.append((t, closes[t], pred.features, pred.p_base, pred.p_model, pred.regime))
        d = decide(state, pred, pcfg, barrier_pct=cfg.barrier_pct, friction_pct=friction)
        p_out[t], tz[t], fz[t] = pred.p_model, est.trend_z, est.fade_z
        act[t] = 1 if d.action == "long" else -1 if d.action == "short" else 0
    return p_out, tz, fz, act


def build_features(bars: Sequence[Bar], tape: FundingTape, cfg: SimConfig,
                   pcfg: PredictiveConfig | None = None) -> Features:
    n = len(bars)
    closes = [b.close for b in bars]
    p_model, trend_z, fade_z, act = model_path(bars, tape, cfg, pcfg)
    k = cfg.breakout_bars
    breakout = [0] * n
    for i in range(k, n):
        window = closes[i - k:i]
        if closes[i] > max(window):
            breakout[i] = 1
        elif closes[i] < min(window):
            breakout[i] = -1
    ret = [0.0] + [math.log(closes[i] / closes[i - 1]) for i in range(1, n)]
    s1 = [0.0]
    s2 = [0.0]
    for r in ret:
        s1.append(s1[-1] + r)
        s2.append(s2[-1] + r * r)

    def sd(i: int, w: int) -> float:
        lo = max(1, i + 1 - w)
        m = i + 1 - lo
        if m < 2:
            return 0.0
        mean = (s1[i + 1] - s1[lo]) / m
        return math.sqrt(max((s2[i + 1] - s2[lo]) / m - mean * mean, 0.0))

    vol_ratio = []
    for i in range(n):
        long_sd = sd(i, MONTH_BARS)
        vol_ratio.append(sd(i, 24) / long_sd if long_sd > 0 else 1.0)
    funding_z = [tape.zscore(b.close_ts, cfg.funding_window) for b in bars]
    hour_next = [datetime.fromtimestamp(b.close_ts / 1000, tz=timezone.utc).hour for b in bars]
    return Features(p_model, trend_z, fade_z, act, breakout, funding_z, vol_ratio, hour_next, ret)


# --------------------------------------------------------------------------- logistic (stdlib)

def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    m = len(b)
    aug = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(m):
        piv = max(range(c, m), key=lambda r: abs(aug[r][c]))
        aug[c], aug[piv] = aug[piv], aug[c]
        if abs(aug[c][c]) < 1e-12:
            raise ValueError("singular")
        for r in range(m):
            if r != c:
                f = aug[r][c] / aug[c][c]
                for k in range(c, m + 1):
                    aug[r][k] -= f * aug[c][k]
    return [aug[i][m] / aug[i][i] for i in range(m)]


def fit_logistic(xs: Sequence[Sequence[float]], ys: Sequence[int], *, ridge: float = 1.0,
                 iters: int = 25, start: Sequence[float] | None = None) -> list[float]:
    """L2-penalised logistic regression by Newton steps; feature 0 is the unpenalised bias."""
    d = len(xs[0])
    w = list(start) if start is not None else [0.0] * d
    for _ in range(iters):
        grad = [ridge * w[k] if k else 0.0 for k in range(d)]
        hess = [[(ridge if (r == c and r) else 0.0) for c in range(d)] for r in range(d)]
        for x, y in zip(xs, ys):
            z = sum(wk * xk for wk, xk in zip(w, x))
            p = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
            g = p - y
            h = max(p * (1 - p), 1e-6)
            for r in range(d):
                grad[r] += g * x[r]
                hr = h * x[r]
                row = hess[r]
                for c in range(r, d):
                    row[c] += hr * x[c]
        for r in range(d):
            for c in range(r):
                hess[r][c] = hess[c][r]
        for r in range(d):
            hess[r][r] += 1e-8
        step = _solve(hess, grad)
        w = [wk - sk for wk, sk in zip(w, step)]
        if max(abs(s) for s in step) < 1e-7:
            break
    return w


def predict_logistic(w: Sequence[float], x: Sequence[float]) -> float:
    z = sum(wk * xk for wk, xk in zip(w, x))
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def _clip3(v: float) -> float:
    return max(-1.0, min(1.0, v / 3.0))


def meta_features(f: Features, i: int, side: int) -> list[float]:
    fz = f.funding_z[i]
    h = f.hour_next[i]
    return [1.0, side * logit(f.p_model[i]), side * _clip3(f.trend_z[i]), side * _clip3(f.fade_z[i]),
            side * _clip3(fz) if fz is not None else 0.0, math.log(max(f.vol_ratio[i], 1e-3)),
            math.sin(2 * math.pi * h / 24), math.cos(2 * math.pi * h / 24)]


# --------------------------------------------------------------------------- strategies

def sides_meta_learned(bars: Sequence[Bar], tape: FundingTape, f: Features, cfg: SimConfig,
                       oos_start: int) -> list[int]:
    """Idea 2b: walk-forward meta-model on breakout events, refit every 30 days, label = net > 0.

    Only events whose trade had already closed before the refit bar are used (no label leakage).
    """
    n = len(bars)
    cost = cfg.costs.round_trip
    threshold = 0.5 + cost / (2 * cfg.barrier_pct)
    events: list[tuple[int, int, list[float], int]] = []  # (entry, exit, x, label)
    for i in range(n):
        side = f.breakout[i]
        if side == 0:
            continue
        res = simulate_one(bars, tape, i, side, cfg)
        if res is None:
            continue
        j, gross, fund = res
        events.append((i, j, meta_features(f, i, side), 1 if gross - cost + fund > 0 else 0))
    sides = [0] * n
    weights: list[float] | None = None
    refit_at = oos_start
    by_entry = {e[0]: e for e in events}
    for i in range(oos_start, n):
        if i >= refit_at:
            train = [(x, y) for e_i, e_j, x, y in events if e_j <= i]
            if len(train) >= cfg.meta_min_events and 0 < sum(y for _, y in train) < len(train):
                weights = fit_logistic([x for x, _ in train], [y for _, y in train], ridge=cfg.meta_ridge,
                                       start=weights)
            else:
                weights = None
            refit_at = i + MONTH_BARS
        if weights is None or i not in by_entry:
            continue
        if predict_logistic(weights, by_entry[i][2]) > threshold:
            sides[i] = f.breakout[i]
    return sides


def sides_hour_drift(f: Features, cfg: SimConfig, oos_start: int) -> list[int]:
    """Idea 4a: per UTC hour mean return over all past bars; trade the sign for one bar when |t| >= t_min."""
    n = len(f.ret)
    sides = [0] * n
    sums = [0.0] * 24
    sq = [0.0] * 24
    cnt = [0] * 24
    # bar k's return is earned during hour hour_of_open(k) = hour_next[k-1]
    def add(k: int) -> None:
        h = f.hour_next[k - 1]
        r = f.ret[k]
        sums[h] += r
        sq[h] += r * r
        cnt[h] += 1
    for k in range(1, oos_start):
        add(k)
    signs = [0] * 24
    refit_at = oos_start
    for i in range(oos_start, n):
        if i >= refit_at:
            for h in range(24):
                if cnt[h] > 30:
                    mean = sums[h] / cnt[h]
                    var = max(sq[h] / cnt[h] - mean * mean, 1e-18)
                    t = mean / math.sqrt(var / cnt[h])
                    signs[h] = (1 if t > 0 else -1) if abs(t) >= cfg.hour_t_min else 0
            refit_at = i + MONTH_BARS
        sides[i] = signs[f.hour_next[i]]
        add(i)  # bar i is now known
    return sides


def build_all_sides(bars: Sequence[Bar], tape: FundingTape, f: Features, cfg: SimConfig,
                    oos_start: int) -> dict[str, tuple[list[int], int | None]]:
    n = len(bars)
    model = f.model_side

    def keep(cond: Callable[[int], bool], base: Sequence[int]) -> list[int]:
        return [s if (s and cond(i)) else 0 for i, s in enumerate(base)]

    def crowded(i: int, s: int) -> bool:
        z = f.funding_z[i]
        return z is not None and s * z >= cfg.funding_z_crowded

    funding_contra = []
    for z in f.funding_z:
        if z is None:
            funding_contra.append(0)
        elif z >= cfg.funding_z_entry:
            funding_contra.append(-1)
        elif z <= -cfg.funding_z_entry:
            funding_contra.append(1)
        else:
            funding_contra.append(0)
    return {
        "1_model_alone": (list(model), None),
        "2_breakout_alone": (list(f.breakout), None),
        "2a_breakout_model_agrees": (keep(lambda i: (f.p_model[i] - 0.5) * f.breakout[i] > 0, f.breakout), None),
        "2b_breakout_meta_learned": (sides_meta_learned(bars, tape, f, cfg, oos_start), None),
        "3a_funding_contrarian": (funding_contra, None),
        "3b_model_skip_crowded": ([0 if (s and crowded(i, s)) else s for i, s in enumerate(model)], None),
        "4a_hour_drift_1h": (sides_hour_drift(f, cfg, oos_start), 1),
        "4b_model_busy_hours": (keep(lambda i: f.hour_next[i] in ACTIVE_HOURS_UTC, model), None),
        "4c_model_quiet_hours": (keep(lambda i: f.hour_next[i] not in ACTIVE_HOURS_UTC, model), None),
    }


# --------------------------------------------------------------------------- statistics

@dataclass(frozen=True)
class Summary:
    trades: int
    win_rate: float
    mean_net_bps: float
    mean_gross_bps: float
    mean_funding_bps: float
    t_stat: float
    p_value: float  # one-sided, mean net > 0, normal approximation
    total_return_pct: float  # compounded, full equity per trade, 1x
    max_drawdown_pct: float

    def to_dict(self) -> dict:
        return asdict(self)


def summarize(nets: Sequence[float], gross: Sequence[float] = (), funding: Sequence[float] = ()) -> Summary:
    n = len(nets)
    if n == 0:
        return Summary(0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    mean = sum(nets) / n
    var = sum((x - mean) ** 2 for x in nets) / (n - 1) if n > 1 else 0.0
    t = mean / math.sqrt(var / n) if var > 0 else 0.0
    p = 0.5 * math.erfc(t / math.sqrt(2))
    eq = peak = 1.0
    dd = 0.0
    for x in nets:
        eq *= 1.0 + x
        peak = max(peak, eq)
        dd = max(dd, 1.0 - eq / peak)
    return Summary(n, round(sum(1 for x in nets if x > 0) / n, 4), round(mean * 1e4, 2),
                   round(sum(gross) / n * 1e4, 2) if gross else 0.0,
                   round(sum(funding) / n * 1e4, 2) if funding else 0.0,
                   round(t, 2), round(p, 4), round((eq - 1.0) * 100, 2), round(dd * 100, 2))


def buy_hold_summary(bars: Sequence[Bar], tape: FundingTape, start: int, cfg: SimConfig) -> Summary:
    """Long from close[start] to the last close, one round trip of cost and real funding."""
    if start >= len(bars) - 1:
        return summarize([])
    entry = bars[start].close
    peak = entry
    dd = 0.0
    for b in bars[start:]:
        peak = max(peak, b.close)
        dd = max(dd, 1.0 - b.close / peak)
    gross = bars[-1].close / entry - 1.0
    fund = tape.charge(1, bars[start].close_ts, bars[-1].close_ts)
    net = gross - cfg.costs.round_trip + fund
    return Summary(1, 1.0 if net > 0 else 0.0, round(net * 1e4, 2), round(gross * 1e4, 2), round(fund * 1e4, 2),
                   0.0, 1.0, round(net * 100, 2), round(dd * 100, 2))


def year_of(ts: int) -> int:
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).year
