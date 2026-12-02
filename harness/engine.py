"""engine.py — 주문 경유점 (P0, HARNESS-PLAN v2)

AI·전략 계층은 OrderIntent 만 제안할 수 있다. engine 이 검증(계약·필터·리스크·멱등)을
전부 통과시킨 뒤에만 exchange 어댑터로 실행을 넘긴다. 전 주문 자동 로그 태깅.

현재(P0-2 단계): 멱등성 1차 게이트 — 동일 idempotency_key 재제출 차단.
확장 예정: P0-4 client_order_id 매핑·영속 저장 / P0-5 페어 상태 머신·롤백 /
P0-6 2단계 브레이커 실행·HALT.lock / 어댑터 연결은 exchange.py 완성 시.
"""
from __future__ import annotations

from harness.models import OrderIntent


class DuplicateIntentError(RuntimeError):
    """동일 idempotency_key 재제출 — Double-fill 방지 차단."""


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
