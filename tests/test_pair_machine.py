"""P0-5 원자적 페어 상태 머신 테스트 — Paper 어댑터 시뮬레이션.

HARNESS-PLAN P0 게이트의 '시뮬레이션(Paper 어댑터) 페어 실행·롤백 검증' 담당.

경계:
1) 정상 경로: PENDING → LEG1_FILLED → HEDGED, 체결 2건 영속 기록
2) 2차 레그 실패(10024 시뮬레이션) → 같은 호출 안에서 즉시 롤백 청산 송신,
   반대 방향·동일 물량, ROLLED_BACK 종결
3) 1차 레그 실패(미체결 확정) → ABORTED — 노출 없으므로 롤백 주문 없음
4) 1차 송신 예외 후 상태 조회에서 체결 확인 → 체결이 진실, 헤지 계속
5) 롤백 실패 → RollbackFailedError 상향 + rollback_pending 영속 →
   재실행 시 저장된 롤백 인텐트 그대로 재사용해 롤백 완료
6) 전이 강제: 법적 전이만 허용 — 스킵·역행·단말 부활 전부 거부
7) 멱등 재실행: 종결 페어 재제출은 신규 송신 0건 (Double-fill 차단)
8) 재개: LEG1_FILLED 영속 상태(크래시 시뮬레이션)에서 새 실행자가 헤지 완결
9) 스펙 계약: 동일 키·동일 방향·물량 불일치·롤백 키 충돌 거부
10) pair_id 재사용(다른 스펙) → PairConflictError
"""
import pytest

from harness.engine import SubmissionGate
from harness.exchange import AdapterError, Fill, PaperAdapter
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent, PairState, Side
from harness.pair import (
    DurablePairStore,
    PairConflictError,
    PairExecutor,
    PairResult,
    PairSpec,
    PairSpecError,
    PairTransitionError,
    RollbackFailedError,
    make_rollback_intent,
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


def make_pair(leg1_key: str = "fc-p1-a", leg2_key: str = "fc-p1-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


def make_stack(tmp_path, adapter: PaperAdapter, db_name: str = "harness.db"):
    path = tmp_path / db_name
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    pairs = DurablePairStore(path, "paper")
    # 이 파일은 상태 머신 자체를 검증한다 — Engine 단일 진입점 가드는
    # test_engine_entrypoint.py 가 담당하므로 여기서만 통행증 요구를 끈다.
    return PairExecutor(gate, pairs, adapter, require_admission=False), pairs


def drive_to_leg1_filled(tmp_path, adapter: PaperAdapter, spec: PairSpec):
    """크래시 시뮬레이션용: 1차 체결+LEG1_FILLED 영속까지만 수동 진행."""
    executor, pairs = make_stack(tmp_path, adapter)
    pair_id = pair_id_for("paper", spec)
    pairs.create(pair_id, spec.to_json())
    reservation = executor._gate.reserve(spec.leg1)
    fill = adapter.submit(spec.leg1, reservation.client_order_id)
    pairs.record_fill(pair_id, "leg1", fill)
    pairs.transition(pair_id, PairState.PENDING, PairState.LEG1_FILLED)
    return pair_id


class TestHappyPath:
    def test_hedged_with_two_fills_recorded(self, tmp_path):
        adapter = PaperAdapter()
        executor, pairs = make_stack(tmp_path, adapter)
        spec = make_pair()

        result = executor.execute_pair(spec)

        assert isinstance(result, PairResult)
        assert result.state is PairState.HEDGED
        assert result.error is None
        assert result.leg1_fill.side is Side.BUY
        assert result.leg2_fill.side is Side.SELL
        assert len(adapter.submitted_order_ids) == 2
        record = pairs.get(pair_id_for("paper", spec))
        assert record.state is PairState.HEDGED
        assert record.rollback_pending is False
        # 저장소(영속)에도 체결 2건 — 재시작해도 증거 유지
        assert set(pairs.fills(result.pair_id)) == {"leg1", "leg2"}

    def test_leg1_filled_persisted_before_leg2_submission(self, tmp_path):
        """LEG1_FILLED 전이는 2차 송신 전에 영속 — 크래시 안전성의 핵심 순서."""
        states_seen = []
        adapter = PaperAdapter()
        spec = make_pair()
        executor, pairs = make_stack(tmp_path, adapter)
        pair_id = pair_id_for("paper", spec)

        real_submit = adapter.submit

        def probing_submit(intent, client_order_id, **options):
            if intent.idempotency_key == spec.leg2.idempotency_key:
                # 2차 송신 시점에는 이미 LEG1_FILLED 가 저장소에 있어야 한다
                states_seen.append(pairs.get(pair_id).state)
            return real_submit(intent, client_order_id, **options)

        adapter.submit = probing_submit
        executor.execute_pair(spec)
        assert states_seen == [PairState.LEG1_FILLED]


class TestImmediateRollback:
    def test_leg2_failure_rolls_back_in_same_call(self, tmp_path):
        """10024 사고 방지 핵심: 2차 차단 → 같은 호출 안 즉시 청산, 지연 없음."""
        spec = make_pair()
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key})
        executor, pairs = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.error is not None and result.error.startswith("leg2_failed")
        # 롤백 청산: 1차(buy)의 반대(sell)·동일 물량·동일 심볼
        assert result.rollback_fill is not None
        assert result.rollback_fill.side is Side.SELL
        assert result.rollback_fill.notional_usd == pytest.approx(100.0)
        assert result.rollback_fill.symbol == "BTCUSDT"
        # 송신 순서: 1차 체결 → 2차 거부(송신 기록 없음) → 즉시 롤백 청산
        assert len(adapter.submitted_order_ids) == 2
        record = pairs.get(result.pair_id)
        assert record.state is PairState.ROLLED_BACK
        assert record.rollback_pending is True  # 이력 보존

    def test_rollback_intent_uses_deterministic_key(self, tmp_path):
        spec = make_pair()
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key})
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        expected_key = rollback_key_for(spec.leg1.idempotency_key)
        assert result.rollback_fill.client_order_id  # 예약된 청산 주문 ID
        store = DurableIntentStore(tmp_path / "harness.db", "paper")
        # 롤백 인텐트도 멱등 예약 대상 — 키 파생 규칙 고정
        assert expected_key == spec.leg1.idempotency_key + ":rb"

    def test_leg1_failure_aborts_without_rollback_order(self, tmp_path):
        """1차 미체결 → 노출 없음 → ABORTED, 롤백 주문은 아예 송신하지 않는다."""
        spec = make_pair()
        adapter = PaperAdapter(fail_keys={spec.leg1.idempotency_key})
        executor, pairs = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ABORTED
        assert result.error is not None and result.error.startswith("leg1")
        assert result.leg1_fill is None
        assert result.rollback_fill is None
        assert len(adapter.submitted_order_ids) == 0
        assert pairs.fills(result.pair_id) == {}

    def test_leg1_submit_error_but_actually_filled_continues_to_hedge(self, tmp_path):
        """송신 예외 후 상태 조회에서 체결이 확인되면 체결이 진실 — 헤지 계속."""
        spec = make_pair(leg1_key="fc-flaky-a", leg2_key="fc-flaky-b")
        adapter = PaperAdapter()
        real_submit = adapter.submit

        def flaky_submit(intent, client_order_id, **options):
            fill = real_submit(intent, client_order_id, **options)
            if intent.idempotency_key == "fc-flaky-a":
                raise AdapterError("paper_timeout_after_fill", retryable=True)
            return fill

        adapter.submit = flaky_submit
        executor, _ = make_stack(tmp_path, adapter)

        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert result.leg1_fill is not None
        assert result.leg2_fill is not None


class TestRollbackFailureAndResume:
    def test_rollback_submit_failure_stays_loud_and_persists(self, tmp_path):
        """롤백 청산마저 거부 → RollbackFailedError 상향 + LEG1_FILLED·rollback_pending 영속.
        재실행도 '예약됐으나 미체결'이면 계속 요란하게 실패 — 조용한 재시도 금지.
        (예약된 키의 재배치 판정은 P0-7 오류 분류·조정 경로의 몫)"""
        spec = make_pair(leg1_key="fc-rbf-a", leg2_key="fc-rbf-b")
        rb_key = rollback_key_for(spec.leg1.idempotency_key)
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key, rb_key})
        executor, pairs = make_stack(tmp_path, adapter)
        pair_id = pair_id_for("paper", spec)

        with pytest.raises(RollbackFailedError) as first_error:
            executor.execute_pair(spec)
        assert first_error.value.pair_id == pair_id

        record = pairs.get(pair_id)
        assert record.state is PairState.LEG1_FILLED  # 맨몸 노출 지속 — 치명 상태 영속
        assert record.rollback_pending is True
        assert record.rollback_intent_json is not None

        with pytest.raises(RollbackFailedError, match="rollback_unfilled_after_prior_attempt"):
            executor.execute_pair(spec)

    def test_crashed_rollback_resumes_and_completes(self, tmp_path):
        """크래시 시뮬레이션: 롤백 플래그+인텐트까지만 영속(청산 송신 직전 사망) →
        재실행이 롤백 청산을 송신해 ROLLED_BACK 완결."""
        spec = make_pair(leg1_key="fc-rbr-a", leg2_key="fc-rbr-b")
        setup_adapter = PaperAdapter()
        pair_id = drive_to_leg1_filled(tmp_path, setup_adapter, spec)
        executor, pairs = make_stack(tmp_path, setup_adapter)

        intent = make_rollback_intent(spec.leg1)
        reason = "leg2_failed:paper_reject:" + spec.leg2.idempotency_key
        pairs.set_rollback(pair_id, reason, intent.to_json())

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.rollback_fill is not None
        assert result.rollback_fill.side is Side.SELL
        assert result.rollback_fill.notional_usd == pytest.approx(100.0)
        assert result.error is not None and result.error.startswith("leg2_failed")

    def test_crash_after_rollback_fill_converts_to_rolled_back(self, tmp_path):
        """롤백 청산 체결 후 ROLLED_BACK 전이 전에 크래시 → 재실행이 상태 조회로
        체결을 확인하고 전이만 완결 — 재송신 0건."""
        spec = make_pair(leg1_key="fc-rba-a", leg2_key="fc-rba-b")
        setup_adapter = PaperAdapter()
        pair_id = drive_to_leg1_filled(tmp_path, setup_adapter, spec)
        executor, _ = make_stack(tmp_path, setup_adapter)

        intent = make_rollback_intent(spec.leg1)
        _, pairs_probe = make_stack(tmp_path, setup_adapter)
        pairs_probe.set_rollback(pair_id, "leg2_failed:simulated", intent.to_json())
        reservation = executor._gate.reserve(intent)
        setup_adapter.submit(intent, reservation.client_order_id)
        submitted_at_crash = setup_adapter.submitted_order_ids

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert setup_adapter.submitted_order_ids == submitted_at_crash  # 재송신 0건
        assert result.rollback_fill is not None
        assert result.rollback_fill.client_order_id == reservation.client_order_id

    def test_resume_from_leg1_filled_completes_hedge(self, tmp_path):
        """LEG1_FILLED 영속 후 프로세스 사망(크래시 시뮬레이션) → 새 실행자가
        2차 레그부터 이어서 헤지 완결 — 1차 재송신 없음."""
        spec = make_pair(leg1_key="fc-crash-a", leg2_key="fc-crash-b")
        setup_adapter = PaperAdapter()
        pair_id = drive_to_leg1_filled(tmp_path, setup_adapter, spec)

        fresh_adapter = PaperAdapter()  # 새 프로세스의 어댑터 — 체결 기억 없음
        executor, pairs = make_stack(tmp_path, fresh_adapter)
        result = executor.execute_pair(spec)

        assert result.state is PairState.HEDGED
        assert result.leg2_fill is not None
        # 새 어댑터에는 2차 레그만 송신되었다 (1차는 예약으로 재송신 차단)
        assert len(fresh_adapter.submitted_order_ids) == 1
        assert pairs.get(pair_id).state is PairState.HEDGED

    def test_leg2_prior_reservation_unfilled_rolls_back(self, tmp_path):
        """2차 예약은 있으나 미체결(크래시 직후) → 즉시 롤백 경로."""
        spec = make_pair(leg1_key="fc-rb2-a", leg2_key="fc-rb2-b")
        setup_adapter = PaperAdapter()
        drive_to_leg1_filled(tmp_path, setup_adapter, spec)

        # 2차 예약만 수립(송신은 하지 않음 — 크래시 직후 상황)
        executor, _ = make_stack(tmp_path, setup_adapter)
        executor._gate.reserve(spec.leg2)

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert result.error is not None
        assert result.error.startswith("leg2_unfilled")
        assert result.rollback_fill is not None


class TestTransitionEnforcement:
    def test_illegal_transitions_rejected(self, tmp_path):
        adapter = PaperAdapter()
        _, pairs = make_stack(tmp_path, adapter)
        spec = make_pair()
        pair_id = pair_id_for("paper", spec)
        pairs.create(pair_id, spec.to_json())

        with pytest.raises(PairTransitionError):
            pairs.transition(pair_id, PairState.PENDING, PairState.HEDGED)  # 스킵
        with pytest.raises(PairTransitionError):
            pairs.transition(pair_id, PairState.PENDING, PairState.ROLLED_BACK)  # 스킵

        pairs.transition(pair_id, PairState.PENDING, PairState.LEG1_FILLED)
        with pytest.raises(PairTransitionError):
            pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.PENDING)  # 역행

        pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.HEDGED)
        with pytest.raises(PairTransitionError):
            pairs.transition(pair_id, PairState.HEDGED, PairState.ROLLED_BACK)  # 단말 부활
        with pytest.raises(PairTransitionError):
            pairs.transition(pair_id, PairState.HEDGED, PairState.LEG1_FILLED)

    def test_aborted_is_terminal(self, tmp_path):
        adapter = PaperAdapter(fail_keys={"fc-abort-a"})
        executor, pairs = make_stack(tmp_path, adapter)
        spec = make_pair(leg1_key="fc-abort-a", leg2_key="fc-abort-b")
        result = executor.execute_pair(spec)
        assert result.state is PairState.ABORTED

        with pytest.raises(PairTransitionError):
            pairs.transition(result.pair_id, PairState.ABORTED, PairState.LEG1_FILLED)
        with pytest.raises(PairTransitionError):
            pairs.transition(result.pair_id, PairState.ABORTED, PairState.HEDGED)

    def test_transition_unknown_pair_raises(self, tmp_path):
        adapter = PaperAdapter()
        _, pairs = make_stack(tmp_path, adapter)
        with pytest.raises(PairTransitionError):
            pairs.transition("pair-nonexistent", PairState.PENDING, PairState.LEG1_FILLED)


class TestIdempotentReexecution:
    def test_terminal_pair_rerun_sends_nothing(self, tmp_path):
        adapter = PaperAdapter()
        executor, _ = make_stack(tmp_path, adapter)
        spec = make_pair()

        first = executor.execute_pair(spec)
        submitted_after_first = adapter.submitted_order_ids

        second = executor.execute_pair(spec)

        assert second.state is PairState.HEDGED
        assert second.pair_id == first.pair_id
        assert adapter.submitted_order_ids == submitted_after_first  # 신규 송신 0건

    def test_rolled_back_pair_rerun_sends_nothing(self, tmp_path):
        spec = make_pair()
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key})
        executor, _ = make_stack(tmp_path, adapter)
        executor.execute_pair(spec)
        submitted_after_rollback = adapter.submitted_order_ids

        result = executor.execute_pair(spec)

        assert result.state is PairState.ROLLED_BACK
        assert adapter.submitted_order_ids == submitted_after_rollback


class TestPairSpecContract:
    @pytest.mark.parametrize(
        "leg1,leg2,code",
        [
            ("fc-x-a", "fc-x-a", "pair_legs_same_idempotency_key"),
        ],
    )
    def test_same_key_rejected(self, tmp_path, leg1, leg2, code):
        spec = PairSpec(make_intent(leg1, "buy"), make_intent(leg2, "sell"))
        with pytest.raises(PairSpecError, match=code):
            spec.validate()

    def test_same_side_rejected(self, tmp_path):
        spec = PairSpec(make_intent("fc-y-a", "buy"), make_intent("fc-y-b", "buy"))
        with pytest.raises(PairSpecError, match="pair_legs_same_side"):
            spec.validate()

    def test_notional_mismatch_rejected(self, tmp_path):
        spec = PairSpec(
            make_intent("fc-z-a", "buy", 100.0),
            make_intent("fc-z-b", "sell", 150.0),
        )
        with pytest.raises(PairSpecError, match="pair_legs_notional_mismatch"):
            spec.validate()

    def test_rollback_key_collision_rejected(self, tmp_path):
        leg1 = make_intent("fc-c-a", "buy")
        colliding_key = rollback_key_for(leg1.idempotency_key)
        spec = PairSpec(leg1, make_intent(colliding_key, "sell"))
        with pytest.raises(PairSpecError, match="pair_rollback_key_collision"):
            spec.validate()

    def test_contract_invalid_leg_rejected(self, tmp_path):
        bad = make_intent("fc-bad", "buy", symbol="BTCUSD")  # 비-USDT
        spec = PairSpec(bad, make_intent("fc-bad-b", "sell"))
        with pytest.raises(Exception):
            spec.validate()

    def test_pair_id_reuse_with_different_spec_conflicts(self, tmp_path):
        adapter = PaperAdapter()
        executor, _ = make_stack(tmp_path, adapter)
        spec = make_pair(leg1_key="fc-dup-a", leg2_key="fc-dup-b")
        executor.execute_pair(spec)

        # 같은 키 쌍, 다른 물량 → 같은 pair_id → 충돌(조용한 재시도 금지)
        mutated = PairSpec(
            make_intent("fc-dup-a", "buy", 200.0),
            make_intent("fc-dup-b", "sell", 200.0),
        )
        with pytest.raises(PairConflictError):
            executor.execute_pair(mutated)


class TestStoreGuards:
    def test_memory_database_rejected(self):
        with pytest.raises(ValueError):
            DurablePairStore(":memory:", "paper")

    def test_blank_namespace_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            DurablePairStore(tmp_path / "x.db", "  ")

    def test_record_fill_invalid_leg_rejected(self, tmp_path):
        adapter = PaperAdapter()
        _, pairs = make_stack(tmp_path, adapter)
        fill = Fill(
            client_order_id="cle2-x",
            symbol="BTCUSDT",
            side=Side.BUY,
            notional_usd=100.0,
            fill_price=1.0,
            filled_qty=100.0,
        )
        with pytest.raises(ValueError, match="fill_leg_invalid"):
            pairs.record_fill("pair-x", "leg3", fill)

    def test_executor_requires_real_gate_and_store(self, tmp_path):
        adapter = PaperAdapter()
        with pytest.raises(TypeError):
            PairExecutor(gate=None, pairs=None, adapter=adapter)
