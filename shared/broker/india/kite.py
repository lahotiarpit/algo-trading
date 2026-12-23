"""Zerodha Kite Connect: the default. Its results are the shapes every other adapter copies."""
from __future__ import annotations

import os

LABEL = "Kite"
LOGIN_HELP = ".venv/bin/python scripts/kite_login.py"
LOGIN_NOTE = "the token expires at 06:00 IST"


def login_ok() -> bool:
    try:
        from shared.broker.kite_auth import TokenStore  # noqa: PLC0415
        from shared.utils.settings import load_env  # noqa: PLC0415
        load_env()
        key = os.environ.get("KITE_API_KEY", "")
        return bool(key) and key != "replace_me" and TokenStore(key).load_valid() is not None
    except Exception:  # noqa: BLE001
        return False


def connect():
    from shared.broker.kite_client import get_kite  # noqa: PLC0415
    return get_kite()
