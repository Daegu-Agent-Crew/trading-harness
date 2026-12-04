"""pair.py — 원자적 페어 상태 머신 (P0-5, HARNESS-PLAN v2)

PENDING → LEG1_FILLED → HEDGED. 2차 레그 실패 시 즉시 롤백 — 10024 사고
(1차 레그 체결 후 2차 헤지 차단 → 맨몸 노출) 방지가 이 모듈의 존재 이유다.

원자성 규칙:
- 상태 전이는 저장소 CAS(현재 상태 조건부 UPDATE)로 정확히 1회 기록 —
  법적 전이(LEGAL_TRANSITIONS)만 허용, 단말 상태 부활 금지.
- LEG1_FILLED 는 2차 레그 송신 '전에' 영속된다 — 크래시 후에도 노출 상태를
  잃지 않고, 재실행(execute_pair)이 2차 레그 또는 롤백을 이어간다.
- 모든 주문(1차·2차·롤백)은 SubmissionGate 예약 후 송신 — idempotency_key
  당 정확히 1회 송신(Double-fill 차단). 재제출은 상태 조회(reconcile)로만.
- 2차 레그 실패 → 반환·재시도 지연 없이 같은 호출 안에서 즉시 롤백 청산
  주문(1차 반대 방향·동일 물량)을 송신한다.
- 롤백마저 실패하면 조용히 넘기지 않는다: RollbackFailedError 상향 +
  rollback_pending 영속 — 재실행 시 롤백이 재개된다. P0-6 2단계 브레이커·
  HALT.lock 의 트리거 후보.

Paper 시맨틱: order_status 의 None(미체결)은 '실패' 확정으로 취급해
롤백·중단으로 연결한다. 실거래소의 라이브 오더 모호성은 P0-7 조정 경로.
페어당 단일 실행자(단일 writer) 전제 — 경합은 PairTransitionError 로 요란하게 실패한다.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from harness.engine import DuplicateIntentError, SubmissionGate
from harness.exchange import AdapterError, ExchangeAdapter, Fill
from harness.models import MAX_IDEMPOTENCY_KEY_LEN, OrderIntent, PairState, Side

ROLLBACK_EXPIRY_HOURS = 1
ROLLBACK_KEY_SUFFIX = ":rb"
FILL_LEGS = ("leg1", "leg2", "rollback")

LEGAL_TRANSITIONS = frozenset(
    {
        (PairState.PENDING, PairState.LEG1_FILLED),
        (PairState.PENDING, PairState.ABORTED),
        (PairState.LEG1_FILLED, PairState.HEDGED),
        (PairState.LEG1_FILLED, PairState.ROLLED_BACK),
    }
)
TERMINAL_STATES = frozenset(
    {PairState.HEDGED, PairState.ROLLED_BACK, PairState.ABORTED}
)


class PairSpecError(ValueError):
    """페어 스펙 위반 — 레그 계약·헤지 조건 불충족."""


class PairConflictError(ValueError):
    """같은 pair_id 에 다른 스펙 — 조용한 재시도로 해석하지 않는다."""


class PairTransitionError(RuntimeError):
    """비법적 전이 또는 CAS 경합 — 상태 기계 무결성 깨짐 신호."""


class RollbackFailedError(RuntimeError):
    """롤백 청산 주문마저 실패 — 맨몸 노출 지속 중인 치명 상태.

    상태는 rollback_pending 으로 영속되어 재실행 시 롤백이 재개된다.
    호출자(크론·운영)는 즉시 알려야 한다 — P0-6 브레이커·HALT.lock 트리거 후보.
    """

    def __init__(self, message: str, *, pair_id: str) -> None:
        super().__init__(message)
        self.pair_id = pair_id


@dataclass(frozen=True)
class PairSpec:
    """헤지 페어 스펙 — 1차·2차 레그 인텐트. 코어는 전략 무관.

    조건: 두 레그 모두 계약 검증 통과 + 서로 다른 idempotency_key +
    반대 방향(헤지) + 동일 물량(완전 중립) + 롤백 키 충돌 없음.
    """

    leg1: OrderIntent
    leg2: OrderIntent

    def validate(self) -> "PairSpec":
        self.leg1.validate()
        self.leg2.validate()
        if self.leg1.idempotency_key == self.leg2.idempotency_key:
            raise PairSpecError("pair_legs_same_idempotency_key")
        if Side(self.leg1.side) is Side(self.leg2.side):
            raise PairSpecError("pair_legs_same_side")
        if float(self.leg1.notional_usd) != float(self.leg2.notional_usd):
            raise PairSpecError("pair_legs_notional_mismatch")
        if self.leg2.idempotency_key == rollback_key_for(self.leg1.idempotency_key):
            raise PairSpecError("pair_rollback_key_collision")
        return self

    def to_json(self) -> str:
        return json.dumps(
            {"leg1": self.leg1.to_json(), "leg2": self.leg2.to_json()},
            ensure_ascii=False,
            sort_keys=True,
        )


def rollback_key_for(leg1_key: str) -> str:
    """1차 레그 청산용 결정론적 키 — 접미사가 길이 한계를 넘으면 해시 축약."""
    if len(leg1_key) + len(ROLLBACK_KEY_SUFFIX) <= MAX_IDEMPOTENCY_KEY_LEN:
        return leg1_key + ROLLBACK_KEY_SUFFIX
    return "rb-" + sha256(leg1_key.encode("utf-8")).hexdigest()[:60]


def make_rollback_intent(leg1: OrderIntent, now: datetime | None = None) -> OrderIntent:
    """1차 레그 즉시 청산 인텐트 — 반대 방향·동일 물량·동일 심볼.

    expires_at 은 최초 1회 생성되어 페어 기록에 영속되고, 재시도 시에는
    저장된 페이로드를 그대로 재사용한다(예약 충돌 방지).
    """
    moment = now or datetime.now(timezone.utc)
    opposite = Side.SELL if Side(leg1.side) is Side.BUY else Side.BUY
    return OrderIntent(
        strategy_id=leg1.strategy_id,
        symbol=leg1.symbol,
        side=opposite,
        notional_usd=leg1.notional_usd,
        max_slippage_bps=leg1.max_slippage_bps,
        expires_at=(moment + timedelta(hours=ROLLBACK_EXPIRY_HOURS)).isoformat(),
        idempotency_key=rollback_key_for(leg1.idempotency_key),
    ).validate()


def pair_id_for(namespace: str, spec: PairSpec) -> str:
    """pair_id 는 두 레그 키에서 결정론적 파생 — 같은 스펙은 같은 페어로 재개."""
    digest = sha256(
        (namespace + "\0" + spec.leg1.idempotency_key + "\0" + spec.leg2.idempotency_key).encode("utf-8")
    ).hexdigest()[:30]
    return "pair-" + digest


@dataclass(frozen=True)
class PairRecord:
    """페어 영속 기록 스냅샷 — 상태·롤백 플래그·롤백 인텐트."""

    pair_id: str
    spec_json: str
    state: PairState
    rollback_pending: bool
    rollback_intent_json: str | None
    rollback_reason: str | None


@dataclass(frozen=True)
class PairResult:
    """execute_pair 결과 — 항상 저장소의 영속 상태에서 구성된 진실."""

    pair_id: str
    state: PairState
    error: str | None
    leg1_fill: Fill | None
    leg2_fill: Fill | None
    rollback_fill: Fill | None


class DurablePairStore:
    """페어 상태 영속 저장소 — intents 와 같은 sqlite 파일, pairs/pair_fills 테이블.

    모든 쓰기는 BEGIN IMMEDIATE 트랜잭션 — 전이는 CAS(상태 조건부 UPDATE)로
    정확히 1회 적용된다. 페어당 단일 실행자 전제: 경합은 요란한 실패로 노출.
    """

    _COLUMNS = (
        "spec_json, state, rollback_pending, rollback_intent_json, rollback_reason"
    )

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
                "CREATE TABLE IF NOT EXISTS pairs ("
                "namespace TEXT NOT NULL, pair_id TEXT NOT NULL, spec_json TEXT NOT NULL, "
                "state TEXT NOT NULL, rollback_pending INTEGER NOT NULL DEFAULT 0, "
                "rollback_intent_json TEXT, rollback_reason TEXT, "
                "PRIMARY KEY(namespace, pair_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS pair_fills ("
                "namespace TEXT NOT NULL, pair_id TEXT NOT NULL, leg TEXT NOT NULL, "
                "fill_json TEXT NOT NULL, PRIMARY KEY(namespace, pair_id, leg))"
            )
            db.commit()
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _record_from_row(self, pair_id: str, row) -> PairRecord:
        return PairRecord(
            pair_id=pair_id,
            spec_json=row[0],
            state=PairState(row[1]),
            rollback_pending=bool(row[2]),
            rollback_intent_json=row[3],
            rollback_reason=row[4],
        )

    def _select(self, db: sqlite3.Connection, pair_id: str):
        return db.execute(
            "SELECT " + self._COLUMNS + " FROM pairs WHERE namespace=? AND pair_id=?",
            (self.namespace, pair_id),
        ).fetchone()

    def create(self, pair_id: str, spec_json: str) -> PairRecord:
        """페어 생성(PENDING) — 이미 있으면 스펙 일치 확인 후 기존 기록 반환."""
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = self._select(db, pair_id)
            if row is None:
                db.execute(
                    "INSERT INTO pairs (namespace, pair_id, spec_json, state, rollback_pending) "
                    "VALUES (?,?,?,?,0)",
                    (self.namespace, pair_id, spec_json, PairState.PENDING.value),
                )
                db.commit()
                return PairRecord(
                    pair_id=pair_id,
                    spec_json=spec_json,
                    state=PairState.PENDING,
                    rollback_pending=False,
                    rollback_intent_json=None,
                    rollback_reason=None,
                )
            db.commit()
            if row[0] != spec_json:
                raise PairConflictError(
                    "pair_id_reused_with_different_spec:" + pair_id
                )
            return self._record_from_row(pair_id, row)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def get(self, pair_id: str) -> PairRecord | None:
        db = self._connect()
        try:
            row = self._select(db, pair_id)
            return self._record_from_row(pair_id, row) if row else None
        finally:
            db.close()

    def transition(self, pair_id: str, from_state: PairState, to_state: PairState) -> PairRecord:
        """법적 전이만 CAS 적용 — 이미 to_state 면 멱등 성공, 그 외는 요란한 실패."""
        edge = (from_state, to_state)
        if edge not in LEGAL_TRANSITIONS:
            raise PairTransitionError(
                "illegal_transition:" + from_state.value + ">" + to_state.value
            )
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE pairs SET state=? WHERE namespace=? AND pair_id=? AND state=?",
                (to_state.value, self.namespace, pair_id, from_state.value),
            )
            advanced = cursor.rowcount == 1
            row = self._select(db, pair_id)
            db.commit()
            if advanced and row is not None:
                return self._record_from_row(pair_id, row)
            if row is not None and row[1] == to_state.value:
                return self._record_from_row(pair_id, row)  # 다른 실행자가 이미 전이
            raise PairTransitionError(
                "transition_lost:"
                + pair_id
                + ":"
                + from_state.value
                + ">"
                + to_state.value
            )
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def set_rollback(
        self, pair_id: str, reason: str, rollback_intent_json: str
    ) -> PairRecord:
        """롤백 플래그+인텐트를 LEG1_FILLED 상태에 원자 기록.

        이미 rollback_pending 이면 저장된 인텐트를 그대로 재사용한다(페이로드
        안정성 — 재시도가 예약 충돌을 일으키지 않는다).
        """
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE pairs SET rollback_pending=1, rollback_intent_json=?, "
                "rollback_reason=? WHERE namespace=? AND pair_id=? "
                "AND state=? AND rollback_pending=0",
                (
                    rollback_intent_json,
                    reason,
                    self.namespace,
                    pair_id,
                    PairState.LEG1_FILLED.value,
                ),
            )
            row = self._select(db, pair_id)
            db.commit()
            if cursor.rowcount == 1 and row is not None:
                return self._record_from_row(pair_id, row)
            if row is not None and bool(row[2]) and row[1] == PairState.LEG1_FILLED.value:
                return self._record_from_row(pair_id, row)  # 저장된 인텐트 재사용
            raise PairTransitionError("rollback_flag_lost:" + pair_id)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def record_fill(self, pair_id: str, leg: str, fill: Fill) -> None:
        """체결 기록 — 레그별 1회(멱등). 저장소가 아니면 일어나지 않은 체결이다."""
        if leg not in FILL_LEGS:
            raise ValueError("fill_leg_invalid:" + str(leg))
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR REPLACE INTO pair_fills VALUES (?,?,?,?)",
                (self.namespace, pair_id, leg, fill.to_json()),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def fills(self, pair_id: str) -> dict[str, Fill]:
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT leg, fill_json FROM pair_fills WHERE namespace=? AND pair_id=?",
                (self.namespace, pair_id),
            ).fetchall()
            return {leg: Fill.from_json(fill_json) for leg, fill_json in rows}
        finally:
            db.close()


class PairExecutor:
    """원자적 페어 실행자 — 상태 머신 구동·즉시 롤백·재개.

    execute_pair(spec) 은 멱등이다: 같은 스펙을 다시 제출하면 영속 상태에서
    이어서 진행한다(신규 송신은 오직 아직 송신 안 된 주문에만).
    구성: SubmissionGate(송신 멱등) + DurablePairStore(상태 원자성) +
    ExchangeAdapter(실행). 리스크·필터 게이트 통과는 호출자 책임(P0-2 함수).
    """

    def __init__(
        self,
        gate: SubmissionGate,
        pairs: DurablePairStore,
        adapter: ExchangeAdapter,
    ) -> None:
        if not isinstance(gate, SubmissionGate):
            raise TypeError("submission_gate_required")
        if not isinstance(pairs, DurablePairStore):
            raise TypeError("durable_pair_store_required")
        self._gate = gate
        self._pairs = pairs
        self._adapter = adapter

    def _reserve_or_existing(self, intent: OrderIntent):
        """신규 예약, 또는 기존 예약 ID로 상태 조회(reconcile) 권한 획득."""
        try:
            reservation = self._gate.reserve(intent)
            return reservation.client_order_id, True
        except DuplicateIntentError as exc:
            return exc.client_order_id, False

    def _result(self, pair_id: str, error: str | None) -> PairResult:
        record = self._pairs.get(pair_id)
        fills = self._pairs.fills(pair_id)
        return PairResult(
            pair_id=pair_id,
            state=record.state,
            error=error,
            leg1_fill=fills.get("leg1"),
            leg2_fill=fills.get("leg2"),
            rollback_fill=fills.get("rollback"),
        )

    def _leg1(self, pair_id: str, spec: PairSpec) -> Fill | None:
        """1차 레그 — 미체결 확정이면 ABORTED(노출 없음), 체결이면 Fill 반환."""
        client_order_id, is_new = self._reserve_or_existing(spec.leg1)
        if is_new:
            try:
                fill = self._adapter.submit(spec.leg1, client_order_id)
            except AdapterError:
                # 송신 예외 후에도 상태 조회로 재확인 — 체결되었으면 그것이 진실
                fill = self._adapter.order_status(client_order_id)
                if fill is None:
                    self._pairs.transition(pair_id, PairState.PENDING, PairState.ABORTED)
                    return None
        else:
            fill = self._adapter.order_status(client_order_id)
            if fill is None:
                # Paper 시맨틱: 예약 있음+미체결 = 실패 확정 — 중단 (실거래소 조정은 P0-7)
                self._pairs.transition(pair_id, PairState.PENDING, PairState.ABORTED)
                return None
        self._pairs.record_fill(pair_id, "leg1", fill)
        return fill

    def _leg2(self, pair_id: str, spec: PairSpec) -> PairResult:
        """2차 레그(헤지) — 실패·미체결이면 즉시 롤백으로 전환."""
        client_order_id, is_new = self._reserve_or_existing(spec.leg2)
        if is_new:
            try:
                fill = self._adapter.submit(spec.leg2, client_order_id)
            except AdapterError as exc:
                return self._rollback(
                    pair_id, spec, self._pairs.get(pair_id), "leg2_failed:" + str(exc)
                )
        else:
            fill = self._adapter.order_status(client_order_id)
            if fill is None:
                return self._rollback(
                    pair_id,
                    spec,
                    self._pairs.get(pair_id),
                    "leg2_unfilled_after_prior_reservation",
                )
        self._pairs.record_fill(pair_id, "leg2", fill)
        self._pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.HEDGED)
        return self._result(pair_id, None)

    def _rollback(
        self,
        pair_id: str,
        spec: PairSpec,
        record: PairRecord | None,
        reason: str | None = None,
    ) -> PairResult:
        """즉시 롤백 — 1차 반대 청산 주문 송신 후 ROLLED_BACK 전이.

        롤백 실패는 RollbackFailedError 로 상향(조용한 재시도 금지) —
        rollback_pending 은 영속되어 다음 execute_pair 에서 재개된다.
        """
        if record is None or record.state is not PairState.LEG1_FILLED:
            raise PairTransitionError("rollback_requires_leg1_filled:" + pair_id)
        if record.rollback_pending:
            reason = record.rollback_reason or reason or "leg2_failed"
            if not record.rollback_intent_json:
                raise PairTransitionError("rollback_intent_missing:" + pair_id)
        else:
            fresh_intent = make_rollback_intent(spec.leg1)
            record = self._pairs.set_rollback(
                pair_id, reason or "leg2_failed", fresh_intent.to_json()
            )
            reason = record.rollback_reason or reason
        rollback_intent = OrderIntent.from_json(record.rollback_intent_json)
        client_order_id, is_new = self._reserve_or_existing(rollback_intent)
        if is_new:
            try:
                fill = self._adapter.submit(rollback_intent, client_order_id)
            except AdapterError as exc:
                raise RollbackFailedError(
                    "rollback_submit_failed:" + str(exc), pair_id=pair_id
                ) from exc
        else:
            fill = self._adapter.order_status(client_order_id)
            if fill is None:
                raise RollbackFailedError(
                    "rollback_unfilled_after_prior_attempt", pair_id=pair_id
                )
        self._pairs.record_fill(pair_id, "rollback", fill)
        self._pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.ROLLED_BACK)
        return self._result(pair_id, reason)

    def execute_pair(self, spec: PairSpec) -> PairResult:
        """페어 실행 — 멱등·재개 가능. 종착역은 HEDGED/ROLLED_BACK/ABORTED."""
        spec.validate()
        pair_id = pair_id_for(self._pairs.namespace, spec)
        record = self._pairs.get(pair_id)
        if record is None:
            record = self._pairs.create(pair_id, spec.to_json())
        elif record.spec_json != spec.to_json():
            raise PairConflictError("pair_id_reused_with_different_spec:" + pair_id)

        if record.state in TERMINAL_STATES:
            return self._result(pair_id, None)

        if record.state is PairState.PENDING:
            if self._leg1(pair_id, spec) is None:
                return self._result(pair_id, "leg1_unfilled")
            self._pairs.transition(pair_id, PairState.PENDING, PairState.LEG1_FILLED)

        record = self._pairs.get(pair_id)
        if record is None:
            raise PairTransitionError("pair_record_lost:" + pair_id)
        if record.state in TERMINAL_STATES:
            return self._result(pair_id, None)
        if record.state is not PairState.LEG1_FILLED:
            raise PairTransitionError(
                "pair_state_corrupt:" + pair_id + ":" + record.state.value
            )
        if record.rollback_pending:
            return self._rollback(pair_id, spec, record)
        return self._leg2(pair_id, spec)
