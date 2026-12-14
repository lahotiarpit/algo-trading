from datetime import date, datetime, time, timedelta, timezone

import pytest

from services.backfill import backfill as bf
from services.backfill.backfill import (
    IST, Fetcher, FatalAuthError, RateLimiter, Spec, adjusted, completed_until, run_interval, windows,
)
from services.instrument_sync import sync
from tests.conftest import q
from tests.test_instrument_sync import MASTER, FakeKite as FakeMasterKite

NIFTY, RELIANCE = 256265, 738561
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)  # 14:30 IST, market still open
SPEC = Spec("day", "candle_1d", max_days=30, default_days=60, overlap=timedelta(days=5),
            universes=("FNO_UNDERLYINGS",))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def ist(y, m, d, hh=0, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST)


def test_daily_cutoff_excludes_today_until_after_close():
    assert completed_until("day", ist(2026, 12, 1, 14, 30)) == datetime(2026, 11, 30)
    assert completed_until("day", ist(2026, 12, 1, 15, 50)) == datetime(2026, 12, 1)


def test_intraday_cutoff_only_completed_bars():
    assert completed_until("5minute", ist(2026, 12, 1, 10, 7, 30)) == datetime(2026, 12, 1, 10, 0)
    assert completed_until("5minute", ist(2026, 12, 1, 10, 5, 30)) == datetime(2026, 12, 1, 9, 55)


def test_windows_respect_max_days_and_cover_range():
    w = windows(datetime(2026, 1, 1), datetime(2026, 3, 31, 23, 59, 59), 30)
    assert w[0][0] == datetime(2026, 1, 1) and w[-1][1] == datetime(2026, 3, 31, 23, 59, 59)
    assert all((e - s).days < 30 for s, e in w)
    assert all(w[i + 1][0] - w[i][1] == timedelta(seconds=1) for i in range(len(w) - 1))


def test_adjustment_detection():
    assert not adjusted({1: 100.0}, {1: 100.05})
    assert adjusted({1: 100.0}, {1: 50.0})
    assert not adjusted({1: 100.0}, {2: 50.0})  # no overlap, nothing to compare


def test_rate_limiter_spaces_requests():
    t = [0.0]
    slept = []
    rl = RateLimiter(2.0, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    rl.wait(); rl.wait(); rl.wait()
    assert slept == [0.5, 0.5]


class NetworkException(Exception): ...
class TokenException(Exception): ...
class InputException(Exception): ...


def test_fetcher_retries_transient_then_succeeds():
    calls = []

    class Flaky:
        def historical_data(self, *a):
            calls.append(a)
            if len(calls) < 3:
                raise NetworkException("timeout")
            return [{"ok": 1}]

    f = Fetcher(Flaky(), RateLimiter(1000, sleep=lambda s: None), sleep=lambda s: None)
    assert f.fetch(1, None, None, "day") == [{"ok": 1}]
    assert f.requests == 3


def test_fetcher_stops_on_bad_token_and_input_errors():
    class Bad:
        def __init__(self, exc):
            self.exc = exc

        def historical_data(self, *a):
            raise self.exc

    mk = lambda exc: Fetcher(Bad(exc), RateLimiter(1000, sleep=lambda s: None), sleep=lambda s: None)
    with pytest.raises(FatalAuthError):
        mk(TokenException("expired")).fetch(1, None, None, "day")
    f = mk(InputException("bad interval"))
    with pytest.raises(InputException):
        f.fetch(1, None, None, "day")
    assert f.requests == 1  # not retried


# ---------------------------------------------------------------------------
# Integration against trading_test
# ---------------------------------------------------------------------------
def weekdays(start: date, end: date):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


class FakeHistKite:
    def __init__(self, data, fail=()):
        self.data, self.fail, self.calls = data, set(fail), []

    def historical_data(self, token, start, end, interval):
        self.calls.append((token, start, end))
        if token in self.fail:
            raise InputException("invalid token")
        return [c for c in self.data.get(token, [])
                if start <= c["date"].astimezone(IST).replace(tzinfo=None) <= end]


def daily(days, base=100.0, skip=(), factor=1.0):
    out = []
    for i, d in enumerate(days):
        if d in skip:
            continue
        px = (base + i) * factor
        out.append({"date": ist(d.year, d.month, d.day), "open": px, "high": px + 1, "low": px - 1,
                    "close": px, "volume": 1000})
    return out


MISSING = date(2026, 10, 15)
DAYS = list(weekdays(date(2026, 9, 1), date(2026, 12, 1)))  # includes today's partial bar


@pytest.fixture
def seeded(test_db, monkeypatch):
    monkeypatch.setattr(sync, "ist_today", lambda: date(2026, 12, 1))
    monkeypatch.setattr(sync, "NIFTY200_CSV", sync.ROOT / "missing.csv")
    monkeypatch.setattr(sync, "NIFTY500_SECTORS_CSV", sync.ROOT / "missing.csv")
    sync.run(kite=FakeMasterKite(MASTER), conn=test_db)
    return test_db


def run(conn, kite):
    return run_interval(conn, kite, SPEC, now=NOW, per_second=1000, sleep=lambda s: None, progress=None)


def test_backfill_end_to_end(seeded):
    conn = seeded
    data = {NIFTY: daily(DAYS, 20000), RELIANCE: daily(DAYS, 1000, skip={MISSING})}
    kite = FakeHistKite(data)

    s1 = run(conn, kite)
    assert s1["status"] == "SUCCESS" and s1["instruments"] == 2
    expected_days = [d for d in DAYS if date(2026, 10, 2) <= d <= date(2026, 11, 30)]
    assert q(conn, "SELECT count(*) FROM candle_1d WHERE instrument_token = %s", NIFTY) == [(len(expected_days),)]
    assert q(conn, "SELECT count(*) FROM candle_1d WHERE instrument_token = %s", RELIANCE) == [(len(expected_days) - 1,)]
    assert q(conn, "SELECT count(*) FROM candle_1d WHERE ts = '2026-12-01'") == [(0,)]  # partial bar skipped
    assert s1["requests"] >= 6  # 60 days in 30-day windows, per instrument
    gaps = q(conn, "SELECT instrument_token, timeframe, (gap_start AT TIME ZONE 'Asia/Kolkata')::date, status "
                   "FROM data_gap")
    assert gaps == [(RELIANCE, "day", MISSING, "OPEN")]

    # Re-run: idempotent, only the overlap is re-fetched, gaps not duplicated.
    kite.calls.clear()
    s2 = run(conn, kite)
    assert s2["full_refetch"] == []
    assert q(conn, "SELECT count(*) FROM candle_1d") == [(2 * len(expected_days) - 1,)]
    assert q(conn, "SELECT count(*) FROM data_gap") == [(1,)]
    assert all(start >= datetime(2026, 11, 20) for _, start, _ in kite.calls)

    # A split is applied retroactively: halved prices => full re-download for RELIANCE only.
    data[RELIANCE] = daily(DAYS, 1000, skip={MISSING}, factor=0.5)
    s3 = run(conn, kite)
    assert s3["full_refetch"] == ["RELIANCE"]
    first = q(conn, "SELECT close FROM candle_1d WHERE instrument_token = %s ORDER BY ts LIMIT 1", RELIANCE)[0][0]
    assert float(first) == pytest.approx(daily(DAYS, 1000, factor=0.5)[DAYS.index(date(2026, 10, 2))]["close"])
    assert [r[0] for r in q(conn, "SELECT status FROM sync_run WHERE job = 'backfill_day' ORDER BY id")] == ["SUCCESS"] * 3


def test_one_failing_instrument_does_not_undo_others(seeded):
    conn = seeded
    kite = FakeHistKite({NIFTY: daily(DAYS, 20000), RELIANCE: daily(DAYS, 1000)}, fail={RELIANCE})
    s = run(conn, kite)
    assert s["status"] == "PARTIAL"
    assert "RELIANCE" in s["failures"]
    assert q(conn, "SELECT count(*) > 0 FROM candle_1d WHERE instrument_token = %s", NIFTY) == [(True,)]


def test_find_gaps_only_inside_own_history():
    cal = {date(2026, 1, d): 75 for d in (1, 2, 5, 6, 7)}
    mine = {date(2026, 1, 2): 75, date(2026, 1, 5): 70, date(2026, 1, 7): 75}
    # Jan 1 is before the instrument's history; Jan 6 is missing entirely; Jan 5 is short.
    assert [d for d, _ in bf.find_gaps(cal, mine)] == [date(2026, 1, 5), date(2026, 1, 6)]
    assert bf.find_gaps(cal, {}) == []


def intraday(days, last_bar_for, base):
    out = []
    for d in days:
        t = datetime.combine(d, time(9, 15), tzinfo=IST)
        while t.time() <= last_bar_for(d):
            out.append({"date": t, "open": base, "high": base, "low": base, "close": base, "volume": 10})
            t += timedelta(minutes=5)
    return out


def test_intraday_session_change_is_not_a_gap(seeded):
    conn = seeded
    days = list(weekdays(date(2026, 11, 2), date(2026, 11, 27)))
    switch = date(2026, 11, 16)  # stocks stop trading at 15:15 from here; the index keeps printing
    nifty = intraday(days, lambda d: time(15, 25), 20000)
    rel = intraday(days, lambda d: time(15, 25) if d < switch else time(15, 10), 1000)
    spec = Spec("5minute", "candle_5m", max_days=100, default_days=40, overlap=timedelta(days=1),
                universes=("FNO_UNDERLYINGS",))
    s = run_interval(conn, FakeHistKite({NIFTY: nifty, RELIANCE: rel}), spec,
                     now=datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc), per_second=1000,
                     sleep=lambda s: None, progress=None)
    assert s["status"] == "SUCCESS"
    assert q(conn, "SELECT count(*) FROM candle_5m WHERE instrument_token = %s", RELIANCE) == [(len(rel),)]
    assert q(conn, "SELECT count(*) FROM data_gap WHERE timeframe = '5minute'") == [(0,)]


def test_intraday_gaps_follow_each_stocks_own_session():
    t = lambda hh, mm: time(hh, mm)
    idx = {date(2026, 11, d): (t(9, 15), t(15, 25), 75) for d in (2, 3, 4, 5, 6)}
    idx[date(2026, 11, 8)] = (t(18, 0), t(19, 5), 14)            # special (Muhurat-style) session
    mine = {
        date(2026, 11, 2): (t(9, 15), t(15, 25), 75),             # old full session: fine
        date(2026, 11, 3): (t(9, 15), t(15, 10), 72),             # 15:15 stock session: fine
        date(2026, 11, 4): (t(9, 15), t(15, 10), 70),             # two holes inside
        date(2026, 11, 5): (t(9, 30), t(15, 10), 69),             # started late
        # Nov 6 missing entirely
        date(2026, 11, 8): (t(18, 0), t(18, 50), 11),             # 15 min before index end: fine
    }
    gaps = dict(bf.find_intraday_gaps(idx, mine))
    assert set(gaps) == {date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6)}
    assert "2 missing bars" in gaps[date(2026, 11, 4)]
    assert "starts 09:30" in gaps[date(2026, 11, 5)]


def test_write_candles_into_table_with_extra_defaulted_column(test_db):
    """candle_1m has a NOT NULL DEFAULT `complete` column the staging copy must fill."""
    from datetime import datetime, timezone

    from services.backfill.backfill import write_candles
    test_db.autocommit = True
    test_db.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type) "
                    "VALUES (256265, 'NSE', 'NIFTY 50', 'INDICES', 'EQ') ON CONFLICT DO NOTHING")
    ts = datetime(2026, 1, 5, 3, 45, tzinfo=timezone.utc)
    with test_db.transaction():
        assert write_candles(test_db, "candle_1m", 256265, [(256265, ts, 1, 2, 0.5, 1.5, 0, None)], False) == 1
    assert test_db.execute("SELECT complete FROM candle_1m").fetchall() == [(True,)]
