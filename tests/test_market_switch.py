"""The INDIA_BROKER switch, tried with a stand-in second broker whose own API looks nothing like Kite's."""
import sys
import types
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from shared.broker import market
from shared.broker.errors import BrokerAuthError, BrokerSetupError, LoginRejected
from tests.conftest import q

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 22, 14, 0, tzinfo=IST)


class AcmeApi:
    """The stand-in's native API: other names, other numbers, epoch times, newest bar first."""
    expired = False
    names = {"RELIANCE": 9001, "NIFTY 50": 9002}

    def prices(self, scrips):
        if self.expired:
            raise PermissionError("session over")
        return [{"scrip": s, "px": 100.5, "vol": 1000, "o": 99.0, "h": 101.0, "l": 98.0, "prev": 97.0}
                for s in scrips if s in self.names]

    def bars(self, code, start, end, minutes):
        out, t = [], start.astimezone(IST).replace(hour=9, minute=15, second=0, microsecond=0)
        while t <= end:
            if start <= t:
                out.append((int(t.timestamp()), 1.0, 2.0, 0.5, 1.5, 10))
            t += timedelta(minutes=minutes)
            if t.strftime("%H:%M") >= "15:30" or minutes >= 1440:
                t = (t if minutes >= 1440 else t + timedelta(days=1)).replace(hour=9, minute=15)
        return out[::-1]


class AcmeClient:
    def __init__(self, api):
        self.api = api

    def place_order(self, *a, **k):
        raise AssertionError("an order reached the broker")

    def instruments(self, exchange):
        return [{"instrument_token": n, "exchange_token": n, "exchange": exchange, "tradingsymbol": s, "name": s,
                 "segment": "INDICES" if s.startswith("NIFTY") else "NSE", "instrument_type": "EQ", "expiry": "",
                 "strike": 0, "lot_size": 1, "tick_size": 0.05} for s, n in self.api.names.items() if exchange == "NSE"]

    def quote(self, keys):
        try:
            rows = self.api.prices([k.split(":")[1] for k in keys])
        except PermissionError as exc:
            raise LoginRejected(str(exc)) from None
        return {f"NSE:{r['scrip']}": {"instrument_token": self.api.names[r["scrip"]], "last_price": r["px"],
                                      "volume": r["vol"], "last_trade_time": NOW, "depth": {"buy": [], "sell": []},
                                      "ohlc": {"open": r["o"], "high": r["h"], "low": r["l"], "close": r["prev"]}}
                for r in rows}

    def ltp(self, keys):
        return {k: {"instrument_token": v["instrument_token"], "last_price": v["last_price"]}
                for k, v in self.quote(keys).items()}

    def historical_data(self, token, a, b, interval):
        rows = self.api.bars(token, a.replace(tzinfo=IST), b.replace(tzinfo=IST),
                             {"minute": 1, "5minute": 5, "day": 1440}[interval])
        return [{"date": datetime.fromtimestamp(t, IST), "open": o, "high": h, "low": lo, "close": c, "volume": v}
                for t, o, h, lo, c, v in reversed(rows)]


@pytest.fixture
def acme(monkeypatch):
    api = AcmeApi()
    mod = types.ModuleType("shared.broker.india.acme")
    mod.LABEL, mod.LOGIN_HELP, mod.LOGIN_NOTE = "Acme", "acme login", ""
    mod.login_ok, mod.connect, mod.api = (lambda: True), (lambda: AcmeClient(api)), api
    monkeypatch.setitem(sys.modules, "shared.broker.india.acme", mod)
    monkeypatch.setattr(market, "available", lambda: ["acme", "kite"])
    monkeypatch.setattr(market, "_check_own_database", lambda name: None)
    monkeypatch.setenv("INDIA_BROKER", "acme")
    return mod


def test_kite_is_the_default(monkeypatch):
    monkeypatch.setenv("INDIA_BROKER", "")
    assert market.broker_name() == "kite" and market.adapter().LABEL == "Kite"
    assert market.available() == ["kite"]


def test_kite_gets_the_same_calls_and_answers(monkeypatch):
    import shared.broker.kite_client as kc
    monkeypatch.setenv("INDIA_BROKER", "kite")
    monkeypatch.setattr(market, "_check_own_database", lambda name: None)
    seen = []

    class Raw:
        def __getattr__(self, call):
            return lambda *a, **k: seen.append((call, a, k)) or call
    monkeypatch.setattr(kc, "get_kite", Raw)
    k = market.get_market()
    assert k.quote(["NSE:INFY"]) == "quote" and k.historical_data(1, 2, 3, "day") == "historical_data"
    assert k.order_margins([{}]) == "order_margins"
    assert seen[0] == ("quote", (["NSE:INFY"],), {})
    assert not hasattr(k, "place_order")


@pytest.mark.parametrize("name", ["upstoxx", "../kite", "__init__", "os"])
def test_unknown_broker_is_refused(monkeypatch, name):
    monkeypatch.setenv("INDIA_BROKER", name)
    with pytest.raises(BrokerSetupError, match="Available: kite"):
        market.get_market()
    assert market.login_ok() is False


def test_second_broker_meets_the_contract_and_has_no_order_calls(acme):
    k = market.get_market()
    assert k.broker == "acme" and market.problems(k, NOW) == []
    for call in ("place_order", "modify_order", "cancel_order", "place_gtt", "client", "api"):
        assert not hasattr(k, call)


def test_contract_check_catches_wrong_shapes(acme):
    k = market.get_market()
    good = k.historical_data
    k.historical_data = lambda *a: [dict(b, date=b["date"].replace(tzinfo=None)) for b in good(*a)]
    k.ltp = lambda keys: {x: {"instrument_token": 1, "last_price": 5.0} for x in keys}
    bad = " ".join(market.problems(k, NOW))
    assert "time zone" in bad and "instrument_token differs" in bad
    k.historical_data = lambda *a: [dict(b, date=b["date"] + timedelta(minutes=5)) for b in good(*a)]
    assert "START time" in " ".join(market.problems(k, NOW))


def test_incomplete_adapter_is_refused(acme):
    acme.connect = lambda: object()
    with pytest.raises(BrokerSetupError, match="historical_data"):
        market.get_market()
    del acme.LOGIN_HELP
    with pytest.raises(BrokerSetupError, match="LOGIN_HELP"):
        market.adapter()


def test_expired_login_is_recognised_everywhere(acme):
    from services.backfill.backfill import FatalAuthError, _is_retryable
    from services.options.live_quote import LiveQuotes
    acme.api.expired = True
    k = market.get_market()
    with pytest.raises(BrokerAuthError) as e:
        k.quote(["NSE:RELIANCE"])
    assert "token" in str(e.value).lower()                              # what the news and commodity watchers look for
    with pytest.raises(FatalAuthError, match="acme login"):
        _is_retryable(e.value)
    lq = LiveQuotes(k, log=lambda m: None)
    assert lq.get("NSE:RELIANCE") is None and lq.k is None              # reconnects next time


def test_scheduler_messages_name_the_chosen_broker(acme, test_db):
    from services.scheduler.scheduler import Scheduler
    test_db.autocommit = True
    s = Scheduler(test_db, token_ok=lambda: False, spawner=lambda *a: types.SimpleNamespace(pid=1, poll=lambda: None), runner=lambda *a: 0, background=False)
    s.tick(datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc))           # Tue 08:30 IST
    body = q(test_db, "SELECT body FROM alert_outbox WHERE dedupe_key LIKE 'acme_login:%%'")[0][0]
    assert "Acme login needed" in body and "acme login" in body and "Kite" not in body


def test_database_belongs_to_one_broker(acme, test_db):
    from services.instrument_sync import sync
    assert market.database_broker(test_db) is None
    sync.run(["NSE"], kite=market.get_market(), conn=test_db)
    assert market.database_broker(test_db) == "acme"
    assert {t for (t,) in q(test_db, "SELECT instrument_token FROM instrument")} == {9001, 9002}
    with pytest.raises(BrokerSetupError, match="holds acme"):
        market.check_database(test_db, "kite")

    class Kiteish(AcmeClient):
        broker = "kite"
    before = q(test_db, "SELECT count(*) FROM instrument")
    with pytest.raises(RuntimeError, match="holds acme"):
        sync.run(["NSE"], kite=Kiteish(AcmeApi()), conn=test_db)
    assert q(test_db, "SELECT count(*) FROM instrument") == before


def test_database_from_before_the_switch_counts_as_kite(test_db):
    test_db.execute("DROP TABLE market_source")
    test_db.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol) VALUES (1, 'NSE', 'INFY')")
    assert market.database_broker(test_db) == "kite"
    market.claim_database(test_db, "kite")                              # an unmigrated Kite database keeps working
    with pytest.raises(BrokerSetupError):
        market.claim_database(test_db, "acme")
    from tests.conftest import SQL_DIR
    for _ in range(2):
        test_db.execute((SQL_DIR / "021_market_source.sql").read_text())
    assert q(test_db, "SELECT broker FROM market_source") == [("kite",)]


def test_get_market_checks_the_stored_owner(acme, test_db, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("INDIA_BROKER", "kite")
    import shared.broker.kite_client as kc
    from shared.utils import settings
    test_db.execute("INSERT INTO market_source (broker) VALUES ('acme')")
    test_db.commit()
    monkeypatch.setattr(settings, "database_url", lambda *a: test_url)
    test_url = f"host={test_db.info.host} port={test_db.info.port} user={test_db.info.user} " \
               f"password={test_db.info.password} dbname=trading_test"
    monkeypatch.setattr(kc, "get_kite", lambda: AcmeClient(AcmeApi()))
    monkeypatch.setattr(market, "_db_ok", set())
    with pytest.raises(BrokerSetupError, match="holds acme"):
        market.get_market()
