# Runner ideas backtest v2 (data/history)

Data: 2021-01-01 .. 2026-11-30 BTCUSDT, ETHUSDT. OOS = after first 365 days. All variants: +/-3.5% barrier, 72 bar max hold, target funding z |z|>=2. Costs: taker 21.0bp, maker 8.0bp round trip + settled funding.

Pre-registered test (N=6, Bonferroni alpha 0.0083): >= 100 OOS trades, mean net > 0, one-sided p < alpha, BTC and ETH each > 0, >= 60% of OOS years positive.

> **MAKER CAVEAT:** an 8bp round trip assumes limit orders fill. A close-bar backtest cannot see unfilled limits or adverse selection, so 8bp is an UPPER BOUND on what a maker runner could keep; the V2-1b/V2-1c numbers are the best case, not a forecast.

| variant | signal | costs | trades | win % | mean net bp | gross bp | funding bp | t | one-sided p | total % | max DD % | +years | edge | beats ref | worth adding |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| V2-1a | model_alone | taker | 452 | 46.7 | -35.58 | -11.0 | -3.58 | -1.84 | 0.9669 | -59.37 | 65.47 | 0.0 | False | False | False |
| V2-1b | model_alone | maker | 667 | 49.3 | -8.74 | 2.25 | -2.99 | -0.56 | 0.7108 | -34.89 | 54.58 | 0.4 | False | True | False |
| V2-1c | model_skip_crowded | maker | 605 | 50.7 | 6.01 | 16.76 | -2.74 | 0.37 | 0.3561 | 6.23 | 41.25 | 0.8 | False | True | False |
| V2-2a | extreme_long | taker | 466 | 53.0 | 16.78 | 39.95 | -2.17 | 0.92 | 0.1795 | 35.0 | 24.18 | 0.8 | False | True | False |
| V2-2b | extreme_momentum | taker | 466 | 47.6 | -41.39 | -19.28 | -1.11 | -2.25 | 0.9879 | -65.25 | 70.4 | 0.2 | False | False | False |
| V2-2c | model_at_extremes | taker | 89 | 41.6 | -101.84 | -75.79 | -5.05 | -2.18 | 0.9854 | -37.87 | 39.23 | 0.2 | False | False | False |

Per symbol (OOS): V2-1a: BTCUSDT 182t -21.13bp -40.09%, ETHUSDT 270t -45.32bp -77.31% / V2-1b: BTCUSDT 266t -1.13bp -19.1%, ETHUSDT 401t -13.79bp -60.26% / V2-1c: BTCUSDT 249t 17.32bp 29.89%, ETHUSDT 356t -1.89bp -31.89% / V2-2a: BTCUSDT 198t 35.32bp 77.78%, ETHUSDT 268t 3.09bp -14.59% / V2-2b: BTCUSDT 198t -10.7bp -28.71%, ETHUSDT 268t -64.07bp -85.95% / V2-2c: BTCUSDT 35t -57.02bp -20.17%, ETHUSDT 54t -130.89bp -53.82%

## By year (mean net bps, trade count)

| variant | 2022 | 2023 | 2024 | 2025 | 2026 |
|---|---:|---:|---:|---:|---:|
| V2-1a | -25.04 (122) | -33.71 (58) | -17.66 (113) | -78.99 (82) | -33.74 (77) |
| V2-1b | -2.93 (177) | 12.57 (89) | 19.58 (156) | -71.85 (130) | -1.26 (115) |
| V2-1c | 19.09 (154) | 13.19 (88) | 36.42 (136) | -52.98 (125) | 11.83 (102) |
| V2-2a | -22.21 (118) | 22.88 (79) | 68.41 (99) | 5.63 (91) | 17.08 (79) |
| V2-2b | -113.85 (118) | -24.39 (79) | -19.2 (99) | -31.48 (91) | 10.6 (79) |
| V2-2c | -154.88 (25) | -225.15 (10) | 37.08 (27) | -233.21 (12) | -76.17 (15) |

## Filter variants — trades removed vs kept

- **V2-1c** (reference V2-1b): removed 167 trades, mean -60.25bp (t -1.83, one-sided p 0.9662); kept 605 trades, mean 6.01bp vs reference -8.74bp. improves reference: True.
- **V2-2c** (reference V2-1a): removed 406 trades, mean -25.68bp (t -1.28, one-sided p 0.8992); kept 89 trades, mean -101.84bp vs reference -35.58bp. improves reference: False.

V2-1a model trades split by the funding z at their own entry bar (no position-shift artifact): |z|>=2 59 trades, mean -152.57bp, p 0.9954 / |z|<2 393 trades, mean -18.01bp, p 0.812.

## Cost sensitivity (reporting only, not judged)

Same fills re-priced at the other cost model.

| variant | simulated | judged mean net bp | at 8bp maker | at 21bp taker |
|---|---|---:|---:|---:|
| V2-1a | taker | -35.58 | -22.58 | -35.58 |
| V2-1b | maker | -8.74 | -8.74 | -21.74 |
| V2-1c | maker | 6.01 | 6.01 | -6.99 |
| V2-2a | taker | 16.78 | 29.78 | 16.78 |
| V2-2b | taker | -41.39 | -28.39 | -41.39 |
| V2-2c | taker | -101.84 | -88.84 | -101.84 |

## Exit mix and funding diagnostics

| variant | trades | barrier exit share | mean hold bars |
|---|---:|---:|---:|
| V2-1a | 452 | 0.803 | 32.2 |
| V2-1b | 667 | 0.798 | 34.2 |
| V2-1c | 605 | 0.795 | 35.3 |
| V2-2a | 466 | 0.76 | 33.5 |
| V2-2b | 466 | 0.76 | 33.5 |
| V2-2c | 89 | 0.876 | 24.0 |

Funding z bucket vs forward return (OOS, sampled every 8 bars):

| bucket | fwd 24h bp (n) | fwd 72h bp (n) |
|---|---:|---:|
| z<=-2 | 60.4 (450) | 71.8 (450) |
| -2<z<=-1 | 10.6 (1334) | 52.6 (1334) |
| -1<z<1 | -0.8 (7313) | 1.0 (7301) |
| 1<=z<2 | -7.5 (1457) | -26.2 (1457) |
| z>=2 | 41.3 (210) | 149.1 (210) |

## Caveats

- Close-bar exits only: a bar that touched +/-3.5% intrabar and came back is not captured.
- The 8bp maker assumption is an upper bound (no unfilled limit orders, no adverse selection).
- One position per symbol means a filter changes later entry times, so removed/kept sets are not exact complements (same caveat as round 1, note 4).
- Binance funding timestamps carry a +2ms offset, so a trade entering exactly at a settlement pays it (~0.5bp per trade, does not change verdicts).
- Results were read after the rules above were frozen; changing a threshold, barrier, hold or feature after seeing them makes that a new hypothesis, not evidence.
