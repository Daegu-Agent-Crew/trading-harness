# proper_barrier — 2호 전략 플러그인 (Proper Betting × 대칭 장벽 이진화)

> 계보: Gu et al. (2026) *When do prophets profit in prediction markets?* (`arXiv:2607.06166`)
> 코어(`harness/`) 수정 없이 `strategies/` 플러그인 경계 안에서 `OrderIntent` JSON 계약만 반환한다.

## 핵심 아이디어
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

## 기본 파라미터 (Bybit Perp VIP 0 기준)
- 심볼: `BTCUSDT`, `ETHUSDT` (USDT 쌍 전용)
- 대칭 장벽: `±2.0%` (`barrier_pct = 0.02`)
- 왕복 수수료: `11 bps` (Taker 5.5 bps × 2; Maker 활용 시 절감)
- 예상 슬리피지: `10 bps`
- 예상 펀딩비: `3 bps` (8시간 정산 × 3회 기준)
- 안전마진: `1.2x` → 총 마찰 `24 bps` 기준 최소 요구 확률 우위 `|p - q| > 0.072` (`7.2%p`, 즉 승률 57.2% 이상)
- 최대 포지션 상한: `max_notional_usd` 캡 적용 (코어 `risk.py` / `breaker.py` 2중 통제)
