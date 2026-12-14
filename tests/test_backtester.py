import math

import pandas as pd
import pytest

from services.backtester import metrics as met
from services.backtester.costs import CostModel
from services.backtester.data import Panel
from services.backtester.engine import Backtest
from services.backtester.run import folds
from services.backtester.strategy import StrategyParams, VcpPositionalStrategy
from services.risk_engine.risk import RiskConfig

STOCK, BENCH = 1, 99
NO_COST = CostModel(stt_pct=0, exchange_txn_pct=0, sebi_pct=0, stamp_duty_buy_pct=0, gst_pct=0,
                    dp_charge_per_sell_inr=0, slippage_bps=0, max_adv_participation_pct=100)


def test_cost_model_matches_hand_calculation():
    c = CostModel()
    buy = c.charges("BUY", 100, 1000.0)    # turnover 1,00,000
    exch, sebi = 100_000 * 0.00297 / 100, 100_000 * 0.0001 / 100
    expected_buy = 100.0 + 15.0 + exch + sebi + (exch + sebi) * 0.18   # STT 0.1% + stamp 0.015%
    assert buy == pytest.approx(expected_buy)
    sell = c.charges("SELL", 100, 1000.0)
    assert sell == pytest.approx(100.0 + exch + sebi + (exch + sebi) * 0.18 + 15.93)
    assert c.slipped("BUY", 100) == pytest.approx(100.1) and c.slipped("SELL", 100) == pytest.approx(99.9)


def make_panel(rows):
    """rows: list of (open, high, low, close) for the stock; bench is flat."""
    idx = pd.bdate_range("2024-01-01", periods=len(rows))
    o, h, l, c = zip(*rows)
    df = pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": 1e6}, index=idx)
    bench = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0.0}, index=idx)
    return Panel({STOCK: df, BENCH: bench}, BENCH, {STOCK: "TEST", BENCH: "NIFTY 50"}, {STOCK: "IT"}, idx, "t")


def run(rows, signal_day=0, pivot=100.0, stop=95.0, params=None, costs=NO_COST, capital=1_000_000,
        risk=None, avg_value20=None):
    panel = make_panel(rows)
    cands = pd.DataFrame([{"date": panel.calendar[signal_day], "token": STOCK, "score": 90.0, "pivot": pivot,
                           "stop_ref": stop, "contractions": 3, "breakout_distance_pct": 1.0,
                           "atr14_pct": 2.0, "avg_value20": avg_value20}])
    closes = pd.DataFrame({STOCK: panel.bars[STOCK]["close"]}).reindex(panel.calendar)
    p = params or StrategyParams(min_score=70, exit_ma=200, max_stop_pct=8.0)
    strat = VcpPositionalStrategy(p, cands, closes)
    bt = Backtest(panel, strat, risk or RiskConfig(max_single_position_pct=100), costs, capital,
                  panel.calendar[0], panel.calendar[-1], max_chase_pct=p.max_chase_pct,
                  entry_validity_days=p.entry_validity_days, breakeven_at_r=p.breakeven_at_r,
                  entry_mode=p.entry_mode)
    return bt.run()


FLAT = (99.0, 99.5, 98.5, 99.0)


def test_no_look_ahead_fill_is_next_session_at_trigger():
    # Signal day itself trades through the pivot; that must NOT fill (decision made at its close).
    rows = [(99, 101, 98, 99), (99.5, 101, 99, 100.5), (100.5, 101, 100, 100.8)] + [FLAT] * 0
    res = run(rows)
    t = res.trades.iloc[0]
    assert t["entry_date"] == pd.Timestamp("2024-01-02")
    assert t["entry_price"] == pytest.approx(100.0)          # max(open 99.5, trigger 100)
    assert t["exit_reason"] == "END_OF_TEST"


def test_gap_up_fills_at_open_but_no_chasing_beyond_limit():
    assert run([FLAT, (102, 103, 101.5, 102.5), FLAT]).trades.iloc[0]["entry_price"] == pytest.approx(102.0)
    res = run([FLAT, (104, 105, 103.5, 104.5), FLAT])      # open 4% above pivot > 3% chase limit
    assert res.trades.empty and res.orders.get("cancelled_chase") == 1


def test_stop_gap_fills_at_open_not_stop():
    rows = [FLAT, (100, 101, 99.5, 100.5), (93, 94, 92, 93.5)]
    t = run(rows).trades.iloc[0]
    assert t["exit_reason"] == "STOP_GAP" and t["exit_price"] == pytest.approx(93.0)


def test_intraday_stop_fills_at_stop():
    rows = [FLAT, (100, 101, 99.5, 100.5), (99, 99.5, 94.0, 96)]
    t = run(rows).trades.iloc[0]
    assert t["exit_reason"] == "STOP" and t["exit_price"] == pytest.approx(95.0)
    assert t["r_multiple"] == pytest.approx(-1.0)


def test_entry_day_touching_stop_is_stopped_same_day():
    t = run([FLAT, (99.5, 101, 94.5, 97)]).trades.iloc[0]
    assert t["exit_reason"] == "STOP_SAME_DAY"


def test_signal_expires_after_validity():
    res = run([FLAT] * 8, params=StrategyParams(entry_validity_days=3, exit_ma=200))
    assert res.trades.empty and res.orders.get("expired") == 1


def test_exit_on_close_below_ma_fills_next_open():
    rows = [FLAT, (100, 101, 99.5, 101), (101, 102, 100.5, 101.5), (101, 101.2, 96.5, 97), (97.5, 98, 97, 97.5)]
    t = run(rows, params=StrategyParams(exit_ma=3, max_stop_pct=8)).trades.iloc[0]
    assert t["exit_reason"] == "CLOSE_BELOW_SMA3"
    assert t["exit_date"] == pd.Timestamp("2024-01-05") and t["exit_price"] == pytest.approx(97.5)


def test_position_sizing_uses_risk_engine_and_caps():
    rows = [FLAT, (100, 101, 99.5, 100.5)]
    # Sized at the worst allowed fill: trigger 100 + 3% chase = 103 vs stop 95 -> 8/share -> 625.
    assert run(rows).trades.iloc[0]["qty"] == 625
    no_chase = StrategyParams(max_chase_pct=0.0, exit_ma=200, max_stop_pct=8.0)
    # 0.5% of 10L = 5,000 risk; 5 per share risk -> 1,000 shares (100% single-position cap).
    assert run(rows, params=no_chase).trades.iloc[0]["qty"] == 1000
    # Default 20% single-position cap: 2,00,000 / 100 = 2,000 > 1,000, still 1,000; tighter stop hits the cap.
    assert run(rows, stop=99.0, risk=RiskConfig(), params=no_chase).trades.iloc[0]["qty"] == 2000
    # ADV cap: 2% of 20-day traded value 5,00,000 = 10,000 / 100 = 100 shares.
    costs = CostModel(**{**NO_COST.__dict__, "max_adv_participation_pct": 2.0})
    assert run(rows, costs=costs, avg_value20=500_000, params=no_chase).trades.iloc[0]["qty"] == 100


def test_costs_reduce_pnl():
    rows = [FLAT, (100, 101, 99.5, 100.5), (100.5, 101, 100, 100.5)]
    gross = run(rows).trades.iloc[0]["net_pnl"]
    net = run(rows, costs=CostModel()).trades.iloc[0]
    assert net["net_pnl"] < gross and net["costs"] > 0


def test_metrics_on_known_curve():
    idx = pd.bdate_range("2020-01-01", periods=505)
    eq = pd.Series([100.0 * (1.10 ** (i / 504)) for i in range(505)], index=idx)
    eq.iloc[200:260] = eq.iloc[199] * 0.9  # a 10% drawdown
    trades = pd.DataFrame({"net_pnl": [100, -50, 200], "return_pct": [2, -1, 4], "r_multiple": [1, -0.5, 2],
                           "bars_held": [10, 5, 20], "costs": [1, 1, 1], "entry_price": [100] * 3, "qty": [10] * 3})
    m = met.compute(eq, trades)
    assert m["max_drawdown_pct"] == pytest.approx(-10.0, abs=0.01)
    assert m["profit_factor"] == pytest.approx(6.0) and m["win_rate_pct"] == pytest.approx(66.6667, abs=1e-3)
    assert m["expectancy_r"] == pytest.approx(2.5 / 3, abs=1e-4)  # metrics are rounded to 4 dp
    years = (idx[-1] - idx[0]).days / 365.25  # CAGR uses calendar time (~1.93y here)
    assert m["cagr_pct"] == pytest.approx((1.10 ** (1 / years) - 1) * 100, abs=1e-3)


def test_walk_forward_folds_roll_and_stop_before_holdout():
    f = folds(pd.Timestamp("2018-01-01"), pd.Timestamp("2025-11-30"), 3, 1)
    assert f[0][0] == pd.Timestamp("2018-01-01") and f[0][2] == pd.Timestamp("2021-01-01")
    assert all(te_e <= pd.Timestamp("2025-11-30") for *_, te_e in f)
    assert all(f[i + 1][2] > f[i][3] for i in range(len(f) - 1))  # test windows never overlap
    assert len(f) == 5


EARLY = StrategyParams(min_score=70, exit_ma=200, max_stop_pct=8.0, entry_mode="early")


def test_early_entry_buys_next_open_below_the_pivot():
    t = run([FLAT, (97.0, 98, 96.5, 97.5), FLAT], params=EARLY).trades.iloc[0]
    assert t["entry_date"] == pd.Timestamp("2024-01-02") and t["entry_price"] == pytest.approx(97.0)


def test_early_entry_sized_on_signal_close():
    # risk 0.5% of 1,000,000 = 5,000; signal close 99, stop 95 -> 1,250 shares (breakout would size at 103)
    assert run([FLAT, (99.0, 99.5, 98.5, 99), FLAT], params=EARLY).trades.iloc[0]["qty"] == 1250
    assert run([FLAT, (100, 101, 99.5, 100.5), FLAT]).trades.iloc[0]["qty"] == 625


def test_early_entry_skips_open_at_stop_and_still_refuses_to_chase():
    res = run([FLAT, (94.0, 95, 93, 94), FLAT], params=EARLY)
    assert res.trades.empty and res.orders.get("cancelled_below_stop") == 1
    res = run([FLAT, (104, 105, 103.5, 104.5), FLAT], params=EARLY)
    assert res.trades.empty and res.orders.get("cancelled_chase") == 1


def test_early_entry_same_day_stop_still_pessimistic():
    t = run([FLAT, (97.0, 97.5, 94.5, 96), FLAT], params=EARLY).trades.iloc[0]
    assert t["exit_reason"] == "STOP_SAME_DAY"
