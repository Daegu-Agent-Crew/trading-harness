"""Historical X tags must be traceable without becoming live entry rules."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_x_catalog_covers_each_close_once_and_stays_inactive():
    catalog = json.loads((ROOT / "negative-filters.json").read_text())
    trades = json.loads((ROOT / "x-closures-tagged.json").read_text())
    by_id = {trade["trade_id"]: trade for trade in trades}
    assert len(trades) == catalog["total_closes"] == len(by_id) == 133
    assert catalog["tag_counts"] == {
        "cost_overrun": 7,
        "funding_adverse": 5,
        "net_gain": 70,
        "price_adverse": 22,
        "price_and_funding_adverse": 29,
    }
    tagged_losses = []
    for rule in catalog["rules"]:
        assert rule["status"] == "research_only"
        assert rule["blocked_count"] == 0
        assert rule["shadow_outcome"] is None
        assert rule["review_after"] is None
        assert rule["source_trades"]
        for trade_id in rule["source_trades"]:
            assert by_id[trade_id]["tag"] == rule["tag"]
            tagged_losses.append(trade_id)
    assert len(tagged_losses) == len(set(tagged_losses)) == 63
    assert {r["trade_id"] for r in trades if r["net_return"] < 0} == set(tagged_losses)
    assert all(abs(r["net_return"] - (r["funding_return"] + r["price_return"] - r["round_trip_cost"])) < 1e-9 for r in trades)
