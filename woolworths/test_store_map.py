"""Offline tests: WW store-map pin placement + the shared pin renderer.

Ground truth captured 2026-11-10 from live Oriient data + the WW mobile aisle API (see
woolworths/store_map.py docstring). Before the fix, raw client x/y were fed straight into
pixelToMeter, so every WW pin was drawn ~60x off-canvas (a map with no pin).

    python -m pytest woolworths/test_store_map.py -q
"""
import math
from io import BytesIO

import pytest

import store_map_render as render
from woolworths import store_map as sm
from scraper_utils.testing import hosted_only

# Every test here draws or measures with the hosted store-map renderer, which a repo does not have.
pytestmark = hosted_only

# Store 1139 Belconnen: real converter + plan metrics
CONV_1139 = {"floorId": "f1139", "translation": {"x": -7.5, "y": -8}, "rotation": 0,
             "scale": {"x": 100, "y": 100}}
FLOOR_1139 = {"floor_id": "f1139", "map_id": "m1139", "pixel_to_meter": 45.478,
              "floor_plan_image_url": "https://example/plan.png", "_image_offset": {"x": 0, "y": 0}}
W_1139, H_1139 = 3990, 2915


def _sdk_client_from_map(conv, ox, oy):
    """The Oriient SDK's own oriientToClient (FloorCoordinatesConverter.<init>, Android Matrix):
    setTranslate(-t) -> postRotate(deg) -> postScale(s), i.e. client = S . R . (o - t)."""
    tx, ty = conv["translation"]["x"], conv["translation"]["y"]
    th = conv["rotation"]
    x, y = ox - tx, oy - ty
    x, y = x * math.cos(th) - y * math.sin(th), x * math.sin(th) + y * math.cos(th)
    return x * conv["scale"]["x"], y * conv["scale"]["y"]


def test_client_to_map_1139():
    mx, my = sm._client_to_map_m(CONV_1139, 5270.01, 3138.98)   # Cadbury 814479, Aisle 4
    assert mx == pytest.approx(45.2001)
    assert my == pytest.approx(23.3898)


@pytest.mark.parametrize("conv", [
    {"translation": {"x": 4.2726, "y": 33.1082}, "rotation": 1.5725, "scale": {"x": 98.297, "y": 98.297}},  # 1662
    {"translation": {"x": 16.6359, "y": 65.1921}, "rotation": -4.7178645, "scale": {"x": 100, "y": 100}},  # 3104
    {"translation": {"x": -35.6, "y": -15.2}, "rotation": 0.3, "scale": {"x": 99.7, "y": 100.5}},
])
def test_client_to_map_inverts_the_sdk_matrix(conv):
    for o in [(0.0, 0.0), (12.5, 40.25), (80.0, 3.0)]:
        cx, cy = _sdk_client_from_map(conv, *o)
        assert sm._client_to_map_m(conv, cx, cy) == pytest.approx(o, abs=1e-6)


def test_pixel_is_y_up_and_subtracts_image_offset():
    conv = {"translation": {"x": 0, "y": 0}, "rotation": 0, "scale": {"x": 1, "y": 1}}
    floor = {"pixel_to_meter": 10, "_image_offset": {"x": 1, "y": 2}}
    assert sm._pixel(floor, conv, 5, 7, 1000) == pytest.approx((40, 950))


def test_1139_pins_land_on_their_aisles():
    """x: each aisle's walkway centre (midpoint of its left + right shelf faces) must match the
    store navgraph walkway (Oriient metres). y (Oriient is y-up): bay 1 of aisle 3 sits at the
    checkout end (bottom of the plan), below bay 19 of the same aisle."""
    navgraph_walkway_m = {"3": 42.89, "4": 46.53, "6": 52.79, "10": 66.43}
    faces = {"3": (4851.12, 5155.01), "4": (5270.01, 5472.62), "6": (5898.47, 6099.12), "10": (7256.77, 7465.32)}
    for aisle, (left, right) in faces.items():
        pl, _ = sm._pixel(FLOOR_1139, CONV_1139, left, 3000, H_1139)
        pr, _ = sm._pixel(FLOOR_1139, CONV_1139, right, 3000, H_1139)
        assert (pl + pr) / 2 / 45.478 == pytest.approx(navgraph_walkway_m[aisle], abs=0.5), aisle
    _, y_bay1 = sm._pixel(FLOOR_1139, CONV_1139, 4851.12, 2377.04, H_1139)    # coffee, 3L bay 1
    _, y_bay19 = sm._pixel(FLOOR_1139, CONV_1139, 4851.12, 4313.54, H_1139)   # milk, 3L bay 19
    assert y_bay1 > y_bay19
    px, py = sm._pixel(FLOOR_1139, CONV_1139, 5270.01, 3138.98, H_1139)
    assert 0 <= px <= W_1139 and 0 <= py <= H_1139


def test_pick_floor():
    lower = {"floor_id": "lg", "floor_name": "Lower Ground", "floor_index": 0, "is_primary": True}
    ground = {"floor_id": "g", "floor_name": "Ground Floor", "floor_index": 1, "is_primary": False}
    info = {"floors": [ground, lower]}                      # API order is not floor order
    assert sm._pick_floor(info, "2") is ground            # WW floors are 1-based
    assert sm._pick_floor(info, "1") is lower
    assert sm._pick_floor(info, None) is lower            # primary
    assert sm._pick_floor(info, "9") is lower             # no match -> primary
    assert sm._pick_floor(info, "x") is lower
    assert sm._pick_floor({"floors": [ground]}, "1") is ground   # single floor
    assert sm._pick_floor({"floors": []}, "1") is None


def test_sig_depends_on_render_version_and_converter(monkeypatch):
    base = sm._sig(1, 2, FLOOR_1139, CONV_1139, "Aisle 4")
    assert base == sm._sig(1, 2, FLOOR_1139, CONV_1139, "Aisle 4")
    moved = dict(CONV_1139, translation={"x": -7.0, "y": -8})
    assert sm._sig(1, 2, FLOOR_1139, moved, "Aisle 4") != base
    monkeypatch.setattr(render, "RENDER_VERSION", "v-test")
    assert sm._sig(1, 2, FLOOR_1139, CONV_1139, "Aisle 4") != base


def test_map_image_url_without_converter_returns_none(monkeypatch):
    monkeypatch.setattr(sm.config, "WOOLWORTHS_MAP_S3_BUCKET", "bucket")
    monkeypatch.setattr(sm, "_store_info", lambda store: {"floors": [FLOOR_1139], "_converters": {}})
    monkeypatch.setattr(sm, "_s3", lambda: pytest.fail("must not touch S3 without a converter"))
    assert sm.map_image_url("1139", "814479", 5270.01, 3138.98, label="Aisle 4") is None


def test_public_store_map_strips_private_fields(monkeypatch):
    monkeypatch.setattr(sm, "_store_map_full", lambda store: {"store": "1139", "floors": [dict(FLOOR_1139)]})
    out = sm.store_map("1139")
    assert "_image_offset" not in out["floors"][0]
    assert out["floors"][0]["pixel_to_meter"] == 45.478


# ---- multi-floor choice (stress test 2026-11-11: store 3813) ---------------------------

def _floors_3813():
    """3813: WW reports every product on floor "1", but it is Oriient's "First Floor" (idx 1);
    the Ground Floor converter (translation -80.8 m) throws every pin ~50 m off the plan."""
    first = {"floor_id": "ff", "floor_name": "First Floor", "floor_index": 1, "is_primary": False,
             "pixel_to_meter": 51.084686, "floor_plan_image_url": "https://x/ff.png", "_image_offset": {}}
    ground = {"floor_id": "gf", "floor_name": "Ground Floor", "floor_index": 0, "is_primary": True,
              "pixel_to_meter": 51.084686, "floor_plan_image_url": "https://x/gf.png", "_image_offset": {}}
    convs = {"gf": {"translation": {"x": -80.79275, "y": -4.02146}, "rotation": 0,
                    "scale": {"x": 100.71554, "y": 100.71554}},
             "ff": {"translation": {"x": 0.32191, "y": -4.54411}, "rotation": 0, "scale": {"x": 100, "y": 100}}}
    return {"floors": [first, ground], "_converters": convs}, first, ground


def test_choose_floor_falls_back_to_the_floor_whose_plan_contains_the_pin(monkeypatch):
    monkeypatch.setattr(sm, "_plan_size", lambda floor: (3946, 3834))
    info, first, ground = _floors_3813()
    fl, conv = sm._choose_floor(info, "1", 3807.32, 3050.31)     # Cadbury 814479 @3813 (Aisle 4R)
    assert fl is first and conv is info["_converters"]["ff"]


def test_choose_floor_keeps_the_products_own_floor_when_it_fits(monkeypatch):
    monkeypatch.setattr(sm, "_plan_size", lambda floor: (3946, 3834))
    info, first, ground = _floors_3813()
    info["_converters"]["gf"] = info["_converters"]["ff"]       # both floors would fit
    fl, _ = sm._choose_floor(info, "1", 3807.32, 3050.31)
    assert fl is ground                                          # floor "1" -> idx 0 wins


def test_choose_floor_none_when_no_floor_fits_or_no_converter(monkeypatch):
    monkeypatch.setattr(sm, "_plan_size", lambda floor: (100, 100))
    info, _, _ = _floors_3813()
    assert sm._choose_floor(info, "1", 3807.32, 3050.31) == (None, None)
    assert sm._choose_floor({"floors": [FLOOR_1139], "_converters": {}}, "1", 1, 1) == (None, None)


def test_plan_size_reads_only_the_png_header(monkeypatch):
    import struct
    head = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0d" + b"IHDR" + struct.pack(">II", 3990, 2915) + b"\x08\x06"
    calls = []

    class Resp:
        status_code, content = 206, head

    class Sess:
        def get(self, url, headers=None, timeout=None):
            calls.append(headers.get("Range"))
            return Resp()

    monkeypatch.setattr(sm, "_session", lambda: Sess())
    monkeypatch.setattr(sm, "_size_cache", {})
    floor = {"floor_plan_image_url": "https://maps/plan-polished.png?Expires=1&Signature=a"}
    assert sm._plan_size(floor) == (3990, 2915)
    floor2 = {"floor_plan_image_url": "https://maps/plan-polished.png?Expires=2&Signature=b"}  # re-signed
    assert sm._plan_size(floor2) == (3990, 2915)
    assert calls == ["bytes=0-63"]                     # one ranged read, cached across re-signing


# ---- single flight (stress test 2026-11-11) -------------------------------------------

@pytest.fixture
def fresh_render_state(monkeypatch):
    import collections
    monkeypatch.setattr(render, "_known", collections.OrderedDict())
    monkeypatch.setattr(render, "exists_cached", lambda key: False)
    monkeypatch.setattr(render, "mark_exists", lambda key: None)


def test_ensure_uploaded_renders_once_under_a_concurrent_burst(fresh_render_state):
    import threading
    import time
    stored, renders, heads, lock = set(), [], [], threading.Lock()

    def has(k):
        with lock:
            heads.append(k)
        return k in stored

    def render_png():
        with lock:
            renders.append(1)
        time.sleep(0.05)
        return b"png"

    def put(png):
        stored.add("k")

    threads = [threading.Thread(target=render.ensure_uploaded,
                                args=("k", has, render_png, put)) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(renders) == 1 and stored == {"k"}            # was 16 renders + 16 uploads
    assert len(heads) == 1                                  # waiters return from the memo, no HEAD


def test_ensure_uploaded_skips_existing_objects(fresh_render_state):
    render.ensure_uploaded("k", lambda k: True, lambda: pytest.fail("must not render"),
                           lambda png: pytest.fail("must not upload"))
    render.ensure_uploaded("k", lambda k: pytest.fail("memo hit: no HEAD"), None, None)


def test_known_memo_is_bounded(fresh_render_state, monkeypatch):
    monkeypatch.setattr(render, "_KNOWN_MAX", 3)
    for k in "abcde":
        render._known_add(k)
    assert list(render._known) == ["c", "d", "e"]


def test_flight_lock_registry_is_released():
    import threading
    reg = {}
    with render.flight_lock(reg, "a"):
        assert set(reg) == {"a"}
    assert reg == {}                                           # was: one Lock per key forever
    seen = []

    def worker(i):
        with render.flight_lock(reg, "plan-url-{}".format(i % 3)):
            seen.append(i)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(30)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(seen) == 30 and reg == {}


# ---- shared renderer (store_map_render.render_pin) ------------------------------------

def _png(size=(400, 300), rgba=(0, 0, 0, 0)):
    from PIL import Image
    buf = BytesIO()
    Image.new("RGBA", size, rgba).save(buf, format="PNG")
    return buf.getvalue()


def test_render_pin_flattens_transparency_to_white():
    from PIL import Image
    out = Image.open(BytesIO(render.render_pin(_png(), 200, 150, label="Aisle 9")))
    assert out.mode == "RGB"
    assert out.getpixel((1, 1)) == (255, 255, 255)        # was black before the fix


def test_render_pin_draws_the_pin():
    from PIL import Image
    out = Image.open(BytesIO(render.render_pin(_png(rgba=(255, 255, 255, 255)), 200, 150, color=(16, 122, 70))))
    assert out.getpixel((200, 140)) == (16, 122, 70)      # inside the teardrop tail, above the point


def test_render_pin_label_stays_inside_near_the_right_edge():
    from PIL import Image
    out = Image.open(BytesIO(render.render_pin(_png(rgba=(255, 255, 255, 255)), 395, 150,
                                               label="Aisle 13 - a long label")))
    assert out.size == (400, 300)
    # the dark label text is the only dark thing drawn (the pin is red, the plan white): right
    # of the pin the whole label would be past the edge, so it must have flipped to the left
    assert out.convert("L").getextrema()[0] < 60


def test_render_pin_near_the_top_edge_keeps_the_head_on_the_plan():
    """The head normally sits above the point; at the top edge that left only a sliver of the
    tail on the image, so the pin is drawn head-down there (r = 22 px on this 400x300 plan)."""
    from PIL import Image
    out = Image.open(BytesIO(render.render_pin(_png(rgba=(255, 255, 255, 255)), 200, 5, color=(16, 122, 70))))
    assert out.getpixel((200, 15)) == (16, 122, 70)       # the tail, below the point
    assert out.getpixel((200, 36)) == (16, 122, 70)       # the head (was drawn off the image)
    assert out.getpixel((200, 51)) == (255, 255, 255)     # the head's white centre


@pytest.mark.parametrize("pt", [(-1, 10), (10, -1), (401, 10), (10, 301), (239669, 142754)])
def test_render_pin_refuses_a_pin_off_the_plan(pt):
    with pytest.raises(ValueError):
        render.render_pin(_png(), *pt)


# ---- unpin_images: the bare plan + client-side pin geometry (2026-11-13) ----------------

@pytest.fixture
def ww_map_env(monkeypatch):
    keys = []
    monkeypatch.setattr(sm.config, "WOOLWORTHS_MAP_S3_BUCKET", "bucket")
    monkeypatch.setattr(sm.config, "WOOLWORTHS_MAP_CDN_BASE", "https://cdn")
    monkeypatch.setattr(sm, "_store_info", lambda store: {"floors": [FLOOR_1139], "_converters": {"f1139": CONV_1139}})
    monkeypatch.setattr(sm, "_plan_size", lambda floor: (W_1139, H_1139))
    monkeypatch.setattr(sm, "_s3", lambda: pytest.fail("no S3 in an offline test"))
    monkeypatch.setattr(render, "ensure_uploaded", lambda key, has, render_png, put: keys.append(key))
    return keys


def test_map_info_unpinned_shares_one_plan_per_floor(ww_map_env):
    a = sm.map_info("1139", "814479", 5270.01, 3138.98, label="Aisle 4", floor="1", pinned=False)
    b = sm.map_info("1139", "123", 4851.12, 2377.04, label="Aisle 3", floor="1", pinned=False)
    assert a["map_image_url"].startswith("https://cdn/ww/plan/1139-") and a["map_image_url"] == b["map_image_url"]
    f, wo, ho = render.plan_scale(W_1139, H_1139, sm.config.STORE_MAP_PLAN_MAX_PX)
    assert (a["map_image_width"], a["map_image_height"]) == (wo, ho) == (2000, 1461)
    px, py = sm._pixel(FLOOR_1139, CONV_1139, 5270.01, 3138.98, H_1139)
    assert a["map_pin_pixel"] == {"x": round(px * f), "y": round(py * f)}
    assert a["map_pin_ratio"] == {"x": round(px / W_1139, 4), "y": round(py / H_1139, 4)}
    assert len(set(ww_map_env)) == 1


def test_map_info_pinned_keeps_the_per_product_key_and_the_same_geometry(ww_map_env):
    p = sm.map_info("1139", "814479", 5270.01, 3138.98, label="Aisle 4", pinned=True)
    u = sm.map_info("1139", "814479", 5270.01, 3138.98, label="Aisle 4", pinned=False)
    assert p["map_image_url"].startswith("https://cdn/ww/1139/814479-")
    assert p["map_pin_pixel"] == u["map_pin_pixel"]
    assert sm.map_image_url("1139", "814479", 5270.01, 3138.98, label="Aisle 4") == p["map_image_url"]


def test_plan_sig_ignores_the_rotating_signature():
    a = sm._plan_sig(dict(FLOOR_1139, floor_plan_image_url="https://maps/p-polished.png?Expires=1&Signature=a"))
    b = sm._plan_sig(dict(FLOOR_1139, floor_plan_image_url="https://maps/p-polished.png?Expires=2&Signature=b"))
    assert a == b


def test_attach_in_store_location_merges_the_map_fields_and_passes_unpin(monkeypatch):
    from woolworths import products
    monkeypatch.setattr(products.config, "WOOLWORTHS_MOBILE_AISLE_ENABLED", True)
    monkeypatch.setattr(products.mobile, "aisle_tile", lambda code, term, store: {"tile": 1})
    monkeypatch.setattr(products.P, "in_store_location",
                        lambda tile: {"aisle": "4", "floor": "1", "location_text": "Aisle 4",
                                      "map_pin": {"x": 5270.01, "y": 3138.98}})
    seen = []
    monkeypatch.setattr(products.store_map, "map_info",
                        lambda store, code, x, y, label=None, floor=None, pinned=True:
                        (seen.append((store, code, label, floor, pinned)) or
                         {"map_image_url": "u", "map_pin_pixel": {"x": 1, "y": 2}}))
    prod = {"id": 814479, "name": "Cadbury"}
    products._attach_in_store_location(prod, "1139", unpin=True)
    assert seen == [("1139", 814479, "Aisle 4", "1", False)]
    assert prod["in_store_location"]["map_image_url"] == "u"
    assert prod["in_store_location"]["map_pin_pixel"] == {"x": 1, "y": 2}


def test_plan_size_uses_the_shared_cache_before_the_header_read(monkeypatch):
    monkeypatch.setattr(sm, "_size_cache", {})
    monkeypatch.setattr(sm, "_session", lambda: pytest.fail("must not fetch the header"))
    monkeypatch.setattr(render, "plan_dims_cached", lambda key: (3990, 2915))
    floor = {"floor_plan_image_url": "https://maps/plan-polished.png?Expires=1&Signature=a"}
    assert sm._plan_size(floor) == (3990, 2915)
    monkeypatch.setattr(render, "plan_dims_cached", lambda key: pytest.fail("in-process cache must serve the repeat"))
    assert sm._plan_size(floor) == (3990, 2915)


def test_plan_size_records_a_fresh_measurement_for_the_fleet(monkeypatch):
    import struct
    head = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0d" + b"IHDR" + struct.pack(">II", 3990, 2915) + b"\x08\x06"

    class Resp:
        status_code, content = 206, head

    class Sess:
        def get(self, url, headers=None, timeout=None):
            return Resp()

    monkeypatch.setattr(sm, "_session", lambda: Sess())
    monkeypatch.setattr(sm, "_size_cache", {})
    monkeypatch.setattr(render, "plan_dims_cached", lambda key: None)
    remembered = []
    monkeypatch.setattr(render, "remember_plan_dims", lambda key, w, h: remembered.append((key, w, h)))
    assert sm._plan_size({"floor_plan_image_url": "https://maps/plan-polished.png?Expires=1&Signature=a"}) == (3990, 2915)
    assert remembered == [("https://maps/plan-polished.png", 3990, 2915)]


def test_every_product_route_accepts_every_field_its_schema_declares():
    """The route calls impl(**loaded): a schema field the impl does not take is a TypeError
    (HTTP 500) on every call -- Coles hit this with the shared ProductSchema."""
    import inspect
    from woolworths import products, schemas
    for impl, schema in [(products.details, schemas.DetailsSchema), (products.bulk, schemas.BulkSchema)]:
        params = inspect.signature(impl).parameters
        missing = [f for f in schema().fields if f not in params
                   and not any(p.kind is p.VAR_KEYWORD for p in params.values())]
        assert not missing, "{} does not accept {}".format(impl.__name__, missing)


# ---- cache lifetimes (2026-11-13): WW's signed plan URL lives 6 h, not "minutes" -------------

def _info(*expires):
    return {"floors": [{"floor_plan_image_url": "https://maps/p.png?Expires={}&Signature=x".format(e)}
                       for e in expires]}


def test_info_ttl_follows_the_signed_url_expiry():
    now = 1_000_000.0
    assert sm._info_ttl(_info(int(now) + 6 * 3600), now) == 5 * 3600            # upstream: 6 h -> cached 5 h
    assert sm._info_ttl(_info(int(now) + 6 * 3600, int(now) + 2 * 3600), now) == 3600   # earliest floor wins
    assert sm._info_ttl(_info(int(now) + 1800), now) == sm._STORE_INFO_MIN_TTL   # nearly expired -> floor
    assert sm._info_ttl({"floors": [{"floor_plan_image_url": "https://maps/p.png"}]}, now) == sm._STORE_INFO_MIN_TTL
    assert sm._info_ttl({"floors": []}, now) == sm._STORE_INFO_MIN_TTL


def test_store_info_is_reused_for_hours_not_90_seconds(monkeypatch):
    import time
    calls = []
    monkeypatch.setattr(sm, "_store_cache", {})
    monkeypatch.setattr(sm, "_store_map_full",
                        lambda store: (calls.append(store) or dict(_info(int(time.time()) + 6 * 3600), building_id="b")))
    monkeypatch.setattr(sm, "_coordinate_converters", lambda bid: {})
    sm._store_info("1139")
    real = time.time
    monkeypatch.setattr(sm.time, "time", lambda: real() + 4 * 3600)      # 4 h later: still cached
    sm._store_info("1139")
    assert calls == ["1139"]
    monkeypatch.setattr(sm.time, "time", lambda: real() + 5 * 3600 + 60)  # past 5 h: refreshed
    sm._store_info("1139")
    assert calls == ["1139", "1139"]


def test_stores_map_route_cache_leaves_hours_on_the_link():
    from woolworths import cache_config
    assert cache_config.STORE_MAP_CACHE.total_seconds() <= 6 * 3600 - 5 * 3600 + 1   # >= 5 h left when served
    assert cache_config.STORE_MAP_CACHE.total_seconds() >= 3600


def test_shared_cache_helpers_unwrap_the_storage_envelope(monkeypatch):
    """cache.storage().get() returns {"data": value}. The first plan_dims_cached checked the raw
    return for a list, so the fleet-wide dims cache never hit; exercise the real wrapper shape."""
    import cache
    from datetime import timedelta
    rows = {}

    class Store:
        def get(self, ns, data):
            return {"data": rows[(ns, data["key"])]} if (ns, data["key"]) in rows else None

        def put(self, ns, data, value, ttl):
            rows[(ns, data["key"])] = value

    monkeypatch.setattr(cache, "storage", lambda: Store())
    assert render.plan_dims_cached("p") is None
    render.remember_plan_dims("p", 3990, 2915)
    assert render.plan_dims_cached("p") == (3990, 2915)
    assert render.shared_get("ns", "k") == (False, None)
    render.shared_put("ns", "k", None, timedelta(days=1))              # a cached negative
    assert render.shared_get("ns", "k") == (True, None)
    assert render.exists_cached("img") is False
    render.mark_exists("img")
    assert render.exists_cached("img") is True


def test_shared_cache_helpers_survive_a_broken_cache(monkeypatch):
    import cache
    monkeypatch.setattr(cache, "storage", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert render.shared_get("ns", "k") == (False, None)
    render.shared_put("ns", "k", 1, None)                                # never raises
    assert render.plan_dims_cached("p") is None and render.exists_cached("img") is False


def test_known_memo_holds_permanent_keys_for_weeks():
    assert render._KNOWN_TTL >= 7 * 86400
    assert render.config.STORE_MAP_EXISTS_TTL_DAYS >= 365
