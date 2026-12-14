"""Manual MCX futures PAPER trades: nothing is sent to Zerodha; fills use live Kite quotes.

    .venv/bin/python -m services.options.mcx_paper check CRUDEOIL --side sell --entry 7390 --stop 7440 \
                     --targets 7290 7200 --lots 2                 # numbers only: risk, reward, charges, margin
    .venv/bin/python -m services.options.mcx_paper trade CRUDEOIL --side sell --limit 7390 --lots 2 \
                     --stop 7440 --targets 7290 7200 [--intraday] [--wait-min 240] [--contract CRUDEOIL27JANFUT]
    .venv/bin/python -m services.options.mcx_paper trade CRUDEOIL --side buy --market --lots 1 --stop 7340 --targets 7480
    .venv/bin/python -m services.options.mcx_paper set 3 --stop 7420 --target 7300    # change a leg (live)
    .venv/bin/python -m services.options.mcx_paper exit 3                             # close a leg now
    .venv/bin/python -m services.options.mcx_paper manage 3 4                         # (re)start watching
    .venv/bin/python -m services.options.mcx_paper list

`trade` uses the nearest future of the commodity (rolled 3 days before expiry, as the tracker does)
unless --contract names one. A buy fills when the best offer is at or below the limit, a sell when
the best bid is at or above it; --market fills at once. Lots are split across the targets (two
targets -> two legs sharing the stop). Each leg closes on its target or the stop: a long sells at the
bid, a short buys back at the offer. --intraday closes 15 min before the MCX session ends; any trade
still open on its contract's expiry day closes then too. Charges follow config/commodities.yml.
"""
from __future__ import annotations

import argparse
import time as _time
from datetime import date, datetime, timedelta

import yaml

from services.alerts.outbox import enqueue_text
from services.commodities.core import IST, in_mcx_session, mcx_close, pick_contract
from services.options.live_quote import LiveQuotes
from shared.utils.settings import ROOT, database_url, load_env

POLL_S = 5
NOTE = "<i>Paper trade (simulated), not investment advice.</i>"


def load_paper_cfg() -> dict:
    return yaml.safe_load((ROOT / "config" / "commodities.yml").read_text())["paper"]


def fees(buy_value: float, sell_value: float, c: dict) -> float:
    """Charges for one round trip (both sides) of a commodity future, from the config rates (percent)."""
    c = c.get("charges", c)                                  # accept the whole paper config too
    p = lambda x: x / 100  # noqa: E731
    brokerage = sum(min(c["brokerage_cap_inr"], p(c["brokerage_pct"]) * v) for v in (buy_value, sell_value))
    turnover = buy_value + sell_value
    txn, sebi = p(c["exchange_txn_pct"]) * turnover, p(c["sebi_pct"]) * turnover
    ctt, stamp = p(c["ctt_sell_pct"]) * sell_value, p(c["stamp_buy_pct"]) * buy_value
    return round(brokerage + txn + sebi + ctt + stamp + p(c["gst_pct"]) * (brokerage + txn + sebi), 2)


def leg_pnl(side: str, entry: float, exit_: float, lots: int, mult: float, c: dict) -> tuple[float, float]:
    """(fees, net P&L) for one leg."""
    value_in, value_out = entry * lots * mult, exit_ * lots * mult
    buy_v, sell_v = (value_in, value_out) if side == "LONG" else (value_out, value_in)
    f = fees(buy_v, sell_v, c)
    gross = (exit_ - entry) * lots * mult * (1 if side == "LONG" else -1)
    return f, round(gross - f, 2)


def square_off_time(now: datetime, minutes_before: int) -> str:
    close = datetime.combine(now.date(), mcx_close(now.date()))
    return (close - timedelta(minutes=minutes_before)).strftime("%H:%M")


def exit_reason(side: str, ltp: float, target: float | None, stop: float | None, hhmm: str,
                must_close_by: str | None) -> str | None:
    """must_close_by: HH:MM after which the leg is squared off (intraday, or expiry day), else None."""
    long = side == "LONG"
    if stop is not None and (ltp <= stop if long else ltp >= stop):
        return "STOP"
    if target is not None and (ltp >= target if long else ltp <= target):
        return "TARGET"
    if must_close_by and hhmm >= must_close_by:
        return "SQUARE_OFF"
    return None


def check_levels(side: str, entry: float, stop: float | None, targets: list[float]) -> list[str]:
    long = side == "LONG"
    errs = []
    if stop is not None and (stop >= entry if long else stop <= entry):
        errs.append(f"stop {stop} is on the wrong side of entry {entry} for a {side.lower()}")
    for t in targets:
        if t is not None and (t <= entry if long else t >= entry):
            errs.append(f"target {t} is on the wrong side of entry {entry} for a {side.lower()}")
    return errs


def split(n: int, parts: int) -> list[int]:
    base, extra = divmod(n, parts)
    return [base + (1 if i < extra else 0) for i in range(parts)]


def now_ist() -> datetime:
    return datetime.now(IST)


def resolve(k, name: str, contract: str | None, today: date) -> dict:
    ins = [i for i in k.instruments("MCX") if i["instrument_type"] == "FUT"]
    if contract:
        row = next((i for i in ins if i["tradingsymbol"] == contract.upper()), None)
    else:
        row = pick_contract(ins, name.upper(), today, 3)
    if not row:
        raise SystemExit(f"no MCX future found for {contract or name}")
    return row


def quote(k, ts: str) -> tuple[float, float | None, float | None]:
    q = k.quote([f"MCX:{ts}"])[f"MCX:{ts}"]
    d = q.get("depth") or {}
    bid = (d.get("buy") or [{}])[0].get("price") or None
    ask = (d.get("sell") or [{}])[0].get("price") or None
    return float(q["last_price"]), bid, ask


def margin(k, ts: str, side: str, lots: int, price: float) -> float | None:
    """Kite's margin calculator (no order is placed). None if unavailable."""
    try:
        r = k.order_margins([{"exchange": "MCX", "tradingsymbol": ts, "transaction_type": "BUY" if side == "LONG" else "SELL",
                              "variety": "regular", "product": "NRML", "order_type": "LIMIT", "quantity": lots,
                              "price": price, "trigger_price": 0}])
        return float(r[0]["total"])
    except Exception:  # noqa: BLE001
        return None


def _alert(conn, key: str, body: str) -> None:
    enqueue_text(conn, "paper_mcx", key, f"{body}\n{NOTE}")


def _side(s: str) -> str:
    return "LONG" if s.lower() in ("buy", "long") else "SHORT"


def plan_text(name: str, ts: str, side: str, entry: float, stop: float | None, targets: list[float], lots: int,
              mult: float, c: dict, mgn: float | None) -> str:
    parts = split(lots, len(targets)) if targets else [lots]
    lines = [f"{side} {lots} lot(s) {ts} at {entry:,.2f} · ₹{mult:g} per point per lot"]
    if stop is not None:
        risk = abs(entry - stop) * lots * mult
        f, _ = leg_pnl(side, entry, stop, lots, mult, c)
        lines.append(f"Stop {stop:,.2f}: {abs(entry - stop):,.2f} points = ₹{risk:,.0f} risk + ₹{f:,.0f} charges")
    for t, n in zip(targets, parts):
        f, net = leg_pnl(side, entry, t, n, mult, c)
        rr = f" · {abs(t - entry) / abs(entry - stop):.1f}× the risk" if stop is not None and stop != entry else ""
        lines.append(f"Target {t:,.2f} on {n} lot(s): {abs(t - entry):,.2f} points = net ₹{net:,.0f} after ₹{f:,.0f} charges{rr}")
    if mgn is not None:
        lines.append(f"Margin Kite would block (NRML): ₹{mgn:,.0f}")
    return "\n".join(lines)


def trade(conn, k, a, c: dict) -> list[int]:
    side = _side(a.side)
    row = resolve(k, a.name, a.contract, now_ist().date())
    ts, name = row["tradingsymbol"], row["name"]
    mult = float(c["multipliers"].get(name) or 0)
    if not mult:
        raise SystemExit(f"no multiplier for {name} in config/commodities.yml paper.multipliers")
    targets = a.targets or [None]
    if a.limit is not None:
        errs = check_levels(side, a.limit, a.stop, [t for t in targets if t is not None])
        if errs:
            raise SystemExit("; ".join(errs))
    lots = split(a.lots, len(targets))
    ids, gid = [], None
    for n, tgt in zip(lots, targets):
        if n == 0:
            continue
        tid = conn.execute(
            """INSERT INTO mcx_paper_trade (group_id, name, tradingsymbol, instrument_token, expiry, side, lots, multiplier,
                   entry_limit, stop_price, target_price, intraday, status, note)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'PENDING',%s) RETURNING id""",
            (gid, name, ts, row["instrument_token"], row["expiry"], side, n, mult, a.limit, a.stop, tgt, a.intraday,
             f"manual: {a.side} {ts} {'market' if a.market else f'at {a.limit}'}")).fetchone()[0]
        if gid is None:
            gid = tid
            conn.execute("UPDATE mcx_paper_trade SET group_id = %s WHERE id = %s", (gid, tid))
        ids.append(tid)
    deadline = now_ist() + timedelta(minutes=a.wait_min)     # wall clock: still right after the Mac sleeps
    what = "at market" if a.market else f"limit {a.limit}"
    print(f"{now_ist():%H:%M:%S} {side} {ts} x{a.lots} lot(s) {what}: waiting up to {a.wait_min} min", flush=True)
    feed = LiveQuotes(k)
    px = None
    while True:
        t = now_ist()
        if in_mcx_session(t):
            q = feed.get(f"MCX:{ts}")
            if q is not None:
                ltp, bid, ask = q
                px = ask if side == "LONG" else bid
                if px and (a.market or (px <= a.limit if side == "LONG" else px >= a.limit)):
                    break
        if t > deadline or (in_mcx_session(t) and
                                            t.strftime("%H:%M") >= square_off_time(t, c["square_off_before_close_min"])):
            print(f"{t:%H:%M:%S} NOT FILLED (last {'offer' if side == 'LONG' else 'bid'} {px})", flush=True)
            conn.execute("UPDATE mcx_paper_trade SET status='CANCELLED', exit_reason='NOT_FILLED' "
                         "WHERE id = ANY(%s) AND status='PENDING'", (ids,))
            _alert(conn, f"mcx_nofill:{gid}", f"⌛ Paper {side.lower()} <b>{ts}</b> {what} not filled (last {px}).")
            return []
        _time.sleep(feed.wait_s(POLL_S))
    if a.market:
        errs = check_levels(side, px, a.stop, [t for t in targets if t is not None])
        if errs:
            conn.execute("UPDATE mcx_paper_trade SET status='CANCELLED', exit_reason='BAD_LEVELS' WHERE id = ANY(%s)", (ids,))
            raise SystemExit("not entered: " + "; ".join(errs))
    conn.execute("UPDATE mcx_paper_trade SET status='OPEN', entry_price=%s, entry_at=now() "
                 "WHERE id = ANY(%s) AND status='PENDING'", (px, ids))
    mgn = margin(k, ts, side, a.lots, px)
    legs = " · ".join(f"#{i}: {n} lot(s) → {t}" for i, n, t in zip(ids, [x for x in lots if x], targets))
    _alert(conn, f"mcx_fill:{gid}",
           f"✅ Paper {'BUY' if side == 'LONG' else 'SELL'} <b>{ts}</b>: {a.lots} lot(s) @ {px:,.2f} · stop {a.stop}\n{legs}\n"
           f"₹{mult:g} per point per lot{f' · margin ≈ ₹{mgn:,.0f}' if mgn else ''}\n"
           f"{'Intraday: closes before the session ends' if a.intraday else 'Held overnight; closes on expiry day if still open'}")
    print(f"{now_ist():%H:%M:%S} FILLED {side} {ts} {a.lots} lot(s) @ {px}: legs {ids}", flush=True)
    return ids


def close_leg(conn, tid: int, price: float, reason: str, c: dict) -> float:
    ts, side, lots, mult, entry = conn.execute(
        "SELECT tradingsymbol, side, lots, multiplier, entry_price FROM mcx_paper_trade WHERE id=%s AND status='OPEN'",
        (tid,)).fetchone()
    f, pnl = leg_pnl(side, float(entry), price, lots, float(mult), c)
    conn.execute("""UPDATE mcx_paper_trade SET exit_price=%s, exit_at=now(), fees=%s, exit_reason=%s, pnl=%s,
                    status='CLOSED' WHERE id=%s AND status='OPEN'""", (price, f, reason, pnl, tid))
    _alert(conn, f"mcx_exit:{tid}",
           f"{'🟢' if pnl >= 0 else '🔻'} Paper close #{tid} <b>{ts}</b> {side.lower()} ({reason.lower().replace('_', '-')}): "
           f"{lots} lot(s) @ {price:,.2f} · net P&amp;L ₹{pnl:,.2f} after charges")
    print(f"{now_ist():%H:%M:%S} EXIT #{tid} {reason} at {price}: net {pnl}", flush=True)
    return pnl


def manage(conn, k, ids: list[int], c: dict) -> None:
    ts = conn.execute("SELECT tradingsymbol FROM mcx_paper_trade WHERE id=%s", (ids[0],)).fetchone()[0]
    print(f"{now_ist():%H:%M:%S} managing {ids} {ts}", flush=True)
    feed = LiveQuotes(k)
    n = 0
    while True:
        rows = conn.execute("SELECT id, side, target_price, stop_price, intraday, expiry FROM mcx_paper_trade "
                            "WHERE id = ANY(%s) AND status='OPEN' ORDER BY id", (ids,)).fetchall()
        if not rows:
            print(f"{now_ist():%H:%M:%S} all legs closed; watcher stops", flush=True)
            return
        t = now_ist()
        if not in_mcx_session(t):
            _time.sleep(60)
            continue
        q = feed.get(f"MCX:{ts}")
        if q is None:                                    # network drop or expired login: keep trying
            _time.sleep(feed.wait_s(POLL_S))
            continue
        ltp, bid, ask = q
        sq = square_off_time(t, c["square_off_before_close_min"])
        for tid, side, tgt, stop, intra, expiry in rows:
            by = sq if (intra or expiry <= t.date()) else None
            why = exit_reason(side, ltp, float(tgt) if tgt is not None else None,
                              float(stop) if stop is not None else None, t.strftime("%H:%M"), by)
            if why:
                close_leg(conn, tid, (bid if side == "LONG" else ask) or ltp, why, c)
        if n % 60 == 0:
            print(f"{t:%H:%M:%S} ltp {ltp} bid {bid} ask {ask} legs {[(r[0], r[1], r[2], r[3]) for r in rows]}", flush=True)
        n += 1
        _time.sleep(POLL_S)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ch = sub.add_parser("check", help="risk, reward, charges and margin for a plan; trades nothing")
    tr = sub.add_parser("trade")
    for p in (ch, tr):
        p.add_argument("name", help="commodity, e.g. CRUDEOIL, GOLD, NATURALGAS, CRUDEOILM")
        p.add_argument("--side", choices=["buy", "sell"], required=True)
        p.add_argument("--lots", type=int, required=True)
        p.add_argument("--stop", type=float)
        p.add_argument("--targets", type=float, nargs="+")
        p.add_argument("--contract", help="exact contract, e.g. CRUDEOIL27JANFUT (default: nearest)")
    ch.add_argument("--entry", type=float, help="default: current price")
    g = tr.add_mutually_exclusive_group(required=True)
    g.add_argument("--limit", type=float)
    g.add_argument("--market", action="store_true")
    tr.add_argument("--intraday", action="store_true")
    tr.add_argument("--wait-min", type=float, default=240)
    s = sub.add_parser("set")
    s.add_argument("id", type=int)
    s.add_argument("--target", type=float)
    s.add_argument("--stop", type=float)
    sub.add_parser("exit").add_argument("id", type=int)
    sub.add_parser("manage").add_argument("ids", type=int, nargs="+")
    sub.add_parser("list")
    a = ap.parse_args()
    load_env()
    c = load_paper_cfg()
    import psycopg
    with psycopg.connect(database_url(), autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "018_mcx_paper.sql").read_text())
        if a.cmd == "list":
            for r in conn.execute("""SELECT id, group_id, tradingsymbol, side, lots, entry_price, target_price, stop_price,
                                            exit_price, exit_reason, pnl, status FROM mcx_paper_trade ORDER BY id"""):
                print(*r)
            return 0
        if a.cmd == "set":
            conn.execute("UPDATE mcx_paper_trade SET target_price=coalesce(%s, target_price), "
                         "stop_price=coalesce(%s, stop_price) WHERE id=%s AND status IN ('OPEN','PENDING')",
                         (a.target, a.stop, a.id))
            print(conn.execute("SELECT id, side, target_price, stop_price, status FROM mcx_paper_trade WHERE id=%s",
                               (a.id,)).fetchone())
            return 0
        from shared.broker.kite_client import get_kite
        k = get_kite()
        if a.cmd == "check":
            side = _side(a.side)
            row = resolve(k, a.name, a.contract, now_ist().date())
            ltp, bid, ask = quote(k, row["tradingsymbol"])
            entry = a.entry or ltp
            mult = float(c["multipliers"].get(row["name"]) or 0)
            for e in check_levels(side, entry, a.stop, a.targets or []):
                print("WARNING:", e)
            print(f"{row['tradingsymbol']} (expires {row['expiry']:%d %b}) last {ltp} bid {bid} ask {ask}")
            print(plan_text(row["name"], row["tradingsymbol"], side, entry, a.stop, a.targets or [], a.lots, mult, c,
                            margin(k, row["tradingsymbol"], side, a.lots, entry)))
            return 0
        if a.cmd == "exit":
            row = conn.execute("SELECT tradingsymbol, side FROM mcx_paper_trade WHERE id=%s AND status='OPEN'",
                               (a.id,)).fetchone()
            if not row:
                print("no open leg with that id")
                return 1
            ltp, bid, ask = quote(k, row[0])
            close_leg(conn, a.id, (bid if row[1] == "LONG" else ask) or ltp, "MANUAL", c)
            return 0
        try:
            ids = trade(conn, k, a, c) if a.cmd == "trade" else a.ids
            if ids:
                manage(conn, k, ids, c)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:                             # tell the user the watch has stopped
            _alert(conn, f"mcx_crash:{now_ist():%Y%m%d%H%M%S}",
                   f"⚠️ MCX paper-trade watcher stopped: {type(exc).__name__}: {str(exc)[:200]}\n"
                   f"Open or waiting legs are not being watched. Restart with: manage IDS")
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
