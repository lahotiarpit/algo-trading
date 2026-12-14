"""Inbound Telegram: approve / reject candidates from the chat.

Accepted ONLY from TELEGRAM_CHAT_ID (your private chat with the bot); anything else is ignored
without a reply. Decisions go through services.execution.approvals.decide, the same path as the
CLI, and are audited as ``telegram:<chat_id>``. Approval only marks a candidate MANUALLY_APPROVED;
the paper runner still re-runs every risk check, kill switch and the stop check before any order.

    Buttons   ✅ Approve / ✖️ Reject on each new-candidate alert
    /list                 candidates awaiting a decision (with buttons) and active ones
    /approve 12           approve candidate 12
    /reject 12 <reason>   reject candidate 12 (reason required)
    /help
US candidates use the same commands with a US number: /approve US3.
"""
from __future__ import annotations

import html

from services.alerts.outbox import IST, decision_buttons
from services.execution.approvals import awaiting, decide
from services.us import paper as us_paper

CURSOR = "telegram_updates"
REJECT_BUTTON_REASON = "rejected via Telegram button"
HELP = ("<b>Commands</b>\n/list: candidates awaiting a decision\n/approve N: approve candidate N\n"
        "/reject N reason: reject candidate N\nOr tap ✅ Approve / ✖️ Reject on a candidate alert.\n"
        "<i>Approval allows a paper order only; every risk check still runs first.</i>")


def _offset(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT last_id FROM alert_cursor WHERE source = %s", (CURSOR,))
        row = cur.fetchone()
        return row[0] if row else 0


def _save_offset(conn, update_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO alert_cursor (source, last_id) VALUES (%s, %s) "
                    "ON CONFLICT (source) DO UPDATE SET last_id = EXCLUDED.last_id", (CURSOR, update_id))


def _card(c: dict) -> str:
    exp = c["expires_at"].astimezone(IST).strftime("%d %b %H:%M") if c["expires_at"] else "-"
    return (f"<b>#{c['id']} {html.escape(c['symbol'])}</b> · {c['status']} · score {float(c['score']):.1f}\n"
            f"Buy-stop {float(c['entry_low']):,.2f}–{float(c['entry_high']):,.2f} · stop {float(c['stop']):,.2f} "
            f"· qty {c['qty'] or 0} · expires {exp} IST")


def _valid_id(s: str) -> str | None:
    """'12', '#12' -> '12' (India); 'us3', '#US3' -> 'US3'. Anything else -> None."""
    s = s.upper().lstrip("#")
    digits = s.removeprefix("US")
    return s if digits.isascii() and digits.isdigit() else None


def _decide(conn, chat_id: str, sid: str, approve: bool, reason: str | None) -> str:
    if sid.startswith("US"):
        ok, msg = us_paper.decide(conn, int(sid[2:]), approve, f"telegram:{chat_id}", reason)
        if not ok:
            return f"⚠️ {html.escape(msg)}"
        return (f"✅ US candidate #{sid} approved. It will be bought in the Moomoo paper account if the price "
                f"reaches its trigger during US hours; you'll get a message when it fills." if approve
                else f"✖️ US candidate #{sid} rejected: {html.escape(reason or '')}")
    cid = int(sid)
    ok, msg = decide(conn, cid, approve, f"telegram:{chat_id}", reason)
    if not ok:
        return f"⚠️ {html.escape(msg)}"
    if approve:
        return (f"✅ Candidate #{cid} approved. The paper runner will place the buy-stop on its next check "
                f"if all risk checks pass.")
    return f"✖️ Candidate #{cid} rejected: {html.escape(reason or '')}"


def handle_text(conn, chat_id: str, text: str) -> list[tuple[str, dict | None]]:
    """A command from the allowed chat -> replies [(html, reply_markup)]."""
    parts = text.strip().split(maxsplit=2)
    cmd = parts[0].split("@")[0].lower() if parts else ""
    if cmd in ("/approve", "/reject"):
        sid = _valid_id(parts[1]) if len(parts) > 1 else None
        if sid is None:
            return [(f"Usage: {cmd} N" + (" reason" if cmd == "/reject" else ""), None)]
        reason = parts[2] if len(parts) > 2 else None
        return [(_decide(conn, chat_id, sid, cmd == "/approve", reason), None)]
    if cmd == "/list":
        out = [(_card(c), decision_buttons(c["id"]) if c["status"] == "RISK_APPROVED" else None) for c in awaiting(conn)]
        out += [("🇺🇸 " + us_paper.card(c), decision_buttons(f"US{c['id']}") if c["status"] == "AWAITING" else None)
                for c in us_paper.candidates(conn)]
        return out or [("No active candidates.", None)]
    return [(HELP, None)]


def handle_update(conn, tg, allowed_chat: str, update: dict) -> str:
    """Process one Telegram update. Returns what happened (for the log)."""
    if "callback_query" in update:
        cq = update["callback_query"]
        chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        sender = str((cq.get("from") or {}).get("id", ""))
        if chat != allowed_chat or sender != allowed_chat:
            return f"ignored button from chat {chat or '?'}"
        action, _, sid = (cq.get("data") or "").partition(":")
        sid = _valid_id(sid)
        if action not in ("approve", "reject") or sid is None:
            tg.answer_callback(cq["id"], "Unknown button")
            return "unknown button"
        reply = _decide(conn, allowed_chat, sid, action == "approve",
                        REJECT_BUTTON_REASON if action == "reject" else None)
        tg.answer_callback(cq["id"], "Done" if not reply.startswith("⚠️") else "Not changed")
        msg = cq.get("message") or {}
        if msg.get("message_id"):
            tg.clear_buttons(msg["message_id"])          # the decision is made (or impossible): no more taps
        tg.send(reply)
        return f"button {action} #{sid}"
    msg = update.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    sender = str((msg.get("from") or {}).get("id", ""))
    if chat != allowed_chat or sender != allowed_chat or not msg.get("text"):
        return f"ignored message from chat {chat or '?'}"
    for text, markup in handle_text(conn, allowed_chat, msg["text"]):
        tg.send(text, markup)
    return f"command {msg['text'].split()[0][:20]}"


def poll(conn, tg, allowed_chat: str, wait: int = 0) -> list[str]:
    """Fetch and handle new updates (long-polls up to ``wait`` seconds). Each is handled once:
    the offset is saved before acting, so a crash can't replay an approval."""
    done = []
    for u in tg.get_updates(_offset(conn) + 1 if _offset(conn) else None, wait):
        _save_offset(conn, u["update_id"])
        try:
            done.append(handle_update(conn, tg, allowed_chat, u))
        except Exception as exc:  # noqa: BLE001 - one bad update must not stop alerts
            done.append(f"error on update {u['update_id']}: {type(exc).__name__}: {str(exc)[:150]}")
    return done
