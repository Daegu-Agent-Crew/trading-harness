"""P0-6 2단계 서킷브레이커 + HALT.lock 테스트 — Paper 어댑터 시뮬레이션.

경계:
1) HaltLock: 원자 생성·첫 사유 불변·깨진 lock 도 차단(닫힘 실패)·사람 release
2) 트리거(원금 -5% 경계 포함) → STAGE1: 진입 동결 + Reduce-Only 분할 지정가 송신
3) 미트리거 → ARMED 유지·송신 0건
4) 분할: 포지션별 N청크·마지막 청크 잔차 흡수·결정론적 키(재트립 충돌 없음)
5) 1단계 전량 체결 → SETTLED — 진입은 여전히 동결(중지 사전등록: 재개는 rearm 뿐)
6) 마감 전 미체결 잔존 → STAGE1 대기(시장가·lock 없음)
7) 마감 초과 → STAGE2: 잔여 비상 시장가 + HALT.lock (송신보다 먼저)
8) HALT.lock 존재 → check_entry HaltLockError — 크론 재진입 물리 차단
9) 재시작 시뮬레이션: 새 실행자의 STAGE2 재개 — 재송신 0건(멱등)·lock 유지
10) 2단계 시장가 실패 → BreakerEscalationError + lock 유지(사람 개입만 회복)
11) rearm: lock 잔존 시 거부, 해제 후 ARMED 복귀
12) 상태 기계: 법적 전이만 허용 — SETTLED→STAGE2·자기전이·역행 거부
13) ARMED + 외부 lock → evaluate HaltLockError(물리 차단이 판정에 우선)
14) 입력 계약: 비-USDT·중복 심볼·음수 물량·naive now·설정 경계 거부
"""
from datetime import datetime, timedelta, timezone

import pytest

from harness.breaker import (
    BREAKER_LEGAL_TRANSITIONS,
    BreakerEscalationError,
    BreakerInputError,
    BreakerSnapshot,
    BreakerStage,
    BreakerStateError,
    CircuitBreaker,
    DurableBreakerStore,
    EntryFrozenError,
    HaltLock,
    HaltLockError,
    Position,
    stage1_chunk_key,
    stage2_market_key,
)
from harness.engine import SubmissionGate
from harness.exchange import PaperAdapter
from harness.idempotency import DurableIntentStore
from harness.models import Side

T0 = datetime(2026, 12, 6, tzinfo=timezone.utc)


def make_stack(tmp_path, adapter=None, **breaker_kw):
    adapter = adapter or PaperAdapter()
    path = tmp_path / "harness.db"
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    store = DurableBreakerStore(path, "paper")
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(
        gate=gate, adapter=adapter, store=store, halt=halt, **breaker_kw
    )
    return breaker, adapter, halt, store


def pos(symbol="BTCUSDT", side="buy", notional=1000.0):
    return Position(symbol=symbol, side=side, notional_usd=notional)


def trip(breaker, now=T0, positions=None, equity=9500.0, initial=10000.0):
    """equity/initial=0.95 — 원금 -5% 경계(트리거 포함) 표준 시나리오."""
    return breaker.evaluate(
        equity_usd=equity,
        initial_capital_usd=initial,
        positions=positions if positions is not None else [pos()],
        now=now,
    )


class TestHaltLock:
    def test_engage_is_atomic_and_immutable(self, tmp_path):
        halt = HaltLock(tmp_path / "HALT.lock")
        assert halt.exists() is False
        created = halt.engage(
            "stage1_timeout", namespace="paper", stage="STAGE2", details={"trip_seq": 1}
        )
        assert created is True
        payload = halt.payload()
        assert payload["reason"] == "stage1_timeout"
        assert payload["namespace"] == "paper"
        assert payload["stage"] == "STAGE2"
        assert payload["details"] == {"trip_seq": 1}
        again = halt.engage("other_reason", namespace="paper", stage="STAGE2")
        assert again is False
        assert halt.payload()["reason"] == "stage1_timeout"  # 첫 사유 불변

    def test_release_is_strict_and_human_only(self, tmp_path):
        halt = HaltLock(tmp_path / "HALT.lock")
        with pytest.raises(HaltLockError):
            halt.release()  # 없는 lock 해제는 요란하게 실패
        halt.engage("r", namespace="paper", stage="STAGE2")
        halt.release()
        assert halt.exists() is False
        assert halt.payload() is None

    def test_corrupt_lock_still_blocks_fail_closed(self, tmp_path):
        lock = tmp_path / "HALT.lock"
        lock.write_text("{not json", encoding="utf-8")  # 크래시 중간 기록 시뮬레이션
        halt = HaltLock(lock)
        assert halt.exists() is True
        assert halt.payload() is None  # 깨져도 '존재'로 해석 — 차단 방향


class TestArmed:
    def test_fresh_breaker_is_armed_and_open(self, tmp_path):
        breaker, adapter, halt, _ = make_stack(tmp_path)
        snap = breaker.snapshot()
        assert snap.stage is BreakerStage.ARMED
        assert snap.trip_seq == 0
        assert breaker.entries_frozen() is False
        breaker.check_entry()  # 예외 없음
        assert adapter.submitted_order_ids == ()
        assert halt.exists() is False


class TestStage1Trip:
    def test_drawdown_boundary_trips_stage1(self, tmp_path):
        breaker, adapter, halt, _ = make_stack(tmp_path)
        snap = trip(breaker)  # 정확히 -5% 경계 — 트리거 포함
        assert snap.stage is BreakerStage.STAGE1
        assert snap.trip_seq == 1
        assert snap.reason == "drawdown_stage1"
        assert snap.deadline_at == (T0 + timedelta(minutes=30)).isoformat()
        assert breaker.entries_frozen() is True
        with pytest.raises(EntryFrozenError):
            breaker.check_entry()
        assert halt.exists() is False  # 1단계는 lock 없음 — lock 은 2단계 전용
        # 분할 지정가: 5청크·반대방향·reduce-only·총량 일치
        assert len(snap.stage1_orders) == 5
        for order in snap.stage1_orders:
            assert order.side is Side.SELL
            assert order.reduce_only is True
            assert order.order_type == "LIMIT"
            assert order.notional_usd == pytest.approx(200.0)
        assert len(adapter.submitted_order_ids) == 5
        assert len(snap.fills) == 5  # Paper 즉시 체결
        assert sum(o.notional_usd for o in snap.stage1_orders) == pytest.approx(1000.0)

    def test_no_drawdown_keeps_armed_and_silent(self, tmp_path):
        breaker, adapter, halt, _ = make_stack(tmp_path)
        snap = trip(breaker, equity=9600.0)
        assert snap.stage is BreakerStage.ARMED
        assert breaker.entries_frozen() is False
        breaker.check_entry()
        assert adapter.submitted_order_ids == ()
        assert halt.exists() is False

    def test_multiple_symbols_chunked_independently(self, tmp_path):
        breaker, adapter, _, _ = make_stack(tmp_path)
        snap = trip(
            breaker,
            positions=[pos("BTCUSDT", "buy", 1000.0), pos("ETHUSDT", "sell", 500.0)],
        )
        keys = [o.idempotency_key for o in snap.stage1_orders]
        assert len(keys) == 10 and len(set(keys)) == 10
        btc = [o for o in snap.stage1_orders if o.symbol == "BTCUSDT"]
        eth = [o for o in snap.stage1_orders if o.symbol == "ETHUSDT"]
        assert all(o.side is Side.SELL for o in btc)  # buy 포지션 → sell 청산
        assert all(o.side is Side.BUY for o in eth)  # sell 포지션 → buy 청산
        assert sum(o.notional_usd for o in btc) == pytest.approx(1000.0)
        assert sum(o.notional_usd for o in eth) == pytest.approx(500.0)

    def test_last_chunk_absorbs_rounding_remainder(self, tmp_path):
        breaker, _, _, _ = make_stack(tmp_path, stage1_chunks=3)
        snap = trip(breaker, positions=[pos(notional=10.0)])
        orders = snap.stage1_orders
        assert len(orders) == 3
        assert sum(o.notional_usd for o in orders) == pytest.approx(10.0)
        assert orders[-1].notional_usd == pytest.approx(10.0 - 2 * (10.0 / 3))
        assert all(o.notional_usd > 0 for o in orders)

    def test_retrip_after_rearm_uses_fresh_keys(self, tmp_path):
        breaker, _, halt, _ = make_stack(tmp_path)
        first = trip(breaker)
        first_keys = {o.idempotency_key for o in first.stage1_orders}
        breaker.rearm()
        assert breaker.snapshot().stage is BreakerStage.ARMED
        second = trip(breaker)
        second_keys = {o.idempotency_key for o in second.stage1_orders}
        assert second.trip_seq == 2
        assert first_keys & second_keys == set()


class TestSettled:
    def _run_to_settled(self, tmp_path):
        breaker, adapter, halt, _ = make_stack(tmp_path)
        trip(breaker)  # 5청크 즉시 체결
        snap = breaker.evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=1),
        )
        return breaker, adapter, halt, snap

    def test_full_liquidation_settles_and_keeps_entries_frozen(self, tmp_path):
        breaker, adapter, halt, snap = self._run_to_settled(tmp_path)
        assert snap.stage is BreakerStage.SETTLED
        assert snap.settled_at is not None
        assert snap.stage2_orders == ()
        assert halt.exists() is False  # 정산 성공 — 2단계 아님
        assert breaker.entries_frozen() is True  # 중지 사전등록: 재개는 rearm(사람)만
        with pytest.raises(EntryFrozenError):
            breaker.check_entry()

    def test_rearm_restores_entries_after_settlement(self, tmp_path):
        breaker, _, halt, snap = self._run_to_settled(tmp_path)
        rearmed = breaker.rearm()
        assert rearmed.stage is BreakerStage.ARMED
        assert rearmed.trip_seq == 1  # 재트립 키 충돌 방지용 시퀀스 보존
        breaker.check_entry()


class TestStage2Escalation:
    def _trip_with_failed_chunks(self, tmp_path, failed_indexes=(0, 3)):
        adapter = PaperAdapter()
        breaker, adapter, halt, store = make_stack(tmp_path, adapter)
        adapter.fail_keys = {
            stage1_chunk_key("paper", 1, "BTCUSDT", i) for i in failed_indexes
        }
        snap = trip(breaker)
        assert snap.stage is BreakerStage.STAGE1
        return breaker, adapter, halt, store

    def test_before_deadline_waits_without_market(self, tmp_path):
        breaker, adapter, halt, _ = self._trip_with_failed_chunks(tmp_path)
        snap = breaker.evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=10),
        )
        assert snap.stage is BreakerStage.STAGE1
        assert snap.stage2_orders == ()
        assert halt.exists() is False
        assert len(snap.fills) == 3  # 5 중 2 미체결
        # 송신 기록은 성공 3건뿐 — 실패 청크 재송신 없음(예약→조정 경로만)
        assert len(adapter.submitted_order_ids) == 3

    def test_timeout_escalates_market_and_halt(self, tmp_path):
        breaker, adapter, halt, _ = self._trip_with_failed_chunks(tmp_path)
        snap = breaker.evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=31),
        )
        assert snap.stage is BreakerStage.STAGE2
        assert snap.escalated_at is not None
        # 잔여 400 달러(미체결 2청크) 비상 시장가 1건
        assert len(snap.stage2_orders) == 1
        market = snap.stage2_orders[0]
        assert market.symbol == "BTCUSDT"
        assert market.side is Side.SELL
        assert market.order_type == "MARKET"
        assert market.reduce_only is True
        assert market.notional_usd == pytest.approx(400.0)
        assert market.idempotency_key == stage2_market_key("paper", 1, "BTCUSDT")
        assert market.idempotency_key in snap.fills  # 시장가 체결
        payload = halt.payload()
        assert payload["reason"] == "stage1_timeout_emergency_market"
        assert payload["stage"] == "STAGE2"
        with pytest.raises(HaltLockError):  # 크론 재진입 물리 차단
            breaker.check_entry()

    def test_stage2_restart_is_idempotent(self, tmp_path):
        breaker, adapter, halt, _ = self._trip_with_failed_chunks(tmp_path)
        breaker.evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=31),
        )
        # 재시작 시뮬레이션: 같은 DB·lock 파일, 전부 새 인스턴스
        path = tmp_path / "harness.db"
        gate = SubmissionGate(DurableIntentStore(path, "paper"))
        store = DurableBreakerStore(path, "paper")
        fresh_halt = HaltLock(tmp_path / "HALT.lock")
        reborn = CircuitBreaker(
            gate=gate, adapter=PaperAdapter(), store=store, halt=fresh_halt
        )
        snap = reborn.evaluate(
            equity_usd=9400.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=40),
        )
        assert snap.stage is BreakerStage.STAGE2
        assert reborn.snapshot().escalation_error is None
        with pytest.raises(HaltLockError):
            reborn.check_entry()
        # 사람 해제 + rearm 후 재개 — 자동 경로에는 존재하지 않는 시퀀스
        fresh_halt.release()
        reborn.rearm()
        reborn.check_entry()

    def test_market_failure_halts_fail_closed(self, tmp_path):
        adapter = PaperAdapter()
        breaker, adapter, halt, _ = make_stack(tmp_path, adapter)
        adapter.fail_keys = {stage1_chunk_key("paper", 1, "BTCUSDT", 0)}
        trip(breaker)  # 1청크 미체결 — 4체결
        adapter.fail_keys = {stage2_market_key("paper", 1, "BTCUSDT")}  # 시장가도 실패
        with pytest.raises(BreakerEscalationError):
            breaker.evaluate(
                equity_usd=9500.0,
                initial_capital_usd=10000.0,
                positions=[],
                now=T0 + timedelta(minutes=31),
            )
        assert halt.exists() is True  # lock 은 시장가보다 먼저 — 송신 실패여도 차단
        snap = breaker.snapshot()
        assert snap.stage is BreakerStage.STAGE2
        assert snap.escalation_error is not None
        assert "market_order_unfilled" in snap.escalation_error
        with pytest.raises(HaltLockError):
            breaker.check_entry()


class TestHaltPrecedence:
    def test_external_lock_blocks_armed_evaluate_and_entry(self, tmp_path):
        breaker, adapter, halt, _ = make_stack(tmp_path)
        halt.engage("manual_operator_halt", namespace="paper", stage="MANUAL")
        with pytest.raises(HaltLockError):
            trip(breaker)  # ARMED 여도 물리 lock 이 우선
        with pytest.raises(HaltLockError):
            breaker.check_entry()
        assert adapter.submitted_order_ids == ()  # 진입 동결 — 송신 0건

    def test_rearm_rejected_while_lock_engaged(self, tmp_path):
        breaker, _, halt, _ = make_stack(tmp_path)
        trip(breaker)
        halt.engage("manual", namespace="paper", stage="STAGE1")
        with pytest.raises(HaltLockError):
            breaker.rearm()
        halt.release()
        breaker.rearm()
        assert breaker.snapshot().stage is BreakerStage.ARMED


class TestBreakerStateMachine:
    def test_illegal_transitions_rejected(self, tmp_path):
        store = DurableBreakerStore(tmp_path / "harness.db", "paper")
        store.ensure_armed()
        snap = BreakerSnapshot(stage=BreakerStage.SETTLED, trip_seq=1)
        with pytest.raises(BreakerStateError):
            store.transition(BreakerStage.SETTLED, BreakerStage.STAGE2, snap)  # 정산 후 승격 금지
        with pytest.raises(BreakerStateError):
            store.transition(BreakerStage.STAGE1, BreakerStage.STAGE1, snap)  # 자기 전이 금지
        with pytest.raises(BreakerStateError):
            store.transition(BreakerStage.STAGE2, BreakerStage.STAGE1, snap)  # 역행 금지
        assert (BreakerStage.ARMED, BreakerStage.STAGE1) in BREAKER_LEGAL_TRANSITIONS

    def test_transition_is_idempotent_on_target(self, tmp_path):
        breaker, _, _, _ = make_stack(tmp_path)
        trip(breaker)
        settle = breaker.evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10000.0,
            positions=[],
            now=T0 + timedelta(minutes=1),
        )
        assert settle.stage is BreakerStage.SETTLED
        again = breaker._store.transition(
            BreakerStage.STAGE1, BreakerStage.SETTLED, settle
        )
        assert again.stage is BreakerStage.SETTLED  # 이미 도달 — 멱등 성공


class TestInputContract:
    def test_invalid_positions_rejected(self, tmp_path):
        breaker, _, _, _ = make_stack(tmp_path)
        with pytest.raises(BreakerInputError):
            trip(breaker, positions=[pos("BTCUSD")])  # 비-USDT
        with pytest.raises(BreakerInputError):
            trip(breaker, positions=[pos(), pos()])  # 중복 심볼
        with pytest.raises(BreakerInputError):
            trip(breaker, positions=[pos(notional=-5.0)])  # 음수 물량
        with pytest.raises(BreakerInputError):
            trip(breaker, positions=[Position("BTCUSDT", "hold", 100.0)])  # 방향 아님

    def test_naive_now_rejected(self, tmp_path):
        breaker, _, _, _ = make_stack(tmp_path)
        with pytest.raises(BreakerInputError):
            breaker.evaluate(
                equity_usd=9500.0,
                initial_capital_usd=10000.0,
                positions=[],
                now=datetime(2026, 12, 6),
            )

    def test_constructor_bounds(self, tmp_path):
        with pytest.raises(ValueError):
            make_stack(tmp_path, PaperAdapter(), stage1_chunks=0)
        with pytest.raises(ValueError):
            make_stack(tmp_path, PaperAdapter(), stage1_chunks=21)
        with pytest.raises(ValueError):
            make_stack(tmp_path, PaperAdapter(), stage1_timeout=timedelta(0))

    def test_invalid_capital_rejected_by_risk_gate(self, tmp_path):
        breaker, _, _, _ = make_stack(tmp_path)
        with pytest.raises(ValueError):
            breaker.evaluate(
                equity_usd=9500.0,
                initial_capital_usd=-1.0,
                positions=[],
                now=T0,
            )
