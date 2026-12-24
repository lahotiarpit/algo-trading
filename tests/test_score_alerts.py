from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from services.intraday import score_alerts as sa

CFG = {"universe": "TEST", "first_bar": "09:15", "last_bar": "15:10", "rule_last_bar": "14:40", "history_days": 45,
       "fresh_minutes": 15, "poll_delay_seconds": 20, "request_gap_seconds": 0, "max_per_message": 25}
DAY = date(2026, 12, 14)


def bars(days: list[date], start=100.0, step=0.0) -> pd.DataFrame:
    rows, px = [], start
    for d in days:
        t = datetime(d.year, d.month, d.day, 9, 15)
        while t.strftime("%H:%M") <= "15:25":
            rows.append({"ts": t, "open": px, "high": px + 0.2, "low": px - 0.2, "close": px + step, "volume": 1000.0})
            px += step
            t += timedelta(minutes=5)
    return pd.DataFrame(rows)


def fake_scores(bull_today, bear_today):
    """scores7 replacement: 0 before DAY, the given lists for DAY's bars (padded with 0)."""
    def f(df):
        bull = pd.Series(0, index=df.index)
        bear = pd.Series(0, index=df.index)
        idx = df.index[df["day"] == DAY]
        for s, vals in ((bull, bull_today), (bear, bear_today)):
            for i, v in zip(idx, vals):
                s.loc[i] = v
        return bull, bear
    return f


def test_first_time_100_each_side_inside_window(monkeypatch):
    monkeypatch.setattr(sa, "scores7", fake_scores([55, 100, 100, 85, 100], [0, 0, 0, 0, 0, 0, 100]))
    df = bars([DAY - timedelta(days=3), DAY])
    hits = sa.find_hits("ABC", df, sa.load_research_cfg(), DAY, "09:15", "15:10")
    got = [(h.bar.strftime("%H:%M"), h.side) for h in hits]
    assert got == [("09:20", 1), ("09:35", 1), ("09:45", -1)]   # 100 again after a dip counts; staying at 100 doesn't
    assert hits[0].prev_close == 100.0


def test_window_excludes_bars_after_last_bar(monkeypatch):
    late = [0] * 72 + [100]                                    # bar 72 starts 15:15
    monkeypatch.setattr(sa, "scores7", fake_scores(late, []))
    hits = sa.find_hits("ABC", bars([DAY - timedelta(days=1), DAY]), sa.load_research_cfg(), DAY, "09:15", "15:10")
    assert hits == []


def test_closed_bars_only_and_tz_aware_rows_converted():
    rows = [{"date": pd.Timestamp("2026-12-14 10:00", tz="Asia/Kolkata"), "open": 1, "high": 1, "low": 1, "close": 1,
             "volume": 5},
            {"date": pd.Timestamp("2026-12-14 10:05", tz="Asia/Kolkata"), "open": 1, "high": 1, "low": 1, "close": 1,
             "volume": 5}]
    df = sa.to_frame(rows)
    assert df["ts"].iloc[0] == pd.Timestamp("2026-12-14 10:00")
    assert len(sa.closed(df, datetime(2026, 12, 14, 10, 9, 59))) == 1      # 10:05 bar still forming
    assert len(sa.closed(df, datetime(2026, 12, 14, 10, 10))) == 2


def test_next_wake_is_boundary_plus_delay():
    assert sa.next_wake(datetime(2026, 12, 14, 10, 7, 3), 20) == datetime(2026, 12, 14, 10, 10, 20)
    assert sa.next_wake(datetime(2026, 12, 14, 10, 10, 5), 20) == datetime(2026, 12, 14, 10, 10, 20)
    assert sa.next_wake(datetime(2026, 12, 14, 10, 10, 25), 20) == datetime(2026, 12, 14, 10, 15, 20)


def hit(sym, side, hhmm, close=210.0):
    h, m = map(int, hhmm.split(":"))
    return sa.Hit(sym, side, pd.Timestamp(2026, 12, 14, h, m), close, 217.23, 214.8, 25.6, 6.5)


def test_message_lists_bulls_first_and_marks_late_bars():
    msg = sa.message(pd.Timestamp(2026, 12, 14, 9, 30), [hit("SWIGGY", -1, "09:30", 209.55)], "14:40")
    assert "SWIGGY</b> BEAR ₹209.55 (-3.5%)" in msg and "RSI 26" in msg and "vol 6.5×" in msg
    assert "cut-off" not in msg and "not investment advice" in msg
    assert "cut-off" in sa.message(pd.Timestamp(2026, 12, 14, 14, 45), [hit("X", 1, "14:45")], "14:40")


class FakeKite:
    def __init__(self, frames, changes):
        self.frames = frames                                     # token -> DataFrame (ts, ohlcv)
        self.changes = changes                                   # symbol -> % change on the day

    def historical_data(self, token, start, end, interval):
        df = self.frames[token]
        df = df[(df.ts >= pd.Timestamp(start)) & (df.ts <= pd.Timestamp(end))]
        return [{"date": r.ts, "open": r.open, "high": r.high, "low": r.low, "close": r.close, "volume": r.volume}
                for r in df.itertuples()]

    def quote(self, keys):
        return {k: {"last_price": 100 * (1 + self.changes[k[4:]] / 100), "ohlc": {"close": 100.0}}
                for k in keys if k[4:] in self.changes}


def test_top_movers_ranks_gainers_and_losers():
    stocks = {s: i for i, s in enumerate("ABCDEFG")}
    q = {f"NSE:{s}": {"last_price": 100 + c, "ohlc": {"close": 100.0}}
         for s, c in zip("ABCDEFG", [5, 3, 1, -0.5, -4, -2, 0])}
    m = sa.top_movers(q, stocks, 2)
    assert m == {"A": (1, "#1 gainer"), "B": (1, "#2 gainer"), "E": (-1, "#1 loser"), "F": (-1, "#2 loser")}
    assert sa.top_movers(q, stocks, 5)["D"] == (-1, "#3 loser") and "G" not in sa.top_movers(q, stocks, 5)


def test_watch_alerts_only_top_movers_on_their_own_side(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    stocks = {"GAIN": 1, "LOSE": 2, "FLAT": 3}
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: stocks)
    # every stock: bull 100 on the 09:30 bar, bear 100 on the 10:15 bar
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 0, 0, 100], [0] * 12 + [100]))
    days = [DAY - timedelta(days=d) for d in (3, 2, 1)] + [DAY]
    k = FakeKite({t: bars(days) for t in stocks.values()}, {"GAIN": 4.0, "LOSE": -3.0, "FLAT": 0.0})
    w = sa.ScoreWatch(conn, {**CFG, "top_movers": 1}, kite_factory=lambda: k)

    first = w.poll(datetime(2026, 12, 14, 9, 35, 20))
    assert [(h.symbol, h.side, h.mover) for h in first] == [("GAIN", 1, "#1 gainer")]   # LOSE's bull is ignored
    assert w.poll(datetime(2026, 12, 14, 9, 40, 20)) == []       # not sent again
    late = w.poll(datetime(2026, 12, 14, 10, 20, 20))
    assert [(h.symbol, h.side) for h in late] == [("LOSE", -1)]  # GAIN's bear is ignored

    bodies = [r[0] for r in conn.execute("SELECT body FROM alert_outbox WHERE kind = 'score_alert' ORDER BY id")]
    assert len(bodies) == 2
    assert "09:30 5-min bar" in bodies[0] and "GAIN</b> BULL" in bodies[0] and "#1 gainer of the day" in bodies[0]
    assert "10:15 5-min bar" in bodies[1] and "LOSE</b> BEAR" in bodies[1] and "#1 loser" in bodies[1]
    assert "FLAT" not in "".join(bodies)
    hb = conn.execute("SELECT detail FROM service_heartbeat WHERE service = 'score_alerts'").fetchone()[0]
    assert hb["alerts_today"] == 2 and hb["movers"] == ["GAIN", "LOSE"]


def test_stale_hits_are_not_sent_after_a_restart(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: {"AAA": 1})
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 0, 0, 100], []))
    k = FakeKite({1: bars([DAY - timedelta(days=1), DAY])}, {"AAA": 2.0})
    w = sa.ScoreWatch(conn, CFG, kite_factory=lambda: k)
    assert w.poll(datetime(2026, 12, 14, 11, 0, 20)) == []      # 09:30 hit is 85 min old
    assert len(w.scan(datetime(2026, 12, 14, 11, 0, 20))) == 1  # but --once still lists it


def test_open_trade_warns_on_drop_from_100_and_once_on_turn(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    conn.execute("""INSERT INTO equity_paper_trade (tradingsymbol, instrument_token, qty, entry_limit, entry_price,
                        entry_at, stop_price, target_price, intraday, status, side)
                    VALUES ('PATANJALI', 7, 100, 354, 353.65, '2026-12-14 09:40+05:30', 350.3, 360.35, true, 'OPEN',
                            'LONG')""")
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: {})
    # bull: 100 on 09:35, 65 on 09:40 (drop, after entry); bear 70 on 09:45 and again on 09:55
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 0, 0, 0, 100, 65, 40, 30, 30], [0, 0, 0, 0, 0, 10, 70, 50, 75]))
    k = FakeKite({7: bars([DAY - timedelta(days=1), DAY])}, {})
    w = sa.ScoreWatch(conn, CFG, kite_factory=lambda: k)
    keys = []
    for m in (40, 45, 50, 55, 60, 65):                           # polls just after each bar closes
        keys += w.check_trades(datetime(2026, 12, 14, 9, 0, 20) + timedelta(minutes=m))
    bodies = [r[0] for r in conn.execute("SELECT body FROM alert_outbox WHERE kind = 'score_alert' ORDER BY id")]
    assert len(bodies) == 2
    assert "bull score fell 100 → 65 on the 09:40 bar" in bodies[0] and "paper LONG #" in bodies[0]
    assert "stop ₹350.30" in bodies[0]
    assert "turned against the trade, bear 70 on the 09:45 bar" in bodies[1]   # the 09:55 re-cross is not repeated
    assert w.trades == ["PATANJALI"]


def test_trade_events_ignore_bars_before_entry():
    t = sa.Trade(1, "X", 1, -1, 100.0, pd.Timestamp(2026, 12, 14, 12, 0), 101.0, 98.0)
    df = bars([DAY - timedelta(days=1), DAY])
    df = df[df.ts <= pd.Timestamp(2026, 12, 14, 11, 0)]
    assert sa.trade_events(t, df, sa.load_research_cfg()) == []


AT = {"enabled": True, "qty": 100, "low_price": 200, "low_price_qty": 500, "stop_bars": 3, "min_stop_pct": 0.2,
      "max_stop_pct": 1.5, "target_r": 2, "last_entry_bar": "14:40", "fill_slack_pct": 0.1, "wait_min": 3,
      "max_trades_per_day": 20}


def test_plan_trade_long_short_qty_and_stop_rules():
    h = sa.Hit("A", 1, pd.Timestamp(2026, 12, 14, 10, 0), 300, None, 0, 60, 2, low_n=297.0, high_n=301.0)
    p, why = sa.plan_trade(h, 300.0, AT)
    assert why == "" and (p.qty, p.stop, p.target, p.limit) == (100, 297.0, 306.0, 300.3)
    s = sa.Hit("B", -1, pd.Timestamp(2026, 12, 14, 10, 0), 150, None, 0, 30, 2, low_n=149.0, high_n=150.1)
    p, _ = sa.plan_trade(s, 150.0, AT)                       # 0.07% stop widened to 0.2% = 0.30
    assert (p.side, p.qty, p.stop, p.target, p.limit) == (-1, 500, 150.3, 149.4, 149.85)
    assert sa.plan_trade(h, 310.0, AT)[0] is None            # 4.3% stop: too wide
    assert "beyond" in sa.plan_trade(h, 296.0, AT)[1]        # already below the 3-bar low


def test_auto_trade_on_fresh_hits_with_cutoff_and_busy_symbol(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    stocks = {"GAIN": 1, "LOSE": 2}
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: stocks)
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 0, 0, 100], [0] * 66 + [100]))   # bear 100 on 14:45
    days = [DAY - timedelta(days=d) for d in (3, 2, 1)] + [DAY]
    k = FakeKite({t: bars(days) for t in stocks.values()}, {"GAIN": 0.1, "LOSE": -0.1})
    w = sa.ScoreWatch(conn, {**CFG, "top_movers": 1, "auto_trade": AT}, kite_factory=lambda: k)
    spawned = []
    w.spawn = lambda p, wait, sq=None: spawned.append(p) or 1

    w.poll(datetime(2026, 12, 14, 9, 35, 20))
    assert [(p.symbol, p.side, p.qty, p.stop) for p in spawned] == [("GAIN", 1, 500, 99.8)]
    w.poll(datetime(2026, 12, 14, 14, 50, 20))                # LOSE bear on 14:45: after the cut-off
    assert len(spawned) == 1
    skips = [r[0] for r in conn.execute("SELECT body FROM alert_outbox WHERE dedupe_key LIKE 'autoskip:%'")]
    assert len(skips) == 1 and "LOSE" in skips[0] and "cut-off" in skips[0]

    conn.execute("""INSERT INTO equity_paper_trade (tradingsymbol, instrument_token, qty, entry_limit, status, side)
                    VALUES ('GAIN', 1, 100, 100, 'OPEN', 'LONG')""")
    w2 = sa.ScoreWatch(conn, {**CFG, "top_movers": 1, "auto_trade": AT}, kite_factory=lambda: k)
    w2.spawn = lambda p, wait, sq=None: spawned.append(p) or 1
    w2.poll(datetime(2026, 12, 14, 9, 35, 20))
    assert len(spawned) == 1                                  # GAIN already has an open trade


def test_auto_trade_passes_square_off(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: {"GAIN": 1})
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 0, 0, 100], []))
    k = FakeKite({1: bars([DAY - timedelta(days=d) for d in (3, 2, 1)] + [DAY])}, {"GAIN": 0.1})
    w = sa.ScoreWatch(conn, {**CFG, "top_movers": 1, "auto_trade": {**AT, "square_off": "15:15"}}, kite_factory=lambda: k)
    got = []
    w.spawn = lambda p, wait, sq=None: got.append(sq) or 1
    w.poll(datetime(2026, 12, 14, 9, 35, 20))
    assert got == ["15:15"]


def test_plan_trade_fixed_risk_sizing():
    at = {**AT, "risk_rupees": 1000}
    h = sa.Hit("A", 1, pd.Timestamp(2026, 12, 14, 10, 0), 300, None, 0, 60, 2, low_n=297.0, high_n=301.0)
    p, _ = sa.plan_trade(h, 300.0, at)                       # ₹3.00 risk a share -> 333 shares
    assert (p.qty, p.stop, p.target) == (333, 297.0, 306.0)
    s = sa.Hit("B", -1, pd.Timestamp(2026, 12, 14, 10, 0), 150, None, 0, 30, 2, low_n=149.0, high_n=150.1)
    p, _ = sa.plan_trade(s, 150.0, at)                       # widened to ₹0.30 -> 3333 shares
    assert p.qty == 3333
    p, why = sa.plan_trade(h, 300.0, {**AT, "risk_rupees": 2})
    assert p is None and "risk a trade" in why


def test_plan_trade_position_cap():
    at = {**AT, "risk_rupees": 1000, "max_notional": 200000}
    s = sa.Hit("B", -1, pd.Timestamp(2026, 12, 14, 10, 0), 150, None, 0, 30, 2, low_n=149.0, high_n=150.1)
    p, _ = sa.plan_trade(s, 150.0, at)                       # 3333 by risk, capped to 200000 / 150 = 1333
    assert p.qty == 1333
    h = sa.Hit("A", 1, pd.Timestamp(2026, 12, 14, 10, 0), 300, None, 0, 60, 2, low_n=297.0, high_n=301.0)
    assert sa.plan_trade(h, 300.0, at)[0].qty == 333         # under the cap: unchanged
    assert "position cap" in sa.plan_trade(h, 300.0, {**at, "max_notional": 100})[1]


def test_to_bars_builds_15min_bars_and_drops_unfinished_ones():
    b = bars([DAY], step=0.1)
    part = b[b["ts"] < datetime(2026, 12, 14, 9, 40)]               # 09:15..09:35: one full 15-min bar + 2 parts
    out = sa.to_bars(part, 15)
    assert list(out["ts"]) == [pd.Timestamp("2026-12-14 09:15")]
    r = out.iloc[0]
    assert (r.open, r.close, r.volume) == (100.0, part.close.iloc[2], 3000.0)
    assert r.high == part.high.iloc[:3].max() and r.low == part.low.iloc[:3].min()
    assert sa.to_bars(part, 5) is part


def test_watch_on_15min_bars_alerts_once_the_bar_has_closed(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    monkeypatch.setattr(sa, "load_stocks", lambda c, u: {"GAIN": 1})
    monkeypatch.setattr(sa, "scores7", fake_scores([0, 100], []))   # bull 100 on the 09:30-09:45 bar
    k = FakeKite({1: bars([DAY - timedelta(days=d) for d in (2, 1, 0)])}, {"GAIN": 3.0})
    w = sa.ScoreWatch(conn, {**CFG, "top_movers": 1, "bar_minutes": 15}, kite_factory=lambda: k)
    assert w.poll(datetime(2026, 12, 14, 9, 40, 20)) == []           # 09:30 bar not finished yet
    hits = w.poll(datetime(2026, 12, 14, 9, 45, 20))
    assert [(h.symbol, h.bar) for h in hits] == [("GAIN", pd.Timestamp("2026-12-14 09:30"))]
    body = conn.execute("SELECT body FROM alert_outbox WHERE kind = 'score_alert'").fetchone()[0]
    assert "09:30 15-min bar" in body


def test_auto_trade_waits_for_its_start_date(test_db):
    """With a start date set, nothing trades before it: auto_trade returns before it looks at any hit."""
    w = sa.ScoreWatch(test_db, {**CFG, "auto_trade": {**AT, "from": date(2026, 12, 24)}}, kite_factory=lambda: None)
    boom = [object()]                                                   # touching this hit would raise
    assert w.auto_trade(boom, datetime(2026, 12, 23, 10, 0)) == []
    with pytest.raises(AttributeError):
        w.auto_trade(boom, datetime(2026, 12, 24, 10, 0))
