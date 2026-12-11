"""run_proper_barrier.py — proper_barrier 전략 실행 러너 (Paper / Bybit Testnet / Bybit Live).

모든 주문은 하네스 단일 진입점(harness.single.DirectionalEngine)을 거친다.
러너가 adapter.submit 을 직접 부르는 경로는 없다.

실행 순서 (testnet/live)
1. HALT.lock 존재 시 즉시 중단
2. 거래소에서 실제 계좌 총자산(totalEquity)·열린 포지션·심볼 레버리지 조회
3. 서킷브레이커 evaluate — 실제 자산이 --capital(초기 원금) 대비 -5% 이하이면
   진입 동결 + reduce-only 청산(1단계) → 시간 초과 시 비상 시장가 + HALT.lock(2단계)
4. 같은 심볼에 포지션이 있으면 신규 진입 없음. 보유 시간이 max_hold_bars(24봉=24시간)
   이상이면 reduce-only 로 시간 만료 청산(백테스트·Brier 검증과 같은 규칙)
5. 완성된 1시간봉만으로 국면 인식 3팩터 모델 p_up 산출 + 워크포워드 Brier 게이트
   (live 는 1000봉·표본 100개 이상 필수, --skip-brier-gate 불가)
6. DirectionalEngine: HALT → 브레이커 동결 → 만료 → 리스크(레버리지 3배·심볼 비중 20%,
   실제 노출 반영) → 필터 → 영속 멱등 예약 → 송신(가격 상한 지정가 IOC + ±B% TP/SL)
   idempotency_key 는 '마지막 완성 봉' 단위 — 크론이 같은 시간에 여러 번 돌아도 1회만 진입
7. 실거래(--mode live)는 BYBIT_LIVE_CONFIRM=YES 환경변수와 --capital 명시가 필수
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.breaker import (  # noqa: E402
    BreakerStage,
    CircuitBreaker,
    DurableBreakerStore,
    EntryFrozenError,
    HaltLock,
    HaltLockError,
    Position,
)
from harness.bybit import BybitLiveAdapter, BybitTestnetAdapter, LivePosition  # noqa: E402
from harness.engine import AccountState, SubmissionGate  # noqa: E402
from harness.exchange import PaperAdapter  # noqa: E402
from harness.filters import FilterChain  # noqa: E402
from harness.idempotency import DurableIntentStore  # noqa: E402
from harness.models import OrderIntent, Side  # noqa: E402
from harness.single import DirectionalEngine, OrderStateUnknownError  # noqa: E402
from strategies.proper_barrier import (  # noqa: E402
    BarrierConfig,
    predict_barrier_up_prob,
    propose_intent,
    validate_brier_edge,
)

BAR_MS = 3_600_000  # 1시간봉
LIVE_KLINE_LIMIT = 1000
LIVE_MIN_BRIER_SAMPLES = 100
DEFAULT_KLINE_LIMIT = 200


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _paper_demo_klines(n: int = 200) -> list[tuple[int, float]]:
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    last_ms = int(now.timestamp() * 1000) - BAR_MS
    return [
        (last_ms - (n - 1 - i) * BAR_MS, 95000.0 + math.sin(i * 0.45) * 1400.0 + (i % 5 - 2) * 120.0)
        for i in range(n)
    ]


def hour_bucket(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def time_exit_intent(
    pos: LivePosition, cfg: BarrierConfig, now: datetime
) -> OrderIntent:
    """보유 시간 만료 청산 인텐트 — 포지션·시간(1시간 단위)에 묶인 키.

    같은 시간대 재실행은 같은 키라 재송신되지 않고, 청산이 실패·부분 체결이면
    다음 시간대에 남은 수량으로 다시 시도한다.
    """
    opposite = Side.SELL if pos.side is Side.BUY else Side.BUY
    notional = max(round(pos.notional_usd, 2), 0.01)
    bucket = hour_bucket(now)
    return OrderIntent(
        strategy_id=cfg.strategy_id,
        symbol=pos.symbol,
        side=opposite,
        notional_usd=notional,
        max_slippage_bps=cfg.max_slippage_bps,
        expires_at=(bucket + timedelta(milliseconds=BAR_MS)).isoformat(),
        idempotency_key=(
            f"pb-exit-{pos.symbol.lower()}-{pos.created_ms}-{int(bucket.timestamp())}"
        ),
    ).validate()


def position_age_bars(pos: LivePosition, now: datetime) -> float | None:
    if pos.created_ms <= 0:
        return None
    return (now.timestamp() * 1000 - pos.created_ms) / BAR_MS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run proper_barrier strategy on Paper/Bybit")
    parser.add_argument("--mode", choices=("paper", "testnet", "live"), default="paper")
    parser.add_argument("--symbol", default="BTCUSDT")
    parser.add_argument("--rule", choices=("brier", "log", "spherical"), default="brier")
    parser.add_argument("--barrier-pct", type=float, default=0.02, help="대칭 TP/SL 장벽 비율 (기본 0.02 = ±2%%)")
    parser.add_argument("--max-notional", type=float, default=50.0)
    parser.add_argument(
        "--capital",
        type=float,
        default=None,
        help="초기 원금(USD). 실제 계좌 총자산이 이 값 대비 -5%% 이하면 서킷브레이커가 작동한다. testnet/live 필수",
    )
    parser.add_argument("--skip-brier-gate", action="store_true", help="Brier 게이트 건너뛰기 (paper/testnet 전용)")
    parser.add_argument("--dry-run", action="store_true", help="신호와 OrderIntent·TP/SL만 출력하고 주문 미송신")
    parser.add_argument("--state-dir", default=str(ROOT / ".state"), help="멱등·브레이커 영속 DB 위치 (Git 제외)")
    parser.add_argument("--halt-lock", default=str(ROOT / "HALT.lock"))
    return parser


def main(argv: list[str] | None = None, *, adapter_factory=None, clock=None) -> int:
    args = build_parser().parse_args(argv)
    now = (clock or (lambda: datetime.now(timezone.utc)))()

    halt = HaltLock(args.halt_lock)
    if halt.exists():
        _emit({"status": "blocked", "reason": "halt_lock_engaged", "path": str(halt.path)})
        return 2

    if args.mode != "paper" and args.capital is None:
        _emit({"status": "blocked", "reason": "capital_required_for_" + args.mode})
        return 2
    if args.mode == "live":
        if os.environ.get("BYBIT_LIVE_CONFIRM", "").strip().upper() != "YES":
            _emit({"status": "blocked", "reason": "BYBIT_LIVE_CONFIRM=YES required for --mode live"})
            return 2
        if args.skip_brier_gate:
            _emit({"status": "blocked", "reason": "skip_brier_gate_not_allowed_in_live"})
            return 2
    capital = float(args.capital) if args.capital is not None else 1000.0
    if not math.isfinite(capital) or capital <= 0.0:
        _emit({"status": "blocked", "reason": "capital_not_positive"})
        return 2

    cfg = BarrierConfig(
        symbol=args.symbol,
        rule=args.rule,
        barrier_pct=args.barrier_pct,
        max_notional_usd=args.max_notional,
        # 진입 인텐트는 '마지막 완성 봉'이 닫힌 시각부터 다음 봉이 닫힐 때까지 유효.
        # 실행 시각이 아니라 봉에 묶어야 같은 봉 재실행이 같은 내용(=멱등)이 된다.
        intent_ttl_seconds=BAR_MS // 1000,
    ).validate()

    # -- 시세·계좌 진실 -------------------------------------------------------
    funding_rate = 0.0
    positions: list[LivePosition] = []
    leverage = 1.0
    if args.mode == "paper":
        klines = _paper_demo_klines(DEFAULT_KLINE_LIMIT)
        adapter = (adapter_factory or (lambda: PaperAdapter(fill_price=klines[-1][1])))()
        equity = capital
    else:
        if adapter_factory is not None:
            adapter = adapter_factory()
        elif args.mode == "testnet":
            adapter = BybitTestnetAdapter(category="linear")
        else:
            adapter = BybitLiveAdapter(category="linear")
        limit = LIVE_KLINE_LIMIT if args.mode == "live" else DEFAULT_KLINE_LIMIT
        klines = adapter.get_closed_klines(args.symbol, interval="60", limit=limit)
        funding_rate = adapter.get_market_snapshot(args.symbol)["funding_rate"]
        equity = adapter.get_account_equity()
        positions = adapter.get_positions()
        leverage = adapter.get_symbol_leverage(args.symbol)

    closes = [close for _ts, close in klines]
    last_bar_ms = klines[-1][0]

    # -- 영속 하네스 구성 -------------------------------------------------------
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    namespace = f"proper-barrier-{args.mode}-linear"
    db_path = state_dir / f"{namespace}.sqlite3"
    gate = SubmissionGate(DurableIntentStore(db_path, namespace))
    breaker = CircuitBreaker(
        gate=gate,
        adapter=adapter,
        store=DurableBreakerStore(db_path, namespace),
        halt=halt,
    )
    engine = DirectionalEngine(
        breaker=breaker,
        gate=gate,
        adapter=adapter,
        halt=halt,
        filters=FilterChain(()),
        clock=clock,
    )

    # -- 서킷브레이커: 실제 자산 vs 초기 원금 -----------------------------------
    try:
        snap = breaker.evaluate(
            equity_usd=equity,
            initial_capital_usd=capital,
            positions=[
                Position(symbol=p.symbol, side=p.side, notional_usd=p.notional_usd)
                for p in positions
                if p.notional_usd > 0.0
            ],
            now=now,
        )
    except HaltLockError as exc:
        _emit({"status": "blocked", "reason": "halt_lock_engaged", "detail": str(exc)})
        return 2
    if snap.stage is not BreakerStage.ARMED:
        _emit({
            "status": "breaker_" + snap.stage.value.lower(),
            "equity_usd": equity,
            "initial_capital_usd": capital,
            "reason": snap.reason,
        })
        return 2

    # -- 기존 포지션: 중복 진입 금지 + 시간 만료 청산 ---------------------------
    current = [p for p in positions if p.symbol == args.symbol]
    if current:
        pos = current[0]
        age = position_age_bars(pos, now)
        if age is not None and age >= cfg.max_hold_bars:
            exit_intent = time_exit_intent(pos, cfg, now)
            if args.dry_run:
                _emit({"status": "dry_run_time_exit", "age_bars": round(age, 2),
                       "intent": json.loads(exit_intent.to_json())})
                return 0
            try:
                result = engine.run_exit(exit_intent, base_qty=pos.size)
            except OrderStateUnknownError as exc:
                _emit({"status": "order_state_unknown", "client_order_id": exc.client_order_id,
                       "reason": str(exc), "halt_lock": str(halt.path)})
                return 3
            _emit({"status": "time_exit_" + result.status, "age_bars": round(age, 2),
                   "fill": json.loads(result.fill.to_json()) if result.fill else None,
                   "reason": result.reason})
            return 0
        _emit({"status": "position_open_hold", "symbol": pos.symbol, "side": pos.side.value,
               "size": pos.size, "age_bars": None if age is None else round(age, 2)})
        return 0

    # -- 신호·검증 --------------------------------------------------------------
    min_samples = LIVE_MIN_BRIER_SAMPLES if args.mode == "live" else 10
    brier_report = validate_brier_edge(
        closes,
        barrier_pct=cfg.barrier_pct,
        max_hold_bars=cfg.max_hold_bars,
        min_samples=min_samples,
    )
    est = predict_barrier_up_prob(closes, funding_rate=funding_rate)

    if not args.skip_brier_gate and not brier_report.passed:
        _emit({
            "status": "brier_gate_blocked",
            "symbol": args.symbol,
            "regime": est.regime,
            "p_up": est.p_up,
            "brier_gap": brier_report.brier_gap,
            "brier_samples": brier_report.samples,
            "min_samples": min_samples,
        })
        return 0

    # 마지막 '완성' 봉 단위 키 — 같은 봉에서 재실행해도 영속 게이트가 재송신을 막는다.
    key = f"pb-{args.symbol.lower()}-{last_bar_ms}"
    bar_close = datetime.fromtimestamp((last_bar_ms + BAR_MS) / 1000, tz=timezone.utc)
    intent = propose_intent(est.p_up, cfg, idempotency_key=key, now=bar_close)
    if intent is None:
        _emit({
            "status": "no_bet_zone",
            "symbol": args.symbol,
            "regime": est.regime,
            "p_up": est.p_up,
            "funding_rate": funding_rate,
            "brier_gap": brier_report.brier_gap,
        })
        return 0

    meta = {
        "mode": args.mode,
        "regime": est.regime,
        "p_up": est.p_up,
        "funding_rate": funding_rate,
        "brier_gap": brier_report.brier_gap,
        "equity_usd": equity,
        "tp_pct": cfg.barrier_pct,
        "sl_pct": cfg.barrier_pct,
    }
    if args.dry_run:
        _emit({"status": "dry_run", **meta, "intent": json.loads(intent.to_json())})
        return 0

    account = AccountState(
        equity_usd=equity,
        exposure_usd={p.symbol: p.notional_usd for p in positions},
        leverage=leverage,
    )
    try:
        result = engine.run_entry(
            intent,
            account,
            take_profit_pct=cfg.barrier_pct,
            stop_loss_pct=cfg.barrier_pct,
        )
    except (HaltLockError, EntryFrozenError) as exc:
        _emit({"status": "blocked", "reason": str(exc)})
        return 2
    except OrderStateUnknownError as exc:
        _emit({"status": "order_state_unknown", "client_order_id": exc.client_order_id,
               "reason": str(exc), "halt_lock": str(halt.path)})
        return 3

    _emit({
        "status": result.status,
        **meta,
        "rejected_by": result.rejected_by,
        "rule_id": result.rule_id,
        "reason": result.reason,
        "duplicate": not result.is_new if result.client_order_id else None,
        "fill": json.loads(result.fill.to_json()) if result.fill else None,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
