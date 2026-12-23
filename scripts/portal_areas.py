#!/usr/bin/env python3
"""Území portálů, kde si zadavatel stáhne výšky sám → ``configs/countries/portals.geojson`` (modré státy v mapě Omapicu).

Vstup je topologie světa Natural Earth 1 : 50 mil. (public domain) z balíčku ``world-atlas``::

    curl -L https://cdn.jsdelivr.net/npm/world-atlas@2/countries-50m.json -o /tmp/countries-50m.json
    python scripts/portal_areas.py /tmp/countries-50m.json

Území = stát minus země, které Omapic nabízí sám (``configs/countries.yaml`` mimo ``off``). Po přidání země spusťte znovu.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from shapely.geometry import Polygon, box
from shapely.ops import unary_union

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.countries import CONFIG_DIR, load_countries  # noqa: E402

# id zdroje v data_sources.yaml → (název státu v Natural Earth, omezení na část státu)
AREAS = {
    "se_lantmateriet": ("Sweden", None),
    "es_cnig": ("Spain", None),
    "lv_lgia": ("Latvia", None),
    "be_wallonie_lidar": ("Belgium", None),
    "lt_lidar_dr": ("Lithuania", None),
    "ie_gsi_lidar": ("Ireland", None),
    "it_pst_mase": ("Italy", None),
    "mt_pa_dtm_dsm": ("Malta", None),
    "gb_nir_lidar": ("United Kingdom", box(-8.5, 53.9, -5.35, 55.4)),
    "au_ga_lidar_dem5": ("Australia", None),
    "jp_pointcloud_prefectures": ("Japan", None),
    "hk_cedd_lidar": ("Hong Kong", None),
    "de_th_hoehendaten": ("Germany", box(9.8, 50.1, 12.8, 51.7)),
}
COAST_DEG = 0.03  # pobřeží 1 : 50 mil. je hrubé, výřez u moře nesmí vypadnout
SIMPLIFY_DEG = 0.02
MIN_AREA_DEG2 = 0.004  # úzké proužky podél hranic nabízených zemí a ostrůvky


def _countries(topology: dict) -> dict:
    sx, sy = topology["transform"]["scale"]
    tx, ty = topology["transform"]["translate"]
    arcs = []
    for arc in topology["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:
            x, y = x + dx, y + dy
            points.append((x * sx + tx, y * sy + ty))
        arcs.append(points)

    def ring(indexes: list[int]) -> list[tuple[float, float]]:
        points: list[tuple[float, float]] = []
        for i in indexes:
            arc = arcs[i] if i >= 0 else arcs[~i][::-1]
            points += arc[1:] if points else arc
        return points

    out = {}
    for g in topology["objects"]["countries"]["geometries"]:
        polys = {"Polygon": [g.get("arcs")], "MultiPolygon": g.get("arcs")}.get(g["type"])
        if polys:
            rings = [ring(p[0]) for p in polys]
            out[g["properties"]["name"]] = unary_union([Polygon(r).buffer(0) for r in rings if len(r) > 3])
    return out


def main(source: str) -> None:
    world = _countries(json.loads(Path(source).read_text(encoding="utf-8")))
    offered = unary_union(
        [Polygon(ring).buffer(0) for c in load_countries().values() if c.status != "off" for ring in c.rings]
    )
    features = []
    for source_id, (name, part) in AREAS.items():
        area = world[name] if part is None else world[name].intersection(part)
        others = unary_union([g for n, g in world.items() if n != name and g.distance(area) < 1])
        area = area.buffer(COAST_DEG).difference(others).difference(offered)
        # Otevření odstraní proužky mezi hrubou hranicí státu a přesnějším obrysem nabízené země.
        area = area.buffer(-COAST_DEG).buffer(COAST_DEG).simplify(SIMPLIFY_DEG).buffer(0)
        parts = [p for p in getattr(area, "geoms", [area]) if p.area >= MIN_AREA_DEG2]
        # Díry (Trentino v Itálii) zůstávají: kreslí je nabízená země. Pro výřez rozhoduje vždy dřív ona.
        polygons = [
            [[[round(x, 3), round(y, 3)] for x, y in ring.coords] for ring in (p.exterior, *p.interiors)] for p in parts
        ]
        if not polygons:
            raise SystemExit(f"{source_id}: prázdné území")
        geometry = {"type": "MultiPolygon", "coordinates": polygons}
        features.append({"type": "Feature", "properties": {"source": source_id}, "geometry": geometry})
    out = CONFIG_DIR / "countries" / "portals.geojson"
    out.write_text(
        json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":")) + "\n", encoding="utf-8"
    )
    print(out, out.stat().st_size, {f["properties"]["source"]: len(f["geometry"]["coordinates"]) for f in features})


if __name__ == "__main__":
    main(sys.argv[1])
