"""Woolworths in-store FLOOR PLAN (store map image), via the Oriient indoor-maps API.

Adam's "store map image" ask. The in-store floor plan the app shows in Product Finder
is a real PNG served by **Oriient** (WW's indoor-maps vendor), not by Woolworths. It is
fetchable fully headless from any IP — no WW guest token, no AU exit, no browser
impersonation — using only the app's Oriient API key (config.WOOLWORTHS_ORIIENT_API_KEY,
lifted from the APK). Verified 2026-11-09: store 1139 Belconnen -> a 3990x2915 PNG with
aisles 1-13 labelled.

Flow (api.au.oriient.me):
  1. POST /auth/api/v3/login?apiKeyId=<KEY>  body {"deviceId": <uuid>}  -> accessToken (JWT ~1h)
     + spaces[0].spaceId. The key is the `apiKeyId` QUERY param. Later calls use Bearer accessToken.
  2. GET /api/v5/space/{spaceId}/buildings  -> every mapped WW store {buildingId, buildingName
     "1139_Woolworths_Belconnen_ACT"} (~1132 stores). Store number = leading digits of buildingName.
  3. GET /api/v4/buildings/{buildingId}/floors?spaceId={spaceId}  -> [{floorId,...}].
  4. GET /api/v4/buildings/{buildingId}/floors/{floorId}?spaceId={spaceId}  -> floorImages[].pngUrl
     (the polished floor-plan PNG, a short-lived GCS-signed URL) + pixelToMeter (for pin overlay) +
     navgraph/obstacles json.

The returned `floor_plan_image_url` is a GCS-signed URL valid for 6 h from issue (measured
2026-11-13 across 5 stores: `Expires` is minted per request, always 360 min out). The store map
info is cached until 1 h before that expiry (_info_ttl) and the /stores/map route for 1 h, so a
cached link always has >= 5 h left. Token + building index are cached in-process.

PIN COORDINATES (fixed 2026-11-10). WW's product x/y (inStoreInfo.location.details) are NOT in
the Oriient map frame: they are Oriient "client coordinates" (Woolworths' planogram, in cm), which
Oriient maps onto its floor frame (metres) with a PER-FLOOR affine converter served by
  5. GET /api/v4/buildings/{buildingId}/floors/coordinates-conversion
     -> [{floorId, translation:{x,y} (m), rotation (radians), scale:{x,y} (~100 = cm->m)}]
Recovered from the WW APK's Oriient SDK (FloorCoordinatesConverter: oriientToClient =
postScale(sx,sy) . postRotate(deg) . setTranslate(-tx,-ty), so client->oriient is the inverse:
oriient = Rotate(-rotation) . (client / scale) + translation). Oriient's floor frame is Y-UP, so
pixel = (x * pixelToMeter, H - y * pixelToMeter) on the H-px-tall plan PNG (see _pixel).
Translations differ per store (-35..+19 m in a 60-store sample) and ~3% of floors are rotated
~90 deg, so the converter is required -- feeding raw client coords to pixelToMeter (the original
code) put every pin ~60x off-canvas, i.e. the image had no pin at all. Verified 2026-11-10 against
ground-truth aisles at 1139 (rotation 0, 30 products), 1662 and 3104 (both rotated ~90 deg).
"""
import hashlib
import logging
import math
import re
import struct
import threading
import time
import uuid

import config
import store_map_render as render
from scraper_errors import NotFound, UpstreamError

try:
    from curl_cffi import requests as _curl
except Exception:  # pragma: no cover
    _curl = None

BASE = "https://api.au.oriient.me"
TIMEOUT = 30
_STORE_RE = re.compile(r"^(\d+)_")

_log = logging.getLogger(__name__)

_lock = threading.Lock()
_token = {"value": None, "space": None, "expires": 0.0}
_index = {"by_store": None, "space": None, "expires": 0.0}
_store_cache = {}   # store_no -> (store_map() result, expires): collapses a bulk's per-product map calls
_plan_cache = {}    # signed plan URL -> (PNG bytes, expires): fetch the ~4 MB plan once per bulk, not per product
_store_flight = {}  # store_no -> Lock (single-flight the metadata fetch across a cold bulk)
_plan_flight = {}   # URL -> Lock (single-flight the plan download across a cold bulk)
_STORE_INFO_MAX_TTL = 5 * 3600   # s; store map info (floors, scale, offsets, converters) -- all stable; the
                                 # only expiring part is the signed plan URL (6 h), see _info_ttl
_STORE_INFO_MARGIN = 3600        # keep at least this much life on a cached signed URL
_STORE_INFO_MIN_TTL = 90         # floor: an URL without a readable Expires is refreshed this often
_PLAN_BYTES_TTL = 90             # s; raw ~4 MB plan bytes are only needed while rendering: short, caps memory
_EXPIRES_RE = re.compile(r"[?&]Expires=(\d+)")
_size_cache = {}    # plan image path (signature stripped) -> ((W, H), expires); held render.DIMS_TTL + shared cache
_s3_local = threading.local()        # boto3 client per thread (a shared client's pool crashes under concurrency)
_s3_create_lock = threading.Lock()   # botocore client creation is not concurrency-safe; serialize it


class WoolworthsMapError(UpstreamError):
    """Oriient transport / upstream failure."""


class _Unauthorized(WoolworthsMapError):
    """Oriient refused the bearer (expired / revoked before our TTL): re-login once."""


def _authed(fn):
    """Run fn(token, space) on the cached Oriient login; a 401 drops the
    cached token, logs in again and replays fn once."""
    token, space = _auth()
    try:
        return fn(token, space)
    except _Unauthorized:
        token, space = _auth(force=True)
        return fn(token, space)


def _session():
    if _curl is None:
        raise WoolworthsMapError("curl_cffi is required for the Oriient store-map API")
    # Plain client (Oriient is a B2B JSON API, not anti-bot gated); no proxy, no impersonation.
    return _curl.Session()


def _req(method, url, bearer=None, json_body=None):
    headers = {"Accept": "application/json", "User-Agent": "okhttp/4.12.0"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    try:
        resp = _session().request(method, url, headers=headers, json=json_body, timeout=TIMEOUT)
    except Exception as exc:
        raise WoolworthsMapError("oriient transport failed: {}".format(exc))
    if resp.status_code == 404:
        raise NotFound("oriient 404: {}".format(url[len(BASE):][:80]))
    if resp.status_code == 401:
        raise _Unauthorized("oriient 401 on {}".format(url[len(BASE):][:80]))
    if resp.status_code != 200:
        raise WoolworthsMapError("oriient HTTP {} on {}".format(resp.status_code, url[len(BASE):][:80]))
    try:
        return resp.json()
    except Exception:
        raise WoolworthsMapError("oriient returned non-JSON")


def _auth(force=False):
    """Cached Oriient access token + the WW spaceId (login once, reuse ~45 min)."""
    now = time.time()
    with _lock:
        if not force and _token["value"] and now < _token["expires"]:
            return _token["value"], _token["space"]
        key = config.WOOLWORTHS_ORIIENT_API_KEY
        data = _req("POST", "{}/auth/api/v3/login?apiKeyId={}".format(BASE, key),
                    json_body={"deviceId": str(uuid.uuid4())})
        token = data.get("accessToken")
        spaces = data.get("spaces") or []
        space = (spaces[0].get("spaceId") if spaces and isinstance(spaces[0], dict) else None)
        if not token or not space:
            raise WoolworthsMapError("oriient login returned no token/space")
        _token.update(value=token, space=space, expires=now + config.WOOLWORTHS_ORIIENT_TOKEN_TTL)
        return token, space


def _buildings_index():
    """Cached {store_number: building} over every mapped WW store."""
    now = time.time()
    with _lock:
        if _index["by_store"] is not None and now < _index["expires"]:
            return _index["by_store"], _index["space"]
    space, rows = _authed(lambda token, space: (
        space, _req("GET", "{}/api/v5/space/{}/buildings".format(BASE, space), bearer=token)))
    by_store = {}
    for b in rows if isinstance(rows, list) else []:
        m = _STORE_RE.match(b.get("buildingName") or "")
        if m:
            by_store.setdefault(m.group(1), b)
    with _lock:
        _index.update(by_store=by_store, space=space, expires=now + config.WOOLWORTHS_ORIIENT_BUILDINGS_TTL)
    return by_store, space


def _floor_plan(floor):
    """floorImages[] -> the polished floor-plan image (pngUrl) + its scale."""
    for img in floor.get("floorImages") or []:
        if not isinstance(img, dict):
            continue
        url = img.get("pngUrl") or img.get("imageUrl") or ""
        if img.get("pngUrl") or "-polished" in url:
            return {"floor_plan_image_url": url,
                    "svg_url": img.get("svgUrl"),
                    "pixel_to_meter": img.get("pixelToMeter"),
                    # private (stripped from the public payload): the plan image's origin in floor
                    # metres -- non-zero on ~3% of floors (up to ~13 m); see _pixel
                    "_image_offset": img.get("imageOffset") or {}}
    return {}


def store_map(store):
    """Store number -> its in-store floor plan(s). `floor_plan_image_url` is a signed PNG URL
    valid 6 h from issue. Raises NotFound when the store has no Oriient map.
    (The public /woolworths/stores/map payload: private `_` floor fields are stripped.)"""
    info = _store_map_full(store)
    return dict(info, floors=[{k: v for k, v in f.items() if not k.startswith("_")} for f in info["floors"]])


def _store_map_full(store):
    """store_map() including the private per-floor fields the pin renderer needs."""
    store = str(store)
    by_store, space = _buildings_index()
    building = by_store.get(store)
    if not building:
        raise NotFound("store {} has no Woolworths in-store map (not mapped in Oriient)".format(store))
    bid = building["buildingId"]

    def read_floors(token, space):
        floors = _req("GET", "{}/api/v4/buildings/{}/floors?spaceId={}".format(BASE, bid, space), bearer=token)
        floors = floors if isinstance(floors, list) else (floors or {}).get("floors") or []
        out = []
        for f in floors:
            fid = f.get("floorId") if isinstance(f, dict) else None
            if not fid:
                continue
            meta = _req("GET", "{}/api/v4/buildings/{}/floors/{}?spaceId={}".format(BASE, bid, fid, space), bearer=token)
            plan = _floor_plan(meta)
            maps = meta.get("maps") or []
            out.append({
                "floor_id": fid,
                "floor_name": meta.get("floorName"),
                "floor_index": meta.get("floorIndex"),
                "is_primary": bool(meta.get("primary")),
                "map_id": (maps[0].get("mapId") if maps and isinstance(maps[0], dict) else None),
                **plan,
            })
        return out

    out_floors = _authed(read_floors)
    return {
        "store": store,
        "store_name": building.get("displayName") or building.get("buildingName"),
        "is_store_mapped": True,
        "space_id": space,
        "building_id": bid,
        "floors": out_floors,
    }


def _fetch_bytes(url):
    try:
        resp = _session().get(url, headers={"User-Agent": "okhttp/4.12.0"}, timeout=TIMEOUT)
    except Exception as exc:
        raise WoolworthsMapError("map image fetch failed: {}".format(exc))
    if resp.status_code != 200:
        raise WoolworthsMapError("map image HTTP {}".format(resp.status_code))
    return resp.content


def _coordinate_converters(building_id):
    """{floorId: converter} -- Oriient's per-floor client->map affine (see module docstring)."""
    def read(token, space):
        return _req("GET", "{}/api/v4/buildings/{}/floors/coordinates-conversion".format(BASE, building_id),
                    bearer=token)
    rows = _authed(read)
    rows = rows if isinstance(rows, list) else (rows or {}).get("floors") or []
    return {r["floorId"]: r for r in rows if isinstance(r, dict) and r.get("floorId")}


def _client_to_map_m(conv, x, y):
    """WW product (client) coordinates -> Oriient floor coordinates in metres. Inverse of the
    SDK's oriientToClient = Scale . Rotate(deg) . Translate(-t):  map = Rotate(-rot) . (client /
    scale) + t  (Android Matrix rotation convention: (x cos - y sin, x sin + y cos))."""
    sx, sy = float(conv["scale"]["x"]), float(conv["scale"]["y"])
    tx, ty = float(conv["translation"]["x"]), float(conv["translation"]["y"])
    th = -float(conv.get("rotation") or 0.0)   # radians
    u, v = float(x) / sx, float(y) / sy
    c, s = math.cos(th), math.sin(th)
    return u * c - v * s + tx, u * s + v * c + ty


def _info_ttl(info, now=None):
    """How long a store's map info may be cached: until _STORE_INFO_MARGIN before the earliest
    signed plan URL in it expires, capped at _STORE_INFO_MAX_TTL. Upstream issues the link for 6 h
    (-> ~5 h here). No readable Expires -> _STORE_INFO_MIN_TTL (the old 90 s behaviour)."""
    now = time.time() if now is None else now
    expiries = []
    for f in info.get("floors") or []:
        m = _EXPIRES_RE.search(f.get("floor_plan_image_url") or "")
        if m:
            expiries.append(int(m.group(1)))
    if not expiries:
        return _STORE_INFO_MIN_TTL
    return max(_STORE_INFO_MIN_TTL, min(_STORE_INFO_MAX_TTL, min(expiries) - now - _STORE_INFO_MARGIN))


def _store_info(store):
    """store_map(store) + the floors' coordinate converters (private `_converters` key), cached
    and single-flighted per store so a bulk request's N per-product lookups fetch the floor
    metadata ONCE, not once per product. (Not the public /stores/map payload -- that calls
    store_map() directly.)"""
    store = str(store)
    with _lock:
        hit = _store_cache.get(store)
        if hit and time.time() < hit[1]:
            return hit[0]
    with render.flight_lock(_store_flight, store):
        with _lock:
            hit = _store_cache.get(store)
            if hit and time.time() < hit[1]:
                return hit[0]
        info = _store_map_full(store)
        info = dict(info, _converters=_coordinate_converters(info["building_id"]))
        with _lock:
            _store_cache[store] = (info, time.time() + _info_ttl(info))
        return info


def _plan_bytes(url):
    """The floor-plan PNG bytes for a signed URL, cached and single-flighted per URL so a
    bulk request's parallel renders fetch the ~4 MB plan ONCE, not once per product. The
    signed URL rotates, so expired entries are purged on miss (they hold multi-MB blobs)
    to keep the cache bounded to the last ~90 s of stores."""
    with _lock:
        hit = _plan_cache.get(url)
        if hit and time.time() < hit[1]:
            return hit[0]
    with render.flight_lock(_plan_flight, url):
        now = time.time()
        with _lock:
            hit = _plan_cache.get(url)
            if hit and now < hit[1]:
                return hit[0]
            for k in [k for k, v in _plan_cache.items() if v[1] <= now]:
                del _plan_cache[k]
        data = _fetch_bytes(url)
        with _lock:
            _plan_cache[url] = (data, now + _PLAN_BYTES_TTL)
        return data


def _plan_size(floor):
    """(W, H) of the floor's plan PNG WITHOUT downloading it: an HTTP Range read of the PNG
    header (IHDR), so choosing a floor costs ~64 bytes even when the pinned image is already
    cached in S3. Cached per image path (the signed query string rotates; the path does not)."""
    url = floor["floor_plan_image_url"]
    key = url.split("?", 1)[0]
    now = time.time()
    with _lock:
        hit = _size_cache.get(key)
        if hit and now < hit[1]:
            return hit[0]
        cached = _plan_cache.get(url)
        head = cached[0] if cached and now < cached[1] else None
    if head is None:
        size = render.plan_dims_cached(key)       # another pod already measured this plan
        if size is not None:
            with _lock:
                _size_cache[key] = (size, now + render.DIMS_TTL)
            return size
        try:
            resp = _session().get(url, headers={"User-Agent": "okhttp/4.12.0", "Range": "bytes=0-63"},
                                  timeout=TIMEOUT)
        except Exception as exc:
            raise WoolworthsMapError("plan header fetch failed: {}".format(exc))
        if resp.status_code not in (200, 206):
            raise WoolworthsMapError("plan header HTTP {}".format(resp.status_code))
        head = resp.content
    if head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        raise WoolworthsMapError("floor plan is not a PNG")
    size = struct.unpack(">II", head[16:24])
    render.remember_plan_dims(key, *size)
    with _lock:
        _size_cache[key] = (size, now + render.DIMS_TTL)
    return size


def _on_plan(floor, conv, x, y):
    """Does the product's (client) x/y fall on this floor's plan image?"""
    w, h = _plan_size(floor)
    px, py = _pixel(floor, conv, x, y, h)
    return 0 <= px <= w and 0 <= py <= h


def _choose_floor(info, floor, x, y):
    """(floor, converter) to pin the product on, or (None, None). The product's own floor
    (_pick_floor) when its position falls on that floor's plan; otherwise -- multi-floor stores
    only -- the first other floor whose plan contains it. WW's floor number does not always follow
    Oriient's floor order: at 1248/1318/3028/5317 WW floor 1 is floorIndex 0, but at 3813 it is
    the "First Floor" (index 1) -- through the Ground Floor's converter every 3813 pin lands ~50 m
    off the plan (stress test 2026-11-11). Floors without a converter are skipped."""
    first = _pick_floor(info, floor)
    if not first:
        return None, None
    convs = info.get("_converters") or {}
    rest = [f for f in (info.get("floors") or []) if f is not first]
    rest.sort(key=lambda f: (not f.get("is_primary"), f.get("floor_index") or 0))
    for fl in [first] + rest:
        conv = convs.get(fl.get("floor_id"))
        if conv and fl.get("floor_plan_image_url") and fl.get("pixel_to_meter") and _on_plan(fl, conv, x, y):
            return fl, conv
    return None, None


def _pick_floor(info, floor=None):
    """The floor to pin on. Single-floor stores (1127 of 1133) -> that floor. Multi-floor: WW's
    floor number (in_store_location.floor) is 1-based from the lowest floor, Oriient's floorIndex
    0-based -> floorIndex == floor - 1 (verified 2026-11-10 at 1248: floor "2" products land on
    the "Ground Floor" idx 1 aisles, floor "1" on "Lower Ground" idx 0; single-floor stores
    always report "1"). No match -> the primary floor, else the first."""
    floors = info.get("floors") or []
    if not floors:
        return None
    primary = next((f for f in floors if f.get("is_primary")), floors[0])
    if len(floors) == 1 or floor in (None, ""):
        return primary
    try:
        want = float(str(floor).strip()) - 1.0
    except ValueError:
        return primary
    for f in floors:
        idx = f.get("floor_index")
        if idx is not None and float(idx) == want:
            return f
    return primary


WW_GREEN = (16, 122, 70)


def _pixel(floor, conv, x, y, plan_h_px):
    """WW product (client) x/y -> native pixel on this floor's plan PNG (plan_h_px tall):
    client -> Oriient metres via the floor's converter, then metres -> pixels. Oriient's floor
    frame is Y-UP (origin bottom-left; the PNG covers exactly [0, W/ptm] x [0, H/ptm] m), the
    PNG is y-down, so y is flipped: px = x*ptm, py = H - y*ptm. Verified 2026-11-10: aisles 11-13
    at 1139 are cut short at the navgraph's HIGH-y end and at the image TOP; products on those
    short gondolas and "bay 1" (checkout end) only land right with the flip; and the rotated
    stores (1662, 3104) only put aisles in plan order with it. (y-down keeps each pin on the right
    aisle but at the wrong END when aisles are vertical -- easy to miss.)
    The plan image's origin sits at the floor's `imageOffset` (metres, non-zero on ~3% of floors,
    up to ~13 m): pixel = ((x - off_x) * ptm, H - (y - off_y) * ptm) -- verified by overlaying the
    navgraph (Oriient metres) on stores 1062 / 1106: '-offset' lands every walkway in its aisle,
    ignoring it or '+offset' does not."""
    mx, my = _client_to_map_m(conv, x, y)
    ptm = float(floor["pixel_to_meter"])
    off = floor.get("_image_offset") or {}
    ox, oy = float(off.get("x") or 0.0), float(off.get("y") or 0.0)
    return (mx - ox) * ptm, float(plan_h_px) - (my - oy) * ptm


def _render_pin(floor, conv, x, y, label=None):
    """The floor plan with a WW-green pin at the product's (client) x/y, as PNG bytes.
    Drawing (white bg, downscale, relative pin, label placement) is store_map_render.render_pin."""
    from io import BytesIO
    from PIL import Image
    if not floor.get("floor_plan_image_url") or not floor.get("pixel_to_meter"):
        raise WoolworthsMapError("floor has no plan image / pixel_to_meter scale")
    if not conv:
        raise WoolworthsMapError("floor {} has no Oriient coordinates-conversion".format(floor.get("floor_id")))
    plan = _plan_bytes(floor["floor_plan_image_url"])
    _, plan_h = Image.open(BytesIO(plan)).size   # header read only
    px, py = _pixel(floor, conv, x, y, plan_h)
    return render.render_pin(plan, px, py, label=label, color=WW_GREEN)


def pin_on_map(store, x, y, label=None, floor=None):
    """Render the store's floor plan with a marker pinned at a product's position (WW client
    x/y, as returned in in_store_location.map_pin) and return the PNG bytes."""
    fl, conv = _choose_floor(_store_info(store), floor, x, y)
    if not fl:
        raise NotFound("store {}: no floor plan contains that position".format(store))
    return _render_pin(fl, conv, x, y, label=label)


# ---- S3-cached pinned map image (what the product lookup returns) --------------------

def _s3():
    c = getattr(_s3_local, "client", None)
    if c is not None:
        return c
    with _s3_create_lock:  # lazy + serialized: botocore client creation is not concurrency-safe
        import boto3  # only pods with the aisle feature need it
        c = boto3.client("s3", region_name=config.WOOLWORTHS_MAP_S3_REGION)
    _s3_local.client = c   # thread-local: concurrent use of one shared client crashes its urllib3 pool
    return c


def _s3_has(bucket, key):
    try:
        _s3().head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False  # 404 / transient -> treat as missing and (re)render; the put is idempotent


def _public_url(bucket, key):
    base = config.WOOLWORTHS_MAP_CDN_BASE
    if base:  # CloudFront (OAC) in front of the private bucket -- the shopper-facing URL
        return "{}/{}".format(base.rstrip("/"), key)
    return "https://{}.s3.{}.amazonaws.com/{}".format(bucket, config.WOOLWORTHS_MAP_S3_REGION, key)


def _sig(x, y, floor, conv, label):
    # content-addressed: same position+floor+converter+label -> same key (reuse); a relayout or
    # an Oriient re-pinning -> a new key. RENDER_VERSION changes every key when the
    # transform/drawing changes (S3 objects are immutable; a stale key would serve the old image).
    t, s = conv.get("translation") or {}, conv.get("scale") or {}
    off = floor.get("_image_offset") or {}
    raw = "|".join(str(v) for v in (
        render.RENDER_VERSION, x, y, floor.get("floor_id"), floor.get("map_id"), floor.get("pixel_to_meter"),
        off.get("x"), off.get("y"), t.get("x"), t.get("y"), conv.get("rotation"), s.get("x"), s.get("y"),
        label or ""))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _put(bucket, key):
    return lambda png: _s3().put_object(Bucket=bucket, Key=key, Body=png, ContentType="image/png",
                                        CacheControl="public, max-age=31536000, immutable")


def _plan_sig(floor):
    # one object per store floor: no product / label; the signed query string rotates, the path does not
    path = (floor.get("floor_plan_image_url") or "").split("?", 1)[0]
    raw = "|".join(str(v) for v in (render.RENDER_VERSION, floor.get("floor_id"), floor.get("map_id"), path,
                                    config.STORE_MAP_PLAN_MAX_PX))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def plan_image_url(store, floor):
    """CDN URL of the floor's UNPINNED plan (white-flattened, downscaled to
    config.STORE_MAP_PLAN_MAX_PX), uploaded once per store floor and shared by all its products --
    what `unpin_images=true` returns; the client draws the pin at map_pin_pixel."""
    bucket = config.WOOLWORTHS_MAP_S3_BUCKET
    key = "{}/plan/{}-{}.png".format(config.WOOLWORTHS_MAP_S3_PREFIX, store, _plan_sig(floor))
    render.ensure_uploaded(key, lambda k: _s3_has(bucket, k),
                           lambda: render.render_plan(_plan_bytes(floor["floor_plan_image_url"])), _put(bucket, key))
    return _public_url(bucket, key)


def map_info(store, product, x, y, label=None, floor=None, pinned=True):
    """The map fields for a product's in_store_location, or None:
      map_image_url      the floor plan with `product` pinned at its (client) x/y, or -- with
                         pinned=False (the `unpin_images` flag) -- the bare plan for the client to pin;
      map_image_width/height, map_pin_pixel {x,y} (pixels of that image), map_pin_ratio {x,y} (0..1).
    Rendered once with Pillow and cached in the private S3 bucket behind CloudFront; the content-
    addressed key means an unchanged position reuses the object (no re-render) with a stable,
    permanently cacheable URL, while a relayout yields a fresh one. `floor` is the product's floor
    number (in_store_location.floor) -- only matters in multi-floor stores. Best-effort: None on any
    failure (bucket unset, no converter for the floor, pin off the plan, boto3/AWS missing, render
    error) so the aisle response still returns, just without the map."""
    bucket = config.WOOLWORTHS_MAP_S3_BUCKET
    if not bucket or x is None or y is None:
        return None
    try:
        fl, conv = _choose_floor(_store_info(store), floor, x, y)
        if not fl:
            _log.warning("woolworths store %s: no floor plan contains product %s (floor %s, x=%s y=%s) "
                         "or no Oriient coordinates-conversion; no map image", store, product, floor, x, y)
            return None
        w, h = _plan_size(fl)                      # 64-byte ranged header read, cached
        px, py = _pixel(fl, conv, x, y, h)
        if pinned:
            geo = render.pin_geometry(px, py, w, h, config.WOOLWORTHS_MAP_MAX_PX)
            key = "{}/{}/{}-{}.png".format(config.WOOLWORTHS_MAP_S3_PREFIX, store, product, _sig(x, y, fl, conv, label))
            render.ensure_uploaded(key, lambda k: _s3_has(bucket, k),
                                   lambda: _render_pin(fl, conv, x, y, label=label), _put(bucket, key))
            url = _public_url(bucket, key)
        else:
            geo = render.pin_geometry(px, py, w, h, config.STORE_MAP_PLAN_MAX_PX)
            url = plan_image_url(store, fl)
        return dict(map_image_url=url, **geo)
    except Exception:
        _log.warning("woolworths map_info failed (store=%s product=%s pinned=%s)", store, product, pinned, exc_info=True)
        return None


def map_image_url(store, product, x, y, label=None, floor=None):
    """The pinned image's CloudFront URL alone (see map_info), or None."""
    info = map_info(store, product, x, y, label=label, floor=floor, pinned=True)
    return info["map_image_url"] if info else None


if __name__ == "__main__":  # smoke test: python -m woolworths.store_map 1139 [x y label]
    import json
    import sys
    if len(sys.argv) >= 4:  # render a pinned map (WW client x/y = map_pin): python -m woolworths.store_map 1139 5270.01 3138.98 "Aisle 4"
        png = pin_on_map(sys.argv[1], float(sys.argv[2]), float(sys.argv[3]),
                         label=(sys.argv[4] if len(sys.argv) > 4 else None))
        open("pinned_map.png", "wb").write(png)
        print("wrote pinned_map.png ({} bytes)".format(len(png)))
    else:
        print(json.dumps(store_map(sys.argv[1] if len(sys.argv) > 1 else "1139"), indent=2))
