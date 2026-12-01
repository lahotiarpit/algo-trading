import pytest
import requests

from services.alerts.outbox import collect
from services.alerts.telegram import Telegram, TelegramError, dispatch
from services.risk_engine import kill_switch
from tests.conftest import q
from tests.test_execution import approve, setup, tick  # noqa: F401  (setup is a fixture)

TOKEN_SECRET = "123456:ABC-secret-token"


class FakeResp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class FakeSession:
    def __init__(self, fail_first: int = 0, raise_exc: Exception | None = None):
        self.sent, self.fail_first, self.raise_exc = [], fail_first, raise_exc

    def post(self, url, json, timeout):
        assert TOKEN_SECRET in url
        if self.raise_exc:
            raise self.raise_exc
        if self.fail_first:
            self.fail_first -= 1
            return FakeResp({"ok": False, "error_code": 500, "description": "Internal error"})
        self.sent.append(json)
        return FakeResp({"ok": True, "result": {}})


def test_token_never_leaks_in_errors():
    err = requests.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN_SECRET}/sendMessage")
    tg = Telegram(TOKEN_SECRET, "42", session=FakeSession(raise_exc=err))
    with pytest.raises(TelegramError) as ei:
        tg.send("hi")
    assert TOKEN_SECRET not in str(ei.value) and "<token>" in str(ei.value)


def test_missing_config_fails_clearly():
    with pytest.raises(TelegramError):
        Telegram("")
    with pytest.raises(TelegramError):
        Telegram(TOKEN_SECRET, None, session=FakeSession()).send("x")


def start_cursors_at_zero(conn):
    """Alert on every trade event so far, but only on risk events raised after setup
    (setup itself clears the GLOBAL kill switch, which is a real, alertable event)."""
    conn.execute("DELETE FROM alert_cursor")
    conn.execute("INSERT INTO alert_cursor SELECT 'order_event', 0 UNION ALL "
                 "SELECT 'risk_event', coalesce(max(id), 0) FROM risk_event")


def test_trade_lifecycle_alerts_once(setup):
    conn, eng, broker, market, cid, _ = setup
    start_cursors_at_zero(conn)
    approve(conn, cid)
    tick(eng, broker, market, 99.0)
    eng.submit_entry(cid)
    tick(eng, broker, market, 100.5)
    tick(eng, broker, market, 104.0)
    eng.request_exit(cid, "TEST")

    assert collect(conn) == 3
    kinds = [k for (k,) in q(conn, "SELECT kind FROM alert_outbox ORDER BY id")]
    assert kinds == ["candidate", "fill", "exit"]
    session = FakeSession()
    tg = Telegram(TOKEN_SECRET, "42", session=session)
    assert dispatch(conn, tg) == (3, 0)
    texts = [m["text"] for m in session.sent]
    assert "New candidate" in texts[0] and "approve" in texts[0] and "not investment advice" in texts[0]
    assert "625 @ 100.50" in texts[1]
    assert "100.50 → 104.00" in texts[2] and "₹2,188" in texts[2]
    assert all(m["chat_id"] == "42" and m["parse_mode"] == "HTML" for m in session.sent)
    # Nothing is sent twice, and re-collecting finds nothing new.
    assert dispatch(conn, tg) == (0, 0)
    assert collect(conn) == 0


def test_failed_delivery_is_retried(setup):
    conn, *_ = setup
    start_cursors_at_zero(conn)
    assert collect(conn) == 1                       # the RISK_APPROVED candidate from setup
    session = FakeSession(fail_first=1)
    tg = Telegram(TOKEN_SECRET, "42", session=session)
    assert dispatch(conn, tg) == (0, 1)
    assert q(conn, "SELECT attempts, sent_at IS NULL FROM alert_outbox") == [(1, True)]
    assert dispatch(conn, tg) == (1, 0)
    assert q(conn, "SELECT attempts, sent_at IS NOT NULL, last_error FROM alert_outbox") == [(2, True, None)]


def test_kill_switch_alerts_and_html_escaping(setup):
    conn, *_ = setup
    conn.execute("UPDATE instrument SET tradingsymbol = 'M&M'")
    start_cursors_at_zero(conn)
    kill_switch.set_switch(conn, "GLOBAL", "stop <now> & review", "test")
    kill_switch.clear_switch(conn, "GLOBAL", "test")
    collect(conn)
    bodies = [b for (b,) in q(conn, "SELECT body FROM alert_outbox ORDER BY id")]
    assert any("M&amp;M" in b for b in bodies)
    assert any("KILL_SWITCH_GLOBAL" in b and "stop &lt;now&gt; &amp; review" in b for b in bodies)
    assert sum("KILL_SWITCH_GLOBAL" in b for b in bodies) == 2   # set (critical) and clear (info)


def test_first_run_does_not_replay_history(setup):
    conn, *_ = setup                                # setup already produced events
    assert collect(conn) == 0                       # no cursor yet -> starts from "now"
