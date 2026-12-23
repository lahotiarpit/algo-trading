"""Pre-registered test: short-term pullbacks in uptrends (Connors RSI(2)) on point-in-time LIQUID200.

    .venv/bin/python -m services.research.pullback              # walk-forward 2021..2025-11 vs equal weight
    .venv/bin/python -m services.research.pullback --final      # ONE run on the final year, only after a pass

Rules, grid and pass mark: config/research_pullback.yml (registered before any result was seen). The
benchmark (equal-weight LIQUID200), costs, folds and judging are the same code as research rounds 1-2.
Decisions use a day's close; orders fill at the next session's open with slippage and full delivery charges.
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import pandas as pd
import yaml

from services.backtester import luck
from services.backtester import metrics as met
from services.backtester.costs import CostModel
from services.backtester.data import load_panel
from services.backtester.run import folds
from services.feature_engine import indicators as ind
from services.research.rebalance import Frames, judge, walk_forward as ew_walk_forward, yearly_returns
from services.universe.liquid import load_periods, membership_mask
from shared.utils.settings import ROOT, database_url, load_env

CFG = ROOT / "config" / "research_pullback.yml"
FINAL_MARK = ROOT / "logs" / "research" / "pullback_FINAL_USED"
MAX_POS, POS_FRAC, TIME_STOP, ADV_CAP, GAP_SESSIONS, GAP_HAIRCUT = 10, 0.10, 10, 0.02, 5, 0.10


@dataclass(frozen=True)
class P:
    rsi_entry: float
    exit: str            # "sma5" | "rsi70"


@dataclass
class Signals:
    rsi2: pd.DataFrame
    sma5: pd.DataFrame
    sma200: pd.DataFrame
    hist: pd.DataFrame

    @classmethod
    def build(cls, fr: Frames) -> "Signals":
        C = fr.C
        rsi2 = C.apply(lambda s: ind.rsi(s.dropna(), 2).reindex(s.index))
        return cls(rsi2, C.rolling(5, min_periods=5).mean(), C.rolling(200, min_periods=200).mean(), fr.history)


def run(fr: Frames, sg: Signals, p: P, costs: CostModel, capital: float, start, end) -> dict:
    dates = fr.dates
    idx = {d: i for i, d in enumerate(dates)}
    days = dates[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))]
    cols = list(fr.C.columns)
    O, C, Cf = fr.O.values, fr.C.values, fr.Cf.values
    R2, S5, S200, H = sg.rsi2.values, sg.sma5.values, sg.sma200.values, sg.hist.values
    M, V20 = fr.member.values, fr.value20.values
    cash = float(capital)
    pos: dict[int, dict] = {}          # column -> qty, cost (incl. buy charges), charges, entry_i, gap
    trades, equity, exposure = [], {}, {}
    to_sell: dict[int, str] = {}
    to_buy: list[int] = []

    def sell(j, price, i, reason):
        nonlocal cash
        h = pos.pop(j)
        px = costs.slipped("SELL", price)
        ch = costs.charges("SELL", h["qty"], px)
        cash += h["qty"] * px - ch
        net = h["qty"] * px - ch - h["cost"]
        trades.append({"symbol": fr.names.get(cols[j], cols[j]), "entry_date": dates[h["entry_i"]],
                       "exit_date": dates[i], "qty": h["qty"], "entry_price": h["px"], "exit_price": px,
                       "net_pnl": net, "costs": h["charges"] + ch, "return_pct": net / h["cost"] * 100,
                       "r_multiple": None, "bars_held": i - h["entry_i"], "exit_reason": reason})

    for d in days:
        i = idx[d]
        # 1. orders decided at yesterday's close fill at today's open
        for j, why in list(to_sell.items()):
            if j in pos and not np.isnan(O[i, j]):
                sell(j, O[i, j], i, why)
                to_sell.pop(j)
        eq_prev = cash + sum(h["qty"] * Cf[i - 1, j] for j, h in pos.items()) if i else cash
        for j in to_buy:
            if len(pos) >= MAX_POS or j in pos or np.isnan(O[i, j]):
                continue
            px = costs.slipped("BUY", O[i, j])
            value = min(eq_prev * POS_FRAC, ADV_CAP * V20[i, j] if not np.isnan(V20[i, j]) else 0.0, cash)
            qty = math.floor(value / px)
            if qty < 1:
                continue
            ch = costs.charges("BUY", qty, px)
            if qty * px + ch > cash:
                qty -= 1
                if qty < 1:
                    continue
                ch = costs.charges("BUY", qty, px)
            cash -= qty * px + ch
            pos[j] = {"qty": qty, "cost": qty * px + ch, "charges": ch, "px": px, "entry_i": i, "gap": 0}
        to_buy = []
        # 2. data gaps
        for j in list(pos):
            if np.isnan(C[i, j]):
                pos[j]["gap"] += 1
                if pos[j]["gap"] >= GAP_SESSIONS:
                    sell(j, Cf[i, j] * (1 - GAP_HAIRCUT), i, "DATA_GAP_EXIT")
            else:
                pos[j]["gap"] = 0
        # 3. mark to market
        mv = sum(h["qty"] * Cf[i, j] for j, h in pos.items())
        equity[d] = cash + mv
        exposure[d] = mv / (cash + mv) if cash + mv else 0.0
        if d == days[-1]:
            break
        # 4. after the close: exits, then new setups for tomorrow's open
        for j, h in pos.items():
            if np.isnan(C[i, j]):
                continue
            if p.exit == "sma5" and C[i, j] > S5[i, j]:
                to_sell[j] = "EXIT_SMA5"
            elif p.exit == "rsi70" and R2[i, j] > 70:
                to_sell[j] = "EXIT_RSI70"
            elif i - h["entry_i"] >= TIME_STOP:
                to_sell[j] = "TIME_STOP"
        free = MAX_POS - len(pos) + len(to_sell)
        if free > 0:
            ok = (M[i] & (H[i] >= 200) & (C[i] > S200[i]) & (R2[i] < p.rsi_entry)
                  & ~np.isnan(C[i]) & ~np.isnan(V20[i]))
            cand = [j for j in np.flatnonzero(ok) if j not in pos]
            cand.sort(key=lambda j: (R2[i, j], -V20[i, j]))
            to_buy = cand[:free]
    if len(days):
        last = idx[days[-1]]
        for j in list(pos):
            sell(j, Cf[last, j], last, "END_OF_TEST")
        equity[days[-1]] = cash
    eq = pd.Series(equity, dtype=float)
    tr = pd.DataFrame(trades)
    return {"equity": eq, "trades": tr, "metrics": met.compute(eq, tr, pd.Series(exposure, dtype=float), fr.bench)}


def grid(cfg: dict) -> list[P]:
    g = cfg["grid"]
    return [P(float(r), e) for r, e in itertools.product(g["rsi_entry"], g["exit"])]


def walk_forward(fr, sg, cfg, costs, start, end) -> dict:
    wf, cap = cfg["walk_forward"], cfg["initial_capital_inr"]
    rows, parts, tparts = [], [], []
    for n, (tr_s, tr_e, te_s, te_e) in enumerate(folds(pd.Timestamp(start), pd.Timestamp(end),
                                                       wf["train_years"], wf["test_years"]), 1):
        scored = [(run(fr, sg, p, costs, cap, tr_s, tr_e)["metrics"].get("sharpe", -9), p) for p in grid(cfg)]
        best_val, best = max(scored, key=lambda x: x[0])
        res = run(fr, sg, best, costs, cap, te_s, te_e)
        m = res["metrics"]
        rows.append({"fold": n, "test_start": te_s.date(), "test_end": te_e.date(), "rsi_entry": best.rsi_entry,
                     "exit": best.exit, "train_sharpe": round(best_val, 3), "test_return_pct": m.get("total_return_pct"),
                     "test_sharpe": m.get("sharpe"), "test_max_dd_pct": m.get("max_drawdown_pct"),
                     "test_trades": m.get("trade_count")})
        parts.append(res["equity"].pct_change().fillna(0.0))
        if len(res["trades"]):
            tparts.append(res["trades"].assign(fold=n))
    rets = pd.concat(parts)
    rets = rets[~rets.index.duplicated()]
    eq = cap * (1 + rets).cumprod()
    trades = pd.concat(tparts, ignore_index=True) if tparts else pd.DataFrame()
    return {"folds": pd.DataFrame(rows), "equity": eq, "trades": trades, "metrics": met.compute(eq, trades, None, fr.bench),
            "years": yearly_returns(eq), "last_choice": best}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--final", action="store_true", help="one run on the final year, only after a pass")
    a = ap.parse_args()
    cfg = yaml.safe_load(CFG.read_text())
    load_env()
    import psycopg
    with psycopg.connect(database_url(), autocommit=True) as conn:
        periods = load_periods(conn, cfg["universe"])
        panel = load_panel(conn, tokens=periods["token"].unique().tolist())
    fr = Frames.build(panel, membership_mask(periods, panel.calendar, panel.stocks))
    sg = Signals.build(fr)
    costs = CostModel.from_yaml()
    out = ROOT / "logs" / "research" / f"{datetime.now():%Y%m%d-%H%M%S}_pullback{'_final' if a.final else ''}"
    out.mkdir(parents=True, exist_ok=True)
    if a.final:
        if FINAL_MARK.exists():
            raise SystemExit(f"final check already used: {FINAL_MARK.read_text().strip()}")
        raise SystemExit("run the walk-forward first; the final check is wired only after a pass")
    end = pd.Timestamp(cfg["research_end"])
    r = walk_forward(fr, sg, cfg, costs, cfg["start"], end)
    ew = ew_walk_forward(fr, {"rule": "equal_weight", "grid": {}},
                         {"skip_days": 21, "keep_rank_multiple": 2.0, "min_history_days": 273},
                         cfg["walk_forward"], costs, cfg["initial_capital_inr"], cfg["start"], end, {})
    verdict = judge(r["metrics"], ew["metrics"], r["folds"], cfg["success_criteria"])
    lk = luck.check("swing", "rsi2_pullback", r["equity"].pct_change(), ew["equity"].pct_change())
    tr = r["trades"]
    extra = {}
    if len(tr):
        extra = {"worst_trade_pct": round(float(tr.return_pct.min()), 2), "median_hold": float(tr.bars_held.median()),
                 "exit_reasons": tr.exit_reason.value_counts().to_dict(),
                 "gross_avg_return_pct": round(float(((tr.exit_price / tr.entry_price - 1) * 100).mean()), 3),
                 "avg_costs_pct": round(float((tr.costs / (tr.entry_price * tr.qty) * 100).mean()), 3)}
    summary = {"pullback": {**r["metrics"], **extra, **lk}, "equal_weight": ew["metrics"], "verdict": verdict,
               "years_pullback": r["years"], "years_equal_weight": ew["years"],
               "folds": r["folds"].to_dict("records")}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    tr.to_csv(out / "trades.csv", index=False)
    print(r["folds"].to_string(index=False))
    print(json.dumps(summary, indent=2, default=str))
    print(luck.line(lk))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
