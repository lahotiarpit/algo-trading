"""Execution engine (README §27, §28): candidate -> risk -> order -> fills -> position.

Guarantees:
  * An order row (with a unique client_order_id) is COMMITTED before the broker call, so
    every attempt is recorded even if the process dies mid-call.
  * A failed/uncertain broker call leaves the order UNKNOWN. While any order for an
    instrument is live or UNKNOWN, no new order for that instrument is sent.
  * Fills are recorded only from broker fill reports, never from an "accepted" response,
    and are de-duplicated by (broker_order_id, fill_id).
  * Every state change goes through state_machine.transition (audited, row-locked).
  * Exits that reduce risk are allowed while kill switches block new entries.
  * An unfilled entry whose price trades at/below its stop is cancelled (setup broken).
  * Live mode is refused: only PaperBroker is wired up.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from services.execution.state_machine import LIVE_ORDER_STATES, transition
from services.risk_engine import kill_switch
from services.risk_engine.risk import OrderContext, RiskDecision, RiskEngine
from shared.broker.base import Broker
from shared.models.orders import Order, OrderRequest, OrderState, OrderType, Side

IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN, SESSION_CLOSE = time(9, 15), time(15, 30)
STOP_BREACHED = "STOP_BREACHED_BEFORE_ENTRY"

ORDER_STATE_MAP = {
    OrderState.OPEN: "OPEN", OrderState.PARTIALLY_FILLED: "PARTIALLY_FILLED", OrderState.FILLED: "FILLED",
    OrderState.REJECTED: "REJECTED", OrderState.CANCELLED: "CANCELLED",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def market_open(now: datetime) -> bool:
    """Regular NSE session on a weekday. Exchange holidays are caught by the stale-data rule."""
    t = now.astimezone(IST)
    return t.weekday() < 5 and SESSION_OPEN <= t.time() <= SESSION_CLOSE


@dataclass
class MarketState:
    """Latest quote per instrument, fed by the quote source."""
    last_price: dict[int, float] = field(default_factory=dict)
    last_tick_at: dict[int, datetime] = field(default_factory=dict)

    def update(self, token: int, price: float, at: datetime) -> None:
        self.last_price[token] = price
        self.last_tick_at[token] = at


class ExecutionError(RuntimeError):
    pass


class ExecutionEngine:
    def __init__(self, conn, broker: Broker, risk: RiskEngine, market: MarketState,
                 mode: str = "paper", clock=utcnow, actor: str = "execution") -> None:
        if mode != "paper" or broker.mode != "paper":
            raise ExecutionError("Only paper mode is implemented; live execution is not wired up")
        if not conn.autocommit:
            conn.commit()
            conn.autocommit = True
        self.conn, self.broker, self.risk, self.market = conn, broker, risk, market
        self.mode, self.clock, self.actor = mode, clock, actor
        self.session_start_equity: float | None = None
        self._last_block: dict[int, tuple] = {}   # candidate -> last logged violations (avoid log spam)

    # ------------------------------------------------------------------ state
    def _q(self, sql: str, params=()) -> list[tuple]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def equity(self) -> float:
        cash = self.broker.get_margins()["cash"]
        return cash + sum(p.quantity * self.market.last_price.get(t, p.average_price)
                          for t, p in self.broker.get_positions().items())

    def start_session(self) -> None:
        self.session_start_equity = self.equity()

    def _exposure(self) -> tuple[float, dict[str, float], int]:
        rows = self._q("""SELECT p.instrument_token, p.quantity, p.average_price, i.sector
                          FROM position p JOIN instrument i USING (instrument_token)
                          WHERE p.broker_mode = %s AND p.quantity <> 0""", (self.mode,))
        gross, sectors = 0.0, {}
        for t, q, avg, sector in rows:
            v = abs(q) * self.market.last_price.get(t, float(avg))
            gross += v
            sectors[sector] = sectors.get(sector, 0.0) + v
        pend = self._q("""SELECT o.quantity * coalesce(o.limit_price, o.trigger_price), i.sector
                          FROM broker_order o JOIN instrument i USING (instrument_token)
                          WHERE o.broker_mode = %s AND o.purpose = 'ENTRY' AND o.state = ANY(%s)""",
                       (self.mode, list(LIVE_ORDER_STATES)))
        for v, sector in pend:
            gross += float(v or 0)
            sectors[sector] = sectors.get(sector, 0.0) + float(v or 0)
        return gross, sectors, len(rows)

    # ---------------------------------------------------------------- context
    def build_context(self, cand: dict, quantity: int, risk_reducing: bool = False) -> OrderContext:
        now = self.clock()
        token = cand["instrument_token"]
        blocks = kill_switch.entry_blocks(self.conn, self.mode)
        live = self._q("SELECT state FROM broker_order WHERE instrument_token = %s AND broker_mode = %s "
                       "AND state = ANY(%s)", (token, self.mode, list(LIVE_ORDER_STATES)))
        # Entries: ANY order with an unknown outcome blocks (we don't know our exposure).
        # Exits: only an unknown order on the same instrument blocks (could double-sell).
        any_unknown = bool(self._q(
            "SELECT 1 FROM broker_order WHERE broker_mode = %s AND state = 'UNKNOWN'"
            + (" AND instrument_token = %s" if risk_reducing else "") + " LIMIT 1",
            (self.mode, token) if risk_reducing else (self.mode,)))
        has_pos = bool(self._q("SELECT 1 FROM position WHERE instrument_token = %s AND broker_mode = %s "
                               "AND quantity <> 0", (token, self.mode)))
        attempts = self._q("SELECT count(*) FROM broker_order WHERE candidate_id = %s AND purpose = 'ENTRY'",
                           (cand["id"],))[0][0]
        recent = self._q("SELECT count(*) FROM broker_order WHERE broker_mode = %s "
                         "AND created_at > NOW() - interval '1 minute'", (self.mode,))[0][0]
        gross, sectors, n_open = self._exposure()
        try:
            margins = self.broker.get_margins()
            connected = True
        except Exception:  # noqa: BLE001
            margins, connected = {"available": 0.0}, False
        reserved = sum(float(v) for (v,) in self._q(
            "SELECT o.quantity * coalesce(o.limit_price, o.trigger_price) FROM broker_order o "
            "WHERE o.broker_mode = %s AND o.purpose = 'ENTRY' AND o.state = ANY(%s)",
            (self.mode, list(LIVE_ORDER_STATES))) if v is not None)
        eq = self.equity()
        daily = eq - self.session_start_equity if self.session_start_equity is not None else 0.0
        # Entries are buy-stops: judge size/risk at the WORST allowed fill (entry_high).
        entry = float(cand["entry_high"]) if not risk_reducing else float(cand["entry_low"])
        return OrderContext(
            now=now, trading_enabled=not blocks, broker_mode=self.broker.mode,
            expected_broker_mode=os.environ.get("BROKER_MODE", "").strip().lower(),
            market_open=market_open(now), last_tick_at=self.market.last_tick_at.get(token),
            candidate_generated_at=cand["generated_at"], candidate_expires_at=cand["expires_at"],
            direction=cand["direction"], entry_price=entry, stop_price=float(cand["stop_price"]),
            quantity=quantity, instrument_token=token, sector=cand.get("sector"), attempt_no=attempts + 1,
            reference_price=self.market.last_price.get(token, 0.0),
            entry_low=float(cand["entry_low"]), entry_high=float(cand["entry_high"]),
            has_existing_position=has_pos and not risk_reducing,
            has_pending_order_same_instrument=bool(live), has_unknown_order_state=any_unknown,
            broker_connected=connected, daily_realised_pnl=daily, open_positions=n_open,
            gross_exposure=gross, sector_exposure=sectors,
            available_funds=float(margins.get("available", 0.0)) - reserved,
            orders_last_minute=recent, manually_approved=cand["status"] == "MANUALLY_APPROVED",
            is_risk_reducing=risk_reducing, resting_stop=not risk_reducing,
            max_signal_age_minutes=((cand["expires_at"] - cand["generated_at"]).total_seconds() / 60
                                    if cand["expires_at"] and cand["generated_at"] else None),
        )

    def _candidate(self, cid: int) -> dict:
        rows = self._q("""SELECT c.id, c.instrument_token, c.strategy, c.generated_at, c.direction, c.score,
                                 c.entry_low, c.entry_high, c.stop_price, c.expires_at, c.status, c.quantity,
                                 i.sector, i.tradingsymbol
                          FROM trade_candidate c JOIN instrument i USING (instrument_token) WHERE c.id = %s""",
                       (cid,))
        if not rows:
            raise KeyError(f"candidate {cid} not found")
        keys = ["id", "instrument_token", "strategy", "generated_at", "direction", "score", "entry_low",
                "entry_high", "stop_price", "expires_at", "status", "quantity", "sector", "symbol"]
        return dict(zip(keys, rows[0]))

    def _risk_event(self, severity: str, code: str, message: str, context: dict) -> None:
        self._q("INSERT INTO risk_event (severity, rule_code, message, context) VALUES (%s, %s, %s, %s) "
                "RETURNING id", (severity, code, message, json.dumps(context, default=str)))

    # ----------------------------------------------------------------- entries
    def submit_entry(self, cid: int) -> RiskDecision:
        cand = self._candidate(cid)
        if cand["status"] not in ("MANUALLY_APPROVED", "RISK_APPROVED"):
            raise ExecutionError(f"candidate {cid} is {cand['status']}; it must be approved first")
        qty = int(cand["quantity"] or 0)
        decision = self.risk.evaluate(self.build_context(cand, qty))
        if not decision.approved:
            if self._last_block.get(cid) != tuple(decision.violations):  # log only when the reason changes
                self._risk_event("WARN", "ORDER_BLOCKED", f"candidate {cid} {cand['symbol']} blocked",
                                 {"violations": decision.violations})
                self._last_block[cid] = tuple(decision.violations)
            if "SIGNAL_EXPIRED" in decision.violations:
                with self.conn.transaction(), self.conn.cursor() as cur:
                    transition(cur, "candidate", cid, "EXPIRED", "risk_engine", {"violations": decision.violations})
            return decision

        client_id = str(uuid.uuid4())
        req = OrderRequest(cand["instrument_token"], Side.BUY, qty, OrderType.SL,
                           limit_price=float(cand["entry_high"]), trigger_price=float(cand["entry_low"]),
                           client_order_id=client_id)
        # 1) Record the intent and commit BEFORE talking to the broker.
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""INSERT INTO broker_order (client_order_id, candidate_id, broker_mode, instrument_token,
                             side, order_type, quantity, limit_price, trigger_price, state, attempt_no, purpose)
                           VALUES (%s, %s, %s, %s, 'BUY', %s, %s, %s, %s, 'ORDER_REQUESTED',
                             (SELECT count(*) + 1 FROM broker_order WHERE candidate_id = %s), 'ENTRY')
                           RETURNING id""",
                        (client_id, cid, self.mode, cand["instrument_token"], req.order_type.value, qty,
                         req.limit_price, req.trigger_price, cid))
            oid = cur.fetchone()[0]
            cur.execute("INSERT INTO order_event (entity, entity_id, from_state, to_state, actor, detail) "
                        "VALUES ('order', %s, NULL, 'ORDER_REQUESTED', %s, %s)",
                        (oid, self.actor, json.dumps({"client_order_id": client_id})))
            transition(cur, "candidate", cid, "ORDER_REQUESTED", self.actor, {"order_id": oid})
        # 2) Send.
        self._send(oid, cid, req)
        return decision

    def _send(self, oid: int, cid: int, req: OrderRequest) -> None:
        try:
            order = self.broker.place_order(req)
        except Exception as exc:  # noqa: BLE001 - outcome unknown: never retry blindly
            with self.conn.transaction(), self.conn.cursor() as cur:
                transition(cur, "order", oid, "UNKNOWN", self.actor, {"error": f"{type(exc).__name__}: {exc}"[:300]})
                cur.execute("SELECT status FROM trade_candidate WHERE id = %s", (cid,))
                if cur.fetchone()[0] in ("ORDER_REQUESTED", "EXIT_REQUESTED", "OPEN", "PARTIALLY_FILLED"):
                    transition(cur, "candidate", cid, "UNKNOWN", self.actor, {"order_id": oid})
            self._risk_event("CRITICAL", "ORDER_OUTCOME_UNKNOWN", f"order {oid}: broker call failed",
                             {"client_order_id": req.client_order_id})
            return
        with self.conn.cursor() as cur:
            cur.execute("UPDATE broker_order SET broker_order_id = %s, broker_payload = %s, updated_at = NOW() "
                        "WHERE id = %s", (order.order_id, json.dumps({"ack_state": order.state.value}), oid))
        self.apply_order_update(order)

    # ------------------------------------------------------------------- exits
    def request_exit(self, cid: int, reason: str) -> None:
        cand = self._candidate(cid)
        if cand["status"] != "POSITION_OPEN":
            raise ExecutionError(f"candidate {cid} is {cand['status']}, not POSITION_OPEN")
        rows = self._q("SELECT quantity FROM position WHERE instrument_token = %s AND broker_mode = %s",
                       (cand["instrument_token"], self.mode))
        qty = int(rows[0][0]) if rows else 0
        if qty <= 0:
            raise ExecutionError(f"no open position for candidate {cid}")
        ctx = self.build_context(cand, qty, risk_reducing=True)
        ctx.entry_price = ctx.reference_price or float(cand["stop_price"])
        decision = self.risk.evaluate(ctx)
        if not decision.approved:
            key = -cid  # separate de-dup slot from entries
            if self._last_block.get(key) != tuple(decision.violations):
                self._risk_event("CRITICAL", "EXIT_BLOCKED", f"exit for candidate {cid} blocked",
                                 {"violations": decision.violations, "reason": reason})
                self._last_block[key] = tuple(decision.violations)
            return
        client_id = str(uuid.uuid4())
        req = OrderRequest(cand["instrument_token"], Side.SELL, qty, OrderType.MARKET, client_order_id=client_id)
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("""INSERT INTO broker_order (client_order_id, candidate_id, broker_mode, instrument_token,
                             side, order_type, quantity, state, purpose)
                           VALUES (%s, %s, %s, %s, 'SELL', 'MARKET', %s, 'ORDER_REQUESTED', 'EXIT') RETURNING id""",
                        (client_id, cid, self.mode, cand["instrument_token"], qty))
            oid = cur.fetchone()[0]
            cur.execute("INSERT INTO order_event (entity, entity_id, from_state, to_state, actor, detail) "
                        "VALUES ('order', %s, NULL, 'ORDER_REQUESTED', %s, %s)",
                        (oid, self.actor, json.dumps({"client_order_id": client_id, "reason": reason})))
            transition(cur, "candidate", cid, "EXIT_REQUESTED", self.actor, {"order_id": oid, "reason": reason})
        self._send(oid, cid, req)

    # ------------------------------------------------------------ broker updates
    def apply_order_update(self, order: Order) -> None:
        """Idempotently apply a broker order snapshot: new fills, state, position, candidate."""
        rows = self._q("SELECT id, candidate_id, state, purpose, instrument_token, side FROM broker_order "
                       "WHERE broker_order_id = %s OR client_order_id::text = %s",
                       (order.order_id, order.request.client_order_id))
        if not rows:
            self._risk_event("CRITICAL", "UNKNOWN_BROKER_ORDER", "broker reported an order we never sent",
                             {"broker_order_id": order.order_id})
            return
        oid, cid, state, purpose, token, side = rows[0]
        new_state = ORDER_STATE_MAP.get(order.state)
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute("UPDATE broker_order SET broker_order_id = %s WHERE id = %s AND broker_order_id IS NULL",
                        (order.order_id, oid))
            for f in order.fills:
                cur.execute("""INSERT INTO execution_fill (broker_order_id, fill_id, filled_at, quantity, price, fees,
                                                           raw, order_id)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                               ON CONFLICT (broker_order_id, fill_id) DO NOTHING RETURNING id""",
                            (order.order_id, f.fill_id, f.filled_at, f.quantity, f.price, f.fees,
                             json.dumps({"order_id": f.order_id}), oid))
                if cur.fetchone():  # a fill we hadn't seen: apply it to the position exactly once
                    self._apply_fill(cur, token, side, f.quantity, f.price, f.fees)
            cur.execute("UPDATE broker_order SET filled_quantity = %s, average_price = %s, updated_at = NOW() "
                        "WHERE id = %s", (order.filled_quantity, order.average_price or None, oid))
            if new_state and new_state != state:
                transition(cur, "order", oid, new_state, "broker", {"broker_order_id": order.order_id})
                self._advance_candidate(cur, cid, purpose, new_state, order)

    def _advance_candidate(self, cur, cid: int, purpose: str, order_state: str, order: Order) -> None:
        cur.execute("SELECT status FROM trade_candidate WHERE id = %s", (cid,))
        status = cur.fetchone()[0]

        def step(to: str, detail: dict | None = None) -> None:
            nonlocal status
            transition(cur, "candidate", cid, to, "broker", detail)
            status = to

        if purpose == "ENTRY":
            # An order can fill the moment it's placed; walk the candidate through OPEN first.
            if order_state in ("OPEN", "PARTIALLY_FILLED", "FILLED") and status in (
                    "ORDER_REQUESTED", "UNKNOWN", "BROKER_TIMEOUT"):
                step("OPEN")
            if order_state == "PARTIALLY_FILLED" and status in ("OPEN", "PARTIALLY_FILLED"):
                step("PARTIALLY_FILLED", {"filled": order.filled_quantity})
            elif order_state == "FILLED":
                step("FILLED")
                step("POSITION_OPEN", {"qty": order.filled_quantity})
            elif order_state in ("REJECTED", "CANCELLED"):
                if order.filled_quantity > 0:   # partial fill then cancel: we hold what filled
                    step("POSITION_OPEN", {"qty": order.filled_quantity})
                elif status not in ("REJECTED", "CANCELLED", "EXPIRED"):
                    step(order_state, {"reason": order.reject_reason})
        else:  # EXIT
            if order_state == "FILLED":
                step("CLOSED", {"exit_price": order.average_price})
            elif order_state in ("REJECTED", "CANCELLED") and status in ("EXIT_REQUESTED", "UNKNOWN"):
                step("POSITION_OPEN", {"exit_failed": order_state})

    def _apply_fill(self, cur, token: int, side: str, qty: int, price: float, fees: float) -> None:
        cur.execute("SELECT quantity, average_price, realised_pnl FROM position "
                    "WHERE instrument_token = %s AND broker_mode = %s FOR UPDATE", (token, self.mode))
        row = cur.fetchone()
        q0, avg, realised = (int(row[0]), float(row[1]), float(row[2])) if row else (0, 0.0, 0.0)
        signed = qty if side == "BUY" else -qty
        realised -= fees
        if q0 == 0 or (q0 > 0) == (signed > 0):
            q1 = q0 + signed
            avg = (avg * abs(q0) + price * qty) / abs(q1)
        else:
            closing = min(abs(signed), abs(q0))
            realised += (price - avg) * closing * (1 if q0 > 0 else -1)
            q1 = q0 + signed
            avg = 0.0 if q1 == 0 else (price if (q1 > 0) != (q0 > 0) else avg)
        cur.execute("""INSERT INTO position (instrument_token, broker_mode, quantity, average_price, realised_pnl)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (instrument_token, broker_mode) DO UPDATE SET quantity = EXCLUDED.quantity,
                         average_price = EXCLUDED.average_price, realised_pnl = EXCLUDED.realised_pnl,
                         updated_at = NOW()""", (token, self.mode, q1, avg, realised))

    # ----------------------------------------------------------------- restart
    def restore_paper(self, starting_capital: float) -> dict:
        """Rebuild PaperBroker after a restart from what the database recorded.

        Cash = starting capital + every paper fill's cash flow; positions from the position table.
        Resting orders with no fills are re-placed under their ORIGINAL client_order_id; partly
        filled ones are cancelled (we keep what filled). Run reconcile() afterwards.
        """
        flow = self._q("""SELECT coalesce(sum(CASE WHEN o.side = 'BUY' THEN -(f.quantity * f.price + f.fees)
                                                 ELSE f.quantity * f.price - f.fees END), 0)
                           FROM execution_fill f JOIN broker_order o ON o.id = f.order_id
                           WHERE o.broker_mode = %s""", (self.mode,))[0][0]
        positions = {t: (int(q), float(a), float(r)) for t, q, a, r in self._q(
            "SELECT instrument_token, quantity, average_price, realised_pnl FROM position "
            "WHERE broker_mode = %s AND quantity <> 0", (self.mode,))}
        cash = float(starting_capital) + float(flow)
        self.broker.restore(cash, positions)
        replaced, cancelled = 0, 0
        for oid, cid, client_id, token, side, otype, qty, filled, limit, trigger, state in self._q(
                """SELECT id, candidate_id, client_order_id::text, instrument_token, side, order_type, quantity,
                          filled_quantity, limit_price, trigger_price, state
                   FROM broker_order WHERE broker_mode = %s AND state IN ('OPEN', 'PARTIALLY_FILLED')""",
                (self.mode,)):
            if state == "PARTIALLY_FILLED" or filled:
                with self.conn.transaction(), self.conn.cursor() as cur:
                    transition(cur, "order", oid, "CANCELLED", "restore", {"reason": "restart: remainder cancelled"})
                    cur.execute("SELECT status FROM trade_candidate WHERE id = %s", (cid,))
                    if cur.fetchone()[0] == "PARTIALLY_FILLED":
                        transition(cur, "candidate", cid, "POSITION_OPEN", "restore", {"qty": filled})
                cancelled += 1
                continue
            req = OrderRequest(token, Side(side), int(qty), OrderType(otype),
                               limit_price=float(limit) if limit is not None else None,
                               trigger_price=float(trigger) if trigger is not None else None,
                               client_order_id=client_id)
            order = self.broker.place_order(req)
            with self.conn.cursor() as cur:
                cur.execute("UPDATE broker_order SET broker_order_id = %s, updated_at = NOW() WHERE id = %s",
                            (order.order_id, oid))
            self.apply_order_update(order)
            replaced += 1
        return {"cash": round(cash, 2), "positions": len(positions), "orders_replaced": replaced,
                "orders_cancelled": cancelled}

    # -------------------------------------------------------------- housekeeping
    def cancel_if_stop_breached(self, cid: int, price: float) -> bool:
        """Cancel a not-yet-filled entry whose price is already at/below its stop: the setup is broken
        (price went through the stop level before the breakout). Returns True if it was cancelled."""
        cand = self._candidate(cid)
        stop = float(cand["stop_price"])
        if price > stop:
            return False
        detail = {"reason": STOP_BREACHED, "price": round(price, 2), "stop": stop}
        if cand["status"] in ("RISK_APPROVED", "MANUALLY_APPROVED"):
            with self.conn.transaction(), self.conn.cursor() as cur:
                transition(cur, "candidate", cid, "CANCELLED", self.actor, detail)
        elif cand["status"] == "OPEN":     # resting buy-stop at the broker, nothing filled yet
            for (boid,) in self._q("SELECT broker_order_id FROM broker_order WHERE candidate_id = %s "
                                   "AND purpose = 'ENTRY' AND state = 'OPEN'", (cid,)):
                order = self.broker.cancel_order(boid)
                self.apply_order_update(replace(order, reject_reason=STOP_BREACHED))
            if self._candidate(cid)["status"] != "CANCELLED":
                return False
        else:
            return False
        self._risk_event("WARN", STOP_BREACHED, f"candidate {cid} {cand['symbol']} cancelled: "
                         f"price {price:,.2f} <= stop {stop:,.2f} before entry", detail)
        return True

    def expire_stale(self) -> int:
        """Expire candidates past expires_at; cancel their resting entry orders."""
        now = self.clock()
        n = 0
        for cid, status in self._q("SELECT id, status FROM trade_candidate WHERE expires_at < %s AND status = ANY(%s)",
                                   (now, ["PROPOSED", "RISK_APPROVED", "MANUALLY_APPROVED", "OPEN"])):
            if status == "OPEN":
                for (boid,) in self._q("SELECT broker_order_id FROM broker_order WHERE candidate_id = %s "
                                       "AND purpose = 'ENTRY' AND state = 'OPEN'", (cid,)):
                    self.apply_order_update(self.broker.cancel_order(boid))
                continue
            with self.conn.transaction(), self.conn.cursor() as cur:
                transition(cur, "candidate", cid, "EXPIRED", "scheduler", {"expired_at": now})
            n += 1
        return n

    def reconcile(self) -> dict:
        """Resolve uncertain orders from the broker's view and compare positions."""
        broker_orders = {o.request.client_order_id: o for o in self.broker.get_orders()}
        resolved, missing = 0, []
        for oid, client_id, state, cid, purpose in self._q(
                "SELECT id, client_order_id::text, state, candidate_id, purpose FROM broker_order "
                "WHERE broker_mode = %s AND state = ANY(%s)", (self.mode, list(LIVE_ORDER_STATES))):
            o = broker_orders.get(client_id)
            if o is not None:
                self.apply_order_update(o)
                resolved += 1
            elif state in ("UNKNOWN", "ORDER_REQUESTED"):
                # The broker never received it: the order is safely dead.
                why = {"reason": "not found at broker"}
                with self.conn.transaction(), self.conn.cursor() as cur:
                    if state == "ORDER_REQUESTED":
                        transition(cur, "order", oid, "UNKNOWN", "reconciler")
                    transition(cur, "order", oid, "REJECTED", "reconciler", why)
                    cur.execute("SELECT status FROM trade_candidate WHERE id = %s", (cid,))
                    st = cur.fetchone()[0]
                    if purpose == "EXIT":
                        # The exit never happened: we still hold the position.
                        if st in ("UNKNOWN", "EXIT_REQUESTED"):
                            transition(cur, "candidate", cid, "POSITION_OPEN", "reconciler", why)
                    elif st in ("UNKNOWN", "ORDER_REQUESTED"):
                        if st == "ORDER_REQUESTED":
                            transition(cur, "candidate", cid, "UNKNOWN", "reconciler")
                        transition(cur, "candidate", cid, "REJECTED", "reconciler", why)
                missing.append(client_id)
        db = {t: int(q) for t, q in self._q("SELECT instrument_token, quantity FROM position "
                                            "WHERE broker_mode = %s AND quantity <> 0", (self.mode,))}
        br = {t: p.quantity for t, p in self.broker.get_positions().items()}
        diffs = {t: {"db": db.get(t, 0), "broker": br.get(t, 0)} for t in set(db) | set(br)
                 if db.get(t, 0) != br.get(t, 0)}
        if diffs:
            kill_switch.set_switch(self.conn, "UNRECONCILED_POSITION",
                                   f"position mismatch: {json.dumps(diffs, default=str)[:300]}", "reconciler")
        return {"resolved_orders": resolved, "not_at_broker": missing, "position_differences": diffs}
