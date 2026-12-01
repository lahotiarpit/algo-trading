"""Telegram delivery for the alert outbox (README §30).

Setup (once): create a bot with @BotFather, put TELEGRAM_BOT_TOKEN in .env, send your bot
any message, then run `find-chat` and put TELEGRAM_CHAT_ID in .env.

    .venv/bin/python -m services.alerts.telegram find-chat     # shows chats that messaged the bot
    .venv/bin/python -m services.alerts.telegram test          # sends a test message
    .venv/bin/python -m services.alerts.telegram once          # collect events + send pending, then exit
    .venv/bin/python -m services.alerts.telegram run           # keep doing that every 15 seconds

The bot token is a secret: it is read from the environment, never printed, and scrubbed
from any error text. Delivery failures are retried and never affect trading.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import requests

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

    def _call(self, method: str, payload: dict) -> dict:
        try:
            r = self._http.post(API.format(token=self._token, method=method), json=payload, timeout=self.timeout)
            data = r.json()
        except Exception as exc:  # noqa: BLE001 - requests errors include the URL (and so the token)
            raise TelegramError(self._scrub(f"{type(exc).__name__}: {exc}")[:300]) from None
        if not data.get("ok"):
            retry = (data.get("parameters") or {}).get("retry_after")
            raise TelegramError(self._scrub(f"{data.get('error_code')}: {data.get('description')}"
                                            + (f" (retry after {retry}s)" if retry else "")))
        return data["result"]

    def send(self, text: str) -> None:
        if not self.chat_id:
            raise TelegramError("TELEGRAM_CHAT_ID is not set in .env (run find-chat)")
        self._call("sendMessage", {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": True})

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
        cur.execute("SELECT id, body FROM alert_outbox WHERE sent_at IS NULL AND attempts < %s "
                    "ORDER BY id LIMIT %s", (MAX_ATTEMPTS, limit))
        pending = cur.fetchall()
    for aid, body in pending:
        try:
            tg.send(body)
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
                time.sleep(args.interval)
    except TelegramError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
