"""woolworths/mobile.py exits: the Sydney gateway exit first, the old AU
residential exit after an exit failure (the failed call retried once, then
new sessions for the cooldown). No network: fake sessions per exit.

    python -m pytest woolworths/test_mobile.py -q
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from woolworths import mobile  # noqa: E402
from scraper_utils.testing import hosted_only

GATEWAY, OLD = "gateway:au", "http://au-residential"


class Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code, self._payload, self.text = status, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def token(value="tok"):
    return Resp(payload={"access_token": value})


def feed(*codes):
    tiles = [{"__typename": "ProductTile", "productId": str(c)} for c in codes]
    return Resp(payload={"data": {"productList": {"productsFeed": tiles}}})


class FakeSession:
    def __init__(self, exit, answer, log):
        self.exit, self.answer, self.log, self.closed = exit, answer, log, False

    def post(self, url, **kw):
        what = "mint" if url == mobile.GUEST else "list"
        self.log.append((self.exit, what))
        out = self.answer(self.exit, what)
        if isinstance(out, Exception):
            raise out
        return out

    def close(self):
        self.closed = True


@pytest.fixture
def app(monkeypatch):
    """`app.answers[(exit, "mint" | "list")]` is a response, an exception, or
    a list of them (one per call); `app.log` is every request as (exit, what)."""
    class App:
        answers, log, sessions = {}, [], []

    def answer(exit, what):
        out = App.answers[(exit, what)]
        return out.pop(0) if isinstance(out, list) else out

    def new_session(exit=None, impersonate="chrome", **kw):
        sess = FakeSession(exit, answer, App.log)
        App.sessions.append(sess)
        return sess

    monkeypatch.setattr(mobile.egress, "new_session", new_session)
    monkeypatch.setattr(mobile.config, "WOOLWORTHS_MOBILE_PROXY_COUNTRY", "gateway:au")
    monkeypatch.setattr(mobile.config, "WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY", "au")
    monkeypatch.setattr(mobile.config, "woolworths_mobile_proxy", lambda fallback=False: OLD if fallback else GATEWAY)
    monkeypatch.setattr(mobile, "_fallback_until", 0.0)
    monkeypatch.setattr(mobile, "_token", {"value": None, "expires": 0.0})
    mobile._drop_session()
    yield App
    mobile._drop_session()


def test_the_gateway_serves_the_mint_and_the_lookups(app):
    app.answers.update({(GATEWAY, "mint"): token(), (GATEWAY, "list"): feed(1, 2)})
    assert mobile.aisle_tile(2, "x", "1139")["productId"] == "2"
    assert mobile.aisle_tile(1, "x", "1139")["productId"] == "1"
    assert app.log == [(GATEWAY, "mint"), (GATEWAY, "list"), (GATEWAY, "list")]      # one session, one token
    assert len(app.sessions) == 1 and mobile._fallback_until == 0.0


def test_a_refused_gateway_call_is_retried_on_the_old_exit_which_then_serves_the_cooldown(app):
    app.answers.update({(GATEWAY, "mint"): token(), (GATEWAY, "list"): Resp(status=403, text="denied"),
                        (OLD, "list"): feed(1)})
    assert mobile.aisle_tile(1, "x", "1139")["productId"] == "1"
    assert app.log == [(GATEWAY, "mint"), (GATEWAY, "list"), (OLD, "list")]          # the token is not bound to an exit
    assert mobile._fallback_until > mobile.time.time() and app.sessions[0].closed
    del app.log[:]
    assert mobile.aisle_tile(1, "x", "1139")["productId"] == "1"
    assert app.log == [(OLD, "list")]                                              # nothing asks the gateway meanwhile
    mobile._fallback_until = mobile.time.time() - 1                                 # the cooldown is over
    del app.log[:]
    app.answers[(GATEWAY, "list")] = feed(1)
    assert mobile.aisle_tile(1, "x", "1139")["productId"] == "1"
    assert app.log == [(GATEWAY, "list")]


def test_a_gateway_that_cannot_mint_falls_back_for_the_mint_too(app):
    app.answers.update({(GATEWAY, "mint"): RuntimeError("gateway 504"), (OLD, "mint"): token(), (OLD, "list"): feed(1)})
    assert mobile.aisle_tile(1, "x", "1139")["productId"] == "1"
    assert app.log == [(GATEWAY, "mint"), (OLD, "mint"), (OLD, "list")]


def test_a_failure_on_the_old_exit_is_not_retried(app):
    """During the cooldown (and with the knob on the old exit) a call fails
    as it did before the gateway: one try per productList type."""
    app.answers.update({(GATEWAY, "mint"): token(), (GATEWAY, "list"): Resp(status=403), (OLD, "list"): Resp(status=403)})
    assert mobile.aisle_tile(1, "tim tam", "1139") is None
    assert app.log == [(GATEWAY, "mint"), (GATEWAY, "list"), (OLD, "list"), (OLD, "list")]   # by id (+ its retry), then search


def test_no_fallback_exit_means_no_retry(app, monkeypatch):
    monkeypatch.setattr(mobile.config, "WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY", None)
    app.answers.update({(GATEWAY, "mint"): token(), (GATEWAY, "list"): Resp(status=403)})
    with pytest.raises(mobile.WoolworthsMobileExitError):
        mobile._product_list("productIds", "1", "1139")
    assert app.log == [(GATEWAY, "mint"), (GATEWAY, "list")] and mobile._fallback_until == 0.0


def test_the_same_exit_on_both_knobs_is_one_tier(app, monkeypatch):
    """The knobs as they were before 2026-11-11 ("au" / "au"): no retry, no cooldown."""
    monkeypatch.setattr(mobile.config, "WOOLWORTHS_MOBILE_PROXY_COUNTRY", "au")
    monkeypatch.setattr(mobile.config, "woolworths_mobile_proxy", lambda fallback=False: OLD)
    app.answers.update({(OLD, "mint"): token(), (OLD, "list"): Resp(status=403)})
    with pytest.raises(mobile.WoolworthsMobileExitError):
        mobile._product_list("productIds", "1", "1139")
    assert app.log == [(OLD, "mint"), (OLD, "list")] and mobile._fallback_until == 0.0


def test_a_graphql_error_is_not_an_exit_failure(app):
    app.answers.update({(GATEWAY, "mint"): token(), (GATEWAY, "list"): Resp(payload={"errors": [{"message": "bad input"}]})})
    with pytest.raises(mobile.WoolworthsMobileError) as err:
        mobile._product_list("productIds", "1", "1139")
    assert not isinstance(err.value, mobile.WoolworthsMobileExitError)
    assert app.log == [(GATEWAY, "mint"), (GATEWAY, "list")] and mobile._fallback_until == 0.0


@hosted_only
def test_the_config_exit_values():
    import config
    saved = config.WOOLWORTHS_MOBILE_PROXY_COUNTRY, config.WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY
    try:
        config.WOOLWORTHS_MOBILE_PROXY_COUNTRY, config.WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY = "gateway:au", None
        assert config.woolworths_mobile_proxy() == "gateway:au"      # the gateway is a value, not a proxy URL
        assert config.woolworths_mobile_proxy(fallback=True) is None
        config.WOOLWORTHS_MOBILE_PROXY_COUNTRY = None
        assert config.woolworths_mobile_proxy() is None
    finally:
        config.WOOLWORTHS_MOBILE_PROXY_COUNTRY, config.WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY = saved
