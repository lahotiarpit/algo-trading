from datetime import date, datetime, timezone

import pandas as pd

from services.us import moomoo_feed as mf
from tests.conftest import q
from tests.test_us_paper import us  # noqa: F401  (fixture: ACME candidate AWAITING, trigger 100, stop 95)

D = date(2026, 12, 7)


def quote(last, low=None):
    return {"session": D, "last": last, "low": low or last}


CAND = {"kind": "candidate", "id": 2, "symbol": "MAR", "status": "APPROVED", "trigger": 431.17, "max": 444.11,
        "stop": 405.10}
POS = {"kind": "position", "id": 7, "symbol": "DE", "stop": 640.0}


def test_no_event_below_trigger():
    assert mf.events([CAND], {"MAR": quote(430.0)}) == []


def test_trigger_cross_alerts_once_per_day_key():
    (key, body), = mf.events([CAND], {"MAR": quote(432.0)})
    assert key == f"us_live:trigger:2:{D}" and "crossed its buy trigger" in body


def test_above_max_is_a_chase_warning():
    (key, _), = mf.events([CAND], {"MAR": quote(450.0)})
    assert key.startswith("us_live:chase:2:")


def test_awaiting_candidate_gets_no_trigger_alert():
    assert mf.events([{**CAND, "status": "AWAITING"}], {"MAR": quote(432.0)}) == []


def test_stop_uses_day_low_and_wins_over_trigger():
    assert mf.events([POS], {"DE": quote(650.0, low=639.0)})[0][0] == f"us_live:stop:position:7:{D}"
    (key, _), = mf.events([{**CAND, "stop": 431.0}], {"MAR": quote(432.0, low=430.0)})
    assert key.startswith("us_live:stop:candidate:2:")


def test_missing_quote_is_ignored():
    assert mf.events([CAND, POS], {}) == []


def test_us_session_hours():
    assert mf.us_session_open(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc))        # 10:00 ET Mon
    assert not mf.us_session_open(datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc))    # 09:00 ET
    assert not mf.us_session_open(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc))    # Saturday


def test_parse_moomoo_frame():
    df = pd.DataFrame([{"code": "US.BRK.B", "last_price": 500.5, "open_price": 499, "high_price": 501,
                        "low_price": 498, "prev_close_price": 497, "data_date": "2026-12-07", "data_time": "10:01:02"},
                       {"code": "US.X", "last_price": 0}])
    out = mf.parse(df)
    assert list(out) == ["BRK.B"] and out["BRK.B"]["session"] == D and out["BRK.B"]["low"] == 498.0


class FakeFeed:
    def __init__(self, quotes):
        self.q = quotes

    def quotes(self, symbols):
        return {s: v for s, v in self.q.items() if s in symbols}


def test_poll_stores_quotes_and_dedupes_alerts(us):  # noqa: F811
    c = us
    cid = q(c, "SELECT id FROM us_candidate")[0][0]
    c.execute("UPDATE us_candidate SET status = 'APPROVED'")
    watch = mf.watchlist(c)
    assert [(w["symbol"], w["status"]) for w in watch] == [("ACME", "APPROVED")]
    feed = FakeFeed({"ACME": {**quote(101.0), "open": 99.0, "high": 101.5, "prev_close": 98.0, "time": "x"}})
    _, sent = mf.poll_once(c, feed, watch)
    assert sent == [f"us_live:trigger:{cid}:{D}"]
    mf.poll_once(c, feed, watch)                                   # same day again: no second message
    assert q(c, "SELECT count(*) FROM alert_outbox WHERE kind = 'us_live'")[0][0] == 1
    assert float(q(c, "SELECT last FROM us_quote WHERE symbol = 'ACME'")[0][0]) == 101.0


class DroppingCtx:
    """OpenD after a reconnect: it has forgotten our subscriptions until we subscribe again."""
    def __init__(self, ok_after_resub=True):
        self.subs, self.sub_calls, self.ok_after_resub = set(), 0, ok_after_resub

    def subscribe(self, codes, types, subscribe_push=False):
        self.sub_calls += 1
        if self.ok_after_resub:
            self.subs |= set(codes)
        return 0, None

    def get_stock_quote(self, codes):
        if not set(codes) <= self.subs:
            return -1, "Before calling the Get Real-time Quotes interface, please subscribe to Basic data first."
        return 0, pd.DataFrame([{"code": c, "last_price": 10.0, "data_date": "2026-12-08", "data_time": "10:00:00"}
                                for c in codes])


def _feed(ctx, subscribed):
    f = object.__new__(mf.Feed)
    f.cfg, f.ctx, f.subscribed = mf.FeedConfig(), ctx, set(subscribed)
    return f


def test_quotes_resubscribe_after_opend_drops_subscriptions():
    ctx = DroppingCtx()
    f = _feed(ctx, {"AAPL"})            # we think AAPL is subscribed, OpenD has forgotten it
    out = f.quotes({"AAPL"})
    assert out["AAPL"]["last"] == 10.0 and ctx.sub_calls == 1


def test_quotes_still_fails_if_resubscribe_does_not_help():
    f = _feed(DroppingCtx(ok_after_resub=False), {"AAPL"})
    try:
        f.quotes({"AAPL"})
    except RuntimeError as e:
        assert "quote failed" in str(e)
    else:
        raise AssertionError("expected RuntimeError")
