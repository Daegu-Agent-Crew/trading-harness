"""테스트 — v3 사전등록 백테스트의 신호·포트폴리오·판정 경계.

핵심은 **미래 정보 누설 없음**이다: 봉 i의 신호는 봉 i 마감까지 알 수 있는 값만 쓰고,
펀딩 z는 봉 마감 이전에 정산된 값만, 캐리 랭킹은 리밸런싱 시점까지 정산된 값만 본다.
"""
from __future__ import annotations

import math

import pytest

from scripts.backtest_runner_ideas import pooled
from strategies.proper_barrier.idea_backtest import HOUR_MS, Bar, FundingTape, Trade, summarize
from strategies.proper_barrier.idea_backtest_v3 import (CRASH_TAKER_BUY_MAX, FlowSeries, PriceLookup, annualise,
                                                        carry_backtest, carry_targets, crash_events, event_sides,
                                                        extreme_long_sides, extreme_split, funding_z_series,
                                                        oi_drop_events, oos_index, rebalance_grid)

T0 = 1_609_459_200_000  # 2021-01-01 UTC


def bars_from(closes, start=T0, volume=10.0):
    return [Bar(start + i * HOUR_MS, c, c, c, c) for i, c in enumerate(closes)]


def flat_tape(n=400, rate=0.0001, every=8, start=T0):
    return FundingTape([(start + i * every * HOUR_MS, rate) for i in range(n)])


# --------------------------------------------------------------------------- 지표 정렬

def test_price_lookup_uses_bar_close_time():
    bars = bars_from([1.0, 2.0, 3.0])
    lookup = PriceLookup(bars)
    assert lookup.at(T0 + HOUR_MS) == 1.0          # bar 0의 마감 시각
    assert lookup.at(T0 + 2 * HOUR_MS) == 2.0
    assert lookup.at(T0) is None                   # 마감 시각이 아님
    assert lookup.at(T0 + 5 * HOUR_MS) is None     # 데이터 없음


def test_oos_index_is_first_bar_at_or_after_cut():
    bars = bars_from([1.0] * 10)
    assert oos_index(bars, T0 + 3 * HOUR_MS) == 3
    assert oos_index(bars, T0 + 100 * HOUR_MS) == 10


def test_rebalance_grid_aligns_to_utc_hours():
    grid = rebalance_grid(T0 + HOUR_MS, T0 + 30 * HOUR_MS, 8)
    assert grid == [T0 + 8 * HOUR_MS, T0 + 16 * HOUR_MS, T0 + 24 * HOUR_MS]


# --------------------------------------------------------------------------- 펀딩 z (미래 정보 없음)

def test_funding_z_ignores_settlements_after_the_bar_close():
    tape = flat_tape(n=200, rate=0.0001)
    bars = bars_from([100.0] * 60, start=T0)
    before = funding_z_series(bars, tape)
    # 첫 정산 뒤에 들어갈 미래 정산을 하나 더 추가해도 (마감 전 값만 보므로) 변하지 않아야 한다
    extra = FundingTape(list(zip(tape.times, tape.rates)) + [(T0 + 60 * HOUR_MS + 3_600_001, 0.5)])
    assert funding_z_series(bars, extra) == before


def test_funding_z_needs_minimum_window():
    tape = FundingTape([(T0 + i * 8 * HOUR_MS, 0.0001) for i in range(5)])  # 정산 5회 = 창의 1/18
    bars = bars_from([100.0] * 40)
    assert funding_z_series(bars, tape)[-1] is None


# --------------------------------------------------------------------------- 극단 롱 신호

def test_extreme_long_sides_split_by_sign():
    zs = [None, -2.5, -1.9, 0.0, 1.9, 2.5]
    assert extreme_long_sides(zs, sign="abs") == [0, 1, 0, 0, 0, 1]
    assert extreme_long_sides(zs, sign="negative") == [0, 1, 0, 0, 0, 0]
    assert extreme_long_sides(zs, sign="positive") == [0, 0, 0, 0, 0, 1]
    with pytest.raises(ValueError):
        extreme_long_sides(zs, sign="both")


def test_extreme_split_counts_and_forward_returns():
    n = 120
    zs = [None] * n
    zs[10], zs[14] = -2.5, -2.5
    zs[20], zs[70] = 2.5, 2.5
    closes = [100.0] * n
    closes[10 + 24] = 110.0   # 음수 극단 뒤 24시간 +10%
    closes[14 + 24] = 110.0
    closes[20 + 24] = 90.0    # 양수 극단 뒤 24시간 -10%
    closes[70 + 24] = 90.0
    bars = bars_from(closes)
    out = extreme_split({"X": bars}, {"X": zs}, start=0)
    sym = out["per_symbol"]["X"]
    assert sym["negative"]["bars"] == 2 and sym["positive"]["bars"] == 2
    assert sym["negative"]["fwd24h"]["mean_bps"] == pytest.approx(1000.0, abs=1.0)
    assert sym["positive"]["fwd24h"]["mean_bps"] == pytest.approx(-1000.0, abs=1.0)
    assert out["pooled"]["fwd24h"]["negative_minus_positive"]["diff_bps"] == pytest.approx(2000.0, abs=2.0)


# --------------------------------------------------------------------------- 급락 이벤트

def _crash_series(up_volume=10.0):
    closes = [100.0] * 40 + [96.0, 95.0, 94.0, 92.0, 92.0] + [92.0] * 40
    n = len(closes)
    volume = [up_volume] * n
    taker = [up_volume * 0.5] * n
    volume[44] = 200.0            # 3배 이상 급증
    taker[44] = 200.0 * 0.3       # 테이커 매수 비중 30% = 매도 우위
    bars = bars_from(closes)
    return FlowSeries("X", bars, volume, taker, [])


def test_crash_event_detected_at_sell_spike_bar():
    s = _crash_series()
    events = crash_events(s, start=0)
    assert 44 in events
    assert all(i >= 24 for i in events)


def test_crash_event_requires_taker_sell_dominance():
    s = _crash_series()
    s.taker_buy[44] = s.volume[44] * (CRASH_TAKER_BUY_MAX + 0.05)  # 매수 우위로 바꾸면 사라진다
    assert 44 not in crash_events(s, start=0)


def test_crash_event_ignores_bars_before_start():
    s = _crash_series()
    assert 44 not in crash_events(s, start=45)


def test_crash_event_needs_24h_drop_too():
    closes = [100.0] * 40 + [96.0, 96.0, 96.0, 96.0, 96.0] + [96.0] * 40
    n = len(closes)
    volume = [10.0] * n
    volume[44] = 100.0
    taker = [5.0] * n
    taker[44] = 10.0 * 0.2
    s = FlowSeries("X", bars_from(closes), volume, taker, [])
    assert 44 not in crash_events(s, start=0)  # 4시간 -4%지만 24시간 -5% 조건 미달


def test_crash_signal_has_no_future_leakage():
    """봉 i 이후 데이터를 통째로 바꿔도 i까지의 이벤트 집합은 같아야 한다."""
    s = _crash_series()
    base = crash_events(s, start=0)
    truncated = FlowSeries("X", s.bars[:45], s.volume[:45], s.taker_buy[:45], [None] * 45)
    assert crash_events(truncated, start=0) == [i for i in base if i <= 44]


# --------------------------------------------------------------------------- OI 급감 이벤트

def test_oi_drop_event_needs_price_and_oi():
    n = 60
    closes = [100.0] * n
    closes[44] = 97.0                     # 4봉 전(지수 40) 대비 -3%
    oi = [1000.0] * n
    oi[44] = 960.0                        # OI -4%
    s = FlowSeries("X", bars_from(closes), [10.0] * n, [5.0] * n, oi)
    assert 44 in oi_drop_events(s, start=0)
    s_no_oi_move = FlowSeries("X", bars_from(closes), [10.0] * n, [5.0] * n, [1000.0] * n)
    assert 44 not in oi_drop_events(s_no_oi_move, start=0)
    up = [100.0] * n
    up[44] = 103.0                        # 가격 상승이면 디레버리징이 아니다
    s_up = FlowSeries("X", bars_from(up), [10.0] * n, [5.0] * n, oi)
    assert 44 not in oi_drop_events(s_up, start=0)


def test_oi_drop_event_skips_missing_oi():
    n = 60
    closes = [100.0] * n
    closes[44] = 97.0
    oi = [None] * n
    oi[44] = 960.0
    s = FlowSeries("X", bars_from(closes), [10.0] * n, [5.0] * n, oi)
    assert oi_drop_events(s, start=0) == []


# --------------------------------------------------------------------------- 캐리 랭킹

def test_carry_targets_short_high_funding_long_low():
    rates = {"A": 0.0005, "B": 0.0003, "C": 0.0001, "D": 0.0, "E": -0.0002, "F": -0.0004}
    w = carry_targets(rates, legs=2, min_universe=6)
    assert w == {"A": -0.25, "B": -0.25, "F": 0.25, "E": 0.25}


def test_carry_targets_skips_small_universe():
    assert carry_targets({"A": 0.1, "B": 0.2}, legs=2, min_universe=6) == {}
    # 가장 높은 펀딩이 숏, 가장 낮은 펀딩이 롱
    assert carry_targets({"A": 0.1, "B": 0.2}, legs=1, min_universe=2) == {"B": -0.25, "A": 0.25}


def test_carry_band_keeps_a_held_leg_that_only_slipped_a_rank():
    prev = {"A": -0.25, "B": -0.25, "E": 0.25, "F": 0.25}
    rates = {"A": 0.0009, "C": 0.0008, "B": 0.0007, "D": 0.0006, "G": 0.0005,
             "F": -0.0009, "H": -0.0008, "E": -0.0007, "I": -0.0006, "J": -0.0005}
    without = carry_targets(rates, legs=2, prev=prev, band=None, min_universe=6)
    with_band = carry_targets(rates, legs=2, prev=prev, band=3, min_universe=6)
    assert set(s for s, w in without.items() if w < 0) == {"A", "C"}
    # A(1위)·B(3위)는 밴드 안이라 유지, C는 새로 들어오지 않는다
    assert set(s for s, w in with_band.items() if w < 0) == {"A", "B"}


# --------------------------------------------------------------------------- 캐리 손익·비용

def _carry_fixture(rates_by_symbol, price_path):
    """같은 가격 경로·같은 펀딩을 쓰는 6종목 픽스처(3기간)."""
    symbols = list(rates_by_symbol)
    prices = {s: PriceLookup(bars_from(price_path)) for s in symbols}
    tapes = {s: FundingTape([(T0 + i * 8 * HOUR_MS, rates_by_symbol[s]) for i in range(40)]) for s in symbols}
    return prices, tapes


def test_carry_cost_is_zero_when_the_basket_is_unchanged():
    rates = {"A": 0.001, "B": 0.0009, "C": 0.0002, "D": 0.0001, "E": -0.0008, "F": -0.001}
    prices, tapes = _carry_fixture(rates, [100.0] * 400)
    periods = carry_backtest(prices, tapes, T0 + 8 * HOUR_MS, T0 + 8 * 40 * HOUR_MS, hours=8)
    assert len(periods) >= 3
    assert periods[0].turnover == pytest.approx(1.0)  # 첫 진입 4레그 × 25%
    assert periods[1].turnover == pytest.approx(0.0)
    assert periods[1].cost == pytest.approx(0.0)


def test_carry_short_leg_receives_positive_funding():
    rates = {"A": 0.001, "B": 0.0009, "C": 0.0002, "D": 0.0001, "E": -0.0008, "F": -0.001}
    prices, tapes = _carry_fixture(rates, [100.0] * 400)
    periods = carry_backtest(prices, tapes, T0 + 8 * HOUR_MS, T0 + 8 * 40 * HOUR_MS, hours=8)
    p = periods[1]
    # 가격은 그대로이므로 손익은 펀딩 - 비용. 숏 2레그가 (+)펀딩을 받고 롱 2레그가 (−)펀딩을 낸다.
    assert p.price_pnl == pytest.approx(0.0)
    assert p.funding_pnl > 0
    assert p.net == pytest.approx(p.funding_pnl - p.cost)
    assert p.net > 0


def test_carry_cost_follows_turnover():
    prices = {s: PriceLookup(bars_from([100.0] * 400)) for s in "ABCDEF"}
    tapes = {s: FundingTape([(T0 + i * 8 * HOUR_MS, 0.0001) for i in range(40)]) for s in "ABCDEF"}
    periods = carry_backtest(prices, tapes, T0 + 8 * HOUR_MS, T0 + 8 * 40 * HOUR_MS, hours=8)
    # 모든 심볼의 펀딩이 같으면 랭킹이 이름순으로 고정돼 회전 0 → 첫 진입 이후 비용 없음
    assert periods[0].turnover == pytest.approx(1.0)
    assert all(p.turnover == pytest.approx(0.0) for p in periods[1:])
    assert periods[0].cost == pytest.approx(0.00105 * 1.0)


def test_carry_contrib_sums_to_net():
    rates = {"A": 0.001, "B": 0.0009, "C": 0.0002, "D": 0.0001, "E": -0.0008, "F": -0.001}
    prices, tapes = _carry_fixture(rates, [100.0] * 400)
    for p in carry_backtest(prices, tapes, T0 + 8 * HOUR_MS, T0 + 8 * 40 * HOUR_MS, hours=8):
        assert sum(p.contrib.values()) == pytest.approx(p.net)


def test_carry_skips_period_when_a_held_symbol_has_no_price():
    rates = {"A": 0.001, "B": 0.0009, "C": 0.0002, "D": 0.0001, "E": -0.0008, "F": -0.001}
    prices, tapes = _carry_fixture(rates, [100.0] * 400)
    prices["A"] = PriceLookup(bars_from([100.0] * 20))  # 20봉만 있는 심볼
    periods = carry_backtest(prices, tapes, T0 + 8 * HOUR_MS, T0 + 8 * 40 * HOUR_MS, hours=8)
    assert periods and all(p.ts < T0 + 20 * HOUR_MS for p in periods)


def test_annualise_reports_positive_for_steady_gains():
    out = annualise([0.001, 0.0005] * 548, 1095)
    assert out["annual_return_pct"] > 0 and out["sharpe"] > 0
    flat = annualise([0.0] * 1095, 1095)  # 분산 0이면 샤프는 정의하지 않고 0으로 둔다
    assert flat["sharpe"] == 0.0 and flat["max_drawdown_pct"] == 0.0


# --------------------------------------------------------------------------- 판정 등급

def _trade(bps: float, entry_idx: int = 200) -> Trade:
    return Trade("V3-x", "S", entry_idx, entry_idx + 10, T0 + entry_idx * HOUR_MS, 1,
                 bps / 1e4, 0.0, 0.0021, bps / 1e4 - 0.0021)


def test_verdict_grades():
    from scripts.backtest_runner_ideas_v3 import carry_verdict, trade_verdict, SPEC_BY_NAME

    good = [_trade(50.0) for _ in range(120)]
    pool = pooled({"S": good})
    per_symbol = {s: summarize([t.net for t in good]).to_dict() for s in "ABCDE"}
    pool["by_year"] = {"2022": {"trades": 120, "mean_net_bps": 10.0, "sum_net_pct": 1.0}}
    v = trade_verdict(pool, per_symbol, SPEC_BY_NAME["V3-1a"])
    assert v["gates"]["observations"] and v["gates"]["mean_positive"]
    assert v["grade"] in {"PASS", "FAIL"}

    few = [_trade(50.0) for _ in range(3)]
    pool_few = pooled({"S": few})
    pool_few["by_year"] = {"2022": {"trades": 3, "mean_net_bps": 10.0, "sum_net_pct": 0.1}}
    v_few = trade_verdict(pool_few, {s: summarize([t.net for t in few]).to_dict() for s in "ABCDE"},
                          SPEC_BY_NAME["V3-2a"])
    assert v_few["grade"] == "UNDERPOWERED"

    v_carry = carry_verdict([], summarize([]).to_dict(), annualise([], 1095), {}, {})
    assert v_carry["grade"] == "UNDERPOWERED"


def test_event_sides_marks_every_event():
    assert event_sides([2, 5], 6) == [0, 0, 1, 0, 0, 1]


def test_summarize_p_value_direction():
    big = summarize([0.01] * 50)        # 모두 플러스, 분산 0 → t 정의 불가(0.0), p 0.5
    assert big.p_value == 0.5
    assert summarize([0.01, -0.001] * 30).p_value < 0.01     # 평균이 확실히 플러스
    assert summarize([0.001, -0.001] * 30).p_value > 0.4     # 평균 0 근처
