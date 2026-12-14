"""Commodity tracker: MCX crude oil, gold and natural gas futures + commodity news -> Telegram.

    .venv/bin/python -m services.commodities.watcher            # long-running (the scheduler runs it)
    .venv/bin/python -m services.commodities.watcher --once     # one poll now: print what it finds, send nothing
    .venv/bin/python -m services.commodities.watcher --once --send

Tracks the nearest MCX future of each commodity in config/commodities.yml (rolling a few days
before expiry). Sends:
  * commodity news headlines (ET Commodities, ET Markets, Mint, Moneycontrol RSS), matched by keyword;
  * price alerts: day moves past set levels and fast moves within 5 minutes, only when the
    commodity had news in the last 24 h (moves without news are logged in market_shock, not sent).
Also keeps the latest quote per commodity in commodity_quote for the desk.
Alerts only: nothing here places or changes orders.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time as _time
from datetime import date, datetime, timedelta

import yaml

from services.alerts.outbox import enqueue_text
from services.commodities.core import (IST, MCX_OPEN, Matcher, in_mcx_session, news_message, pick_contract,
                                       shock_message)
from services.news import sources
from services.news.classify import NewsClassifier, save as save_reading
from services.news.core import Quote, Shock, ShockDetector
from shared.utils.settings import ROOT, database_url, load_env

NOTE = "<i>Alert only, not investment advice.</i>"


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "commodities.yml").read_text())


def _key(*parts) -> str:
    return "commod:" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:24]


def recent_news(conn, name: str, hours: int, ai: bool = False) -> list[tuple]:
    """Headlines that count for a price alert; with the AI reader, only ones it read as relevant and pointing one way."""
    useful = ("AND ai_relevant AND ai_materiality IN ('high', 'medium') AND ai_direction IN ('positive', 'negative')"
              if ai else "")
    return conn.execute(f"""SELECT source, headline, coalesce(published_at, seen_at) FROM news_item
                            WHERE %s = ANY(symbols) AND ext_id LIKE 'commod:%%' AND priority <> 'IGNORE' {useful}
                              AND coalesce(published_at, seen_at) > now() - make_interval(hours => %s)
                            ORDER BY coalesce(published_at, seen_at) DESC LIMIT 3""", (name, hours)).fetchall()


class Watcher:
    def __init__(self, conn, cfg: dict, send: bool = True, verbose: bool = False):
        self.conn, self.cfg, self.send, self.verbose = conn, cfg, send, verbose
        self.started = datetime.now(IST)
        self.coms: dict = cfg["commodities"]
        self.matcher = Matcher.from_config(self.coms)
        self.detectors = {n: ShockDetector(c["day_move_levels_pct"], c["fast_move_pct"], cfg["fast_window_min"],
                                           cfg["fast_cooldown_min"], [], 0) for n, c in self.coms.items()}
        self.contracts: dict[str, dict] = {}            # name -> Kite instrument row
        self.contracts_day: date | None = None
        self.quotes: dict[str, Quote] = {}
        self.kite, self.kite_retry_at = None, datetime.min.replace(tzinfo=IST)
        self.errors: dict[str, str] = {}
        self.pending: list[tuple[str, str]] = []
        self.primed = False
        self.last_news = datetime.min.replace(tzinfo=IST)
        self.skip = [re.compile(p, re.I) for p in cfg.get("skip_headline_patterns") or []]
        a = cfg.get("ai") or {}
        self.ai = NewsClassifier(enabled=a.get("enabled", True), model=a.get("model", "claude-opus-5-5"),
                                 effort=a.get("effort", "low"), max_calls_per_day=a.get("max_calls_per_day", 200))

    # ------------------------------------------------------------------ prices
    def _kite(self, now: datetime):
        if self.kite is None and now >= self.kite_retry_at:
            try:
                from shared.broker.kite_client import get_kite
                self.kite = get_kite()
                self.errors.pop("kite", None)
            except Exception as exc:  # noqa: BLE001 - no token yet: news still works
                self.errors["kite"] = type(exc).__name__
                self.kite_retry_at = now + timedelta(minutes=2)
        return self.kite

    def _drop_kite(self, exc: Exception, now: datetime) -> None:
        if "token" in str(exc).lower() or "api_key" in str(exc).lower():
            self.kite, self.kite_retry_at = None, now + timedelta(minutes=2)   # re-read a new login's token

    def refresh_contracts(self, k, today: date) -> None:
        if self.contracts_day == today and self.contracts:
            return
        ins = k.instruments("MCX")
        new = {n: pick_contract(ins, n, today, self.cfg["roll_days"]) for n in self.coms}
        for n, row in new.items():
            old = self.contracts.get(n)
            if old and row and old["tradingsymbol"] != row["tradingsymbol"]:
                self.detectors[n]._day = None                   # new contract: start its day afresh
                if self.verbose:
                    print(f"  roll {n}: {old['tradingsymbol']} -> {row['tradingsymbol']}", flush=True)
        self.contracts = {n: r for n, r in new.items() if r}
        self.contracts_day = today

    def poll_prices(self, now: datetime) -> list[Shock]:
        k = self._kite(now)
        if not k:
            return []
        try:
            self.refresh_contracts(k, now.date())
            keys = {f"MCX:{r['tradingsymbol']}": n for n, r in self.contracts.items()}
            raw = k.quote(list(keys)) if keys else {}
        except Exception as exc:  # noqa: BLE001
            self.errors["quotes"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            self._drop_kite(exc, now)
            return []
        self.errors.pop("quotes", None)
        self.quotes = {}
        for key, v in raw.items():
            n = keys[key]
            o = v.get("ohlc") or {}
            q = Quote(float(v["last_price"] or 0), float(o.get("close") or 0), float(v.get("volume") or 0))
            self.quotes[n] = q
            r = self.contracts[n]
            self.conn.execute(
                """INSERT INTO commodity_quote (name, tradingsymbol, expiry, ltp, prev_close, open, high, low, volume, oi, at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
                   ON CONFLICT (name) DO UPDATE SET tradingsymbol = EXCLUDED.tradingsymbol, expiry = EXCLUDED.expiry,
                     ltp = EXCLUDED.ltp, prev_close = EXCLUDED.prev_close, open = EXCLUDED.open, high = EXCLUDED.high,
                     low = EXCLUDED.low, volume = EXCLUDED.volume, oi = EXCLUDED.oi, at = EXCLUDED.at""",
                (n, r["tradingsymbol"], r["expiry"], q.ltp or None, q.prev_close or None, o.get("open"), o.get("high"),
                 o.get("low"), int(q.volume) or None, int(v.get("oi") or 0) or None))
        if not in_mcx_session(now):
            return []
        shocks: list[Shock] = []
        for n, q in self.quotes.items():
            shocks += self.detectors[n].update({n: q}, now)
        if not self.primed:
            self.primed = True
            # Started mid-session: today's existing moves are not new. Note them, alert only new ones.
            if now.time() > (datetime.combine(now.date(), MCX_OPEN) + timedelta(minutes=2)).time():
                if self.verbose:
                    for sh in shocks:
                        print(f"  (already moving) {sh.symbol:<11} {sh.text}", flush=True)
                return []
        return shocks

    # -------------------------------------------------------------------- news
    def handle_items(self, items: list, now: datetime) -> int:
        n_alert = 0
        for it in items:
            names = self.matcher.match(it.headline)
            if not names:
                continue
            noise = any(p.search(it.headline) for p in self.skip)
            row = self.conn.execute(
                """INSERT INTO news_item (source, ext_id, published_at, symbols, category, headline, body, url, priority)
                   VALUES (%s,%s,%s,%s,'commodity',%s,%s,%s,%s) ON CONFLICT (source, ext_id) DO NOTHING
                   RETURNING id""",
                (it.source, "commod:" + it.ext_id, it.published_at, names, it.headline[:1000],
                 (it.body or "")[:4000] or None, it.url, "IGNORE" if noise else "NORMAL")).fetchone()
            if row is None:
                continue                                         # seen before (same feed)
            ts = it.published_at or now
            fresh = now - ts <= timedelta(minutes=self.cfg["max_item_age_minutes"])
            backlog = ts < self.started - timedelta(minutes=10)
            dup = self.conn.execute("""SELECT 1 FROM news_item WHERE ext_id LIKE 'commod:%%' AND headline = %s
                                       AND id <> %s AND alerted LIMIT 1""", (it.headline[:1000], row[0])).fetchone()
            reading = None
            send = fresh and not backlog and not dup and not noise          # as before; the reader can only narrow it
            if send and self.ai.enabled:
                reading = self.ai.classify(f"{names[0]} ({self.coms[names[0]]['label']}, MCX futures)", it.source,
                                           it.headline, it.body)
                if reading is not None:
                    save_reading(self.conn, row[0], reading, self.ai.model)
                    send = reading.clear_and_material()
            if self.verbose:
                print(f"  NEWS   {','.join(names):<20} {it.source:<14} {it.headline[:70]}"
                      f"{'' if send else '  (no alert)'}", flush=True)
            if send:
                first = names[0]
                q, r = self.quotes.get(first), self.contracts.get(first) or {}
                body = news_message(self.coms[first], r.get("tradingsymbol", ""), q and q.ltp, q and q.prev_close,
                                    it.source, it.headline, it.published_at, it.url)
                body = body.replace("\n", "\n" + reading.line() + "\n", 1) if reading else body
                self.pending.append((_key("news", it.source, it.ext_id), body))
                if self.send:
                    self.conn.execute("UPDATE news_item SET alerted = true WHERE id = %s", (row[0],))
                n_alert += 1
        return n_alert

    def poll_news(self, now: datetime, market: bool) -> None:
        every = self.cfg["poll_seconds"]["market" if market else "off_hours"] * (3 if market else 1)
        if now - self.last_news < timedelta(seconds=every):
            return
        self.last_news = now
        for name, url in (self.cfg.get("sources") or {}).items():
            try:
                self.handle_items(sources.fetch_rss(name, url), now)
                self.errors.pop(name, None)
            except Exception as exc:  # noqa: BLE001 - one feed failing must not stop the rest
                self.errors[name] = f"{type(exc).__name__}: {str(exc)[:80]}"

    # -------------------------------------------------------------------- loop
    def handle_shocks(self, shocks: list[Shock], now: datetime) -> None:
        by: dict[str, list[Shock]] = {}
        for sh in shocks:
            by.setdefault(sh.symbol, []).append(sh)
            self.conn.execute("INSERT INTO market_shock (symbol, kind, detail) VALUES (%s, %s, %s)",
                              (sh.symbol, sh.kind, json.dumps({**sh.detail, "text": sh.text})))
            if self.verbose:
                print(f"  SHOCK  {sh.symbol:<11} {sh.text}", flush=True)
        for n, group in by.items():
            news = recent_news(self.conn, n, self.cfg["news_hours"], self.ai.enabled)
            if not news and self.cfg.get("require_news", True):
                continue                                         # a move with no news: logged, not sent
            q, r = self.quotes.get(n), self.contracts.get(n) or {}
            self.pending.append((_key("shock", n, *[g.kind + json.dumps(g.detail, sort_keys=True) for g in group],
                                      now.strftime("%Y%m%d%H%M")),
                                 shock_message(self.coms[n], r.get("tradingsymbol", n), [g.text for g in group],
                                               q and q.ltp, q and q.prev_close, news)))

    def flush(self) -> None:
        msgs, self.pending = self.pending, []
        if not self.send:
            for _, m in msgs:
                print("---\n" + m, flush=True)
            return
        if not msgs:
            return
        if len(msgs) > self.cfg["digest_over"]:
            body = f"🛢🥇🔥 <b>{len(msgs)} commodity alerts</b>\n\n" + "\n\n".join(m for _, m in msgs)
            if len(body) > 3800:
                body = body[:3800] + "\n…"
            enqueue_text(self.conn, "commodity", _key("digest", *[k for k, _ in msgs]), f"{body}\n{NOTE}")
        else:
            for k, m in msgs:
                enqueue_text(self.conn, "commodity", k, f"{m}\n{NOTE}")

    def heartbeat(self, market: bool) -> None:
        self.conn.execute(
            "INSERT INTO service_heartbeat (service, at, detail) VALUES ('commodity_watch', now(), %s) "
            "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail",
            (json.dumps({"market": market, "contracts": {n: r["tradingsymbol"] for n, r in self.contracts.items()},
                         "prices": bool(self.quotes), "ai_reader": "on" if self.ai.enabled else f"off: {self.ai.error}",
                         "errors": self.errors}),))

    def poll(self, now: datetime | None = None) -> None:
        now = now or datetime.now(IST)
        market = in_mcx_session(now)
        shocks = self.poll_prices(now)       # also off-hours, so the desk shows the last price
        self.poll_news(now, market)          # news first: a move and its headline can arrive together
        self.handle_shocks(shocks, now)
        self.flush()
        self.heartbeat(market)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="one poll, print findings")
    ap.add_argument("--send", action="store_true", help="with --once: also queue the Telegram alerts")
    a = ap.parse_args()
    load_env()
    import psycopg
    from shared.utils.singleton import acquire
    cfg = load_config()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        for f in ("015_news.sql", "017_commodities.sql", "020_news_ai.sql"):
            conn.execute((ROOT / "sql" / f).read_text())
        if a.once:
            w = Watcher(conn, cfg, send=a.send, verbose=True)
            w.started = datetime.now(IST) - timedelta(minutes=cfg["max_item_age_minutes"])
            w.poll()
            for n, q in w.quotes.items():
                print(f"{n:<11} {w.contracts[n]['tradingsymbol']:<20} ltp {q.ltp:,.2f} prev {q.prev_close:,.2f}")
            print(f"errors: {w.errors or 'none'}")
            return 0
        acquire(conn, "commodity_watch")
        w = Watcher(conn, cfg)
        print(f"{datetime.now(IST):%H:%M:%S} commodity watcher: {', '.join(cfg['commodities'])}", flush=True)
        while True:
            try:
                w.poll()
            except Exception as exc:  # noqa: BLE001 - keep watching; report in the heartbeat
                w.errors["loop"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                print(f"{datetime.now(IST):%H:%M:%S} poll failed: {exc}", flush=True)
            market = in_mcx_session(datetime.now(IST))
            _time.sleep(cfg["poll_seconds"]["market" if market else "off_hours"])


if __name__ == "__main__":
    raise SystemExit(main())
