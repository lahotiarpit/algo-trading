"""Daily candle data-quality checks.

ERROR flags exclude the instrument from scanning (fail closed); WARN flags are
recorded for review. Flags are recomputed each run, so a candle that Kite later
corrects clears its own flag.

Rules:
  OHLC_INCONSISTENT        ERROR  low > open/close, high < open/close, or a non-positive price
  INTRADAY_OUTSIDE_DAILY   ERROR  a 5-minute high/low lies outside the daily high/low
  LARGE_CLOSING_MOVE       WARN   daily close more than 3% from the last 5-minute close
  EXTREME_MOVE             WARN   |close-to-close| move above 20% (possible unadjusted split/bonus)
  MISSING_SESSIONS         ERROR  open data gaps inside the scan lookback (set by the backfill)

Why the daily close is NOT compared with the 5-minute range: since 2026-08-03 the
official daily candle for stocks includes trading after 15:15 that the 5-minute
feed doesn't contain (on some days half the volume). The close is set there and
can legitimately sit outside the 5-minute range. The reverse can't happen: every
5-minute bar is part of the day, so the daily range must contain it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

import pandas as pd

RANGE_TOLERANCE = 0.001      # 0.1% for rounding between the two feeds
CLOSING_MOVE_WARN = 0.03
EXTREME_MOVE = 0.20
MIN_INTRADAY_BARS = 60       # only compare with 5-minute data on days that are nearly complete


@dataclass(frozen=True)
class Flag:
    bar_date: date
    rule_code: str
    severity: str
    detail: dict

    def __post_init__(self) -> None:
        # pandas Timestamps -> plain dates, so comparisons with `date` work everywhere.
        if hasattr(self.bar_date, "to_pydatetime"):
            object.__setattr__(self, "bar_date", self.bar_date.to_pydatetime().date())
        object.__setattr__(self, "detail", {k: (v if isinstance(v, (str, int)) or v is None else float(v))
                                            for k, v in self.detail.items()})


def check_daily(daily: pd.DataFrame, intraday: pd.DataFrame | None = None) -> list[Flag]:
    """``daily``: index date, columns open/high/low/close.
    ``intraday``: index date, columns high/low/bars and optionally last_close
    (per-day aggregates of 5-minute candles)."""
    flags: list[Flag] = []
    o, h, l, c = daily["open"], daily["high"], daily["low"], daily["close"]

    bad = (l > o.combine(c, min)) | (h < o.combine(c, max)) | (l <= 0) | (l > h)
    for d in daily.index[bad]:
        flags.append(Flag(d, "OHLC_INCONSISTENT", "ERROR",
                          {"open": o[d], "high": h[d], "low": l[d], "close": c[d]}))

    move = c.pct_change().abs()
    for d in daily.index[move > EXTREME_MOVE]:
        flags.append(Flag(d, "EXTREME_MOVE", "WARN", {"move_pct": round(float(move[d]) * 100, 2)}))

    if intraday is not None and not intraday.empty:
        j = daily.join(intraday.add_suffix("_5m"), how="inner")
        j = j[j["bars_5m"] >= MIN_INTRADAY_BARS]
        outside = (j["high_5m"] > j["high"] * (1 + RANGE_TOLERANCE)) | \
                  (j["low_5m"] < j["low"] * (1 - RANGE_TOLERANCE))
        for d in j.index[outside]:
            flags.append(Flag(d, "INTRADAY_OUTSIDE_DAILY", "ERROR", {
                "high": j.at[d, "high"], "intraday_high": j.at[d, "high_5m"],
                "low": j.at[d, "low"], "intraday_low": j.at[d, "low_5m"], "bars": int(j.at[d, "bars_5m"])}))
        if "last_close_5m" in j:
            move = (j["close"] / j["last_close_5m"] - 1).abs()
            for d in j.index[move > CLOSING_MOVE_WARN]:
                flags.append(Flag(d, "LARGE_CLOSING_MOVE", "WARN", {
                    "close": j.at[d, "close"], "last_5m_close": j.at[d, "last_close_5m"],
                    "move_pct": round(float(move[d]) * 100, 2)}))
    return flags


def missing_session_flags(gap_dates: list[date]) -> list[Flag]:
    return [Flag(d, "MISSING_SESSIONS", "ERROR", {"source": "data_gap"}) for d in gap_dates]


def save_flags(conn, token: int, flags: list[Flag], since: date) -> None:
    """Replace this instrument's daily flags from ``since`` onward."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM data_quality_flag WHERE instrument_token = %s AND timeframe = 'day' "
                    "AND bar_date >= %s", (token, since))
        if flags:
            cur.executemany(
                "INSERT INTO data_quality_flag (instrument_token, timeframe, bar_date, rule_code, severity, detail) "
                "VALUES (%s, 'day', %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                [(token, f.bar_date, f.rule_code, f.severity, json.dumps(f.detail, default=float))
                 for f in flags if f.bar_date >= since])
