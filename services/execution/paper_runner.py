"""Paper-trading runner (README §28; quote polling stands in for §13 streaming).

During the NSE session it repeatedly:
  1. polls Kite quotes (read-only REST) for instruments that matter right now
     (approved/open candidates and positions), using each quote's last trade time;
  2. feeds prices to PaperBroker and applies changed orders/fills through the engine;
  3. executes exits decided after yesterday's close (at today's first quote), then
     stop-losses (last price <= stop -> market sell);
  4. cancels unfilled candidates already trading at/below their stop, then submits approved
     candidates (all risk checks and kill switches re-run each time);
  5. expires stale candidates every minute and reconciles every 5 minutes;
  6. sets MAX_DAILY_LOSS / BROKER_DISCONNECTED kill switches when warranted.
After the close: decides next-open exits (close below SMA, time stop) and queues a
Telegram daily summary. On start: rebuilds the paper account and reconciles.

    .venv/bin/python -m services.execution.paper_runner --check   # token, quotes, restore; no loop
    .venv/bin/python -m services.execution.paper_runner           # run (Ctrl-C to stop)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import yaml

from services.alerts.outbox import enqueue_text
from services.execution.engine import ExecutionEngine, MarketState, market_open, utcnow
from services.risk_engine import kill_switch
from services.risk_engine.risk import RiskConfig, RiskEngine
from shared.broker.paper import PaperBroker, PaperConfig
from shared.models.orders import TERMINAL_STATES
from shared.utils.settings import ROOT

IST = ZoneInfo("Asia/Kolkata")
ACTIVE = ("MANUALLY_APPROVED", "RISK_APPROVED", "ORDER_REQUESTED", "OPEN", "PARTIALLY_FILLED",
          "POSITION_OPEN", "EXIT_REQUESTED", "UNKNOWN")


@dataclass
class RunnerConfig:
    starting_capital: float = 1_000_000
    poll_seconds: float = 5.0
    idle_seconds: float = 30.0
    submit_every_s: float = 60.0
    expire_every_s: float = 60.0
    reconcile_every_s: float = 300.0
    disconnect_kill_after_s: float = 300.0
    eod_after: time = time(15, 40)
    exit_ma: int = 50
    max_hold_days: int = 120
    max_daily_loss_pct: float = 1.5


class KiteQuotes:
    """Last price + last trade time from Kite's quote API (read-only). Today's low per instrument
    is kept in ``day_low`` (used to catch a stop breached between polls or before the runner started)."""

    def __init__(self, kite) -> None:
        self.kite = kite
        self.day_low: dict[int, float] = {}

    def quotes(self, symbols: dict[int, str]) -> dict[int, tuple[float, datetime]]:
        keys = {f"NSE:{s}": t for t, s in symbols.items()}
        out, items = {}, list(keys)
        for i in range(0, len(items), 500):
            for k, v in self.kite.quote(items[i:i + 500]).items():
                t, lp, ltt = keys.get(k), v.get("last_price"), v.get("last_trade_time")
                if t is None or not lp:
                    continue
                if isinstance(ltt, datetime):
                    ltt = ltt.replace(tzinfo=IST) if ltt.tzinfo is None else ltt
                else:
                    ltt = utcnow()
                out[t] = (float(lp), ltt.astimezone(timezone.utc))
                low = (v.get("ohlc") or {}).get("low")
                if low:
                    self.day_low[t] = float(low)
        return out


class PaperRunner:
    def __init__(self, conn, engine: ExecutionEngine, quotes, cfg: RunnerConfig, clock=utcnow) -> None:
        self.conn, self.engine, self.quotes, self.cfg, self.clock = conn, engine, quotes, cfg, clock
        self.session_day: date | None = None
        self.eod_done_for: date | None = None
        self.last_quote_ok: datetime | None = None
        self.started_at: datetime = clock()
        self._applied: dict[str, tuple] = {}
        self._last = {"submit": {}, "expire": None, "reconcile": None}
        self._opened_today = False
        self._errors: dict[str, str] = {}

    # ----------------------------------------------------------------- helpers
    def _safe(self, key: str, fn, *args):
        """Run one candidate's action; an error is logged once per (key, message), never stops the tick."""
        try:
            out = fn(*args)
            self._errors.pop(key, None)
            return out
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {str(exc)[:200]}"
            if self._errors.get(key) != msg:
                self._errors[key] = msg
                self._q("INSERT INTO risk_event (severity, rule_code, message, context) VALUES "
                        "('CRITICAL', 'PAPER_RUNNER_ERROR', %s, %s) RETURNING id",
                        (f"{key}: {msg}", json.dumps({"key": key})))
            return None
    def _q(self, sql, params=()):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def _due(self, key: str, now: datetime, every: float, sub=None) -> bool:
        store = self._last[key] if sub is None else self._last[key]
        last = store.get(sub) if sub is not None else store
        if last is None or (now - last).total_seconds() >= every:
            if sub is None:
                self._last[key] = now
            else:
                store[sub] = now
            return True
        return False

    def heartbeat(self, now: datetime, detail: dict) -> None:
        self._q("INSERT INTO service_heartbeat (service, at, detail) VALUES ('paper_runner', %s, %s) "
                "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail RETURNING service",
                (now, json.dumps(detail, default=str)))

    def symbols_of_interest(self) -> dict[int, str]:
        rows = self._q("""SELECT DISTINCT i.instrument_token, i.tradingsymbol FROM instrument i
                          WHERE i.instrument_token IN (
                              SELECT instrument_token FROM trade_candidate WHERE status = ANY(%s)
                              UNION SELECT instrument_token FROM position WHERE broker_mode = 'paper' AND quantity <> 0)""",
                       (list(ACTIVE),))
        return dict(rows)

    def apply_changed_orders(self) -> int:
        n = 0
        for o in self.engine.broker.get_orders():
            sig = (o.state, o.filled_quantity)
            if self._applied.get(o.order_id) != sig:
                self.engine.apply_order_update(o)
                self._applied[o.order_id] = sig
                n += 1
        return n

    # ------------------------------------------------------------------- tick
    def tick(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        today = now.astimezone(IST).date()
        if not market_open(now):
            return {"market_open": False}
        new_session = self.session_day != today
        if new_session:
            self.session_day = today

        syms = self.symbols_of_interest()
        report = {"market_open": True, "symbols": len(syms), "fills_applied": 0, "exits": [], "submitted": []}
        if syms:
            try:
                quotes = self.quotes.quotes(syms)
                self.last_quote_ok = now
            except Exception as exc:  # noqa: BLE001
                report["quote_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
                quotes = {}
                since = self.last_quote_ok or self.started_at   # never succeeded: count from startup
                if (now - since).total_seconds() > self.cfg.disconnect_kill_after_s \
                        and "BROKER_DISCONNECTED" not in kill_switch.active(self.conn):
                    kill_switch.set_switch(self.conn, "BROKER_DISCONNECTED",
                                           f"no quotes since {since:%H:%M:%S} UTC", "paper_runner")
            for t, (px, ts) in quotes.items():
                self.engine.market.update(t, px, ts)
                self.engine.broker.on_price(t, px)
            report["fills_applied"] = self.apply_changed_orders()
        if new_session:
            self.engine.start_session()   # baseline equity AFTER today's first prices
        if syms:
            # Exits decided after yesterday's close: at the first quote of the session.
            for cid, token, reason in self._q(
                    "SELECT id, instrument_token, pending_exit_reason FROM trade_candidate "
                    "WHERE status = 'POSITION_OPEN' AND pending_exit_reason IS NOT NULL"):
                if token in quotes:
                    self._safe(f"exit:{cid}", self.engine.request_exit, cid, reason)
                    if self._q("SELECT status FROM trade_candidate WHERE id = %s", (cid,))[0][0] != "POSITION_OPEN":
                        self._q("UPDATE trade_candidate SET pending_exit_reason = NULL WHERE id = %s RETURNING id",
                                (cid,))
                        report["exits"].append((cid, reason))
            # Stop-losses.
            for cid, token, stop in self._q("SELECT id, instrument_token, stop_price FROM trade_candidate "
                                            "WHERE status = 'POSITION_OPEN'"):
                if token in quotes and quotes[token][0] <= float(stop):
                    self._safe(f"stop:{cid}", self.engine.request_exit, cid, "STOP")
                    report["exits"].append((cid, "STOP"))
            # Unfilled entries whose price traded at/below the stop (now, or earlier today per the
            # quote's day low): the setup is broken, cancel.
            day_low = getattr(self.quotes, "day_low", {})
            for cid, token in self._q("SELECT id, instrument_token FROM trade_candidate "
                                      "WHERE status IN ('RISK_APPROVED', 'MANUALLY_APPROVED', 'OPEN')"):
                if token not in quotes:
                    continue
                low = min(quotes[token][0], day_low.get(token, quotes[token][0]))
                if self._safe(f"stopcheck:{cid}", self.engine.cancel_if_stop_breached, cid, low):
                    report.setdefault("cancelled_stop_breached", []).append(cid)
            # Entries.
            need = "MANUALLY_APPROVED" if self.engine.risk.cfg.require_manual_approval else "RISK_APPROVED"
            for (cid, token) in self._q("SELECT id, instrument_token FROM trade_candidate WHERE status = %s", (need,)):
                if token in quotes and self._due("submit", now, self.cfg.submit_every_s, sub=cid):
                    d = self._safe(f"entry:{cid}", self.engine.submit_entry, cid)
                    if d is not None and d.approved:
                        report["submitted"].append(cid)
            self.apply_changed_orders()

        if self._due("expire", now, self.cfg.expire_every_s):
            report["expired"] = self.engine.expire_stale()
        if self._due("reconcile", now, self.cfg.reconcile_every_s):
            rec = self.engine.reconcile()
            if rec["position_differences"] or rec["not_at_broker"]:
                report["reconcile"] = rec

        eq = self.engine.equity()
        start = self.engine.session_start_equity
        limit = self.cfg.starting_capital * self.cfg.max_daily_loss_pct / 100
        if start is not None and eq - start <= -limit and "MAX_DAILY_LOSS" not in kill_switch.active(self.conn):
            kill_switch.set_switch(self.conn, "MAX_DAILY_LOSS", f"day P&L {eq - start:,.0f} <= -{limit:,.0f}",
                                   "paper_runner")
        report["equity"] = round(eq, 2)
        self.heartbeat(now, report)
        return report

    # ------------------------------------------------------------ end of day
    def end_of_day(self, now: datetime | None = None) -> dict | None:
        now = now or self.clock()
        local = now.astimezone(IST)
        if local.weekday() >= 5 or local.time() < self.cfg.eod_after or self.eod_done_for == local.date():
            return None
        self.eod_done_for = local.date()
        # Fresh quotes AFTER the close: the official close is set in the closing session.
        held = {t: s for t, s in self.symbols_of_interest().items() if t in self.engine.broker.get_positions()}
        if held:
            try:
                for t, (px, ts) in self.quotes.quotes(held).items():
                    self.engine.market.update(t, px, ts)
            except Exception:  # noqa: BLE001 - fall back to the last intraday price
                pass
        decided = []
        for cid, token, symbol, entry_at in self._q(
                """SELECT c.id, c.instrument_token, i.tradingsymbol,
                          (SELECT min(f.filled_at) FROM execution_fill f JOIN broker_order o ON o.id = f.order_id
                           WHERE o.candidate_id = c.id AND o.purpose = 'ENTRY')
                   FROM trade_candidate c JOIN instrument i USING (instrument_token)
                   WHERE c.status = 'POSITION_OPEN' AND c.pending_exit_reason IS NULL"""):
            last = self.engine.market.last_price.get(token)
            closes = [float(c) for (c,) in self._q(
                "SELECT close FROM candle_1d WHERE instrument_token = %s AND ts < %s ORDER BY ts DESC LIMIT %s",
                (token, local.date(), self.cfg.exit_ma - 1))]
            reason = None
            if last is not None and len(closes) == self.cfg.exit_ma - 1:
                sma = (sum(closes) + last) / self.cfg.exit_ma
                if last < sma:
                    reason = f"CLOSE_BELOW_SMA{self.cfg.exit_ma}"
            if reason is None and entry_at is not None:
                held = int(np.busday_count(entry_at.astimezone(IST).date(), local.date())) + 1
                if held >= self.cfg.max_hold_days:
                    reason = "TIME_STOP"
            if reason:
                self._q("UPDATE trade_candidate SET pending_exit_reason = %s WHERE id = %s RETURNING id", (reason, cid))
                decided.append(f"{symbol}: {reason}")
        self._daily_summary(local.date(), decided)
        return {"next_open_exits": decided}

    def _daily_summary(self, day: date, decided: list[str], test: bool = False) -> None:
        eq = self.engine.equity()
        start = self.engine.session_start_equity
        pos = self.engine.broker.get_positions()
        names = dict(self._q("SELECT instrument_token, tradingsymbol FROM instrument WHERE instrument_token = ANY(%s)",
                             (list(pos) or [0],)))
        title = f"📊 <b>{'TEST · ' if test else ''}Paper account, {day:%d %b %Y}</b>"
        lines = [title,
                 f"Equity ₹{eq:,.0f}" + (f" · day {eq - start:+,.0f}" if start is not None else ""),
                 f"Open positions: {len(pos)}"]
        for t, p in pos.items():
            last = self.engine.market.last_price.get(t, p.average_price)
            lines.append(f"  {names.get(t, t)}: {p.quantity} @ {p.average_price:,.2f} → {last:,.2f} "
                         f"({(last / p.average_price - 1) * 100:+.1f}%)")
        closed = self._q("""SELECT count(*) FROM order_event WHERE entity = 'candidate' AND to_state = 'CLOSED'
                            AND (event_at AT TIME ZONE 'Asia/Kolkata')::date = %s""", (day,))[0][0]
        lines.append(f"Closed today: {closed}")
        if decided:
            lines.append("Exits at next open: " + ", ".join(decided))
        blocks = kill_switch.entry_blocks(self.conn, "paper")
        lines.append("New entries: " + ("allowed" if not blocks else "BLOCKED (" + "; ".join(blocks)[:200] + ")"))
        # A test uses a unique key so it never blocks the real end-of-day summary (deduped per day).
        key = f"daily_summary_test:{utcnow():%Y%m%d%H%M%S}" if test else f"daily_summary:{day}"
        enqueue_text(self.conn, "summary", key, "\n".join(lines))

    # ------------------------------------------------------------------- loop
    def run_forever(self) -> None:
        while True:
            now = self.clock()
            try:
                if market_open(now):
                    self.tick(now)
                else:
                    self.end_of_day(now)
                    self.heartbeat(now, {"market_open": False})
            except Exception as exc:  # noqa: BLE001 - keep running; surface the problem
                self._q("INSERT INTO risk_event (severity, rule_code, message, context) VALUES "
                        "('CRITICAL', 'PAPER_RUNNER_ERROR', %s, '{}') RETURNING id",
                        (f"{type(exc).__name__}: {str(exc)[:300]}",))
            _time.sleep(self.cfg.poll_seconds if market_open(now) else self.cfg.idle_seconds)


def build(conn, kite=None) -> PaperRunner:
    bt = yaml.safe_load((ROOT / "config" / "backtest.yml").read_text())
    risk = RiskConfig.from_yaml(ROOT / "config" / "risk.yml")
    cfg = RunnerConfig(starting_capital=float(bt["initial_capital_inr"]), exit_ma=int(bt["strategy"]["exit_ma"]),
                       max_hold_days=int(bt["strategy"]["max_hold_days"]), max_daily_loss_pct=risk.max_daily_loss_pct)
    engine = ExecutionEngine(conn, PaperBroker(PaperConfig()), RiskEngine(risk), MarketState(), actor="paper_runner")
    if kite is None:
        from shared.broker.market import get_market  # noqa: PLC0415
        kite = get_market()
    return PaperRunner(conn, engine, KiteQuotes(kite), cfg)


def main() -> int:
    ap = argparse.ArgumentParser(description="Paper-trading runner")
    ap.add_argument("--check", action="store_true", help="verify token, quotes, restore and reconcile; then exit")
    ap.add_argument("--summary-test", action="store_true", help="queue a TEST daily summary for today; then exit")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415
    from shared.broker.errors import BrokerAuthError  # noqa: PLC0415
    from shared.broker.market import adapter  # noqa: PLC0415
    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    if os.environ.get("BROKER_MODE", "").strip().lower() != "paper":
        print("Refusing: BROKER_MODE must be 'paper'.", file=sys.stderr)
        return 2
    with psycopg.connect(database_url(), autocommit=True) as conn:
        try:
            runner = build(conn)
        except BrokerAuthError as exc:
            conn.execute("INSERT INTO risk_event (severity, rule_code, message, context) VALUES "
                         "('CRITICAL', 'KITE_TOKEN_INVALID', %s, '{}')",
                         (f"{exc}. Run: {adapter().LOGIN_HELP}",))
            print(f"ERROR: {exc}", file=sys.stderr)
            return 3
        if not args.check:
            from shared.utils.singleton import AlreadyRunning, acquire  # noqa: PLC0415
            try:
                acquire(conn, "paper_runner")
            except AlreadyRunning as exc:
                print(f"Not starting: {exc}. Two runners would double-trade.", file=sys.stderr)
                return 3
        restored = runner.engine.restore_paper(runner.cfg.starting_capital)
        rec = runner.engine.reconcile()
        print(f"Paper account restored: {restored}")
        print(f"Reconciliation: {rec}")
        blocks = kill_switch.entry_blocks(conn, "paper")
        print("New entries: " + ("ALLOWED" if not blocks else "BLOCKED: " + "; ".join(blocks)))
        if args.summary_test:
            held = {t: s for t, s in runner.symbols_of_interest().items() if t in runner.engine.broker.get_positions()}
            if held:
                for t, (px, ts) in runner.quotes.quotes(held).items():
                    runner.engine.market.update(t, px, ts)
            runner.engine.start_session()
            runner._daily_summary(utcnow().astimezone(IST).date(), [], test=True)
            print("Test summary queued; the Telegram dispatcher sends it within ~15 seconds.")
            return 0
        if args.check:
            probe = {256265: "NIFTY 50"} | runner.symbols_of_interest()
            try:
                q = runner.quotes.quotes({t: s for t, s in probe.items() if s != "NIFTY 50"} or {})
                q_idx = runner.quotes.kite.quote(["NSE:NIFTY 50"])
                print(f"Quotes OK: NIFTY 50 {q_idx['NSE:NIFTY 50']['last_price']:,.2f}; "
                      f"{len(q)} watched instrument(s) quoted")
            except Exception as exc:  # noqa: BLE001
                print(f"Quote check FAILED: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
                return 4
            print(f"Market open now: {market_open(utcnow())}")
            return 0
        print("Running. Ctrl-C to stop.")
        try:
            runner.run_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
