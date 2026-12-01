"""Kill switches (README §29).

New entries are allowed only when ALL of these hold:
  - env TRADING_ENABLED=true (configuration control; defaults to false)
  - env BROKER_MODE matches the mode in use (paper|live)
  - no active row in kill_switch (operational control; GLOBAL starts active)

Risk-reducing exits are still permitted while switches are active.
Automatic switches (e.g. UNRECONCILED_POSITION, MAX_DAILY_LOSS) are set by code; clearing
any switch is a deliberate human action recorded with who did it.

    .venv/bin/python -m services.risk_engine.kill_switch status
    .venv/bin/python -m services.risk_engine.kill_switch set GLOBAL --reason "stop for review"
    .venv/bin/python -m services.risk_engine.kill_switch clear GLOBAL --by <your-name>
"""
from __future__ import annotations

import argparse
import os
import sys

AUTOMATIC = {"MAX_DAILY_LOSS", "MAX_STRATEGY_LOSS", "STALE_MARKET_DATA", "BROKER_DISCONNECTED",
             "DATABASE_UNAVAILABLE", "DUPLICATE_ORDER", "UNRECONCILED_POSITION", "MAX_ORDER_RATE"}


def config_blocks(expected_mode: str) -> list[str]:
    """Configuration-level blocks from the environment. Missing values fail closed."""
    out = []
    if os.environ.get("TRADING_ENABLED", "false").strip().lower() != "true":
        out.append("TRADING_ENABLED=false")
    mode = os.environ.get("BROKER_MODE", "").strip().lower()
    if mode != expected_mode:
        out.append(f"BROKER_MODE={mode or 'unset'} (expected {expected_mode})")
    return out


def active(conn) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT name, coalesce(reason, '') FROM kill_switch WHERE active")
        return dict(cur.fetchall())


def set_switch(conn, name: str, reason: str, by: str) -> None:
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO kill_switch (name, active, reason, set_by, set_at)
                       VALUES (%s, TRUE, %s, %s, NOW())
                       ON CONFLICT (name) DO UPDATE SET active = TRUE, reason = EXCLUDED.reason,
                         set_by = EXCLUDED.set_by, set_at = NOW()""", (name, reason, by))
        cur.execute("INSERT INTO risk_event (severity, rule_code, message, context) VALUES "
                    "('CRITICAL', %s, %s, jsonb_build_object('set_by', %s::text))",
                    (f"KILL_SWITCH_{name}", reason, by))


def clear_switch(conn, name: str, by: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("UPDATE kill_switch SET active = FALSE, reason = %s, set_by = %s, set_at = NOW() "
                    "WHERE name = %s AND active", (f"cleared by {by}", by, name))
        changed = cur.rowcount > 0
        if changed:
            cur.execute("INSERT INTO risk_event (severity, rule_code, message, context) VALUES "
                        "('INFO', %s, 'kill switch cleared', jsonb_build_object('cleared_by', %s::text))",
                        (f"KILL_SWITCH_{name}", by))
        return changed


def entry_blocks(conn, expected_mode: str) -> list[str]:
    """Everything currently blocking NEW entries (empty list = entries allowed)."""
    try:
        db = [f"{k}: {v}" for k, v in active(conn).items()]
    except Exception as exc:  # noqa: BLE001 - can't read switches => fail closed
        db = [f"DATABASE_UNAVAILABLE: {type(exc).__name__}"]
    return config_blocks(expected_mode) + db


def main() -> int:
    ap = argparse.ArgumentParser(description="Kill switches")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("set")
    s.add_argument("name")
    s.add_argument("--reason", required=True)
    s.add_argument("--by", default=os.environ.get("USER", "operator"))
    c = sub.add_parser("clear")
    c.add_argument("name")
    c.add_argument("--by", required=True, help="who is clearing it (recorded)")
    args = ap.parse_args()

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        if args.cmd == "set":
            set_switch(conn, args.name.upper(), args.reason, args.by)
        elif args.cmd == "clear":
            if not clear_switch(conn, args.name.upper(), args.by):
                print(f"{args.name.upper()} was not active")
        blocks = entry_blocks(conn, os.environ.get("BROKER_MODE", "paper").lower())
    print("New entries: " + ("ALLOWED" if not blocks else "BLOCKED"))
    for b in blocks:
        print(f"  - {b}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
