"""Summarize the local public-data barrier paper runner for scheduled reports."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / ".paper/proper-barrier.jsonl"
DB = ROOT / ".paper/proper_barrier.sqlite3"
WINDOW_MS = 2 * 60 * 60 * 1000
STALE_MS = 2 * 60 * 1000


def runner_pids() -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
        except (OSError, PermissionError):
            continue
        if b"scripts/run_proper_barrier_paper.py" in argv and b".paper/proper_barrier.sqlite3" in argv:
            found.append(int(entry.name))
    return found


def records():
    # RotatingFileHandler uses .4 (oldest) through .1, then the current file.
    for path in [LOG.with_name(LOG.name + f".{i}") for i in range(4, 0, -1)] + [LOG]:
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    yield record


def brier_summary(record: dict | None) -> tuple[str, str]:
    if not record:
        return "Brier 기록 없음", "평가: 유효한 평가 기록이 없어 판단할 수 없습니다."
    model = record.get("brier_model_score")
    baseline = record.get("brier_baseline_score")
    gap = record.get("brier_gap")
    samples = record.get("brier_samples")
    if (not all(isinstance(v, (int, float)) and math.isfinite(v)
                for v in (model, baseline, gap))
            or not isinstance(samples, int)):
        return "Brier 수치 없음", "평가: Brier 수치가 없어 판단할 수 없습니다."
    line = (f"Brier 기록값(−오차, 클수록 좋음): 모델 {model:+.6f} · "
            f"50% 기준 {baseline:+.6f} · 격차 {gap:+.6f} · 표본 {samples}건")
    if record.get("entry_policy") == "paper_long_p_up_ge_0.541":
        quality = "50% 기준보다 나쁨" if gap <= 0 else "50% 기준보다 나음"
        return line, (f"평가: Brier는 {quality}; 현재 페이퍼 진입은 Brier와 별개로 "
                      "상승확률 54.1% 이상일 때만 판단합니다. 미래 성과는 불확실합니다.")
    if samples < 10:
        return line, "평가: 표본 10건 미만으로 진입 게이트 미통과; 우위를 판단하기 이릅니다."
    if gap <= 0:
        return line, "평가: 모델이 50% 기준보다 낫지 않아 진입 게이트 미통과입니다. 미래 성과를 단정할 수는 없습니다."
    if record.get("brier_passed"):
        return line, "평가: 과거 워크포워드에서 50% 기준보다 나아 게이트 통과입니다. 미래 수익 보장은 아닙니다."
    return line, "평가: 기록상 기준보다 낫지만 진입 게이트는 미통과입니다. 설정·기록을 확인해야 합니다."


def main() -> None:
    now_ms = int(time.time() * 1000)
    recent = [r for r in records() if isinstance(r.get("observed_ms"), int)
              and now_ms - WINDOW_MS <= r["observed_ms"] <= now_ms]
    evaluations = [r for r in recent if isinstance(r.get("p_up"), (int, float))]
    latest = evaluations[-1] if evaluations else None
    pids = runner_pids()
    age_ms = now_ms - latest["observed_ms"] if latest else None
    healthy = bool(pids) and age_ms is not None and 0 <= age_ms <= STALE_MS
    status = "정상" if healthy else "중단/기록 지연"
    last_time = (datetime.fromtimestamp(latest["observed_ms"] / 1000,
                                        timezone(timedelta(hours=9)))
                 .strftime("%m-%d %H:%M:%S") if latest else "없음")
    probability = f"{latest['p_up'] * 100:.2f}%" if latest else "없음"
    brier_line, brier_assessment = brier_summary(latest)
    equity = f"${latest['equity_est_usd']:,.2f}" if latest and isinstance(latest.get("equity_est_usd"), (int, float)) else "없음"
    trades = open_trades = 0
    if DB.exists():
        try:
            with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as db:
                trades, open_trades = db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(status='OPEN'),0) FROM trades"
                ).fetchone()
        except sqlite3.Error:
            status = "장부 확인 오류"
    errors = sum(r.get("action") == "DATA_ERROR" for r in recent)
    log_bytes = sum(p.stat().st_size for p in LOG.parent.glob(LOG.name + "*"))
    print(f"베리어 페이퍼: {status} · 마지막 평가 {last_time} KST · 상승확률 {probability}")
    print(brier_line)
    print(brier_assessment)
    print(f"모의 거래 {trades}건(열린 {open_trades}) · 추정자산 {equity}")
    print(f"최근 2시간 평가 {len(evaluations)}회·데이터 오류 {errors}회 · 로그 {log_bytes / 1_000_000:.2f}/100MB")


if __name__ == "__main__":
    main()
