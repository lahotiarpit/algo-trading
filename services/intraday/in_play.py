"""Stocks in play: opening-range breakout PAPER trades on the day's most unusually active F&O stocks.

    .venv/bin/python -m services.intraday.in_play          # long-running (the scheduler runs it)
    .venv/bin/python -m services.intraday.in_play --picks  # print today's picks; records and sends nothing

At 09:20 it ranks the universe by the 09:15 candle's volume / its usual volume (20 sessions) and takes the top 20.
A stock whose candle closed up waits for a break of the candle's high (long); one that closed down waits for a break
of its low (intraday short). Stop = the candle's other side (at least 0.5% away), no target, square-off 15:15.
Settings: config/in_play.yml. Trades go to equity_paper_trade with a note starting 'auto inplay:'; nothing is sent
to Zerodha. One process and one quote call cover every stock.

Fills are meant to be no better than real stop orders: an entry pays the worse of the trigger and the current offer
(bid for a short); a stop pays the worse of the stop and the current bid (offer). A trigger hit while this was not
watching (login missing, Mac asleep) is recorded as MISSED, never backdated. Open trades catch up on missed stops
from the 5-minute candles. The rule is NOT proven: see config/research_round3.yml.
"""
from __future__ import annotations

import argparse
import json
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import escape

import yaml

from services.alerts.outbox import enqueue_text
from services.intraday.score_alerts import load_stocks
from services.options import equity_paper as ep
from shared.utils.settings import ROOT, database_url, load_env

IST = ep.IST
TAG = "auto inplay:"
NOTE = "<i>Paper trades (simulated) testing an unproven rule; not investment advice.</i>"


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "in_play.yml").read_text())


@dataclass(frozen=True)
class Pick:
    symbol: str
    token: int
    side: int                # +1 candle closed up, -1 down, 0 unchanged (not traded)
    rel_vol: float
    high: float
    low: float

    @property
    def trigger(self) -> float:
        return self.high if self.side > 0 else self.low

    @property
    def other(self) -> float:
        return self.low if self.side > 0 else self.high


def rank(candles: dict[str, dict], base: dict[str, float], stocks: dict[str, int], cfg: dict) -> list[Pick]:
    """Top stocks by relative volume of the 09:15 candle. An unchanged candle keeps its place, as in the backtest."""
    out = []
    for s, b in candles.items():
        rv = float(b["volume"]) / base[s] if base.get(s) else 0.0
        if rv >= cfg["min_rel_volume"]:
            o, c = float(b["open"]), float(b["close"])
            out.append(Pick(s, stocks[s], (c > o) - (c < o), rv, float(b["high"]), float(b["low"])))
    return sorted(out, key=lambda p: -p.rel_vol)[:cfg["top"]]


def size(entry: float, other: float, side: int, cfg: dict) -> tuple[int, float]:
    """(shares, stop) for a fill at `entry`."""
    risk = max((entry - other) * side, entry * cfg["min_stop_pct"] / 100)
    return max(1, int(min(cfg["risk_rupees"] / risk, cfg["max_notional"] / entry))), round(entry - side * risk, 2)


def baselines(conn, stocks: dict[str, int], day: date, n: int) -> tuple[dict[str, float], list[str]]:
    """Usual 09:15 candle volume per stock from candle_5m, and the stocks with too little or old data."""
    rows = conn.execute("""
        SELECT instrument_token, avg(volume), count(*), max(d) FROM (
            SELECT instrument_token, volume, (ts AT TIME ZONE 'Asia/Kolkata')::date AS d,
                   row_number() OVER (PARTITION BY instrument_token ORDER BY ts DESC) AS k
            FROM candle_5m WHERE instrument_token = ANY(%s) AND (ts AT TIME ZONE 'Asia/Kolkata')::time = '09:15'
              AND ts >= %s::date - 60 AND (ts AT TIME ZONE 'Asia/Kolkata')::date < %s) x
        WHERE k <= %s GROUP BY 1""", (list(stocks.values()), day, day, n)).fetchall()
    got = {int(t): float(v) for t, v, cnt, last in rows if cnt == n and v and (day - last).days <= 7}
    return {s: got[t] for s, t in stocks.items() if t in got}, [s for s, t in stocks.items() if t not in got]


class InPlay:
    def __init__(self, conn, cfg: dict, kite_factory=None):
        self.conn, self.cfg, self.kite_factory = conn, cfg, kite_factory
        self.stocks = load_stocks(conn, cfg["universe"])
        self.k = None
        self.base: dict[str, float] = {}
        self.base_day: date | None = None
        self.last_poll: datetime | None = None
        self.hi: dict[str, float] = {}                # day high / low per stock at the previous look
        self.lo: dict[str, float] = {}
        self.short: list[str] = []                    # the 09:20 shortlist, and its day
        self.short_day: date | None = None
        self.picked: date | None = None
        self.summed: date | None = None
        self.error = ""
        self._last_req = 0.0
        ep.SQUARE_OFF = cfg["square_off"]             # used by the shared catch-up of missed exits

    # ------------------------------------------------------------------ Kite
    def kite(self):
        if self.k is None:
            if self.kite_factory:
                self.k = self.kite_factory()
            else:
                from shared.broker.market import get_market  # noqa: PLC0415
                self.k = get_market()
        return self.k

    def quotes(self, syms: list[str]) -> dict[str, dict]:
        q = self.kite().quote([f"NSE:{s}" for s in syms])
        return {s: q[f"NSE:{s}"] for s in syms if f"NSE:{s}" in q}

    def candles(self, token: int, start: datetime, end: datetime) -> list[dict]:
        for attempt in range(4):
            wait = self._last_req + self.cfg["request_gap_seconds"] - _time.monotonic()
            if wait > 0:
                _time.sleep(wait)
            self._last_req = _time.monotonic()
            try:
                return self.kite().historical_data(token, start, end, "5minute")
            except Exception as exc:  # noqa: BLE001
                if attempt == 3 or "too many" not in str(exc).lower():
                    raise
                _time.sleep(1)
        return []

    # ------------------------------------------------------------------ picking
    def prepare(self, day: date) -> None:
        if self.base_day == day:
            return
        n = self.cfg["baseline_sessions"]
        self.base, old = baselines(self.conn, self.stocks, day, n)
        for s in old:                                 # not in the database: ask Kite
            try:
                b = self.candles(self.stocks[s], datetime.combine(day - timedelta(days=45), datetime.min.time()),
                                 datetime.combine(day, datetime.min.time()))
            except Exception as exc:  # noqa: BLE001
                if any(w in str(exc).lower() for w in ("token", "api_key")):
                    raise
                print(f"no usual volume for {s}: {type(exc).__name__}", flush=True)
                continue
            v = [float(x["volume"]) for x in b if x["date"].strftime("%H:%M") == "09:15"][-n:]
            if len(v) == n and sum(v) > 0:
                self.base[s] = sum(v) / n
        self.base_day = day
        print(f"usual volume ready for {len(self.base)} of {len(self.stocks)} stocks", flush=True)

    def narrow(self, now: datetime) -> None:
        """09:20: one quote call finds the most active stocks and marks where the day's ranges stand."""
        q = self.quotes(list(self.base))
        rv = {s: float(x.get("volume") or 0) / self.base[s] for s, x in q.items()}
        self.short = sorted(rv, key=rv.get, reverse=True)[:self.cfg["shortlist"]]
        self.short_day, self.last_poll = now.date(), now
        self.note_range(q)

    def find(self, day: date, syms: list[str]) -> tuple[list[Pick], int]:
        """Picks among `syms` from their exact 09:15 candles, and how many candles were available."""
        start = datetime.combine(day, ep.OPEN)
        first = {}
        for s in syms:
            try:
                b = [x for x in self.candles(self.stocks[s], start, start + timedelta(minutes=5))
                     if x["date"].strftime("%Y-%m-%d %H:%M") == f"{day} 09:15"]
            except Exception as exc:  # noqa: BLE001
                if any(w in str(exc).lower() for w in ("token", "api_key")):
                    raise
                print(f"no first candle for {s}: {type(exc).__name__}: {str(exc)[:80]}", flush=True)
                continue
            if b:
                first[s] = b[0]
        return rank(first, self.base, self.stocks, self.cfg), len(first)

    def already_picked(self, day: date) -> bool:
        return bool(self.conn.execute("""SELECT 1 FROM equity_paper_trade WHERE note LIKE %s
            AND (entry_at AT TIME ZONE 'Asia/Kolkata')::date = %s LIMIT 1""", (TAG + "%", day)).fetchone())

    def place(self, picks: list[Pick], now: datetime) -> int:
        """Record a waiting order per pick (entry_limit = trigger, stop_price = the candle's other side)."""
        todo = [p for p in picks if p.side]
        with self.conn.transaction():
            for p in todo:
                qty, _ = size(p.trigger, p.other, p.side, self.cfg)
                tid = self.conn.execute(
                    """INSERT INTO equity_paper_trade (tradingsymbol, instrument_token, qty, entry_limit, stop_price,
                           intraday, status, note, side, entry_at)
                       VALUES (%s,%s,%s,%s,%s,true,'PENDING',%s,%s,%s) RETURNING id""",
                    (p.symbol, p.token, qty, p.trigger, p.other,
                     f"{TAG} first-candle volume {p.rel_vol:.1f}x usual", "LONG" if p.side > 0 else "SHORT",
                     now)).fetchone()[0]
                self.conn.execute("UPDATE equity_paper_trade SET group_id = id WHERE id = %s", (tid,))
        lines = [f"{'🟢 buy above' if p.side > 0 else '🔴 short below'} ₹{p.trigger:,.2f} <b>{escape(p.symbol)}</b> "
                 f"({p.rel_vol:.1f}× usual volume)" for p in todo]
        if lines:
            enqueue_text(self.conn, "paper_equity", f"inplay_picks:{now:%Y%m%d}",
                         "\n".join([f"🎯 <b>Stocks in play</b>: {len(todo)} paper orders waiting until "
                                    f"{self.cfg['last_entry']}", *lines, NOTE]))
        return len(todo)

    # ------------------------------------------------------------------ watching
    def legs(self) -> list[dict]:
        cols = ("id", "sym", "side", "level", "entry", "stop", "status", "entry_at")
        rows = self.conn.execute("""SELECT id, tradingsymbol, side, entry_limit, entry_price, stop_price, status, entry_at
            FROM equity_paper_trade WHERE note LIKE %s AND status IN ('PENDING', 'OPEN') ORDER BY id""",
                                 (TAG + "%",)).fetchall()
        out = [dict(zip(cols, r)) for r in rows]
        for x in out:
            x["side"] = -1 if x["side"] == "SHORT" else 1
            x["level"], x["stop"] = float(x["level"]), float(x["stop"])
        return out

    def note_range(self, quotes: dict[str, dict]) -> None:
        for s, q in quotes.items():
            o = q.get("ohlc") or {}
            if o.get("high") and o.get("low"):
                self.hi[s], self.lo[s] = float(o["high"]), float(o["low"])

    def crossed(self, sym: str, q: dict, level: float, up: bool) -> bool:
        """Has the price reached `level` now, or between the previous look and this one (new day high / low)?"""
        ltp = float(q["last_price"])
        if ltp >= level if up else ltp <= level:
            return True
        o = q.get("ohlc") or {}
        if up:
            h = float(o.get("high") or 0)
            return h > level and h > self.hi.get(sym, level)
        lo = float(o.get("low") or 0)
        return 0 < lo < level and lo < self.lo.get(sym, level)

    def cancel(self, tid: int, why: str) -> None:
        self.conn.execute("UPDATE equity_paper_trade SET status='CANCELLED', exit_reason=%s WHERE id=%s "
                          "AND status='PENDING'", (why, tid))

    def fill(self, x: dict, q: dict, now: datetime) -> None:
        side, sym = x["side"], x["sym"]
        depth = (q.get("depth") or {}).get("sell" if side > 0 else "buy") or [{}]
        px = float(depth[0].get("price") or q["last_price"])
        px = max(px, x["level"]) if side > 0 else min(px, x["level"])
        qty, stop = size(px, x["stop"], side, self.cfg)          # a waiting order's stop_price is the candle's other side
        self.conn.execute("UPDATE equity_paper_trade SET status='OPEN', entry_price=%s, entry_at=%s, qty=%s, "
                          "stop_price=%s WHERE id=%s AND status='PENDING'", (px, now, qty, stop, x["id"]))
        enqueue_text(self.conn, "paper_equity", f"eq_fill:{x['id']}",
                     f"✅ Paper {'BUY' if side > 0 else 'SHORT SELL'} #{x['id']} <b>{escape(sym)}</b> (in play): {qty} @ "
                     f"₹{px:,.2f} · stop ₹{stop:,.2f} · out at {self.cfg['square_off']}\n{NOTE}")
        print(f"{now:%H:%M:%S} FILLED #{x['id']} {sym} {'LONG' if side > 0 else 'SHORT'} {qty} @ {px} stop {stop}",
              flush=True)

    def poll(self, now: datetime) -> None:
        """One look at every waiting and open trade. Raises if prices can't be read; the next look then sees a gap."""
        legs = self.legs()
        if not legs:
            self.last_poll = now
            return
        hhmm = now.strftime("%H:%M")
        gap = self.last_poll is None or (now - self.last_poll).total_seconds() > self.cfg["gap_seconds"]
        if gap:
            for x in legs:
                if x["status"] == "OPEN":
                    since = max(x["entry_at"].astimezone(IST), self.last_poll or x["entry_at"].astimezone(IST))
                    ep.settle_missed(self.conn, self.kite(), [x["id"]], since, now)
            legs = self.legs()
        today = [x for x in legs if x["entry_at"].astimezone(IST).date() == now.date()]
        for x in legs:                                          # left over from a day that ended without us
            if x["status"] == "PENDING" and x not in today:
                self.cancel(x["id"], "NOT_TRIGGERED")
        if not today or not ep.market_open(now):
            self.last_poll = now
            return
        quotes = self.quotes(sorted({x["sym"] for x in today}))
        missed = []
        for x in today:
            q = quotes.get(x["sym"])
            if q is None:
                continue
            side = x["side"]
            if x["status"] == "PENDING":
                hit = self.crossed(x["sym"], q, x["level"], up=side > 0)
                if hit and gap:
                    self.cancel(x["id"], "MISSED")
                    missed.append(x["sym"])
                elif hhmm >= self.cfg["last_entry"]:
                    self.cancel(x["id"], "NOT_TRIGGERED")
                elif hit:
                    self.fill(x, q, now)
                continue
            depth = (q.get("depth") or {}).get("buy" if side > 0 else "sell") or [{}]
            px = float(depth[0].get("price") or q["last_price"])
            if self.crossed(x["sym"], q, x["stop"], up=side < 0):
                ep.close_leg(self.conn, x["id"], min(px, x["stop"]) if side > 0 else max(px, x["stop"]), "STOP", at=now)
            elif hhmm >= self.cfg["square_off"]:
                ep.close_leg(self.conn, x["id"], px, "SQUARE_OFF", at=now)
        self.note_range(quotes)
        self.last_poll = now
        if missed:
            enqueue_text(self.conn, "paper_equity", f"inplay_missed:{now:%Y%m%d%H%M}",
                         f"⏭ Stocks in play: {len(missed)} entries missed (triggered while the watcher was not "
                         f"running): {escape(', '.join(missed))}\n{NOTE}")

    def summary(self, now: datetime) -> None:
        """One message after the square-off."""
        if self.summed == now.date():
            return
        n, wins, stops, pnl = self.conn.execute(
            """SELECT count(*), count(*) FILTER (WHERE pnl > 0), count(*) FILTER (WHERE exit_reason = 'STOP'),
                      coalesce(sum(pnl), 0) FROM equity_paper_trade WHERE note LIKE %s AND status = 'CLOSED'
                 AND (entry_at AT TIME ZONE 'Asia/Kolkata')::date = %s""", (TAG + "%", now.date())).fetchone()
        if n:
            enqueue_text(self.conn, "paper_equity", f"inplay_day:{now:%Y%m%d}",
                         f"🎯 <b>Stocks in play, {now:%d %b}</b>: {n} trades · {wins} winners · {stops} stops · "
                         f"net ₹{float(pnl):,.0f} after charges\n{NOTE}")
        self.summed = now.date()

    def heartbeat(self) -> None:
        legs = self.legs()
        self.conn.execute("INSERT INTO service_heartbeat (service, at, detail) VALUES ('in_play', now(), %s) "
                          "ON CONFLICT (service) DO UPDATE SET at = excluded.at, detail = excluded.detail",
                          (json.dumps({"usual_volume": len(self.base), "error": self.error,
                                       "waiting": [x["sym"] for x in legs if x["status"] == "PENDING"],
                                       "open": [x["sym"] for x in legs if x["status"] == "OPEN"]}),))

    def step(self, now: datetime) -> float:
        """Do what is due at `now`; returns seconds to wait."""
        day, hhmm = now.date(), now.strftime("%H:%M")
        if now.weekday() >= 5:
            return 60
        if hhmm < "09:20":
            self.prepare(day)
            self.poll(now)                                      # settles anything left open from an earlier day
            target = now.replace(hour=9, minute=20, second=1, microsecond=0)
            return min(30.0, max(0.2, (target - now).total_seconds()))
        if self.picked != day and hhmm < self.cfg["last_entry"]:
            if not self.already_picked(day):
                self.prepare(day)
                if hhmm == "09:20" and self.short_day != day:
                    self.narrow(now)
                if self.short_day == day:
                    ready = now.replace(hour=9, minute=20, second=20, microsecond=0)
                    if now < ready:                             # give Kite time to publish the candle
                        return (ready - now).total_seconds()
                    picks, n = self.find(day, self.short)
                    if n < len(self.short) * 0.8 and hhmm < "09:22":
                        return 5
                else:                                           # late start: earlier triggers are missed, not filled
                    self.last_poll = None
                    picks, n = self.find(day, list(self.base))
                print(f"{now:%H:%M:%S} picks: " + (", ".join(f"{p.symbol} {p.rel_vol:.1f}x" for p in picks) or
                                                    "none (holiday?)"), flush=True)
                self.place(picks, now)
            self.picked = day
            return 0
        self.poll(now)
        if hhmm > self.cfg["square_off"] and not self.legs():
            self.summary(now)
        return self.cfg["poll_seconds"] if self.legs() else 30


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--picks", action="store_true", help="print today's picks; records and sends nothing")
    a = ap.parse_args()
    load_env()
    import psycopg  # noqa: PLC0415
    cfg = load_config()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        w = InPlay(conn, cfg)
        if a.picks:
            now = ep.now_ist()
            w.prepare(now.date())
            for p in w.find(now.date(), list(w.base))[0]:
                print(f"{p.symbol:<12} {p.rel_vol:6.1f}x  {'long above' if p.side > 0 else 'short below' if p.side else 'unchanged'} "
                      f"{p.trigger if p.side else ''}")
            return 0
        print(f"{ep.now_ist():%H:%M:%S} stocks in play: {len(w.stocks)} stocks, enabled {cfg['enabled']}", flush=True)
        beat = 0.0
        while True:
            wait = 60.0
            if cfg["enabled"]:
                try:
                    wait = w.step(ep.now_ist())
                    if w.error:
                        print(f"{ep.now_ist():%H:%M:%S} working again", flush=True)
                    w.error = ""
                except Exception as exc:  # noqa: BLE001 - keep running; a long outage is handled as a gap
                    msg = f"{type(exc).__name__}: {str(exc)[:120]}"
                    if msg != w.error:
                        print(f"{ep.now_ist():%H:%M:%S} failed, retrying: {msg}", flush=True)
                    w.error, w.k, wait = msg, None, 5.0          # a new client reads the latest saved login
            if _time.monotonic() - beat > 30:
                w.heartbeat()
                beat = _time.monotonic()
            _time.sleep(wait)


if __name__ == "__main__":
    raise SystemExit(main())
