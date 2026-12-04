"""Telegram delivery for the alert outbox (README §30).

Setup (once): create a bot with @BotFather, put TELEGRAM_BOT_TOKEN in .env, send your bot
any message, then run `find-chat` and put TELEGRAM_CHAT_ID in .env.

    .venv/bin/python -m services.alerts.telegram find-chat     # shows chats that messaged the bot
    .venv/bin/python -m services.alerts.telegram test          # sends a test message
    .venv/bin/python -m services.alerts.telegram once          # collect events + send pending, then exit
    .venv/bin/python -m services.alerts.telegram run           # keep doing that every 15 seconds, and
                                                               # handle Approve/Reject taps and /commands
                                                               # from TELEGRAM_CHAT_ID (services.alerts.commands)

The bot token is a secret: it is read from the environment, never printed, and scrubbed
from any error text. Delivery failures are retried and never affect trading.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import requests

from services.alerts.commands import poll
from services.alerts.outbox import collect

API = "https://api.telegram.org/bot{token}/{method}"
MAX_ATTEMPTS = 8


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, chat_id: str | None = None, session=None, timeout: float = 10.0) -> None:
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is not set in .env")
        self._token, self.chat_id = token, chat_id
        self._http = session or requests.Session()
        self.timeout = timeout

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def _call(self, method: str, payload: dict, timeout: float | None = None) -> dict:
        try:
            r = self._http.post(API.format(token=self._token, method=method), json=payload,
                                timeout=timeout or self.timeout)
            data = r.json()
        except Exception as exc:  # noqa: BLE001 - requests errors include the URL (and so the token)
            raise TelegramError(self._scrub(f"{type(exc).__name__}: {exc}")[:300]) from None
        if not data.get("ok"):
            retry = (data.get("parameters") or {}).get("retry_after")
            raise TelegramError(self._scrub(f"{data.get('error_code')}: {data.get('description')}"
                                            + (f" (retry after {retry}s)" if retry else "")))
        return data["result"]

    def send(self, text: str, reply_markup: dict | None = None) -> None:
        if not self.chat_id:
            raise TelegramError("TELEGRAM_CHAT_ID is not set in .env (run find-chat)")
        payload = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self._call("sendMessage", payload)

    def get_updates(self, offset: int | None, wait: int = 0) -> list[dict]:
        payload = {"timeout": int(wait), "allowed_updates": ["message", "callback_query"]}
        if offset:
            payload["offset"] = offset
        return self._call("getUpdates", payload, timeout=wait + 10)

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def clear_buttons(self, message_id: int) -> None:
        try:
            self._call("editMessageReplyMarkup", {"chat_id": self.chat_id, "message_id": message_id,
                                                  "reply_markup": {"inline_keyboard": []}})
        except TelegramError:
            pass  # already cleared / message too old: harmless

    def recent_chats(self) -> list[dict]:
        seen = {}
        for u in self._call("getUpdates", {"timeout": 0}):
            chat = (u.get("message") or u.get("channel_post") or {}).get("chat")
            if chat:
                seen[chat["id"]] = {"id": chat["id"], "type": chat.get("type"),
                                    "name": chat.get("title") or chat.get("first_name") or chat.get("username")}
        return list(seen.values())


def dispatch(conn, tg: Telegram, limit: int = 20) -> tuple[int, int]:
    """Send pending outbox messages oldest first. Returns (sent, failed)."""
    sent = failed = 0
    with conn.cursor() as cur:
        cur.execute("SELECT id, body, reply_markup FROM alert_outbox WHERE sent_at IS NULL AND attempts < %s "
                    "ORDER BY id LIMIT %s", (MAX_ATTEMPTS, limit))
        pending = cur.fetchall()
    for aid, body, markup in pending:
        try:
            tg.send(body, markup)
        except TelegramError as exc:
            failed += 1
            with conn.cursor() as cur:
                cur.execute("UPDATE alert_outbox SET attempts = attempts + 1, last_error = %s WHERE id = %s",
                            (str(exc)[:300], aid))
            if "retry after" in str(exc) or "Connection" in str(exc):
                break  # rate-limited or offline: stop this round, try again later
            continue
        sent += 1
        with conn.cursor() as cur:
            cur.execute("UPDATE alert_outbox SET sent_at = NOW(), attempts = attempts + 1, last_error = NULL "
                        "WHERE id = %s", (aid,))
    return sent, failed


def main() -> int:
    ap = argparse.ArgumentParser(description="Telegram alerts")
    ap.add_argument("cmd", choices=["find-chat", "test", "once", "run"])
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--no-commands", action="store_true", help="send alerts only; ignore chat commands")
    args = ap.parse_args()

    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    try:
        tg = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
                      os.environ.get("TELEGRAM_CHAT_ID", "").strip() or None)
        if args.cmd == "find-chat":
            chats = tg.recent_chats()
            if not chats:
                print("No messages yet. Open your bot in Telegram, press Start / send it any message, then rerun.")
            for c in chats:
                print(f"chat id {c['id']}  ({c['type']}: {c['name']})")
            return 0
        if args.cmd == "test":
            tg.send("✅ <b>Algo trading alerts connected.</b>\nYou'll get new candidates, paper fills, exits "
                    "and critical risk events here.")
            print("Test message sent.")
            return 0

        import psycopg  # noqa: PLC0415
        from shared.utils.singleton import AlreadyRunning, acquire  # noqa: PLC0415
        with psycopg.connect(database_url(), autocommit=True) as conn:
            if args.cmd == "run":
                try:
                    acquire(conn, "telegram_dispatcher")
                except AlreadyRunning as exc:
                    print(f"Not starting: {exc}.", file=sys.stderr)
                    return 3
            while True:
                queued = collect(conn)
                sent, failed = dispatch(conn, tg)
                if args.cmd == "once" or queued or sent or failed:
                    print(f"{time.strftime('%H:%M:%S')} queued {queued}, sent {sent}, failed {failed}", flush=True)
                if args.cmd == "once":
                    return 0 if not failed else 1
                if args.no_commands or not tg.chat_id:
                    time.sleep(args.interval)
                    continue
                try:   # long-poll for your commands/button taps; returns early when one arrives
                    for what in poll(conn, tg, str(tg.chat_id), wait=int(args.interval)):
                        print(f"{time.strftime('%H:%M:%S')} {what}", flush=True)
                except TelegramError as exc:
                    print(f"{time.strftime('%H:%M:%S')} updates unavailable: {exc}", flush=True)
                    time.sleep(args.interval)
    except TelegramError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
