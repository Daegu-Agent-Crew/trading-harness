"""P1 OOS 폐쇄 루프 배선 테스트 — FilterChain 비활성 룰 거절권 상실·Engine E2E.

경계:
1) 체인: 비활성 룰의 거절 무효(ALLOW), 활성 룰 거절 유지, 무효화 후 다음
   룰로 계속(순서 보존), 허용 판정은 비활성 조회 0회
2) 계약: deactivations 비-호출 가능 거부, 조회 결과 비-bool 거부, 조회 장애
   전파(닫힘 실패 — 모른 채 판정하는 것이 최악)
3) 원장 직결: DeactivationLedger.is_deactivated 를 체인에 그대로 꽂는다
4) Engine E2E 폐쇄 루프: 거절 → shadow 체결 → settle → review → 비활성 →
   같은 스펙이 실행으로 전환(예약·송신은 이때 처음), blocked·shadow 원장
   불변 유지. 방어 충분 룰은 비활성화되지 않고 계속 거절.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from harness.breaker import CircuitBreaker, DurableBreakerStore, HaltLock
from harness.engine import AccountState, Engine, SubmissionGate
from harness.exchange import PaperAdapter
from harness.filters import FilterChain, FilterDecision, BlockedLedger
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent
from harness.oos import DeactivationLedger, OOSGate
from harness.pair import DurablePairStore, PairExecutor, PairSpec
from harness.shadow import ShadowLedger, ShadowTracker

T0 = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
REVIEW_AT = T0 + timedelta(hours=6)


def make_intent(key: str, side: str = "buy", notional: float = 100.0) -> OrderIntent:
    return OrderIntent(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side=side,
        notional_usd=notional,
        max_slippage_bps=50,
        expires_at="2026-12-31T00:00:00+00:00",
        idempotency_key=key,
    )


def make_pair(leg1_key: str = "fd-a", leg2_key: str = "fd-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


class DenyAll:
    def __init__(self, rule_id: str = "neg_chain_1") -> None:
        self._rule_id = rule_id

    def decide(self, intent: OrderIntent) -> FilterDecision:
        return FilterDecision(False, self._rule_id, "chain deny")


class AllowAll:
    def decide(self, intent: OrderIntent) -> FilterDecision:
        return FilterDecision(True, "chain_allow")


def account(**overrides) -> AccountState:
    base = dict(equity_usd=10_000.0, exposure_usd={}, leverage=1.0)
    base.update(overrides)
    return AccountState(**base)


class TestFilterChainDeactivations:
    def test_rejection_without_deactivations_unchanged(self):
        chain = FilterChain([DenyAll()])
        decision = chain.decide(make_intent("fd-1"))
        assert decision.allowed is False
        assert decision.rule_id == "neg_chain_1"

    def test_deactivated_rule_rejection_voided(self):
        chain = FilterChain([DenyAll()], deactivations=lambda rid: rid == "neg_chain_1")
        decision = chain.decide(make_intent("fd-1"))
        assert decision.allowed is True
        assert decision.rule_id == "allow_all"

    def test_active_rule_still_rejects(self):
        chain = FilterChain([DenyAll()], deactivations=lambda rid: rid == "neg_other")
        decision = chain.decide(make_intent("fd-1"))
        assert decision.allowed is False
        assert decision.rule_id == "neg_chain_1"

    def test_voided_first_rule_falls_through_to_next(self):
        chain = FilterChain(
            [DenyAll("neg_first"), DenyAll("neg_second")],
            deactivations=lambda rid: rid == "neg_first",
        )
        decision = chain.decide(make_intent("fd-1"))
        assert decision.allowed is False
        assert decision.rule_id == "neg_second"

    def test_all_rejecting_rules_deactivated_allows(self):
        chain = FilterChain(
            [DenyAll("neg_first"), DenyAll("neg_second")],
            deactivations=lambda rid: True,
        )
        assert chain.decide(make_intent("fd-1")).allowed is True

    def test_allow_path_never_consults_deactivations(self):
        calls: list[str] = []

        def deactivations(rule_id: str) -> bool:
            calls.append(rule_id)
            return False

        chain = FilterChain([AllowAll()], deactivations=deactivations)
        assert chain.decide(make_intent("fd-1")).allowed is True
        assert calls == []

    def test_non_callable_deactivations_rejected(self):
        with pytest.raises(TypeError, match="deactivations_not_callable"):
            FilterChain([DenyAll()], deactivations="not-callable")

    def test_deactivation_check_not_bool_rejected(self):
        chain = FilterChain([DenyAll()], deactivations=lambda rid: 1)
        with pytest.raises(TypeError, match="deactivation_check_not_bool"):
            chain.decide(make_intent("fd-1"))

    def test_deactivation_check_failure_propagates(self):
        def exploding(rule_id: str) -> bool:
            raise sqlite3.OperationalError("deactivation ledger down")

        chain = FilterChain([DenyAll()], deactivations=exploding)
        with pytest.raises(sqlite3.OperationalError):
            chain.decide(make_intent("fd-1"))

    def test_real_ledger_lookup_wired_into_chain(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        from tests.test_oos_gate import make_record

        ledger.deactivate(make_record("neg_chain_1"))
        chain = FilterChain([DenyAll()], deactivations=ledger.is_deactivated)
        assert chain.decide(make_intent("fd-1")).allowed is True


class FailingDeactivationLedger(DeactivationLedger):
    def is_deactivated(self, rule_id: str) -> bool:
        raise sqlite3.OperationalError("deactivation ledger down")


def make_stack(
    tmp_path,
    *,
    filters=None,
    tracker=None,
    blocked_ledger=None,
):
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
        blocked_ledger=blocked_ledger,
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


class TestOOSClosedLoop:
    def test_rejection_shadow_review_then_execution(self, tmp_path):
        tracker, shadow_paper, shadow_ledger = make_tracker(tmp_path)
        blocked = BlockedLedger(tmp_path / "blocks.db", "paper", clock=lambda: T0)
        deactivations = DeactivationLedger(tmp_path / "oos.db", "paper")
        gate = OOSGate(deactivations)
        chain = FilterChain(
            [DenyAll("neg_loop_1")], deactivations=deactivations.is_deactivated
        )
        stack = make_stack(
            tmp_path, filters=chain, tracker=tracker, blocked_ledger=blocked
        )
        spec = make_pair("loop-a", "loop-b")

        # 1) 거절 — 원장 카운트·shadow 체결은 여기서만 일어난다.
        first = stack["engine"].run(spec, account())
        assert first.executed is False
        assert first.rule_id == "neg_loop_1"
        assert blocked.blocked_count("neg_loop_1") == 1
        assert len(shadow_ledger.outcomes("neg_loop_1")) == 1
        assert stack["adapter"].submitted_order_ids == ()

        # 2) 평가 — 놓친 이익 양수 + 방어 0 → 비활성화 조건.
        assert tracker.settle({"BTCUSDT": 110.0}) == 1
        stats = tracker.stats("neg_loop_1")
        assert stats.cumulative_virtual_pnl_usd == pytest.approx(10.0)
        assert stats.defense_ratio == 0.0

        # 3) OOS 게이트 심사 — 룰 자동 비활성화.
        records = gate.review(
            REVIEW_AT, {"neg_loop_1": T0}, tracker.stats()
        )
        assert [r.rule_id for r in records] == ["neg_loop_1"]
        assert deactivations.is_deactivated("neg_loop_1") is True

        # 4) 같은 스펙 재실행 — 거절권 상실로 예약·송신이 처음으로 일어난다.
        second = stack["engine"].run(spec, account())
        assert second.executed is True
        assert len(stack["adapter"].submitted_order_ids) == 2
        assert blocked.blocked_count("neg_loop_1") == 1
        assert len(shadow_ledger.outcomes("neg_loop_1")) == 1

    def test_defending_rule_survives_review_and_keeps_rejecting(self, tmp_path):
        tracker, shadow_paper, shadow_ledger = make_tracker(tmp_path)
        deactivations = DeactivationLedger(tmp_path / "oos.db", "paper")
        gate = OOSGate(deactivations)
        chain = FilterChain(
            [DenyAll("neg_loop_2")], deactivations=deactivations.is_deactivated
        )
        stack = make_stack(tmp_path, filters=chain, tracker=tracker)
        spec = make_pair("keep-a", "keep-b")

        first = stack["engine"].run(spec, account())
        assert first.executed is False
        # mark 하락 — 룰이 막은 손실(방어 성공), 누적 음수.
        assert tracker.settle({"BTCUSDT": 90.0}) == 1
        stats = tracker.stats("neg_loop_2")
        assert stats.cumulative_virtual_pnl_usd == pytest.approx(-10.0)
        assert stats.defense_ratio == 1.0

        assert gate.review(REVIEW_AT, {"neg_loop_2": T0}, tracker.stats()) == []
        assert deactivations.is_deactivated("neg_loop_2") is False

        second = stack["engine"].run(spec, account())
        assert second.executed is False
        assert second.rule_id == "neg_loop_2"
        assert stack["adapter"].submitted_order_ids == ()

    def test_engine_rejection_path_survives_deactivation_ledger_failure(
        self, tmp_path
    ):
        tracker, _, _ = make_tracker(tmp_path)
        failing = FailingDeactivationLedger(tmp_path / "oos.db", "paper")
        chain = FilterChain(
            [DenyAll("neg_fail_1")], deactivations=failing.is_deactivated
        )
        stack = make_stack(tmp_path, filters=chain, tracker=tracker)
        with pytest.raises(sqlite3.OperationalError):
            stack["engine"].run(make_pair("fail-a", "fail-b"), account())
        # 닫힘 실패 — 예약·송신 0건 불변.
        assert stack["adapter"].submitted_order_ids == ()
        assert len(tracker.ledger.outcomes("neg_fail_1")) == 0
