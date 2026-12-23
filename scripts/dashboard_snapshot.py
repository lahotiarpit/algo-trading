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


def moomoo_state() -> dict | None:
    """Read-only look at the Moomoo PAPER account (positions, totals, our orders). None if OpenD is down."""
    from services.us.moomoo_feed import FeedConfig, opend_reachable
    fc = FeedConfig.load()
    if not opend_reachable(fc):
        return None
    from services.us.moomoo_broker import MoomooPaper    # PAPER (SIMULATE) only
    b = MoomooPaper(fc.host, fc.port)
    try:
        return {"positions": b.positions(), "account": b.account(), "orders": b.order_rows(),
                "at": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")}
    except RuntimeError as exc:
        print(f"Moomoo read failed, US uses the local record instead: {exc}")
        return None
    finally:
        b.close()


DAY_COLS = ["day", "ledger", "trades", "open", "wins", "losses", "targets", "stops", "other_exits", "best",
            "worst", "charges", "net_pnl", "notes"]
DAY_SQL = """
WITH t AS (
  SELECT (entry_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
         CASE WHEN note LIKE 'auto score100:%%' THEN 'Stocks: automatic score 100'
              WHEN note LIKE 'auto inplay:%%' THEN 'Stocks: in play (automatic)' ELSE 'Stocks: manual' END AS ledger,
         tradingsymbol AS sym, status, exit_reason, fees, pnl
  FROM equity_paper_trade WHERE entry_at IS NOT NULL
  UNION ALL
  SELECT trade_date, 'Options: rule-based (' || strategy || ')', option_symbol, status, exit_reason, fees, pnl
  FROM strategy_paper_trade WHERE entry_at IS NOT NULL
  UNION ALL
  SELECT (entry_at AT TIME ZONE 'Asia/Kolkata')::date, 'Options: manual', tradingsymbol, status, exit_reason,
         coalesce(entry_fees, 0) + coalesce(exit_fees, 0), pnl
  FROM options_paper_trade WHERE entry_at IS NOT NULL
  UNION ALL
  SELECT (entry_at AT TIME ZONE 'Asia/Kolkata')::date, 'MCX futures: manual', tradingsymbol, status, exit_reason, fees, pnl
  FROM mcx_paper_trade WHERE entry_at IS NOT NULL
)
SELECT day, ledger, count(*), count(*) FILTER (WHERE status = 'OPEN'),
       count(*) FILTER (WHERE pnl > 0), count(*) FILTER (WHERE pnl <= 0),
       count(*) FILTER (WHERE exit_reason = 'TARGET'), count(*) FILTER (WHERE exit_reason = 'STOP'),
       count(*) FILTER (WHERE status = 'CLOSED' AND coalesce(exit_reason, '') NOT IN ('TARGET', 'STOP')),
       (array_agg(sym || ' ' || round(pnl) ORDER BY pnl DESC) FILTER (WHERE pnl IS NOT NULL))[1],
       (array_agg(sym || ' ' || round(pnl) ORDER BY pnl) FILTER (WHERE pnl IS NOT NULL))[1],
       coalesce(sum(fees), 0), coalesce(sum(pnl), 0)
FROM t WHERE status <> 'CANCELLED' AND day >= (SELECT max(day) FROM t) - 7
GROUP BY day, ledger ORDER BY day DESC, ledger"""


def day_summary() -> list[dict]:
    """Closed-trade P&L by day and ledger (last ~week with trades), with a Total row per day."""
    import psycopg
    notes = yaml.safe_load(p.read_text()) if (p := ROOT / "config" / "desk_day_notes.yml").exists() else {}
    notes = {str(k): v for k, v in (notes or {}).items()}
    with psycopg.connect(database_url()) as conn:
        rows = conn.execute(DAY_SQL).fetchall()
    out: list[dict] = []
    for d in sorted({r[0] for r in rows}, reverse=True):
        part = [r for r in rows if r[0] == d]
        for r in part:
            out.append(dict(zip(DAY_COLS, [f"{d:%a %d %b}", *r[1:9], r[9] or "", r[10] or "", r2(r[11]), r2(r[12]), ""])))
        tot = [sum(int(r[i]) for r in part) for i in range(2, 9)]
        out.append(dict(zip(DAY_COLS, [f"{d:%a %d %b}", "Total", *tot, "", "", r2(sum(float(r[11]) for r in part)),
                                       r2(sum(float(r[12]) for r in part)), notes.get(str(d), "")])))
    return out


def main() -> int:
    load_env()
    import psycopg

    from shared.broker.market import get_market
    OUT.mkdir(parents=True, exist_ok=True)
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
        opt = conn.execute("""SELECT id, tradingsymbol, option_type, strike, expiry, lot_size*lots, entry_price,
                                  (entry_at AT TIME ZONE 'Asia/Kolkata'), target_price, stop_price, exit_price,
                                  (exit_at AT TIME ZONE 'Asia/Kolkata'), exit_reason,
                                  coalesce(entry_fees,0)+coalesce(exit_fees,0), pnl, status
                           FROM options_paper_trade ORDER BY entry_at DESC LIMIT 50""").fetchall()
        conn.execute((ROOT / "sql" / "016_equity_paper.sql").read_text())
        eq = conn.execute("""SELECT id, group_id, tradingsymbol, qty, entry_limit, entry_price,
                                 (entry_at AT TIME ZONE 'Asia/Kolkata'), target_price, stop_price, intraday,
                                 exit_price, (exit_at AT TIME ZONE 'Asia/Kolkata'), exit_reason, fees, pnl, status, side
                          FROM equity_paper_trade WHERE status <> 'CANCELLED' OR entry_at > now() - interval '2 days'
                          ORDER BY group_id DESC, id LIMIT 150""").fetchall()
        conn.execute((ROOT / "sql" / "017_commodities.sql").read_text())
        conn.execute((ROOT / "sql" / "018_mcx_paper.sql").read_text())
        mcx = conn.execute("""SELECT id, group_id, tradingsymbol, side, lots, multiplier, entry_limit, entry_price,
                                     (entry_at AT TIME ZONE 'Asia/Kolkata'), target_price, stop_price, intraday,
                                     exit_price, (exit_at AT TIME ZONE 'Asia/Kolkata'), exit_reason, fees, pnl, status
                              FROM mcx_paper_trade WHERE status <> 'CANCELLED' OR entry_at > now() - interval '2 days'
                              ORDER BY group_id DESC, id LIMIT 50""").fetchall()
        com = conn.execute("""SELECT c.name, c.tradingsymbol, c.expiry, c.ltp, c.prev_close, c.open, c.high, c.low, c.oi,
                                     (c.at AT TIME ZONE 'Asia/Kolkata'), n.headline, (n.ts AT TIME ZONE 'Asia/Kolkata')
                              FROM commodity_quote c
                              LEFT JOIN LATERAL (SELECT headline, coalesce(published_at, seen_at) AS ts FROM news_item
                                                 WHERE c.name = ANY(symbols) AND ext_id LIKE 'commod:%%'
                                                   AND priority <> 'IGNORE'
                                                 ORDER BY coalesce(published_at, seen_at) DESC LIMIT 1) n ON true
                              ORDER BY array_position(ARRAY['CRUDEOIL','GOLD','NATURALGAS'], c.name), c.name""").fetchall()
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
        live = dict(conn.execute("SELECT symbol, last FROM us_quote WHERE session > %s", (day,)).fetchall()) if day else {}
        usclose |= {s: float(v) for s, v in live.items() if s in usclose}   # Moomoo live price, if newer
        uscash = paper.cash(conn, cfg)
        usreal, usclosed = conn.execute("SELECT coalesce(sum(pnl), 0), count(*) FROM us_position "
                                        "WHERE exit_date IS NOT NULL").fetchone()
        purpose = {f"algo:{i}": p for i, p in conn.execute("SELECT id, purpose FROM us_broker_order").fetchall()}
    mm = moomoo_state() if cfg.broker == "moomoo" else None

    syms = sorted({p[0] for p in pos} | {o[1] for o in orders} | {e[2] for e in eq if e[15] in ("PENDING", "OPEN")})
    with psycopg.connect(database_url()) as conn:       # last saved closes, in case Kite isn't logged in
        ltp = {s: float(c) for s, c in conn.execute(
            """SELECT DISTINCT ON (i.tradingsymbol) i.tradingsymbol, k.close FROM candle_1d k JOIN instrument i
               USING (instrument_token) WHERE i.exchange = 'NSE' AND i.tradingsymbol = ANY(%s)
               ORDER BY i.tradingsymbol, k.ts DESC""", (syms,)).fetchall()}
    try:
        q = get_market().quote([f"NSE:{s}" for s in syms]) if syms else {}
        ltp |= {s: q[f"NSE:{s}"]["last_price"] for s in syms if f"NSE:{s}" in q}
    except Exception as exc:  # noqa: BLE001
        print(f"Kite prices unavailable ({type(exc).__name__}); India uses the last saved closes")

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

    # Closed VCP trades: entry and exit fills, charges and why it was sold
    with psycopg.connect(database_url()) as conn:
        vc = conn.execute("""
            SELECT c.id, i.tradingsymbol, c.stop_price, en.filled_quantity, en.average_price,
                   (en.updated_at AT TIME ZONE 'Asia/Kolkata')::date, ex.average_price,
                   (ex.updated_at AT TIME ZONE 'Asia/Kolkata')::date,
                   (SELECT detail->>'reason' FROM order_event WHERE entity = 'order' AND entity_id = ex.id
                      AND detail ? 'reason' ORDER BY id LIMIT 1),
                   (SELECT coalesce(sum(f.fees), 0) FROM execution_fill f WHERE f.order_id IN (en.id, ex.id))
            FROM trade_candidate c JOIN instrument i USING (instrument_token)
            JOIN broker_order en ON en.candidate_id = c.id AND en.purpose = 'ENTRY' AND en.state = 'FILLED'
            JOIN broker_order ex ON ex.candidate_id = c.id AND ex.purpose = 'EXIT' AND ex.state = 'FILLED'
            WHERE c.status = 'CLOSED' AND c.strategy LIKE 'vcp%%' ORDER BY ex.updated_at DESC""").fetchall()
    why = {"STOP": "Stop-loss", "STOP_BREACHED": "Stop-loss", "CLOSE_BELOW_SMA50": "Closed below SMA50", "TIME_STOP": "Time stop", "MANUAL": "Manual"}
    vrow = []
    for cid, sym, stop, qty, ep, ed, xp, xd, reason, fee in vc:
        gross = (float(xp) - float(ep)) * qty
        vrow.append({"market": "India", "id": cid, "symbol": sym, "qty": qty, "entered": str(ed), "entry_price": r2(ep),
                     "stop": r2(stop), "exited": str(xd), "exit_price": r2(xp), "exit_reason": why.get(reason, reason or "—"),
                     "days_held": (xd - ed).days, "charges": r2(fee), "net_pnl": r2(gross - float(fee)),
                     "pnl_pct": r2((float(xp) / float(ep) - 1) * 100)})
    write("vcp_closed.csv", ["market", "id", "symbol", "qty", "entered", "entry_price", "stop", "exited", "exit_price",
                             "exit_reason", "days_held", "charges", "net_pnl", "pnl_pct"], vrow)

    # Manual options paper trades (separate ledger; not part of the VCP account above)
    write("options_trades.csv", ["market", "id", "contract", "qty", "entry_price", "entered", "target", "stop",
                                 "exit_price", "exited", "exit_reason", "gross_pnl", "charges", "net_pnl", "status"],
          [{"market": "India", "id": i, "contract": f"NIFTY {int(k)} {t} {e:%d %b}", "qty": q, "entry_price": r2(ep),
            "entered": f"{ea:%d %b %H:%M}", "target": r2(tg), "stop": r2(sl), "exit_price": r2(xp),
            "exited": f"{xa:%d %b %H:%M}" if xa else "", "exit_reason": xr or "",
            "gross_pnl": r2((float(xp) - float(ep)) * q) if xp is not None else None, "charges": r2(ch),
            "net_pnl": r2(pnl), "status": st}
           for i, sym, t, k, e, q, ep, ea, tg, sl, xp, xa, xr, ch, pnl, st in opt])

    # Manual stock paper trades (separate ledger; a trade with two targets shows as two legs)
    erow = []
    for i, g, sym, q, lim, ep, ea, tg, sl, intra, xp, xa, xr, fee, pnl, st, sd in eq:
        px = ltp.get(sym)
        sgn = -1 if sd == "SHORT" else 1
        live = st == "OPEN" and px is not None and ep is not None
        erow.append({"market": "India", "id": i, "trade": g, "symbol": sym, "side": "Sell (short)" if sgn < 0 else "Buy",
                     "qty": q, "limit": r2(lim),
                     "entry_price": r2(ep), "entered": f"{ea:%d %b %H:%M}" if ep is not None else "",
                     "target": r2(tg), "stop": r2(sl), "holding": "Intraday" if intra else "Overnight OK",
                     "last_price": r2(px), "exit_price": r2(xp), "exited": f"{xa:%d %b %H:%M}" if xa else "",
                     "exit_reason": xr or "", "charges": r2(fee),
                     "pnl": r2(pnl) if pnl is not None else (r2((px - float(ep)) * q * sgn) if live else None),
                     "status": {"PENDING": "Waiting to fill", "OPEN": "Open", "CLOSED": "Closed",
                                "CANCELLED": "Not filled"}.get(st, st)})
    write("equity_trades.csv", ["market", "id", "trade", "symbol", "side", "qty", "limit", "entry_price", "entered", "target",
                                "stop", "holding", "last_price", "exit_price", "exited", "exit_reason", "charges",
                                "pnl", "status"], erow)

    live_mcx = sorted({m[2] for m in mcx if m[17] in ("PENDING", "OPEN")})
    mltp: dict[str, float] = {}
    if live_mcx:
        try:
            mq = get_market().quote([f"MCX:{s}" for s in live_mcx])
            mltp = {s: float(mq[f"MCX:{s}"]["last_price"]) for s in live_mcx if f"MCX:{s}" in mq}
        except Exception as exc:  # noqa: BLE001
            print(f"MCX prices unavailable ({type(exc).__name__})")
    mrow = []
    for (i, g, ts_, sd, lots_, mult, lim, ep, ea, tg, sp, intra, xp, xa, xr, fee, pnl, st) in mcx:
        px = mltp.get(ts_)
        live = st == "OPEN" and px is not None and ep is not None
        mrow.append({"id": i, "trade": g, "contract": ts_, "side": "Buy" if sd == "LONG" else "Sell", "lots": lots_,
                     "per_point": r2(float(mult) * lots_), "limit": r2(lim) if lim is not None else "Market",
                     "entry_price": r2(ep), "entered": f"{ea:%d %b %H:%M}" if ep is not None else "",
                     "target": r2(tg), "stop": r2(sp), "holding": "Intraday" if intra else "Overnight OK",
                     "last_price": r2(px) if st in ("PENDING", "OPEN") else None, "exit_price": r2(xp),
                     "exited": f"{xa:%d %b %H:%M}" if xa else "", "exit_reason": xr or "", "charges": r2(fee),
                     "pnl": r2(pnl) if pnl is not None else (
                         r2((px - float(ep)) * float(mult) * lots_ * (1 if sd == "LONG" else -1)) if live else None),
                     "status": {"PENDING": "Waiting to fill", "OPEN": "Open", "CLOSED": "Closed",
                                "CANCELLED": "Not filled"}.get(st, st)})
    write("mcx_trades.csv", ["market", "id", "trade", "contract", "side", "lots", "per_point", "limit", "entry_price",
                             "entered", "target", "stop", "holding", "last_price", "exit_price", "exited",
                             "exit_reason", "charges", "pnl", "status"], [{"market": "India", **r} for r in mrow])
    labels = {"CRUDEOIL": "Crude oil", "GOLD": "Gold", "NATURALGAS": "Natural gas"}
    crow = [{"commodity": labels.get(n, n), "contract": ts_, "expiry": f"{ex:%d %b %Y}", "last": r2(lp),
             "prev_close": r2(pc), "change_pct": r2((float(lp) / float(pc) - 1) * 100) if lp and pc else None,
             "open": r2(op), "high": r2(hi), "low": r2(lo), "oi": oi, "updated": f"{at:%d %b %H:%M}",
             "latest_news": hl or "", "news_at": f"{nt:%d %b %H:%M}" if nt else ""}
            for n, ts_, ex, lp, pc, op, hi, lo, oi, at, hl, nt in com]
    write("commodities.csv", ["commodity", "contract", "expiry", "last", "prev_close", "change_pct", "open", "high",
                              "low", "oi", "updated", "latest_news", "news_at"], crow)

    # ---- US: the Moomoo PAPER account when broker is moomoo (live), else the local simulated record ----
    ours = {x["symbol"]: x for x in uspos}
    if mm:
        mpos = {p["symbol"]: p for p in mm["positions"]}
        uspx = {s_: (mpos[s_]["last"] if s_ in mpos else usclose[s_]) for s_ in ours}
        us_rows = []
        for p in mm["positions"]:
            x = ours.get(p["symbol"])
            qn = x["quantity"] if x else p["qty"]
            ent = x["entry_price"] if x else p["cost"]
            us_rows.append({"market": "US", "id": f"US{x['candidate_id']}" if x else "", "owner": "Algo" if x else "Yours",
                            "symbol": p["symbol"], "qty": f"{qn:g}", "entry_price": r2(ent), "last_price": r2(p["last"]),
                            "stop": r2(x["stop_price"]) if x else None,
                            "unrealised_pnl": r2((p["last"] - ent) * qn), "pnl_pct": r2((p["last"] / ent - 1) * 100),
                            "risk_to_stop": r2((p["last"] - x["stop_price"]) * qn) if x else None,
                            "entered": str(x["entry_date"]) if x else ""})
        us_rows.sort(key=lambda r: (r["owner"] != "Algo", r["symbol"]))
        us_asof, us_status = mm["at"], "Moomoo paper account, $10,000 algo budget (VCP, manual approval)"
        broker_total, broker_cash = r2(mm["account"]["total_assets"]), r2(mm["account"]["cash"])
    else:
        uspx = {s_: usclose[s_] for s_ in ours}
        us_rows = [{"market": "US", "id": f"US{x['candidate_id']}", "owner": "Algo", "symbol": x["symbol"],
                    "qty": f"{x['quantity']:g}", "entry_price": r2(x["entry_price"]), "last_price": r2(c),
                    "stop": r2(x["stop_price"]), "unrealised_pnl": r2((c - x["entry_price"]) * x["quantity"]),
                    "pnl_pct": r2((c / x["entry_price"] - 1) * 100),
                    "risk_to_stop": r2((c - x["stop_price"]) * x["quantity"]), "entered": str(x["entry_date"])}
                   for x in uspos for c in [usclose[x["symbol"]]]]
        us_asof = f"{day} close" + (" (Moomoo not reachable)" if cfg.broker == "moomoo" else "")
        us_status, broker_total, broker_cash = "Simulated from daily prices (VCP, manual approval)", None, None
    useq = uscash + sum(x["quantity"] * uspx[s_] for s_, x in ours.items())

    write("paper_account.csv", ["market", "capital", "realised_pnl", "unrealised_pnl", "equity", "open_positions",
                                "working_orders", "closed_trades", "as_of", "status", "broker_total_assets",
                                "broker_cash"],
          [{"market": "India", "capital": capital, "realised_pnl": r2(realised), "unrealised_pnl": r2(unreal),
            "equity": r2(capital + realised + unreal), "open_positions": len(prow), "working_orders": len(orow),
            "closed_trades": closed, "as_of": as_of, "status": "Paper trading live (VCP, manual approval)"},
           {"market": "US", "capital": cfg.capital, "realised_pnl": r2(usreal),
            "unrealised_pnl": r2(sum((uspx[s_] - x["entry_price"]) * x["quantity"] for s_, x in ours.items())),
            "equity": r2(useq), "open_positions": len(uspos), "working_orders": len(usplans), "closed_trades": usclosed,
            "as_of": us_asof, "status": us_status, "broker_total_assets": broker_total, "broker_cash": broker_cash}])

    write("us_positions.csv", ["market", "id", "owner", "symbol", "qty", "entry_price", "last_price", "stop",
                               "unrealised_pnl", "pnl_pct", "risk_to_stop", "entered"], us_rows)
    mlabel = {"FILLED_ALL": "Filled", "FILLED_PART": "Part filled", "SUBMITTED": "Working", "SUBMITTING": "Sending",
              "WAITING_SUBMIT": "Sending", "CANCELLED_ALL": "Cancelled", "CANCELLED_PART": "Part filled, rest cancelled",
              "FAILED": "Failed", "DISABLED": "Cancelled", "DELETED": "Cancelled"}
    write("us_broker_orders.csv", ["market", "ref", "purpose", "symbol", "side", "qty", "limit_price", "status",
                                   "filled_qty", "avg_price", "placed_et"],
          [{"market": "US", "ref": o["remark"], "purpose": purpose.get(o["remark"], ""), "symbol": o["symbol"],
            "side": o["side"], "qty": f"{o['qty']:g}", "limit_price": r2(o["price"]),
            "status": mlabel.get(o["status"], o["status"]), "filled_qty": f"{o['filled']:g}",
            "avg_price": r2(o["avg"]) if o["filled"] else None, "placed_et": o["time"][:16]}
           for o in (mm["orders"] if mm else [])])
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
    write("day_summary.csv", DAY_COLS, day_summary())
    print(f"Snapshot {as_of}: {len(prow)} positions, {len(orow)} orders; "
          f"US {len(uspos)} positions, {len(usplans)} plans, {len(urow)} scan rows -> {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
