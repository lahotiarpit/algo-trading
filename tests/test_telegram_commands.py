from services.alerts.commands import poll
from services.alerts.outbox import collect
from services.alerts.telegram import Telegram, dispatch
from tests.conftest import q
from tests.test_execution import setup, status  # noqa: F401  (setup is a fixture)

ME, STRANGER = "111", "999"


class FakeTg:
    """Records outgoing calls; hands out queued updates once (like Telegram with an offset)."""

    def __init__(self, updates=()):
        self.chat_id, self.updates = ME, list(updates)
        self.sent, self.answers, self.cleared, self.offsets = [], [], [], []

    def get_updates(self, offset, wait=0):
        self.offsets.append(offset)
        out = [u for u in self.updates if offset is None or u["update_id"] >= offset]
        return out

    def send(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))

    def answer_callback(self, cid, text):
        self.answers.append(text)

    def clear_buttons(self, message_id):
        self.cleared.append(message_id)


def msg(uid, text, chat=ME, sender=None):
    return {"update_id": uid, "message": {"message_id": uid, "text": text, "chat": {"id": int(chat)},
                                          "from": {"id": int(sender or chat)}}}


def button(uid, data, chat=ME, sender=None):
    return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "data": data, "from": {"id": int(sender or chat)},
                                                 "message": {"message_id": 50, "chat": {"id": int(chat)}}}}


def test_new_candidate_alert_carries_approve_reject_buttons(setup):
    conn, _, _, _, cid, _ = setup
    q(conn, "DELETE FROM alert_cursor WHERE source = 'order_event' RETURNING 1")
    conn.execute("INSERT INTO alert_cursor (source, last_id) VALUES ('order_event', 0)")
    collect(conn)
    markup = q(conn, "SELECT reply_markup FROM alert_outbox WHERE kind = 'candidate'")[0][0]
    assert markup["inline_keyboard"][0][0]["callback_data"] == f"approve:{cid}"
    assert markup["inline_keyboard"][0][1]["callback_data"] == f"reject:{cid}"


def test_dispatch_sends_buttons_to_telegram(setup):
    conn = setup[0]
    conn.execute("INSERT INTO alert_outbox (kind, dedupe_key, body, reply_markup) VALUES "
                 "('candidate', 'k1', 'hi', '{\"inline_keyboard\": []}')")
    sent = []

    class S:
        def post(self, url, json, timeout):
            sent.append(json)

            class R:
                def json(self_inner):
                    return {"ok": True, "result": {}}
            return R()
    dispatch(conn, Telegram("t:x", ME, session=S()))
    assert sent[0]["reply_markup"] == {"inline_keyboard": []}


def test_approve_button_approves_once_and_clears_buttons(setup):
    conn, _, _, _, cid, _ = setup
    tg = FakeTg([button(1, f"approve:{cid}")])
    assert poll(conn, tg, ME) == [f"button approve #{cid}"]
    assert status(conn, cid) == "MANUALLY_APPROVED"
    assert q(conn, "SELECT actor FROM order_event WHERE entity = 'candidate' AND to_state = 'MANUALLY_APPROVED'") \
        == [(f"telegram:{ME}",)]
    assert tg.answers == ["Done"] and tg.cleared == [50] and "approved" in tg.sent[0][0]
    assert poll(conn, tg, ME) == []                          # offset saved: the tap isn't replayed
    assert tg.offsets[-1] == 2


def test_reject_button_records_reason(setup):
    conn, _, _, _, cid, _ = setup
    poll(conn, FakeTg([button(1, f"reject:{cid}")]), ME)
    assert status(conn, cid) == "REJECTED"
    assert q(conn, "SELECT detail->>'reason' FROM order_event WHERE to_state = 'REJECTED'") == \
        [("rejected via Telegram button",)]


def test_stale_button_explains_and_changes_nothing(setup):
    conn, _, _, _, cid, _ = setup
    q(conn, "UPDATE trade_candidate SET status = 'CANCELLED' WHERE id = %s RETURNING 1", cid)
    tg = FakeTg([button(1, f"approve:{cid}")])
    poll(conn, tg, ME)
    assert status(conn, cid) == "CANCELLED" and tg.answers == ["Not changed"]
    assert "is CANCELLED" in tg.sent[0][0]


def test_other_chats_are_ignored_silently(setup):
    conn, _, _, _, cid, _ = setup
    tg = FakeTg([button(1, f"approve:{cid}", chat=STRANGER), msg(2, f"/approve {cid}", chat=STRANGER),
                 msg(3, f"/approve {cid}", chat=ME, sender=STRANGER)])   # someone else inside a group chat
    out = poll(conn, tg, ME)
    assert all(o.startswith("ignored") for o in out)
    assert status(conn, cid) == "RISK_APPROVED" and tg.sent == [] and tg.answers == []


def test_text_commands(setup):
    conn, _, _, _, cid, _ = setup
    tg = FakeTg([msg(1, "/list"), msg(2, "/reject 5"), msg(3, f"/reject {cid} earnings next week"),
                 msg(4, f"/approve {cid}"), msg(5, "hello")])
    poll(conn, tg, ME)
    texts = [t for t, _ in tg.sent]
    assert f"#{cid} TESTCO" in texts[0] and tg.sent[0][1]["inline_keyboard"][0][0]["callback_data"] == f"approve:{cid}"
    assert "reason is required" in texts[1]
    assert "rejected: earnings next week" in texts[2] and status(conn, cid) == "REJECTED"
    assert "is REJECTED" in texts[3]                          # already decided
    assert "Commands" in texts[4]


def test_bad_update_does_not_stop_the_rest(setup):
    conn, _, _, _, cid, _ = setup

    class Flaky(FakeTg):
        def send(self, text, reply_markup=None):
            if "Commands" in text:
                raise RuntimeError("boom")
            super().send(text, reply_markup)
    tg = Flaky([msg(1, "/help"), msg(2, f"/approve {cid}")])
    out = poll(conn, tg, ME)
    assert out[0].startswith("error on update 1") and status(conn, cid) == "MANUALLY_APPROVED"
