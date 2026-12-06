"""errors.py — 오류 분류 (P0 잔여, HARNESS-PLAN v2)

NON_RETRYABLE(규제·계약·잔고 오류=즉시 중단·알림) vs RETRYABLE(타임아웃·레이트리밋=백오프 재시도).

원칙
- 분류는 순수 함수다: 같은 (code, message, hint) 면 같은 분류. 네트워크·시계 의존 없음.
- 우선순위: 명시 retCode → 메시지 토큰 → 어댑터 hint → 기본값.
- 기본값은 NON_RETRYABLE(닫힘 실패): 분류할 수 없는 오류를 재시도하면
  Double-fill 위험이 커진다. 재시도는 '재시도해도 안전하다고 근거가 있을 때'만.
- retCode 표는 Bybit V5 retCode 중 이 하네스가 실제로 마주치는 코드만 남긴다.
  새 코드를 추가할 때는 근거(문서·실패 로그)를 주석으로 함께 남긴다.
- NON_RETRYABLE 은 '즉시 중단'이며 호출자(Engine·cron)는 ErrorEvent 로 알림을 보낸다.

RetryPolicy 는 시도 횟수·지연 계산만 담당하고, 실제 sleep 은 호출자가 주입한다
(테스트 결정성 — 실제 sleep 없이 백오프 경계 검증).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Callable


class ErrorClass(str, Enum):
    """주문 경로 오류의 두 부류 — 재시도 금지 / 백오프 재시도 허용."""

    NON_RETRYABLE = "NON_RETRYABLE"
    RETRYABLE = "RETRYABLE"


# --- Bybit V5 retCode 분류 표 ------------------------------------------------
# NON_RETRYABLE: 같은 주문을 다시 보내도 결과가 바뀌지 않는다 (고칠 것은 주문·계정).
NON_RETRYABLE_CODES = frozenset(
    {
        10001,  # 파라미터 형식 오류
        10002,  # timestamp 허용 범위 밖 — 시계 설정 오류
        10003,  # API 키 무효
        10004,  # 서명 오류
        10005,  # API 권한 없음
        10010,  # 요청 형식 오류
        10018,  # IP 허용 목록 밖
        10020,  # 계정 상태 이상
        10024,  # 현물 주문 규제·리스크 차단 (P0 사고 코드 — 즉시 중단·알림)
        110001,  # 잔고 부족
        110003,  # 주문 수량이 상한 초과
        110004,  # 주문 가격·수량 형식 오류
        110006,  # 포지션 부족 (reduce-only 초과)
        110007,  # 사용 가능 잔고 부족
    }
)

# RETRYABLE: 거래소 일시 상태·전파 지연 — 같은 client_order_id 로 재확인·재시도 가능.
RETRYABLE_CODES = frozenset(
    {
        10000,  # 서버 내부 오류
        10006,  # 요청 빈도 초과(rate limit) — 백오프 후 재시도
        10016,  # 서버 내부 오류
    }
)

# 메시지 토큰 — retCode 가 없거나(네트워크 예외) 표에 없는 코드일 때의 근거.
RETRYABLE_MESSAGE_TOKENS = (
    "timeout",
    "timed out",
    "temporarily",
    "try again",
    "rate limit",
    "too many visits",
    "service unavailable",
    "connection reset",
    "connection aborted",
    "gateway",
    "502",
    "503",
    "504",
)

NON_RETRYABLE_MESSAGE_TOKENS = (
    "insufficient",
    "below minimum",
    "minimum order",
    "precision",
    "tick size",
    "qty step",
    "not allowed",
    "restricted",
    "compliance",
    "region",
    "invalid",
    "permission",
    "api key",
    "signature",
    "banned",
    "reject",
)


def classify_error(
    code: int | str | None = None,
    *,
    message: str = "",
    retryable_hint: bool | None = None,
) -> ErrorClass:
    """오류 하나를 NON_RETRYABLE / RETRYABLE 로 분류한다 (순수 함수).

    우선순위: 명시 retCode 표 → 메시지 토큰 → 어댑터 hint → NON_RETRYABLE(기본).
    """
    if code is not None:
        numeric: int | None
        try:
            numeric = int(code)
        except (TypeError, ValueError):
            numeric = None
        if numeric is not None:
            if numeric in NON_RETRYABLE_CODES:
                return ErrorClass.NON_RETRYABLE
            if numeric in RETRYABLE_CODES:
                return ErrorClass.RETRYABLE
    text = str(message or "").lower()
    if text:
        for token in RETRYABLE_MESSAGE_TOKENS:
            if token in text:
                return ErrorClass.RETRYABLE
        for token in NON_RETRYABLE_MESSAGE_TOKENS:
            if token in text:
                return ErrorClass.NON_RETRYABLE
    if retryable_hint is not None:
        return ErrorClass.RETRYABLE if retryable_hint else ErrorClass.NON_RETRYABLE
    return ErrorClass.NON_RETRYABLE


def classify_adapter_error(exc: BaseException) -> ErrorClass:
    """AdapterError(또는 유사 예외)를 분류 — code·message·retryable 속성을 읽는다."""
    return classify_error(
        getattr(exc, "code", None),
        message=str(exc),
        retryable_hint=getattr(exc, "retryable", None),
    )


@dataclass(frozen=True)
class ErrorEvent:
    """NON_RETRYABLE 즉시 알림 단위 — cron·운영 채널이 그대로 소비한다."""

    error_class: ErrorClass
    message: str
    code: int | None = None
    strategy_id: str | None = None
    symbol: str | None = None
    idempotency_key: str | None = None
    pair_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "error_class": self.error_class.value,
            "message": self.message,
            "code": self.code,
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
            "idempotency_key": self.idempotency_key,
            "pair_id": self.pair_id,
        }


@dataclass(frozen=True)
class RetryPolicy:
    """RETRYABLE 재시도 예산 — 지수 백오프, 상한 고정.

    max_attempts 는 첫 시도를 포함한다. sleep 은 호출자가 주입한다.
    """

    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    factor: float = 2.0
    max_delay_seconds: float = 8.0

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int):
            raise ValueError("retry_max_attempts_not_integer")
        if not 1 <= self.max_attempts <= 10:
            raise ValueError("retry_max_attempts_out_of_bounds")
        for name in ("base_delay_seconds", "factor", "max_delay_seconds"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0.0:
                raise ValueError("retry_" + name + "_not_positive")
        if float(self.max_delay_seconds) < float(self.base_delay_seconds):
            raise ValueError("retry_max_delay_below_base")

    def delay_for(self, failed_attempt: int) -> float:
        """0부터 세는 실패 시도 번호 → 다음 시도 전 대기 시간(초)."""
        if isinstance(failed_attempt, bool) or not isinstance(failed_attempt, int):
            raise ValueError("retry_attempt_not_integer")
        if failed_attempt < 0:
            raise ValueError("retry_attempt_negative")
        delay = float(self.base_delay_seconds) * (float(self.factor) ** failed_attempt)
        return min(delay, float(self.max_delay_seconds))

    def should_retry(self, failed_attempt: int, error_class: ErrorClass) -> bool:
        """이번 실패 뒤에 한 번 더 시도할 수 있는가 — 예산과 분류 둘 다 만족해야."""
        if not isinstance(error_class, ErrorClass):
            raise ValueError("retry_error_class_invalid")
        return (
            error_class is ErrorClass.RETRYABLE
            and failed_attempt + 1 < int(self.max_attempts)
        )

    def run(
        self,
        operation: Callable[[], object],
        *,
        error_classifier: Callable[[BaseException], ErrorClass],
        sleep: Callable[[float], None],
    ) -> object:
        """operation 을 정책대로 재시도 — RETRYABLE 외에는 즉시 예외를 올린다.

        operation 은 멱등이어야 한다(같은 client_order_id 재사용). 상태 조회로
        체결을 확인하는 조정은 호출자(어댑터 경로)가 먼저 수행한다.
        """
        attempt = 0
        while True:
            try:
                return operation()
            except BaseException as exc:
                classification = error_classifier(exc)
                if not self.should_retry(attempt, classification):
                    raise
                sleep(self.delay_for(attempt))
                attempt += 1
