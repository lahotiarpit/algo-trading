from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from services.news.core import (Item, Quote, ShockDetector, build_aliases, expected_volume_fraction, match,
                                priority)
from services.news.sources import parse_nse, parse_rss

IST = ZoneInfo("Asia/Kolkata")
HIGH = ["financial result", "bagging", "credit rating"]
IGNORE = ["esop", "trading window"]
WORDS = ["order", "results", "plunge"]


def _filing(cat, body=""):
    return Item("NSE", "1", cat, None, category=cat, body=body, symbol="X")


def test_filing_priority_by_category():
    assert priority(_filing("Financial Results"), HIGH, IGNORE, WORDS) == "HIGH"
    assert priority(_filing("Closure of Trading Window"), HIGH, IGNORE, WORDS) == "IGNORE"
    assert priority(_filing("Allotment of Securities", "allotment pursuant to ESOP"), HIGH, IGNORE, WORDS) == "IGNORE"
    assert priority(_filing("Allotment of Securities", "preferential allotment"), HIGH, IGNORE, WORDS) == "NORMAL"
    assert priority(_filing("General Updates"), HIGH, IGNORE, WORDS) == "NORMAL"


def test_headline_priority_by_keyword():
    h = Item("ET", "1", "BHEL bags order worth Rs 5,000 crore", None)
    assert priority(h, HIGH, IGNORE, WORDS) == "HIGH"
    assert priority(Item("ET", "2", "BHEL CEO speaks at summit", None), HIGH, IGNORE, WORDS) == "NORMAL"
    assert priority(Item("ET", "3", "Shares in disorder", None), HIGH, IGNORE, WORDS) == "NORMAL"   # whole words


def test_aliases_match_names_not_common_words():
    stocks = {"BHEL": "BHARAT HEAVY ELECTRICALS", "TORNTPHARM": "TORRENT PHARMACEUTICALS L",
              "SBIN": "STATE BANK OF INDIA", "INDIGO": "INTERGLOBE AVIATION", "POWERGRID": "POWER GRID CORP. LTD"}
    al = build_aliases(stocks, {"SBIN": ["SBI"], "BHEL": ["BHEL"], "NOTHELD": ["Ghost"]})
    assert match("Torrent Pharmaceuticals gets USFDA nod", al) == ["TORNTPHARM"]
    assert set(match("SBI raises lending rates; BHEL wins order", al)) == {"SBIN", "BHEL"}
    assert match("sbi is lower case here", al) == []            # short acronyms need their capitals
    assert match("Power Grid Corp shares rise", al) == ["POWERGRID"]
    assert match("India's power demand rises", al) == []
    assert match("Ghost stock rallies", al) == []               # alias for a stock not watched


def test_parse_nse_and_rss():
    nse = b'[{"an_dt":"09-Dec-2026 10:05:54","desc":"Press Release","symbol":"JSL","seq_id":"77",' \
          b'"attchmntText":"Jindal Stainless press release","attchmntFile":"https://x/y.pdf"}]'
    (it,) = parse_nse(nse)
    assert (it.symbol, it.ext_id, it.category, it.published_at.hour) == ("JSL", "77", "Press Release", 10)
    rss = b"""<rss><channel><item><title>Tata Steel&amp;#x27;s open offer</title><link>https://n/1</link>
              <pubDate>Wed, 09 Dec 2026 09:32:22 +0530</pubDate><description>&lt;p&gt;Details&lt;/p&gt;</description>
              </item></channel></rss>"""
    (r,) = parse_rss(rss, "ET")
    assert r.headline == "Tata Steel's open offer" and r.body == "Details" and r.ext_id == "https://n/1"


def _det():
    return ShockDetector([3, 5, 8], 1.2, 5, 15, [3, 6], 15)


def test_day_move_levels_fire_once_and_gaps_skip_lower_levels():
    d, t = _det(), datetime(2026, 12, 9, 10, 0, tzinfo=IST)
    out = d.update({"A": Quote(108.5, 100, 0)}, t)
    assert [s.kind for s in out] == ["DAY_MOVE"] and out[0].detail["level"] == 8
    assert d.update({"A": Quote(109, 100, 0)}, t + timedelta(minutes=1)) == []
    down = d.update({"B": Quote(96.9, 100, 0)}, t)
    assert down[0].detail["level"] == 3 and down[0].detail["pct"] < 0


def test_fast_move_with_cooldown():
    d, t = _det(), datetime(2026, 12, 9, 11, 0, tzinfo=IST)
    d.update({"A": Quote(100, 100, 0)}, t)
    out = d.update({"A": Quote(101.5, 100, 0)}, t + timedelta(minutes=2))
    assert [s.kind for s in out] == ["FAST_MOVE"]
    assert d.update({"A": Quote(103.0, 100, 0)}, t + timedelta(minutes=4))[0].kind == "DAY_MOVE"   # no 2nd fast alert
    # an old price outside the window doesn't count
    d2 = _det()
    d2.update({"A": Quote(100, 100, 0)}, t)
    assert d2.update({"A": Quote(101.5, 100, 0)}, t + timedelta(minutes=10)) == []


def test_volume_uses_intraday_curve_and_resets_daily():
    d, t = _det(), datetime(2026, 12, 9, 10, 15, tzinfo=IST)           # 60 min in: ~25% of a day's volume
    d.avg_volume = {"A": 1_000_000}
    assert d.update({"A": Quote(100, 100, 600_000)}, t) == []           # 2.4x
    out = d.update({"A": Quote(100, 100, 800_000)}, t + timedelta(minutes=1))
    assert out and out[0].kind == "VOLUME" and out[0].detail["level"] == 3
    assert d.update({"A": Quote(100, 100, 0)}, datetime(2026, 12, 10, 9, 20, tzinfo=IST)) == []  # too early
    assert abs(expected_volume_fraction(60) - 0.25) < 1e-9 and expected_volume_fraction(500) == 1.0


def test_two_word_short_names():
    al = build_aliases({"APLAPOLLO": "APL APOLLO TUBES", "BANKINDIA": "BANK OF INDIA",
                        "M&M": "MAHINDRA & MAHINDRA"}, {})
    assert match("Tata Steel open offer for APL Apollo", al) == ["APLAPOLLO"]
    assert match("Bank of Baroda results", al) == []          # "Bank of" is not a name
    assert match("Mahindra & Mahindra sales", al) == ["M&M"]


def test_shock_without_news_is_logged_not_sent(monkeypatch):
    from services.news import watcher as wmod
    from services.news.core import Shock

    class Conn:
        def __init__(self):
            self.rows = []

        def execute(self, sql, params=()):
            self.rows.append(params)

    w = object.__new__(wmod.Watcher)
    w.conn, w.verbose, w.pending, w.quotes = Conn(), False, [], {}
    w.cfg = wmod.Config({"shocks": {"require_news": True}})
    w.ai = type("Off", (), {"enabled": False})()
    ts = datetime(2026, 12, 10, 11, 0, tzinfo=IST)
    news = {"VOLTAS": [], "BSE": [("NSE", "BSE Ltd gets SEBI approval", ts)]}
    monkeypatch.setattr(wmod, "recent_news", lambda conn, sym, *a: news[sym])
    w.handle_shocks([Shock("VOLTAS", "DAY_MOVE", "down 3%", {"pct": -3}),
                     Shock("BSE", "DAY_MOVE", "up 3%", {"pct": 3})])
    assert len(w.conn.rows) == 2                      # both moves logged
    assert len(w.pending) == 1 and "BSE" in w.pending[0][1]

    w.pending, w.cfg = [], wmod.Config({"shocks": {"require_news": False}})
    w.handle_shocks([Shock("VOLTAS", "DAY_MOVE", "down 5%", {"pct": -5})])
    assert len(w.pending) == 1 and "No news found" in w.pending[0][1]
