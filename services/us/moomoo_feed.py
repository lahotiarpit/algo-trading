"""Read-only live US prices from Moomoo OpenD -> us_quote table + Telegram heads-ups.

    .venv/bin/python -m services.us.moomoo_feed            # long-running (the scheduler runs it)
    .venv/bin/python -m services.us.moomoo_feed --once     # one poll now, print what it sees

Prices come from Moomoo's quote context. When config/us.yml sets paper.broker: moomoo, each poll
also runs services.us.moomoo_broker.tick, which trades the $10,000 account in your Moomoo PAPER
account only (hard-wired to SIMULATE, never unlocks real trading). OpenD (Moomoo's gateway app) must
be running on this Mac and logged in by you; no Moomoo password or key is stored here.

What it watches: open US paper positions, and AWAITING / APPROVED US candidates. During the US
regular session it polls their quotes, stores the latest in us_quote (the desk shows it), and
sends one Telegram message per event per day when
  * an APPROVED candidate trades at or above its trigger (or above its max price), or
  * a position or candidate trades at or below its stop.
Paper fills are NOT made here: services.us.paper still fills from the day's bar after the close,
using the same trigger/stop rules, so the live alert and the paper result agree.
"""
from __future__ import annotations

import argparse
import json
import socket
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import yaml

from services.alerts.outbox import enqueue_text
from services.us import paper
from shared.utils.settings import ROOT, database_url, load_env

ET = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)
NOTE = "<i>Live price heads-up for the simulated US paper account, not investment advice.</i>"


@dataclass(frozen=True)
class FeedConfig:
    host: str = "127.0.0.1"
    port: int = 11111
    poll_seconds: int = 15
    refresh_seconds: int = 300

    @classmethod
    def load(cls) -> "FeedConfig":
        raw = (yaml.safe_load((ROOT / "config" / "us.yml").read_text()) or {}).get("moomoo") or {}
        return cls(**{k: raw[k] for k in ("host", "port", "poll_seconds", "refresh_seconds") if k in raw})


def code(symbol: str) -> str:
    return f"US.{symbol}"


def symbol_of(c: str) -> str:
    return c.removeprefix("US.")


def us_session_open(now: datetime) -> bool:
    t = now.astimezone(ET)
    return t.weekday() < 5 and OPEN <= t.time() < CLOSE


def watchlist(conn) -> list[dict]:
    """What to watch: kind 'position' or 'candidate', with the prices that matter."""
    out = [{"kind": "position", "id": p["candidate_id"], "symbol": p["symbol"], "stop": p["stop_price"]}
           for p in paper.open_positions(conn)]
    out += [{"kind": "candidate", "id": c["id"], "symbol": c["symbol"], "status": c["status"],
             "trigger": c["trigger_price"], "max": c["max_price"], "stop": c["stop_price"]}
            for c in paper.candidates(conn)]
    return out


def events(watch: list[dict], quotes: dict[str, dict]) -> list[tuple[str, str]]:
    """Pure: (dedupe_key, html) for each heads-up the quotes call for. Keys include the session date,
    so each event alerts at most once per US trading day."""
    out = []
    for w in watch:
        q = quotes.get(w["symbol"])
        if not q:
            continue
        sym, d, last, low = w["symbol"], q["session"], q["last"], q.get("low") or q["last"]
        tag = f"US{w['id']} {sym}"
        if low <= w["stop"]:
            what = "position" if w["kind"] == "position" else "candidate (not bought yet)"
            out.append((f"us_live:stop:{w['kind']}:{w['id']}:{d}",
                        f"🔻 <b>{tag}</b> traded at or below its stop ${w['stop']:,.2f} (low ${low:,.2f}, "
                        f"now ${last:,.2f}). {what.capitalize()} will be handled by the paper rules after "
                        f"today's close."))
            continue
        if w["kind"] == "candidate" and w["status"] == "APPROVED" and last >= w["trigger"]:
            if last > w["max"]:
                out.append((f"us_live:chase:{w['id']}:{d}",
                            f"⚠️ <b>{tag}</b> is at ${last:,.2f}, above its max buy price ${w['max']:,.2f}. "
                            f"The paper fill only happens if it traded inside ${w['trigger']:,.2f}–"
                            f"${w['max']:,.2f} today."))
            else:
                out.append((f"us_live:trigger:{w['id']}:{d}",
                            f"🟢 <b>{tag}</b> crossed its buy trigger ${w['trigger']:,.2f} (now ${last:,.2f}). "
                            f"The paper fill is recorded from today's bar after the close."))
    return out


def parse(df) -> dict[str, dict]:
    """Moomoo get_stock_quote DataFrame -> {symbol: quote}."""
    out = {}
    for r in df.to_dict("records"):
        if not r.get("last_price"):
            continue
        out[symbol_of(r["code"])] = {
            "session": date.fromisoformat(r["data_date"]) if r.get("data_date") else datetime.now(ET).date(),
            "last": float(r["last_price"]), "open": float(r.get("open_price") or 0) or None,
            "high": float(r.get("high_price") or 0) or None, "low": float(r.get("low_price") or 0) or None,
            "prev_close": float(r.get("prev_close_price") or 0) or None,
            "time": f"{r.get('data_date', '')} {r.get('data_time', '')}".strip()}
    return out


def store(conn, quotes: dict[str, dict]) -> None:
    with conn.cursor() as cur:
        for s, q in quotes.items():
            cur.execute("""INSERT INTO us_quote (symbol, session, last, open, high, low, prev_close, quote_time, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s, now())
                           ON CONFLICT (symbol) DO UPDATE SET session = EXCLUDED.session, last = EXCLUDED.last,
                             open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
                             prev_close = EXCLUDED.prev_close, quote_time = EXCLUDED.quote_time, updated_at = now()""",
                        (s, q["session"], q["last"], q["open"], q["high"], q["low"], q["prev_close"], q["time"]))


def heartbeat(conn, detail: dict) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO service_heartbeat (service, at, detail) VALUES ('us_quotes', now(), %s) "
                    "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail",
                    (json.dumps(detail, default=str),))


def opend_reachable(cfg: FeedConfig) -> bool:
    try:
        with socket.create_connection((cfg.host, cfg.port), timeout=3):
            return True
    except OSError:
        return False


class Feed:
    """Holds one OpenQuoteContext (quotes only) and the current subscription."""

    def __init__(self, cfg: FeedConfig):
        from moomoo import OpenQuoteContext
        self.cfg, self.ctx, self.subscribed = cfg, OpenQuoteContext(host=cfg.host, port=cfg.port), set()

    def ensure(self, symbols: set[str]) -> None:
        from moomoo import RET_OK, SubType
        new = symbols - self.subscribed
        if new:
            ret, err = self.ctx.subscribe([code(s) for s in sorted(new)], [SubType.QUOTE], subscribe_push=False)
            if ret != RET_OK:
                raise RuntimeError(f"subscribe failed: {err}")
            self.subscribed |= new

    def quotes(self, symbols: set[str]) -> dict[str, dict]:
        """Latest quotes. OpenD drops subscriptions when its connection resets (it does so every
        ~17 minutes on KeepAliveFail), while self.subscribed still lists them; so on a failed quote
        call, forget what we think is subscribed, subscribe again and retry once."""
        from moomoo import RET_OK
        if not symbols:
            return {}
        codes = [code(s) for s in sorted(symbols)]
        self.ensure(symbols)
        ret, df = self.ctx.get_stock_quote(codes)
        if ret != RET_OK:
            self.subscribed.clear()
            self.ensure(symbols)
            ret, df = self.ctx.get_stock_quote(codes)
            if ret != RET_OK:
                raise RuntimeError(f"quote failed: {df}")
        return parse(df)

    def close(self) -> None:
        self.ctx.close()


def poll_once(conn, feed: Feed, watch: list[dict], heads_up: bool = True) -> tuple[dict, list[str]]:
    """Fetch and store quotes. heads_up: send the price alerts (sim mode; in Moomoo mode the broker
    sends the actual buy/sell messages instead)."""
    quotes = feed.quotes({w["symbol"] for w in watch})
    with conn.transaction():
        store(conn, quotes)
        sent = []
        for key, body in (events(watch, quotes) if heads_up else []):
            enqueue_text(conn, "us_live", key, f"{body}\n{NOTE}")
            sent.append(key)
    return quotes, sent


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="poll once now (even outside US hours) and print")
    args = ap.parse_args()
    load_env()
    import psycopg
    cfg = FeedConfig.load()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        if not opend_reachable(cfg):
            msg = f"Moomoo OpenD is not reachable on {cfg.host}:{cfg.port}. Start OpenD and log in."
            if args.once:
                print(msg)
                return 1
            print(msg + " Retrying every minute.", flush=True)
            while not opend_reachable(cfg):
                heartbeat(conn, {"opend": False})
                _time.sleep(60)
        feed = Feed(cfg)
        pcfg = paper.Config.load()
        broker = None
        if pcfg.broker == "moomoo" and not args.once:
            from services.us.moomoo_broker import MoomooPaper    # PAPER account only
            broker = MoomooPaper(cfg.host, cfg.port)
        try:
            if args.once:
                quotes, sent = poll_once(conn, feed, watchlist(conn))
                for s, q in sorted(quotes.items()):
                    print(f"{s:7} last {q['last']:>10,.2f}  low {q['low'] or 0:>10,.2f}  high {q['high'] or 0:>10,.2f}  {q['time']}")
                print(f"{len(quotes)} quotes stored; alerts queued: {sent or 'none'}")
                return 0
            print("Moomoo price feed running" + (" + paper trading (Moomoo PAPER account only)." if broker else " (prices only)."), flush=True)
            watch, refreshed, errors = [], 0.0, 0
            while True:
                now = datetime.now(timezone.utc)
                if not us_session_open(now):
                    heartbeat(conn, {"opend": True, "us_open": False})
                    _time.sleep(60)
                    continue
                if _time.monotonic() - refreshed > cfg.refresh_seconds:
                    watch, refreshed = watchlist(conn), _time.monotonic()
                try:
                    quotes, sent = poll_once(conn, feed, watch, heads_up=broker is None)
                    if broker is not None:
                        from services.us.moomoo_broker import tick
                        tick(conn, broker, pcfg, quotes, now)
                        watch, refreshed = watchlist(conn), _time.monotonic()
                    errors = 0
                    heartbeat(conn, {"opend": True, "us_open": True, "symbols": len(quotes), "alerts": sent})
                    for k in sent:
                        print(f"{now:%H:%M:%S} alert {k}", flush=True)
                except RuntimeError as exc:
                    errors += 1
                    print(f"{now:%H:%M:%S} {exc}", flush=True)
                    if errors == 3:
                        enqueue_text(conn, "critical", f"us_quotes_error:{now.astimezone(ET).date()}",
                                     f"⚠️ Moomoo price feed failing: {str(exc)[:200]}. Check OpenD is logged in "
                                     f"and your account has US quote rights for the API.")
                _time.sleep(cfg.poll_seconds)
        finally:
            feed.close()
            if broker is not None:
                broker.close()


if __name__ == "__main__":
    raise SystemExit(main())
