"""P0-7 Engine.run 단일 진입점 테스트 — HALT → 동결 → risk → filters → 실행.

경계:
1) 정상 경로: 게이트 5단계를 통과해야만 HEDGED, 송신 2건
2) 단독 호출 가드: Engine 을 거치지 않은 PairExecutor.execute_pair 는 거부(송신 0건)
3) 통행증: 1회용·페어 스펙에 묶임 — 재사용·다른 스펙 사용 모두 거부
4) HALT.lock 이 모든 것보다 먼저 — 파일 하나로 예약·필터·송신 0건
5) 브레이커 동결(STAGE1) → EntryFrozenError, 예약 0건
6) risk 위반(레버리지·심볼 비중) → rejected, 예약·송신·필터 0건
7) filter 거절 → rejected + rule_id, 예약·송신 0건
8) RollbackFailedError → 같은 호출 안에서 HALT.lock 즉시 생성, 이후 재진입 차단
9) CancelUnconfirmedError → HALT.lock (살아 있을 수 있는 주문 위 재진입 차단)
10) NON_RETRYABLE 결과는 error_class 로 노출되고 알림(ErrorEvent)이 발생
11) RETRYABLE 송신 실패는 백오프 재시도 후 성공
12) 생성자·입력 계약
"""
import sqlite3

import pytest

from harness.breaker import (
    CircuitBreaker,
    DurableBreakerStore,
    EntryFrozenError,
    HaltLock,
    HaltLockError,
    Position,
)
from harness.engine import AccountState, Engine, EngineResult, SubmissionGate
from harness.errors import ErrorClass, ErrorEvent, RetryPolicy
from harness.exchange import AdapterError, PaperAdapter
from harness.filters import FilterChain, FilterDecision
from harness.idempotency import DurableIntentStore
from harness.models import OrderIntent, PairState
from harness.pair import (
    CancelUnconfirmedError,
    DurablePairStore,
    EngineEntrypointRequiredError,
    PairExecutor,
    PairSpec,
    RollbackFailedError,
    pair_id_for,
    rollback_key_for,
)

T0 = "2026-12-06T00:00:00+00:00"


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


def make_pair(leg1_key: str = "en-a", leg2_key: str = "en-b") -> PairSpec:
    return PairSpec(make_intent(leg1_key, "buy"), make_intent(leg2_key, "sell"))


class RecordingFilter:
    """판정을 기록하는 필터 — 게이트 순서 검증용."""

    def __init__(self, decision: FilterDecision | None = None):
        self.decision = decision or FilterDecision(True, "test_allow")
        self.calls: list[str] = []

    def decide(self, intent: OrderIntent) -> FilterDecision:
        self.calls.append(intent.idempotency_key)
        return self.decision


class FlakyAdapter(PaperAdapter):
    """RETRYABLE(10006) 실패를 N회 주입한 뒤 정상 체결 — 백오프 경로 검증."""

    def __init__(self, fail_attempts: int = 2, code: int = 10006, **kwargs):
        super().__init__(**kwargs)
        self.fail_attempts = int(fail_attempts)
        self.failure_code = code
        self.attempts = 0

    def submit(self, intent, client_order_id, **options):
        self.attempts += 1
        if self.attempts <= self.fail_attempts:
            raise AdapterError("paper rate limit: try again", code=self.failure_code)
        return super().submit(intent, client_order_id, **options)


def make_engine(
    tmp_path,
    adapter=None,
    *,
    filters=None,
    pair_kwargs=None,
    retry_policy=None,
    alert=None,
):
    adapter = adapter or PaperAdapter()
    path = tmp_path / "harness.db"
    gate = SubmissionGate(DurableIntentStore(path, "paper"))
    pairs = DurablePairStore(path, "paper")
    events: list[ErrorEvent] = []
    sink = alert if alert is not None else events.append
    executor = PairExecutor(
        gate,
        pairs,
        adapter,
        retry_policy=retry_policy,
        alert=sink,
        sleep=lambda _seconds: None,
        **(pair_kwargs or {}),
    )
    store = DurableBreakerStore(path, "paper")
    halt = HaltLock(tmp_path / "HALT.lock")
    breaker = CircuitBreaker(gate=gate, adapter=adapter, store=store, halt=halt)
    engine_filters = filters if filters is not None else FilterChain([])
    engine = Engine(
        breaker=breaker,
        pairs=executor,
        halt=halt,
        filters=engine_filters,
        alert=sink,
    )
    return {
        "engine": engine,
        "executor": executor,
        "pairs_store": pairs,
        "halt": halt,
        "breaker": breaker,
        "adapter": adapter,
        "events": events,
        "path": path,
    }


def account(**overrides) -> AccountState:
    base = dict(equity_usd=10_000.0, exposure_usd={}, leverage=1.0)
    base.update(overrides)
    return AccountState(**base)


def intent_rows(path) -> int:
    db = sqlite3.connect(str(path))
    try:
        return db.execute("SELECT COUNT(*) FROM intents").fetchone()[0]
    finally:
        db.close()


class TestHappyPath:
    def test_five_stage_pipeline_executes_pair(self, tmp_path):
        stack = make_engine(tmp_path)
        spec = make_pair()

        result = stack["engine"].run(spec, account())

        assert isinstance(result, EngineResult)
        assert result.executed is True
        assert result.pair_result.state is PairState.HEDGED
        assert result.error_class is None
        assert len(stack["adapter"].submitted_order_ids) == 2
        assert stack["pairs_store"].get(pair_id_for("paper", spec)).state is PairState.HEDGED

    def test_filter_sees_both_legs(self, tmp_path):
        spy = RecordingFilter()
        stack = make_engine(tmp_path, filters=FilterChain([spy]))
        spec = make_pair(leg1_key="en-f1-a", leg2_key="en-f1-b")

        stack["engine"].run(spec, account())

        assert spy.calls == [spec.leg1.idempotency_key, spec.leg2.idempotency_key]


class TestSingleEntrypointGuard:
    def test_direct_pair_executor_call_is_blocked(self, tmp_path):
        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-g-a", leg2_key="en-g-b")

        with pytest.raises(EngineEntrypointRequiredError):
            stack["executor"].execute_pair(spec)

        assert stack["adapter"].submitted_order_ids == ()
        assert stack["pairs_store"].get(pair_id_for("paper", spec)) is None

    def test_admission_token_is_single_use(self, tmp_path):
        from harness.pair import _issue_admission_token

        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-t-a", leg2_key="en-t-b")
        token = _issue_admission_token(pair_id_for("paper", spec), spec.to_json())

        stack["executor"].execute_pair(spec, admission=token)
        with pytest.raises(EngineEntrypointRequiredError, match="reused"):
            stack["executor"].execute_pair(spec, admission=token)

    def test_admission_token_bound_to_spec(self, tmp_path):
        from harness.pair import _issue_admission_token

        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-b1-a", leg2_key="en-b1-b")
        other = make_pair(leg1_key="en-b2-a", leg2_key="en-b2-b")
        token = _issue_admission_token(pair_id_for("paper", spec), spec.to_json())

        with pytest.raises(EngineEntrypointRequiredError, match="mismatch"):
            stack["executor"].execute_pair(other, admission=token)
        assert stack["adapter"].submitted_order_ids == ()

    def test_engine_rerun_is_idempotent(self, tmp_path):
        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-id-a", leg2_key="en-id-b")

        stack["engine"].run(spec, account())
        submitted = stack["adapter"].submitted_order_ids
        again = stack["engine"].run(spec, account())

        assert again.pair_result.state is PairState.HEDGED
        assert stack["adapter"].submitted_order_ids == submitted


class TestHaltFirst:
    def test_halt_lock_blocks_before_risk_filter_and_reservation(self, tmp_path):
        spy = RecordingFilter()
        stack = make_engine(tmp_path, filters=FilterChain([spy]))
        stack["halt"].engage("manual_operator_halt", namespace="paper", stage="MANUAL")
        spec = make_pair(leg1_key="en-h-a", leg2_key="en-h-b")

        with pytest.raises(HaltLockError):
            stack["engine"].run(spec, account())

        assert spy.calls == []
        assert intent_rows(stack["path"]) == 0
        assert stack["adapter"].submitted_order_ids == ()
        assert stack["pairs_store"].get(pair_id_for("paper", spec)) is None

    def test_breaker_freeze_blocks_before_pair(self, tmp_path):
        stack = make_engine(tmp_path)
        stack["breaker"].evaluate(
            equity_usd=9500.0,
            initial_capital_usd=10_000.0,
            positions=[Position("BTCUSDT", "buy", 1000.0)],
            now=None,
        )
        submitted_by_breaker = stack["adapter"].submitted_order_ids
        spec = make_pair(leg1_key="en-bf-a", leg2_key="en-bf-b")

        with pytest.raises(EntryFrozenError):
            stack["engine"].run(spec, account())

        assert stack["adapter"].submitted_order_ids == submitted_by_breaker  # 페어 송신 0건
        assert stack["pairs_store"].get(pair_id_for("paper", spec)) is None


class TestRiskGate:
    def test_leverage_violation_rejected_before_filters(self, tmp_path):
        spy = RecordingFilter()
        stack = make_engine(tmp_path, filters=FilterChain([spy]))
        spec = make_pair(leg1_key="en-rl-a", leg2_key="en-rl-b")

        result = stack["engine"].run(spec, account(leverage=3.01))

        assert result.executed is False
        assert result.rejected_by == "risk"
        assert result.rule_id == "risk_leverage_cap"
        assert spy.calls == []
        assert intent_rows(stack["path"]) == 0
        assert stack["pairs_store"].get(pair_id_for("paper", spec)) is None

    def test_symbol_weight_violation_rejected(self, tmp_path):
        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-rw-a", leg2_key="en-rw-b")

        # equity 1000 · 기존 150 + 신규 100 = 250 > 20% 상한 200
        result = stack["engine"].run(
            spec, account(equity_usd=1000.0, exposure_usd={"BTCUSDT": 150.0})
        )

        assert result.rejected_by == "risk"
        assert result.rule_id == "risk_symbol_weight_cap"
        assert stack["adapter"].submitted_order_ids == ()

    def test_leverage_boundary_allowed(self, tmp_path):
        stack = make_engine(tmp_path)
        spec = make_pair(leg1_key="en-rb-a", leg2_key="en-rb-b")

        result = stack["engine"].run(spec, account(leverage=3.0))

        assert result.executed is True


class TestFilterGate:
    def test_filter_rejection_has_no_side_effects(self, tmp_path):
        deny = RecordingFilter(FilterDecision(False, "neg_rule_42", "거절 사유"))
        stack = make_engine(tmp_path, filters=FilterChain([deny]))
        spec = make_pair(leg1_key="en-fd-a", leg2_key="en-fd-b")

        result = stack["engine"].run(spec, account())

        assert result.executed is False
        assert result.rejected_by == "filter"
        assert result.rule_id == "neg_rule_42"
        assert result.reason == "거절 사유"
        assert intent_rows(stack["path"]) == 0
        assert stack["adapter"].submitted_order_ids == ()
        assert stack["pairs_store"].get(pair_id_for("paper", spec)) is None


class TestHaltOnFatalPairFailure:
    def test_rollback_failure_engages_halt_immediately(self, tmp_path):
        spec = make_pair(leg1_key="en-hr-a", leg2_key="en-hr-b")
        rb_key = rollback_key_for(spec.leg1.idempotency_key)
        adapter = PaperAdapter(fail_keys={spec.leg2.idempotency_key, rb_key})
        stack = make_engine(tmp_path, adapter)

        with pytest.raises(RollbackFailedError) as error:
            stack["engine"].run(spec, account())

        assert stack["halt"].exists() is True
        payload = stack["halt"].payload()
        assert payload["reason"] == "rollback_failed"
        assert payload["details"]["pair_id"] == error.value.pair_id
        assert stack["pairs_store"].get(error.value.pair_id).state is PairState.LEG1_FILLED
        # 알림: 롤백 실패는 NON_RETRYABLE ErrorEvent 로 나간다
        assert any(e.error_class is ErrorClass.NON_RETRYABLE for e in stack["events"])

        submitted = stack["adapter"].submitted_order_ids
        with pytest.raises(HaltLockError):  # 크론 재진입 물리 차단
            stack["engine"].run(spec, account())
        assert stack["adapter"].submitted_order_ids == submitted

    def test_unconfirmed_cancel_engages_halt(self, tmp_path):
        spec = make_pair(leg1_key="en-cu-a", leg2_key="en-cu-b")
        adapter = PaperAdapter(
            open_keys={spec.leg1.idempotency_key},
            stubborn_cancel_keys={spec.leg1.idempotency_key},
        )
        stack = make_engine(tmp_path, adapter)

        with pytest.raises(CancelUnconfirmedError):
            stack["engine"].run(spec, account())

        payload = stack["halt"].payload()
        assert payload["reason"] == "cancel_unconfirmed"
        assert stack["pairs_store"].get(pair_id_for("paper", spec)).state is PairState.PENDING


class TestErrorClassificationIntegration:
    def test_spot_block_reports_non_retryable_and_alerts(self, tmp_path):
        spec = make_pair(leg1_key="en-nr-a", leg2_key="en-nr-b")
        adapter = PaperAdapter(
            fail_keys={spec.leg1.idempotency_key},
            failure_codes={spec.leg1.idempotency_key: 10024},
        )
        stack = make_engine(tmp_path, adapter)

        result = stack["engine"].run(spec, account())

        assert result.executed is True
        assert result.pair_result.state is PairState.ABORTED
        assert result.error_class is ErrorClass.NON_RETRYABLE
        assert result.pair_result.error.startswith("leg1_failed")
        alerts = [e for e in stack["events"] if e.code == 10024]
        assert len(alerts) == 1
        assert alerts[0].error_class is ErrorClass.NON_RETRYABLE
        assert alerts[0].symbol == "BTCUSDT"

    def test_retryable_submit_failure_is_retried_with_backoff(self, tmp_path):
        spec = make_pair(leg1_key="en-rt-a", leg2_key="en-rt-b")
        adapter = FlakyAdapter(fail_attempts=2)
        sleeps: list[float] = []
        stack = make_engine(
            tmp_path,
            adapter,
            retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.5),
        )
        stack["executor"]._sleep = sleeps.append

        result = stack["engine"].run(spec, account())

        assert result.pair_result.state is PairState.HEDGED
        assert adapter.attempts == 4  # leg1 실패 2 + leg1 성공 1 + leg2 성공 1
        assert sleeps == [pytest.approx(0.5), pytest.approx(1.0)]
        assert len(adapter.submitted_order_ids) == 2

    def test_non_retryable_is_not_retried(self, tmp_path):
        spec = make_pair(leg1_key="en-nrt-a", leg2_key="en-nrt-b")
        adapter = FlakyAdapter(fail_attempts=5, code=10024)
        stack = make_engine(
            tmp_path,
            adapter,
            retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.5),
        )

        result = stack["engine"].run(spec, account())

        assert adapter.attempts == 1  # 재시도 없음
        assert result.pair_result.state is PairState.ABORTED
        assert result.error_class is ErrorClass.NON_RETRYABLE


class TestContracts:
    def test_constructor_type_guards(self, tmp_path):
        stack = make_engine(tmp_path)
        with pytest.raises(TypeError):
            Engine(breaker=object(), pairs=stack["executor"], halt=stack["halt"])
        with pytest.raises(TypeError):
            Engine(breaker=stack["breaker"], pairs=object(), halt=stack["halt"])
        with pytest.raises(TypeError):
            Engine(breaker=stack["breaker"], pairs=stack["executor"], halt=object())
        with pytest.raises(TypeError):
            Engine(
                breaker=stack["breaker"],
                pairs=stack["executor"],
                halt=stack["halt"],
                filters=object(),
            )

    def test_symbol_cap_bounds(self, tmp_path):
        stack = make_engine(tmp_path)
        for cap in (0.0, 1.01):
            with pytest.raises(ValueError):
                Engine(
                    breaker=stack["breaker"],
                    pairs=stack["executor"],
                    halt=stack["halt"],
                    symbol_cap=cap,
                )

    def test_halt_must_be_same_file_as_breaker(self, tmp_path):
        stack = make_engine(tmp_path)
        other = HaltLock(tmp_path / "OTHER.lock")
        with pytest.raises(ValueError, match="engine_halt_must_match_breaker_halt"):
            Engine(
                breaker=stack["breaker"],
                pairs=stack["executor"],
                halt=other,
            )

    @pytest.mark.parametrize(
        "overrides",
        [
            {"equity_usd": 0.0},
            {"equity_usd": -1.0},
            {"leverage": 0.0},
            {"exposure_usd": {"BTCUSDT": -1.0}},
            {"exposure_usd": {"BTCUSD": 10.0}},
        ],
    )
    def test_account_state_validation(self, overrides):
        with pytest.raises(ValueError):
            account(**overrides).validate()

    def test_engine_requires_account_state(self, tmp_path):
        stack = make_engine(tmp_path)
        with pytest.raises(TypeError):
            stack["engine"].run(make_pair(leg1_key="en-as-a", leg2_key="en-as-b"), object())
