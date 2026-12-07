"""shadow.py — P1 shadow_outcome: 거절 안 했을 때 가상 손익 기록 (HARNESS-PLAN v2)

Negative Data 폐쇄 루프의 평가 절반. BlockedLedger 가 '룰이 뭘 차단했는가'를
모으면, ShadowTracker 는 '차단하지 않았다면 어떻게 됐을까'를 Paper 로그에서
수집한다:

1) Engine 필터 게이트가 인텐트를 거절(allowed=False)하면 ShadowTracker 가
   같은 인텐트를 shadow 주문으로 Paper 어댑터에 송신한다. shadow 주문은
   실행 어댑터와 물리적으로 분리된 Paper 전용 북에만 간다 — ShadowTracker 는
   PaperAdapter 타입만 받는다(라이브·테스트넷 송신 원천 차단).
2) 체결은 submit 후 order_report 를 다시 읽어 'Paper 로그와 매칭'한다.
   FILLED/PARTIALLY_FILLED → 체결 스냅샷을 남기고 PENDING(평가 대기),
   OPEN/REJECTED/CANCELED·송신 실패 → UNFILLED — 반사실을 알 수 없다는
   사실을 그대로 기록한다(0 이 아닌 None).
3) settle(mark_prices) 는 운영(크론)이 평가 시점에 호출한다 — 평가 지폐선은
   정책이므로 코어에 숨기지 않는다. PENDING→SETTLED CAS 1회, 첫 평가의
   mark·가상 손익은 불변. 방향: buy=(mark-fill)*qty, sell=(fill-mark)*qty.
4) 가상 손익 부호 계약: 양수 = 거절이 '놓친 이익', 음수 = 거절이 '막은 손실'.
   OOS 게이트(다음 항목)는 rule 별 누적·손실 방어 비율로 자동 비활성화를
   판정한다 — shadow_stats 가 그 입력이다.

저장 convention 은 intents·pairs·breaker·filter_blocks 와 동일 — 계정/환경
namespace 단일 writer, sqlite BEGIN IMMEDIATE, synchronous=FULL. 장애는 전파
(닫힘 실패): 조용한 미기록은 과적합 추적을 몰래 왜곡한다.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from harness.exchange import AdapterError, Fill, PaperAdapter
from harness.filters import FilterDecision
from harness.models import OrderIntent, Side

PENDING = "PENDING"
SETTLED = "SETTLED"
UNFILLED = "UNFILLED"
SHADOW_STATUS = frozenset({PENDING, SETTLED, UNFILLED})

SHADOW_ID_PREFIX = "shadow"


def shadow_order_id(rule_id: str, idempotency_key: str) -> str:
    """shadow 주문의 결정론적 client_order_id — Paper 로그 매칭 키."""
    return SHADOW_ID_PREFIX + ":" + rule_id + ":" + idempotency_key


@dataclass(frozen=True)
class ShadowOutcome:
    """shadow 결과 1건 — (rule_id, idempotency_key) 단위 불변 레코드.

    virtual_pnl_usd 는 settle 1회째에 확정되고 그 후 불변. UNFILLED·PENDING
    상태에서는 None — '모른다'와 '0'을 구분하는 것이 이 원장의 계약이다.
    """

    rule_id: str
    idempotency_key: str
    intent: OrderIntent
    fill: Fill | None
    status: str
    mark_price: float | None
    virtual_pnl_usd: float | None
    first_blocked_at: str
    settled_at: str | None

    @property
    def settled(self) -> bool:
        return self.status == SETTLED

    @property
    def defended_loss(self) -> bool:
        """거절 덕에 막힌 가상 손실 — 음수 확정 결과만 True."""
        return self.virtual_pnl_usd is not None and self.virtual_pnl_usd < 0.0

    @property
    def missed_gain(self) -> bool:
        """거절 때문에 놓친 가상 이익 — 양수 확정 결과만 True."""
        return self.virtual_pnl_usd is not None and self.virtual_pnl_usd > 0.0


@dataclass(frozen=True)
class ShadowStats:
    """룰 1개의 shadow 집계 — OOS 게이트 자동 비활성화 판정 입력.

    - cumulative_virtual_pnl_usd: 확정(SETTLED) 가상 손익 합. 양수면 그 룰이
      차단한 인텐트가 '돈이 됐을' 쪽 — 과차단 신호.
    - defense_ratio: 확정 건 중 가상 손실(방어 성공) 비율. settled==0 이면 None
      (판정 불가 — 미달로 오판하지 않는다).
    """

    rule_id: str
    blocked_count: int
    pending_count: int
    unfilled_count: int
    settled_count: int
    cumulative_virtual_pnl_usd: float
    defended_loss_count: int
    missed_gain_count: int
    defense_ratio: float | None

    @property
    def break_even_count(self) -> int:
        return self.settled_count - self.defended_loss_count - self.missed_gain_count


def shadow_stats(outcomes: list[ShadowOutcome], rule_id: str) -> ShadowStats:
    """결과 목록 → 룰 통계 — 순수 함수(저장소 없음), OOS 게이트 입력."""
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("shadow_stats_rule_id_required")
    mine = [o for o in outcomes if o.rule_id == rule_id]
    settled = [o for o in mine if o.settled]
    defended = sum(1 for o in settled if o.defended_loss)
    missed = sum(1 for o in settled if o.missed_gain)
    cumulative = math.fsum(
        float(o.virtual_pnl_usd) for o in settled if o.virtual_pnl_usd is not None
    )
    ratio = (defended / len(settled)) if settled else None
    return ShadowStats(
        rule_id=rule_id,
        blocked_count=len(mine),
        pending_count=sum(1 for o in mine if o.status == PENDING),
        unfilled_count=sum(1 for o in mine if o.status == UNFILLED),
        settled_count=len(settled),
        cumulative_virtual_pnl_usd=cumulative,
        defended_loss_count=defended,
        missed_gain_count=missed,
        defense_ratio=ratio,
    )


class ShadowLedger:
    """shadow_outcome 영속 원장 — (rule_id, idempotency_key) 단위 정확히 1행.

    - 같은 키 재기록 미카운트(재제출·재시작 중복 방지), 첫 기록 불변.
    - 같은 키·다른 payload → 계약 위반으로 요란한 실패(BlockedLedger 규칙).
    - settle 은 PENDING 조건부 UPDATE(CAS) — 첫 평가만 반영, 재평가·동시
      평가는 조용히 덮어쓰지 않는다.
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
            raise TypeError("shadow_clock_not_callable")
        self.path = str(path)
        self.namespace = namespace
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        db = self._connect()
        try:
            db.execute(
                "CREATE TABLE IF NOT EXISTS shadow_outcomes ("
                "namespace TEXT NOT NULL, rule_id TEXT NOT NULL, "
                "idempotency_key TEXT NOT NULL, payload TEXT NOT NULL, "
                "fill_json TEXT, status TEXT NOT NULL, "
                "mark_price REAL, virtual_pnl_usd REAL, "
                "first_blocked_at TEXT NOT NULL, settled_at TEXT, "
                "PRIMARY KEY(namespace, rule_id, idempotency_key))"
            )
            db.commit()
        finally:
            db.close()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def record(
        self,
        rule_id: str,
        intent: OrderIntent,
        *,
        fill: Fill | None,
        status: str,
    ) -> bool:
        """shadow 1건 기록 — 신규면 True, 중복(같은 룰·같은 키)이면 False."""
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError("shadow_rule_id_required")
        if not isinstance(intent, OrderIntent):
            raise TypeError("order_intent_required")
        if status not in SHADOW_STATUS:
            raise ValueError("shadow_status_invalid:" + str(status))
        if status != UNFILLED and fill is None:
            raise ValueError("shadow_fill_required:" + status)
        if status == UNFILLED and fill is not None:
            # 반사실 체결이 없는데 체결을 싣는 것은 위조다.
            raise ValueError("shadow_unfilled_must_not_carry_fill")
        normalized = OrderIntent.from_json(intent.to_json())
        stamp = self._clock()
        if not isinstance(stamp, datetime):
            raise TypeError("shadow_clock_not_datetime")
        if stamp.tzinfo is None:
            raise ValueError("shadow_clock_naive_datetime")
        row = (
            self.namespace,
            rule_id,
            normalized.idempotency_key,
            normalized.to_json(),
            fill.to_json() if fill is not None else None,
            status,
            stamp.astimezone(timezone.utc).isoformat(),
        )
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "INSERT OR IGNORE INTO shadow_outcomes "
                "(namespace, rule_id, idempotency_key, payload, fill_json, status, "
                "first_blocked_at) VALUES (?,?,?,?,?,?,?)",
                row,
            )
            if cursor.rowcount == 1:
                db.commit()
                return True
            stored = db.execute(
                "SELECT payload FROM shadow_outcomes "
                "WHERE namespace=? AND rule_id=? AND idempotency_key=?",
                (self.namespace, rule_id, normalized.idempotency_key),
            ).fetchone()
            db.rollback()
            if stored is None or stored[0] != row[3]:
                raise ValueError("shadow_key_payload_conflict")
            return False
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def settle(
        self,
        rule_id: str,
        idempotency_key: str,
        *,
        mark_price: float,
    ) -> bool:
        """PENDING 1건 평가 확정 — CAS. 신규 확정이면 True, 이미 확정·대상
        없음이면 False. 첫 평가의 mark·가상 손익은 이후 불변."""
        price = float(mark_price)
        if not math.isfinite(price) or price <= 0.0:
            raise ValueError("shadow_mark_price_invalid")
        outcomes = self.outcomes(rule_id, idempotency_key=idempotency_key)
        if not outcomes:
            return False
        outcome = outcomes[0]
        if outcome.status != PENDING or outcome.fill is None:
            return False
        intent = outcome.intent
        fill = outcome.fill
        if fill.symbol != intent.symbol:
            raise ValueError("shadow_fill_symbol_mismatch")
        qty = float(fill.filled_qty)
        if not math.isfinite(qty) or qty <= 0.0:
            raise ValueError("shadow_filled_qty_not_positive")
        entry = float(fill.fill_price)
        if not math.isfinite(entry) or entry <= 0.0:
            raise ValueError("shadow_fill_price_not_positive")
        signed = 1.0 if Side(intent.side) is Side.BUY else -1.0
        pnl = signed * (price - entry) * qty
        if not math.isfinite(pnl):
            raise ValueError("shadow_virtual_pnl_not_finite")
        stamp = self._clock()
        if not isinstance(stamp, datetime):
            raise TypeError("shadow_clock_not_datetime")
        if stamp.tzinfo is None:
            raise ValueError("shadow_clock_naive_datetime")
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE shadow_outcomes SET status=?, mark_price=?, "
                "virtual_pnl_usd=?, settled_at=? "
                "WHERE namespace=? AND rule_id=? AND idempotency_key=? "
                "AND status=? AND fill_json IS NOT NULL",
                (
                    SETTLED,
                    price,
                    pnl,
                    stamp.astimezone(timezone.utc).isoformat(),
                    self.namespace,
                    rule_id,
                    idempotency_key,
                    PENDING,
                ),
            )
            db.commit()
            return cursor.rowcount == 1
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def pending(self, rule_id: str | None = None) -> list[ShadowOutcome]:
        """평가 대기(PENDING·체결 있음) 목록 — settle 호출자의 작업 목록."""
        return [
            o
            for o in self.outcomes(rule_id)
            if o.status == PENDING and o.fill is not None
        ]

    def outcomes(
        self,
        rule_id: str | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> list[ShadowOutcome]:
        """shadow 결과 전체(또는 룰·키 필터) — 읽기 전용."""
        db = self._connect()
        try:
            sql = (
                "SELECT rule_id, idempotency_key, payload, fill_json, status, "
                "mark_price, virtual_pnl_usd, first_blocked_at, settled_at "
                "FROM shadow_outcomes WHERE namespace=?"
            )
            params: list = [self.namespace]
            if rule_id is not None:
                sql += " AND rule_id=?"
                params.append(rule_id)
            if idempotency_key is not None:
                sql += " AND idempotency_key=?"
                params.append(idempotency_key)
            sql += " ORDER BY rule_id, first_blocked_at, idempotency_key"
            rows = db.execute(sql, params).fetchall()
        finally:
            db.close()
        return [
            ShadowOutcome(
                rule_id=str(rule),
                idempotency_key=str(key),
                intent=OrderIntent.from_json(str(payload)),
                fill=Fill.from_json(str(fill_json)) if fill_json else None,
                status=str(status),
                mark_price=float(mark) if mark is not None else None,
                virtual_pnl_usd=float(pnl) if pnl is not None else None,
                first_blocked_at=str(blocked_at),
                settled_at=str(settled) if settled is not None else None,
            )
            for rule, key, payload, fill_json, status, mark, pnl, blocked_at, settled in rows
        ]


class ShadowTracker:
    """거절 인텐트의 반사실 실행기 — Paper 전용 북에만 송신한다.

    Engine 필터 게이트 거절 시 호출한다(배선은 engine.py):
    1) shadow client_order_id 를 발급해 Paper 어댑터에 송신
    2) order_report 로 Paper 로그와 매칭 — 살아 있는(OPEN·PARTIAL)·거절·
       취소 상태를 그대로 반영해 체결 스냅샷을 확정
    3) ShadowLedger 에 (rule_id, key) 1회 기록

    PaperAdapter 타입 강제가 안전 경계다: shadow 경로가 라이브·테스트넷
    어댑터로 송신할 가능성을 타입 수준에서 제거한다.
    """

    def __init__(self, paper: PaperAdapter, ledger: ShadowLedger) -> None:
        if not isinstance(paper, PaperAdapter):
            raise TypeError("shadow_paper_adapter_required")
        if not isinstance(ledger, ShadowLedger):
            raise TypeError("shadow_ledger_required")
        self._paper = paper
        self._ledger = ledger

    @property
    def ledger(self) -> ShadowLedger:
        return self._ledger

    def record_rejection(self, decision: FilterDecision, intent: OrderIntent) -> bool:
        """거절 1건의 shadow 실행 기록 — 신규 카운트면 True, 중복이면 False.

        중복(같은 룰·같은 키)이면 Paper 재송신 없이 False — 원장 카운트와
        shadow 송신이 1:1로 묶인다. 송신 실패(AdapterError)는 UNFILLED 로
        기록하고 예외를 올리지 않는다: '거절 안 했을 때'를 모른다는 사실이
        곧 결과다. 원장 쓰기 장애만 전파한다(닫힘 실패).
        """
        if not isinstance(decision, FilterDecision):
            raise TypeError("filter_decision_required")
        if decision.allowed:
            raise ValueError("shadow_rejections_only")
        if not isinstance(intent, OrderIntent):
            raise TypeError("order_intent_required")
        normalized = OrderIntent.from_json(intent.to_json())
        existing = self._ledger.outcomes(
            decision.rule_id, idempotency_key=normalized.idempotency_key
        )
        if existing:
            stored = existing[0]
            if stored.intent.to_json() != normalized.to_json():
                raise ValueError("shadow_key_payload_conflict")
            return False
        order_id = shadow_order_id(decision.rule_id, normalized.idempotency_key)
        fill: Fill | None = None
        try:
            self._paper.submit(normalized, order_id)
        except AdapterError:
            fill = None
        else:
            # Paper 로그와 매칭 — 송신 응답이 아니라 주문 상태 5분류가 진실.
            report = self._paper.order_report(order_id)
            if report is not None and report.filled_qty > 0.0:
                fill = report.to_fill()
        status = PENDING if fill is not None else UNFILLED
        return self._ledger.record(
            decision.rule_id, normalized, fill=fill, status=status
        )

    def settle(self, mark_prices: Mapping[str, float]) -> int:
        """평가 지폐선 도래 시 호출 — mark 가능한 PENDING 전건 확정.

        심볼에 mark 가 없으면 해당 건은 그대로 PENDING(실패 아님 — 다음
        평가 지폐선으로 넘긴다). 반환값은 이번 호출에 확정된 건수.
        """
        if not isinstance(mark_prices, Mapping):
            raise TypeError("shadow_mark_prices_mapping_required")
        settled = 0
        for outcome in self._ledger.pending():
            price = mark_prices.get(outcome.intent.symbol)
            if price is None:
                continue
            if self._ledger.settle(
                outcome.rule_id,
                outcome.idempotency_key,
                mark_price=float(price),
            ):
                settled += 1
        return settled

    def stats(self, rule_id: str | None = None) -> dict[str, ShadowStats] | ShadowStats:
        """룰별(또는 전체) 집계 — OOS 게이트·보고 입력. 읽기 전용."""
        outcomes = self._ledger.outcomes()
        rule_ids = sorted({o.rule_id for o in outcomes})
        if rule_id is not None:
            return shadow_stats(outcomes, rule_id)
        return {rule: shadow_stats(outcomes, rule) for rule in rule_ids}
