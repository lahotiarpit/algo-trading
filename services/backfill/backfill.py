"""Historical candle backfill (README §16).

For each instrument in the selected universes:
  1. Work out what's missing: from the last stored candle (minus a small overlap)
     up to the last COMPLETED candle; or the default lookback if nothing is stored.
  2. Request candles in Kite-sized windows (2000 days daily, 100 for 5-minute, 60 for 1-minute),
     paced under Kite's historical rate limit, retrying transient failures with jitter.
  3. Compare the overlap with what's stored. If prices differ (a split or bonus was
     applied retroactively) re-download the full history for that instrument.
  4. Upsert idempotently, one transaction per instrument (so a crash loses nothing).
  5. Record gaps against the NIFTY 50 trading calendar in data_gap.

    .venv/bin/python -m services.backfill.backfill                       # daily + 5-minute
    .venv/bin/python -m services.backfill.backfill --interval day --symbols RELIANCE TCS
    .venv/bin/python -m services.backfill.backfill --interval 5minute --limit 5
    .venv/bin/python -m services.backfill.backfill --interval minute     # NIFTY 50, NIFTY BANK, SENSEX, INDIA VIX
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time as _time
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from shared.broker.errors import BrokerAuthError
from shared.broker.market import adapter

IST = ZoneInfo("Asia/Kolkata")
CALENDAR_SYMBOL = "NIFTY 50"  # its trading days/bars define the expected calendar
DAY_COMPLETE_AFTER = time(15, 45)  # IST; daily candle is final after the close + buffer
PRICE_TOLERANCE = 0.001  # 0.1% close mismatch on overlap => treat as corporate-action adjustment


@dataclass(frozen=True)
class Spec:
    interval: str
    table: str
    max_days: int            # Kite per-request limit
    default_days: int        # lookback when nothing is stored
    overlap: timedelta       # re-fetched on every incremental run to detect adjustments
    universes: tuple[str, ...]
    symbols: tuple[str, ...] = ()   # fixed instrument list instead of universes (e.g. indices for 1-minute)


SPECS = {
    "day": Spec("day", "candle_1d", 2000, 365 * 10, timedelta(days=10), ("NIFTY200", "FNO_UNDERLYINGS")),
    "5minute": Spec("5minute", "candle_5m", 100, 365, timedelta(days=3), ("FNO_UNDERLYINGS",)),
    # Intraday research: indices only (Kite has no continuous intraday futures history).
    "minute": Spec("minute", "candle_1m", 60, 365 * 12, timedelta(days=2), (),
                   ("NIFTY 50", "NIFTY BANK", "SENSEX", "INDIA VIX")),
}
SPECS_TABLE = {k: v.table for k, v in SPECS.items()}


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def completed_until(interval: str, now: datetime) -> datetime:
    """Latest IST (naive) bar START time that is fully complete at ``now``."""
    now_ist = now.astimezone(IST)
    if interval == "day":
        d = now_ist.date() if now_ist.time() >= DAY_COMPLETE_AFTER else now_ist.date() - timedelta(days=1)
        return datetime.combine(d, time.min)
    minutes = int(interval.replace("minute", "") or 1)
    # bar [start, start+minutes) is complete once start+minutes <= now - 1 min of settling
    latest_end = now_ist.replace(tzinfo=None, second=0, microsecond=0) - timedelta(minutes=1)
    floored = latest_end - timedelta(minutes=latest_end.minute % minutes)
    return floored - timedelta(minutes=minutes)


def windows(start: datetime, end: datetime, max_days: int) -> list[tuple[datetime, datetime]]:
    """Split [start, end] into request windows no longer than Kite allows."""
    out, step, s = [], timedelta(days=max_days - 1), start
    while s <= end:
        e = min(s + step, end)
        out.append((s, e))
        s = e + timedelta(seconds=1)
    return out


def bar_key(interval: str, dt: datetime):
    """Storage key for a Kite candle timestamp: IST date for daily, aware datetime otherwise."""
    return dt.astimezone(IST).date() if interval == "day" else dt.astimezone(timezone.utc)


def adjusted(stored: dict, fetched: dict, tol: float = PRICE_TOLERANCE) -> bool:
    """True if any overlapping bar's close differs by more than ``tol`` (relative)."""
    for k, old in stored.items():
        new = fetched.get(k)
        if new is not None and old and abs(float(new) - float(old)) / abs(float(old)) > tol:
            return True
    return False


class RateLimiter:
    def __init__(self, per_second: float, clock=_time.monotonic, sleep=_time.sleep) -> None:
        self.min_gap = 1.0 / per_second
        self._clock, self._sleep, self._last = clock, sleep, None

    def wait(self) -> None:
        now = self._clock()
        if self._last is not None and now - self._last < self.min_gap:
            self._sleep(self.min_gap - (now - self._last))
        self._last = self._clock()


class FatalAuthError(RuntimeError):
    pass


def _is_retryable(exc: Exception) -> bool:
    name = type(exc).__name__
    if name == "TokenException" or isinstance(exc, BrokerAuthError):
        raise FatalAuthError(f"Login token rejected; log in again: {adapter().LOGIN_HELP}") from None
    if name in ("NetworkException", "DataException", "GeneralException", "ConnectionError",
                "Timeout", "ReadTimeout", "ConnectTimeout", "ChunkedEncodingError"):
        return True
    return "too many requests" in str(exc).lower()


@dataclass
class Fetcher:
    kite: object
    limiter: RateLimiter
    max_retries: int = 4
    sleep: object = _time.sleep
    requests: int = 0

    def fetch(self, token: int, start: datetime, end: datetime, interval: str) -> list[dict]:
        for attempt in range(self.max_retries + 1):
            self.limiter.wait()
            self.requests += 1
            try:
                return self.kite.historical_data(token, start, end, interval)
            except Exception as exc:  # noqa: BLE001
                if attempt == self.max_retries or not _is_retryable(exc):
                    raise
                self.sleep(min(30.0, 2 ** attempt) + random.uniform(0, 0.5))
        return []


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def select_fixed(conn, symbols) -> list[tuple[int, str, str]]:
    """(token, symbol, segment) for a fixed list of NSE cash/index symbols; calendar index first."""
    with conn.cursor() as cur:
        cur.execute("SELECT instrument_token, tradingsymbol, segment FROM instrument "
                    "WHERE active AND segment IN ('NSE', 'INDICES') AND tradingsymbol = ANY(%s)", (list(symbols),))
        rows = sorted(cur.fetchall(), key=lambda r: r[1])
    return sorted(rows, key=lambda r: r[1] != CALENDAR_SYMBOL)


def select_instruments(conn, universes, symbols=None) -> list[tuple[int, str, str]]:
    """(token, symbol, segment) for active NSE cash/index instruments; calendar index first."""
    sql = """SELECT DISTINCT i.instrument_token, i.tradingsymbol, i.segment
             FROM instrument i JOIN universe_member u USING (instrument_token)
             WHERE i.active AND u.valid_to IS NULL AND u.universe = ANY(%s)
               AND i.segment IN ('NSE', 'INDICES')"""
    params: list = [list(universes)]
    if symbols:
        sql += " AND i.tradingsymbol = ANY(%s)"
        params.append(list(symbols))
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = sorted(cur.fetchall(), key=lambda r: r[1])
        cur.execute("SELECT instrument_token, tradingsymbol, segment FROM instrument "
                    "WHERE active AND segment = 'INDICES' AND tradingsymbol = %s", (CALENDAR_SYMBOL,))
        cal = cur.fetchone()
    if cal:
        rows = [cal] + [r for r in rows if r[0] != cal[0]]
    return rows


def stored_closes(conn, table: str, token: int, since) -> dict:
    with conn.cursor() as cur:
        cur.execute(f"SELECT ts, close FROM {table} WHERE instrument_token = %s AND ts >= %s", (token, since))
        return dict(cur.fetchall())


def stored_range(conn, table: str, token: int):
    with conn.cursor() as cur:
        cur.execute(f"SELECT min(ts), max(ts) FROM {table} WHERE instrument_token = %s", (token,))
        return cur.fetchone()


def write_candles(conn, table: str, token: int, rows: list[tuple], replace_all: bool) -> int:
    with conn.cursor() as cur:
        if replace_all:
            cur.execute(f"DELETE FROM {table} WHERE instrument_token = %s", (token,))
        if not rows:
            return 0
        cols = "instrument_token, ts, open, high, low, close, volume, oi"
        cur.execute(f"CREATE TEMP TABLE IF NOT EXISTS stage_{table} (LIKE {table} INCLUDING DEFAULTS) "
                    "ON COMMIT DELETE ROWS")
        with cur.copy(f"COPY stage_{table} ({cols}) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r)
        cur.execute(
            f"""INSERT INTO {table} ({cols}) SELECT {cols} FROM stage_{table}
                ON CONFLICT (instrument_token, ts) DO UPDATE SET open = EXCLUDED.open, high = EXCLUDED.high,
                  low = EXCLUDED.low, close = EXCLUDED.close, volume = EXCLUDED.volume, oi = EXCLUDED.oi""")
        return cur.rowcount


def bars_per_day(conn, table: str, token: int) -> dict:
    """{IST date: number of bars} for one instrument (always 1 per day for daily)."""
    day_expr = "ts" if table == "candle_1d" else "(ts AT TIME ZONE 'Asia/Kolkata')::date"
    with conn.cursor() as cur:
        cur.execute(f"SELECT {day_expr}, count(*) FROM {table} WHERE instrument_token = %s GROUP BY 1", (token,))
        return dict(cur.fetchall())


def session_profile(conn, token: int) -> dict:
    """{IST date: (first bar time, last bar time, bar count)} from 5-minute candles."""
    with conn.cursor() as cur:
        cur.execute("""SELECT (ts AT TIME ZONE 'Asia/Kolkata')::date,
                              min((ts AT TIME ZONE 'Asia/Kolkata')::time),
                              max((ts AT TIME ZONE 'Asia/Kolkata')::time), count(*)
                       FROM candle_5m WHERE instrument_token = %s GROUP BY 1""", (token,))
        return {d: (f, l, n) for d, f, l, n in cur.fetchall()}


def find_gaps(calendar: dict, mine: dict) -> list[tuple]:
    """Calendar days inside the instrument's own history where it has fewer bars than the
    calendar. Returns (date, reason)."""
    if not mine:
        return []
    lo, hi = min(mine), max(mine)
    return [(d, f"{mine.get(d, 0)}/{n} bars vs calendar") for d, n in sorted(calendar.items())
            if lo <= d <= hi and mine.get(d, 0) < n]


def _slots(first: time, last: time, minutes: int = 5) -> int:
    return (last.hour * 60 + last.minute - first.hour * 60 - first.minute) // minutes + 1


STOCK_SESSION_OFFSET = timedelta(minutes=15)  # stocks may stop 15 min before the index (from 2026-08)


def find_intraday_gaps(index_profile: dict, mine: dict) -> list[tuple]:
    """Stock 5-minute days that aren't a complete session. Returns (date, reason).

    A day is complete when the stock's bars start at the index's first bar, have no holes,
    and end at a known session end: the index's last bar, or 15 minutes earlier (the
    staggered 15:15 stock session, also seen on special sessions such as Muhurat).
    """
    if not mine:
        return []
    lo, hi = min(mine), max(mine)
    out = []
    for d, (i_first, i_last, _n) in sorted(index_profile.items()):
        if not lo <= d <= hi:
            continue
        if d not in mine:
            out.append((d, "no five-minute bars on an index trading day"))
            continue
        first, last, n = mine[d]
        early_end = (datetime.combine(d, i_last) - STOCK_SESSION_OFFSET).time()
        problems = []
        if first != i_first:
            problems.append(f"starts {first:%H:%M} not {i_first:%H:%M}")
        if last not in (i_last, early_end):
            problems.append(f"ends {last:%H:%M}, expected {early_end:%H:%M} or {i_last:%H:%M}")
        if n != _slots(first, last):
            problems.append(f"{_slots(first, last) - n} missing bars inside {first:%H:%M}-{last:%H:%M}")
        if problems:
            out.append((d, "; ".join(problems)))
    return out


def record_gaps(conn, interval: str, token: int, missing: list[tuple]) -> int:
    """Replace this instrument's OPEN gaps with ``missing`` [(date, reason)]."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM data_gap WHERE instrument_token = %s AND timeframe = %s AND status = 'OPEN'",
                    (token, interval))
        rows = []
        for d, reason in missing:
            start = datetime.combine(d, time(9, 15), tzinfo=IST)
            end = datetime.combine(d, time(15, 30), tzinfo=IST)
            rows.append((token, interval, start, end, reason[:200]))
        if rows:
            cur.executemany(
                "INSERT INTO data_gap (instrument_token, timeframe, gap_start, gap_end, status, reason) "
                "VALUES (%s, %s, %s, %s, 'OPEN', %s) ON CONFLICT (instrument_token, timeframe, gap_start) "
                "DO UPDATE SET status = 'OPEN', reason = EXCLUDED.reason, gap_end = EXCLUDED.gap_end",
                rows)
    return len(rows)


def recompute_gaps(conn, spec: Spec, instruments, cal_token: int) -> int:
    """Gap pass over all instruments, once their data is in.

    Daily: every instrument vs NIFTY 50 trading days. 5-minute: indices vs NIFTY 50 bar
    counts; stocks vs a complete-session check (see find_intraday_gaps)."""
    total = 0
    index_counts = bars_per_day(conn, spec.table, cal_token)
    index_profile = session_profile(conn, cal_token) if spec.interval != "day" else None
    for token, _symbol, segment in instruments:
        if token == cal_token:
            continue
        if spec.interval == "day":
            missing = [(d, f"no daily candle on a {CALENDAR_SYMBOL} trading day")
                       for d, _ in find_gaps(index_counts, bars_per_day(conn, spec.table, token))]
        elif segment == "INDICES":
            missing = [(d, f"{r} ({CALENDAR_SYMBOL})")
                       for d, r in find_gaps(index_counts, bars_per_day(conn, spec.table, token))]
        else:
            missing = find_intraday_gaps(index_profile, session_profile(conn, token))
        with conn.transaction():
            total += record_gaps(conn, spec.interval, token, missing)
    return total


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
@dataclass
class Result:
    instruments: int = 0
    candles: int = 0
    refetched_full: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    gap_records: int = 0


def _ist_naive(interval: str, stored) -> datetime:
    """Stored key (date or aware datetime) -> naive IST datetime used for Kite requests."""
    return datetime.combine(stored, time.min) if interval == "day" else stored.astimezone(IST).replace(tzinfo=None)


def backfill_instrument(conn, fetcher: Fetcher, spec: Spec, token: int, now: datetime,
                        default_start: datetime) -> tuple[int, bool]:
    """Returns (candles written, whether history was fully re-downloaded due to an adjustment)."""
    cutoff = completed_until(spec.interval, now)
    request_end = cutoff + timedelta(days=1, seconds=-1) if spec.interval == "day" else cutoff
    lo, hi = stored_range(conn, spec.table, token)

    def fetch_range(start: datetime) -> dict:
        out = {}
        for s, e in windows(start, request_end, spec.max_days):
            for c in fetcher.fetch(token, s, e, spec.interval):
                if c["date"].astimezone(IST).replace(tzinfo=None) <= cutoff:  # completed bars only
                    out[bar_key(spec.interval, c["date"])] = c
        return out

    replace = False
    if hi is None:
        fetched = fetch_range(default_start)
    else:
        start = _ist_naive(spec.interval, hi) - spec.overlap
        fetched = fetch_range(start)
        since = start.date() if spec.interval == "day" else start.replace(tzinfo=IST)
        if adjusted(stored_closes(conn, spec.table, token, since), {k: c["close"] for k, c in fetched.items()}):
            replace = True
            fetched = fetch_range(min(default_start, _ist_naive(spec.interval, lo)))
            if not fetched:
                raise RuntimeError("adjustment detected but full re-download returned no data; kept old data")

    rows = [(token, k, c["open"], c["high"], c["low"], c["close"], c.get("volume", 0), c.get("oi"))
            for k, c in sorted(fetched.items())]
    with conn.transaction():
        write_candles(conn, spec.table, token, rows, replace_all=replace)
    return len(rows), replace


def run_interval(conn, kite, spec: Spec, *, symbols=None, limit=None, now=None,
                 per_second: float = 2.5, sleep=_time.sleep, progress=print) -> dict:
    # Autocommit, so each `conn.transaction()` below is a real per-instrument transaction
    # (not a savepoint inside one giant transaction that a single failure would roll back).
    if not conn.autocommit:
        conn.commit()
        conn.autocommit = True
    now = now or datetime.now(timezone.utc)
    default_start = datetime.combine(now.astimezone(IST).date() - timedelta(days=spec.default_days), time.min)
    if spec.symbols:
        instruments = select_fixed(conn, [x for x in spec.symbols if not symbols or x in symbols])
    else:
        instruments = select_instruments(conn, spec.universes, symbols)
    if limit:
        instruments = instruments[:limit]
    cal_token = instruments[0][0] if instruments and instruments[0][1] == CALENDAR_SYMBOL else None

    fetcher = Fetcher(kite, RateLimiter(per_second, sleep=sleep), sleep=sleep)
    res = Result()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO sync_run (job) VALUES (%s) RETURNING id", (f"backfill_{spec.interval}",))
        run_id = cur.fetchone()[0]
    conn.commit()

    status = "SUCCESS"
    try:
        for n, (token, symbol, _segment) in enumerate(instruments, 1):
            try:
                written, refetched = backfill_instrument(conn, fetcher, spec, token, now, default_start)
                res.instruments += 1
                res.candles += written
                if refetched:
                    res.refetched_full.append(symbol)
            except FatalAuthError:
                raise
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                res.failures[symbol] = f"{type(exc).__name__}: {str(exc)[:150]}"
            if progress and (n % 25 == 0 or n == len(instruments)):
                progress(f"[{spec.interval}] {n}/{len(instruments)} instruments, {res.candles} candles, "
                         f"{fetcher.requests} requests, {len(res.failures)} failures")
        if cal_token and spec.interval in ("day", "5minute"):   # 1-minute completeness: see services.intraday.data
            res.gap_records = recompute_gaps(conn, spec, instruments, cal_token)
        if res.failures:
            status = "PARTIAL"
    except FatalAuthError as exc:
        conn.rollback()
        res.failures["*"] = str(exc)
        status = "FAILED"
    stats = {"interval": spec.interval, "instruments": res.instruments, "candles_written": res.candles,
             "requests": fetcher.requests, "full_refetch": res.refetched_full, "failures": res.failures,
             "open_gap_records": res.gap_records,
             "completed_until_ist": completed_until(spec.interval, now).isoformat()}
    with conn.cursor() as cur:
        cur.execute("UPDATE sync_run SET finished_at = NOW(), status = %s, stats = %s WHERE id = %s",
                    (status, json.dumps(stats, default=str), run_id))
    conn.commit()
    stats["status"] = status
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Backfill historical candles from Kite")
    ap.add_argument("--interval", choices=["day", "5minute", "minute", "all"], default="all",
                    help="'all' = day + 5minute; 'minute' = 1-minute index history for intraday research")
    ap.add_argument("--symbols", nargs="+", help="restrict to these tradingsymbols (NIFTY 50 is always added)")
    ap.add_argument("--limit", type=int, help="only the first N instruments (for trial runs)")
    ap.add_argument("--universes", nargs="+", help="override the universes to backfill, e.g. NSE_EQ_ALL")
    ap.add_argument("--gaps-only", action="store_true", help="recompute data_gap from stored candles; no downloads")
    args = ap.parse_args()

    if args.gaps_only:
        import psycopg  # noqa: PLC0415
        from shared.utils.settings import database_url  # noqa: PLC0415
        intervals = ["day", "5minute"] if args.interval == "all" else [args.interval]
        with psycopg.connect(database_url(), autocommit=True) as conn:
            for iv in intervals:
                inst = select_instruments(conn, args.universes or SPECS[iv].universes, args.symbols)
                if not inst or inst[0][1] != CALENDAR_SYMBOL:
                    print(f"[{iv}] {CALENDAR_SYMBOL} missing; cannot compute gaps", file=sys.stderr)
                    return 1
                print(f"[{iv}] {recompute_gaps(conn, SPECS[iv], inst, inst[0][0])} open gap records")
        return 0

    import psycopg  # noqa: PLC0415
    from shared.broker.market import get_market  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415

    try:
        kite = get_market()
        intervals = ["day", "5minute"] if args.interval == "all" else [args.interval]
        exit_code = 0
        with psycopg.connect(database_url()) as conn:
            for iv in intervals:
                spec = replace(SPECS[iv], universes=tuple(args.universes)) if args.universes else SPECS[iv]
                stats = run_interval(conn, kite, spec, symbols=args.symbols, limit=args.limit)
                print(json.dumps(stats, indent=2, default=str))
                if stats["status"] == "FAILED":
                    return 2
                if stats["status"] == "PARTIAL":
                    exit_code = 1
        return exit_code
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
