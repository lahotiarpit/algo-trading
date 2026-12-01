from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
import pytest

from services.data_quality.checks import check_daily
from services.feature_engine import indicators as ind
from services.feature_engine.features import daily_features
from services.scanner import run_daily
from services.scanner.vcp import (
    VcpConfig, contracting_run, find_contractions, score_instrument,
)
from tests.conftest import q

CFG = VcpConfig()


# ---------------------------------------------------------------------------
# Indicators
# ---------------------------------------------------------------------------
def test_sma_ema_basic():
    s = pd.Series([1.0, 2, 3, 4, 5])
    assert ind.sma(s, 3).tolist()[2:] == [2.0, 3.0, 4.0]
    assert np.isnan(ind.sma(s, 3).iloc[1])
    assert ind.ema(s, 2).iloc[-1] == pytest.approx(4.5062, abs=1e-3)  # alpha 2/3, seeded at 1.0


def test_rsi_extremes_and_range():
    up = pd.Series(np.arange(1, 40, dtype=float))
    assert ind.rsi(up).iloc[-1] == 100.0
    zig = pd.Series([10, 11] * 30, dtype=float)
    r = ind.rsi(zig).dropna()
    assert ((r > 0) & (r < 100)).all()
    assert 40 < r.iloc[-1] < 60


def test_atr_constant_range():
    h = pd.Series([11.0] * 30); l = pd.Series([9.0] * 30); c = pd.Series([10.0] * 30)
    assert ind.atr(h, l, c, 14).iloc[-1] == pytest.approx(2.0)


def test_adx_high_in_steady_trend():
    x = np.arange(100, dtype=float)
    h, l, c = pd.Series(x + 1), pd.Series(x - 1), pd.Series(x)
    assert ind.adx(h, l, c).iloc[-1] > 50


# ---------------------------------------------------------------------------
# Synthetic VCP: uptrend, then a base with pullbacks of 20% -> 10% -> 5% on drying volume.
# ---------------------------------------------------------------------------
def vcp_series(final_close_frac=0.99, depths=(0.20, 0.10, 0.05), vol_decay=0.6, n_trend=300):
    closes, vols = [], []
    p = 50.0
    for i in range(n_trend):                     # steady uptrend into the base high
        p *= 1.004
        closes.append(p); vols.append(1_000_000)
    peak = p
    v = 1_000_000.0
    for d in depths:                             # each pullback then recovery to just under the peak
        low = peak * (1 - d)
        steps = 12
        for k in range(1, steps + 1):
            closes.append(peak + (low - peak) * k / steps); vols.append(v)
        top = peak * 0.995
        for k in range(1, steps + 1):
            closes.append(low + (top - low) * k / steps); vols.append(v)
        v *= vol_decay
    closes[-1] = peak * final_close_frac
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    c = pd.Series(closes, index=idx)
    return pd.DataFrame({"open": c, "high": c * 1.002, "low": c * 0.998, "close": c,
                         "volume": vols}, index=idx)


def test_find_contractions_detects_shrinking_pullbacks():
    df = vcp_series()
    run = contracting_run(find_contractions(df["high"], df["low"], df["volume"], CFG))
    assert len(run) == 3
    depths = [round(c.depth_pct) for c in run]
    assert depths[0] > depths[1] > depths[2]
    assert depths[0] == pytest.approx(20, abs=1.5) and depths[2] == pytest.approx(5, abs=1.5)
    assert run[-1].avg_volume < run[0].avg_volume


def test_no_base_when_at_new_highs():
    x = pd.Series(np.linspace(100, 200, 200))
    assert find_contractions(x * 1.01, x * 0.99, pd.Series([1.0] * 200), CFG) == []


def test_shallow_wiggles_are_merged():
    df = vcp_series(depths=(0.20, 0.01, 0.10, 0.05))
    run = contracting_run(find_contractions(df["high"], df["low"], df["volume"], CFG))
    assert all(c.depth_pct >= CFG.min_depth_pct for c in run)


def score_df(df, rs=0.9, errors=()):
    bench = pd.Series(100.0, index=df.index)
    f = daily_features(df, bench)
    return score_instrument(f.iloc[-1], df, rs, CFG, list(errors), len(df))


def test_good_vcp_is_eligible_with_high_score():
    r = score_df(vcp_series())
    assert r["eligible"], r["failed_rules"]
    c = r["components"]
    assert c["contraction_count"] == 3
    assert 0 < c["breakout_distance_pct"] < 3
    assert r["score"] > 80
    assert sum(c[k] for k in ("trend_score", "contraction_score", "relative_strength_score",
                              "volume_score", "breakout_score")) == pytest.approx(r["score"], abs=0.05)


def test_rules_fail_closed():
    assert "VOLUME_NOT_CONTRACTING" in score_df(vcp_series(vol_decay=1.3))["failed_rules"]
    assert "DATA_QUALITY" in score_df(vcp_series(), errors=["CLOSE_OUTSIDE_INTRADAY"])["failed_rules"]
    short = vcp_series().tail(200)
    assert "INSUFFICIENT_HISTORY" in score_df(short)["failed_rules"]
    downtrend = vcp_series()
    downtrend[["open", "high", "low", "close"]] = downtrend[["open", "high", "low", "close"]].iloc[::-1].values
    failed = score_df(downtrend)["failed_rules"]
    assert "CLOSE_ABOVE_SMA50" in failed or "SMA50_ABOVE_SMA150" in failed


# ---------------------------------------------------------------------------
# Data quality
# ---------------------------------------------------------------------------
def test_dq_closing_session_close_is_not_an_error():
    # Real RELIANCE 2026-09-18 and 2026-11-02: the close is set after the last 5-minute bar
    # and lies outside the 5-minute range. Legitimate, so no ERROR.
    d = pd.DatetimeIndex(["2026-09-18", "2026-11-02"])
    daily = pd.DataFrame({"open": [1245.0, 1228.1], "high": [1247.3, 1300.0],
                          "low": [1226.4, 1214.2], "close": [1226.4, 1300.0]}, index=d)
    intraday = pd.DataFrame({"high": [1247.3, 1281.0], "low": [1238.3, 1214.2], "bars": [72, 72],
                             "last_close": [1243.4, 1274.6]}, index=d)
    flags = check_daily(daily, intraday)
    assert not [f for f in flags if f.severity == "ERROR"]
    assert {f.bar_date for f in flags if f.rule_code == "LARGE_CLOSING_MOVE"} == set()  # 1.4% / 2.0% < 3%


def test_dq_intraday_outside_daily_range_is_an_error():
    d = pd.DatetimeIndex(["2026-11-30"])
    daily = pd.DataFrame({"open": [100.0], "high": [102.0], "low": [99.0], "close": [101.0]}, index=d)
    intraday = pd.DataFrame({"high": [104.0], "low": [99.0], "bars": [72], "last_close": [100.9]}, index=d)
    flags = {(f.rule_code, f.severity) for f in check_daily(daily, intraday)}
    assert ("INTRADAY_OUTSIDE_DAILY", "ERROR") in flags


def test_dq_large_closing_move_warns():
    d = pd.DatetimeIndex(["2026-11-30"])
    daily = pd.DataFrame({"open": [100.0], "high": [106.0], "low": [99.0], "close": [106.0]}, index=d)
    intraday = pd.DataFrame({"high": [101.0], "low": [99.0], "bars": [72], "last_close": [100.5]}, index=d)
    flags = {(f.rule_code, f.severity) for f in check_daily(daily, intraday)}
    assert flags == {("LARGE_CLOSING_MOVE", "WARN")}


def test_dq_ohlc_and_extreme_move():
    d = pd.DatetimeIndex(["2026-01-01", "2026-01-02", "2026-01-05"])
    daily = pd.DataFrame({"open": [100, 100, 50], "high": [101, 99, 51], "low": [99, 98, 49],
                          "close": [100, 100, 50]}, index=d)
    flags = {(f.bar_date, f.rule_code) for f in check_daily(daily)}
    assert (date(2026, 1, 2), "OHLC_INCONSISTENT") in flags      # high below open/close
    assert (date(2026, 1, 5), "EXTREME_MOVE") in flags           # -50%: unadjusted split?


# ---------------------------------------------------------------------------
# End to end on trading_test
# ---------------------------------------------------------------------------
def test_scan_end_to_end(test_db):
    conn = test_db
    good, flat = vcp_series(), vcp_series()
    flat[["open", "high", "low", "close"]] = 100.0  # no trend, no base
    bench = good.copy()
    with conn.cursor() as cur:
        for tok, sym, seg in [(1, "NIFTY 50", "INDICES"), (2, "GOODVCP", "NSE"), (3, "FLAT", "NSE")]:
            cur.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type) "
                        "VALUES (%s, 'NSE', %s, %s, 'EQ')", (tok, sym, seg))
            if seg == "NSE":
                cur.execute("INSERT INTO universe_member VALUES ('NIFTY200', %s, '2020-01-01', NULL)", (tok,))
        for tok, df in [(1, bench), (2, good), (3, flat)]:
            cur.executemany("INSERT INTO candle_1d VALUES (%s, %s, %s, %s, %s, %s, %s, NULL)",
                            [(tok, ts.date(), r.open, r.high, r.low, r.close, int(r.volume)) for ts, r in df.iterrows()])
    conn.commit()
    last = good.index[-1]
    now = datetime(last.year, last.month, last.day, 12, 0, tzinfo=timezone.utc)  # 17:30 IST: day complete

    stats = run_daily.run(conn, now=now, config=CFG, universes=["NIFTY200"])
    assert stats["scan_date"] == str(last.date())
    ranked = dict(stats["ranked"])
    assert ranked["GOODVCP"]["eligible"] and not ranked["FLAT"]["eligible"]
    rows = q(conn, "SELECT instrument_token, eligible FROM scan_result ORDER BY 1")
    assert rows == [(2, True), (3, False)]
    assert q(conn, "SELECT count(*) FROM feature_snapshot WHERE feature_version = 'daily_v1'") == [(2,)]

    # Re-running the same day replaces results rather than duplicating them.
    run_daily.run(conn, now=now, config=CFG, universes=["NIFTY200"])
    assert q(conn, "SELECT count(*) FROM scan_result") == [(2,)]


def with_tail(df, closes):
    idx = pd.bdate_range(df.index[-1] + pd.offsets.BDay(), periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    tail = pd.DataFrame({"open": c, "high": c * 1.002, "low": c * 0.998, "close": c, "volume": 100_000.0})
    return pd.concat([df, tail])


def test_final_dip_needs_a_confirmed_high_and_min_depth():
    base = vcp_series(1.0)
    top = base["close"].iloc[-1]
    # Confirmed high (3+ bars after it) then a 2.5% dip over several bars: a 4th, tighter contraction.
    deeper = with_tail(base, [top * 0.995, top * 0.99, top * 0.985, top * 0.98, top * 0.976])
    run = contracting_run(find_contractions(deeper["high"], deeper["low"], deeper["volume"], CFG))
    assert len(run) == 4 and CFG.min_depth_pct <= run[-1].depth_pct < run[-2].depth_pct
    # A 0.7% drift is noise and does not count.
    flat = with_tail(base, [top * 0.998, top * 0.996, top * 0.995, top * 0.994, top * 0.993])
    assert len(contracting_run(find_contractions(flat["high"], flat["low"], flat["volume"], CFG))) == 3


def test_breakout_bar_is_not_its_own_contraction():
    # Like MOTHERSON 2026-11-30: a VCP, then a +7% breakout day closing at its high.
    df = vcp_series()
    last = df.index[-1] + pd.offsets.BDay()
    pivot = df["high"].iloc[-30:].max()
    assert pivot * 1.004 < df["high"].max()  # breaks the pivot but stays below the base high
    breakout = pd.DataFrame({"open": [df["close"].iloc[-1]], "high": [pivot * 1.004], "low": [df["close"].iloc[-1]],
                             "close": [pivot * 1.004], "volume": [2_000_000]}, index=[last])
    df2 = pd.concat([df, breakout])
    before = contracting_run(find_contractions(df["high"], df["low"], df["volume"], CFG))
    after = contracting_run(find_contractions(df2["high"], df2["low"], df2["volume"], CFG))
    assert [round(c.depth_pct, 1) for c in after] == [round(c.depth_pct, 1) for c in before]
    r = score_df(df2)
    assert r["components"]["breakout_distance_pct"] < 0  # closed above the pivot
