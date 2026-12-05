"""engine.py — 주문 경유점 (P0, HARNESS-PLAN v2)

AI·전략 계층은 OrderIntent 만 제안할 수 있다. engine 이 검증(계약·필터·리스크·멱등)을
전부 통과시킨 뒤에만 exchange 어댑터로 실행을 넘긴다. 전 주문 자동 로그 태깅.

현재(P0-5 완료): 멱등성 2계층 — 메모리 1차 게이트(IdempotencyGuard)와
영속 예약 게이트(SubmissionGate)가 idempotency_key → client_order_id 를 수여한다.
신규 예약(is_new=True)만 송신 권한, 재제출은 기존 ID 로 거래소 조정(reconcile)
경로만 허용 — Double-fill 차단.
P0-5 원자적 페어 상태 머신(PENDING→LEG1_FILLED→HEDGED·즉시 롤백)은
harness/pair.py 의 PairExecutor 로 구성한다.
P0-6 완료: 2단계 서킷브레이커·HALT.lock 은 harness/breaker.py —
check_entry(진입 동결)·evaluate(트리거·감시·승격), 사람 전용 release/rearm.
남은 확장: P0-7 오류 분류·라이브 어댑터(BybitTestnet·BybitLive) 연결은
exchange.py, Engine.run 단일 진입점 배선은 P0-7.
"""
from __future__ import annotations

from harness.idempotency import DurableIntentStore, Reservation
from harness.models import OrderIntent


class DuplicateIntentError(RuntimeError):
    """동일 idempotency_key 재제출 — Double-fill 방지 차단.

    client_order_id 속성에 기존 예약 ID 를 싣는다: 재송신은 금지되고,
    동일 ID 로 거래소 상태 조회·조정(reconcile)만 허용된다.
    """

    def __init__(self, message: str, client_order_id: str | None = None) -> None:
        super().__init__(message)
        self.client_order_id = client_order_id


class IdempotencyGuard:
    """idempotency_key 중복 제출 차단 (메모리 1차 게이트).

    단일 프로세스 전제 — 재시작 간 보존·client_order_id 매핑은 P0-4 영속화에서.
    검증된 OrderIntent 만 받는다(계약 검증은 호출자 책임).
    """

    def __init__(self) -> None:
        self._seen: set = set()

    def register(self, intent: OrderIntent) -> bool:
        """신규 키면 기록 후 True, 이미 제출된 키면 False (차단)."""
        key = intent.idempotency_key
        if key in self._seen:
            return False
        self._seen.add(key)
        return True

    def blocks(self, intent: OrderIntent) -> bool:
        """차단 여부만 조회 — 기록하지 않는다 (사전 점검용)."""
        return intent.idempotency_key in self._seen

    def __len__(self) -> int:
        return len(self._seen)


class SubmissionGate:
    """P0-4 송신 예약 게이트 — idempotency_key → client_order_id 영속 수여.

    엔진 송신 경로의 멱등 단계: 검증 통과 인텐트에 대해 영속 저장소가
    client_order_id 를 정확히 1회 수여한다. 수여는 송신 전에 커밋되며,
    신규 예약(Reservation.is_new=True)만 어댑터 송신 권한이다.

    - 재제출(같은 키·같은 페이로드): DuplicateIntentError — 기존 ID 로
      거래소 상태 조정(reconcile)만 가능, 재송신 금지 (Double-fill 차단).
    - 키 재사용(같은 키·다른 페이로드): IntentConflictError 전파 —
      조용한 재시도로 해석하지 않는다.
    - 저장소 장애: 그대로 전파 — 메모리 게이트로 폴백하지 않는다(닫힘 실패).
    - 계약 검증·만료·리스크·필터 게이트는 호출자(엔진)가 먼저 통과시킨다.

    두 페어 레그는 서로 다른 idempotency_key 인텐트여야 한다 —
    하나의 키로 두 레그를 수여하지 않는다.
    """

    def __init__(self, store: DurableIntentStore) -> None:
        if not isinstance(store, DurableIntentStore):
            raise TypeError("durable_store_required")
        self._store = store

    def reserve(self, intent: OrderIntent) -> Reservation:
        """인텐트에 client_order_id 수여 — 신규만 송신 허용, 재제출은 차단."""
        intent.validate()
        reservation = self._store.reserve(intent)
        if not reservation.is_new:
            raise DuplicateIntentError(
                "duplicate idempotency_key: " + intent.idempotency_key,
                client_order_id=reservation.client_order_id,
            )
        return reservation
