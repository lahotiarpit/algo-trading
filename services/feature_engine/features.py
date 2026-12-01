"""Daily feature set ``daily_v1`` (README §17).

Changing any formula here means bumping FEATURE_VERSION, never silently
editing history.
"""
from __future__ import annotations

import json
import math

import pandas as pd

from services.feature_engine import indicators as ind

FEATURE_VERSION = "daily_v1"
MIN_BARS = 252  # one trading year: needed for SMA200 and the 52-week range


def daily_features(df: pd.DataFrame, bench_close: pd.Series) -> pd.DataFrame:
    """Features for every row of ``df`` (index: date; columns open/high/low/close/volume).

    ``bench_close`` is the NIFTY 50 close series, aligned to ``df`` by date.
    """
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"].astype(float)
    bench = bench_close.reindex(df.index).ffill()
    out = pd.DataFrame(index=df.index)
    out["close"] = c
    for n in (10, 20, 50):
        out[f"ema{n}"] = ind.ema(c, n)
    for n in (50, 150, 200):
        out[f"sma{n}"] = ind.sma(c, n)
    out["sma200_slope_21d_pct"] = (out["sma200"] / out["sma200"].shift(21) - 1) * 100
    out["atr14"] = ind.atr(h, l, c, 14)
    out["atr14_pct"] = out["atr14"] / c * 100
    out["rsi14"] = ind.rsi(c, 14)
    out["adx14"] = ind.adx(h, l, c, 14)
    out["vol20_pct"] = ind.annualised_vol(c, 20)
    out["vol60_pct"] = ind.annualised_vol(c, 60)
    # Average of the PREVIOUS 20 sessions, so today's volume is compared with a baseline it isn't part of.
    out["avg_volume20"] = v.shift(1).rolling(20, min_periods=20).mean()
    out["relative_volume"] = v / out["avg_volume20"].where(out["avg_volume20"] > 0)
    out["high_52w"] = h.rolling(252, min_periods=252).max()
    out["low_52w"] = l.rolling(252, min_periods=252).min()
    out["pct_below_52w_high"] = (1 - c / out["high_52w"]) * 100
    out["pct_above_52w_low"] = (c / out["low_52w"] - 1) * 100
    for n in (63, 126, 189, 252):
        out[f"ret_{n}d"] = ind.pct_return(c, n)
    out["rs_vs_nifty_126d"] = (1 + out["ret_126d"]) / (1 + ind.pct_return(bench, 126)) - 1
    # IBD-style weighting: the most recent quarter counts double.
    out["rs_weighted_return"] = (0.4 * out["ret_63d"] + 0.2 * out["ret_126d"]
                                 + 0.2 * out["ret_189d"] + 0.2 * out["ret_252d"])
    return out


def to_jsonable(row: pd.Series) -> dict:
    """Round floats and turn NaN into null for JSONB storage."""
    out = {}
    for k, val in row.items():
        f = float(val)
        out[k] = None if math.isnan(f) or math.isinf(f) else round(f, 6)
    return out


def persist(conn, token: int, feats: pd.DataFrame, last_n: int) -> int:
    rows = [(token, "day", pd.Timestamp(ts).tz_localize("Asia/Kolkata").to_pydatetime(),
             json.dumps(to_jsonable(r)), FEATURE_VERSION)
            for ts, r in feats.tail(last_n).iterrows()]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO feature_snapshot (instrument_token, timeframe, ts, features, feature_version) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (instrument_token, timeframe, ts, feature_version) "
            "DO UPDATE SET features = EXCLUDED.features", rows)
    return len(rows)
