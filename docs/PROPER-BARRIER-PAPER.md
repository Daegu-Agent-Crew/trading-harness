# 프로퍼 배리어 페이퍼 — Termux 운영

**정의:** PR [#3](https://github.com/Daegu-Agent-Crew/trading-harness/pull/3)·[#4](https://github.com/Daegu-Agent-Crew/trading-harness/pull/4)·[#5](https://github.com/Daegu-Agent-Crew/trading-harness/pull/5)의 `proper_barrier` 전략을 실제 Bybit 메인넷 공개 시세로 평가하되, 주문·취소·계좌 조회·API 키 사용이 전혀 없는 별도 모의 장부. 기존 실시간 매매와 기존 `scripts/run_proper_barrier.py`는 그대로 둔다. Testnet은 사용하지 않는다.

## 실행

```sh
cd ~/.openclaw/workspace/trading-harness
python3 scripts/run_proper_barrier_paper.py --once
python3 scripts/run_proper_barrier_paper.py --symbol BTCUSDT --interval 30
```

2시간 예약 보고(`scripts/report_proper_barrier_paper.py`)는 두 공개시세 페이퍼 러너의 실제 Python 프로세스를 확인합니다. 중단된 러너만 기존 SQLite 장부·설정으로 별도 tmux 세션에 재실행하고 새 평가 기록을 기다립니다. 이미 실행 중이면 중복 실행하지 않으며, 장부의 위험 정지(`halt`)나 장부 확인 오류가 있으면 자동 재실행하지 않고 점검 필요로 보고합니다. 프로세스는 살아 있지만 평가 기록만 지연된 경우에도 임의로 두 번째 러너를 띄우지 않습니다.

`--once`는 공개 API 1회 조회·평가 후 종료한다. 두 번째 명령은 전경에서 30초마다 조회하며 `Ctrl-C`로 종료한다. `--symbol ETHUSDT` 가능. 별도 Termux 세션에서 실행하고 절전 중 연속 구동이 필요하면 `termux-wake-lock`을 사용한다. 자동 크론·서비스 등록은 하지 않았다. 출력은 한 줄 JSON이며 `mode=PUBLIC_PAPER_ONLY`, `OPEN/HOLD/CLOSE/WAIT/HALT`와 이유·추정 자산을 표시한다. `DATA_ERROR`는 해당 주기 장부를 변경하지 않고 다음 주기에 재시도한다. 기본 장부는 `.paper/proper_barrier.sqlite3`이며 Git에서 제외한다. **심볼별 별도 DB**를 사용한다. 자본·전략 파라미터를 바꿀 때도 `--db`로 새 파일을 지정한다.

**상승확률 관측:** 유효한 공개 시세를 받을 때마다 `p_up`(상승 장벽 우선 도달에 대한 모델 추정치), 국면·추세·펀딩 기울기, `shadow_side`와 Brier 상세값을 계산·출력한다. `brier_passed=false`여도 관측 확률을 기록하지만 **가상 진입은 기존처럼 차단**한다. `shadow_side`는 거래 제안이 아니라 관측값이다. 모델은 경험적으로 보정된 확률로 입증되지 않았으며, 논문 arXiv:2607.06166의 예측시장 계약 가격 `q`가 아닌 고정 `q=0.5`를 쓰는 선물 적응 실험이다. 따라서 논문의 수익 보장은 이 페이퍼에 적용되지 않는다.

**로그 제한:** 모든 주기 결과와 데이터 오류는 `.paper/proper-barrier.jsonl`에 JSONL로 남긴다(`--log`로 변경 가능). 현재 파일 20,000,000바이트와 백업 4개를 회전시켜 **총 100,000,000바이트 이하**로 유지한다. 오래된 로그는 자동으로 순환 제거되므로 장기 연구용 아카이브가 필요하면 별도 보관 정책을 마련해야 한다.

**2시간 보고:** `scripts/report_proper_barrier_paper.py`는 기존 베리어 장부의 최신 상승확률과 Brier 모델·50% 기준 점수, 격차, 표본 수, 해석을 출력한다. 이어서 Claude Duet 예측·학습 페이퍼의 **별도 장부** 상태, 모델·기본 확률, 모의 거래, 최근 해소 예측의 Brier 오차·로그손실을 구분해 출력한다. 기존 장부의 기록값은 `−(실제 결과−예측 확률)^2` 평균으로 **클수록 좋고**, 별도 장부의 Brier 오차·로그손실은 **낮을수록 좋다**. 과거 성적은 미래 수익 보장이 아니다.

## 적용 범위와 판정

- PR #3: `propose_intent`의 proper-bet 포지션 크기·노벳존, BTC/ETH USDT, 대칭 ±2% 장벽. PR #5: 국면별 `p_up`, 200개 요청 1시간봉의 워크포워드 Brier 우위 게이트, Mark Price TP/SL. PR #4: Bybit V5의 **공개 시세 조회 형식만** 사용하며, 서명·주문 어댑터는 호출하지 않는다.
- 현재 진행 중인 봉은 제외하고 **마지막 완성된 1시간봉당 최대 1회 진입**한다. 단일 심볼·동시 최대 1포지션, 최대 주문액은 초기 자본의 20% 이하. 포지션은 Mark Price 장벽 또는 24시간 제한에 도달하면 당시 공개 최우선 호가에 가상 청산한다. 장벽 가격에 체결됐다고 가정하지 않는다.
- 진입·청산에 각각 지정 방향 최우선 호가 + 추가 슬리피지 5bp, 수수료 5.5bp를 적용한다. 왕복 예상 펀딩 비용 3bp를 청산/평가 시 한 번만 차감한다. **실제 펀딩 정산·거래소 체결 결과가 아니므로 모든 손익은 추정치다.** 호가 깊이·부분체결·지연·청산/강제감소는 모사하지 않는다.
- 원금 대비 추정 자산 -5% 도달 시 현재 호가로 가상 포지션을 닫고 SQLite `halt`를 래치한다. 자동 재진입하지 않는다. 복구는 원인 검토 후 새 DB를 사용하는 방식으로만 한다. 재시작해도 동일 완료 봉의 재진입·중복 정산은 없다.

검증: `python3 -m pytest tests/ -q`. 공개 API 스모크: `python3 scripts/run_proper_barrier_paper.py --once --db .paper/smoke.sqlite3`. BTCUSDT 예시가 `brier_gate_blocked`로 나오면 정상적인 진입 거절이다. [Bybit V5 ticker](https://bybit-exchange.github.io/docs/v5/market/tickers)·[kline](https://bybit-exchange.github.io/docs/v5/market/kline) 문서 기준.
