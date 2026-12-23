"""Manual NSE equity PAPER trades: nothing is sent to Zerodha; fills use live Kite quotes.

    .venv/bin/python -m services.options.equity_paper buy SWIGGY --limit 188 --qty 100 --stop 178 \
                     --targets 200 210 [--intraday] [--wait-min 240]
    .venv/bin/python -m services.options.equity_paper sell UNIONBANK --limit 204 --qty 100 --stop 206 --targets 200
    .venv/bin/python -m services.options.equity_paper set 3 --stop 185 --target 205    # change a leg (live)
    .venv/bin/python -m services.options.equity_paper exit 3                           # sell a leg at the bid
    .venv/bin/python -m services.options.equity_paper manage 3 4                       # (re)start watching
    .venv/bin/python -m services.options.equity_paper list

`sell` is an intraday short: it waits for the best bid to be at or above the limit, fills there, buys
back at the best offer when the last price falls to a target or rises to the stop, and always squares
off at 15:20 (cash shorts cannot be held overnight). Otherwise the same as `buy`.

`buy` waits for the best offer to be at or below the limit, fills there, and splits the quantity
evenly across the targets (two targets -> two legs). Each leg sells at the best bid when the last
price reaches its target or the stop. Without --intraday it is held overnight (BTST / swing) and
watched only during market hours; with --intraday it squares off at 15:20. Levels are re-read from
the database on every check, so `set` takes effect at once. Charges follow Zerodha's equity rates:
intraday if bought and sold the same day, delivery otherwise (verify before relying on them).
"""
from __future__ import annotations

import argparse
import time as _time
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.alerts.outbox import enqueue_text
from services.options.live_quote import LiveQuotes
from shared.utils.settings import ROOT, database_url, load_env

IST = ZoneInfo("Asia/Kolkata")
POLL_S = 5
GAP_S = 90          # a pause longer than this (Mac asleep, network down) means quotes were missed: replay the bars
OPEN, CLOSE, SQUARE_OFF = time(9, 15), time(15, 30), "15:20"
NOTE = "<i>Paper trade (simulated), not investment advice.</i>"


def fees(buy_value: float, sell_value: float, same_day: bool) -> float:
    """Zerodha equity charges for one round trip (both sides)."""
    turnover = buy_value + sell_value
    if same_day:
        brokerage = min(20.0, 0.0003 * buy_value) + min(20.0, 0.0003 * sell_value)
        stt, stamp, dp = 0.00025 * sell_value, 0.00003 * buy_value, 0.0
    else:
        brokerage = 0.0
        stt, stamp, dp = 0.001 * turnover, 0.00015 * buy_value, 15.34      # DP charge per scrip on sell (incl. GST)
    txn, sebi = 0.0000297 * turnover, 0.000001 * turnover
    return round(brokerage + stt + stamp + txn + sebi + 0.18 * (brokerage + txn + sebi) + dp, 2)


def exit_reason(ltp: float, target: float | None, stop: float | None, hhmm: str, intraday: bool,
                side: int = 1) -> str | None:
    """side +1 long, -1 short (stop above, target below)."""
    if stop is not None and (ltp - stop) * side <= 0:
        return "STOP"
    if target is not None and (ltp - target) * side >= 0:
        return "TARGET"
    if intraday and hhmm >= SQUARE_OFF:
        return "SQUARE_OFF"
    return None


def replay_exit(bars: list[dict], target: float | None, stop: float | None, side: int, intraday: bool,
                square_off: str) -> tuple[float, str, datetime] | None:
    """First exit the rules would have taken on bars missed while not watching (5-minute bars, oldest first).

    Pessimistic: a bar that touches both the stop and the target counts as the stop; a stop gapped through
    fills at the bar's open. An intraday leg squares off at the open of the square-off bar of its entry day.
    """
    for b in bars:
        o, hi, lo, at = float(b["open"]), float(b["high"]), float(b["low"]), b["date"]
        if intraday and at.strftime("%H:%M") >= square_off:
            return o, "SQUARE_OFF", at
        adverse, favour = (lo, hi) if side > 0 else (hi, lo)
        if stop is not None and (adverse - stop) * side <= 0:
            return (min(o, stop) if side > 0 else max(o, stop)), "STOP", at
        if target is not None and (favour - target) * side >= 0:
            return (max(o, target) if side > 0 else min(o, target)), "TARGET", at
    return None


def missed_bars(k, token: int, since: datetime, until: datetime) -> list[dict]:
    """5-minute bars from the one containing `since` up to `until`, for the entry session only."""
    start = since.replace(minute=since.minute - since.minute % 5, second=0, microsecond=0)
    end = min(until, datetime.combine(since.date(), CLOSE, IST))
    if end <= start:
        return []
    return k.historical_data(token, start.replace(tzinfo=None), end.replace(tzinfo=None), "5minute")


def settle_missed(conn, k, ids: list[int], since: datetime, now: datetime) -> int:
    """Apply the exits the rules would have taken between `since` and `now`; returns legs closed.

    Covers each session from `since` onwards (an intraday leg always ends in its entry session).
    """
    closed = 0
    day = since
    while day.date() <= now.date():
        rows = conn.execute("SELECT id, instrument_token, target_price, stop_price, intraday, side "
                            "FROM equity_paper_trade WHERE id = ANY(%s) AND status='OPEN' ORDER BY id",
                            (ids,)).fetchall()
        if not rows:
            break
        if day.weekday() < 5:
            bars = missed_bars(k, rows[0][1], day, now)
            for tid, _tok, tgt, stop, intra, side_s in rows:
                hit = replay_exit(bars, float(tgt) if tgt is not None else None,
                                  float(stop) if stop is not None else None,
                                  -1 if side_s == "SHORT" else 1, intra, SQUARE_OFF)
                if hit:
                    close_leg(conn, tid, hit[0], hit[1], at=hit[2], late=True)
                    closed += 1
        day = datetime.combine(day.date() + timedelta(days=1), OPEN, IST)
    return closed


def split(qty: int, n: int) -> list[int]:
    base, extra = divmod(qty, n)
    return [base + (1 if i < extra else 0) for i in range(n)]


def now_ist() -> datetime:
    return datetime.now(IST)


def market_open(t: datetime) -> bool:
    return t.weekday() < 5 and OPEN <= t.time() <= CLOSE


def quote(k, sym: str) -> tuple[float, float | None, float | None]:
    q = k.quote([f"NSE:{sym}"])[f"NSE:{sym}"]
    d = q.get("depth") or {}
    bid = (d.get("buy") or [{}])[0].get("price") or None
    ask = (d.get("sell") or [{}])[0].get("price") or None
    return float(q["last_price"]), bid, ask


def _alert(conn, key: str, body: str) -> None:
    enqueue_text(conn, "paper_equity", key, f"{body}\n{NOTE}")


def buy(conn, k, a) -> list[int]:
    """Open a position: long for `buy`, intraday short for `sell` (a.cmd)."""
    short = a.cmd == "sell"
    side_s, verb = ("SHORT", "sell") if short else ("LONG", "buy")
    if short:
        a.intraday = True
    token = k.ltp([f"NSE:{a.symbol}"])[f"NSE:{a.symbol}"]["instrument_token"]
    targets = a.targets or [None]
    qtys = split(a.qty, len(targets))
    ids, gid = [], None
    for q, tgt in zip(qtys, targets):                   # record the legs now, so the desk shows the order
        if q == 0:
            continue
        tid = conn.execute(
            """INSERT INTO equity_paper_trade (group_id, tradingsymbol, instrument_token, qty, entry_limit,
                   stop_price, target_price, intraday, status, note, side)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'PENDING',%s,%s) RETURNING id""",
            (gid, a.symbol, token, q, a.limit, a.stop, tgt, a.intraday,
             getattr(a, "note", None) or f"manual: {verb} {a.symbol} at {a.limit}", side_s)).fetchone()[0]
        if gid is None:
            gid = tid
            conn.execute("UPDATE equity_paper_trade SET group_id = %s WHERE id = %s", (gid, tid))
        ids.append(tid)
    deadline = now_ist() + timedelta(minutes=a.wait_min)     # wall clock: still right after the Mac sleeps
    print(f"{now_ist():%H:%M:%S} {verb} {a.symbol} x{a.qty} limit {a.limit}: waiting up to {a.wait_min} min",
          flush=True)
    feed = LiveQuotes(k)
    px = None
    while True:
        t = now_ist()
        if market_open(t):
            q = feed.get(f"NSE:{a.symbol}")
            if q is not None:
                ltp, bid, ask = q
                px = bid if short else ask
                if px and (px >= a.limit if short else px <= a.limit):
                    break
        if t > deadline or t.strftime("%H:%M") >= SQUARE_OFF:
            print(f"{t:%H:%M:%S} NOT FILLED (last {'bid' if short else 'offer'} {px})", flush=True)
            conn.execute("UPDATE equity_paper_trade SET status='CANCELLED', exit_reason='NOT_FILLED' "
                         "WHERE id = ANY(%s) AND status='PENDING'", (ids,))
            _alert(conn, f"eq_nofill:{a.symbol}:{t:%Y%m%d%H%M}",
                   f"⌛ Paper {verb} <b>{a.symbol}</b> at ₹{a.limit} not filled "
                   f"(last {'bid' if short else 'offer'} ₹{px}).")
            return []
        _time.sleep(feed.wait_s(POLL_S))
    conn.execute("UPDATE equity_paper_trade SET status='OPEN', entry_price=%s, entry_at=now() "
                 "WHERE id = ANY(%s) AND status='PENDING'", (px, ids))
    legs = " · ".join(f"#{i}: {q} → ₹{t}" for i, q, t in zip(ids, qtys, targets))
    msg = (f"✅ Paper {'SHORT SELL' if short else 'BUY'} <b>{a.symbol}</b>: {a.qty} @ ₹{px} · stop ₹{a.stop}\n{legs}"
           f"\n{f'Intraday: squares off {SQUARE_OFF}' if a.intraday else 'Held overnight (not squared off)'}")
    _alert(conn, f"eq_fill:{gid}", msg)
    print(f"{now_ist():%H:%M:%S} FILLED {side_s} {a.symbol} {a.qty} @ {px}: legs {ids}", flush=True)
    return ids


def close_leg(conn, tid: int, price: float, reason: str, at: datetime | None = None, late: bool = False) -> float:
    """Close a leg at `price`; `at` backdates the exit (a missed exit settled later, `late` flags it)."""
    sym, qty, entry, entry_at, side_s = conn.execute(
        "SELECT tradingsymbol, qty, entry_price, entry_at, side FROM equity_paper_trade WHERE id=%s AND status='OPEN'",
        (tid,)).fetchone()
    entry, side = float(entry), (-1 if side_s == "SHORT" else 1)
    same_day = entry_at.astimezone(IST).date() == (at or now_ist()).astimezone(IST).date()
    buy_v, sell_v = (entry * qty, price * qty) if side > 0 else (price * qty, entry * qty)
    f = fees(buy_v, sell_v, same_day)
    pnl = round((price - entry) * qty * side - f, 2)
    conn.execute("""UPDATE equity_paper_trade SET exit_price=%s, exit_at=coalesce(%s, now()), fees=%s, exit_reason=%s,
                    pnl=%s, status='CLOSED' WHERE id=%s AND status='OPEN'""", (price, at, f, reason, pnl, tid))
    when = f" at {at.astimezone(IST):%d %b %H:%M} (settled late: watcher was not running)" if late and at else ""
    _alert(conn, f"eq_exit:{tid}",
           f"{'🟢' if pnl >= 0 else '🔻'} Paper {'SELL' if side > 0 else 'BUY-BACK'} #{tid} <b>{sym}</b> ({reason.lower().replace('_', '-')}): "
           f"{qty} @ ₹{price}{when} · net P&amp;L ₹{pnl:,.2f} after charges")
    print(f"{now_ist():%H:%M:%S} EXIT #{tid} {reason} at {price}: net {pnl}", flush=True)
    return pnl


def manage(conn, k, ids: list[int]) -> None:
    sym = conn.execute("SELECT tradingsymbol FROM equity_paper_trade WHERE id=%s", (ids[0],)).fetchone()[0]
    print(f"{now_ist():%H:%M:%S} managing {ids} {sym}", flush=True)
    feed = LiveQuotes(k)
    n = 0
    seen = None                                          # last time the legs were checked against a price
    while True:
        rows = conn.execute("SELECT id, target_price, stop_price, intraday, side FROM equity_paper_trade "
                            "WHERE id = ANY(%s) AND status='OPEN' ORDER BY id", (ids,)).fetchall()
        if not rows:
            print(f"{now_ist():%H:%M:%S} all legs closed; watcher stops", flush=True)
            return
        t = now_ist()
        if seen is None or (t - seen).total_seconds() > GAP_S:     # started late, or slept: catch up first
            since = seen or conn.execute("SELECT coalesce(min(entry_at), now()) FROM equity_paper_trade WHERE id = ANY(%s)",
                                         (ids,)).fetchone()[0].astimezone(IST)
            try:
                if (t - since).total_seconds() > GAP_S and settle_missed(conn, feed.k or k, ids, since, t):
                    continue
                seen = t
            except Exception as exc:  # noqa: BLE001 - no data yet (network, expired login): no live exits until it works
                print(f"{t:%H:%M:%S} catch-up since {since:%d %b %H:%M} failed ({type(exc).__name__}); retrying",
                      flush=True)
                _time.sleep(60)
                continue
        if not market_open(t):
            seen = t
            _time.sleep(60)
            continue
        q = feed.get(f"NSE:{sym}")
        if q is None:                                    # network drop or expired login: keep trying
            _time.sleep(feed.wait_s(POLL_S))
            continue
        ltp, bid, ask = q
        seen = now_ist()
        for tid, tgt, stop, intra, side_s in rows:
            side = -1 if side_s == "SHORT" else 1
            why = exit_reason(ltp, float(tgt) if tgt is not None else None,
                              float(stop) if stop is not None else None, t.strftime("%H:%M"), intra, side)
            if why:
                close_leg(conn, tid, (bid if side > 0 else ask) or ltp, why)
        if n % 60 == 0:
            print(f"{t:%H:%M:%S} ltp {ltp} bid {bid} legs {[(r[0], r[1], r[2]) for r in rows]}", flush=True)
        n += 1
        _time.sleep(POLL_S)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("buy", "sell"):
        b = sub.add_parser(cmd)
        b.add_argument("symbol")
        b.add_argument("--limit", type=float, required=True)
        b.add_argument("--qty", type=int, required=True)
        b.add_argument("--stop", type=float)
        b.add_argument("--targets", type=float, nargs="+")
        b.add_argument("--intraday", action="store_true")
        b.add_argument("--wait-min", type=float, default=240)
        b.add_argument("--note")
        b.add_argument("--square-off", help="intraday square-off time HH:MM (default 15:20)")
    s = sub.add_parser("set")
    s.add_argument("id", type=int)
    s.add_argument("--target", type=float)
    s.add_argument("--stop", type=float)
    sub.add_parser("exit").add_argument("id", type=int)
    sub.add_parser("manage").add_argument("ids", type=int, nargs="+")
    sub.add_parser("list")
    a = ap.parse_args()
    if getattr(a, "square_off", None):                   # e.g. automatic trades close at 15:15
        global SQUARE_OFF
        SQUARE_OFF = a.square_off
    load_env()
    import psycopg
    with psycopg.connect(database_url(), autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "016_equity_paper.sql").read_text())
        if a.cmd == "list":
            for r in conn.execute("""SELECT id, group_id, side, tradingsymbol, qty, entry_price, target_price, stop_price,
                                            exit_price, exit_reason, pnl, status FROM equity_paper_trade ORDER BY id"""):
                print(*r)
            return 0
        if a.cmd == "set":
            conn.execute("UPDATE equity_paper_trade SET target_price=coalesce(%s, target_price), "
                         "stop_price=coalesce(%s, stop_price) WHERE id=%s AND status='OPEN'", (a.target, a.stop, a.id))
            print(conn.execute("SELECT id, target_price, stop_price, status FROM equity_paper_trade WHERE id=%s",
                               (a.id,)).fetchone())
            return 0
        from shared.broker.market import get_market
        k = get_market()
        if a.cmd == "exit":
            row = conn.execute("SELECT tradingsymbol, side FROM equity_paper_trade WHERE id=%s AND status='OPEN'",
                               (a.id,)).fetchone()
            if not row:
                print("no open leg with that id")
                return 1
            ltp, bid, ask = quote(k, row[0])
            close_leg(conn, a.id, (ask if row[1] == "SHORT" else bid) or ltp, "MANUAL")
            return 0
        try:
            ids = buy(conn, k, a) if a.cmd in ("buy", "sell") else a.ids
            if ids:
                manage(conn, k, ids)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:                             # tell the user the watch has stopped
            _alert(conn, f"eq_crash:{now_ist():%Y%m%d%H%M%S}",
                   f"⚠️ Stock paper-trade watcher stopped: {type(exc).__name__}: {str(exc)[:200]}\n"
                   f"Open or waiting legs are not being watched. Restart with: manage IDS")
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
