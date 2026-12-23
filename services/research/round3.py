"""Research round 3 (config/research_round3.yml): index noise-area, last half hour, overnight, stocks in play.

    .venv/bin/python -m services.research.round3        # development period only; the holdout is never loaded
"""
from __future__ import annotations

import json
import math
from datetime import datetime

import numpy as np
import pandas as pd
import yaml

from services.backtester import luck
from shared.utils.settings import ROOT, database_url, load_env

CFG = ROOT / "config" / "research_round3.yml"


# ------------------------------------------------------------------ index: day x minute matrices
def matrices(df: pd.DataFrame, min_bars: int) -> dict[str, pd.DataFrame]:
    """df: ts (IST naive), ohlc. Returns day x minute-of-session (0 = 09:15 .. 374) frames, gaps filled forward."""
    m = (df["ts"].dt.hour * 60 + df["ts"].dt.minute) - 555
    df = df.assign(day=df["ts"].dt.date, m=m)[(m >= 0) & (m < 375)]
    df = df.drop_duplicates(["day", "m"])                   # some 2015 candles are stamped a second off the minute
    n = df.groupby("day")["m"].transform("size")
    df = df[n >= min_bars]
    out = {k: df.pivot(index="day", columns="m", values=k).reindex(columns=range(375)) for k in
           ("open", "high", "low", "close")}
    close = out["close"].ffill(axis=1)
    out["open"] = out["open"].fillna(close.shift(1, axis=1)).bfill(axis=1)
    out["high"], out["low"] = out["high"].fillna(close), out["low"].fillna(close)
    out["close"] = close.bfill(axis=1)
    return out


def noise_area(mx: dict, lookback: int = 14) -> pd.DataFrame:
    """Trades as (day, side, gross_ret). Decisions use the close of minute k-1 and fill at minute k's open."""
    o, c = mx["open"].to_numpy(), mx["close"].to_numpy()
    typ = (mx["high"].to_numpy() + mx["low"].to_numpy() + c) / 3
    avg = np.nancumsum(typ, axis=1) / np.arange(1, 376)
    move = pd.DataFrame(np.abs(c / o[:, [0]] - 1))
    sigma = move.shift(1).rolling(lookback, min_periods=lookback).mean().to_numpy()
    rows = []
    for d in range(1, len(o)):
        if np.isnan(sigma[d, 29]):
            continue
        hi, lo = max(o[d, 0], c[d - 1, -1]), min(o[d, 0], c[d - 1, -1])
        side, entry = 0, 0.0
        for k in range(30, 331, 30):                       # 09:45 .. 14:45
            p = c[d, k - 1]
            up, dn = hi * (1 + sigma[d, k - 1]), lo * (1 - sigma[d, k - 1])
            a = avg[d, k - 1]
            if (side > 0 and p < max(up, a)) or (side < 0 and p > min(dn, a)):
                rows.append((mx["open"].index[d], side, side * (o[d, k] / entry - 1)))
                side = 0
            if side == 0:
                side = 1 if (p > up and p >= a) else -1 if (p < dn and p <= a) else 0
                entry = o[d, k]
        if side:
            rows.append((mx["open"].index[d], side, side * (o[d, 360] / entry - 1)))   # 15:15
    return pd.DataFrame(rows, columns=["day", "side", "gross"])


def last_half_hour(mx: dict) -> pd.DataFrame:
    o, c = mx["open"], mx["close"]
    side = np.sign(c[339] / c[374].shift(1) - 1)            # 14:54 close vs previous close
    t = pd.DataFrame({"day": o.index, "side": side.to_numpy(), "gross": (side * (o[370] / o[340] - 1)).to_numpy()})
    return t[t["side"].abs() == 1].reset_index(drop=True)


def overnight(mx: dict, carry_pct: float) -> pd.DataFrame:
    o = mx["open"]
    idx = pd.to_datetime(pd.Series(o.index))
    nights = idx.diff().dt.days.to_numpy()
    g = (o[5] / o[370].shift(1) - 1).to_numpy() - nights * carry_pct / 100
    return pd.DataFrame({"day": o.index, "side": 1, "gross": g}).dropna().reset_index(drop=True)


def judge_index(t: pd.DataFrame, cost: float, slip: float) -> dict:
    def daily(s):
        return t.assign(net=t["gross"] - cost - 2 * s).groupby("day")["net"].sum()
    x, x2 = daily(slip), daily(2 * slip)
    h = len(x) // 2
    yr = x.groupby(pd.to_datetime(pd.Series(x.index, index=x.index)).dt.year).sum() * 100
    eq = (1 + x).cumprod()
    r = {"trades": len(t), "days": len(x), "gross_bps": t["gross"].mean() * 1e4,
         "net_bps": (t["gross"].mean() - cost - 2 * slip) * 1e4, "win_pct": float((t["gross"] > cost + 2 * slip).mean() * 100),
         "t": x.mean() / (x.std(ddof=1) / math.sqrt(len(x))), "half1_bps_day": x.iloc[:h].mean() * 1e4,
         "half2_bps_day": x.iloc[h:].mean() * 1e4, "net2x_bps_day": x2.mean() * 1e4,
         "net_total_pct_1x": float((eq.iloc[-1] - 1) * 100), "max_dd_pct": float((eq / eq.cummax() - 1).min() * 100),
         "years_pct": {int(k): round(float(v), 1) for k, v in yr.items()}}
    ys = list(yr)
    r["luck"] = x
    r["checks"] = {"net>0": r["net_bps"] > 0, "t>=2.7": r["t"] >= 2.7, "halves": min(r["half1_bps_day"], r["half2_bps_day"]) > 0,
                   "years>=60%": np.mean([y > 0 for y in ys]) >= 0.6, "last3y": sum(ys[-3:]) > 0, "2x slip": r["net2x_bps_day"] > 0}
    return r


# ------------------------------------------------------------------ stocks in play
def in_play_day(bars: pd.DataFrame, side: int, slip: float, min_stop: float = 0.005) -> tuple | None:
    """bars: one stock, one day, from the 09:15 bar. Returns (entry, stop, exit, reason) or None if never triggered."""
    o, h, l, c = (bars[k].to_numpy() for k in ("open", "high", "low", "close"))
    hh = bars["hhmm"].to_numpy()
    trig, other = (h[0], l[0]) if side > 0 else (l[0], h[0])
    entry = stop = None
    for k in range(1, len(o)):
        if hh[k] >= "15:15":
            return None if entry is None else (entry, stop, o[k] * (1 - slip * side), "SQUARE_OFF")
        fresh = False
        if entry is None:
            if hh[k] > "14:45":
                return None
            if not (h[k] >= trig if side > 0 else l[k] <= trig):
                continue
            raw = max(o[k], trig) if side > 0 else min(o[k], trig)
            entry, fresh = raw * (1 + slip * side), True
            stop = entry - side * max((entry - other) * side, min_stop * entry)
        if (l[k] <= stop) if side > 0 else (h[k] >= stop):          # entry bar included: pessimistic
            raw = stop if fresh else (min(o[k], stop) if side > 0 else max(o[k], stop))
            return entry, stop, raw * (1 - slip * side), "STOP"
    return None if entry is None else (entry, stop, c[-1] * (1 - slip * side), "SQUARE_OFF")


def stocks_in_play(conn, slip: float, top: int = 20) -> tuple[pd.DataFrame, list]:
    from services.intraday import vwap_stocks as vs
    from services.options.equity_paper import fees
    c = vs.load_cfg()
    bars = vs.load_bars(conn, c["data"]["min_bars_per_day"])
    all_days = sorted({d for df in bars.values() for d in df["ts"].dt.date.unique()})
    d = c["data"]
    dev = [x for x in all_days[d["warmup_sessions"]:-d["holdout_sessions"]] if x <= DEV_END]
    first, groups = [], {}
    for s, df in bars.items():
        df = df.assign(day=df["ts"].dt.date, hhmm=df["ts"].dt.strftime("%H:%M"))
        f = df[df["hhmm"] == "09:15"].copy()
        f["rv"] = f["volume"] / f["volume"].shift(1).rolling(20, min_periods=20).mean()
        first.append(f.assign(sym=s))
        groups[s] = dict(list(df.groupby("day")))
    f = pd.concat(first)
    f = f[f["day"].isin(set(dev)) & (f["rv"] >= 1)]
    f = f[f.groupby("day")["rv"].rank(ascending=False, method="first") <= top]
    rows = []
    for r in f.itertuples():
        side = 1 if r.close > r.open else -1 if r.close < r.open else 0
        res = in_play_day(groups[r.sym][r.day], side, slip) if side else None
        if res is None:
            continue
        entry, stop, px, why = res
        risk = abs(entry - stop)
        q = max(1, int(min(1000 / risk, 200000 / entry)))
        g = (px - entry) * side * q
        fee = float(fees(entry * q, px * q, True))
        rows.append((r.day, r.sym, side, why, g / (risk * q), (g - fee) / (risk * q), g - fee))
    return pd.DataFrame(rows, columns=["day", "sym", "side", "why", "grossR", "netR", "pnl"]), dev


DEV_END = datetime(2026, 9, 22).date()                       # last development session used by earlier intraday tests


def judge_stocks(t: pd.DataFrame, t2: pd.DataFrame, dev: list) -> dict:
    x = t.groupby("day")["netR"].sum().reindex(dev, fill_value=0.0)
    h = len(x) // 2
    r = {"trades": len(t), "per_day": len(t) / len(dev), "grossR": t.grossR.mean(), "netR": t.netR.mean(),
         "win_pct": float((t.netR > 0).mean() * 100), "stop_pct": float((t.why == "STOP").mean() * 100),
         "t": x.mean() / (x.std(ddof=1) / math.sqrt(len(x))), "half1": x.iloc[:h].mean(), "half2": x.iloc[h:].mean(),
         "netR_2x_slip": t2.netR.mean(), "net_inr": float(t.pnl.sum()),
         "long_netR": t[t.side > 0].netR.mean(), "short_netR": t[t.side < 0].netR.mean()}
    r["luck"] = x
    r["checks"] = {"net>0": r["netR"] > 0, "t>=2.7": r["t"] >= 2.7, "halves": min(r["half1"], r["half2"]) > 0,
                   "2x slip": r["netR_2x_slip"] > 0}
    return r


def main() -> int:
    import psycopg
    cfg = yaml.safe_load(CFG.read_text())
    ic, idc = cfg["index_costs"], cfg["index_data"]
    cost = (ic["stt_sell_pct"] + ic["other_round_trip_pct"]) / 100
    load_env()
    out = {}
    with psycopg.connect(database_url()) as conn:
        for sym in idc["symbols"]:
            rows = conn.execute("""SELECT (c.ts AT TIME ZONE 'Asia/Kolkata'), c.open, c.high, c.low, c.close
                FROM candle_1m c JOIN instrument i USING (instrument_token) WHERE i.tradingsymbol = %s
                AND i.segment = 'INDICES' AND (c.ts AT TIME ZONE 'Asia/Kolkata')::date < %s ORDER BY 1""",
                                (sym, idc["holdout_from"])).fetchall()
            df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"])
            df[["open", "high", "low", "close"]] = df[["open", "high", "low", "close"]].astype(float)
            mx = matrices(df, idc["min_bars_per_day"])
            slip = ic["slippage_per_side_pct"][sym] / 100
            for name, t in (("N1_noise_area", noise_area(mx)), ("N2_last_half_hour", last_half_hour(mx)),
                            ("N3_overnight", overnight(mx, ic["carry_pct_per_calendar_day"]))):
                out[f"{name} {sym}"] = judge_index(t, cost, slip)
        t, dev = stocks_in_play(conn, 0.0003)
        t2, _ = stocks_in_play(conn, 0.0006)
        out["N4_stocks_in_play"] = judge_stocks(t, t2, dev)
    for k, r in out.items():
        r["passed"] = bool(all(r["checks"].values()))
        lk = luck.check("intraday", k.split(" ")[0], r.pop("luck"))
        r |= lk
        print("\n==", k, "PASS" if r["passed"] else "FAIL")
        for a, b in r.items():
            print("  ", a, round(b, 3) if isinstance(b, (float, np.floating)) else b)
        print("  ", luck.line(lk))
    d = ROOT / "logs" / "research" / f"{datetime.now():%Y%m%d-%H%M%S}_round3"
    d.mkdir(parents=True)
    (d / "metrics.json").write_text(json.dumps(out, indent=2, default=lambda v: v.item() if hasattr(v, "item") else str(v)))
    print("->", d)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
