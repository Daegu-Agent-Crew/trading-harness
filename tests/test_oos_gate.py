"""P1 OOS 게이트 테스트 — DeactivationLedger·OOSGate.review.

경계:
1) 계약: 저장소 인자·namespace 검증, 비-DeactivationRecord 거부, floor 범위,
   now·schedule·stats 인자 검증(타입·naive 시각)
2) 비활성화: 룰 단위 정확히 1회 — 재기록 no-op, 다른 증거로 재시도도 첫 증거
   불변, 원장 불일치는 요란한 실패, namespace 분리
3) 판정: 미도래 유지, 도래(== 경계) 심사, 누적 양수+방어 비율 미달만 비활성화,
   누적 0/음수 유지, ratio None(판정 불가) 유지, 통계 없음 유지, floor 경계,
   커스텀 floor, 다중 룰 선택적·결정론 순서, 재심사 멱등
4) 영속: 인스턴스 재생성(재시작) 후 비활성 상태·기록·중복 판정 유지
5) 증거: 기록 스냅샷 필드 정확(집계·floor·review_after·deactivated_at),
   JSON 왕복, 비-UTC 시각 UTC 정규화
6) 닫힘 실패: 원장 조회·쓰기 장애 전파
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from harness.oos import (
    DEFENSE_RATIO_FLOOR,
    OOS_DEACTIVATION_REASON,
    DeactivationLedger,
    DeactivationRecord,
    OOSGate,
)
from harness.shadow import ShadowStats

T0 = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
T0_ISO = "2026-12-09T00:00:00+00:00"
REVIEW_AT = T0 + timedelta(hours=6)
REVIEW_AT_ISO = "2026-12-09T06:00:00+00:00"


def make_record(rule_id: str = "neg_rule_1", **overrides) -> DeactivationRecord:
    base = dict(
        rule_id=rule_id,
        reason=OOS_DEACTIVATION_REASON,
        review_after=T0_ISO,
        deactivated_at=REVIEW_AT_ISO,
        defense_ratio_floor=0.5,
        blocked_count=3,
        settled_count=2,
        pending_count=0,
        unfilled_count=1,
        cumulative_virtual_pnl_usd=25.0,
        defended_loss_count=0,
        missed_gain_count=2,
        defense_ratio=0.0,
    )
    base.update(overrides)
    return DeactivationRecord(**base)


def stats_of(
    rule_id: str = "neg_rule_1",
    *,
    blocked: int = 3,
    pending: int = 0,
    unfilled: int = 1,
    settled: int = 2,
    cumulative: float = 25.0,
    defended: int = 0,
    missed: int = 2,
    ratio: float | None = 0.0,
) -> ShadowStats:
    return ShadowStats(
        rule_id=rule_id,
        blocked_count=blocked,
        pending_count=pending,
        unfilled_count=unfilled,
        settled_count=settled,
        cumulative_virtual_pnl_usd=cumulative,
        defended_loss_count=defended,
        missed_gain_count=missed,
        defense_ratio=ratio,
    )


def hurting(rule_id: str = "neg_rule_1") -> ShadowStats:
    """누적 양수 + 방어 0 — 비활성화 대상 표본."""
    return stats_of(rule_id)


def make_gate(tmp_path, *, floor=None):
    ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
    if floor is None:
        return OOSGate(ledger), ledger
    return OOSGate(ledger, defense_ratio_floor=floor), ledger


class TestDeactivationLedgerContract:
    def test_memory_path_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="persistent database path"):
            DeactivationLedger(":memory:", "paper")

    def test_blank_namespace_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="namespace"):
            DeactivationLedger(tmp_path / "oos.db", "   ")

    def test_deactivate_rejects_non_record(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        with pytest.raises(TypeError, match="deactivation_record_required"):
            ledger.deactivate("not-a-record")

    def test_deactivate_rejects_blank_rule_id(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        with pytest.raises(ValueError, match="deactivation_rule_id_required"):
            ledger.deactivate(make_record(rule_id="   "))

    def test_is_deactivated_rejects_blank_rule_id(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        with pytest.raises(ValueError, match="ledger_rule_id_required"):
            ledger.is_deactivated("")


class TestDeactivationLedgerRecord:
    def test_deactivate_new_returns_true_and_roundtrip(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        record = make_record()
        assert ledger.deactivate(record) is True
        assert ledger.is_deactivated("neg_rule_1") is True
        stored = ledger.records()
        assert len(stored) == 1
        assert stored[0] == record
        assert stored[0].reason == OOS_DEACTIVATION_REASON
        assert ledger.deactivated_rules() == {"neg_rule_1"}

    def test_duplicate_deactivate_is_noop(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        assert ledger.deactivate(make_record()) is True
        assert ledger.deactivate(make_record()) is False
        assert len(ledger.records()) == 1

    def test_different_evidence_first_write_wins(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        first = make_record(cumulative_virtual_pnl_usd=25.0)
        assert ledger.deactivate(first) is True
        # 재심사 시점에 집계가 달라져도 첫 증거를 덮지 않는다.
        drifted = make_record(cumulative_virtual_pnl_usd=99.0, settled_count=5)
        assert ledger.deactivate(drifted) is False
        assert ledger.records()[0] == first

    def test_unknown_rule_is_not_deactivated(self, tmp_path):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        ledger.deactivate(make_record("neg_rule_1"))
        assert ledger.is_deactivated("neg_other") is False
        assert ledger.deactivated_rules() == {"neg_rule_1"}

    def test_namespace_isolation(self, tmp_path):
        path = tmp_path / "oos.db"
        paper = DeactivationLedger(path, "paper")
        live = DeactivationLedger(path, "live")
        paper.deactivate(make_record("neg_rule_1"))
        assert live.is_deactivated("neg_rule_1") is False
        assert live.deactivate(make_record("neg_rule_1")) is True
        assert len(paper.records()) == 1
        assert len(live.records()) == 1

    def test_persistence_across_restart(self, tmp_path):
        path = tmp_path / "oos.db"
        first = DeactivationLedger(path, "paper")
        first.deactivate(make_record())
        reopened = DeactivationLedger(path, "paper")
        assert reopened.is_deactivated("neg_rule_1") is True
        assert reopened.records()[0] == make_record()
        assert reopened.deactivate(make_record()) is False

    def test_json_roundtrip_with_none_ratio(self):
        record = make_record(defense_ratio=None, settled_count=0, cumulative_virtual_pnl_usd=0.0)
        assert DeactivationRecord.from_json(record.to_json()) == record

    def test_json_fields_mismatch_rejected(self):
        raw = make_record().to_json().replace("\"rule_id\"", "\"rule\"", 1)
        with pytest.raises(ValueError, match="deactivation_fields_mismatch"):
            DeactivationRecord.from_json(raw)


class TestOOSGateContract:
    def test_rejects_non_ledger(self, tmp_path):
        with pytest.raises(TypeError, match="deactivation_ledger_required"):
            OOSGate("not-a-ledger")

    @pytest.mark.parametrize("floor", [0.0, -0.1, 1.5, float("nan")])
    def test_floor_out_of_range(self, tmp_path, floor):
        ledger = DeactivationLedger(tmp_path / "oos.db", "paper")
        with pytest.raises(ValueError, match="floor_out_of_range"):
            OOSGate(ledger, defense_ratio_floor=floor)

    def test_floor_default_is_preregistered(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        assert gate.defense_ratio_floor == DEFENSE_RATIO_FLOOR == 0.5

    def test_now_not_datetime(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(TypeError, match="oos_now_not_datetime"):
            gate.review(123, {}, {})

    def test_now_naive_rejected(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(ValueError, match="oos_now_naive_datetime"):
            gate.review(datetime(2026, 12, 9), {}, {})

    def test_schedule_not_mapping(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(TypeError, match="oos_schedule_mapping_required"):
            gate.review(REVIEW_AT, ["neg_rule_1"], {})

    def test_stats_not_mapping(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(TypeError, match="oos_stats_mapping_required"):
            gate.review(REVIEW_AT, {}, ["x"])

    def test_schedule_value_not_datetime(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(TypeError, match="oos_review_after_not_datetime"):
            gate.review(REVIEW_AT, {"neg_rule_1": "2026-12-09"}, {})

    def test_schedule_naive_review_after_rejected(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(ValueError, match="oos_review_after_naive_datetime"):
            gate.review(REVIEW_AT, {"neg_rule_1": datetime(2026, 12, 9)}, {})

    def test_schedule_blank_rule_id_rejected(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(ValueError, match="oos_rule_id_required"):
            gate.review(REVIEW_AT, {"  ": T0}, {})

    def test_stats_value_not_shadowstats_rejected(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        with pytest.raises(TypeError, match="shadow_stats_required"):
            gate.review(
                REVIEW_AT,
                {"neg_rule_1": T0},
                {"neg_rule_1": "not-stats"},
            )


class TestOOSGateReview:
    def test_not_due_keeps_rule(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        result = gate.review(
            REVIEW_AT,
            {"neg_rule_1": REVIEW_AT + timedelta(hours=1)},
            {"neg_rule_1": hurting()},
        )
        assert result == []
        assert ledger.is_deactivated("neg_rule_1") is False

    def test_due_boundary_inclusive(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        result = gate.review(
            REVIEW_AT,
            {"neg_rule_1": REVIEW_AT},
            {"neg_rule_1": hurting()},
        )
        assert len(result) == 1
        assert ledger.is_deactivated("neg_rule_1") is True

    def test_hurting_rule_deactivates_with_exact_evidence(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        st = hurting("neg_rule_1")
        result = gate.review(
            REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}
        )
        assert len(result) == 1
        record = result[0]
        assert record.rule_id == "neg_rule_1"
        assert record.reason == OOS_DEACTIVATION_REASON
        assert record.review_after == T0_ISO
        assert record.deactivated_at == REVIEW_AT_ISO
        assert record.defense_ratio_floor == 0.5
        assert record.blocked_count == st.blocked_count
        assert record.settled_count == st.settled_count
        assert record.pending_count == st.pending_count
        assert record.unfilled_count == st.unfilled_count
        assert record.cumulative_virtual_pnl_usd == st.cumulative_virtual_pnl_usd
        assert record.defended_loss_count == st.defended_loss_count
        assert record.missed_gain_count == st.missed_gain_count
        assert record.defense_ratio == st.defense_ratio
        assert ledger.records()[0] == record

    def test_defense_adequate_keeps_rule(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        st = stats_of(settled=4, cumulative=40.0, defended=2, missed=2, ratio=0.5)
        result = gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st})
        assert result == []
        assert ledger.is_deactivated("neg_rule_1") is False

    def test_ratio_at_floor_boundary_keeps_rule(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        st = stats_of(settled=2, cumulative=30.0, defended=1, missed=1, ratio=0.5)
        assert gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}) == []

    def test_negative_cumulative_keeps_rule(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        st = stats_of(
            settled=2, cumulative=-15.0, defended=2, missed=0, ratio=1.0
        )
        result = gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st})
        assert result == []
        assert ledger.is_deactivated("neg_rule_1") is False

    def test_zero_cumulative_keeps_rule(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        st = stats_of(settled=2, cumulative=0.0, defended=1, missed=1, ratio=0.0)
        assert gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}) == []

    def test_ratio_none_is_unknowable_keeps_rule(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        st = stats_of(
            blocked=2, pending=1, unfilled=1, settled=0,
            cumulative=0.0, defended=0, missed=0, ratio=None,
        )
        assert gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}) == []

    def test_missing_stats_keeps_rule(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        assert gate.review(REVIEW_AT, {"neg_rule_1": T0}, {}) == []
        assert ledger.is_deactivated("neg_rule_1") is False

    def test_nan_cumulative_never_deactivates(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        st = stats_of(settled=1, cumulative=float("nan"), defended=0, missed=1, ratio=0.0)
        assert gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}) == []

    def test_custom_floor_tightens_judgment(self, tmp_path):
        st = stats_of(settled=10, cumulative=80.0, defended=7, missed=3, ratio=0.7)
        loose, _ = make_gate(tmp_path, floor=0.5)
        assert loose.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st}) == []
        tight, _ = make_gate(tmp_path, floor=0.9)
        records = tight.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": st})
        assert len(records) == 1
        assert records[0].defense_ratio_floor == 0.9

    def test_already_deactivated_review_is_idempotent(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        first = gate.review(
            REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": hurting()}
        )
        assert len(first) == 1
        # 더 악화된 통계로 재심사해도 첫 증거·판정 불변.
        worse = stats_of(settled=5, cumulative=200.0, defended=0, missed=5, ratio=0.0)
        again = gate.review(REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": worse})
        assert again == []
        assert ledger.records()[0] == first[0]

    def test_multiple_rules_selective_and_deterministic_order(self, tmp_path):
        gate, ledger = make_gate(tmp_path)
        hurting_b = hurting("neg_b")
        defending_a = stats_of(
            "neg_a", settled=4, cumulative=-20.0, defended=4, missed=0, ratio=1.0
        )
        hurting_c = hurting("neg_c")
        result = gate.review(
            REVIEW_AT,
            {"neg_c": T0, "neg_a": T0, "neg_b": T0},
            {"neg_a": defending_a, "neg_b": hurting_b, "neg_c": hurting_c},
        )
        assert [r.rule_id for r in result] == ["neg_b", "neg_c"]
        assert ledger.deactivated_rules() == {"neg_b", "neg_c"}

    def test_non_utc_schedule_normalized_to_utc(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        seoul = datetime(2026, 12, 9, 9, 0, 0, tzinfo=timezone(timedelta(hours=9)))
        result = gate.review(
            REVIEW_AT, {"neg_rule_1": seoul}, {"neg_rule_1": hurting()}
        )
        assert result[0].review_after == "2026-12-09T00:00:00+00:00"

    def test_repeat_review_returns_empty(self, tmp_path):
        gate, _ = make_gate(tmp_path)
        schedule = {"neg_rule_1": T0}
        stats = {"neg_rule_1": hurting()}
        assert len(gate.review(REVIEW_AT, schedule, stats)) == 1
        assert gate.review(REVIEW_AT, schedule, stats) == []


class TestOOSGateClosedFailure:
    def test_ledger_lookup_failure_propagates(self, tmp_path):
        class FailingLookup(DeactivationLedger):
            def is_deactivated(self, rule_id):
                raise sqlite3.OperationalError("deactivation ledger down")

        gate = OOSGate(FailingLookup(tmp_path / "oos.db", "paper"))
        with pytest.raises(sqlite3.OperationalError):
            gate.review(
                REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": hurting()}
            )

    def test_ledger_write_failure_propagates(self, tmp_path):
        class FailingWrite(DeactivationLedger):
            def deactivate(self, record):
                raise sqlite3.OperationalError("deactivation ledger down")

        gate = OOSGate(FailingWrite(tmp_path / "oos.db", "paper"))
        with pytest.raises(sqlite3.OperationalError):
            gate.review(
                REVIEW_AT, {"neg_rule_1": T0}, {"neg_rule_1": hurting()}
            )
