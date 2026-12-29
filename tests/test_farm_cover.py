"""Vinice, sady a pole z registru zemědělské půdy (AT INVEKOS, SK LPIS): jen mimo kryt OSM, stránkování, opakování."""

import json
import urllib.parse

import pytest
from shapely.geometry import box, mapping, shape

from app import countries
from app.log_i18n import translate_line
from app.pipeline import farm_cover as fc
from app.pipeline.osm_paths import feature_oom_code

WINDOW = (0.0, 0.0, 1000.0, 1000.0)


def _feat(geom, **props):
    return {"type": "Feature", "geometry": mapping(geom), "properties": props}


@pytest.mark.parametrize(
    "areas, cover, expected",
    [
        ({"vineyard": [box(0, 0, 100, 100)]}, [], {"vineyard": 10_000}),
        ({"vineyard": [box(0, 0, 100, 100)]}, [box(0, 0, 100, 100)], {}),  # OSM má přednost
        ({"farmland": [box(0, 0, 100, 100)]}, [box(0, 0, 60, 100)], {"farmland": 4_000}),
        ({"farmland": [box(0, 0, 100, 100)]}, [box(0, 0, 96, 100)], {}),  # úzký zbytek u hranice
        ({"orchard": [box(0, 0, 20, 20)]}, [], {}),  # drobná plocha
        ({"vineyard": [box(0, 0, 50, 100)], "farmland": [box(0, 0, 100, 100)]}, [], {"vineyard": 5_000, "farmland": 5_000}),
        ({"farmland": [box(900, 0, 1100, 100)]}, [], {"farmland": 10_000}),  # ořez na výřez
    ],
)
def test_fill_only_outside_osm_cover(areas, cover, expected):
    got = {k: sum(p.area for p in v) for k, v in fc.fill_gaps(areas, cover, WINDOW).items() if v}
    assert got == pytest.approx(expected, rel=0.01)


def test_neighbouring_parcels_become_one_area():
    got = fc.fill_gaps({"vineyard": [box(0, 0, 50, 100), box(51, 0, 100, 100), box(110, 0, 200, 100)]}, [], WINDOW)
    assert len(got["vineyard"]) == 2


def _osm(tmp_path, features, cover):
    osm = tmp_path / "osm_paths"
    osm.mkdir()
    for name, feats in (("features.geojson", features), ("natural_cover.geojson", cover)):
        (osm / name).write_text(json.dumps({"type": "FeatureCollection", "playground_equipment": True, "features": feats}))
    return osm


def test_add_writes_both_files_and_repeats_without_duplicates(tmp_path):
    osm = _osm(tmp_path, [_feat(box(0, 0, 300, 300), kind="residential", source="osm"),
                          _feat(box(200, 0, 300, 100), kind="water_body", source="osm")],
               [_feat(box(0, 0, 50, 100), source="osm", cover="forest")])
    areas = {"vineyard": [box(0, 0, 100, 100)], "farmland": [box(200, 0, 300, 100)]}
    log: list[str] = []
    for _ in range(2):
        assert fc.add_farm_cover(tmp_path, areas, WINDOW, label="INVEKOS (AMA)", log=log.append) == 1
    feats = json.loads((osm / "features.geojson").read_text())
    new = [f for f in feats["features"] if f["properties"]["source"] == fc.SOURCE]
    assert feats["playground_equipment"] is True and len(new) == 1
    assert new[0]["properties"]["kind"] == "vineyard" and shape(new[0]["geometry"]).area == pytest.approx(5000, rel=0.01)
    covers = [f["properties"].get("cover") for f in json.loads((osm / "natural_cover.geojson").read_text())["features"]]
    assert covers == ["forest", "vineyard"]  # maska zeleně z výšek
    assert translate_line(log[0], "en") == "INVEKOS (AMA): added outside OSM land cover: 1 vineyards, 0 orchards and 0 fields (0.5 ha)"


def test_without_osm_nothing_is_added(tmp_path):
    assert fc.add_farm_cover(tmp_path, {"vineyard": [box(0, 0, 100, 100)]}, WINDOW, label="x") == 0
    assert not (tmp_path / "osm_paths").exists()


@pytest.mark.parametrize("kind", list(fc.KIND_CODES))
@pytest.mark.parametrize("preset", ["forest_10000", "mtbo_10000", "sprint_4000"])
def test_kinds_have_symbols(kind, preset):
    assert feature_oom_code(kind, preset, fc.KIND_CODES[kind])


def test_latest_edition_needs_both_collections():
    ids = [f"i009501:invekos_{n}" for n in ("feldstuecke_2015", "feldstuecke_2025_2", "feldstuecke_2026_1", "feldstuecke_2026_2",
                                            "schlaege_2025_2_polygon", "schlaege_2026_1_polygon", "schlaege_2026_1_point")]
    assert fc.latest_edition(ids) == "2026_1"
    with pytest.raises(RuntimeError):
        fc.latest_edition(["i009501:invekos_hofstellen_2026_1"])


def test_invekos_reads_all_pages():
    seen = []

    def get(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        start = int(q["startIndex"])
        seen.append(start)
        return {"numberMatched": 250, "features": [{"id": i} for i in range(start, min(start + 100, 250))]}

    feats = fc._invekos_items("invekos_feldstuecke_2026_1", (15.5, 46.7, 15.53, 46.72), "fnar_code IN ('WI')", get=get)
    assert sorted(f["id"] for f in feats) == list(range(250)) and sorted(seen) == [0, 100, 200]
    with pytest.raises(RuntimeError):  # neúplná odpověď se nebere jako celek
        fc._invekos_items("x", (0, 0, 1, 1), "a", get=lambda url: {"numberMatched": 5, "features": []})


def test_lpis_failed_check_keeps_cached_file(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "lpis_dir", lambda: tmp_path)

    def down(url):
        raise OSError("mimo provoz")

    with pytest.raises(OSError):
        fc.ensure_lpis(head=down)
    (tmp_path / fc.LPIS_GPKG).write_bytes(b"x")
    assert fc.ensure_lpis(head=down) == tmp_path / fc.LPIS_GPKG


def test_only_austria_and_slovakia_use_register():
    used = {c: p.terrain_vectors for c, p in countries.load_countries().items() if p.terrain_vectors in fc.LABELS}
    assert used == {"AT": "at_invekos", "SK": "sk_lpis"}
    assert countries.load_countries()["CZ"].terrain_vectors == ""
