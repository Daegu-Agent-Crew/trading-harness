"""models.py — 데이터 계약 (P0)
OrderIntent: strategy_id, symbol, side, notional_usd, max_slippage_bps, expires_at, idempotency_key
PairState: PENDING -> LEG1_FILLED -> HEDGED (원자적 페어 상태 머신)
구현은 dg1-harness-build 크론이 HARNESS-PLAN 순서대로 (게시판 Gemini 안전장치 제안 반영).
"""
