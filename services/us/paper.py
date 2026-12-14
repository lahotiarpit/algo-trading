"""US paper account: the India VCP rules, simulated once per finished session from daily bars.

There is no live US price feed, so nothing needs to run during US hours. For each completed
session: exits due at the open, then stop-losses, then approved buy-stops, then close-based exits.
  Entry   price reaches the trigger -> max(open, trigger). Open above the max price -> bought only
          if the price falls back to the max, at the max. Only sessions that OPENED after you
          approved count, so an approval can never fill in the past.
  Stop    open at/below the stop -> the open; low at/below it -> the stop. If one bar reaches both the
          entry and the stop, the entry is assumed first (the worse outcome).
  Exit    close below the 50-day average, or 120 sessions held -> next open.

    .venv/bin/python -m services.us.paper status
    .venv/bin/python -m services.us.paper approve US3 --by <your-name>
    .venv/bin/python -m services.us.paper reject US3 --by <your-name> --reason "..."
"""
from __future__ import annotations

import argparse
import html
import math
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import yaml

from services.alerts.outbox import decision_buttons, enqueue_text
from services.backtester.strategy import StrategyParams
from services.risk_engine import kill_switch
from services.risk_engine.risk import RiskConfig, position_size
from shared.utils.settings import ROOT

ET = ZoneInfo("America/New_York")
NOTE = "<i>Simulated US paper trade, not investment advice.</i>"
SPLIT_TOLERANCE = 0.12            # smaller re-adjustments are dividends, not splits
# The two index lists name sectors differently; the sector limit needs one name each.
SECTOR = {"Technology": "Information Technology", "Telecommunications": "Communication Services",
          "Basic Materials": "Materials"}


@dataclass(frozen=True)
class Config:
    risk: RiskConfig
    rules: StrategyParams
    capital: float = 10_000.0
    slippage_bps: float = 5.0
    sell_fee_bps: float = 0.3
    benchmark: str = "SPY"
    broker: str = "sim"                # "sim": fills simulated here; "moomoo": Moomoo paper fills (moomoo_broker)

    @classmethod
    def load(cls) -> "Config":
        us = yaml.safe_load((ROOT / "config" / "us.yml").read_text())
        bt = yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())
        p = us["paper"]
        return cls(RiskConfig.from_yaml(ROOT / "config" / "risk.yml"), StrategyParams.from_dict(bt["strategy"]),
                   float(p["capital_usd"]), float(p["slippage_bps"]), float(p["sell_fee_bps"]), us["benchmark"],
                   p.get("broker", "sim"))


def _rows(conn, sql: str, params=()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _num(row: dict) -> dict:
    return {k: float(v) if type(v).__name__ == "Decimal" else v for k, v in row.items()}


def open_positions(conn) -> list[dict]:
    return [_num(r) for r in _rows(conn, """SELECT p.*, s.sector FROM us_position p JOIN us_symbol s USING (symbol)
                                            WHERE p.exit_date IS NULL ORDER BY p.id""")]


def candidates(conn, statuses=("AWAITING", "APPROVED")) -> list[dict]:
    return [_num(r) for r in _rows(conn, """SELECT c.*, s.sector, s.name FROM us_candidate c JOIN us_symbol s
        USING (symbol) WHERE c.status = ANY(%s) ORDER BY c.score DESC, c.id""", (list(statuses),))]


def cash(conn, cfg: Config) -> float:
    r = _rows(conn, """SELECT coalesce(sum(pnl) FILTER (WHERE exit_date IS NOT NULL), 0) AS done,
                              coalesce(sum(quantity * entry_price) FILTER (WHERE exit_date IS NULL), 0) AS held
                       FROM us_position""")[0]
    return cfg.capital + float(r["done"]) - float(r["held"])


def last_close(conn, symbol: str, upto: date) -> float:
    return float(_rows(conn, "SELECT close FROM us_candle_1d WHERE symbol = %s AND ts <= %s ORDER BY ts DESC LIMIT 1",
                       (symbol, upto))[0]["close"])


def equity(conn, cfg: Config, upto: date) -> float:
    return cash(conn, cfg) + sum(p["quantity"] * last_close(conn, p["symbol"], upto) for p in open_positions(conn))


def entry_blocks(conn) -> list[str]:
    """Same master controls as India. India-only switches (e.g. a lost Kite feed) don't apply."""
    return kill_switch.config_blocks("paper") + (["GLOBAL kill switch"] if "GLOBAL" in kill_switch.active(conn) else [])


def ensure_started(conn, cfg: Config) -> None:
    """First use: start the account at the latest finished session; nothing earlier is simulated."""
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO us_paper_day (session, cash, equity)
                       SELECT max(ts), %s, %s FROM us_candle_1d WHERE symbol = %s
                       HAVING max(ts) IS NOT NULL AND NOT EXISTS (SELECT 1 FROM us_paper_day)""",
                    (cfg.capital, cfg.capital, cfg.benchmark))


# ---------------------------------------------------------------------------
# Candidates and approval
# ---------------------------------------------------------------------------
def build(conn, cfg: Config) -> list[str]:
    """Turn the latest US scan into trade plans awaiting approval. Skips stocks already held or planned."""
    ensure_started(conn, cfg)
    r = cfg.rules
    busy = {p["symbol"] for p in open_positions(conn)} | {c["symbol"] for c in candidates(conn)}
    scan = _rows(conn, """SELECT symbol, scan_date, score, components FROM us_scan_result WHERE eligible AND score >= %s
                          AND scan_date = (SELECT max(scan_date) FROM us_scan_result) ORDER BY score DESC""", (r.min_score,))
    made = []
    for s in scan:
        pivot, stop = s["components"].get("pivot_price"), s["components"].get("last_contraction_low")
        if s["symbol"] in busy or not pivot or not stop or stop >= pivot or (pivot - stop) / pivot * 100 > r.max_stop_pct:
            continue
        top = round(pivot * (1 + r.max_chase_pct / 100), 2)
        risk = replace(cfg.risk, capital_inr=equity(conn, cfg, s["scan_date"]))     # the field is just "capital"
        qty = position_size(risk, top, stop)
        if qty <= 0:
            continue
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("""INSERT INTO us_candidate (scan_date, symbol, score, trigger_price, max_price, stop_price,
                             quantity, ref_date, ref_close) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (symbol, scan_date) DO NOTHING RETURNING id""",
                        (s["scan_date"], s["symbol"], s["score"], pivot, top, stop, qty, s["scan_date"],
                         last_close(conn, s["symbol"], s["scan_date"])))
            row = cur.fetchone()
            if not row:
                continue
            c = next(x for x in candidates(conn) if x["id"] == row[0])
            enqueue_text(conn, "candidate", f"us_candidate:{row[0]}",
                         f"🇺🇸 🟢 <b>New US candidate</b>\n{card(c)}\nWorst-case risk ${(top - stop) * qty:,.0f}\n"
                         f"Tap a button, or send /approve US{row[0]} or /reject US{row[0]} &lt;reason&gt;\n\n{NOTE}",
                         decision_buttons(f"US{row[0]}"))
        made.append(s["symbol"])
    return made


def card(c: dict) -> str:
    return (f"<b>#US{c['id']} {html.escape(c['symbol'])}</b> ({html.escape(c['name'] or '')}) · {c['status'].lower()} · "
            f"score {c['score']:.1f}\nBuy-stop ${c['trigger_price']:,.2f}, no higher than ${c['max_price']:,.2f}\n"
            f"Stop ${c['stop_price']:,.2f} · qty {c['quantity']:g}")


def decide(conn, cid: int, approve: bool, by: str, reason: str | None = None) -> tuple[bool, str]:
    if not approve and not (reason or "").strip():
        return False, "A reason is required to reject."
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("""UPDATE us_candidate SET status = %s, decided_by = %s, decided_at = clock_timestamp(), reason = %s
                       WHERE id = %s AND status = 'AWAITING'""", ("APPROVED" if approve else "REJECTED", by, reason, cid))
        if cur.rowcount:
            return True, f"Candidate US{cid} -> {'APPROVED' if approve else 'REJECTED'} (by {by})"
        cur.execute("SELECT status FROM us_candidate WHERE id = %s", (cid,))
        row = cur.fetchone()
    return False, f"Not changed: candidate US{cid} is {row[0]}." if row else f"Candidate US{cid} not found."


# ---------------------------------------------------------------------------
# One finished session
# ---------------------------------------------------------------------------
def _rescale_for_split(conn, table: str, row: dict, price_cols: tuple[str, ...]) -> dict:
    """Stored prices vs. today's re-adjusted history: a big mismatch on the same day means a split."""
    now = _rows(conn, "SELECT close FROM us_candle_1d WHERE symbol = %s AND ts = %s", (row["symbol"], row["ref_date"]))
    f = float(now[0]["close"]) / row["ref_close"] if now else 1.0
    if abs(f - 1) <= SPLIT_TOLERANCE:
        return row
    new = {c: row[c] * f for c in price_cols} | {"quantity": row["quantity"] / f, "ref_close": row["ref_close"] * f}
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {table} SET {', '.join(f'{k} = %s' for k in new)} WHERE id = %s", (*new.values(), row["id"]))
    return row | new


def _touch(conn, table: str, rid: int, session: date, close: float) -> None:
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {table} SET ref_date = %s, ref_close = %s WHERE id = %s", (session, close, rid))


def _close(conn, cfg: Config, p: dict, session: date, price: float, reason: str, log: list[str]) -> None:
    px = price * (1 - cfg.slippage_bps / 1e4)
    pnl = (px * (1 - cfg.sell_fee_bps / 1e4) - p["entry_price"]) * p["quantity"]
    with conn.cursor() as cur:
        cur.execute("UPDATE us_position SET exit_date = %s, exit_price = %s, exit_reason = %s, pnl = %s WHERE id = %s",
                    (session, px, reason, pnl, p["id"]))
    log.append(f"{'🔵' if pnl >= 0 else '🔴'} Sold {p['symbol']}: {p['quantity']:g} @ ${px:,.2f} ({reason}) · P&amp;L ${pnl:+,.2f}")


def _entry_price(c: dict, o: float, h: float, lo: float) -> float | None:
    if o > c["max_price"]:
        return c["max_price"] if lo <= c["max_price"] else None
    return max(o, c["trigger_price"]) if h >= c["trigger_price"] else None


def _sector(row: dict) -> str:
    return SECTOR.get(row["sector"], row["sector"] or "Unknown")


def step(conn, session: date, cfg: Config) -> list[str]:
    """Process one session, all or nothing. Returns what happened."""
    log: list[str] = []
    live = cfg.broker == "moomoo"
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(7301001)")          # same lock as moomoo_broker.tick
        days = _rows(conn, "SELECT session, equity FROM us_paper_day ORDER BY session DESC LIMIT 2")
        if days[0]["session"] >= session:
            return log
        start_equity = float(days[0]["equity"])
        blocks = entry_blocks(conn)
        if len(days) == 2 and start_equity / float(days[1]["equity"]) - 1 <= -cfg.risk.max_daily_loss_pct / 100:
            blocks.append("daily loss limit hit in the previous session")
        bars = {r["symbol"]: tuple(float(r[k]) for k in ("open", "high", "low", "close")) for r in
                _rows(conn, "SELECT symbol, open, high, low, close FROM us_candle_1d WHERE ts = %s", (session,))}

        for p in open_positions(conn):
            p = _rescale_for_split(conn, "us_position", p, ("entry_price", "stop_price"))
            if p["symbol"] not in bars:
                continue                                                # halted: nothing can trade
            o, _, lo, c = bars[p["symbol"]]
            if p["broker"] == "moomoo":                                 # Moomoo fills it live; only catch a miss
                if lo <= p["stop_price"] and not p["exit_next"]:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE us_position SET exit_next = 'STOP_MISSED' WHERE id = %s", (p["id"],))
                    log.append(f"⚠️ {p['symbol']} traded below its stop but wasn't sold live (feed down?); "
                               f"selling at the next open")
                _touch(conn, "us_position", p["id"], session, c)
                with conn.cursor() as cur:
                    cur.execute("UPDATE us_position SET bars_held = bars_held + 1 WHERE id = %s", (p["id"],))
            elif p["exit_next"]:
                _close(conn, cfg, p, session, o, p["exit_next"], log)
            elif o <= p["stop_price"]:
                _close(conn, cfg, p, session, o, "STOP_GAP", log)
            elif lo <= p["stop_price"]:
                _close(conn, cfg, p, session, p["stop_price"], "STOP", log)
            else:
                _touch(conn, "us_position", p["id"], session, c)
                with conn.cursor() as cur:
                    cur.execute("UPDATE us_position SET bars_held = bars_held + 1 WHERE id = %s", (p["id"],))

        opened = datetime.combine(session, time(9, 30), ET)
        for k in candidates(conn):
            if k["scan_date"] >= session:
                continue
            k = _rescale_for_split(conn, "us_candidate", k, ("trigger_price", "max_price", "stop_price"))
            status, why = None, None
            if k["symbol"] in bars:
                o, h, lo, c = bars[k["symbol"]]
                _touch(conn, "us_candidate", k["id"], session, c)
                px = (_entry_price(k, o, h, lo) if not live and k["status"] == "APPROVED" and k["decided_at"] < opened
                      else None)                                       # live: Moomoo buys during the session
                if o <= k["stop_price"]:
                    status, why = "CANCELLED", "price hit the stop before entry"
                elif px is not None and (why := _enter(conn, cfg, k, session, px, lo, c, start_equity, blocks, log)) is None:
                    continue
                elif lo <= k["stop_price"]:
                    status, why = "CANCELLED", "price hit the stop before entry"
            age = _rows(conn, "SELECT count(*) AS n FROM us_candle_1d WHERE symbol = %s AND ts > %s AND ts <= %s",
                        (cfg.benchmark, k["scan_date"], session))[0]["n"]
            if status is None and age >= cfg.rules.entry_validity_days:
                status, why = "EXPIRED", why or "never reached its buy range"
            if status:
                with conn.cursor() as cur:
                    cur.execute("UPDATE us_candidate SET status = %s, reason = %s WHERE id = %s", (status, why, k["id"]))
                log.append(f"✖️ US{k['id']} {k['symbol']} {status.lower()}: {html.escape(why)}")
            elif why:
                log.append(f"⏸ {k['symbol']} reached its buy range but was not bought: {html.escape(why)}")

        for p in open_positions(conn):
            if p["symbol"] not in bars or p["exit_next"]:
                continue
            cl = [float(r["close"]) for r in _rows(conn, "SELECT close FROM us_candle_1d WHERE symbol = %s AND ts <= %s "
                                                   "ORDER BY ts DESC LIMIT %s", (p["symbol"], session, cfg.rules.exit_ma))]
            reason = (f"CLOSE_BELOW_SMA{cfg.rules.exit_ma}" if len(cl) == cfg.rules.exit_ma and cl[0] < sum(cl) / len(cl)
                      else "TIME_STOP" if p["bars_held"] >= cfg.rules.max_hold_days else None)
            if reason:
                with conn.cursor() as cur:
                    cur.execute("UPDATE us_position SET exit_next = %s WHERE id = %s", (reason, p["id"]))
                log.append(f"📌 {p['symbol']} will be sold at the next open ({reason})")

        eq = equity(conn, cfg, session)
        with conn.cursor() as cur:
            cur.execute("INSERT INTO us_paper_day (session, cash, equity) VALUES (%s, %s, %s)", (session, cash(conn, cfg), eq))
        held = open_positions(conn)
        lines = [f"🇺🇸 📊 <b>US paper account, {session:%d %b %Y}</b>", f"Equity ${eq:,.2f} · day ${eq - start_equity:+,.2f}",
                 f"Open positions: {len(held)}"]
        for p in held:
            c = last_close(conn, p["symbol"], session)
            lines.append(f"  {p['symbol']}: {p['quantity']:g} @ ${p['entry_price']:,.2f} → ${c:,.2f} ({(c / p['entry_price'] - 1) * 100:+.1f}%)")
        enqueue_text(conn, "summary", f"us_summary:{session}", "\n".join(lines + log + ["", NOTE]))
    return log


def _enter(conn, cfg: Config, k: dict, session: date, price: float, low: float, close: float, eq: float,
           blocks: list[str], log: list[str]) -> str | None:
    """Buy, or return why not (the order then stays live until it expires)."""
    if blocks:
        return "; ".join(blocks)
    held = open_positions(conn)
    if len(held) >= cfg.risk.max_open_positions:
        return f"already holding {len(held)} positions"
    px = price * (1 + cfg.slippage_bps / 1e4)
    sector = sum(p["quantity"] * p["entry_price"] for p in held if _sector(p) == _sector(k))
    room = eq * cfg.risk.max_sector_exposure_pct / 100 - sector
    qty = min(k["quantity"], math.floor(max(0.0, min(room, cash(conn, cfg))) / px))
    if qty <= 0:
        return "no room under the sector limit or not enough cash"
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price,
                         ref_date, ref_close) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (k["id"], k["symbol"], qty, session, px, k["stop_price"], session, close))
        cur.execute("UPDATE us_candidate SET status = 'FILLED' WHERE id = %s", (k["id"],))
    log.append(f"✅ Bought {k['symbol']}: {qty:g} @ ${px:,.2f} · stop ${k['stop_price']:,.2f}")
    if low <= k["stop_price"]:
        p = next(x for x in open_positions(conn) if x["symbol"] == k["symbol"])
        _close(conn, cfg, p, session, k["stop_price"], "STOP_SAME_DAY", log)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="US paper account")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("build", help="create candidates from the latest US scan")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("id", help="e.g. US3")
        p.add_argument("--by", required=True)
        p.add_argument("--reason", required=(name == "reject"))
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415

    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    cfg = Config.load()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        if args.cmd == "build":
            print("New candidates:", ", ".join(build(conn, cfg)) or "none")
            return 0
        if args.cmd in ("approve", "reject"):
            cid = args.id.upper().lstrip("#").removeprefix("US")
            if not cid.isdigit():
                print("Give the candidate as US3", file=sys.stderr)
                return 1
            ok, msg = decide(conn, int(cid), args.cmd == "approve", f"user:{args.by}", args.reason)
            print(msg, file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        ensure_started(conn, cfg)
        d = _rows(conn, "SELECT session FROM us_paper_day ORDER BY session DESC LIMIT 1")
        if not d:
            print("No US price data yet.")
            return 1
        print(f"US paper account after {d[0]['session']}: equity ${equity(conn, cfg, d[0]['session']):,.2f}, "
              f"cash ${cash(conn, cfg):,.2f}. New entries: {'; '.join(entry_blocks(conn)) or 'allowed'}")
        for p in open_positions(conn):
            print(f"  holding {p['symbol']:<6}{p['quantity']:g} @ {p['entry_price']:.2f}, stop {p['stop_price']:.2f}")
        for c in candidates(conn):
            print(f"  US{c['id']} {c['symbol']:<6}{c['status']:<9} buy {c['trigger_price']:.2f}-{c['max_price']:.2f}, "
                  f"stop {c['stop_price']:.2f}, qty {c['quantity']:g}, score {c['score']:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
