"""Restart stopped public-data paper runners before the scheduled report.

This never resets a ledger, clears a risk halt, or starts a second copy.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PAPER = ROOT / ".paper"


@dataclass(frozen=True)
class Runner:
    name: str
    script: str
    db: str
    log: str
    stdout: str
    args: tuple[str, ...]


RUNNERS = (
    Runner("기존 베리어", "scripts/run_proper_barrier_paper.py",
           ".paper/proper_barrier.sqlite3", ".paper/proper-barrier.jsonl",
           ".paper/proper-runner.stdout.log", ("--symbol", "BTCUSDT", "--interval", "30")),
    Runner("Claude Duet", "scripts/run_predictive_barrier_paper.py",
           ".paper/predictive_barrier.sqlite3", ".paper/predictive-barrier.jsonl",
           ".paper/predictive-runner.stdout.log", ("--max-notional", "50", "--interval", "30")),
)


def running_pids(runner: Runner) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            args = [part.decode(errors="replace") for part in argv if part]
        except (OSError, PermissionError):
            continue
        if (args and Path(args[0]).name.startswith("python") and runner.script in args
                and any(args[i:i + 2] == ["--db", runner.db] for i in range(len(args) - 1))):
            found.append(int(entry.name))
    return found


def halt_reason(runner: Runner) -> str | None:
    path = ROOT / runner.db
    if not path.exists():
        return "기존 장부 없음 — 자동 생성 보류"
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            row = db.execute("SELECT reason FROM halt WHERE symbol='BTCUSDT'").fetchone()
    except sqlite3.Error as exc:
        return f"장부 확인 실패({type(exc).__name__}) — 재실행 보류"
    return f"위험 정지({row[0] or '사유 없음'})" if row else None


def latest_evaluation_ms(runner: Runner) -> int | None:
    path = ROOT / runner.log
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 65536))
            for line in reversed(stream.read().splitlines()):
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict) and record.get("action") not in ("DATA_ERROR", "ALERT_ERROR", "HALT"):
                    return record.get("observed_ms")
    except OSError:
        return None
    return None


def ensure(runner: Runner, *, wait_seconds: int = 45) -> str:
    pids = running_pids(runner)
    if pids:
        return f"{runner.name}: 실행 중(PID {','.join(map(str, pids))}) — 중복 재실행 안 함"
    reason = halt_reason(runner)
    if reason:
        return f"{runner.name}: 중단, {reason} — 자동 재실행 안 함"
    started_ms = int(time.time() * 1000)
    command = " ".join(("python3", "-u", runner.script, *runner.args,
                        "--db", runner.db, "--log", runner.log,
                        ">", runner.stdout, "2>&1"))
    try:
        subprocess.run(["tmux", "-L", "barrier-paper", "new-session", "-d",
                        "-s", f"{Path(runner.script).stem}-{started_ms}", "-c", str(ROOT), command],
                       check=True, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        return f"{runner.name}: 재실행 실패({type(exc).__name__}) — 점검 필요"
    deadline = time.monotonic() + wait_seconds
    seen_process = False
    while time.monotonic() < deadline:
        pids = running_pids(runner)
        seen_process = seen_process or bool(pids)
        if seen_process and not pids:
            return f"{runner.name}: 재실행 직후 종료 — 점검 필요"
        observed_ms = latest_evaluation_ms(runner)
        if pids and isinstance(observed_ms, int) and observed_ms >= started_ms:
            return f"{runner.name}: 재실행 완료 · 새 평가 기록 확인"
        time.sleep(1)
    if not running_pids(runner):
        return f"{runner.name}: 재실행 후 프로세스 없음 — 점검 필요"
    return f"{runner.name}: 프로세스 재실행, 새 평가 기록 미확인 — 점검 필요"


def ensure_all() -> list[str]:
    PAPER.mkdir(exist_ok=True)
    with (PAPER / "runner-recovery.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return [ensure(runner) for runner in RUNNERS]


if __name__ == "__main__":
    for line in ensure_all():
        print(line)
