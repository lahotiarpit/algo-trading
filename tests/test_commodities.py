from datetime import date, datetime
from zoneinfo import ZoneInfo

import yaml

from services.commodities.core import Matcher, in_mcx_session, mcx_close, pick_contract
from shared.utils.settings import ROOT

IST = ZoneInfo("Asia/Kolkata")
CFG = yaml.safe_load((ROOT / "config" / "commodities.yml").read_text())


def test_mcx_close_follows_us_daylight_time():
    assert mcx_close(date(2026, 12, 11)).strftime("%H:%M") == "23:55"     # New York on standard time
    assert mcx_close(date(2026, 7, 10)).strftime("%H:%M") == "23:30"      # New York on daylight time
    assert in_mcx_session(datetime(2026, 12, 11, 23, 50, tzinfo=IST))
    assert not in_mcx_session(datetime(2026, 7, 10, 23, 50, tzinfo=IST))
    assert not in_mcx_session(datetime(2026, 12, 12, 12, 0, tzinfo=IST))  # Saturday
    assert not in_mcx_session(datetime(2026, 12, 11, 8, 59, tzinfo=IST))


def test_pick_contract_rolls_before_expiry():
    ins = [{"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "DEC", "expiry": date(2026, 12, 18)},
           {"name": "CRUDEOIL", "instrument_type": "FUT", "tradingsymbol": "JAN", "expiry": date(2027, 1, 19)},
           {"name": "CRUDEOIL", "instrument_type": "CE", "tradingsymbol": "OPT", "expiry": date(2026, 12, 16)},
           {"name": "CRUDEOILM", "instrument_type": "FUT", "tradingsymbol": "MINI", "expiry": date(2026, 12, 17)}]
    assert pick_contract(ins, "CRUDEOIL", date(2026, 12, 11), 3)["tradingsymbol"] == "DEC"
    assert pick_contract(ins, "CRUDEOIL", date(2026, 12, 15), 3)["tradingsymbol"] == "JAN"
    assert pick_contract(ins, "GOLD", date(2026, 12, 11), 3) is None


def test_headline_matching_keeps_commodity_news_and_drops_lookalikes():
    m = Matcher.from_config(CFG["commodities"])
    assert m.match("Oil edges lower as US crude and fuel inventories rise") == ["CRUDEOIL"]
    assert m.match("Brent tops $80 after OPEC+ extends cuts") == ["CRUDEOIL"]
    assert m.match("Gold heads for weekly drop as Fed signals more rate hikes") == ["GOLD"]
    assert m.match("Natural gas remains range-bound despite seasonal demand surge") == ["NATURALGAS"]
    assert m.match("Gold and crude slip as dollar firms") == ["CRUDEOIL", "GOLD"]
    for h in ["Oil India shares jump 5% on block deal", "Indian Oil Q2 profit rises", "Palm oil imports fall",
              "Muthoot Finance gold loan book grows", "Goldman Sachs upgrades Infosys",
              "Mahanagar Gas raises CNG prices", "ONGC, Oil and Natural Gas Corp, signs pact", "Sensex rises 300 points"]:
        assert m.match(h) == [], h


def test_watcher_news_then_price_alert_only_with_news(test_db):
    from datetime import timedelta

    from services.commodities.watcher import Watcher
    from services.news.core import Item, Quote, Shock

    conn = test_db
    conn.autocommit = True
    w = Watcher(conn, CFG, send=True)
    now = datetime.now(IST).replace(microsecond=0)          # recent_news compares with the database clock
    w.started = now - timedelta(minutes=5)
    w.contracts = {"CRUDEOIL": {"tradingsymbol": "CRUDEOIL26DECFUT"}, "GOLD": {"tradingsymbol": "GOLD27FEBFUT"}}
    w.quotes = {"CRUDEOIL": Quote(7388, 7613, 0), "GOLD": Quote(1000, 1000, 0)}
    from services.news.classify import Reading

    class FakeAI:                                                   # the reader, without calling the API
        enabled, model, calls = True, "fake", 0

        def classify(self, subject, source, headline, body):
            self.calls += 1
            return Reading(True, "high", "negative", "US crude inventories rose")
    w.ai = FakeAI()

    items = [Item("ET Commodities", "a1", "Oil slips as US crude inventories rise", now - timedelta(minutes=3)),
             Item("ET Markets", "b1", "Oil slips as US crude inventories rise", now - timedelta(minutes=2)),
             Item("Mint", "c1", "Sensex ends flat", now),
             Item("Mint", "d1", "Gold, silver rates today India, 11 December: MCX slips", now)]
    assert w.handle_items(items, now) == 1                          # same headline on two feeds: one alert
    assert w.handle_items(items, now) == 0                          # seen before
    w.handle_shocks([Shock("CRUDEOIL", "DAY_MOVE", "-3.0% today", {"pct": -3.0, "level": 3}),
                     Shock("GOLD", "DAY_MOVE", "+1.0% today", {"pct": 1.0, "level": 1})], now)
    w.flush()
    bodies = [r[0] for r in conn.execute("SELECT body FROM alert_outbox WHERE kind = 'commodity' ORDER BY id")]
    assert len(bodies) == 2                                         # crude news + crude move; gold move had no news
    assert "Oil slips" in bodies[0] and "Reads as <b>negative</b>" in bodies[0]
    assert "-3.0% today" in bodies[1] and "Recent news" in bodies[1]
    assert w.ai.calls == 1                                          # the duplicate headline was not read again
    assert conn.execute("SELECT count(*) FROM market_shock").fetchone()[0] == 2   # both moves logged
