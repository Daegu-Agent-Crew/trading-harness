"""P1 shadow_outcome Engine 배선 테스트 — 필터 거절 시 자동 가상 체결.

경계:
1) 자동 기록: Engine.run 필터 거절 → ShadowTracker 가 Paper 전용 북에 shadow
   체결(실행 어댑터 송신 0건 — 북 분리), EngineResult.rejected 반환 불변
2) 경로 분리: 실행 경로·risk 거절·HALT — shadow 원장 0건
3) 중복: 같은 스펙 재거절 — shadow 1건·Paper 재송신 0
4) 닫힘 실패: shadow 원장 장애 전파 — 조용한 미기록 금지
5) 계약: 비-ShadowTracker 주입 거부
6) 폐쇄 루프: 거절 → settle → stats 까지 엔진 경로에서 이어짐
"""
import sqlite3
from datetime import datetime, timezone

import pytest

from harness.breaker import CircuitBreaker, DurableBreakerStore, HaltLock
from harness.engine import AccountState, Engine, EngineResult, SubmissionGate
from harness.exchange import PaperAdapter
from harness.filters import FilterChain, FilterDecision
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent, PairState
from harness.pair import DurablePairStore, PairExecutor, PairSpec, pair_id_for
from harness.shadow import SETTLED, ShadowLedger, ShadowTracker

T0 = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)


def make_intent(key: str, side: str = "buy", notional: float = 100.0) -> OrderIntent:
    return OrderIntent(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side=side,
        notional_usd=notional,
        max_slippage_bps=50,
        expires_at="2099-12-31T00:00:00+00:00",
        idempotency_key=key,
    )


def make_pair(leg1_key: str = "sh-a", leg2_key: str = "sh-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


class DenyAll:
    def __init__(self, rule_id: str = "neg_engine_1") -> None:
        self._rule_id = rule_id

    def decide(self, intent: OrderIntent) -> FilterDecision:
        return FilterDecision(False, self._rule_id, "engine deny")


class KeyedDenyFilter:
    def __init__(self, deny_key: str, rule_id: str = "neg_leg2") -> None:
        self._deny_key = deny_key
        self._rule_id = rule_id

    def decide(self, intent: OrderIntent) -> FilterDecision:
        if intent.idempotency_key == self._deny_key:
            return FilterDecision(False, self._rule_id, "leg2 deny")
        return FilterDecision(True, "keyed_allow")


def make_stack(tmp_path, *, filters=None, tracker=None):
    adapter = PaperAdapter()
    path = tmp_path / "harness.db"
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    pairs = DurablePairStore(path, "paper")
    events = []
    executor = PairExecutor(
        gate,
        pairs,
        adapter,
        alert=events.append,
        sleep=lambda _seconds: None,
    )
    store = DurableBreakerStore(path, "paper")
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(gate=gate, adapter=adapter, store=store, halt=halt)
    engine = Engine(
        breaker=breaker,
        pairs=executor,
        halt=halt,
        filters=filters if filters is not None else FilterChain([]),
        alert=events.append,
        shadow_tracker=tracker,
    )
    return {
        "engine": engine,
        "adapter": adapter,
        "executor": executor,
        "halt": halt,
        "path": path,
    }


def make_tracker(tmp_path, fill_price: float = 100.0):
    paper = PaperAdapter(fill_price=fill_price)
    ledger = ShadowLedger(tmp_path / "shadow.db", "paper", clock=lambda: T0)
    return ShadowTracker(paper, ledger), paper, ledger


def account(**overrides) -> AccountState:
    base = dict(equity_usd=10_000.0, exposure_usd={}, leverage=1.0)
    base.update(overrides)
    return AccountState(**base)


class FailingShadowTracker(ShadowTracker):
    def record_rejection(self, decision, intent):
        raise sqlite3.OperationalError("shadow ledger down")


class TestAutoShadow:
    def test_filter_rejection_shadows_automatically(self, tmp_path):
        tracker, shadow_paper, ledger = make_tracker(tmp_path)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=tracker)
        spec = make_pair("sh-1-a", "sh-1-b")

        result = stack["engine"].run(spec, account())

        assert isinstance(result, EngineResult)
        assert result.rejected_by == "filter"
        assert result.rule_id == "neg_engine_1"
        # 실행 어댑터는 1건도 송신 안 함 — 북 분리.
        assert stack["adapter"].submitted_order_ids == ()
        # shadow 북: leg1 만 거절 시점에 기록(첫 거절에서 필터가 멈춘다).
        assert shadow_paper.submitted_order_ids == ("shadow:neg_engine_1:sh-1-a",)
        (outcome,) = ledger.outcomes()
        assert outcome.idempotency_key == "sh-1-a"
        assert outcome.status == "PENDING"
        assert outcome.fill.filled_qty == pytest.approx(1.0)
        # 예약 0건 — 거절은 송신 전에 끝난다.
        db = sqlite3.connect(str(stack["path"]))
        try:
            assert db.execute("SELECT COUNT(*) FROM intents").fetchone()[0] == 0
        finally:
            db.close()

    def test_allow_path_leaves_shadow_empty(self, tmp_path):
        tracker, shadow_paper, ledger = make_tracker(tmp_path)
        stack = make_stack(tmp_path, tracker=tracker)
        spec = make_pair("sh-2-a", "sh-2-b")

        result = stack["engine"].run(spec, account())

        assert result.executed is True
        assert result.pair_result.state is PairState.HEDGED
        assert ledger.outcomes() == []
        assert shadow_paper.submitted_order_ids == ()

    def test_risk_rejection_does_not_shadow(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=tracker)
        spec = make_pair("sh-3-a", "sh-3-b")

        result = stack["engine"].run(spec, account(leverage=99.0))

        assert result.rejected_by == "risk"
        assert ledger.outcomes() == []

    def test_halt_blocks_before_shadow(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=tracker)
        stack["halt"].engage("manual", namespace="paper", stage="TEST")

        from harness.breaker import HaltLockError

        with pytest.raises(HaltLockError):
            stack["engine"].run(make_pair("sh-4-a", "sh-4-b"), account())

        assert ledger.outcomes() == []

    def test_repeated_rejection_does_not_double_shadow(self, tmp_path):
        tracker, shadow_paper, ledger = make_tracker(tmp_path)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=tracker)
        spec = make_pair("sh-5-a", "sh-5-b")

        stack["engine"].run(spec, account())
        stack["engine"].run(spec, account())

        assert len(ledger.outcomes()) == 1
        assert len(shadow_paper.submitted_order_ids) == 1


class TestClosedFailure:
    def test_shadow_ledger_failure_propagates(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        failing = FailingShadowTracker(tracker._paper, tracker.ledger)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=failing)
        spec = make_pair("sh-6-a", "sh-6-b")

        with pytest.raises(sqlite3.OperationalError):
            stack["engine"].run(spec, account())

        # 실행 어댑터 송신 0건 — 거절·실패 어느 쪽도 실주문 경로에 영향 없음.
        assert stack["adapter"].submitted_order_ids == ()

    def test_non_shadow_tracker_rejected(self, tmp_path):
        with pytest.raises(TypeError, match="shadow_tracker_required"):
            make_stack(tmp_path, tracker=object())


class TestClosedLoop:
    def test_reject_settle_stats_end_to_end(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path, fill_price=100.0)
        stack = make_stack(tmp_path, filters=FilterChain([DenyAll()]), tracker=tracker)
        stack["engine"].run(make_pair("sh-7-a", "sh-7-b"), account())

        settled = tracker.settle({"BTCUSDT": 90.0})

        assert settled == 1
        stats = tracker.stats("neg_engine_1")
        assert stats.blocked_count == 1
        assert stats.settled_count == 1
        assert stats.defended_loss_count == 1
        assert stats.cumulative_virtual_pnl_usd == pytest.approx(-10.0)
        assert ledger.outcomes()[0].status == SETTLED
