import numpy as np
import pandas as pd

from services.backtester.costs import CostModel
from services.research.rebalance import Frames
from services.research.results_drift import P, build_events, run

ZERO = CostModel(brokerage_pct=0, brokerage_cap_inr=0, stt_pct=0, exchange_txn_pct=0, sebi_pct=0,
                 stamp_duty_buy_pct=0, gst_pct=0, dp_charge_per_sell_inr=0, slippage_bps=0,
                 max_adv_participation_pct=2)


def setup(after):
    """100 flat sessions, results on session 80 (+5% and +5% on sessions 80-81, 3x volume), then `after`."""
    n0 = 80
    px = [100.0] * n0 + [105.0, 110.25] + after
    vol = [1000.0] * n0 + [3000.0, 3000.0] + [1000.0] * len(after)
    dates = pd.bdate_range("2020-01-01", periods=len(px))
    C = pd.DataFrame({1: px}, index=dates)
    O = C.shift(1).fillna(C)
    fr = Frames(dates, O, C, C.ffill(), pd.DataFrame({1: True}, index=dates), pd.DataFrame({1: 1e9}, index=dates),
                C.notna().cumsum(), pd.Series(1000.0, index=dates), pd.Series(np.nan, index=dates), {1: "AAA"})
    V = pd.DataFrame({1: vol}, index=dates)
    ev = build_events(fr, V, pd.DataFrame({"symbol": ["AAA"], "results_date": [dates[n0].date().isoformat()]}))
    return fr, ev, dates


def test_event_measures_two_day_reaction_vs_flat_market():
    fr, ev, _ = setup([111.0] * 30)
    e = ev.iloc[0]
    assert e.i0 == 80 and round(e.ar, 2) == 10.25 and e.vr == 3.0 and e.prev_close == 100.0


def test_enters_open_of_session_two_and_exits_after_hold():
    fr, ev, dates = setup(list(np.linspace(111, 120, 30)))
    tr = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"]
    t = tr.iloc[0]
    assert t.entry_date == dates[82] and t.entry_price == 110.25       # session +2 open = session +1 close here
    assert t.exit_reason == "TIME" and t.bars_held == 20


def test_gap_erased_exit_and_threshold():
    fr, ev, dates = setup([108.0, 103.0, 99.0] + [99.0] * 20)
    tr = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"]
    assert tr.iloc[0].exit_reason == "GAP_ERASED" and tr.iloc[0].exit_date == dates[85]   # close 99 < 100 on +4
    assert run(fr, ev, P(12, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"].empty   # +10.25% < 12%


def test_short_after_bad_results_profits_when_it_keeps_falling_and_exits_if_gap_erased():
    n0 = 80
    def frame(after):
        px = [100.0] * n0 + [95.0, 90.25] + after
        vol = [1000.0] * n0 + [3000.0, 3000.0] + [1000.0] * len(after)
        dates = pd.bdate_range("2020-01-01", periods=len(px))
        C = pd.DataFrame({1: px}, index=dates)
        fr = Frames(dates, C.shift(1).fillna(C), C, C.ffill(), pd.DataFrame({1: True}, index=dates),
                    pd.DataFrame({1: 1e9}, index=dates), C.notna().cumsum(), pd.Series(1000.0, index=dates),
                    pd.Series(np.nan, index=dates), {1: "AAA"})
        ev = build_events(fr, pd.DataFrame({1: vol}, index=dates),
                          pd.DataFrame({"symbol": ["AAA"], "results_date": [dates[n0].date().isoformat()]}), {"AAA"})
        return fr, ev, dates
    fr, ev, dates = frame(list(np.linspace(90, 80, 30)))
    res = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])
    t = res["trades"].iloc[0]
    assert t.side == "SHORT" and t.entry_price == 90.25 and t.exit_reason == "TIME" and t.net_pnl > 0
    assert run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1], "long")["trades"].empty
    fr, ev, dates = frame([95.0, 101.0] + [101.0] * 20)                       # closes above 100: move undone
    t = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"].iloc[0]
    assert t.exit_reason == "GAP_ERASED" and t.net_pnl < 0
    ev2 = ev.assign(fno=False)                                                # not an F&O stock: no short
    assert run(fr, ev2, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"].empty


def test_hedged_short_earns_only_underperformance_vs_nifty():
    """Stock and NIFTY both rise 10% after entry: the unhedged short loses ~10%, the hedged one ~0 before costs."""
    n0 = 80
    px = [100.0] * n0 + [95.0, 90.25] + [90.25 * (1 + 0.1 * k / 29) for k in range(30)]
    vol = [1000.0] * n0 + [3000.0, 3000.0] + [1000.0] * 30
    dates = pd.bdate_range("2020-01-01", periods=len(px))
    C = pd.DataFrame({1: px}, index=dates)
    bench = pd.Series([1000.0] * (n0 + 2) + [1000.0 * (1 + 0.1 * k / 29) for k in range(30)], index=dates)
    fr = Frames(dates, C.shift(1).fillna(C), C, C.ffill(), pd.DataFrame({1: True}, index=dates),
                pd.DataFrame({1: 1e9}, index=dates), C.notna().cumsum(), bench, pd.Series(np.nan, index=dates), {1: "AAA"})
    ev = build_events(fr, pd.DataFrame({1: vol}, index=dates),
                      pd.DataFrame({"symbol": ["AAA"], "results_date": [dates[n0].date().isoformat()]}), {"AAA"})
    bopen = bench.shift(1).fillna(bench).values
    plain = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1])["trades"].iloc[0]
    hedged = run(fr, ev, P(4, 20), ZERO, 1_000_000, dates[60], dates[-1], bench_open=bopen)["trades"].iloc[0]
    assert plain.net_pnl < -5000 and abs(hedged.net_pnl) < 600          # ~10% of ₹1 lakh lost vs about flat
