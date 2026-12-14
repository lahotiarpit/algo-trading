from datetime import date

import numpy as np
import pandas as pd

from services.intraday.vwap_stocks import Cand, add_indicators, load_cfg, run_portfolio, simulate_stock, verdict

C = load_cfg()


def bars(day: str, rows: list[tuple]) -> pd.DataFrame:
    """rows: (hh:mm, open, high, low, close, volume)."""
    return pd.DataFrame([{"ts": pd.Timestamp(f"{day} {t}"), "open": o, "high": h, "low": lo, "close": c, "volume": v}
                         for t, o, h, lo, c, v in rows])


def test_vwap_resets_each_day_and_rel_volume_uses_earlier_sessions():
    c = {**C, "data": {**C["data"], "warmup_sessions": 2}}
    df = pd.concat([bars("2026-12-01", [("09:15", 10, 10, 10, 10, 100), ("09:20", 20, 20, 20, 20, 100)]),
                    bars("2026-12-02", [("09:15", 30, 30, 30, 30, 100), ("09:20", 30, 30, 30, 30, 300)]),
                    bars("2026-12-03", [("09:15", 50, 50, 50, 50, 400), ("09:20", 50, 50, 50, 50, 100)])],
                   ignore_index=True)
    out = add_indicators(df, c)
    assert out.loc[1, "vwap"] == 15 and out.loc[2, "vwap"] == 30            # day 2 starts afresh
    assert np.isnan(out.loc[2, "rel_vol"])                                  # only 1 earlier session
    assert out.loc[4, "rel_vol"] == 4.0 and out.loc[5, "rel_vol"] == 0.5    # 400/avg(100,100), 100/avg(100,300)


def _day(path):
    """Signal on bar index 2 (09:25), entry next bar; path rows from 09:30."""
    head = [("09:15", 100, 100.2, 99.8, 100, 1), ("09:20", 100, 100.2, 99.7, 100, 1), ("09:25", 100, 100.3, 99.9, 100.1, 1)]
    times = [f"{9 + (30 + 5 * i) // 60:02d}:{(30 + 5 * i) % 60:02d}" for i in range(len(path))]
    df = bars("2026-12-10", head + [(t, *p) for t, p in zip(times, path)])
    df["day"], df["hhmm"], df["rel_vol"] = df.ts.dt.date, df.ts.dt.strftime("%H:%M"), 2.0
    sig = pd.Series(0, index=df.index)
    sig[2] = 1
    return df, sig


def test_long_target_stop_tie_and_gap():
    c = C
    # entry 100.0 (no slippage); stop = min low of bars 0..2 = 99.7 -> risk 0.3; target 100.6
    df, sig = _day([(100.0, 100.7, 99.9, 100.6, 1)])
    t = simulate_stock("X", df, sig, c, 0)[0]
    assert (t.reason, round(t.exit, 2), round(t.stop, 2)) == ("TARGET", 100.6, 99.7)
    df, sig = _day([(100.0, 100.7, 99.6, 100.0, 1)])                       # touches both: count the stop
    assert simulate_stock("X", df, sig, c, 0)[0].reason == "STOP"
    df, sig = _day([(100.0, 100.1, 99.9, 100.0, 1), (99.0, 99.2, 98.8, 99.0, 1)])   # gaps below the stop
    t = simulate_stock("X", df, sig, c, 0)[0]
    assert t.reason == "STOP" and t.exit == 99.0
    t = simulate_stock("X", df, sig, c, 0.1)[0]                             # slippage on both fills
    assert round(t.entry, 3) == 100.1 and round(t.exit, 3) == round(99.0 * 0.999, 3)


def _cand(sym, minute, exit_minute, rv=2.0):
    ts = lambda m: pd.Timestamp("2026-12-10 10:00") + pd.Timedelta(minutes=m)  # noqa: E731
    return Cand(sym, date(2026, 12, 10), 1, ts(minute), ts(exit_minute), 100.0, 99.0, 101.0, "TARGET", rv)


def test_portfolio_limits_and_one_trade_per_stock_day():
    c = {**C, "portfolio": {**C["portfolio"], "max_open": 2}}
    cands = [_cand("A", 0, 30), _cand("B", 0, 30, rv=3), _cand("C", 0, 30, rv=1),   # C: no slot
             _cand("A", 40, 60), _cand("D", 40, 60)]                                  # A again: same day
    tr = run_portfolio(cands, c)
    assert list(tr.symbol) == ["B", "A", "D"]
    assert list(tr.qty[:2]) == [5000, 5000]          # 0.5% of 10L / ₹1 risk, under the 5x exposure cap
    assert tr.qty[2] > 5000                          # sized off equity after the two wins


def test_verdict_needs_every_check():
    good = {"expectancy_r": 0.1, "t_stat": 2.5, "profit_factor": 1.3, "first_half_net_inr": 1, "second_half_net_inr": 1,
            "portfolio_return_pct": 3, "max_drawdown_pct": -4}
    assert verdict(good)["passed"]
    assert not verdict({**good, "second_half_net_inr": -1})["passed"]


def test_score_is_25_per_condition_and_fires_on_first_100():
    from services.intraday.vwap_stocks import scores, signals
    df = pd.DataFrame({"close": [101, 101, 101, 99], "vwap": [100, 100, 100, 100], "rsi": [60, 60, 60, 40],
                       "ema_f": [10, 11, 11, 9], "ema_s": [10.5, 10, 10, 10], "rel_vol": [2, 2, 2, 2],
                       "day": [date(2026, 12, 10)] * 4, "hhmm": ["09:30", "09:35", "09:40", "09:45"]})
    bull, bear = scores(df)
    assert list(bull) == [75, 100, 100, 25] and list(bear) == [50, 25, 25, 100]   # volume counts for both
    assert list(signals(df, C, "score")) == [0, 1, 0, -1]      # only when 100 is first reached


def test_score6_weights_and_needs_all_six():
    from services.intraday.vwap_stocks import scores6, signals
    base = {"close": [101, 101, 101], "vwap": [100] * 3, "rsi": [60] * 3, "ema_f": [11] * 3, "ema_s": [10] * 3,
            "rel_vol": [2] * 3, "day": [date(2026, 12, 10)] * 3, "hhmm": ["09:30", "09:35", "09:40"]}
    df = pd.DataFrame({**base, "macd": [1, 1, 1], "macd_sig": [2, 0.5, 0.5], "adx": [30, 20, 30]})
    bull, bear = scores6(df)
    assert list(bull) == [90, 90, 100] and list(bear) == [40, 20, 30]   # MACD / ADX worth 10 each
    assert list(signals(df, C, "score6")) == [0, 0, 1]


def test_supertrend_flips_and_score7_weights():
    from services.intraday.vwap_stocks import scores7, supertrend_up
    up = list(range(100, 140)) + list(range(140, 100, -2))
    s = pd.Series(up, dtype=float)
    st = supertrend_up(s + 0.5, s - 0.5, s, 10, 3.0)
    assert st.iloc[35] and not st.iloc[-1]                       # bullish in the rise, bearish after the fall
    df = pd.DataFrame({"close": [101, 101], "vwap": [100, 100], "ema_f": [11, 11], "ema_s": [10, 10],
                       "rsi": [56, 58], "macd": [2, 2], "macd_sig": [1, 1.2], "adx": [25, 25], "pdi": [30, 30],
                       "mdi": [10, 10], "rel_vol": [2, 2], "st_up": [True, True]})
    bull, _ = scores7(df)
    assert list(bull) == [65, 80]        # bar 0: no previous RSI/histogram to rise from; bar 1: MACD hist fell (-20)


def test_resample_to_15_minutes_from_0915():
    from services.intraday.vwap_stocks import resample
    rows = [(f"09:{m:02d}", 100 + i, 101 + i, 99 + i, 100.5 + i, 10) for i, m in enumerate(range(15, 60, 5))]
    out = resample(bars("2026-12-10", rows), 15)
    assert list(out.ts.dt.strftime("%H:%M")) == ["09:15", "09:30", "09:45"]
    first = out.iloc[0]
    assert (first.open, first.high, first.low, first.close, first.volume) == (100, 103, 99, 102.5, 30)


def test_target_override_3r():
    df, sig = _day([(100.0, 100.7, 99.9, 100.6, 1), (100.6, 101.0, 100.5, 100.9, 1)])
    assert simulate_stock("X", df, sig, C, 0)[0].reason == "TARGET"                 # 2R = 100.6
    t = simulate_stock("X", df, sig, C, 0, target_r=3.0)[0]                          # 3R = 100.9
    assert t.reason == "TARGET" and round(t.exit, 2) == 100.9
