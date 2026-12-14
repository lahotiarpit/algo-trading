"""Intraday performance summary: the swing backtester's metrics plus intraday specifics."""
from __future__ import annotations

import math

import pandas as pd

from services.backtester import metrics as base


def summarize(result, capital: float) -> dict:
    trades, daily = result.trades, result.daily
    if daily.empty:
        return {"sessions": 0, "trade_count": 0}
    eq = pd.Series([capital] + daily["equity"].tolist(),
                   index=[pd.Timestamp(daily["day"].iloc[0]) - pd.Timedelta(days=1)]
                   + [pd.Timestamp(d) for d in daily["day"]])
    ruined = getattr(result, "ruined_on", None)
    if ruined is not None:
        # Ratios on a wiped-out account are meaningless: report the loss and the date instead.
        eq = eq[eq > 0]
    m = base.compute(eq, trades) if len(eq) > 1 else {"trade_count": len(trades)}
    if ruined is not None:
        for k in ("cagr_pct", "sharpe", "sortino", "calmar", "volatility_pct", "expectancy_pct",
                  "avg_win_pct", "avg_loss_pct", "total_return_pct", "max_drawdown_pct"):
            m.pop(k, None)
        m["ruined_on"] = str(ruined)
        m["total_return_pct"] = round(float((daily["equity"].iloc[-1] / capital - 1) * 100), 2)
    m.pop("avg_holding_days", None)
    m.pop("turnover_x_per_year", None)
    m["sessions"] = len(daily)
    m["days_traded_pct"] = round(float((daily["trades"] > 0).mean() * 100), 2)
    if len(trades):
        m["avg_bars_held"] = round(float(trades["bars_held"].mean()), 2)
        gross = trades["gross_pnl"].sum()
        m["gross_pnl_inr"] = round(float(gross), 2)
        m["net_pnl_inr"] = round(float(trades["net_pnl"].sum()), 2)
        m["costs_pct_of_gross"] = round(float(trades["costs"].sum() / gross * 100), 2) if gross > 0 else None
        m["long_trades"] = int((trades["side"] == "LONG").sum())
        m["short_trades"] = int((trades["side"] == "SHORT").sum())
        m["exit_reasons"] = trades["exit_reason"].value_counts().to_dict()
        by_year = trades.groupby(pd.to_datetime(trades["day"]).dt.year)["net_pnl"].sum().round(0)
        m["net_pnl_by_year"] = {int(k): float(v) for k, v in by_year.items()}
    m["skipped_orders"] = {k: v for k, v in result.skipped.items() if v}
    return {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in m.items()}
