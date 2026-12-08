"""oos.py — P1 OOS 게이트: review_after 도래 시 룰 자동 비활성화 (HARNESS-PLAN v2)

Negative Data 폐쇄 루프의 닫힘 절반. BlockedLedger·ShadowTracker 가 모은 증거로
'룰이 차단을 잘 못하고 있는가'를 사전등록 시점(review_after)에 판정한다:

1) review_after 도래(now >= review_after)한 룰만 심사한다 — 즉시 판정은 과적합
   경로다. 스케줄(rule_id → review_after)은 호출자(운영·크론, 이후
   negative-filters.json review_after 필드)가 준다.
2) 판정 입력은 shadow_stats 룰별 집계이고 두 조건을 '모두' 만족해야 한다:
   - cumulative_virtual_pnl_usd > 0 — 거절이 놓친 이익이 양수(차단이 손해)
   - defense_ratio < floor — 확정 결과 중 가상 손실(방어 성공) 비율 미달
   defense_ratio None(확정 0건)은 '판정 불가' — 미달로 오판하지 않는다
   (shadow_stats 계약). 확정 0건이면 누적도 0이므로 어차피 양수가 아니다.
3) 비활성화는 DeactivationLedger 에 정확히 1회 영속 기록 — 첫 증거(reason·
   집계 스냅샷·review_after·deactivated_at) 불변. 재활성화 API 는 없다:
   HALT.lock 해제와 같은 사람 전용 판단 영역이다. 같은 룰 재심사·동시
   심사는 no-op(첫 기록 승리 — 증거가 달라져도 덮지 않는다).
4) FilterChain(deactivations=...) (filters.py) 이 비활성 룰의 거절을 무효화
   한다(거절권 상실 — 체인은 다음 룰로 계속). 원장 장애는 전파(닫힘 실패):
   비활성 여부를 모른 채 활성으로 판정하는 것이 가장 위험한 경로다.

저장 convention 은 intents·pairs·breaker·filter_blocks·shadow_outcomes 와
동일 — 계정/환경 namespace 단일 writer, sqlite BEGIN IMMEDIATE,
synchronous=FULL. 장애는 전파한다(조용한 미기록은 과적합 추적을 왜곡).
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from harness.shadow import ShadowStats

DEFENSE_RATIO_FLOOR = 0.5
OOS_DEACTIVATION_REASON = "shadow_cumulative_positive_defense_below_floor"

_DEACTIVATION_FIELDS = (
    "rule_id",
    "reason",
    "review_after",
    "deactivated_at",
    "defense_ratio_floor",
    "blocked_count",
    "settled_count",
    "pending_count",
    "unfilled_count",
    "cumulative_virtual_pnl_usd",
    "defended_loss_count",
    "missed_gain_count",
    "defense_ratio",
)


@dataclass(frozen=True)
class DeactivationRecord:
    """룰 비활성화 1건 — OOS 게이트가 남기는 불변 증거.

    deactivated_at·review_after·집계 스냅샷은 첫 비활성화 시점에 동결된다.
    defense_ratio None 인 '판정 불가' 사례는 애초에 기록되지 않는다 —
    이 원장은 비활성화된 룰만 담는다(판정 불가로 유지된 룰의 흔적은
    shadow 원장·운영 보고의 몫이다).
    """

    rule_id: str
    reason: str
    review_after: str
    deactivated_at: str
    defense_ratio_floor: float
    blocked_count: int
    settled_count: int
    pending_count: int
    unfilled_count: int
    cumulative_virtual_pnl_usd: float
    defended_loss_count: int
    missed_gain_count: int
    defense_ratio: float | None

    def to_json(self) -> str:
        payload = {name: getattr(self, name) for name in _DEACTIVATION_FIELDS}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "DeactivationRecord":
        data = json.loads(raw)
        extra = set(data) - set(_DEACTIVATION_FIELDS)
        missing = set(_DEACTIVATION_FIELDS) - set(data)
        if extra or missing:
            raise ValueError("deactivation_fields_mismatch")
        ratio = data["defense_ratio"]
        if ratio is not None:
            ratio = float(ratio)
        return cls(
            rule_id=str(data["rule_id"]),
            reason=str(data["reason"]),
            review_after=str(data["review_after"]),
            deactivated_at=str(data["deactivated_at"]),
            defense_ratio_floor=float(data["defense_ratio_floor"]),
            blocked_count=int(data["blocked_count"]),
            settled_count=int(data["settled_count"]),
            pending_count=int(data["pending_count"]),
            unfilled_count=int(data["unfilled_count"]),
            cumulative_virtual_pnl_usd=float(data["cumulative_virtual_pnl_usd"]),
            defended_loss_count=int(data["defended_loss_count"]),
            missed_gain_count=int(data["missed_gain_count"]),
            defense_ratio=ratio,
        )


class DeactivationLedger:
    """OOS 자동 비활성화의 영속 원장 — 룰(namespace 내)별 정확히 1행.

    - deactivate(record): 신규 기록이면 True, 이미 비활성화된 룰이면 False.
      재심사·동시 심사가 다른 증거로 도달해도 덮지 않는다 — BlockedLedger 와
      달리 '같은 키 다른 payload' 를 계약 위반으로 다루지 않는다. 이 원장의
      키는 룰이고 payload 는 심사 시점 증거 스냅샷이라 재심사마다 달라지는
      것이 정상이며, 두 판정 모두 '비활성화'라는 같은 행동을 뜻하기 때문이다.
    - is_deactivated(rule_id): FilterChain deactivations 조회 경로의 진실 원본.
    - 재활성화 API 는 없다 — 사람 전용 판단(원장은 진실 원본으로 남는다).
    """

    def __init__(self, path: str | Path, namespace: str) -> None:
        if str(path) == ":memory:" or not str(path):
            raise ValueError("persistent database path required")
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("account/environment namespace required")
        self.path = str(path)
        self.namespace = namespace
        db = self._connect()
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS rule_deactivations ("
                "namespace TEXT NOT NULL, rule_id TEXT NOT NULL, "
                "deactivated_at TEXT NOT NULL, payload TEXT NOT NULL, "
                "PRIMARY KEY(namespace, rule_id))"
            )
            db.commit()
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def deactivate(self, record: DeactivationRecord) -> bool:
        """비활성화 1건 기록 — 신규면 True, 이미 꺼진 룰이면 False(불변)."""
        if not isinstance(record, DeactivationRecord):
            raise TypeError("deactivation_record_required")
        if not isinstance(record.rule_id, str) or not record.rule_id.strip():
            raise ValueError("deactivation_rule_id_required")
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "INSERT OR IGNORE INTO rule_deactivations "
                "(namespace, rule_id, deactivated_at, payload) VALUES (?,?,?,?)",
                (
                    self.namespace,
                    record.rule_id,
                    record.deactivated_at,
                    record.to_json(),
                ),
            )
            if cursor.rowcount == 1:
                db.commit()
                return True
            row = db.execute(
                "SELECT 1 FROM rule_deactivations "
                "WHERE namespace=? AND rule_id=?",
                (self.namespace, record.rule_id),
            ).fetchone()
            db.rollback()
            if row is None:
                # INSERT 가 무시됐는데 행이 없다는 것은 저장소 계약 위반.
                raise RuntimeError("deactivation_ledger_inconsistent")
            return False
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def is_deactivated(self, rule_id: str) -> bool:
        """룰 비활성 여부 — FilterChain 조회 경로의 진실 원본."""
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError("ledger_rule_id_required")
        db = self._connect()
        try:
            row = db.execute(
                "SELECT 1 FROM rule_deactivations WHERE namespace=? AND rule_id=?",
                (self.namespace, rule_id),
            ).fetchone()
            return row is not None
        finally:
            db.close()

    def deactivated_rules(self) -> set[str]:
        """비활성 룰 전체 — 체인 재구성·보고용 읽기 전용."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT rule_id FROM rule_deactivations WHERE namespace=?",
                (self.namespace,),
            ).fetchall()
            return {str(rule_id) for rule_id, in rows}
        finally:
            db.close()

    def records(self) -> list[DeactivationRecord]:
        """비활성화 기록 전체 — 증거·과적합 추적용 읽기 전용."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT payload FROM rule_deactivations WHERE namespace=? "
                "ORDER BY deactivated_at, rule_id",
                (self.namespace,),
            ).fetchall()
        finally:
            db.close()
        return [DeactivationRecord.from_json(str(payload)) for payload, in rows]


class OOSGate:
    """review_after 도래 룰 심사 — 누적 양수 + 방어 비율 미달이면 자동 비활성화.

    호출 시점은 운영(크론)의 몫이다 — Engine.run 경로가 아니라 평가 지폐선
    (ShadowTracker.settle 이후)에서 호출한다. schedule 은 심사 대상과 시점의
    사전등록이고, stats 는 ShadowTracker.stats() 결과를 그대로 받는다.

    판정은 정해진 순서로 정직하게 실패한다:
    - 증거 없음(통계 없음·확정 0건) → 유지 — 판정 불가를 미달로 오판하지 않는다
    - 누적 <= 0 → 유지 — 차단이 손해가 아니다(막은 손실이거나 본전)
    - 방어 비율 >= floor → 유지 — 아프지만 막아주고 있다(사람 심사 대상)
    - 누적 > 0 ∧ 방어 비율 < floor → DeactivationLedger 1회 기록, 재활성화 없음
    """

    def __init__(
        self,
        ledger: DeactivationLedger,
        *,
        defense_ratio_floor: float = DEFENSE_RATIO_FLOOR,
    ) -> None:
        if not isinstance(ledger, DeactivationLedger):
            raise TypeError("deactivation_ledger_required")
        floor = float(defense_ratio_floor)
        if not math.isfinite(floor) or not 0.0 < floor <= 1.0:
            raise ValueError("oos_defense_ratio_floor_out_of_range")
        self._ledger = ledger
        self._floor = floor

    @property
    def defense_ratio_floor(self) -> float:
        return self._floor

    @property
    def ledger(self) -> DeactivationLedger:
        return self._ledger

    def review(
        self,
        now: datetime,
        schedule: Mapping[str, datetime],
        stats: Mapping[str, ShadowStats],
    ) -> list[DeactivationRecord]:
        """도래한 룰 심사 — 이번 호출로 '새로' 비활성화된 기록만 반환.

        이미 비활성화된 룰은 재판정하지 않는다(첫 증거 불변) — 크론 재진입은
        멱등이다. 원장 조회·쓰기 장애는 전파한다(닫힘 실패): 조용한 유지·
        조용한 비활성화 모두 과적합 추적을 몰래 왜곡한다.
        """
        if not isinstance(now, datetime):
            raise TypeError("oos_now_not_datetime")
        if now.tzinfo is None:
            raise ValueError("oos_now_naive_datetime")
        if not isinstance(schedule, Mapping):
            raise TypeError("oos_schedule_mapping_required")
        if not isinstance(stats, Mapping):
            raise TypeError("oos_stats_mapping_required")
        # 전량 사전 검증 — 쓰기는 검증이 끝난 뒤에만 일어난다.
        for rule_id, review_after in schedule.items():
            if not isinstance(rule_id, str) or not rule_id.strip():
                raise ValueError("oos_rule_id_required")
            if not isinstance(review_after, datetime):
                raise TypeError("oos_review_after_not_datetime")
            if review_after.tzinfo is None:
                raise ValueError("oos_review_after_naive_datetime")
        for rule_id in stats:
            if not isinstance(rule_id, str) or not rule_id.strip():
                raise ValueError("oos_rule_id_required")
        deactivated: list[DeactivationRecord] = []
        for rule_id in sorted(schedule):
            if now < schedule[rule_id]:
                continue  # 사전등록 시점 미도래 — 심사하지 않는다
            if self._ledger.is_deactivated(rule_id):
                continue  # 이미 꺼짐 — 첫 증거 불변, 멱등 재진입
            st = stats.get(rule_id)
            if st is None:
                continue  # 차단 이력 없음 — 증거 없음은 판정 불가
            if not isinstance(st, ShadowStats):
                raise TypeError("shadow_stats_required")
            if st.defense_ratio is None:
                continue  # 확정 0건 — 판정 불가(미달로 오판 금지)
            if not st.cumulative_virtual_pnl_usd > 0.0:
                continue  # 누적 순수익 양수 아님(NaN 포함)
            if not st.defense_ratio < self._floor:
                continue  # 방어 비율 미달 아님(경계 포함)
            record = DeactivationRecord(
                rule_id=rule_id,
                reason=OOS_DEACTIVATION_REASON,
                review_after=schedule[rule_id]
                .astimezone(timezone.utc)
                .isoformat(),
                deactivated_at=now.astimezone(timezone.utc).isoformat(),
                defense_ratio_floor=self._floor,
                blocked_count=st.blocked_count,
                settled_count=st.settled_count,
                pending_count=st.pending_count,
                unfilled_count=st.unfilled_count,
                cumulative_virtual_pnl_usd=st.cumulative_virtual_pnl_usd,
                defended_loss_count=st.defended_loss_count,
                missed_gain_count=st.missed_gain_count,
                defense_ratio=st.defense_ratio,
            )
            if self._ledger.deactivate(record):
                deactivated.append(record)
        return deactivated
