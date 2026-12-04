"""US daily cycle, run by the scheduler as a service. After each finished US session it:
  1. downloads prices for SPY and the stocks held or planned, then updates the paper account;
  2. downloads the rest of the universe (hours, on Tiingo's free tier), scans, and proposes candidates.
Every stage checks the database for what's missing, so a restart resumes instead of repeating.

    .venv/bin/python -m services.us.daily           # keep running
    .venv/bin/python -m services.us.daily --once
"""
from __future__ import annotations

import argparse
import os
import sys
import time as _time
from datetime import date, datetime, timedelta, timezone

from services.alerts.outbox import enqueue_text
from services.us import backfill as bf
from services.us import paper, scan
from services.us.tiingo import Budget, Tiingo

CHECK_EVERY_S = 1800
LATE_PRICES_WAIT = timedelta(hours=10)      # after that, a missing bar means the stock didn't trade


class Incomplete(RuntimeError):
    """Prices the account depends on could not be downloaded: try again later."""


def cycle(conn, client, us: dict, cfg: paper.Config, now: datetime | None = None, progress=print) -> dict:
    now = now or datetime.now(timezone.utc)
    start, spy = date.fromisoformat(str(us["start"])), cfg.benchmark
    out = {"sessions": [], "candidates": None}
    with conn.cursor() as cur:
        cur.execute("SELECT max(scan_date) FROM us_scan_result")
        scanned = cur.fetchone()[0]
    paper.ensure_started(conn, cfg)
    need = [spy] + sorted({r["symbol"] for r in paper.open_positions(conn) + paper.candidates(conn)})
    st = bf.run(conn, client, need, start, now=now, progress=None)
    if st["stopped_early"] or st["failures"]:
        raise Incomplete(str(st["stopped_early"] or st["failures"]))
    paper.ensure_started(conn, cfg)
    with conn.cursor() as cur:
        cur.execute("""SELECT ts FROM us_candle_1d WHERE symbol = %s AND ts > (SELECT max(session) FROM us_paper_day)
                       ORDER BY ts""", (spy,))
        sessions = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT max(ts) FROM us_candle_1d WHERE symbol = %s", (spy,))
        latest = cur.fetchone()[0]
    if sessions and now < datetime.combine(latest, bf.EOD_READY, bf.ET) + LATE_PRICES_WAIT:
        with conn.cursor() as cur:
            cur.execute("SELECT symbol FROM us_symbol WHERE symbol = ANY(%s) AND last_date < %s", (need, latest))
            late = [r[0] for r in cur.fetchall()]
        if late:                       # not published yet; without this a stop could be skipped for the day
            return out | {"waiting_for": late}
    for s in sessions:
        paper.step(conn, s, cfg)
        out["sessions"].append(str(s))
    if scanned is None or scanned < latest:
        with conn.cursor() as cur:
            cur.execute("SELECT symbol FROM us_symbol WHERE universes && %s::text[] AND status = 'ACTIVE' ORDER BY symbol",
                        (list(us["universes"]),))
            rest = [r[0] for r in cur.fetchall()]
        st = bf.run(conn, client, rest, start, now=now, progress=progress)
        if st["stopped_early"]:
            raise Incomplete(st["stopped_early"])
        scan.run(conn, list(us["universes"]), spy)
        out["candidates"] = paper.build(conn, cfg)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="US daily cycle")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415

    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    from shared.utils.singleton import AlreadyRunning, acquire  # noqa: PLC0415
    load_env()
    try:
        while True:
            rc = 0
            try:
                with psycopg.connect(database_url(), autocommit=True) as conn:     # fresh each time: waits last hours
                    acquire(conn, "us_daily")
                    us = bf.load_config()
                    client = Tiingo(os.environ.get("TIINGO_API_KEY", "").strip(),
                                    Budget(conn, int(us["rate_limit"]["per_hour"]), int(us["rate_limit"]["per_day"])))
                    out = cycle(conn, client, us, paper.Config.load())
                if out["sessions"] or out["candidates"] is not None:
                    print(f"{_time.strftime('%H:%M:%S')} {out}", flush=True)
            except AlreadyRunning as exc:
                print(f"Not starting: {exc}.", file=sys.stderr)
                return 3
            except Exception as exc:  # noqa: BLE001 - report once a day, then retry
                rc, msg = 1, f"{type(exc).__name__}: {str(exc)[:300]}"
                print(f"{_time.strftime('%H:%M:%S')} {msg}", flush=True)
                try:
                    import html  # noqa: PLC0415
                    with psycopg.connect(database_url(), autocommit=True) as conn:
                        enqueue_text(conn, "critical", f"us_daily_error:{date.today()}",
                                     f"⚠️ <b>US daily update failed</b> (it will retry)\n{html.escape(msg)}")
                except psycopg.Error:
                    pass
            if args.once:
                return rc
            _time.sleep(CHECK_EVERY_S)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
