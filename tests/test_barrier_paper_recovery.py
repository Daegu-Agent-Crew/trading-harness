"""The scheduled report may recover dead runners, but never duplicate or bypass a halt."""

import sqlite3

from scripts import ensure_barrier_papers as recovery


def test_existing_runner_is_not_started(monkeypatch):
    runner = recovery.RUNNERS[0]
    monkeypatch.setattr(recovery, "running_pids", lambda _: [123])
    monkeypatch.setattr(recovery.subprocess, "run", lambda *args, **kwargs: 1 / 0)
    assert "중복 재실행 안 함" in recovery.ensure(runner)


def test_risk_halt_blocks_recovery(tmp_path, monkeypatch):
    db_path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE halt (symbol TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        db.execute("INSERT INTO halt VALUES ('BTCUSDT', 'drawdown_5pct')")
    runner = recovery.Runner("test", "scripts/run_proper_barrier_paper.py", db_path.name,
                             "log.jsonl", "stdout.log", ())
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "running_pids", lambda _: [])
    monkeypatch.setattr(recovery.subprocess, "run", lambda *args, **kwargs: 1 / 0)
    assert "drawdown_5pct" in recovery.ensure(runner)


def test_empty_risk_halt_reason_still_blocks_recovery(tmp_path, monkeypatch):
    db_path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE halt (symbol TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        db.execute("INSERT INTO halt VALUES ('BTCUSDT', '')")
    runner = recovery.Runner("test", "scripts/run_proper_barrier_paper.py", db_path.name,
                             "log.jsonl", "stdout.log", ())
    monkeypatch.setattr(recovery, "ROOT", tmp_path)
    monkeypatch.setattr(recovery, "running_pids", lambda _: [])
    monkeypatch.setattr(recovery.subprocess, "run", lambda *args, **kwargs: 1 / 0)
    assert "위험 정지" in recovery.ensure(runner)


def test_startup_process_race_does_not_report_failure(tmp_path, monkeypatch):
    runner = recovery.RUNNERS[0]
    sightings = iter(([], [], [123]))
    monkeypatch.setattr(recovery, "running_pids", lambda _: next(sightings))
    monkeypatch.setattr(recovery, "halt_reason", lambda _: None)
    monkeypatch.setattr(recovery, "latest_evaluation_ms", lambda _: 10_000)
    monkeypatch.setattr(recovery.time, "time", lambda: 10)
    monkeypatch.setattr(recovery.time, "sleep", lambda _: None)
    monkeypatch.setattr(recovery.subprocess, "run", lambda *args, **kwargs: None)
    assert "새 평가 기록 확인" in recovery.ensure(runner, wait_seconds=2)
