"""Write the CSV snapshot that the Algo Trading Desk dashboard shows.

    .venv/bin/python scripts/dashboard_snapshot.py            # -> data/dashboard/*.csv

Reads the local database (paper account, orders, US scan) and Kite (live prices only,
read-only). Your real Kite holdings are deliberately NOT included. The files land in data/
(git-ignored); they are then attached to the dashboard, where everyone who can open it can
read them.
"""
from __future__ import annotations

import csv
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from services.us import paper  # noqa: E402
from shared.utils.settings import ROOT, database_url, load_env  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
OUT = ROOT / "data" / "dashboard"
ACTIVE_ORDER = ("RISK_APPROVED", "MANUALLY_APPROVED", "ORDER_REQUESTED", "OPEN", "PARTIALLY_FILLED")


def write(name: str, cols: list[str], rows: list[dict]) -> None:
    with open(OUT / name, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r[k]) for k in cols})


def r2(x):
    return None if x is None else round(float(x), 2)


def main() -> int:
    load_env()
    import psycopg

    from shared.broker.kite_client import get_kite
    OUT.mkdir(parents=True, exist_ok=True)
    kite = get_kite()
    now = datetime.now(timezone.utc)
    as_of = now.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
    capital = float(yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())["initial_capital_inr"])

    with psycopg.connect(database_url()) as conn:
        pos = conn.execute("""SELECT i.tradingsymbol, p.quantity, p.average_price, p.realised_pnl,
                                     c.stop_price, c.id, (o.event_at AT TIME ZONE 'Asia/Kolkata')::date
                              FROM position p JOIN instrument i USING (instrument_token)
                              LEFT JOIN trade_candidate c ON c.instrument_token = p.instrument_token
                                   AND c.status = 'POSITION_OPEN'
                              LEFT JOIN LATERAL (SELECT event_at FROM order_event WHERE entity = 'candidate'
                                   AND entity_id = c.id AND to_state = 'POSITION_OPEN' ORDER BY id LIMIT 1) o ON TRUE
                              WHERE p.broker_mode = 'paper' AND p.quantity <> 0""").fetchall()
        orders = conn.execute("""SELECT c.id, i.tradingsymbol, c.status, c.entry_low, c.entry_high, c.stop_price,
                                        c.quantity, c.score, (c.expires_at AT TIME ZONE 'Asia/Kolkata')::date
                                 FROM trade_candidate c JOIN instrument i USING (instrument_token)
                                 WHERE c.status = ANY(%s) ORDER BY c.id""", (list(ACTIVE_ORDER),)).fetchall()
        closed = conn.execute("""SELECT count(*) FROM trade_candidate WHERE status = 'CLOSED'""").fetchone()[0]
        realised = float(conn.execute("SELECT coalesce(sum(realised_pnl), 0) FROM position "
                                      "WHERE broker_mode = 'paper'").fetchone()[0])
        us = conn.execute("""SELECT s.symbol, u.name, u.sector, s.score, s.eligible, s.failed_rules,
                                    s.components->>'close', s.components->>'pivot_price',
                                    s.components->>'pct_below_52w_high', s.scan_date
                             FROM us_scan_result s JOIN us_symbol u USING (symbol)
                             WHERE s.scan_date = (SELECT max(scan_date) FROM us_scan_result)
                             ORDER BY s.eligible DESC, s.score DESC LIMIT 25""").fetchall()
        cfg = paper.Config.load()
        day = conn.execute("SELECT max(session) FROM us_paper_day").fetchone()[0]
        uspos, usplans = paper.open_positions(conn), paper.candidates(conn)
        usclose = {x["symbol"]: paper.last_close(conn, x["symbol"], day) for x in uspos + usplans}
        useq = paper.equity(conn, cfg, day) if day else cfg.capital
        usreal, usclosed = conn.execute("SELECT coalesce(sum(pnl), 0), count(*) FROM us_position "
                                        "WHERE exit_date IS NOT NULL").fetchone()

    syms = sorted({p[0] for p in pos} | {o[1] for o in orders})
    q = kite.quote([f"NSE:{s}" for s in syms]) if syms else {}
    ltp = {s: q[f"NSE:{s}"]["last_price"] for s in syms if f"NSE:{s}" in q}

    # Paper positions (India)
    prow, unreal = [], 0.0
    for sym, qty, avg, rp, stop, cid, entered in pos:
        px = ltp.get(sym, float(avg))
        u = (px - float(avg)) * qty
        unreal += u
        prow.append({"market": "India", "id": cid, "symbol": sym, "qty": qty, "entry_price": r2(avg), "last_price": r2(px),
                     "stop": r2(stop), "unrealised_pnl": r2(u), "pnl_pct": r2((px / float(avg) - 1) * 100),
                     "risk_to_stop": r2((px - float(stop)) * qty) if stop else None,
                     "entered": str(entered) if entered else ""})
    write("paper_positions.csv", ["market", "id", "symbol", "qty", "entry_price", "last_price", "stop",
                                  "unrealised_pnl", "pnl_pct", "risk_to_stop", "entered"], prow)

    label = {"OPEN": "Buy-stop resting", "MANUALLY_APPROVED": "Approved, waiting for range",
             "RISK_APPROVED": "Awaiting your approval", "ORDER_REQUESTED": "Order sent",
             "PARTIALLY_FILLED": "Partly filled"}
    orow = []
    for cid, sym, st, lo, hi, stop, qty, score, exp in orders:
        px = ltp.get(sym)
        orow.append({"market": "India", "id": cid, "symbol": sym, "status": label.get(st, st), "score": r2(score),
                     "trigger": r2(lo), "max_price": r2(hi), "stop": r2(stop), "qty": qty, "last_price": r2(px),
                     "to_trigger_pct": r2((float(lo) / px - 1) * 100) if px else None, "expires": str(exp)})
    write("paper_orders.csv", ["market", "id", "symbol", "status", "score", "trigger", "max_price", "stop", "qty",
                               "last_price", "to_trigger_pct", "expires"], orow)

    write("paper_account.csv", ["market", "capital", "realised_pnl", "unrealised_pnl", "equity", "open_positions",
                                "working_orders", "closed_trades", "as_of", "status"],
          [{"market": "India", "capital": capital, "realised_pnl": r2(realised), "unrealised_pnl": r2(unreal),
            "equity": r2(capital + realised + unreal), "open_positions": len(prow), "working_orders": len(orow),
            "closed_trades": closed, "as_of": as_of, "status": "Paper trading live (VCP, manual approval)"},
           {"market": "US", "capital": cfg.capital, "realised_pnl": r2(usreal),
            "unrealised_pnl": r2(useq - cfg.capital - float(usreal)), "equity": r2(useq), "open_positions": len(uspos),
            "working_orders": len(usplans), "closed_trades": usclosed, "as_of": f"{day} close",
            "status": "Simulated from daily prices (VCP, manual approval)"}])

    write("us_positions.csv", ["market", "id", "symbol", "qty", "entry_price", "last_price", "stop", "unrealised_pnl",
                               "pnl_pct", "risk_to_stop", "entered"],
          [{"market": "US", "id": f"US{x['candidate_id']}", "symbol": x["symbol"], "qty": f"{x['quantity']:g}",
            "entry_price": r2(x["entry_price"]), "last_price": r2(c), "stop": r2(x["stop_price"]),
            "unrealised_pnl": r2((c - x["entry_price"]) * x["quantity"]), "pnl_pct": r2((c / x["entry_price"] - 1) * 100),
            "risk_to_stop": r2((c - x["stop_price"]) * x["quantity"]), "entered": str(x["entry_date"])}
           for x in uspos for c in [usclose[x["symbol"]]]])
    write("us_orders.csv", ["market", "id", "symbol", "name", "status", "score", "trigger", "max_price", "stop", "qty",
                            "last_price", "to_trigger_pct"],
          [{"market": "US", "id": f"US{x['id']}", "symbol": x["symbol"], "name": x["name"],
            "status": "Awaiting your approval" if x["status"] == "AWAITING" else "Approved, waiting for trigger",
            "score": r2(x["score"]), "trigger": r2(x["trigger_price"]), "max_price": r2(x["max_price"]),
            "stop": r2(x["stop_price"]), "qty": f"{x['quantity']:g}", "last_price": r2(c),
            "to_trigger_pct": r2((x["trigger_price"] / c - 1) * 100)} for x in usplans for c in [usclose[x["symbol"]]]])

    urow = [{"market": "US", "symbol": s, "name": n, "sector": sec, "score": r2(sc), "eligible": "yes" if el else "no",
             "failed_rules": ", ".join(fr or []), "close": r2(cl), "pivot": r2(pv), "below_52w_high_pct": r2(b52),
             "scan_date": str(sd)} for s, n, sec, sc, el, fr, cl, pv, b52, sd in us]
    write("us_watchlist.csv", ["market", "symbol", "name", "sector", "score", "eligible", "failed_rules", "close",
                               "pivot", "below_52w_high_pct", "scan_date"], urow)
    print(f"Snapshot {as_of}: {len(prow)} positions, {len(orow)} orders; "
          f"US {len(uspos)} positions, {len(usplans)} plans, {len(urow)} scan rows -> {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
