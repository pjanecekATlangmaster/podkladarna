"""Sprint podle srovnání s ruční mapou (Český Krumlov): slučování budov, bus nádraží, uličky na parkovišti, kupky mimo zástavbu."""

import json

import pytest

from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline.oom_import import OomObjectPart, _area_object_with_holes, _path_object, _point_object
from app.pipeline.oom_symbol_map import symbol_index_for_code
from app.pipeline.path_clearance import (
    _COORDS_RE,
    _OBJECT_RE,
    _parse_coords,
    _rings,
    sprint_knolls_outside_town,
    sprint_merge_buildings,
)

PRESET, SCALE = "sprint_2m", 4000
KW = dict(preset_id=PRESET, scale=SCALE, ref_x=0.0, ref_y=0.0, grivation_deg=0.0)
UM_PER_M = 1e6 / SCALE


def _to_map(pts):
    return [projected_to_map_coord(x, y, ref_x=0.0, ref_y=0.0, scale=SCALE, grivation_deg=0.0) for x, y in pts]


def _rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def _objects_of(parts, code, preset=PRESET, scale=SCALE):
    sym = symbol_index_for_code(preset, scale, code)
    return [m for p in parts for m in _OBJECT_RE.finditer(p.objects_xml) if int(m.group(3)) == sym]


def _part(*objs):
    return [OomObjectPart(name="x", objects_xml="\n".join(objs), count=len(objs))]


@pytest.mark.parametrize(
    "rects, path, holes, expected_objects, expected_rings, olive, access",
    [
        ([_rect(0, 0, 10, 10), _rect(10, 0, 20, 10)], None, [], 1, 1, None, None),  # společná stěna
        ([_rect(0, 0, 10, 10), _rect(11, 0, 21, 10)], None, [], 1, 1, None, None),  # mezera 1 m bez cesty
        ([_rect(0, 0, 10, 10), _rect(11, 0, 21, 10)], [(10.5, -5), (10.5, 15)], [], 2, 1, None, None),  # v mezeře vede cesta
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 1, None, None),  # dvůr bez cesty se zaplní
        ([_rect(0, 0, 30, 30)], [(8, 13), (18, 13)], [_rect(10, 10, 16, 16)], 1, 2, None, None),  # dvůr s cestou zůstane
        ([_rect(0, 0, 30, 30)], [(8, 13), (18, 13)], [_rect(10, 10, 12, 12)], 1, 1, None, None),  # díra pod 1 mm² zmizí i s cestou
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 1, _rect(10, 10, 16, 16), None),  # zahrada (oliva) v uzavřeném bloku = budova (ISSprOM 521)
        # dvůr s krytým průchodem / pod OSM pěší plochou zůstane otevřený i bez kreslené čáry (Hackesche Höfe)
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 2, None, "passage"),
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 2, None, "walk"),
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 2, None, "passage_prefilled"),  # dvůr předem zalitý importem
        ([_rect(0, 0, 30, 30)], None, [_rect(10, 10, 16, 16)], 1, 1, None, "walk_outside"),  # pěší plocha jinde
        ([_rect(0, 0, 30, 30), _rect(12, 12, 14, 14)], None, [_rect(10, 10, 16, 16)], 2, 2, None, "passage_island"),  # budova uvnitř dvora zůstane
    ],
)
def test_sprint_merge_buildings(tmp_path, rects, path, holes, expected_objects, expected_rings, olive, access):
    sym = symbol_index_for_code(PRESET, SCALE, "521")
    objs = []
    for i, r in enumerate(rects):
        rings = [_to_map(r)] + ([_to_map(h) for h in holes] if i == 0 else [])
        objs.append(_area_object_with_holes(sym, rings))
    prefilled = []
    if access:
        osm = tmp_path / "osm_paths"
        osm.mkdir()
        if access.startswith("passage"):
            line = {"type": "LineString", "coordinates": [[-2, 13], [12, 13]]}  # z ulice skrz dům do dvora
            (osm / "covered_passages.geojson").write_text(
                json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {}, "geometry": line}]})
            )
        else:
            ring = _rect(10, 10, 16, 16) if access == "walk" else _rect(40, 40, 46, 46)
            feat = {"type": "Feature", "properties": {"kind": "pedestrian_area"}, "geometry": {"type": "Polygon", "coordinates": [ring]}}
            (osm / "features.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [feat]}))
        if access == "passage_prefilled":
            prefilled = [OomObjectPart(name="OSM – dvory (budova)", objects_xml=_area_object_with_holes(sym, [_to_map(holes[0])]), count=1)]
    if path:
        objs.append(_path_object(symbol_index_for_code(PRESET, SCALE, "506"), _to_map(path)))
    if olive:
        objs.append(_area_object_with_holes(symbol_index_for_code(PRESET, SCALE, "520"), [_to_map(olive)]))
    out = sprint_merge_buildings(_part(*objs) + prefilled, tmp_path, **KW)
    buildings = _objects_of(out, "521")
    assert len(buildings) == expected_objects
    assert max(len(_rings(_parse_coords(_COORDS_RE.search(m.group(4)).group(1)))) for m in buildings) == expected_rings
    if olive:
        assert not _objects_of(out, "520")  # oliva v zalitém dvoře se ořízne pryč


@pytest.mark.parametrize(
    "country, wall, path, expected",
    [
        ("PL", [(12, 13), (14, 13)], None, 0),  # zeď v zalitém dvoře mimo Česko pryč
        ("PL", [(2, 15), (28, 15)], None, 0),  # dělicí zeď uvnitř bloku pryč
        ("PL", [(40, 0), (40, 30)], None, 1),  # zeď mimo blok zůstane
        ("PL", [(0, -0.3), (30, -0.3)], None, 1),  # zeď podél obrysu bloku zůstane
        ("PL", [(12, 11), (12, 15)], [(8, 13), (18, 13)], 1),  # zeď v otevřeném dvoře s cestou zůstane
        ("CZ", [(12, 13), (14, 13)], None, 1),  # Česko beze změny
    ],
)
def test_sprint_merge_buildings_block_walls(tmp_path, monkeypatch, country, wall, path, expected):
    from app.pipeline.country_profile import JOB_COUNTRY_ENV

    monkeypatch.setenv(JOB_COUNTRY_ENV, country)
    sym = symbol_index_for_code(PRESET, SCALE, "521")
    objs = [
        _area_object_with_holes(sym, [_to_map(_rect(0, 0, 30, 30)), _to_map(_rect(10, 10, 16, 16))]),
        _path_object(symbol_index_for_code(PRESET, SCALE, "513.2"), _to_map(wall)),
    ]
    if path:
        objs.append(_path_object(symbol_index_for_code(PRESET, SCALE, "506"), _to_map(path)))
    out = sprint_merge_buildings(_part(*objs), tmp_path, **KW)
    assert len(_objects_of(out, "513.2")) == expected


def test_sprint_merge_buildings_forest_unchanged(tmp_path):
    parts = _part(_area_object_with_holes(symbol_index_for_code("forest_10000", 10000, "521"), [_to_map(_rect(0, 0, 10, 10))]))
    assert sprint_merge_buildings(parts, tmp_path, **dict(KW, preset_id="forest_10000", scale=10000)) is parts


@pytest.mark.parametrize(
    "tags, geom, expected",
    [
        ({"amenity": "bus_station"}, "way", ("parking", "501")),
        ({"amenity": "bus_station"}, "node", None),
        ({"amenity": "bus_station", "building": "yes"}, "way", ("building", "521")),
    ],
)
def test_bus_station_area_is_paved(tags, geom, expected):
    from app.pipeline.osm_paths import classify_osm_feature

    assert classify_osm_feature(tags, geom=geom) == expected


@pytest.mark.parametrize(
    "source, height, road_y, expected_len_m",
    [
        ("osm", 30, 15, 100.0),
        ("osm", 30, -20, 140.0),
        ("osm", 30, 1, 140.0),  # jen podél okraje
        ("osm", 5.6, 4.0, 140.0),  # úzké OSM stání: 1,6 m od hrany, jádro (−2 m) nezasáhne
        ("dtm", 30, 15, 100.0),  # parkoviště z DTM (OSM ho nemá / je zahozené): ulička uvnitř se nekreslí
        ("dtm", 5.6, 4.0, 100.0),  # úzké podélné stání z DTM (Barrandov 1000257277884): jádro jen −0,5 m
        ("dtm", 30, 0.3, 140.0),  # podél okraje DTM parkoviště zůstává
    ],
)
def test_sprint_road_not_drawn_inside_parking(tmp_path, source, height, road_y, expected_len_m):
    from shapely.geometry import LineString

    from app.pipeline import osm_paths as op

    (tmp_path / "osm_paths").mkdir()
    road = {"type": "Feature", "properties": {"highway": "road_1"}, "geometry": {"type": "LineString", "coordinates": [[-50, road_y], [90, road_y]]}}
    parking = {"type": "Feature", "properties": {"kind": "parking"}, "geometry": {"type": "Polygon", "coordinates": [_rect(0, 0, 40, height)]}}
    (tmp_path / "osm_paths" / "paths_mixed.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [road]}), encoding="utf-8")
    feats = [parking] if source == "osm" else []
    (tmp_path / "osm_paths" / "features.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}), encoding="utf-8")
    if source == "dtm":
        (tmp_path / "dtm").mkdir()
        (tmp_path / "dtm" / "parking.json").write_text(json.dumps({"polygons": [[_rect(0, 0, 40, height)]]}), encoding="utf-8")
    parts = op.build_osm_path_parts(tmp_path, **KW)
    length = 0.0
    for p in parts:
        for m in _OBJECT_RE.finditer(p.objects_xml):
            pts = _parse_coords(_COORDS_RE.search(m.group(4)).group(1))
            length += LineString([(x, y) for x, y, _f in pts]).length / UM_PER_M
    assert length == pytest.approx(expected_len_m, abs=3.0)


@pytest.mark.parametrize(
    "preset, scale, point, removed",
    [
        (PRESET, SCALE, (-3, 5), True),  # ulice u domu
        (PRESET, SCALE, (30, 5), False),  # louka 20 m od domu
        (PRESET, SCALE, (5, 5), True),  # uvnitř budovy
        ("sprint_2m", SCALE, (105, 5), True),  # uvnitř olivy (viz plocha níže)
        ("forest_10000", 10000, (-3, 5), False),  # les beze změny
    ],
)
def test_sprint_knolls_only_outside_town(preset, scale, point, removed):
    def sym(code):
        return symbol_index_for_code(preset, scale, code)

    to_map = lambda pts: [projected_to_map_coord(x, y, ref_x=0.0, ref_y=0.0, scale=scale, grivation_deg=0.0) for x, y in pts]  # noqa: E731
    px, py = to_map([point])[0]
    parts = _part(
        _area_object_with_holes(sym("521"), [to_map(_rect(0, 0, 10, 10))]),
        _area_object_with_holes(sym("520"), [to_map(_rect(100, 0, 110, 10))]),
        _point_object(sym("109"), px, py),
    )
    out = sprint_knolls_outside_town(parts, preset_id=preset, scale=scale)
    assert (len([m for p in out for m in _OBJECT_RE.finditer(p.objects_xml) if int(m.group(3)) == sym("109")]) == 0) is removed


def _street_dir(tmp_path, parcel):
    d = tmp_path / "ruian_parcels"
    d.mkdir()
    (d / "komunikace.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": parcel if isinstance(parcel, tuple) else [parcel]}}]}),
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize(
    "parcel, highway, green, expected_area",
    [
        (_rect(0, 0, 40, 10), "residential", None, 320.0),  # ulice mezi budovou a hranicí, OSM residential
        (_rect(0, 0, 40, 10), "road_3", None, 320.0),  # syntetické highway z přípravy OSM
        (_rect(0, 0, 40, 10), "residential", _rect(0, 0, 40, 3), 200.0),  # zelený pás se vyřízne
        (_rect(0, 0, 40, 10), "residential", _rect(0, 0, 40, 1), 320.0),  # úzký pás (koruny nad okrajem) ne
        (_rect(0, 0, 40, 10), "path", None, 0.0),  # jen pěšina = nezpevněná
        (_rect(0, 0, 2.5, 2.5), "residential", None, 0.0),  # kus pod 0,5 mm² mapy
    ],
)
def test_street_paved_geometry(tmp_path, parcel, highway, green, expected_area):
    from shapely.geometry import Polygon

    from app.pipeline.street_parcels import street_paved_geometry

    work = _street_dir(tmp_path, parcel)
    building = Polygon(_rect(0, 8, 40, 10))
    out = street_paved_geometry(work, building, [([(-5.0, 4.0), (45.0, 4.0)], highway)], scale=SCALE, green=Polygon(green) if green else None)
    if expected_area == 0.0:
        assert out is None
        return
    assert out.area == pytest.approx(expected_area, rel=0.05)
    assert out.intersection(building).area < 1.0
    if green and expected_area < 320.0:
        assert out.intersection(Polygon(green)).area < 1.0


def test_fetch_street_parcels_cache_and_error(tmp_path, monkeypatch):
    from app.pipeline import street_parcels
    from app.pipeline.fetch_openzu import FetchError

    bbox = (14.31, 48.81, 14.32, 48.82)
    calls = []

    def boom(url, timeout):
        calls.append(url)
        raise FetchError("síť")

    monkeypatch.setattr(street_parcels, "_http_json", boom)
    logs = []
    assert street_parcels.fetch_street_parcels(tmp_path, bbox, log=logs.append) is None  # chyba sítě
    assert calls and logs and "⚠" in logs[0]
    calls.clear()
    cached = _street_dir(tmp_path, _rect(0, 0, 1, 1)) / "ruian_parcels" / "komunikace.geojson"
    assert street_parcels.fetch_street_parcels(tmp_path, bbox) == cached  # cache = bez HTTP
    assert not calls


def test_sprint_street_parcel_part_under_olive_and_mask(tmp_path, monkeypatch):
    import numpy as np

    from app.pipeline import street_parcels

    work = _street_dir(tmp_path, _rect(0, 0, 40, 10))
    (tmp_path / "osm_paths").mkdir()
    (tmp_path / "osm_paths" / "paths.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"highway": "residential"}, "geometry": {"type": "LineString", "coordinates": [[-5, 5], [45, 5]]}}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(street_parcels, "fetch_street_parcels", lambda *a, **k: work / "ruian_parcels" / "komunikace.geojson")
    monkeypatch.setattr(street_parcels, "_prepare_green_mask", lambda *a, **k: None)
    olive = _area_object_with_holes(symbol_index_for_code(PRESET, SCALE, "520"), [_to_map(_rect(0, 0, 40, 4))])
    out = street_parcels.sprint_street_parcel_part(_part(olive), work, (14.31, 48.81, 14.32, 48.82), **KW)
    assert out[0].name.startswith("Sprint – ulice z katastru") and len(out) == 2  # pod ostatními
    street = _objects_of(out[:1], "501.1")  # výplň bez obrysu
    assert street and not _objects_of(out[:1], "501")
    # oliva se nepřekrývá: zbývá ~ 40 × 6 m (v µm mapy)
    area = sum(_polygon_um2(m) for m in street) / UM_PER_M**2
    assert area == pytest.approx(240.0, rel=0.1)
    # maska zeleně: obdélník 10×5 px po 0,5 m
    mask = np.zeros((20, 20), dtype=bool)
    mask[5:15, 4:10] = True
    g = street_parcels._mask_polygons(mask, 100.0, 200.0, 0.5)
    assert g.area == pytest.approx(10 * 6 * 0.25) and g.bounds == (102.0, 192.5, 105.0, 197.5)
    # jen pixely u parcel ulic (do 1 px): ulice x 100–102,5 → zeleň x 102–103 (2 px sloupce)
    from shapely.geometry import box

    inside = street_parcels._rasterize_area(box(100.0, 190.0, 102.5, 200.0).buffer(0.5), mask.shape, 100.0, 200.0, 0.5, 0.5)
    g2 = street_parcels._mask_polygons(mask & inside, 100.0, 200.0, 0.5)
    assert g2.bounds[0] == 102.0 and g2.bounds[2] <= 103.5


@pytest.mark.parametrize(
    "part_name, expected_m2",
    [
        ("Silnice (DTM + OSM)", 22 * 10),  # zbývá x 18–40
        ("Mosty (DTM) úr. +1 – lávka", 40 * 10),  # mostovka parcelu pod mostem neořezává
    ],
)
def test_sprint_street_parcel_not_under_dtm_area(tmp_path, monkeypatch, part_name, expected_m2):
    """Plocha z DTM má přednost i s okrajem: parcela se pod ní ani do 3 m kolem ní nekreslí (Wassermannova)."""
    from app.pipeline import street_parcels

    work = _street_dir(tmp_path, _rect(0, 0, 40, 10))
    (tmp_path / "osm_paths").mkdir()
    (tmp_path / "osm_paths" / "paths.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"highway": "residential"}, "geometry": {"type": "LineString", "coordinates": [[-5, 5], [45, 5]]}}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(street_parcels, "fetch_street_parcels", lambda *a, **k: work / "ruian_parcels" / "komunikace.geojson")
    monkeypatch.setattr(street_parcels, "_prepare_green_mask", lambda *a, **k: None)
    street_parcels._GEOM_CACHE = None
    dtm = _area_object_with_holes(symbol_index_for_code(PRESET, SCALE, "501.1"), [_to_map(_rect(0, -2, 15, 12))])
    parts = [OomObjectPart(name=part_name, objects_xml=dtm, count=1)]
    out = street_parcels.sprint_street_parcel_part(parts, work, (14.31, 48.81, 14.32, 48.82), **KW)
    area = sum(_polygon_um2(m) for m in _objects_of(out[:1], "501.1")) / UM_PER_M**2
    assert area == pytest.approx(expected_m2, rel=0.05)


@pytest.mark.parametrize(
    "line_y, dropped",
    [
        (10.2, True),  # chodník těsně vně hrany parcelní ulice (Do Klukovic)
        (6.0, True),  # chodník uvnitř parcely
        (14.0, False),  # samostatná cesta 4 m od hrany zůstane
    ],
)
def test_sprint_sidewalk_along_parcel_street_dropped(tmp_path, monkeypatch, line_y, dropped):
    """Chodník 501.10, který jen lemuje parcelní ulici, se ve sprintu nekreslí (Petr 2026-10-31)."""
    from app.pipeline import street_parcels

    work = _street_dir(tmp_path, _rect(0, 0, 40, 10))
    (tmp_path / "osm_paths").mkdir()
    (tmp_path / "osm_paths" / "paths.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"highway": "residential"}, "geometry": {"type": "LineString", "coordinates": [[-5, 5], [45, 5]]}}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(street_parcels, "fetch_street_parcels", lambda *a, **k: work / "ruian_parcels" / "komunikace.geojson")
    monkeypatch.setattr(street_parcels, "_prepare_green_mask", lambda *a, **k: None)
    street_parcels._GEOM_CACHE = None
    walk = _path_object(symbol_index_for_code(PRESET, SCALE, "501.10"), _to_map([(2.0, line_y), (38.0, line_y)]))
    out = street_parcels.sprint_street_parcel_part(_part(walk), work, (14.31, 48.81, 14.32, 48.82), **KW)
    assert _objects_of(out[:1], "501.1")
    assert bool(_objects_of(out[1:], "501.10")) is not dropped


def _comb(teeth, depth):
    """Pás 10 m × 4·teeth m se zuby ``depth`` m dolů po 4 m (2 m široké)."""
    pts = [(0.0, 10.0), (4.0 * teeth, 10.0), (4.0 * teeth, 0.0)]
    for i in range(teeth - 1, -1, -1):
        x = 4.0 * i
        pts += [(x + 3.0, 0.0), (x + 3.0, -depth), (x + 1.0, -depth), (x + 1.0, 0.0)]
    return pts + [(0.0, 0.0), (0.0, 10.0)]


def _grid(n):
    """Souvislá síť ulic 10 m: čtverec s n × n bloky 40 m jako dírami (5 vrcholů na blok)."""
    size = 50.0 * n + 10.0
    holes = [_rect(10 + 50 * i, 10 + 50 * j, 50 + 50 * i, 50 + 50 * j) for i in range(n) for j in range(n)]
    return (_rect(0, 0, size, size), *holes)


@pytest.mark.parametrize(
    "parcel, expected_m2, max_objects",
    [
        (_comb(400, 3.0), 400 * 46.0, None),  # 1 600 vrcholů → díly do 1 000 vrcholů
        (_comb(400, 0.05), 400 * 40.1, 1),  # zuby 5 cm (pod 0,1 mm mapy) zjednodušení smaže
        (_grid(40), 2010.0**2 - 1600 * 1600.0, None),  # souvislá síť ulic, 8 005 vrcholů
    ],
)
def test_sprint_street_parcel_simplified_and_split(tmp_path, monkeypatch, parcel, expected_m2, max_objects):
    """Parcela bez obrysu: okraj zjednodušený o 0,1 mm mapy, díly do PARCEL_SPLIT_VERTICES vrcholů."""
    from app.pipeline import street_parcels

    work = _street_dir(tmp_path, parcel)
    (tmp_path / "osm_paths").mkdir()
    (tmp_path / "osm_paths" / "paths.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"highway": "residential"}, "geometry": {"type": "LineString", "coordinates": [[-5, 5], [2000, 5]]}}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(street_parcels, "fetch_street_parcels", lambda *a, **k: work / "ruian_parcels" / "komunikace.geojson")
    monkeypatch.setattr(street_parcels, "_prepare_green_mask", lambda *a, **k: None)
    street_parcels._GEOM_CACHE = None
    from app.pipeline import area_split

    spans, orig = [], area_split.split_area

    def spy(ring, holes, *a, **k):
        xs = [p[0] for p in ring]
        spans.append(max(xs) - min(xs))
        return orig(ring, holes, *a, **k)

    monkeypatch.setattr(area_split, "split_area", spy)
    out = street_parcels.sprint_street_parcel_part([], work, (14.31, 48.81, 14.32, 48.82), **KW)
    assert spans and max(spans) < 2100  # dělí se v metrech terénu (prahy hrdel v m), ne v µm mapy
    objs = _objects_of(out[:1], "501.1")
    counts = [len(_parse_coords(_COORDS_RE.search(m.group(4)).group(1))) for m in objs]
    assert objs and max(counts) <= street_parcels.PARCEL_SPLIT_VERTICES + 10
    if max_objects:
        assert len(objs) <= max_objects and max(counts) < 20
    else:
        assert len(objs) >= 2
    area = sum(_polygon_um2(m) for m in objs) / UM_PER_M**2
    assert area == pytest.approx(expected_m2, rel=0.05)


def _polygon_um2(m):
    from app.pipeline.path_clearance import _polygon

    return _polygon(_rings(_parse_coords(_COORDS_RE.search(m.group(4)).group(1)))).area


def test_street_geometry_cache_key_follows_inputs(tmp_path):
    """Plocha ulic se pro čistou mapu převezme jen při stejných vstupech (mtime parcel / masky / OSM)."""
    import os

    from app.pipeline import street_parcels

    d = tmp_path / street_parcels.CACHE_SUBDIR
    d.mkdir()
    parcels = d / street_parcels.PARCELS_NAME
    parcels.write_text("{}", encoding="utf-8")
    before = street_parcels._street_inputs_stamp(tmp_path)
    assert street_parcels._street_inputs_stamp(tmp_path) == before
    os.utime(parcels, ns=(1, 1))
    assert street_parcels._street_inputs_stamp(tmp_path) != before


# Pásy ulic (street_bands): parcela 100 × 40 m, osa silnice y = 0 (residential, půlka vozovky 3 m), dům nad parcelou.
# Sever: trávník (v dnešní masce zeleně chybí – suchá tráva Most), parkovací záliv x 30–60 do 8 m, nepravidelný
# trojúhelník x 70–90 (přesah 0–10 m), dlažba u domu 16–20 m. Jih: úzký travní proužek 3–5 m, chodník 5–8 m, trávník.
_BAND_PX = 0.25


def _band_rasters(crown):
    import numpy as np

    x0, y_top, w, h = -10.0, 30.0, 480, 240
    ys = y_top - (np.arange(h) + 0.5) * _BAND_PX
    xs = x0 + (np.arange(w) + 0.5) * _BAND_PX
    Y, X = np.meshgrid(ys, xs, indexing="ij")
    cls = np.zeros((h, w), dtype=np.uint8)
    bay = (X > 30) & (X < 60) & (Y < 8)
    tri = (X > 70) & (X < 90) & (Y < 3 + (X - 70) / 2)
    short = (X > 6) & (X < 14) & (Y < 8)  # krátký záliv 8 m: spíš louka vykousnutá z dlažby, nekreslí se
    grass = ((Y > 3) & (Y < 16) & ~bay & ~tri & ~short) | ((Y < -3) & (Y > -5)) | (Y < -8)
    tall = np.zeros((h, w), dtype=np.float32)
    if crown:
        under = (Y < -3) & (Y > -8) & (X > 30) & (X < 70)  # koruny stromů nad chodníkem
        grass |= under
        tall[under] = 8.0
    cls[grass] = 1
    return cls, tall, (x0, y_top - h * _BAND_PX, x0 + w * _BAND_PX, y_top)


@pytest.mark.parametrize(
    "case, inside, outside",
    [
        # vozovka, záliv a chodník za proužkem ano; trávník, krátký záliv, nepravidelný tvar a dlažba dál než 10 m od vozovky ne
        ("bands", [(20, 2), (45, 6), (50, -7)], [(20, 8), (10, 6), (85, 10), (45, 18), (50, -12)]),
        ("crown_chm", [(50, -7)], [(20, 8)]),  # koruna nad chodníkem (CHM ≥ 2 m) = nevím, chodník zůstane
        ("crown_no_chm", [(50, 2), (20, -7)], [(50, -7)]),  # bez výšky porostu je koruna tráva; vozovka vždy
        ("off", [(20, 2), (20, 8)], []),  # vypínač STREET_BANDS = False: dnešní parcela − maska zeleně
    ],
)
def test_street_bands(tmp_path, monkeypatch, case, inside, outside):
    import numpy as np
    from PIL import Image
    from shapely.geometry import Point, Polygon

    from app.pipeline import street_bands, street_parcels

    work = _street_dir(tmp_path, _rect(0, -20, 100, 20))
    cls, tall, bounds = _band_rasters(crown=case.startswith("crown"))
    d = work / "ruian_parcels"
    Image.fromarray(cls, "L").save(d / street_bands.SURFACE_PNG_NAME)
    Image.fromarray(np.zeros_like(cls), "L").save(d / street_parcels.GREEN_PNG_NAME)  # dnešní maska trávník nevidí
    (d / street_parcels.GREEN_META_NAME).write_text(
        json.dumps({"bounds": list(bounds), "width": cls.shape[1], "height": cls.shape[0]}), encoding="utf-8"
    )
    chm = street_bands.Raster(tall, bounds[0], bounds[3], _BAND_PX, _BAND_PX) if case == "crown_chm" else None
    monkeypatch.setattr(street_bands, "load_chm", lambda _w: chm)
    monkeypatch.setattr(street_bands, "STREET_BANDS", case != "off")
    building = Polygon(_rect(0, 20, 100, 26))
    out = street_parcels.street_paved_geometry(work, building, [([(-5.0, 0.0), (105.0, 0.0)], "residential")], scale=SCALE)
    assert out is not None
    for x, y in inside:
        assert out.contains(Point(x, y)), (x, y)
    for x, y in outside:
        assert not out.contains(Point(x, y)), (x, y)
