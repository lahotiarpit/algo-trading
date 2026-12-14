from types import SimpleNamespace

from services.news.classify import NewsClassifier, Reading


class FakeMessages:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.calls = text, stop, []

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self.stop, content=[SimpleNamespace(type="text", text=self.text)])


def client(text, stop="end_turn"):
    m = FakeMessages(text, stop)
    return SimpleNamespace(beta=SimpleNamespace(messages=m)), m


def test_reads_structured_reply_and_builds_the_alert_line():
    c, m = client('{"relevant": true, "materiality": "high", "direction": "positive", "reason": "Q2 profit up 40% YoY"}')
    ai = NewsClassifier(client=c)
    r = ai.classify("SWIGGY (Swiggy Ltd)", "NSE", "Financial results", "Profit up 40%")
    assert r == Reading(True, "high", "positive", "Q2 profit up 40% YoY") and r.clear_and_material()
    assert "Reads as <b>positive</b> (high impact)" in r.line()
    kw = m.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["output_config"]["format"]["type"] == "json_schema"
    assert kw["system"][0]["cache_control"] == {"type": "ephemeral"} and "Text: Profit up 40%" in kw["messages"][0]["content"]


def test_unclear_or_low_impact_is_not_sent():
    assert not Reading(True, "high", "unclear", "results filed without figures").clear_and_material()
    assert not Reading(True, "low", "negative", "routine notice").clear_and_material()
    assert not Reading(False, "high", "positive", "about a different company").clear_and_material()


def test_refusal_bad_json_and_daily_cap_return_none():
    c, _ = client("{}", stop="refusal")
    ai = NewsClassifier(client=c)
    assert ai.classify("X", "s", "h", None) is None and ai.error == "declined"
    c, _ = client("not json")
    ai = NewsClassifier(client=c)
    assert ai.classify("X", "s", "h", None) is None and "unreadable" in ai.error
    c, _ = client('{"relevant": false, "materiality": "low", "direction": "unclear", "reason": "x"}')
    ai = NewsClassifier(client=c, max_calls_per_day=1)
    assert ai.classify("X", "s", "h", None) is not None and ai.classify("X", "s", "h", None) is None


def test_switched_off_without_package_or_credentials():
    ai = NewsClassifier(enabled=False)
    assert not ai.enabled and ai.classify("X", "s", "h", None) is None
