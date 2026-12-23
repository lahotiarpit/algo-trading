"""Rebalancing portfolio backtester and pre-registered strategy research (config/research.yml).

Timing (no look-ahead): on each rebalance day i, targets are computed from data up to and
including session i-1's close; orders fill at session i's OPEN with slippage + full costs.
Point-in-time universe membership on i-1 decides eligibility; leaving the universe means
selling at the next rebalance. Holdings that stop trading for ``GAP_EXIT_SESSIONS`` sessions
are exited at their last close minus ``GAP_EXIT_HAIRCUT`` (conservative).

    .venv/bin/python -m services.research.rebalance                 # latest round's config
    .venv/bin/python -m services.research.rebalance --config config/research_round1.yml
    .venv/bin/python -m services.research.rebalance --only H5_momentum_regime_voltarget --no-mlflow
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from services.backtester import luck
from services.backtester import metrics as met
from services.backtester.costs import CostModel
from services.backtester.data import Panel, load_panel
from services.backtester.run import folds
from services.universe.liquid import load_periods, membership_mask, rebalance_dates
from shared.utils.settings import ROOT

GAP_EXIT_SESSIONS = 10
GAP_EXIT_HAIRCUT = 0.05


# ---------------------------------------------------------------------------
# Data frames shared by all strategies
# ---------------------------------------------------------------------------
@dataclass
class Frames:
    dates: pd.DatetimeIndex
    O: pd.DataFrame
    C: pd.DataFrame
    Cf: pd.DataFrame           # forward-filled close (for marking)
    member: pd.DataFrame       # bool: universe member on that session
    value20: pd.DataFrame      # average traded value of the PREVIOUS 20 sessions
    history: pd.DataFrame      # number of bars so far
    bench: pd.Series
    bench_sma200: pd.Series
    names: dict
    R: pd.DataFrame | None = None  # daily returns (close-to-close, gaps up to 5 sessions bridged)

    @classmethod
    def build(cls, panel: Panel, member: pd.DataFrame) -> "Frames":
        cal = panel.calendar
        toks = panel.stocks
        f = lambda col: pd.DataFrame({t: panel.bars[t][col] for t in toks}).reindex(cal)  # noqa: E731
        O, C, V = f("open"), f("close"), f("volume")
        bench = panel.bars[panel.bench_token]["close"].reindex(cal)
        return cls(cal, O, C, C.ffill(), member.reindex(index=cal, columns=toks).fillna(False).astype(bool),
                   (C * V).shift(1).rolling(20, min_periods=15).mean(), C.notna().cumsum(),
                   bench, bench.rolling(200, min_periods=200).mean(), panel.names,
                   C.ffill(limit=5).pct_change(fill_method=None))


def score_frame(fr: Frames, rule: str, lookback: int, skip: int) -> pd.DataFrame:
    """Higher = more attractive. Row d uses only closes up to and including d."""
    px = fr.C.ffill(limit=5)
    rets = px.pct_change(fill_method=None)
    if rule == "equal_weight":
        return pd.DataFrame(1.0, index=fr.C.index, columns=fr.C.columns)
    mom = px.shift(skip) / px.shift(skip + lookback) - 1
    vol = rets.rolling(lookback, min_periods=int(lookback * 0.8)).std() * math.sqrt(252)
    if rule == "momentum":
        return mom
    if rule == "vol_adjusted_momentum":
        return mom / vol.replace(0, np.nan)
    if rule == "low_volatility":
        return -vol
    raise ValueError(f"unknown rule {rule}")


def blend_scorer(fr: Frames, lookback: int, skip: int):
    """Percentile(momentum) + percentile(low volatility), ranked among the day's ELIGIBLE stocks."""
    mom = score_frame(fr, "momentum", lookback, skip)
    lowvol = score_frame(fr, "low_volatility", lookback, skip)

    def scorer(d: int, eligible: pd.Series) -> pd.Series:
        m, v = mom.iloc[d][eligible], lowvol.iloc[d][eligible]
        ok = m.notna() & v.notna()
        return m[ok].rank(pct=True) + v[ok].rank(pct=True)
    return scorer


def select(scores: pd.Series, held: set, top_n: int | None, keep_rank: int | None) -> list:
    """Top-N with a holding buffer; ``top_n=None`` takes everything eligible."""
    s = scores.dropna().sort_values(ascending=False)
    if top_n is None:
        return list(s.index)
    rank = pd.Series(np.arange(1, len(s) + 1), index=s.index)
    keep = [t for t in held if t in rank.index and rank[t] <= (keep_rank or top_n)]
    out = sorted(keep, key=lambda t: rank[t])[:top_n]
    for t in s.index:
        if len(out) >= top_n:
            break
        if t not in out:
            out.append(t)
    return out


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
@dataclass
class Params:
    rule: str
    top_n: int | None = None
    lookback: int = 252
    skip: int = 21
    keep_rank_multiple: float = 2.0
    regime_filter: bool = False
    min_history_days: int = 273
    target_vol: float | None = None   # annualised; scales total exposure down when the basket is volatile
    vol_window: int = 63
    resize_band: float = 0.25         # with a vol target, resize holdings only when this far off target


def run_backtest(fr: Frames, scores: pd.DataFrame, p: Params, costs: CostModel, capital: float,
                 start, end) -> dict:
    idx = {d: i for i, d in enumerate(fr.dates)}
    days = fr.dates[(fr.dates >= pd.Timestamp(start)) & (fr.dates <= pd.Timestamp(end))]
    rebal = set(rebalance_dates(fr.dates, days[0])) if len(days) else set()
    col = {t: j for j, t in enumerate(fr.C.columns)}
    Ov, Cv, Cfv = fr.O.values, fr.C.values, fr.Cf.values
    cash = float(capital)
    pos: dict = {}          # token -> dict(qty, cost, entry_date, gap)
    trades, equity, exposure = [], {}, {}
    pending_sells: set = set()
    keep_rank = int(p.top_n * p.keep_rank_multiple) if p.top_n else None
    scorer = scores if callable(scores) else (lambda d, elig: scores.iloc[d][elig])

    def sell(t, price, date, reason):
        nonlocal cash
        h = pos.pop(t)
        px = costs.slipped("SELL", price)
        ch = costs.charges("SELL", h["qty"], px)
        cash += h["qty"] * px - ch
        net = h["qty"] * px - ch - h["cost"]
        trades.append({"token": t, "symbol": fr.names.get(t, t), "entry_date": h["entry_date"], "exit_date": date,
                       "qty": h["qty"], "entry_price": h["cost"] / h["qty"], "exit_price": px,
                       "net_pnl": net, "costs": h["charges"] + ch, "return_pct": net / h["cost"] * 100,
                       "r_multiple": None, "bars_held": idx[date] - idx[h["entry_date"]], "exit_reason": reason})

    def trim(t, qty, price, date):
        """Sell part of a holding; books a trade row for the part sold."""
        nonlocal cash
        h = pos[t]
        frac = qty / h["qty"]
        px = costs.slipped("SELL", price)
        ch = costs.charges("SELL", qty, px)
        cash += qty * px - ch
        cost_part, ch_part = h["cost"] * frac, h["charges"] * frac
        net = qty * px - ch - cost_part
        trades.append({"token": t, "symbol": fr.names.get(t, t), "entry_date": h["entry_date"], "exit_date": date,
                       "qty": qty, "entry_price": cost_part / qty, "exit_price": px, "net_pnl": net,
                       "costs": ch_part + ch, "return_pct": net / cost_part * 100, "r_multiple": None,
                       "bars_held": idx[date] - idx[h["entry_date"]], "exit_reason": "VOL_TARGET_TRIM"})
        h["qty"] -= qty
        h["cost"] -= cost_part
        h["charges"] -= ch_part

    def buy(t, value, o, d, date):
        nonlocal cash
        px = costs.slipped("BUY", o)
        qty = math.floor(min(value, cash) / (px * 1.002))
        adv = fr.value20.iat[d, col[t]]
        if pd.notna(adv):
            held = pos[t]["qty"] * px if t in pos else 0.0
            qty = min(qty, math.floor(max(0.0, adv * costs.max_adv_participation_pct / 100 - held) / px))
        if qty <= 0:
            return
        ch = costs.charges("BUY", qty, px)
        cash -= qty * px + ch
        if t in pos:
            pos[t]["qty"] += qty
            pos[t]["cost"] += qty * px + ch
            pos[t]["charges"] += ch
        else:
            pos[t] = {"qty": qty, "cost": qty * px + ch, "charges": ch, "entry_date": date, "gap": 0}

    Rv = fr.R.values if fr.R is not None else None
    exposure_log = {}

    for date in days:
        i = idx[date]
        # 1) retry sells that couldn't execute (no bar on the rebalance day)
        for t in list(pending_sells):
            o = Ov[i, col[t]]
            if t in pos and not np.isnan(o):
                sell(t, o, date, "REBALANCE")
                pending_sells.discard(t)
        # 2) rebalance at the open, decided on the previous close
        if date in rebal and i > 0:
            d = i - 1
            eligible = (fr.member.iloc[d] & fr.C.iloc[d].notna() & (fr.history.iloc[d] >= p.min_history_days)
                        & (fr.value20.iloc[d] > 0))
            risk_on = (not p.regime_filter) or (pd.notna(fr.bench_sma200.iloc[d])
                                                and fr.bench.iloc[d] >= fr.bench_sma200.iloc[d])
            target = select(scorer(d, eligible), set(pos), p.top_n, keep_rank) if risk_on else []
            tset = set(target)
            for t in list(pos):
                if t not in tset:
                    o = Ov[i, col[t]]
                    if np.isnan(o):
                        pending_sells.add(t)
                    else:
                        sell(t, o, date, "REBALANCE" if risk_on else "REGIME_OFF")
            if target:
                eq_open = cash + sum(h["qty"] * (Ov[i, col[t]] if not np.isnan(Ov[i, col[t]]) else Cfv[d, col[t]])
                                     for t, h in pos.items())
                scale = 1.0
                if p.target_vol and Rv is not None and d >= p.vol_window:
                    cols = [col[t] for t in target]
                    basket = np.nanmean(Rv[d - p.vol_window + 1: d + 1][:, cols], axis=1)
                    est = float(np.nanstd(basket, ddof=1) * math.sqrt(252)) if np.isfinite(basket).sum() > 20 else 0.0
                    if est > 0:
                        scale = min(1.0, p.target_vol / est)
                if p.target_vol:
                    exposure_log[date] = scale
                alloc = eq_open * scale / len(target)
                if p.target_vol:
                    # Resize kept holdings toward the (vol-scaled) target, outside a tolerance band.
                    for t in [t for t in target if t in pos]:
                        o = Ov[i, col[t]]
                        if np.isnan(o):
                            continue
                        value = pos[t]["qty"] * o
                        if value > alloc * (1 + p.resize_band):
                            q = math.floor((value - alloc) / o)
                            if 0 < q < pos[t]["qty"]:
                                trim(t, q, o, date)
                        elif value < alloc * (1 - p.resize_band):
                            buy(t, alloc - value, o, d, date)
                for t in target:
                    if t in pos:
                        continue  # without a vol target, kept holdings drift (limits turnover)
                    o = Ov[i, col[t]]
                    if not np.isnan(o):
                        buy(t, alloc, o, d, date)
        # 3) data-gap exits and mark to market
        for t in list(pos):
            if np.isnan(Cv[i, col[t]]):
                pos[t]["gap"] += 1
                if pos[t]["gap"] >= GAP_EXIT_SESSIONS:
                    sell(t, Cfv[i, col[t]] * (1 - GAP_EXIT_HAIRCUT), date, "DATA_GAP_EXIT")
            else:
                pos[t]["gap"] = 0
        mv = sum(h["qty"] * Cfv[i, col[t]] for t, h in pos.items())
        equity[date] = cash + mv
        exposure[date] = mv / (cash + mv) if cash + mv else 0.0
    if len(days):
        last = days[-1]
        for t in list(pos):
            sell(t, Cfv[idx[last], col[t]], last, "END_OF_TEST")
        equity[last] = cash
    eq = pd.Series(equity, dtype=float)
    tr = pd.DataFrame(trades)
    m = met.compute(eq, tr, pd.Series(exposure, dtype=float), fr.bench)
    if exposure_log:
        m["avg_vol_target_scale"] = round(float(np.mean(list(exposure_log.values()))), 4)
    return {"equity": eq, "trades": tr, "metrics": m}


# ---------------------------------------------------------------------------
# Walk-forward over the pre-registered grid
# ---------------------------------------------------------------------------
def yearly_returns(eq: pd.Series) -> dict:
    y = eq.groupby(eq.index.year).agg(["first", "last"])
    prev = None
    out = {}
    for yr, row in y.iterrows():
        base = prev if prev is not None else row["first"]
        out[int(yr)] = round((row["last"] / base - 1) * 100, 2)
        prev = row["last"]
    return out


def combos_for(hyp: dict) -> list[dict]:
    grid = hyp.get("grid") or {}
    keys = list(grid)
    return [dict(zip(keys, v)) for v in itertools.product(*(grid[k] for k in keys))] or [{}]


def make_params(hyp: dict, combo: dict, common: dict) -> Params:
    return Params(rule=hyp["rule"], top_n=combo.get("top_n"), lookback=combo.get("lookback", 252),
                  skip=common["skip_days"], keep_rank_multiple=common["keep_rank_multiple"],
                  regime_filter=bool(hyp.get("regime_filter", False)),
                  min_history_days=common["min_history_days"],
                  target_vol=hyp.get("target_vol"), vol_window=common.get("vol_window", 63),
                  resize_band=common.get("resize_band", 0.25))


def get_scorer(fr: Frames, p: Params, cache: dict):
    key = (p.rule, p.lookback, p.skip)
    if key not in cache:
        cache[key] = (blend_scorer(fr, p.lookback, p.skip) if p.rule == "momentum_lowvol_blend"
                      else score_frame(fr, p.rule, p.lookback, p.skip))
    return cache[key]


def choose_on_train(fr: Frames, hyp: dict, common: dict, costs: CostModel, capital: float,
                    tr_s, tr_e, cache: dict, select_by: str) -> tuple[dict, Params, float]:
    """Same selection rule everywhere: best ``select_by`` over the training window."""
    best, best_val = None, -float("inf")
    for combo in combos_for(hyp):
        p = make_params(hyp, combo, common)
        m = run_backtest(fr, get_scorer(fr, p, cache), p, costs, capital, tr_s, tr_e)["metrics"]
        val = m.get(select_by, -float("inf"))
        if isinstance(val, float) and val > best_val:
            best, best_val = (combo, p), val
    return best[0], best[1], best_val


def walk_forward(fr: Frames, hyp: dict, common: dict, wf: dict, costs: CostModel, capital: float,
                 start, end, score_cache: dict) -> dict:
    combos = combos_for(hyp)
    rows, parts, trade_parts = [], [], []
    for n, (tr_s, tr_e, te_s, te_e) in enumerate(folds(pd.Timestamp(start), pd.Timestamp(end),
                                                       wf["train_years"], wf["test_years"]), 1):
        combo, p, best_val = choose_on_train(fr, hyp, common, costs, capital, tr_s, tr_e, score_cache,
                                             wf["select_by"])
        res = run_backtest(fr, get_scorer(fr, p, score_cache), p, costs, capital, te_s, te_e)
        m = res["metrics"]
        rows.append({"fold": n, "test_start": te_s.date(), "test_end": te_e.date(), **combo,
                     "train_sharpe": round(best_val, 3), "test_return_pct": m.get("total_return_pct"),
                     "test_sharpe": m.get("sharpe"), "test_max_dd_pct": m.get("max_drawdown_pct"),
                     "test_trades": m.get("trade_count")})
        parts.append(res["equity"].pct_change().fillna(0.0))
        if len(res["trades"]):
            trade_parts.append(res["trades"].assign(fold=n))
    rets = pd.concat(parts)
    rets = rets[~rets.index.duplicated()]
    eq = capital * (1 + rets).cumprod()
    trades = pd.concat(trade_parts, ignore_index=True) if trade_parts else pd.DataFrame()
    m = met.compute(eq, trades, None, fr.bench)
    return {"folds": pd.DataFrame(rows), "equity": eq, "trades": trades, "metrics": m,
            "years": yearly_returns(eq), "variants_tested": len(combos)}


def holdout_window(calendar: pd.DatetimeIndex, holdout_months: int, end) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Same start as everywhere else (last session minus holdout_months); explicit end."""
    start = (calendar[-1] - pd.DateOffset(months=int(holdout_months))).normalize()
    return start, pd.Timestamp(end)


def judge_holdout(m: dict, base: dict, crit: dict) -> dict:
    checks = {
        "sharpe_at_least_equal_weight": m.get("sharpe", 0) >= base.get("sharpe", 0),
        "max_drawdown_no_worse_than_equal_weight": m.get("max_drawdown_pct", -100) >= base.get("max_drawdown_pct", -100),
        "cagr_within_margin_of_equal_weight":
            m.get("cagr_pct", -100) >= base.get("cagr_pct", 0) - crit["cagr_not_below_equal_weight_by_more_than_pct"],
    }
    return {"passed": all(checks.values()), **checks}


def holdout_already_run(experiment: str, hypothesis: str) -> list[str]:
    """Run ids of previous holdout evaluations of this hypothesis (MLflow is the record)."""
    import mlflow  # noqa: PLC0415
    exp = mlflow.MlflowClient().get_experiment_by_name(experiment)
    if exp is None:
        return []
    runs = mlflow.MlflowClient().search_runs(
        [exp.experiment_id], filter_string=f"tags.mode = 'holdout' and tags.hypothesis = '{hypothesis}'")
    return [r.info.run_id for r in runs]


def judge(m: dict, base: dict, folds_df: pd.DataFrame, crit: dict) -> dict:
    checks = {
        "sharpe_beats_equal_weight": m.get("sharpe", 0) - base.get("sharpe", 0) >= crit["beat_equal_weight_sharpe_by"],
        "cagr_beats_equal_weight": m.get("cagr_pct", 0) - base.get("cagr_pct", 0) >= crit["min_cagr_over_equal_weight_pct"],
        "drawdown_acceptable": m.get("max_drawdown_pct", -100) >= crit["max_drawdown_pct_no_worse_than"],
        "enough_positive_years": int((folds_df["test_return_pct"] > 0).sum()) >= crit["positive_test_years_min"],
    }
    return {"passed": all(checks.values()), **checks}


def main() -> int:
    ap = argparse.ArgumentParser(description="Pre-registered strategy research (walk-forward)")
    ap.add_argument("--only", nargs="+", help="hypothesis names to run (H0 always included)")
    ap.add_argument("--no-mlflow", action="store_true")
    ap.add_argument("--config", help="research round config (default: highest config/research_round*.yml)")
    ap.add_argument("--holdout", action="store_true", help="one-time holdout check of the config's `holdout` hypothesis")
    ap.add_argument("--selection-is-final", action="store_true", help="required with --holdout")
    args = ap.parse_args()
    path = Path(args.config) if args.config else sorted(
        (q for q in (ROOT / "config").glob("research_round*.yml") if "walk_forward" in yaml.safe_load(q.read_text())),
        key=lambda q: int(q.stem.split("round")[-1]))[-1]           # round 3 has its own runner (round3.py)
    cfg = yaml.safe_load(path.read_text())
    print(f"Config: {path.name}")

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    with psycopg.connect(database_url(), autocommit=True) as conn:
        periods = load_periods(conn, cfg["universe"])
        panel = load_panel(conn, tokens=periods["token"].unique().tolist())
    member = membership_mask(periods, panel.calendar, panel.stocks)
    fr = Frames.build(panel, member)
    costs = CostModel.from_yaml()
    end = (panel.calendar[-1] - pd.DateOffset(months=int(cfg["holdout_months"]))).normalize() - pd.Timedelta(days=1)
    print(f"Round {cfg['round']}: {len(panel.stocks)} stocks ever in {cfg['universe']}; "
          f"research window {cfg['start']} .. {end.date()} (holdout after this is untouched)")

    if args.holdout:
        return run_holdout(cfg, fr, costs, panel, args)

    names = list(cfg["hypotheses"])
    if args.only:
        names = [n for n in names if n.startswith(("H0", "REF_")) or n in args.only]
    cache, results = {}, {}
    for name in names:
        hyp = cfg["hypotheses"][name]
        print(f"\n== {name} ({hyp['rule']}{', regime filter' if hyp.get('regime_filter') else ''}): "
              f"{max(1, math.prod(len(v) for v in (hyp.get('grid') or {}).values()))} variants")
        r = walk_forward(fr, hyp, cfg["common"], cfg["walk_forward"], costs, cfg["initial_capital_inr"],
                         cfg["start"], end, cache)
        results[name] = r
        print(r["folds"].to_string(index=False))

    base = results[names[0]]["metrics"]
    ew = results[names[0]]["equity"].pct_change()
    lucks = {n: luck.check("swing", n, r["equity"].pct_change(), ew) for n, r in results.items()
             if not n.startswith(("H0", "REF_"))}
    for n, lk in lucks.items():
        results[n]["metrics"] |= lk
    print("\n=== Stitched out-of-sample results (" + ", ".join(str(y) for y in results[names[0]]["years"]) + ")")
    hdr = f"{'Hypothesis':<26}{'CAGR%':>7}{'Sharpe':>8}{'MaxDD%':>8}{'Trades':>8}{'Turnover/yr':>12}  Passed  Yearly returns %"
    print(hdr)
    summary = {}
    for name, r in results.items():
        m = r["metrics"]
        judged = not name.startswith(("H0", "REF_"))
        verdict = judge(m, base, r["folds"], cfg["success_criteria"]) if judged else {"passed": "ref"}
        summary[name] = {"metrics": m, "verdict": verdict, "years": r["years"]}
        print(f"{name:<26}{m.get('cagr_pct', 0):>7.1f}{m.get('sharpe', 0):>8.2f}{m.get('max_drawdown_pct', 0):>8.1f}"
              f"{m.get('trade_count', 0):>8.0f}{m.get('turnover_x_per_year', 0):>12.1f}  {str(verdict['passed']):<6}  "
              + " ".join(f"{y}:{v:+.1f}" for y, v in r["years"].items()))
    print(f"NIFTY 50 buy & hold        {base.get('benchmark_cagr_pct', 0):>7.1f}{'':>8}"
          f"{base.get('benchmark_max_drawdown_pct', 0):>8.1f}")
    for name, s in summary.items():
        if isinstance(s["verdict"].get("passed"), bool) and not s["verdict"]["passed"]:
            failed = [k for k, v in s["verdict"].items() if k != "passed" and not v]
            print(f"  {name} failed: {', '.join(failed)}")
    for n, lk in lucks.items():
        print(f"  {n}: {luck.line(lk)}")

    if not args.no_mlflow:
        _log(cfg, results, summary)
    return 0


def _mlflow_setup(experiment: str) -> None:
    import os  # noqa: PLC0415

    import mlflow  # noqa: PLC0415
    from shared.utils.settings import load_env  # noqa: PLC0415
    load_env()
    mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI", "http://127.0.0.1:5000")
                            .replace("//mlflow:", "//127.0.0.1:"))
    mlflow.set_experiment(experiment)


def run_holdout(cfg: dict, fr: Frames, costs: CostModel, panel: Panel, args) -> int:
    import tempfile  # noqa: PLC0415

    import mlflow  # noqa: PLC0415
    from services.backtester.run import _git_info, _plot  # noqa: PLC0415
    ho = cfg.get("holdout")
    if not ho:
        print("This config has no `holdout` section; record the decision there first.", file=sys.stderr)
        return 2
    if not args.selection_is_final:
        print("Refusing: add --selection-is-final to confirm the strategy was chosen without the holdout.",
              file=sys.stderr)
        return 2
    name = ho["hypothesis"]
    experiment = f"strategy-research-round{cfg['round']}"
    _mlflow_setup(experiment)
    previous = holdout_already_run(experiment, name)
    if previous:
        print(f"Refusing: the holdout for {name} was already evaluated (MLflow run {previous[0]}). "
              "It is a one-time check.", file=sys.stderr)
        return 2

    common, capital = cfg["common"], cfg["initial_capital_inr"]
    h_start, h_end = holdout_window(panel.calendar, cfg["holdout_months"], ho["end"])
    tr_s, tr_e = h_start - pd.DateOffset(years=cfg["walk_forward"]["train_years"]), h_start - pd.Timedelta(days=1)
    cache: dict = {}
    hyp = cfg["hypotheses"][name]
    combo, p, train_val = choose_on_train(fr, hyp, common, costs, capital, tr_s, tr_e, cache,
                                          cfg["walk_forward"]["select_by"])
    print(f"Parameters chosen on {tr_s.date()}..{tr_e.date()} (train sharpe {train_val:.2f}): {combo}")
    res = run_backtest(fr, get_scorer(fr, p, cache), p, costs, capital, h_start, h_end)
    h0 = cfg["hypotheses"]["H0_equal_weight"]
    p0 = make_params(h0, {}, common)
    base = run_backtest(fr, get_scorer(fr, p0, cache), p0, costs, capital, h_start, h_end)
    m, mb = res["metrics"], base["metrics"]
    m |= (lk := luck.check("swing", name, res["equity"].pct_change(), base["equity"].pct_change(), ideas=1))
    verdict = judge_holdout(m, mb, ho["pass_criteria"])

    print(f"\nHOLDOUT {h_start.date()} .. {h_end.date()} (never used before)")
    print(f"{'':<28}{'Return%':>9}{'CAGR%':>8}{'Sharpe':>8}{'MaxDD%':>8}{'Trades':>8}")
    for label, mm in ((name, m), ("H0_equal_weight", mb)):
        print(f"{label:<28}{mm.get('total_return_pct', 0):>9.1f}{mm.get('cagr_pct', 0):>8.1f}"
              f"{mm.get('sharpe', 0):>8.2f}{mm.get('max_drawdown_pct', 0):>8.1f}{mm.get('trade_count', 0):>8.0f}")
    print(f"{'NIFTY 50 buy & hold':<28}{'':>9}{mb.get('benchmark_cagr_pct', 0):>8.1f}{'':>8}"
          f"{mb.get('benchmark_max_drawdown_pct', 0):>8.1f}")
    for k, v in verdict.items():
        print(f"  {k}: {v}")
    print(luck.line(lk))

    with mlflow.start_run(run_name=f"HOLDOUT {name}"), tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        mlflow.set_tags({"mode": "holdout", "hypothesis": name, "round": cfg["round"],
                         "criteria": "amended after seeing results (see config amendments)", **_git_info()})
        mlflow.log_params({**{k: v for k, v in combo.items()}, "holdout_start": h_start.date(),
                           "holdout_end": h_end.date(), "train_start": tr_s.date(), "train_end": tr_e.date()})
        mlflow.log_metrics({**{k: float(v) for k, v in m.items() if isinstance(v, (int, float)) and v == v
                               and abs(float(v)) != float("inf")},
                            **{f"h0_{k}": float(v) for k, v in mb.items() if isinstance(v, (int, float)) and v == v
                               and abs(float(v)) != float("inf")},
                            "passed": float(verdict["passed"])})
        res["equity"].to_csv(d / "holdout_equity.csv")
        if len(res["trades"]):
            res["trades"].to_csv(d / "holdout_trades.csv", index=False)
        (d / "verdict.json").write_text(json.dumps({"verdict": verdict, "params": combo, "metrics": m,
                                                    "h0_metrics": mb}, default=str, indent=2))
        _plot(res["equity"], base["equity"], f"HOLDOUT {name}", path=d / "equity_curve.png",
              bench_label="Equal-weight LIQUID200 (H0)")
        mlflow.log_artifacts(str(d))
    print(f"\nLogged to MLflow ({experiment}); a second holdout run of {name} will be refused.")
    return 0


def _log(cfg: dict, results: dict, summary: dict) -> None:
    import os  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    import mlflow  # noqa: PLC0415
    from services.backtester.run import _git_info, _plot  # noqa: PLC0415
    from shared.utils.settings import load_env  # noqa: PLC0415
    load_env()
    mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI", "http://127.0.0.1:5000")
                            .replace("//mlflow:", "//127.0.0.1:"))
    mlflow.set_experiment(f"strategy-research-round{cfg['round']}")
    base_eq = results[next(iter(results))]["equity"]
    for name, r in results.items():
        with mlflow.start_run(run_name=name), tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            mlflow.set_tags({"round": cfg["round"], "universe": cfg["universe"], "mode": "walkforward", **_git_info()})
            mlflow.log_params({"hypothesis": json.dumps(cfg["hypotheses"][name])[:250],
                               "variants_tested": r["variants_tested"], **cfg["common"]})
            mlflow.log_metrics({k: float(v) for k, v in r["metrics"].items()
                                if isinstance(v, (int, float)) and v == v and abs(float(v)) != float("inf")})
            r["folds"].to_csv(d / "folds.csv", index=False)
            r["equity"].to_csv(d / "oos_equity.csv")
            if len(r["trades"]):
                r["trades"].to_csv(d / "oos_trades.csv", index=False)
            (d / "verdict.json").write_text(json.dumps(summary[name], default=str, indent=2))
            _plot(r["equity"], base_eq, f"{name}: out-of-sample walk-forward", path=d / "equity_curve.png",
                  bench_label="Equal-weight LIQUID200 (H0)")
            mlflow.log_artifacts(str(d))
    print(f"\nLogged {len(results)} runs to MLflow experiment strategy-research-round{cfg['round']}")


if __name__ == "__main__":
    sys.exit(main())
