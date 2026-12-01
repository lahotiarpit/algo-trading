"""Historical VCP candidates: what the live scanner WOULD have said after each close.

For every stock and every session from ``start``, the exact live scoring function
(services.scanner.vcp.score_instrument) is applied to data up to and including that
session only. A cheap vectorised pre-filter (the trend template + distance from the
52-week high, which are eligibility rules anyway) skips days that can't be eligible.
"""
from __future__ import annotations

import hashlib
import os
import pickle
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

from services.backtester.data import Panel
from services.feature_engine.features import MIN_BARS, daily_features
from services.scanner.vcp import VcpConfig, score_instrument
from shared.utils.settings import ROOT

CACHE_DIR = ROOT / "data" / "cache"
COLUMNS = ["date", "token", "score", "pivot", "stop_ref", "contractions", "breakout_distance_pct",
           "atr14_pct", "avg_value20"]


def rs_percentiles(panel: Panel, membership: pd.DataFrame | None = None) -> pd.DataFrame:
    """Cross-sectional percentile of the weighted-return RS measure, per date (dates x tokens).
    With ``membership`` (dates x tokens bool), each day is ranked among that day's members only."""
    bench = panel.bars[panel.bench_token]["close"]
    cols = {}
    for t in panel.stocks:
        f = daily_features(panel.bars[t], bench)
        rs = f["rs_weighted_return"].copy()
        rs[pd.Series(range(1, len(rs) + 1), index=rs.index) < MIN_BARS] = float("nan")
        cols[t] = rs
    table = pd.DataFrame(cols)
    if membership is not None:
        m = membership.reindex(index=table.index, columns=table.columns).fillna(False).astype(bool)
        table = table.where(m)
    return table.rank(axis=1, pct=True)


def _scan_one(args) -> list[tuple]:
    token, df, bench, rs_pct, cfg, start, member = args
    f = daily_features(df, bench)
    pos = pd.Series(range(len(df)), index=df.index)
    is_member = (member.reindex(df.index).fillna(False).astype(bool).values if member is not None
                 else True)
    pre = ((f["close"] > f["sma50"]) & (f["sma50"] > f["sma150"]) & (f["sma150"] > f["sma200"])
           & (f["pct_below_52w_high"] <= cfg.max_below_52w_high_pct) & (pos + 1 >= MIN_BARS)
           & (df.index >= start) & is_member)
    value20 = (df["close"] * df["volume"]).shift(1).rolling(20, min_periods=20).mean()
    out = []
    for ts in df.index[pre.values]:
        i = int(pos[ts])
        r = score_instrument(f.iloc[i], df.iloc[: i + 1], rs_pct.get(ts), cfg, [], i + 1)
        if r["eligible"]:
            c = r["components"]
            out.append((ts, token, r["score"], c["pivot_price"], c["last_contraction_low"],
                        c["contraction_count"], c["breakout_distance_pct"], c["atr14_pct"],
                        float(value20.iloc[i]) if pd.notna(value20.iloc[i]) else None))
    return out


def generate(panel: Panel, cfg: VcpConfig, start: pd.Timestamp, workers: int | None = None,
             use_cache: bool = True, progress=print, membership: pd.DataFrame | None = None) -> pd.DataFrame:
    """``membership``: optional dates x tokens bool; a stock only produces candidates on days
    it was in the (point-in-time) universe."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    mhash = "all" if membership is None else hashlib.sha256(
        pd.util.hash_pandas_object(membership.astype(int), index=True).values.tobytes()).hexdigest()[:10]
    key = f"vcp_{cfg.hash()}_{panel.data_version}_{start.date()}_{mhash}"
    path: Path = CACHE_DIR / f"{key}.pkl"
    if use_cache and path.exists():
        return pickle.loads(path.read_bytes())

    bench = panel.bars[panel.bench_token]["close"]
    rs = rs_percentiles(panel, membership)
    jobs = [(t, panel.bars[t], bench, rs[t].dropna().to_dict() if t in rs else {}, cfg, start,
             membership[t] if membership is not None and t in membership else
             (None if membership is None else pd.Series(False, index=panel.calendar)))
            for t in panel.stocks]
    rows: list[tuple] = []
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    if workers == 1:
        for j in jobs:
            rows.extend(_scan_one(j))
    else:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for n, res in enumerate(ex.map(_scan_one, jobs, chunksize=4), 1):
                rows.extend(res)
                if progress and n % 50 == 0:
                    progress(f"  candidates: {n}/{len(jobs)} stocks scanned")
    df = pd.DataFrame(rows, columns=COLUMNS).sort_values(["date", "score"], ascending=[True, False])
    df = df.reset_index(drop=True)
    if use_cache:
        path.write_bytes(pickle.dumps(df))
    return df
