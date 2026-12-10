"""P0-4 엔진 통합 테스트 — SubmissionGate 송신 예약 게이트.

경계:
1) 신규 인텐트 → client_order_id 수여(is_new=True) — 유일한 송신 권한
2) 재제출(같은 키·같은 페이로드) → DuplicateIntentError + 기존 ID(조정용)
3) 게이트 재시작 후에도 재제출 차단 — 영속성이 Double-fill 핵심
4) 같은 키·다른 페이로드 → IntentConflictError (조용한 재시도 금지)
5) 메모리 전용 폴백 금지 — 영속 저장소 없이는 게이트 생성 자체가 거부
6) 계약 위반 인텐트는 저장소 도달 전 거부 — 거부가 상태를 오염시키지 않는다
7) 저장소 장애는 전파 — 빈 메모리 게이트로 폴백하지 않는다
"""
import sqlite3

import pytest

from harness.engine import DuplicateIntentError, SubmissionGate
from harness.idempotency import DurableIntentStore, IntentConflictError
from harness.models import OrderIntent


def make_intent(**overrides) -> OrderIntent:
    """유효한 기본 인텐트 — overrides 로 경계값을 끼워 넣는다."""
    base = dict(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side="buy",
        notional_usd=100.0,
        max_slippage_bps=50,
        expires_at="2099-12-31T00:00:00+00:00",
        idempotency_key="fc-20261204-0001",
    )
    base.update(overrides)
    return OrderIntent(**base)


class TestSubmissionGate:
    def test_new_intent_gets_client_order_id(self, tmp_path):
        gate = SubmissionGate(DurableIntentStore(tmp_path / "intents.db", "paper"))
        reservation = gate.reserve(make_intent())
        assert reservation.is_new is True
        assert reservation.client_order_id

    def test_resubmission_blocked_with_existing_id(self, tmp_path):
        gate = SubmissionGate(DurableIntentStore(tmp_path / "intents.db", "paper"))
        first = gate.reserve(make_intent())
        with pytest.raises(DuplicateIntentError) as exc_info:
            gate.reserve(make_intent())
        assert exc_info.value.client_order_id == first.client_order_id

    def test_restart_still_blocks_double_fill(self, tmp_path):
        path = tmp_path / "intents.db"
        first = SubmissionGate(DurableIntentStore(path, "paper")).reserve(make_intent())
        fresh_gate = SubmissionGate(DurableIntentStore(path, "paper"))
        with pytest.raises(DuplicateIntentError) as exc_info:
            fresh_gate.reserve(make_intent())
        assert exc_info.value.client_order_id == first.client_order_id

    def test_changed_payload_is_conflict_not_retry(self, tmp_path):
        gate = SubmissionGate(DurableIntentStore(tmp_path / "intents.db", "paper"))
        gate.reserve(make_intent())
        with pytest.raises(IntentConflictError):
            gate.reserve(make_intent(notional_usd=200.0))

    def test_memory_only_fallback_forbidden(self):
        with pytest.raises(TypeError, match="durable_store_required"):
            SubmissionGate(object())

    def test_invalid_intent_rejected_before_store(self, tmp_path):
        gate = SubmissionGate(DurableIntentStore(tmp_path / "intents.db", "paper"))
        with pytest.raises(ValueError, match="symbol_not_usdt_pair"):
            gate.reserve(make_intent(symbol="BTCUSD"))
        assert gate.reserve(make_intent()).is_new is True

    def test_store_failure_propagates_no_fallback(self, tmp_path, monkeypatch):
        gate = SubmissionGate(DurableIntentStore(tmp_path / "intents.db", "paper"))

        def broken_connect(self):
            raise sqlite3.OperationalError("database unavailable")

        monkeypatch.setattr(DurableIntentStore, "_connect", broken_connect)
        with pytest.raises(sqlite3.OperationalError):
            gate.reserve(make_intent())
