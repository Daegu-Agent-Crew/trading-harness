#!/usr/bin/env python3
"""Create an immutable, date-stamped public summary from local paper states."""

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


KST = timezone(timedelta(hours=9))


def latest(state):
    rows = state.get("equity", [])
    if not rows:
        raise ValueError("equity history is empty")
    return rows[-1]


def pnl(trade):
    value = trade.get("pnl")
    if value is None:
        value = trade.get("net")
    return float(value or 0)


def build(source, outdir, now):
    date = now.strftime("%Y-%m-%d")
    json_path = outdir / f"{date}.json"
    md_path = outdir / f"{date}.md"
    if json_path.exists() and md_path.exists():
        return "already-recorded", md_path
    if json_path.exists() != md_path.exists():
        raise ValueError("one output exists without the other")

    x = json.loads((source / "state_x.json").read_text())
    c = json.loads((source / "state.json").read_text())
    xe, ce = latest(x), latest(c)
    for name, row in (("X", xe), ("C", ce)):
        observed = datetime.fromisoformat(row["t"])
        if observed.tzinfo is None or observed.astimezone(KST).date() != now.date():
            raise ValueError(f"{name} state is stale or has no timezone")
    capital = float(x["capital0"])
    if capital <= 0:
        raise ValueError("invalid capital")

    previous_files = sorted(p for p in outdir.glob("????-??-??.json") if p.stem < date)
    previous = json.loads(previous_files[-1].read_text()) if previous_files else None
    closed = x.get("closed", [])
    wins = sum(pnl(trade) > 0 for trade in closed)
    snapshot = {
        "date": date,
        "observed_at": xe["t"],
        "mode": "paper",
        "capital": capital,
        "x": {
            "realized_equity": float(xe["eq"]),
            "mark_to_market_equity": float(xe["eq_mtm"]),
            "closed": len(closed),
            "wins": wins,
            "open": int(xe["open"]),
        },
        "c": {"closed": len(c.get("closed", [])), "open": int(ce["open"])},
    }
    if previous:
        old_x = previous["x"]
        delta_closed = snapshot["x"]["closed"] - old_x["closed"]
        delta_wins = wins - old_x["wins"]
        delta_c = snapshot["c"]["closed"] - previous["c"]["closed"]
        if min(delta_closed, delta_wins, delta_c) < 0 or delta_wins > delta_closed:
            raise ValueError("trade counters regressed")
        snapshot["since_previous"] = {
            "date": previous["date"],
            "x_closed": delta_closed,
            "x_wins": delta_wins,
            "x_losses_or_flat": delta_closed - delta_wins,
            "c_closed": delta_c,
        }

    xr = (snapshot["x"]["realized_equity"] / capital - 1) * 100
    xm = (snapshot["x"]["mark_to_market_equity"] / capital - 1) * 100
    lines = [
        f"# 모의매매 주간 기록 — {date}",
        "",
        f"> 관측: {xe['t']}. 모의매매이며 실전 자금 투입·주문 없음.",
        "",
        "## 결론",
        "",
        f"거래소 간 펀딩비 차이(X): 확정 {xr:+.2f}%, 진행 중 거래 평가 포함 {xm:+.2f}% (원금 {capital:,.0f} 기준).",
        "",
        "## 확인한 수치",
        "",
        f"- X: 청산 {len(closed)}건(이익 {wins}건), 진행 중 {xe['open']}건. 확정 기준 자산 {xe['eq']:,.2f}; 평가 포함 자산 {xe['eq_mtm']:,.2f}.",
        f"- 현물-선물 캐리(C): 청산 {len(c.get('closed', []))}건, 진행 중 {ce['open']}건.",
    ]
    if previous:
        d = snapshot["since_previous"]
        lines.append(f"- {d['date']} 기록 이후 X 청산 {d['x_closed']}건: 이익 {d['x_wins']}건, 손실·무손익 {d['x_losses_or_flat']}건. C 청산 {d['c_closed']}건.")
    lines += [
        "- 거래별 원장은 로컬에 보관하며 공개하지 않는다. 이 문서의 수치는 보고 시점 스냅샷이다.",
        "- 실주문 개시는 별도 승인 전까지 금지한다.",
        "",
        "## 다음 확인",
        "",
        "다음 기록에서 평가 포함 수익률과 추가 청산 결과를 함께 비교한다.",
        "",
    ]
    outdir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    md_path.write_text("\n".join(lines))
    return "created", md_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--outdir", type=Path, required=True)
    args = parser.parse_args()
    status, path = build(args.source, args.outdir, datetime.now(KST))
    print(f"{status} {path}")


if __name__ == "__main__":
    main()
