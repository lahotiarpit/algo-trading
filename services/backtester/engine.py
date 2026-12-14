"""Event-driven daily backtester (README §22).

Historical event -> Strategy -> Signal -> Risk sizing -> Simulated broker -> Fill -> Portfolio

Session order (each trading day):
  1. Exits ordered after yesterday's close fill at today's open.
  2. Stops: open <= stop fills at the open (gap); else low <= stop fills at the stop.
  3. Pending buy-stops: open > trigger*(1+max_chase) cancels (no chasing); high >= trigger
     fills at max(open, trigger). If the low also reaches the stop the same day, the trade
     is assumed stopped out that day (the pessimistic ordering).
  4. Mark to market at the close.
  5. After the close: strategy exit signals (filled next open) and new signals
     (orders live from the next session). No decision uses a price it couldn't know.
Every fill pays slippage plus the full cost model.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from services.backtester.costs import CostModel
from services.backtester.data import Panel
from services.backtester.strategy import MarketEvent, PortfolioState, Signal, Strategy
from services.risk_engine.risk import RiskConfig, position_size


@dataclass
class Position:
    token: int
    qty: int
    entry_date: pd.Timestamp
    entry_price: float
    stop: float
    initial_stop: float
    entry_costs: float
    score: float
    bars_held: int = 0
    exit_reason: str | None = None   # set when an exit is ordered for the next open


@dataclass
class PendingEntry:
    signal: Signal
    qty: int
    sessions_left: int


@dataclass
class BacktestResult:
    equity: pd.Series
    exposure: pd.Series
    trades: pd.DataFrame
    orders: dict = field(default_factory=dict)   # counts of placed / filled / cancelled reasons


class Backtest:
    def __init__(self, panel: Panel, strategy: Strategy, risk: RiskConfig, costs: CostModel,
                 initial_capital: float, start, end, max_chase_pct: float = 3.0,
                 entry_validity_days: int = 5, breakeven_at_r: float | None = None,
                 entry_mode: str = "breakout") -> None:
        if entry_mode not in ("breakout", "early"):
            raise ValueError(entry_mode)
        self.early = entry_mode == "early"
        self.panel, self.strategy, self.risk, self.costs = panel, strategy, risk, costs
        self.cash = float(initial_capital)
        self.initial = float(initial_capital)
        cal = panel.calendar
        self.dates = cal[(cal >= pd.Timestamp(start)) & (cal <= pd.Timestamp(end))]
        self.max_chase = max_chase_pct / 100
        self.validity = entry_validity_days
        self.breakeven_at_r = breakeven_at_r
        tokens = panel.stocks
        frame = lambda col: pd.DataFrame({t: panel.bars[t][col] for t in tokens}).reindex(cal)  # noqa: E731
        self.O, self.H, self.L, self.C = (frame(c) for c in ("open", "high", "low", "close"))
        self.C_ffill = self.C.ffill()  # last known close, for marking positions on days with no bar
        self.col = {t: j for j, t in enumerate(self.C.columns)}
        self.cal_index = {d: i for i, d in enumerate(cal)}
        self.positions: dict[int, Position] = {}
        self.pending: dict[int, PendingEntry] = {}
        self.trades: list[dict] = []
        self.orders = {"placed": 0, "filled": 0}

    # -- helpers ------------------------------------------------------------
    def _px(self, arr: pd.DataFrame, i: int, token: int) -> float:
        return arr.iat[i, self.col[token]]

    def _last_close(self, i: int, token: int) -> float:
        return float(self.C_ffill.iat[i, self.col[token]])

    def _count(self, key: str) -> None:
        self.orders[key] = self.orders.get(key, 0) + 1

    def _close(self, pos: Position, date, raw_price: float, reason: str) -> None:
        px = self.costs.slipped("SELL", raw_price)
        charges = self.costs.charges("SELL", pos.qty, px)
        self.cash += pos.qty * px - charges
        gross = (px - pos.entry_price) * pos.qty
        net = gross - pos.entry_costs - charges
        risk_inr = (pos.entry_price - pos.initial_stop) * pos.qty
        self.trades.append({
            "token": pos.token, "symbol": self.panel.names.get(pos.token, str(pos.token)),
            "sector": self.panel.sectors.get(pos.token), "score": pos.score,
            "entry_date": pos.entry_date, "exit_date": date, "qty": pos.qty,
            "entry_price": round(pos.entry_price, 4), "exit_price": round(px, 4),
            "initial_stop": round(pos.initial_stop, 4), "gross_pnl": round(gross, 2),
            "costs": round(pos.entry_costs + charges, 2), "net_pnl": round(net, 2),
            "return_pct": round(net / (pos.entry_price * pos.qty) * 100, 3),
            "r_multiple": round(net / risk_inr, 3) if risk_inr > 0 else None,
            "bars_held": pos.bars_held, "exit_reason": reason,
        })
        del self.positions[pos.token]

    def _equity(self, i: int) -> float:
        return self.cash + sum(p.qty * self._last_close(i, t) for t, p in self.positions.items())

    def _exposure_by_sector(self, i: int) -> dict:
        out: dict = {}
        for t, p in self.positions.items():
            s = self.panel.sectors.get(t)
            out[s] = out.get(s, 0.0) + p.qty * self._last_close(i, t)
        for t, pe in self.pending.items():
            s = self.panel.sectors.get(t)
            out[s] = out.get(s, 0.0) + pe.qty * pe.signal.trigger
        return out

    # -- session steps -------------------------------------------------------
    def _exits_at_open(self, i: int, date) -> None:
        for t, p in list(self.positions.items()):
            o = self._px(self.O, i, t)
            if p.exit_reason and not math.isnan(o):
                self._close(p, date, o, p.exit_reason)

    def _stops(self, i: int, date) -> None:
        for t, p in list(self.positions.items()):
            o, lo = self._px(self.O, i, t), self._px(self.L, i, t)
            if math.isnan(o):
                continue
            if o <= p.stop:
                self._close(p, date, o, "STOP_GAP")
            elif lo <= p.stop:
                self._close(p, date, p.stop, "STOP")

    def _entries(self, i: int, date) -> None:
        for t, pe in list(self.pending.items()):
            o, h, lo = self._px(self.O, i, t), self._px(self.H, i, t), self._px(self.L, i, t)
            s = pe.signal
            if not math.isnan(o):
                if o > s.trigger * (1 + self.max_chase):
                    del self.pending[t]
                    self._count("cancelled_chase")
                    continue
                if self.early and o <= s.stop:           # early entry: never buy at/below the stop
                    del self.pending[t]
                    self._count("cancelled_below_stop")
                    continue
                if self.early or h >= s.trigger:
                    px = self.costs.slipped("BUY", o if self.early else max(o, s.trigger))
                    qty = pe.qty
                    affordable = math.floor(self.cash / (px * 1.002))  # leave room for charges
                    qty = min(qty, affordable)
                    del self.pending[t]
                    if qty <= 0:
                        self._count("cancelled_no_cash")
                        continue
                    charges = self.costs.charges("BUY", qty, px)
                    self.cash -= qty * px + charges
                    pos = Position(t, qty, date, px, s.stop, s.stop, charges, s.score)
                    self.positions[t] = pos
                    self._count("filled")
                    if lo <= s.stop:  # pessimistic: assume the stop was hit after the entry
                        self._close(pos, date, s.stop, "STOP_SAME_DAY")
                    continue
            pe.sessions_left -= 1
            if pe.sessions_left <= 0:
                del self.pending[t]
                self._count("expired")

    def _new_orders(self, i: int, equity: float) -> None:
        risk = replace(self.risk, capital_inr=equity)
        reserved = sum(pe.qty * pe.signal.trigger for pe in self.pending.values())
        sector_exp = self._exposure_by_sector(i)
        for s in self.strategy.generate_signals():
            if s.token in self.positions or s.token in self.pending:
                continue
            if len(self.positions) + len(self.pending) >= risk.max_open_positions:
                self._count("skipped_max_positions")
                break
            sector = self.panel.sectors.get(s.token)
            if sector is None:
                self._count("skipped_unknown_sector")
                continue
            stop = self.strategy.proposed_stop(s)
            free = self.cash - reserved
            # breakout: size so risk holds at the worst allowed fill; early: at the signal-day close
            worst_fill = self._last_close(i, s.token) if self.early else s.trigger * (1 + self.max_chase)
            qty = position_size(risk, worst_fill, stop, available_funds=max(0.0, free))
            if s.avg_value20:
                qty = min(qty, math.floor(s.avg_value20 * self.costs.max_adv_participation_pct / 100 / s.trigger))
            room = equity * risk.max_sector_exposure_pct / 100 - sector_exp.get(sector, 0.0)
            qty = min(qty, math.floor(max(0.0, room) / s.trigger))
            if qty <= 0:
                self._count("skipped_size_zero")
                continue
            self.pending[s.token] = PendingEntry(s, qty, self.validity)
            reserved += qty * s.trigger
            sector_exp[sector] = sector_exp.get(sector, 0.0) + qty * s.trigger
            self._count("placed")

    # -- main loop -----------------------------------------------------------
    def run(self) -> BacktestResult:
        equity, exposure = {}, {}
        for date in self.dates:
            i = self.cal_index[date]
            self._exits_at_open(i, date)
            self._stops(i, date)
            self._entries(i, date)
            for p in self.positions.values():
                p.bars_held += 1
            eq = self._equity(i)
            equity[date] = eq
            exposure[date] = (eq - self.cash) / eq if eq else 0.0

            self.strategy.on_market_event(MarketEvent(date, i))
            if self.breakeven_at_r:
                for t, p in self.positions.items():
                    r = p.entry_price - p.initial_stop
                    if self._px(self.C, i, t) >= p.entry_price + self.breakeven_at_r * r:
                        p.stop = max(p.stop, p.entry_price)
            for t, reason in self.strategy.exit_signals(PortfolioState(date, self.positions)):
                self.positions[t].exit_reason = reason
            self._new_orders(i, eq)

        # Close anything still open at the last close so every trade is counted.
        if len(self.dates):
            last = self.dates[-1]
            i = self.cal_index[last]
            for t, p in list(self.positions.items()):
                self._close(p, last, self._last_close(i, t), "END_OF_TEST")
            equity[last] = self.cash
        trades = pd.DataFrame(self.trades)
        return BacktestResult(pd.Series(equity, dtype=float), pd.Series(exposure, dtype=float), trades, self.orders)
