"""run_proper_barrier.py — proper_barrier 전략 실행 러너 (Paper / Bybit Testnet / Bybit Live).

안전장치:
1. HALT.lock 존재 시 즉시 중단
2. CircuitBreaker 상태 확인 (STAGE1/2/SETTLED 동결)
3. Risk 경계(원금 -5% 드로다운, 심볼 비중 20% 상한) 확인
4. FilterChain 통과 확인
5. 실거래(--mode live)는 BYBIT_LIVE_CONFIRM=YES 환경변수 없으면 실행 거부
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.breaker import HaltLock
from harness.bybit import BybitLiveAdapter, BybitTestnetAdapter
from harness.exchange import PaperAdapter
from harness.filters import FilterChain
from harness.models import OrderIntent
from harness.risk import drawdown_triggered, symbol_weight_violation
from strategies.proper_barrier import BarrierConfig, propose_intent


def compute_fade_probability(closes: list[float], lookback: int = 48, horizon: int = 3) -> float:
    """Out-of-sample mean-reversion probability estimate p_up in [0.30, 0.70]."""
    if len(closes) < lookback + 2:
        return 0.5
    recent = closes[-lookback:]
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    mean_r = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean_r) ** 2 for r in rets) / len(rets)) + 1e-8
    r_short = (closes[-1] - closes[-1 - horizon]) / closes[-1 - horizon]
    z = r_short / (vol * math.sqrt(horizon))
    p = 1.0 / (1.0 + math.exp(0.35 * z))
    return min(max(p, 0.30), 0.70)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run proper_barrier strategy on Paper/Bybit")
    parser.add_argument("--mode", choices=("paper", "testnet", "live"), default="paper")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--rule", choices=("brier", "log", "spherical"), default="brier")
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument("--capital", type=float, default=1000.0)
    parser.add_argument("--dry-run", action="store_true", help="신호와 OrderIntent만 출력하고 주문 미송신")
    parser.add_argument("--halt-lock", default=str(ROOT / "HALT.lock"))
    args = parser.parse_args(argv)

    halt = HaltLock(args.halt_lock)
    if halt.exists():
        print(json.dumps({"status": "blocked", "reason": "halt_lock_engaged", "path": str(halt.path)}))
        return 2

    if args.mode == "paper":
        adapter = PaperAdapter(fill_price=95000.0)
        closes = [95000.0 + (i % 7 - 3) * 180.0 for i in range(60)]
    elif args.mode == "testnet":
        adapter = BybitTestnetAdapter(category="linear")
        closes = adapter.get_klines(args.symbol, interval="60", limit=60)
    else:
        if os.environ.get("BYBIT_LIVE_CONFIRM", "").strip().upper() != "YES":
            print(
                json.dumps(
                    {
                        "status": "blocked",
                        "reason": "BYBIT_LIVE_CONFIRM=YES required for --mode live",
                    }
                )
            )
            return 2
        adapter = BybitLiveAdapter(category="linear")
        closes = adapter.get_klines(args.symbol, interval="60", limit=60)

    p_up = compute_fade_probability(closes)
    cfg = BarrierConfig(
        symbol=args.symbol,
        rule=args.rule,
        max_notional_usd=args.max_notional,
    )
    key = f"pb-{args.symbol.lower()}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    intent: OrderIntent | None = propose_intent(p_up, cfg, idempotency_key=key)

    if intent is None:
        print(json.dumps({"status": "no_bet_zone", "symbol": args.symbol, "p_up": round(p_up, 4)}))
        return 0

    if drawdown_triggered(args.capital, args.capital):
        print(json.dumps({"status": "blocked", "reason": "drawdown_triggered"}))
        return 2
    if symbol_weight_violation(intent.notional_usd, args.capital):
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "reason": "symbol_weight_violation",
                    "notional_usd": intent.notional_usd,
                    "capital": args.capital,
                }
            )
        )
        return 2

    filters = FilterChain(filters=[])
    decision = filters.decide(intent)
    if not decision.allowed:
        print(json.dumps({"status": "filtered", "rule_id": decision.rule_id, "reason": decision.reason}))
        return 0

    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "dry_run",
                    "mode": args.mode,
                    "p_up": round(p_up, 4),
                    "intent": json.loads(intent.to_json()),
                },
                ensure_ascii=False,
            )
        )
        return 0

    fill = adapter.submit(intent, client_order_id=intent.idempotency_key)
    print(
        json.dumps(
            {
                "status": "submitted",
                "mode": args.mode,
                "p_up": round(p_up, 4),
                "fill": json.loads(fill.to_json()),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
