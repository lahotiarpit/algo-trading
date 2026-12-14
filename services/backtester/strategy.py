"""Strategy contract (README §22) and the VCP positional strategy.

The same class is meant to run live: in the backtest, ``candidates`` come from
replaying the scanner; live, they come from the day's scan_result rows.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd


@dataclass(frozen=True)
class StrategyParams:
    min_score: float = 70
    entry_validity_days: int = 5
    max_chase_pct: float = 3.0
    max_stop_pct: float = 8.0
    exit_ma: int = 50
    max_hold_days: int = 120
    breakeven_at_r: float | None = None
    entry_mode: str = "breakout"      # "breakout": buy-stop at the pivot; "early": next open (research E1)

    @classmethod
    def from_dict(cls, d: dict) -> "StrategyParams":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class Signal:
    token: int
    date: pd.Timestamp       # session whose close produced it; earliest fill is the next session
    trigger: float           # buy-stop price (the pivot)
    stop: float
    score: float
    avg_value20: float | None = None


@dataclass
class MarketEvent:
    date: pd.Timestamp
    i: int                    # calendar index


@dataclass
class PortfolioState:
    date: pd.Timestamp
    positions: dict = field(default_factory=dict)   # token -> engine Position


class Strategy:
    """Contract shared by backtest and live operation."""

    def on_market_event(self, event: MarketEvent) -> None: ...
    def generate_signals(self) -> list[Signal]: ...
    def proposed_stop(self, signal: Signal) -> float: ...
    def exit_signals(self, portfolio_state: PortfolioState) -> list[tuple[int, str]]: ...


class VcpPositionalStrategy(Strategy):
    name = "vcp_positional_v1"

    def __init__(self, params: StrategyParams, candidates: pd.DataFrame, closes: pd.DataFrame) -> None:
        """``candidates``: rows from services.backtester.candidates.generate.
        ``closes``: calendar x token close prices (NaN where no bar)."""
        self.p = params
        self.by_date = {d: g for d, g in candidates.groupby("date")} if len(candidates) else {}
        self.closes = closes
        self.exit_sma = closes.rolling(params.exit_ma, min_periods=params.exit_ma).mean()
        self.event: MarketEvent | None = None

    def on_market_event(self, event: MarketEvent) -> None:
        self.event = event

    def proposed_stop(self, signal: Signal) -> float:
        return signal.stop

    def generate_signals(self) -> list[Signal]:
        day = self.by_date.get(self.event.date)
        if day is None:
            return []
        out = []
        for r in day.itertuples(index=False):
            if r.score < self.p.min_score or not r.pivot or not r.stop_ref:
                continue
            if r.stop_ref >= r.pivot or (r.pivot - r.stop_ref) / r.pivot * 100 > self.p.max_stop_pct:
                continue
            out.append(Signal(int(r.token), self.event.date, float(r.pivot), float(r.stop_ref),
                              float(r.score), r.avg_value20))
        return sorted(out, key=lambda s: -s.score)

    def exit_signals(self, portfolio_state: PortfolioState) -> list[tuple[int, str]]:
        i = self.event.i
        out = []
        for token, pos in portfolio_state.positions.items():
            close = self.closes.iat[i, self.closes.columns.get_loc(token)]
            sma = self.exit_sma.iat[i, self.exit_sma.columns.get_loc(token)]
            if pd.notna(close) and pd.notna(sma) and close < sma:
                out.append((token, f"CLOSE_BELOW_SMA{self.p.exit_ma}"))
            elif pos.bars_held >= self.p.max_hold_days:
                out.append((token, "TIME_STOP"))
        return out
