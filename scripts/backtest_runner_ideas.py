#!/usr/bin/env python3
"""Walk-forward backtest of runner ideas 2 (meta-labelling), 3 (funding skew) and 4 (time of day).

Reads the CSVs written by scripts/fetch_history.py, replays the predictive model
causally, and compares each idea with buy-and-hold and with the model alone on the
out-of-sample window (everything after the first --warmup-days). Rules, costs and the
pass/fail test are fixed in docs/RUNNER-IDEAS-PREREG.md.

  python scripts/fetch_history.py --start 2021-01 --end 2026-11
  python scripts/backtest_runner_ideas.py --data data/history --out reports/runner-ideas

--synthetic runs the same pipeline on generated prices to check the plumbing only.
Its numbers say nothing about real profitability and are labelled as such.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategies.proper_barrier.idea_backtest import (HOUR_MS, Bar, FundingTape, SimConfig, Trade, build_all_sides,
                                                     build_features, buy_hold_summary, run_sides, summarize,
                                                     year_of)

IDEA_VARIANTS = ("2a_breakout_model_agrees", "2b_breakout_meta_learned", "3a_funding_contrarian",
                 "3b_model_skip_crowded", "4a_hour_drift_1h", "4b_model_busy_hours", "4c_model_quiet_hours")
STANDALONE = {"2a_breakout_model_agrees": "2_breakout_alone", "2b_breakout_meta_learned": "2_breakout_alone",
              "3a_funding_contrarian": None, "4a_hour_drift_1h": None}
FILTERS = {"3b_model_skip_crowded": "1_model_alone", "4b_model_busy_hours": "1_model_alone",
           "4c_model_quiet_hours": "1_model_alone"}
ALPHA = 0.05
MIN_TRADES = 100
MIN_YEAR_SHARE = 0.6


def load_symbol(data: Path, symbol: str) -> tuple[list[Bar], FundingTape, int]:
    raw = []
    with open(data / f"{symbol}_1h.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            raw.append((int(row["ts"]), float(row["open"]), float(row["high"]), float(row["low"]),
                        float(row["close"])))
    raw = sorted({r[0]: r for r in raw}.values())
    if not raw or any(not (r[4] > 0 and math.isfinite(r[4])) for r in raw):
        raise ValueError(f"{symbol}: empty or invalid closes")
    bars: list[Bar] = []
    filled = 0
    for r in raw:
        while bars and r[0] - bars[-1].ts > HOUR_MS:  # flat bar for a missing hour
            c = bars[-1].close
            bars.append(Bar(bars[-1].ts + HOUR_MS, c, c, c, c))
            filled += 1
        bars.append(Bar(*r))
    events = []
    fpath = data / f"{symbol}_funding.csv"
    if fpath.exists():
        with open(fpath, newline="") as fh:
            events = [(int(r["ts"]), float(r["rate"])) for r in csv.DictReader(fh)]
    return bars, FundingTape(events), filled


def synthetic(symbol: str, seed: int, hours: int = 24 * 365 * 3) -> tuple[list[Bar], FundingTape, int]:
    rng = random.Random(seed)
    t0 = 1609459200000  # 2021-01-01
    price, var = 30000.0 if symbol.startswith("BTC") else 1000.0, 0.006 ** 2
    omega = 0.05 * 0.006 ** 2  # GARCH(1,1), long-run hourly sd 0.6%
    bars, events = [], []
    for k in range(hours):
        r = rng.gauss(0.0, math.sqrt(var))
        var = omega + 0.05 * r * r + 0.9 * var
        new = price * math.exp(r)
        bars.append(Bar(t0 + k * HOUR_MS, price, max(price, new), min(price, new), new))
        price = new
        if k % 8 == 0:
            events.append((t0 + k * HOUR_MS, rng.gauss(0.0001, 0.0001)))
    return bars, FundingTape(events), 0


def oos_index(bars: list[Bar], cfg: SimConfig) -> int:
    cut = bars[0].ts + cfg.warmup_days * 24 * HOUR_MS
    return next((i for i, b in enumerate(bars) if b.ts >= cut), len(bars))


def stats(trades: list[Trade]) -> dict:
    return summarize([t.net for t in trades], [t.gross for t in trades], [t.funding for t in trades]).to_dict()


def pooled(trades_by_symbol: dict[str, list[Trade]]) -> dict:
    """Equal capital per symbol: the equity curve applies each trade at 1/k weight in exit order."""
    k = len(trades_by_symbol)
    all_trades = sorted((t for ts in trades_by_symbol.values() for t in ts), key=lambda t: t.entry_ts)
    base = stats(all_trades)
    eq = peak = 1.0
    dd = 0.0
    for t in sorted(all_trades, key=lambda t: (t.exit_idx, t.entry_ts)):
        eq *= 1.0 + t.net / k
        peak = max(peak, eq)
        dd = max(dd, 1.0 - eq / peak)
    base["total_return_pct"] = round((eq - 1.0) * 100, 2)
    base["max_drawdown_pct"] = round(dd * 100, 2)
    years: dict[int, list[float]] = defaultdict(list)
    for t in all_trades:
        years[year_of(t.entry_ts)].append(t.net)
    base["by_year"] = {str(y): {"trades": len(v), "mean_net_bps": round(sum(v) / len(v) * 1e4, 2),
                                "sum_net_pct": round(sum(v) * 100, 2)} for y, v in sorted(years.items())}
    return base


def removed_stats(full: list[Trade], kept: list[Trade]) -> dict:
    kept_entries = {(t.symbol, t.entry_idx) for t in kept}
    gone = [t for t in full if (t.symbol, t.entry_idx) not in kept_entries]
    return stats(gone)


def verdict(name: str, pool: dict, per_symbol: dict, ref: dict | None, removed: dict | None) -> dict:
    k = len(IDEA_VARIANTS)
    alpha = ALPHA / k
    years = pool["by_year"]
    year_share = sum(1 for v in years.values() if v["mean_net_bps"] > 0) / len(years) if years else 0.0
    each_symbol = all(s["mean_net_bps"] > 0 for s in per_symbol.values())
    edge = (pool["trades"] >= MIN_TRADES and pool["mean_net_bps"] > 0 and pool["p_value"] < alpha
            and each_symbol and year_share >= MIN_YEAR_SHARE)
    out = {"bonferroni_alpha": round(alpha, 4), "positive_year_share": round(year_share, 2),
           "positive_in_every_symbol": each_symbol, "edge_after_costs": edge}
    if name in FILTERS and removed is not None and ref is not None:
        # A filter helps when the trades it removes lose money, significantly, and the rest beat the model.
        helps = (removed["trades"] >= 30 and removed["mean_net_bps"] < 0 and removed["p_value"] > 1 - alpha
                 and pool["mean_net_bps"] > ref["mean_net_bps"])
        out["removed_trades"] = removed
        out["improves_model"] = helps
        out["worth_adding"] = helps
    else:
        beats_ref = ref is None or pool["mean_net_bps"] > ref["mean_net_bps"]
        out["beats_reference"] = beats_ref
        out["worth_adding"] = edge and beats_ref
    return out


def diagnostics(series: dict[str, tuple[list[Bar], FundingTape, int]], feats: dict, starts: dict) -> dict:
    hours: dict[int, list[float]] = defaultdict(list)
    buckets: dict[str, list[float]] = defaultdict(list)
    edges = ((-99, -2, "z<=-2"), (-2, -1, "-2<z<=-1"), (-1, 1, "-1<z<1"), (1, 2, "1<=z<2"), (2, 99, "z>=2"))
    for sym, (bars, _, _) in series.items():
        f = feats[sym]
        for i in range(max(1, starts[sym]), len(bars)):
            hours[f.hour_next[i - 1]].append(f.ret[i])
        for i in range(starts[sym], len(bars) - 24, 8):
            z = f.funding_z[i]
            if z is None:
                continue
            fwd = bars[i + 24].close / bars[i].close - 1.0
            for lo, hi, label in edges:
                if lo < z <= hi or (label == "z>=2" and z >= 2) or (label == "1<=z<2" and 1 <= z < 2):
                    buckets[label].append(fwd)
                    break
    hour_table = {}
    for h in range(24):
        xs = hours[h]
        if len(xs) < 2:
            continue
        m = sum(xs) / len(xs)
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
        hour_table[str(h)] = {"n": len(xs), "mean_bps": round(m * 1e4, 2),
                              "t": round(m / (sd / math.sqrt(len(xs))), 2) if sd else 0.0,
                              "mean_abs_bps": round(sum(abs(x) for x in xs) / len(xs) * 1e4, 1)}
    fund_table = {k: {"n": len(v), "fwd24h_mean_bps": round(sum(v) / len(v) * 1e4, 1)}
                  for k, v in buckets.items() if v}
    return {"hour_of_day_utc_oos": hour_table, "funding_z_forward_24h_oos": fund_table}


def markdown(report: dict) -> str:
    lines = [f"# Runner ideas backtest ({report['data_label']})", ""]
    if report["synthetic"]:
        lines += ["**SYNTHETIC PRICES — plumbing check only, not evidence of profit or loss.**", ""]
    lines += [f"Data: {report['span']}. OOS = after first {report['config']['warmup_days']} days. "
              f"Costs {report['config']['round_trip_bps']} bps round trip + settled funding.", "",
              "| strategy | trades | mean net bps | t | total % | max DD % | win % | edge | worth adding |",
              "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for name, row in report["oos"].items():
        p = row["pooled"]
        v = row.get("verdict", {})
        lines.append(f"| {name} | {p['trades']} | {p['mean_net_bps']} | {p['t_stat']} | {p['total_return_pct']} | "
                     f"{p['max_drawdown_pct']} | {round(p['win_rate'] * 100, 1)} | "
                     f"{v.get('edge_after_costs', '-')} | {v.get('worth_adding', '-')} |")
    lines += ["", "Per symbol (OOS): " + ", ".join(
        f"{name}: " + " / ".join(f"{s} {d['trades']}t {d['mean_net_bps']}bps {d['total_return_pct']}%"
                                  for s, d in row["per_symbol"].items())
        for name, row in report["oos"].items())]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=Path("data/history"))
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--warmup-days", type=int, default=365)
    ap.add_argument("--synthetic", action="store_true", help="generated prices; plumbing check only")
    ap.add_argument("--out", type=Path, default=None, help="directory for report.json and report.md")
    args = ap.parse_args(argv)
    cfg = SimConfig(warmup_days=args.warmup_days)

    series = {}
    for i, sym in enumerate(args.symbols):
        series[sym] = synthetic(sym, 11 + i) if args.synthetic else load_symbol(args.data, sym)
    feats, starts, sides, trades = {}, {}, {}, defaultdict(dict)
    for sym, (bars, tape, filled) in series.items():
        print(f"{sym}: {len(bars)} bars, {len(tape.times)} funding settlements, {filled} missing hours filled",
              file=sys.stderr)
        starts[sym] = oos_index(bars, cfg)
        feats[sym] = build_features(bars, tape, cfg)
        sides[sym] = build_all_sides(bars, tape, feats[sym], cfg, starts[sym])
        for name, (s, hold) in sides[sym].items():
            trades[name][sym] = [t for t in run_sides(name, sym, bars, tape, s, cfg, hold=hold)
                                 if t.entry_idx >= starts[sym]]

    oos: dict[str, dict] = {}
    bh = {sym: buy_hold_summary(bars, tape, starts[sym], cfg).to_dict() for sym, (bars, tape, _) in series.items()}
    oos["0_buy_hold"] = {"pooled": {**{k: round(sum(b[k] for b in bh.values()) / len(bh), 2)
                                       for k in ("mean_net_bps", "total_return_pct", "max_drawdown_pct")},
                                    "trades": len(bh), "t_stat": 0.0, "win_rate": 0.0, "p_value": 1.0,
                                    "by_year": {}},
                         "per_symbol": bh}
    for name in trades:
        per_symbol = {sym: stats(ts) for sym, ts in trades[name].items()}
        oos[name] = {"pooled": pooled(trades[name]), "per_symbol": per_symbol}
    for name in IDEA_VARIANTS:
        ref_name = STANDALONE.get(name) if name in STANDALONE else FILTERS.get(name)
        ref = oos[ref_name]["pooled"] if ref_name else None
        removed = None
        if name in FILTERS:
            removed = removed_stats([t for ts in trades[ref_name].values() for t in ts],
                                    [t for ts in trades[name].values() for t in ts])
        oos[name]["verdict"] = verdict(name, oos[name]["pooled"], oos[name]["per_symbol"], ref, removed)
        oos[name]["verdict"]["reference"] = ref_name

    first = min(b[0].ts for b, _, _ in series.values())
    last = max(b[-1].ts for b, _, _ in series.values())
    from datetime import datetime, timezone
    fmt = lambda ms: datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    report = {"synthetic": args.synthetic,
              "data_label": "SYNTHETIC" if args.synthetic else str(args.data),
              "span": f"{fmt(first)} .. {fmt(last)} {', '.join(args.symbols)}",
              "config": {"barrier_pct": cfg.barrier_pct, "max_hold_bars": cfg.max_hold_bars,
                         "warmup_days": cfg.warmup_days, "round_trip_bps": round(cfg.costs.round_trip * 1e4, 1),
                         "variants_tested": len(IDEA_VARIANTS)},
              "oos": oos, "diagnostics": diagnostics(series, feats, starts)}
    md = markdown(report)
    print(md)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
        (args.out / "report.md").write_text(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
