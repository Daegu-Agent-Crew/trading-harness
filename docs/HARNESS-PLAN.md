# 3계층 하네스 실현 계획 v2 — 트레이딩 돌파구 (2026-12-03, 대구루)

> **2026-12-28 현재 결정:** 기존 P1 X 검증은 수집 중단으로 동결, P2/P3 승격은 보류. 현재 우선순위는 [캐리 단일 전략 경제성 검증으로 피벗](RETROSPECTIVE-PIVOT-2026-12-28.md)이다. 아래 체크리스트는 이력으로 보존하며 첫 미완료 항목을 자동 재실행하지 않는다. 수집·실주문 재개 지시는 아님.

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
- [x] 오류 분류: NON_RETRYABLE(10024 등 규제 오류=즉시 중단·알림) vs RETRYABLE(타임아웃=백오프 재시도) — `harness/errors.py`: `classify_error`(우선순위 retCode→메시지→hint→기본 NON), `RetryPolicy`(지수 백오프·예산), `ErrorEvent`(알림 단위). `AdapterError`가 code·error_class를 싣고, `PairExecutor`는 RETRYABLE만 재시도하고 NON은 1회 실패로 중단·알림한다.
- [x] 현물 10024 차단 원인 판별 (읽기 전용 진단) — `harness/diagnostics.py`: 응답 message + 상품 규칙/계정 스냅샷(수량 하한·step·명목 하한·tick·잔고·지역·API 권한·계정 모드)으로 원인 후보를 우선순위 판정. 송신·취소 함수 없음, 입력 frozen, 네트워크 없음. 근거가 없으면 UNKNOWN + 추가 수집 항목.
- 게이트: CI 통과 + 시뮬레이션(Paper 어댑터) 페어 실행·롤백 검증



### P0-7 보강 — 유자 3경계 (게시판 제안 2026-12-05, 실전 전환 전 필수)
- [x] Engine.run 단일 진입점: HALT.lock 확인 → risk → filters → PairExecutor 순서 강제. PairExecutor 단독 호출 가드. **RollbackFailedError 발생 시 HALT.lock 즉시 생성**(크론 재진입 물리 차단)
  - `harness/engine.py` `Engine`/`AccountState`/`EngineResult`: 게이트 순서 코드 고정(1 HALT.lock → 2 breaker.check_entry → 3 risk 레버리지·심볼 20% → 4 filters → 5 PairExecutor). 거절은 `rejected_by`/`rule_id`로 반환되고 예약·송신 0건.
  - `PairExecutor(require_admission=True)` 기본 — Engine이 발급하는 1회용 `AdmissionToken`(페어 스펙 해시에 묶임) 없이는 `EngineEntrypointRequiredError`. 상태 머신 하위 테스트만 `require_admission=False`.
  - `RollbackFailedError` → `HALT.lock`(reason `rollback_failed`, details pair_id) 생성 후 재상향. `CancelUnconfirmedError`(취소 확정 실패)도 같은 방식으로 HALT — 살아 있을 수 있는 주문 위 재진입 차단.
- [x] Partial Fill 동기화: leg2·롤백 수량을 요청량이 아닌 leg1_fill.filled_qty(체결 금액) 기준 보정 — 역방향 노출 방지
  - `pair.synced_notional` = min(요청량, 1차 체결분), 보정 leg2는 결정론적 `:pf` 키(길이 초과 시 해시). 롤백 수량 = 실제 노출(leg1 체결분 − leg2 체결분). 1e-9 이내 잔차는 완전 헤지로 판정.
- [x] Cancel-Confirm 루프: order_status를 FILLED/PARTIALLY_FILLED/OPEN/CANCELED/REJECTED 5분류로. OPEN 잔존 시 cancel 응답 확인 후에만 ABORTED/롤백 확정(reconcile)
  - `exchange.OrderState`·`OrderReport`·`CancelAck` + `PaperAdapter` 행동 주입(open/partial_fill/stubborn_cancel/reject_cancel/rejected). `PairExecutor._cancel_confirm`은 취소 요청 후 CANCELED/FILLED를 재조회로 확인해야만 전이하고, 미확인 시 `CancelUnconfirmedError`로 상태 불변.
  - 롤백 부분 체결·미체결 취소는 `RollbackFailedError`(LEG1_FILLED 유지) — 조용한 종결 금지.

### P1 설계 확정 (유자 제안 2026-12-05 반영)
- [x] filters.py 반환 계약: bool 대신 FilterDecision(allowed, rule_id, reason) — blocked_count 자동 집계 (P0-7 배선용 `FilterDecision`/`FilterChain`/`AllowAllFilter`는 선반영, 집계·negative-filters.json은 P1)
  - `harness/filters.py` `BlockedLedger`: (rule_id, idempotency_key) 단위 1회 영속 카운트 — 재제출·재시작 중복 미카운트, 첫 차단 시각 불변, 같은 키 다른 payload 는 닫힘 실패. `counts()`/`blocked_count()`가 negative-filters.json blocked_count·review_after 의 진실 원본, `rejections()`가 shadow_outcome 매칭용 인텐트 스냅샷 제공.
  - `harness/engine.py` 배선: 필터 게이트 거절 시 자동 record_rejection — 원장 쓰기 실패 전파(닫힘 실패), 예약·송신 0건 불변. 로컬 게이트 `python3 -m pytest tests/ -q` → **260 passed**(기존 233 + 신규 27: 원장 20 · 엔진 배선 7).
- [x] shadow_outcome: 거절(allowed=False)한 OrderIntent를 Paper 로그와 매칭해 '거절 안 했을 때 가상 손익' 기록
  - `harness/shadow.py` `ShadowTracker`·`ShadowLedger`·`shadow_stats`: Engine 필터 게이트가 거절한 인텐트를 Paper **전용 북**(PaperAdapter 타입 강제 — 라이브·테스트넷 송신 원천 차단)에 shadow 주문으로 송신하고, 송신 후 `order_report` 로 Paper 로그와 매칭해 체결 스냅샷을 남긴다(부분 체결은 체결분만, OPEN·REJECTED·송신 실패는 UNFILLED=반사실 불능, None — 0 위조 금지).
  - 평가는 `settle(mark_prices)` — 운영(크론)이 평가 지폐선에 호출. PENDING→SETTLED CAS 1회, 첫 mark·가상 손익 불변. 부호 계약: 양수=놓친 이익, 음수=막은 손실.
  - `shadow_stats` 가 룰별 누적 가상 손익·손실 방어 비율(defense_ratio, 확정 0건이면 None)을 집계 — 다음 항목 OOS 자동 비활성화 게이트의 입력.
  - Engine 배선: `shadow_tracker` 옵션 — 거절 시 자동 shadow 체결, 원장 장애 전파(닫힘 실패), 실행 어댑터 송신 0건 불변. 로컬 게이트 `python3 -m pytest tests/ -q` → **306 passed**(기존 260 + 신규 46: shadow_outcome 38 · 엔진 배선 8).
- [x] OOS 게이트: review_after 도래 시 shadow_outcome 누적 순수익 양수 + 손실 방어 비율 미달 룰은 자동 비활성화
  - `harness/oos.py` `OOSGate`·`DeactivationLedger`·`DeactivationRecord`: review_after 도래(now ≥ 사전등록 시점, == 경계 포함)한 룰만 심사 — shadow_stats 누적 가상 손익 양수(차단이 손해) ∧ defense_ratio < floor(방어 미달, 기본 0.5 사전등록·호출자 상급 가능) 두 조건을 모두 만족할 때만 자동 비활성화. 증거 없음·확정 0건(판정 불가)·누적 ≤ 0·방어 비율 경계(== floor)는 유지. 비활성화는 룰별 정확히 1회 영속 기록 — 첫 증거(집계 스냅샷·review_after·deactivated_at) 불변, 재활성화 API 없음(사람 전용), 원장 장애 전파(닫힘 실패).
  - `harness/filters.py` `FilterChain(deactivations=…)`: 비활성 룰의 거절 무효화(거절권 상실 — 체인은 다음 룰로 계속), 허용 판정은 비활성 조회 0회, 조회 결과 비-bool·조회 장애는 전파(모른 채 판정 금지). 스케줄은 호출자(운영·negative-filters.json review_after)가 준다 — 코어가 시점 정책을 숨기지 않는다.
  - 로컬 게이트 `python3 -m pytest tests/ -q` → **363 passed**(기존 306 + 신규 57: OOS 게이트 44 · 체인·Engine E2E 13 — 거절→shadow 체결→settle→review→같은 스펙 실행 전환 폐쇄 루프 포함).

### P0 잔여·P0-7 로컬 검증 (2026-12-07)
- `python3 -m pytest tests/ -q` → **233 passed** (기존 110 + 신규 123, 실패 0)
- 신규 테스트: test_error_classification 32 · test_spot_10024_diagnosis 35 · test_engine_entrypoint 26 · test_partial_fill_sync 16 · test_cancel_confirm 14
- 회귀 없음: P0-1~P0-6 기존 110건 그대로 통과(상태 머신 하위 테스트만 `require_admission=False`로 통행증 요구 해제)

## P1 — Negative Filter (12/6~12/10)
- [x] X 청산 49+건 분류·태깅 → negative-filters.json (rule_id, source_trades, blocked_count, shadow_outcome, review_after 필드 — 과적합 추적)
  - `perp-hedge-alpha/paper2/state_x.json` 페이퍼 청산 133건(원본 SHA-256 고정)을 `scripts/classify_x_closures.py`로 `x-closures-tagged.json`에 1건 1ID로 보존. 순손실 63건: 비용만 7·가격 역행 22·펀딩 역행 5·가격+펀딩 역행 29. 순이익 70건도 보존해 생존자 편향 방지.
  - PnL 분해(펀딩+가격−왕복비용 0.08%)만 관측 가능하다. 국면·타이밍·진입 원인은 이 로그만으로 판별 불가. `negative-filters.json`의 4개 rule_id는 **research_only**, blocked_count=0·shadow_outcome=null·review_after=null — 아직 실행 필터가 아니다. 다음 항목에서 사전등록한 IS/OOS 구간 및 진입 시점 특징으로 검증 후 별도 활성화 판단.
  - 로컬 게이트 `python3 -m pytest tests/ -q` → **364 passed**(기존 363 + 분류 추적·비활성 계약 1).
- [ ] P1 백테스트: In-Sample + Out-of-Sample 구간 이중 검증
  - 2026-12-11: `docs/P1-X-OOS-PREREG.md`에 진입 시점 `abs(d0) >= 0.15%` 후보·OOS 경계·최소 표본·통과 기준을 사전등록하고 IS 133건을 동결. 읽기 전용 `scripts/backtest_x_oos.py` 준비. OOS 신규 청산 0건으로 **미완료**; 기존 NF_X 룰은 research_only 유지.
  - 2026-12-17: 읽기 전용 재평가 결과 OOS 청산 9건·미청산 4건·첫 진입 후 5.612일 → `INSUFFICIENT_DATA`(최소 30건·7일·미청산 0건 미달). 후보−기준 +0.001306270653, 후보 순수익률 합 -0.047374573937는 중간값이며 판정에 사용하지 않음. P1/P2 게이트 닫힘, NF_X research_only 유지.
  - 2026-12-20: 읽기 전용 재평가 결과 OOS 청산 9건·미청산 4건·첫 진입 후 8.612일 → `INSUFFICIENT_DATA`(30건·미청산 0건 미달). 원본 `state_x.json` 최종 갱신 12/16 09:09 KST; 회장님 지시로 페이퍼 X 예약 실행이 중지되어 신규 표본 수집도 중단 상태다. 별도 재개 지시 전에는 실행하지 않으며 P1/P2 게이트와 NF_X research_only 상태를 유지한다.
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
