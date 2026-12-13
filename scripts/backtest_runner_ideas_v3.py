#!/usr/bin/env python3
"""Pre-registered v3 backtest: 10-symbol breadth, flow/leverage events, funding carry.

Reads the CSVs written by scripts/fetch_history.py (bars + flow) and
scripts/fetch_open_interest.py (hourly open interest), then tests seven variants fixed in
docs/RUNNER-IDEAS-PREREG-V3.md:

  V3-1a  long whenever |funding z| >= 2 on 10 symbols        (+/-3.5% / 72 bars, 21bp taker)
  V3-1b  long only on the negative extreme (z <= -2)
  V3-1c  long only on the positive extreme (z >= 2)
  V3-2a  long after a crash with a taker-sell spike
  V3-2b  long after an open-interest collapse with price down
  V3-3a  short top-2 / long bottom-2 funding carry, every 8h, 25% per leg
  V3-3b  same basket every 24h with a top/bottom-3 retention band

  python scripts/backtest_runner_ideas_v3.py --data data/history --out docs/runner-ideas-v3

Bonferroni alpha is 0.05/7. --synthetic runs the same pipeline on generated prices and flow
to check the plumbing only; its numbers say nothing about real profitability.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.backtest_runner_ideas import pooled, stats  # noqa: E402
from strategies.proper_barrier.idea_backtest import HOUR_MS, Bar, FundingTape, Trade, summarize, year_of  # noqa: E402
from strategies.proper_barrier.idea_backtest_v3 import (BONFERRONI, CARRY_BAND, CARRY_REBALANCE_HOURS,  # noqa: E402
                                                        MIN_OBS, MIN_SYMBOL_SHARE, MIN_YEAR_SHARE,
                                                        SENSITIVITY_HOLD_BARS, SPEC_BY_NAME, TAKER_COSTS,
                                                        V3_VARIANTS, FlowSeries, PriceLookup, annualise,
                                                        carry_backtest, carry_by_year, crash_events,
                                                        event_sides, extreme_long_sides, extreme_split,
                                                        funding_z_series, oi_drop_events, oos_index,
                                                        run_variant_trades, settings, summarise_periods,
                                                        v3_config)

DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
                   "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT")
OOS_START = "2022-01-01"  # out-of-sample entrance time (prereg: first 365 days are warm-up)


def _ts(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _fmt_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def load_flow(data: Path, symbol: str) -> tuple[FlowSeries, FundingTape, dict]:
    """Bars + flow columns + hourly OI for one symbol, with flat bars for missing hours."""
    rows = []
    with open(data / f"{symbol}_1h.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            rows.append((int(row["ts"]), float(row["open"]), float(row["high"]), float(row["low"]),
                         float(row["close"]), float(row.get("volume") or 0.0),
                         float(row.get("taker_buy_volume") or 0.0)))
    rows = sorted({r[0]: r for r in rows}.values())
    if not rows or any(not (r[4] > 0 and math.isfinite(r[4])) for r in rows):
        raise ValueError(f"{symbol}: empty or invalid closes")
    bars: list[Bar] = []
    volume: list[float] = []
    taker: list[float] = []
    filled = 0
    for r in rows:
        while bars and r[0] - bars[-1].ts > HOUR_MS:  # flat bar, zero flow
            c = bars[-1].close
            bars.append(Bar(bars[-1].ts + HOUR_MS, c, c, c, c))
            volume.append(0.0)
            taker.append(0.0)
            filled += 1
        bars.append(Bar(r[0], r[1], r[2], r[3], r[4]))
        volume.append(r[5])
        taker.append(r[6])
    events = []
    fpath = data / f"{symbol}_funding.csv"
    if fpath.exists():
        with open(fpath, newline="") as fh:
            events = [(int(r["ts"]), float(r["rate"])) for r in csv.DictReader(fh)]
    oi_map: dict[int, float] = {}
    opath = data / f"{symbol}_oi.csv"
    if opath.exists():
        with open(opath, newline="") as fh:
            oi_map = {int(r["ts"]): float(r["oi"]) for r in csv.DictReader(fh)}
    oi = [oi_map.get(b.ts) for b in bars]
    summary = {"bars": len(bars), "filled_hours": filled, "funding_settlements": len(events),
               "first": _fmt_day(bars[0].ts), "last": _fmt_day(bars[-1].ts),
               "flow_columns": volume[0] is not None,
               "oi_rows": len(oi_map),
               "oi_first": _fmt_day(min(oi_map)) if oi_map else None,
               "oi_last": _fmt_day(max(oi_map)) if oi_map else None,
               "oi_missing_hours": sum(1 for x in oi if x is None)}
    return FlowSeries(symbol, bars, volume, taker, oi), FundingTape(events), summary


def synthetic_flow(symbol: str, seed: int, hours: int = 24 * 365 * 3) -> tuple[FlowSeries, FundingTape, dict]:
    """Generated prices, volume, taker split and OI: plumbing check only."""
    rng = random.Random(seed)
    t0 = _ts("2021-01-01")
    price, var = 30000.0 if symbol.startswith("BTC") else 1000.0, 0.006 ** 2
    omega = 0.05 * 0.006 ** 2
    bars, volume, taker, oi, events = [], [], [], [], []
    oi_level = 1e6
    for k in range(hours):
        r = rng.gauss(0.0, math.sqrt(var))
        var = omega + 0.05 * r * r + 0.9 * var
        new = price * math.exp(r)
        bars.append(Bar(t0 + k * HOUR_MS, price, max(price, new), min(price, new), new))
        price = new
        v = math.exp(rng.gauss(0.0, 1.0)) * (1.0 + 8.0 * abs(r))
        volume.append(v)
        taker.append(v * rng.uniform(0.3, 0.7))
        oi_level *= math.exp(rng.gauss(0.0, 0.01))
        oi.append(oi_level)
        if k % 8 == 0:
            events.append((t0 + k * HOUR_MS, rng.gauss(0.0001, 0.0002)))
    summary = {"bars": len(bars), "filled_hours": 0, "funding_settlements": len(events),
               "first": _fmt_day(bars[0].ts), "last": _fmt_day(bars[-1].ts), "flow_columns": True,
               "oi_rows": len(bars), "oi_first": _fmt_day(bars[0].ts), "oi_last": _fmt_day(bars[-1].ts),
               "oi_missing_hours": 0}
    return FlowSeries(symbol, bars, volume, taker, oi), FundingTape(events), summary


def year_share(by_year: dict) -> float:
    if not by_year:
        return 0.0
    return sum(1 for v in by_year.values() if v["mean_net_bps"] > 0) / len(by_year)


def trade_verdict(pool: dict, per_symbol: dict, spec) -> dict:
    pos_symbols = sum(1 for s in per_symbol.values() if s["trades"] > 0 and s["mean_net_bps"] > 0)
    share = pos_symbols / len(per_symbol) if per_symbol else 0.0
    ys = year_share(pool.get("by_year", {}))
    gates = {"observations": pool["trades"] >= MIN_OBS,
             "mean_positive": pool["mean_net_bps"] > 0,
             "significance": pool["p_value"] < BONFERRONI,
             "symbol_share": share >= MIN_SYMBOL_SHARE,
             "year_share": ys >= MIN_YEAR_SHARE}
    if not gates["observations"]:
        grade = "UNDERPOWERED"
    elif all(gates.values()):
        grade = "PASS"
    else:
        grade = "FAIL"
    return {"unit": spec.unit, "observations": pool["trades"], "positive_symbols": pos_symbols,
            "symbol_share": round(share, 2), "positive_year_share": round(ys, 2),
            "bonferroni_alpha": round(BONFERRONI, 6), "gates": gates, "grade": grade}


def carry_verdict(periods: list, summary: dict, annual: dict, by_year: dict, by_symbol: dict) -> dict:
    pos_symbols = sum(1 for v in by_symbol.values() if v > 0)
    share = pos_symbols / len(by_symbol) if by_symbol else 0.0
    ys = year_share(by_year)
    gates = {"observations": summary["trades"] >= MIN_OBS,
             "mean_positive": summary["mean_net_bps"] > 0,
             "significance": summary["p_value"] < BONFERRONI,
             "symbol_share": share >= MIN_SYMBOL_SHARE,
             "year_share": ys >= MIN_YEAR_SHARE,
             "annual_return_positive": annual["annual_return_pct"] > 0,
             "sharpe_positive": annual["sharpe"] > 0}
    if not gates["observations"]:
        grade = "UNDERPOWERED"
    elif all(gates.values()):
        grade = "PASS"
    else:
        grade = "FAIL"
    return {"unit": "rebalance period", "observations": summary["trades"], "positive_symbols": pos_symbols,
            "symbol_share": round(share, 2), "positive_year_share": round(ys, 2),
            "bonferroni_alpha": round(BONFERRONI, 6), "gates": gates, "grade": grade}


def event_counts(events: list[int], bars: list[Bar]) -> dict:
    by_year: dict[str, int] = {}
    for i in events:
        y = str(year_of(bars[i].ts))
        by_year[y] = by_year.get(y, 0) + 1
    return {"events": len(events), "by_year": by_year}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=Path("data/history"))
    ap.add_argument("--symbols", nargs="+", default=list(DEFAULT_SYMBOLS))
    ap.add_argument("--oos-start", default=OOS_START, help="first OOS entrance date, YYYY-MM-DD")
    ap.add_argument("--warmup-days", type=int, default=365)
    ap.add_argument("--synthetic", action="store_true", help="generated prices; plumbing check only")
    ap.add_argument("--synthetic-hours", type=int, default=24 * 365 * 3)
    ap.add_argument("--out", type=Path, default=Path("docs/runner-ideas-v3"))
    args = ap.parse_args(argv)

    cfg = v3_config(args.warmup_days)
    oos_ts = _ts(args.oos_start)
    series: dict[str, FlowSeries] = {}
    tapes: dict[str, FundingTape] = {}
    data_summary: dict[str, dict] = {}
    for i, sym in enumerate(args.symbols):
        s, tape, info = (synthetic_flow(sym, 11 + i, args.synthetic_hours) if args.synthetic
                         else load_flow(args.data, sym))
        series[sym], tapes[sym], data_summary[sym] = s, tape, info
        print(f"{sym}: {info['bars']} bars, {info['funding_settlements']} settlements, "
              f"{info['oi_rows']} OI rows", file=sys.stderr)

    zs = {sym: funding_z_series(s.bars, tapes[sym]) for sym, s in series.items()}
    starts = {sym: oos_index(s.bars, oos_ts) for sym, s in series.items()}

    # ---- trade-style variants
    trades: dict[str, dict[str, list[Trade]]] = defaultdict(dict)
    crash_idx: dict[str, list[int]] = {}
    oi_idx: dict[str, list[int]] = {}
    for sym, s in series.items():
        n = len(s.bars)
        crash_idx[sym] = crash_events(s, starts[sym])
        oi_idx[sym] = oi_drop_events(s, starts[sym])
        sides = {"V3-1a": extreme_long_sides(zs[sym], sign="abs"),
                 "V3-1b": extreme_long_sides(zs[sym], sign="negative"),
                 "V3-1c": extreme_long_sides(zs[sym], sign="positive"),
                 "V3-2a": event_sides(crash_idx[sym], n),
                 "V3-2b": event_sides(oi_idx[sym], n)}
        for name, sd in sides.items():
            trades[name][sym] = run_variant_trades(name, sym, s, tapes[sym], sd, cfg, starts[sym])

    oos: dict[str, dict] = {}
    for name in ("V3-1a", "V3-1b", "V3-1c", "V3-2a", "V3-2b"):
        spec = SPEC_BY_NAME[name]
        per_symbol = {sym: stats(ts) for sym, ts in trades[name].items()}
        pool = pooled(trades[name])
        oos[name] = {"signal": spec.signal, "note": spec.note, "unit": spec.unit,
                     "pooled": pool, "per_symbol": per_symbol,
                     "verdict": trade_verdict(pool, per_symbol, spec),
                     "exit_mix": exit_mix([t for ts in trades[name].values() for t in ts])}

    # ---- carry variants
    prices = {sym: PriceLookup(s.bars) for sym, s in series.items()}
    carry: dict[str, dict] = {}
    end_ts = max(s.bars[-1].close_ts for s in series.values())
    for name, hours in (("V3-3a", CARRY_REBALANCE_HOURS[0]), ("V3-3b", CARRY_REBALANCE_HOURS[1])):
        periods = carry_backtest(prices, tapes, oos_ts, end_ts, hours=hours,
                                 band=CARRY_BAND if name == "V3-3b" else None)
        summ = summarise_periods(periods)
        annual = annualise([p.net for p in periods], 365 * 24 / hours)
        by_year = carry_by_year(periods)
        by_symbol = {sym: round(sum(p.contrib.get(sym, 0.0) for p in periods) * 1e4, 2)
                     for sym in series}
        legs_used = {sym: sum(1 for p in periods if sym in p.shorts or sym in p.longs) for sym in series}
        long_funding_positive = sum(1 for p in periods for s in p.longs if tapes[s].last_rate(p.ts) > 0)
        carry[name] = {"signal": SPEC_BY_NAME[name].signal, "note": SPEC_BY_NAME[name].note,
                       "unit": "rebalance period", "hours": hours,
                       "pooled": summ, "annual": annual, "by_year": by_year,
                       "leg_contribution_bps": by_symbol, "legs_used": legs_used,
                       "long_legs_paying_positive_funding": long_funding_positive,
                       "verdict": carry_verdict(periods, summ, annual, by_year, by_symbol),
                       "first": _fmt_day(periods[0].ts) if periods else None,
                       "last": _fmt_day(periods[-1].ts) if periods else None}

    # ---- sensitivity (reporting only, never judged): V3-2a with a 24-bar hold
    sens = {}
    for name in ("V3-2a", "V3-2b"):
        flat = []
        for sym, s in series.items():
            sd = event_sides(crash_idx[sym] if name == "V3-2a" else oi_idx[sym], len(s.bars))
            flat += run_variant_trades(name, sym, s, tapes[sym], sd, cfg, starts[sym], hold=SENSITIVITY_HOLD_BARS)
        sens[name] = stats(flat)

    diagnostics = {
        "extreme_split": extreme_split({sym: s.bars for sym, s in series.items()}, zs, min(starts.values())),
        "crash_events": {"total": sum(len(v) for v in crash_idx.values()),
                         "per_symbol": {sym: event_counts(v, series[sym].bars) for sym, v in crash_idx.items()}},
        "oi_events": {"total": sum(len(v) for v in oi_idx.values()),
                      "per_symbol": {sym: event_counts(v, series[sym].bars) for sym, v in oi_idx.items()}},
        "sensitivity_24bar": sens,
        "oi_coverage": {sym: {k: data_summary[sym][k] for k in ("oi_rows", "oi_first", "oi_last",
                                                               "oi_missing_hours")} for sym in series},
    }

    first = min(s.bars[0].ts for s in series.values())
    last = max(s.bars[-1].ts for s in series.values())
    years = sorted({str(year_of(b.ts)) for sym, s in series.items() for b in s.bars[starts[sym]:]})
    report = {"synthetic": args.synthetic,
              "data_label": "SYNTHETIC" if args.synthetic else str(args.data),
              "prereg": "docs/RUNNER-IDEAS-PREREG-V3.md",
              "span": f"{_fmt_day(first)} .. {_fmt_day(last)} ({', '.join(args.symbols)})",
              "oos_start": args.oos_start,
              "config": {"warmup_days": args.warmup_days, "settings": settings()},
              "universe": data_summary, "year_labels": years,
              "oos": {**oos, **carry}, "diagnostics": diagnostics}
    md = markdown(report)
    print(md)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
        (args.out / "report.md").write_text(md)
    return 0


def exit_mix(trades: list[Trade]) -> dict:
    if not trades:
        return {"trades": 0, "barrier_exit_share": 0.0, "mean_hold_bars": 0.0}
    holds = [t.exit_idx - t.entry_idx for t in trades]
    return {"trades": len(trades),
            "barrier_exit_share": round(sum(1 for h in holds if h < 72) / len(holds), 3),
            "mean_hold_bars": round(sum(holds) / len(holds), 1)}


def markdown(report: dict) -> str:
    cfg = report["config"]["settings"]
    lines = [f"# Runner ideas backtest v3 ({report['data_label']})", ""]
    if report["synthetic"]:
        lines += ["**SYNTHETIC PRICES — plumbing check only, not evidence of profit or loss.**", ""]
    lines += [f"Data: {report['span']}. OOS = entries at or after {report['oos_start']}. "
              f"Trade variants: +/-{cfg['barrier_pct'] * 100:g}% barrier, {cfg['max_hold_bars']} bar max hold, "
              f"taker {cfg['taker_round_trip_bps']}bp round trip + settled funding. "
              f"Carry: {cfg['carry']['legs']} legs per side at {cfg['carry']['weight'] * 100:g}% notional, "
              f"{cfg['one_side_cost_bps']}bp per unit traded.", "",
              f"Pre-registered test (N={len(V3_VARIANTS)}, Bonferroni alpha {cfg['bonferroni_alpha']}): "
              f">= {cfg['min_observations']} observations, mean net > 0, one-sided p < alpha, "
              f">= {cfg['min_symbol_share'] * 100:g}% of symbols positive, "
              f">= {cfg['min_year_share'] * 100:g}% of OOS years positive.", "",
              "| variant | signal | unit | obs | win % | mean net bp | t | one-sided p | total % | max DD % "
              "| +sym | +years | grade |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for name in V3_VARIANTS:
        row = report["oos"][name]
        p, v = row["pooled"], row["verdict"]
        lines.append(f"| {name} | {row['signal']} | {v['unit']} | {p['trades']} | {round(p['win_rate'] * 100, 1)} | "
                     f"{p['mean_net_bps']} | {p['t_stat']} | {p['p_value']} | {p.get('total_return_pct', 0.0)} | "
                     f"{p.get('max_drawdown_pct', 0.0)} | {v['positive_symbols']}/{len(report['universe'])} | "
                     f"{v['positive_year_share']} | {v['grade']} |")
    lines += ["", "## Per symbol (OOS)", ""]
    for name in ("V3-1a", "V3-1b", "V3-1c", "V3-2a", "V3-2b"):
        row = report["oos"][name]
        lines.append(f"- **{name}**: " + ", ".join(
            f"{sym} {d['trades']}t {d['mean_net_bps']}bp" for sym, d in row["per_symbol"].items()))
    for name in ("V3-3a", "V3-3b"):
        row = report["oos"][name]
        lines.append(f"- **{name}** leg contribution: " + ", ".join(
            f"{sym} {v}bp" for sym, v in row["leg_contribution_bps"].items()))
        lines.append(f"  - annual {row['annual']['annual_return_pct']}%, Sharpe {row['annual']['sharpe']}, "
                     f"max DD {row['annual']['max_drawdown_pct']}%, mean spread "
                     f"{row['pooled']['mean_spread_bps']}bp per settlement, gross (price+funding) "
                     f"{row['pooled']['mean_gross_bps']}bp, cost {row['pooled']['mean_cost_bps']}bp "
                     f"(turnover {row['pooled']['mean_turnover']})")

    lines += ["", "## By year (mean net bps, count)", "",
              "| variant | " + " | ".join(report["year_labels"]) + " |",
              "|---|" + "---:|" * len(report["year_labels"])]
    for name in V3_VARIANTS:
        years = report["oos"][name]["pooled"].get("by_year", {})
        cells = []
        for y in report["year_labels"]:
            d = years.get(y)
            cells.append(f"{d['mean_net_bps']} ({d['trades']})" if d else "-")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")

    split = report["diagnostics"]["extreme_split"]
    lines += ["", "## Funding extreme split: negative (z<=-2) vs positive (z>=2)", ""]
    for label, key in (("negative z<=-2", "negative"), ("positive z>=2", "positive")):
        cells = " | ".join(f"fwd {h}: {split['pooled'][f'fwd{h}h'][key]['mean_bps']}bp "
                           f"(n {split['pooled'][f'fwd{h}h'][key]['n']}, t {split['pooled'][f'fwd{h}h'][key]['t']})"
                           for h in split["horizons"])
        lines.append(f"- **{label}** — {cells}")
    for h in split["horizons"]:
        d = split["pooled"][f"fwd{h}h"]["negative_minus_positive"]
        lines.append(f"- fwd{h}h negative minus positive: {d['diff_bps']}bp, t {d['t']}, "
                     f"two-sided p {d['p_two_sided']}")
    lines += ["", "| symbol | extreme bars (neg / pos) | share of bars (neg / pos) | fwd24h neg / pos | fwd72h neg / pos |",
              "|---|---:|---:|---:|---:|"]
    for sym, d in split["per_symbol"].items():
        lines.append(f"| {sym} | {d['negative']['bars']} / {d['positive']['bars']} | "
                     f"{d['negative']['share']} / {d['positive']['share']} | "
                     f"{d['negative']['fwd24h']['mean_bps']} / {d['positive']['fwd24h']['mean_bps']} | "
                     f"{d['negative']['fwd72h']['mean_bps']} / {d['positive']['fwd72h']['mean_bps']} |")

    lines += ["", "## Events", "",
              f"- crash + taker-sell events: {report['diagnostics']['crash_events']['total']} "
              f"(sensitivity at {cfg['sensitivity_hold_bars']}-bar hold: mean "
              f"{report['diagnostics']['sensitivity_24bar']['V3-2a']['mean_net_bps']}bp, "
              f"{report['diagnostics']['sensitivity_24bar']['V3-2a']['trades']} trades)",
              f"- open-interest collapse events: {report['diagnostics']['oi_events']['total']} "
              f"(sensitivity at {cfg['sensitivity_hold_bars']}-bar hold: mean "
              f"{report['diagnostics']['sensitivity_24bar']['V3-2b']['mean_net_bps']}bp, "
              f"{report['diagnostics']['sensitivity_24bar']['V3-2b']['trades']} trades)",
              "", "| symbol | crash events | OI events | OI rows | OI span | bars without OI |",
              "|---|---:|---:|---:|---|---:|"]
    for sym in report["universe"]:
        c = report["diagnostics"]["crash_events"]["per_symbol"][sym]["events"]
        o = report["diagnostics"]["oi_events"]["per_symbol"][sym]["events"]
        cov = report["diagnostics"]["oi_coverage"][sym]
        span = f"{cov['oi_first']} .. {cov['oi_last']}" if cov["oi_first"] else "none"
        lines.append(f"| {sym} | {c} | {o} | {cov['oi_rows']} | {span} | {cov['oi_missing_hours']} |")

    lines += ["", "## Gates detail", ""]
    for name in V3_VARIANTS:
        v = report["oos"][name]["verdict"]
        failed = [k for k, ok in v["gates"].items() if not ok]
        lines.append(f"- **{name}** ({v['grade']}): " +
                     ("all gates pass" if not failed else "failed " + ", ".join(failed)))

    lines += ["", "## Caveats", "",
              "- Close-bar exits only: a bar that touched +/-3.5% intrabar and came back is not captured.",
              "- One position per symbol, so overlapping events are skipped; event counts are not trade counts.",
              "- Extreme-split forward returns are sampled at every bar, so consecutive observations overlap and "
              "symbols move together: the reported t values overstate independence. The sign difference is large, "
              "but read those p values as indicative, not as independent-sample proof.",
              "- Binance funding timestamps carry a +2ms offset, so a trade entering exactly at a settlement "
              "pays it (~0.5bp per trade, does not change verdicts).",
              "- Carry leg P&L assumes both sides fill at the same close; no funding-timing slippage, no borrow "
              "limits, and the 10.5bp per unit traded is a taker assumption (a maker carry would be cheaper).",
              "- Results were read after the rules above were frozen; changing a threshold, barrier, hold, "
              "ranking rule or variant definition after seeing them makes that a new hypothesis, not evidence.",
              ""]
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
