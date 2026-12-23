from datetime import date, datetime, timedelta

import pytest

from services.intraday import in_play as ip
from services.options import equity_paper as ep

DAY = date(2026, 12, 23)
CFG = {**ip.load_config(), "enabled": True, "request_gap_seconds": 0, "shortlist": 3, "top": 2}


def at(hms: str, day: date = DAY) -> datetime:
    return datetime.fromisoformat(f"{day} {hms}").replace(tzinfo=ep.IST)


def bar(hhmm, o, h, lo, c, v=1000, day: date = DAY):
    return {"date": at(f"{hhmm}:00", day), "open": o, "high": h, "low": lo, "close": c, "volume": v}


class FakeKite:
    def __init__(self, bars):
        self.bars, self.q, self.fail = bars, {}, False

    def set(self, sym, ltp, hi, lo, bid=None, ask=None, vol=0):
        self.q[f"NSE:{sym}"] = {"last_price": ltp, "volume": vol, "ohlc": {"high": hi, "low": lo},
                                "depth": {"buy": [{"price": bid or ltp}], "sell": [{"price": ask or ltp}]}}

    def quote(self, keys):
        if self.fail:
            raise ConnectionError("down")
        return {x: self.q[x] for x in keys if x in self.q}

    def historical_data(self, token, start, end, interval):
        return [b for b in self.bars.get(token, []) if start <= b["date"].replace(tzinfo=None) <= end]


@pytest.fixture
def setup(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    monkeypatch.setattr(ep, "SQUARE_OFF", "15:20")               # restored after the test
    monkeypatch.setattr(ip, "load_stocks", lambda c, u: {"UP": 1, "DOWN": 2, "DULL": 3})
    # usual volume 1000 each; UP 5x and closed up, DOWN 4x and closed down, DULL below usual
    k = FakeKite({1: [bar("09:15", 100, 101, 100, 101, 5000)], 2: [bar("09:15", 200, 200, 198, 198, 4000)],
                  3: [bar("09:15", 50, 51, 50, 51, 500)]})
    for s, ltp, hi, lo, v in (("UP", 100.8, 101, 100, 5000), ("DOWN", 198.5, 200, 198, 4000), ("DULL", 50, 51, 50, 500)):
        k.set(s, ltp, hi, lo, vol=v)
    w = ip.InPlay(conn, CFG, kite_factory=lambda: k)
    w.base, w.base_day = {"UP": 1000.0, "DOWN": 1000.0, "DULL": 1000.0}, DAY
    return conn, k, w


def rows(conn):
    return {r[0]: r[1:] for r in conn.execute("""SELECT tradingsymbol, side, status, exit_reason, entry_price, stop_price, qty,
                                                  exit_price FROM equity_paper_trade""").fetchall()}


def start_on_time(w):
    assert 18 < w.step(at("09:20:01")) < 20                       # shortlist now, candles at 09:20:20
    assert w.step(at("09:20:21")) == 0


def test_size_uses_candle_side_or_half_percent():
    assert ip.size(101, 100, 1, CFG) == (1000, 100.0)
    qty, stop = ip.size(1000, 999, 1, CFG)                        # 0.1% away: widened to 0.5%
    assert (qty, stop) == (200, 995.0)
    assert ip.size(1000, 1010, -1, CFG) == (100, 1010.0)


def test_picks_fill_at_the_worse_price_and_exit(setup):
    conn, k, w = setup
    start_on_time(w)
    r = rows(conn)
    assert set(r) == {"UP", "DOWN"} and {x[1] for x in r.values()} == {"PENDING"}
    w.step(at("09:20:24"))
    assert rows(conn)["UP"][1] == "PENDING"                       # day high equals the candle's high: no trigger yet
    k.set("UP", 100.9, 101.4, 100, ask=100.95)                    # spiked through the trigger between looks, now back below
    k.set("DOWN", 197.5, 200, 197.4, bid=197.4)
    w.step(at("09:20:27"))
    r = rows(conn)
    assert r["UP"][1] == "OPEN" and float(r["UP"][3]) == 101      # the trigger, not the better current offer
    assert r["DOWN"][:2] == ("SHORT", "OPEN") and float(r["DOWN"][3]) == 197.4
    k.set("UP", 100.5, 101.4, 99.8, bid=100.45)                   # new day low under the stop, price back above it
    w.step(at("09:30:00") - timedelta(minutes=9))
    r = rows(conn)
    assert r["UP"][1:3] == ("CLOSED", "STOP") and float(r["UP"][6]) == 100
    w.last_poll = at("15:14:58")
    k.set("DOWN", 190, 200, 189, ask=190.1)
    w.step(at("15:15:01"))
    assert rows(conn)["DOWN"][1:3] == ("CLOSED", "SQUARE_OFF")
    w.step(at("15:16:00"))
    w.step(at("15:17:00"))
    n = conn.execute("SELECT count(*), max(body) FROM alert_outbox WHERE dedupe_key LIKE 'inplay_day:%'").fetchone()
    assert n[0] == 1 and "2 trades" in n[1] and "1 winners" in n[1]


def test_late_start_marks_earlier_triggers_as_missed(setup):
    conn, k, w = setup
    k.set("UP", 102, 103, 100)                                    # broke out before the login
    w.step(at("09:33:00"))
    w.step(at("09:33:10"))
    r = rows(conn)
    assert r["UP"][1:3] == ("CANCELLED", "MISSED") and r["DOWN"][1] == "PENDING"
    k.set("DOWN", 197.9, 200, 197.9)
    w.step(at("09:33:13"))
    assert rows(conn)["DOWN"][1] == "OPEN"


def test_sleep_settles_stops_from_candles_and_misses_new_triggers(setup):
    conn, k, w = setup
    start_on_time(w)
    k.set("UP", 101.2, 101.2, 100)
    w.step(at("09:20:24"))
    assert rows(conn)["UP"][1] == "OPEN"
    k.fail = True
    with pytest.raises(ConnectionError):
        w.step(at("09:20:27"))
    k.fail = False                                                # an hour's outage: UP hit its stop, DOWN triggered
    k.bars[1] += [bar("10:00", 101, 101, 99, 100.5)]
    k.set("UP", 102, 102, 99)
    k.set("DOWN", 199, 200, 197)
    w.step(at("10:20:00"))
    r = rows(conn)
    assert r["UP"][1:3] == ("CLOSED", "STOP") and float(r["UP"][6]) == pytest.approx(99.98, abs=0.05)
    assert r["DOWN"][1:3] == ("CANCELLED", "MISSED")


def test_restart_does_not_pick_twice_and_unfilled_orders_expire(setup):
    conn, k, w = setup
    start_on_time(w)
    w2 = ip.InPlay(conn, CFG, kite_factory=lambda: k)
    w2.base, w2.base_day = w.base, DAY
    w2.step(at("09:40:00"))
    w2.step(at("09:40:03"))
    assert conn.execute("SELECT count(*) FROM equity_paper_trade").fetchone()[0] == 2
    w2.last_poll = at("14:49:58")
    w2.step(at("14:50:01"))
    assert {x[1:3] for x in rows(conn).values()} == {("CANCELLED", "NOT_TRIGGERED")}


def test_score_alerts_ignore_in_play_trades(setup):
    from services.intraday.score_alerts import open_trades
    conn, k, w = setup
    start_on_time(w)
    k.set("UP", 101.2, 101.2, 100)
    w.step(at("09:20:24"))
    assert rows(conn)["UP"][1] == "OPEN" and open_trades(conn, DAY) == []


def test_baselines_use_the_last_sessions_before_today(test_db):
    conn = test_db
    conn.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type) "
                 "VALUES (1, 'NSE', 'UP', 'NSE', 'EQ')")
    for i in range(1, 6):
        conn.execute("INSERT INTO candle_5m (instrument_token, ts, open, high, low, close, volume) "
                     "VALUES (1, %s, 1, 1, 1, 1, %s)", (at("09:15:00", DAY - timedelta(days=i)), i * 100))
    assert ip.baselines(conn, {"UP": 1, "NEW": 2}, DAY, 3) == ({"UP": 200.0}, ["NEW"])
