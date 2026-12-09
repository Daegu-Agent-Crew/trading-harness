"""Classify paper X closes from observable PnL components only.

This is research data, not an executable entry filter. The source paper model
charges 0.0008 per round trip; see perp-hedge-alpha/paper2/paper_x.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

COST = 0.0008
TOLERANCE = 1e-9
TAGS = {
    "cost_overrun": "NF_X_COST_OVERRUN",
    "price_adverse": "NF_X_PRICE_ADVERSE",
    "funding_adverse": "NF_X_FUNDING_ADVERSE",
    "price_and_funding_adverse": "NF_X_BOTH_ADVERSE",
}


def classify(trade: dict) -> str:
    funding, price, net = (float(trade[k]) for k in ("accrued", "price", "net"))
    if abs(net - (funding + price - COST)) > TOLERANCE:
        raise ValueError("pnl_components_mismatch")
    if net >= 0:
        return "net_gain"
    if funding + price >= 0:
        return "cost_overrun"
    if funding < 0 and price < 0:
        return "price_and_funding_adverse"
    if price < 0:
        return "price_adverse"
    if funding < 0:
        return "funding_adverse"
    raise ValueError("unclassified_loss")


def build(source: Path) -> tuple[dict, list[dict]]:
    raw = source.read_bytes()
    state = json.loads(raw)
    trades = state["closed"]
    if len(trades) < 49:
        raise ValueError("fewer_than_49_closes")
    records = []
    seen = set()
    for trade in trades:
        identity = (trade["sym"], trade["entry_t"], trade["close_t"])
        if identity in seen:
            raise ValueError("duplicate_trade")
        seen.add(identity)
        trade_id = "x-" + hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()[:16]
        tag = classify(trade)
        records.append({
            "trade_id": trade_id,
            "symbol": trade["sym"],
            "entry_t": trade["entry_t"],
            "close_t": trade["close_t"],
            "funding_return": trade["accrued"],
            "price_return": trade["price"],
            "round_trip_cost": COST,
            "net_return": trade["net"],
            "tag": tag,
        })
    records.sort(key=lambda r: (r["close_t"], r["trade_id"]))
    counts = Counter(r["tag"] for r in records)
    catalog = {
        "schema_version": 1,
        "source": "perp-hedge-alpha/paper2/state_x.json",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "source_model": "perp-hedge-alpha/paper2/paper_x.py",
        "paper_only": True,
        "total_closes": len(records),
        "tag_counts": dict(sorted(counts.items())),
        "notes": "Observed PnL attribution only; entry causes, timing and regime are not identifiable from these fields. Rules are inactive pending preregistered OOS validation.",
        "rules": [
            {
                "rule_id": rule_id,
                "tag": tag,
                "source_trades": [r["trade_id"] for r in records if r["tag"] == tag],
                "blocked_count": 0,
                "shadow_outcome": None,
                "review_after": None,
                "status": "research_only",
            }
            for tag, rule_id in TAGS.items()
        ],
    }
    return catalog, records


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    args = parser.parse_args()
    catalog, records = build(args.source)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "negative-filters.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
    (args.output_dir / "x-closures-tagged.json").write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n")
    print(f"classified {len(records)} paper closes: {catalog['tag_counts']}")


if __name__ == "__main__":
    main()
