#!/usr/bin/env python3
"""Download hourly perp bars and settled funding history for offline research.

Public market data only: no keys, no account, no orders. Writes two plain CSVs per
symbol into --out (default data/history, git-ignored):

    {SYMBOL}_1h.csv       ts,open,high,low,close[,volume,taker_buy_volume]   (ts = bar open time, ms UTC)
    {SYMBOL}_funding.csv  ts,rate                     (ts = settlement time, ms UTC)

--with-flow appends the exchange's base-asset volume and taker buy base volume to the bar
file (archive source only). taker_buy_volume/volume is the taker buy share of the bar, so
(volume - taker_buy_volume) is taker sell volume; the v3 event study needs it.

Sources
  binance-archive  data.binance.vision monthly USD-M futures files, SHA-256 checked
                   against the published .CHECKSUM files (default; fast, no rate limit)
  bybit            Bybit v5 public REST (the venue the paper runners use)

Usage:
  python scripts/fetch_history.py --start 2021-01 --end 2026-11
  python scripts/fetch_history.py --source bybit --symbols BTCUSDT --start 2023-01 --end 2026-11
  python scripts/fetch_history.py --symbols BTCUSDT SOLUSDT --with-flow --start 2021-01 --end 2026-11
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HOUR_MS = 3_600_000
ARCHIVE = "https://data.binance.vision/data/futures/um/monthly"
BYBIT = "https://api.bybit.com"
UA = {"User-Agent": "trading-harness-research/1"}


def months(start: str, end: str) -> list[str]:
    y, m = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _get(url: str, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise
            if attempt == 3:
                raise
        except urllib.error.URLError:
            if attempt == 3:
                raise
        time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def parse_binance_klines(text: str, with_flow: bool = False) -> list[tuple]:
    """Archive kline CSV, with or without the header row that newer files carry.

    with_flow adds (volume, taker_buy_base) from columns 5 and 9 of the archive layout:
    open_time,open,high,low,close,volume,close_time,quote_volume,count,taker_buy_base,...
    """
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not _is_number(row[0]):
            continue
        ts = int(row[0])
        if ts > 10 ** 14:  # a few archive months are in microseconds
            ts //= 1000
        if with_flow:
            if len(row) < 10 or not (_is_number(row[5]) and _is_number(row[9])):
                raise ValueError("flow_columns_missing")
            rows.append((ts, float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                         float(row[5]), float(row[9])))
        else:
            rows.append((ts, float(row[1]), float(row[2]), float(row[3]), float(row[4])))
    return rows


def parse_binance_funding(text: str) -> list[tuple[int, float]]:
    """Archive fundingRate CSV: calc_time,funding_interval_hours,last_funding_rate."""
    rows = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not _is_number(row[0]):
            continue
        rows.append((int(row[0]), float(row[-1])))
    return rows


def _archive_file(url: str) -> str:
    blob = _get(url)
    checksum = _get(url + ".CHECKSUM").decode().split()[0].strip().lower()
    if hashlib.sha256(blob).hexdigest() != checksum:
        raise ValueError("checksum_mismatch:" + url)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if len(names) != 1:
            raise ValueError("unexpected_zip_contents:" + url)
        return zf.read(names[0]).decode()


def fetch_binance_archive(symbol: str, start: str, end: str, with_flow: bool = False) -> tuple[list, list]:
    bars: list = []
    funding: list = []
    for month in months(start, end):
        try:
            bars += parse_binance_klines(_archive_file(f"{ARCHIVE}/klines/{symbol}/1h/{symbol}-1h-{month}.zip"),
                                         with_flow=with_flow)
        except urllib.error.HTTPError as exc:
            print(f"  {symbol} klines {month}: HTTP {exc.code}, skipped", file=sys.stderr)
        try:
            funding += parse_binance_funding(_archive_file(
                f"{ARCHIVE}/fundingRate/{symbol}/{symbol}-fundingRate-{month}.zip"))
        except urllib.error.HTTPError as exc:
            print(f"  {symbol} funding {month}: HTTP {exc.code}, skipped", file=sys.stderr)
        print(f"  {symbol} {month}: {len(bars)} bars, {len(funding)} settlements", file=sys.stderr)
    return bars, funding


def _bybit(path: str, params: dict) -> list:
    data = json.loads(_get(BYBIT + path + "?" + urllib.parse.urlencode(params), timeout=20))
    if data.get("retCode") != 0:
        raise RuntimeError("bybit_public_error:" + str(data.get("retCode")))
    return data["result"]["list"]


def _ms(month: str, end: bool = False) -> int:
    y, m = map(int, month.split("-"))
    if end:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)


def fetch_bybit(symbol: str, start: str, end: str) -> tuple[list, list]:
    lo, hi = _ms(start), _ms(end, end=True) - 1
    bars: dict[int, tuple] = {}
    cursor = hi
    while cursor > lo:
        rows = _bybit("/v5/market/kline", {"category": "linear", "symbol": symbol, "interval": "60",
                                           "start": lo, "end": cursor, "limit": 1000})
        if not rows:
            break
        for r in rows:
            bars[int(r[0])] = (int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        oldest = min(int(r[0]) for r in rows)
        if oldest >= cursor:
            break
        cursor = oldest - 1
        time.sleep(0.12)
    funding: dict[int, float] = {}
    cursor = hi
    while cursor > lo:
        rows = _bybit("/v5/market/funding/history", {"category": "linear", "symbol": symbol,
                                                     "startTime": max(lo, cursor - 200 * 8 * HOUR_MS),
                                                     "endTime": cursor, "limit": 200})
        if not rows:
            cursor -= 200 * 8 * HOUR_MS
            continue
        for r in rows:
            funding[int(r["fundingRateTimestamp"])] = float(r["fundingRate"])
        oldest = min(int(r["fundingRateTimestamp"]) for r in rows)
        cursor = min(oldest - 1, cursor - 1)
        time.sleep(0.12)
    return sorted(bars.values()), sorted(funding.items())


def write(out: Path, symbol: str, bars: list, funding: list) -> None:
    """Write both CSVs through temp files, so a failed download never truncates a good file."""
    out.mkdir(parents=True, exist_ok=True)
    bars = sorted({b[0]: b for b in bars}.values())
    funding = sorted(dict(funding).items())
    flow = bool(bars) and len(bars[0]) == 7
    if flow and any(len(b) != 7 for b in bars):
        raise ValueError(f"{symbol}: mixed bar widths (flow columns present in some months only)")
    header = ["ts", "open", "high", "low", "close"] + (["volume", "taker_buy_volume"] if flow else [])
    for name, head, rows in ((f"{symbol}_1h.csv", header, bars), (f"{symbol}_funding.csv", ["ts", "rate"], funding)):
        tmp = out / (name + ".tmp")
        with open(tmp, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(head)
            w.writerows(rows)
        tmp.replace(out / name)
    gaps = sum(1 for a, b in zip(bars, bars[1:]) if b[0] - a[0] != HOUR_MS)
    cols = "bar+flow" if flow else "bar"
    print(f"{symbol}: {len(bars)} bars ({cols}, {gaps} gaps), {len(funding)} funding settlements -> {out}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=("binance-archive", "bybit"), default="binance-archive")
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--start", default="2021-01", help="first month, YYYY-MM")
    ap.add_argument("--end", default="2026-11", help="last full month, YYYY-MM")
    ap.add_argument("--out", type=Path, default=Path("data/history"))
    ap.add_argument("--with-flow", action="store_true",
                    help="also store volume and taker_buy_volume (archive source only)")
    args = ap.parse_args(argv)
    if args.with_flow and args.source != "binance-archive":
        ap.error("--with-flow needs --source binance-archive (Bybit klines carry no taker split)")
    fetch = fetch_binance_archive if args.source == "binance-archive" else fetch_bybit
    for symbol in args.symbols:
        bars, funding = (fetch(symbol, args.start, args.end, with_flow=args.with_flow)
                         if args.with_flow else fetch(symbol, args.start, args.end))
        if not bars:
            print(f"{symbol}: no bars downloaded", file=sys.stderr)
            return 1
        write(args.out, symbol, bars, funding)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
