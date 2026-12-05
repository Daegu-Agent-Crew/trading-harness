"""risk.py — 결정론적 리스크 게이트 (P0, HARNESS-PLAN v2)

원칙: 모든 판정은 순수 함수 — 같은 입력이면 같은 판정. 네트워크·시계·난수 의존 금지.
상수는 RISK-RULES v1(대구루2)·HARNESS-PLAN v2 기준이며 상향은 회장님 승인 후에만.

- 심볼당 비중 상한 20% (equity 대비 기존 노출 + 신규 주문)
- 원금 -5% 도달 -> 서킷브레이커 트리거 (1단계: 진입 동결 + Reduce-Only 분할 지정가,
  2단계: 시간 초과 시 비상 시장가 + HALT.lock — 상태 추적·실행은 breaker.py, P0-6 완료)
- 레버리지 상한 3배
"""
from __future__ import annotations

import math

SYMBOL_WEIGHT_CAP = 0.20
DRAWDOWN_TRIGGER = -0.05
MAX_LEVERAGE = 3.0


def _finite(value: float, name: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("risk_input_not_finite:" + name)
    return number


def symbol_weight_violation(
    new_notional_usd: float,
    current_exposure_usd: float,
    equity_usd: float,
    cap: float = SYMBOL_WEIGHT_CAP,
) -> bool:
    """심볼 비중 상한 위반 여부. 경계 포함 — 정확히 cap 이면 허용(False), 초과만 위반."""
    addition = _finite(new_notional_usd, "new_notional_usd")
    exposure = _finite(current_exposure_usd, "current_exposure_usd")
    equity = _finite(equity_usd, "equity_usd")
    cap_value = _finite(cap, "cap")
    if equity <= 0.0:
        raise ValueError("risk_input_not_positive:equity_usd")
    if addition < 0.0 or exposure < 0.0:
        raise ValueError("risk_input_negative")
    if not 0.0 < cap_value <= 1.0:
        raise ValueError("risk_cap_out_of_range")
    return (exposure + addition) / equity > cap_value


def drawdown_triggered(
    equity_usd: float,
    initial_capital_usd: float,
    trigger: float = DRAWDOWN_TRIGGER,
) -> bool:
    """원금 -5% 도달 판정 (서킷브레이커 트리거). 경계 포함 — 정확히 -5% 면 True.

    equity 0 이하는 전멸로 간주해 즉시 True — 판단이 애매하면 안전 방향으로 트리거.
    """
    equity = _finite(equity_usd, "equity_usd")
    initial = _finite(initial_capital_usd, "initial_capital_usd")
    trigger_value = _finite(trigger, "trigger")
    if initial <= 0.0:
        raise ValueError("risk_input_not_positive:initial_capital_usd")
    if equity <= 0.0:
        return True
    return (equity / initial - 1.0) <= trigger_value


def leverage_violation(leverage: float, cap: float = MAX_LEVERAGE) -> bool:
    """레버리지 상한 위반 여부. 경계 포함 — 정확히 cap 이면 허용."""
    lev = _finite(leverage, "leverage")
    cap_value = _finite(cap, "cap")
    if lev <= 0.0 or cap_value <= 0.0:
        raise ValueError("risk_input_not_positive")
    return lev > cap_value
