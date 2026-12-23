"""Instrument master synchronisation (README §12).

Run at startup and once daily before market open:
  1. Download the Kite instrument master for the configured exchanges.
  2. Upsert instruments into PostgreSQL (bulk COPY into a temp table).
  3. Mark instruments that disappeared, or whose expiry has passed, inactive.
  4. Rebuild the active universes with point-in-time membership:
       FNO_UNDERLYINGS  - NSE cash/index instruments that have NFO futures
       FNO_CONTRACTS    - live NFO futures and options
       NIFTY200         - from config/nifty200.csv if present (NSE index file)
  5. Derivative lookup key underlying + expiry + strike + option_type is indexed.

    .venv/bin/python -m services.instrument_sync.sync [--exchanges NSE NFO] [--dry-run]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable

from zoneinfo import ZoneInfo

from shared.broker.market import DEFAULT, claim_database
from shared.utils.settings import ROOT


def ist_today() -> date:
    return datetime.now(timezone.utc).astimezone(ZoneInfo("Asia/Kolkata")).date()

DEFAULT_EXCHANGES = ("NSE", "NFO")
NIFTY200_CSV = ROOT / "config" / "nifty200.csv"
NIFTY500_SECTORS_CSV = ROOT / "config" / "nifty500_sectors.csv"  # sector lookup only, not a universe

# NFO index underlyings -> tradingsymbol of the index in the NSE "INDICES" segment.
INDEX_UNDERLYINGS = {
    "NIFTY": "NIFTY 50",
    "BANKNIFTY": "NIFTY BANK",
    "FINNIFTY": "NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NIFTY MID SELECT",
    "NIFTYNXT50": "NIFTY NEXT 50",
    "NIFTYFPI": "NIFTY FPI 150",
}

COLUMNS = (
    "instrument_token", "exchange_token", "exchange", "tradingsymbol", "name", "segment",
    "instrument_type", "underlying", "option_type", "expiry", "strike", "lot_size", "tick_size",
)


@dataclass(frozen=True)
class InstrumentRow:
    instrument_token: int
    exchange_token: int | None
    exchange: str
    tradingsymbol: str
    name: str | None
    segment: str | None
    instrument_type: str | None
    underlying: str | None
    option_type: str | None
    expiry: date | None
    strike: float | None
    lot_size: int | None
    tick_size: float | None

    def as_tuple(self) -> tuple:
        return tuple(getattr(self, c) for c in COLUMNS)


def _as_date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def normalize(raw: Iterable[dict], exchanges: Iterable[str]) -> list[InstrumentRow]:
    """Convert Kite instrument-master dicts to rows; drop exchanges we don't track."""
    wanted = set(exchanges)
    out: dict[int, InstrumentRow] = {}
    for r in raw:
        if r.get("exchange") not in wanted:
            continue
        itype = (r.get("instrument_type") or "").upper() or None
        is_deriv = itype in ("FUT", "CE", "PE")
        name = (r.get("name") or "").strip() or None
        strike = float(r["strike"]) if r.get("strike") not in (None, "") else None
        row = InstrumentRow(
            instrument_token=int(r["instrument_token"]),
            exchange_token=int(r["exchange_token"]) if r.get("exchange_token") not in (None, "") else None,
            exchange=r["exchange"],
            tradingsymbol=r["tradingsymbol"],
            name=name,
            segment=r.get("segment") or None,
            instrument_type=itype,
            underlying=name if is_deriv else None,
            option_type=itype if itype in ("CE", "PE") else None,
            expiry=_as_date(r.get("expiry")),
            strike=strike if itype in ("CE", "PE") else None,
            lot_size=int(r["lot_size"]) if r.get("lot_size") not in (None, "") else None,
            tick_size=float(r["tick_size"]) if r.get("tick_size") not in (None, "") else None,
        )
        out[row.instrument_token] = row  # last one wins on a duplicate token
    # One token per (exchange, symbol): keep the highest token (the newest listing).
    by_symbol: dict[tuple[str, str], InstrumentRow] = {}
    for row in out.values():
        key = (row.exchange, row.tradingsymbol)
        if key not in by_symbol or row.instrument_token > by_symbol[key].instrument_token:
            by_symbol[key] = row
    return list(by_symbol.values())


def fno_underlying_tokens(rows: list[InstrumentRow], today: date) -> dict[str, int]:
    """Map each NFO futures underlying to its NSE cash/index instrument token."""
    underlyings = {
        r.underlying for r in rows
        if r.exchange == "NFO" and r.instrument_type == "FUT" and r.underlying
        and (r.expiry is None or r.expiry >= today)
    }
    nse_eq = {r.tradingsymbol: r.instrument_token for r in rows
              if r.exchange == "NSE" and r.instrument_type == "EQ" and r.segment == "NSE"}
    nse_idx = {r.tradingsymbol: r.instrument_token for r in rows
               if r.exchange == "NSE" and r.segment == "INDICES"}
    mapped: dict[str, int] = {}
    for u in sorted(underlyings):
        if u in INDEX_UNDERLYINGS and INDEX_UNDERLYINGS[u] in nse_idx:
            mapped[u] = nse_idx[INDEX_UNDERLYINGS[u]]
        elif u in nse_eq:
            mapped[u] = nse_eq[u]
    return mapped


NON_STOCK_NAME_WORDS = ("ETF", "REIT", "INVIT", "TRUST", " FUND", "MUTUAL")


def is_common_stock(r: InstrumentRow) -> bool:
    """Plain NSE equity: EQ series (no -BE/-SM/-N0... suffix), not an ETF, REIT or InvIT."""
    if r.exchange != "NSE" or r.segment != "NSE" or r.instrument_type != "EQ" or "-" in r.tradingsymbol:
        return False
    name = (r.name or "").upper()
    sym = r.tradingsymbol.upper()
    if sym.endswith("BEES") or sym.endswith("IETF") or sym.endswith("ETF"):
        return False
    return not any(w in name for w in NON_STOCK_NAME_WORDS)


def load_nifty200(path: Path, rows: list[InstrumentRow]) -> tuple[dict[str, int], dict[int, str], list[str]]:
    """Read NSE's ind_nifty200list.csv (columns include Symbol, Industry).

    Returns (symbol->token, token->sector, unmatched symbols)."""
    nse_eq = {r.tradingsymbol: r.instrument_token for r in rows
              if r.exchange == "NSE" and r.instrument_type == "EQ" and r.segment == "NSE"}
    members, sectors, missing = {}, {}, []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for rec in csv.DictReader(fh):
            rec = {k.strip().lower(): (v or "").strip() for k, v in rec.items() if k}
            sym = rec.get("symbol")
            if not sym:
                continue
            tok = nse_eq.get(sym)
            if tok is None:
                missing.append(sym)
                continue
            members[sym] = tok
            if rec.get("industry"):
                sectors[tok] = rec["industry"]
    return members, sectors, missing


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def upsert_instruments(conn, rows: list[InstrumentRow], exchanges: Iterable[str], today: date) -> dict:
    exch = list(exchanges)
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE instrument_stage (LIKE instrument INCLUDING DEFAULTS) ON COMMIT DROP")
        with cur.copy(f"COPY instrument_stage ({', '.join(COLUMNS)}) FROM STDIN") as cp:
            for r in rows:
                cp.write_row(r.as_tuple())

        # Retire instruments no longer in the master (or expired) BEFORE inserting new
        # ones, so a re-issued symbol doesn't collide on the active-symbol unique index.
        cur.execute(
            """UPDATE instrument i SET active = FALSE, updated_at = NOW()
               WHERE i.active AND i.exchange = ANY(%s)
                 AND (NOT EXISTS (SELECT 1 FROM instrument_stage s WHERE s.instrument_token = i.instrument_token)
                      OR (i.expiry IS NOT NULL AND i.expiry < %s))""",
            (exch, today),
        )
        deactivated = cur.rowcount
        # Symbols re-used by a different token: retire the old token first.
        cur.execute(
            """UPDATE instrument i SET active = FALSE, updated_at = NOW()
               FROM instrument_stage s
               WHERE i.active AND i.exchange = s.exchange AND i.tradingsymbol = s.tradingsymbol
                 AND i.instrument_token <> s.instrument_token"""
        )
        deactivated += cur.rowcount

        cur.execute(
            f"""INSERT INTO instrument ({', '.join(COLUMNS)}, active, updated_at)
                SELECT {', '.join(COLUMNS)}, (expiry IS NULL OR expiry >= %s), NOW() FROM instrument_stage
                ON CONFLICT (instrument_token) DO UPDATE SET
                  {', '.join(f'{c} = EXCLUDED.{c}' for c in COLUMNS if c != 'instrument_token')},
                  active = EXCLUDED.active, updated_at = NOW()
                RETURNING (xmax = 0) AS inserted""",
            (today,),
        )
        flags = [row[0] for row in cur.fetchall()]
    return {"staged": len(rows), "inserted": sum(flags), "updated": len(flags) - sum(flags),
            "deactivated": deactivated}


def sync_universe(conn, universe: str, tokens: set[int], today: date) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT instrument_token FROM universe_member WHERE universe = %s AND valid_to IS NULL",
                    (universe,))
        current = {r[0] for r in cur.fetchall()}
        leaving, joining = current - tokens, tokens - current
        if leaving:
            cur.execute(
                "UPDATE universe_member SET valid_to = %s WHERE universe = %s AND valid_to IS NULL "
                "AND instrument_token = ANY(%s)", (today, universe, list(leaving)))
        if joining:
            cur.executemany(
                "INSERT INTO universe_member (universe, instrument_token, valid_from) VALUES (%s, %s, %s) "
                "ON CONFLICT (universe, instrument_token, valid_from) DO UPDATE SET valid_to = NULL",
                [(universe, t, today) for t in joining])
    return {"members": len(tokens), "joined": len(joining), "left": len(leaving)}


def run(exchanges=DEFAULT_EXCHANGES, dry_run: bool = False, kite=None, conn=None) -> dict:
    today = ist_today()
    if kite is None:
        from shared.broker.market import get_market  # noqa: PLC0415
        kite = get_market()
    raw = []
    for ex in exchanges:
        raw.extend(kite.instruments(ex))
    rows = normalize(raw, exchanges)
    if not rows:
        raise RuntimeError("Instrument master came back empty; refusing to deactivate everything")

    fno = fno_underlying_tokens(rows, today)
    fno_contracts = {r.instrument_token for r in rows
                     if r.exchange == "NFO" and r.instrument_type in ("FUT", "CE", "PE")
                     and r.expiry is not None and r.expiry >= today}
    stats: dict = {"downloaded": len(raw), "by_exchange": {}}
    for r in rows:
        stats["by_exchange"][r.exchange] = stats["by_exchange"].get(r.exchange, 0) + 1
    stats["fno_underlyings"] = len(fno)

    # Sectors: the broader NIFTY 500 file first, then NIFTY 200 (same NSE classification).
    sectors: dict[int, str] = {}
    if NIFTY500_SECTORS_CSV.exists():
        _, s500, _ = load_nifty200(NIFTY500_SECTORS_CSV, rows)
        sectors.update(s500)
        stats["nifty500_sectors"] = len(s500)

    nifty200 = None
    if NIFTY200_CSV.exists():
        nifty200, s200, missing = load_nifty200(NIFTY200_CSV, rows)
        sectors.update(s200)
        stats["nifty200"] = {"matched": len(nifty200), "unmatched": missing}
    else:
        stats["nifty200"] = "skipped (config/nifty200.csv not found)"

    no_sector = sorted(s for s, t in fno.items() if t not in sectors and s not in INDEX_UNDERLYINGS)
    stats["fno_stocks_without_sector"] = no_sector

    if dry_run:
        return stats

    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url  # noqa: PLC0415
    own = conn is None
    conn = conn or psycopg.connect(database_url())
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO sync_run (job) VALUES ('instrument_sync') RETURNING id")
            run_id = cur.fetchone()[0]
        conn.commit()
        try:
            with conn.transaction():
                claim_database(conn, getattr(kite, "broker", DEFAULT))
                stats["instruments"] = upsert_instruments(conn, rows, exchanges, today)
                stats["universe_FNO_UNDERLYINGS"] = sync_universe(conn, "FNO_UNDERLYINGS", set(fno.values()), today)
                stats["universe_FNO_CONTRACTS"] = sync_universe(conn, "FNO_CONTRACTS", fno_contracts, today)
                # Every listed common stock: the pool the point-in-time liquidity universe is drawn from.
                stats["universe_NSE_EQ_ALL"] = sync_universe(
                    conn, "NSE_EQ_ALL", {r.instrument_token for r in rows if is_common_stock(r)}, today)
                if nifty200 is not None:
                    stats["universe_NIFTY200"] = sync_universe(conn, "NIFTY200", set(nifty200.values()), today)
                if sectors:
                    with conn.cursor() as cur:
                        cur.executemany("UPDATE instrument SET sector = %s WHERE instrument_token = %s",
                                        [(s, t) for t, s in sectors.items()])
            status = "SUCCESS"
        except Exception as exc:
            stats["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            status = "FAILED"
        with conn.cursor() as cur:
            cur.execute("UPDATE sync_run SET finished_at = NOW(), status = %s, stats = %s WHERE id = %s",
                        (status, json.dumps(stats, default=str), run_id))
        conn.commit()
        if status != "SUCCESS":
            raise RuntimeError(stats["error"])
    finally:
        if own:
            conn.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync Kite instrument master into PostgreSQL")
    ap.add_argument("--exchanges", nargs="+", default=list(DEFAULT_EXCHANGES))
    ap.add_argument("--dry-run", action="store_true", help="download and summarise only, no DB writes")
    args = ap.parse_args()
    try:
        stats = run(args.exchanges, args.dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 1
    print(json.dumps(stats, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
