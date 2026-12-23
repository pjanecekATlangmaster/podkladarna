"""Budovy Overture Maps jako doplněk OSM mimo Česko: čtení po částech, srovnání podle výšek, pravidla výběru."""

import io
import json

import numpy as np
import pytest
from shapely.geometry import LineString, box

from app import countries
from app.pipeline import country_profile, dtm_import, overture_buildings as ov, technical_maps


@pytest.mark.parametrize("options, source", [
    ({}, "cz_dtm"),
    ({"country": "CZ", "bbox_wgs84": [14.4, 50.0, 14.41, 50.01]}, "cz_dtm"),
    ({"country": "BR-SC", "bbox_wgs84": [-48.53, -27.6, -48.51, -27.58]}, "overture"),
    ({"country": "US", "bbox_wgs84": [-82.41, 34.84, -82.39, 34.86]}, "overture"),  # mimo New York a Washington
    ({"country": "US", "bbox_wgs84": [-74.0, 40.72, -73.99, 40.73]}, "us_city"),
    ({"country": "ES-AN", "bbox_wgs84": [-6.21, 37.38, -6.19, 37.4]}, "es_catastro"),
    ({"country": "FR", "bbox_wgs84": [4.83, 45.75, 4.84, 45.76]}, "fr_bdtopo"),
])
def test_overture_only_without_technical_map(options, source):
    assert country_profile.technical_map_source(options) == source
    cited = any("Overture" in line for line in country_profile.attribution_lines(options))
    assert cited == (source == "overture")
    if source == "overture":
        assert technical_maps.foreign(source).prepare_fn() is ov.prepare


def test_czechia_never_uses_overture():
    assert not countries.load_countries()["CZ"].uses_overture
    assert not any("Overture" in line for line in country_profile.attribution_lines({"country": "CZ"}))


def _parquet(rows, row_group_size=2) -> bytes:
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    table = pa.table({
        "id": [str(i) for i in range(len(rows))],
        "geometry": [g.wkb for g, _d, _u in rows],
        "bbox": [dict(zip(("xmin", "ymin", "xmax", "ymax"), g.bounds)) for g, _d, _u in rows],
        "sources": [[{"property": "", "dataset": d}] for _g, d, _u in rows],
        "is_underground": [u for _g, _d, u in rows],
    })
    buf = io.BytesIO()
    pq.write_table(table, buf, row_group_size=row_group_size)
    return buf.getvalue()


def test_fetch_reads_only_needed_parts_and_skips_osm(monkeypatch, tmp_path):
    monkeypatch.setattr(ov, "cache_root", lambda: tmp_path)
    here = box(0.10, 0.10, 0.101, 0.101)
    far = [(box(5 + i, 5, 5.001 + i, 5.001), "Google Open Buildings", False) for i in range(400)]
    data = _parquet([(here, "OpenStreetMap", False), (here, "Google Open Buildings", None),
                     (here, "Microsoft ML Buildings", True), (here, "Microsoft ML Buildings", False), *far])
    calls = []

    def fetch(url, *, headers=None, limit=0):
        calls.append(url)
        if url == ov.CATALOG_URL:
            return json.dumps({"latest": "2026-12-16.0"}).encode()
        if url.endswith("collection.json"):
            return json.dumps({"extent": {"spatial": {"bbox": [[0, 0, 500, 9], [0, 0, 500, 9], [600, 0, 700, 9]]}}}).encode()
        if url.endswith("00000.json"):
            return json.dumps({"assets": {"aws": {"href": ov.DATA_PREFIX + "b.parquet", "file:size": len(data)}}}).encode()
        lo, hi = (int(v) for v in headers["Range"].removeprefix("bytes=").split("-"))
        return data[lo:hi + 1]

    feats, nbytes, release = ov.fetch_buildings((0.0, 0.0, 0.2, 0.2), fetch=fetch)
    assert [f["properties"]["dataset"] for f in feats] == ["Google Open Buildings", "Microsoft ML Buildings"]
    assert release == "2026-12-16.0" and 0 < nbytes < len(data)
    assert not any("00001.json" in u for u in calls)  # druhý soubor výřez neprotíná
    ov.fetch_buildings((0.0, 0.0, 0.2, 0.2), fetch=fetch)
    assert calls.count(ov.CATALOG_URL) == 1  # katalog z cache


GT = (0.0, 1.0, 0.0, 400.0, 0.0, -1.0)
HOUSES = [box(20 + 35 * i, 20 + 45 * j, 32 + 35 * i, 30 + 45 * j) for i in range(10) for j in range(8)]


def _surface(houses, east=0, north=0):
    chm = np.zeros((400, 400), "float32")
    for g in houses:
        x0, y0, x1, y1 = (int(v) for v in g.bounds)
        chm[400 - y1 - north:400 - y0 - north, x0 + east:x1 + east] = 5.0
    return ov.Surface(chm, GT)


@pytest.mark.parametrize("east, north", [(0, 0), (1, 4), (-3, 2)])
def test_shift_found_from_surface(east, north):
    out, stats = ov.select_buildings([("M", g) for g in HOUSES], [], [], _surface(HOUSES, east, north))
    assert stats["shifts"] == ({"M": (east, north)} if (east, north) != (0, 0) else {})
    assert len(out) == len(HOUSES)
    assert out[0].bounds[:2] == (20 + east, 20 + north)


@pytest.mark.parametrize("built, old, kept", [
    (70, False, 70),  # povrch domy ukazuje → 10 budov bez výšky pryč
    (70, True, 80),   # povrch starší než snímky budov
    (5, False, 80),   # povrch budovy neukazuje (Finsko: jen porost) → podle výšky se nevybírá
])
def test_buildings_without_height(built, old, kept):
    out, _stats = ov.select_buildings([("M", g) for g in HOUSES], [], [], _surface(HOUSES[:built]), old_surface=old)
    assert len(out) == kept


@pytest.mark.parametrize("osm, road, count, area", [
    (box(200, 0, 210, 10), None, 1, 200),        # OSM budova jinde
    (box(5, 0, 15, 10), None, 0, 0),             # z poloviny na OSM budově
    (box(18, 0, 28, 10), None, 1, 180),          # malý přesah se ořízne
    (None, LineString([(10, -5), (10, 15)]), 0, 0),  # přes silnici
    (None, LineString([(19, -5), (21, 5)]), 1, 200),  # jen roh
])
def test_osm_has_priority(osm, road, count, area):
    out, _stats = ov.select_buildings([("M", box(0, 0, 20, 10))], [osm] if osm else [], [road] if road else [], None)
    assert len(out) == count and sum(g.area for g in out) == pytest.approx(area)


def test_finalize_writes_only_buildings(tmp_path):
    from app.pipeline.source_tags import technical_map_records

    path = ov.candidates_path(tmp_path)
    path.parent.mkdir(parents=True)
    ring = [[0, 0], [20, 0], [20, 10], [0, 10], [0, 0]]
    path.write_text(json.dumps({"buildings": [{"d": "M", "p": [ring]}]}), encoding="utf-8")
    logs = []
    assert ov.finalize(tmp_path, log=logs.append) == 1
    assert dtm_import.dtm_owns_buildings(tmp_path)
    assert not dtm_import.fences_path(tmp_path).exists()  # ploty a cesty se kreslí jako bez technické mapy
    drawn = dtm_import.merge_dtm_buildings(tmp_path, [])
    assert len(drawn) == 1 and drawn[0]["properties"]["kind"] == "building"
    records = technical_map_records(tmp_path)
    assert [r["tags"] for r in records] == [{"building": "yes", "overture:typ": "buildings"}]
    assert "do mapy 1 budov" in logs[-1]
