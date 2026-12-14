"""Event-driven intraday backtester (one instrument, one position at a time, flat every night).

Timing (no look-ahead):
  * The strategy sees bar i only after it has closed; any order it returns is acted on from
    bar i+1. A market order fills at bar i+1's open.
  * Stop entries (buy-stop above / sell-stop below) fill when a later bar trades through the
    trigger, at the trigger or the open if the bar gapped past it.
Exits, checked on every bar after entry, pessimistically:
  * Stop: a gap through the stop fills at the open; otherwise at the stop.
  * Target: fills at the target (or the open if it gapped past it).
  * Stop and target both inside one bar -> the stop is assumed to have come first.
  * On the entry bar itself only the stop is checked (the target can't be assumed reachable
    after the entry within the same bar).
  * Square-off: any position is closed at the open of the ``square_off`` bar; no new entries
    at or after ``last_entry``; unfilled entry orders expire then too.
Every fill pays ``slippage_points`` against you, plus futures charges.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, time

import numpy as np
import pandas as pd

from services.intraday.costs import FuturesCosts
from services.intraday.data import Day, Sessions

LONG, SHORT = 1, -1


# ---------------------------------------------------------------------------
# Orders and the strategy interface
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Entry:
    side: int                    # LONG / SHORT
    stop: float                  # protective stop price (required: every trade has a defined risk)
    trigger: float | None = None  # None = market at next open; else a stop-entry at this price
    target: float | None = None
    tag: str = ""


@dataclass(frozen=True)
class Exit:
    reason: str = "SIGNAL"       # market exit at the next bar's open


@dataclass(frozen=True)
class MoveStop:
    stop: float                  # only ever tightened (moved toward the price); loosening is ignored


@dataclass(frozen=True)
class CancelEntries:
    pass


@dataclass
class Position:
    side: int
    qty: int
    entry_price: float
    entry_time: time
    entry_bar: int
    stop: float
    initial_stop: float
    target: float | None
    tag: str
    entry_costs: float


class Context:
    """What a strategy may look at when bar ``i`` has just closed (nothing later)."""

    def __init__(self, day: Day, i: int, prev: Day | None, position: Position | None,
                 trades_today: int, pending: bool) -> None:
        self.day, self.i, self.prev = day, i, prev
        self.position, self.trades_today, self.has_pending_entry = position, trades_today, pending

    @property
    def time(self) -> time:
        return self.day.times[self.i]

    def bars(self) -> dict[str, np.ndarray]:
        """Today's bars up to and including the one that just closed."""
        n = self.i + 1
        return {"time": self.day.times[:n], "open": self.day.o[:n], "high": self.day.h[:n],
                "low": self.day.l[:n], "close": self.day.c[:n]}

    @property
    def close(self) -> float:
        return float(self.day.c[self.i])

    @property
    def prev_day(self) -> dict | None:
        if self.prev is None:
            return None
        return {"open": float(self.prev.o[0]), "high": float(self.prev.h.max()), "low": float(self.prev.l.min()),
                "close": float(self.prev.c[-1])}


class Strategy:
    name = "base"
    bar_minutes = 5

    def start_day(self, ctx: Context) -> None:
        """Called before the first bar of each session."""

    def on_bar(self, ctx: Context) -> list:
        return []


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EngineConfig:
    capital_inr: float = 1_000_000
    lot_size: int = 65
    slippage_points: float = 1.0
    last_entry: time = time(14, 45)
    square_off: time = time(15, 15)
    max_trades_per_day: int = 2
    sizing_mode: str = "risk"        # risk | fixed
    risk_pct: float = 0.5
    lots: int = 1
    max_lots: int = 10
    margin_pct: float = 12.0         # exchange margin per lot as % of notional; caps lots by equity

    @classmethod
    def from_yaml(cls, cfg: dict) -> "EngineConfig":
        t = lambda s: time.fromisoformat(str(s))  # noqa: E731
        return cls(capital_inr=float(cfg["account"]["capital_inr"]), lot_size=int(cfg["instrument"]["lot_size"]),
                   slippage_points=float(cfg["instrument"]["slippage_points"]),
                   last_entry=t(cfg["session"]["last_entry"]), square_off=t(cfg["session"]["square_off"]),
                   max_trades_per_day=int(cfg["session"]["max_trades_per_day"]),
                   sizing_mode=str(cfg["sizing"]["mode"]), risk_pct=float(cfg["sizing"]["risk_pct"]),
                   lots=int(cfg["sizing"]["lots"]), max_lots=int(cfg["sizing"]["max_lots"]),
                   margin_pct=float(cfg["instrument"].get("margin_pct", 12.0)))


@dataclass
class Result:
    trades: pd.DataFrame
    daily: pd.DataFrame            # per session: equity, pnl, trades
    skipped: dict = field(default_factory=dict)
    ruined_on: date | None = None  # equity reached zero: the run stopped that day


class IntradayBacktester:
    def __init__(self, cfg: EngineConfig, costs: FuturesCosts) -> None:
        self.cfg, self.costs = cfg, costs

    # ----------------------------------------------------------------- sizing
    def _lots(self, equity: float, ref_price: float, stop: float) -> int:
        margin_per_lot = ref_price * self.cfg.lot_size * self.cfg.margin_pct / 100
        affordable = math.floor(equity / margin_per_lot) if margin_per_lot > 0 else 0
        if self.cfg.sizing_mode == "fixed":
            return min(self.cfg.lots, affordable)
        risk_per_lot = (abs(ref_price - stop) + 2 * self.cfg.slippage_points) * self.cfg.lot_size
        if risk_per_lot <= 0:
            return 0
        return min(self.cfg.max_lots, affordable, math.floor(equity * self.cfg.risk_pct / 100 / risk_per_lot))

    # ------------------------------------------------------------------- run
    def run(self, sessions: Sessions, strategy: Strategy) -> Result:
        cfg, slip = self.cfg, self.cfg.slippage_points
        equity = cfg.capital_inr
        trades, daily = [], []
        skipped = {"size_zero": 0, "invalid_stop": 0, "after_last_entry": 0, "max_trades": 0, "in_position": 0}
        prev: Day | None = None
        ruined_on = None

        for day in sessions.days:
            pos: Position | None = None
            pending: tuple[Entry, int] | None = None     # (order, lots)
            exit_next: str | None = None
            n_trades, day_pnl = 0, 0.0
            strategy.start_day(Context(day, -1, prev, None, 0, False))

            def close_pos(price: float, when: time, bar: int, reason: str) -> None:
                nonlocal pos, equity, day_pnl
                fill = price - pos.side * slip
                exit_costs = self.costs.charges(fill, pos.qty, is_buy=pos.side == SHORT)
                gross = pos.side * (fill - pos.entry_price) * pos.qty
                net = gross - pos.entry_costs - exit_costs
                risk_unit = abs(pos.entry_price - pos.initial_stop)
                trades.append({
                    "day": day.day, "side": "LONG" if pos.side == LONG else "SHORT", "tag": pos.tag,
                    "entry_time": pos.entry_time, "exit_time": when, "entry_price": round(pos.entry_price, 4),
                    "exit_price": round(fill, 4), "qty": pos.qty, "lots": pos.qty // cfg.lot_size,
                    "initial_stop": pos.initial_stop, "exit_reason": reason, "gross_pnl": round(gross, 2),
                    "costs": round(pos.entry_costs + exit_costs, 2), "net_pnl": round(net, 2),
                    "return_pct": net / equity * 100,
                    "r_multiple": (pos.side * (fill - pos.entry_price) / risk_unit) if risk_unit > 0 else np.nan,
                    "bars_held": bar - pos.entry_bar,
                })
                equity += net
                day_pnl += net
                pos = None

            for i in range(len(day)):
                t, o, h, lo = day.times[i], day.o[i], day.h[i], day.l[i]

                # 1) square-off: close everything at this bar's open; nothing more today.
                if t >= cfg.square_off:
                    if pos is not None:
                        close_pos(o, t, i, "SQUARE_OFF")
                    pending, exit_next = None, None
                    break

                # 2) actions decided at the previous close
                if exit_next and pos is not None:
                    close_pos(o, t, i, exit_next)
                exit_next = None
                entered_now = False
                if pending is not None and pos is None:
                    order, lots = pending
                    fill = None
                    if t >= cfg.last_entry:
                        pending = None
                    elif order.trigger is None:
                        fill = o
                    elif order.side == LONG and h >= order.trigger:
                        fill = max(o, order.trigger)
                    elif order.side == SHORT and lo <= order.trigger:
                        fill = min(o, order.trigger)
                    if fill is not None:
                        price = fill + order.side * slip
                        qty = lots * cfg.lot_size
                        pos = Position(order.side, qty, price, t, i, order.stop, order.stop, order.target,
                                       order.tag, self.costs.charges(price, qty, is_buy=order.side == LONG))
                        pending, entered_now = None, True
                        n_trades += 1
                        if (price - order.stop) * order.side <= 0:   # opened beyond the stop: out at once
                            close_pos(o, t, i, "STOP_GAP")

                # 3) stop / target on this bar (pessimistic ordering)
                if pos is not None:
                    s = pos.side
                    if s == LONG and o <= pos.stop and not entered_now:
                        close_pos(o, t, i, "STOP_GAP")
                    elif s == SHORT and o >= pos.stop and not entered_now:
                        close_pos(o, t, i, "STOP_GAP")
                    elif (s == LONG and lo <= pos.stop) or (s == SHORT and h >= pos.stop):
                        close_pos(pos.stop, t, i, "STOP")
                    elif pos.target is not None and not entered_now:
                        if s == LONG and o >= pos.target:
                            close_pos(o, t, i, "TARGET")
                        elif s == SHORT and o <= pos.target:
                            close_pos(o, t, i, "TARGET")
                        elif (s == LONG and h >= pos.target) or (s == SHORT and lo <= pos.target):
                            close_pos(pos.target, t, i, "TARGET")

                # 4) the bar has closed: ask the strategy
                ctx = Context(day, i, prev, pos, n_trades, pending is not None)
                for act in strategy.on_bar(ctx) or []:
                    if isinstance(act, Exit):
                        if pos is not None:
                            exit_next = act.reason
                    elif isinstance(act, CancelEntries):
                        pending = None
                    elif isinstance(act, MoveStop):
                        if pos is not None and (act.stop - pos.stop) * pos.side > 0:
                            pos.stop = act.stop
                    elif isinstance(act, Entry):
                        nxt = day.times[i + 1] if i + 1 < len(day) else None
                        ref = act.trigger if act.trigger is not None else ctx.close
                        if pos is not None:
                            skipped["in_position"] += 1
                        elif nxt is None or nxt >= cfg.last_entry:
                            skipped["after_last_entry"] += 1
                        elif n_trades >= cfg.max_trades_per_day:
                            skipped["max_trades"] += 1
                        elif (ref - act.stop) * act.side <= 0:
                            skipped["invalid_stop"] += 1
                        else:
                            lots = self._lots(equity, ref, act.stop)
                            if lots <= 0:
                                skipped["size_zero"] += 1
                            else:
                                pending = (act, lots)

            if pos is not None:   # session data ended before the square-off bar
                close_pos(day.c[-1], day.times[-1], len(day) - 1, "END_OF_DATA")
            daily.append({"day": day.day, "equity": equity, "pnl": day_pnl, "trades": n_trades})
            prev = day
            if equity <= 0:
                ruined_on = day.day
                break

        cols = ["day", "side", "tag", "entry_time", "exit_time", "entry_price", "exit_price", "qty", "lots",
                "initial_stop", "exit_reason", "gross_pnl", "costs", "net_pnl", "return_pct", "r_multiple",
                "bars_held"]
        return Result(pd.DataFrame(trades, columns=cols), pd.DataFrame(daily), skipped, ruined_on)
