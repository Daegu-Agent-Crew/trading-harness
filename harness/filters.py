"""filters.py — 진입 필터 (P0-7 배선 · P1 확장)

P0-7 Engine.run 단계의 필터 게이트 계약만 먼저 고정한다:
    decide(intent) -> FilterDecision(allowed, rule_id, reason)
bool 반환이 아니라 사유 코드를 남기는 계약이다 — 거절은 자동 태깅되고,
P1 blocked_count 집계(BlockedLedger · Engine 배선)가 그 위에 얹혔다.
shadow_outcome(ShadowTracker · harness/shadow.py)와 OOS 자동 비활성화
(harness/oos.py)까지 폐쇄 루프가 완성됐다 — FilterChain 은 비활성 룰의
거절을 무효화한다(deactivations 조회).

- RISK-RULES v1 구조 필터 + negative-filters.json 경험 필터는 P1 범위.
- 전략 고유 필터는 strategies/ 플러그인 소속 (코어 무관 유지).
- 기본값 AllowAllFilter 는 '필터 없음'을 명시하는 구현이며, Engine 은 이 게이트를
  건너뛰지 않는다(순서 강제 대상).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

from harness.models import OrderIntent

ALLOW_RULE_ID = "allow_all"


@dataclass(frozen=True)
class FilterDecision:
    """필터 판정 — 거절이면 rule_id 가 반드시 있어야 한다(자동 태깅 계약)."""

    allowed: bool
    rule_id: str
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise ValueError("filter_allowed_not_bool")
        if not isinstance(self.rule_id, str) or not self.rule_id.strip():
            raise ValueError("filter_rule_id_required")
        if not isinstance(self.reason, str):
            raise ValueError("filter_reason_not_string")


class EntryFilter(Protocol):
    """진입 필터 계약 — 동기·순수(같은 인텐트면 같은 판정)."""

    def decide(self, intent: OrderIntent) -> FilterDecision: ...


class AllowAllFilter:
    """필터 없음 — P0 단계 기본값. Engine 은 이 게이트를 생략할 수 없다."""

    def decide(self, intent: OrderIntent) -> FilterDecision:
        return FilterDecision(True, ALLOW_RULE_ID, "")


class FilterChain:
    """필터 순차 적용 — 첫 거절에서 멈춘다(뒤 필터는 호출되지 않는다).

    deactivations(rule_id) -> bool 를 달면 OOS 게이트(harness/oos.py)가 끈 룰의
    거절은 무효화된다 — 거절권 상실, 체인은 다음 룰로 계속 간다. 판정은
    정직하게 실패한다: 비활성 조회 자체가 실패하면 그대로 전파(닫힘 실패 —
    비활성 여부를 모른 채 판정하는 것이 가장 위험하다), 조회 결과는 bool 이어야
    한다. 허용 판정은 조회하지 않는다 — 무효화 대상은 거절뿐이다.
    """

    def __init__(
        self,
        rules: tuple[EntryFilter, ...] | list[EntryFilter] = (),
        *,
        deactivations: Callable[[str], bool] | None = None,
    ) -> None:
        for rule in rules:
            if not hasattr(rule, "decide"):
                raise TypeError("entry_filter_required")
        if deactivations is not None and not callable(deactivations):
            raise TypeError("deactivations_not_callable")
        self._rules: list[EntryFilter] = list(rules)
        self._deactivations = deactivations

    def __len__(self) -> int:
        return len(self._rules)

    def decide(self, intent: OrderIntent) -> FilterDecision:
        for rule in self._rules:
            decision = rule.decide(intent)
            if not isinstance(decision, FilterDecision):
                raise TypeError("filter_decision_required")
            if not decision.allowed:
                if self._deactivations is not None:
                    off = self._deactivations(decision.rule_id)
                    if not isinstance(off, bool):
                        raise TypeError("deactivation_check_not_bool")
                    if off:
                        # OOS 게이트가 끈 룰 — 이 거절은 무효(다음 룰로 계속).
                        continue
                return decision
        return FilterDecision(True, ALLOW_RULE_ID, "")


# --- P1: blocked_count 자동 집계 --------------------------------------------


@dataclass(frozen=True)
class BlockedRecord:
    """차단 기록 1건 — 룰이 거절한 인텐트의 시점 스냅샷.

    shadow_outcome(P1 다음 항목)이 '거절 안 했을 때 가상 손익'을 Paper 로그와
    매칭할 때 이 원본이 필요하다. payload 는 기록 시점 스냅샷 — 이후 호출자가
    인텐트 객체를 바꿔도 불변이다.
    """

    rule_id: str
    idempotency_key: str
    intent: OrderIntent
    reason: str
    first_blocked_at: str


class BlockedLedger:
    """필터 거절의 rule_id 별 영속 집계 — blocked_count 자동 카운트.

    Engine 필터 게이트가 거절을 내리면 record_rejection 이 (rule_id,
    idempotency_key) 단위로 정확히 1회 카운트한다:
    - 같은 인텐트(같은 키)의 재거절은 카운트하지 않는다 — 재제출·재시작이
      blocked_count 를 부풀리는 것을 차단. 첫 차단 시각(reason 포함) 불변.
    - 같은 키가 다른 payload 로 재거절되면 계약 위반 신호로 요란하게 실패
      (DurableIntentStore 의 IntentConflict 와 같은 닫힘 실패 규칙).
    - 같은 키가 '다른 룰'에 거절되면 별도 행 — 룰별 카운트는 독립이다.

    blocked_count/counts() 는 negative-filters.json 의 blocked_count 필드와
    review_after 게이트가 읽는 진실 원본이다. rejections() 는 shadow_outcome
    매칭용 원본 반환(읽기 전용).

    저장 convention 은 intents·pairs·breaker 와 동일 — 계정/환경 namespace
    단일 writer, sqlite BEGIN IMMEDIATE, synchronous=FULL. 저장소 장애는
    그대로 전파한다: 조용한 미집계는 과적합 추적(review_after·OOS)을 몰래
    왜곡하므로 닫힘 실패로 처리한다.
    """

    def __init__(
        self,
        path: str | Path,
        namespace: str,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if str(path) == ":memory:" or not str(path):
            raise ValueError("persistent database path required")
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("account/environment namespace required")
        if clock is not None and not callable(clock):
            raise TypeError("ledger_clock_not_callable")
        self.path = str(path)
        self.namespace = namespace
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        db = self._connect()
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS filter_blocks ("
                "namespace TEXT NOT NULL, rule_id TEXT NOT NULL, "
                "idempotency_key TEXT NOT NULL, payload TEXT NOT NULL, "
                "reason TEXT NOT NULL, first_blocked_at TEXT NOT NULL, "
                "PRIMARY KEY(namespace, rule_id, idempotency_key))"
            )
            db.commit()
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def record_rejection(
        self, decision: FilterDecision, intent: OrderIntent
    ) -> bool:
        """거절 1건 기록 — 신규 카운트면 True, 중복(같은 룰·같은 키)이면 False.

        allowed=True 판정은 기록 대상이 아니다 — 집계 계약은 '거절'만 다룬다.
        """
        if not isinstance(decision, FilterDecision):
            raise TypeError("filter_decision_required")
        if decision.allowed:
            raise ValueError("ledger_rejections_only")
        if not isinstance(intent, OrderIntent):
            raise TypeError("order_intent_required")
        # 호출자 소유 객체를 변형하지 않는다 — 스냅샷 직렬화 후 저장.
        normalized = OrderIntent.from_json(intent.to_json())
        stamp = self._clock()
        if not isinstance(stamp, datetime):
            raise TypeError("ledger_clock_not_datetime")
        if stamp.tzinfo is None:
            raise ValueError("ledger_clock_naive_datetime")
        row = (
            self.namespace,
            decision.rule_id,
            normalized.idempotency_key,
            normalized.to_json(),
            decision.reason,
            stamp.astimezone(timezone.utc).isoformat(),
        )
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "INSERT OR IGNORE INTO filter_blocks "
                "(namespace, rule_id, idempotency_key, payload, reason, first_blocked_at) "
                "VALUES (?,?,?,?,?,?)",
                row,
            )
            if cursor.rowcount == 1:
                db.commit()
                return True
            stored = db.execute(
                "SELECT payload FROM filter_blocks "
                "WHERE namespace=? AND rule_id=? AND idempotency_key=?",
                (self.namespace, decision.rule_id, normalized.idempotency_key),
            ).fetchone()
            db.rollback()
            if stored is None or stored[0] != row[3]:
                raise ValueError("ledger_blocked_key_payload_conflict")
            return False
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def blocked_count(self, rule_id: str) -> int:
        """룰 1개의 차단 건수 — negative-filters.json blocked_count 원본 값."""
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError("ledger_rule_id_required")
        db = self._connect()
        try:
            row = db.execute(
                "SELECT COUNT(*) FROM filter_blocks WHERE namespace=? AND rule_id=?",
                (self.namespace, rule_id),
            ).fetchone()
            return int(row[0])
        finally:
            db.close()

    def counts(self) -> dict[str, int]:
        """룰별 차단 건수 전체 — review_after·OOS 게이트가 읽는 매핑."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT rule_id, COUNT(*) FROM filter_blocks WHERE namespace=? "
                "GROUP BY rule_id ORDER BY rule_id",
                (self.namespace,),
            ).fetchall()
            return {str(rule_id): int(count) for rule_id, count in rows}
        finally:
            db.close()

    def rejections(self, rule_id: str | None = None) -> list[BlockedRecord]:
        """차단된 인텐트 원본 목록 — shadow_outcome 매칭(P1 다음)용 읽기 전용."""
        db = self._connect()
        try:
            if rule_id is None:
                rows = db.execute(
                    "SELECT rule_id, idempotency_key, payload, reason, first_blocked_at "
                    "FROM filter_blocks WHERE namespace=? "
                    "ORDER BY rule_id, first_blocked_at, idempotency_key",
                    (self.namespace,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT rule_id, idempotency_key, payload, reason, first_blocked_at "
                    "FROM filter_blocks WHERE namespace=? AND rule_id=? "
                    "ORDER BY first_blocked_at, idempotency_key",
                    (self.namespace, rule_id),
                ).fetchall()
        finally:
            db.close()
        return [
            BlockedRecord(
                rule_id=str(rule),
                idempotency_key=str(key),
                intent=OrderIntent.from_json(str(payload)),
                reason=str(reason),
                first_blocked_at=str(blocked_at),
            )
            for rule, key, payload, reason, blocked_at in rows
        ]
