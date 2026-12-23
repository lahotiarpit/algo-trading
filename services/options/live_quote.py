"""Kite quotes for the long-running paper-trade watchers, surviving network drops and a new daily login.

A failed request returns None instead of raising, so a watcher keeps waiting or managing its legs.
After an auth error (the daily token expired, or a fresh login happened) it builds a new Kite client,
which reads the latest saved token.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from shared.broker.errors import BrokerAuthError

IST = ZoneInfo("Asia/Kolkata")


def _default_getter():
    from shared.broker.market import get_market
    return get_market()


class LiveQuotes:
    def __init__(self, k=None, getter: Callable | None = None, log: Callable[[str], None] | None = None):
        self.getter = getter or _default_getter
        self.k = k
        self.fails = 0
        self.log = log or (lambda m: print(m, flush=True))

    def wait_s(self, base: float = 5) -> float:
        """Back off while requests keep failing: 5 s, 10 s, ... up to 60 s."""
        return min(60.0, base * max(1, self.fails))

    def get(self, key: str) -> tuple[float, float | None, float | None] | None:
        """(last price, best bid, best offer) for e.g. 'MCX:GOLDM27JANFUT', or None if it failed."""
        try:
            if self.k is None:
                self.k = self.getter()
            q = self.k.quote([key])[key]
        except Exception as exc:  # noqa: BLE001 - any failure: report and let the caller retry
            self.fails += 1
            msg = str(exc)
            if self.fails == 1 or self.fails % 12 == 0:
                self.log(f"{datetime.now(IST):%H:%M:%S} quote failed ({self.fails}x): {type(exc).__name__}: {msg[:120]}")
            if any(w in msg.lower() for w in ("token", "api_key", "session")) or isinstance(exc, BrokerAuthError):
                self.k = None                       # next try re-reads the saved token
            return None
        if self.fails:
            self.log(f"{datetime.now(IST):%H:%M:%S} quotes back after {self.fails} failed tries")
        self.fails = 0
        d = q.get("depth") or {}
        bid = (d.get("buy") or [{}])[0].get("price") or None
        ask = (d.get("sell") or [{}])[0].get("price") or None
        return float(q["last_price"]), bid, ask
