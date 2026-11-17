"""Woolworths transport: plain curl_cffi with browser-impersonated TLS. No
browser, no login, no token (validated 2026-10-05 from direct Indian egress
and through a residential AU proxy exit).

woolworths.com.au is an Angular app behind Akamai Bot Manager. Everything
the storefront shows comes from its own JSON API on the same host:

  * UI      https://www.woolworths.com.au/apis/ui/...
    Search (POST Search/products, page size capped at 36 upstream), product
    detail (product/detail/<stockcode>), bulk tiles (products/<a,b,c>),
    in-store stock (product/<stockcode>/Stores), new arrivals (POST
    Products/New), the category tree (PiesCategoriesWithSpecials, ~850 KB),
    category / specials browse (POST browse/category), autocomplete
    (search-suggestions/suggestionsb2c) and the store locator
    (StoreLocator/Stores|Store|Suburbs).

  * V3      https://www.woolworths.com.au/api/v3/ui/...
    Pick-up / Direct to Boot locations (fulfilment/stores).

  * GRAPHQL https://www.woolworths.com.au/graphql
    Ratings (bulk, with the star breakdown) and paged reviews. The search
    and browse tiles always carry a zeroed Rating block; the site fills it
    from this endpoint, and so do we. Introspection is disabled.

A session GETs the homepage once before its first API call so it carries the
Akamai cookies (_abck, bm_sz) the way a browser tab would. Sessions live in
a process-wide identity_pool.Pool in exclusive mode (since 2026-11-09): a
request borrows one for ONE call and hands it back, so the next request on
any of the pod's 64 threads (and the fan-out workers) reuses that warm-up
(before, each thread kept a session and warmed it per thread). A retryable
failure marks the session dead (retired on give-back); a session is also
retired after WOOLWORTHS_SESSION_USES calls or WOOLWORTHS_SESSION_MAX_AGE
seconds.

Blocks: none seen. If the pod's egress ever starts answering 403/429 (or
HTML where JSON is expected), new sessions ride the fallback exit
(config.woolworths_fallback_proxy(), config.WOOLWORTHS_FALLBACK_PROXY_COUNTRY)
for config.WOOLWORTHS_BLOCK_COOLDOWN seconds, the same shape as the kick
transport. That exit is the US gateway exit since 2026-11-11 (it was an AU
residential exit; evidence in config.py's Woolworths block): a homepage-warmed
gateway session answers every surface, and from the US gateway the catalogue
is the variant the pod's own IP gets (an Australian address gets another one,
with 14-digit case barcodes). While sessions ride the gateway, a call's last
retry rides config.woolworths_last_retry_proxy() (the AU residential exit) on
a session of its own.

Failure taxonomy (scraper_errors, mapped to HTTP by route_glue):
  WoolworthsUpstreamError  transport failure / 5xx              — retryable
  WoolworthsBlocked        403 / 429 / HTML where JSON expected — retryable on a new exit
  WoolworthsBadRequest     upstream 400                         — never retried
  WoolworthsNotFound       404 / missing entity                 — never retried
"""
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import egress
import identity_pool
from scraper_errors import BadRequest, Blocked, NotFound, UpstreamError
from scraper_utils import debug, fanout

SITE = "https://www.woolworths.com.au"
UI = SITE + "/apis/ui"
V3 = SITE + "/api/v3/ui"
GRAPHQL = SITE + "/graphql"
IMPERSONATE = "chrome"

TIMEOUT = 45
PAGE_TIMEOUT = 60
FANOUT_WORKERS = 6

HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": egress.site_accept_language("woolworths"),
    "referer": SITE + "/",
    "origin": SITE,
}
PAGE_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": egress.site_accept_language("woolworths"),
    "upgrade-insecure-requests": "1",
}


class WoolworthsUpstreamError(UpstreamError):
    """Transport failure or 5xx — retryable."""


class WoolworthsBlocked(WoolworthsUpstreamError, Blocked):
    """403 / 429 or an HTML body where JSON was expected — retryable."""


class WoolworthsBadRequest(BadRequest):
    """Upstream 400 — the params were rejected. Never retried."""


class WoolworthsNotFound(NotFound):
    """Entity / page does not exist — never retried."""


# ---- pooled sessions -----------------------------------------------------------
# Direct egress by default; after a block new sessions go through a sticky
# residential exit for a cooldown. A session owns ONE curl handle, so the pool
# lends it to one request at a time; threads take turns on it.
_fallback_until = 0.0
_fallback_lock = threading.Lock()


def _proxy_for_new_session():
    forced = config.woolworths_proxy()
    if forced:
        return forced
    if time.time() < _fallback_until:
        return config.woolworths_fallback_proxy()
    return None


class _Session(identity_pool.Identity):
    """One curl session on one exit, warmed on the homepage by the mint."""

    def __init__(self, proxy):
        super().__init__(exit=proxy)
        # None (direct), a proxy URL, or "gateway" / "gateway:au" (an exit_gateway.Session:
        # the same get / post surface, the homepage cookies kept in its own jar)
        self.curl = egress.new_session(proxy, impersonate=IMPERSONATE, use_thread_local_curl=False)
        self.closed = False

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.curl.close()
        except Exception:
            pass


def _mint(key, hint=None):
    """The pool's mint: a session on the tier of the moment, warmed once."""
    sess = _Session(_proxy_for_new_session())
    _warm(sess)
    return sess


def _warm(sess):
    """One homepage GET so the session carries Akamai's cookies. Best
    effort: the API call that follows classifies a real block."""
    try:
        sess.curl.get(SITE + "/", headers=PAGE_HEADERS, timeout=PAGE_TIMEOUT, allow_redirects=True)
    except Exception:
        pass


_sessions = identity_pool.Pool(
    "woolworths", _mint, mode="exclusive",
    budget=lambda: config.WOOLWORTHS_SESSION_USES,
    max_age=lambda: config.WOOLWORTHS_SESSION_MAX_AGE,
    on_retire=lambda ident, reason: ident.close())


def _on_session(fn):
    """fn(sess) on a borrowed session. A retryable failure (a block, a
    transport error, HTML where JSON was expected) marks it dead, so it is
    retired on give-back and the retry rides a fresh session / exit."""
    sess = _sessions.borrow()
    try:
        return fn(sess)
    except WoolworthsUpstreamError:
        sess.dead = True
        raise
    finally:
        _sessions.give_back(sess)


def _note_block():
    """A 403/429 on direct egress: send new sessions through a residential
    exit for a while (no-op when no fallback country is configured)."""
    global _fallback_until
    if config.woolworths_fallback_proxy() is not None:
        with _fallback_lock:
            _fallback_until = time.time() + config.WOOLWORTHS_BLOCK_COOLDOWN


def dump_debug(name, text):
    debug.dump("WOOLWORTHS_DEBUG_DIR", name, text, encoding="utf-8")


# ---- requests --------------------------------------------------------------------

def _error_message(resp):
    """{"ResponseStatus": {"Message": ...}} (the UI API) or
    {"errors": [{"message": ...}]} (GraphQL) -> the message."""
    try:
        body = resp.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    status = body.get("ResponseStatus")
    if isinstance(status, dict):
        message = status.get("Message") or status.get("ErrorCode")
        if isinstance(message, str) and message.strip():
            return message.strip()
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        message = errors[0].get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    message = body.get("Message")
    return message.strip() if isinstance(message, str) and message.strip() else None


def _classify(resp, label):
    status = resp.status_code
    if status == 404:
        raise WoolworthsNotFound(f"{label} not found")
    if status in (403, 429):
        dump_debug("blocked", resp.text)
        _note_block()
        raise WoolworthsBlocked(f"HTTP {status} on {label}")
    if status == 400:
        raise WoolworthsBadRequest(_error_message(resp) or f"upstream rejected {label}")
    if status == 401:
        raise WoolworthsBadRequest(f"{label} needs a Woolworths login")
    if status >= 500 or status not in (200, 204):
        raise WoolworthsUpstreamError(f"HTTP {status} on {label}")


def _json_of(resp, label):
    body = resp.text or ""
    if resp.status_code == 204 or not body.strip():
        return None
    if not body.lstrip().startswith(("{", "[")):
        # An unknown /api path answers 200 with the Angular shell, and so
        # does an Akamai interstitial: both are "not JSON".
        dump_debug("nonjson", body)
        raise WoolworthsBlocked(f"{label} returned HTML, not JSON")
    try:
        return resp.json()
    except Exception:
        dump_debug("badjson", body)
        raise WoolworthsUpstreamError(f"could not parse JSON from {label}")


def _last_retry_exit():
    """The exit of a call's LAST retry while new sessions ride the gateway
    exit: config.woolworths_last_retry_proxy() (the AU residential exit
    that was the block fallback before 2026-11-11), so a gateway the site
    refuses still gets one try on the old exit. None on every other exit
    (direct and proxy sessions retry as they always did)."""
    if not config.gateway_exit(_proxy_for_new_session()):
        return None
    return config.woolworths_last_retry_proxy()


def _on_own_session(fn, proxy):
    """fn(sess) on a warmed session of its own on `proxy`, outside the pool
    (whose sessions ride the exit of the moment)."""
    sess = _Session(proxy)
    try:
        _warm(sess)
        return fn(sess)
    finally:
        sess.close()


def _retrying(fn):
    """fn(sess) on a borrowed session, config.MAX_RETRIES times; the failed
    call already retired its session (_on_session). The last retry of a
    call on the gateway exit rides _last_retry_exit()."""
    last = None
    for attempt in range(1, config.MAX_RETRIES + 1):
        last_exit = _last_retry_exit() if 1 < attempt == config.MAX_RETRIES else None
        try:
            if last_exit:
                return _on_own_session(fn, last_exit)
            return _on_session(fn)
        except WoolworthsUpstreamError as e:      # includes WoolworthsBlocked
            last = e
        if attempt < config.MAX_RETRIES:
            time.sleep(config.RETRY_BACKOFF * attempt)
    raise last


def _label(url):
    return url.replace(UI, "").replace(V3, "v3:").replace(SITE, "")


def get_json(url, params=None, *, label=None):
    """GET one JSON endpoint. `params` values that are None are dropped."""
    label = label or _label(url)
    query = {k: v for k, v in (params or {}).items() if v is not None}

    def once(sess):
        try:
            resp = sess.curl.get(url, params=query or None, headers=HEADERS, timeout=TIMEOUT,
                                 allow_redirects=True)
        except Exception as e:
            raise WoolworthsUpstreamError(f"request failed: {type(e).__name__}: {e}")
        _classify(resp, label)
        return _json_of(resp, label)

    return _retrying(once)


def post_json(url, body, *, label=None):
    """POST a JSON body to one JSON endpoint."""
    label = label or _label(url)

    def once(sess):
        try:
            resp = sess.curl.post(url, json=body, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        except Exception as e:
            raise WoolworthsUpstreamError(f"request failed: {type(e).__name__}: {e}")
        _classify(resp, label)
        return _json_of(resp, label)

    return _retrying(once)


def ui(path, params=None, **kwargs):
    """GET https://www.woolworths.com.au/apis/ui<path>."""
    return get_json(UI + path, params, **kwargs)


def ui_post(path, body, **kwargs):
    """POST https://www.woolworths.com.au/apis/ui<path>."""
    return post_json(UI + path, body, **kwargs)


def v3(path, params=None, **kwargs):
    """GET https://www.woolworths.com.au/api/v3/ui<path>."""
    return get_json(V3 + path, params, **kwargs)


def graphql(query, variables=None):
    """POST one GraphQL document -> the `data` member. A GraphQL-level error
    with no data is an upstream failure (the queries here are constants)."""
    body = post_json(GRAPHQL, {"query": query, "variables": variables or {}}, label="graphql") or {}
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise WoolworthsUpstreamError(_graphql_error(body) or "graphql returned no data")
    return data


def _graphql_error(body):
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return errors[0].get("message")
    return None


# ---- fan-out ------------------------------------------------------------------------

# Long-lived workers (sessions are pooled process-wide, so the workers share
# the request threads' warmed sessions; the executor just avoids a thread
# pool per call).
_fanout = ThreadPoolExecutor(max_workers=FANOUT_WORKERS * 4, thread_name_prefix="woolworths-fanout")


def run_parallel(fns):
    return fanout.on_pool_caller_first(_fanout, fns)


def soft(fn, default=None):
    """Wrap an optional lookup (ratings on a listing): any upstream failure
    yields `default` instead of failing the endpoint."""
    return fanout.soft(fn, default, (UpstreamError, BadRequest, NotFound))


if __name__ == "__main__":
    # Smoke test: python woolworths/fetch.py [stockcode]
    code = sys.argv[1] if len(sys.argv) > 1 else "888140"
    detail = ui(f"/product/detail/{code}")
    product = (detail or {}).get("Product") or {}
    print(f"product {code}: {product.get('DisplayName')} ${product.get('Price')}")
    hits = ui_post("/Search/products", {"SearchTerm": "milk", "PageNumber": 1, "PageSize": 5,
                                        "SortType": "TraderRelevance", "Filters": [], "IsSpecial": False,
                                        "Location": "/shop/search/products?searchTerm=milk"})
    print("search:", hits.get("SearchResultsCount"), "results")
    stores = ui("/StoreLocator/Stores", {"Max": 3, "Division": "SUPERMARKETS", "Facility": "", "postcode": "2000"})
    print("stores:", [s.get("Name") for s in stores.get("Stores") or []])
