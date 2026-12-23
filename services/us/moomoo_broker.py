"""US paper account executed in your Moomoo PAPER account, driven by the live price feed.

PAPER ONLY. ``MoomooPaper`` hard-codes TrdEnv.SIMULATE, refuses anything else, and never calls
unlock_trade, so it cannot reach your real Moomoo account. It only manages orders it placed itself
(remark ``algo:<id>``); anything else in the paper account (e.g. your own NVDA) is left alone.

Moomoo's paper account takes plain limit orders only (stop and stop-limit are rejected), so the
feed (services.us.moomoo_feed) watches prices and acts each poll during US hours:
  Entry  APPROVED candidate, price at/above the trigger and at/below the max -> limit buy at the max.
         Price above the max -> wait for it to come back. Same checks as before: kill switches,
         previous-day loss limit, max positions, sector limit, cash in the $10,000 budget.
  Stop   price at/below the stop -> marketable limit sell (3% below the last price). An approved
         candidate whose price hits its stop before entry is cancelled.
  Exit   close below the 50-day average / 120 sessions (decided after the close by services.us.paper)
         -> sold the same way at the next session's open.
  Move   positions still held in the old simulation are bought in Moomoo at the first price of the
         session; the simulated position is closed at that same price, so the $10,000 account
         carries over. If a stop is hit first, the simulated position is just stopped out.
A limit order that hasn't filled in ORDER_TIMEOUT is cancelled and may be retried next poll.
An error when sending does NOT mean the order failed: Moomoo's library reports a lost reply the same
way as a refusal. So the order stays PENDING (nothing else is sent for that stock) until Moomoo's own
order lists show it, or until they have been read without it after ORDER_TIMEOUT.
Budget: everything is sized and capped by the $10,000 account (config/us.yml), not by the
~$1M of virtual money Moomoo puts in its paper account.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from html import escape

from services.alerts.outbox import enqueue_text
from services.us import paper

ORDER_TIMEOUT = timedelta(minutes=3)
SELL_THROUGH = 0.03                 # sell limit this far below the last price, so it fills like a market order
BUY_THROUGH = 0.01                  # move buys: this far above the last price
LIVE = ("PENDING", "WORKING")
NOTE = "<i>Moomoo paper account (not real money), rule-based, not investment advice.</i>"
LOCK = 7_301_001                    # advisory lock shared with paper.step: one writer at a time


class RealAccountRefused(RuntimeError):
    pass


class MoomooPaper:
    """Thin wrapper over Moomoo's trade context, locked to the PAPER (SIMULATE) environment."""

    def __init__(self, host: str, port: int, firm: str = "FUTUAU"):
        from moomoo import OpenSecTradeContext, SecurityFirm, TrdEnv, TrdMarket
        self.env = TrdEnv.SIMULATE
        if self.env != "SIMULATE":
            raise RealAccountRefused("Moomoo broker is paper-only")
        self.ctx = OpenSecTradeContext(filter_trdmarket=TrdMarket.US, host=host, port=port,
                                       security_firm=getattr(SecurityFirm, firm))

    def _env(self):
        if self.env != "SIMULATE":                    # belt and braces: checked on every call
            raise RealAccountRefused("Moomoo broker is paper-only")
        return self.env

    def place(self, symbol: str, side: str, qty: float, price: float, remark: str) -> str:
        from moomoo import RET_OK, OrderType, TrdSide
        ret, d = self.ctx.place_order(price=round(price, 2), qty=qty, code=f"US.{symbol}",
                                      trd_side=TrdSide.BUY if side == "BUY" else TrdSide.SELL,
                                      order_type=OrderType.NORMAL, trd_env=self._env(), remark=remark)
        if ret != RET_OK:
            raise RuntimeError(str(d))
        return str(d["order_id"][0])

    def cancel(self, order_id: str) -> None:
        from moomoo import RET_OK, ModifyOrderOp
        ret, d = self.ctx.modify_order(ModifyOrderOp.CANCEL, order_id, 0, 0, trd_env=self._env())
        if ret != RET_OK and "already" not in str(d).lower():
            raise RuntimeError(str(d))

    def orders(self, past: bool = False) -> dict[str, dict]:
        """Our orders only (remark algo:*), by remark -> {order_id, status, filled, avg}.
        Moomoo's normal list holds TODAY's orders only; past=True reads the last 90 days instead."""
        from moomoo import RET_OK
        ret, df = (self.ctx.history_order_list_query(trd_env=self._env()) if past
                   else self.ctx.order_list_query(trd_env=self._env(), refresh_cache=True))
        if ret != RET_OK:
            raise RuntimeError(str(df))
        return {r["remark"]: {"order_id": str(r["order_id"]), "status": str(r["order_status"]),
                              "filled": float(r["dealt_qty"] or 0), "avg": float(r["dealt_avg_price"] or 0)}
                for r in df.to_dict("records") if str(r.get("remark", "")).startswith("algo:")}

    def positions(self) -> list[dict]:
        """Read-only: every position in the PAPER account (yours too), at Moomoo's price."""
        from moomoo import RET_OK
        ret, df = self.ctx.position_list_query(trd_env=self._env(), refresh_cache=True)
        if ret != RET_OK:
            raise RuntimeError(str(df))
        return [{"symbol": str(r["code"]).removeprefix("US."), "qty": float(r["qty"]), "cost": float(r["cost_price"]),
                 "last": float(r["nominal_price"]), "pl": float(r["pl_val"]), "value": float(r["market_val"])}
                for r in df.to_dict("records") if float(r["qty"] or 0)]

    def account(self) -> dict:
        """Read-only: PAPER account totals (USD)."""
        from moomoo import RET_OK
        ret, df = self.ctx.accinfo_query(trd_env=self._env(), refresh_cache=True)
        if ret != RET_OK:
            raise RuntimeError(str(df))
        r = df.to_dict("records")[0]
        return {k: float(r[k]) for k in ("total_assets", "cash", "market_val")}

    def order_rows(self) -> list[dict]:
        """Read-only: our orders (remark algo:*) as Moomoo reports them, newest first."""
        from moomoo import RET_OK
        ret, df = self.ctx.order_list_query(trd_env=self._env(), refresh_cache=True)
        if ret != RET_OK:
            raise RuntimeError(str(df))
        rows = [{"remark": str(r["remark"]), "symbol": str(r["code"]).removeprefix("US."), "side": str(r["trd_side"]),
                 "qty": float(r["qty"]), "price": float(r["price"]), "status": str(r["order_status"]),
                 "filled": float(r["dealt_qty"] or 0), "avg": float(r["dealt_avg_price"] or 0),
                 "time": str(r["create_time"])}
                for r in df.to_dict("records") if str(r.get("remark", "")).startswith("algo:")]
        return sorted(rows, key=lambda r: r["time"], reverse=True)

    def close(self) -> None:
        self.ctx.close()


DONE = {"FILLED_ALL": "FILLED", "CANCELLED_ALL": "CANCELLED", "CANCELLED_PART": "CANCELLED",
        "FAILED": "FAILED", "SUBMIT_FAILED": "FAILED", "DISABLED": "CANCELLED", "DELETED": "CANCELLED"}


def _rows(conn, sql, params=()):
    return paper._rows(conn, sql, params)


def _exec(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone() if cur.description else None


def _alert(conn, key: str, body: str) -> None:
    enqueue_text(conn, "us_trade", key, f"🇺🇸 {body}\n{NOTE}")


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------
def _place(conn, broker, purpose: str, symbol: str, side: str, qty: float, price: float, reason: str,
           candidate_id=None, position_id=None) -> None:
    """Record first (committed: the connection is autocommit), then send. After a crash or an error the
    order stays PENDING and sync() finds out from Moomoo whether it exists, by its remark."""
    oid = _exec(conn, """INSERT INTO us_broker_order (purpose, candidate_id, position_id, symbol, side, quantity,
                           limit_price, reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (purpose, candidate_id, position_id, symbol, side, qty, round(price, 2), reason))[0]
    try:
        mid = broker.place(symbol, side, qty, price, f"algo:{oid}")
    except RuntimeError as exc:
        _exec(conn, "UPDATE us_broker_order SET note = %s, updated_at = now() WHERE id = %s",
              (f"not confirmed: {exc}"[:300], oid))
        _alert(conn, f"us_order_unconfirmed:{oid}",
               f"⚠️ Moomoo did not confirm the paper order to {side.lower()} {symbol}: {escape(str(exc)[:150])}. "
               f"Checking whether it went through; nothing more is sent for {symbol} until that is known.")
        return
    _exec(conn, "UPDATE us_broker_order SET status = 'WORKING', moomoo_order_id = %s, updated_at = now() WHERE id = %s",
          (mid, oid))


def _filled(conn, cfg: paper.Config, o: dict, qty: float, avg: float, now: datetime) -> None:
    """Apply a (possibly partial) fill of one of our orders to the $10,000 account."""
    day = now.astimezone(paper.ET).date()
    ref = _rows(conn, "SELECT max(ts) AS d FROM us_candle_1d WHERE symbol = %s", (o["symbol"],))[0]["d"]
    ref_close = paper.last_close(conn, o["symbol"], ref) if ref else avg
    if o["purpose"] == "ENTRY":
        k = _rows(conn, "SELECT * FROM us_candidate WHERE id = %s", (o["candidate_id"],))[0]
        _exec(conn, """INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price,
                         ref_date, ref_close, broker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'moomoo')""",
              (k["id"], k["symbol"], qty, day, avg, k["stop_price"], ref or day, ref_close))
        _exec(conn, "UPDATE us_candidate SET status = 'FILLED' WHERE id = %s", (k["id"],))
        _alert(conn, f"us_fill:{o['id']}", f"✅ <b>Bought {k['symbol']}</b> (US{k['id']}): {qty:g} @ ${avg:,.2f} "
                                           f"· stop ${float(k['stop_price']):,.2f}")
    elif o["purpose"] == "MOVE":
        p = paper._num(_rows(conn, "SELECT * FROM us_position WHERE id = %s", (o["position_id"],))[0])
        pnl = (avg - p["entry_price"]) * qty
        _exec(conn, "UPDATE us_position SET exit_date = %s, exit_price = %s, exit_reason = 'MOVED_TO_MOOMOO', "
                    "pnl = %s, quantity = %s WHERE id = %s", (day, avg, pnl, qty, p["id"]))
        _exec(conn, """INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price,
                         bars_held, exit_next, ref_date, ref_close, broker) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'moomoo')""",
              (p["candidate_id"], p["symbol"], qty, day, avg, p["stop_price"], p["bars_held"], p["exit_next"],
               ref or day, ref_close))
        _alert(conn, f"us_fill:{o['id']}", f"🔁 Moved {p['symbol']} to Moomoo paper: {qty:g} @ ${avg:,.2f} "
                                           f"(simulated P&amp;L so far ${pnl:+,.2f} booked) · stop ${p['stop_price']:,.2f}")
    else:                                                       # STOP / EXIT
        p = paper._num(_rows(conn, "SELECT * FROM us_position WHERE id = %s", (o["position_id"],))[0])
        pnl = (avg * (1 - cfg.sell_fee_bps / 1e4) - p["entry_price"]) * qty
        left = p["quantity"] - qty
        if left > 1e-9:                                         # partial sell: book it, keep the rest open
            _exec(conn, "UPDATE us_position SET quantity = %s WHERE id = %s", (left, p["id"]))
            _exec(conn, """INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price,
                             bars_held, ref_date, ref_close, broker, exit_date, exit_price, exit_reason, pnl)
                           SELECT candidate_id, symbol, %s, entry_date, entry_price, stop_price, bars_held, ref_date, ref_close,
                                  broker, %s, %s, %s, %s FROM us_position WHERE id = %s""",
                  (qty, day, avg, o["reason"], pnl, p["id"]))
        else:
            _exec(conn, "UPDATE us_position SET exit_date = %s, exit_price = %s, exit_reason = %s, pnl = %s, "
                        "exit_next = NULL WHERE id = %s", (day, avg, o["reason"], pnl, p["id"]))
        _alert(conn, f"us_fill:{o['id']}", f"{'🔵' if pnl >= 0 else '🔴'} <b>Sold {p['symbol']}</b>: {qty:g} @ "
                                           f"${avg:,.2f} ({o['reason']}) · P&amp;L ${pnl:+,.2f}")


def sync(conn, broker, cfg: paper.Config, now: datetime) -> None:
    """Bring our live orders up to date with Moomoo; book fills; cancel stale ones."""
    live = _rows(conn, "SELECT * FROM us_broker_order WHERE status = ANY(%s) ORDER BY id", (list(LIVE),))
    if not live:
        return
    seen, complete = broker.orders(), True
    if any(f"algo:{o['id']}" not in seen for o in live):       # placed on an earlier day, or never arrived
        try:
            seen = {**broker.orders(past=True), **seen}
        except RuntimeError as exc:                            # can't tell: absence proves nothing this time
            complete = False
            print(f"Moomoo order history unavailable: {exc}", flush=True)
    for o in live:
        o = paper._num(o)
        m = seen.get(f"algo:{o['id']}")
        if m is None:
            if complete and o["status"] == "PENDING" and now - o["placed_at"] > ORDER_TIMEOUT:   # never reached Moomoo
                _exec(conn, "UPDATE us_broker_order SET status = 'FAILED', updated_at = now(), "
                            "note = left('not found at Moomoo; ' || coalesce(note, ''), 300) WHERE id = %s", (o["id"],))
                _alert(conn, f"us_order_failed:{o['id']}", f"ℹ️ Checked: the order to {o['side'].lower()} {o['symbol']} "
                                                           f"never reached Moomoo. It may be tried again.")
            continue
        final = DONE.get(m["status"])
        if final is None and now - o["placed_at"] > ORDER_TIMEOUT:
            broker.cancel(m["order_id"])
            continue                                           # picked up as CANCELLED(_PART) next sync
        if final is None:
            continue                                           # still working (maybe part-filled): book when done
        with conn.transaction():
            _exec(conn, "UPDATE us_broker_order SET status = %s, moomoo_order_id = %s, filled_qty = %s, avg_price = %s, "
                        "updated_at = now() WHERE id = %s",
                  ("FILLED" if m["filled"] > 0 else final, m["order_id"], m["filled"], m["avg"] or None, o["id"]))
            if m["filled"] > 0:
                _filled(conn, cfg, o, m["filled"], m["avg"], now)


# ---------------------------------------------------------------------------
# Decisions each poll
# ---------------------------------------------------------------------------
def _busy(conn) -> set[str]:
    return {r["symbol"] for r in _rows(conn, "SELECT symbol FROM us_broker_order WHERE status = ANY(%s)", (list(LIVE),))}


def entry_check(conn, cfg: paper.Config, k: dict, price: float) -> tuple[float, str | None]:
    """How many shares may be bought now, or why none."""
    blocks = paper.entry_blocks(conn)
    days = _rows(conn, "SELECT equity FROM us_paper_day ORDER BY session DESC LIMIT 2")
    if len(days) == 2 and float(days[0]["equity"]) / float(days[1]["equity"]) - 1 <= -cfg.risk.max_daily_loss_pct / 100:
        blocks.append("daily loss limit hit in the previous session")
    if blocks:
        return 0, "; ".join(blocks)
    held = paper.open_positions(conn)
    if len(held) >= cfg.risk.max_open_positions:
        return 0, f"already holding {len(held)} positions"
    eq = float(days[0]["equity"]) if days else cfg.capital
    sector = sum(p["quantity"] * p["entry_price"] for p in held if paper._sector(p) == paper._sector(k))
    room = eq * cfg.risk.max_sector_exposure_pct / 100 - sector
    qty = min(k["quantity"], math.floor(max(0.0, min(room, paper.cash(conn, cfg))) / price))
    return (qty, None) if qty > 0 else (0, "no room under the sector limit or not enough cash")


def tick(conn, broker, cfg: paper.Config, quotes: dict[str, dict], now: datetime) -> None:
    """One poll during US hours: sync fills, then stops, exits, moves and entries.
    Not one big transaction: if a later step failed, that would undo the record of an order already sent."""
    if not conn.autocommit:
        raise ValueError("tick needs an autocommit connection, so that orders are saved before they are sent")
    _exec(conn, "SELECT pg_advisory_lock(%s)", (LOCK,))
    try:
        sync(conn, broker, cfg, now)
        busy = _busy(conn)
        for p in paper.open_positions(conn):
            q = quotes.get(p["symbol"])
            if not q or p["symbol"] in busy:
                continue
            last = q["last"]
            if p["broker"] == "sim":                           # still in the old simulation
                if last <= p["stop_price"]:
                    with conn.transaction():
                        paper._close(conn, cfg, p, now.astimezone(paper.ET).date(), last, "STOP", (log := []))
                        _alert(conn, f"us_simstop:{p['id']}", log[0] + " (old simulated position, not moved)")
                else:
                    _place(conn, broker, "MOVE", p["symbol"], "BUY", p["quantity"], last * (1 + BUY_THROUGH),
                           "MOVE", position_id=p["id"])
                continue
            if last <= p["stop_price"]:
                _place(conn, broker, "STOP", p["symbol"], "SELL", p["quantity"], last * (1 - SELL_THROUGH),
                       "STOP", position_id=p["id"])
            elif p["exit_next"]:
                _place(conn, broker, "EXIT", p["symbol"], "SELL", p["quantity"], last * (1 - SELL_THROUGH),
                       p["exit_next"], position_id=p["id"])
        busy = _busy(conn)
        for k in paper.candidates(conn, ("APPROVED",)):
            q = quotes.get(k["symbol"])
            if not q or k["symbol"] in busy:
                continue
            last = q["last"]
            if last <= k["stop_price"]:
                with conn.transaction():
                    _exec(conn, "UPDATE us_candidate SET status = 'CANCELLED', reason = %s WHERE id = %s",
                          ("price hit the stop before entry", k["id"]))
                    _alert(conn, f"us_cancel:{k['id']}", f"✖️ US{k['id']} {k['symbol']} cancelled: price ${last:,.2f} hit "
                                                         f"the stop ${k['stop_price']:,.2f} before entry")
            elif k["trigger_price"] <= last <= k["max_price"]:
                qty, why = entry_check(conn, cfg, k, k["max_price"])
                if qty:
                    _place(conn, broker, "ENTRY", k["symbol"], "BUY", qty, k["max_price"], "ENTRY", candidate_id=k["id"])
                else:
                    day = now.astimezone(paper.ET).date()
                    _alert(conn, f"us_blocked:{k['id']}:{day}", f"⏸ {k['symbol']} reached its buy range but was not "
                                                                f"bought: {why}")
    finally:
        _exec(conn, "SELECT pg_advisory_unlock(%s)", (LOCK,))
