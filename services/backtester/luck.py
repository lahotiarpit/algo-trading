"""Luck check: could this backtest look this good just because many ideas were tried?

Probabilistic and Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2012 and 2014), on daily results.
  luck_score_one_idea_pct   confidence that the true Sharpe is above zero, had this been the only idea
  luck_score_pct            the same after allowing for every idea in config/ideas_tested.yml: the bar
                            becomes the best Sharpe that many worthless ideas would show by chance
95 or more is the usual mark for "hard to explain by luck". It is NOT the probability that the strategy
works, and it can't see look-ahead bias, missing costs or a change in the market. The spread between
ideas is taken as that of worthless, independent ones (1 / days); related ideas make the check a bit
strict, ideas nobody wrote down make it too kind. Information only: it never changes a registered verdict.
"""
from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np
import pandas as pd
import yaml

from shared.utils.settings import ROOT

IDEAS = ROOT / "config" / "ideas_tested.yml"
PASS_PCT = 95.0
MIN_DAYS = 60
YEAR = 252
_N = NormalDist()


def ideas_tested(family: str, name: str) -> int:
    known = yaml.safe_load(IDEAS.read_text())[family]
    return sum(known.values()) + (0 if name in known else 1)


def best_by_luck(ideas: int, days: int) -> float:
    """Expected best DAILY Sharpe among `ideas` worthless strategies measured over `days` days."""
    if ideas <= 1:
        return 0.0
    g = 0.5772156649
    z = (1 - g) * _N.inv_cdf(1 - 1 / ideas) + g * _N.inv_cdf(1 - 1 / (ideas * math.e))
    return max(z, 0.0) / math.sqrt(days)


def score(daily, ideas: int, t: float | None = None) -> dict:
    """daily: one result per session (returns, rupees or R), zeros included. t: a t-statistic that already
    allows for overlapping results, used instead of the plain one."""
    x = np.asarray(daily, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    sd = x.std(ddof=1) if n > 1 else 0.0
    if n < MIN_DAYS or not sd > 1e-12:
        return {"luck_note": f"too little data ({n} days)"}
    z = (x - x.mean()) / x.std()
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    sr = x.mean() / sd if t is None else t / math.sqrt(n)
    err = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr ** 2, 1e-9) / (n - 1))
    bar = best_by_luck(ideas, n)
    pct = lambda b: round(_N.cdf((sr - b) / err) * 100, 1)  # noqa: E731
    return {"luck_ideas_tested": ideas, "luck_days": n, "luck_sharpe": round(sr * math.sqrt(YEAR), 2),
            "luck_best_sharpe_by_chance": round(bar * math.sqrt(YEAR), 2),
            "luck_score_one_idea_pct": pct(0.0), "luck_score_pct": pct(bar)}


def check(family: str, name: str, daily, benchmark=None, ideas: int | None = None, t: float | None = None) -> dict:
    """benchmark: daily returns on the same dates (e.g. NIFTY). For strategies that mostly own shares, a rising
    market alone gives a good score, so the part beyond the benchmark is scored too."""
    ideas = ideas or ideas_tested(family, name)
    out = score(daily, ideas, t)
    if benchmark is not None and "luck_score_pct" in out:
        d = pd.concat([pd.Series(daily), pd.Series(benchmark)], axis=1).dropna()
        b = score(d.iloc[:, 0] - d.iloc[:, 1], ideas)
        if "luck_score_pct" in b:
            out["luck_score_vs_benchmark_pct"] = b["luck_score_pct"]
    return out


def daily_pnl(trades: pd.DataFrame, days: list) -> pd.Series:
    if trades.empty:
        return pd.Series(0.0, index=days)
    return trades.groupby("day")["net_pnl"].sum().reindex(days, fill_value=0.0)


def line(r: dict) -> str:
    if "luck_score_pct" not in r:
        return f"Luck check: {r['luck_note']}"
    s, vs = r["luck_score_pct"], r.get("luck_score_vs_benchmark_pct")
    ok = s >= PASS_PCT and (vs is None or vs >= PASS_PCT)
    text = (f"Luck check: {s:g}% after {r['luck_ideas_tested']} idea(s) tested, {r['luck_score_one_idea_pct']:g}% if it "
            f"were the only one (needs {PASS_PCT:g}%). Sharpe {r['luck_sharpe']:g}; the best of that many worthless "
            f"ideas would show about {r['luck_best_sharpe_by_chance']:g}.")
    if vs is not None:
        text += f" Beyond the benchmark: {vs:g}%."
    if r["luck_sharpe"] <= 0:
        return text + " It lost money, so there is no profit to explain."
    return text + (" Hard to explain by luck alone." if ok else " Luck is not ruled out.")
