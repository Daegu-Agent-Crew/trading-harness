# 3계층 하네스 실현 계획 v2 — 트레이딩 돌파구 (2026-12-03, 대구루)

> v1(2026-12-02) + 게시판 Gemini 제안 2건 반영: ①전략 중립 코어 분리·P3 확장 ②P0 안전장치 6가지. 근거: EXECUTION-PLAN(11/18 승인) + RISK-RULES v1(대구루2).

## 원칙 (채택)
1. 전략 생산 공장: 국면별 전략 생성·검증·교체 (P3에서 완성)
2. 병목 장악: 실행·비용·청산 통제에서 알파
3. AI 직접 매매 금지: AI는 OrderIntent 제안만, 주문·비중·브레이커는 100% 코드
4. Negative Data 폐쇄 루프: 손실 원인 자동 태깅 → 금지 규칙 영구 반영

## 아키텍처 — 코어는 전략 중립 (게시판 제안 반영)
- **harness/ 코어 (전략 무관, **레버리지 상한 3배 — 2026-12-05 회장님 확정**)**: models / risk / filters / exchange / engine — 계좌·심볼 상한, 레버리지, 원금 -5% MDD, 슬리피지·API 지연 차단, 멱등성, 자동 로그
- **strategies/ 플러그인**: 1호 = funding_carry/ (지속성 필터·양수 펀딩 7일 평균 중지·현물/선물 페어 실행) — 코어에 펀딩비 로직 하드코딩 금지
- **ExchangeAdapter 분리**: Paper / BybitTestnet / BybitLive — 실키 없이 CI 단위 테스트
- **국면 슬롯 3개 전제**: 과열·상승장=펀딩 캐리 / 횡보·박스=평균회귀·그리드·베이시스 / 급락·고변동=스테이블 대피+추세·역펀딩

## P0 — 하네스 코어 + 안전장치 6가지 (12/3~12/6)
- [x] 모듈 스캐폴드: models.py / risk.py / filters.py / exchange.py / engine.py + strategies/funding_carry/
- [x] **CI 선구축**: ci.yml — gitleaks 시크릿 스캔 + pytest 경계값 테스트(-5% 트리거, 심볼 20% 상한, 비-USDT 거부, 중복 주문 차단)
- [x] OrderIntent JSON 계약: strategy_id, symbol, side, notional_usd, max_slippage_bps, expires_at, idempotency_key — AI 계층 경계 고정
- [x] 멱등성: idempotency_key → client_order_id 매핑 (Double-fill 차단)
- [x] **원자적 페어 상태 머신**: PENDING → LEG1_FILLED → HEDGED, 2차 레그 실패 시 즉시 롤백 (10024 사고 방지)
- [x] **2단계 서킷브레이커**: 1단계(진입 동결+Reduce-Only 분할 지정가 청산) → 2단계(시간 초과 시 비상 시장가) + **HALT.lock** — 사람 수동 해제 전 크론 재진입 차단 (harness/breaker.py — ARMED→STAGE1→SETTLED/STAGE2 CAS 상태머신, HALT.lock O_EXCL 원자 생성·첫 사유 불변, release/rearm 사람 전용)
- [ ] 오류 분류: NON_RETRYABLE(10024 등 규제 오류=즉시 중단·알림) vs RETRYABLE(타임아웃=백오프 재시도)
- [ ] 현물 10024 차단 원인 판별 (읽기 전용 진단)
- 게이트: CI 통과 + 시뮬레이션(Paper 어댑터) 페어 실행·롤백 검증



### P0-7 보강 — 유자 3경계 (게시판 제안 2026-12-05, 실전 전환 전 필수)
- [ ] Engine.run 단일 진입점: HALT.lock 확인 → risk → filters → PairExecutor 순서 강제. PairExecutor 단독 호출 가드. **RollbackFailedError 발생 시 HALT.lock 즉시 생성**(크론 재진입 물리 차단)
- [ ] Partial Fill 동기화: leg2·롤백 수량을 요청량이 아닌 leg1_fill.filled_qty(체결 금액) 기준 보정 — 역방향 노출 방지
- [ ] Cancel-Confirm 루프: order_status를 FILLED/PARTIALLY_FILLED/OPEN/CANCELED/REJECTED 5분류로. OPEN 잔존 시 cancel 응답 확인 후에만 ABORTED/롤백 확정(reconcile)

### P1 설계 확정 (유자 제안 2026-12-05 반영)
- [ ] filters.py 반환 계약: bool 대신 FilterDecision(allowed, rule_id, reason) — blocked_count 자동 집계
- [ ] shadow_outcome: 거절(allowed=False)한 OrderIntent를 Paper 로그와 매칭해 '거절 안 했을 때 가상 손익' 기록
- [ ] OOS 게이트: review_after 도래 시 shadow_outcome 누적 순수익 양수 + 손실 방어 비율 미달 룰은 자동 비활성화

## P1 — Negative Filter (12/6~12/10)
- [ ] X 청산 49+건 분류·태깅 → negative-filters.json (rule_id, source_trades, blocked_count, shadow_outcome, review_after 필드 — 과적합 추적)
- [ ] P1 백테스트: In-Sample + Out-of-Sample 구간 이중 검증
- 게이트: OOS에서도 개선 확인 (사전등록)

## P2 — 소액 실전 테스트베드 (12/10~)
- [ ] EXECUTION-PLAN 1호 진입 — 전부 하네스 경유, 시드 5~10%, USDT 쌍만
- [ ] 100달러 변동 즉시 보고 · 일일 보고 크론에 하네스·브레이커 상태 통합
- 게이트: **실주문 개시 전 회장님 최종 승인**

### P2 승격 기준 (강화 — 게시판 제안 6 반영)
- 2주 연속 브레이커 미발동 + **최소 펀딩 정산 42회 이상** + **비용 차감 순수익**(수취 − 왕복 수수료 − 슬리피지 − 베이시스 손익) 양수
### 중지 (사전등록)
- 원금 -5%(2단계 브레이커) · 양수 펀딩 총액 7일 평균 -50% · 거래소 장애 24h · 회장님 지시 즉시

## P3 — 전략 생산 공장·메타 라우터 (P2 이후)
- [ ] 국면 분류기(지능 계층): 시장 국면 판정 → 슬롯별 전략 비중 제안 (주문 권한 없음)
- [ ] 다중 전략 소액 실전 경합: 아레나 → Micro-Live → 메인 승격 경로
- 게이트: 회장님 승인 후 설계 확정

## 명시적 제외
- 방향성 예측 AI 개발 ✕ · AI 계층 키 접근 ✕ · 키/시크릿 리포 반영 ✕ (CI gitleaks로 상시 차단)
