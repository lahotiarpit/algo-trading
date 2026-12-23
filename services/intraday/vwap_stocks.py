"""Intraday stock backtest: VWAP + 9/21 EMA cross + RSI(14) + time-of-day volume on 5-minute bars.

    .venv/bin/python -m services.intraday.vwap_stocks                 # development period (repeatable)
    .venv/bin/python -m services.intraday.vwap_stocks --slippage 0.06 # sensitivity, development period
    .venv/bin/python -m services.intraday.vwap_stocks --holdout       # ONE final check, only after a pass

Rules, costs and the pass mark are fixed in config/research_intraday_vwap.yml (registered before any
result was seen). Signals are read at a bar's close and entered at the next bar's open; every fill pays
slippage; a bar that touches both stop and target counts as the stop. Results go to logs/intraday/.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from services.backtester import luck
from services.feature_engine import indicators as ind
from services.intraday.costs import FuturesCosts
from shared.utils.settings import ROOT, database_url, load_env

CFG_PATH = ROOT / "config" / "research_intraday_vwap.yml"
# Variant -> (score used for signals, bar minutes, target in R or None for the config value, last signal bar)
VARIANTS = {"cross": ("cross", 5, None, "14:40"), "score": ("score", 5, None, "14:40"),
            "score6": ("score6", 5, None, "14:40"), "score7": ("score7", 5, None, "14:40"),
            "score7_15m": ("score7", 15, 3.0, "14:30")}
HOLDOUT_MARK = ROOT / "logs" / "intraday" / "vwap_stocks_HOLDOUT_USED"


def load_cfg() -> dict:
    return yaml.safe_load(CFG_PATH.read_text())


# ------------------------------------------------------------------ indicators
def directional(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 14) -> tuple[pd.Series, pd.Series]:
    """+DI and -DI (Wilder), matching indicators.adx."""
    up, down = high.diff(), -low.diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=high.index)
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=high.index)
    tr = ind.wilder(ind.true_range(high, low, close), n)
    return 100 * ind.wilder(plus, n) / tr, 100 * ind.wilder(minus, n) / tr


def supertrend_up(high: pd.Series, low: pd.Series, close: pd.Series, n: int = 10, mult: float = 3.0) -> pd.Series:
    """True while Supertrend(n, mult) is bullish (standard band-carrying definition)."""
    atr = ind.wilder(ind.true_range(high, low, close), n).to_numpy()
    h, l, c = high.to_numpy(), low.to_numpy(), close.to_numpy()
    mid = (h + l) / 2
    ub, lb = mid + mult * atr, mid - mult * atr
    out = np.zeros(len(c), dtype=bool)
    fu, fl, up = np.nan, np.nan, True
    for i in range(len(c)):
        if np.isnan(atr[i]):
            continue
        if np.isnan(fu):
            fu, fl = ub[i], lb[i]
        else:
            fu = ub[i] if (ub[i] < fu or c[i - 1] > fu) else fu
            fl = lb[i] if (lb[i] > fl or c[i - 1] < fl) else fl
        if up and c[i] < fl:
            up = False
        elif not up and c[i] > fu:
            up = True
        out[i] = up
    return pd.Series(out, index=close.index)


def add_indicators(df: pd.DataFrame, c: dict) -> pd.DataFrame:
    """df: one stock, 5-minute bars in time order, columns ts (IST), open/high/low/close/volume."""
    df = df.copy()
    df["day"] = df["ts"].dt.date
    df["hhmm"] = df["ts"].dt.strftime("%H:%M")
    tp = (df["high"] + df["low"] + df["close"]) / 3
    pv = (tp * df["volume"]).groupby(df["day"]).cumsum()
    vv = df["volume"].groupby(df["day"]).cumsum()
    df["vwap"] = (pv / vv.where(vv > 0)).fillna(tp)
    i = c["indicators"]
    df["ema_f"] = ind.ema(df["close"], i["ema_fast"])
    df["ema_s"] = ind.ema(df["close"], i["ema_slow"])
    df["rsi"] = ind.rsi(df["close"], i["rsi"])
    macd = ind.ema(df["close"], 12) - ind.ema(df["close"], 26)
    df["macd"], df["macd_sig"] = macd, macd.ewm(span=9, adjust=False, min_periods=9).mean()
    df["adx"] = ind.adx(df["high"], df["low"], df["close"], 14)
    df["pdi"], df["mdi"] = directional(df["high"], df["low"], df["close"], 14)
    df["st_up"] = supertrend_up(df["high"], df["low"], df["close"], 10, 3.0)
    n = c["data"]["warmup_sessions"]
    base = df.groupby("hhmm")["volume"].transform(lambda s: s.shift(1).rolling(n, min_periods=n).mean())
    df["rel_vol"] = df["volume"] / base.where(base > 0)
    return df


def scores(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """The 100-point bullish and bearish scores: 25 each for VWAP, RSI band, EMA order and volume."""
    vol = (df["rel_vol"] >= 1.5).astype(int)
    bull = 25 * ((df["close"] > df["vwap"]).astype(int) + df["rsi"].between(55, 70).astype(int)
                 + (df["ema_f"] > df["ema_s"]).astype(int) + vol)
    bear = 25 * ((df["close"] < df["vwap"]).astype(int) + df["rsi"].between(30, 45).astype(int)
                 + (df["ema_f"] < df["ema_s"]).astype(int) + vol)
    return bull, bear


def scores6(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """VWAP, RSI, EMA, volume at 20 points each; MACD vs signal and ADX >= 25 at 10 each."""
    vol = (df["rel_vol"] >= 1.5).astype(int)
    trend = (df["adx"] >= 25).astype(int)
    bull = (20 * ((df["close"] > df["vwap"]).astype(int) + df["rsi"].between(55, 70).astype(int)
                  + (df["ema_f"] > df["ema_s"]).astype(int) + vol)
            + 10 * ((df["macd"] > df["macd_sig"]).astype(int) + trend))
    bear = (20 * ((df["close"] < df["vwap"]).astype(int) + df["rsi"].between(30, 45).astype(int)
                  + (df["ema_f"] < df["ema_s"]).astype(int) + vol)
            + 10 * ((df["macd"] < df["macd_sig"]).astype(int) + trend))
    return bull, bear


def scores7(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """User's formula: 15V + 15E + 15R + 20M + 15A + 10Q + 10S (and the bearish mirror)."""
    hist = df["macd"] - df["macd_sig"]
    rsi_up, rsi_dn = df["rsi"] > df["rsi"].shift(1), df["rsi"] < df["rsi"].shift(1)
    h_up, h_dn = hist > hist.shift(1), hist < hist.shift(1)
    q = (df["rel_vol"] > 1.5).astype(int)
    trend = df["adx"] > 20
    b = lambda x: x.astype(int)  # noqa: E731
    bull = (15 * b(df["close"] > df["vwap"]) + 15 * b(df["ema_f"] > df["ema_s"]) + 15 * b((df["rsi"] > 55) & rsi_up)
            + 20 * b((df["macd"] > df["macd_sig"]) & h_up) + 15 * b(trend & (df["pdi"] > df["mdi"])) + 10 * q
            + 10 * b(df["st_up"]))
    bear = (15 * b(df["close"] < df["vwap"]) + 15 * b(df["ema_f"] < df["ema_s"]) + 15 * b((df["rsi"] < 45) & rsi_dn)
            + 20 * b((df["macd"] < df["macd_sig"]) & h_dn) + 15 * b(trend & (df["mdi"] > df["pdi"])) + 10 * q
            + 10 * b(~df["st_up"]))
    return bull, bear


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """5-minute bars -> N-minute bars starting 09:15 each session (open first, close last, high max, low min)."""
    if minutes == 5:
        return df
    d = df.set_index("ts")
    g = d.groupby(d.index.date)
    parts = [x.resample(f"{minutes}min", origin=pd.Timestamp(f"{day} 09:15")).agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
             for day, x in g]
    out = pd.concat(parts).reset_index().rename(columns={"index": "ts"})
    return out


def signals(df: pd.DataFrame, c: dict, variant: str = "cross", last_bar: str = "14:40") -> pd.Series:
    """+1 long, -1 short, 0 none, on each bar's close."""
    lo, hi = "09:30", last_bar
    window = (df["hhmm"] >= lo) & (df["hhmm"] <= hi)
    same_day = df["day"] == df["day"].shift(1)          # a cross / first 100 must happen within the session
    if variant in ("score", "score6", "score7"):
        bull, bear = {"score": scores, "score6": scores6, "score7": scores7}[variant](df)
        long = window & same_day & (bull == 100) & (bull.shift(1) < 100)
        short = window & same_day & (bear == 100) & (bear.shift(1) < 100)
    else:
        up = (df["ema_f"] > df["ema_s"]) & (df["ema_f"].shift(1) <= df["ema_s"].shift(1))
        dn = (df["ema_f"] < df["ema_s"]) & (df["ema_f"].shift(1) >= df["ema_s"].shift(1))
        vol = df["rel_vol"] >= 1.5
        long = window & same_day & up & (df["close"] > df["vwap"]) & df["rsi"].between(55, 70) & vol
        short = window & same_day & dn & (df["close"] < df["vwap"]) & df["rsi"].between(30, 45) & vol
    return pd.Series(np.where(long, 1, np.where(short, -1, 0)), index=df.index)


# ------------------------------------------------------------------ trades per stock (sizing-free)
@dataclass
class Cand:
    symbol: str
    day: object
    side: int
    entry_ts: pd.Timestamp
    exit_ts: pd.Timestamp
    entry: float
    stop: float
    exit: float
    reason: str
    rel_vol: float


def simulate_stock(sym: str, df: pd.DataFrame, sig: pd.Series, c: dict, slip_pct: float,
                   target_r: float | None = None, stop_dist: np.ndarray | None = None) -> list[Cand]:
    """stop_dist: optional per-bar stop distance in price (e.g. 1.5 x ATR), used instead of the 3-bar low/high."""
    r = {**c["rules"], **({"target_r": target_r} if target_r else {})}
    s = slip_pct / 100
    out: list[Cand] = []
    o, h, l, cl = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    hh, days, tss = df["hhmm"].to_numpy(), df["day"].to_numpy(), df["ts"].to_numpy()
    rv = df["rel_vol"].to_numpy()
    sg = sig.to_numpy()
    n = len(df)
    for i in np.flatnonzero(sg):
        j = i + 1
        if j >= n or days[j] != days[i] or i < 2 or days[i - 2] != days[i]:
            continue
        side = int(sg[i])
        entry = o[j] * (1 + s * side)
        if stop_dist is not None:
            stop = entry - stop_dist[i] * side
        else:
            stop = l[i - 2:i + 1].min() if side > 0 else h[i - 2:i + 1].max()
        risk = (entry - stop) * side
        if risk <= 0:
            continue                                     # opened beyond the stop
        if risk < entry * r["min_stop_pct"] / 100:
            risk = entry * r["min_stop_pct"] / 100
            stop = entry - risk * side
        if risk > entry * r["max_stop_pct"] / 100:
            continue
        target = entry + r["target_r"] * risk * side
        reason, px, k = None, None, j
        while k < n and days[k] == days[i]:
            if hh[k] >= r["square_off"]:
                reason, px = "SQUARE_OFF", o[k] * (1 - s * side)
                break
            hit_stop = l[k] <= stop if side > 0 else h[k] >= stop
            hit_tgt = h[k] >= target if side > 0 else l[k] <= target
            if hit_stop:                                  # also wins a tie with the target
                gap = o[k] <= stop if side > 0 else o[k] >= stop
                reason, px = "STOP", (o[k] if gap else stop) * (1 - s * side)
                break
            if hit_tgt:
                reason, px = "TARGET", target * (1 - s * side)
                break
            k += 1
        if reason is None:                               # session ended early: last close
            k -= 1
            reason, px = "SQUARE_OFF", cl[k] * (1 - s * side)
        out.append(Cand(sym, days[i], side, pd.Timestamp(tss[j]), pd.Timestamp(tss[k]), float(entry), float(stop),
                        float(px), reason, float(rv[i])))
    return out


# ------------------------------------------------------------------ portfolio
def run_portfolio(cands: list[Cand], c: dict) -> pd.DataFrame:
    p, costs = c["portfolio"], FuturesCosts.from_dict(c["costs"])
    cands = sorted(cands, key=lambda x: (x.entry_ts, -x.rel_vol))
    equity = float(p["capital_inr"])
    open_: list[tuple[Cand, int]] = []
    taken: set = set()
    rows = []

    def close_until(t):
        nonlocal equity, open_
        keep = []
        for cd, q in sorted(open_, key=lambda x: x[0].exit_ts):
            if cd.exit_ts < t:                       # an exit during bar t frees its slot only after t
                rows.append(_settle(cd, q, costs))
                equity += rows[-1]["net_pnl"]
            else:
                keep.append((cd, q))
        open_ = keep

    for cd in cands:
        close_until(cd.entry_ts)
        if (cd.symbol, cd.day) in taken or len(open_) >= p["max_open"]:
            continue
        risk_ps = abs(cd.entry - cd.stop)
        q = math.floor(equity * p["risk_pct"] / 100 / risk_ps)
        room = equity * p["max_gross_exposure_x"] - sum(x.entry * n for x, n in open_)
        q = min(q, math.floor(room / cd.entry))
        if q < 1:
            continue
        taken.add((cd.symbol, cd.day))
        open_.append((cd, q))
    close_until(pd.Timestamp.max)
    return pd.DataFrame(rows)


def _settle(cd: Cand, q: int, costs: FuturesCosts) -> dict:
    buy, sell = (cd.entry, cd.exit) if cd.side > 0 else (cd.exit, cd.entry)
    gross = (cd.exit - cd.entry) * q * cd.side
    fee = costs.charges(buy, q, True) + costs.charges(sell, q, False)
    risk = abs(cd.entry - cd.stop) * q
    return {"symbol": cd.symbol, "day": cd.day, "side": "LONG" if cd.side > 0 else "SHORT",
            "entry_ts": cd.entry_ts, "exit_ts": cd.exit_ts, "entry": cd.entry, "stop": cd.stop, "exit": cd.exit,
            "qty": q, "reason": cd.reason, "gross_pnl": gross, "costs": fee, "net_pnl": gross - fee,
            "risk_inr": risk, "net_r": (gross - fee) / risk, "gross_r": gross / risk}


# ------------------------------------------------------------------ metrics
def summarize(tr: pd.DataFrame, capital: float, days: list) -> dict:
    if tr.empty:
        return {"trades": 0}
    r = tr["net_r"]
    wins, losses = tr.loc[tr.net_pnl > 0, "net_pnl"].sum(), -tr.loc[tr.net_pnl < 0, "net_pnl"].sum()
    daily = tr.groupby("day")["net_pnl"].sum().reindex(days, fill_value=0.0)
    eq = capital + daily.cumsum()
    dd = (eq / eq.cummax() - 1).min() * 100
    half = len(days) // 2
    h1, h2 = tr[tr["day"].isin(days[:half])], tr[tr["day"].isin(days[half:])]
    by_side = {s: {"trades": int(len(g)), "expectancy_r": round(float(g.net_r.mean()), 3),
                   "net_pnl": round(float(g.net_pnl.sum()))} for s, g in tr.groupby("side")}
    return {
        "sessions": len(days), "trades": int(len(tr)), "trades_per_day": round(len(tr) / len(days), 2),
        "win_rate_pct": round(float((tr.net_pnl > 0).mean() * 100), 1),
        "expectancy_r": round(float(r.mean()), 3), "gross_expectancy_r": round(float(tr.gross_r.mean()), 3),
        "t_stat": round(float(r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))), 2) if len(r) > 1 else None,
        "profit_factor": round(float(wins / losses), 2) if losses else None,
        "net_pnl_inr": round(float(tr.net_pnl.sum())), "costs_inr": round(float(tr.costs.sum())),
        "portfolio_return_pct": round(float(daily.sum() / capital * 100), 2),
        "max_drawdown_pct": round(float(dd), 2),
        "first_half_net_inr": round(float(h1.net_pnl.sum())), "second_half_net_inr": round(float(h2.net_pnl.sum())),
        "exit_reasons": tr["reason"].value_counts().to_dict(), "by_side": by_side,
        "net_pnl_by_month": {str(k): round(float(v)) for k, v in
                             tr.groupby(pd.to_datetime(tr["day"]).dt.to_period("M"))["net_pnl"].sum().items()},
    }


def verdict(m: dict) -> dict:
    checks = {
        "expectancy_r > 0.05": m.get("expectancy_r", -1) > 0.05,
        "t_stat >= 2": (m.get("t_stat") or 0) >= 2,
        "profit_factor >= 1.15": (m.get("profit_factor") or 0) >= 1.15,
        "both halves positive": m.get("first_half_net_inr", -1) > 0 and m.get("second_half_net_inr", -1) > 0,
        "portfolio return > 0": m.get("portfolio_return_pct", -1) > 0,
        "max drawdown >= -10%": m.get("max_drawdown_pct", -100) >= -10,
    }
    return {"checks": checks, "passed": all(checks.values())}


# ------------------------------------------------------------------ data + main
def load_bars(conn, min_bars: int) -> dict[str, pd.DataFrame]:
    rows = conn.execute("""SELECT i.tradingsymbol, (c.ts AT TIME ZONE 'Asia/Kolkata') AS ts, c.open, c.high, c.low,
                                  c.close, c.volume
                           FROM candle_5m c JOIN instrument i USING (instrument_token)
                           WHERE i.exchange = 'NSE' AND i.instrument_type = 'EQ'
                           ORDER BY i.tradingsymbol, c.ts""").fetchall()
    df = pd.DataFrame(rows, columns=["symbol", "ts", "open", "high", "low", "close", "volume"])
    for k in ("open", "high", "low", "close", "volume"):
        df[k] = df[k].astype(float)
    df["ts"] = pd.to_datetime(df["ts"])
    df["day"] = df["ts"].dt.date
    n = df.groupby(["symbol", "day"])["ts"].transform("size")
    df = df[n >= min_bars].drop(columns="day")
    return {s: g.reset_index(drop=True) for s, g in df.groupby("symbol")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--holdout", action="store_true", help="the one final check on the last sessions")
    ap.add_argument("--slippage", type=float, help="override slippage %% per fill (sensitivity, development only)")
    ap.add_argument("--variant", choices=list(VARIANTS), default="cross")
    a = ap.parse_args()
    c = load_cfg()
    if a.holdout and a.slippage is not None:
        raise SystemExit("the holdout runs only at the registered slippage")
    mark = HOLDOUT_MARK.with_name(f"{HOLDOUT_MARK.name}_{a.variant}")
    if a.holdout and mark.exists():
        raise SystemExit(f"holdout already used ({mark.read_text().strip()}); it can't be run twice")
    slip = c["slippage_pct"] if a.slippage is None else a.slippage
    load_env()
    import psycopg
    with psycopg.connect(database_url()) as conn:
        bars = load_bars(conn, c["data"]["min_bars_per_day"])
    all_days = sorted({d for df in bars.values() for d in df["ts"].dt.date.unique()})
    d = c["data"]
    trade_days = all_days[d["warmup_sessions"]:]
    dev_days, hold_days = trade_days[:-d["holdout_sessions"]], trade_days[-d["holdout_sessions"]:]
    days = hold_days if a.holdout else dev_days
    dayset = set(days)
    cands: list[Cand] = []
    base, minutes, target_r, last_bar = VARIANTS[a.variant]
    for sym, df in bars.items():
        df = add_indicators(resample(df, minutes), c)
        sig = signals(df, c, base, last_bar)
        sig[~df["day"].isin(dayset)] = 0
        cands += simulate_stock(sym, df, sig, c, slip, target_r)
    tr = run_portfolio(cands, c)
    m = summarize(tr, c["portfolio"]["capital_inr"], days)
    m["period"] = f"{days[0]} .. {days[-1]}"
    m["stocks"] = len(bars)
    m["candidate_signals"] = len(cands)
    m["slippage_pct"] = slip
    m["variant"] = a.variant
    lk = luck.check("intraday", f"vwap_{a.variant}", luck.daily_pnl(tr, days), ideas=1 if a.holdout else None)
    m |= lk
    m["verdict"] = verdict(m) if not a.holdout else {
        "passed": m.get("expectancy_r", -1) > 0 and m.get("portfolio_return_pct", -1) > 0}
    label = f"{a.variant}_" + ("holdout" if a.holdout else f"dev_slip{slip:g}")
    out = ROOT / "logs" / "intraday" / f"{datetime.now():%Y%m%d-%H%M%S}_vwap_stocks_{label}"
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
