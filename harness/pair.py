"""pair.py — 원자적 페어 상태 머신 (P0-5) + 실전 경계 보강 (P0-7)

PENDING → LEG1_FILLED → HEDGED. 2차 레그 실패 시 즉시 롤백 — 10024 사고
(1차 레그 체결 후 2차 헤지 차단 → 맨몸 노출) 방지가 이 모듈의 존재 이유다.

원자성 규칙
- 상태 전이는 저장소 CAS(현재 상태 조건부 UPDATE)로 정확히 1회 기록 —
  법적 전이(LEGAL_TRANSITIONS)만 허용, 단말 상태 부활 금지.
- LEG1_FILLED 는 2차 레그 송신 '전에' 영속된다 — 크래시 후에도 노출 상태를
  잃지 않고, 재실행(execute_pair)이 2차 레그 또는 롤백을 이어간다.
- 모든 주문(1차·2차·롤백)은 SubmissionGate 예약 후 송신 — idempotency_key
  당 정확히 1회 송신(Double-fill 차단). 재제출은 상태 조회(reconcile)로만.
- 2차 레그 실패 → 반환·재시도 지연 없이 같은 호출 안에서 즉시 롤백 청산
  주문(1차 반대 방향)을 송신한다.
- 롤백마저 실패하면 조용히 넘기지 않는다: RollbackFailedError 상향 +
  rollback_pending 영속 — 재실행 시 롤백이 재개된다. Engine 진입점은 이
  예외에서 HALT.lock 을 즉시 생성한다(P0-7).

P0-7 보강 3경계
1) 단일 진입점 가드: PairExecutor 는 기본적으로 Engine 이 발급한 AdmissionToken
   없이는 실행을 거부한다(EngineEntrypointRequiredError). 토큰은 페어 1건에
   1회용이며 스펙 해시에 묶인다 — 우회 호출·다른 페어 재사용 모두 요란하게 실패.
2) Partial Fill 동기화: 2차 레그 수량은 spec 의 요청량이 아니라 leg1 체결분
   (filled_qty→filled notional)을 상한으로 보정한다. 롤백 수량도 실제 노출
   (leg1 체결분 − leg2 체결분)만큼이다 — 요청량 기준 청산이 남기는 역방향
   노출을 만들지 않는다.
3) Cancel-Confirm: order_report 5분류(FILLED/PARTIALLY_FILLED/OPEN/CANCELED/
   REJECTED). OPEN·PARTIALLY_FILLED 는 아직 살아 있는 주문이므로 취소 요청 →
   상태 재조회로 CANCELED/FILLED 를 확인한 뒤에만 ABORTED·롤백을 확정한다.
   확인되지 않으면 CancelUnconfirmedError — 상태를 바꾸지 않고 요란하게 실패.

Paper 시맨틱: order_report 가 None(거래소가 주문을 모름)이면 '송신되지 않음'의
확정으로 취급한다. 페어당 단일 실행자(단일 writer) 전제 — 경합은
PairTransitionError 로 요란하게 실패한다.
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Callable

from harness.engine import DuplicateIntentError, SubmissionGate
from harness.errors import ErrorClass, ErrorEvent, RetryPolicy, classify_adapter_error
from harness.exchange import (
    TERMINAL_ORDER_STATES,
    AdapterError,
    ExchangeAdapter,
    Fill,
    OrderReport,
    OrderState,
    submit_order,
)
from harness.models import MAX_IDEMPOTENCY_KEY_LEN, OrderIntent, PairState, Side

ROLLBACK_EXPIRY_HOURS = 1
ROLLBACK_KEY_SUFFIX = ":rb"
PARTIAL_KEY_SUFFIX = ":pf"
FILL_LEGS = ("leg1", "leg2", "rollback")
NOTIONAL_TOLERANCE = 1e-9
# 헤지 중립 판정은 '기초자산 수량'으로 한다 (달러 금액은 레그마다 체결가가 달라
# 같은 수량이어도 어긋난다 — 그 차이를 잔량으로 오인해 롤백·HALT 하던 버그 수정).
QTY_REL_TOLERANCE = 1e-9
QTY_ABS_TOLERANCE = 1e-12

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


class EngineEntrypointRequiredError(RuntimeError):
    """Engine.run 을 거치지 않은 PairExecutor 단독 호출 — P0-7 단일 진입점 가드."""


class CancelUnconfirmedError(RuntimeError):
    """취소 요청 후에도 주문이 살아 있음이 확인됨 — 상태를 확정하지 않는다.

    ABORTED·롤백 전이를 하지 않으므로 저장소는 이전 상태 그대로다. 살아 있을 수
    있는 주문 위에 새 주문을 얹지 않는 것이 이 예외의 목적이다.
    """

    def __init__(self, message: str, *, client_order_id: str, state: str) -> None:
        super().__init__(message)
        self.client_order_id = client_order_id
        self.state = state


class RollbackFailedError(RuntimeError):
    """롤백 청산 주문마저 실패 — 맨몸 노출 지속 중인 치명 상태.

    상태는 rollback_pending 으로 영속되어 재실행 시 롤백이 재개된다.
    호출자(Engine)는 HALT.lock 을 즉시 생성해야 한다 — P0-7.
    """

    def __init__(
        self,
        message: str,
        *,
        pair_id: str,
        error_class: ErrorClass = ErrorClass.NON_RETRYABLE,
    ) -> None:
        super().__init__(message)
        self.pair_id = pair_id
        self.error_class = error_class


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
        if self.leg2.idempotency_key in (
            partial_key_for(self.leg1.idempotency_key),
            partial_key_for(self.leg2.idempotency_key),
        ):
            raise PairSpecError("pair_partial_key_collision")
        return self

    def to_json(self) -> str:
        return json.dumps(
            {"leg1": self.leg1.to_json(), "leg2": self.leg2.to_json()},
            ensure_ascii=False,
            sort_keys=True,
        )


def _derived_key(key: str, suffix: str, prefix: str) -> str:
    """접미사 파생 키 — 길이 한계를 넘으면 해시로 축약한다(결정론 유지)."""
    if len(key) + len(suffix) <= MAX_IDEMPOTENCY_KEY_LEN:
        return key + suffix
    return prefix + sha256(key.encode("utf-8")).hexdigest()[:60]


def rollback_key_for(leg1_key: str) -> str:
    """1차 레그 청산용 결정론적 키 — 접미사가 길이 한계를 넘으면 해시 축약."""
    return _derived_key(leg1_key, ROLLBACK_KEY_SUFFIX, "rb-")


def partial_key_for(intent_key: str) -> str:
    """부분 체결 보정 주문용 결정론적 키 — 요청량과 다른 수량의 주문은 별도 키."""
    return _derived_key(intent_key, PARTIAL_KEY_SUFFIX, "pf-")


def make_rollback_intent(
    leg1: OrderIntent,
    now: datetime | None = None,
    *,
    filled_notional_usd: float | None = None,
) -> OrderIntent:
    """1차 레그 즉시 청산 인텐트 — 반대 방향·실제 노출 물량·동일 심볼.

    filled_notional_usd 는 leg1 이 실제로 체결된 금액이다. 생략하면 요청량을
    쓰지만(하위 호환), P0-7 경로는 항상 체결분을 넘긴다 — 부분 체결에서 요청량
    기준 청산은 반대 방향 노출을 만든다.
    """
    moment = now or datetime.now(timezone.utc)
    opposite = Side.SELL if Side(leg1.side) is Side.BUY else Side.BUY
    amount = (
        float(leg1.notional_usd)
        if filled_notional_usd is None
        else float(filled_notional_usd)
    )
    return OrderIntent(
        strategy_id=leg1.strategy_id,
        symbol=leg1.symbol,
        side=opposite,
        notional_usd=amount,
        max_slippage_bps=leg1.max_slippage_bps,
        expires_at=(moment + timedelta(hours=ROLLBACK_EXPIRY_HOURS)).isoformat(),
        idempotency_key=rollback_key_for(leg1.idempotency_key),
    ).validate()


def _same_notional(left: float, right: float) -> bool:
    return math.isclose(
        float(left), float(right), rel_tol=1e-9, abs_tol=NOTIONAL_TOLERANCE
    )


def qty_tolerance(reference_qty: float) -> float:
    """수량 비교 허용 오차 — 기준 수량 대비 상대 오차 + 부동소수 하한."""
    return max(QTY_ABS_TOLERANCE, abs(float(reference_qty)) * QTY_REL_TOLERANCE)


def residual_qty(leg1_fill: Fill, leg2_fill: Fill | None) -> float:
    """남은 노출(기초자산 수량) = leg1 체결 수량 − leg2 체결 수량."""
    hedged = float(leg2_fill.filled_qty) if leg2_fill is not None else 0.0
    return float(leg1_fill.filled_qty) - hedged


def synced_notional(requested_notional_usd: float, filled_notional_usd: float) -> float:
    """2차 레그 목표 수량 = min(요청량, 1차 체결분) — 체결분을 넘겨 헤지하지 않는다."""
    requested = float(requested_notional_usd)
    filled = float(filled_notional_usd)
    if not math.isfinite(requested) or requested <= 0.0:
        raise ValueError("synced_requested_notional_not_positive")
    if not math.isfinite(filled) or filled <= 0.0:
        raise ValueError("synced_filled_notional_not_positive")
    return min(requested, filled)


def make_hedge_intent(leg2: OrderIntent, target_notional_usd: float) -> OrderIntent:
    """2차 레그 인텐트 — 요청량과 목표가 같으면 원본, 다르면 파생 키로 보정본."""
    target = float(target_notional_usd)
    if _same_notional(target, float(leg2.notional_usd)):
        return leg2
    return OrderIntent(
        strategy_id=leg2.strategy_id,
        symbol=leg2.symbol,
        side=Side(leg2.side),
        notional_usd=target,
        max_slippage_bps=leg2.max_slippage_bps,
        expires_at=leg2.expires_at,
        idempotency_key=partial_key_for(leg2.idempotency_key),
    ).validate()


@dataclass
class AdmissionToken:
    """Engine 단일 진입점 통행증 — 페어 1건·스펙 1개·1회용.

    발급은 pair 모듈의 _issue_admission_token 뿐이다(Engine 만 호출).
    이 가드는 '실수로 PairExecutor 를 직접 부르는 크론 경로'를 막는 장치이며,
    프로세스 안의 악의적 우회를 막는 보안 경계는 아니다.
    """

    pair_id: str
    spec_digest: str
    _state: dict = field(default_factory=lambda: {"consumed": False})

    def consume(self, pair_id: str, spec_json: str) -> None:
        if pair_id != self.pair_id or spec_json != self.spec_digest:
            raise EngineEntrypointRequiredError("admission_token_spec_mismatch")
        if self._state["consumed"]:
            raise EngineEntrypointRequiredError("admission_token_reused")
        self._state["consumed"] = True


def _issue_admission_token(pair_id: str, spec_json: str) -> AdmissionToken:
    """Engine 전용 발급 — PairExecutor 는 이 타입의 미소비 토큰만 받는다."""
    return AdmissionToken(pair_id=pair_id, spec_digest=spec_json)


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
    error_class: ErrorClass | None = None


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

    execute_pair(spec, admission=...) 은 멱등이다: 같은 스펙을 다시 제출하면
    영속 상태에서 이어서 진행한다(신규 송신은 오직 아직 송신 안 된 주문에만).
    구성: SubmissionGate(송신 멱등) + DurablePairStore(상태 원자성) +
    ExchangeAdapter(실행). 리스크·필터·HALT 게이트는 Engine 이 먼저 통과시킨다.

    require_admission(기본 True)은 Engine.run 밖의 직접 호출을 거부한다.
    상태 머신 자체를 검증하는 하위 테스트만 False 로 연다.
    """

    def __init__(
        self,
        gate: SubmissionGate,
        pairs: DurablePairStore,
        adapter: ExchangeAdapter,
        *,
        require_admission: bool = True,
        retry_policy: RetryPolicy | None = None,
        cancel_confirm_attempts: int = 3,
        cancel_poll_interval_seconds: float = 0.0,
        sleep: Callable[[float], None] | None = None,
        alert: Callable[[ErrorEvent], None] | None = None,
    ) -> None:
        if not isinstance(gate, SubmissionGate):
            raise TypeError("submission_gate_required")
        if not isinstance(pairs, DurablePairStore):
            raise TypeError("durable_pair_store_required")
        if not isinstance(cancel_confirm_attempts, int) or isinstance(
            cancel_confirm_attempts, bool
        ):
            raise ValueError("cancel_confirm_attempts_not_integer")
        if not 1 <= cancel_confirm_attempts <= 20:
            raise ValueError("cancel_confirm_attempts_out_of_bounds")
        interval = float(cancel_poll_interval_seconds)
        if not math.isfinite(interval) or interval < 0.0:
            raise ValueError("cancel_poll_interval_invalid")
        self._gate = gate
        self._pairs = pairs
        self._adapter = adapter
        self._require_admission = bool(require_admission)
        self._retry = retry_policy
        self._cancel_attempts = cancel_confirm_attempts
        self._cancel_interval = interval
        self._sleep = sleep
        self._alert = alert

    # -- 공개 API ---------------------------------------------------------

    @property
    def namespace(self) -> str:
        return self._pairs.namespace

    def has_record(self, spec: PairSpec) -> bool:
        """이 스펙의 페어가 이미 시작(영속 기록 존재)됐는지.

        Engine 의 만료 검사는 '아직 시작 안 한 페어'에만 적용한다 — 이미 시작된
        페어(1차 체결 후 크래시 등)는 만료와 무관하게 헤지·롤백을 이어가야 한다.
        """
        return self._pairs.get(pair_id_for(self._pairs.namespace, spec)) is not None

    def execute_pair(
        self, spec: PairSpec, *, admission: AdmissionToken | None = None
    ) -> PairResult:
        """페어 실행 — 멱등·재개 가능. 종착역은 HEDGED/ROLLED_BACK/ABORTED."""
        spec.validate()
        pair_id = pair_id_for(self._pairs.namespace, spec)
        self._consume_admission(admission, pair_id, spec)

        record = self._pairs.get(pair_id)
        if record is None:
            record = self._pairs.create(pair_id, spec.to_json())
        elif record.spec_json != spec.to_json():
            raise PairConflictError("pair_id_reused_with_different_spec:" + pair_id)

        if record.state in TERMINAL_STATES:
            return self._result(pair_id, None)

        if record.state is PairState.PENDING:
            fill, error, error_class = self._leg1(pair_id, spec)
            if fill is None:
                return self._result(pair_id, error or "leg1_unfilled", error_class)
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
        leg1_fill = self._pairs.fills(pair_id).get("leg1")
        if leg1_fill is None:
            raise PairTransitionError("leg1_fill_missing:" + pair_id)
        if record.rollback_pending:
            return self._rollback(pair_id, spec, record, leg1_fill=leg1_fill)
        return self._leg2(pair_id, spec, leg1_fill)

    # -- 내부: 공통 -------------------------------------------------------

    def _consume_admission(
        self,
        admission: AdmissionToken | None,
        pair_id: str,
        spec: PairSpec,
    ) -> None:
        if not self._require_admission:
            return
        if not isinstance(admission, AdmissionToken):
            raise EngineEntrypointRequiredError(
                "pair_executor_standalone_call_blocked:" + pair_id
            )
        admission.consume(pair_id, spec.to_json())

    def _reserve_or_existing(self, intent: OrderIntent):
        """신규 예약, 또는 기존 예약 ID 로 상태 조회(reconcile) 권한 획득."""
        try:
            reservation = self._gate.reserve(intent)
            return reservation.client_order_id, True
        except DuplicateIntentError as exc:
            return exc.client_order_id, False

    def _result(
        self,
        pair_id: str,
        error: str | None,
        error_class: ErrorClass | None = None,
    ) -> PairResult:
        record = self._pairs.get(pair_id)
        fills = self._pairs.fills(pair_id)
        return PairResult(
            pair_id=pair_id,
            state=record.state,
            error=error,
            leg1_fill=fills.get("leg1"),
            leg2_fill=fills.get("leg2"),
            rollback_fill=fills.get("rollback"),
            error_class=error_class,
        )

    def _emit_alert(self, exc: BaseException, intent: OrderIntent, pair_id: str | None) -> None:
        if self._alert is None:
            return
        error_class = classify_adapter_error(exc)
        if error_class is not ErrorClass.NON_RETRYABLE:
            return
        self._alert(
            ErrorEvent(
                error_class=error_class,
                message=str(exc),
                code=getattr(exc, "code", None),
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                idempotency_key=intent.idempotency_key,
                pair_id=pair_id,
            )
        )

    def _submit(
        self,
        intent: OrderIntent,
        client_order_id: str,
        pair_id: str,
        *,
        base_qty: float | None = None,
        reduce_only: bool = False,
    ) -> OrderReport:
        """송신 — RETRYABLE 만 정책대로 재시도. NON_RETRYABLE 은 즉시 알림 후 상향.

        매 실패 뒤 order_report 로 체결 여부를 먼저 확인한다(송신 예외 뒤에도
        체결이 진실일 수 있다). 체결분이 있으면 그것이 결과다.
        """
        failed_attempt = 0
        while True:
            try:
                fill = submit_order(
                    self._adapter,
                    intent,
                    client_order_id,
                    base_qty=base_qty,
                    reduce_only=reduce_only,
                )
            except AdapterError as exc:
                self._emit_alert(exc, intent, pair_id)
                report = self._adapter.order_report(client_order_id)
                if report is not None:
                    # 거래소가 주문을 알고 있다 — 그 상태가 송신 예외보다 강한 진실
                    return report
                error_class = classify_adapter_error(exc)
                if self._retry is None or not self._retry.should_retry(
                    failed_attempt, error_class
                ):
                    raise
                delay = self._retry.delay_for(failed_attempt)
                if self._sleep is not None:
                    self._sleep(delay)
                failed_attempt += 1
                continue
            report = self._confirm_after_submit(client_order_id)
            if report is not None:
                return report
            if fill is not None and float(fill.filled_qty) > 0.0:
                # 어댑터가 체결 영수증을 직접 돌려줬다(조회 API 가 없는 어댑터).
                return OrderReport(
                    client_order_id=client_order_id,
                    state=OrderState.FILLED,
                    symbol=intent.symbol,
                    side=Side(intent.side),
                    filled_qty=float(fill.filled_qty),
                    avg_price=float(fill.fill_price),
                    requested_notional_usd=float(intent.notional_usd),
                )
            # 송신은 성공했는데 거래소가 주문을 아직 모른다 — '체결 0'으로 단정하면
            # 실제로 체결된 포지션을 놓친다. 상태 미확정으로 요란하게 실패(→ HALT).
            raise CancelUnconfirmedError(
                "order_state_unknown_after_submit",
                client_order_id=client_order_id,
                state="UNKNOWN",
            )

    def _confirm_after_submit(self, client_order_id: str) -> OrderReport | None:
        """송신 직후 조회 — 거래소 반영 지연을 감안해 몇 번 더 조회한다."""
        for attempt in range(self._cancel_attempts):
            report = self._adapter.order_report(client_order_id)
            if report is not None:
                return report
            if attempt + 1 < self._cancel_attempts and self._sleep is not None:
                self._sleep(max(self._cancel_interval, 0.2))
        return None

    # -- 내부: Cancel-Confirm (P0-7) --------------------------------------

    def _cancel_confirm(self, client_order_id: str, *, reason: str) -> OrderReport:
        """취소 요청 → 상태 재조회로 종결(CANCELED/FILLED) 확인.

        확인 전에는 어떤 상태 전이도 하지 않는다. 접수 거부(accepted=False)는
        '이미 종결'일 수 있으므로 재조회를 먼저 신뢰한다.
        """
        report = self._adapter.order_report(client_order_id)
        if report is None:
            raise CancelUnconfirmedError(
                "order_report_missing_before_cancel:" + reason,
                client_order_id=client_order_id,
                state="MISSING",
            )
        if report.state in TERMINAL_ORDER_STATES:
            return report
        ack = self._adapter.cancel_order(client_order_id)
        for attempt in range(self._cancel_attempts):
            report = self._adapter.order_report(client_order_id)
            if report is None:
                raise CancelUnconfirmedError(
                    "order_report_missing_after_cancel:" + reason,
                    client_order_id=client_order_id,
                    state="MISSING",
                )
            if report.state in TERMINAL_ORDER_STATES:
                return report
            if not ack.accepted and attempt == 0:
                # 같은 거래소 주문에 대한 취소는 멱등 — 한 번 더 요청해 본다.
                ack = self._adapter.cancel_order(client_order_id)
                continue
            if self._cancel_interval > 0.0 and self._sleep is not None:
                self._sleep(self._cancel_interval)
        raise CancelUnconfirmedError(
            "cancel_not_confirmed:" + reason + ":" + report.state.value,
            client_order_id=client_order_id,
            state=report.state.value,
        )

    # -- 내부: 1차 레그 ---------------------------------------------------

    def _leg1(
        self, pair_id: str, spec: PairSpec
    ) -> tuple[Fill | None, str | None, ErrorClass | None]:
        """1차 레그 — 미체결 확정이면 ABORTED(노출 없음), 체결이면 Fill 반환.

        살아 있는 주문(OPEN/PARTIALLY_FILLED)은 cancel-confirm 을 통과해야만
        ABORTED 또는 헤지 진행을 확정한다. 부분 체결분은 노출이므로 헤지를 계속한다.
        """
        client_order_id, is_new = self._reserve_or_existing(spec.leg1)
        if is_new:
            try:
                report = self._submit(spec.leg1, client_order_id, pair_id)
            except AdapterError as exc:
                report = self._adapter.order_report(client_order_id)
                if report is None or report.filled_qty <= 0.0:
                    self._pairs.transition(pair_id, PairState.PENDING, PairState.ABORTED)
                    return None, "leg1_failed:" + str(exc), classify_adapter_error(exc)
        else:
            report = self._adapter.order_report(client_order_id)
            if report is None:
                # Paper 시맨틱: 예약만 있고 거래소가 모름 = 미송신 확정 — 재송신 금지
                self._pairs.transition(pair_id, PairState.PENDING, PairState.ABORTED)
                return None, "leg1_unfilled_after_prior_reservation", ErrorClass.NON_RETRYABLE

        if report.is_live:
            report = self._cancel_confirm(client_order_id, reason="leg1_live")
        if report.state is OrderState.REJECTED or report.filled_qty <= 0.0:
            self._pairs.transition(pair_id, PairState.PENDING, PairState.ABORTED)
            reason = "leg1_rejected" if report.state is OrderState.REJECTED else "leg1_canceled_unfilled"
            return None, reason, ErrorClass.NON_RETRYABLE
        fill = report.to_fill()
        self._pairs.record_fill(pair_id, "leg1", fill)
        return fill, None, None

    # -- 내부: 2차 레그 ---------------------------------------------------

    def _leg2(self, pair_id: str, spec: PairSpec, leg1_fill: Fill) -> PairResult:
        """2차 레그(헤지) — 수량은 1차 체결분으로 보정, 실패·잔량이면 즉시 롤백."""
        target = synced_notional(spec.leg2.notional_usd, leg1_fill.notional_usd)
        hedge = make_hedge_intent(spec.leg2, target)
        hedge_qty = float(leg1_fill.filled_qty)
        client_order_id, is_new = self._reserve_or_existing(hedge)
        if not is_new:
            report = self._adapter.order_report(client_order_id)
            if report is None:
                return self._rollback(
                    pair_id,
                    spec,
                    self._pairs.get(pair_id),
                    "leg2_unfilled_after_prior_reservation",
                    leg1_fill=leg1_fill,
                )
        else:
            try:
                report = self._submit(
                    hedge, client_order_id, pair_id, base_qty=hedge_qty
                )
            except AdapterError as exc:
                return self._rollback(
                    pair_id,
                    spec,
                    self._pairs.get(pair_id),
                    "leg2_failed:" + str(exc),
                    leg1_fill=leg1_fill,
                    error_class=classify_adapter_error(exc),
                )

        if report.is_live:
            report = self._cancel_confirm(client_order_id, reason="leg2_live")
        leg2_fill = report.to_fill()
        if leg2_fill is None:
            return self._rollback(
                pair_id,
                spec,
                self._pairs.get(pair_id),
                "leg2_rejected_or_canceled_unfilled",
                leg1_fill=leg1_fill,
            )
        self._pairs.record_fill(pair_id, "leg2", leg2_fill)
        residual = residual_qty(leg1_fill, leg2_fill)
        if residual > qty_tolerance(leg1_fill.filled_qty):
            # 부분 헤지 — 남은 노출만 청산한다 (요청량 기준 청산 금지)
            return self._rollback(
                pair_id,
                spec,
                self._pairs.get(pair_id),
                "leg2_partial_fill_residual",
                leg1_fill=leg1_fill,
            )
        self._pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.HEDGED)
        return self._result(pair_id, None)

    # -- 내부: 롤백 -------------------------------------------------------

    def _rollback(
        self,
        pair_id: str,
        spec: PairSpec,
        record: PairRecord | None,
        reason: str | None = None,
        *,
        leg1_fill: Fill | None = None,
        error_class: ErrorClass | None = None,
    ) -> PairResult:
        """즉시 롤백 — 실제 노출(leg1 체결분 − leg2 체결분)만 반대 청산.

        롤백 실패·부분 청산은 RollbackFailedError 로 상향(조용한 재시도 금지) —
        rollback_pending 은 영속되어 다음 execute_pair 에서 재개된다.
        """
        if record is None or record.state is not PairState.LEG1_FILLED:
            raise PairTransitionError("rollback_requires_leg1_filled:" + pair_id)
        fills = self._pairs.fills(pair_id)
        leg1_fill = leg1_fill or fills.get("leg1")
        if leg1_fill is None:
            raise PairTransitionError("rollback_leg1_fill_missing:" + pair_id)
        leg2_fill = fills.get("leg2")
        residual = residual_qty(leg1_fill, leg2_fill)
        if residual <= qty_tolerance(leg1_fill.filled_qty):
            raise PairTransitionError("rollback_without_exposure:" + pair_id)
        residual_notional = residual * float(leg1_fill.fill_price)

        if record.rollback_pending:
            reason = record.rollback_reason or reason or "leg2_failed"
            if not record.rollback_intent_json:
                raise PairTransitionError("rollback_intent_missing:" + pair_id)
        else:
            fresh_intent = make_rollback_intent(
                spec.leg1, filled_notional_usd=residual_notional
            )
            record = self._pairs.set_rollback(
                pair_id, reason or "leg2_failed", fresh_intent.to_json()
            )
            reason = record.rollback_reason or reason
        rollback_intent = OrderIntent.from_json(record.rollback_intent_json)
        client_order_id, is_new = self._reserve_or_existing(rollback_intent)
        if is_new:
            try:
                report = self._submit(
                    rollback_intent,
                    client_order_id,
                    pair_id,
                    base_qty=residual,
                    reduce_only=True,
                )
            except AdapterError as exc:
                raise RollbackFailedError(
                    "rollback_submit_failed:" + str(exc),
                    pair_id=pair_id,
                    error_class=classify_adapter_error(exc),
                ) from exc
        else:
            report = self._adapter.order_report(client_order_id)
            if report is None:
                raise RollbackFailedError(
                    "rollback_unfilled_after_prior_attempt", pair_id=pair_id
                )
        if report.is_live:
            report = self._cancel_confirm(client_order_id, reason="rollback_live")
        fill = report.to_fill()
        if fill is not None:
            self._pairs.record_fill(pair_id, "rollback", fill)
        target = float(rollback_intent.notional_usd)
        if fill is None:
            raise RollbackFailedError(
                "rollback_canceled_unfilled:" + str(target),
                pair_id=pair_id,
                error_class=ErrorClass.NON_RETRYABLE,
            )
        if float(fill.filled_qty) < residual - qty_tolerance(residual):
            # 부분 청산 = 맨몸 노출 잔존 — 상태를 ROLLED_BACK 으로 닫지 않는다.
            raise RollbackFailedError(
                "rollback_partially_filled:"
                + str(fill.filled_qty)
                + "/"
                + str(residual),
                pair_id=pair_id,
                error_class=ErrorClass.NON_RETRYABLE,
            )
        self._pairs.transition(pair_id, PairState.LEG1_FILLED, PairState.ROLLED_BACK)
        return self._result(pair_id, reason, error_class or ErrorClass.NON_RETRYABLE)
