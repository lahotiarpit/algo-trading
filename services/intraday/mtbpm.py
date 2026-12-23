"""Intraday stock test: Multi-Timeframe Breakout and Pullback Model (60-minute trend, 15-minute pullback, 5-minute trigger).

    .venv/bin/python -m services.intraday.mtbpm                  # development period (repeatable)
    .venv/bin/python -m services.intraday.mtbpm --slippage 0     # sensitivity, development only
    .venv/bin/python -m services.intraday.mtbpm --holdout        # ONE final check, only after a pass

Rules are fixed in config/research_intraday_vwap.yml under `mtbpm` (registered before any result). Shares the
data, sizing, costs and pass mark of services.intraday.vwap_stocks and the NIFTY data of orb_model.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np
import pandas as pd

from services.backtester import luck
from services.feature_engine import indicators as ind
from services.intraday.orb_model import diagnostics, nifty_frames
from services.intraday.vwap_stocks import (HOLDOUT_MARK, add_indicators, load_bars, load_cfg, resample,
                                           run_portfolio, simulate_stock, summarize, verdict)
from shared.utils.settings import ROOT, database_url, load_env


def higher_tf(df5: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """N-minute bars with their indicators, and `avail`: the time the bar has closed and may be used."""
    b = resample(df5[["ts", "open", "high", "low", "close", "volume"]], minutes)
    b["ema20"], b["ema50"] = ind.ema(b["close"], 20), ind.ema(b["close"], 50)
    b["ema20_prev"] = b["ema20"].shift(1)
    b["rsi"] = ind.rsi(b["close"], 14)
    b["low_min4"] = (b["low"] / b["ema20"]).rolling(4, min_periods=4).min()      # nearest approach, as a ratio
    b["high_max4"] = (b["high"] / b["ema20"]).rolling(4, min_periods=4).max()
    b["avail"] = b["ts"] + pd.Timedelta(minutes=minutes)
    return b


def align(df5: pd.DataFrame, htf: pd.DataFrame, prefix: str, cols: list[str]) -> pd.DataFrame:
    """Attach, to each 5-minute bar, the last higher-timeframe bar closed by the 5-minute bar's end."""
    h = htf[["avail", *cols]].rename(columns={c: f"{prefix}{c}" for c in cols}).sort_values("avail")
    out = pd.merge_asof(df5.assign(bar_end=df5["ts"] + pd.Timedelta(minutes=5)).sort_values("bar_end"), h,
                        left_on="bar_end", right_on="avail", direction="backward")
    return out.drop(columns=["avail"]).sort_values("ts").reset_index(drop=True)


def features(df5: pd.DataFrame, c: dict, n5: pd.DataFrame) -> pd.DataFrame:
    df = add_indicators(df5, c)
    df["atr"] = ind.wilder(ind.true_range(df["high"], df["low"], df["close"]), 14)
    df["vol_avg20"] = df["volume"].shift(1).rolling(20, min_periods=20).mean()
    df["prev_high"], df["prev_low"] = df["high"].shift(1), df["low"].shift(1)
    rng = (df["high"] - df["low"]).replace(0, np.nan)
    df["clv"] = ((df["close"] - df["low"]) / rng).fillna(0.5)
    last = df.groupby("day")["close"].last()
    df["prev_close"] = df["day"].map(last.shift(1))
    df = df.merge(n5, on="ts", how="left")
    df["rs"] = (df["close"] / df["prev_close"] - 1) * 100 - (df["n_close"] / df["n_prev"] - 1) * 100
    h60, h15 = higher_tf(df5, 60), higher_tf(df5, 15)
    df = align(df, h60, "h_", ["close", "ema20", "ema50", "ema20_prev"])
    df = align(df.drop(columns=["bar_end"]), h15, "q_", ["close", "ema20", "rsi", "low_min4", "high_max4"])
    return df


def signals(df: pd.DataFrame) -> pd.Series:
    window = (df["hhmm"] >= "09:30") & (df["hhmm"] <= "14:40")
    vol = df["volume"] > 1.5 * df["vol_avg20"]
    s1_long = (df.h_ema20 > df.h_ema50) & (df.h_ema20 > df.h_ema20_prev) & (df.h_close > df.h_ema20)
    s1_short = (df.h_ema20 < df.h_ema50) & (df.h_ema20 < df.h_ema20_prev) & (df.h_close < df.h_ema20)
    s2_long = (df.q_low_min4 <= 1.001) & (df.q_close > df.q_ema20) & (df.q_rsi > 45) & (df.rs > 0)
    s2_short = (df.q_high_max4 >= 0.999) & (df.q_close < df.q_ema20) & (df.q_rsi < 55) & (df.rs < 0)
    s3_long = (df.close > df.prev_high) & (df.clv >= 0.75) & vol & (df.close > df.vwap)
    s3_short = (df.close < df.prev_low) & (df.clv <= 0.25) & vol & (df.close < df.vwap)
    same_day = df["day"] == df["day"].shift(1)
    long, short = window & same_day & s1_long & s2_long & s3_long, window & same_day & s1_short & s2_short & s3_short
    return pd.Series(np.where(long, 1, np.where(short, -1, 0)), index=df.index)


def simulate(sym: str, df: pd.DataFrame, sig: pd.Series, c: dict, slip: float):
    """Entry next bar's open; stop 1.5 x ATR(14) from entry; then the shared min/max stop, 2R target and exits."""
    return simulate_stock(sym, df, sig, c, slip, stop_dist=(1.5 * df["atr"]).to_numpy())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--slippage", type=float)
    a = ap.parse_args()
    c = load_cfg()
    mark = HOLDOUT_MARK.with_name(f"{HOLDOUT_MARK.name}_mtbpm")
    if a.holdout and (a.slippage is not None or mark.exists()):
        raise SystemExit("holdout: registered slippage only, and only once")
    slip = c["slippage_pct"] if a.slippage is None else a.slippage
    load_env()
    import psycopg
    with psycopg.connect(database_url()) as conn:
        bars = load_bars(conn, c["data"]["min_bars_per_day"])
        n5, _ = nifty_frames(conn)
    all_days = sorted({d for df in bars.values() for d in df["ts"].dt.date.unique()})
    dd = c["data"]
    trade_days = all_days[dd["warmup_sessions"]:]
    dev, hold = trade_days[:-dd["holdout_sessions"]], trade_days[-dd["holdout_sessions"]:]
    days = hold if a.holdout else dev
    dayset = set(days)
    cands, n_sig = [], 0
    for sym, df5 in bars.items():
        df = features(df5, c, n5)
        sig = signals(df)
        sig[~df["day"].isin(dayset)] = 0
        n_sig += int((sig != 0).sum())
        cands += simulate(sym, df, sig, c, slip)
    tr = run_portfolio(cands, c)
    m = summarize(tr, c["portfolio"]["capital_inr"], days)
    m.update(diagnostics(tr))
    m["period"], m["slippage_pct"], m["signals"], m["candidates"] = f"{days[0]} .. {days[-1]}", slip, n_sig, len(cands)
    lk = luck.check("intraday", "mtbpm", luck.daily_pnl(tr, days), ideas=1 if a.holdout else None)
    m |= lk
    m["verdict"] = verdict(m) if not a.holdout else {
        "passed": m.get("expectancy_r", -1) > 0 and m.get("portfolio_return_pct", -1) > 0}
    out = ROOT / "logs" / "intraday" / f"{datetime.now():%Y%m%d-%H%M%S}_mtbpm_{'holdout' if a.holdout else f'dev_slip{slip:g}'}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(m, indent=2, default=str))
    if not tr.empty:
        tr.to_csv(out / "trades.csv", index=False)
    if a.holdout:
        mark.write_text(f"run {datetime.now():%Y-%m-%d %H:%M}, results in {out}\n")
    print(json.dumps(m, indent=2, default=str))
    print(luck.line(lk))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
