"""woolworths/fetch.py (the WEB session) on the pooled sessions: no network
(a fake curl session inside a real fetch._Session; the pool's mint is faked
and still runs the homepage warm-up on the fake).

    python -m pytest woolworths/test_fetch.py -q
"""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from woolworths import fetch  # noqa: E402
from scraper_utils.testing import hosted_only


class Resp:
    def __init__(self, status=200, text="", payload=None):
        self.status_code, self.text, self._payload = status, text, payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeCurl:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def get(self, url, **kw):
        self.calls.append(("GET", url))
        return self.responses.pop(0)

    def post(self, url, **kw):
        self.calls.append(("POST", url))
        return self.responses.pop(0)

    def close(self):
        self.closed = True


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(fetch.config, "MAX_RETRIES", 1)
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    monkeypatch.setattr(fetch, "_fallback_until", 0.0)
    queue, minted = [], []

    def fake_mint(key, hint=None):
        sess = fetch._Session(None)
        sess.curl.close()
        sess.curl = FakeCurl(queue.pop(0) if queue else [])
        fetch._warm(sess)                    # the real mint's homepage GET, on the fake
        minted.append(sess)
        return sess

    p = fetch._sessions
    p.clear()
    p._mint_fn = fake_mint
    p.minted = minted
    p.script = lambda *per_session: queue.extend(list(r) for r in per_session)
    yield p
    p.clear()
    p._mint_fn = fetch._mint


def product(n):
    return Resp(text='{"Product": {"Stockcode": %d}}' % n, payload={"Product": {"Stockcode": n}})


@hosted_only
def test_three_threads_share_one_warmed_session_and_a_block_retires_it(pool):
    """Three sequential calls on three different threads ride ONE pooled
    session: the homepage warm-up happens once (before: once per thread).
    A 403 then retires it (closed, nothing idle) and starts the fallback
    cooldown."""
    pool.script([Resp(text="<html>home</html>"), product(1), product(2), product(3), Resp(status=403, text="denied")])
    results = []
    for _ in range(3):
        t = threading.Thread(target=lambda: results.append(fetch.ui("/product/detail/1")))
        t.start()
        t.join()
    assert [r["Product"]["Stockcode"] for r in results] == [1, 2, 3]
    assert len(pool.minted) == 1
    sess = pool.minted[0]
    assert sess.curl.calls[0] == ("GET", "https://www.woolworths.com.au/") and len(sess.curl.calls) == 4
    assert pool.stats()["idle"] == 1 and not sess.closed
    with pytest.raises(fetch.WoolworthsBlocked):
        fetch.ui("/product/detail/1")
    assert sess.dead and sess.closed and pool.stats()["idle"] == 0
    assert fetch._fallback_until > 0


def test_html_where_json_was_expected_retires_the_session(pool):
    pool.script([Resp(text="<html>home</html>"), Resp(text="<html>shell</html>")])
    with pytest.raises(fetch.WoolworthsBlocked):
        fetch.ui("/product/detail/1")
    assert pool.minted[0].closed and pool.stats()["idle"] == 0


# ---- exits: the gateway exit as the block fallback, the old exit on the last retry ----

@pytest.fixture
def exits(pool, monkeypatch):
    """The real mint on fake curl sessions scripted per exit: `exits.script`
    maps an exit (None, "gateway:au", a proxy URL) to one response list per
    session built on it; `exits.built` lists the sessions in build order."""
    scripts, built = {}, []

    def new_session(exit=None, impersonate="chrome", **kw):
        curl = FakeCurl(scripts[exit].pop(0))
        curl.exit = exit
        built.append(curl)
        return curl

    monkeypatch.setattr(fetch.egress, "new_session", new_session)
    monkeypatch.setattr(fetch.config, "MAX_RETRIES", 3)
    monkeypatch.setattr(fetch.config, "WOOLWORTHS_PROXY_COUNTRY", None)
    pool._mint_fn = fetch._mint
    pool.script, pool.built = scripts, built
    return pool


HOME, DENIED = Resp(text="<html>home</html>"), Resp(status=403, text="denied")


@hosted_only
def test_a_gateway_session_is_an_gateway_session():
    sess = fetch._Session("gateway:au")
    try:
        assert sess.curl.via_exit_gateway and sess.curl.country == "au" and sess.exit == "gateway:au"
    finally:
        sess.close()


@hosted_only
def test_block_fallback_on_the_gateway_then_the_last_retry_on_the_old_exit(exits, monkeypatch):
    """Direct is refused -> the retry's session rides the Sydney gateway
    (the fallback exit) -> it is refused too -> the LAST retry rides
    config.woolworths_last_retry_proxy() on a session of its own, which is
    closed after the call and never joins the pool."""
    monkeypatch.setattr(fetch.config, "WOOLWORTHS_FALLBACK_PROXY_COUNTRY", "gateway:au")
    monkeypatch.setattr(fetch.config, "woolworths_last_retry_proxy", lambda: "http://old-exit")
    exits.script.update({None: [[HOME, DENIED]], "gateway:au": [[HOME, DENIED]], "http://old-exit": [[HOME, product(7)]]})
    assert fetch.ui("/product/detail/7")["Product"]["Stockcode"] == 7
    assert [c.exit for c in exits.built] == [None, "gateway:au", "http://old-exit"]
    assert all(c.closed for c in exits.built) and exits.stats()["idle"] == 0
    assert exits.built[2].calls[0] == ("GET", "https://www.woolworths.com.au/")     # warmed like a pooled one


@hosted_only
def test_a_working_gateway_fallback_serves_the_retry_from_the_pool(exits, monkeypatch):
    monkeypatch.setattr(fetch.config, "WOOLWORTHS_FALLBACK_PROXY_COUNTRY", "gateway:au")
    monkeypatch.setattr(fetch.config, "woolworths_last_retry_proxy", lambda: pytest.fail("no last retry needed"))
    exits.script.update({None: [[HOME, DENIED]], "gateway:au": [[HOME, product(7), product(8)]]})
    assert fetch.ui("/product/detail/7")["Product"]["Stockcode"] == 7
    assert fetch.ui("/product/detail/8")["Product"]["Stockcode"] == 8        # the cooldown: the same pooled gateway session
    assert [c.exit for c in exits.built] == [None, "gateway:au"] and exits.stats()["idle"] == 1


@hosted_only
def test_a_proxy_fallback_retries_in_the_pool_as_before(exits, monkeypatch):
    """A fallback exit that is a proxy (the knob on a country): every retry
    is a pooled session on a fresh exit; the last-retry exit is never asked."""
    monkeypatch.setattr(fetch.config, "woolworths_fallback_proxy", lambda: "http://resi")
    monkeypatch.setattr(fetch.config, "woolworths_last_retry_proxy", lambda: pytest.fail("only for the gateway"))
    exits.script.update({None: [[HOME, DENIED]], "http://resi": [[HOME, DENIED], [HOME, product(7)]]})
    assert fetch.ui("/product/detail/7")["Product"]["Stockcode"] == 7
    assert [c.exit for c in exits.built] == [None, "http://resi", "http://resi"]
    assert exits.stats()["idle"] == 1 and not exits.built[2].closed
