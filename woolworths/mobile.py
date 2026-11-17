"""Woolworths MOBILE app GraphQL - the real per-store PHYSICAL aisle.

The website (woolworths/fetch.py) gives only a merchandising-category aisle and a
boolean in-store stock. The physical aisle ("Aisle 9" + side/bay) is an app-only
field: `inStoreInfo.location.details` on the mobile `productList` query.

====================================================================================
RECIPE (recovered from the 2026-11-05 working client `ww_e2e.py`; re-confirmed as the
contract 2026-11-06). The gate is Akamai Bot Manager's TLS-fingerprint check, which a
**curl_cffi `impersonate="chrome"`** session satisfies - so NO `x-acf-sensor-data`
sensor is needed (the sensor the app sends is an app-client signal; a browser-JA3
client passes without it). The earlier "sensor required / BAD_USER_INPUT" dead end was
a PLAIN (non-impersonated) client being bot-rejected at the TLS layer, NOT an input
problem. Requirements:
  * curl_cffi Session with impersonate="chrome" (same transport the website scraper
    uses) over an **AU residential exit** (config.woolworths_mobile_proxy): the host
    tarpits a non-AU / low-reputation IP;
  * static X-Api-Key (APK) + a guest Bearer (POST /wow/v2/commerce/guest);
  * productListInput {type:"search", argument:<term>, storeId:<website StoreNo>,
    initialLoad:true, pageNumber, pageSize}.
Verified 2026-11-05: colgate -> Aisle 9 @ Belconnen(1139), tim tam -> Aisle 3, etc.
Verified live 2026-11-06 through config.woolworths_mobile_proxy (AU proxy exit):
colgate 6056475 -> Aisle 9 side left bay 15 floor 1 @ Belconnen(1139) (matches Adam), by-id
productIds works (no search needed), un-ranged/un-mapped products return "See in store" nulls.
  python -m woolworths.mobile 1139 <stockcode> <search-term>
EXIT since 2026-11-11: the Sydney gateway exit (config.WOOLWORTHS_MOBILE_PROXY_COUNTRY =
"gateway:au"), the AU residential exit only as the fallback. Through the gateway the app API
sees the gateway's TLS stack from a different Sydney gateway address on every request, and answers
all the same (mint 5/5, productList 56/56, a burst of 15 at concurrency 5; the aisle
data equal to the residential answers above; evidence in config.py's mobile block). The
guest Bearer is not bound to the address that minted it. The US gateway is no use: it
mints, but productList is tarpitted there like on any non-AU address.
====================================================================================

Opt-in per request via the `store` param on /products/details and /products/bulk, and
behind config.WOOLWORTHS_MOBILE_AISLE_ENABLED. Best-effort (products.py wraps it) so a
mobile failure never fails the website response.
"""
import threading
import time
import uuid

import config
import egress
from scraper_utils import sessions

try:
    from curl_cffi import requests as _curl
except Exception:  # pragma: no cover - curl_cffi is always in the image
    _curl = None

MOBILE = "https://prod.mobile-api.woolworths.com.au"
GUEST = MOBILE + "/wow/v2/commerce/guest"
GRAPHQL = MOBILE + "/hermes/iris/v1/graphql?operationName=productList"
IMPERSONATE = "chrome"
USER_AGENT = "Supers/26.21.0 (AndroidPhone; 30)"
TIMEOUT = 45

# Minimal productList selecting only what we use. inStoreInfo.location.details is the
# physical aisle. (The full APK fragment is stale - it selects a removed `lists`.)
PRODUCT_LIST_QUERY = (
    "query productList($productListInput: ProductListInput!){ productList(productListInput:$productListInput){"
    " totalNumberOfProducts productsFeed{ __typename ... on ProductTile{ productId productName{name}"
    " inStoreInfo{ location{ displayInfo{locationText} details{ x y z aisleNumber aisleSide bayNumber"
    " bayNumberAlternate floorNumber location } } } } } } }"
)


class WoolworthsMobileError(Exception):
    """The mobile aisle lookup failed (transport, auth or upstream)."""


class WoolworthsMobileExitError(WoolworthsMobileError):
    """The exit did not get an answer from the app API (transport failure, the
    gateway's own error, a non-200, a body that is not JSON): the one failure
    that is worth another exit. A GraphQL-level error is not one."""


_local = threading.local()
_token = {"value": None, "expires": 0.0}
_token_lock = threading.Lock()
# The exit tiers (same shape as the website transport, woolworths/fetch.py):
# config.WOOLWORTHS_MOBILE_PROXY_COUNTRY first (the Sydney gateway exit since
# 2026-11-11); after an exit failure there, the failed call is retried once and
# new sessions ride config.WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY (the AU
# residential exit this path always used before) for
# config.WOOLWORTHS_BLOCK_COOLDOWN seconds.
_fallback_until = 0.0
_fallback_lock = threading.Lock()


def _has_fallback():
    fallback = config.WOOLWORTHS_MOBILE_FALLBACK_PROXY_COUNTRY
    return bool(fallback) and fallback != config.WOOLWORTHS_MOBILE_PROXY_COUNTRY


def _on_fallback():
    return _has_fallback() and time.time() < _fallback_until


def _note_exit_failure():
    """An exit failure on the first tier: new sessions ride the fallback exit
    for a while (no-op when no fallback exit is configured)."""
    global _fallback_until
    if _has_fallback():
        with _fallback_lock:
            _fallback_until = time.time() + config.WOOLWORTHS_BLOCK_COOLDOWN


def _session():
    fallback = _on_fallback()
    sess = getattr(_local, "mobile_session", None)
    if sess is not None and getattr(_local, "mobile_fallback", False) != fallback:
        _drop_session()         # built on the other tier: the cooldown started or ended
        sess = None
    if sess is None:
        if _curl is None:
            raise WoolworthsMobileError("curl_cffi is required for the mobile aisle API")
        # The exit is "gateway:au" (an exit_gateway.Session: every request leaves from a
        # fresh Sydney gateway address, the browser TLS fingerprint only shapes the hop
        # to the gateway), a sticky AU residential proxy URL (browser TLS fingerprint end
        # to end) or None (direct).
        sess = egress.new_session(config.woolworths_mobile_proxy(fallback=fallback), impersonate=IMPERSONATE)
        _local.mobile_session = sess
        _local.mobile_fallback = fallback
    return sess


def _drop_session():
    sess = getattr(_local, "mobile_session", None)
    _local.mobile_session = None
    sessions.close_quietly(sess)


def _headers(bearer=None):
    head = {
        "X-Api-Key": config.WOOLWORTHS_APP_API_KEY,
        "x-woolies-region": "AU",
        "apigeex-domain": "wow",
        "x-apigee-location": "apigeeX",
        "user-agent": USER_AGENT,
        "content-type": "application/json; charset=utf-8",
        "accept": "application/json",
    }
    if bearer:
        head["authorization"] = "Bearer " + bearer
    return head


def _mint():
    """A fresh guest Bearer (no device attestation; a random device_auth_token works)."""
    try:
        head = dict(_headers())
        head["X-No-Authorization"] = "true"
        resp = _session().post(GUEST, headers=head, json={"device_auth_token": str(uuid.uuid4())}, timeout=TIMEOUT)
    except Exception as exc:
        _drop_session()
        raise WoolworthsMobileExitError("guest mint transport failed: {}".format(exc))
    try:
        token = (resp.json() or {}).get("access_token")
    except Exception:
        token = None
    if not token:
        raise WoolworthsMobileExitError("guest mint returned no access_token (HTTP {})".format(resp.status_code))
    return token


def guest_bearer(force=False, replace=None):
    """Process-wide cached guest Bearer (reddit bearer() pattern). `replace`
    single-flights a re-mint on a 401."""
    now = time.time()
    with _token_lock:
        if replace is not None and _token["value"] not in (None, replace):
            return _token["value"]
        if force or replace is not None or not _token["value"] or now >= _token["expires"]:
            _token["value"] = _mint()
            _token["expires"] = now + config.WOOLWORTHS_GUEST_TOKEN_TTL
        return _token["value"]


def _product_list(list_type, argument, store, page_size=24):
    """POST a `productList` for a store -> the ProductTile feed. `list_type` is the
    ProductListInput type: "productIds" (argument = the stockcode, a direct by-id
    lookup) or "search" (argument = a keyword). An exit failure on the first
    tier (the gateway exit) is retried once on the fallback exit, which then
    serves new sessions for the cooldown (see _fallback_until)."""
    first_tier = not _on_fallback()
    try:
        return _product_list_once(list_type, argument, store, page_size)
    except WoolworthsMobileExitError:
        if not (first_tier and _has_fallback()):
            raise
        _note_exit_failure()
    return _product_list_once(list_type, argument, store, page_size)


def _product_list_once(list_type, argument, store, page_size):
    variables = {"productListInput": {
        "type": list_type,
        "argument": str(argument),
        "storeId": str(store),
        "initialLoad": True,
        "pageNumber": 1,
        "pageSize": page_size,
    }}
    body = {"operationName": "productList", "variables": variables, "query": PRODUCT_LIST_QUERY}

    def once(bearer):
        return _session().post(GRAPHQL, headers=_headers(bearer), json=body, timeout=TIMEOUT)

    bearer = guest_bearer()
    try:
        resp = once(bearer)
        if resp.status_code == 401:
            resp = once(guest_bearer(replace=bearer))
    except Exception as exc:
        _drop_session()
        raise WoolworthsMobileExitError("productList transport failed: {}".format(exc))
    if resp.status_code != 200:
        raise WoolworthsMobileExitError("productList HTTP {} (body: {})".format(resp.status_code, (resp.text or "")[:160]))
    try:
        payload = resp.json() or {}
    except Exception:
        raise WoolworthsMobileExitError("productList returned non-JSON")
    if payload.get("errors"):
        raise WoolworthsMobileError("productList graphql error: {}".format(str(payload["errors"])[:160]))
    feed = (((payload.get("data") or {}).get("productList") or {}).get("productsFeed")) or []
    return [t for t in feed if isinstance(t, dict) and t.get("__typename") == "ProductTile"]


def aisle_tile(stockcode, term, store, page_size=24):
    """Return the ProductTile for `stockcode` at `store` (the inStoreInfo carrier),
    or None. Tries the direct by-id list first (type "productIds", argument = the
    stockcode — the clean path for a known product id) and falls back to the proven
    keyword search (type "search", argument = `term`, matched back to the stockcode)."""
    want = str(stockcode)
    attempts = [("productIds", want)]
    if term and str(term) != want:
        attempts.append(("search", term))
    for list_type, argument in attempts:
        try:
            feed = _product_list(list_type, argument, store, page_size=page_size)
        except WoolworthsMobileError:
            continue              # e.g. the by-id type not accepted upstream -> try search
        for tile in feed:
            if str(tile.get("productId")) == want:
                return tile
    return None


if __name__ == "__main__":  # prod smoke test: python -m woolworths.mobile <store> <stockcode> [term]
    import json
    import sys

    from woolworths import parsers as _P

    _store, _code = sys.argv[1], sys.argv[2]
    _term = sys.argv[3] if len(sys.argv) > 3 else _code
    _tile = aisle_tile(_code, _term, _store)
    print(json.dumps(_P.in_store_location(_tile) if _tile else None, indent=2))
