import hashlib
from datetime import datetime, timezone

import pytest

from shared.broker.kite_auth import (
    KiteAuthError, StoredToken, TokenStore, check_with_kite, checksum, exchange_request_token,
    login_url, mask, next_expiry, parse_redirect,
)


class FakeKeyring:
    def __init__(self):
        self.data = {}

    def set_password(self, s, a, v):
        self.data[(s, a)] = v

    def get_password(self, s, a):
        return self.data.get((s, a))

    def delete_password(self, s, a):
        del self.data[(s, a)]


def test_login_url_requires_real_key():
    assert "api_key=abc" in login_url("abc")
    with pytest.raises(KiteAuthError):
        login_url("replace_me")


def test_checksum_is_sha256_of_concatenation():
    assert checksum("k", "r", "s") == hashlib.sha256(b"krs").hexdigest()


@pytest.mark.parametrize("raw", [
    "http://127.0.0.1:8765/kite/callback?action=login&type=login&status=success&request_token=TOK123",
    "/kite/callback?request_token=TOK123&status=success",
    "request_token=TOK123",
])
def test_parse_redirect(raw):
    assert parse_redirect(raw) == "TOK123"


def test_parse_redirect_rejects_failure_and_missing():
    with pytest.raises(KiteAuthError):
        parse_redirect("https://x/cb?status=cancelled&request_token=T")
    with pytest.raises(KiteAuthError):
        parse_redirect("https://x/cb?status=success")


def test_expiry_is_next_6am_ist():
    # 2026-12-01 10:00 IST -> 2026-12-02 06:00 IST (00:30 UTC)
    assert next_expiry(datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)) == datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc)
    # 2026-12-01 05:00 IST (before 6) -> same day 06:00 IST
    assert next_expiry(datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc)) == datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc)


def test_token_store_roundtrip_and_validity():
    kr = FakeKeyring()
    store = TokenStore("key", backend=kr)
    now = datetime.now(timezone.utc)
    tok = StoredToken("secret-token", "AB1234", now, next_expiry(now))
    store.save(tok)
    assert store.load_valid().access_token == "secret-token"
    store.save(StoredToken("old", "AB1234", now, datetime(2020, 1, 1, tzinfo=timezone.utc)))
    assert store.load_valid() is None
    store.clear()
    assert store.load() is None


def test_exchange_uses_kite_session():
    class FakeKite:
        def generate_session(self, request_token, api_secret):
            assert (request_token, api_secret) == ("RT", "SEC")
            return {"access_token": "AT", "user_id": "AB1234"}

    tok = exchange_request_token("key", "SEC", "RT", kite=FakeKite())
    assert tok.access_token == "AT" and tok.user_id == "AB1234"


def test_exchange_error_does_not_chain_details():
    class Boom:
        def generate_session(self, *a, **k):
            raise RuntimeError("Invalid checksum")

    with pytest.raises(KiteAuthError) as ei:
        exchange_request_token("key", "SEC", "RT", kite=Boom())
    assert "Invalid checksum" in str(ei.value)
    assert ei.value.__cause__ is None


def test_mask():
    assert mask("AB1234") == "**1234"


def test_check_with_kite_tells_rejected_from_unreachable():
    class TokenException(Exception):
        pass

    class FakeKite:
        def __init__(self, exc=None):
            self.exc, self.token = exc, None

        def set_access_token(self, t):
            self.token = t

        def profile(self):
            if self.exc:
                raise self.exc
            return {"user_id": "AB1234"}

    now = datetime.now(timezone.utc)
    tok = StoredToken("AT", "AB1234", now, next_expiry(now))
    ok = FakeKite()
    assert check_with_kite("key", tok, kite=ok) == "OK" and ok.token == "AT"
    assert check_with_kite("key", tok, kite=FakeKite(TokenException("Incorrect access_token"))) == "REJECTED"
    assert check_with_kite("key", tok, kite=FakeKite(ConnectionError("offline"))) == "UNKNOWN"
