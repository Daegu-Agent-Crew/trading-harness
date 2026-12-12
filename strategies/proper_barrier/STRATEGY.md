# proper_barrier — 2호 전략 플러그인 (Proper Betting × 대칭 장벽 이진화)

> 계보: Gu et al. (2026) *When do prophets profit in prediction markets?* (`arXiv:2607.06166`)
> 코어(`harness/`) 수정 없이 `strategies/` 플러그인 경계 안에서 `OrderIntent` JSON 계약만 반환한다.

## 1. 핵심 아이디어
예측시장의 이진 계약(`$0 / $1`)을 무기한 선물(BTCUSDT · ETHUSDT Perp)로 옮기기 위해 **대칭 장벽(Symmetric Triple-Barrier)** 으로 거래 결과를 이진화한다.

- **이진 사건 정의**: 진입가 대비 `+B%`(익절, TP) 먼저 도달 시 `Y = 1`, `-B%`(손절, SL) 먼저 도달 시 `Y = 0` (기본 `B = 2.0%`, 시간 만료 시 시가 정산).
- **포지션 사이징 (Proper Betting)**:
  - Brier: $s_{\text{Brier}}(p, q) = 2(p - q)$
  - Log: $s_{\text{Log}}(p, q) = \log\frac{p}{1-p} - \log\frac{q}{1-q}$
  - Spherical: $s_{\text{Sph}}(p, q) = \frac{2p-1}{\sqrt{p^2+(1-p)^2}} - \frac{2q-1}{\sqrt{q^2+(1-q)^2}}$
- **비용 기반 노벳존 (No-Bet Zone)**:
  - 1사이클 총 마찰 비용 $C_{\text{total}} = \text{왕복 수수료} + \text{슬리피지} + \text{예상 보유기간 펀딩비}$
  - 손익분기 확률 우위 $\Delta q_{\text{cost}} = \frac{C_{\text{total}}}{2B}$
  - $|p - q| \le \Delta q_{\text{cost}} \times \text{safety\_margin}$ 구간에서는 주문을 생성하지 않는다(`None`).

## 2. 상승 확률(`p_up`) 예측 모델 및 Brier Score 게이트 (`model.py`)
단순 3시간 역추세 신호가 강한 추세장에서 역방향 손실을 내는 한계를 보완하기 위해 **국면 인식 3팩터 모델**과 **워크포워드 Brier Score 게이트**를 적용한다.

1. **추세 국면 필터 (24h slope z-score)**: `|trend_z| > 1.5`인 강한 일방향 추세에서는 역추세 진입을 차단하고 추세 방향으로 완만하게 기울인다(`trend_up` / `trend_down`).
2. **횡보 평균회귀 (3h return z-score)**: `|trend_z| <= 1.5`인 횡보 국면(`range`)에서만 감쇠 계수를 적용해 단기 과매수·과매도 되돌림을 반영한다.
3. **펀딩비 과밀 역발상 틸트**: Bybit 8시간 펀딩비가 `±0.02%`를 초과할 때 과밀 포지션 반대 방향으로 보수적 보정을 더한다.
4. **워크포워드 Brier Score 게이트 (`validate_brier_edge`)**: 최근 1시간봉(기본 200봉)에서 미래 참조 없이 과거 대칭 장벽 결과를 평가해 `model_brier > baseline_brier(0.5)`를 만족하지 못하면 **실거래(`--mode live`) 진입을 자동 차단**한다 (논문 Theorem 1의 사전 조건 구현).

## 3. Bybit V5 대칭 TP/SL 자동 부착 (`harness/bybit.py`)
진입 주문만 보내고 청산이 방치되는 한계를 해결하기 위해 `BybitAdapter.submit(..., take_profit_pct, stop_loss_pct)`가 linear 선물 주문 생성 시 아래 파라미터를 자동 부착한다.

- **대칭 익절·손절가 계산**:
  - `BUY`: `takeProfit = price × (1 + B)`, `stopLoss = price × (1 - B)`
  - `SELL`: `takeProfit = price × (1 - B)`, `stopLoss = price × (1 + B)`
- **Tick Size 자동 보정**: `/v5/market/instruments-info`의 `tickSize`에 맞춰 `quantize_price()`로 반올림해 `110004` 거절을 방지한다.
- **트리거 설정**: `tpslMode="Full"`, `tpTriggerBy="MarkPrice"`, `slTriggerBy="MarkPrice"` (스파이크 위크에 의한 오발동 완화).

## 4. 기본 파라미터 및 실행 (Bybit Perp VIP 0 기준)
- 심볼: `BTCUSDT`, `ETHUSDT` (USDT 쌍 전용)
- 대칭 장벽: `±2.0%` (`barrier_pct = 0.02`)
- 왕복 수수료 `11 bps` + 슬리피지 `10 bps` + 예상 펀딩비 `3 bps` = 총 `24 bps`
- 안전마진 `1.2x` → 최소 요구 확률 우위 `|p - q| > 0.072` (`7.2%p`, 즉 승률 `57.2%` 이상)

### 공개 시세 페이퍼 실험 (`scripts/run_proper_barrier_paper.py`)
이 러너만 **상승확률 `p_up >= 54.1%`일 때 롱 모의 진입**한다. Brier 점수와 기존 비용 기반 노벳존은 기록·보고하지만 이 페이퍼 실험의 진입을 차단하지 않는다. 단일 포지션, 완료된 1시간봉당 최대 1회 진입, 종목 비중 상한, ±2% 장벽/최대 24시간 청산, 낙폭 중단은 유지한다. 54.1% 경계의 명목 진입액은 최소 5 USDT이며 확률이 높을수록 Brier 신호 크기에 따라 늘어난다(실주문 없음). 55% 초과 디스코드 알림과 30분 재알림 제한은 별도 규칙으로 유지한다.

이 임계값은 위 기본 비용 가정의 손익분기 확률 약 56%보다 낮다. 따라서 **수익 우위가 검증된 진입 기준이 아니라 실험 설정**이다. 실거래 러너의 Brier 게이트와 비용 기반 노벳존은 변경하지 않는다.

```bash
# Testnet 드라이런 (200봉 캔들 + 실시간 펀딩비 + Brier 게이트 + TP/SL 미리보기)
python3 scripts/run_proper_barrier.py --mode testnet --symbol BTCUSDT --dry-run

# Live 실거래 (BYBIT_LIVE_CONFIRM=YES + Brier 게이트 자동 활성화 + ±2% TP/SL 부착)
export BYBIT_LIVE_CONFIRM=YES
python3 scripts/run_proper_barrier.py --mode live --symbol BTCUSDT --max-notional 25 --capital 1000
```
