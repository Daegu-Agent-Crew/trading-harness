"""P0 오류 분류 테스트 — NON_RETRYABLE / RETRYABLE.

경계:
1) retCode 표: 10024·10003·110001 등은 NON_RETRYABLE, 10006·10016 은 RETRYABLE
2) 우선순위: 명시 code > 메시지 토큰 > 어댑터 hint > 기본값(NON_RETRYABLE)
3) AdapterError 는 code·error_class 를 싣고, 문자열 code 도 정수로 정규화
4) RetryPolicy: 지수 백오프·상한·예산 — RETRYABLE 만 재시도하고 NON 은 즉시 상향
5) ErrorEvent: NON_RETRYABLE 알림 단위 직렬화
"""
import pytest

from harness.errors import (
    ErrorClass,
    ErrorEvent,
    RetryPolicy,
    classify_adapter_error,
    classify_error,
)
from harness.exchange import AdapterError


class TestCodeTable:
    @pytest.mark.parametrize("code", [10024, 10003, 10005, 10018, 110001, 110006])
    def test_non_retryable_codes(self, code):
        assert classify_error(code) is ErrorClass.NON_RETRYABLE

    @pytest.mark.parametrize("code", [10000, 10006, 10016])
    def test_retryable_codes(self, code):
        assert classify_error(code) is ErrorClass.RETRYABLE

    def test_string_code_normalized(self):
        assert classify_error("10024") is ErrorClass.NON_RETRYABLE
        assert classify_error("10006") is ErrorClass.RETRYABLE

    def test_unknown_code_is_not_guessed_from_hint(self):
        # 표에 없는 코드는 메시지가 없으면 기본값(NON_RETRYABLE) — 재시도 금지.
        assert classify_error(999999) is ErrorClass.NON_RETRYABLE


class TestPriority:
    def test_code_wins_over_message(self):
        # 10024 규제 차단 — 메시지에 timeout 이 섞여도 재시도하지 않는다.
        assert (
            classify_error(10024, message="gateway timeout", retryable_hint=True)
            is ErrorClass.NON_RETRYABLE
        )

    def test_code_wins_over_retryable_code_conflict(self):
        assert classify_error(10006, message="invalid request") is ErrorClass.RETRYABLE

    def test_message_token_retryable(self):
        assert (
            classify_error(None, message="PaperTimeout: connection reset")
            is ErrorClass.RETRYABLE
        )
        assert (
            classify_error(None, message="service unavailable 503")
            is ErrorClass.RETRYABLE
        )

    def test_message_token_non_retryable(self):
        assert (
            classify_error(None, message="insufficient balance for order")
            is ErrorClass.NON_RETRYABLE
        )
        assert (
            classify_error(None, message="order qty not multiple of step size")
            is ErrorClass.NON_RETRYABLE
        )

    def test_message_wins_over_hint(self):
        assert (
            classify_error(None, message="invalid parameter", retryable_hint=True)
            is ErrorClass.NON_RETRYABLE
        )

    def test_hint_used_when_only_evidence(self):
        assert (
            classify_error(None, message="paper_failure", retryable_hint=True)
            is ErrorClass.RETRYABLE
        )
        assert (
            classify_error(None, message="paper_failure", retryable_hint=False)
            is ErrorClass.NON_RETRYABLE
        )

    def test_default_is_fail_closed(self):
        assert classify_error(None) is ErrorClass.NON_RETRYABLE
        assert classify_error(None, message="") is ErrorClass.NON_RETRYABLE


class TestAdapterError:
    def test_code_and_class_attached(self):
        exc = AdapterError("spot order rejected", code="10024", retryable=True)
        assert exc.code == 10024
        assert exc.error_class is ErrorClass.NON_RETRYABLE  # code 우선
        assert classify_adapter_error(exc) is ErrorClass.NON_RETRYABLE

    def test_retryable_timeout(self):
        exc = AdapterError("paper_timeout_after_fill", retryable=True)
        assert exc.code is None
        assert exc.error_class is ErrorClass.RETRYABLE
        assert classify_adapter_error(exc) is ErrorClass.RETRYABLE

    def test_non_integer_code_ignored(self):
        exc = AdapterError("paper_reject", code="not-a-code")
        assert exc.code is None
        assert exc.error_class is ErrorClass.NON_RETRYABLE

    def test_classify_plain_exception_is_fail_closed(self):
        assert classify_adapter_error(RuntimeError("boom")) is ErrorClass.NON_RETRYABLE


class TestRetryPolicy:
    def test_default_delays_are_exponential_and_capped(self):
        policy = RetryPolicy(max_attempts=5, base_delay_seconds=0.5, factor=2.0, max_delay_seconds=3.0)
        assert policy.delay_for(0) == pytest.approx(0.5)
        assert policy.delay_for(1) == pytest.approx(1.0)
        assert policy.delay_for(2) == pytest.approx(2.0)
        assert policy.delay_for(3) == pytest.approx(3.0)  # 4.0 → cap 3.0
        assert policy.delay_for(10) == pytest.approx(3.0)

    def test_should_retry_respects_budget_and_class(self):
        policy = RetryPolicy(max_attempts=3)
        assert policy.should_retry(0, ErrorClass.RETRYABLE) is True
        assert policy.should_retry(1, ErrorClass.RETRYABLE) is True
        assert policy.should_retry(2, ErrorClass.RETRYABLE) is False  # 예산 소진
        assert policy.should_retry(0, ErrorClass.NON_RETRYABLE) is False

    def test_run_retries_retryable_only(self):
        policy = RetryPolicy(max_attempts=4, base_delay_seconds=0.1, factor=2.0)
        sleeps: list[float] = []
        attempts = {"count": 0}

        def flaky():
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise AdapterError("temporarily unavailable", retryable=True)
            return "ok"

        result = policy.run(
            flaky,
            error_classifier=classify_adapter_error,
            sleep=sleeps.append,
        )
        assert result == "ok"
        assert attempts["count"] == 3
        assert sleeps == [pytest.approx(0.1), pytest.approx(0.2)]

    def test_run_propagates_non_retryable_without_sleep(self):
        policy = RetryPolicy(max_attempts=4)
        sleeps: list[float] = []

        def blocked():
            raise AdapterError("spot blocked", code=10024)

        with pytest.raises(AdapterError):
            policy.run(blocked, error_classifier=classify_adapter_error, sleep=sleeps.append)
        assert sleeps == []

    def test_run_reraises_after_budget(self):
        policy = RetryPolicy(max_attempts=2, base_delay_seconds=0.01)
        sleeps: list[float] = []

        def always():
            raise AdapterError("temporarily unavailable", retryable=True)

        with pytest.raises(AdapterError) as error:
            policy.run(always, error_classifier=classify_adapter_error, sleep=sleeps.append)
        assert "temporarily" in str(error.value)
        assert sleeps == [pytest.approx(0.01)]

    @pytest.mark.parametrize("attempts", [0, 11, -1])
    def test_invalid_max_attempts(self, attempts):
        with pytest.raises(ValueError):
            RetryPolicy(max_attempts=attempts)

    def test_invalid_delays(self):
        with pytest.raises(ValueError):
            RetryPolicy(base_delay_seconds=0)
        with pytest.raises(ValueError):
            RetryPolicy(base_delay_seconds=2.0, max_delay_seconds=1.0)


class TestErrorEvent:
    def test_serializes_alert_payload(self):
        event = ErrorEvent(
            error_class=ErrorClass.NON_RETRYABLE,
            message="spot order blocked",
            code=10024,
            strategy_id="funding_carry",
            symbol="BTCUSDT",
            idempotency_key="fc-1",
            pair_id="pair-1",
        )
        payload = event.to_dict()
        assert payload["error_class"] == "NON_RETRYABLE"
        assert payload["code"] == 10024
        assert payload["pair_id"] == "pair-1"
