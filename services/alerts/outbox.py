"""Turn trading events into alert messages (README §30).

Sources (read incrementally by id, so each event alerts exactly once):
  order_event  candidate RISK_APPROVED  -> new candidate awaiting your approval
               candidate POSITION_OPEN  -> paper entry filled
               candidate CLOSED         -> paper exit, with P&L
               candidate/order UNKNOWN  -> broker outcome uncertain (critical)
               candidate EXPIRED/REJECTED after approval -> FYI
  risk_event   CRITICAL / WARN          -> kill switches, blocked orders, reconciliation problems
Messages are Telegram HTML. Nothing here sends; see services.alerts.telegram.
"""
from __future__ import annotations

import html
import json
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DISCLAIMER = "<i>Rule-based paper-trading signal, not investment advice.</i>"


def _e(x) -> str:
    return html.escape(str(x))


def _money(x) -> str:
    return f"₹{float(x):,.0f}"


def _cursor(cur, source: str) -> int:
    cur.execute("SELECT last_id FROM alert_cursor WHERE source = %s", (source,))
    row = cur.fetchone()
    if row:
        return row[0]
    # First run: start from now, don't flood with history.
    table = "order_event" if source == "order_event" else "risk_event"
    cur.execute(f"SELECT coalesce(max(id), 0) FROM {table}")
    start = cur.fetchone()[0]
    cur.execute("INSERT INTO alert_cursor (source, last_id) VALUES (%s, %s)", (source, start))
    return start


def _enqueue(cur, kind: str, key: str, body: str, markup: dict | None = None) -> None:
    cur.execute("INSERT INTO alert_outbox (kind, dedupe_key, body, reply_markup) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (dedupe_key) DO NOTHING", (kind, key, body, json.dumps(markup) if markup else None))


def decision_buttons(cid: int | str) -> dict:
    """Telegram inline keyboard: Approve / Reject for one candidate (handled by services.alerts.commands)."""
    return {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"approve:{cid}"},
                                 {"text": "✖️ Reject", "callback_data": f"reject:{cid}"}]]}


def candidate_details(cur, cid: int) -> dict:
    cur.execute("""SELECT c.id, i.tradingsymbol, c.score, c.entry_low, c.entry_high, c.stop_price, c.quantity,
                          c.expires_at, c.strategy, c.scan_date
                   FROM trade_candidate c JOIN instrument i USING (instrument_token) WHERE c.id = %s""", (cid,))
    k = ["id", "symbol", "score", "entry_low", "entry_high", "stop", "qty", "expires_at", "strategy", "scan_date"]
    row = cur.fetchone()
    return dict(zip(k, row)) if row else {}


def fills_summary(cur, cid: int, purpose: str) -> tuple[int, float | None]:
    cur.execute("""SELECT coalesce(sum(f.quantity), 0), sum(f.quantity * f.price) / nullif(sum(f.quantity), 0)
                   FROM broker_order o JOIN execution_fill f ON f.order_id = o.id
                   WHERE o.candidate_id = %s AND o.purpose = %s""", (cid, purpose))
    q, avg = cur.fetchone()
    return int(q), (float(avg) if avg is not None else None)


def format_candidate_event(cur, to_state: str, cid: int, detail: dict) -> tuple[str, str] | None:
    c = candidate_details(cur, cid)
    if not c:
        return None
    sym = _e(c["symbol"])
    if to_state == "RISK_APPROVED":
        risk = (float(c["entry_high"]) - float(c["stop"])) * (c["qty"] or 0)
        exp = c["expires_at"].astimezone(IST).strftime("%d %b %H:%M") if c["expires_at"] else "-"
        return "candidate", (
            f"🟢 <b>New candidate #{c['id']}: {sym}</b> (VCP score {float(c['score']):.1f}, scan {c['scan_date']})\n"
            f"Buy-stop {float(c['entry_low']):,.2f}, no higher than {float(c['entry_high']):,.2f}\n"
            f"Stop {float(c['stop']):,.2f} · Qty {c['qty']} · worst-case risk {_money(risk)}\n"
            f"Expires {exp} IST\n\n"
            f"Tap a button below, or send /approve {c['id']} or /reject {c['id']} &lt;reason&gt;\n\n{DISCLAIMER}")
    if to_state == "POSITION_OPEN" and "qty" in detail:
        q, avg = fills_summary(cur, cid, "ENTRY")
        return "fill", (f"✅ <b>Paper entry filled: {sym}</b> (#{c['id']})\n"
                        f"{q} @ {avg:,.2f} · stop {float(c['stop']):,.2f}\n{DISCLAIMER}")
    if to_state == "POSITION_OPEN" and "exit_failed" in detail:
        return "critical", (f"⚠️ <b>Exit order {(_e(detail['exit_failed']))}: {sym}</b> (#{c['id']}). "
                            f"Position is still open.")
    if to_state == "CLOSED":
        q, entry = fills_summary(cur, cid, "ENTRY")
        _, exit_px = fills_summary(cur, cid, "EXIT")
        if entry and exit_px:
            pnl = (exit_px - entry) * q
            pct = (exit_px / entry - 1) * 100
            icon = "🔵" if pnl >= 0 else "🔴"
            return "exit", (f"{icon} <b>Paper exit: {sym}</b> (#{c['id']})\n"
                            f"{q} @ {entry:,.2f} → {exit_px:,.2f} · P&amp;L {_money(pnl)} ({pct:+.2f}%, before charges)\n"
                            f"{DISCLAIMER}")
        return "exit", f"🔵 <b>Paper exit: {sym}</b> (#{c['id']})"
    if to_state == "UNKNOWN":
        return "critical", (f"🛑 <b>Order outcome UNKNOWN: {sym}</b> (#{c['id']}). New entries are blocked "
                            f"until reconciliation resolves it.")
    if to_state in ("EXPIRED", "REJECTED") and detail.get("violations") is None and "reason" not in detail:
        return "info", f"⏱ Candidate #{c['id']} {sym}: {to_state.lower()}."
    if to_state == "CANCELLED" and detail.get("reason") == "STOP_BREACHED_BEFORE_ENTRY":
        px = f" (price {float(detail['price']):,.2f} ≤ stop {float(detail['stop']):,.2f})" if "price" in detail else ""
        return "info", f"✖️ Candidate #{c['id']} {sym} cancelled: price hit the stop before entry{px}."
    if to_state == "REJECTED" and "reason" in detail:
        return "info", f"✖️ Candidate #{c['id']} {sym} rejected: {_e(detail['reason'])}"
    return None


def collect(conn) -> int:
    """Read new events and enqueue alerts. Returns the number enqueued."""
    n = 0
    with conn.transaction(), conn.cursor() as cur:
        last = _cursor(cur, "order_event")
        cur.execute("SELECT id, entity, entity_id, from_state, to_state, actor, detail FROM order_event "
                    "WHERE id > %s ORDER BY id", (last,))
        events = cur.fetchall()
        for eid, entity, entity_id, frm, to, actor, detail in events:
            msg = None
            if entity == "candidate":
                msg = format_candidate_event(cur, to, entity_id, detail or {})
            if msg:
                markup = decision_buttons(entity_id) if entity == "candidate" and to == "RISK_APPROVED" else None
                _enqueue(cur, msg[0], f"order_event:{eid}", msg[1], markup)
                n += 1
        if events:
            cur.execute("UPDATE alert_cursor SET last_id = %s WHERE source = 'order_event'", (events[-1][0],))

        last = _cursor(cur, "risk_event")
        cur.execute("SELECT id, severity, rule_code, message FROM risk_event WHERE id > %s ORDER BY id", (last,))
        events = cur.fetchall()
        for eid, severity, code, message in events:
            # Every CRITICAL event (kill switch set, unknown order, unreconciled position...), plus
            # kill-switch clears so you know when trading was re-enabled. Routine WARNs are not sent.
            if severity == "CRITICAL" or code.startswith("KILL_SWITCH_"):
                icon = "🛑" if severity == "CRITICAL" else "ℹ️"
                _enqueue(cur, "risk", f"risk_event:{eid}", f"{icon} <b>{_e(code)}</b>\n{_e(message)}")
                n += 1
        if events:
            cur.execute("UPDATE alert_cursor SET last_id = %s WHERE source = 'risk_event'", (events[-1][0],))
    return n


def enqueue_text(conn, kind: str, key: str, body: str, markup: dict | None = None) -> None:
    """For ad-hoc producers (e.g. the daily scan summary)."""
    with conn.cursor() as cur:
        _enqueue(cur, kind, key, body, markup)
