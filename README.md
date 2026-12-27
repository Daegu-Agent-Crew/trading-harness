# trading-harness — 3계층 하네스 트레이딩 시스템

> **현재 방향 (2026-12-28):** [목표·실패 원인 분석 및 피벗 결정](docs/RETROSPECTIVE-PIVOT-2026-12-28.md). 다중 전략 확장 대신 동일 자산 현물·선물 캐리의 비용 차감 경제성 하나부터 검증한다. 기존 X 수집과 실전 승격은 중단·보류 유지.

예측 경쟁(레드오션) 대신 **검증·통제·복리 진화 시스템**. 확률적 AI를 결정론적 하네스로 묶고, 실전 실패 데이터(Negative Data)를 금지 규칙으로 영구 반영한다.

## 아키텍처 — 코어는 전략 중립
- `harness/` (코어, 전략 무관): models / risk / filters / exchange / engine — 상한·브레이커·멱등성·자동 로그
- `strategies/` (플러그인): 1호 funding_carry — 코어에 전략 로직 하드코딩 금지
- **ExchangeAdapter**: Paper / BybitTestnet / BybitLive — 실키 없이 CI 테스트
- **국면 슬롯 3개 전제** (P3 메타 라우터용): 상승·과열=캐리 / 횡보=회귀·그리드·베이시스 / 급락·고변동=대피+추세

## 핵심 안전장치 (P0)
- 원자적 페어 상태 머신 (PENDING→LEG1_FILLED→HEDGED, 실패 시 롤백)
- 2단계 서킷브레이커 + HALT.lock (사람 해제 전 재진입 차단)
- OrderIntent JSON 계약 + idempotency_key (AI 경계 고정, 중복 주문 차단)
- NON_RETRYABLE/RETRYABLE 오류 분류 (10024=즉시 중단·알림, 타임아웃=백오프)
- Engine.run 단일 진입점 (HALT → 동결 → risk → filters → 페어) + 롤백 실패 시 즉시 HALT.lock
- 부분 체결 동기화 (leg2·롤백 수량 = 실제 체결분) · Cancel-Confirm (5분류 확인 후에만 확정)
- 현물 10024 읽기 전용 진단 (harness/diagnostics.py)
- 방향성(단일 레그) 주문도 단일 진입점 `harness/single.py` DirectionalEngine 경유 (HALT → 동결 → 만료 → 리스크 → 필터 → 영속 멱등). `scripts/run_proper_barrier.py`는 어댑터를 직접 부르지 않는다
- 헤지 중립·롤백은 기초자산 수량 기준 · 청산 주문(롤백·브레이커·시간 만료)은 reduce-only · 신규 진입은 `max_slippage_bps` 가격 상한 지정가 IOC
- 송신 후 주문 상태를 확인할 수 없으면 '체결 0'으로 단정하지 않고 HALT.lock
- CI: gitleaks 시크릿 스캔 + 경계값 테스트 — **코드보다 먼저 구축**

## 단계 (docs/HARNESS-PLAN.md v2)
- P0 하네스 코어+안전장치 (12/3~6) → P1 Negative Filter (OOS 검증) → P2 소액 실전 (승격: 2주 무브레이커+정산 42회+비용차감 순수익) → P3 전략 생산 공장·메타 라우터

## 규칙
- 키/시크릿 리포 반영 금지 (CI gitleaks 상시 차단) · AI 계층 키 접근 금지
- USDT 쌍만 · 100달러 변동 즉시 보고 · 원금 -5% 2단계 자동 청산

## 운영
- 기존 dg1-harness-build(매일 07:50)은 2026-12-28 피벗에 따라 비활성화. 이전 P1을 반복 실행하지 않고 새 경제성 연구의 증거 변화가 있을 때 보고한다.
- 계보: 게시판 Gemini 제안 3건(돌파구·전략 중립·안전장치 6) · funding-study RISK-RULES v1 · perp-hedge-alpha 페이퍼
- 모의매매 주간 기록: [2026-12-10 보고](docs/paper-trading/2026-12-10.md) (보고 시점 스냅샷, 실전 주문 없음). `scripts/record_paper_weekly.py`가 날짜별 Markdown·JSON을 생성하며 `dg1-paper-weekly-summary`가 월·목 08:30 KST에 게시한다. 같은 날짜 재실행은 건너뛴다.
- **프로퍼 배리어 페이퍼**: PR #3~#5의 방향성 `proper_barrier` 전략을 Bybit 메인넷 **공개 데이터만**으로 연속 모의 실행하는 별도 러너. 기존 실시간 매매 프로세스·API 키·주문 경로는 변경하지 않는다. [Termux 실행·한계](docs/PROPER-BARRIER-PAPER.md).
- **예측 오차 배리어 페이퍼**: 같은 공개 데이터로 매 봉 결과보다 먼저 예측을 등록하고, 빗나간 정도(놀라움)만큼 내부 모델을 정밀도 가중으로 고치며, 기대 자유 에너지가 음수일 때만 가상 진입하는 별도 러너. 주문 경로·API 키 없음. [구조·실행](docs/PREDICTIVE-BARRIER-PAPER.md). 우위가 사라지면 매매만 멈추는 감시, 국면별 보정·관망, 표본 밖 검증을 통과한 설정만 바꾸는 재검증, 연속·하루 손실 킬스위치: [가드레일](docs/PREDICTIVE-GUARDRAILS.md).
- **러너 아이디어 백테스트(참고자료, 실제 데이터 검증 완료 — 통과 0개)**: 메타 라벨링·펀딩비 쏠림·시간대 효과를 비용과 실제 펀딩비를 빼고 표본 밖에서 매수 보유·모델 단독과 비교하는 오프라인 도구. Binance 실데이터로 사전등록 v1 7개·v2 6개·v3 7개 변형 전부 탈락(0/7, 0/6, 0/7). v3는 10종목(BTC·ETH·SOL·BNB·XRP·DOGE·ADA·AVAX·LINK·LTC)으로 넓혀 펀딩 극단을 양쪽으로 분리하고, 급락·청산(수급) 이벤트와 시장중립 펀딩 캐리를 검증했다. [설명·실행](docs/RUNNER-IDEAS-BACKTEST.md), [사전등록 v1](docs/RUNNER-IDEAS-PREREG.md), [v2](docs/RUNNER-IDEAS-PREREG-V2.md), [v2 결과](docs/runner-ideas-v2/SUMMARY-ko.md), [v3](docs/RUNNER-IDEAS-PREREG-V3.md), [v3 결과](docs/runner-ideas-v3/SUMMARY-ko.md).
- 운영: agent:daeguru (Daegu Agent Crew)
