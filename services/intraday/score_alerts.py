"""Telegram alert when any F&O stock's 7-indicator score first reaches 100 (bullish or bearish).

    .venv/bin/python -m services.intraday.score_alerts               # long-running (the scheduler runs it)
    .venv/bin/python -m services.intraday.score_alerts --once        # scan now, print today's hits, send nothing
    .venv/bin/python -m services.intraday.score_alerts --once --send # scan now and send fresh hits

Every 5 minutes, just after a bar closes (signals on `bar_minutes` bars, 5 or 15, built from 5-minute candles), it ranks the stocks in config/score_alerts.yml `universe` by
% change on the day (one Kite quote call), takes the top 5 gainers and top 5 losers, pulls their 5-minute
candles and computes the research score (services.intraday.vwap_stocks
`scores7`: 15 VWAP + 15 EMA 9/21 + 15 RSI + 20 MACD + 15 ADX/DI + 10 volume + 10 SuperTrend). When the bull
score of a top gainer, or the bear score of a top loser, goes from below 100 to 100 on a closed bar, the
stock is listed in one Telegram message for that bar. Each stock alerts at most once per side per day.
It also watches today's open stock paper trades (equity_paper): a warning when the trade's own score
(bull for a long, bear for a short) falls from 100 to below 100, and once when the opposite score reaches
`turn_level` (default 70).

With `auto_trade.enabled`, each fresh hit (bar up to `last_entry_bar`) also opens a PAPER trade through
services.options.equity_paper (a separate process per trade, which fills at the live offer/bid and then
manages stop, target and the intraday square-off, `square_off` in the config): buy for a bull hit, intraday short for a bear hit;
`risk_rupees` / stop distance shares (else `qty`, or `low_price_qty` below `low_price`); stop at the 3-bar low/high, target 2R. Nothing is
sent to Zerodha.
The score7 rule lost money after costs in the pre-registered backtest; the message says so.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import time as _time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from html import escape

import pandas as pd
import yaml

from services.alerts.outbox import enqueue_text
from services.commodities.core import IST
from services.intraday.vwap_stocks import add_indicators, load_cfg as load_research_cfg, scores7
from shared.utils.settings import ROOT, database_url, load_env

NOTE = ("<i>7-indicator score; it lost money after costs in our backtests (5-min bars −0.12R, 15-min −0.07R a trade). "
        "Alerts and paper trades only, not investment advice.</i>")
BAR = timedelta(minutes=5)          # Kite candles are fetched as 5-minute bars


def to_bars(df5: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """5-minute bars -> `minutes` bars from 09:15 each session, keeping only bars whose 5-minute parts are all in."""
    if minutes == 5 or df5.empty:
        return df5
    d = df5.set_index("ts")
    parts = []
    for day, x in d.groupby(d.index.date):
        g = x.resample(f"{minutes}min", origin=pd.Timestamp(f"{day} 09:15"))
        b = g.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        parts.append(b[g["close"].count() == minutes // 5])
    return pd.concat(parts).rename_axis("ts").reset_index()


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "score_alerts.yml").read_text())


@dataclass(frozen=True)
class Hit:
    symbol: str
    side: int                # +1 bull, -1 bear
    bar: pd.Timestamp        # bar start (IST, naive)
    close: float
    prev_close: float | None
    vwap: float
    rsi: float
    rel_vol: float
    mover: str = ""          # e.g. "#2 gainer"
    low_n: float = float("nan")   # lowest low of the last `stop_bars` bars up to this one (long stop)
    high_n: float = float("nan")  # highest high of the same bars (short stop)

    @property
    def change_pct(self) -> float | None:
        return (self.close / self.prev_close - 1) * 100 if self.prev_close else None


def to_frame(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(rows)
    ts = pd.to_datetime(df["date"])
    if ts.dt.tz is not None:
        ts = ts.dt.tz_convert(IST).dt.tz_localize(None)
    return df.assign(ts=ts)[["ts", "open", "high", "low", "close", "volume"]].astype({"volume": float})


def closed(df5: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Only bars that have finished (start + 5 min <= now)."""
    return df5[df5["ts"] + BAR <= pd.Timestamp(now)]


def find_hits(symbol: str, df5: pd.DataFrame, rc: dict, day: date, first_bar: str, last_bar: str,
              stop_bars: int = 3) -> list[Hit]:
    """Bars of `day` (within first..last bar start) where the bull or bear score goes from < 100 to 100."""
    if len(df5) < 30:
        return []
    df = add_indicators(df5.reset_index(drop=True), rc)
    bull, bear = scores7(df)
    prior = df.loc[df["day"] < day, "close"]
    prev_close = float(prior.iloc[-1]) if len(prior) else None
    lo, hi = df["low"].rolling(stop_bars).min(), df["high"].rolling(stop_bars).max()
    win = (df["day"] == day) & (df["hhmm"] >= first_bar) & (df["hhmm"] <= last_bar)
    out = []
    for side, s in ((1, bull), (-1, bear)):
        first = win & (s == 100) & (s.shift(1) < 100)
        for i in df.index[first]:
            r = df.loc[i]
            out.append(Hit(symbol, side, r["ts"], float(r["close"]), prev_close, float(r["vwap"]),
                           float(r["rsi"]), float(r["rel_vol"]) if pd.notna(r["rel_vol"]) else float("nan"),
                           low_n=float(lo[i]), high_n=float(hi[i])))
    return sorted(out, key=lambda h: h.bar)


@dataclass(frozen=True)
class Trade:
    """An open stock paper trade (services.options.equity_paper), one per group of legs."""
    id: int
    symbol: str
    token: int
    side: int                # +1 long, -1 short
    entry: float
    entry_at: pd.Timestamp   # IST, naive
    stop: float | None
    target: float | None


def open_trades(conn, day: date) -> list[Trade]:
    rows = conn.execute("""SELECT DISTINCT ON (coalesce(group_id, id)) coalesce(group_id, id), tradingsymbol,
                                  instrument_token, side, entry_price, entry_at AT TIME ZONE 'Asia/Kolkata',
                                  stop_price, target_price
                           FROM equity_paper_trade
                           WHERE status = 'OPEN' AND (entry_at AT TIME ZONE 'Asia/Kolkata')::date = %s
                             AND coalesce(note, '') NOT LIKE 'auto inplay:%%'      -- not a score trade
                           ORDER BY coalesce(group_id, id), id""", (day,)).fetchall()
    return [Trade(int(r[0]), r[1], int(r[2]), -1 if r[3] == "SHORT" else 1, float(r[4]), pd.Timestamp(r[5]),
                  float(r[6]) if r[6] is not None else None, float(r[7]) if r[7] is not None else None) for r in rows]


def trade_events(t: Trade, df5: pd.DataFrame, rc: dict, turn_level: int = 70,
                 bar: timedelta = BAR) -> list[tuple[str, str]]:
    """Warnings on the LAST closed bar for an open trade: (dedupe key, message).

    drop:  the trade's own score (bull for a long, bear for a short) fell from 100 to below 100;
    turn:  the opposite score reached `turn_level` (once per trade) - the setup has flipped.
    Only bars that closed after the entry count.
    """
    if len(df5) < 30:
        return []
    df = add_indicators(df5.reset_index(drop=True), rc)
    bull, bear = scores7(df)
    own, opp = (bull, bear) if t.side > 0 else (bear, bull)
    i = df.index[-1]
    r = df.loc[i]
    if r["ts"] + bar <= t.entry_at:
        return []
    words = ("bull", "bear") if t.side > 0 else ("bear", "bull")
    head = (f"<b>{escape(t.symbol)}</b> (paper {'LONG' if t.side > 0 else 'SHORT'} #{t.id} from ₹{t.entry:,.2f})")
    pnl = (float(r["close"]) - t.entry) * t.side
    state = (f"now ₹{r['close']:,.2f} ({'+' if pnl >= 0 else '−'}₹{abs(pnl):,.2f}/share) · VWAP {r['vwap']:,.2f} · "
             f"RSI {r['rsi']:.0f} · bull {bull[i]} / bear {bear[i]}")
    levels = " · ".join(x for x in (f"stop ₹{t.stop:,.2f}" if t.stop is not None else "",
                                      f"target ₹{t.target:,.2f}" if t.target is not None else "") if x)
    out = []
    if i > 0 and own[i - 1] == 100 and own[i] < 100:
        out.append((f"scoredrop:{t.id}:{r['ts']:%Y%m%d%H%M}",
                    f"⚠️ {head}: {words[0]} score fell 100 → {own[i]} on the {r['ts']:%H:%M} bar\n{state}\n"
                    f"{levels} still in place."))
    if opp[i] >= turn_level and (i == 0 or opp[i - 1] < turn_level):
        out.append((f"scoreturn:{t.id}",
                    f"🔻 {head}: score turned against the trade, {words[1]} {opp[i]} on the {r['ts']:%H:%M} bar\n"
                    f"{state}\n{levels} still in place."))
    return out


@dataclass(frozen=True)
class Plan:
    symbol: str
    side: int
    qty: int
    price: float             # current price the levels are measured from
    limit: float
    stop: float
    target: float


def plan_trade(h: Hit, price: float, at: dict) -> tuple[Plan | None, str]:
    """Paper trade for a hit at `price`, or (None, reason it is skipped)."""
    side = h.side
    stop = h.low_n if side > 0 else h.high_n
    if not price or math.isnan(stop):
        return None, "no price or stop"
    risk = (price - stop) * side
    if risk <= 0:
        return None, f"price ₹{price:,.2f} already beyond the 3-bar {'low' if side > 0 else 'high'} ₹{stop:,.2f}"
    if risk < price * at["min_stop_pct"] / 100:
        risk = price * at["min_stop_pct"] / 100
    if risk > price * at["max_stop_pct"] / 100:
        return None, f"stop {risk / price * 100:.2f}% away, wider than {at['max_stop_pct']}%"
    if at.get("risk_rupees"):                                # fixed-risk sizing: every stop costs ~the same
        qty = int(at["risk_rupees"] // risk)
        if qty < 1:
            return None, f"₹{risk:,.2f} risk a share is more than the ₹{at['risk_rupees']:,} risk a trade"
    else:
        qty = at["low_price_qty"] if price < at["low_price"] else at["qty"]
    if at.get("max_notional"):                               # cap the position value (limits slippage on big quantities)
        qty = min(qty, int(at["max_notional"] // price))
        if qty < 1:
            return None, f"one share at ₹{price:,.2f} is more than the ₹{at['max_notional']:,} position cap"
    slack = at["fill_slack_pct"] / 100
    tick = lambda x: round(round(x / 0.05) * 0.05, 2)       # NSE tick 0.05
    return Plan(h.symbol, side, qty, price, tick(price * (1 + slack * side)), tick(price - risk * side),
                tick(price + at["target_r"] * risk * side)), ""


def spawn_trade(p: Plan, wait_min: float, square_off: str | None = None) -> int:
    """Start an equity_paper buy/sell in its own session (survives this service stopping); returns its pid."""
    cmd = "buy" if p.side > 0 else "sell"
    log = ROOT / "logs" / "options" / f"equity-{p.symbol}-auto-{datetime.now(IST):%Y%m%d-%H%M%S}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    args = [str(ROOT / ".venv" / "bin" / "python"), "-u", "-m", "services.options.equity_paper", cmd, p.symbol,
            "--limit", f"{p.limit:.2f}", "--qty", str(p.qty), "--stop", f"{p.stop:.2f}",
            "--targets", f"{p.target:.2f}", "--intraday", "--wait-min", str(wait_min),
            "--note", f"auto score100: {cmd} {p.symbol} near {p.price:.2f}"]
    if square_off:
        args += ["--square-off", square_off]
    with open(log, "ab") as fh:
        return subprocess.Popen(args, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True).pid


def hit_line(h: Hit) -> str:
    icon, word = ("🟢", "BULL") if h.side > 0 else ("🔴", "BEAR")
    chg = f" ({h.change_pct:+.1f}%)" if h.change_pct is not None else ""
    vol = f" · vol {h.rel_vol:.1f}×" if h.rel_vol == h.rel_vol else ""
    tag = f" · {h.mover} of the day" if h.mover else ""
    return (f"{icon} <b>{escape(h.symbol)}</b> {word} ₹{h.close:,.2f}{chg} · VWAP {h.vwap:,.2f} · "
            f"RSI {h.rsi:.0f}{vol}{tag}")


def message(bar: pd.Timestamp, hits: list[Hit], rule_last_bar: str, minutes: int = 5) -> str:
    late = (f" (after the {rule_last_bar} entry cut-off used in the backtest)"
            if bar.strftime("%H:%M") > rule_last_bar else "")
    head = f"📊 <b>Score 100</b> on the {bar:%H:%M} {minutes}-min bar{late}"
    return "\n".join([head, *[hit_line(h) for h in hits], NOTE])


def top_movers(quotes: dict, stocks: dict[str, int], n: int) -> dict[str, tuple[int, str]]:
    """Top n gainers and n losers by % change from the previous close: symbol -> (side, label)."""
    chg = {}
    for s in stocks:
        q = quotes.get(f"NSE:{s}") or {}
        prev, last = (q.get("ohlc") or {}).get("close"), q.get("last_price")
        if prev and last:
            chg[s] = last / prev - 1
    ranked = sorted(chg, key=chg.get)
    out = {s: (-1, f"#{i + 1} loser") for i, s in enumerate(ranked[:n]) if chg[s] < 0}
    out |= {s: (1, f"#{i + 1} gainer") for i, s in enumerate(reversed(ranked[-n:])) if chg[s] > 0}
    return out


def load_stocks(conn, universe: str) -> dict[str, int]:
    rows = conn.execute("""SELECT i.tradingsymbol, i.instrument_token FROM universe_member u
                           JOIN instrument i USING (instrument_token)
                           WHERE u.universe = %s AND u.valid_to IS NULL AND i.exchange = 'NSE'
                             AND i.segment = 'NSE' AND i.instrument_type = 'EQ' AND i.active
                           ORDER BY 1""", (universe,)).fetchall()
    return {s: int(t) for s, t in rows}


def in_session(now: datetime) -> bool:
    return now.weekday() < 5 and "09:15" <= now.strftime("%H:%M") <= "15:35"


class ScoreWatch:
    def __init__(self, conn, cfg: dict, kite_factory=None):
        self.conn, self.cfg = conn, cfg
        self.rc = load_research_cfg()
        self.stocks = load_stocks(conn, cfg["universe"])
        self.kite_factory = kite_factory
        self.hist: dict[str, pd.DataFrame] = {}
        self.hist_day: date | None = None
        self.sent: set[tuple[date, str, int]] = set()
        self.errors: dict[str, str] = {}
        self.last_bar: str | None = None
        self.hits_today = 0
        self._last_req = 0.0
        self.movers: dict[str, tuple[int, str]] = {}
        self.trades: list[str] = []
        self.prices: dict[str, float] = {}
        self.auto: list[str] = []
        self.spawn = spawn_trade
        self.minutes = int(cfg.get("bar_minutes", 5))      # signal bars: 5 or 15 minutes, built from 5-minute candles
        self.bar = timedelta(minutes=self.minutes)

    def _kite(self):
        if self.kite_factory:
            return self.kite_factory()
        from shared.broker.market import get_market  # noqa: PLC0415
        return get_market()

    def _get(self, k, token: int, start: datetime, end: datetime) -> pd.DataFrame:
        gap = self.cfg.get("request_gap_seconds", 0)          # Kite: 3 historical requests a second
        wait = self._last_req + gap - _time.monotonic()
        if wait > 0:
            _time.sleep(wait)
        self._last_req = _time.monotonic()
        return to_frame(k.historical_data(token, start, end, "5minute"))

    def _history(self, k, sym: str, day: date) -> pd.DataFrame:
        """Prior sessions of one stock, fetched once a day (warm-up for EMAs, ADX and the volume baseline)."""
        if self.hist_day != day:
            self.hist, self.hist_day = {}, day
            self.sent = {x for x in self.sent if x[0] == day}
        if sym not in self.hist:
            start = datetime.combine(day - timedelta(days=self.cfg["history_days"]), datetime.min.time())
            end = datetime.combine(day - timedelta(days=1), datetime.max.time()).replace(microsecond=0)
            self.hist[sym] = self._get(k, self.stocks[sym], start, end)
        return self.hist[sym]

    def scan(self, now: datetime) -> list[Hit]:
        """Score-100 hits of today so far among the day's top movers: bull for gainers, bear for losers."""
        day = now.date()
        k = self._kite()
        syms = list(self.stocks)
        quotes = {}
        for i in range(0, len(syms), 400):
            quotes |= k.quote([f"NSE:{s}" for s in syms[i:i + 400]])
        self.movers = top_movers(quotes, self.stocks, self.cfg.get("top_movers", 5))
        self.prices = {s: float(quotes[f"NSE:{s}"]["last_price"]) for s in self.movers}
        start = datetime.combine(day, datetime.min.time()).replace(hour=9, minute=15)
        hits: list[Hit] = []
        for sym, (side, label) in self.movers.items():
            tok = self.stocks[sym]
            try:
                hist = self._history(k, sym, day)
                today = closed(self._get(k, tok, start, now), now)
            except Exception as exc:  # noqa: BLE001
                self.errors[sym] = f"today: {type(exc).__name__}: {str(exc)[:80]}"
                continue
            self.errors.pop(sym, None)
            if today.empty:
                continue
            df = to_bars(pd.concat([hist, today], ignore_index=True), self.minutes)
            if df.empty or df["ts"].iloc[-1].date() != day:
                continue
            self.last_bar = max(self.last_bar or "", df["ts"].iloc[-1].strftime("%H:%M"))
            hits += [replace(h, mover=label) for h in
                     find_hits(sym, df, self.rc, day, self.cfg["first_bar"], self.cfg["last_bar"],
                               (self.cfg.get("auto_trade") or {}).get("stop_bars", 3)) if h.side == side]
        return sorted(hits, key=lambda h: h.bar)

    def fresh(self, hits: list[Hit], now: datetime) -> list[Hit]:
        """Hits not yet sent whose bar closed within `fresh_minutes`."""
        limit = pd.Timestamp(now) - timedelta(minutes=self.cfg["fresh_minutes"])
        out = []
        for h in hits:
            key = (h.bar.date(), h.symbol, h.side)
            if key in self.sent or h.bar + self.bar < limit:
                continue
            out.append(h)
        return out

    def send(self, hits: list[Hit]) -> int:
        by_bar: dict[pd.Timestamp, list[Hit]] = {}
        for h in hits:
            by_bar.setdefault(h.bar, []).append(h)
        n = 0
        for bar, group in sorted(by_bar.items()):
            group.sort(key=lambda h: (-h.side, h.symbol))
            cap = self.cfg.get("max_per_message", 25)
            for i in range(0, len(group), cap):
                part = group[i:i + cap]
                ids = ",".join(f"{h.symbol}{h.side:+d}" for h in part)
                key = f"score100:{bar:%Y%m%d%H%M}:{hashlib.sha1(ids.encode()).hexdigest()[:12]}"
                enqueue_text(self.conn, "score_alert", key, message(bar, part, self.cfg["rule_last_bar"], self.minutes))
                n += 1
            for h in group:
                self.sent.add((h.bar.date(), h.symbol, h.side))
        self.hits_today += len(hits)
        return n

    def auto_trade(self, hits: list[Hit], now: datetime) -> list[Plan]:
        """Open a paper trade for each fresh hit (see module docstring); skips are reported on Telegram."""
        at = self.cfg.get("auto_trade") or {}
        if not at.get("enabled"):
            return []
        day = now.date()
        busy = {r[0] for r in self.conn.execute(
            """SELECT tradingsymbol FROM equity_paper_trade WHERE status IN ('OPEN', 'PENDING')
               OR (note LIKE 'auto score100:%%' AND (coalesce(entry_at, now()) AT TIME ZONE 'Asia/Kolkata')::date = %s)""",
            (day,)).fetchall()}
        done = self.conn.execute(
            """SELECT count(DISTINCT coalesce(group_id, id)) FROM equity_paper_trade WHERE note LIKE 'auto score100:%%'
               AND (coalesce(entry_at, now()) AT TIME ZONE 'Asia/Kolkata')::date = %s""", (day,)).fetchone()[0]
        out = []
        for h in hits:
            why = ""
            if h.bar.strftime("%H:%M") > at["last_entry_bar"]:
                why = f"after the {at['last_entry_bar']} entry cut-off"
            elif h.symbol in busy:
                why = "already has a paper trade today"
            elif done + len(out) >= at["max_trades_per_day"]:
                why = f"daily cap of {at['max_trades_per_day']} auto trades reached"
            plan = None
            if not why:
                plan, why = plan_trade(h, self.prices.get(h.symbol, h.close), at)
            if plan is None:
                enqueue_text(self.conn, "score_alert", f"autoskip:{day:%Y%m%d}:{h.symbol}:{h.side}",
                             f"⏭ Auto paper trade skipped: <b>{escape(h.symbol)}</b> "
                             f"{'BULL' if h.side > 0 else 'BEAR'} ({escape(why)})")
                continue
            pid = self.spawn(plan, at["wait_min"], at.get("square_off"))
            busy.add(h.symbol)
            out.append(plan)
            self.auto.append(h.symbol)
            print(f"{now:%H:%M:%S} AUTO {'BUY' if plan.side > 0 else 'SELL'} {plan.symbol} x{plan.qty} "
                  f"limit {plan.limit} stop {plan.stop} target {plan.target} (pid {pid})", flush=True)
        return out

    def check_trades(self, now: datetime) -> list[str]:
        """Warn about open paper trades whose score has dropped or turned (latest closed bar only)."""
        day = now.date()
        trades = open_trades(self.conn, day)
        self.trades = [t.symbol for t in trades]
        if not trades:
            return []
        k = self._kite()
        start = datetime.combine(day, datetime.min.time()).replace(hour=9, minute=15)
        limit = pd.Timestamp(now) - timedelta(minutes=self.cfg["fresh_minutes"])
        sent = []
        for t in trades:
            self.stocks.setdefault(t.symbol, t.token)
            try:
                hist = self._history(k, t.symbol, day)
                today = closed(self._get(k, t.token, start, now), now)
            except Exception as exc:  # noqa: BLE001
                self.errors[t.symbol] = f"trade: {type(exc).__name__}: {str(exc)[:80]}"
                continue
            df = to_bars(pd.concat([hist, today], ignore_index=True), self.minutes)
            if df.empty or df["ts"].iloc[-1] + self.bar < limit:
                continue
            for key, body in trade_events(t, df, self.rc, self.cfg.get("turn_level", 70), self.bar):
                enqueue_text(self.conn, "score_alert", key, f"{body}\n<i>Paper trade; alert only, not investment advice.</i>")
                sent.append(key)
        return sent

    def heartbeat(self) -> None:
        self.conn.execute("INSERT INTO service_heartbeat (service, at, detail) VALUES ('score_alerts', now(), %s) "
                          "ON CONFLICT (service) DO UPDATE SET at = excluded.at, detail = excluded.detail",
                          (json.dumps({"stocks": len(self.stocks), "movers": sorted(self.movers), "trades": self.trades,
                                       "last_bar": self.last_bar, "auto_trades": self.auto,
                                       "alerts_today": self.hits_today, "errors": len(self.errors)}),))

    def poll(self, now: datetime) -> list[Hit]:
        new = self.fresh(self.scan(now), now)
        if new:
            self.send(new)
            try:
                self.auto_trade(new, now)
            except Exception as exc:  # noqa: BLE001 - alerts must keep running
                self.errors["auto"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                print(f"{now:%H:%M:%S} auto trade failed: {exc}", flush=True)
        try:
            self.check_trades(now)
        except Exception as exc:  # noqa: BLE001 - the mover alerts must keep running
            self.errors["trades"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        self.heartbeat()
        return new


def next_wake(now: datetime, delay_s: float) -> datetime:
    """Next 5-minute boundary plus `delay_s`."""
    ref = now - timedelta(seconds=delay_s)
    base = ref.replace(second=0, microsecond=0)
    return base + timedelta(minutes=5 - base.minute % 5, seconds=delay_s)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--once", action="store_true", help="scan now and print today's hits")
    ap.add_argument("--send", action="store_true", help="with --once: also send fresh hits")
    a = ap.parse_args()
    load_env()
    import psycopg  # noqa: PLC0415
    cfg = load_config()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        w = ScoreWatch(conn, cfg)
        if a.once:
            now = datetime.now(IST).replace(tzinfo=None)
            hits = w.scan(now)
            for h in hits:
                print(f"{h.bar:%H:%M} {'BULL' if h.side > 0 else 'BEAR'} {h.symbol:<12} {h.close:>10.2f} "
                      f"{h.change_pct if h.change_pct is not None else float('nan'):+6.2f}%  rsi {h.rsi:.0f}  vol {h.rel_vol:.1f}x")
            print("movers now:", ", ".join(f"{s} {lab}" for s, (_, lab) in w.movers.items()))
            print(f"{len(hits)} matching hits today; errors {len(w.errors)}")
            k = w._kite()
            start = datetime.combine(now.date(), datetime.min.time()).replace(hour=9, minute=15)
            for t in open_trades(conn, now.date()):
                df = add_indicators(to_bars(pd.concat([w._history(k, t.symbol, now.date()),
                                                       closed(w._get(k, t.token, start, now), now)], ignore_index=True),
                                            w.minutes), w.rc)
                bull, bear = scores7(df)
                print(f"open #{t.id} {t.symbol} {'LONG' if t.side > 0 else 'SHORT'}: last bar {df.hhmm.iloc[-1]} "
                      f"bull {bull.iloc[-1]} bear {bear.iloc[-1]}")
            if a.send:
                new = w.fresh(hits, now)
                w.send(new)
                print(f"sent {len(new)} fresh hits")
            return 0
        print(f"{datetime.now(IST):%H:%M:%S} score alerts: {len(w.stocks)} stocks ({cfg['universe']})", flush=True)
        while True:
            now = datetime.now(IST).replace(tzinfo=None)
            if not in_session(now):
                w.heartbeat()
                _time.sleep(60)
                continue
            wake = next_wake(now, cfg["poll_delay_seconds"])
            _time.sleep(max(0.0, (wake - now).total_seconds()))
            now = datetime.now(IST).replace(tzinfo=None)
            try:
                new = w.poll(now)
                print(f"{now:%H:%M:%S} scanned {len(w.stocks)}; new alerts {len(new)}; errors {len(w.errors)}",
                      flush=True)
            except Exception as exc:  # noqa: BLE001 - keep running; next bar retries
                w.errors["loop"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                print(f"{now:%H:%M:%S} scan failed: {exc}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
