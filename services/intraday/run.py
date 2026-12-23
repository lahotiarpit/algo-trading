"""Intraday backtest runner (NIFTY, 1-minute data resampled to the strategy's bar size).

    .venv/bin/python -m services.intraday.run backtest --strategy open_to_close --sizing fixed
    .venv/bin/python -m services.intraday.run backtest --strategy orb --set range_minutes=30 target_r=2
    .venv/bin/python -m services.intraday.run backtest --strategy orb --start 2019-01-01 --end 2022-12-31
    .venv/bin/python -m services.intraday.run backtest --strategy orb --symbol "NIFTY BANK"
    .venv/bin/python -m services.intraday.run holdout --strategy orb --set ... --selection-is-final

The final ``holdout_months`` (config/intraday.yml) are excluded from `backtest`. `holdout` runs
that period ONCE per strategy name for a rule fixed in advance; it is recorded in
logs/intraday/holdout_ledger.json and refused the second time.
Outputs: metrics on stdout, plus trades.csv / daily.csv / metrics.json under logs/intraday/.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, replace
from datetime import date, datetime

import pandas as pd
import yaml

from services.backtester import luck
from services.intraday import strategies
from services.intraday.costs import FuturesCosts
from services.intraday.data import build_sessions, load_minutes
from services.intraday.engine import EngineConfig, IntradayBacktester
from services.intraday.metrics import summarize
from shared.utils.settings import ROOT

OUT = ROOT / "logs" / "intraday"
LEDGER = OUT / "holdout_ledger.json"


def parse_set(items: list[str] | None) -> dict:
    out = {}
    for it in items or []:
        k, _, v = it.partition("=")
        if not v:
            raise SystemExit(f"--set expects key=value, got {it!r}")
        out[k.strip()] = v.strip()
    return out


def holdout_start(last: date, months: int) -> date:
    return (pd.Timestamp(last) - pd.DateOffset(months=months)).date()


def main() -> int:
    ap = argparse.ArgumentParser(description="Intraday NIFTY backtest")
    ap.add_argument("mode", choices=["backtest", "holdout"])
    ap.add_argument("--strategy", required=True, choices=sorted(strategies.STRATEGIES))
    ap.add_argument("--symbol", help="index to trade, e.g. 'NIFTY BANK' or SENSEX (default: config data.symbol)")
    ap.add_argument("--set", nargs="*", help="strategy parameters, key=value")
    ap.add_argument("--start", help="YYYY-MM-DD (default: config data.start)")
    ap.add_argument("--end", help="YYYY-MM-DD (default: day before the holdout)")
    ap.add_argument("--sizing", choices=["risk", "fixed"], help="override config sizing.mode")
    ap.add_argument("--lots", type=int, help="lots for fixed sizing")
    ap.add_argument("--selection-is-final", action="store_true",
                    help="required for holdout: the rule and parameters were fixed without looking at it")
    args = ap.parse_args()

    cfg = yaml.safe_load((ROOT / "config" / "intraday.yml").read_text())
    if args.symbol:
        cfg["data"]["symbol"] = args.symbol
    cfg["instrument"] = {**cfg["instrument"], **(cfg.get("instruments") or {}).get(cfg["data"]["symbol"], {})}
    ecfg = EngineConfig.from_yaml(cfg)
    if args.sizing:
        ecfg = replace(ecfg, sizing_mode=args.sizing)
    if args.lots:
        ecfg = replace(ecfg, lots=args.lots)
    strat = strategies.make(args.strategy, parse_set(args.set))

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    with psycopg.connect(database_url()) as conn:
        minutes = load_minutes(conn, cfg["data"]["symbol"], date.fromisoformat(str(cfg["data"]["start"])))
    if minutes.empty:
        print("No 1-minute data. Run: .venv/bin/python -m services.backfill.backfill --interval minute",
              file=sys.stderr)
        return 1
    sessions = build_sessions(minutes, strat.bar_minutes, int(cfg["data"]["min_bars_per_day"]))
    h_start = holdout_start(sessions.last, int(cfg["data"]["holdout_months"]))

    if args.mode == "holdout":
        if not args.selection_is_final:
            print("Refusing the holdout without --selection-is-final. Fix the rule with `backtest` first; "
                  "the holdout is a one-time check.", file=sys.stderr)
            return 2
        ledger = json.loads(LEDGER.read_text()) if LEDGER.exists() else []
        if any(e["strategy"] == strat.name and e.get("symbol", "NIFTY 50") == cfg["data"]["symbol"]
               for e in ledger):
            print(f"The holdout was already used for {strat.name!r} (see {LEDGER}). It can't be re-run.",
                  file=sys.stderr)
            return 2
        start, end = h_start, sessions.last
    else:
        start = date.fromisoformat(args.start) if args.start else sessions.first
        end = date.fromisoformat(args.end) if args.end else sessions.last
        if end >= h_start:
            end = (pd.Timestamp(h_start) - pd.Timedelta(days=1)).date()
            print(f"End date set to {end}: from {h_start} is the reserved holdout.", file=sys.stderr)

    run = sessions.between(start, end)
    if not run.days:
        print("No sessions in that range.", file=sys.stderr)
        return 1
    result = IntradayBacktester(ecfg, FuturesCosts.from_dict(cfg["costs"])).run(run, strat)
    m = summarize(result, ecfg.capital_inr)
    pnl = result.daily["equity"].diff().fillna(result.daily["equity"].iloc[0] - ecfg.capital_inr)
    lk = luck.check("intraday", f"index_{strat.name}", pnl, ideas=1 if args.mode == "holdout" else None)
    m |= lk
    params = {k: v for k, v in asdict(strat).items()}
    header = {"mode": args.mode, "strategy": strat.name, "params": params, "symbol": cfg["data"]["symbol"],
              "period": f"{run.first} .. {run.last}", "holdout_start": str(h_start),
              "bar_minutes": strat.bar_minutes, "contract": cfg["instrument"], "engine": asdict(ecfg), "costs_as_of": str(cfg["as_of"]),
              "dropped_short_sessions": len(sessions.dropped)}

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = OUT / f"{stamp}_{args.mode}_{strat.name}_{cfg['data']['symbol'].replace(' ', '')}"
    out.mkdir(parents=True, exist_ok=True)
    result.trades.to_csv(out / "trades.csv", index=False)
    result.daily.to_csv(out / "daily.csv", index=False)
    (out / "metrics.json").write_text(json.dumps({**header, "metrics": m}, indent=2, default=str))
    if args.mode == "holdout":
        ledger.append({"strategy": strat.name, "symbol": cfg["data"]["symbol"], "params": params, "at": stamp,
                       "output": str(out)})
        LEDGER.write_text(json.dumps(ledger, indent=2, default=str))

    print(json.dumps({**header, "metrics": m}, indent=2, default=str))
    print("\n" + luck.line(lk))
    print(f"\nSaved to {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
