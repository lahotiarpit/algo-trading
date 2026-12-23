"""Which Indian broker supplies prices: the INDIA_BROKER setting in .env ("kite" if it isn't set).

    from shared.broker.market import get_market
    k = get_market(); k.quote(["NSE:INFY"])

get_market() returns prices only. The client it hands out has no order calls at all, whichever broker is
behind it, so nothing built on it can trade a real account. To add a broker, see shared/broker/india/__init__.py.

    .venv/bin/python -m shared.broker.market          # which broker, is it logged in, whose data is stored
    .venv/bin/python -m shared.broker.market check    # test every call and its result shape (read-only)
"""
from __future__ import annotations

import importlib
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from shared.broker.errors import BrokerSetupError

DEFAULT = "kite"
CALLS = ("instruments", "historical_data", "quote", "ltp")
OPTIONAL = ("order_margins",)
NEEDS = ("LABEL", "LOGIN_HELP", "LOGIN_NOTE", "login_ok", "connect")
_db_ok: set[str] = set()


def available() -> list[str]:
    return sorted(p.stem for p in (Path(__file__).parent / "india").glob("*.py") if p.stem != "__init__")


def broker_name() -> str:
    from shared.utils.settings import load_env  # noqa: PLC0415
    load_env()
    return os.environ.get("INDIA_BROKER", "").strip().lower() or DEFAULT


def adapter(name: str | None = None):
    name = name or broker_name()
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name not in available():
        raise BrokerSetupError(f"INDIA_BROKER={name!r} has no adapter. Available: {', '.join(available())}")
    mod = importlib.import_module(f"shared.broker.india.{name}")
    missing = [n for n in NEEDS if not hasattr(mod, n)]
    if missing:
        raise BrokerSetupError(f"shared/broker/india/{name}.py is missing: {', '.join(missing)}")
    return mod


def login_ok() -> bool:
    try:
        return bool(adapter().login_ok())
    except Exception:  # noqa: BLE001
        return False


class MarketClient:
    """Passes on the read-only calls and nothing else."""

    def __init__(self, client, name: str) -> None:
        missing = [c for c in CALLS if not callable(getattr(client, c, None))]
        if missing:
            raise BrokerSetupError(f"The {name} adapter's client is missing: {', '.join(missing)}")
        self.broker = name
        for c in CALLS + OPTIONAL:
            if callable(getattr(client, c, None)):
                setattr(self, c, getattr(client, c))


# ---------------------------------------------------------------- one database, one broker's instrument numbers
def database_broker(conn) -> str | None:
    """Whose instrument numbers this database holds; None if it is still empty."""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('market_source') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT broker FROM market_source")
            row = cur.fetchone()
            if row:
                return row[0]
        cur.execute("SELECT to_regclass('instrument') IS NOT NULL")
        if not cur.fetchone()[0]:
            return None
        cur.execute("SELECT EXISTS (SELECT 1 FROM instrument)")
        return DEFAULT if cur.fetchone()[0] else None        # filled before this setting existed: always Kite


def check_database(conn, name: str) -> None:
    owner = database_broker(conn)
    if owner and owner != name:
        raise BrokerSetupError(
            f"This database holds {owner} instrument numbers, but INDIA_BROKER is {name}. The same number can mean a "
            f"different stock at another broker. Point DATABASE_URL at a new database for {name}, or set "
            f"INDIA_BROKER={owner}.")


def claim_database(conn, name: str) -> None:
    """Called by the instrument sync before it writes: an empty database becomes this broker's."""
    check_database(conn, name)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('market_source') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("INSERT INTO market_source (broker) VALUES (%s) ON CONFLICT DO NOTHING", (name,))
        elif name != DEFAULT:
            raise BrokerSetupError("Apply sql/021_market_source.sql to this database first")
    check_database(conn, name)


def _check_own_database(name: str) -> None:
    if name in _db_ok:
        return
    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    try:
        conn = psycopg.connect(database_url(), connect_timeout=5)
    except (psycopg.OperationalError, KeyError):
        return                                               # no database: nothing to mix up yet
    with conn:
        check_database(conn, name)
    _db_ok.add(name)


def get_market() -> MarketClient:
    name = broker_name()
    client = adapter(name).connect()
    _check_own_database(name)
    return MarketClient(client, name)


# ---------------------------------------------------------------- adapter check
def problems(k, now: datetime) -> list[str]:
    """Run every call on well-known symbols and list what doesn't match the contract."""
    bad: list[str] = []

    def want(ok, text):
        if not ok:
            bad.append(text)

    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    ins = k.instruments("NSE")
    by = {r.get("tradingsymbol"): r for r in ins}
    for s, seg in (("RELIANCE", "NSE"), ("NIFTY 50", "INDICES")):
        r = by.get(s)
        want(r, f"instruments: {s} not found")
        if r:
            want(isinstance(r.get("instrument_token"), int), f"instruments: {s} instrument_token must be an int")
            want(r.get("segment") == seg, f"instruments: {s} segment should be {seg!r}, got {r.get('segment')!r}")
            want(r.get("exchange") == "NSE", f"instruments: {s} exchange should be 'NSE'")
            want(r.get("instrument_type") == "EQ", f"instruments: {s} instrument_type should be 'EQ'")
    want(len({r.get("instrument_token") for r in ins}) == len(ins), "instruments: two instruments share a token")
    key = "NSE:RELIANCE"
    q = k.quote([key, "NSE:NO_SUCH_SYMBOL_X"])
    want("NSE:NO_SUCH_SYMBOL_X" not in q, "quote: unknown symbols must be left out")
    want(key in q, f"quote: {key} missing")
    v = q.get(key) or {}
    want(num(v.get("last_price")) and v["last_price"] > 0, "quote: last_price must be a positive number")
    want(num(v.get("volume")), "quote: volume must be a number")
    want(all(num((v.get("ohlc") or {}).get(x)) for x in ("open", "high", "low", "close")), "quote: ohlc incomplete")
    want(all(isinstance((v.get("depth") or {}).get(x), list) for x in ("buy", "sell")), "quote: depth needs buy and sell")
    lp = (k.ltp([key]).get(key) or {})
    want(num(lp.get("last_price")), "ltp: last_price must be a number")
    tok = (by.get("RELIANCE") or {}).get("instrument_token")
    want(lp.get("instrument_token") == v.get("instrument_token") == tok, "instrument_token differs between calls")
    if tok is None:
        return bad
    for interval, days in (("day", 30), ("5minute", 7), ("minute", 7)):
        c = k.historical_data(tok, (now - timedelta(days=days)).replace(tzinfo=None), now.replace(tzinfo=None), interval)
        want(c, f"historical_data {interval}: nothing returned")
        if not c:
            continue
        want(all(num(b.get(x)) for b in c for x in ("open", "high", "low", "close", "volume")),
             f"historical_data {interval}: missing or non-numeric fields")
        ts = [b.get("date") for b in c]
        if not all(isinstance(t, datetime) and t.tzinfo for t in ts):
            bad.append(f"historical_data {interval}: date must be a datetime with a time zone")
            continue
        want(ts == sorted(set(ts)), f"historical_data {interval}: must be oldest first, no repeats")
        if interval != "day":
            first = {}
            for t in ts:
                t = t.astimezone(now.tzinfo)
                first.setdefault(t.date(), t.strftime("%H:%M"))
            want("09:15" in list(first.values())[1:], f"historical_data {interval}: bars must carry their START time "
                                                      f"(first bar of a day 09:15 IST)")
    return bad


def main(argv: list[str]) -> int:
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    if argv not in ([], ["check"]):
        print(__doc__)
        return 2
    try:
        name = broker_name()
        a = adapter(name)
        print(f"Indian broker: {a.LABEL} (INDIA_BROKER={name}); available: {', '.join(available())}")
        print("Login:", "stored and not expired" if login_ok() else f"needed. {a.LOGIN_HELP}")
        try:
            with psycopg.connect(database_url(), connect_timeout=5) as conn:
                print("Database holds:", f"{database_broker(conn) or 'nothing yet'}")
        except (psycopg.OperationalError, KeyError):
            print("Database: not reachable")
        if argv == ["check"]:
            bad = problems(get_market(), datetime.now(ZoneInfo("Asia/Kolkata")))
            print("\n".join(f"  PROBLEM {b}" for b in bad) or "Every call works and returns the right shape.")
            return 1 if bad else 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
