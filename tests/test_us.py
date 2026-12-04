from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from services.us import backfill as bf
from services.us import scan
from services.us.tiingo import Budget, NotFound, Tiingo, TiingoError
from tests.conftest import q

KEY = "secret-tiingo-key-123"


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Resp:
    def __init__(self, status, data):
        self.status_code, self._d, self.text = status, data, str(data)

    def json(self):
        return self._d


class FakeHttp:
    """Serves bars per symbol from a dict; records requests."""

    def __init__(self, series, status=None):
        self.series, self.status, self.calls = series, status or {}, []

    def get(self, url, params, headers, timeout):
        assert headers["Authorization"] == f"Token {KEY}"
        sym = url.rsplit("/daily/", 1)[1].split("/")[0].upper()
        self.calls.append((sym, params["startDate"]))
        if sym in self.status:
            return Resp(self.status[sym], {"detail": "nope"})
        start = date.fromisoformat(params["startDate"])
        return Resp(200, [b for b in self.series.get(sym, []) if date.fromisoformat(b["date"][:10]) >= start])


def bars(n, start=date(2024, 1, 1), px=100.0, drift=0.002, scale=1.0):
    out, d, p = [], start, px
    rng = np.random.default_rng(len(str(px)) + n)
    while len(out) < n:
        if d.weekday() < 5:
            p *= 1 + drift + rng.normal(0, 0.01)
            out.append({"date": f"{d}T00:00:00.000Z", "close": p, "adjOpen": p * scale * 0.995,
                        "adjHigh": p * scale * 1.01, "adjLow": p * scale * 0.99, "adjClose": p * scale,
                        "adjVolume": 1_000_000})
        d += timedelta(days=1)
    return out


@pytest.fixture
def db(test_db):
    test_db.autocommit = True
    return test_db


def test_last_completed_session():
    et = lambda *a: datetime(*a, tzinfo=bf.ET)  # noqa: E731
    assert bf.last_completed_session(et(2026, 12, 4, 17, 0)) == date(2026, 12, 3)   # Fri before 18:00
    assert bf.last_completed_session(et(2026, 12, 4, 18, 5)) == date(2026, 12, 4)
    assert bf.last_completed_session(et(2026, 12, 6, 12, 0)) == date(2026, 12, 4)   # Sunday -> Friday


def test_budget_waits_for_the_rolling_hour(db):
    clock, slept = Clock(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)), []
    b = Budget(db, per_hour=3, per_day=100, clock=clock, sleep=slept.append)
    for k in range(3):
        b.acquire()
        b.record("X", 200)
        clock.t += timedelta(minutes=1)
    assert b.wait_seconds() == pytest.approx(57 * 60 + 1)
    b.acquire()
    assert slept and slept[-1] == pytest.approx(57 * 60 + 1)
    with pytest.raises(TiingoError, match="budget exhausted"):
        b.acquire(max_wait_s=0)


def test_errors_never_leak_the_key_and_map_status(db):
    b = Budget(db, clock=Clock(datetime(2026, 12, 4, tzinfo=timezone.utc)), sleep=lambda s: None)

    class Boom:
        def get(self, url, **kw):
            raise ConnectionError(f"failed https://api.tiingo.com?token={KEY}")
    with pytest.raises(TiingoError) as ei:
        Tiingo(KEY, b, session=Boom()).daily("AAPL", date(2024, 1, 1))
    assert KEY not in str(ei.value)
    with pytest.raises(NotFound):
        Tiingo(KEY, b, session=FakeHttp({}, {"ZZZZ": 404})).daily("ZZZZ", date(2024, 1, 1))
    with pytest.raises(TiingoError, match="rejected the API key"):
        Tiingo(KEY, b, session=FakeHttp({}, {"AAPL": 401})).daily("AAPL", date(2024, 1, 1))
    assert q(db, "SELECT count(*) FROM us_api_call") == [(3,)]


def test_backfill_incremental_skip_readjust_and_not_found(db):
    series = {"SPY": bars(600, start=date(2024, 8, 1)), "NVDA": bars(600, start=date(2024, 8, 1), px=50)}
    last_day = date.fromisoformat(series["SPY"][-1]["date"][:10])
    clock = Clock(datetime.combine(last_day, datetime.min.time(), timezone.utc) + timedelta(hours=23, minutes=30))
    http = FakeHttp(series, {"GONE": 404})
    client = Tiingo(KEY, Budget(db, clock=clock, sleep=lambda s: None), session=http)
    bf.upsert_symbols(db, [{"symbol": s, "name": s, "sector": "T"} for s in ("SPY", "NVDA", "GONE")], "U")
    st = bf.run(db, client, ["SPY", "NVDA", "GONE"], date(2005, 1, 1), now=clock.t, progress=None)
    last = date.fromisoformat(series["SPY"][-1]["date"][:10])
    assert st["updated"] == 2 and st["not_found"] == ["GONE"] and st["bars"] == 1200
    assert q(db, "SELECT max(ts) FROM us_candle_1d WHERE symbol = 'NVDA'") == [(last,)]
    calls = len(http.calls)
    st = bf.run(db, client, ["SPY", "NVDA", "GONE"], date(2005, 1, 1), now=clock.t, progress=None)
    assert st["skipped_up_to_date"] == 3 and len(http.calls) == calls          # nothing to fetch, no requests
    # a split re-adjusts history: overlap mismatch -> one full re-download for that symbol
    series["NVDA"] = bars(601, start=date(2024, 8, 1), px=50, scale=0.1)
    nxt = Clock(clock.t + timedelta(days=3))
    st = bf.run(db, client, ["NVDA"], date(2005, 1, 1), now=nxt.t, progress=None)
    assert st["readjusted"] == ["NVDA"] and http.calls[-1] == ("NVDA", "2005-01-01")
    assert q(db, "SELECT count(*) FROM us_candle_1d WHERE symbol = 'NVDA'")[0][0] == 601


def test_incomplete_today_bar_not_stored(db):
    now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)                 # 10:00 ET Friday
    series = {"SPY": bars(10, start=date(2026, 11, 20))}
    client = Tiingo(KEY, Budget(db, clock=Clock(now), sleep=lambda s: None), session=FakeHttp(series))
    bf.upsert_symbols(db, [{"symbol": "SPY", "name": "SPY", "sector": "ETF"}], "BENCHMARK")
    bf.run(db, client, ["SPY"], date(2026, 11, 1), now=now, progress=None)
    assert q(db, "SELECT max(ts) FROM us_candle_1d")[0][0] == date(2026, 12, 3)


def test_scan_scores_and_stores(db):
    now = datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)
    series = {"SPY": bars(400, start=date(2025, 6, 1), drift=0.0005),
              "UPCO": bars(400, start=date(2025, 6, 1), px=80, drift=0.003),
              "DNCO": bars(400, start=date(2025, 6, 1), px=80, drift=-0.003)}
    client = Tiingo(KEY, Budget(db, clock=Clock(now), sleep=lambda s: None), session=FakeHttp(series))
    bf.upsert_symbols(db, [{"symbol": "SPY", "name": "SPY", "sector": "ETF"}], "BENCHMARK")
    bf.upsert_symbols(db, [{"symbol": s, "name": s, "sector": "T"} for s in ("UPCO", "DNCO")], "TESTU")
    bf.run(db, client, ["SPY", "UPCO", "DNCO"], date(2025, 1, 1), now=now, progress=None)
    st = scan.run(db, "TESTU", "SPY")
    assert st["scanned"] == 2 and q(db, "SELECT count(*) FROM us_scan_result") == [(2,)]
    up = dict(st["ranked"])["UPCO"]
    dn = dict(st["ranked"])["DNCO"]
    assert up["score"] > dn["score"] and "CLOSE_ABOVE_SMA50" in dn["failed_rules"]


def test_scan_pools_several_universes(db):
    now = datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)
    syms = ("SPY", "AAA", "BBB")
    client = Tiingo(KEY, Budget(db, clock=Clock(now), sleep=lambda s: None),
                    session=FakeHttp({s: bars(400, start=date(2025, 6, 1)) for s in syms}))
    for s, u in zip(syms, ("BENCHMARK", "U1", "U2")):
        bf.upsert_symbols(db, [{"symbol": s, "name": s, "sector": "T"}], u)
    bf.upsert_symbols(db, [{"symbol": "AAA", "name": "AAA", "sector": "T"}], "U2")     # in both indices
    bf.run(db, client, list(syms), date(2025, 1, 1), now=now, progress=None)
    assert scan.run(db, ["U1", "U2"], "SPY")["scanned"] == 2 and scan.run(db, "U1", "SPY")["scanned"] == 1
