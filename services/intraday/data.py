"""Intraday bars for research: 1-minute candles -> complete sessions -> N-minute bars.

Bars are labelled by their START time in IST (naive). A session is kept only if it has at
least ``min_bars_per_day`` 1-minute bars, so half-days and special sessions (e.g. Muhurat
trading) don't masquerade as normal days; dropped days are reported.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time

import numpy as np
import pandas as pd

COLS = ["open", "high", "low", "close"]


@dataclass
class Day:
    day: date
    times: np.ndarray       # bar start times (datetime.time), ascending
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray           # noqa: E741
    c: np.ndarray

    def __len__(self) -> int:
        return len(self.times)


@dataclass
class Sessions:
    days: list[Day]
    bar_minutes: int
    dropped: dict[date, int] = field(default_factory=dict)   # day -> 1-minute bars it had

    def between(self, start: date | None, end: date | None) -> "Sessions":
        keep = [d for d in self.days if (start is None or d.day >= start) and (end is None or d.day <= end)]
        return Sessions(keep, self.bar_minutes, self.dropped)

    @property
    def first(self) -> date:
        return self.days[0].day

    @property
    def last(self) -> date:
        return self.days[-1].day


def load_minutes(conn, symbol: str, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    """1-minute OHLC for one symbol, indexed by IST-naive bar start."""
    sql = """SELECT (c.ts AT TIME ZONE 'Asia/Kolkata') AS ts, c.open, c.high, c.low, c.close
             FROM candle_1m c JOIN instrument i USING (instrument_token)
             WHERE i.tradingsymbol = %s"""
    params: list = [symbol]
    if start:
        sql += " AND c.ts >= %s"
        params.append(pd.Timestamp(start).tz_localize("Asia/Kolkata"))
    if end:
        sql += " AND c.ts < %s"
        params.append((pd.Timestamp(end) + pd.Timedelta(days=1)).tz_localize("Asia/Kolkata"))
    with conn.cursor() as cur:
        cur.execute(sql + " ORDER BY c.ts", params)
        rows = cur.fetchall()
    df = pd.DataFrame(rows, columns=["ts"] + COLS)
    if df.empty:
        return df.set_index("ts")
    df[COLS] = df[COLS].astype(float)
    return df.set_index("ts")


def build_sessions(minutes: pd.DataFrame, bar_minutes: int = 5, min_bars_per_day: int = 300,
                   first_bar: time = time(9, 15)) -> Sessions:
    """Group 1-minute bars into sessions and resample each to ``bar_minutes`` bars anchored at
    ``first_bar`` (so 5-minute bars start 09:15, 09:20, ...)."""
    if minutes.empty:
        return Sessions([], bar_minutes)
    days, dropped = [], {}
    for d, g in minutes.groupby(minutes.index.date):
        if len(g) < min_bars_per_day:
            dropped[d] = len(g)
            continue
        if bar_minutes > 1:
            origin = pd.Timestamp.combine(d, first_bar)
            g = g.resample(f"{bar_minutes}min", origin=origin, label="left", closed="left").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        days.append(Day(d, np.array([t.time() for t in g.index]), g["open"].to_numpy(),
                        g["high"].to_numpy(), g["low"].to_numpy(), g["close"].to_numpy()))
    return Sessions(days, bar_minutes, dropped)
