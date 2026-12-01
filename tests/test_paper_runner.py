from datetime import date, timedelta

import pytest

from services.execution.engine import ExecutionEngine, MarketState
from services.execution.paper_runner import PaperRunner, RunnerConfig
from services.risk_engine import kill_switch
from services.risk_engine.risk import RiskConfig, RiskEngine
from shared.broker.paper import PaperBroker, PaperConfig
from tests.conftest import q
from tests.test_execution import NOW, TOKEN, approve, setup, status  # noqa: F401  (setup is a fixture)

EOD = NOW + timedelta(hours=5, minutes=30)   # 16:00 IST


class FakeQuotes:
    def __init__(self, price=99.0):
        self.price, self.fail, self.calls = price, False, 0
        self.now = NOW

    def quotes(self, symbols):
        self.calls += 1
        if self.fail:
            raise ConnectionError("quote API unreachable")
        return {t: (self.price, self.now) for t in symbols}


def runner_for(conn, eng, quotes, clock_box):
    return PaperRunner(conn, eng, quotes, RunnerConfig(submit_every_s=0, expire_every_s=0, reconcile_every_s=0),
                       clock=lambda: clock_box[0])


def test_entry_fill_stop_exit_and_heartbeat(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    quotes, clock = FakeQuotes(99.0), [NOW]
    r = runner_for(conn, eng, quotes, clock)
    rep = r.tick(NOW)
    assert rep["submitted"] == [cid] and status(conn, cid) == "OPEN"
    quotes.price = 100.6
    r.tick(NOW + timedelta(seconds=5))
    assert status(conn, cid) == "POSITION_OPEN"
    quotes.price = 94.9                                   # through the 95.00 stop
    rep = r.tick(NOW + timedelta(seconds=10))
    assert (cid, "STOP") in rep["exits"] and status(conn, cid) == "CLOSED"
    beat = q(conn, "SELECT detail->>'market_open' FROM service_heartbeat WHERE service = 'paper_runner'")
    assert beat == [("true",)]


def test_market_closed_does_nothing(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    quotes = FakeQuotes()
    r = runner_for(conn, eng, quotes, [EOD])
    assert r.tick(EOD) == {"market_open": False}
    assert quotes.calls == 0 and status(conn, cid) == "MANUALLY_APPROVED"


def open_position(conn, eng, r, quotes):
    cid = q(conn, "SELECT id FROM trade_candidate")[0][0]
    approve(conn, cid)
    quotes.price = 101.0
    r.tick(NOW)
    assert status(conn, cid) == "POSITION_OPEN"
    return cid


def test_end_of_day_marks_exit_and_next_open_executes_it(setup):
    conn, eng, broker, market, _, _ = setup
    quotes, clock = FakeQuotes(), [NOW]
    r = runner_for(conn, eng, quotes, clock)
    cid = open_position(conn, eng, r, quotes)
    # 49 prior closes at 120: SMA50 with today's 101 is ~119.6 -> close below SMA50
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO candle_1d (instrument_token, ts, open, high, low, close, volume) "
                        "VALUES (%s, %s, 120, 120, 120, 120, 1000)",
                        [(TOKEN, date(2026, 12, 1) - timedelta(days=i)) for i in range(49)])
    out = r.end_of_day(EOD)
    assert out["next_open_exits"] == ["TESTCO: CLOSE_BELOW_SMA50"]
    assert r.end_of_day(EOD) is None                      # once per day
    summary = q(conn, "SELECT body FROM alert_outbox WHERE kind = 'summary'")[0][0]
    assert "Paper account" in summary and "TESTCO: CLOSE_BELOW_SMA50" in summary
    assert status(conn, cid) == "POSITION_OPEN"           # not sold overnight
    nxt = NOW + timedelta(days=1)
    quotes.now = nxt
    rep = r.tick(nxt)
    assert (cid, "CLOSE_BELOW_SMA50") in rep["exits"] and status(conn, cid) == "CLOSED"
    assert q(conn, "SELECT pending_exit_reason FROM trade_candidate WHERE id = %s", cid) == [(None,)]


def test_quote_outage_sets_disconnect_switch(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    quotes = FakeQuotes()
    quotes.fail = True
    r = runner_for(conn, eng, quotes, [NOW])
    r.tick(NOW)
    assert "BROKER_DISCONNECTED" not in kill_switch.active(conn)
    r.tick(NOW + timedelta(minutes=6))
    assert "BROKER_DISCONNECTED" in kill_switch.active(conn)


def test_restart_restores_cash_positions_and_resting_orders(setup):
    conn, eng, broker, market, cid, _ = setup
    quotes = FakeQuotes()
    r = runner_for(conn, eng, quotes, [NOW])
    open_position(conn, eng, r, quotes)
    cash_before = broker.get_margins()["cash"]
    pos_before = {t: p.quantity for t, p in broker.get_positions().items()}
    # A second candidate resting as an open buy-stop.
    conn.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type, sector) "
                 "VALUES (2, 'NSE', 'OTHER', 'NSE', 'EQ', 'Energy')")
    conn.execute("""INSERT INTO trade_candidate (instrument_token, strategy, generated_at, direction, score, entry_low,
                    entry_high, stop_price, expires_at, rationale, status, quantity)
                    VALUES (2, 'vcp_positional_v1', %s, 'LONG', 80, 50, 51.5, 48, %s, '{}', 'MANUALLY_APPROVED', 100)""",
                 (NOW - timedelta(hours=1), NOW + timedelta(days=3)))
    other = q(conn, "SELECT id FROM trade_candidate WHERE instrument_token = 2")[0][0]
    market.update(2, 49.0, NOW)
    broker.on_price(2, 49.0)
    eng.submit_entry(other)
    assert status(conn, other) == "OPEN"
    client_id = q(conn, "SELECT client_order_id::text FROM broker_order WHERE candidate_id = %s", other)[0][0]

    # "Restart": brand-new broker and engine, rebuilt from the database.
    broker2 = PaperBroker(PaperConfig(spread_bps=0, slippage_bps=0, charges_pct=0))
    eng2 = ExecutionEngine(conn, broker2, RiskEngine(RiskConfig()), MarketState(), clock=lambda: NOW)
    info = eng2.restore_paper(1_000_000)
    assert info["cash"] == pytest.approx(cash_before)
    assert {t: p.quantity for t, p in broker2.get_positions().items()} == pos_before
    assert info["orders_replaced"] == 1
    assert [o.request.client_order_id for o in broker2.get_orders()] == [client_id]
    assert eng2.reconcile()["position_differences"] == {}


def test_failing_action_logged_once_and_loop_continues(setup):
    conn, eng, broker, market, _, _ = setup
    quotes = FakeQuotes()
    r = runner_for(conn, eng, quotes, [NOW])
    cid = open_position(conn, eng, r, quotes)
    conn.execute("DELETE FROM position")                  # corrupt state: exit will raise
    quotes.price = 90.0
    r.tick(NOW + timedelta(seconds=5))
    r.tick(NOW + timedelta(seconds=10))
    errs = q(conn, "SELECT count(*) FROM risk_event WHERE rule_code = 'PAPER_RUNNER_ERROR'")[0][0]
    assert errs == 1
    assert status(conn, cid) == "POSITION_OPEN"
