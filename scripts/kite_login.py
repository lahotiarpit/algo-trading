"""Interactive Kite login (README §11). Run daily before market open.

    .venv/bin/python scripts/kite_login.py            # log in (skips if today's token is valid)
    .venv/bin/python scripts/kite_login.py --force    # log in even if a valid token exists
    .venv/bin/python scripts/kite_login.py --status   # show token status only
    .venv/bin/python scripts/kite_login.py --logout   # remove the stored token

If KITE_REDIRECT_URL points at 127.0.0.1/localhost, a one-shot local server
captures the redirect automatically. Otherwise you paste the redirected URL
(input is hidden). Secrets and tokens are never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from getpass import getpass
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from shared.broker.kite_auth import (  # noqa: E402
    IST, KiteAuthError, TokenStore, check_with_kite, exchange_request_token, login_url, mask, parse_redirect,
)

CALLBACK_TIMEOUT_S = 300


def capture_via_local_server(redirect_url: str) -> str:
    parsed = urlparse(redirect_url)
    expected_path = parsed.path or "/"
    result: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if urlparse(self.path).path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            try:
                result["token"] = parse_redirect(self.path)
                body, code = "Kite login received. You can close this tab.", 200
            except KiteAuthError as exc:
                result["error"] = str(exc)
                body, code = f"Login failed: {exc}", 400
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())
            done.set()

        def log_message(self, *args):  # keep request_token out of logs
            pass

    server = HTTPServer((parsed.hostname, parsed.port or 80), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        if not done.wait(CALLBACK_TIMEOUT_S):
            raise KiteAuthError(f"No redirect received within {CALLBACK_TIMEOUT_S}s")
    finally:
        server.shutdown()
    if "error" in result:
        raise KiteAuthError(result["error"])
    return result["token"]


def notify_services(user_id: str) -> None:
    """Tell running services a fresh token exists (no token in the message)."""
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0").replace("//redis:", "//127.0.0.1:")
    try:
        import redis  # noqa: PLC0415
        redis.Redis.from_url(url, socket_timeout=2).xadd(
            "market.connection_events",
            {"event": "kite_token_refreshed", "user": mask(user_id),
             "at": datetime.now(timezone.utc).isoformat()},
        )
        print("Notified services on Redis stream market.connection_events.")
    except Exception as exc:  # noqa: BLE001
        print(f"(Redis notification skipped: {type(exc).__name__})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--logout", action="store_true")
    ap.add_argument("--no-browser", action="store_true", help="print the login URL instead of opening it")
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    api_key = os.environ.get("KITE_API_KEY", "")
    api_secret = os.environ.get("KITE_API_SECRET", "")
    redirect_url = os.environ.get("KITE_REDIRECT_URL", "")

    try:
        url = login_url(api_key)  # validates the key is set
        store = TokenStore(api_key)

        if args.logout:
            store.clear()
            print("Stored Kite token removed from Keychain.")
            return 0

        existing = store.load()
        usable = False
        if existing:
            state = "VALID" if existing.is_valid() else "EXPIRED"
            if existing.is_valid():
                check = check_with_kite(api_key, existing)
                usable = check != "REJECTED"
                state = {"OK": "VALID (Zerodha accepts it)",
                         "REJECTED": "REJECTED by Zerodha (session ended early)",
                         "UNKNOWN": "VALID by date (could not reach Zerodha to confirm)"}[check]
            print(f"Stored token for user {mask(existing.user_id)}: {state}, "
                  f"expires {existing.expires_at.astimezone(IST):%Y-%m-%d %H:%M} IST")
        else:
            print("No stored Kite token.")
        if args.status:
            return 0 if usable else 1
        if usable and not args.force:
            print("Today's token is still valid; use --force to log in again.")
            return 0

        local = urlparse(redirect_url).hostname in ("127.0.0.1", "localhost")
        print("\nOpening Zerodha login. Complete the password and 2FA in your browser.")
        if args.no_browser or not webbrowser.open(url):
            print(f"Open this URL: {url}")

        if local:
            print(f"Waiting for the redirect on {redirect_url} ...")
            request_token = capture_via_local_server(redirect_url)
        else:
            print("After login, copy the FULL address from the browser's address bar.")
            request_token = parse_redirect(getpass("Paste redirected URL (hidden): "))

        token = exchange_request_token(api_key, api_secret, request_token)

        # Verify the token works before storing it.
        from kiteconnect import KiteConnect  # noqa: PLC0415
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(token.access_token)
        profile = kite.profile()
        token.user_id = profile.get("user_id", token.user_id)

        store.save(token)
        print(f"\nLogged in as {mask(token.user_id)}. Token saved to macOS Keychain, "
              f"valid until {token.expires_at.astimezone(IST):%Y-%m-%d %H:%M} IST.")
        print(f"Exchanges enabled: {', '.join(profile.get('exchanges', [])) or 'n/a'}")
        notify_services(token.user_id)
        return 0
    except KiteAuthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
