import json
from datetime import date, datetime, timedelta, timezone

import pytest

from services.alerts.commands import poll
from services.backtester.strategy import StrategyParams
from services.risk_engine import kill_switch
from services.risk_engine.risk import RiskConfig
from services.us import paper
from tests.conftest import q
from tests.test_telegram_commands import ME, FakeTg, button, msg

D0 = date(2026, 12, 3)                                   # Thursday: the scan
D1, D2, D3 = date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
CFG = paper.Config(RiskConfig(), StrategyParams(), slippage_bps=0, sell_fee_bps=0)


def bar(conn, sym, d, o, h, lo, c):
    conn.execute("INSERT INTO us_candle_1d (symbol, ts, open, high, low, close, volume) VALUES (%s,%s,%s,%s,%s,%s,1) "
                 "ON CONFLICT (symbol, ts) DO UPDATE SET open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low, "
                 "close=EXCLUDED.close", (sym, d, o, h, lo, c))


@pytest.fixture
def us(test_db, monkeypatch):
    c = test_db
    c.autocommit = True
    monkeypatch.setenv("BROKER_MODE", "paper")
    monkeypatch.setenv("TRADING_ENABLED", "true")
    kill_switch.clear_switch(c, "GLOBAL", "test")
    for s in ("SPY", "ACME"):
        c.execute("INSERT INTO us_symbol (symbol, name, sector, universes) VALUES (%s, %s, 'Technology', '{U}')", (s, s))
    for d in (D0, D1, D2, D3):
        bar(c, "SPY", d, 1, 1, 1, 1) if d == D0 else None
    bar(c, "ACME", D0, 98, 99, 97, 98)
    c.execute("INSERT INTO us_scan_result (scan_date, strategy, symbol, eligible, score, components, failed_rules) "
              "VALUES (%s, 'v', 'ACME', TRUE, 85, %s, '[]')",
              (D0, json.dumps({"pivot_price": 100.0, "last_contraction_low": 95.0})))
    assert paper.build(c, CFG) == ["ACME"]
    return c


def approve(c, when=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)):      # before Friday's 14:30 UTC open
    cid = q(c, "SELECT id FROM us_candidate")[0][0]
    assert paper.decide(c, cid, True, "user:t")[0]
    c.execute("UPDATE us_candidate SET decided_at = %s", (when,))
    return cid


def day(c, d, *acme):
    bar(c, "SPY", d, 1, 1, 1, 1)
    if acme:
        bar(c, "ACME", d, *acme)
    return paper.step(c, d, CFG)


def status(c):
    return q(c, "SELECT status FROM us_candidate")[0][0]


def test_build_sizes_to_half_percent_risk_and_never_duplicates(us):
    # $50 risk / (103 - 95) = 6 shares
    assert q(us, "SELECT quantity, max_price FROM us_candidate") == [(6, 103)]
    assert paper.build(us, CFG) == []
    assert q(us, "SELECT reply_markup->'inline_keyboard'->0->0->>'callback_data' FROM alert_outbox")[0][0].startswith("approve:US")


def test_unapproved_is_never_bought(us):
    day(us, D1, 99, 102, 98, 101)
    assert status(us) == "AWAITING" and paper.open_positions(us) == []


def test_approval_cannot_fill_a_session_that_already_opened(us):
    approve(us, datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc))            # during Friday's session
    day(us, D1, 99, 102, 98, 101)
    assert paper.open_positions(us) == []
    day(us, D2, 99, 102, 98, 101)
    assert len(paper.open_positions(us)) == 1


def test_buy_then_stop_and_account_adds_up(us):
    approve(us)
    day(us, D1, 99, 102, 98, 101)
    p = paper.open_positions(us)[0]
    assert (p["entry_price"], p["quantity"]) == (100, 6) and paper.cash(us, CFG) == 9400
    assert paper.equity(us, CFG, D1) == 10_006
    day(us, D2, 99, 99, 94, 96)
    assert q(us, "SELECT exit_reason, exit_price, pnl FROM us_position") == [("STOP", 95, -30)]
    assert paper.cash(us, CFG) == 9970 and q(us, "SELECT equity FROM us_paper_day ORDER BY session DESC LIMIT 1") == [(9970,)]
    assert paper.step(us, D2, CFG) == []                                      # a session is processed once


@pytest.mark.parametrize("b, price", [((101, 104, 100.5, 103), 101), ((105, 106, 102, 104), 103), ((105, 106, 104, 105), None)])
def test_gap_and_no_chase_rules(us, b, price):
    approve(us)
    day(us, D1, *b)
    assert [p["entry_price"] for p in paper.open_positions(us)] == ([price] if price else [])


def test_same_day_entry_and_stop_assumes_the_loss(us):
    approve(us)
    day(us, D1, 99, 101, 94, 100)
    assert q(us, "SELECT exit_reason, pnl FROM us_position") == [("STOP_SAME_DAY", -30)]


def test_stop_before_entry_cancels_and_old_plans_expire(us):
    approve(us)
    day(us, D1, 97, 98, 94, 96)
    assert status(us) == "CANCELLED"
    us.execute("UPDATE us_candidate SET status = 'AWAITING'")
    for k in range(4):
        day(us, D2 + timedelta(days=k), 97, 98, 96, 97)
    assert status(us) == "EXPIRED"


def test_global_switch_blocks_us_entries_but_kite_outage_does_not(us):
    approve(us)
    kill_switch.set_switch(us, "GLOBAL", "stop", "t")
    assert "not bought" in day(us, D1, 99, 102, 98, 101)[0] and paper.open_positions(us) == []
    kill_switch.clear_switch(us, "GLOBAL", "t")
    kill_switch.set_switch(us, "BROKER_DISCONNECTED", "kite", "t")
    day(us, D2, 99, 102, 98, 101)
    assert len(paper.open_positions(us)) == 1


def test_close_below_average_sells_at_next_open(us):
    for k in range(1, 60):
        bar(us, "ACME", D0 - timedelta(days=k), 120, 120, 120, 120)
    approve(us)
    day(us, D1, 99, 102, 98, 101)
    assert q(us, "SELECT exit_next FROM us_position") == [("CLOSE_BELOW_SMA50",)]
    day(us, D2, 98, 99, 97, 98)
    assert q(us, "SELECT exit_price, exit_reason FROM us_position") == [(98, "CLOSE_BELOW_SMA50")]


def test_split_rescales_position_instead_of_triggering_the_stop(us):
    approve(us)
    day(us, D1, 99, 102, 98, 101)
    us.execute("UPDATE us_candle_1d SET open=open/2, high=high/2, low=low/2, close=close/2 WHERE symbol='ACME'")   # 2:1
    day(us, D2, 50, 51, 49.5, 50.5)
    p = paper.open_positions(us)[0]
    assert (p["quantity"], p["entry_price"], p["stop_price"]) == (12, 50, 47.5)
    assert paper.equity(us, CFG, D2) == pytest.approx(10_006)


def test_telegram_approves_us_candidates(us):
    cid = q(us, "SELECT id FROM us_candidate")[0][0]
    tg = FakeTg([msg(1, "/list"), button(2, f"approve:US{cid}"), msg(3, f"/reject us{cid} late")])
    poll(us, tg, ME)
    assert "ACME" in tg.sent[0][0] and "approved" in tg.sent[1][0] and "is APPROVED" in tg.sent[2][0]
    assert q(us, "SELECT status, decided_by FROM us_candidate") == [("APPROVED", f"telegram:{ME}")]


def test_daily_cycle_waits_for_a_late_price_then_processes(us, monkeypatch):
    from services.us import daily
    approve(us)
    bar(us, "SPY", D1, 1, 1, 1, 1)
    us.execute("UPDATE us_symbol SET last_date = %s WHERE symbol = 'SPY'", (D1,))
    us.execute("UPDATE us_symbol SET last_date = %s WHERE symbol = 'ACME'", (D0,))
    monkeypatch.setattr(daily.bf, "run", lambda *a, **k: {"stopped_early": None, "failures": {}})
    monkeypatch.setattr(daily.scan, "run", lambda *a, **k: None)
    cfgd = {"start": "2005-01-01", "universes": {"U": ""}}
    soon = datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)                  # 18:30 ET
    assert daily.cycle(us, None, cfgd, CFG, now=soon) == {"sessions": [], "candidates": None, "waiting_for": ["ACME"]}
    bar(us, "ACME", D1, 99, 102, 98, 101)
    us.execute("UPDATE us_symbol SET last_date = %s WHERE symbol = 'ACME'", (D1,))
    out = daily.cycle(us, None, cfgd, CFG, now=soon)
    assert out["sessions"] == [str(D1)] and len(paper.open_positions(us)) == 1
