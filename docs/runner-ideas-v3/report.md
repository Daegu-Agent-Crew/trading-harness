# Runner ideas backtest v3 (data/history)

Data: 2021-01-01 .. 2026-11-30 (BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, ADAUSDT, AVAXUSDT, LINKUSDT, LTCUSDT). OOS = entries at or after 2022-01-01. Trade variants: +/-3.5% barrier, 72 bar max hold, taker 21.0bp round trip + settled funding. Carry: 2 legs per side at 25% notional, 10.5bp per unit traded.

Pre-registered test (N=7, Bonferroni alpha 0.007143): >= 100 observations, mean net > 0, one-sided p < alpha, >= 60% of symbols positive, >= 60% of OOS years positive.

| variant | signal | unit | obs | win % | mean net bp | t | one-sided p | total % | max DD % | +sym | +years | grade |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| V3-1a | extreme_long_abs | trade | 3022 | 51.3 | -8.19 | -0.96 | 0.8306 | -24.49 | 31.37 | 3/10 | 0.2 | FAIL |
| V3-1b | extreme_long_negative | trade | 2281 | 51.1 | -10.29 | -1.03 | 0.8495 | -22.92 | 31.37 | 4/10 | 0.4 | FAIL |
| V3-1c | extreme_long_positive | trade | 743 | 51.7 | -2.76 | -0.16 | 0.5653 | -2.79 | 16.32 | 5/10 | 0.75 | FAIL |
| V3-2a | crash_bounce | trade | 532 | 52.3 | -27.68 | -1.36 | 0.9137 | -14.2 | 22.92 | 4/10 | 0.4 | FAIL |
| V3-2b | oi_collapse_bounce | trade | 2541 | 49.0 | -22.64 | -2.55 | 0.9946 | -45.17 | 45.74 | 3/10 | 0.4 | FAIL |
| V3-3a | carry_8h | rebalance period | 5384 | 44.6 | -6.48 | -6.37 | 1.0 | -97.38 | 97.44 | 1/10 | 0.0 | FAIL |
| V3-3b | carry_24h_band | rebalance period | 1794 | 47.4 | -7.03 | -2.35 | 0.9905 | -75.53 | 79.12 | 2/10 | 0.0 | FAIL |

## Per symbol (OOS)

- **V3-1a**: BTCUSDT 198t 35.32bp, ETHUSDT 268t 3.09bp, SOLUSDT 352t -28.81bp, BNBUSDT 248t -3.33bp, XRPUSDT 292t -10.63bp, DOGEUSDT 334t 21.05bp, ADAUSDT 352t -7.36bp, AVAXUSDT 373t -27.28bp, LINKUSDT 341t -31.54bp, LTCUSDT 264t -7.61bp
- **V3-1b**: BTCUSDT 145t 24.84bp, ETHUSDT 204t -0.3bp, SOLUSDT 282t -32.84bp, BNBUSDT 164t -5.8bp, XRPUSDT 232t -19.27bp, DOGEUSDT 222t 8.61bp, ADAUSDT 274t 0.68bp, AVAXUSDT 279t -26.13bp, LINKUSDT 273t -34.8bp, LTCUSDT 206t 11.51bp
- **V3-1c**: BTCUSDT 53t 64.0bp, ETHUSDT 64t 14.95bp, SOLUSDT 70t -12.59bp, BNBUSDT 84t 1.49bp, XRPUSDT 61t 18.27bp, DOGEUSDT 113t 40.19bp, ADAUSDT 78t -35.61bp, AVAXUSDT 94t -30.68bp, LINKUSDT 68t -18.47bp, LTCUSDT 58t -75.53bp
- **V3-2a**: BTCUSDT 14t 9.19bp, ETHUSDT 44t -4.33bp, SOLUSDT 58t 21.85bp, BNBUSDT 34t -77.61bp, XRPUSDT 48t 44.28bp, DOGEUSDT 73t -91.25bp, ADAUSDT 54t -131.2bp, AVAXUSDT 88t -53.4bp, LINKUSDT 61t 62.61bp, LTCUSDT 58t -13.62bp
- **V3-2b**: BTCUSDT 132t 26.02bp, ETHUSDT 186t -64.2bp, SOLUSDT 311t -39.5bp, BNBUSDT 138t 34.1bp, XRPUSDT 298t -36.95bp, DOGEUSDT 403t -24.08bp, ADAUSDT 241t -36.61bp, AVAXUSDT 302t 0.44bp, LINKUSDT 291t -16.04bp, LTCUSDT 239t -30.84bp
- **V3-3a** leg contribution: BTCUSDT -2125.51bp, ETHUSDT 694.42bp, SOLUSDT -4473.13bp, BNBUSDT -4533.19bp, XRPUSDT -441.12bp, DOGEUSDT -6245.65bp, ADAUSDT -6078.45bp, AVAXUSDT -3779.37bp, LINKUSDT -2886.64bp, LTCUSDT -5042.13bp
  - annual -52.33%, Sharpe -2.87, max DD 97.44%, mean spread 1.94bp per settlement, gross (price+funding) 2.09bp, cost 8.57bp (turnover 0.816)
- **V3-3b** leg contribution: BTCUSDT 351.18bp, ETHUSDT 106.17bp, SOLUSDT -1019.17bp, BNBUSDT -80.57bp, XRPUSDT -1701.88bp, DOGEUSDT -3851.0bp, ADAUSDT -657.06bp, AVAXUSDT -2592.41bp, LINKUSDT -2989.27bp, LTCUSDT -180.18bp
  - annual -24.91%, Sharpe -1.06, max DD 79.12%, mean spread 1.87bp per settlement, gross (price+funding) 2.2bp, cost 9.24bp (turnover 0.88)

## By year (mean net bps, count)

| variant | 2022 | 2023 | 2024 | 2025 | 2026 |
|---|---:|---:|---:|---:|---:|
| V3-1a | -22.1 (859) | -3.75 (567) | 22.9 (666) | -21.99 (552) | -17.85 (378) |
| V3-1b | -22.1 (859) | 14.74 (308) | 50.33 (265) | -25.01 (520) | -28.42 (329) |
| V3-1c | - | -25.73 (259) | 4.77 (401) | 8.66 (33) | 48.33 (50) |
| V3-2a | -130.67 (126) | 69.19 (72) | -32.39 (104) | -42.57 (139) | 66.4 (91) |
| V3-2b | -36.29 (854) | 15.66 (630) | 12.88 (485) | -80.05 (371) | -64.43 (201) |
| V3-3a | - | - | - | - | - |
| V3-3b | - | - | - | - | - |

## Funding extreme split: negative (z<=-2) vs positive (z>=2)

- **negative z<=-2** — fwd 24: 26.51bp (n 19959, t 6.5) | fwd 72: 42.01bp (n 19959, t 7.81)
- **positive z>=2** — fwd 24: 47.16bp (n 7904, t 8.86) | fwd 72: 154.94bp (n 7904, t 15.76)
- fwd24h negative minus positive: -20.65bp, t -3.08, two-sided p 0.0021
- fwd72h negative minus positive: -112.94bp, t -10.08, two-sided p 0.0

| symbol | extreme bars (neg / pos) | share of bars (neg / pos) | fwd24h neg / pos | fwd72h neg / pos |
|---|---:|---:|---:|---:|
| BTCUSDT | 1815 / 830 | 0.0421 / 0.0193 | 65.24 / 59.86 | 51.92 / 182.52 |
| ETHUSDT | 1780 / 845 | 0.0413 / 0.0196 | 72.69 / 19.05 | 102.47 / 117.51 |
| SOLUSDT | 2004 / 615 | 0.0465 / 0.0143 | -67.63 / 54.51 | -39.24 / 174.71 |
| BNBUSDT | 2308 / 1231 | 0.0536 / 0.0286 | -2.42 / 15.52 | 9.42 / 50.42 |
| XRPUSDT | 2013 / 707 | 0.0467 / 0.0164 | 16.63 / 68.8 | 14.62 / 306.64 |
| DOGEUSDT | 1809 / 823 | 0.042 / 0.0191 | 103.55 / 160.73 | 112.39 / 378.51 |
| ADAUSDT | 2223 / 579 | 0.0516 / 0.0134 | 62.57 / 36.54 | 1.35 / 273.98 |
| AVAXUSDT | 2014 / 781 | 0.0468 / 0.0181 | -1.59 / 50.21 | 35.3 / 116.4 |
| LINKUSDT | 2109 / 718 | 0.049 / 0.0167 | -7.31 / 22.86 | 38.75 / -63.66 |
| LTCUSDT | 1884 / 775 | 0.0437 / 0.018 | 43.06 / -4.39 | 122.13 / 93.22 |

## Events

- crash + taker-sell events: 596 (sensitivity at 24-bar hold: mean 62.92bp, 471 trades)
- open-interest collapse events: 5527 (sensitivity at 24-bar hold: mean 11.94bp, 2158 trades)

| symbol | crash events | OI events | OI rows | OI span | bars without OI |
|---|---:|---:|---:|---|---:|
| BTCUSDT | 15 | 292 | 43423 | 2021-12-01 .. 2026-11-30 | 8417 |
| ETHUSDT | 50 | 412 | 43726 | 2021-12-01 .. 2026-11-30 | 8114 |
| SOLUSDT | 64 | 681 | 43742 | 2021-12-01 .. 2026-11-30 | 8098 |
| BNBUSDT | 36 | 273 | 43789 | 2021-12-01 .. 2026-11-30 | 8051 |
| XRPUSDT | 52 | 676 | 43673 | 2021-12-01 .. 2026-11-30 | 8167 |
| DOGEUSDT | 89 | 940 | 43653 | 2021-12-01 .. 2026-11-30 | 8187 |
| ADAUSDT | 57 | 495 | 43553 | 2021-12-01 .. 2026-11-30 | 8287 |
| AVAXUSDT | 101 | 623 | 43664 | 2021-12-01 .. 2026-11-30 | 8176 |
| LINKUSDT | 64 | 597 | 43673 | 2021-12-01 .. 2026-11-30 | 8167 |
| LTCUSDT | 68 | 538 | 43465 | 2021-12-01 .. 2026-11-30 | 8375 |

## Gates detail

- **V3-1a** (FAIL): failed mean_positive, significance, symbol_share, year_share
- **V3-1b** (FAIL): failed mean_positive, significance, symbol_share, year_share
- **V3-1c** (FAIL): failed mean_positive, significance, symbol_share
- **V3-2a** (FAIL): failed mean_positive, significance, symbol_share, year_share
- **V3-2b** (FAIL): failed mean_positive, significance, symbol_share, year_share
- **V3-3a** (FAIL): failed mean_positive, significance, symbol_share, year_share, annual_return_positive, sharpe_positive
- **V3-3b** (FAIL): failed mean_positive, significance, symbol_share, year_share, annual_return_positive, sharpe_positive

## Caveats

- Close-bar exits only: a bar that touched +/-3.5% intrabar and came back is not captured.
- One position per symbol, so overlapping events are skipped; event counts are not trade counts.
- Extreme-split forward returns are sampled at every bar, so consecutive observations overlap and symbols move together: the reported t values overstate independence. The sign difference is large, but read those p values as indicative, not as independent-sample proof.
- Binance funding timestamps carry a +2ms offset, so a trade entering exactly at a settlement pays it (~0.5bp per trade, does not change verdicts).
- Carry leg P&L assumes both sides fill at the same close; no funding-timing slippage, no borrow limits, and the 10.5bp per unit traded is a taker assumption (a maker carry would be cheaper).
- Results were read after the rules above were frozen; changing a threshold, barrier, hold, ranking rule or variant definition after seeing them makes that a new hypothesis, not evidence.
