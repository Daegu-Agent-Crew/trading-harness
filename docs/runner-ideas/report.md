# Runner ideas backtest (data/history)

Data: 2021-01-01 .. 2026-11-30 BTCUSDT, ETHUSDT. OOS = after first 365 days. Costs 21.0 bps round trip + settled funding.

| strategy | trades | mean net bps | t | total % | max DD % | win % | edge | worth adding |
|---|---:|---:|---:|---:|---:|---:|---|---|
| 0_buy_hold | 2 | -4456.03 | 0.0 | -44.56 | 72.04 | 0.0 | - | - |
| 1_model_alone | 347 | -10.34 | -0.74 | -18.87 | 20.22 | 47.5 | - | - |
| 2_breakout_alone | 4509 | -19.6 | -5.64 | -99.12 | 99.16 | 44.4 | - | - |
| 2a_breakout_model_agrees | 3302 | -15.78 | -3.77 | -94.18 | 95.58 | 45.7 | False | False |
| 2b_breakout_meta_learned | 165 | -11.37 | -0.57 | -10.17 | 15.47 | 48.5 | False | False |
| 3a_funding_contrarian | 745 | -11.91 | -1.22 | -39.97 | 51.59 | 49.5 | False | False |
| 3b_model_skip_crowded | 283 | 5.38 | 0.36 | 5.48 | 15.82 | 49.5 | False | False |
| 4a_hour_drift_1h | 4485 | -22.51 | -22.41 | -99.38 | 99.38 | 25.6 | False | False |
| 4b_model_busy_hours | 231 | -30.69 | -1.85 | -31.13 | 31.51 | 45.9 | False | False |
| 4c_model_quiet_hours | 311 | -12.07 | -0.82 | -19.26 | 25.26 | 47.3 | False | False |

Per symbol (OOS): 0_buy_hold: BTCUSDT 1t -468.1bps -4.68% / ETHUSDT 1t -8443.97bps -84.44%, 1_model_alone: BTCUSDT 147t -2.88bps -8.21% / ETHUSDT 200t -15.82bps -32.42%, 2_breakout_alone: BTCUSDT 2077t -19.13bps -98.81% / ETHUSDT 2432t -20.0bps -99.65%, 2a_breakout_model_agrees: BTCUSDT 1475t -17.87bps -94.96% / ETHUSDT 1827t -14.09bps -95.85%, 2b_breakout_meta_learned: BTCUSDT 77t -7.67bps -8.05% / ETHUSDT 88t -14.61bps -14.58%, 3a_funding_contrarian: BTCUSDT 335t -12.88bps -40.25% / ETHUSDT 410t -11.11bps -47.26%, 3b_model_skip_crowded: BTCUSDT 128t 12.55bps 13.33% / ETHUSDT 155t -0.54bps -6.17%, 4a_hour_drift_1h: BTCUSDT 2000t -23.31bps -99.09% / ETHUSDT 2485t -21.86bps -99.59%, 4b_model_busy_hours: BTCUSDT 90t -24.94bps -22.05% / ETHUSDT 141t -34.35bps -41.39%, 4c_model_quiet_hours: BTCUSDT 132t -8.33bps -13.92% / ETHUSDT 179t -14.83bps -28.16%
