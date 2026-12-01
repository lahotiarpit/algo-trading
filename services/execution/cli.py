"""Operator CLI for candidates and manual approval (README §24, §25: manual approval first).

    .venv/bin/python -m services.execution.cli build                  # candidates from latest scan
    .venv/bin/python -m services.execution.cli list                   # awaiting approval + active
    .venv/bin/python -m services.execution.cli approve 12 --by <your-name>
    .venv/bin/python -m services.execution.cli reject 12 --by <your-name> --reason "earnings next week"
    .venv/bin/python -m services.execution.cli history 12             # full audit trail

Approving only marks a candidate MANUALLY_APPROVED. Orders are placed by the paper
runner, which re-runs every risk check and kill switch at that moment.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from services.backtester.strategy import StrategyParams
from services.execution.candidates import create_from_scan
from services.execution.state_machine import IllegalTransition, transition
from services.risk_engine.risk import RiskConfig
from shared.utils.settings import ROOT


def _paper_equity(conn) -> float:
    """Paper account equity at cost: starting capital + realised P&L (open positions at cost)."""
    cap = yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())["initial_capital_inr"]
    with conn.cursor() as cur:
        cur.execute("SELECT coalesce(sum(realised_pnl), 0) FROM position WHERE broker_mode = 'paper'")
        return float(cap) + float(cur.fetchone()[0])


def main() -> int:
    ap = argparse.ArgumentParser(description="Trade candidates and manual approval")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--scan-date", help="default: latest scan")
    sub.add_parser("list")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("id", type=int)
        p.add_argument("--by", required=True, help="your name, recorded in the audit trail")
        p.add_argument("--reason", required=(name == "reject"))
    h = sub.add_parser("history")
    h.add_argument("id", type=int)
    args = ap.parse_args()

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    with psycopg.connect(database_url(), autocommit=True) as conn, conn.cursor() as cur:
        if args.cmd == "build":
            if args.scan_date:
                scan_date = args.scan_date
            else:
                cur.execute("SELECT max(scan_date) FROM scan_result")
                scan_date = cur.fetchone()[0]
            params = StrategyParams.from_dict(yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())["strategy"])
            stats = create_from_scan(conn, scan_date, params, RiskConfig.from_yaml(ROOT / "config" / "risk.yml"),
                                     _paper_equity(conn))
            print(f"Scan {stats['scan_date']}: {stats['considered']} eligible >= min score, "
                  f"{stats['created']} new candidates")
            print("  risk-approved (awaiting your approval):", ", ".join(stats["approved"]) or "none")
            for sym, why in stats["rejected"].items():
                print(f"  rejected {sym}: {', '.join(why)}")
            return 0

        if args.cmd == "list":
            cur.execute("""SELECT c.id, i.tradingsymbol, c.status, c.score, c.entry_low, c.entry_high, c.stop_price,
                                  c.quantity, c.quantity * (c.entry_low - c.stop_price),
                                  (c.expires_at AT TIME ZONE 'Asia/Kolkata')::timestamp(0)
                           FROM trade_candidate c JOIN instrument i USING (instrument_token)
                           WHERE c.status NOT IN ('CLOSED', 'REJECTED', 'CANCELLED', 'EXPIRED')
                           ORDER BY c.status, c.score DESC""")
            rows = cur.fetchall()
            if not rows:
                print("No active candidates.")
            print(f"{'ID':>5} {'Symbol':<12}{'Status':<19}{'Score':>6} {'Entry range':>21} {'Stop':>10} "
                  f"{'Qty':>6} {'Risk INR':>9}  Expires (IST)")
            for cid, sym, st, sc, lo, hi, stop, q, risk, exp in rows:
                rng = f"{float(lo):.2f}-{float(hi):.2f}"
                print(f"{cid:>5} {sym:<12}{st:<19}{float(sc):>6.1f} {rng:>21} {float(stop):>10.2f} "
                      f"{q or 0:>6} {float(risk or 0):>9.0f}  {exp}")
            return 0

        if args.cmd in ("approve", "reject"):
            to = "MANUALLY_APPROVED" if args.cmd == "approve" else "REJECTED"
            try:
                with conn.transaction():
                    transition(cur, "candidate", args.id, to, f"user:{args.by}",
                               {"reason": args.reason} if args.reason else None, expected="RISK_APPROVED")
            except (IllegalTransition, KeyError) as exc:
                print(f"Not changed: {exc}", file=sys.stderr)
                return 1
            print(f"Candidate {args.id} -> {to} (by {args.by})")
            return 0

        if args.cmd == "history":
            cur.execute("""SELECT (event_at AT TIME ZONE 'Asia/Kolkata')::timestamp(0), entity, entity_id,
                                  coalesce(from_state, '-'), to_state, actor, detail
                           FROM order_event
                           WHERE (entity = 'candidate' AND entity_id = %s)
                              OR (entity = 'order' AND entity_id IN (SELECT id FROM broker_order WHERE candidate_id = %s))
                           ORDER BY event_at, id""", (args.id, args.id))
            for row in cur.fetchall():
                print("  ".join(str(x) for x in row))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
