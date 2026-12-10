"""Preregistered OOS gate must not count old trades or incomplete evidence."""
import csv
import json
from pathlib import Path

import pytest

from scripts.backtest_x_oos import CUTOFF_MS, evaluate

SNAPSHOT = Path(__file__).resolve().parents[1] / "docs/p1-x-is-snapshot.csv"


def state_with_oos(tmp_path, *, net=-0.01, count=30, open_oos=False):
    with SNAPSHOT.open(newline="") as handle:
        frozen = list(csv.DictReader(handle))
    state = {"closed": [{"sym": row["symbol"], "entry_t": int(row["entry_t"]),
                         "close_t": int(row["close_t"]), "d0": float(row["d0"]),
                         "net": float(row["net"])} for row in frozen], "positions": []}
    state["closed"].extend({
        "sym": f"OOS{i}USDT", "entry_t": CUTOFF_MS + i + 1,
        "close_t": CUTOFF_MS + i + 1000,
        "d0": 0.0012 if i % 2 == 0 else 0.0018,
        "net": net if i % 2 == 0 else abs(net),
    } for i in range(count))
    if open_oos:
        state["positions"].append({"entry_t": CUTOFF_MS + 2000})
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    return path


def test_oos_requires_30_closed_and_seven_days(tmp_path):
    path = state_with_oos(tmp_path, count=29)
    assert evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)["verdict"] == "INSUFFICIENT_DATA"
    path = state_with_oos(tmp_path)
    assert evaluate(path, now_ms=CUTOFF_MS + 6 * 86_400_000)["verdict"] == "INSUFFICIENT_DATA"
    assert evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)["verdict"] == "PASS"


def test_open_position_blocks_even_if_paper_result_positive(tmp_path):
    path = state_with_oos(tmp_path, open_oos=True)
    assert evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)["verdict"] == "INSUFFICIENT_DATA"


def test_no_improvement_fails_and_is_snapshot_mutation_fails_closed(tmp_path):
    path = state_with_oos(tmp_path, net=0.01)
    assert evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)["verdict"] == "FAIL"
    state = json.loads(path.read_text())
    state["closed"][0]["net"] += 0.001
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="is_source_changed"):
        evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)


def test_nonfinite_oos_result_fails_closed(tmp_path):
    path = state_with_oos(tmp_path)
    state = json.loads(path.read_text())
    state["closed"][-1]["net"] = "nan"
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="oos_numeric_invalid"):
        evaluate(path, now_ms=CUTOFF_MS + 8 * 86_400_000)
