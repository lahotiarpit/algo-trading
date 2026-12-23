"""Kite Connect login and access-token handling (README §11).

Flow:
  1. Build the login URL from the API key.
  2. The user logs in to Zerodha (password + 2FA) in their own browser.
  3. Kite redirects to the registered redirect URL with ``request_token``.
  4. Exchange request_token + API secret for an access token.
  5. Store the token in an encrypted store (macOS Keychain locally,
     Azure Key Vault in production).
  6. Notify services (Redis ``market.connection_events``) to reload it.

Never log the API secret, request token or access token.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from shared.broker.errors import BrokerAuthError

IST = ZoneInfo("Asia/Kolkata")
KEYRING_SERVICE = "algo-trading.kite"
LOGIN_URL = "https://kite.zerodha.com/connect/login?v=3&api_key={api_key}"


class KiteAuthError(BrokerAuthError):
    pass


def login_url(api_key: str) -> str:
    if not api_key or api_key == "replace_me":
        raise KiteAuthError("KITE_API_KEY is not set in .env")
    return LOGIN_URL.format(api_key=api_key)


def checksum(api_key: str, request_token: str, api_secret: str) -> str:
    """SHA-256 checksum Kite expects when exchanging a request token."""
    return hashlib.sha256(f"{api_key}{request_token}{api_secret}".encode()).hexdigest()


def parse_redirect(url_or_query: str) -> str:
    """Extract request_token from the redirect URL (or its query string).

    Kite appends ``?action=login&type=login&status=success&request_token=...``.
    """
    text = url_or_query.strip()
    query = urlparse(text).query if ("://" in text or text.startswith("/")) else text.lstrip("?")
    params = {k: v[0] for k, v in parse_qs(query).items()}
    if params.get("status") not in (None, "success"):
        raise KiteAuthError(f"Kite login did not succeed (status={params.get('status')})")
    token = params.get("request_token")
    if not token:
        raise KiteAuthError("No request_token found in the redirect URL")
    return token


def next_expiry(now: datetime | None = None) -> datetime:
    """Kite access tokens expire at about 06:00 IST the next morning."""
    now = (now or datetime.now(timezone.utc)).astimezone(IST)
    six = datetime.combine(now.date(), time(6, 0), tzinfo=IST)
    expiry = six if now < six else six + timedelta(days=1)
    return expiry.astimezone(timezone.utc)


def mask(value: str, keep: int = 4) -> str:
    return "*" * max(0, len(value) - keep) + value[-keep:] if value else ""


@dataclass
class StoredToken:
    access_token: str
    user_id: str
    created_at: datetime
    expires_at: datetime

    def is_valid(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(timezone.utc)) < self.expires_at

    def to_json(self) -> str:
        return json.dumps({
            "access_token": self.access_token,
            "user_id": self.user_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        })

    @classmethod
    def from_json(cls, raw: str) -> "StoredToken":
        d = json.loads(raw)
        return cls(
            access_token=d["access_token"],
            user_id=d["user_id"],
            created_at=datetime.fromisoformat(d["created_at"]),
            expires_at=datetime.fromisoformat(d["expires_at"]),
        )


class TokenStore:
    """Encrypted token store backed by the OS keyring (macOS Keychain)."""

    def __init__(self, api_key: str, backend=None) -> None:
        if backend is None:
            import keyring as backend  # noqa: PLC0415
        self._kr = backend
        self._account = f"access_token:{api_key}"

    def save(self, token: StoredToken) -> None:
        self._kr.set_password(KEYRING_SERVICE, self._account, token.to_json())

    def load(self) -> StoredToken | None:
        raw = self._kr.get_password(KEYRING_SERVICE, self._account)
        return StoredToken.from_json(raw) if raw else None

    def load_valid(self) -> StoredToken | None:
        tok = self.load()
        return tok if tok and tok.is_valid() else None

    def clear(self) -> None:
        try:
            self._kr.delete_password(KEYRING_SERVICE, self._account)
        except Exception:  # noqa: BLE001 - nothing stored is fine
            pass


def exchange_request_token(api_key: str, api_secret: str, request_token: str, kite=None) -> StoredToken:
    """Exchange a one-time request_token for an access token via kiteconnect."""
    if not api_secret or api_secret == "replace_me":
        raise KiteAuthError("KITE_API_SECRET is not set in .env")
    if kite is None:
        from kiteconnect import KiteConnect  # noqa: PLC0415
        kite = KiteConnect(api_key=api_key)
    try:
        session = kite.generate_session(request_token, api_secret=api_secret)
    except Exception as exc:  # noqa: BLE001
        # Kite's error text (e.g. "Token is invalid or has expired") is safe to show;
        # drop the chained traceback so no request details are logged.
        raise KiteAuthError(f"Token exchange failed: {type(exc).__name__}: {str(exc)[:200]}") from None
    now = datetime.now(timezone.utc)
    return StoredToken(
        access_token=session["access_token"],
        user_id=session.get("user_id", ""),
        created_at=now,
        expires_at=next_expiry(now),
    )


def check_with_kite(api_key: str, token: StoredToken, kite=None) -> str:
    """Ask Zerodha whether a stored token still works: "OK", "REJECTED" or "UNKNOWN" (no answer).

    The stored expiry only says when the token would lapse on its own; Zerodha can end the session
    earlier (another API login for the same app, logout of all sessions), so ask before trusting it.
    """
    if kite is None:
        from kiteconnect import KiteConnect  # noqa: PLC0415
        kite = KiteConnect(api_key=api_key, timeout=10)
    kite.set_access_token(token.access_token)
    try:
        kite.profile()
        return "OK"
    except Exception as exc:  # noqa: BLE001
        return "REJECTED" if type(exc).__name__ in ("TokenException", "PermissionException") else "UNKNOWN"
