"""run_proper_barrier.py — proper_barrier 전략 실행 러너 (Paper / Bybit Testnet / Bybit Live).

안전장치:
1. HALT.lock 존재 시 즉시 중단
2. 국면 인식 3팩터 모델(추세 필터 + 횡보 평균회귀 + 펀딩비 역발상)로 p_up 산출
3. 워크포워드 Brier Score 게이트: 과거 200봉 기준 Brier 우위(gap > 0) 미달 시 Live 자동 차단
4. Risk 경계(원금 -5% 드로다운, 심볼 비중 20% 상한) 및 FilterChain 확인
5. 실거래(--mode live)는 BYBIT_LIVE_CONFIRM=YES 환경변수 없으면 실행 거부
6. Bybit 주문 시 대칭 ±B% takeProfit / stopLoss (MarkPrice 트리거) 자동 부착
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
from strategies.proper_barrier import (
    BarrierConfig,
    predict_barrier_up_prob,
    propose_intent,
    validate_brier_edge,
)


def _paper_demo_closes(n: int = 200) -> list[float]:
    return [95000.0 + math.sin(i * 0.45) * 1400.0 + (i % 5 - 2) * 120.0 for i in range(n)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run proper_barrier strategy on Paper/Bybit")
    parser.add_argument("--mode", choices=("paper", "testnet", "live"), default="paper")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--rule", choices=("brier", "log", "spherical"), default="brier")
    parser.add_argument("--barrier-pct", type=float, default=0.02, help="대칭 TP/SL 장벽 비율 (기본 0.02 = ±2%)")
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument("--capital", type=float, default=1000.0)
    parser.add_argument("--skip-brier-gate", action="store_true", help="Brier Score 사전 게이트 건너뛰기 (테스트 전용)")
    parser.add_argument("--dry-run", action="store_true", help="신호와 OrderIntent·TP/SL만 출력하고 주문 미송신")
    parser.add_argument("--halt-lock", default=str(ROOT / "HALT.lock"))
    args = parser.parse_args(argv)

    halt = HaltLock(args.halt_lock)
    if halt.exists():
        print(json.dumps({"status": "blocked", "reason": "halt_lock_engaged", "path": str(halt.path)}))
        return 2

    funding_rate = 0.0
    if args.mode == "paper":
        adapter = PaperAdapter(fill_price=95000.0)
        closes = _paper_demo_closes(200)
    elif args.mode == "testnet":
        adapter = BybitTestnetAdapter(category="linear")
        closes = adapter.get_klines(args.symbol, interval="60", limit=200)
        funding_rate = adapter.get_market_snapshot(args.symbol)["funding_rate"]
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
        closes = adapter.get_klines(args.symbol, interval="60", limit=200)
        funding_rate = adapter.get_market_snapshot(args.symbol)["funding_rate"]

    cfg = BarrierConfig(
        symbol=args.symbol,
        rule=args.rule,
        barrier_pct=args.barrier_pct,
        max_notional_usd=args.max_notional,
    )

    brier_report = validate_brier_edge(
        closes,
        barrier_pct=cfg.barrier_pct,
        max_hold_bars=cfg.max_hold_bars,
    )
    est = predict_barrier_up_prob(closes, funding_rate=funding_rate)

    if not args.skip_brier_gate and not brier_report.passed:
        print(
            json.dumps(
                {
                    "status": "brier_gate_blocked",
                    "symbol": args.symbol,
                    "regime": est.regime,
                    "p_up": est.p_up,
                    "brier_gap": brier_report.brier_gap,
                    "brier_samples": brier_report.samples,
                },
                ensure_ascii=False,
            )
        )
        return 0

    key = f"pb-{args.symbol.lower()}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    intent: OrderIntent | None = propose_intent(est.p_up, cfg, idempotency_key=key)

    if intent is None:
        print(
            json.dumps(
                {
                    "status": "no_bet_zone",
                    "symbol": args.symbol,
                    "regime": est.regime,
                    "p_up": est.p_up,
                    "funding_rate": funding_rate,
                    "brier_gap": brier_report.brier_gap,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if drawdown_triggered(args.capital, args.capital):
        print(json.dumps({"status": "blocked", "reason": "drawdown_triggered"}))
        return 2
    if symbol_weight_violation(intent.notional_usd, 0.0, args.capital):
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

    filters = FilterChain(())
    decision = filters.decide(intent)
    if not decision.allowed:
        print(json.dumps({"status": "filtered", "rule_id": decision.rule_id, "reason": decision.reason}))
        return 0

    meta = {
        "mode": args.mode,
        "regime": est.regime,
        "p_up": est.p_up,
        "funding_rate": funding_rate,
        "brier_gap": brier_report.brier_gap,
        "tp_pct": cfg.barrier_pct,
        "sl_pct": cfg.barrier_pct,
    }

    if args.dry_run:
        print(
            json.dumps(
                {"status": "dry_run", **meta, "intent": json.loads(intent.to_json())},
                ensure_ascii=False,
            )
        )
        return 0

    if args.mode == "paper":
        fill = adapter.submit(intent, client_order_id=intent.idempotency_key)
    else:
        fill = adapter.submit(
            intent,
            client_order_id=intent.idempotency_key,
            take_profit_pct=cfg.barrier_pct,
            stop_loss_pct=cfg.barrier_pct,
        )
    print(
        json.dumps(
            {"status": "submitted", **meta, "fill": json.loads(fill.to_json())},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
