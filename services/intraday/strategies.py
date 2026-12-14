"""Example strategies for the intraday backtester.

These are PLUMBING CHECKS, not research results: `open_to_close` measures plain intraday drift
(a benchmark any real rule should beat), and `orb` shows how a rule is written. A real
hypothesis should be pre-registered (as in config/research_round*.yml) before it is run.
"""
from __future__ import annotations

from dataclasses import dataclass, fields

from services.intraday.engine import LONG, SHORT, Context, Entry, Strategy


def _coerce(cls, overrides: dict):
    out = {}
    for f in fields(cls):
        if f.name in overrides:
            v = overrides[f.name]
            out[f.name] = type(f.default)(v) if not isinstance(f.default, bool) else str(v).lower() in ("1", "true")
    return cls(**out)


@dataclass
class OpenToClose(Strategy):
    """Buy (or sell) at the second bar's open, hold to the square-off. A drift benchmark."""
    side: int = LONG
    stop_pct: float = 1.5          # protective stop from the entry reference
    bar_minutes: int = 5
    name: str = "open_to_close"

    def on_bar(self, ctx: Context) -> list:
        if ctx.i == 0 and ctx.position is None and ctx.trades_today == 0:
            stop = ctx.close * (1 - self.side * self.stop_pct / 100)
            return [Entry(self.side, stop=stop, tag="drift")]
        return []


@dataclass
class OpeningRangeBreakout(Strategy):
    """After the first ``range_minutes``, a bar CLOSING beyond the range enters at the next open;
    stop at the far side of the range (or its midpoint), optional target in R multiples."""
    range_minutes: int = 15
    stop_at: str = "mid"           # far | mid
    target_r: float = 0.0          # 0 = no target, hold to stop / square-off
    allow_short: bool = True
    bar_minutes: int = 5
    name: str = "orb"

    def start_day(self, ctx: Context) -> None:
        self.hi = self.lo = None
        self.done = False

    def on_bar(self, ctx: Context) -> list:
        end = (ctx.day.times[0].hour * 60 + ctx.day.times[0].minute + self.range_minutes)
        now = ctx.time.hour * 60 + ctx.time.minute + self.bar_minutes   # this bar's end, in minutes
        if now <= end:
            b = ctx.bars()
            self.hi, self.lo = float(b["high"].max()), float(b["low"].min())
            return []
        if self.done or ctx.position is not None or ctx.has_pending_entry or self.hi is None:
            return []
        c = ctx.close
        side = LONG if c > self.hi else SHORT if (c < self.lo and self.allow_short) else 0
        if not side:
            return []
        self.done = True                                   # one breakout per day
        mid = (self.hi + self.lo) / 2
        stop = mid if self.stop_at == "mid" else (self.lo if side == LONG else self.hi)
        target = c + side * self.target_r * abs(c - stop) if self.target_r > 0 else None
        return [Entry(side, stop=stop, target=target, tag="orb")]


STRATEGIES = {"open_to_close": OpenToClose, "orb": OpeningRangeBreakout}


def make(name: str, overrides: dict | None = None) -> Strategy:
    if name not in STRATEGIES:
        raise KeyError(f"unknown strategy {name!r}; choose from {sorted(STRATEGIES)}")
    return _coerce(STRATEGIES[name], overrides or {})

