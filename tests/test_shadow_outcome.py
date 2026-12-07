"""P1 shadow_outcome 테스트 — ShadowLedger·ShadowTracker·shadow_stats.

경계:
1) 계약: allowed 판정 기록 거부, 비-PaperAdapter 거부, 저장소·시계 인자 검증,
   UNFILLED/PENDING 체결 계약(없는 체결 위조 금지), mark 가격 검증
2) 기록: (rule_id, idempotency_key) 단위 1회 — 재거절 미카운트·Paper 재송신 0,
   같은 키 다른 payload 요란한 실패, 송신 실패·미체결은 UNFILLED(None — 0 아님)
3) Paper 로그 매칭: 송신 후 order_report 상태가 진실 — 부분 체결은 체결분만,
   OPEN/REJECTED 는 반사실 불능
4) 평가 확정: PENDING→SETTLED 1회 CAS — 첫 mark·가상 손익 불변, 방향 부호
   (buy/sell 대칭), mark 없는 심볼은 PENDING 유지, UNFILLED 확정 불가
5) 영속: 인스턴스 재생성(재시작) 후 결과·중복 판정 유지
6) 집계: shadow_stats — 누적·방어 비율·None 방어 비율(판정 불가), 룰 분리
"""
from datetime import datetime, timedelta, timezone

import pytest

from harness.exchange import PaperAdapter
from harness.filters import FilterDecision
from harness.models import OrderIntent
from harness.shadow import (
    PENDING,
    SETTLED,
    UNFILLED,
    ShadowLedger,
    ShadowStats,
    ShadowTracker,
    shadow_order_id,
    shadow_stats,
)

T0 = datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)


def make_intent(key: str, side: str = "buy", notional: float = 100.0, **overrides) -> OrderIntent:
    base = dict(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side=side,
        notional_usd=notional,
        max_slippage_bps=50,
        expires_at="2026-12-31T00:00:00+00:00",
        idempotency_key=key,
    )
    base.update(overrides)
    return OrderIntent(**base)


def deny(rule_id: str = "neg_rule_1") -> FilterDecision:
    return FilterDecision(False, rule_id, "거절")


def make_tracker(tmp_path, paper=None, *, clock=None):
    paper = paper if paper is not None else PaperAdapter(fill_price=100.0)
    ledger = ShadowLedger(
        tmp_path / "shadow.db", "paper", clock=clock or (lambda: T0)
    )
    return ShadowTracker(paper, ledger), paper, ledger


class TestLedgerContract:
    def test_memory_path_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="persistent database path"):
            ShadowLedger(":memory:", "paper")

    def test_blank_namespace_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="namespace"):
            ShadowLedger(tmp_path / "s.db", " ")

    def test_clock_not_callable_rejected(self, tmp_path):
        with pytest.raises(TypeError, match="shadow_clock_not_callable"):
            ShadowLedger(tmp_path / "s.db", "paper", clock="x")

    def test_status_unknown_rejected(self, tmp_path):
        ledger = ShadowLedger(tmp_path / "s.db", "paper")
        with pytest.raises(ValueError, match="shadow_status_invalid"):
            ledger.record("r", make_intent("k"), fill=None, status="WEIRD")

    def test_pending_requires_fill(self, tmp_path):
        ledger = ShadowLedger(tmp_path / "s.db", "paper")
        with pytest.raises(ValueError, match="shadow_fill_required"):
            ledger.record("r", make_intent("k"), fill=None, status=PENDING)

    def test_unfilled_must_not_carry_fill(self, tmp_path):
        ledger = ShadowLedger(tmp_path / "s.db", "paper")
        fill = PaperAdapter(fill_price=100.0).submit(make_intent("k"), "c-1")
        with pytest.raises(ValueError, match="shadow_unfilled_must_not_carry_fill"):
            ledger.record("r", make_intent("k"), fill=fill, status=UNFILLED)

    def test_settle_mark_price_invalid(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))
        for bad in (0.0, -1.0, float("inf"), float("nan")):
            with pytest.raises(ValueError, match="shadow_mark_price_invalid"):
                ledger.settle("neg_rule_1", "k-a", mark_price=bad)

    def test_settle_unknown_key_returns_false(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))
        assert ledger.settle("neg_rule_1", "missing", mark_price=1.0) is False

    def test_settle_naive_clock_rejected(self, tmp_path):
        ledger = ShadowLedger(tmp_path / "s.db", "paper", clock=lambda: T0)
        fill = PaperAdapter(fill_price=100.0).submit(make_intent("k"), "c-1")
        ledger.record("r", make_intent("k"), fill=fill, status=PENDING)
        ledger._clock = lambda: T0.replace(tzinfo=None)
        with pytest.raises(ValueError, match="shadow_clock_naive"):
            ledger.settle("r", "k", mark_price=110.0)


class TestRecording:
    def test_new_rejection_shadow_fills_on_paper(self, tmp_path):
        tracker, paper, ledger = make_tracker(tmp_path)

        recorded = tracker.record_rejection(deny(), make_intent("k-a"))

        assert recorded is True
        (outcome,) = ledger.outcomes("neg_rule_1")
        assert outcome.status == PENDING
        assert outcome.fill is not None
        assert outcome.fill.fill_price == 100.0
        assert outcome.fill.filled_qty == pytest.approx(1.0)  # 100 notional / 100
        assert paper.submitted_order_ids == (
            shadow_order_id("neg_rule_1", "k-a"),
        )

    def test_duplicate_rejection_no_resubmit_no_recount(self, tmp_path):
        tracker, paper, ledger = make_tracker(tmp_path)
        intent = make_intent("k-a")
        tracker.record_rejection(deny(), intent)

        recorded = tracker.record_rejection(deny(), intent)

        assert recorded is False
        assert len(ledger.outcomes()) == 1
        assert len(paper.submitted_order_ids) == 1

    def test_same_key_different_payload_fails_loudly(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))

        with pytest.raises(ValueError, match="shadow_key_payload_conflict"):
            tracker.record_rejection(deny(), make_intent("k-a", notional=999.0))

    def test_allowed_decision_not_shadowable(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        with pytest.raises(ValueError, match="shadow_rejections_only"):
            tracker.record_rejection(
                FilterDecision(True, "allow_all", ""), make_intent("k-a")
            )

    def test_non_filter_decision_rejected(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        with pytest.raises(TypeError, match="filter_decision_required"):
            tracker.record_rejection(object(), make_intent("k-a"))

    def test_non_order_intent_rejected(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        with pytest.raises(TypeError, match="order_intent_required"):
            tracker.record_rejection(deny(), {"idempotency_key": "k"})

    def test_non_paper_adapter_rejected(self, tmp_path):
        ledger = ShadowLedger(tmp_path / "s.db", "paper")
        with pytest.raises(TypeError, match="shadow_paper_adapter_required"):
            ShadowTracker(object(), ledger)

    def test_paper_send_failure_records_unfilled_not_error(self, tmp_path):
        paper = PaperAdapter(fill_price=100.0, fail_keys={"k-a"})
        tracker, _, ledger = make_tracker(tmp_path, paper)

        recorded = tracker.record_rejection(deny(), make_intent("k-a"))

        assert recorded is True
        (outcome,) = ledger.outcomes()
        assert outcome.status == UNFILLED
        assert outcome.fill is None
        assert outcome.virtual_pnl_usd is None

    def test_open_order_is_unfilled_counterfactual(self, tmp_path):
        paper = PaperAdapter(fill_price=100.0, open_keys={"k-a"})
        tracker, _, ledger = make_tracker(tmp_path, paper)

        tracker.record_rejection(deny(), make_intent("k-a"))

        (outcome,) = ledger.outcomes()
        assert outcome.status == UNFILLED

    def test_rejected_order_is_unfilled_counterfactual(self, tmp_path):
        paper = PaperAdapter(fill_price=100.0, rejected_keys={"k-a"})
        tracker, _, ledger = make_tracker(tmp_path, paper)

        tracker.record_rejection(deny(), make_intent("k-a"))

        (outcome,) = ledger.outcomes()
        assert outcome.status == UNFILLED

    def test_partial_fill_snapshots_filled_portion_only(self, tmp_path):
        paper = PaperAdapter(
            fill_price=100.0, partial_fill_keys={"k-a": 0.25}
        )
        tracker, _, ledger = make_tracker(tmp_path, paper)

        tracker.record_rejection(deny(), make_intent("k-a", notional=400.0))

        (outcome,) = ledger.outcomes()
        assert outcome.status == PENDING
        assert outcome.fill.filled_qty == pytest.approx(1.0)  # 400*0.25 / 100
        assert outcome.fill.notional_usd == pytest.approx(100.0)

    def test_rules_are_independent_rows(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        intent = make_intent("k-a")
        tracker.record_rejection(deny("neg_1"), intent)
        tracker.record_rejection(deny("neg_2"), intent)

        assert len(ledger.outcomes()) == 2
        assert {o.rule_id for o in ledger.outcomes()} == {"neg_1", "neg_2"}


class TestSettlement:
    def test_buy_mark_up_is_missed_gain(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", notional=100.0))

        settled = tracker.settle({"BTCUSDT": 110.0})

        assert settled == 1
        (outcome,) = ledger.outcomes()
        assert outcome.status == SETTLED
        assert outcome.virtual_pnl_usd == pytest.approx(10.0)
        assert outcome.missed_gain is True
        assert outcome.defended_loss is False

    def test_buy_mark_down_is_defended_loss(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", notional=100.0))

        tracker.settle({"BTCUSDT": 90.0})

        (outcome,) = ledger.outcomes()
        assert outcome.virtual_pnl_usd == pytest.approx(-10.0)
        assert outcome.defended_loss is True

    def test_sell_sign_is_mirrored(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", side="sell", notional=100.0))

        tracker.settle({"BTCUSDT": 90.0})

        (outcome,) = ledger.outcomes()
        assert outcome.virtual_pnl_usd == pytest.approx(10.0)  # sell high, mark low

    def test_first_settlement_is_immutable(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", notional=100.0))
        tracker.settle({"BTCUSDT": 110.0})

        again = tracker.settle({"BTCUSDT": 200.0})

        assert again == 0
        (outcome,) = ledger.outcomes()
        assert outcome.mark_price == pytest.approx(110.0)
        assert outcome.virtual_pnl_usd == pytest.approx(10.0)
        assert outcome.settled_at is not None

    def test_symbol_without_mark_stays_pending(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))
        tracker.record_rejection(
            deny(), make_intent("k-b", symbol="ETHUSDT", notional=50.0)
        )

        settled = tracker.settle({"BTCUSDT": 110.0})

        assert settled == 1
        by_key = {o.idempotency_key: o for o in ledger.outcomes()}
        assert by_key["k-a"].status == SETTLED
        assert by_key["k-b"].status == PENDING

    def test_unfilled_cannot_settle(self, tmp_path):
        paper = PaperAdapter(fill_price=100.0, fail_keys={"k-a"})
        tracker, _, ledger = make_tracker(tmp_path, paper)
        tracker.record_rejection(deny(), make_intent("k-a"))

        settled = tracker.settle({"BTCUSDT": 110.0})

        assert settled == 0
        (outcome,) = ledger.outcomes()
        assert outcome.status == UNFILLED
        assert outcome.virtual_pnl_usd is None

    def test_mark_prices_not_mapping_rejected(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        with pytest.raises(TypeError, match="shadow_mark_prices_mapping_required"):
            tracker.settle([("BTCUSDT", 110.0)])

    def test_pending_view_lists_only_markable(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))
        # 같은 tracker 의 paper 에 k-b 실패 주입 — UNFILLED 는 pending 에 없다.
        tracker._paper.fail_keys.add("k-b")
        tracker.record_rejection(deny(), make_intent("k-b"))

        pending = ledger.pending()

        assert [o.idempotency_key for o in pending] == ["k-a"]


class TestPersistence:
    def test_outcomes_survive_restart(self, tmp_path):
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", notional=100.0))
        tracker.settle({"BTCUSDT": 105.0})

        reopened = ShadowLedger(tmp_path / "shadow.db", "paper", clock=lambda: T0)
        (outcome,) = reopened.outcomes()

        assert outcome.status == SETTLED
        assert outcome.virtual_pnl_usd == pytest.approx(5.0)

    def test_duplicate_after_restart_no_paper_resubmit(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))

        fresh_paper = PaperAdapter(fill_price=100.0)
        tracker2 = ShadowTracker(
            fresh_paper,
            ShadowLedger(tmp_path / "shadow.db", "paper", clock=lambda: T0),
        )
        recorded = tracker2.record_rejection(deny(), make_intent("k-a"))

        assert recorded is False
        assert fresh_paper.submitted_order_ids == ()

    def test_settled_outcome_first_blocked_at_frozen(self, tmp_path):
        later = T0 + timedelta(hours=3)
        tracker, _, ledger = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))
        first = ledger.outcomes()[0].first_blocked_at

        ledger._clock = lambda: later
        tracker.settle({"BTCUSDT": 110.0})

        (outcome,) = ledger.outcomes()
        assert outcome.first_blocked_at == first
        assert outcome.settled_at is not None


class TestStats:
    def test_stats_aggregates_rule(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny("neg_1"), make_intent("k-a", notional=100.0))
        tracker.record_rejection(deny("neg_1"), make_intent("k-b", notional=100.0))
        tracker.record_rejection(deny("neg_1"), make_intent("k-c", notional=100.0))
        tracker._paper.fail_keys.add("k-d")
        tracker.record_rejection(deny("neg_1"), make_intent("k-d", notional=100.0))
        tracker.settle({"BTCUSDT": 110.0})  # k-a,b,c: +10 each
        tracker._paper.fail_keys.clear()
        tracker.record_rejection(deny("neg_2"), make_intent("k-e", notional=100.0))

        stats = tracker.stats("neg_1")

        assert isinstance(stats, ShadowStats)
        assert stats.blocked_count == 4
        assert stats.settled_count == 3
        assert stats.pending_count == 0
        assert stats.unfilled_count == 1
        assert stats.cumulative_virtual_pnl_usd == pytest.approx(30.0)
        assert stats.missed_gain_count == 3
        assert stats.defended_loss_count == 0
        assert stats.defense_ratio == pytest.approx(0.0)
        assert stats.break_even_count == 0

    def test_defense_ratio_defended_case(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a", notional=100.0))
        tracker.record_rejection(deny(), make_intent("k-b", notional=100.0))
        tracker.settle({"BTCUSDT": 90.0})  # both defended -10

        stats = tracker.stats("neg_rule_1")

        assert stats.defended_loss_count == 2
        assert stats.defense_ratio == pytest.approx(1.0)
        assert stats.cumulative_virtual_pnl_usd == pytest.approx(-20.0)

    def test_defense_ratio_none_when_nothing_settled(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny(), make_intent("k-a"))

        stats = tracker.stats("neg_rule_1")

        assert stats.settled_count == 0
        assert stats.defense_ratio is None
        assert stats.pending_count == 1

    def test_stats_all_rules_dict(self, tmp_path):
        tracker, _, _ = make_tracker(tmp_path)
        tracker.record_rejection(deny("neg_1"), make_intent("k-a"))
        tracker.record_rejection(deny("neg_2"), make_intent("k-b"))

        stats = tracker.stats()

        assert set(stats) == {"neg_1", "neg_2"}
        assert stats["neg_1"].blocked_count == 1

    def test_shadow_stats_pure_function(self):
        outcomes = []
        stats = shadow_stats(outcomes, "neg_1")

        assert stats.blocked_count == 0
        assert stats.defense_ratio is None

        with pytest.raises(ValueError, match="shadow_stats_rule_id_required"):
            shadow_stats(outcomes, "  ")

    def test_shadow_order_id_is_deterministic(self):
        assert shadow_order_id("r", "k") == "shadow:r:k"
        assert shadow_order_id("r", "k") == shadow_order_id("r", "k")
        assert shadow_order_id("r", "k") != shadow_order_id("r2", "k")
