"""Authenticated KiteConnect client factory. Read-only use unless the caller is the execution engine."""
from __future__ import annotations

import os

from shared.broker.kite_auth import KiteAuthError, TokenStore
from shared.utils.settings import load_env


def get_kite():
    load_env()
    api_key = os.environ.get("KITE_API_KEY", "")
    if not api_key or api_key == "replace_me":
        raise KiteAuthError("KITE_API_KEY is not set")
    token = TokenStore(api_key).load_valid()
    if token is None:
        raise KiteAuthError("No valid Kite token. Run: .venv/bin/python scripts/kite_login.py")
    from kiteconnect import KiteConnect  # noqa: PLC0415
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(token.access_token)
    return kite
