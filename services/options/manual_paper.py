"""Manual NIFTY options PAPER trades: nothing is sent to Zerodha; fills use live Kite quotes.

    .venv/bin/python -m services.options.manual_paper buy NIFTY26D0826000CE --limit 43 [--lots 1]
                     [--target-pts 15] [--stop-pts 10] [--wait-min 30]
    .venv/bin/python -m services.options.manual_paper set 2 --target 60 --stop 30   # change levels (live)
    .venv/bin/python -m services.options.manual_paper exit 2                        # sell now at the bid
    .venv/bin/python -m services.options.manual_paper manage 2                      # (re)start the watcher
    .venv/bin/python -m services.options.manual_paper list

`buy` waits for the best offer to be at or below the limit (up to --wait-min), records the fill at
that offer, then keeps watching: it sells at the best bid when the last price reaches the target or
the stop, and squares off at 15:20 IST on expiry day (or at 15:20 every day with --intraday, the
default). Target and stop are read from the database on every check, so `set` takes effect at once.
Fills and exits are sent to Telegram. Trades live in options_paper_trade, apart from the VCP account.
Charges follow Zerodha's options rates (flat Rs 20 brokerage per order; verify before relying on them).
"""
from __future__ import annotations

import argparse
import time as _time
from datetime import datetime
from zoneinfo import ZoneInfo

from services.alerts.outbox import enqueue_text
from shared.utils.settings import ROOT, database_url, load_env

IST = ZoneInfo("Asia/Kolkata")
POLL_S = 5                      # one quote call every 5 s (well under Kite's rate limit)
SQUARE_OFF = "15:20"
NOTE = "<i>Paper trade (simulated), not investment advice.</i>"


def fees(premium: float, is_buy: bool) -> float:
    brokerage, txn, sebi = 20.0, 0.0003503 * premium, premium * 1e-7
    side = 0.00003 * premium if is_buy else 0.001 * premium          # stamp duty on buy, STT on sell
    return round(brokerage + txn + sebi + side + 0.18 * (brokerage + txn + sebi), 2)


def exit_reason(ltp: float, target: float | None, stop: float | None, hhmm: str) -> str | None:
    """Pure: why to exit now, if at all. Stop wins over target if both are touched."""
    if stop is not None and ltp <= stop:
        return "STOP"
    if target is not None and ltp >= target:
        return "TARGET"
    if hhmm >= SQUARE_OFF:
        return "SQUARE_OFF"
    return None


def now_ist() -> datetime:
    return datetime.now(IST)


def quote(k, sym: str) -> tuple[float, float | None, float | None]:
    q = k.quote([f"NFO:{sym}"])[f"NFO:{sym}"]
    d = q.get("depth") or {}
    bid = (d.get("buy") or [{}])[0].get("price") or None
    ask = (d.get("sell") or [{}])[0].get("price") or None
    return float(q["last_price"]), bid, ask


def _alert(conn, key: str, body: str) -> None:
    enqueue_text(conn, "options", key, f"{body}\n{NOTE}")


def instrument(k, sym: str) -> dict:
    for i in k.instruments("NFO"):
        if i["tradingsymbol"] == sym:
            return i
    raise SystemExit(f"{sym} not found on NFO")


def buy(conn, k, a) -> int | None:
    ins = instrument(k, a.symbol)
    qty = ins["lot_size"] * a.lots
    deadline = _time.monotonic() + a.wait_min * 60
    print(f"{now_ist():%H:%M:%S} buy {a.symbol} x{qty} limit {a.limit}: waiting up to {a.wait_min} min", flush=True)
    while True:
        ltp, bid, ask = quote(k, a.symbol)
        if ask and ask <= a.limit:
            break
        if _time.monotonic() > deadline or now_ist().strftime("%H:%M") >= SQUARE_OFF:
            print(f"{now_ist():%H:%M:%S} NOT FILLED: last offer {ask}, ltp {ltp}", flush=True)
            _alert(conn, f"opt_nofill:{a.symbol}:{now_ist():%Y%m%d%H%M}",
                   f"⌛ Options paper buy <b>{a.symbol}</b> at ₹{a.limit} not filled (last offer ₹{ask}).")
            return None
        _time.sleep(POLL_S)
    nifty = k.ltp(["NSE:NIFTY 50"])["NSE:NIFTY 50"]["last_price"]
    target = round(ask + a.target_pts, 2) if a.target_pts else None
    stop = round(ask - a.stop_pts, 2) if a.stop_pts else None
    tid = conn.execute(
        """INSERT INTO options_paper_trade (tradingsymbol, instrument_token, underlying, option_type, strike, expiry,
               lot_size, lots, entry_limit, entry_price, entry_fees, underlying_at_entry, target_price, stop_price, note)
           VALUES (%s,%s,'NIFTY 50',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (a.symbol, ins["instrument_token"], ins["instrument_type"], ins["strike"], ins["expiry"], ins["lot_size"],
         a.lots, a.limit, ask, fees(ask * qty, True), nifty, target, stop,
         f"manual: buy {a.symbol} at {a.limit}")).fetchone()[0]
    lv = " · ".join(x for x in (f"target ₹{target}" if target else "", f"stop ₹{stop}" if stop else "") if x)
    msg = f"✅ Options paper BUY #{tid} <b>{a.symbol}</b>: {qty} @ ₹{ask} (NIFTY {nifty:,.1f}){' · ' + lv if lv else ''}"
    _alert(conn, f"opt_fill:{tid}", msg)
    print(f"{now_ist():%H:%M:%S} FILLED #{tid} at {ask} qty {qty} (ltp {ltp}, nifty {nifty}) {lv}", flush=True)
    return tid


def close_trade(conn, tid: int, price: float, reason: str) -> float:
    entry, qty, efees, sym = conn.execute("SELECT entry_price, lot_size*lots, entry_fees, tradingsymbol "
                                          "FROM options_paper_trade WHERE id=%s AND status='OPEN'", (tid,)).fetchone()
    entry, efees = float(entry), float(efees)
    xf = fees(price * qty, False)
    pnl = round((price - entry) * qty - efees - xf, 2)
    conn.execute("""UPDATE options_paper_trade SET exit_price=%s, exit_at=now(), exit_fees=%s, exit_reason=%s, pnl=%s,
                    status='CLOSED' WHERE id=%s AND status='OPEN'""", (price, xf, reason, pnl, tid))
    _alert(conn, f"opt_exit:{tid}",
           f"{'🟢' if pnl >= 0 else '🔻'} Options paper SELL #{tid} <b>{sym}</b> ({reason.lower().replace('_', '-')}): "
           f"{qty} @ ₹{price} · net P&amp;L ₹{pnl:,.2f} after charges")
    print(f"{now_ist():%H:%M:%S} EXIT #{tid} {reason} at {price}: net {pnl}", flush=True)
    return pnl


def manage(conn, k, tid: int) -> None:
    sym = conn.execute("SELECT tradingsymbol FROM options_paper_trade WHERE id=%s", (tid,)).fetchone()[0]
    print(f"{now_ist():%H:%M:%S} managing #{tid} {sym}", flush=True)
    n = 0
    while True:
        row = conn.execute("SELECT status, target_price, stop_price FROM options_paper_trade WHERE id=%s",
                           (tid,)).fetchone()
        if row[0] != "OPEN":
            print(f"{now_ist():%H:%M:%S} #{tid} is {row[0]}; watcher stops", flush=True)
            return
        target, stop = (float(x) if x is not None else None for x in row[1:])
        ltp, bid, _ = quote(k, sym)
        why = exit_reason(ltp, target, stop, now_ist().strftime("%H:%M"))
        if why:
            close_trade(conn, tid, bid or ltp, why)
            return
        if n % 60 == 0:
            print(f"{now_ist():%H:%M:%S} ltp {ltp} bid {bid} target {target} stop {stop}", flush=True)
        n += 1
        _time.sleep(POLL_S)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("buy")
    b.add_argument("symbol")
    b.add_argument("--limit", type=float, required=True)
    b.add_argument("--lots", type=int, default=1)
    b.add_argument("--target-pts", type=float)
    b.add_argument("--stop-pts", type=float)
    b.add_argument("--wait-min", type=float, default=30)
    s = sub.add_parser("set")
    s.add_argument("id", type=int)
    s.add_argument("--target", type=float)
    s.add_argument("--stop", type=float)
    for name in ("exit", "manage"):
        sub.add_parser(name).add_argument("id", type=int)
    sub.add_parser("list")
    a = ap.parse_args()
    load_env()
    import psycopg
    with psycopg.connect(database_url(), autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "014_options_paper.sql").read_text())
        if a.cmd == "list":
            for r in conn.execute("""SELECT id, tradingsymbol, lot_size*lots, entry_price, target_price, stop_price,
                                            exit_price, exit_reason, pnl, status FROM options_paper_trade ORDER BY id"""):
                print(*r)
            return 0
        if a.cmd == "set":
            conn.execute("UPDATE options_paper_trade SET target_price=coalesce(%s, target_price), "
                         "stop_price=coalesce(%s, stop_price) WHERE id=%s AND status='OPEN'", (a.target, a.stop, a.id))
            print(conn.execute("SELECT id, target_price, stop_price, status FROM options_paper_trade WHERE id=%s",
                               (a.id,)).fetchone())
            return 0
        from shared.broker.kite_client import get_kite
        k = get_kite()
        if a.cmd == "exit":
            sym = conn.execute("SELECT tradingsymbol FROM options_paper_trade WHERE id=%s AND status='OPEN'",
                               (a.id,)).fetchone()
            if not sym:
                print("no open trade with that id")
                return 1
            ltp, bid, _ = quote(k, sym[0])
            close_trade(conn, a.id, bid or ltp, "MANUAL")
            return 0
        tid = buy(conn, k, a) if a.cmd == "buy" else a.id
        if tid:
            manage(conn, k, tid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
