from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from services.us import moomoo_broker as mb
from services.us import paper
from tests.conftest import q
from tests.test_us_paper import CFG, D1, approve, bar, us  # noqa: F401

LIVE_CFG = replace(CFG, broker="moomoo")
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)           # Mon 10:00 ET


class FakeBroker:
    """Records orders; fills them when told to."""

    def __init__(self):
        self.placed, self.cancelled, self.state = [], [], {}
        self.past, self.history_down = {}, False

    def place(self, symbol, side, qty, price, remark):
        self.placed.append((symbol, side, qty, round(price, 2), remark))
        self.state[remark] = {"order_id": str(len(self.placed)), "status": "SUBMITTED", "filled": 0.0, "avg": 0.0}
        return str(len(self.placed))

    def fill(self, remark, qty, avg, status="FILLED_ALL"):
        self.state[remark] |= {"status": status, "filled": qty, "avg": avg}

    def cancel(self, oid):
        self.cancelled.append(oid)

    def orders(self, past=False):
        if past and self.history_down:
            raise RuntimeError("history timeout")
        return dict(self.past if past else self.state)


def qt(last):
    return {"session": NOW.date(), "last": last, "low": last}


def test_paper_only_guard(monkeypatch):
    import moomoo
    monkeypatch.setattr(moomoo, "OpenSecTradeContext", lambda **kw: object())
    b = mb.MoomooPaper("127.0.0.1", 11111)
    assert b.env == "SIMULATE"
    b.env = "REAL"
    with pytest.raises(mb.RealAccountRefused):
        b._env()
    assert not hasattr(b, "unlock_trade")


def test_entry_in_range_buys_at_max_then_books_fill(us):  # noqa: F811
    c, br = us, FakeBroker()
    cid = approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    (sym, side, qty, px, remark), = br.placed
    assert (sym, side, px) == ("ACME", "BUY", 103.0) and qty > 0
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.5)}, NOW)                 # working order: no duplicate
    assert len(br.placed) == 1
    br.fill(remark, qty, 101.2)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.5)}, NOW)
    (p,) = paper.open_positions(c)
    assert (p["broker"], p["entry_price"], p["quantity"], p["stop_price"]) == ("moomoo", 101.2, qty, 95.0)
    assert q(c, "SELECT status FROM us_candidate WHERE id = %s", cid)[0][0] == "FILLED"
    assert q(c, "SELECT count(*) FROM alert_outbox WHERE kind = 'us_trade'")[0][0] == 1


def test_above_max_waits_and_below_trigger_waits(us):  # noqa: F811
    c, br = us, FakeBroker()
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(104.0)}, NOW)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(99.0)}, NOW)
    assert br.placed == []


def test_awaiting_candidate_is_not_bought(us):  # noqa: F811
    br = FakeBroker()
    mb.tick(us, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    assert br.placed == []


def test_stop_before_entry_cancels(us):  # noqa: F811
    c, br = us, FakeBroker()
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(94.0)}, NOW)
    assert br.placed == [] and q(c, "SELECT status FROM us_candidate")[0][0] == "CANCELLED"


def test_kill_switch_blocks_entry(us):  # noqa: F811
    from services.risk_engine import kill_switch
    c, br = us, FakeBroker()
    approve(c)
    kill_switch.set_switch(c, "GLOBAL", "test", "t")
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    assert br.placed == []
    assert "was not bought" in q(c, "SELECT body FROM alert_outbox WHERE kind = 'us_trade'")[0][0]


def _hold(c, br):
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    br.fill(br.placed[0][4], br.placed[0][2], 101.0)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    return paper.open_positions(c)[0]


def test_stop_sells_marketable_and_books_pnl(us):  # noqa: F811
    c, br = us, FakeBroker()
    p = _hold(c, br)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(94.5)}, NOW)
    sym, side, qty, px, remark = br.placed[-1]
    assert (side, qty, px) == ("SELL", p["quantity"], round(94.5 * 0.97, 2))
    br.fill(remark, qty, 94.4)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(94.4)}, NOW)
    assert paper.open_positions(c) == []
    reason, pnl = q(c, "SELECT exit_reason, pnl FROM us_position")[0]
    assert reason == "STOP" and float(pnl) == pytest.approx((94.4 * (1 - CFG.sell_fee_bps / 1e4) - 101.0) * qty)


def test_exit_next_sells_at_open(us):  # noqa: F811
    c, br = us, FakeBroker()
    p = _hold(c, br)
    c.execute("UPDATE us_position SET exit_next = 'CLOSE_BELOW_SMA50' WHERE id = %s", (p["id"],))
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(100.0)}, NOW)
    assert br.placed[-1][1] == "SELL"
    assert q(c, "SELECT reason FROM us_broker_order ORDER BY id DESC LIMIT 1")[0][0] == "CLOSE_BELOW_SMA50"


def test_stale_order_is_cancelled_and_partial_fill_booked(us):  # noqa: F811
    c, br = us, FakeBroker()
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    remark = br.placed[0][4]
    later = NOW + mb.ORDER_TIMEOUT + timedelta(seconds=1)
    c.execute("UPDATE us_broker_order SET placed_at = %s", (NOW,))
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, later)
    assert br.cancelled == ["1"]
    br.fill(remark, 2, 102.0, status="CANCELLED_PART")
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, later)
    (p,) = paper.open_positions(c)
    assert p["quantity"] == 2 and p["entry_price"] == 102.0


def test_sim_position_is_moved_at_the_live_price(us):  # noqa: F811
    c, br = us, FakeBroker()
    cid = approve(c)
    c.execute("""INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price, bars_held,
                   ref_date, ref_close) VALUES (%s, 'ACME', 5, %s, 100, 95, 2, %s, 100)""", (cid, D1, D1))
    c.execute("UPDATE us_candidate SET status = 'FILLED'")
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(104.0)}, NOW)
    sym, side, qty, px, remark = br.placed[0]
    assert (side, qty, px) == ("BUY", 5, round(104 * 1.01, 2))
    br.fill(remark, 5, 104.1)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(104.0)}, NOW)
    old, new = q(c, "SELECT broker, exit_reason, pnl, entry_price, stop_price, bars_held FROM us_position ORDER BY id")
    assert old[0] == "sim" and old[1] == "MOVED_TO_MOOMOO" and float(old[2]) == pytest.approx(20.5)
    assert new[0] == "moomoo" and new[1] is None and float(new[3]) == 104.1 and float(new[4]) == 95 and new[5] == 2
    assert paper.cash(c, LIVE_CFG) == pytest.approx(10_000 + 20.5 - 5 * 104.1)


def test_sim_position_below_stop_is_stopped_not_moved(us):  # noqa: F811
    c, br = us, FakeBroker()
    cid = approve(c)
    c.execute("""INSERT INTO us_position (candidate_id, symbol, quantity, entry_date, entry_price, stop_price,
                   ref_date, ref_close) VALUES (%s, 'ACME', 5, %s, 100, 95, %s, 100)""", (cid, D1, D1))
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(94.0)}, NOW)
    assert br.placed == [] and paper.open_positions(c) == []


def test_eod_step_in_live_mode_does_not_simulate_fills(us):  # noqa: F811
    c = us
    approve(c)
    d = NOW.date()
    bar(c, "SPY", D1, 1, 1, 1, 1)
    paper.step(c, D1, LIVE_CFG)
    bar(c, "SPY", d, 1, 1, 1, 1)
    bar(c, "ACME", d, 100, 104, 99, 102)                # would have filled in the simulation
    paper.step(c, d, LIVE_CFG)
    assert paper.open_positions(c) == [] and q(c, "SELECT status FROM us_candidate")[0][0] == "APPROVED"


def test_eod_flags_a_stop_the_feed_missed(us):  # noqa: F811
    c, br = us, FakeBroker()
    _hold(c, br)
    bar(c, "SPY", D1, 1, 1, 1, 1)
    paper.step(c, D1, LIVE_CFG)
    d = NOW.date()
    bar(c, "SPY", d, 1, 1, 1, 1)
    bar(c, "ACME", d, 100, 101, 94, 96)
    paper.step(c, d, LIVE_CFG)
    assert q(c, "SELECT exit_next FROM us_position WHERE exit_date IS NULL")[0][0] == "STOP_MISSED"


class LostReply(FakeBroker):
    """The order may arrive (or not), but the reply never does: the library just reports an error."""
    arrives = True

    def place(self, *a):
        super().place(*a)
        if not self.arrives:
            self.state.pop(a[-1])
        raise RuntimeError("PacketErr.Timeout")


def _orders(c):
    return q(c, "SELECT status, note FROM us_broker_order ORDER BY id")


def test_lost_reply_is_not_sent_twice_and_the_fill_is_booked(us):  # noqa: F811
    c, br = us, LostReply()
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    assert _orders(c)[0][0] == "PENDING"                              # unknown, not failed
    br.fill(br.placed[0][4], br.placed[0][2], 101.2)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.5)}, NOW)
    assert len(br.placed) == 1 and _orders(c)[0][0] == "FILLED"
    assert [p["entry_price"] for p in paper.open_positions(c)] == [101.2]


def test_order_that_never_arrived_is_retried_only_after_checking(us):  # noqa: F811
    c, br = us, LostReply()
    br.arrives = False
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, datetime.now(timezone.utc) + timedelta(minutes=1))
    assert len(br.placed) == 1                                        # still checking
    late = datetime.now(timezone.utc) + timedelta(minutes=4)
    br.history_down = True
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, late)
    assert len(br.placed) == 1 and _orders(c)[0][0] == "PENDING"      # history unreadable: proves nothing
    br.history_down = False
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, late)
    assert len(br.placed) == 2                                        # confirmed absent, so tried again
    assert _orders(c)[0][0] == "FAILED" and "PacketErr.Timeout" in _orders(c)[0][1]


def test_order_from_an_earlier_day_is_found_in_history(us):  # noqa: F811
    c, br = us, LostReply()
    approve(c)
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    br.fill(br.placed[0][4], br.placed[0][2], 101.2)
    br.past, br.state = br.state, {}                                  # next day: today's list is empty
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, datetime.now(timezone.utc) + timedelta(days=1))
    assert len(br.placed) == 1 and len(paper.open_positions(c)) == 1


def test_crash_after_sending_keeps_the_order_record(us):  # noqa: F811
    c, br = us, FakeBroker()
    approve(c)
    real = br.place

    def crash(*a):
        real(*a)
        raise KeyError("crashed after sending")
    br.place = crash
    with pytest.raises(KeyError):
        mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    assert _orders(c)[0][0] == "PENDING"
    assert q(c, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database = "
             "(SELECT oid FROM pg_database WHERE datname = current_database())")[0][0] == 0         # lock released
    br.place = real
    mb.tick(c, br, LIVE_CFG, {"ACME": qt(101.0)}, NOW)
    assert len(br.placed) == 1 and len(_orders(c)) == 1                 # found again, not re-sent
