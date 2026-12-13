#!/usr/bin/env python3
"""Pre-registered v2 backtest of the two lessons from round 1 (docs/RUNNER-IDEAS-PREREG-V2.md).

Reads the CSVs written by scripts/fetch_history.py, replays the predictive model causally
and tests six variants:

  Experiment 1 (cost/holding axis)  V2-1a  model alone, 3.5% / 72 bars, 21bp taker
                                    V2-1b  model alone, 3.5% / 72 bars, 8bp maker (upper bound)
                                    V2-1c  V2-1b + round-1 3b crowd avoidance (|z|>=1.5)
  Experiment 2 (funding extremes)   V2-2a  long whenever |funding z|>=2
                                    V2-2b  at |z|>=2 follow the prior 24-bar return
                                    V2-2c  model trades only while |z|>=2 (split vs |z|<2)

  python scripts/backtest_runner_ideas_v2.py --data data/history --out reports/runner-ideas-v2

Bonferroni alpha is 0.05/6 (six variants). The maker cost (8bp) is an UPPER BOUND: a
close-bar backtest cannot see unfilled limit orders or adverse selection.
--synthetic runs the same pipeline on generated prices to check the plumbing only.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.backtest_runner_ideas import load_symbol, oos_index, pooled, removed_stats, stats, synthetic  # noqa: E402
from strategies.proper_barrier.idea_backtest import (FundingTape, buy_hold_summary, year_of)  # noqa: E402
from strategies.proper_barrier.idea_backtest_v2 import (ALPHA, MAKER_COSTS, MIN_TRADES, MIN_YEAR_SHARE,  # noqa: E402
                                                        SPEC_BY_NAME, TAKER_COSTS, V2_VARIANTS, build_v2_sides,
                                                        filled_features, forward_return_buckets, is_extreme,
                                                        oos_trades, reprised_nets, settings, v2_config)


def v2_verdict(spec, pool: dict, per_symbol: dict, ref_pool: dict | None, removed: dict | None) -> dict:
    alpha = ALPHA / len(V2_VARIANTS)
    years = pool.get("by_year", {})
    year_share = sum(1 for v in years.values() if v["mean_net_bps"] > 0) / len(years) if years else 0.0
    each_symbol = bool(per_symbol) and all(s["mean_net_bps"] > 0 for s in per_symbol.values())
    edge = (pool["trades"] >= MIN_TRADES and pool["mean_net_bps"] > 0 and pool["p_value"] < alpha
            and each_symbol and year_share >= MIN_YEAR_SHARE)
    if ref_pool is not None:
        ref_bps, ref_label = ref_pool["mean_net_bps"], spec.reference
    elif spec.legacy_ref_bps is not None:
        ref_bps, ref_label = spec.legacy_ref_bps, "round1"
    else:
        ref_bps, ref_label = None, None
    beats = ref_bps is None or pool["mean_net_bps"] > ref_bps
    out = {"bonferroni_alpha": round(alpha, 4), "positive_year_share": round(year_share, 2),
           "positive_in_every_symbol": each_symbol, "edge_after_costs": edge,
           "reference": ref_label, "reference_mean_net_bps": ref_bps, "beats_reference": beats,
           "worth_adding": bool(edge and beats), "underpowered": pool["trades"] < MIN_TRADES}
    if spec.filter_of is not None and removed is not None:
        out["removed_trades"] = removed
        out["improves_reference"] = (removed["trades"] >= 30 and removed["mean_net_bps"] < 0
                                    and pool["mean_net_bps"] > (ref_pool or {}).get("mean_net_bps", 0.0))
    return out


def exit_mix(trades) -> dict:
    if not trades:
        return {"trades": 0, "barrier_exit_share": 0.0, "mean_hold_bars": 0.0}
    holds = [t.exit_idx - t.entry_idx for t in trades]
    return {"trades": len(trades), "barrier_exit_share": round(sum(1 for h in holds if h < 72) / len(holds), 3),
            "mean_hold_bars": round(sum(holds) / len(holds), 1)}


def split_extreme(trades, feats_by_symbol) -> dict:
    """Split the model's own trades by the funding z at their own entry bar (no position-shift artifact)."""
    extreme, other = [], []
    for t in trades:
        f = feats_by_symbol[t.symbol]
        (extreme if is_extreme(f.funding_z[t.entry_idx]) else other).append(t)
    return {"z_abs_ge_2": stats(extreme), "z_abs_lt_2": stats(other)}


def fmt_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def markdown(report: dict) -> str:
    cfg = report["config"]
    lines = [f"# Runner ideas backtest v2 ({report['data_label']})", ""]
    if report["synthetic"]:
        lines += ["**SYNTHETIC PRICES — plumbing check only, not evidence of profit or loss.**", ""]
    lines += [f"Data: {report['span']}. OOS = after first {cfg['warmup_days']} days. "
              f"All variants: +/-{cfg['settings']['barrier_pct'] * 100:g}% barrier, "
              f"{cfg['settings']['max_hold_bars']} bar max hold, target funding z "
              f"|z|>={cfg['settings']['funding_z_extreme']:g}. "
              f"Costs: taker {cfg['settings']['taker_round_trip_bps']}bp, maker "
              f"{cfg['settings']['maker_round_trip_bps']}bp round trip + settled funding.", "",
              f"Pre-registered test (N=6, Bonferroni alpha {cfg['settings']['bonferroni_alpha']}): "
              f">= {cfg['settings']['min_trades']} OOS trades, mean net > 0, one-sided p < alpha, "
              "BTC and ETH each > 0, >= 60% of OOS years positive.", "",
              "> **MAKER CAVEAT:** an 8bp round trip assumes limit orders fill. A close-bar backtest "
              "cannot see unfilled limits or adverse selection, so 8bp is an UPPER BOUND on what a "
              "maker runner could keep; the V2-1b/V2-1c numbers are the best case, not a forecast.", "",
              "| variant | signal | costs | trades | win % | mean net bp | gross bp | funding bp | t | "
              "one-sided p | total % | max DD % | +years | edge | beats ref | worth adding |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|"]
    for name in V2_VARIANTS:
        row = report["oos"][name]
        p, v = row["pooled"], row["verdict"]
        lines.append(f"| {name} | {SPEC_BY_NAME[name].signal} | {row['costs']} | {p['trades']} | "
                     f"{round(p['win_rate'] * 100, 1)} | {p['mean_net_bps']} | {p['mean_gross_bps']} | "
                     f"{p['mean_funding_bps']} | {p['t_stat']} | {p['p_value']} | {p['total_return_pct']} | "
                     f"{p['max_drawdown_pct']} | {v['positive_year_share']} | {v['edge_after_costs']} | "
                     f"{v['beats_reference']} | {v['worth_adding']} |")
    lines += ["", "Per symbol (OOS): " + " / ".join(
        f"{name}: " + ", ".join(f"{s} {d['trades']}t {d['mean_net_bps']}bp {d['total_return_pct']}%"
                                for s, d in report["oos"][name]["per_symbol"].items())
        for name in V2_VARIANTS)]

    lines += ["", "## By year (mean net bps, trade count)", "",
              "| variant | " + " | ".join(sorted(report["year_labels"])) + " |",
              "|---|" + "---:|" * len(report["year_labels"])]
    for name in V2_VARIANTS:
        years = report["oos"][name]["pooled"].get("by_year", {})
        cells = []
        for y in sorted(report["year_labels"]):
            d = years.get(y)
            cells.append(f"{d['mean_net_bps']} ({d['trades']})" if d else "-")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    lines += ["", "## Filter variants — trades removed vs kept", ""]
    for name in ("V2-1c", "V2-2c"):
        v = report["oos"][name]["verdict"]
        rem = v.get("removed_trades")
        if not rem:
            continue
        ref = v["reference"]
        lines.append(f"- **{name}** (reference {ref}): removed {rem['trades']} trades, mean "
                     f"{rem['mean_net_bps']}bp (t {rem['t_stat']}, one-sided p {rem['p_value']}); "
                     f"kept {report['oos'][name]['pooled']['trades']} trades, mean "
                     f"{report['oos'][name]['pooled']['mean_net_bps']}bp vs reference "
                     f"{v['reference_mean_net_bps']}bp. improves reference: {v.get('improves_reference')}.")
    split = report["diagnostics"].get("model_extreme_split")
    if split:
        lines += ["", "V2-1a model trades split by the funding z at their own entry bar (no position-shift artifact): "
                      f"|z|>=2 {split['z_abs_ge_2']['trades']} trades, mean {split['z_abs_ge_2']['mean_net_bps']}bp, "
                      f"p {split['z_abs_ge_2']['p_value']} / |z|<2 {split['z_abs_lt_2']['trades']} trades, mean "
                      f"{split['z_abs_lt_2']['mean_net_bps']}bp, p {split['z_abs_lt_2']['p_value']}."]

    lines += ["", "## Cost sensitivity (reporting only, not judged)", "",
              "Same fills re-priced at the other cost model.", "",
              "| variant | simulated | judged mean net bp | at 8bp maker | at 21bp taker |",
              "|---|---|---:|---:|---:|"]
    for name in V2_VARIANTS:
        s = report["oos"][name].get("cost_sensitivity", {})
        if not s:
            continue
        lines.append(f"| {name} | {report['oos'][name]['costs']} | {report['oos'][name]['pooled']['mean_net_bps']} | "
                     f"{s.get('maker_8bp', '-')} | {s.get('taker_21bp', '-')} |")

    lines += ["", "## Exit mix and funding diagnostics", "",
              "| variant | trades | barrier exit share | mean hold bars |", "|---|---:|---:|---:|"]
    for name in V2_VARIANTS:
        m = report["diagnostics"]["exit_mix"][name]
        lines.append(f"| {name} | {m['trades']} | {m['barrier_exit_share']} | {m['mean_hold_bars']} |")
    lines += ["", "Funding z bucket vs forward return (OOS, sampled every 8 bars):", "",
              "| bucket | " + " | ".join(f"fwd {h}h bp (n)" for h in sorted(report["diagnostics"]["forward"],
                                                                        key=int)) + " |",
              "|---|" + "---:|" * len(report["diagnostics"]["forward"])]
    labels = ["z<=-2", "-2<z<=-1", "-1<z<1", "1<=z<2", "z>=2"]
    for label in labels:
        cells = []
        for h in sorted(report["diagnostics"]["forward"], key=int):
            d = report["diagnostics"]["forward"][h].get(label)
            cells.append(f"{d['mean_bps']} ({d['n']})" if d else "-")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    lines += ["", "## Caveats", "",
              "- Close-bar exits only: a bar that touched +/-3.5% intrabar and came back is not captured.",
              "- The 8bp maker assumption is an upper bound (no unfilled limit orders, no adverse selection).",
              "- One position per symbol means a filter changes later entry times, so removed/kept sets "
              "are not exact complements (same caveat as round 1, note 4).",
              "- Binance funding timestamps carry a +2ms offset, so a trade entering exactly at a "
              "settlement pays it (~0.5bp per trade, does not change verdicts).",
              "- Results were read after the rules above were frozen; changing a threshold, barrier, "
              "hold or feature after seeing them makes that a new hypothesis, not evidence."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=Path("data/history"))
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--warmup-days", type=int, default=365)
    ap.add_argument("--synthetic", action="store_true", help="generated prices; plumbing check only")
    ap.add_argument("--synthetic-hours", type=int, default=24 * 365 * 3, help="hours of synthetic data per symbol")
    ap.add_argument("--out", type=Path, default=None, help="directory for report.json and report.md")
    args = ap.parse_args(argv)

    cfgs = {"taker": v2_config(TAKER_COSTS, args.warmup_days), "maker": v2_config(MAKER_COSTS, args.warmup_days)}
    series = {}
    for i, sym in enumerate(args.symbols):
        series[sym] = (synthetic(sym, 11 + i, args.synthetic_hours) if args.synthetic
                       else load_symbol(args.data, sym))

    feats, starts = {}, {}
    trades: dict[str, dict[str, list]] = defaultdict(dict)
    for sym, (bars, tape, filled) in series.items():
        print(f"{sym}: {len(bars)} bars, {len(tape.times)} funding settlements, {filled} missing hours filled",
              file=sys.stderr)
        starts[sym] = oos_index(bars, cfgs["taker"])
        ft = filled_features(bars, tape, TAKER_COSTS, args.warmup_days)
        fm = filled_features(bars, tape, MAKER_COSTS, args.warmup_days)
        feats[sym] = ft
        sides = build_v2_sides(bars, ft, fm)
        for name in V2_VARIANTS:
            cfg = cfgs[SPEC_BY_NAME[name].costs]
            trades[name][sym] = oos_trades(name, sym, bars, tape, sides[name], cfg, starts[sym])

    oos: dict[str, dict] = {}
    for name in V2_VARIANTS:
        spec = SPEC_BY_NAME[name]
        per_symbol = {sym: stats(ts) for sym, ts in trades[name].items()}
        row = {"signal": spec.signal, "costs": spec.costs, "note": spec.note,
               "pooled": pooled(trades[name]), "per_symbol": per_symbol}
        flat = [t for ts in trades[name].values() for t in ts]
        row["cost_sensitivity"] = {"maker_8bp": round(sum(reprised_nets(flat, MAKER_COSTS)) / len(flat) * 1e4, 2)
                                   if flat else 0.0,
                                   "taker_21bp": round(sum(reprised_nets(flat, TAKER_COSTS)) / len(flat) * 1e4, 2)
                                   if flat else 0.0}
        oos[name] = row
    for name in V2_VARIANTS:
        spec = SPEC_BY_NAME[name]
        ref = None
        removed = None
        if spec.reference:
            ref = oos[spec.reference]["pooled"]
        if spec.filter_of:
            removed = removed_stats([t for ts in trades[spec.filter_of].values() for t in ts],
                                    [t for ts in trades[name].values() for t in ts])
        oos[name]["verdict"] = v2_verdict(spec, oos[name]["pooled"], oos[name]["per_symbol"], ref, removed)

    bh = {sym: buy_hold_summary(bars, tape, starts[sym], cfgs["taker"]).to_dict()
          for sym, (bars, tape, _) in series.items()}
    first = min(b[0].ts for b, _, _ in series.values())
    last = max(b[-1].ts for b, _, _ in series.values())
    years = sorted({str(year_of(b.ts)) for sym, (bars, _, _) in series.items() for b in bars[starts[sym]:]})
    diagnostics = {"forward": forward_return_buckets(series, feats, starts),
                   "exit_mix": {name: exit_mix([t for ts in trades[name].values() for t in ts]) for name in V2_VARIANTS},
                   "model_extreme_split": split_extreme([t for ts in trades["V2-1a"].values() for t in ts], feats)}
    report = {"synthetic": args.synthetic,
              "data_label": "SYNTHETIC" if args.synthetic else str(args.data),
              "prereg": "docs/RUNNER-IDEAS-PREREG-V2.md",
              "span": f"{fmt_day(first)} .. {fmt_day(last)} {', '.join(args.symbols)}",
              "config": {"warmup_days": args.warmup_days, "settings": settings()},
              "year_labels": years,
              "baseline_buy_hold": bh,
              "oos": oos, "diagnostics": diagnostics}
    md = markdown(report)
    print(md)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
        (args.out / "report.md").write_text(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
