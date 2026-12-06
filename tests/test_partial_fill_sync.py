"""P0-7 Partial Fill 동기화 테스트 — 요청량이 아니라 실제 체결분 기준.

경계:
1) leg1 부분 체결 → leg2 목표 = leg1 체결분(요청량 아님), 보정 키(:pf)로 송신
2) 롤백 수량 = 실제 노출(leg1 체결분 − leg2 체결분) — 요청량 기준 청산 금지
3) leg2 부분 체결 → 잔여만 롤백, 2차+롤백 합계 = 1차 노출
4) 크래시(LEG1_FILLED 영속) 후 재개 — 같은 보정 키·같은 수량, 1차 재송신 없음
5) 재실행 멱등 — 부분 체결 페어도 신규 송신 0건
6) 보정 키 파생: 길이 한계·롤백 키와 충돌 없음, 명목 동률이면 원본 인텐트 유지
7) 미세 차이(1e-9 이내)는 완전 헤지로 판정
"""
import math

import pytest

from harness.engine import SubmissionGate
from harness.exchange import PaperAdapter
from harness.idempotency import DurableIntentStore
from harness.models import MAX_IDEMPOTENCY_KEY_LEN, OrderIntent, PairState
from harness.pair import (
    DurablePairStore,
    PairExecutor,
    PairSpec,
    PairSpecError,
    make_hedge_intent,
    make_rollback_intent,
    pair_id_for,
    partial_key_for,
    rollback_key_for,
    synced_notional,
)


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


def make_pair(leg1_key: str = "pf-a", leg2_key: str = "pf-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


def make_stack(tmp_path, adapter: PaperAdapter, **kwargs):
    path = tmp_path / "harness.db"
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    pairs = DurablePairStore(path, "paper")
    return PairExecutor(gate, pairs, adapter, require_admission=False, **kwargs), pairs


class TestHelpers:
    def test_synced_notional_is_min_of_requested_and_filled(self):
        assert synced_notional(100.0, 40.0) == pytest.approx(40.0)
        assert synced_notional(100.0, 100.0) == pytest.approx(100.0)
        # 체결분이 요청량을 넘는 이상값도 요청량을 상한으로 자른다
        assert synced_notional(100.0, 130.0) == pytest.approx(100.0)

    @pytest.mark.parametrize("requested,filled", [(0.0, 10.0), (100.0, 0.0), (-1.0, 10.0), (100.0, -1.0)])
    def test_synced_notional_rejects_non_positive(self, requested, filled):
        with pytest.raises(ValueError):
            synced_notional(requested, filled)

    def test_hedge_intent_keeps_original_when_equal(self):
        leg2 = make_intent("pf-h", "sell")
        assert make_hedge_intent(leg2, 100.0) is leg2

    def test_hedge_intent_derives_key_when_adjusted(self):
        leg2 = make_intent("pf-h2", "sell")
        adjusted = make_hedge_intent(leg2, 40.0)
        assert adjusted.notional_usd == pytest.approx(40.0)
        assert adjusted.idempotency_key == "pf-h2:pf"
        assert adjusted.symbol == leg2.symbol
        assert adjusted.side == leg2.side

    def test_partial_key_is_hash_shortened_when_long(self):
        long_key = "k" * MAX_IDEMPOTENCY_KEY_LEN
        derived = partial_key_for(long_key)
        assert len(derived) <= MAX_IDEMPOTENCY_KEY_LEN
        assert derived.startswith("pf-")
        assert derived != long_key
        assert derived == partial_key_for(long_key)  # 결정론

    def test_partial_and_rollback_keys_differ(self):
        assert partial_key_for("abc") != rollback_key_for("abc")

    def test_rollback_intent_uses_filled_amount(self):
        leg1 = make_intent("pf-rb", "buy")
        intent = make_rollback_intent(leg1, filled_notional_usd=37.5)
        assert intent.notional_usd == pytest.approx(37.5)
        assert intent.side.value == "sell"
        assert intent.idempotency_key == rollback_key_for(leg1.idempotency_key)

    def test_pair_spec_rejects_partial_key_collision(self):
        leg1 = make_intent("pf-col-a", "buy")
        colliding = partial_key_for(leg1.idempotency_key)
        with pytest.raises(PairSpecError, match="pair_partial_key_collision"):
            PairSpec(leg1, make_intent(colliding, "sell")).validate()


class TestLeg1Partial:
    def test_hedge_uses_leg1_filled_notional(self, tmp_path):
        spec = make_pair(leg1_key="pf-l1-a", leg2_key="pf-l1-b")
        adapter = PaperAdapter(partial_fill_keys={spec.leg1.idempotency_key: 0.4})
        executor, pairs = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert result.leg1_fill.notional_usd == pytest.approx(40.0)
        assert result.leg2_fill.notional_usd == pytest.approx(40.0)
        leg2_order = adapter._orders[adapter.submitted_order_ids[1]]
        assert leg2_order.intent.notional_usd == pytest.approx(40.0)
        assert leg2_order.intent.idempotency_key == spec.leg2.idempotency_key + ":pf"

    def test_rollback_amount_equals_filled_notional(self, tmp_path):
        spec = make_pair(leg1_key="pf-l1r-a", leg2_key="pf-l1r-b")
        adapter = PaperAdapter(
            partial_fill_keys={spec.leg1.idempotency_key: 0.35},
            # 부분 체결 보정 leg2 는 별도 키(:pf)로 나간다 — 그 키를 막아야 롤백 경로다
            fail_keys={partial_key_for(spec.leg2.idempotency_key)},
        )
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.leg1_fill.notional_usd == pytest.approx(35.0)
        assert result.rollback_fill.notional_usd == pytest.approx(35.0)
        rollback_order = adapter._orders[adapter.submitted_order_ids[-1]]
        assert rollback_order.intent.notional_usd == pytest.approx(35.0)

    def test_tiny_rounding_gap_counts_as_hedged(self, tmp_path):
        spec = make_pair(leg1_key="pf-t-a", leg2_key="pf-t-b")
        # 100 * (1 - 5e-12) = 99.9999999995 → 잔차 5e-10 < 1e-9 허용오차
        adapter = PaperAdapter(partial_fill_keys={spec.leg2.idempotency_key: 1 - 5e-12})
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert math.isclose(result.leg2_fill.notional_usd, 100.0, abs_tol=1e-9)


class TestResumeAfterCrash:
    def test_resume_hedges_partial_leg1_without_resending(self, tmp_path):
        spec = make_pair(leg1_key="pf-rs-a", leg2_key="pf-rs-b")
        setup_adapter = PaperAdapter(partial_fill_keys={spec.leg1.idempotency_key: 0.4})
        setup_executor, pairs = make_stack(tmp_path, setup_adapter)
        pair_id = pair_id_for("paper", spec)

        # 크래시 시뮬레이션: 1차 부분 체결(40) + LEG1_FILLED 영속까지만 진행
        pairs.create(pair_id, spec.to_json())
        reservation = setup_executor._gate.reserve(spec.leg1)
        fill = setup_adapter.submit(spec.leg1, reservation.client_order_id)
        assert fill.filled_qty == pytest.approx(40.0)
        pairs.record_fill(pair_id, "leg1", fill)
        pairs.transition(pair_id, PairState.PENDING, PairState.LEG1_FILLED)

        # 새 프로세스: 어댑터 기억 없음, DB·예약만 남아 있다
        fresh_adapter = PaperAdapter()
        executor, _ = make_stack(tmp_path, fresh_adapter)
        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert len(fresh_adapter.submitted_order_ids) == 1  # 2차 레그만 신규 송신
        hedged = fresh_adapter._orders[fresh_adapter.submitted_order_ids[0]]
        assert hedged.intent.notional_usd == pytest.approx(40.0)
        assert hedged.intent.idempotency_key == spec.leg2.idempotency_key + ":pf"

    def test_rerun_after_partial_hedge_sends_nothing(self, tmp_path):
        spec = make_pair(leg1_key="pf-id-a", leg2_key="pf-id-b")
        adapter = PaperAdapter(partial_fill_keys={spec.leg1.idempotency_key: 0.5})
        executor, _ = make_stack(tmp_path, adapter)
        executor.execute_pair(spec)
        submitted = adapter.submitted_order_ids

        again = executor.execute_pair(spec)

        assert again.state is PairState.HEDGED
        assert adapter.submitted_order_ids == submitted
