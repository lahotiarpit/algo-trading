import json
from datetime import date, datetime, timedelta, timezone

import pytest

from services.backtester.strategy import StrategyParams
from services.execution.candidates import create_from_scan
from services.execution.engine import ExecutionEngine, ExecutionError, MarketState
from services.execution.state_machine import IllegalTransition, check, transition
from services.risk_engine import kill_switch
from services.risk_engine.risk import RiskConfig, RiskEngine
from shared.broker.paper import PaperBroker, PaperConfig
from tests.conftest import q

TOKEN = 1
NOW = datetime(2026, 12, 2, 5, 0, tzinfo=timezone.utc)   # Wed 10:30 IST, market open
SCAN = date(2026, 12, 1)


@pytest.fixture
def setup(test_db, monkeypatch):
    conn = test_db
    conn.autocommit = True
    monkeypatch.setenv("BROKER_MODE", "paper")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    conn.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type, sector) "
                 "VALUES (%s, 'NSE', 'TESTCO', 'NSE', 'EQ', 'IT')", (TOKEN,))
    conn.execute("""INSERT INTO scan_result (scan_date, strategy, instrument_token, eligible, score, components,
                    failed_rules, feature_version, config_hash) VALUES (%s, 'vcp_positional_v1', %s, TRUE, 85, %s,
                    '[]', 'daily_v1', 'x')""",
                 (SCAN, TOKEN, json.dumps({"pivot_price": 100.0, "last_contraction_low": 95.0})))
    kill_switch.clear_switch(conn, "GLOBAL", "test")
    stats = create_from_scan(conn, SCAN, StrategyParams(), RiskConfig(), 1_000_000)
    cid = q(conn, "SELECT id FROM trade_candidate")[0][0]
    market = MarketState()
    broker = PaperBroker(PaperConfig(spread_bps=0, slippage_bps=0, charges_pct=0))
    eng = ExecutionEngine(conn, broker, RiskEngine(RiskConfig()), market, clock=lambda: NOW)
    eng.start_session()
    return conn, eng, broker, market, cid, stats


def approve(conn, cid):
    with conn.transaction(), conn.cursor() as cur:
        transition(cur, "candidate", cid, "MANUALLY_APPROVED", "user:test", expected="RISK_APPROVED")


def tick(eng, broker, market, price, at=NOW):
    market.update(TOKEN, price, at)
    broker.on_price(TOKEN, price)
    for o in broker.get_orders():
        eng.apply_order_update(o)


def status(conn, cid):
    return q(conn, "SELECT status FROM trade_candidate WHERE id = %s", cid)[0][0]


def test_candidate_built_with_worst_case_sizing(setup):
    conn, *_, cid, stats = setup
    assert stats["approved"] == ["TESTCO"]
    lo, hi, stop, qty = q(conn, "SELECT entry_low, entry_high, stop_price, quantity FROM trade_candidate")[0]
    assert (float(lo), float(hi), float(stop)) == (100.0, 103.0, 95.0)
    assert qty == 625   # 5,000 / (103 - 95)


def test_full_lifecycle_and_idempotent_fills(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    tick(eng, broker, market, 99.0)                       # below trigger: order rests
    assert eng.submit_entry(cid).approved
    assert status(conn, cid) == "OPEN"
    tick(eng, broker, market, 100.5)                      # breakout: fills
    assert status(conn, cid) == "POSITION_OPEN"
    for o in broker.get_orders():                          # duplicate broker update
        eng.apply_order_update(o)
    assert q(conn, "SELECT count(*) FROM execution_fill") == [(1,)]
    assert q(conn, "SELECT quantity FROM position WHERE instrument_token = %s", TOKEN) == [(625,)]

    tick(eng, broker, market, 104.0)
    eng.request_exit(cid, "TEST_EXIT")
    assert status(conn, cid) == "CLOSED"
    qty, realised = q(conn, "SELECT quantity, realised_pnl FROM position WHERE instrument_token = %s", TOKEN)[0]
    assert qty == 0 and float(realised) == pytest.approx(625 * (104.0 - 100.5))
    trail = [r[0] for r in q(conn, "SELECT to_state FROM order_event WHERE entity = 'candidate' "
                                   "AND entity_id = %s ORDER BY id", cid)]
    assert trail == ["PROPOSED", "RISK_APPROVED", "MANUALLY_APPROVED", "ORDER_REQUESTED", "OPEN", "FILLED",
                     "POSITION_OPEN", "EXIT_REQUESTED", "CLOSED"]


@pytest.mark.parametrize("arrange, code", [
    (lambda conn, mp: kill_switch.set_switch(conn, "GLOBAL", "test stop", "test"), "TRADING_DISABLED"),
    (lambda conn, mp: mp.setenv("TRADING_ENABLED", "false"), "TRADING_DISABLED"),
    (lambda conn, mp: mp.setenv("BROKER_MODE", "live"), "BROKER_MODE_MISMATCH"),
])
def test_entry_blocks(setup, monkeypatch, arrange, code):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    tick(eng, broker, market, 99.0)
    arrange(conn, monkeypatch)
    d = eng.submit_entry(cid)
    assert not d.approved and code in d.violations
    assert q(conn, "SELECT count(*) FROM broker_order") == [(0,)]
    assert status(conn, cid) == "MANUALLY_APPROVED"   # temporary block: still approvable later


def test_stale_data_and_missing_approval_block(setup):
    conn, eng, broker, market, cid, _ = setup
    tick(eng, broker, market, 99.0, at=NOW - timedelta(seconds=30))
    d = eng.submit_entry(cid)                         # RISK_APPROVED only, and stale quote
    assert {"STALE_MARKET_DATA", "MANUAL_APPROVAL_REQUIRED"} <= set(d.violations)


def test_price_below_stop_blocks_resting_entry(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    tick(eng, broker, market, 94.0)
    assert "OUTSIDE_ENTRY_RANGE" in eng.submit_entry(cid).violations


class FlakyBroker(PaperBroker):
    def __init__(self):
        super().__init__(PaperConfig(spread_bps=0, slippage_bps=0, charges_pct=0))
        self.fail_next = True

    def place_order(self, request):
        if self.fail_next:
            self.fail_next = False
            raise TimeoutError("read timed out")
        return super().place_order(request)


def test_broker_timeout_goes_unknown_blocks_then_reconciles(setup):
    conn, _, _, market, cid, _ = setup
    broker = FlakyBroker()
    eng = ExecutionEngine(conn, broker, RiskEngine(RiskConfig()), market, clock=lambda: NOW)
    approve(conn, cid)
    tick(eng, broker, market, 99.0)
    eng.submit_entry(cid)
    assert q(conn, "SELECT state FROM broker_order") == [("UNKNOWN",)]
    assert status(conn, cid) == "UNKNOWN"
    # While an outcome is unknown, no new entry may be sent (even for a different candidate).
    conn.execute("INSERT INTO instrument (instrument_token, exchange, tradingsymbol, segment, instrument_type, sector) "
                 "VALUES (2, 'NSE', 'OTHER', 'NSE', 'EQ', 'IT')")
    conn.execute("""INSERT INTO trade_candidate (instrument_token, strategy, generated_at, direction, score, entry_low,
                    entry_high, stop_price, expires_at, rationale, status, quantity)
                    VALUES (2, 'vcp_positional_v1', %s, 'LONG', 80, 50, 51.5, 48, %s, '{}', 'MANUALLY_APPROVED', 100)""",
                 (NOW - timedelta(hours=1), NOW + timedelta(days=3)))
    other = q(conn, "SELECT id FROM trade_candidate WHERE instrument_token = 2")[0][0]
    market.update(2, 49.5, NOW)
    assert "DUPLICATE_ORDER" in eng.submit_entry(other).violations
    # Reconcile: the broker never received it -> rejected, and entries are possible again.
    report = eng.reconcile()
    assert len(report["not_at_broker"]) == 1
    assert q(conn, "SELECT state FROM broker_order WHERE candidate_id = %s", cid) == [("REJECTED",)]
    assert status(conn, cid) == "REJECTED"
    assert eng.submit_entry(other).approved


def test_exit_allowed_while_kill_switch_active(setup):
    conn, eng, broker, market, cid, _ = setup
    approve(conn, cid)
    tick(eng, broker, market, 101.0)
    eng.submit_entry(cid)
    assert status(conn, cid) == "POSITION_OPEN"
    kill_switch.set_switch(conn, "GLOBAL", "emergency", "test")
    tick(eng, broker, market, 98.0)
    eng.request_exit(cid, "STOP")
    assert status(conn, cid) == "CLOSED"


def test_reconcile_position_mismatch_sets_kill_switch(setup):
    conn, eng, broker, market, cid, _ = setup
    conn.execute("INSERT INTO position (instrument_token, broker_mode, quantity, average_price) "
                 "VALUES (%s, 'paper', 10, 100)", (TOKEN,))
    report = eng.reconcile()
    assert report["position_differences"][TOKEN] == {"db": 10, "broker": 0}
    assert "UNRECONCILED_POSITION" in kill_switch.active(conn)


def test_expire_stale_candidates(setup):
    conn, _, broker, market, cid, _ = setup
    later = NOW + timedelta(days=10)
    eng = ExecutionEngine(conn, broker, RiskEngine(RiskConfig()), market, clock=lambda: later)
    assert eng.expire_stale() == 1
    assert status(conn, cid) == "EXPIRED"


def test_live_mode_refused_and_illegal_transitions(setup):
    conn, _, broker, market, cid, _ = setup
    with pytest.raises(ExecutionError):
        ExecutionEngine(conn, broker, RiskEngine(RiskConfig()), market, mode="live")
    with pytest.raises(IllegalTransition):
        check("candidate", "PROPOSED", "POSITION_OPEN")
    approve(conn, cid)
    with pytest.raises(IllegalTransition):
        approve(conn, cid)   # can't approve twice


def test_next_scan_skips_stocks_held_or_planned_and_sends_no_alert(setup):
    from services.alerts.outbox import collect
    conn, _, _, _, cid, _ = setup
    collect(conn)                                                    # alerts start from here

    def scan(d):
        conn.execute("""INSERT INTO scan_result (scan_date, strategy, instrument_token, eligible, score, components,
                        failed_rules, feature_version, config_hash) SELECT %s, strategy, instrument_token, eligible, score,
                        components, failed_rules, feature_version, config_hash FROM scan_result WHERE scan_date = %s""", (d, SCAN))
        stats = create_from_scan(conn, d, StrategyParams(), RiskConfig(), 1_000_000)
        return stats["created"], stats["already_active"], collect(conn)

    assert scan(date(2026, 12, 2)) == (0, ["TESTCO"], 0)             # still waiting for approval
    conn.execute("UPDATE trade_candidate SET status = 'POSITION_OPEN'")
    assert scan(date(2026, 12, 10)) == (0, ["TESTCO"], 0)            # held, long after the plan's expiry date
    conn.execute("UPDATE trade_candidate SET status = 'CLOSED'")
    assert scan(date(2026, 12, 11)) == (1, [], 1)                    # sold: a new setup is new again


def test_plan_expiring_at_this_close_does_not_hide_a_fresh_setup(setup):
    conn = setup[0]
    last = date(2026, 12, 8)                                         # the 1 Dec plan's fifth and last session
    conn.execute("UPDATE scan_result SET scan_date = %s", (last,))
    assert create_from_scan(conn, last, StrategyParams(), RiskConfig(), 1_000_000)["created"] == 1
