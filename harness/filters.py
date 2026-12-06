"""filters.py — 진입 필터 (P0-7 배선 · P1 확장)

P0-7 Engine.run 단계의 필터 게이트 계약만 먼저 고정한다:
    decide(intent) -> FilterDecision(allowed, rule_id, reason)
bool 반환이 아니라 사유 코드를 남기는 계약이다 — 거절은 자동 태깅되고,
P1 에서 blocked_count·shadow_outcome 집계가 이 위에 얹힌다(현재 미구현).

- RISK-RULES v1 구조 필터 + negative-filters.json 경험 필터는 P1 범위.
- 전략 고유 필터는 strategies/ 플러그인 소속 (코어 무관 유지).
- 기본값 AllowAllFilter 는 '필터 없음'을 명시하는 구현이며, Engine 은 이 게이트를
  건너뛰지 않는다(순서 강제 대상).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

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
    """필터 순차 적용 — 첫 거절에서 멈춘다(뒤 필터는 호출되지 않는다)."""

    def __init__(self, rules: tuple[EntryFilter, ...] | list[EntryFilter] = ()) -> None:
        for rule in rules:
            if not hasattr(rule, "decide"):
                raise TypeError("entry_filter_required")
        self._rules: list[EntryFilter] = list(rules)

    def __len__(self) -> int:
        return len(self._rules)

    def decide(self, intent: OrderIntent) -> FilterDecision:
        for rule in self._rules:
            decision = rule.decide(intent)
            if not isinstance(decision, FilterDecision):
                raise TypeError("filter_decision_required")
            if not decision.allowed:
                return decision
        return FilterDecision(True, ALLOW_RULE_ID, "")
