"""Daily VCP scan: data quality -> features (daily_v1) -> VCP score -> scan_result.

    .venv/bin/python -m services.scanner.run_daily                 # scan, print top 20
    .venv/bin/python -m services.scanner.run_daily --top 40 --show-near-misses
    .venv/bin/python -m services.scanner.run_daily --symbols RELIANCE TCS

Uses only COMPLETED daily candles. This is a research scan: it creates no trade
candidates or orders. Entries, stops and sizing go through the ranker and the
deterministic risk engine.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yaml

from services.backfill.backfill import CALENDAR_SYMBOL, completed_until
from services.data_quality.checks import check_daily, missing_session_flags, save_flags
from services.feature_engine.features import FEATURE_VERSION, MIN_BARS, daily_features, persist
from services.scanner.vcp import STRATEGY, VcpConfig, score_instrument
from shared.utils.settings import ROOT

HISTORY_DAYS = 365 * 3  # calendar days of candles loaded: enough for SMA200 + 52w range + base


def load_config(path: Path = ROOT / "config" / "strategies.yml") -> tuple[VcpConfig, list[str]]:
    data = (yaml.safe_load(path.read_text()) or {})[STRATEGY]
    return VcpConfig.from_strategy_yaml(data), data.get("universes", ["NIFTY200", "FNO_UNDERLYINGS"])


def _frame(conn, sql: str, params) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [d.name for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)


def run(conn, *, now: datetime | None = None, symbols=None, persist_days: int = 1,
        config: VcpConfig | None = None, universes=None) -> dict:
    if not conn.autocommit:
        conn.commit()
        conn.autocommit = True
    cfg, default_universes = (config, universes) if config else load_config()
    universes = universes or default_universes
    now = now or datetime.now(timezone.utc)
    cutoff = completed_until("day", now).date()

    with conn.cursor() as cur:
        cur.execute("SELECT instrument_token FROM instrument WHERE active AND segment = 'INDICES' "
                    "AND tradingsymbol = %s", (CALENDAR_SYMBOL,))
        row = cur.fetchone()
        if not row:
            raise RuntimeError(f"{CALENDAR_SYMBOL} not found; run instrument sync first")
        bench_token = row[0]
        cur.execute("SELECT max(ts) FROM candle_1d WHERE instrument_token = %s AND ts <= %s", (bench_token, cutoff))
        scan_date: date = cur.fetchone()[0]
        if scan_date is None:
            raise RuntimeError("No benchmark candles; run the backfill first")

    sql = """SELECT DISTINCT i.instrument_token, i.tradingsymbol FROM instrument i
             JOIN universe_member u USING (instrument_token)
             WHERE i.active AND i.segment = 'NSE' AND u.valid_to IS NULL AND u.universe = ANY(%s)"""
    params: list = [list(universes)]
    if symbols:
        sql += " AND i.tradingsymbol = ANY(%s)"
        params.append(list(symbols))
    names = dict(_frame(conn, sql, params).itertuples(index=False))
    tokens = list(names)

    since = scan_date - timedelta(days=HISTORY_DAYS)
    candles = _frame(conn, "SELECT instrument_token, ts, open, high, low, close, volume FROM candle_1d "
                           "WHERE instrument_token = ANY(%s) AND ts BETWEEN %s AND %s ORDER BY ts",
                     (tokens + [bench_token], since, scan_date))
    for c in ("open", "high", "low", "close"):
        candles[c] = candles[c].astype(float)
    candles["ts"] = pd.to_datetime(candles["ts"])
    by_token = {t: g.set_index("ts").drop(columns="instrument_token") for t, g in candles.groupby("instrument_token")}
    bench = by_token[bench_token]["close"]

    dq_since = scan_date - timedelta(days=int(cfg.lookback_bars * 1.6) + 30)  # ~lookback in calendar days
    intraday = _frame(conn, """SELECT instrument_token, (ts AT TIME ZONE 'Asia/Kolkata')::date d,
                                      max(high) high, min(low) low, count(*) bars,
                                      (array_agg(close ORDER BY ts DESC))[1] last_close
                               FROM candle_5m WHERE instrument_token = ANY(%s)
                                 AND ts >= %s::date AND ts < (%s::date + 1)
                               GROUP BY 1, 2""", (tokens + [bench_token], dq_since, scan_date))
    intraday_by = {}
    if not intraday.empty:
        intraday["d"] = pd.to_datetime(intraday["d"])
        intraday[["high", "low", "last_close"]] = intraday[["high", "low", "last_close"]].astype(float)
        intraday_by = {t: g.set_index("d").drop(columns="instrument_token") for t, g in intraday.groupby("instrument_token")}
    gaps = _frame(conn, """SELECT instrument_token, (gap_start AT TIME ZONE 'Asia/Kolkata')::date d FROM data_gap
                           WHERE timeframe = 'day' AND status = 'OPEN' AND gap_start >= %s::date""", (dq_since,))
    gaps_by = gaps.groupby("instrument_token")["d"].apply(list).to_dict() if not gaps.empty else {}

    # Benchmark data quality is reported, not used to exclude stocks: RS is ranked across
    # stocks, so a bad benchmark candle shifts every stock equally.
    bench_flags = check_daily(by_token[bench_token], intraday_by.get(bench_token))
    with conn.transaction():
        save_flags(conn, bench_token, bench_flags, dq_since)

    feats, errors, bars = {}, {}, {}
    for t in tokens:
        df = by_token.get(t)
        if df is None or df.empty:
            continue
        f = daily_features(df, bench)
        feats[t], bars[t] = f, len(df)
        flags = check_daily(df, intraday_by.get(t))
        gap_list = gaps_by.get(t, [])
        if len(gap_list) > cfg.max_open_gaps:
            flags += missing_session_flags(gap_list)
        with conn.transaction():
            save_flags(conn, t, flags, dq_since)
            if persist_days:
                persist(conn, t, f, persist_days)
        lookback_start = df.index[-min(len(df), cfg.lookback_bars)].date()
        errors[t] = sorted({fl.rule_code for fl in flags if fl.severity == "ERROR" and fl.bar_date >= lookback_start})

    # Relative-strength percentile across the scanned stocks on scan_date.
    rs = pd.Series({t: f["rs_weighted_return"].iloc[-1] for t, f in feats.items()
                    if bars[t] >= MIN_BARS and f.index[-1].date() == scan_date}).dropna()
    rs_pct = rs.rank(pct=True).to_dict()

    results = {}
    for t, f in feats.items():
        stale = f.index[-1].date() != scan_date
        res = score_instrument(f.iloc[-1], by_token[t], rs_pct.get(t), cfg,
                               errors[t] + (["STALE_DATA"] if stale else []), bars[t])
        results[t] = res

    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM scan_result WHERE scan_date = %s AND strategy = %s"
                    + (" AND instrument_token = ANY(%s)" if symbols else ""),
                    (scan_date, STRATEGY, tokens) if symbols else (scan_date, STRATEGY))
        cur.executemany(
            "INSERT INTO scan_result (scan_date, strategy, instrument_token, eligible, score, components, "
            "failed_rules, feature_version, config_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(scan_date, STRATEGY, t, r["eligible"], r["score"], json.dumps(r["components"], default=str),
              json.dumps(r["failed_rules"]), FEATURE_VERSION, cfg.hash()) for t, r in results.items()])

    ranked = sorted(results.items(), key=lambda kv: (not kv[1]["eligible"], -kv[1]["score"]))
    stats = {
        "scan_date": str(scan_date), "strategy": STRATEGY, "feature_version": FEATURE_VERSION,
        "config_hash": cfg.hash(), "scanned": len(results),
        "eligible": sum(r["eligible"] for r in results.values()),
        "failed_rule_counts": dict(Counter(rule for r in results.values() for rule in r["failed_rules"])),
        "excluded_for_data_quality": sorted(names[t] for t, r in results.items() if "DATA_QUALITY" in r["failed_rules"]),
        "benchmark_error_flags": [(str(f.bar_date), f.rule_code) for f in bench_flags if f.severity == "ERROR"],
    }
    with conn.cursor() as cur:
        cur.execute("INSERT INTO sync_run (job, finished_at, status, stats) VALUES ('scan_vcp', NOW(), 'SUCCESS', %s)",
                    (json.dumps(stats),))
    stats["ranked"] = [(names[t], r) for t, r in ranked]
    return stats


def print_report(stats: dict, top: int, near_misses: bool) -> None:
    print(f"VCP scan {stats['strategy']} on {stats['scan_date']} (features {stats['feature_version']}, "
          f"config {stats['config_hash']})")
    print(f"Scanned {stats['scanned']} stocks; {stats['eligible']} eligible.")
    print("Most common failed rules:", ", ".join(f"{k} {v}" for k, v in
                                                 sorted(stats["failed_rule_counts"].items(), key=lambda kv: -kv[1])))
    if stats["excluded_for_data_quality"]:
        print("Excluded for data quality:", ", ".join(stats["excluded_for_data_quality"]))
    if stats["benchmark_error_flags"]:
        print("NIFTY 50 data-quality errors (reported only):", stats["benchmark_error_flags"])

    hdr = f"\n{'#':>3} {'Symbol':<12}{'Score':>6} {'Trend':>5} {'Contr':>5} {'RS':>5} {'Vol':>5} {'Brk':>5}  " \
          f"{'N':>2} {'Depths %':<20}{'Pivot':>10} {'ToPivot%':>9} {'Below52wH%':>11}"
    rows = [(s, r) for s, r in stats["ranked"] if r["eligible"]][:top]
    print(hdr)
    for i, (sym, r) in enumerate(rows, 1):
        c = r["components"]
        depths = " > ".join(f"{x['depth_pct']:.1f}" for x in c["contractions"])
        print(f"{i:>3} {sym:<12}{r['score']:>6.1f} {c['trend_score']:>5.1f} {c['contraction_score']:>5.1f} "
              f"{c['relative_strength_score']:>5.1f} {c['volume_score']:>5.1f} {c['breakout_score']:>5.1f}  "
              f"{c['contraction_count']:>2} {depths:<20}{c['pivot_price'] or 0:>10.2f} "
              f"{c['breakout_distance_pct'] if c['breakout_distance_pct'] is not None else float('nan'):>9.2f} "
              f"{c['pct_below_52w_high']:>11.2f}")
    if not rows:
        print("  (no eligible stocks)")
    if near_misses:
        print("\nHighest-scoring stocks that failed exactly one rule:")
        nm = [(s, r) for s, r in stats["ranked"] if len(r["failed_rules"]) == 1][:top]
        for sym, r in nm:
            print(f"    {sym:<12}{r['score']:>6.1f}  failed: {r['failed_rules'][0]}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the daily VCP scan")
    ap.add_argument("--symbols", nargs="+")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--persist-days", type=int, default=1, help="feature rows to store per instrument")
    ap.add_argument("--show-near-misses", action="store_true")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    try:
        with psycopg.connect(database_url(), autocommit=True) as conn:
            stats = run(conn, symbols=args.symbols, persist_days=args.persist_days)
        print_report(stats, args.top, args.show_near_misses)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
