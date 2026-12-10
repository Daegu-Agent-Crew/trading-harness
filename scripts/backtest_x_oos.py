"""Read-only evaluation of the preregistered paper-X entry threshold."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IS_FILE = ROOT / "docs/p1-x-is-snapshot.csv"
IS_SHA256 = "9442e14ed7af99d79865f6a624f405c2967ff47d36c9608d553181239a05c39f"
CUTOFF_MS = 1796943089837
THRESHOLD = 0.0015
MIN_CLOSES = 30
MIN_DAYS = 7


def trade_id(trade: dict) -> str:
    identity = (trade["sym"], trade["entry_t"], trade["close_t"])
    return "x-" + hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()[:16]


def metrics(rows: list[dict]) -> dict:
    baseline = sum(float(row["net"]) for row in rows)
    candidate = sum(float(row["net"]) for row in rows if abs(float(row["d0"])) >= THRESHOLD)
    return {
        "closes": len(rows),
        "excluded": sum(abs(float(row["d0"])) < THRESHOLD for row in rows),
        "baseline_net_return_sum": round(baseline, 12),
        "candidate_net_return_sum": round(candidate, 12),
        "improvement": round(candidate - baseline, 12),
    }


def evaluate(source: Path, *, now_ms: int | None = None) -> dict:
    if hashlib.sha256(IS_FILE.read_bytes()).hexdigest() != IS_SHA256:
        raise ValueError("is_snapshot_hash_mismatch")
    with IS_FILE.open(newline="") as handle:
        frozen = list(csv.DictReader(handle))
    if len(frozen) != 133 or len({r["trade_id"] for r in frozen}) != 133:
        raise ValueError("is_snapshot_invalid")
    state = json.loads(source.read_text())
    closed = state["closed"]
    by_id = {trade_id(row): row for row in closed}
    if len(by_id) != len(closed):
        raise ValueError("duplicate_closed_trade")
    for row in frozen:
        original = by_id.get(row["trade_id"])
        if original is None or any(str(original[k]) != row[col] for k, col in (
            ("sym", "symbol"), ("entry_t", "entry_t"), ("close_t", "close_t"),
            ("d0", "d0"), ("net", "net"),
        )):
            raise ValueError("is_source_changed")
    oos = [row for row in closed if row["entry_t"] >= CUTOFF_MS]
    open_oos = [row for row in state["positions"] if row["entry_t"] >= CUTOFF_MS]
    if any(not isinstance(row["entry_t"], int) or row["close_t"] < row["entry_t"] for row in oos):
        raise ValueError("oos_timestamp_invalid")
    if any(not math.isfinite(float(row[k])) for row in oos for k in ("d0", "net")):
        raise ValueError("oos_numeric_invalid")
    now_ms = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
    age_days = (now_ms - min((row["entry_t"] for row in oos), default=now_ms)) / 86_400_000
    result = {
        "prereg": "docs/P1-X-OOS-PREREG.md",
        "oos_cutoff_ms": CUTOFF_MS,
        "threshold": THRESHOLD,
        "is": metrics(frozen),
        "oos": metrics(oos),
        "open_oos": len(open_oos),
        "oos_age_days": round(age_days, 3),
    }
    if len(oos) < MIN_CLOSES or age_days < MIN_DAYS or open_oos:
        result["verdict"] = "INSUFFICIENT_DATA"
    elif result["oos"]["improvement"] > 0 and result["oos"]["candidate_net_return_sum"] > 0:
        result["verdict"] = "PASS"
    else:
        result["verdict"] = "FAIL"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="read-only paper2/state_x.json path")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.source), indent=2))


if __name__ == "__main__":
    main()
