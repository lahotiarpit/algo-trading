"""Tiingo end-of-day client with the free tier's limits enforced across runs.

Free tier (check your account page; adjust config/us.yml if your plan differs):
roughly 50 requests/hour, 1,000/day, 500 unique symbols/month. Every request is logged in
``us_api_call``; before each request we wait until the rolling hour/day window has room.
The API key is read from TIINGO_API_KEY and never printed (it is scrubbed from errors).
"""
from __future__ import annotations

import time as _time
from datetime import date, datetime, timedelta, timezone

import requests

BASE = "https://api.tiingo.com/tiingo/daily/{symbol}/prices"
PROVIDER = "tiingo"


class TiingoError(RuntimeError):
    pass


class NotFound(TiingoError):
    pass


class Budget:
    """Rolling-window request budget backed by the us_api_call table."""

    def __init__(self, conn, per_hour: int = 50, per_day: int = 1000, clock=None, sleep=_time.sleep) -> None:
        self.conn, self.per_hour, self.per_day = conn, per_hour, per_day
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep = sleep

    def _count_since(self, since: datetime) -> tuple[int, datetime | None]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*), min(at) FROM us_api_call WHERE provider = %s AND at > %s",
                        (PROVIDER, since))
            return cur.fetchone()

    def wait_seconds(self) -> float:
        now = self.clock()
        n_day, first_day = self._count_since(now - timedelta(days=1))
        if n_day >= self.per_day:
            return (first_day + timedelta(days=1) - now).total_seconds() + 1
        n_hour, first_hour = self._count_since(now - timedelta(hours=1))
        if n_hour >= self.per_hour:
            return (first_hour + timedelta(hours=1) - now).total_seconds() + 1
        return 0.0

    def acquire(self, max_wait_s: float | None = None) -> None:
        w = self.wait_seconds()
        if w > 0:
            if max_wait_s is not None and w > max_wait_s:
                raise TiingoError(f"request budget exhausted; next slot in {w / 60:.0f} min")
            self.sleep(w)

    def record(self, symbol: str, status: int) -> None:
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO us_api_call (provider, at, symbol, status) VALUES (%s, %s, %s, %s)",
                        (PROVIDER, self.clock(), symbol, status))


class Tiingo:
    def __init__(self, key: str, budget: Budget, session=None, timeout: float = 30.0) -> None:
        if not key:
            raise TiingoError("TIINGO_API_KEY is not set in .env")
        self._key, self.budget, self.timeout = key, budget, timeout
        self._http = session or requests.Session()

    def _scrub(self, text: str) -> str:
        return text.replace(self._key, "<key>")

    def daily(self, symbol: str, start: date, max_wait_s: float | None = None) -> list[dict]:
        """Daily bars from ``start`` (inclusive). Tiingo uses '-' for share classes (BRK-B)."""
        self.budget.acquire(max_wait_s)
        url = BASE.format(symbol=symbol.replace(".", "-").lower())
        try:
            r = self._http.get(url, params={"startDate": start.isoformat(), "resampleFreq": "daily"},
                               headers={"Authorization": f"Token {self._key}", "Content-Type": "application/json"},
                               timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            self.budget.record(symbol, 0)
            raise TiingoError(self._scrub(f"{type(exc).__name__}: {exc}")[:300]) from None
        self.budget.record(symbol, r.status_code)
        if r.status_code == 404:
            raise NotFound(f"{symbol}: not found on Tiingo")
        if r.status_code == 429:
            raise TiingoError("rate limited by Tiingo (429); the free-tier budget is lower than configured")
        if r.status_code in (401, 403):
            raise TiingoError(f"Tiingo rejected the API key ({r.status_code})")
        if r.status_code != 200:
            raise TiingoError(self._scrub(f"{symbol}: HTTP {r.status_code} {r.text[:200]}"))
        data = r.json()
        if isinstance(data, dict):            # error payloads come back as {"detail": ...}
            raise TiingoError(self._scrub(f"{symbol}: {data.get('detail', data)}")[:300])
        return data
