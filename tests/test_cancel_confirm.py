"""P0-7 Cancel-Confirm 루프 테스트 — 주문 상태 5분류·취소 확정 후에만 전이.

경계:
1) 5분류: FILLED / PARTIALLY_FILLED / OPEN / CANCELED / REJECTED
2) leg1 OPEN → cancel-confirm → CANCELED(체결 0) → ABORTED, 롤백 주문 없음
3) 취소가 확인되지 않으면(고집스런 OPEN) CancelUnconfirmedError + 상태 불변(PENDING)
4) leg1 부분 체결 후 취소 → 체결분만으로 헤지 진행 (노출을 버리지 않는다)
5) leg2 OPEN → 취소 확정 → 즉시 롤백 (살아 있는 주문 위에 청산 주문을 얹지 않는다)
6) leg2 부분 체결 후 취소 → 잔여 노출만 롤백
7) 롤백 부분 체결·미체결 취소 → RollbackFailedError, LEG1_FILLED 유지(조용한 종결 금지)
8) ABORTED 재실행은 신규 송신 0건
"""
import pytest

from harness.engine import SubmissionGate
from harness.exchange import OrderState, PaperAdapter
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent, PairState
from harness.pair import (
    CancelUnconfirmedError,
    DurablePairStore,
    PairExecutor,
    PairSpec,
    RollbackFailedError,
    pair_id_for,
    rollback_key_for,
)


def make_intent(key: str, side: str = "buy", notional: float = 100.0, **overrides) -> OrderIntent:
    base = dict(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side=side,
        notional_usd=notional,
        max_slippage_bps=50,
        expires_at="2099-12-31T00:00:00+00:00",
        idempotency_key=key,
    )
    base.update(overrides)
    return OrderIntent(**base)


def make_pair(leg1_key: str = "cc-a", leg2_key: str = "cc-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


def make_stack(tmp_path, adapter: PaperAdapter, **kwargs):
    path = tmp_path / "harness.db"
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    pairs = DurablePairStore(path, "paper")
    return PairExecutor(gate, pairs, adapter, require_admission=False, **kwargs), pairs


class TestOrderStateClassification:
    def test_instant_fill_reports_filled(self):
        spec = make_pair()
        adapter = PaperAdapter()
        adapter.submit(spec.leg1, "cid-1")
        report = adapter.order_report("cid-1")
        assert report.state is OrderState.FILLED
        assert report.filled_notional_usd == pytest.approx(100.0)
        assert report.remaining_notional_usd == pytest.approx(0.0)
        assert report.is_live is False

    def test_partial_reports_partially_filled_and_live(self):
        spec = make_pair()
        adapter = PaperAdapter(partial_fill_keys={spec.leg1.idempotency_key: 0.25})
        adapter.submit(spec.leg1, "cid-p")
        report = adapter.order_report("cid-p")
        assert report.state is OrderState.PARTIALLY_FILLED
        assert report.filled_notional_usd == pytest.approx(25.0)
        assert report.remaining_notional_usd == pytest.approx(75.0)
        assert report.is_live is True

    def test_open_reports_live_zero_fill(self):
        spec = make_pair()
        adapter = PaperAdapter(open_keys={spec.leg1.idempotency_key})
        adapter.submit(spec.leg1, "cid-o")
        report = adapter.order_report("cid-o")
        assert report.state is OrderState.OPEN
        assert report.filled_qty == 0.0
        assert report.is_live is True
        assert adapter.order_status("cid-o") is None

    def test_canceled_and_rejected_reports(self):
        spec = make_pair(leg1_key="cc-cx-a", leg2_key="cc-cx-b")
        adapter = PaperAdapter(open_keys={"cc-cx-a"}, rejected_keys={"cc-cx-b"})
        adapter.submit(spec.leg1, "cid-c")
        assert adapter.cancel_order("cid-c").accepted is True
        assert adapter.order_report("cid-c").state is OrderState.CANCELED
        adapter.submit(spec.leg2, "cid-r")
        assert adapter.order_report("cid-r").state is OrderState.REJECTED

    def test_unknown_order_report_is_none(self):
        adapter = PaperAdapter()
        assert adapter.order_report("cid-none") is None
        assert adapter.order_status("cid-none") is None
        ack = adapter.cancel_order("cid-none")
        assert ack.accepted is False
        assert ack.reason == "order_not_found"


class TestLeg1CancelConfirm:
    def test_open_leg1_canceled_unfilled_aborts_without_rollback(self, tmp_path):
        spec = make_pair()
        adapter = PaperAdapter(open_keys={spec.leg1.idempotency_key})
        executor, pairs = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ABORTED
        assert result.error == "leg1_canceled_unfilled"
        assert result.leg1_fill is None
        assert result.rollback_fill is None
        assert len(adapter.submitted_order_ids) == 1  # 롤백 청산 주문 없음
        assert pairs.get(result.pair_id).state is PairState.ABORTED

    def test_unconfirmed_cancel_does_not_change_state(self, tmp_path):
        spec = make_pair()
        adapter = PaperAdapter(
            open_keys={spec.leg1.idempotency_key},
            stubborn_cancel_keys={spec.leg1.idempotency_key},
        )
        executor, pairs = make_stack(tmp_path, adapter)

        with pytest.raises(CancelUnconfirmedError) as error:
            executor.execute_pair(spec)

        assert error.value.state == OrderState.OPEN.value
        record = pairs.get(pair_id_for("paper", spec))
        assert record.state is PairState.PENDING  # 확정하지 않았다
        assert record.rollback_pending is False
        assert len(adapter.submitted_order_ids) == 1  # 청산·롤백 주문 없음

    def test_partial_leg1_then_cancel_hedges_the_filled_part(self, tmp_path):
        spec = make_pair(leg1_key="cc-pl-a", leg2_key="cc-pl-b")
        adapter = PaperAdapter(partial_fill_keys={spec.leg1.idempotency_key: 0.4})
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert result.leg1_fill.notional_usd == pytest.approx(40.0)
        assert result.leg2_fill.notional_usd == pytest.approx(40.0)
        # 2차 레그는 부분 체결 보정 키(:pf)로 송신된다 (요청량 100 이 아니다)
        second_id = adapter.submitted_order_ids[1]
        assert (
            adapter._orders[second_id].intent.idempotency_key
            == spec.leg2.idempotency_key + ":pf"
        )


class TestLeg2CancelConfirm:
    def test_open_leg2_canceled_unfilled_rolls_back(self, tmp_path):
        spec = make_pair(leg1_key="cc-l2o-a", leg2_key="cc-l2o-b")
        adapter = PaperAdapter(open_keys={spec.leg2.idempotency_key})
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.leg2_fill is None
        assert result.rollback_fill.notional_usd == pytest.approx(100.0)
        assert result.error == "leg2_rejected_or_canceled_unfilled"
        assert len(adapter.submitted_order_ids) == 3  # leg1 + leg2(취소됨) + rollback

    def test_partial_leg2_rollback_only_covers_residual(self, tmp_path):
        spec = make_pair(leg1_key="cc-l2p-a", leg2_key="cc-l2p-b")
        adapter = PaperAdapter(partial_fill_keys={spec.leg2.idempotency_key: 0.4})
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.leg2_fill.notional_usd == pytest.approx(40.0)
        assert result.rollback_fill.notional_usd == pytest.approx(60.0)
        assert result.error == "leg2_partial_fill_residual"
        # 양방향 합계 = 1차 노출 (역방향 노출 없음)
        assert (
            result.leg2_fill.notional_usd + result.rollback_fill.notional_usd
            == pytest.approx(100.0)
        )


class TestRollbackCancelConfirm:
    def test_partial_rollback_stays_loud_and_keeps_leg1_filled(self, tmp_path):
        spec = make_pair(leg1_key="cc-rbp-a", leg2_key="cc-rbp-b")
        rb_key = rollback_key_for(spec.leg1.idempotency_key)
        adapter = PaperAdapter(
            fail_keys={spec.leg2.idempotency_key},
            partial_fill_keys={rb_key: 0.5},
        )
        executor, pairs = make_stack(tmp_path, adapter)

        with pytest.raises(RollbackFailedError) as error:
            executor.execute_pair(spec)

        assert str(error.value).startswith("rollback_partially_filled")
        record = pairs.get(error.value.pair_id)
        assert record.state is PairState.LEG1_FILLED
        assert record.rollback_pending is True
        fills = pairs.fills(error.value.pair_id)
        assert fills["rollback"].notional_usd == pytest.approx(50.0)  # 부분 청산 증거 보존

    def test_canceled_unfilled_rollback_raises(self, tmp_path):
        spec = make_pair(leg1_key="cc-rbc-a", leg2_key="cc-rbc-b")
        rb_key = rollback_key_for(spec.leg1.idempotency_key)
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key}, open_keys={rb_key})
        executor, pairs = make_stack(tmp_path, adapter)

        with pytest.raises(RollbackFailedError) as error:
            executor.execute_pair(spec)

        assert str(error.value).startswith("rollback_canceled_unfilled")
        assert pairs.get(error.value.pair_id).state is PairState.LEG1_FILLED


class TestReexecution:
    def test_aborted_pair_rerun_sends_nothing(self, tmp_path):
        spec = make_pair(leg1_key="cc-re-a", leg2_key="cc-re-b")
        adapter = PaperAdapter(open_keys={spec.leg1.idempotency_key})
        executor, _ = make_stack(tmp_path, adapter)
        executor.execute_pair(spec)
        submitted = adapter.submitted_order_ids

        again = executor.execute_pair(spec)

        assert again.state is PairState.ABORTED
        assert adapter.submitted_order_ids == submitted

    def test_cancel_confirm_attempt_bounds(self, tmp_path):
        adapter = PaperAdapter()
        with pytest.raises(ValueError):
            make_stack(tmp_path, adapter, cancel_confirm_attempts=0)
        with pytest.raises(ValueError):
            make_stack(tmp_path, adapter, cancel_confirm_attempts=21)
        with pytest.raises(ValueError):
            make_stack(tmp_path, adapter, cancel_poll_interval_seconds=-1.0)
