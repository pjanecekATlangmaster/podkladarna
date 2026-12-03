"""Sprint: velká louka 401 rozříznutá podél os silnic (``open_split``, Petr 2026-12-03)."""

import json

import pytest

from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline.oom_import import OomObjectPart, _area_object_with_holes
from app.pipeline.oom_symbol_map import symbol_index_for_code
from app.pipeline.path_clearance import _COORDS_RE, _OBJECT_RE, _parse_coords, _polygon, _rings

SCALE = 4000


def _ring(pts):
    return [tuple(int(round(v)) for v in projected_to_map_coord(x, y, ref_x=0.0, ref_y=0.0, scale=SCALE, grivation_deg=0.0)) for x, y in pts]


@pytest.mark.parametrize(
    "preset, size_m, road, expected_objects",
    [
        ("sprint_2m", 300, [(-10, 150), (310, 150)], 2),  # 9 ha přeťaté silnicí → dva díly
        ("sprint_2m", 300, [(-10, 150), (150, 150)], 1),  # slepá ulice končí uvnitř → bez řezu
        ("sprint_2m", 100, [(-10, 50), (110, 50)], 1),  # 1 ha pod limitem → beze změny
        ("forest_10000", 300, [(-10, 150), (310, 150)], 1),  # les beze změny
    ],
)
def test_split_large_open(tmp_path, preset, size_m, road, expected_objects):
    from app.pipeline.open_split import split_large_open

    scale = SCALE if preset.startswith("sprint") else 10000
    idx = symbol_index_for_code(preset, scale, "401")
    s = size_m
    sq = [(0, 0), (s, 0), (s, s), (0, s), (0, 0)]
    hole = [(20, 20), (40, 20), (40, 40), (20, 40), (20, 20)]
    xml = _area_object_with_holes(idx, [_ring(sq), _ring(hole)])
    parts = [OomObjectPart(name="Porost", objects_xml=xml, count=1)]
    (tmp_path / "osm_paths").mkdir()
    feat = {"type": "Feature", "properties": {"highway": "road_3"}, "geometry": {"type": "LineString", "coordinates": road}}
    (tmp_path / "osm_paths" / "paths_osm.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [feat]}), encoding="utf-8")
    out = split_large_open(parts, tmp_path, preset_id=preset, scale=SCALE, ref_x=0.0, ref_y=0.0, grivation_deg=0.0)
    polys = []
    for p in out:
        for m in _OBJECT_RE.finditer(p.objects_xml):
            if int(m.group(3)) == idx:
                polys.append(_polygon(_rings(_parse_coords(_COORDS_RE.search(m.group(4)).group(1)))))
    assert len(polys) == expected_objects
    assert sum(p.count for p in out) == expected_objects
    from shapely.ops import unary_union

    whole = _polygon(_rings(_parse_coords(_COORDS_RE.search(xml).group(1))))
    union = unary_union(polys)
    assert union.symmetric_difference(whole).area < 1e-6 * whole.area  # kresba stejná: bez mezery i přesahu ven
    if expected_objects > 1:
        assert polys[0].intersection(polys[1]).area > 0  # díly se přes řez překrývají (bez světlého švu)
