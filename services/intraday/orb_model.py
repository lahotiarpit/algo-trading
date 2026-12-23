"""Intraday stock test: opening-range breakout + retest entry, scored with NIFTY context and six filters.

    .venv/bin/python -m services.intraday.orb_model                    # development period (repeatable)
    .venv/bin/python -m services.intraday.orb_model --slippage 0       # sensitivity, development only
    .venv/bin/python -m services.intraday.orb_model --holdout          # ONE final check, only after a pass

Rules are fixed in config/research_intraday_vwap.yml under `orb_model` (registered before any result).
Shares the data, sizing, costs and pass mark of services.intraday.vwap_stocks.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime

import numpy as np
import pandas as pd

from services.backtester import luck
from services.feature_engine import indicators as ind
from services.intraday.vwap_stocks import (HOLDOUT_MARK, Cand, add_indicators, directional, load_bars, load_cfg,
                                           run_portfolio, summarize, supertrend_up, verdict)
from shared.utils.settings import ROOT, database_url, load_env

WEIGHTS = {"T": .15, "R": .10, "M": .10, "A": .10, "S": .05, "V": .10, "N": .10, "RS": .10, "ATR": .05, "ORB": .10,
           "CLV": .05}
THRESHOLD = 80


# ------------------------------------------------------------------ NIFTY context
def nifty_frames(conn) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(5-minute closes with previous-day close, 15-minute bias) for NIFTY 50 from 1-minute candles."""
    rows = conn.execute("""SELECT (c.ts AT TIME ZONE 'Asia/Kolkata'), c.open, c.high, c.low, c.close
                           FROM candle_1m c JOIN instrument i USING (instrument_token)
                           WHERE i.tradingsymbol = 'NIFTY 50' AND c.ts >= '2025-10-01' ORDER BY c.ts""").fetchall()
    m = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"])
    m["ts"] = pd.to_datetime(m["ts"])
    for k in ("open", "high", "low", "close"):
        m[k] = m[k].astype(float)
    return nifty_5m(m), nifty_bias_15m(m)


def _bars(m: pd.DataFrame, minutes: int) -> pd.DataFrame:
    d = m.set_index("ts")
    parts = [x.resample(f"{minutes}min", origin=pd.Timestamp(f"{day} 09:15")).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna() for day, x in d.groupby(d.index.date)]
    return pd.concat(parts).reset_index().rename(columns={"index": "ts"})


def nifty_5m(m: pd.DataFrame) -> pd.DataFrame:
    b = _bars(m, 5)
    b["day"] = b["ts"].dt.date
    last = b.groupby("day")["close"].last()
    b["prev_close"] = b["day"].map(last.shift(1))
    return b[["ts", "close", "prev_close"]].rename(columns={"close": "n_close", "prev_close": "n_prev"})


def nifty_bias_15m(m: pd.DataFrame) -> pd.DataFrame:
    b = _bars(m, 15)
    b["day"] = b["ts"].dt.date
    tp = (b["high"] + b["low"] + b["close"]) / 3
    avg = tp.groupby(b["day"]).cumsum() / tp.groupby(b["day"]).cumcount().add(1)   # no volume: session average
    e9, e21, r = ind.ema(b["close"], 9), ind.ema(b["close"], 21), ind.rsi(b["close"], 14)
    bull = (b["close"] > avg) & (e9 > e21) & (r > 50)
    bear = (b["close"] < avg) & (e9 < e21) & (r < 50)
    b["bias"] = np.where(bull, 1, np.where(bear, -1, 0))
    b["avail"] = b["ts"] + pd.Timedelta(minutes=15)          # usable once the 15-minute bar has closed
    return b[["avail", "bias"]]


def attach_nifty(df: pd.DataFrame, n5: pd.DataFrame, n15: pd.DataFrame) -> pd.DataFrame:
    df = df.merge(n5, on="ts", how="left")
    df["bar_end"] = df["ts"] + pd.Timedelta(minutes=5)
    df = pd.merge_asof(df.sort_values("bar_end"), n15.sort_values("avail"), left_on="bar_end", right_on="avail",
                       direction="backward")
    same_day = df["avail"].dt.date == df["day"]
    df["bias"] = np.where(same_day, df["bias"], 0)            # no completed 15-minute NIFTY bar yet today: neutral
    return df.sort_values("ts").reset_index(drop=True)


# ------------------------------------------------------------------ stock features
def add_features(df: pd.DataFrame, c: dict) -> pd.DataFrame:
    df = add_indicators(df, c)
    macd = ind.ema(df["close"], 12) - ind.ema(df["close"], 26)
    df["macd"], df["macd_sig"] = macd, macd.ewm(span=9, adjust=False, min_periods=9).mean()
    df["adx"] = ind.adx(df["high"], df["low"], df["close"], 14)
    df["pdi"], df["mdi"] = directional(df["high"], df["low"], df["close"], 14)
    df["st_up"] = supertrend_up(df["high"], df["low"], df["close"], 10, 3.0)
    df["atr"] = ind.wilder(ind.true_range(df["high"], df["low"], df["close"]), 14)
    df["atr_pct"] = df["atr"] / df["close"] * 100
    daily_med = df.groupby("day")["atr_pct"].median()
    df["atr_ref"] = df["day"].map(daily_med.rolling(20, min_periods=20).median().shift(1))
    last = df.groupby("day")["close"].last()
    df["prev_close"] = df["day"].map(last.shift(1))
    return df


def score(row, brk, side: int) -> tuple[float, dict]:
    """Weighted 0-100 score at the confirmation bar `row`, breakout bar `brk`; side +1 long / -1 short."""
    up = side > 0
    gt = (lambda a, b: a > b) if up else (lambda a, b: a < b)
    vw, em = gt(row.close, row.vwap), gt(row.ema_f, row.ema_s)
    hist, hist_prev = row.macd - row.macd_sig, row.macd_prev - row.sig_prev
    rs_ok = gt(row.rs, 0)
    clv = (brk.close - brk.low) / (brk.high - brk.low) if brk.high > brk.low else 0.5
    comp = {
        "T": 100 if vw and em else 50 if (vw or em) else 0,
        "R": 100 if ((row.rsi > 55 and row.rsi > row.rsi_prev) if up else (row.rsi < 45 and row.rsi < row.rsi_prev)) else 0,
        "M": 100 if gt(row.macd, row.macd_sig) and gt(hist, hist_prev) else 0,
        "A": 100 if row.adx > 20 and gt(row.pdi, row.mdi) else 0,
        "S": 100 if (row.st_up if up else not row.st_up) else 0,
        "V": 100 if brk.rel_vol >= 1.5 else 0,
        "N": 100 if row.bias == side else 50 if row.bias == 0 else 0,
        "RS": 100 if rs_ok and gt(row.rs, row.rs_prev3) else 50 if rs_ok else 0,
        "ATR": 100 if (row.atr_pct >= 0.5 * row.atr_ref and abs(row.close - row.vwap) <= 2 * row.atr) else 0,
        "ORB": 100,
        "CLV": 100 if (clv >= 0.75 if up else clv <= 0.25) else 0,
    }
    return sum(WEIGHTS[k] * v for k, v in comp.items()), comp


def day_trades(sym: str, d: pd.DataFrame, c: dict, slip_pct: float, stats: dict) -> list[Cand]:
    """At most one trade for one stock-day. Updates the funnel / false-breakout counters in `stats`."""
    if len(d) < 6 or d["hhmm"].iloc[0] != "09:15":
        return []
    orh, orl = d["high"].iloc[:3].max(), d["low"].iloc[:3].min()
    hh = d["hhmm"].to_numpy()
    o, h, l, cl = (d[k].to_numpy() for k in ("open", "high", "low", "close"))
    s, r = slip_pct / 100, c["rules"]
    best = None
    for side in (1, -1):
        lvl = orh if side > 0 else orl
        beyond = (cl > lvl) if side > 0 else (cl < lvl)
        idx = [i for i in range(3, len(d)) if "09:30" <= hh[i] <= "14:15" and beyond[i]]
        if not idx:
            continue
        b = idx[0]
        stats["breakouts"] += 1
        back = cl[b + 1:b + 4] < lvl if side > 0 else cl[b + 1:b + 4] > lvl
        stats["false_breakouts"] += bool(back.any())
        rt = next((k for k in range(b + 1, min(b + 7, len(d)))
                   if (l[k] <= lvl * 1.001 and cl[k] >= lvl if side > 0 else h[k] >= lvl * 0.999 and cl[k] <= lvl)), None)
        if rt is None:
            continue
        stats["retests"] += 1
        cf = next((k for k in range(rt + 1, min(rt + 4, len(d)))
                   if (cl[k] > h[rt] if side > 0 else cl[k] < l[rt])), None)
        if cf is None or hh[cf] > "14:25" or cf + 1 >= len(d):
            continue
        stats["confirmed"] += 1
        row, brk = d.iloc[cf], d.iloc[b]
        sc, comp = score(row, brk, side)
        entry = o[cf + 1] * (1 + s * side)
        stop = l[rt:cf + 1].min() if side > 0 else h[rt:cf + 1].max()
        risk = (entry - stop) * side
        if risk > 0 and risk < entry * r["min_stop_pct"] / 100:
            risk = entry * r["min_stop_pct"] / 100
            stop = entry - risk * side
        stop_ok = risk > 0 and risk <= entry * r["max_stop_pct"] / 100 and risk <= 1.5 * row.atr
        gt = (lambda a, b: a > b) if side > 0 else (lambda a, b: a < b)
        mandatory = row.bias != -side and gt(row.rs, 0) and gt(row.close, row.vwap) and stop_ok
        if sc < THRESHOLD:
            stats["below_score"] += 1
            continue
        if not mandatory:
            stats["failed_mandatory"] += 1
            continue
        stats["passed"] += 1
        if best is None or cf < best[0]:
            best = (cf, side, entry, stop, risk, brk.rel_vol)
    if best is None:
        return []
    cf, side, entry, stop, risk, rv = best
    target = entry + r["target_r"] * risk * side
    j, reason, px = cf + 1, None, None
    k = j
    while k < len(d):
        if hh[k] >= r["square_off"]:
            reason, px = "SQUARE_OFF", o[k] * (1 - s * side)
            break
        if (l[k] <= stop) if side > 0 else (h[k] >= stop):
            gap = o[k] <= stop if side > 0 else o[k] >= stop
            reason, px = "STOP", (o[k] if gap else stop) * (1 - s * side)
            break
        if (h[k] >= target) if side > 0 else (l[k] <= target):
            reason, px = "TARGET", target * (1 - s * side)
            break
        k += 1
    if reason is None:
        k = len(d) - 1
        reason, px = "SQUARE_OFF", cl[k] * (1 - s * side)
    return [Cand(sym, d["day"].iloc[0], side, d["ts"].iloc[j], d["ts"].iloc[k], float(entry), float(stop), float(px),
                 reason, float(rv))]


def diagnostics(tr: pd.DataFrame) -> dict:
    if tr.empty:
        return {}
    w, lo = tr[tr.net_pnl > 0], tr[tr.net_pnl <= 0]
    t = tr["entry_ts"].dt.strftime("%H:%M")
    win = np.where(t < "11:30", "09:30-11:30", np.where(t < "13:30", "11:30-13:30", "13:30-14:30"))
    by_win = {k: {"trades": int(len(g)), "expectancy_r": round(float(g.net_r.mean()), 3),
                  "win_rate_pct": round(float((g.net_pnl > 0).mean() * 100), 1), "net_pnl": round(float(g.net_pnl.sum()))}
              for k, g in tr.groupby(win)}
    return {"avg_win_r": round(float(w.net_r.mean()), 3) if len(w) else None,
            "avg_loss_r": round(float(lo.net_r.mean()), 3) if len(lo) else None,
            "avg_win_inr": round(float(w.net_pnl.mean())) if len(w) else None,
            "avg_loss_inr": round(float(lo.net_pnl.mean())) if len(lo) else None,
            "avg_costs_r": round(float((tr.costs / tr.risk_inr).mean()), 3), "by_time_window": by_win}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--slippage", type=float)
    a = ap.parse_args()
    c = load_cfg()
    mark = HOLDOUT_MARK.with_name(f"{HOLDOUT_MARK.name}_orb_model")
    if a.holdout and (a.slippage is not None or mark.exists()):
        raise SystemExit("holdout: registered slippage only, and only once")
    slip = c["slippage_pct"] if a.slippage is None else a.slippage
    load_env()
    import psycopg
    with psycopg.connect(database_url()) as conn:
        bars = load_bars(conn, c["data"]["min_bars_per_day"])
        n5, n15 = nifty_frames(conn)
    all_days = sorted({d for df in bars.values() for d in df["ts"].dt.date.unique()})
    dd = c["data"]
    trade_days = all_days[dd["warmup_sessions"]:]
    dev, hold = trade_days[:-dd["holdout_sessions"]], trade_days[-dd["holdout_sessions"]:]
    days = hold if a.holdout else dev
    dayset = set(days)
    stats = dict.fromkeys(["breakouts", "false_breakouts", "retests", "confirmed", "below_score", "failed_mandatory",
                           "passed"], 0)
    cands: list[Cand] = []
    for sym, df in bars.items():
        df = attach_nifty(add_features(df, c), n5, n15)
        df["rs"] = (df["close"] / df["prev_close"] - 1) * 100 - (df["n_close"] / df["n_prev"] - 1) * 100
        df["rs_prev3"] = df.groupby("day")["rs"].shift(3)
        df["rsi_prev"], df["macd_prev"], df["sig_prev"] = df["rsi"].shift(1), df["macd"].shift(1), df["macd_sig"].shift(1)
        for day, d in df[df["day"].isin(dayset)].groupby("day"):
            cands += day_trades(sym, d.reset_index(drop=True), c, slip, stats)
    tr = run_portfolio(cands, c)
    m = summarize(tr, c["portfolio"]["capital_inr"], days)
    m.update(diagnostics(tr))
    m["funnel"] = stats
    m["false_breakout_rate_pct"] = round(stats["false_breakouts"] / stats["breakouts"] * 100, 1) if stats["breakouts"] else None
    m["period"], m["slippage_pct"], m["candidates"] = f"{days[0]} .. {days[-1]}", slip, len(cands)
    lk = luck.check("intraday", "orb_model", luck.daily_pnl(tr, days), ideas=1 if a.holdout else None)
    m |= lk
    m["verdict"] = verdict(m) if not a.holdout else {
        "passed": m.get("expectancy_r", -1) > 0 and m.get("portfolio_return_pct", -1) > 0}
    out = ROOT / "logs" / "intraday" / f"{datetime.now():%Y%m%d-%H%M%S}_orb_model_{'holdout' if a.holdout else f'dev_slip{slip:g}'}"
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
