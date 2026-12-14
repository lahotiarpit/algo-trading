import numpy as np
import pandas as pd

from services.backtester.costs import CostModel
from services.research.pullback import P, Signals, run
from services.research.rebalance import Frames

ZERO = CostModel(brokerage_pct=0, brokerage_cap_inr=0, stt_pct=0, exchange_txn_pct=0, sebi_pct=0,
                 stamp_duty_buy_pct=0, gst_pct=0, dp_charge_per_sell_inr=0, slippage_bps=0,
                 max_adv_participation_pct=2)


def frames(close: np.ndarray, member=True) -> Frames:
    dates = pd.bdate_range("2020-01-01", periods=len(close))
    C = pd.DataFrame({1: close}, index=dates)
    O = C.shift(1).fillna(C)                        # open = previous close (no gaps)
    V = pd.DataFrame({1: 1e9}, index=dates)         # very liquid: the 2% volume cap never binds
    return Frames(dates, O, C, C.ffill(), pd.DataFrame({1: member}, index=dates), V, C.notna().cumsum(),
                  C[1], C[1].rolling(200).mean(), {1: "AAA"})


def uptrend_with_dip():
    px = list(np.linspace(100, 200, 230))
    px += [196, 192, 188]                           # 3-day drop: RSI(2) collapses, still far above SMA200
    px += [190, 194, 199, 203] + list(np.linspace(204, 220, 20))
    return np.array(px)


def test_buys_next_open_after_oversold_and_sells_next_open_above_sma5():
    fr = frames(uptrend_with_dip())
    res = run(fr, Signals.build(fr), P(10, "sma5"), ZERO, 1_000_000, fr.dates[210], fr.dates[-1])
    tr = res["trades"]
    first = tr.iloc[0]
    from services.feature_engine.indicators import rsi
    r2 = rsi(fr.C[1], 2)
    setup = next(i for i in range(210, len(r2)) if r2.iloc[i] < 10)
    assert setup == 230                                     # one sharp drop after a steady rise is enough
    assert first.entry_date == fr.dates[setup + 1]          # filled at the next session's open
    assert first.exit_reason == "EXIT_SMA5"
    xi = list(fr.dates).index(first.exit_date)
    sma5 = fr.C[1].rolling(5).mean()
    assert fr.C[1].iloc[xi - 1] > sma5.iloc[xi - 1]         # signal on the close before the exit day
    assert all(fr.C[1].iloc[k] <= sma5.iloc[k] for k in range(setup + 1, xi - 1))   # not earlier
    assert first.exit_price == fr.O[1].iloc[xi]             # sold at that day's open
    assert first.qty * first.entry_price <= 100_000 + 200                          # 10% of equity


def test_no_entry_below_200_day_average_or_outside_universe():
    down = np.concatenate([np.linspace(200, 100, 230), [96, 92, 88, 90, 95]])
    fr = frames(down)
    assert run(fr, Signals.build(fr), P(10, "sma5"), ZERO, 1_000_000, fr.dates[210], fr.dates[-1])["trades"].empty
    fr2 = frames(uptrend_with_dip(), member=False)
    assert run(fr2, Signals.build(fr2), P(10, "sma5"), ZERO, 1_000_000, fr2.dates[210], fr2.dates[-1])["trades"].empty


def test_time_stop_after_ten_sessions():
    px = list(np.linspace(100, 200, 230)) + [196, 192, 188] + list(np.linspace(187, 180, 15))   # never recovers above SMA5
    fr = frames(np.array(px))
    tr = run(fr, Signals.build(fr), P(10, "rsi70"), ZERO, 1_000_000, fr.dates[210], fr.dates[-1])["trades"]
    assert tr.iloc[0].exit_reason == "TIME_STOP" and tr.iloc[0].bars_held == 11
