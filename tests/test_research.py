import numpy as np
import pandas as pd
import pytest

from services.backtester.costs import CostModel
from services.backtester.data import Panel
from services.research.rebalance import (
    GAP_EXIT_HAIRCUT, Frames, Params, run_backtest, score_frame, select, yearly_returns,
)

NO_COST = CostModel(stt_pct=0, exchange_txn_pct=0, sebi_pct=0, stamp_duty_buy_pct=0, gst_pct=0,
                    dp_charge_per_sell_inr=0, slippage_bps=0, max_adv_participation_pct=100)
CAL = pd.bdate_range("2023-01-02", "2024-12-31")
A, B, C, BENCH = 1, 2, 3, 99


def series(start, daily):
    return pd.Series(start * (1 + daily) ** np.arange(len(CAL)), index=CAL)


def make(closes: dict, bench=None, opens: dict | None = None) -> Frames:
    bars = {}
    for t, c in closes.items():
        o = (opens or {}).get(t, c)
        bars[t] = pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c,
                                "volume": 1e6}, index=CAL).dropna(subset=["close"])
    b = bench if bench is not None else series(100, 0.0005)
    bars[BENCH] = pd.DataFrame({"open": b, "high": b, "low": b, "close": b, "volume": 0.0}, index=CAL)
    panel = Panel(bars, BENCH, {A: "A", B: "B", C: "C", BENCH: "NIFTY 50"}, {}, CAL, "t")
    member = pd.DataFrame(True, index=CAL, columns=list(closes))
    return Frames.build(panel, member)


P = dict(lookback=40, skip=5, min_history_days=60, keep_rank_multiple=1.0)


def test_scores_use_only_past_prices():
    fr = make({A: series(100, 0.001), B: series(100, 0.0)})
    s1 = score_frame(fr, "momentum", 40, 5)
    fr.C.loc[CAL[300]:, A] *= 3  # change the future
    s2 = score_frame(fr, "momentum", 40, 5)
    assert s1.loc[:CAL[299]].equals(s2.loc[:CAL[299]])


def test_select_with_buffer():
    s = pd.Series({1: 0.9, 2: 0.8, 3: 0.7, 4: 0.6})
    assert select(s, set(), 2, 2) == [1, 2]
    assert select(s, {3}, 2, 3) == [3, 1]          # holding 3 is within the keep rank
    assert select(s, {4}, 2, 3) == [1, 2]          # holding 4 is not
    assert select(s, set(), None, None) == [1, 2, 3, 4]


def test_picks_strongest_and_fills_at_next_open():
    fr = make({A: series(100, 0.002), B: series(100, 0.0), C: series(100, -0.001)})
    res = run_backtest(fr, score_frame(fr, "momentum", 40, 5), Params("momentum", top_n=1, **P),
                       NO_COST, 1_000_000, "2023-06-01", "2023-12-29")
    t = res["trades"]
    assert set(t["symbol"]) == {"A"}
    first = t.iloc[0]
    assert first["entry_date"] == pd.Timestamp("2023-06-01")          # first rebalance session
    assert first["entry_price"] == pytest.approx(fr.O.loc["2023-06-01", A])


def test_no_look_ahead_on_rebalance_day_jump():
    b = series(100, 0.0)
    b_open = b.copy()
    b_open.loc["2023-07-03"] = 1000.0   # B gaps up 10x AT the July rebalance open
    fr = make({A: series(100, 0.001), B: b}, opens={B: b_open})
    res = run_backtest(fr, score_frame(fr, "momentum", 40, 5), Params("momentum", top_n=1, **P),
                       NO_COST, 1_000_000, "2023-07-03", "2023-07-31")
    assert set(res["trades"]["symbol"]) == {"A"}


def test_regime_filter_holds_cash_in_downtrend():
    falling = series(100, -0.002)
    fr = make({A: series(100, 0.002), B: series(100, 0.0)}, bench=falling)
    res = run_backtest(fr, score_frame(fr, "momentum", 40, 5),
                       Params("momentum", top_n=1, regime_filter=True, **P), NO_COST, 1_000_000,
                       "2023-11-01", "2024-06-28")
    assert res["trades"].empty
    assert res["equity"].iloc[-1] == pytest.approx(1_000_000)


def test_costs_reduce_returns():
    fr = make({A: series(100, 0.002), B: series(100, 0.001), C: series(100, -0.001)})
    args = (fr, score_frame(fr, "momentum", 40, 5), Params("momentum", top_n=1, **P))
    free = run_backtest(*args, NO_COST, 1_000_000, "2023-06-01", "2024-06-28")["equity"].iloc[-1]
    paid = run_backtest(*args, CostModel(), 1_000_000, "2023-06-01", "2024-06-28")["equity"].iloc[-1]
    assert paid < free


def test_suspended_holding_exits_with_haircut():
    a = series(100, 0.002)
    a.loc["2023-07-10":] = np.nan                 # A stops trading after being bought
    fr = make({A: a, B: series(100, 0.0)})
    res = run_backtest(fr, score_frame(fr, "momentum", 40, 5), Params("momentum", top_n=1, **P),
                       NO_COST, 1_000_000, "2023-07-03", "2023-08-31")
    t = res["trades"].iloc[0]
    assert t["exit_reason"] == "DATA_GAP_EXIT"
    assert t["exit_price"] == pytest.approx(a.dropna().iloc[-1] * (1 - GAP_EXIT_HAIRCUT))


def test_yearly_returns_chain():
    eq = pd.Series([100.0, 110.0, 110.0, 121.0], index=pd.to_datetime(["2023-01-02", "2023-12-29",
                                                                     "2024-01-01", "2024-12-31"]))
    assert yearly_returns(eq) == {2023: 10.0, 2024: 10.0}


def noisy(start, drift, amp):
    """Upward drift with alternating +/-amp daily swings (high realised volatility)."""
    sign = np.where(np.arange(len(CAL)) % 2 == 0, 1.0, -1.0)
    return pd.Series(start * np.cumprod(1 + drift + amp * sign), index=CAL)


def invested_fraction(res, day):
    eq = res["equity"]
    return eq.loc[day]


def test_vol_target_scales_exposure_down_for_volatile_basket():
    fr = make({A: noisy(100, 0.003, 0.04), B: series(100, 0.0)})
    sc = score_frame(fr, "momentum", 40, 5)
    full = run_backtest(fr, sc, Params("momentum", top_n=1, **P), NO_COST, 1_000_000, "2023-06-01", "2023-06-30")
    vt = run_backtest(fr, sc, Params("momentum", top_n=1, target_vol=0.15, **P), NO_COST, 1_000_000,
                      "2023-06-01", "2023-06-30")
    q_full = full["trades"].iloc[0]["qty"]
    q_vt = vt["trades"].iloc[0]["qty"]
    est = 0.04 * np.sqrt(252)                       # ~63% annualised
    assert q_vt / q_full == pytest.approx(0.15 / est, rel=0.15)
    assert vt["metrics"]["avg_vol_target_scale"] < 0.3


def test_vol_target_trims_when_volatility_rises():
    a = series(100, 0.002).copy()
    calm_to_wild = noisy(1.0, 0.0, 0.05)
    a.loc["2023-09-01":] = a.loc["2023-08-31"] * calm_to_wild.loc["2023-09-01":] / calm_to_wild.loc["2023-09-01"]
    fr = make({A: a})   # the only stock, so it stays the target and only its SIZE can change
    res = run_backtest(fr, score_frame(fr, "momentum", 40, 5),
                       Params("momentum", top_n=1, target_vol=0.15, **P), NO_COST, 1_000_000,
                       "2023-07-03", "2023-12-29")
    assert "VOL_TARGET_TRIM" in set(res["trades"]["exit_reason"])


def test_blend_ranks_only_among_eligible():
    from services.research.rebalance import blend_scorer
    fr = make({A: series(100, 0.002), B: series(100, 0.001), C: series(100, -0.001)})
    scorer = blend_scorer(fr, 40, 5)
    d = 200
    elig = pd.Series({A: True, B: True, C: False})
    s = scorer(d, elig)
    assert set(s.index) == {A, B}
    assert s.max() <= 2.0 and s.min() >= 1.0      # two percentiles among 2 stocks: each 0.5 or 1.0


def test_holdout_window_and_judging():
    from types import SimpleNamespace

    from services.research.rebalance import holdout_window, judge_holdout, run_holdout
    cal = pd.bdate_range("2017-01-02", "2026-12-01")
    s, e = holdout_window(cal, 12, "2026-11-30")
    assert s == pd.Timestamp("2025-12-01") and e == pd.Timestamp("2026-11-30")
    crit = {"cagr_not_below_equal_weight_by_more_than_pct": 2.0}
    base = {"sharpe": 1.0, "max_drawdown_pct": -15.0, "cagr_pct": 12.0}
    assert judge_holdout({"sharpe": 1.1, "max_drawdown_pct": -10.0, "cagr_pct": 10.5}, base, crit)["passed"]
    v = judge_holdout({"sharpe": 1.1, "max_drawdown_pct": -10.0, "cagr_pct": 9.0}, base, crit)
    assert not v["passed"] and not v["cagr_within_margin_of_equal_weight"]
    assert not judge_holdout({"sharpe": 0.9, "max_drawdown_pct": -10.0, "cagr_pct": 15.0}, base, crit)["passed"]
    assert not judge_holdout({"sharpe": 1.2, "max_drawdown_pct": -16.0, "cagr_pct": 15.0}, base, crit)["passed"]
    # Refuses without an explicit confirmation flag (before touching MLflow or data).
    cfg = {"holdout": {"hypothesis": "H6"}, "round": 99}
    assert run_holdout(cfg, None, None, None, SimpleNamespace(selection_is_final=False)) == 2
    assert run_holdout({"round": 99}, None, None, None, SimpleNamespace(selection_is_final=True)) == 2
