from services.options.live_quote import LiveQuotes


class FakeKite:
    def __init__(self, plan):
        self.plan = plan                      # list of Exception or price

    def quote(self, keys):
        x = self.plan.pop(0)
        if isinstance(x, Exception):
            raise x
        return {keys[0]: {"last_price": x, "depth": {"buy": [{"price": x - 1}], "sell": [{"price": x + 1}]}}}


class TokenException(Exception):
    pass


def test_network_drop_returns_none_and_backs_off():
    logs = []
    lq = LiveQuotes(FakeKite([ConnectionResetError(54, "Connection reset by peer"), ConnectionError("x"), 100.0]),
                    getter=lambda: None, log=logs.append)
    assert lq.get("MCX:X") is None and lq.wait_s() == 5
    assert lq.get("MCX:X") is None and lq.wait_s() == 10
    assert lq.get("MCX:X") == (100.0, 99.0, 101.0) and lq.fails == 0
    assert any("back after 2" in m for m in logs)


def test_expired_login_reloads_kite_client():
    fresh = FakeKite([200.0])
    lq = LiveQuotes(FakeKite([TokenException("Incorrect `api_key` or `access_token`.")]), getter=lambda: fresh,
                    log=lambda m: None)
    assert lq.get("NSE:SWIGGY") is None and lq.k is None    # old client dropped
    assert lq.get("NSE:SWIGGY") == (200.0, 199.0, 201.0) and lq.k is fresh


def test_backoff_is_capped():
    lq = LiveQuotes(FakeKite([]), getter=lambda: None, log=lambda m: None)
    lq.fails = 50
    assert lq.wait_s() == 60
