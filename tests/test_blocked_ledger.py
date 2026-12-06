"""P1 blocked_count 자동 집계 테스트 — BlockedLedger (+ Engine 배선은 2부).

경계:
1) 계약: allowed 판정 기록 거부, 비-FilterDecision/비-OrderIntent 거부,
   저장소 인자·시계 인자 검증
2) 집계: (rule_id, idempotency_key) 단위 정확히 1회 — 재거절 미카운트,
   같은 키 다른 payload 는 계약 위반으로 요란한 실패
3) 룰 분리: 같은 키가 다른 룰에 거절되면 별도 카운트
4) 영속: 인스턴스 재생성(재시작) 후에도 카운트·원본·중복 판정 유지
5) 원본: payload 스냅샷 불변(호출자 변형 무관), OrderIntent 왕복,
   주입 시계의 결정론적 first_blocked_at
"""
from datetime import datetime, timedelta, timezone

import pytest

from harness.filters import BlockedLedger, BlockedRecord, FilterDecision
from harness.models import OrderIntent

T0 = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)


def make_intent(key: str, notional: float = 100.0, **overrides) -> OrderIntent:
    base = dict(
        strategy_id="funding_carry",
        symbol="BTCUSDT",
        side="buy",
        notional_usd=notional,
        max_slippage_bps=50,
        expires_at="2026-12-31T00:00:00+00:00",
        idempotency_key=key,
    )
    base.update(overrides)
    return OrderIntent(**base)


def deny(rule_id: str = "neg_rule_1", reason: str = "거절") -> FilterDecision:
    return FilterDecision(False, rule_id, reason)


class TestLedgerContract:
    def test_memory_path_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="persistent database path"):
            BlockedLedger(":memory:", "paper")

    def test_blank_namespace_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="namespace"):
            BlockedLedger(tmp_path / "ledger.db", "  ")

    def test_clock_not_callable_rejected(self, tmp_path):
        with pytest.raises(TypeError, match="ledger_clock_not_callable"):
            BlockedLedger(tmp_path / "ledger.db", "paper", clock="not-callable")

    def test_allowed_decision_not_recordable(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        allow = FilterDecision(True, "allow_all", "")

        with pytest.raises(ValueError, match="ledger_rejections_only"):
            ledger.record_rejection(allow, make_intent("k-a"))

    def test_non_filter_decision_rejected(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        with pytest.raises(TypeError, match="filter_decision_required"):
            ledger.record_rejection(object(), make_intent("k-a"))

    def test_non_order_intent_rejected(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        with pytest.raises(TypeError, match="order_intent_required"):
            ledger.record_rejection(deny(), {"idempotency_key": "k-a"})

    def test_naive_clock_rejected(self, tmp_path):
        ledger = BlockedLedger(
            tmp_path / "ledger.db", "paper", clock=lambda: datetime(2026, 12, 7)
        )

        with pytest.raises(ValueError, match="ledger_clock_naive"):
            ledger.record_rejection(deny(), make_intent("k-a"))

    def test_blocked_count_rule_id_required(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        with pytest.raises(ValueError, match="ledger_rule_id_required"):
            ledger.blocked_count("  ")


class TestCounting:
    def test_new_rejection_counts_once(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        recorded = ledger.record_rejection(deny("neg_1"), make_intent("k-a"))

        assert recorded is True
        assert ledger.blocked_count("neg_1") == 1
        assert ledger.counts() == {"neg_1": 1}

    def test_duplicate_rejection_not_recounted(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        intent = make_intent("k-a")
        ledger.record_rejection(deny("neg_1"), intent)

        recorded = ledger.record_rejection(deny("neg_1"), intent)

        assert recorded is False
        assert ledger.blocked_count("neg_1") == 1

    def test_same_key_different_rules_counted_separately(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        intent = make_intent("k-a")
        ledger.record_rejection(deny("neg_1"), intent)

        recorded = ledger.record_rejection(deny("neg_2"), intent)

        assert recorded is True
        assert ledger.counts() == {"neg_1": 1, "neg_2": 1}

    def test_different_keys_same_rule_accumulate(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        ledger.record_rejection(deny("neg_1"), make_intent("k-a"))
        ledger.record_rejection(deny("neg_1"), make_intent("k-b"))

        assert ledger.blocked_count("neg_1") == 2

    def test_unknown_rule_count_is_zero_and_counts_empty(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")

        assert ledger.blocked_count("nope") == 0
        assert ledger.counts() == {}

    def test_same_key_different_payload_fails_loud(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        ledger.record_rejection(deny("neg_1"), make_intent("k-a", notional=100.0))

        with pytest.raises(ValueError, match="ledger_blocked_key_payload_conflict"):
            ledger.record_rejection(
                deny("neg_1"), make_intent("k-a", notional=250.0)
            )


class TestDurability:
    def test_counts_and_dedup_survive_reopen(self, tmp_path):
        path = tmp_path / "ledger.db"
        first = BlockedLedger(path, "paper")
        intent = make_intent("k-a")
        first.record_rejection(deny("neg_1"), intent)

        reopened = BlockedLedger(path, "paper")
        assert reopened.blocked_count("neg_1") == 1

        recorded = reopened.record_rejection(deny("neg_1"), intent)
        assert recorded is False  # 재시작 후 재거절도 중복 — 카운트 불변
        assert reopened.blocked_count("neg_1") == 1

    def test_namespaces_are_isolated(self, tmp_path):
        path = tmp_path / "ledger.db"
        paper = BlockedLedger(path, "paper")
        live = BlockedLedger(path, "live")

        paper.record_rejection(deny("neg_1"), make_intent("k-a"))

        assert live.blocked_count("neg_1") == 0
        assert live.counts() == {}


class TestRejectionRecords:
    def test_record_roundtrips_intent_payload(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        intent = make_intent("k-a", notional=123.5)

        ledger.record_rejection(deny("neg_1", "사유 코드 7"), intent)

        records = ledger.rejections("neg_1")
        assert len(records) == 1
        record = records[0]
        assert isinstance(record, BlockedRecord)
        assert record.rule_id == "neg_1"
        assert record.idempotency_key == "k-a"
        assert record.reason == "사유 코드 7"
        assert record.intent.to_json() == intent.to_json()

    def test_payload_snapshot_is_immutable_after_mutation(self, tmp_path):
        ledger = BlockedLedger(tmp_path / "ledger.db", "paper")
        intent = make_intent("k-a", notional=100.0)
        ledger.record_rejection(deny("neg_1"), intent)

        intent.notional_usd = 999.0  # 호출자 객체 변형 — 원장은 영향 없음

        assert ledger.rejections("neg_1")[0].intent.notional_usd == 100.0

    def test_injected_clock_is_deterministic(self, tmp_path):
        tick = {"n": 0}

        def clock() -> datetime:
            tick["n"] += 1
            return T0 + timedelta(minutes=tick["n"])

        ledger = BlockedLedger(tmp_path / "ledger.db", "paper", clock=clock)
        ledger.record_rejection(deny("neg_1"), make_intent("k-a"))
        ledger.record_rejection(deny("neg_1"), make_intent("k-b"))

        stamps = [r.first_blocked_at for r in ledger.rejections("neg_1")]
        assert stamps == [
            (T0 + timedelta(minutes=1)).isoformat(),
            (T0 + timedelta(minutes=2)).isoformat(),
        ]

    def test_rejections_filter_by_rule_and_deterministic_order(self, tmp_path):
        ledger = BlockedLedger(
            tmp_path / "ledger.db", "paper", clock=lambda: T0
        )
        ledger.record_rejection(deny("neg_1"), make_intent("k-b"))
        ledger.record_rejection(deny("neg_2"), make_intent("k-c"))
        ledger.record_rejection(deny("neg_1"), make_intent("k-a"))

        only_1 = ledger.rejections("neg_1")
        assert [r.idempotency_key for r in only_1] == ["k-a", "k-b"]
        assert all(r.rule_id == "neg_1" for r in only_1)

        every = ledger.rejections()
        assert [r.rule_id for r in every] == ["neg_1", "neg_1", "neg_2"]
