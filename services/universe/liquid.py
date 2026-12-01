"""Point-in-time liquidity universe (e.g. LIQUID200).

At each monthly rebalance date R, stocks in the pool are ranked by their median daily
traded value (close x volume) over the ``lookback_sessions`` NIFTY 50 sessions strictly
BEFORE R. A stock needs a bar on at least ``min_coverage`` of those sessions. The top
``size`` form the universe, with buffers: newcomers must rank within ``enter_within_rank``
and members stay while within ``keep_until_rank`` (see ``select``). Membership is written to universe_member with valid_from/valid_to,
so any past date's universe can be reconstructed exactly.

    .venv/bin/python -m services.universe.liquid            # rebuild LIQUID200
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

from services.backfill.backfill import CALENDAR_SYMBOL
from shared.utils.settings import ROOT


@dataclass(frozen=True)
class UniverseConfig:
    name: str
    pool: str
    size: int
    enter_within_rank: int
    keep_until_rank: int
    lookback_sessions: int
    min_coverage: float
    start: str

    @classmethod
    def load(cls, name: str = "LIQUID200", path: Path = ROOT / "config" / "universe.yml") -> "UniverseConfig":
        d = yaml.safe_load(path.read_text())[name]
        return cls(name=name, pool=d["pool"], size=int(d["size"]), enter_within_rank=int(d["enter_within_rank"]),
                   keep_until_rank=int(d["keep_until_rank"]),
                   lookback_sessions=int(d["lookback_sessions"]), min_coverage=float(d["min_coverage"]),
                   start=str(d["start"]))


def rebalance_dates(calendar: pd.DatetimeIndex, start) -> list[pd.Timestamp]:
    cal = calendar[calendar >= pd.Timestamp(start)]
    s = pd.Series(cal, index=cal)
    return list(s.groupby([cal.year, cal.month]).min())


def select(rank: pd.Series, members: set[int], cfg: "UniverseConfig") -> set[int]:
    """Two-threshold selection (like index buffer rules):
    non-members enter when ranked within ``enter_within_rank``; members stay while ranked
    within ``keep_until_rank``. If that's more than ``size``, the worst-ranked are dropped;
    if fewer, the best-ranked remaining stocks fill the gap."""
    entrants = [t for t in rank.index if t not in members and rank[t] <= cfg.enter_within_rank]
    keepers = [t for t in members if t in rank.index and rank[t] <= cfg.keep_until_rank]
    chosen = sorted(set(entrants) | set(keepers), key=lambda t: rank[t])[: cfg.size]
    if len(chosen) < cfg.size:
        rest = [t for t in rank.sort_values().index if t not in set(chosen)]
        chosen += rest[: cfg.size - len(chosen)]
    return {int(t) for t in chosen}


def build_membership(value: pd.DataFrame, calendar: pd.DatetimeIndex, cfg: UniverseConfig) -> pd.DataFrame:
    """``value``: calendar x token daily traded value (NaN = no bar).

    Returns rows (token, valid_from, valid_to) where valid_to is the rebalance date the
    stock left (exclusive) or NaT if still a member."""
    value = value.reindex(calendar)
    pos = {d: i for i, d in enumerate(calendar)}
    members: set[int] = set()
    joined: dict[int, pd.Timestamp] = {}
    periods = []
    for r in rebalance_dates(calendar, cfg.start):
        i = pos[r]
        if i < cfg.lookback_sessions:
            continue
        window = value.iloc[i - cfg.lookback_sessions: i]          # strictly before r
        coverage = window.notna().mean()
        med = window.median().where(coverage >= cfg.min_coverage).dropna()
        med = med[med > 0]
        rank = med.rank(ascending=False, method="first")
        new_set = select(rank, members, cfg)
        for t in members - new_set:
            periods.append((t, joined.pop(t), r))
        for t in new_set - members:
            joined[t] = r
        members = new_set
    for t, since in joined.items():
        periods.append((t, since, pd.NaT))
    return pd.DataFrame(periods, columns=["token", "valid_from", "valid_to"]).sort_values(["valid_from", "token"])


def membership_mask(periods: pd.DataFrame, calendar: pd.DatetimeIndex, tokens) -> pd.DataFrame:
    """calendar x token boolean: was the stock a member on that session?"""
    mask = pd.DataFrame(False, index=calendar, columns=list(tokens))
    for t, f, to in periods.itertuples(index=False):
        if t in mask.columns:
            end = calendar[-1] if pd.isna(to) else to - pd.Timedelta(days=1)
            mask.loc[f:end, t] = True
    return mask


def load_periods(conn, universe: str) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute("SELECT instrument_token, valid_from, valid_to FROM universe_member WHERE universe = %s",
                    (universe,))
        df = pd.DataFrame(cur.fetchall(), columns=["token", "valid_from", "valid_to"])
    df["valid_from"] = pd.to_datetime(df["valid_from"])
    df["valid_to"] = pd.to_datetime(df["valid_to"])
    return df


def rebuild(conn, cfg: UniverseConfig, progress=print) -> dict:
    if not conn.autocommit:
        conn.commit()
        conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("SELECT instrument_token FROM instrument WHERE active AND segment = 'INDICES' "
                    "AND tradingsymbol = %s", (CALENDAR_SYMBOL,))
        bench = cur.fetchone()[0]
        cur.execute("SELECT ts FROM candle_1d WHERE instrument_token = %s ORDER BY ts", (bench,))
        calendar = pd.DatetimeIndex(pd.to_datetime([r[0] for r in cur.fetchall()]))
        progress(f"Loading traded value for pool {cfg.pool} ...")
        cur.execute("""SELECT c.instrument_token, c.ts, c.close * c.volume
                       FROM candle_1d c JOIN universe_member u USING (instrument_token)
                       WHERE u.universe = %s AND u.valid_to IS NULL""", (cfg.pool,))
        rows = cur.fetchall()
    df = pd.DataFrame(rows, columns=["token", "ts", "value"])
    df["ts"] = pd.to_datetime(df["ts"])
    df["value"] = df["value"].astype(float)
    value = df.pivot(index="ts", columns="token", values="value")
    progress(f"  {value.shape[1]} stocks, {len(df):,} candles")
    periods = build_membership(value, calendar, cfg)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM universe_member WHERE universe = %s", (cfg.name,))
        cur.executemany("INSERT INTO universe_member (universe, instrument_token, valid_from, valid_to) "
                        "VALUES (%s, %s, %s, %s)",
                        [(cfg.name, int(t), f.date(), None if pd.isna(to) else to.date())
                         for t, f, to in periods.itertuples(index=False)])
    current = periods["valid_to"].isna().sum()
    stats = {"universe": cfg.name, "periods": len(periods), "distinct_stocks_ever": int(periods["token"].nunique()),
             "current_members": int(current), "pool_stocks_with_data": int(value.shape[1]),
             "rebalances": len(rebalance_dates(calendar, cfg.start))}
    with conn.cursor() as cur:
        cur.execute("INSERT INTO sync_run (job, finished_at, status, stats) VALUES (%s, NOW(), 'SUCCESS', %s)",
                    (f"universe_{cfg.name}", json.dumps(stats)))
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Rebuild a point-in-time liquidity universe")
    ap.add_argument("--name", default="LIQUID200")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    try:
        with psycopg.connect(database_url(), autocommit=True) as conn:
            print(json.dumps(rebuild(conn, UniverseConfig.load(args.name)), indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
