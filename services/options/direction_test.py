"""Options direction test (rules and pass mark: config/research_options1.yml).

    .venv/bin/python -m services.options.direction_test
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import yaml

from services.backtester import luck
from shared.utils.settings import ROOT, database_url, load_env

HOLD, VOL_WINDOW, MIN_SIGNALS = 21, 60, 5
_erf = np.vectorize(math.erf, otypes=[float])


def ncdf(x):
    return 0.5 * (1 + _erf(x / math.sqrt(2)))


def atm_premium(vol, rate: float, sessions: int = HOLD):
    """Black-Scholes (call, put) for strike = spot, as a fraction of spot."""
    t = sessions / 252
    s = vol * math.sqrt(t)
    d1 = (rate * t + s * s / 2) / s
    call = ncdf(d1) - math.exp(-rate * t) * ncdf(d1 - s)
    return call, call - 1 + math.exp(-rate * t)


def signals(C: pd.DataFrame, bench: pd.Series) -> tuple[pd.DataFrame, pd.DataFrame]:
    s50, s150, s200 = (C.rolling(n, min_periods=n).mean() for n in (50, 150, 200))
    rel = (C / C.shift(126) - 1).sub(bench / bench.shift(126) - 1, axis=0)
    return ((C > s50) & (s50 > s150) & (s150 > s200) & (rel > 0),
            (C < s50) & (s50 < s150) & (s150 < s200) & (rel < 0))


def newey_west_t(x: np.ndarray, lags: int = HOLD) -> float:
    e = x - x.mean()
    n = len(e)
    v = e @ e / n + 2 * sum((1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / n for k in range(1, lags + 1))
    return float(x.mean() / math.sqrt(v / n))


def option_returns(C: pd.DataFrame, rate: float, markup: float, cost_pct: float) -> dict[str, pd.DataFrame]:
    """Return on premium for every stock and signal day: decided at day t's close, bought at t+1's close."""
    vol = np.log(C / C.shift(1)).rolling(VOL_WINDOW, min_periods=VOL_WINDOW).std() * math.sqrt(252) * markup
    vol = vol.where(vol > 0.05)                                  # not trading: no meaningful option
    call, put = (pd.DataFrame(x, index=C.index, columns=C.columns) for x in atm_premium(vol.to_numpy(), rate))
    move = C.shift(-1 - HOLD) / C.shift(-1) - 1
    cost = 1 + cost_pct / 100
    return {"call": move.clip(lower=0) / (call * cost) - 1, "put": (-move).clip(lower=0) / (put * cost) - 1}


def summarise(R: pd.DataFrame, pick: pd.DataFrame) -> dict:
    x = R.where(pick)
    daily = x.mean(axis=1)[x.count(axis=1) >= MIN_SIGNALS].dropna()
    v = x.to_numpy()
    v = v[~np.isnan(v)]
    h = len(daily) // 2
    t = newey_west_t(daily.to_numpy())                    # allows for the overlapping 21-day holds
    lk = luck.check("options", "direction_calls_and_puts", daily, t=t)
    return {"trades": len(v), "days": len(daily), "mean%": daily.mean() * 100, "t": t,
            "luck%": lk.get("luck_score_pct", float("nan")),
            "half1%": daily.iloc[:h].mean() * 100, "half2%": daily.iloc[h:].mean() * 100, "profit%": (v > 0).mean() * 100,
            "from": daily.index[0].date(), "to": daily.index[-1].date()}


def clean(C: pd.DataFrame) -> pd.DataFrame:
    """Drop special sessions where few stocks traded (each would blank the 200-day average for 200
    sessions), and stocks whose prices repeatedly jump over 35% in a day (corrupted series)."""
    n = C.count(axis=1)
    C = C[n >= 0.8 * n.rolling(41, center=True, min_periods=1).median()]
    return C.loc[:, ((C / C.shift(1) - 1).abs() > 0.35).sum() < 5]


def load(conn, market: str):
    if market == "us":
        sql = """SELECT k.ts, k.symbol AS s, k.close::float AS c FROM us_candle_1d k JOIN us_symbol u USING (symbol)
                 WHERE u.universes && ARRAY['NASDAQ100', 'SP100'] OR k.symbol = 'SPY'"""
        bench_name = "SPY"
    else:
        sql = """SELECT k.ts, i.tradingsymbol AS s, k.close::float AS c FROM candle_1d k JOIN instrument i USING (instrument_token)
                 WHERE i.tradingsymbol = 'NIFTY 50' OR k.instrument_token IN
                   (SELECT instrument_token FROM universe_member WHERE universe = 'LIQUID200')"""
        bench_name = "NIFTY 50"
    with conn.cursor() as cur:
        cur.execute(sql)
        df = pd.DataFrame(cur.fetchall(), columns=["ts", "s", "c"])
        df["ts"] = pd.to_datetime(df["ts"])
        C = df.pivot_table(index="ts", columns="s", values="c").sort_index()
        bench = C.pop(bench_name).dropna()
        C = clean(C.reindex(bench.index))
        member = pd.DataFrame(True, index=C.index, columns=C.columns)
        if market == "india":
            member[:] = False
            cur.execute("""SELECT i.tradingsymbol, u.valid_from, u.valid_to FROM universe_member u JOIN instrument i
                           USING (instrument_token) WHERE u.universe = 'LIQUID200'""")
            for s, a, b in cur.fetchall():
                if s in member:
                    end = pd.Timestamp(b) - pd.Timedelta(days=1) if b else C.index[-1]
                    member.loc[pd.Timestamp(a):end, s] = True
    return C, bench, member


def main() -> int:
    import psycopg  # noqa: PLC0415
    load_env()
    cfg = yaml.safe_load((ROOT / "config" / "research_options1.yml").read_text())
    p = cfg["premium"]
    rows = []
    with psycopg.connect(database_url()) as conn:
        for market in ("india", "us"):
            C, bench, member = load(conn, market)
            up, down = signals(C, bench)
            ready = member & C.rolling(200, min_periods=200).mean().notna()
            # The last option bought must also EXPIRE before the holdout starts.
            stop = C.index.searchsorted(C.index[-1] - pd.DateOffset(months=cfg["holdout_months"])) - HOLD - 2
            for markup in (p["iv_markup"], *p["also_report"]):
                R = {k: v.iloc[:stop] for k, v in option_returns(C, cfg["rates"][market], markup, p["cost_pct_of_premium"]).items()}
                for side, sig in (("call", up), ("put", down)):
                    for name, pick in (("rule", sig & ready), ("all stocks", ready)):
                        rows.append({"market": market, "iv": markup, "side": side, "stocks": name} | summarise(R[side], pick.iloc[:stop]))
    out = pd.DataFrame(rows)
    print(out.round(2).to_string(index=False))
    print()
    for (m, s), g in out[out.iv == p["iv_markup"]].groupby(["market", "side"]):
        r, a = g[g.stocks == "rule"].iloc[0], g[g.stocks == "all stocks"].iloc[0]
        checks = {"mean > 0": r["mean%"] > 0, "t >= 2": r["t"] >= 2, "both halves > 0": min(r["half1%"], r["half2%"]) > 0,
                  "beats all stocks": r["mean%"] > a["mean%"]}
        print(f"{m} {s}: {'PASS' if all(checks.values()) else 'FAIL'}  failed: {[k for k, v in checks.items() if not v]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
