"""VCP scan for US stocks: same features, rules and scoring as the NSE scan (vcp_positional_v1),
with SPY as the relative-strength benchmark and Tiingo's adjusted daily bars.

    .venv/bin/python -m services.us.scan                 # scan the universe, print the top 20
    .venv/bin/python -m services.us.scan --top 40 --show-near-misses

A research scan only: it creates no candidates or orders (US trading isn't wired up).
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import timedelta

import pandas as pd

from services.data_quality.checks import check_daily
from services.feature_engine.features import FEATURE_VERSION, MIN_BARS, daily_features
from services.scanner.run_daily import HISTORY_DAYS, load_config, print_report
from services.scanner.vcp import STRATEGY, score_instrument
from services.us.backfill import load_config as us_config


def _frame(conn, sql, params) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])


def run(conn, universes: str | list[str], benchmark: str) -> dict:
    """Scan all ``universes`` as one pool, so relative strength is ranked across every stock in them."""
    universes = [universes] if isinstance(universes, str) else list(universes)
    cfg, _ = load_config()
    with conn.cursor() as cur:
        cur.execute("SELECT max(ts) FROM us_candle_1d WHERE symbol = %s", (benchmark,))
        scan_date = cur.fetchone()[0]
    if scan_date is None:
        raise RuntimeError(f"No {benchmark} data; run: .venv/bin/python -m services.us.backfill")
    names = [r[0] for r in conn.execute("SELECT symbol FROM us_symbol WHERE universes && %s::text[] "
                                        "AND status = 'ACTIVE' ORDER BY symbol", (universes,)).fetchall()]
    candles = _frame(conn, "SELECT symbol, ts, open, high, low, close, volume FROM us_candle_1d "
                           "WHERE symbol = ANY(%s) AND ts BETWEEN %s AND %s ORDER BY ts",
                     (names + [benchmark], scan_date - timedelta(days=HISTORY_DAYS), scan_date))
    for c in ("open", "high", "low", "close"):
        candles[c] = candles[c].astype(float)
    candles["ts"] = pd.to_datetime(candles["ts"])
    by = {s: g.set_index("ts").drop(columns="symbol") for s, g in candles.groupby("symbol")}
    bench = by[benchmark]["close"]

    feats, errors, bars = {}, {}, {}
    for s in names:
        df = by.get(s)
        if df is None or df.empty:
            continue
        feats[s], bars[s] = daily_features(df, bench), len(df)
        start = df.index[-min(len(df), cfg.lookback_bars)].date()
        errors[s] = sorted({f.rule_code for f in check_daily(df) if f.severity == "ERROR" and f.bar_date >= start})
    rs = pd.Series({s: f["rs_weighted_return"].iloc[-1] for s, f in feats.items()
                    if bars[s] >= MIN_BARS and f.index[-1].date() == scan_date}).dropna()
    rs_pct = rs.rank(pct=True).to_dict()
    results = {s: score_instrument(f.iloc[-1], by[s], rs_pct.get(s), cfg,
                                   errors[s] + (["STALE_DATA"] if f.index[-1].date() != scan_date else []), bars[s])
               for s, f in feats.items()}

    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM us_scan_result WHERE scan_date = %s AND strategy = %s", (scan_date, STRATEGY))
        cur.executemany("INSERT INTO us_scan_result (scan_date, strategy, symbol, eligible, score, components, "
                        "failed_rules, config_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        [(scan_date, STRATEGY, s, r["eligible"], r["score"], json.dumps(r["components"], default=str),
                          json.dumps(r["failed_rules"]), cfg.hash()) for s, r in results.items()])
    ranked = sorted(results.items(), key=lambda kv: (not kv[1]["eligible"], -kv[1]["score"]))
    return {"scan_date": str(scan_date), "strategy": STRATEGY, "feature_version": FEATURE_VERSION,
            "config_hash": cfg.hash(), "scanned": len(results),
            "eligible": sum(r["eligible"] for r in results.values()),
            "failed_rule_counts": dict(Counter(x for r in results.values() for x in r["failed_rules"])),
            "excluded_for_data_quality": sorted(s for s, r in results.items() if "DATA_QUALITY" in r["failed_rules"]),
            "benchmark_error_flags": [], "missing_data": sorted(set(names) - set(feats)), "ranked": ranked}


def main() -> int:
    ap = argparse.ArgumentParser(description="US VCP scan")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--show-near-misses", action="store_true")
    ap.add_argument("--universe", help="print only this index's stocks, e.g. SP100 (the whole pool is still scanned)")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415

    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    cfg = us_config()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        stats = run(conn, list(cfg["universes"]), cfg["benchmark"])
        if args.universe:
            members = {r[0] for r in conn.execute("SELECT symbol FROM us_symbol WHERE %s = ANY(universes)",
                                                  (args.universe,)).fetchall()}
            stats["ranked"] = [(s, r) for s, r in stats["ranked"] if s in members]
    print(f"US pool {' + '.join(cfg['universes'])} (current members only), benchmark {cfg['benchmark']}"
          + (f"; showing {args.universe}" if args.universe else ""))
    if stats["missing_data"]:
        print(f"No data yet for {len(stats['missing_data'])} symbols (backfill still running?)")
    print_report(stats, args.top, args.show_near_misses)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
