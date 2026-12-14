"""Live rule-driven OPTION paper trades: a 5-minute rule on futures fires -> buy the first out-of-the-money option.

    .venv/bin/python -u -m services.options.strategy_paper              # run today's sessions (until 23:45 IST)
    .venv/bin/python -m services.options.strategy_paper --replay 2026-12-11   # show which bars would have fired
    .venv/bin/python -m services.options.strategy_paper --list

Simulated only: nothing is sent to Zerodha. Rules are the research versions (services.intraday.vwap_stocks
`cross`, services.intraday.mtbpm without the stock-vs-NIFTY condition), with the session times of each exchange.
Entry: best offer of the option just after the signal bar closes. Exit: best bid when the futures reach the
rule's stop or 2R target, or at square-off. One trade per instrument per day, 1 lot. These rules LOST money in the
pre-registered stock backtests; this runner is for observing them live, not evidence that they work.
"""
from __future__ import annotations

import argparse
import json
import time as _time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from services.alerts.outbox import enqueue_text
from services.commodities.core import IST
from services.feature_engine import indicators as ind
from services.intraday.mtbpm import align
from services.intraday.vwap_stocks import add_indicators, load_cfg, signals as rule_signals
from services.options.live_quote import LiveQuotes
from shared.utils.settings import ROOT, database_url, load_env

NOTE = "<i>Paper trade (simulated), not investment advice.</i>"
MIN_STOP_PCT, MAX_STOP_PCT, TARGET_R = 0.2, 1.5, 2.0


@dataclass(frozen=True)
class Inst:
    key: str                 # display name
    strategy: str            # ema_cross | mtbpm
    exchange: str            # NFO | BFO | MCX (futures and options)
    name: str                # underlying name in the instrument list
    ref_quote: str | None    # quote used to pick the OTM strike (None: the option's own underlying futures)
    session_start: str
    last_signal: str
    square_off: str
    multiplier: float        # rupees per premium point per Kite lot unit (MCX quotes per 10 g / per barrel)


INSTRUMENTS = [
    Inst("GOLDM", "ema_cross", "MCX", "GOLDM", None, "09:00", "23:00", "23:30", 10),
    Inst("NIFTY", "mtbpm", "NFO", "NIFTY", "NSE:NIFTY 50", "09:15", "14:40", "15:15", 1),
    Inst("SENSEX", "mtbpm", "BFO", "SENSEX", "BSE:SENSEX", "09:15", "14:40", "15:15", 1),
    Inst("CRUDEOIL", "mtbpm", "MCX", "CRUDEOIL", None, "09:00", "23:00", "23:30", 100),
]


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def option_fees(exchange: str, premium_value: float, is_buy: bool) -> float:
    """Approximate Zerodha option charges for one order (VERIFY): Rs 20 + exchange + SEBI + STT/CTT or stamp + GST."""
    txn = premium_value * (0.000418 if exchange == "MCX" else 0.0003503 if exchange == "NFO" else 0.000325)
    sebi = premium_value * 1e-6
    tax = premium_value * 0.00003 if is_buy else premium_value * (0.0005 if exchange == "MCX" else 0.001)
    return round(20 + txn + sebi + tax + 0.18 * (20 + txn + sebi), 2)


# ------------------------------------------------------------------ bars and rules
def session_bars(df5: pd.DataFrame, minutes: int, start: str) -> pd.DataFrame:
    if minutes == 5:
        return df5
    d = df5.set_index("ts")
    parts = [x.resample(f"{minutes}min", origin=pd.Timestamp(f"{day} {start}")).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
        for day, x in d.groupby(d.index.date)]
    return pd.concat(parts).reset_index().rename(columns={"index": "ts"})


def cross_frame(df5: pd.DataFrame, c: dict, inst: Inst) -> tuple[pd.DataFrame, pd.Series]:
    df = add_indicators(df5, c)
    return df, rule_signals(df, c, "cross", inst.last_signal)


def mtbpm_frame(df5: pd.DataFrame, c: dict, inst: Inst) -> tuple[pd.DataFrame, pd.Series]:
    f = add_indicators(df5, c)
    f["atr"] = ind.wilder(ind.true_range(f.high, f.low, f.close), 14)
    f["vol_avg20"] = f.volume.shift(1).rolling(20, min_periods=20).mean()
    f["prev_high"], f["prev_low"] = f.high.shift(1), f.low.shift(1)
    f["clv"] = ((f.close - f.low) / (f.high - f.low).replace(0, np.nan)).fillna(0.5)

    def htf(m):
        b = session_bars(df5, m, inst.session_start)
        b["ema20"], b["ema50"] = ind.ema(b.close, 20), ind.ema(b.close, 50)
        b["ema20_prev"], b["rsi"] = b.ema20.shift(1), ind.rsi(b.close, 14)
        b["low_min4"] = (b.low / b.ema20).rolling(4, min_periods=4).min()
        b["high_max4"] = (b.high / b.ema20).rolling(4, min_periods=4).max()
        b["avail"] = b.ts + pd.Timedelta(minutes=m)
        return b
    f = align(f, htf(60), "h_", ["close", "ema20", "ema50", "ema20_prev"])
    f = align(f.drop(columns=["bar_end"]), htf(15), "q_", ["close", "ema20", "rsi", "low_min4", "high_max4"])
    win = (f.hhmm >= "09:30") & (f.hhmm <= inst.last_signal) & (f.day == f.day.shift(1))
    vol = f.volume > 1.5 * f.vol_avg20
    long = (win & (f.h_ema20 > f.h_ema50) & (f.h_ema20 > f.h_ema20_prev) & (f.h_close > f.h_ema20)
            & (f.q_low_min4 <= 1.001) & (f.q_close > f.q_ema20) & (f.q_rsi > 45)
            & (f.close > f.prev_high) & (f.clv >= 0.75) & vol & (f.close > f.vwap))
    short = (win & (f.h_ema20 < f.h_ema50) & (f.h_ema20 < f.h_ema20_prev) & (f.h_close < f.h_ema20)
             & (f.q_high_max4 >= 0.999) & (f.q_close < f.q_ema20) & (f.q_rsi < 55)
             & (f.close < f.prev_low) & (f.clv <= 0.25) & vol & (f.close < f.vwap))
    return f, pd.Series(np.where(long, 1, np.where(short, -1, 0)), index=f.index)


def frame(df5, c, inst):
    return (cross_frame if inst.strategy == "ema_cross" else mtbpm_frame)(df5, c, inst)


def stop_for(f: pd.DataFrame, i: int, side: int, entry: float, inst: Inst) -> float | None:
    """The rule's stop: 3-bar low/high (cross) or 1.5 x ATR (MTBPM); 0.2% minimum, wider than 1.5%: skip."""
    if inst.strategy == "ema_cross":
        stop = f.low.iloc[i - 2:i + 1].min() if side > 0 else f.high.iloc[i - 2:i + 1].max()
    else:
        stop = entry - 1.5 * f.atr.iloc[i] * side
    risk = (entry - stop) * side
    if risk <= 0:
        return None
    if risk < entry * MIN_STOP_PCT / 100:
        stop = entry - entry * MIN_STOP_PCT / 100 * side
    elif risk > entry * MAX_STOP_PCT / 100:
        return None
    return float(stop)


# ------------------------------------------------------------------ contracts
class Contracts:
    def __init__(self, k, today: date):
        self.k, self.today, self.by_ex = k, today, {}

    def _ins(self, ex):
        if ex not in self.by_ex:
            self.by_ex[ex] = self.k.instruments(ex)
        return self.by_ex[ex]

    def signal_future(self, inst: Inst) -> dict:
        futs = [i for i in self._ins(inst.exchange) if i["name"] == inst.name and i["instrument_type"] == "FUT"
                and i["expiry"] > self.today + timedelta(days=3)]
        return min(futs, key=lambda i: i["expiry"])

    def option_chain(self, inst: Inst) -> tuple[date, list[dict]]:
        opts = [i for i in self._ins(inst.exchange) if i["name"] == inst.name and i["instrument_type"] in ("CE", "PE")]
        expiry = min(i["expiry"] for i in opts if (i["expiry"] - self.today).days >= 3)
        return expiry, [i for i in opts if i["expiry"] == expiry]

    def option_underlying_future(self, inst: Inst, expiry: date) -> dict:
        """MCX options are on the futures month expiring next after the option (e.g. Dec options -> Jan futures)."""
        futs = [i for i in self._ins(inst.exchange) if i["name"] == inst.name and i["instrument_type"] == "FUT"
                and i["expiry"] >= expiry]
        return min(futs, key=lambda i: i["expiry"])

    def pick(self, inst: Inst, side: int, ref: float) -> tuple[dict, date]:
        expiry, chain = self.option_chain(inst)
        typ = "CE" if side > 0 else "PE"
        side_chain = [i for i in chain if i["instrument_type"] == typ]
        if side > 0:
            o = min((i for i in side_chain if i["strike"] > ref), key=lambda i: i["strike"])
        else:
            o = max((i for i in side_chain if i["strike"] < ref), key=lambda i: i["strike"])
        return o, expiry


# ------------------------------------------------------------------ runner
def fetch_5m(k, token: int, until: datetime, days: int = 40) -> pd.DataFrame:
    raw = k.historical_data(token, until - timedelta(days=days), until, "5minute")
    d = pd.DataFrame(raw)
    if d.empty:
        return d
    d["ts"] = pd.to_datetime(d["date"]).dt.tz_localize(None)
    d = d[["ts", "open", "high", "low", "close", "volume"]].astype({"volume": float})
    return d[d.ts + pd.Timedelta(minutes=5) <= until].reset_index(drop=True)      # completed bars only


def _alert(conn, key, body):
    enqueue_text(conn, "paper_strategy", key, f"{body}\n{NOTE}")


def enter(conn, k, feed: LiveQuotes, cons: Contracts, inst: Inst, fut: dict, f: pd.DataFrame, i: int, side: int,
          today: date) -> str:
    q = feed.get(f"{inst.exchange}:{fut['tradingsymbol']}")
    if q is None:
        return "no futures quote"
    entry_ref = q[0]
    stop = stop_for(f, i, side, entry_ref, inst)
    if stop is None:
        return f"skipped: stop outside {MIN_STOP_PCT}-{MAX_STOP_PCT}% or price already beyond it"
    target = entry_ref + TARGET_R * (entry_ref - stop)
    expiry, _ = cons.option_chain(inst)
    if inst.ref_quote:
        rq = feed.get(inst.ref_quote)
        ref = rq[0] if rq else entry_ref
    else:
        und = cons.option_underlying_future(inst, expiry)
        rq = feed.get(f"{inst.exchange}:{und['tradingsymbol']}")
        ref = rq[0] if rq else entry_ref
    o, expiry = cons.pick(inst, side, ref)
    oq = feed.get(f"{inst.exchange}:{o['tradingsymbol']}")
    if oq is None:
        return "no option quote"
    price = oq[2] or oq[0]                                   # best offer, else last traded
    units = o["lot_size"] * inst.multiplier
    fee = option_fees(inst.exchange, price * units, True)
    row = conn.execute(
        """INSERT INTO strategy_paper_trade (trade_date, strategy, signal_symbol, option_symbol, exchange, side, units,
               signal_bar, entry_price, underlying_entry, stop, target, fees)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
        (today, inst.strategy, fut["tradingsymbol"], o["tradingsymbol"], inst.exchange, "LONG" if side > 0 else "SHORT",
         units, f.ts.iloc[i].to_pydatetime(), price, entry_ref, stop, target, fee)).fetchone()
    if row is None:
        return "already traded today"
    _alert(conn, f"strat_in:{row[0]}",
           f"🧪 Paper {inst.strategy.upper()} {inst.key} {'LONG' if side > 0 else 'SHORT'} (bar {f.ts.iloc[i]:%H:%M})\n"
           f"Bought <b>{o['tradingsymbol']}</b> @ {price:,.2f} x {units:g} (expiry {expiry:%d %b})\n"
           f"{fut['tradingsymbol']} {entry_ref:,.2f} · stop {stop:,.2f} · target {target:,.2f} · square-off {inst.square_off}")
    return f"ENTERED #{row[0]} {o['tradingsymbol']} @ {price}"


def manage_open(conn, feed: LiveQuotes, now: datetime) -> list[str]:
    out = []
    rows = conn.execute("""SELECT id, exchange, signal_symbol, option_symbol, side, units, entry_price, stop, target, fees
                           FROM strategy_paper_trade WHERE status = 'OPEN'""").fetchall()
    for tid, ex, fs, os_, side, units, ep, stop, tgt, fee_in in rows:
        fq, oq = feed.get(f"{ex}:{fs}"), feed.get(f"{ex}:{os_}")
        if fq is None or oq is None:
            continue
        u = fq[0]
        long = side == "LONG"
        why = ("STOP" if (u <= float(stop) if long else u >= float(stop)) else
               "TARGET" if (u >= float(tgt) if long else u <= float(tgt)) else None)
        name = next(i for i in INSTRUMENTS if fs.startswith(i.name))
        if why is None and now.strftime("%H:%M") >= name.square_off:
            why = "SQUARE_OFF"
        if not why:
            continue
        px = oq[1] or oq[0]                                   # best bid, else last traded
        fee_out = option_fees(ex, px * float(units), False)
        fees = float(fee_in) + fee_out
        pnl = round((px - float(ep)) * float(units) - fees, 2)
        conn.execute("""UPDATE strategy_paper_trade SET exit_at = now(), exit_price = %s, underlying_exit = %s,
                        exit_reason = %s, fees = %s, pnl = %s, status = 'CLOSED' WHERE id = %s AND status = 'OPEN'""",
                     (px, u, why, fees, pnl, tid))
        _alert(conn, f"strat_out:{tid}", f"{'🟢' if pnl >= 0 else '🔻'} Paper exit #{tid} <b>{os_}</b> ({why.lower()}): "
                                         f"sold @ {px:,.2f} · {fs} {u:,.2f} · net P&amp;L ₹{pnl:,.2f}")
        out.append(f"EXIT #{tid} {os_} {why} @ {px}: {pnl}")
    return out


def in_session(inst: Inst, now: datetime) -> bool:
    return now.weekday() < 5 and inst.session_start <= now.strftime("%H:%M") <= inst.square_off


def run(conn, k) -> None:
    c = load_cfg()
    today = now_ist().date()
    cons, feed = Contracts(k, today), LiveQuotes(k)
    futs = {i.key: cons.signal_future(i) for i in INSTRUMENTS}
    last_bar: dict[str, pd.Timestamp | None] = dict.fromkeys(futs)
    print(f"{now_ist():%H:%M:%S} strategy paper runner: " + ", ".join(f"{i.key} {i.strategy} on {futs[i.key]['tradingsymbol']}"
                                                                    for i in INSTRUMENTS), flush=True)
    while now_ist().strftime("%H:%M") < "23:45":
        now = now_ist()
        for inst in INSTRUMENTS:
            if not in_session(inst, now):
                continue
            bar_start = pd.Timestamp(now).floor("5min") - pd.Timedelta(minutes=5)     # last completed bar
            if bar_start.strftime("%H:%M") > inst.last_signal or last_bar[inst.key] == bar_start:
                continue
            if (now - (bar_start + pd.Timedelta(minutes=5))).total_seconds() < 4:
                continue                                                           # let Kite finish the candle
            done = conn.execute("SELECT 1 FROM strategy_paper_trade WHERE trade_date = %s AND strategy = %s AND "
                                "signal_symbol = %s", (today, inst.strategy, futs[inst.key]["tradingsymbol"])).fetchone()
            if done:
                last_bar[inst.key] = bar_start
                continue
            try:
                if feed.k is not None:
                    k = cons.k = feed.k                      # pick up a fresh login made during the day
                df5 = fetch_5m(k, futs[inst.key]["instrument_token"], now)
                f, sig = frame(df5, c, inst)
            except Exception as exc:  # noqa: BLE001
                print(f"{now:%H:%M:%S} {inst.key}: data failed ({type(exc).__name__}: {str(exc)[:80]})", flush=True)
                if "token" in str(exc).lower() or "api_key" in str(exc).lower():
                    feed.k = None                            # LiveQuotes re-reads the saved token on its next call
                continue
            if f.empty or f.ts.iloc[-1] != bar_start:
                continue                                                           # candle not out yet: retry
            last_bar[inst.key] = bar_start
            s = int(sig.iloc[-1])
            if s:
                msg = enter(conn, k, feed, cons, inst, futs[inst.key], f, len(f) - 1, s, today)
                print(f"{now:%H:%M:%S} {inst.key} {inst.strategy} {'LONG' if s > 0 else 'SHORT'} signal on {bar_start:%H:%M}: {msg}",
                      flush=True)
        for line in manage_open(conn, feed, now):
            print(f"{now:%H:%M:%S} {line}", flush=True)
        conn.execute("INSERT INTO service_heartbeat (service, at, detail) VALUES ('strategy_paper', now(), %s) "
                     "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail",
                     (json.dumps({"open": conn.execute("SELECT count(*) FROM strategy_paper_trade WHERE status='OPEN'").fetchone()[0],
                                  "quote_failures": feed.fails}),))
        _time.sleep(5)
    print(f"{now_ist():%H:%M:%S} session over; runner stops", flush=True)


def replay(k, day: date) -> None:
    """Which bars would have fired on `day` (signals only; no option prices)."""
    c = load_cfg()
    cons = Contracts(k, day)
    end = datetime.combine(day, datetime.max.time()).replace(microsecond=0)
    for inst in INSTRUMENTS:
        fut = cons.signal_future(inst)
        f, sig = frame(fetch_5m(k, fut["instrument_token"], end), c, inst)
        hits = f[(sig != 0) & (f.day == day)]
        print(f"{inst.key:<9} {inst.strategy:<9} on {fut['tradingsymbol']:<18}: "
              + (", ".join(f"{r.hhmm} {'L' if sig[ix] > 0 else 'S'}" for ix, r in hits.iterrows()) or "no signals"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--replay", help="YYYY-MM-DD: list the bars that would have fired")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    load_env()
    import psycopg
    from shared.broker.kite_client import get_kite
    from shared.utils.singleton import acquire
    k = get_kite()
    if a.replay:
        replay(k, date.fromisoformat(a.replay))
        return 0
    with psycopg.connect(database_url(), autocommit=True) as conn:
        conn.execute((ROOT / "sql" / "019_strategy_paper.sql").read_text())
        if a.list:
            for r in conn.execute("""SELECT id, trade_date, strategy, option_symbol, side, entry_price, exit_price, exit_reason,
                                            pnl, status FROM strategy_paper_trade ORDER BY id"""):
                print(*r)
            return 0
        acquire(conn, "strategy_paper")
        run(conn, k)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
