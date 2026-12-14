from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from services.intraday.costs import FuturesCosts
from services.intraday.data import Day, Sessions, build_sessions
from services.intraday.engine import (LONG, SHORT, Context, EngineConfig, Entry, Exit, IntradayBacktester,
                                      MoveStop, Strategy)
from services.intraday.metrics import summarize
from services.intraday.run import holdout_start
from services.intraday.strategies import make

D = date(2026, 1, 5)
NOCOST = FuturesCosts(0, 0, 0, 0, 0, 0, 0)


def day(bars, d=D, step=5):
    """bars: list of (o, h, l, c) starting 09:15, ``step`` minutes apart."""
    t0 = datetime.combine(d, time(9, 15))
    times = np.array([(t0 + timedelta(minutes=step * k)).time() for k in range(len(bars))])
    a = np.array(bars, dtype=float)
    return Day(d, times, a[:, 0], a[:, 1], a[:, 2], a[:, 3])


def flat(n, px=100.0):
    return [(px, px + 0.5, px - 0.5, px)] * n


def cfg(**kw):
    base = dict(capital_inr=1_000_000, lot_size=10, slippage_points=0.0, sizing_mode="fixed", lots=1,
                max_trades_per_day=5)
    base.update(kw)
    return EngineConfig(**base)


class Script(Strategy):
    """Returns pre-set actions at given bar indexes."""
    bar_minutes = 5

    def __init__(self, actions):
        self.actions, self.seen = actions, []

    def on_bar(self, ctx):
        self.seen.append((ctx.i, len(ctx.bars()["close"])))
        return self.actions.get(ctx.i, [])


def run(bars_or_days, actions, **kw):
    days = bars_or_days if isinstance(bars_or_days[0], Day) else [day(bars_or_days)]
    s = Script(actions)
    res = IntradayBacktester(cfg(**kw), kw.pop("costs", NOCOST) if "costs" in kw else NOCOST).run(
        Sessions(days, 5), s)
    return res, s


def test_costs_match_hand_calculation():
    c = FuturesCosts()
    # buy 65 @ 25,000: turnover 16.25 L; brokerage capped at 20
    turnover = 25_000 * 65
    exp_buy = 20 + turnover * 0.00173 / 100 + turnover * 0.0001 / 100 + turnover * 0.002 / 100 \
        + (20 + turnover * 0.00173 / 100 + turnover * 0.0001 / 100) * 0.18
    assert c.charges(25_000, 65, is_buy=True) == pytest.approx(exp_buy)
    exp_sell = 20 + turnover * 0.00173 / 100 + turnover * 0.0001 / 100 + turnover * 0.02 / 100 \
        + (20 + turnover * 0.00173 / 100 + turnover * 0.0001 / 100) * 0.18
    assert c.charges(25_000, 65, is_buy=False) == pytest.approx(exp_sell)
    assert c.charges(100, 1, True) < 20 * 1.18      # small order: 0.03% brokerage, not the cap


def test_build_sessions_resamples_and_drops_short_days():
    idx = pd.date_range("2026-01-05 09:15", periods=375, freq="1min")
    full = pd.DataFrame({"open": np.arange(375.0), "high": np.arange(375.0) + 1,
                         "low": np.arange(375.0) - 1, "close": np.arange(375.0) + 0.5}, index=idx)
    short = full.iloc[:60].copy()
    short.index = pd.date_range("2026-01-06 18:15", periods=60, freq="1min")     # Muhurat-like
    s = build_sessions(pd.concat([full, short]), bar_minutes=5, min_bars_per_day=300)
    assert [d.day for d in s.days] == [date(2026, 1, 5)] and s.dropped == {date(2026, 1, 6): 60}
    d = s.days[0]
    assert len(d) == 75 and d.times[0] == time(9, 15) and d.times[1] == time(9, 20) and d.times[-1] == time(15, 25)
    assert (d.o[1], d.h[1], d.l[1], d.c[1]) == (5.0, 10.0, 4.0, 9.5)


def test_market_entry_fills_next_open_and_strategy_never_sees_the_future():
    bars = flat(75)
    bars[1] = (101, 101.5, 100.5, 101)
    res, s = run(bars, {0: [Entry(LONG, stop=90)]}, slippage_points=0.5)
    t = res.trades.iloc[0]
    assert t.entry_time == time(9, 20) and t.entry_price == 101.5           # bar 1 open + slippage
    assert all(i + 1 == n for i, n in s.seen)                               # only bars up to i visible
    assert t.exit_reason == "SQUARE_OFF" and t.exit_time == time(15, 15) and t.exit_price == 99.5


def test_stop_entry_triggers_at_trigger_or_gap_open():
    bars = flat(75)
    bars[2] = (100, 103, 99.8, 102)                     # trades through 102 trigger
    res, _ = run(bars, {0: [Entry(LONG, stop=95, trigger=102)]})
    assert res.trades.iloc[0].entry_price == 102 and res.trades.iloc[0].entry_time == time(9, 25)
    bars = flat(75)
    bars[2] = (104, 105, 103.5, 104.5)                  # gapped above the trigger
    res, _ = run(bars, {0: [Entry(LONG, stop=95, trigger=102)]})
    assert res.trades.iloc[0].entry_price == 104


def test_stop_fill_and_gap_through_stop():
    bars = flat(75)
    bars[3] = (100, 100.2, 97, 98)
    res, _ = run(bars, {0: [Entry(LONG, stop=98.5)]}, slippage_points=0.5)
    t = res.trades.iloc[0]
    assert t.exit_reason == "STOP" and t.exit_price == 98.0                 # 98.5 - slippage
    bars = flat(75)
    bars[3] = (96, 96.5, 95, 96)
    res, _ = run(bars, {0: [Entry(LONG, stop=98.5)]})
    assert res.trades.iloc[0].exit_reason == "STOP_GAP" and res.trades.iloc[0].exit_price == 96


def test_stop_and_target_in_same_bar_assumes_stop():
    bars = flat(75)
    bars[3] = (100, 106, 94, 100)
    res, _ = run(bars, {0: [Entry(LONG, stop=95, target=105)]})
    assert res.trades.iloc[0].exit_reason == "STOP"


def test_target_not_assumed_on_entry_bar_but_stop_is():
    bars = flat(75)
    bars[1] = (100, 106, 99.5, 105)                     # entry bar reaches the target
    bars[2] = (105, 105.5, 104, 105)
    res, _ = run(bars, {0: [Entry(LONG, stop=95, target=105)]})
    t = res.trades.iloc[0]
    assert t.exit_time == time(9, 25) and t.exit_reason == "TARGET" and t.exit_price == 105
    bars = flat(75)
    bars[1] = (100, 100.5, 94, 96)                      # entry bar also hits the stop
    res, _ = run(bars, {0: [Entry(LONG, stop=95)]})
    assert res.trades.iloc[0].exit_time == time(9, 20) and res.trades.iloc[0].exit_reason == "STOP"


def test_short_trade_pnl_and_signal_exit():
    bars = flat(75)
    bars[1] = (100, 100.2, 99.8, 100)
    bars[3] = (95, 95.5, 94.5, 95)
    res, _ = run(bars, {0: [Entry(SHORT, stop=103)], 2: [Exit("SIGNAL")]})
    t = res.trades.iloc[0]
    assert t.side == "SHORT" and t.exit_reason == "SIGNAL" and t.exit_price == 95
    assert t.gross_pnl == pytest.approx(5 * 10) and t.r_multiple == pytest.approx(5 / 3)


def test_move_stop_only_tightens():
    bars = flat(75)
    bars[5] = (100, 100.2, 99.0, 99.5)
    res, _ = run(bars, {0: [Entry(LONG, stop=90)], 2: [MoveStop(80)], 3: [MoveStop(99.2)]})
    assert res.trades.iloc[0].exit_reason == "STOP" and res.trades.iloc[0].exit_price == 99.2


def test_entry_cutoffs_and_trade_limit():
    n = 75                                               # 09:15 .. 15:25
    late = {i: [Entry(LONG, stop=90)] for i in range(n) if day(flat(n)).times[i] >= time(14, 40)}
    res, _ = run(flat(n), late)
    assert res.trades.empty and res.skipped["after_last_entry"] > 0
    acts = {0: [Entry(LONG, stop=90)], 1: [Exit()], 3: [Entry(LONG, stop=90)], 4: [Exit()],
            6: [Entry(LONG, stop=90)]}
    res, _ = run(flat(n), acts, max_trades_per_day=2)
    assert len(res.trades) == 2 and res.skipped["max_trades"] == 1


def test_risk_sizing_and_size_zero():
    # equity 1,000,000, risk 0.5% = 5,000; risk per lot = (100-95 + 2*1) * 10 = 70 -> 71 lots, capped at 10
    res, _ = run(flat(75), {0: [Entry(LONG, stop=95)]}, sizing_mode="risk", slippage_points=1.0)
    assert res.trades.iloc[0].lots == 10
    res, _ = run(flat(75), {0: [Entry(LONG, stop=95)]}, sizing_mode="risk", lot_size=2000)
    assert res.trades.empty and res.skipped["size_zero"] == 1


def test_costs_reduce_pnl_and_daily_equity_compounds():
    d1, d2 = day(flat(75)), day(flat(75), d=date(2026, 1, 6))
    s = Script({0: [Entry(LONG, stop=90)]})
    res = IntradayBacktester(cfg(), FuturesCosts()).run(Sessions([d1, d2], 5), s)
    assert len(res.trades) == 2 and (res.trades.net_pnl < 0).all()          # flat price: costs only
    assert res.daily.equity.iloc[-1] == pytest.approx(1_000_000 + res.trades.net_pnl.sum())
    m = summarize(res, 1_000_000)
    assert m["trade_count"] == 2 and m["sessions"] == 2 and m["exit_reasons"] == {"SQUARE_OFF": 2}


def test_orb_enters_on_close_beyond_range_with_mid_stop():
    bars = flat(75)
    bars[0], bars[1], bars[2] = (100, 102, 99, 101), (101, 101.5, 98, 99), (99, 100, 98.5, 100)  # range 98-102
    bars[3] = (100, 103, 99.5, 102.5)                    # closes above 102
    bars[4] = (102.6, 104, 102.4, 103.5)
    strat = make("orb", {"range_minutes": "15"})
    res = IntradayBacktester(cfg(), NOCOST).run(Sessions([day(bars)], 5), strat)
    t = res.trades.iloc[0]
    assert t.side == "LONG" and t.entry_time == time(9, 35) and t.entry_price == 102.6 and t.initial_stop == 100


def test_holdout_start():
    assert holdout_start(date(2026, 12, 3), 12) == date(2025, 12, 3)


def test_context_prev_day_levels():
    seen = {}

    class P(Strategy):
        def on_bar(self, ctx: Context):
            seen[ctx.day.day] = ctx.prev_day
            return []
    d1 = day([(100, 110, 90, 105)] + flat(74, 105))
    d2 = day(flat(75), d=date(2026, 1, 6))
    IntradayBacktester(cfg(), NOCOST).run(Sessions([d1, d2], 5), P())
    assert seen[D] is None and seen[date(2026, 1, 6)] == {"open": 100, "high": 110, "low": 90, "close": 105}


def test_run_stops_when_account_is_wiped_out():
    losing = [(100, 100.5, 99.5, 100)] + [(100, 100.2, 49, 50)] + flat(73, 50)
    days = [day(losing, d=date(2026, 1, 5) + timedelta(days=k)) for k in range(3)]
    s = Script({0: [Entry(LONG, stop=10)]})
    res = IntradayBacktester(cfg(capital_inr=100, lots=1, margin_pct=0.01), NOCOST).run(Sessions(days, 5), s)
    assert res.ruined_on == date(2026, 1, 5) and len(res.daily) == 1
    m = summarize(res, 100)
    assert m["ruined_on"] == "2026-01-05" and "sharpe" not in m and m["total_return_pct"] < -100


def test_margin_caps_lots():
    # price 100 x lot 10 x 12% = 120 margin per lot; capital 1,000 -> at most 8 lots even if risk allows more
    res, _ = run(flat(75), {0: [Entry(LONG, stop=99)]}, capital_inr=1_000, sizing_mode="risk", risk_pct=100,
                 max_lots=50)
    assert res.trades.iloc[0].lots == 8
