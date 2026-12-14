"""Day-trading radar: stock news + price/volume shocks -> Telegram, within about 30 seconds.

    .venv/bin/python -m services.news.watcher            # long-running (the scheduler runs it)
    .venv/bin/python -m services.news.watcher --once     # one poll now: print what it finds, send nothing
    .venv/bin/python -m services.news.watcher --once --send

Watches the stocks in config/news.yml `universe` (default: the ~220 F&O stocks):
  * NSE corporate filings (results, orders won, board outcomes, ratings, litigation...), classified
    HIGH / NORMAL / IGNORE by category;
  * market news headlines (ET Markets, Mint, Moneycontrol RSS), matched to stocks by company name;
  * during market hours, one Kite quote request per poll for the whole list, flagging
    big moves today (3/5/8/12%), fast moves (1.2% within 5 minutes) and unusual volume
    (3x / 6x the 20-day average expected by this time of day).
Each alert carries the other side: a news alert shows the stock's live move; a price alert shows
the stock's news from the last 24 hours; a price/volume move with no news in the last 24 h is
logged but not sent (config shocks.require_news). Alerts only: nothing here places or changes orders.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import yaml

from services.alerts.outbox import enqueue_text
from services.news.classify import NewsClassifier, Reading, save as save_reading
from services.news import sources
from services.news.core import (SESSION_OPEN, Item, Quote, Shock, ShockDetector, build_aliases, in_session,
                               match, priority)
from shared.utils.settings import ROOT, database_url, load_env

IST = ZoneInfo("Asia/Kolkata")
NOTE = "<i>Alert only, not investment advice.</i>"
ICON = {"HIGH": "🔴", "NORMAL": "🟡"}


@dataclass
class Config:
    raw: dict

    @classmethod
    def load(cls) -> "Config":
        return cls(yaml.safe_load((ROOT / "config" / "news.yml").read_text()))

    def __getattr__(self, k):
        return self.raw[k]


def _e(x) -> str:
    return html.escape(str(x))


def load_universe(conn, universe: str) -> dict[str, str]:
    rows = conn.execute("""SELECT i.tradingsymbol, coalesce(i.name, '') FROM universe_member u
                           JOIN instrument i USING (instrument_token)
                           WHERE u.universe = %s AND u.valid_to IS NULL AND i.exchange = 'NSE'
                             AND i.segment = 'NSE' AND i.instrument_type = 'EQ' AND i.active""", (universe,)).fetchall()
    return dict(rows)


def avg_volumes(conn, symbols: list[str]) -> dict[str, float]:
    rows = conn.execute("""SELECT s, avg(v) FROM (
                             SELECT i.tradingsymbol s, c.volume v,
                                    row_number() OVER (PARTITION BY c.instrument_token ORDER BY c.ts DESC) rn
                             FROM candle_1d c JOIN instrument i USING (instrument_token)
                             WHERE i.exchange = 'NSE' AND i.instrument_type = 'EQ' AND i.tradingsymbol = ANY(%s)
                               AND c.ts > now() - interval '60 days' AND c.ts < current_date) t
                           WHERE rn <= 20 GROUP BY s""", (symbols,)).fetchall()
    return {s: float(v) for s, v in rows if v}


def fmt_move(q: Quote | None) -> str:
    if not q or not q.prev_close:
        return ""
    return f"₹{q.ltp:,.2f} ({(q.ltp / q.prev_close - 1) * 100:+.2f}%)"


def news_message(item: Item, syms: list[str], pri: str, quotes: dict[str, Quote], reading: Reading | None = None) -> str:
    tag = "NSE filing" if item.source == "NSE" else item.source
    when = item.published_at.astimezone(IST).strftime("%H:%M") if item.published_at else ""
    names = ", ".join(f"<b>{_e(s)}</b> {fmt_move(quotes.get(s))}".strip() for s in syms[:4])
    lines = [f"{ICON.get(pri, '')} 📰 {names}", f"{_e(tag)} {when}: <b>{_e(item.headline)}</b>"]
    if item.body and item.body != item.headline:
        body = item.body if len(item.body) <= 350 else item.body[:347] + "…"
        lines.append(_e(body))
    if reading is not None:
        lines.append(reading.line())
    if item.url:
        lines.append(f'<a href="{_e(item.url)}">Open</a>')
    return "\n".join(lines)


def shock_message(group: list[Shock], q: Quote | None, news: list[tuple]) -> str:
    sh = group[0]
    up = (q.ltp >= q.prev_close) if q and q.prev_close else sh.detail.get("pct", 0) >= 0
    icon = "⚡" if any(g.kind == "FAST_MOVE" for g in group) else ("📈" if up else "📉")
    what = " · ".join(_e(g.text) for g in group)
    lines = [f"{icon} <b>{_e(sh.symbol)}</b> {fmt_move(q)}", what]
    if news:
        lines.append("Recent news:")
        for src, head, ts in news[:3]:
            lines.append(f"• {_e(src)} {ts.astimezone(IST):%d %b %H:%M}: {_e(head[:140])}")
    else:
        lines.append("No news found in the last 24 h (check exchange filings / social media).")
    return "\n".join(lines)


def recent_news(conn, symbol: str, ai: bool = False) -> list[tuple]:
    """News in the last 24 h that counts for a price alert: with the AI reader, items it read as relevant, medium
    or high impact and pointing one way; without it, any non-routine item (the original rule)."""
    useful = ("ai_relevant AND ai_materiality IN ('high', 'medium') AND ai_direction IN ('positive', 'negative')"
              if ai else "true")
    return conn.execute(f"""SELECT source, coalesce(body, headline), coalesce(published_at, seen_at) FROM news_item
                            WHERE %s = ANY(symbols) AND priority <> 'IGNORE' AND {useful}
                              AND coalesce(published_at, seen_at) > now() - interval '24 hours'
                            ORDER BY coalesce(published_at, seen_at) DESC LIMIT 3""", (symbol,)).fetchall()


def _key(*parts) -> str:
    return "news:" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:24]


class Watcher:
    def __init__(self, conn, cfg: Config, send: bool = True, verbose: bool = False):
        self.conn, self.cfg, self.send, self.verbose = conn, cfg, send, verbose
        self.started = datetime.now(IST)
        self.stocks = load_universe(conn, cfg.universe)
        self.aliases = build_aliases(self.stocks, cfg.raw.get("aliases") or {})
        s = cfg.shocks
        self.detector = ShockDetector(s["day_move_levels_pct"], s["fast_move_pct"], s["fast_window_min"],
                                      s["fast_cooldown_min"], s["volume_ratio_levels"], s["min_elapsed_min"])
        self.detector.avg_volume = avg_volumes(conn, list(self.stocks))
        self.quotes: dict[str, Quote] = {}
        self.kite, self.kite_retry_at = None, datetime.min.replace(tzinfo=IST)
        self.last_rss = datetime.min.replace(tzinfo=IST)
        self.errors: dict[str, str] = {}
        self.pending: list[tuple[str, str]] = []          # (dedupe key, message) for this poll
        self.skip = [re.compile(p, re.I) for p in cfg.raw.get("skip_headline_patterns") or []]
        self.primed = False                                # first in-session price poll only sets the baseline
        a = cfg.raw.get("ai") or {}
        self.ai = NewsClassifier(enabled=a.get("enabled", True), model=a.get("model", "claude-opus-5-5"),
                                 effort=a.get("effort", "low"), max_calls_per_day=a.get("max_calls_per_day", 400))

    # ------------------------------------------------------------------ prices
    def _kite(self, now: datetime):
        if self.kite is None and now >= self.kite_retry_at:
            try:
                from shared.broker.kite_client import get_kite
                self.kite = get_kite()
            except Exception as exc:  # noqa: BLE001 - no token yet: news still works
                self.errors["kite"] = type(exc).__name__
                self.kite_retry_at = now + timedelta(minutes=5)
        return self.kite

    def poll_prices(self, now: datetime) -> list[Shock]:
        k = self._kite(now)
        if not k:
            return []
        try:
            raw = k.quote([f"NSE:{s}" for s in self.stocks])
        except Exception as exc:  # noqa: BLE001
            self.errors["quotes"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            if "token" in str(exc).lower():
                self.kite = None
            return []
        self.errors.pop("quotes", None)
        self.errors.pop("kite", None)
        self.quotes = {key.split(":", 1)[1]: Quote(float(v["last_price"]), float(v["ohlc"]["close"] or 0),
                                                   float(v.get("volume") or 0)) for key, v in raw.items()}
        if not in_session(now):
            return []
        shocks = self.detector.update(self.quotes, now)
        if not self.primed:
            self.primed = True
            # Started mid-session: today's existing moves are not news. Note them, alert only new ones.
            if now.time() > (datetime.combine(now.date(), SESSION_OPEN) + timedelta(minutes=2)).time():
                if self.verbose:
                    for sh in shocks:
                        print(f"  (already moving) {sh.symbol:<12} {sh.text}", flush=True)
                return []
        return shocks

    # -------------------------------------------------------------------- news
    def _store(self, it: Item, syms: list[str], pri: str) -> int | None:
        row = self.conn.execute(
            """INSERT INTO news_item (source, ext_id, published_at, symbols, category, headline, body, url, priority)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source, ext_id) DO NOTHING RETURNING id""",
            (it.source, it.ext_id, it.published_at, syms, it.category, it.headline[:1000],
             (it.body or "")[:4000] or None, it.url, pri)).fetchone()
        return row[0] if row else None

    def handle_items(self, items: list[Item], now: datetime, market: bool) -> int:
        c = self.cfg
        n = 0
        for it in items:
            if it.symbol is not None:                       # exchange filing names its stock
                syms = [it.symbol] if it.symbol in self.stocks else []
            else:
                syms = match(it.headline, self.aliases)
            if not syms:
                continue
            if it.symbol is None and any(p.search(it.headline) for p in self.skip):
                continue                                    # scanner lists, price-history pages, live blogs
            pri = priority(it, c.high_categories, c.ignore_categories, c.high_keywords)
            item_id = self._store(it, syms, pri)
            if item_id is None:
                continue                                    # seen before
            ts = it.published_at or now
            fresh = now - ts <= timedelta(minutes=c.max_item_age_minutes)
            backlog = ts < self.started - timedelta(minutes=10)   # from before we started: record, don't alert
            wanted = pri != "IGNORE" and (market or pri == "HIGH" or not c.off_hours_only_high)
            reading, send = None, False
            if fresh and not backlog and wanted:
                if self.ai.enabled:
                    subject = f"{syms[0]} ({self.stocks.get(syms[0], '')})"
                    reading = self.ai.classify(subject, it.source, it.headline, it.body)
                    if reading is not None:
                        save_reading(self.conn, item_id, reading, self.ai.model)
                        send = reading.clear_and_material()
                    else:                                   # reader failed: send as before
                        send = True
                else:                                       # no reader: send every wanted item, as before
                    send = True
            if self.verbose:
                print(f"  {pri:<6} {it.source:<12} {','.join(syms):<22} {it.headline[:70]}"
                      f"{'' if send else '  (no alert)'}" + (f"  [{reading.direction}/{reading.materiality}]" if reading else ""),
                      flush=True)
            if send:
                self.pending.append((_key(it.source, it.ext_id), news_message(it, syms, pri, self.quotes, reading)))
                if self.send:
                    self.conn.execute("UPDATE news_item SET alerted = true WHERE source = %s AND ext_id = %s",
                                      (it.source, it.ext_id))
                n += 1
        return n

    def poll_news(self, now: datetime, market: bool) -> None:
        if self.cfg.sources.get("nse_announcements"):
            try:
                self.handle_items(sources.fetch_nse(), now, market)
                self.errors.pop("NSE", None)
            except Exception as exc:  # noqa: BLE001 - one source failing must not stop the rest
                self.errors["NSE"] = f"{type(exc).__name__}: {str(exc)[:80]}"
        rss_every = self.cfg.poll_seconds["rss_market" if market else "off_hours"]
        if now - self.last_rss >= timedelta(seconds=rss_every):
            self.last_rss = now
            for name, url in (self.cfg.sources.get("rss") or {}).items():
                try:
                    self.handle_items(sources.fetch_rss(name, url), now, market)
                    self.errors.pop(name, None)
                except Exception as exc:  # noqa: BLE001
                    self.errors[name] = f"{type(exc).__name__}: {str(exc)[:80]}"

    # -------------------------------------------------------------------- loop
    def handle_shocks(self, shocks: list[Shock]) -> None:
        by_sym: dict[str, list[Shock]] = {}
        for sh in shocks:
            by_sym.setdefault(sh.symbol, []).append(sh)
            self.conn.execute("INSERT INTO market_shock (symbol, kind, detail) VALUES (%s, %s, %s)",
                              (sh.symbol, sh.kind, json.dumps({**sh.detail, "text": sh.text})))
            if self.verbose:
                print(f"  SHOCK  {sh.symbol:<12} {sh.text}", flush=True)
        require_news = self.cfg.shocks.get("require_news", True)
        for sym, group in by_sym.items():
            news = recent_news(self.conn, sym, self.ai.enabled)
            if not news and require_news:
                continue          # a move with no news: logged above, not sent
            self.pending.append((_key("shock", sym, *[g.kind + json.dumps(g.detail, sort_keys=True) for g in group],
                                      datetime.now(IST).strftime("%Y%m%d%H%M")),
                                 shock_message(group, self.quotes.get(sym), news)))

    def flush(self) -> None:
        msgs, self.pending = self.pending, []
        if not msgs or not self.send:
            for _, m in msgs if not self.send else []:
                print("---\n" + m, flush=True)
            return
        if len(msgs) > self.cfg.digest_over:
            body = f"🗞 <b>{len(msgs)} market alerts</b>\n\n" + "\n\n".join(m for _, m in msgs)
            if len(body) > 3800:
                body = body[:3800] + "\n…"
            enqueue_text(self.conn, "news", _key("digest", *[k for k, _ in msgs]), f"{body}\n{NOTE}")
        else:
            for k, m in msgs:
                enqueue_text(self.conn, "news", k, f"{m}\n{NOTE}")

    def heartbeat(self, market: bool) -> None:
        self.conn.execute("INSERT INTO service_heartbeat (service, at, detail) VALUES ('news_watch', now(), %s) "
                          "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail",
                          (json.dumps({"market": market, "stocks": len(self.stocks), "prices": bool(self.quotes),
                                       "ai_reader": "on" if self.ai.enabled else f"off: {self.ai.error}",
                                       "ai_calls_today": self.ai.calls, "errors": self.errors}),))

    def poll(self, now: datetime | None = None) -> None:
        now = now or datetime.now(IST)
        market = in_session(now)
        self.handle_shocks(self.poll_prices(now) if market else [])
        self.poll_news(now, market)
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
    cfg = Config.load()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "015_news.sql").read_text())
        conn.execute((ROOT / "sql" / "020_news_ai.sql").read_text())
        if a.once:
            w = Watcher(conn, cfg, send=a.send, verbose=True)
            w.started = datetime.now(IST) - timedelta(minutes=cfg.max_item_age_minutes)  # show today's items
            w.last_rss = datetime.min.replace(tzinfo=IST)
            print(f"Watching {len(w.stocks)} stocks ({cfg.universe}), {len(w.aliases)} name patterns", flush=True)
            w.poll()
            print(f"quotes: {len(w.quotes)} · errors: {w.errors or 'none'}")
            return 0
        acquire(conn, "news_watch")
        w = Watcher(conn, cfg)
        print(f"{datetime.now(IST):%H:%M:%S} news watcher: {len(w.stocks)} stocks", flush=True)
        while True:
            try:
                w.poll()
            except Exception as exc:  # noqa: BLE001 - keep watching; report in the heartbeat
                w.errors["loop"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                print(f"{datetime.now(IST):%H:%M:%S} poll failed: {exc}", flush=True)
            market = in_session(datetime.now(IST))
            _time.sleep(cfg.poll_seconds["market" if market else "off_hours"])


if __name__ == "__main__":
    raise SystemExit(main())
