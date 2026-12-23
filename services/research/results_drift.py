"""Pre-registered test: drift after strong reactions to quarterly results, on point-in-time LIQUID200.

    .venv/bin/python -m services.research.results_drift     # event study + walk-forward 2021..2025-11 vs equal weight

Rules, grid and pass mark: config/research_results_drift.yml (registered before any result was seen).
Results dates: data/research/results_dates.csv (services.research.results_dates). Decisions use a session's
close; orders fill at the next open with slippage and full delivery charges.
"""
from __future__ import annotations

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
from services.intraday.costs import FuturesCosts
from services.research.rebalance import Frames, judge, walk_forward as ew_walk_forward, yearly_returns
from services.universe.liquid import load_periods, membership_mask
from shared.utils.settings import ROOT, database_url, load_env

CFG = ROOT / "config" / "research_results_drift.yml"
FUT_COSTS = FuturesCosts.from_dict(yaml.safe_load((ROOT / "config" / "intraday.yml").read_text())["costs"])
DATES = ROOT / "data" / "research" / "results_dates.csv"
MAX_POS, POS_FRAC, ADV_CAP = 10, 0.10, 0.02


@dataclass(frozen=True)
class P:
    ar_min: float          # percent
    hold: int


def build_events(fr: Frames, V: pd.DataFrame, dates_csv: pd.DataFrame, fno: set | None = None) -> pd.DataFrame:
    """One row per results event: column j, session-0 index i0, abnormal return %, volume ratio, prev close."""
    sym_to_col = {fr.names.get(t): j for j, t in enumerate(fr.C.columns)}
    cal = fr.dates
    C, Vv, B, H, M = fr.C.values, V.values, fr.bench.values, fr.history.values, fr.member.values
    rows = []
    for sym, g in dates_csv.groupby("symbol"):
        j = sym_to_col.get(sym)
        if j is None:
            continue
        for d in pd.to_datetime(g["results_date"]).sort_values().unique():
            i0 = int(cal.searchsorted(d))
            if i0 < 21 or i0 + 2 >= len(cal):
                continue
            c_prev, c1 = C[i0 - 1, j], C[i0 + 1, j]
            if np.isnan(c_prev) or np.isnan(c1):
                continue
            ar = (c1 / c_prev - 1 - (B[i0 + 1] / B[i0 - 1] - 1)) * 100
            base = np.nanmean(Vv[i0 - 20:i0, j])
            vr = np.nanmean(Vv[i0:i0 + 2, j]) / base if base and base > 0 else np.nan
            rows.append({"symbol": sym, "j": j, "i0": i0, "date": cal[i0], "ar": ar, "vr": vr, "prev_close": c_prev,
                         "member": bool(M[i0 + 1, j]), "history": int(H[i0 + 1, j]),
                         "fno": fno is None or sym in fno})
    return pd.DataFrame(rows)


def event_study(fr: Frames, ev: pd.DataFrame, start, end) -> dict:
    """Stock minus NIFTY return from the open of session +2 to +k sessions, before costs, no position limits."""
    O, C, B = fr.O.values, fr.C.values, fr.bench.values
    e = ev[(ev.date >= pd.Timestamp(start)) & (ev.date <= pd.Timestamp(end)) & ev.member & (ev.history >= 60)]
    out = {}
    groups = {"up_reaction_ar>=4_vol>=1.5": e[(e.ar >= 4) & (e.vr >= 1.5)],
              "down_reaction_ar<=-4_vol>=1.5": e[(e.ar <= -4) & (e.vr >= 1.5)], "all_events": e}
    for name, g in groups.items():
        res = {"events": int(len(g))}
        for k in (10, 20, 40, 60):
            vals, yrs = [], []
            for r in g.itertuples():
                ent, ex = r.i0 + 2, r.i0 + 1 + k
                if ex >= len(fr.dates) or np.isnan(O[ent, r.j]) or np.isnan(C[ex, r.j]):
                    continue
                vals.append((C[ex, r.j] / O[ent, r.j] - 1 - (B[ex] / B[r.i0 + 1] - 1)) * 100)
                yrs.append(r.date.year)
            s = pd.Series(vals, dtype=float)
            res[f"+{k}"] = {"mean_pct": round(float(s.mean()), 2), "median_pct": round(float(s.median()), 2),
                            "t": round(float(s.mean() / (s.std() / math.sqrt(len(s)))), 2) if len(s) > 2 else None,
                            "n": int(len(s))}
            if k == 20:
                res["by_year_+20_mean_pct"] = {int(y): round(float(v), 2) for y, v in
                                              pd.Series(vals, index=yrs).groupby(level=0).mean().items()}
        out[name] = res
    return out


def run(fr: Frames, ev: pd.DataFrame, p: P, costs: CostModel, capital: float, start, end,
        sides: str = "both", bench_open: np.ndarray | None = None) -> dict:
    """sides: "both" (judged), "long" or "short". Longs: delivery; shorts: stock futures on the stock's prices."""
    dates = fr.dates
    idx = {d: i for i, d in enumerate(dates)}
    days = dates[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))]
    cols = list(fr.C.columns)
    O, C, Cf, V20 = fr.O.values, fr.C.values, fr.Cf.values, fr.value20.values
    B = fr.bench.ffill().values
    hedge = bench_open is not None                           # variant 2: shorts paired with long NIFTY futures
    base = ev[(ev.vr >= 1.5) & ev.member & (ev.history >= 60)]
    longs = base[base.ar >= p.ar_min] if sides in ("both", "long") else base.iloc[0:0]
    shorts = base[(base.ar <= -p.ar_min) & base.fno] if sides in ("both", "short") else base.iloc[0:0]
    setups: dict[int, list] = {}
    for side, ok in ((1, longs), (-1, shorts)):
        for r in ok.itertuples():
            setups.setdefault(r.i0 + 1, []).append((side, r))   # known at the close of session +1
    slip = costs.slippage_bps / 10_000
    cash = float(capital)
    pos: dict[int, dict] = {}
    trades, equity, exposure = [], {}, {}
    to_sell: dict[int, str] = {}
    to_buy: list = []

    def sell(j, price, i, reason):
        """Close a position: sell a long, or buy back a short future."""
        nonlocal cash
        h = pos.pop(j)
        if h["side"] > 0:
            px = costs.slipped("SELL", price)
            ch = costs.charges("SELL", h["qty"], px)
            cash += h["qty"] * px - ch
            net = h["qty"] * px - ch - h["cost"]
            basis = h["cost"]
        else:
            px = price * (1 + slip)
            ch = FUT_COSTS.charges(px, h["qty"], True)
            cash += h["qty"] * (h["px"] - px) - ch
            net = h["qty"] * (h["px"] - px) - ch - h["charges"]
            basis = h["qty"] * h["px"]
            if "hedge" in h:                                 # close the NIFTY leg at the same open
                hg = h["hedge"]
                bpx = bench_open[i] * (1 - slip)
                bch = FUT_COSTS.charges(bpx, hg["units"], False)
                hpnl = hg["units"] * (bpx - hg["px"]) - bch - hg["ch"]
                cash += hg["units"] * (bpx - hg["px"]) - bch
                net += hpnl
                ch += bch + hg["ch"]
        trades.append({"symbol": fr.names.get(cols[j], cols[j]), "side": "LONG" if h["side"] > 0 else "SHORT",
                       "entry_date": dates[h["entry_i"]], "exit_date": dates[i],
                       "qty": h["qty"], "entry_price": h["px"], "exit_price": px, "net_pnl": net,
                       "costs": h["charges"] + ch, "return_pct": net / basis * 100, "r_multiple": None,
                       "bars_held": i - h["entry_i"], "exit_reason": reason, "ar": h["ar"]})

    def marked(i):
        """Longs at market value; shorts at their open profit or loss (margin is not cash spent)."""
        v = sum(h["qty"] * Cf[i, j] if h["side"] > 0 else h["qty"] * (h["px"] - Cf[i, j]) for j, h in pos.items())
        return v + sum(h["hedge"]["units"] * (B[i] - h["hedge"]["px"]) for h in pos.values() if "hedge" in h)

    for d in days:
        i = idx[d]
        for j, why in list(to_sell.items()):
            if j in pos and not np.isnan(O[i, j]):
                sell(j, O[i, j], i, why)
                to_sell.pop(j)
        eq_prev = cash + marked(i - 1)
        for side, r in to_buy:
            j = r.j
            if len(pos) >= MAX_POS or j in pos or np.isnan(O[i, j]):
                continue
            adv = ADV_CAP * V20[i, j] if not np.isnan(V20[i, j]) else 0.0
            if side > 0:
                px = costs.slipped("BUY", O[i, j])
                qty = math.floor(min(eq_prev * POS_FRAC, adv, cash) / px)
                while qty >= 1 and qty * px + costs.charges("BUY", qty, px) > cash:
                    qty -= 1
                if qty < 1:
                    continue
                ch = costs.charges("BUY", qty, px)
                cash -= qty * px + ch
                pos[j] = {"side": 1, "qty": qty, "cost": qty * px + ch, "charges": ch, "px": px, "entry_i": i,
                          "prev_close": r.prev_close, "ar": r.ar}
            else:
                px = O[i, j] * (1 - slip)
                qty = math.floor(min(eq_prev * POS_FRAC, adv) / px)
                if qty < 1:
                    continue
                ch = FUT_COSTS.charges(px, qty, False)
                cash -= ch
                pos[j] = {"side": -1, "qty": qty, "cost": qty * px, "charges": ch, "px": px, "entry_i": i,
                          "prev_close": r.prev_close, "ar": r.ar}
                if hedge and not np.isnan(bench_open[i]):
                    bpx = bench_open[i] * (1 + slip)
                    units = qty * px / bpx                   # same rupee notional, fractional units
                    bch = FUT_COSTS.charges(bpx, units, True)
                    cash -= bch
                    pos[j]["hedge"] = {"units": units, "px": bpx, "ch": bch}
        to_buy = []
        mv = marked(i)
        gross = sum(h["qty"] * Cf[i, j] for j, h in pos.items())
        equity[d] = cash + mv
        exposure[d] = gross / (cash + mv) if cash + mv else 0.0
        if d == days[-1]:
            break
        for j, h in pos.items():
            if np.isnan(C[i, j]):
                continue
            if (C[i, j] < h["prev_close"]) if h["side"] > 0 else (C[i, j] > h["prev_close"]):
                to_sell[j] = "GAP_ERASED"
            elif i - h["entry_i"] + 1 >= p.hold:
                to_sell[j] = "TIME"
        free = MAX_POS - len(pos) + len(to_sell)
        if free > 0 and i in setups:
            to_buy = sorted((x for x in setups[i] if x[1].j not in pos), key=lambda x: -abs(x[1].ar))[:free]
    if len(days):
        last = idx[days[-1]]
        for j in list(pos):
            sell(j, Cf[last, j], last, "END_OF_TEST")
        equity[days[-1]] = cash
    eq = pd.Series(equity, dtype=float)
    tr = pd.DataFrame(trades)
    return {"equity": eq, "trades": tr, "metrics": met.compute(eq, tr, pd.Series(exposure, dtype=float), fr.bench)}


def walk_forward(fr, ev, cfg, costs, start, end, sides: str = "both", bench_open=None) -> dict:
    wf, cap, g = cfg["walk_forward"], cfg["initial_capital_inr"], cfg["grid"]
    grid = [P(float(a), int(h)) for a, h in itertools.product(g["ar_min_pct"], g["hold"])]
    rows, parts, tparts = [], [], []
    for n, (tr_s, tr_e, te_s, te_e) in enumerate(folds(pd.Timestamp(start), pd.Timestamp(end),
                                                       wf["train_years"], wf["test_years"]), 1):
        scored = [(run(fr, ev, p, costs, cap, tr_s, tr_e, sides, bench_open)["metrics"].get("sharpe", -9), p)
                  for p in grid]
        best_val, best = max(scored, key=lambda x: x[0])
        res = run(fr, ev, best, costs, cap, te_s, te_e, sides, bench_open)
        m = res["metrics"]
        rows.append({"fold": n, "test_start": te_s.date(), "test_end": te_e.date(), "ar_min": best.ar_min,
                     "hold": best.hold, "train_sharpe": round(best_val, 3), "test_return_pct": m.get("total_return_pct"),
                     "test_sharpe": m.get("sharpe"), "test_max_dd_pct": m.get("max_drawdown_pct"),
                     "test_trades": m.get("trade_count"), "avg_exposure_pct": m.get("avg_exposure_pct")})
        parts.append(res["equity"].pct_change().fillna(0.0))
        if len(res["trades"]):
            tparts.append(res["trades"].assign(fold=n))
    rets = pd.concat(parts)
    rets = rets[~rets.index.duplicated()]
    eq = cap * (1 + rets).cumprod()
    trades = pd.concat(tparts, ignore_index=True) if tparts else pd.DataFrame()
    return {"folds": pd.DataFrame(rows), "equity": eq, "trades": trades,
            "metrics": met.compute(eq, trades, None, fr.bench), "years": yearly_returns(eq)}


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--hedged", action="store_true", help="variant 2: shorts paired with long NIFTY futures")
    a = ap.parse_args()
    cfg = yaml.safe_load(CFG.read_text())
    load_env()
    import psycopg
    with psycopg.connect(database_url(), autocommit=True) as conn:
        periods = load_periods(conn, cfg["universe"])
        panel = load_panel(conn, tokens=periods["token"].unique().tolist())
        fno = {s for (s,) in conn.execute("""SELECT i.tradingsymbol FROM universe_member u JOIN instrument i
                                              USING (instrument_token) WHERE u.universe = 'FNO_UNDERLYINGS'
                                              AND u.valid_to IS NULL""")}
    fr = Frames.build(panel, membership_mask(periods, panel.calendar, panel.stocks))
    V = pd.DataFrame({t: panel.bars[t]["volume"] for t in panel.stocks}).reindex(panel.calendar)
    dates_csv = pd.read_csv(DATES)
    ev = build_events(fr, V, dates_csv, fno)
    bopen = panel.bars[panel.bench_token]["open"].reindex(panel.calendar).values if a.hedged else None
    costs = CostModel.from_yaml()
    end = pd.Timestamp(cfg["research_end"])
    study = event_study(fr, ev, cfg["start"], end)
    r = walk_forward(fr, ev, cfg, costs, cfg["start"], end, "both", bopen)
    info = {s: walk_forward(fr, ev, cfg, costs, cfg["start"], end, s, bopen) for s in ("long", "short")}
    ew = ew_walk_forward(fr, {"rule": "equal_weight", "grid": {}},
                         {"skip_days": 21, "keep_rank_multiple": 2.0, "min_history_days": 273},
                         cfg["walk_forward"], costs, cfg["initial_capital_inr"], cfg["start"], end, {})
    verdict = judge(r["metrics"], ew["metrics"], r["folds"], cfg["success_criteria"])
    lk = luck.check("swing", "results_drift_hedged" if a.hedged else "results_drift", r["equity"].pct_change(), ew["equity"].pct_change())
    tr = r["trades"]
    extra = {}
    if len(tr):
        extra = {"exit_reasons": tr.exit_reason.value_counts().to_dict(), "median_hold": float(tr.bars_held.median()),
                 "by_side": {s: {"trades": int(len(g)), "avg_return_pct": round(float(g.return_pct.mean()), 3),
                                 "net_pnl": round(float(g.net_pnl.sum()))} for s, g in tr.groupby("side")},
                 "gross_avg_return_pct": round(float(((tr.exit_price / tr.entry_price - 1) * 100).mean()), 3),
                 "avg_costs_pct": round(float((tr.costs / (tr.entry_price * tr.qty) * 100).mean()), 3),
                 "worst_trade_pct": round(float(tr.return_pct.min()), 2)}
    summary = {"coverage": {"symbols_with_dates": int(dates_csv.symbol.nunique()), "events": int(len(ev)),
                            "events_in_window": int(((ev.date >= pd.Timestamp(cfg["start"])) & (ev.date <= end)).sum())},
               "event_study": study, "drift": {**r["metrics"], **extra, **lk}, "equal_weight": ew["metrics"],
               "verdict": verdict, "years_drift": r["years"], "years_equal_weight": ew["years"],
               "info_long_only": {**{k: info["long"]["metrics"].get(k) for k in ("cagr_pct", "sharpe", "max_drawdown_pct",
                                                                               "trade_count")}, "years": info["long"]["years"]},
               "info_short_only": {**{k: info["short"]["metrics"].get(k) for k in ("cagr_pct", "sharpe", "max_drawdown_pct",
                                                                                 "trade_count")}, "years": info["short"]["years"]},
               "folds": r["folds"].to_dict("records")}
    out = ROOT / "logs" / "research" / f"{datetime.now():%Y%m%d-%H%M%S}_results_drift{'_hedged' if a.hedged else ''}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    tr.to_csv(out / "trades.csv", index=False)
    ev.to_csv(out / "events.csv", index=False)
    print(json.dumps(summary, indent=2, default=str))
    print(luck.line(lk))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
