"""Load the daily panel used by the backtester."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

import pandas as pd

from services.backfill.backfill import CALENDAR_SYMBOL


@dataclass
class Panel:
    bars: dict[int, pd.DataFrame]      # token -> daily OHLCV, DatetimeIndex
    bench_token: int
    names: dict[int, str]
    sectors: dict[int, str | None]
    calendar: pd.DatetimeIndex         # NIFTY 50 trading days
    data_version: str                  # fingerprint of the candles used

    @property
    def stocks(self) -> list[int]:
        return [t for t in self.bars if t != self.bench_token]


def _frame(conn, sql, params) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])


def load_panel(conn, universes=("NIFTY200", "FNO_UNDERLYINGS"), symbols=None, tokens=None) -> Panel:
    """Stocks currently in ``universes``, or exactly ``tokens`` (e.g. everyone who was ever
    a member of a point-in-time universe)."""
    if tokens is not None:
        sql = """SELECT i.instrument_token, i.tradingsymbol, i.sector FROM instrument i
                 WHERE i.segment = 'NSE' AND i.instrument_token = ANY(%s)"""
        params: list = [[int(t) for t in tokens]]
    else:
        sql = """SELECT DISTINCT i.instrument_token, i.tradingsymbol, i.sector FROM instrument i
                 JOIN universe_member u USING (instrument_token)
                 WHERE i.active AND i.segment = 'NSE' AND u.valid_to IS NULL AND u.universe = ANY(%s)"""
        params = [list(universes)]
    if symbols:
        sql += " AND i.tradingsymbol = ANY(%s)"
        params.append(list(symbols))
    inst = _frame(conn, sql, params)
    bench = _frame(conn, "SELECT instrument_token FROM instrument WHERE active AND segment = 'INDICES' "
                         "AND tradingsymbol = %s", (CALENDAR_SYMBOL,))
    bench_token = int(bench.iloc[0, 0])
    tokens = [int(t) for t in inst["instrument_token"]] + [bench_token]

    c = _frame(conn, "SELECT instrument_token, ts, open, high, low, close, volume FROM candle_1d "
                     "WHERE instrument_token = ANY(%s) ORDER BY instrument_token, ts", (tokens,))
    for col in ("open", "high", "low", "close", "volume"):
        c[col] = c[col].astype(float)
    c["ts"] = pd.to_datetime(c["ts"])
    bars = {int(t): g.drop(columns="instrument_token").set_index("ts") for t, g in c.groupby("instrument_token")}

    fp = hashlib.sha256(f"{len(c)}|{c['ts'].max()}|{c['close'].sum():.4f}|{sorted(tokens)}".encode()).hexdigest()[:12]
    names = dict(zip(inst["instrument_token"].astype(int), inst["tradingsymbol"]))
    names[bench_token] = CALENDAR_SYMBOL
    return Panel(bars=bars, bench_token=bench_token, names=names,
                 sectors=dict(zip(inst["instrument_token"].astype(int), inst["sector"])),
                 calendar=bars[bench_token].index, data_version=fp)
