#!/usr/bin/env python3
"""Download hourly open interest for offline research (Binance USD-M daily metrics archive).

The v3 event study asks whether a deleveraging event (open interest collapsing) is followed
by a bounce that clears the 21 bps round trip. Open interest is not in the kline archive, so
this script reads `data.binance.vision/data/futures/um/daily/metrics`, which holds one 5-minute
row per day with `sum_open_interest` (base) and `sum_open_interest_value` (USDT).

Availability (checked 2026-12-14 with the bucket listing): BTCUSDT starts 2020-09-01, every
other USDT pair used here starts 2021-12-01. There is no monthly metrics archive, so one file
per symbol per day has to be fetched; the script is resumable so a run can be split across
several invocations.

Output (default data/history, git-ignored):

    {SYMBOL}_oi.csv   ts,oi,oi_value   ts = hour open time (ms UTC), value = the last 5-minute
                                        sample inside that hour (open interest at the hour end)

Usage:
  python scripts/fetch_open_interest.py --symbols BTCUSDT ETHUSDT --start 2021-12-01 --end 2026-11-30
  python scripts/fetch_open_interest.py --symbols BTCUSDT --start 2021-12-01 --end 2022-06-30
  python scripts/fetch_open_interest.py --finalize            # write the final CSVs

Integrity: the zip's own CRC is checked while reading, and a short or empty file is a hard
error. `--verify-checksums` additionally compares the published .CHECKSUM (one extra request
per day), which is only worth it for a spot check.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HOUR_MS = 3_600_000
DAILY = "https://data.binance.vision/data/futures/um/daily/metrics"
UA = {"User-Agent": "trading-harness-research/1"}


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


def days(start: str, end: str) -> list[str]:
    y, m, d = map(int, start.split("-"))
    ey, em, ed = map(int, end.split("-"))
    cur, last = date(y, m, d), date(ey, em, ed)
    out = []
    while cur <= last:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _is_number(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def parse_metrics(text: str) -> list[tuple[int, float, float]]:
    """5-minute metrics CSV -> [(epoch ms, sum_open_interest, sum_open_interest_value)]."""
    rows = []
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) < 4 or parts[0].startswith("create_time"):
            continue
        try:
            stamp = datetime.strptime(parts[0].strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not (_is_number(parts[2]) and _is_number(parts[3])):
            continue
        rows.append((int(stamp.timestamp() * 1000), float(parts[2]), float(parts[3])))
    return rows


def to_hourly(rows: list[tuple[int, float, float]]) -> list[tuple[int, float, float]]:
    """Last 5-minute sample inside each hour (open interest at the hour end)."""
    last: dict[int, tuple[int, float, float]] = {}
    for ts, oi, val in rows:
        hour = ts // HOUR_MS * HOUR_MS
        prev = last.get(hour)
        if prev is None or ts >= prev[0]:
            last[hour] = (ts, oi, val)
    return [(hour, oi, val) for hour, (_, oi, val) in sorted(last.items())]


def fetch_day(symbol: str, day: str, *, verify: bool = False) -> list[tuple[int, float, float]]:
    url = f"{DAILY}/{symbol}/{symbol}-metrics-{day}.zip"
    blob = _get(url)
    if len(blob) < 100:
        raise ValueError("short_file:" + url)
    if verify:
        checksum = _get(url + ".CHECKSUM").decode().split()[0].strip().lower()
        if hashlib.sha256(blob).hexdigest() != checksum:
            raise ValueError("checksum_mismatch:" + url)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:  # reading verifies the zip CRC
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if len(names) != 1:
            raise ValueError("unexpected_zip_contents:" + url)
        return parse_metrics(zf.read(names[0]).decode())


def _done_days(path: Path) -> set[str]:
    return set(path.read_text().split()) if path.exists() else set()


def fetch_symbol(out: Path, symbol: str, start: str, end: str, *, verify: bool = False) -> tuple[int, int]:
    """Fetch every missing day, appending hourly rows to a part file. Returns (days_fetched, missing)."""
    parts = out / ".oi-parts"
    parts.mkdir(parents=True, exist_ok=True)
    part = parts / f"{symbol}_oi.part.csv"
    done_path = parts / f"{symbol}_days.txt"
    done = _done_days(done_path)
    fetched = missing = 0
    with open(part, "a") as fh, open(done_path, "a") as dh:
        for day in days(start, end):
            if day in done:
                continue
            try:
                rows = fetch_day(symbol, day, verify=verify)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                missing += 1
                print(f"  {symbol} {day}: HTTP 404 (no metrics file), skipped", file=sys.stderr)
                dh.write(day + "\n")
                dh.flush()
                continue
            for ts, oi, val in to_hourly(rows):
                fh.write(f"{ts},{oi},{val}\n")
            dh.write(day + "\n")
            dh.flush()
            fetched += 1
            if fetched % 100 == 0:
                print(f"  {symbol}: {fetched} days fetched", file=sys.stderr)
    return fetched, missing


def finalize(out: Path) -> None:
    parts = out / ".oi-parts"
    for part in sorted(parts.glob("*_oi.part.csv")):
        symbol = part.name.split("_")[0]
        rows: dict[int, tuple[int, float, float]] = {}
        for line in part.read_text().splitlines():
            ts, oi, val = line.split(",")
            ts_i = int(ts)
            if ts_i in rows:  # a re-fetched day overwrites the earlier copy
                continue
            rows[ts_i] = (ts_i, float(oi), float(val))
        ordered = [rows[k] for k in sorted(rows)]
        tmp = out / f"{symbol}_oi.csv.tmp"
        with open(tmp, "w") as fh:
            fh.write("ts,oi,oi_value\n")
            for ts, oi, val in ordered:
                fh.write(f"{ts},{oi:.8f},{val:.8f}\n")
        tmp.replace(out / f"{symbol}_oi.csv")
        gaps = sum(1 for a, b in zip(ordered, ordered[1:]) if b[0] - a[0] != HOUR_MS)
        print(f"{symbol}: {len(ordered)} hourly OI rows ({gaps} gaps) -> {out / (symbol + '_oi.csv')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    ap.add_argument("--start", default="2021-12-01", help="first day, YYYY-MM-DD")
    ap.add_argument("--end", default="2026-11-30", help="last day, YYYY-MM-DD")
    ap.add_argument("--out", type=Path, default=Path("data/history"))
    ap.add_argument("--verify-checksums", action="store_true", help="also compare the .CHECKSUM (2x requests)")
    ap.add_argument("--finalize", action="store_true", help="merge the part files into {SYMBOL}_oi.csv")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.finalize:
        finalize(args.out)
        return 0
    for symbol in args.symbols:
        fetched, missing = fetch_symbol(args.out, symbol, args.start, args.end, verify=args.verify_checksums)
        print(f"{symbol}: {fetched} days fetched, {missing} days missing -> {args.out / '.oi-parts'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
