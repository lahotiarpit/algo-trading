"""Performance metrics (README §23). Risk-free rate is 0 unless given."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

TRADING_DAYS = 252


def drawdown(equity: pd.Series) -> pd.Series:
    return equity / equity.cummax() - 1


def compute(equity: pd.Series, trades: pd.DataFrame, exposure: pd.Series | None = None,
            benchmark: pd.Series | None = None, rf_annual: float = 0.0) -> dict:
    m: dict = {}
    if len(equity) < 2:
        return {"trade_count": 0}
    rets = equity.pct_change().dropna()
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    m["total_return_pct"] = (equity.iloc[-1] / equity.iloc[0] - 1) * 100
    m["cagr_pct"] = ((equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1) * 100 if years > 0 else float("nan")
    excess = rets - rf_annual / TRADING_DAYS
    sd = rets.std()
    m["sharpe"] = excess.mean() / sd * math.sqrt(TRADING_DAYS) if sd > 0 else 0.0
    down = rets[rets < 0].std()
    m["sortino"] = excess.mean() / down * math.sqrt(TRADING_DAYS) if down and down > 0 else 0.0
    dd = drawdown(equity)
    m["max_drawdown_pct"] = dd.min() * 100
    # longest stretch below a previous peak, in trading days
    under = (dd < 0).astype(int)
    m["max_drawdown_days"] = int(under.groupby((under == 0).cumsum()).sum().max()) if len(under) else 0
    m["calmar"] = m["cagr_pct"] / abs(m["max_drawdown_pct"]) if m["max_drawdown_pct"] < 0 else float("nan")
    m["volatility_pct"] = sd * math.sqrt(TRADING_DAYS) * 100
    if exposure is not None and len(exposure):
        m["avg_exposure_pct"] = exposure.mean() * 100

    n = len(trades)
    m["trade_count"] = n
    if n:
        pnl = trades["net_pnl"]
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        m["win_rate_pct"] = len(wins) / n * 100
        m["profit_factor"] = wins.sum() / abs(losses.sum()) if losses.sum() < 0 else float("inf")
        m["expectancy_inr"] = pnl.mean()
        m["expectancy_pct"] = trades["return_pct"].mean()
        r = trades["r_multiple"].dropna()
        m["expectancy_r"] = r.mean() if len(r) else float("nan")
        m["avg_win_pct"] = trades.loc[pnl > 0, "return_pct"].mean() if len(wins) else 0.0
        m["avg_loss_pct"] = trades.loc[pnl <= 0, "return_pct"].mean() if len(losses) else 0.0
        m["avg_holding_days"] = trades["bars_held"].mean()
        m["total_costs_inr"] = trades["costs"].sum()
        bought = (trades["entry_price"] * trades["qty"]).sum()
        m["turnover_x_per_year"] = bought / equity.mean() / years if years > 0 else float("nan")
        m["trades_per_year"] = n / years if years > 0 else float("nan")
    if benchmark is not None:
        b = benchmark.reindex(equity.index).ffill().dropna()
        if len(b) > 1:
            m["benchmark_cagr_pct"] = ((b.iloc[-1] / b.iloc[0]) ** (1 / years) - 1) * 100
            m["benchmark_max_drawdown_pct"] = drawdown(b).min() * 100
    return {k: (round(float(v), 4) if isinstance(v, (int, float, np.floating)) and not isinstance(v, bool)
                and math.isfinite(float(v)) else v) for k, v in m.items()}
