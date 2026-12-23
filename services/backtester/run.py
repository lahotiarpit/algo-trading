"""Backtest runner (README §22, §23).

    .venv/bin/python -m services.backtester.run backtest                 # default params, start..holdout start
    .venv/bin/python -m services.backtester.run backtest --set min_score=80 exit_ma=20
    .venv/bin/python -m services.backtester.run walkforward              # grid from config/backtest.yml
    .venv/bin/python -m services.backtester.run holdout --set min_score=70 --selection-is-final

Every run is logged to MLflow (experiment vcp-positional-v1) unless --no-mlflow.
The final ``holdout_months`` are excluded from backtest/walkforward; ``holdout`` runs once
you have finished choosing parameters, and is tagged as such.
"""
from __future__ import annotations

import argparse
import itertools
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd
import yaml

from services.backtester import candidates as cand
from services.backtester import luck
from services.backtester import metrics as met
from services.backtester.costs import CostModel
from services.backtester.data import Panel, load_panel
from services.backtester.engine import Backtest, BacktestResult
from services.backtester.strategy import StrategyParams, VcpPositionalStrategy
from services.risk_engine.risk import RiskConfig
from services.scanner.run_daily import load_config as load_vcp_config
from services.universe.liquid import load_periods, membership_mask
from shared.utils.settings import ROOT

EXPERIMENT = "vcp-positional-v1"
KNOWN_BIASES = """# Known limitations of this backtest

- **Universe:** with `universe: LIQUID200` (default) membership is rebuilt point-in-time each
  month from trailing traded value, using only data available at the time. Remaining
  survivorship bias: the stock pool is companies STILL LISTED today (Kite has no history for
  delisted or merged companies), so failures that delisted are missing. With
  `universe: null` the run uses TODAY's NIFTY 200 + F&O list for all history (large bias).
- **Sectors** are today's classification applied to all of history. Stocks with no known
  sector (outside today's NIFTY 500) share one "UNKNOWN" bucket under the same 30% cap;
  the live risk engine instead rejects unknown sectors.
- **No historical data-quality flags:** the live scanner excludes flagged stocks; the
  replay can't, because flags were not recorded at the time.
- **Daily bars only:** intraday order of high/low is unknown. Entries that touch the stop
  on the entry day are treated as stopped out (pessimistic), other ambiguity is resolved
  with gap-aware open prices.
- **Corporate actions:** relies on Kite's adjusted daily candles.
- **Costs** use config/costs.yml (verify the rates); slippage is a flat assumption.
- **Liquidity:** positions are capped at a % of 20-day average traded value; there is no
  modelling of market impact beyond the flat slippage.
"""


@dataclass
class Context:
    panel: Panel
    candidates: pd.DataFrame
    closes: pd.DataFrame
    risk: RiskConfig
    costs: CostModel
    bt: dict
    vcp_hash: str
    holdout_start: pd.Timestamp
    first_date: pd.Timestamp


def build_context(conn, symbols=None, progress=print, universe_override: str | None = None) -> Context:
    bt = yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())
    if universe_override is not None:
        bt["universe"] = None if universe_override.lower() in ("none", "null", "current") else universe_override
    vcp_cfg, universes = load_vcp_config()
    universe = bt.get("universe")
    progress("Loading daily candles ...")
    membership = None
    if universe:
        periods = load_periods(conn, universe)
        if periods.empty:
            raise RuntimeError(f"No {universe} membership; run: .venv/bin/python -m services.universe.liquid")
        panel = load_panel(conn, symbols=symbols, tokens=periods["token"].unique().tolist())
        membership = membership_mask(periods, panel.calendar, panel.stocks)
        panel.sectors = {t: (s or "UNKNOWN") for t, s in panel.sectors.items()}
        progress(f"  point-in-time universe {universe}: {len(panel.stocks)} stocks were members at some point")
    else:
        panel = load_panel(conn, universes, symbols)
        progress("  WARNING: using today's constituents for all history (survivorship bias)")
    start = pd.Timestamp(bt["start"])
    progress(f"Generating historical VCP candidates for {len(panel.stocks)} stocks from {start.date()} "
             f"(cached after the first run) ...")
    candidates = cand.generate(panel, vcp_cfg, start, progress=progress, membership=membership)
    closes = pd.DataFrame({t: panel.bars[t]["close"] for t in panel.stocks}).reindex(panel.calendar)
    holdout_start = (panel.calendar[-1] - pd.DateOffset(months=int(bt["holdout_months"]))).normalize()
    return Context(panel, candidates, closes, RiskConfig.from_yaml(ROOT / "config" / "risk.yml"),
                   CostModel.from_yaml(), bt, vcp_cfg.hash(), holdout_start, start)


def run_one(ctx: Context, params: StrategyParams, start, end) -> tuple[BacktestResult, dict]:
    strat = VcpPositionalStrategy(params, ctx.candidates, ctx.closes)
    res = Backtest(ctx.panel, strat, ctx.risk, ctx.costs, ctx.bt["initial_capital_inr"], start, end,
                   max_chase_pct=params.max_chase_pct, entry_validity_days=params.entry_validity_days,
                   breakeven_at_r=params.breakeven_at_r, entry_mode=params.entry_mode).run()
    bench = ctx.panel.bars[ctx.panel.bench_token]["close"]
    m = met.compute(res.equity, res.trades, res.exposure, bench)
    return res, m


def folds(start: pd.Timestamp, end: pd.Timestamp, train_years: int, test_years: int) -> list[tuple]:
    out = []
    s = start
    while True:
        train_end = s + pd.DateOffset(years=train_years) - pd.Timedelta(days=1)
        test_start = train_end + pd.Timedelta(days=1)
        test_end = min(test_start + pd.DateOffset(years=test_years) - pd.Timedelta(days=1), end)
        if test_start >= end or (test_end - test_start).days < 60:
            break
        out.append((s, train_end, test_start, test_end))
        s = s + pd.DateOffset(years=test_years)
    return out


def walk_forward(ctx: Context, progress=print, overrides: dict | None = None) -> dict:
    wf = ctx.bt["walk_forward"]
    base = {**ctx.bt["strategy"], **(overrides or {})}
    keys = list(wf["grid"])
    combos = [dict(zip(keys, v)) for v in itertools.product(*(wf["grid"][k] for k in keys))]
    end = ctx.holdout_start - pd.Timedelta(days=1)
    rows, oos_parts, oos_trades = [], [], []
    for n, (tr_s, tr_e, te_s, te_e) in enumerate(folds(ctx.first_date, end, wf["train_years"], wf["test_years"]), 1):
        best, best_val, best_m = None, -float("inf"), None
        for combo in combos:
            p = StrategyParams.from_dict({**base, **combo})
            _, m = run_one(ctx, p, tr_s, tr_e)
            val = m.get(wf["select_by"], float("-inf"))
            if m.get("trade_count", 0) >= wf["min_train_trades"] and isinstance(val, float) and val > best_val:
                best, best_val, best_m = p, val, m
        if best is None:
            progress(f"  fold {n}: no parameter set had {wf['min_train_trades']}+ training trades; skipped")
            continue
        res, m = run_one(ctx, best, te_s, te_e)
        chosen = {k: getattr(best, k) for k in keys}
        progress(f"  fold {n}: train {tr_s.date()}..{tr_e.date()} -> chose {chosen} "
                 f"(train {wf['select_by']} {best_val:.2f}); test {te_s.date()}..{te_e.date()}: "
                 f"CAGR {m.get('cagr_pct', 0):.1f}%  maxDD {m.get('max_drawdown_pct', 0):.1f}%  "
                 f"trades {m.get('trade_count', 0)}")
        rows.append({"fold": n, "train_start": tr_s.date(), "train_end": tr_e.date(), "test_start": te_s.date(),
                     "test_end": te_e.date(), **{f"param_{k}": v for k, v in chosen.items()},
                     **{f"train_{k}": best_m.get(k) for k in ("sharpe", "cagr_pct", "max_drawdown_pct", "trade_count")},
                     **{f"test_{k}": m.get(k) for k in ("sharpe", "cagr_pct", "max_drawdown_pct", "trade_count",
                                                       "win_rate_pct", "profit_factor", "expectancy_r")}})
        oos_parts.append(res.equity.pct_change().fillna(0.0))
        if len(res.trades):
            oos_trades.append(res.trades.assign(fold=n))
    if not oos_parts:
        return {"folds": pd.DataFrame(rows), "metrics": {"trade_count": 0}}
    rets = pd.concat(oos_parts)
    rets = rets[~rets.index.duplicated()]
    equity = ctx.bt["initial_capital_inr"] * (1 + rets).cumprod()
    trades = pd.concat(oos_trades, ignore_index=True) if oos_trades else pd.DataFrame()
    m = met.compute(equity, trades, None, ctx.panel.bars[ctx.panel.bench_token]["close"])
    params_seen = pd.DataFrame(rows)[[c for c in pd.DataFrame(rows).columns if c.startswith("param_")]]
    m["param_changes_between_folds"] = int((params_seen != params_seen.shift()).any(axis=1).iloc[1:].sum())
    return {"folds": pd.DataFrame(rows), "equity": equity, "trades": trades, "metrics": m}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def _plot(equity: pd.Series, bench: pd.Series, title: str, path: Path,
          bench_label: str = "NIFTY 50 (buy & hold)") -> None:
    import matplotlib  # noqa: PLC0415
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt  # noqa: PLC0415
    b = bench.reindex(equity.index).ffill()
    b = b / b.iloc[0] * equity.iloc[0]
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 6.5), sharex=True, height_ratios=[3, 1])
    ax1.plot(equity.index, equity.values, label="Strategy", color="#2563eb", lw=1.6)
    ax1.plot(b.index, b.values, label=bench_label, color="#9ca3af", lw=1.2)
    ax1.set_title(title)
    ax1.set_ylabel("Equity (INR)")
    ax1.legend(loc="upper left", frameon=False)
    ax1.grid(alpha=0.25)
    ax2.fill_between(equity.index, met.drawdown(equity).values * 100, 0, color="#dc2626", alpha=0.35, lw=0)
    ax2.set_ylabel("Drawdown %")
    ax2.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


def _git_info() -> dict:
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True)
        return {"source_commit": head.stdout.strip() if head.returncode == 0 else "uncommitted",
                "source_dirty": str(bool(dirty.stdout.strip()))}
    except OSError:
        return {"source_commit": "unknown", "source_dirty": "unknown"}


def log_to_mlflow(run_name: str, mode: str, ctx: Context, params: dict, metrics: dict,
                  frames: dict[str, pd.DataFrame | pd.Series], plot: tuple | None) -> str:
    import mlflow  # noqa: PLC0415
    from shared.utils.settings import load_env  # noqa: PLC0415
    import os  # noqa: PLC0415
    load_env()
    uri = os.environ.get("MLFLOW_TRACKING_URI", "http://127.0.0.1:5000").replace("//mlflow:", "//127.0.0.1:")
    mlflow.set_tracking_uri(uri)
    mlflow.set_experiment(EXPERIMENT)
    with mlflow.start_run(run_name=run_name) as run, tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        mlflow.set_tags({"mode": mode, "data_version": ctx.panel.data_version, "vcp_config_hash": ctx.vcp_hash,
                         "cost_rates_as_of": ctx.costs.as_of,
                         "universe": ctx.bt.get("universe") or "current NIFTY200 + F&O (survivorship bias)",
                         "holdout_start": str(ctx.holdout_start.date()), **_git_info()})
        flat = {**params, **{f"risk_{k}": v for k, v in asdict(ctx.risk).items()},
                "slippage_bps": ctx.costs.slippage_bps, "max_adv_participation_pct": ctx.costs.max_adv_participation_pct,
                "initial_capital_inr": ctx.bt["initial_capital_inr"], "universe_size": len(ctx.panel.stocks)}
        mlflow.log_params({k: str(v)[:250] for k, v in flat.items()})
        mlflow.log_metrics({k: float(v) for k, v in metrics.items() if isinstance(v, (int, float))
                            and v == v and abs(float(v)) != float("inf")})
        for name, frame in frames.items():
            frame.to_csv(tmpd / f"{name}.csv")
        if plot:
            _plot(*plot, path=tmpd / "equity_curve.png")
        cfg_dir = tmpd / "config_snapshot"
        cfg_dir.mkdir()
        for f in ("backtest.yml", "strategies.yml", "risk.yml", "costs.yml"):
            shutil.copy(ROOT / "config" / f, cfg_dir / f)
        (tmpd / "KNOWN_BIASES.md").write_text(KNOWN_BIASES)
        mlflow.log_artifacts(str(tmpd))
        return run.info.run_id


def _print_metrics(m: dict) -> None:
    keys = ["cagr_pct", "benchmark_cagr_pct", "sharpe", "sortino", "max_drawdown_pct", "benchmark_max_drawdown_pct",
            "max_drawdown_days", "trade_count", "trades_per_year", "win_rate_pct", "profit_factor",
            "expectancy_r", "expectancy_pct", "avg_win_pct", "avg_loss_pct", "avg_holding_days",
            "avg_exposure_pct", "turnover_x_per_year", "total_costs_inr"]
    for k in keys:
        if k in m:
            print(f"  {k:<28}{m[k]}")


def _luck(ctx: Context, params: StrategyParams, equity: pd.Series, holdout: bool = False) -> dict:
    bench = ctx.panel.bars[ctx.panel.bench_token]["close"].reindex(equity.index).ffill()
    name = "vcp_early_entry" if params.entry_mode == "early" else "vcp_breakout"
    return luck.check("swing", name, equity.pct_change(), bench.pct_change(), ideas=1 if holdout else None)


def _parse_set(items) -> dict:
    out = {}
    for it in items or []:
        k, v = it.split("=", 1)
        out[k] = None if v.lower() in ("none", "null") else yaml.safe_load(v)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="VCP positional backtester")
    ap.add_argument("mode", choices=["backtest", "walkforward", "holdout"])
    ap.add_argument("--set", nargs="+", metavar="KEY=VALUE", help="override strategy params")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--symbols", nargs="+")
    ap.add_argument("--no-mlflow", action="store_true")
    ap.add_argument("--universe", help="override config: LIQUID200, or 'current' for today's constituents (biased)")
    ap.add_argument("--selection-is-final", action="store_true",
                    help="required for holdout: confirms parameters were chosen without it")
    args = ap.parse_args()

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    with psycopg.connect(database_url(), autocommit=True) as conn:
        ctx = build_context(conn, args.symbols, universe_override=args.universe)
    bench = ctx.panel.bars[ctx.panel.bench_token]["close"]
    params = StrategyParams.from_dict({**ctx.bt["strategy"], **_parse_set(args.set)})
    print(f"{len(ctx.candidates)} eligible stock-days from the scanner replay; holdout starts {ctx.holdout_start.date()}")

    if args.mode == "walkforward":
        print("Walk-forward (train -> choose params -> test on the next unseen year):")
        out = walk_forward(ctx, overrides=_parse_set(args.set))
        m = out["metrics"]
        print("\nStitched out-of-sample result:")
        _print_metrics(m)
        if "equity" in out:
            m |= (lk := _luck(ctx, params, out["equity"]))
            print("\n" + luck.line(lk))
        if not args.no_mlflow and "equity" in out:
            rid = log_to_mlflow("walkforward", "walkforward", ctx,
                                {"grid": json.dumps(ctx.bt["walk_forward"]["grid"]), **ctx.bt["walk_forward"]},
                                m, {"folds": out["folds"], "oos_equity": out["equity"], "oos_trades": out["trades"]},
                                (out["equity"], bench, "Walk-forward out-of-sample equity"))
            print(f"\nLogged to MLflow run {rid}")
        return 0

    if args.mode == "holdout":
        if not args.selection_is_final:
            print("Refusing to run the holdout without --selection-is-final. Choose parameters using "
                  "backtest/walkforward first; the holdout is a one-time check.", file=sys.stderr)
            return 2
        start, end = ctx.holdout_start, ctx.panel.calendar[-1]
    else:
        start = pd.Timestamp(args.start) if args.start else ctx.first_date
        end = pd.Timestamp(args.end) if args.end else ctx.holdout_start - pd.Timedelta(days=1)
        if end >= ctx.holdout_start:
            print(f"End date moved to {ctx.holdout_start.date() - pd.Timedelta(days=1)}: the holdout is "
                  "reserved (use the `holdout` mode).", file=sys.stderr)
            end = ctx.holdout_start - pd.Timedelta(days=1)

    res, m = run_one(ctx, params, start, end)
    print(f"\n{args.mode}: {start.date()} .. {end.date()}  params {asdict(params)}")
    _print_metrics(m)
    m |= (lk := _luck(ctx, params, res.equity, args.mode == "holdout"))
    print("\n" + luck.line(lk))
    print(f"  orders: {res.orders}")
    if len(res.trades):
        print("\n  Exit reasons:", res.trades["exit_reason"].value_counts().to_dict())
    if not args.no_mlflow:
        rid = log_to_mlflow(args.mode, args.mode, ctx, {**asdict(params), "start": start.date(), "end": end.date()},
                            m, {"trades": res.trades, "equity": res.equity, "exposure": res.exposure},
                            (res.equity, bench, f"VCP positional {args.mode} {start.date()}..{end.date()}"))
        print(f"\nLogged to MLflow run {rid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
