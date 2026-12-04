"""US daily backfill from Tiingo (split/dividend-adjusted bars) into us_candle_1d.

    .venv/bin/python -m services.us.backfill                    # SPY + every universe in config/us.yml
    .venv/bin/python -m services.us.backfill --limit 5          # trial run
    .venv/bin/python -m services.us.backfill --no-wait          # stop when the hourly budget is used up
    .venv/bin/python -m services.us.backfill --symbols NVDA MSFT

One request per symbol: the first one fetches history from ``start`` (config/us.yml); later
runs fetch the last ~2 weeks and compare the overlap with what's stored. Tiingo re-adjusts
history after splits/dividends, so a mismatch triggers one full re-download for that symbol.
Symbols already up to date for the last completed US session are skipped (no request).
Only completed sessions are stored: today's bar only after 18:00 US/Eastern.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import yaml

from services.backfill.backfill import adjusted
from services.us.tiingo import Budget, NotFound, Tiingo, TiingoError
from shared.utils.settings import ROOT

ET = ZoneInfo("America/New_York")
EOD_READY = time(18, 0)        # Tiingo's end-of-day prices are final well before this
OVERLAP_DAYS = 14


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "us.yml").read_text())


def last_completed_session(now: datetime) -> date:
    """Most recent weekday whose end-of-day bar should be final at ``now`` (holidays: the
    request just returns nothing new)."""
    et = now.astimezone(ET)
    d = et.date() if et.time() >= EOD_READY else et.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def read_universe(path) -> list[dict]:
    lines = [ln for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    return list(csv.DictReader(lines))


def upsert_symbols(conn, rows: list[dict], universe: str) -> None:
    with conn.cursor() as cur:
        for r in rows:
            cur.execute("""INSERT INTO us_symbol (symbol, name, sector, universes) VALUES (%s, %s, %s, ARRAY[%s])
                           ON CONFLICT (symbol) DO UPDATE SET name = COALESCE(EXCLUDED.name, us_symbol.name),
                             sector = COALESCE(EXCLUDED.sector, us_symbol.sector),
                             universes = (SELECT array_agg(DISTINCT u) FROM unnest(us_symbol.universes || EXCLUDED.universes) u),
                             updated_at = NOW()""",
                        (r["symbol"].strip().upper(), r.get("name"), r.get("sector"), universe))


def _bars(raw: list[dict], cutoff: date) -> dict:
    out = {}
    for b in raw:
        d = date.fromisoformat(str(b["date"])[:10])
        if d <= cutoff and b.get("adjClose") is not None:
            out[d] = (b["adjOpen"], b["adjHigh"], b["adjLow"], b["adjClose"], int(b.get("adjVolume") or 0), b.get("close"))
    return out


def write(conn, symbol: str, bars: dict, replace_all: bool) -> int:
    with conn.transaction(), conn.cursor() as cur:
        if replace_all:
            cur.execute("DELETE FROM us_candle_1d WHERE symbol = %s", (symbol,))
        cur.executemany("""INSERT INTO us_candle_1d (symbol, ts, open, high, low, close, volume, raw_close)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (symbol, ts) DO UPDATE SET open = EXCLUDED.open, high = EXCLUDED.high,
                             low = EXCLUDED.low, close = EXCLUDED.close, volume = EXCLUDED.volume,
                             raw_close = EXCLUDED.raw_close""",
                        [(symbol, d, *v) for d, v in sorted(bars.items())])
        cur.execute("""UPDATE us_symbol SET first_date = (SELECT min(ts) FROM us_candle_1d WHERE symbol = %s),
                         last_date = (SELECT max(ts) FROM us_candle_1d WHERE symbol = %s), status = 'ACTIVE',
                         updated_at = NOW() WHERE symbol = %s""", (symbol, symbol, symbol))
    return len(bars)


def backfill_symbol(conn, client: Tiingo, symbol: str, start: date, cutoff: date,
                    max_wait_s: float | None = None) -> tuple[int, bool]:
    with conn.cursor() as cur:
        cur.execute("SELECT max(ts) FROM us_candle_1d WHERE symbol = %s", (symbol,))
        last = cur.fetchone()[0]
    if last is None:
        return write(conn, symbol, _bars(client.daily(symbol, start, max_wait_s), cutoff), True), False
    since = last - timedelta(days=OVERLAP_DAYS)
    fetched = _bars(client.daily(symbol, since, max_wait_s), cutoff)
    with conn.cursor() as cur:
        cur.execute("SELECT ts, close FROM us_candle_1d WHERE symbol = %s AND ts >= %s", (symbol, since))
        stored = dict(cur.fetchall())
    if adjusted(stored, {d: v[3] for d, v in fetched.items()}):
        return write(conn, symbol, _bars(client.daily(symbol, start, max_wait_s), cutoff), True), True
    return write(conn, symbol, fetched, False), False


def run(conn, client: Tiingo, symbols: list[str], start: date, now: datetime | None = None,
        wait: bool = True, progress=print) -> dict:
    cutoff = last_completed_session(now or datetime.now(timezone.utc))
    stats = {"target_session": str(cutoff), "updated": 0, "skipped_up_to_date": 0, "bars": 0,
             "readjusted": [], "not_found": [], "failures": {}, "stopped_early": None}
    for n, sym in enumerate(symbols, 1):
        with conn.cursor() as cur:
            cur.execute("SELECT last_date, status FROM us_symbol WHERE symbol = %s", (sym,))
            last, status = cur.fetchone() or (None, None)
        if status == "NOT_FOUND" or (last is not None and last >= cutoff):
            stats["skipped_up_to_date"] += 1
            continue
        try:
            bars, readj = backfill_symbol(conn, client, sym, start, cutoff, None if wait else 0)
            stats["updated"] += 1
            stats["bars"] += bars
            if readj:
                stats["readjusted"].append(sym)
        except NotFound:
            stats["not_found"].append(sym)
            with conn.cursor() as cur:
                cur.execute("UPDATE us_symbol SET status = 'NOT_FOUND', updated_at = NOW() WHERE symbol = %s", (sym,))
        except TiingoError as exc:
            if "budget exhausted" in str(exc) or "rejected the API key" in str(exc) or "429" in str(exc):
                stats["stopped_early"] = f"{sym}: {exc}"
                break
            stats["failures"][sym] = str(exc)[:200]
        if progress and (n % 10 == 0 or n == len(symbols)):
            progress(f"{n}/{len(symbols)} symbols, {stats['updated']} updated, {stats['bars']} bars", flush=True)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="US daily backfill (Tiingo)")
    ap.add_argument("--symbols", nargs="+")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-wait", action="store_true", help="stop instead of waiting when the rate limit is reached")
    args = ap.parse_args()

    import os  # noqa: PLC0415

    import psycopg  # noqa: PLC0415

    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    cfg = load_config()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        upsert_symbols(conn, [{"symbol": cfg["benchmark"], "name": cfg["benchmark"], "sector": "ETF"}], "BENCHMARK")
        symbols = [cfg["benchmark"]]
        for name, path in cfg["universes"].items():
            uni = read_universe(ROOT / path)
            upsert_symbols(conn, uni, name)
            symbols += [r["symbol"].strip().upper() for r in uni]
        symbols = list(dict.fromkeys(symbols))          # an index overlap is downloaded once
        if args.symbols:
            wanted = {s.upper() for s in args.symbols}
            symbols = [s for s in symbols if s in wanted] + sorted(wanted - set(symbols))
            upsert_symbols(conn, [{"symbol": s, "name": None, "sector": None} for s in wanted - set(symbols)], "ADHOC")
        if args.limit:
            symbols = symbols[:args.limit]
        try:
            client = Tiingo(os.environ.get("TIINGO_API_KEY", "").strip(),
                            Budget(conn, int(cfg["rate_limit"]["per_hour"]), int(cfg["rate_limit"]["per_day"])))
        except TiingoError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        todo = sum(1 for s in symbols)
        print(f"{todo} symbols; free tier allows ~{cfg['rate_limit']['per_hour']}/hour, so a first full download "
              f"takes about {todo / int(cfg['rate_limit']['per_hour']):.1f} h. Up-to-date symbols are skipped.", flush=True)
        stats = run(conn, client, symbols, date.fromisoformat(str(cfg["start"])), wait=not args.no_wait)
    print(json.dumps(stats, indent=2, default=str))
    return 0 if not stats["failures"] and not stats["stopped_early"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
