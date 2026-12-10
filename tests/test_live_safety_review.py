"""실주문 경로 안전 보완 회귀 테스트 (코드 검토 2026-12-11).

1) 페어 헤지 중립 판정은 기초자산 수량 기준 — 체결가 차이로 HALT 되지 않는다.
2) 청산 주문(롤백·브레이커·시간 만료)은 reduce-only 로 나간다.
3) Bybit 어댑터: 진입은 슬리피지 상한 지정가 IOC, 청산은 시장가 + reduceOnly, base_qty 지원.
4) Engine 만료 게이트 — 아직 시작 안 한 페어의 만료 인텐트는 송신 없이 거절.
5) 송신 후 주문 상태를 확인할 수 없으면 '체결 0' 단정 대신 HALT.
6) DirectionalEngine — 방향성 주문의 단일 진입점(HALT·동결·만료·리스크·멱등).
7) run_proper_barrier — 하네스 경유, 실제 자산 기반 드로다운, 중복 진입 금지, 시간 만료 청산.
"""
from __future__ import annotations

import importlib.util
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from harness.breaker import (
    BreakerStage,
    CircuitBreaker,
    DurableBreakerStore,
    EntryFrozenError,
    HaltLock,
    HaltLockError,
    Position,
)
from harness.bybit import BybitConfig, BybitTestnetAdapter, LivePosition, quantize_qty
from harness.engine import AccountState, Engine, SubmissionGate
from harness.exchange import (
    AdapterError,
    CancelAck,
    OrderReport,
    OrderState,
    PaperAdapter,
)
from harness.filters import FilterChain
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent, Side, intent_expired
from harness.pair import (
    CancelUnconfirmedError,
    DurablePairStore,
    PairExecutor,
    PairSpec,
    RollbackFailedError,
    rollback_key_for,
)
from harness.models import PairState
from harness.single import DirectionalEngine, OrderStateUnknownError

FUTURE = "2099-12-31T00:00:00+00:00"
NOW = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parent.parent


def intent(key, side=Side.BUY, notional=1000.0, symbol="BTCUSDT", expires_at=FUTURE):
    return OrderIntent(
        strategy_id="review",
        symbol=symbol,
        side=side,
        notional_usd=notional,
        max_slippage_bps=25,
        expires_at=expires_at,
        idempotency_key=key,
    ).validate()


class PricedExchange:
    """주문마다 다른 체결가 + 수량 단계 내림을 흉내 내는 거래소 (Bybit 와 같은 수량 환산)."""

    def __init__(self, prices, qty_step=0.001, min_qty=0.001):
        self._prices = list(prices)
        self.qty_step = qty_step
        self.min_qty = min_qty
        self.orders: dict[str, OrderReport] = {}
        self.options: dict[str, dict] = {}

    def submit(self, intent, client_order_id, **options):
        price = self._prices.pop(0)
        raw = options.get("base_qty") or float(intent.notional_usd) / price
        qty = float(quantize_qty(raw, self.qty_step, self.min_qty))
        self.options[client_order_id] = options
        self.orders[client_order_id] = OrderReport(
            client_order_id, OrderState.FILLED, intent.symbol, Side(intent.side),
            qty, price, float(intent.notional_usd),
        )
        return self.orders[client_order_id].to_fill()

    def order_report(self, client_order_id):
        return self.orders.get(client_order_id)

    def order_status(self, client_order_id):
        report = self.orders.get(client_order_id)
        return report.to_fill() if report else None

    def cancel_order(self, client_order_id):
        return CancelAck(client_order_id, False, "terminal")


def make_pairs(tmp_path, adapter, **kw):
    path = tmp_path / "h.db"
    gate = SubmissionGate(DurableIntentStore(path, "t"))
    pairs = DurablePairStore(path, "t")
    executor = PairExecutor(gate, pairs, adapter, sleep=lambda _s: None, **kw)
    return gate, pairs, executor, path


def make_engine(tmp_path, adapter, clock=None):
    gate, pairs, executor, path = make_pairs(tmp_path, adapter)
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(
        gate=gate, adapter=adapter, store=DurableBreakerStore(path, "t"), halt=halt
    )
    engine = Engine(
        breaker=breaker, pairs=executor, halt=halt, filters=FilterChain([]), clock=clock
    )
    return engine, halt, breaker


# 1) 헤지 수량 기준 ------------------------------------------------------------


def test_hedge_with_same_qty_but_different_price_is_hedged_not_halted(tmp_path):
    # 이전: leg1 0.010 BTC@100005, leg2 0.010 BTC@99990 → 금액 차 $0.15 를 잔량으로
    # 오인 → 최소 수량 미달 롤백 실패 → RollbackFailedError(→ HALT).
    adapter = PricedExchange([100005.0, 99990.0])
    _, _, executor, _ = make_pairs(tmp_path, adapter, require_admission=False)
    spec = PairSpec(intent("h1"), intent("h2", Side.SELL))
    result = executor.execute_pair(spec)
    assert result.state is PairState.HEDGED
    assert result.leg1_fill.filled_qty == pytest.approx(result.leg2_fill.filled_qty)


def test_hedge_leg_is_sized_by_leg1_filled_qty(tmp_path):
    # leg2 가격이 더 높으면 금액→수량 환산이 한 단계 내려가 과소 헤지되던 경로.
    adapter = PricedExchange([100000.0, 100010.0])
    _, _, executor, _ = make_pairs(tmp_path, adapter, require_admission=False)
    spec = PairSpec(intent("q1"), intent("q2", Side.SELL))
    result = executor.execute_pair(spec)
    assert result.state is PairState.HEDGED
    hedge_cid = result.leg2_fill.client_order_id
    assert adapter.options[hedge_cid]["base_qty"] == pytest.approx(0.01)


def test_rollback_is_reduce_only_and_sized_by_residual_qty(tmp_path):
    adapter = PaperAdapter(fill_price=100.0, partial_fill_keys={"r2": 0.4})
    _, _, executor, _ = make_pairs(tmp_path, adapter, require_admission=False)
    spec = PairSpec(intent("r1"), intent("r2", Side.SELL))
    result = executor.execute_pair(spec)
    assert result.state is PairState.ROLLED_BACK
    rb = result.rollback_fill
    assert adapter.is_reduce_only(rb.client_order_id)
    assert rb.filled_qty == pytest.approx(result.leg1_fill.filled_qty * 0.6)


# 2) 브레이커 청산 reduce-only ---------------------------------------------------


def test_breaker_liquidation_orders_are_reduce_only(tmp_path):
    adapter = PaperAdapter()
    path = tmp_path / "b.db"
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(
        gate=SubmissionGate(DurableIntentStore(path, "t")),
        adapter=adapter,
        store=DurableBreakerStore(path, "t"),
        halt=halt,
    )
    snap = breaker.evaluate(
        equity_usd=940.0,
        initial_capital_usd=1000.0,
        positions=[Position("BTCUSDT", Side.BUY, 500.0)],
        now=NOW,
    )
    assert snap.stage in (BreakerStage.STAGE1, BreakerStage.SETTLED)
    assert adapter.submitted_order_ids
    assert all(adapter.is_reduce_only(cid) for cid in adapter.submitted_order_ids)


# 3) Bybit 어댑터 주문 본문 --------------------------------------------------------


def _bybit(capture, *, order_rows=None):
    def transport(method, url, headers, body, timeout):
        path = urllib.parse.urlparse(url).path
        if path == "/v5/market/instruments-info":
            return 200, json.dumps({"retCode": 0, "result": {"list": [{
                "symbol": "BTCUSDT",
                "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
                "priceFilter": {"tickSize": "0.1"},
            }]}})
        if path == "/v5/market/tickers":
            return 200, json.dumps({"retCode": 0, "result": {"list": [
                {"symbol": "BTCUSDT", "lastPrice": "50000.0"}]}})
        if path == "/v5/order/create":
            capture.append(json.loads(body.decode("utf-8")))
            return 200, json.dumps({"retCode": 0, "result": {}})
        if path in ("/v5/order/realtime", "/v5/order/history"):
            rows = order_rows if order_rows is not None else [{
                "symbol": "BTCUSDT", "side": "Buy", "orderStatus": "Filled",
                "cumExecQty": "0.002", "avgPrice": "50010.0"}]
            return 200, json.dumps({"retCode": 0, "result": {"list": rows}})
        raise AssertionError(path)

    cfg = BybitConfig(api_key="k", api_secret="s", testnet=True)
    return BybitTestnetAdapter(cfg, transport=transport, clock_ms=lambda: 1700000000000)


def test_bybit_entry_is_ioc_limit_capped_by_max_slippage():
    capture: list[dict] = []
    adapter = _bybit(capture)
    adapter.submit(intent("e1", notional=100.0), "cid-e1")
    body = capture[0]
    assert body["orderType"] == "Limit"
    assert body["timeInForce"] == "IOC"
    # 25bp 상한: 50000 * 1.0025 = 50125.0 (매수 상한은 내림)
    assert body["price"] == "50125.0"
    assert "reduceOnly" not in body


def test_bybit_sell_entry_floor_price_rounds_up():
    capture: list[dict] = []
    adapter = _bybit(capture)
    adapter.submit(intent("e2", side=Side.SELL, notional=100.0), "cid-e2")
    # 50000 * 0.9975 = 49875.0
    assert capture[0]["price"] == "49875.0"


def test_bybit_reduce_only_exit_is_market_with_flag_and_base_qty():
    capture: list[dict] = []
    adapter = _bybit(capture)
    adapter.submit(intent("x1", side=Side.SELL, notional=100.0), "cid-x1",
                   reduce_only=True, base_qty=0.0037)
    body = capture[0]
    assert body["orderType"] == "Market"
    assert body["reduceOnly"] is True
    assert body["qty"] == "0.003"
    assert "takeProfit" not in body


def test_bybit_submit_polls_when_order_not_yet_visible():
    capture: list[dict] = []
    adapter = _bybit(capture, order_rows=[])
    calls = {"n": 0}

    def never_visible(cid):
        calls["n"] += 1
        return None

    adapter.order_report = never_visible
    fill = adapter.submit(intent("p1", notional=100.0), "cid-p1")
    # 즉시 '체결 0' 단정하지 않고 여러 번 다시 조회했다 — 그래도 안 보이면 0 영수증을
    # 돌려주고, 상위(PairExecutor·DirectionalEngine)가 상태 미확인으로 HALT 한다.
    assert calls["n"] == 3
    assert fill.filled_qty == 0.0


# 4) 만료 게이트 -------------------------------------------------------------------


def test_intent_expired_treats_naive_as_utc():
    assert intent_expired(intent("x", expires_at="2026-12-10T00:00:00"), NOW)
    assert not intent_expired(intent("y"), NOW)


def test_engine_rejects_expired_pair_without_submission(tmp_path):
    adapter = PaperAdapter()
    engine, _, _ = make_engine(tmp_path, adapter, clock=lambda: NOW)
    past = "2026-12-10T23:59:00+00:00"
    spec = PairSpec(intent("x1", expires_at=past), intent("x2", Side.SELL, expires_at=past))
    result = engine.run(spec, AccountState(equity_usd=100000.0))
    assert result.rejected_by == "expiry"
    assert adapter.submitted_order_ids == ()


# 5) 송신 후 상태 미확인 → HALT ------------------------------------------------------


class GhostExchange(PaperAdapter):
    """송신은 성공하지만 거래소 조회에는 주문이 보이지 않는다(반영 지연·유실)."""

    def submit(self, intent, client_order_id, **options):
        super().submit(intent, client_order_id, **options)
        fill = self.order_status(client_order_id)
        self._orders.pop(client_order_id)
        return type(fill)(client_order_id, fill.symbol, fill.side, 0.0, fill.fill_price, 0.0)


def test_pair_unknown_state_after_submit_halts_instead_of_aborting(tmp_path):
    engine, halt, _ = make_engine(tmp_path, GhostExchange())
    spec = PairSpec(intent("g1"), intent("g2", Side.SELL))
    with pytest.raises(CancelUnconfirmedError):
        engine.run(spec, AccountState(equity_usd=100000.0))
    assert halt.exists()


# 6) DirectionalEngine ---------------------------------------------------------------


def make_directional(tmp_path, adapter, clock=lambda: NOW):
    path = tmp_path / "d.db"
    gate = SubmissionGate(DurableIntentStore(path, "d"))
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(
        gate=gate, adapter=adapter, store=DurableBreakerStore(path, "d"), halt=halt
    )
    engine = DirectionalEngine(
        breaker=breaker, gate=gate, adapter=adapter, halt=halt, clock=clock
    )
    return engine, breaker, halt


ACCOUNT = AccountState(equity_usd=10000.0)


def test_directional_entry_executes_once_per_key(tmp_path):
    adapter = PaperAdapter(fill_price=100.0)
    engine, _, _ = make_directional(tmp_path, adapter)
    first = engine.run_entry(intent("d1", notional=100.0), ACCOUNT)
    again = engine.run_entry(intent("d1", notional=100.0), ACCOUNT)
    assert first.executed and first.is_new
    assert again.executed and not again.is_new
    assert len(adapter.submitted_order_ids) == 1  # 재제출은 재송신하지 않는다


def test_directional_risk_uses_real_exposure(tmp_path):
    adapter = PaperAdapter()
    engine, _, _ = make_directional(tmp_path, adapter)
    account = AccountState(equity_usd=1000.0, exposure_usd={"BTCUSDT": 150.0})
    result = engine.run_entry(intent("d2", notional=100.0), account)
    assert result.rule_id == "risk_symbol_weight_cap"
    assert adapter.submitted_order_ids == ()


def test_directional_rejects_leverage_over_cap(tmp_path):
    adapter = PaperAdapter()
    engine, _, _ = make_directional(tmp_path, adapter)
    result = engine.run_entry(
        intent("d3", notional=10.0), AccountState(equity_usd=1000.0, leverage=10.0)
    )
    assert result.rule_id == "risk_leverage_cap"


def test_directional_rejects_expired_intent(tmp_path):
    adapter = PaperAdapter()
    engine, _, _ = make_directional(tmp_path, adapter)
    result = engine.run_entry(
        intent("d4", notional=10.0, expires_at="2026-12-10T00:00:00+00:00"), ACCOUNT
    )
    assert result.rejected_by == "expiry"
    assert adapter.submitted_order_ids == ()


def test_directional_blocks_entry_when_breaker_frozen_but_allows_exit(tmp_path):
    adapter = PaperAdapter()
    engine, breaker, _ = make_directional(tmp_path, adapter)
    breaker.evaluate(equity_usd=900.0, initial_capital_usd=1000.0, positions=[], now=NOW)
    with pytest.raises(EntryFrozenError):
        engine.run_entry(intent("d5", notional=10.0), ACCOUNT)
    exit_result = engine.run_exit(intent("d6", side=Side.SELL, notional=10.0), base_qty=0.1)
    assert exit_result.executed
    assert adapter.is_reduce_only(exit_result.client_order_id)


def test_directional_halt_blocks_everything(tmp_path):
    adapter = PaperAdapter()
    engine, _, halt = make_directional(tmp_path, adapter)
    halt.engage("test", namespace="d", stage="TEST")
    with pytest.raises(HaltLockError):
        engine.run_entry(intent("d7", notional=10.0), ACCOUNT)
    with pytest.raises(HaltLockError):
        engine.run_exit(intent("d8", side=Side.SELL, notional=10.0))


def test_directional_unknown_state_engages_halt(tmp_path):
    engine, _, halt = make_directional(tmp_path, GhostExchange())
    with pytest.raises(OrderStateUnknownError):
        engine.run_entry(intent("d9", notional=10.0), ACCOUNT)
    assert halt.exists()


def test_directional_timeout_without_order_engages_halt(tmp_path):
    adapter = PaperAdapter(fail_keys={"d10"}, retryable_failures=True)
    engine, _, halt = make_directional(tmp_path, adapter)
    with pytest.raises(OrderStateUnknownError):
        engine.run_entry(intent("d10", notional=10.0), ACCOUNT)
    assert halt.exists()


def test_directional_exchange_reject_is_not_halt(tmp_path):
    adapter = PaperAdapter(fail_keys={"d11"}, failure_codes={"d11": 110007})
    engine, _, halt = make_directional(tmp_path, adapter)
    result = engine.run_entry(intent("d11", notional=10.0), ACCOUNT)
    assert result.rejected_by == "exchange"
    assert not halt.exists()


# 7) run_proper_barrier ---------------------------------------------------------------


def load_runner():
    spec = importlib.util.spec_from_file_location(
        "run_proper_barrier_under_test", ROOT / "scripts" / "run_proper_barrier.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeBybit(PaperAdapter):
    """testnet 모드용 가짜 거래소 — 시세·계좌 조회 + Paper 체결."""

    def __init__(self, *, equity=1000.0, positions=(), leverage=1.0, closes=None):
        super().__init__(fill_price=95000.0)
        self.equity = equity
        self.positions = list(positions)
        self.leverage = leverage
        base = int(NOW.timestamp() * 1000) - 3_600_000
        series = closes or [95000.0 + (i % 7) * 50.0 for i in range(200)]
        self.klines = [(base - (len(series) - 1 - i) * 3_600_000, c) for i, c in enumerate(series)]
        self.submit_options: list[dict] = []

    def submit(self, intent, client_order_id, **options):
        self.submit_options.append(options)
        return super().submit(intent, client_order_id, **options)

    def get_closed_klines(self, symbol, interval="60", limit=200):
        return self.klines

    def get_market_snapshot(self, symbol):
        return {"last_price": self.klines[-1][1], "funding_rate": 0.0}

    def get_account_equity(self):
        return self.equity

    def get_positions(self, symbol=None):
        return list(self.positions)

    def get_symbol_leverage(self, symbol):
        return self.leverage


def run(tmp_path, argv, adapter=None, capsys=None, now=NOW):
    runner = load_runner()
    base = ["--state-dir", str(tmp_path / "state"), "--halt-lock", str(tmp_path / "HALT.lock")]
    code = runner.main(
        base + argv,
        adapter_factory=(lambda: adapter) if adapter is not None else None,
        clock=lambda: now,
    )
    out = capsys.readouterr().out.strip().splitlines()[-1] if capsys else "{}"
    return code, json.loads(out)


def test_runner_requires_capital_for_testnet(tmp_path, capsys):
    code, out = run(tmp_path, ["--mode", "testnet"], FakeBybit(), capsys)
    assert code == 2 and out["reason"] == "capital_required_for_testnet"


def test_runner_live_rejects_skip_brier_gate(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("BYBIT_LIVE_CONFIRM", "YES")
    code, out = run(
        tmp_path, ["--mode", "live", "--capital", "1000", "--skip-brier-gate"], FakeBybit(), capsys
    )
    assert code == 2 and out["reason"] == "skip_brier_gate_not_allowed_in_live"


def test_runner_drawdown_uses_real_equity_and_liquidates_reduce_only(tmp_path, capsys):
    # 이전: drawdown_triggered(capital, capital) — 항상 False 였다.
    adapter = FakeBybit(
        equity=940.0,
        positions=[LivePosition("BTCUSDT", Side.BUY, 0.002, 190.0, 1, 1.0)],
    )
    code, out = run(tmp_path, ["--mode", "testnet", "--capital", "1000"], adapter, capsys)
    assert code == 2
    assert out["status"].startswith("breaker_")
    assert adapter.submitted_order_ids
    assert all(adapter.is_reduce_only(cid) for cid in adapter.submitted_order_ids)


def test_runner_does_not_stack_when_position_open(tmp_path, capsys):
    created = int((NOW - timedelta(hours=2)).timestamp() * 1000)
    adapter = FakeBybit(positions=[LivePosition("BTCUSDT", Side.BUY, 0.001, 95.0, created, 1.0)])
    code, out = run(
        tmp_path, ["--mode", "testnet", "--capital", "1000", "--skip-brier-gate"], adapter, capsys
    )
    assert code == 0 and out["status"] == "position_open_hold"
    assert adapter.submitted_order_ids == ()


def test_runner_time_exit_after_max_hold_is_reduce_only(tmp_path, capsys):
    created = int((NOW - timedelta(hours=25)).timestamp() * 1000)
    adapter = FakeBybit(positions=[LivePosition("BTCUSDT", Side.BUY, 0.001, 95.0, created, 1.0)])
    code, out = run(tmp_path, ["--mode", "testnet", "--capital", "1000"], adapter, capsys)
    assert code == 0 and out["status"] == "time_exit_executed"
    (cid,) = adapter.submitted_order_ids
    assert adapter.is_reduce_only(cid)
    assert adapter.submit_options[0]["base_qty"] == pytest.approx(0.001)


def _trending_closes():
    # 강한 상승 추세 → trend_up 국면 → p_up 이 노벳존을 넘는다.
    return [90000.0 * (1.0 + 0.004) ** i for i in range(200)]


def test_runner_entry_goes_through_engine_once_per_bar(tmp_path, capsys):
    adapter = FakeBybit(closes=_trending_closes())
    argv = ["--mode", "testnet", "--capital", "1000", "--skip-brier-gate", "--max-notional", "100"]
    code1, out1 = run(tmp_path, argv, adapter, capsys)
    # 같은 봉, 20분 뒤 크론 재실행 — 인텐트 만료가 봉에 묶여 있어 내용이 같다.
    code2, out2 = run(tmp_path, argv, adapter, capsys, now=NOW + timedelta(minutes=20))
    assert code1 == 0 and out1["status"] == "executed", out1
    assert out2["duplicate"] is True  # 같은 봉 재실행 — 재송신 없음
    assert len(adapter.submitted_order_ids) == 1
    assert adapter.submit_options[0]["take_profit_pct"] == 0.02


def test_directional_same_key_different_payload_is_not_sent(tmp_path):
    adapter = PaperAdapter(fill_price=100.0)
    engine, _, _ = make_directional(tmp_path, adapter)
    engine.run_entry(intent("k1", notional=100.0), ACCOUNT)
    result = engine.run_entry(intent("k1", notional=120.0), ACCOUNT)
    assert result.rule_id == "key_reused_with_different_payload"
    assert len(adapter.submitted_order_ids) == 1
