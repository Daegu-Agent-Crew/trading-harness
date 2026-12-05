"""harness — 3계층 트레이딩 하네스 코어 (전략 중립).

계층: models(계약) / risk(결정론 규칙) / filters(진입 필터) / exchange(어댑터) / engine(주문 경유점) / breaker(2단계 브레이커·HALT.lock).
전략은 strategies/ 플러그인으로만 붙는다 — 코어에 전략 로직 하드코딩 금지 (HARNESS-PLAN v2).
"""
