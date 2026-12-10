"""breaker.py — 2단계 서킷브레이커 + HALT.lock (P0-6, HARNESS-PLAN v2)

트리거(원금 -5% — RISK-RULES 사전등록 중지)에서 사람 개입까지의 전 과정을
코드가 담당한다. 단, '해제'만은 사람의 몫이다 — release/rearm 을 부르는
자동화 경로는 이 리포에 존재하지 않는다(존재하면 안 된다).

1단계(STAGE1) — 진입 동결 + Reduce-Only 분할 지정가 청산
- drawdown_triggered(equity, initial) 참 → ARMED→STAGE1. 이 순간부터
  check_entry() 는 EntryFrozenError — 신규 진입은 전부 거부된다.
- 각 포지션은 stage1_chunks 개로 분할되어 reduce-only 지정가 청산
  OrderIntent 로 송신한다(키는 namespace·trip_seq·symbol·청크순번의
  결정론적 파생 — 재시작·재트립 모두 충돌 없음, Double-fill 차단).
2단계(STAGE2) — 1단계 시간 초과 → 잔여 비상 시장가 + HALT.lock
- deadline 까지 체결 안 된 잔여 청산은 시장가로 즉시 청산한다.
- HALT.lock 파일 생성은 시장가 송신보다 '먼저' — 송신 도중 크래시여도
  lock 이 이미 존재해 어떤 자동 경로도 재진입하지 못한다(닫힘 실패).
- lock 이 존재하는 한 check_entry() 는 HaltLockError — 크론 재진입이
  물리적으로 차단된다. 해제는 HaltLock.release()(사람) 뿐.

사람 전용 경로(크론·전략·AI 계측 호출 금지)
- HaltLock.release(): lock 파일 삭제 — 재진입 차단 해제는 이 행동뿐.
- CircuitBreaker.rearm(): 상태를 ARMED 로 복귀(원금 -5% 중지 사전등록 —
  재개는 사람 승인 후만). lock 이 남아 있으면 거부된다.

Paper 시맨틱: 미체결 청산 주문은 '미송신 확정'으로 모델링한다(레지스트리에
없음 = 절대 체결 안 됨). 과잉 승격 방향 — 안전 쪽으로만 실패한다.
라이브 연계: reduce-only 플래그는 submit_order 옵션으로 어댑터에 전달된다
(BybitAdapter 는 linear/inverse 에서 reduceOnly=true). 청산 주문은 체결 우선이라
BybitAdapter 가 1단계 '분할'도 시장가로 보낸다 — 지정가 분할 청산과 잔여 지정가
cancel-confirm 은 아직 구현되지 않았다. HALT.lock 파일은
리포가 아닌 실행 상태 디렉터리에 둔다(리포 반영 금지 — CI gitleaks 상시 차단).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from hashlib import sha256
from pathlib import Path
from typing import Callable

from harness.engine import DuplicateIntentError, SubmissionGate
from harness.exchange import AdapterError, ExchangeAdapter, Fill, submit_order
from harness.models import (
    MAX_IDEMPOTENCY_KEY_LEN,
    MAX_SLIPPAGE_BPS,
    OrderIntent,
    Side,
    is_usdt_pair,
)
from harness.risk import drawdown_triggered

BREAKER_STRATEGY_ID = "harness_breaker"
STAGE1_CHUNKS_DEFAULT = 5
STAGE1_CHUNKS_MAX = 20
STAGE1_TIMEOUT_DEFAULT = timedelta(minutes=30)
LIQUIDATION_SLIPPAGE_BPS = MAX_SLIPPAGE_BPS  # 청산은 체결 우선 — 계약 상한 고정
MARKET_ORDER_EXPIRY = timedelta(hours=1)
STAGE1_KEY_PREFIX = "brk1-"
STAGE2_KEY_PREFIX = "brk2-"
ORDER_TYPE_LIMIT = "LIMIT"
ORDER_TYPE_MARKET = "MARKET"


class BreakerStage(str, Enum):
    """ARMED → STAGE1 → (SETTLED | STAGE2). 코드는 트리그 방향으로만 움직인다."""

    ARMED = "ARMED"
    STAGE1 = "STAGE1"
    SETTLED = "SETTLED"
    STAGE2 = "STAGE2"


BREAKER_LEGAL_TRANSITIONS = frozenset(
    {
        (BreakerStage.ARMED, BreakerStage.STAGE1),  # 트리거
        (BreakerStage.STAGE1, BreakerStage.SETTLED),  # 1단계 청산 완료
        (BreakerStage.STAGE1, BreakerStage.STAGE2),  # 시간 초과 승격
        (BreakerStage.STAGE1, BreakerStage.ARMED),  # rearm(사람)
        (BreakerStage.SETTLED, BreakerStage.ARMED),  # rearm(사람)
        (BreakerStage.STAGE2, BreakerStage.ARMED),  # rearm(사람)
    }
)


class HaltLockError(RuntimeError):
    """HALT.lock 존재 — 사람 수동 해제 전까지 모든 자동 재진입 차단."""


class EntryFrozenError(RuntimeError):
    """진입 동결 — 트리거된 브레이커 상태에서 신규 진입 거부."""

    def __init__(self, message: str, *, stage: BreakerStage) -> None:
        super().__init__(message)
        self.stage = stage


class BreakerEscalationError(RuntimeError):
    """2단계 비상 시장가 실패 — HALT.lock 은 이미 걸려 있다. 사람 개입 필수."""


class BreakerStateError(RuntimeError):
    """브레이커 상태 기계 위반 — 비법적 전이·CAS 경합·저장소 부패."""


class BreakerInputError(ValueError):
    """positions·now·설정 등 입력 계약 위반."""


@dataclass
class Position:
    """청산 대상 포지션 스냅샷 — evaluate 호출자(엔진/운영)가 제공하는 진실."""

    symbol: str
    side: Side
    notional_usd: float

    def validate(self) -> "Position":
        if not is_usdt_pair(self.symbol):
            raise BreakerInputError("position_symbol_not_usdt_pair:" + str(self.symbol))
        try:
            self.side = Side(self.side)
        except ValueError:
            raise BreakerInputError("position_side_invalid") from None
        number = float(self.notional_usd)
        if not math.isfinite(number) or number <= 0.0:
            raise BreakerInputError("position_notional_not_positive:" + str(self.symbol))
        return self


@dataclass
class LiquidationOrder:
    """브레이커 청산 주문 기술 — 송신은 OrderIntent 계약으로 번역된다.

    reduce_only 는 항상 참이어야 한다: 브레이커 주문은 노출을 줄이는
    방향으로만 존재한다(증가는 어떤 경로에서도 금지).
    """

    idempotency_key: str
    symbol: str
    side: Side
    notional_usd: float
    reduce_only: bool
    order_type: str

    def validate(self) -> "LiquidationOrder":
        key = self.idempotency_key
        if (
            not isinstance(key, str)
            or not key
            or any(ch.isspace() for ch in key)
            or len(key) > MAX_IDEMPOTENCY_KEY_LEN
        ):
            raise BreakerInputError("liquidation_key_invalid")
        if not is_usdt_pair(self.symbol):
            raise BreakerInputError("liquidation_symbol_not_usdt_pair:" + str(self.symbol))
        try:
            self.side = Side(self.side)
        except ValueError:
            raise BreakerInputError("liquidation_side_invalid") from None
        number = float(self.notional_usd)
        if not math.isfinite(number) or number <= 0.0:
            raise BreakerInputError("liquidation_notional_not_positive")
        if not isinstance(self.reduce_only, bool) or not self.reduce_only:
            raise BreakerInputError("liquidation_must_be_reduce_only")
        if self.order_type not in (ORDER_TYPE_LIMIT, ORDER_TYPE_MARKET):
            raise BreakerInputError("liquidation_order_type_invalid")
        return self

    def to_dict(self) -> dict:
        return {
            "idempotency_key": self.idempotency_key,
            "symbol": self.symbol,
            "side": Side(self.side).value,
            "notional_usd": float(self.notional_usd),
            "reduce_only": bool(self.reduce_only),
            "order_type": self.order_type,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LiquidationOrder":
        expected = {
            "idempotency_key",
            "symbol",
            "side",
            "notional_usd",
            "reduce_only",
            "order_type",
        }
        if not isinstance(data, dict) or set(data) != expected:
            raise ValueError("liquidation_fields_mismatch")
        return cls(
            idempotency_key=data["idempotency_key"],
            symbol=data["symbol"],
            side=Side(data["side"]),
            notional_usd=data["notional_usd"],
            reduce_only=data["reduce_only"],
            order_type=data["order_type"],
        ).validate()


SNAPSHOT_FIELDS = (
    "stage",
    "trip_seq",
    "reason",
    "tripped_at",
    "deadline_at",
    "stage1_orders",
    "stage2_orders",
    "fills",
    "escalation_error",
    "settled_at",
    "escalated_at",
)


@dataclass
class BreakerSnapshot:
    """브레이커 영속 상태 스냅샷 — fills 는 '저장소가 아니면 일어나지 않은 체결'."""

    stage: BreakerStage
    trip_seq: int = 0
    reason: str = ""
    tripped_at: str = ""
    deadline_at: str = ""
    stage1_orders: tuple[LiquidationOrder, ...] = ()
    stage2_orders: tuple[LiquidationOrder, ...] = ()
    fills: dict[str, str] = field(default_factory=dict)
    escalation_error: str | None = None
    settled_at: str | None = None
    escalated_at: str | None = None

    def to_json(self) -> str:
        payload = {
            "stage": self.stage.value,
            "trip_seq": int(self.trip_seq),
            "reason": self.reason,
            "tripped_at": self.tripped_at,
            "deadline_at": self.deadline_at,
            "stage1_orders": [o.to_dict() for o in self.stage1_orders],
            "stage2_orders": [o.to_dict() for o in self.stage2_orders],
            "fills": dict(self.fills),
            "escalation_error": self.escalation_error,
            "settled_at": self.settled_at,
            "escalated_at": self.escalated_at,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "BreakerSnapshot":
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != set(SNAPSHOT_FIELDS):
            raise ValueError("breaker_snapshot_fields_mismatch")
        return cls(
            stage=BreakerStage(data["stage"]),
            trip_seq=data["trip_seq"],
            reason=data["reason"],
            tripped_at=data["tripped_at"],
            deadline_at=data["deadline_at"],
            stage1_orders=tuple(LiquidationOrder.from_dict(o) for o in data["stage1_orders"]),
            stage2_orders=tuple(LiquidationOrder.from_dict(o) for o in data["stage2_orders"]),
            fills=dict(data["fills"]),
            escalation_error=data["escalation_error"],
            settled_at=data["settled_at"],
            escalated_at=data["escalated_at"],
        )


def stage1_chunk_key(namespace: str, trip_seq: int, symbol: str, index: int) -> str:
    """1단계 분할 청산 키 — namespace·trip_seq·symbol·청크순번 결정론적 파생."""
    digest = sha256(
        ("\0".join([namespace, str(trip_seq), symbol, str(index)])).encode("utf-8")
    ).hexdigest()[:20]
    return STAGE1_KEY_PREFIX + digest


def stage2_market_key(namespace: str, trip_seq: int, symbol: str) -> str:
    """2단계 비상 시장가 키 — 같은 트립의 잔여 심볼당 정확히 1회."""
    digest = sha256(
        ("\0".join([namespace, str(trip_seq), symbol, "mkt"])).encode("utf-8")
    ).hexdigest()[:20]
    return STAGE2_KEY_PREFIX + digest


def liquidation_intent(order: LiquidationOrder, *, expires_at: str) -> OrderIntent:
    """청산 주문 → OrderIntent 계약 번역. 송신 경로는 전략과 동일한 게이트."""
    return OrderIntent(
        strategy_id=BREAKER_STRATEGY_ID,
        symbol=order.symbol,
        side=Side(order.side),
        notional_usd=order.notional_usd,
        max_slippage_bps=LIQUIDATION_SLIPPAGE_BPS,
        expires_at=expires_at,
        idempotency_key=order.idempotency_key,
    ).validate()


class HaltLock:
    """HALT.lock — 사람 수동 해제 전 크론 재진입을 물리적으로 차단하는 파일.

    - engage(): O_EXCL 원자 생성. 이미 있으면 False — lock 은 생성 후
      불변이며 첫 사유가 우선한다.
    - 생성 도중 크래시로 깨진 파일도 '존재'로 해석한다(닫힘 실패).
    - release(): 운영자(사람) 전용. 자동화 경로에서 이 메서드를 부르면
      HALT.lock 의 존재 이유가 사라진다 — 호출 금지.
    - 파일은 실행 상태 디렉터리에 둔다(리포 반영 금지).
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.exists()

    def engage(
        self,
        reason: str,
        *,
        namespace: str,
        stage: str,
        details: dict | None = None,
    ) -> bool:
        payload = {
            "reason": str(reason),
            "namespace": str(namespace),
            "stage": str(stage),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "details": details or {},
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        try:
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False  # 첫 사유 불변 — 이미 차단 중
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        return True

    def payload(self) -> dict | None:
        if not self.path.exists():
            return None
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None  # 깨진 lock 도 '존재' — 차단 방향으로만 해석

    def release(self) -> None:
        """운영자(사람) 전용 — lock 파일 삭제. 크론·자동화 경로 호출 금지."""
        if not self.path.exists():
            raise HaltLockError("halt_lock_not_engaged:" + str(self.path))
        self.path.unlink()


class DurableBreakerStore:
    """브레이커 상태 영속 저장소 — intents·pairs 와 같은 sqlite 파일, 단일 행.

    모든 쓰기는 BEGIN IMMEDIATE — 전이는 CAS(단계 조건부 UPDATE)로 정확히
    1회 적용된다. 단일 실행자(단일 writer) 전제 — 경합은 요란하게 실패.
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
                "CREATE TABLE IF NOT EXISTS breaker_state ("
                "namespace TEXT NOT NULL PRIMARY KEY, stage TEXT NOT NULL, "
                "payload TEXT NOT NULL)"
            )
            db.commit()
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def ensure_armed(self) -> None:
        """행 부재 시 ARMED 초기 행 삽입 — 멱등."""
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT stage FROM breaker_state WHERE namespace=?", (self.namespace,)
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO breaker_state VALUES (?,?,?)",
                    (
                        self.namespace,
                        BreakerStage.ARMED.value,
                        BreakerSnapshot(stage=BreakerStage.ARMED).to_json(),
                    ),
                )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def load(self) -> BreakerSnapshot | None:
        db = self._connect()
        try:
            row = db.execute(
                "SELECT stage, payload FROM breaker_state WHERE namespace=?",
                (self.namespace,),
            ).fetchone()
            if row is None:
                return None
            snapshot = BreakerSnapshot.from_json(row[1])
            if snapshot.stage.value != row[0]:
                raise BreakerStateError("breaker_stage_payload_mismatch:" + str(row[0]))
            return snapshot
        finally:
            db.close()

    def save(self, snapshot: BreakerSnapshot) -> None:
        """단계 불변 페이로드 갱신(체결 기록 등) — 단일 writer 전제."""
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE breaker_state SET stage=?, payload=? WHERE namespace=?",
                (snapshot.stage.value, snapshot.to_json(), self.namespace),
            )
            db.commit()
            if cursor.rowcount != 1:
                raise BreakerStateError("breaker_row_missing:" + self.namespace)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def transition(
        self,
        from_stage: BreakerStage,
        to_stage: BreakerStage,
        snapshot: BreakerSnapshot,
    ) -> BreakerSnapshot:
        """법적 전이만 CAS 적용 — 이미 to_stage 면 멱등 성공, 그 외는 요란한 실패.

        전이 성공 시 인자 스냅샷의 stage 도 to_stage 로 갱신해 돌려보낸다 —
        컬럼·페이로드·반환값의 세 곳이 항상 같은 단계를 말한다.
        """
        edge = (from_stage, to_stage)
        if edge not in BREAKER_LEGAL_TRANSITIONS:
            raise BreakerStateError(
                "illegal_transition:" + from_stage.value + ">" + to_stage.value
            )
        snapshot.stage = to_stage
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT stage, payload FROM breaker_state WHERE namespace=?",
                (self.namespace,),
            ).fetchone()
            if row is None:
                if from_stage is not BreakerStage.ARMED:
                    raise BreakerStateError("transition_row_missing:" + self.namespace)
                db.execute(
                    "INSERT INTO breaker_state VALUES (?,?,?)",
                    (self.namespace, to_stage.value, snapshot.to_json()),
                )
                db.commit()
                return snapshot
            current = BreakerStage(row[0])
            if current is not from_stage:
                if current is to_stage:
                    db.commit()
                    return BreakerSnapshot.from_json(row[1])  # 다른 실행자가 이미 전이
                raise BreakerStateError(
                    "transition_lost:"
                    + from_stage.value
                    + ">"
                    + to_stage.value
                    + ":"
                    + current.value
                )
            db.execute(
                "UPDATE breaker_state SET stage=?, payload=? WHERE namespace=?",
                (to_stage.value, snapshot.to_json(), self.namespace),
            )
            db.commit()
            return snapshot
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


class CircuitBreaker:
    """2단계 서킷브레이커 — evaluate(트리거·감시) · check_entry(진입 차단).

    evaluate 는 매 실행(크론)마다 호출되는 단일 감시 지점이다:
    ARMED → drawdown 판정 → 트리거 / STAGE1 → 체결 확인·마감 → 정산 또는
    승격 / STAGE2 → lock·시장가 이음(크래시 복구 멱등).
    """

    def __init__(
        self,
        *,
        gate: SubmissionGate,
        adapter: ExchangeAdapter,
        store: DurableBreakerStore,
        halt: HaltLock,
        clock: Callable[[], datetime] | None = None,
        stage1_timeout: timedelta | int = STAGE1_TIMEOUT_DEFAULT,
        stage1_chunks: int = STAGE1_CHUNKS_DEFAULT,
    ) -> None:
        if not isinstance(gate, SubmissionGate):
            raise TypeError("submission_gate_required")
        if not isinstance(store, DurableBreakerStore):
            raise TypeError("durable_breaker_store_required")
        if not isinstance(halt, HaltLock):
            raise TypeError("halt_lock_required")
        if isinstance(stage1_timeout, bool):
            raise ValueError("stage1_timeout_not_positive")
        timeout = (
            stage1_timeout
            if isinstance(stage1_timeout, timedelta)
            else timedelta(seconds=stage1_timeout)
        )
        if timeout <= timedelta(0):
            raise ValueError("stage1_timeout_not_positive")
        chunks = int(stage1_chunks)
        if not 1 <= chunks <= STAGE1_CHUNKS_MAX:
            raise ValueError("stage1_chunks_out_of_bounds")
        self._gate = gate
        self._adapter = adapter
        self._store = store
        self._halt = halt
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stage1_timeout = timeout
        self._stage1_chunks = chunks
        self._store.ensure_armed()

    # -- 공개 API ---------------------------------------------------------

    @property
    def halt(self) -> HaltLock:
        """공유 HALT.lock — Engine 이 같은 파일을 게이트 1단계로 검사한다."""
        return self._halt

    def snapshot(self) -> BreakerSnapshot:
        stored = self._store.load()
        return stored if stored is not None else BreakerSnapshot(stage=BreakerStage.ARMED)

    def entries_frozen(self) -> bool:
        """진입 동결 여부 — ARMED 외 전 단계에서 참."""
        return self.snapshot().stage is not BreakerStage.ARMED

    def check_entry(self) -> None:
        """진입 게이트 — lock 이 물리 차단에 우선, 이어 단계 동결을 검사한다."""
        if self._halt.exists():
            info = self._halt.payload() or {}
            raise HaltLockError(
                "halt_lock_engaged:"
                + str(info.get("reason", "unknown"))
                + ":"
                + str(self._halt.path)
            )
        snap = self.snapshot()
        if snap.stage is not BreakerStage.ARMED:
            raise EntryFrozenError("entries_frozen:" + snap.stage.value, stage=snap.stage)

    def evaluate(
        self,
        *,
        equity_usd: float,
        initial_capital_usd: float,
        positions: tuple[Position, ...] | list[Position] = (),
        now: datetime | None = None,
    ) -> BreakerSnapshot:
        """감시 단일 지점 — 크론마다 1회 호출. ARMED 판정·진행·재개를 모두 처리."""
        moment = self._require_aware(now) if now is not None else self._clock()
        validated = self._validate_positions(positions)
        snap = self.snapshot()
        if snap.stage is BreakerStage.STAGE2:
            return self._resume_stage2(snap, moment)
        if snap.stage is BreakerStage.SETTLED:
            return snap
        if snap.stage is BreakerStage.STAGE1:
            return self._poll_stage1(snap, moment)
        # ARMED — 물리 lock 이 판정에 우선한다(외부/유물 lock 도 진입 차단).
        if self._halt.exists():
            raise HaltLockError("halt_lock_present:" + str(self._halt.path))
        if not drawdown_triggered(equity_usd, initial_capital_usd):
            return snap
        return self._trip(snap, validated, moment)

    def rearm(self) -> BreakerSnapshot:
        """운영자(사람) 전용 — 승인 후 재개. HALT.lock 해제가 선행되어야 한다."""
        if self._halt.exists():
            raise HaltLockError(
                "halt_lock_still_engaged_release_first:" + str(self._halt.path)
            )
        snap = self.snapshot()
        rearmed = BreakerSnapshot(stage=BreakerStage.ARMED, trip_seq=snap.trip_seq)
        return self._store.transition(snap.stage, BreakerStage.ARMED, rearmed)

    # -- 내부: 트리거·진행·승격 -------------------------------------------

    @staticmethod
    def _require_aware(moment: datetime) -> datetime:
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise BreakerInputError("now_must_be_timezone_aware")
        return moment

    @staticmethod
    def _validate_positions(positions) -> tuple[Position, ...]:
        seen: set[str] = set()
        validated: list[Position] = []
        for raw in positions:
            if not isinstance(raw, Position):
                raise BreakerInputError("position_not_position_type")
            pos = raw.validate()
            if pos.symbol in seen:
                raise BreakerInputError("position_duplicate_symbol:" + pos.symbol)
            seen.add(pos.symbol)
            validated.append(pos)
        return tuple(validated)

    def _split_position(self, pos: Position, trip_seq: int) -> list[LiquidationOrder]:
        """포지션 → N개 분할 reduce-only 지정가. 마지막 청크가 잔차를 흡수한다."""
        opposite = Side.SELL if Side(pos.side) is Side.BUY else Side.BUY
        count = self._stage1_chunks
        total = float(pos.notional_usd)
        base = total / count
        orders: list[LiquidationOrder] = []
        for index in range(count):
            notional = total - base * (count - 1) if index == count - 1 else base
            orders.append(
                LiquidationOrder(
                    idempotency_key=stage1_chunk_key(
                        self._store.namespace, trip_seq, pos.symbol, index
                    ),
                    symbol=pos.symbol,
                    side=opposite,
                    notional_usd=notional,
                    reduce_only=True,
                    order_type=ORDER_TYPE_LIMIT,
                ).validate()
            )
        return orders

    def _reserve_or_existing(self, intent: OrderIntent):
        """신규 예약, 또는 기존 예약 ID 로 상태 조회(reconcile) 권한 획득."""
        try:
            reservation = self._gate.reserve(intent)
            return reservation.client_order_id, True
        except DuplicateIntentError as exc:
            return exc.client_order_id, False

    def _submit_liquidation(
        self, snap: BreakerSnapshot, order: LiquidationOrder, *, expires_at: str
    ) -> Fill | None:
        """청산 주문 송신 — 체결은 저장소에 기록되고, 미체결은 None(재시도 금지)."""
        intent = liquidation_intent(order, expires_at=expires_at)
        client_order_id, is_new = self._reserve_or_existing(intent)
        if is_new:
            try:
                # OrderIntent 계약(7필드)에는 reduce_only 가 없다 — 청산 주문의
                # reduce-only 는 송신 옵션으로 어댑터에 전달한다. 빠지면 Bybit 에
                # 일반 시장가로 나가, 이미 닫힌 포지션 위에서 반대 포지션을 연다.
                fill = submit_order(
                    self._adapter,
                    intent,
                    client_order_id,
                    reduce_only=bool(order.reduce_only),
                )
            except AdapterError:
                # 송신 예외 후에도 상태 조회로 재확인 — 체결되었으면 그것이 진실
                fill = self._adapter.order_status(client_order_id)
                if fill is None:
                    return None
        else:
            fill = self._adapter.order_status(client_order_id)
            if fill is None:
                return None  # 모호한 송신 — 재송신 아닌 조정(reconcile)만 허용
        if fill.filled_qty <= 0.0:
            return None  # 접수만 된 미체결 — 체결로 기록하지 않는다
        snap.fills[order.idempotency_key] = fill.to_json()
        self._store.save(snap)
        return fill

    def _trip(
        self, snap: BreakerSnapshot, positions: tuple[Position, ...], now: datetime
    ) -> BreakerSnapshot:
        """ARMED→STAGE1 — 진입 동결 영속 후 분할 청산 송신(크래시 안전 순서)."""
        trip_seq = snap.trip_seq + 1
        deadline_iso = (now + self._stage1_timeout).isoformat()
        chunks: list[LiquidationOrder] = []
        for pos in positions:
            chunks.extend(self._split_position(pos, trip_seq))
        tripped = BreakerSnapshot(
            stage=BreakerStage.STAGE1,
            trip_seq=trip_seq,
            reason="drawdown_stage1",
            tripped_at=now.isoformat(),
            deadline_at=deadline_iso,
            stage1_orders=tuple(chunks),
        )
        tripped = self._store.transition(BreakerStage.ARMED, BreakerStage.STAGE1, tripped)
        for order in tripped.stage1_orders:
            self._submit_liquidation(tripped, order, expires_at=tripped.deadline_at)
        return tripped

    def _poll_stage1(self, snap: BreakerSnapshot, now: datetime) -> BreakerSnapshot:
        """STAGE1 감시 — 미체결 재조정, 전량 체결→SETTLED, 마감 초과→승격."""
        for order in snap.stage1_orders:
            if order.idempotency_key in snap.fills:
                continue
            self._submit_liquidation(snap, order, expires_at=snap.deadline_at)
        remaining = [
            o for o in snap.stage1_orders if o.idempotency_key not in snap.fills
        ]
        if not remaining:
            snap.settled_at = now.isoformat()
            return self._store.transition(
                BreakerStage.STAGE1, BreakerStage.SETTLED, snap
            )
        deadline = datetime.fromisoformat(snap.deadline_at)
        if now >= deadline:
            return self._escalate(snap, remaining, now)
        return snap

    def _escalate(
        self, snap: BreakerSnapshot, remaining: list[LiquidationOrder], now: datetime
    ) -> BreakerSnapshot:
        """STAGE1→STAGE2 — 잔여 비상 시장가. HALT.lock 을 송신보다 먼저 건다."""
        aggregated: dict[str, tuple[Side, float]] = {}
        for order in remaining:
            known = aggregated.get(order.symbol)
            if known is None:
                aggregated[order.symbol] = (Side(order.side), float(order.notional_usd))
            else:
                aggregated[order.symbol] = (
                    known[0],
                    known[1] + float(order.notional_usd),
                )
        market_orders = tuple(
            LiquidationOrder(
                idempotency_key=stage2_market_key(
                    self._store.namespace, snap.trip_seq, symbol
                ),
                symbol=symbol,
                side=side,
                notional_usd=notional,
                reduce_only=True,
                order_type=ORDER_TYPE_MARKET,
            ).validate()
            for symbol, (side, notional) in sorted(aggregated.items())
        )
        snap.stage2_orders = market_orders
        snap.escalated_at = now.isoformat()
        snap = self._store.transition(BreakerStage.STAGE1, BreakerStage.STAGE2, snap)
        # lock 먼저 — 시장가 송신 도중 크래시여도 재진입이 물리적으로 막힌다.
        self._halt.engage(
            "stage1_timeout_emergency_market",
            namespace=self._store.namespace,
            stage=BreakerStage.STAGE2.value,
            details={
                "trip_seq": snap.trip_seq,
                "deadline_at": snap.deadline_at,
                "remaining_notional_usd": sum(
                    o.notional_usd for o in market_orders
                ),
            },
        )
        expires_at = (now + MARKET_ORDER_EXPIRY).isoformat()
        self._submit_market_orders(snap, expires_at)
        return snap

    def _resume_stage2(self, snap: BreakerSnapshot, now: datetime) -> BreakerSnapshot:
        """STAGE2 이음 — lock 재생성(크래시 복구)·시장가 멱등 재개."""
        if not self._halt.exists():
            self._halt.engage(
                "stage1_timeout_emergency_market",
                namespace=self._store.namespace,
                stage=BreakerStage.STAGE2.value,
                details={"trip_seq": snap.trip_seq, "deadline_at": snap.deadline_at},
            )
        if not snap.stage2_orders:
            return snap
        escalated = (
            datetime.fromisoformat(snap.escalated_at)
            if snap.escalated_at
            else self._require_aware(now)
        )
        expires_at = (escalated + MARKET_ORDER_EXPIRY).isoformat()
        self._submit_market_orders(snap, expires_at)
        return snap

    def _submit_market_orders(self, snap: BreakerSnapshot, expires_at: str) -> None:
        """비상 시장가 송신 — 실패는 lock 유지 + 요란한 실패(사람 개입만 회복)."""
        errors: list[str] = []
        for order in snap.stage2_orders:
            if order.idempotency_key in snap.fills:
                continue  # 이미 체결 기록 — 재송신 없음(멱등)
            fill = self._submit_liquidation(snap, order, expires_at=expires_at)
            if fill is None:
                errors.append("market_order_unfilled:" + order.idempotency_key)
        if errors:
            snap.escalation_error = ";".join(errors)
            self._store.save(snap)
            raise BreakerEscalationError("stage2_market_failed:" + snap.escalation_error)
