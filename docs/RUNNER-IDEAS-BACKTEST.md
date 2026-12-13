# 러너 아이디어 2·3·4 백테스트 — 참고자료

> **상태: 실제 데이터로 검증 완료 — 7개 변형 전부 탈락, 통과 0개 (2026-12-14).** Binance USD-M 선물 월별 공개 아카이브(`data.binance.vision`, SHA-256 검증)로 2021-01 ~ 2026-11 BTCUSDT·ETHUSDT 1시간봉·펀딩비를 받아 실제로 돌린 결과, 사전등록 기준(거래 100건 이상·거래당 평균 순수익 > 0·단측 p < 0.0071·BTC와 ETH 각각 플러스·표본 밖 연도의 60% 이상 플러스)을 넘은 변형이 하나도 없었다. 어떤 변형도 왕복 비용 21bp를 넘는 비용 전 총엣지를 만들지 못했다. 3b(모델+쏠림 회피)만 순수익 +5.38bp였으나 t=0.36, ETH −0.54bp로 유의성·양심볼 조건에서 탈락했다. 결과는 [report.md](runner-ideas/report.md)·[SUMMARY-ko.md](runner-ideas/SUMMARY-ko.md)·[report.json](runner-ideas/report.json)에 아카이브했고, 결과를 본 뒤 임계값·시간대·특징은 바꾸지 않았다(바꾸면 그건 증거가 아니라 새 가설이다). 실행 로그와 원본 CSV(`data/history/`)는 git에 올리지 않았다.

예측 러너(`scripts/run_predictive_barrier_paper.py`)에 붙일 수 있는 세 아이디어가 **수수료·슬리피지·펀딩비를 빼고도, 학습에 쓰지 않은 구간에서** 돈을 버는지 확인하는 오프라인 연구 도구다. 실주문·API 키·계좌와 무관하다. 규칙과 통과 기준은 [RUNNER-IDEAS-PREREG.md](RUNNER-IDEAS-PREREG.md)에 미리 고정했다. 1차 결과 뒤에 따로 사전등록한 2차 실행(6개 변형, 통과 0개)은 문서 끝 "2차 사전등록(v2)" 절에 있다.

## 파일

| 파일 | 하는 일 |
|---|---|
| `scripts/fetch_history.py` | BTCUSDT·ETHUSDT 1시간봉과 실제 정산된 펀딩비를 CSV로 받는다. Bybit v5 공개 API(`--source bybit`) 또는 Binance 월별 공개 아카이브(기본값, SHA-256 체크섬 확인). |
| `strategies/proper_barrier/idea_backtest.py` | 순수 계산 모듈. 체결·비용·펀딩 계산, 모델 재생, 특징, 각 아이디어의 진입 신호, 통계. 네트워크·파일·시계 없음. |
| `scripts/backtest_runner_ideas.py` | CSV를 읽어 모든 전략을 돌리고 표본 밖 결과와 판정을 `report.md`·`report.json`으로 쓴다. `--synthetic`은 배관 점검용. |
| `tests/test_runner_idea_backtest.py` | 펀딩 부호, 장벽 청산, 비용, 미래 정보 누설 없음, 심어 둔 시간대 효과 탐지, 파서 등 10개 테스트. |
| `docs/RUNNER-IDEAS-PREREG.md` | 실제 데이터를 보기 전에 고정한 규칙·임계값·판정 기준. |

## 세 아이디어

### 2. 메타 라벨링
방향을 맞히는 대신 "이 신호를 탈까 말까"만 판단한다.
- **1차 신호(고정):** 24시간 돌파. 종가가 직전 24봉 최고가를 넘으면 롱, 최저가 아래면 숏.
- **2a 모델 동의:** 돌파 방향과 현재 예측 모델의 p가 같은 쪽일 때만 탄다. 학습할 것이 없어 과적합 여지가 적다.
- **2b 학습형 메타 모델:** 돌파가 날 때마다 특징 8개(모델 로짓, 추세 z, 되돌림 z, 펀딩 z를 진입 방향에 맞춘 값, 24시간/30일 변동성 비, 시각)를 보고 "비용 뺀 손익이 플러스였나"를 맞히는 로지스틱 회귀. 30일마다 다시 맞추고, 그 시점에 이미 끝난 거래만 학습에 쓴다. 예측 승률이 손익분기 0.5525(= 0.5 + 비용/(2×장벽))를 넘을 때만 탄다.

### 3. 펀딩비 기울기
펀딩비가 한쪽으로 크게 쏠리면(군중이 한쪽에 몰리면) 반대쪽이 유리하다는 가설.
- 쏠림은 최근 90회 정산(30일) 대비 마지막 정산 펀딩비의 z값으로 잰다. 진입 시점에 이미 정산된 값만 쓴다.
- **3a 역발상 단독:** z ≥ 2면 숏, z ≤ −2면 롱.
- **3b 모델 + 쏠림 회피:** 모델 거래 중 군중과 같은 방향(롱인데 z ≥ 1.5, 숏인데 z ≤ −1.5)은 건너뛴다.
- 참고: 기존 모델(`model.py`)에도 펀딩비 절대 수준에 따른 작은 역방향 기울기가 이미 들어 있다. 여기서는 "자기 30일 평균 대비 쏠림"을 따로 본다.

### 4. 시간대 효과
- **4a 시각별 드리프트:** 지금까지의 모든 과거 봉으로 UTC 시각별 평균 1시간 수익률과 t값을 매달 다시 계산하고, |t| ≥ 2인 시각에만 그 방향으로 1시간 보유한다.
- **4b 바쁜 시간에만 모델 거래:** 진입 시각이 UTC 23·0·1·2시(아시아 개장 전후, 한국 08~11시), 13·14·15시(미국 개장 전후), 7시(08시 정산 직전)일 때만. 23시는 00시 정산 직전, 15시는 16시 정산 직전이기도 하다.
- **4c 대조군:** 4b의 나머지 시간에만 모델 거래. 4b가 4c보다 나아야 시간대 효과라고 볼 수 있다.
- 보고서에는 시각별 평균 수익률·t·평균 변동폭 표와 펀딩 z 구간별 이후 24시간 수익률 표도 진단용으로 나온다.

## 백테스트 방식

- **비교 기준:** 매수 후 보유, 현재 예측 모델 단독(러너의 학습과 자유 에너지 판단을 그대로 재생, 감시·킬스위치는 끔), 돌파 단독.
- **체결:** 심볼당 포지션 하나. 봉 마감가에 진입하고, 이후 마감가가 ±2%에 닿거나 24봉이 지나면 청산한다(러너와 같은 종가 기준). 4a만 1봉 보유.
- **비용:** 테이커 수수료 편도 0.055% + 슬리피지 편도 0.05% = 왕복 0.21%. 여기에 보유 중 실제로 정산된 펀딩비를 더하거나 뺀다.
- **표본 밖:** 각 심볼 데이터의 첫 365일은 학습·워밍업 전용이고, 그 뒤에 진입한 거래만 성적에 넣는다. 모델과 메타 모델은 시간 순서대로만 배운다(모델과 시간대 규칙은 미래 봉을 바꿔도 과거 판단이 변하지 않음을 테스트로 확인).
- **성적:** 거래 수, 승률, 거래당 평균 순수익(bp), t값, 단측 p값, 복리 총수익, 최대 낙폭(두 심볼에 자본 절반씩), 심볼별·연도별 결과.

## 판정 기준 (미리 고정)

7개 변형을 함께 검정하므로 우연히 하나쯤 좋아 보이는 것을 막기 위해 유의수준을 0.05/7 ≈ 0.0071로 낮췄다(본페로니).

- **비용 차감 우위:** 표본 밖 거래 100건 이상, 거래당 평균 순수익 > 0이고 p < 0.0071, BTC와 ETH 각각 평균 > 0, 표본 밖 연도의 60% 이상에서 플러스.
- **러너에 넣을 가치:**
  - 단독 전략(2a, 2b, 3a, 4a): 위 우위가 있고 기준(2a·2b는 돌파 단독)보다 거래당 평균이 높을 때.
  - 모델 필터(3b, 4b, 4c): 필터가 빼 버린 모델 거래가 30건 이상이고 평균이 유의하게 마이너스이며, 남은 거래 평균이 모델 단독보다 높을 때.
- 통과해도 러너에 바로 붙이지 않는다. 페이퍼 러너에서 별도 표본 밖 기간으로 한 번 더 확인한다.
- 결과를 본 뒤 임계값이나 시간대를 바꾸면 그 결과는 증거가 아니라 새 가설이다.

## 실행 방법

인터넷이 되는 곳(러너를 돌리는 기기 등)에서:

```
git fetch origin && git checkout research/runner-idea-backtests
python scripts/fetch_history.py --source bybit --start 2021-01 --end 2026-11
python scripts/backtest_runner_ideas.py --out reports/runner-ideas
```

- Bybit이 막힌 곳에서는 `--source bybit`를 빼면 Binance 공개 아카이브에서 받는다. 두 거래소 가격·펀딩비는 비슷하지만 같지 않다.
- 데이터는 `data/history/`, 결과는 `reports/runner-ideas/report.md`와 `report.json`에 생긴다. 둘 다 `.gitignore` 대상이라 작업 사본에서는 git에 올라가지 않는다. 2026-12-14 실행 결과만 `docs/runner-ideas/`에 복사해 아카이브했다.
- 표준 라이브러리만 쓴다. 두 심볼 6년치 기준 일반 PC에서 수십 초 걸린다.
- 배관 점검: `python scripts/backtest_runner_ideas.py --synthetic` (생성한 가격, 결과에 SYNTHETIC 표시).

## 한계

- 종가 기준 장벽이라 봉 안에서 ±2%를 찍고 돌아온 경우는 잡지 않는다(러너와 같음).
- 슬리피지는 고정값이다. 급변 구간의 실제 체결은 더 나쁠 수 있다.
- 돌파 신호는 추세 구간에서 연달아 나와 학습 사건끼리 겹친다. 2b의 학습 표본 수는 실제 독립 표본보다 많아 보인다.
- 펀딩 정산 시각 바로 그 시점에 진입하면 그 정산은 내지 않는 것으로, 청산하면 내는 것으로 계산한다.

## 2차 사전등록(v2) — 비용·보유기간 축과 펀딩 극단 (6개 변형, 통과 0개)

1차 결과가 남긴 두 교훈만 따로 검증한 2차 실행이다: (1) 어떤 변형도 왕복 21bp를 넘는 비용 전 엣지를 만들지 못했다, (2) 펀딩 z 극단 뒤 24시간 수익률이 양쪽 모두 플러스였다(z≤−2 +60.4bp, z≥2 +41.3bp). 장벽·보유기간을 ±3.5%·72봉으로 넓히고 테이커 21bp·메이커 8bp(상한선)를 함께 보며, 극단 이후 방향이 역발상인지 롱 편향인지 모멘텀 추종인지를 본다.

규칙은 결과를 보기 전에 [RUNNER-IDEAS-PREREG-V2.md](RUNNER-IDEAS-PREREG-V2.md)에 고정했고, 결과는 [runner-ideas-v2/SUMMARY-ko.md](runner-ideas-v2/SUMMARY-ko.md)·[report.md](runner-ideas-v2/report.md)·[report.json](runner-ideas-v2/report.json)에 아카이브했다. **6개 변형 전부 사전 기준(거래 100건 이상·거래당 평균 > 0·p < 0.0083·BTC와 ETH 각각 플러스·연도 60% 이상)을 넘지 못했다.** 펀딩 극단에서 무조건 롱(V2-2a)만 점추정 +16.78bp(t=0.92, p=0.18, 466건)로 21bp 비용을 넘는 방향이었으나 유의성 없음.

- 코드: `strategies/proper_barrier/idea_backtest_v2.py`, `scripts/backtest_runner_ideas_v2.py`, `tests/test_runner_idea_backtest_v2.py`(10개 테스트). 1차 엔진(`idea_backtest.py`)을 import해 쓰고 1차 파일은 수정하지 않는다.
- 실행(1차 CSV 재사용): `python scripts/backtest_runner_ideas_v2.py --data data/history --out reports/runner-ideas-v2`

## 3차 사전등록(v3) — 10종목 확장, 수급·청산 이벤트, 시장중립 펀딩 캐리 (7개 변형, 통과 0개)

1·2차가 남긴 세 질문만 검증한 3차 실행이다: (1) V2-2a의 +16.78bp는 2종목 표본 때문인가, (2) 펀딩 극단 뒤 양쪽 다 플러스였는데 음수 극단과 양수 극단 중 어느 쪽이 실제로 돈이 되는가, (3) 방향을 맞히지 않고 펀딩비만 받는 시장중립 캐리가 21bp 회전비용을 넘는가.

데이터를 10종목(BTC·ETH·SOL·BNB·XRP·DOGE·ADA·AVAX·LINK·LTC)으로 넓히고, 1시간봉의 `volume`·`taker_buy_volume`과 `data.binance.vision`의 `daily/metrics` 미결제약정(OI)을 더했다(OI 가용 시작: BTCUSDT 2020-09-01, 나머지 9종목 2021-12-01). 원본 CSV는 git에 넣지 않고 Release 에셋으로 보관한다: [Research Data v1](https://github.com/Daegu-Agent-Crew/trading-harness/releases/tag/research-data-v1) (`history-10symbols.tar.gz`, SHA-256 `746a3f70…0775be`).

규칙은 결과를 보기 전에 [RUNNER-IDEAS-PREREG-V3.md](RUNNER-IDEAS-PREREG-V3.md)에 고정했고, 결과는 [runner-ideas-v3/SUMMARY-ko.md](runner-ideas-v3/SUMMARY-ko.md)·[report.md](runner-ideas-v3/report.md)·[report.json](runner-ideas-v3/report.json)에 아카이브했다. **7개 변형 전부 사전 기준(관측 100건 이상·평균 순손익 > 0·단측 p < 0.007143·10종목 중 6종목 이상 플러스·연도 60% 이상)을 넘지 못했다.**

| 변형 | OOS 관측 | 평균 순손익 | 판정 |
|---|---:|---:|---|
| V3-1a `\|z\|≥2` 펀딩 극단 롱(10종목) | 3,022건 | −8.19bp (p 0.83) | FAIL |
| V3-1b `z≤−2` 롱 / V3-1c `z≥2` 롱 | 2,281 / 743건 | −10.29 / −2.76bp | FAIL |
| V3-2a 급락 + 테이커 매도 스파이크 롱 | 532건 | −27.68bp | FAIL |
| V3-2b OI 급감(청산) 롱 | 2,541건 | −22.64bp (t −2.55) | FAIL |
| V3-3a 펀딩 캐리 8h / V3-3b 24h+밴드 | 5,384 / 1,794기간 | −6.48 / −7.03bp per 기간 | FAIL |

- 핵심: V2-2a의 +16.78bp는 **10종목에서 −8.19bp로 뒤집혔다**(2종목 선택 편향). 양수 극단(`z≥2`) 뒤 72시간 기대수익은 +154.9bp로 음수 극단(+42.0bp)보다 크지만(차이 t −10.08), 21bp 비용과 보유 중 펀딩 −6.15bp를 빼면 −2.76bp로 사라진다. 캐리는 펀딩 스프레드 1.94bp/정산(가중 후 +0.49bp)에 회전비용 8.57bp가 붙어 **비용이 엣지의 4배**다(연 −52.3%, 샤프 −2.87).
- 코드: `strategies/proper_barrier/idea_backtest_v3.py`, `scripts/backtest_runner_ideas_v3.py`, 데이터 수집 `scripts/fetch_open_interest.py`(+ `fetch_history.py --with-flow`), `tests/test_runner_idea_backtest_v3.py`(26개 테스트). 1·2차 엔진을 import해 쓰고 기존 파일의 규칙은 건드리지 않는다.
- 실행: `python scripts/backtest_runner_ideas_v3.py --data data/history --out docs/runner-ideas-v3`
