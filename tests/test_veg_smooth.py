"""Tvar hranic porostů: vyhlazení bez posunu hranice a bez přelití přes překážky."""

import pytest
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from app.pipeline.job_options import resolve_contour_smooth, resolve_veg_smooth
from app.pipeline.veg_smooth import SmoothBarriers, _curve_area_gain, smooth_area


def _stair_diagonal(n: int = 40, step: float = 1.0):
    """Čtverec, jehož pravý horní okraj tvoří diagonální schody po 1 m."""
    pts = [(0.0, 0.0), (100.0, 0.0)]
    x, y = 100.0, 0.0
    for _ in range(n):
        y += step
        pts.append((x, y))
        x -= step
        pts.append((x, y))
    pts.append((0.0, y))
    pts.append((0.0, 0.0))
    return pts


def test_smooth_reduces_vertices():
    ring = _stair_diagonal()
    out = smooth_area(ring, [], 2.0)
    assert len(out) == 1
    assert len(out[0][0]) < len(ring) / 3


def test_smooth_does_not_grow_into_barrier():
    ring = _stair_diagonal()
    poly = Polygon(ring)
    # cesta těsně podél diagonály schodů – zjednodušení by do ní zasáhlo
    road = LineString([(100, 0), (60, 40)]).buffer(1.5)
    free = Polygon(*smooth_area(ring, [], 2.0)[0])
    guarded = Polygon(*smooth_area(ring, [], 2.0, SmoothBarriers([road]))[0])
    base = poly.intersection(road).area
    assert guarded.intersection(road).area <= base + 1e-6
    assert free.intersection(road).area >= guarded.intersection(road).area


def test_smooth_drops_island_behind_barrier():
    ring = [(0, 0), (50, 0), (50, 50), (0, 50), (0, 0)]
    out = smooth_area(ring, [], 2.0, SmoothBarriers([]))
    assert len(out) == 1


def test_resolve_veg_smooth_default_and_values():
    assert resolve_veg_smooth({}) == 1
    assert resolve_veg_smooth({"veg_smooth": "3"}) == 3
    assert resolve_veg_smooth({"veg_smooth": "ROUND"}) == 1  # starý přepínač
    assert resolve_veg_smooth({"veg_smooth": "off"}) == 0
    assert resolve_veg_smooth({"veg_smooth": "9"}) == 1
    assert resolve_veg_smooth({"veg_smooth": "x"}) == 1
    assert resolve_veg_smooth({"veg_smooth": "0"}) == 0  # vypnuto
    assert resolve_veg_smooth({"veg_smooth": 0}) == 0


@pytest.mark.parametrize(
    "opts, expected",
    [({}, 1), (None, 1), ({"contour_smooth": "1"}, 1), ({"contour_smooth": 1}, 1),
     ({"contour_smooth": "0"}, 0), ({"contour_smooth": 0}, 0), ({"contour_smooth": "2"}, 1),
     ({"contour_smooth": "x"}, 1), ({"contour_smooth": "auto"}, 1),
     # výchozí podle země (sever adaptivní + pomocné vrstevnice), ruční volba má přednost
     ({"country": "FI"}, 1), ({"country": "NO", "contour_smooth": "auto"}, 1), ({"country": "FI", "contour_smooth": "0"}, 0),
     ({"country": "CZ", "contour_smooth": "auto"}, 1), ({"country": "NL"}, 1)],
)
def test_resolve_contour_smooth(opts, expected):
    assert resolve_contour_smooth(opts) == expected


def test_higher_level_removes_small_notches():
    # čtverec 80 m s úzkou zátokou (3 m) – stupeň 2 ji zalije
    ring = [(0, 0), (80, 0), (80, 80), (41, 80), (41, 40), (39, 40), (39, 80), (0, 80), (0, 0)]
    notch = Point(40, 60)
    lvl1 = [Polygon(*p) for p in smooth_area(ring, [], 1)]
    lvl2 = [Polygon(*p) for p in smooth_area(ring, [], 2)]
    assert not any(p.contains(notch) for p in lvl1)
    assert any(p.contains(notch) for p in lvl2)


@pytest.mark.parametrize("as_curves", [False, True])
def test_smooth_level1_keeps_boundary(as_curves):
    # stupeň 1: plocha ±1 %, obrys se od původního vzdálí nejvýš o max_shift (1,5 m) + půl pixelu
    # a tolerance DP; mez 2,2 m je rozumná horní hranice, ne přesná hodnota.
    ring = _stair_diagonal()
    orig = Polygon(ring)
    out = smooth_area(ring, [], 1, as_curves=as_curves)
    shaped = unary_union([Polygon(*p) for p in out])
    # s křivkami se plocha dorovná i o jejich zaoblení – měří se kreslená plocha
    drawn = shaped.area + (_curve_area_gain(shaped) if as_curves else 0.0)
    assert drawn == pytest.approx(orig.area, rel=0.01)
    if not as_curves:
        assert shaped.exterior.hausdorff_distance(orig.exterior) <= 2.2


def test_smooth_level3_keeps_narrow_area():
    ring = [(0, 0), (30, 0), (30, 8), (0, 8), (0, 0)]  # 8 m < 2 × 6 m
    out = smooth_area(ring, [], 3)
    assert out
    assert sum(Polygon(*p).area for p in out) > 100


def test_shaped_parts_by_mode():
    from app.pipeline.vegetation_gdal import SPRINT_SIMPLIFY_M, _shaped_parts

    poly = Polygon(_stair_diagonal())
    wkb = poly.wkb

    parts, curves = _shaped_parts(wkb, "406", 0, None, True)  # sprint stupeň 0: jen DP, lomeně
    assert curves is False
    ring = next(p[1] for p in parts if p[0] == "line")
    expected = poly.simplify(SPRINT_SIMPLIFY_M, preserve_topology=True)
    assert Polygon(ring).symmetric_difference(expected).area < 1e-6

    parts, curves = _shaped_parts(wkb, "406", 0, None, False)
    assert curves is False
    ring = next(p[1] for p in parts if p[0] == "line")
    assert list(ring) == list(poly.exterior.coords)

    parts, curves = _shaped_parts(wkb, "406", 1, None, False)
    assert curves is True


def test_resolve_use_dtm_defaults_and_values():
    from app.pipeline.job_options import resolve_use_dtm

    assert resolve_use_dtm({}, "sprint_2m") is True
    assert resolve_use_dtm({}, "forest_10000") is True  # od 3.18.0 les a MTBO výchozí z DTM
    assert resolve_use_dtm({}, "mtbo_15000") is True
    assert resolve_use_dtm({"dtm_forest": "0"}, "forest_10000") is False  # záložní kresba OSM + ZABAGED
    assert resolve_use_dtm({"dtm_sprint": "0"}, "sprint_2m") is False
    assert resolve_use_dtm({"dtm_sprint": False}, "sprint_2m") is False
    assert resolve_use_dtm({"dtm_forest": "1"}, "forest_7500") is True
    assert resolve_use_dtm({"dtm_forest": "on"}, "mtbo_10000") is True
    assert resolve_use_dtm({"dtm_forest": True, "dtm_sprint": False}, "sprint_2m") is False
    assert resolve_use_dtm({"dtm_sprint": "x"}, "sprint_2m") is True


def test_shaped_parts_memo_shared_by_maps(tmp_path, monkeypatch):
    """Les a MTBO jednoho jobu vyhlazují tentýž vegetation.shp jen jednou; jiný soubor / stupeň počítá znovu."""
    import app.pipeline.vegetation_gdal as vg

    rows = [({"cls": 4, "code": "410"}, Polygon(_stair_diagonal()).wkb)]
    monkeypatch.setattr(vg, "_iter_vege_rows", lambda _shp: rows)
    calls = []
    real = vg._shaped_parts
    monkeypatch.setattr(vg, "_shaped_parts", lambda *a: calls.append(a[2]) or real(*a))
    (tmp_path / "vegetation").mkdir()
    shp = tmp_path / "vegetation" / "vegetation.shp"
    shp.write_bytes(b"placeholder")
    kw = dict(scale=10000, ref_x=0.0, ref_y=0.0, grivation_deg=0.0, smooth_level=1)
    forest = vg.build_vegetation_parts(tmp_path, preset_id="forest_10000", **kw)
    mtbo = vg.build_vegetation_parts(tmp_path, preset_id="mtbo_10000", **kw)
    assert forest and mtbo and calls == [1]
    assert [p.objects_xml for p in vg.build_vegetation_parts(tmp_path, preset_id="forest_10000", **kw)] == [
        p.objects_xml for p in forest
    ]
    vg.build_vegetation_parts(tmp_path, preset_id="forest_10000", **{**kw, "smooth_level": 2})
    shp.write_bytes(b"placeholder, nova data")
    vg.build_vegetation_parts(tmp_path, preset_id="forest_10000", **kw)
    assert calls == [1, 2, 1]


@pytest.mark.parametrize(
    ("opts", "want", "basic_sprint", "basic_forest"),
    [
        ({}, False, True, False),  # 3.19.0: základní sada ve sprintu výchozí
        ({"kp_osm_objects": True}, True, True, True),
        ({"kp_osm_objects": "none"}, False, False, False),
        ({"kp_osm_objects": "auto"}, False, True, False),
        ({"kp_osm_objects": "0", "kp_osm_benches": True}, False, True, False),
        ({"kp_osm_lamps": True}, True, True, True),  # starší job / API
        ({"kp_osm_furniture": "1"}, True, True, True),
        ({"kp_osm_priority": True}, False, True, False),  # „OSM detaily“ zrušeny, ploty a zdi vždy
    ],
)
def test_resolve_osm_objects(opts, want, basic_sprint, basic_forest):
    from app.pipeline.job_options import resolve_osm_basic_objects, resolve_osm_objects

    assert resolve_osm_objects(opts) is want
    assert resolve_osm_basic_objects(opts, "sprint_4000") is basic_sprint
    assert resolve_osm_basic_objects(opts, "forest_10000") is basic_forest


@pytest.mark.parametrize(
    ("chm_source", "cz", "code", "want_area"),
    [
        (True, False, "410", 510.0),  # zahraničí, porost z CHM: bez mostu (300 m²) a koleje (90 m²)
        (True, False, "401", 900.0),  # otevřený terén veto nemá (není to falešný strom)
        (True, True, "410", 900.0),  # Česko: záložní CHM beze změny
        (False, False, "410", 900.0),  # porost z hustoty bodů beze změny
    ],
)
def test_chm_vegetation_veto_abroad(tmp_path, monkeypatch, chm_source, cz, code, want_area):
    """Mimo Česko má u porostu z rastru CHM (DSM − DTM) přednost OSM a technická mapa: na mostě (Gent,
    Sint-Michielsbrug: mostovka nad dopočteným terénem jako 410), koleji, budově, vodě a vozovce se nekreslí."""
    import json

    from shapely import from_wkb

    import app.pipeline.vegetation_gdal as vg
    from app.pipeline import country_profile
    from app.pipeline.vegetation_chm import CHM_SOURCE_MARK

    monkeypatch.setattr(country_profile, "process_uses_cz_sources", lambda: cz)
    vg._SHAPED_MEMO.clear()
    rows = [({"code": code}, Polygon([(0, 0), (30, 0), (30, 30), (0, 30)]).wkb)]
    monkeypatch.setattr(vg, "_iter_vege_rows", lambda _shp: rows)
    seen = []
    real = vg._shaped_parts
    monkeypatch.setattr(vg, "_shaped_parts", lambda wkb, *a: seen.append(wkb) or real(wkb, *a))
    (tmp_path / "vegetation").mkdir()
    (tmp_path / "vegetation" / "vegetation.shp").write_bytes(b"placeholder")
    if chm_source:
        (tmp_path / "vegetation" / CHM_SOURCE_MARK).write_text("chm\n", encoding="utf-8")
    (tmp_path / "osm_paths").mkdir()
    deck = [[[-10, 10.5], [40, 10.5], [40, 19.5], [-10, 19.5], [-10, 10.5]]]  # + 0,5 m rezerva = pás 10 m
    (tmp_path / "osm_paths" / "bridge_decks.geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {"man_made": "bridge"},
                      "geometry": {"type": "Polygon", "coordinates": deck}}],
    }), encoding="utf-8")
    (tmp_path / "osm_paths" / "features.geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {"kind": "tram_line", "oom_code": "509"},
                      "geometry": {"type": "LineString", "coordinates": [[-10, 25], [40, 25]]}}],
    }), encoding="utf-8")
    parts = vg.build_vegetation_parts(tmp_path, preset_id="sprint_2m", scale=4000, ref_x=0.0, ref_y=0.0,
                                      grivation_deg=0.0, smooth_level=0)
    assert parts and len(seen) == 1
    assert from_wkb(seen[0]).area == pytest.approx(want_area, abs=1.0)
    vg._SHAPED_MEMO.clear()


@pytest.mark.parametrize(
    ("chm_source", "cz", "code", "want_green", "want_open"),
    [
        (True, False, "408", 450.0, 450.0),  # zahraničí, porost z CHM: v sadu / vinici otevřený terén 401
        (True, False, "401", 900.0, 0.0),  # otevřený terén zůstává, jak je
        (True, True, "408", 900.0, 0.0),  # Česko beze změny (sady kreslí ZABAGED)
        (False, False, "408", 900.0, 0.0),  # porost z hustoty bodů beze změny
    ],
)
def test_chm_green_in_osm_orchard_is_open(tmp_path, monkeypatch, chm_source, cz, code, want_green, want_open):
    """Mimo Česko jsou řady stromů v OSM sadu a vinici v CHM porostem 1–6 m (Lagnes, Vaucluse); kreslí se 401."""
    import json

    from shapely import from_wkb

    import app.pipeline.vegetation_gdal as vg
    from app.pipeline import country_profile
    from app.pipeline.vegetation_chm import CHM_SOURCE_MARK

    monkeypatch.setattr(country_profile, "process_uses_cz_sources", lambda: cz)
    vg._SHAPED_MEMO.clear()
    rows = [({"code": code}, Polygon([(0, 0), (30, 0), (30, 30), (0, 30)]).wkb)]
    monkeypatch.setattr(vg, "_iter_vege_rows", lambda _shp: rows)
    seen = []
    real = vg._shaped_parts
    monkeypatch.setattr(vg, "_shaped_parts", lambda wkb, c, *a: seen.append((c, from_wkb(wkb).area)) or real(wkb, c, *a))
    (tmp_path / "vegetation").mkdir()
    (tmp_path / "vegetation" / "vegetation.shp").write_bytes(b"placeholder")
    if chm_source:
        (tmp_path / "vegetation" / CHM_SOURCE_MARK).write_text("chm\n", encoding="utf-8")
    (tmp_path / "osm_paths").mkdir()
    orchard = [[[15, -5], [40, -5], [40, 35], [15, 35], [15, -5]]]
    (tmp_path / "osm_paths" / "natural_cover.geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": {"cover": "orchard"},
                      "geometry": {"type": "Polygon", "coordinates": orchard}},
                     {"type": "Feature", "properties": {"cover": "forest"},
                      "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [15, 0], [15, 30], [0, 30], [0, 0]]]}}],
    }), encoding="utf-8")
    parts = vg.build_vegetation_parts(tmp_path, preset_id="forest_10000", scale=10000, ref_x=0.0, ref_y=0.0,
                                      grivation_deg=0.0, smooth_level=0)
    got = {c: a for c, a in seen}
    assert got.get(code) == pytest.approx(want_green, abs=1.0)
    assert got.get("401", 0.0) - (want_green if code == "401" else 0.0) == pytest.approx(want_open, abs=1.0)
    assert {p.name for p in parts} >= ({vg._CLASS_NAMES["401"]} if want_open else set())
    vg._SHAPED_MEMO.clear()


@pytest.mark.parametrize(
    ("tags", "geom", "cz", "want"),
    [
        ({"landuse": "orchard"}, "way", False, ("orchard", "413")),
        ({"landuse": "vineyard"}, "way", False, ("vineyard", "414")),
        ({"landuse": "orchard"}, "node", False, None),
        ({"landuse": "orchard"}, "way", True, None),  # Česko beze změny (sady a zahrady kreslí ZABAGED olivou)
        ({"landuse": "vineyard"}, "way", True, None),
    ],
)
def test_osm_orchard_vineyard_abroad(monkeypatch, tags, geom, cz, want):
    from app.pipeline import osm_paths

    monkeypatch.setattr(osm_paths, "_cz_process", lambda: cz)
    assert osm_paths.classify_osm_feature(tags, geom=geom) == want


@pytest.mark.parametrize("preset, scale", [("forest_10000", 10000), ("forest_15000", 15000), ("sprint_4000", 4000),
                                           ("mtbo_10000", 10000), ("mtbo_15000", 15000)])
@pytest.mark.parametrize("kind, code", [("orchard", "413"), ("vineyard", "414")])
def test_osm_orchard_vineyard_symbol(preset, scale, kind, code):
    from app.pipeline import osm_paths
    from app.pipeline.oom_symbol_map import symbol_index_for_code

    assert osm_paths.feature_oom_code(kind, preset, code) == code
    assert symbol_index_for_code(preset, scale, code) is not None


@pytest.mark.parametrize(
    ("props", "want"),
    [
        ({"typ_pudy_k": "OS", "typ_pudy_p": "ovocný sad"}, True),
        ({"typ_pudy_k": "ZA", "typ_pudy_p": "zahrada"}, False),  # zahrada zůstává jen olivou
        ({"typ_pudy_k": "OTK"}, False),
        ({}, False),
    ],
)
def test_zabaged_orchard_props(props, want):
    """Česko: ovocný sad ZABAGED má pod olivou i značku sadu 413 (Petr 2026-11-25)."""
    from app.pipeline.oom_import import is_zabaged_orchard

    assert is_zabaged_orchard("OvocnySadZahrada", props) is want
    assert is_zabaged_orchard("TrvalyTravniPorost", props) is False


@pytest.mark.parametrize("vectorconf", ["zabaged.txt", "zabaged_forest.txt"])
@pytest.mark.parametrize("preset, scale", [("forest_10000", 10000), ("sprint_4000", 4000), ("mtbo_10000", 10000)])
def test_zabaged_vineyard_symbol(vectorconf, preset, scale):
    """Česko: vrstva ZABAGED Vinice se kreslí značkou vinice 414 (dřív se nestahovala)."""
    from app.pipeline.oom_symbol_map import oom_code_for_vectorconf_rule, symbol_index_for_code
    from app.pipeline.oom_vectorconf import load_vectorconf, match_feature

    rule = match_feature({"vrstva": "Vinice"}, load_vectorconf(vectorconf))
    assert rule is not None
    code = oom_code_for_vectorconf_rule(rule.symbol_name, rule.kp_code, "Vinice", preset_id=preset, scale=scale)
    assert code == "414"
    assert symbol_index_for_code(preset, scale, code) is not None


@pytest.mark.parametrize(
    ("code", "sprint", "level", "want_curves"),
    [
        ("406", True, 2, True),  # 4.40.0: zelená ve sprintu křivkami jako žlutá
        ("408", True, 2, True),
        ("403", True, 2, True),
        ("401", True, 2, True),
        ("410", True, 2, True),
        ("408", False, 1, True),  # les beze změny
    ],
)
def test_vegetation_curves_by_code(code, sprint, level, want_curves):
    """Sprint kreslí všechny porosty 401–410 křivkami; zeleň bez morfologie (úzký pás zůstane) a s dorovnanou plochou."""
    from shapely.geometry import Polygon as P

    import app.pipeline.vegetation_gdal as vg

    # schodovitý pás 4 m × 40 m (rastr po 1 m)
    ring = [(0, 0), (40, 0), (40, 4), (30, 4), (30, 5), (10, 5), (10, 4), (0, 4), (0, 0)]
    poly = P(ring)
    parts, curves = vg._shaped_parts(poly.wkb, code, level, None, sprint)
    assert curves is want_curves
    rings = [p[1] for p in parts if p[0] == "line"]
    assert rings
    if sprint and level and code not in vg.VEG_SMOOTH_CODES:
        assert sum(P(r).area for r in rings) == pytest.approx(poly.area, rel=0.1)
