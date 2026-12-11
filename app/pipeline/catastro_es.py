"""Španělsko: budovy z katastru Catastro (INSPIRE BU) jako obdoba české DTM pro kresbu.

Petr 2026-12-11 (sprint Sanlúcar la Mayor, job ad988575f4bf): OSM má ve španělských městech často jen zlomek budov
(výřez 1,4 km² jen 69), bloky jsou přitom samé střechy. Porost mimo Česko je z rastru CHM (MDS − MDT), takže střechy
vycházely jako zeleň, bílý les a 401 a detekce zpevněných ploch z ortofota (``open_paved``) dávala 501 na terasách.

Dirección General del Catastro vede obrysy budov pro celé Španělsko kromě Navarry a Baskicka (vlastní katastry) a dává je
přes WFS INSPIRE (``GetFeature`` typu ``bu:Building`` s BBOX, GML 3.2 v ISO-8859-1, bez klíče; katalog CODSI
``ES_SDGC_BU`` uvádí CC BY 4.0 DG Catastro). Stored query podle obálky služba nemá (jen podle parcely). Dotaz nad ~1 km²
odmítne („Area of extension out of limits“) a 1 km² nestihne (HTTP 500 po ~110 s); 300 × 300 m trvá desítky sekund
(sonda z PC 2026-12-11). WFS není na hromadné stahování, proto se ptá jen na výřez jobu po dlaždicích ``TILE_M``
po ``WORKERS`` naráz a nejvýš do plochy ``MAX_AREA_KM2`` (větší výřez jen z OSM); dlaždice, která selže, se vynechá (doplní OSM). Bere se jen ``Building`` v provozu (``conditionOfConstruction`` functional nebo bez hodnoty);
silnice, chodníky a ploty dál kreslí OSM.
"""

from __future__ import annotations

import math
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from app.pipeline import build_stats

WFS_URL = "https://ovc.catastro.meh.es/INSPIRE/wfsBU.aspx"
SOURCE_EPSG = 25830  # ETRS89 / UTM 30N; služba přepočítá i pro Katalánsko (31N), os v pořadí východ, sever
SOURCE_CRS = f"EPSG:{SOURCE_EPSG}"
SOURCE_LABEL = "Catastro (DG Catastro)"
TILE_M = 600.0  # 600 × 600 m za ~40 s, 1 km² služba nestihne (HTTP 500)
MAX_AREA_KM2 = 6.0  # dlaždice ~30–40 s, po dvou ~10 min; limit z plochy, ne z počtu dlaždic (zaokrouhlení nahoru)
WORKERS = 2
HTTP_TIMEOUT_S = 120
HTTP_RETRIES = 2
MAX_RESPONSE_BYTES = 200_000_000

GML = "{http://www.opengis.net/gml/3.2}"
BUILDING_TAG = "Building"
IN_SERVICE = frozenset({"functional", ""})

LogFn = Callable[[str], None]


def wfs_url(bounds: tuple[float, float, float, float]) -> str:
    """GetFeature budov v obálce UTM 30N (GML 3.2; vrací budovy, které obálku protínají, neořezané)."""
    x0, y0, x1, y1 = bounds
    query = {
        "service": "wfs",
        "version": "2.0.0",
        "request": "GetFeature",
        "TYPENAMES": "bu:Building",
        "SRSNAME": f"EPSG::{SOURCE_EPSG}",
        "BBOX": f"{x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}",
    }
    return f"{WFS_URL}?{urllib.parse.urlencode(query)}"


def probe_url() -> str:
    """Lehký dotaz pro stav zdrojů: 40 × 40 m u radnice v Seville (služba je pomalá i na malé obálky)."""
    x, y = 235_200.0, 4_142_700.0
    return wfs_url((x - 20, y - 20, x + 20, y + 20))


def tiles(bounds: tuple[float, float, float, float], tile_m: float = TILE_M) -> list[tuple[float, float, float, float]]:
    """Obálka rozdělená na čtverce nejvýš ``tile_m`` (poslední řada / sloupec menší)."""
    x0, y0, x1, y1 = bounds
    nx = max(1, math.ceil((x1 - x0) / tile_m))
    ny = max(1, math.ceil((y1 - y0) / tile_m))
    dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
    return [(x0 + i * dx, y0 + j * dy, x0 + (i + 1) * dx, y0 + (j + 1) * dy) for j in range(ny) for i in range(nx)]


def _get(url: str) -> bytes:
    from app.pipeline.fetch_openzu import USER_AGENT

    last: Exception | None = None
    for attempt in range(HTTP_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RuntimeError(f"Catastro: odpověď větší než {MAX_RESPONSE_BYTES // 1_000_000} MB")
            return raw
        except Exception as exc:  # síť / 5xx: krátce počkat a zkusit znovu
            last = exc
            if attempt < HTTP_RETRIES:
                time.sleep(2.0 * (attempt + 1))
    assert last is not None
    raise last


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _ring(pos_list: str | None) -> list[list[float]]:
    vals = [float(v) for v in (pos_list or "").split()]
    pts = [[vals[i], vals[i + 1]] for i in range(0, len(vals) - 1, 2)]
    return pts if len(pts) >= 4 else []


def _polygon_rings(surface: ET.Element) -> list[list[list[float]]]:
    """Vnější a vnitřní kruhy jedné plochy (``gml:PolygonPatch`` nebo ``gml:Polygon``)."""
    rings = []
    for part in ("exterior", "interior"):
        for boundary in surface.findall(f"{GML}{part}"):
            pos = boundary.find(f".//{GML}posList")
            ring = _ring(pos.text if pos is not None else None)
            if ring:
                rings.append(ring)
            elif part == "exterior":
                return []
    return rings


def parse_buildings(raw: bytes) -> list[dict]:
    """Budovy z odpovědi WFS jako GeoJSON ``Feature`` (MultiPolygon, ``condition``)."""
    root = ET.fromstring(raw)
    if _local(root.tag) == "ExceptionReport":
        text = " ".join(t.strip() for t in root.itertext() if t.strip())
        raise RuntimeError(f"Catastro WFS: {text[:200]}")
    feats: list[dict] = []
    for el in root.iter():
        if _local(el.tag) != BUILDING_TAG:
            continue
        gid = el.get(f"{GML}id") or ""
        condition = ""
        for child in el.iter():
            if _local(child.tag) == "conditionOfConstruction":
                condition = (child.text or "").strip()
                break
        polys = []
        for surface in el.iter():
            if surface.tag in (f"{GML}PolygonPatch", f"{GML}Polygon"):
                rings = _polygon_rings(surface)
                if rings:
                    polys.append(rings)
        if polys:
            feats.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "MultiPolygon", "coordinates": polys},
                    "properties": {"condition": condition, "id": gid},
                }
            )
    return feats


def fetch_buildings(
    bounds: tuple[float, float, float, float],
    *,
    workers: int = WORKERS,
    fetch: Callable[[str], bytes] = _get,
    log: LogFn | None = None,
) -> tuple[list[dict], int]:
    """Budovy v obálce UTM 30N po dlaždicích; budova přes hranici dlaždic jen jednou (podle ``gml:id``)."""
    area_km2 = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) / 1e6
    if area_km2 > MAX_AREA_KM2:
        if log:
            log(f"Catastro: výřez {area_km2:.1f} km² (víc než {MAX_AREA_KM2:.0f} km²), budovy jen z OSM")
        return [], 0
    boxes = tiles(bounds)

    failed: list[str] = []

    def one(box):
        try:
            raw = fetch(wfs_url(box))
            return parse_buildings(raw), len(raw)
        except Exception as exc:  # jedna dlaždice nesmí shodit celou technickou mapu
            failed.append(f"{type(exc).__name__}: {exc}"[:160])
            return [], 0

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="catastro-es") as ex:
        results = list(ex.map(one, boxes))
    seen: set[str] = set()
    feats: list[dict] = []
    for batch, _n in results:
        for f in batch:
            key = f["properties"].get("id") or repr(f["geometry"]["coordinates"])
            if key not in seen:
                seen.add(key)
                feats.append(f)
    if failed and len(failed) == len(boxes):
        raise RuntimeError(f"Catastro WFS: žádná dlaždice neprošla ({failed[0]})")
    if failed and log:
        log(f"Catastro: {len(failed)} z {len(boxes)} dlaždic nedostupných ({failed[0]}), jejich část z OSM")
    return feats, sum(n for _b, n in results)


def classify(buildings: list[dict]) -> dict[str, list]:
    from app.pipeline.bgt_nl import clean_polygons, feature_polygons

    polys = clean_polygons(
        [
            p
            for f in buildings
            if (f.get("properties") or {}).get("condition", "") in IN_SERVICE
            for p in feature_polygons(f)
        ]
    )
    return {"buildings": polys}


LOG_LABELS = {"buildings": "budovy"}


def prepare(
    work_dir: Path,
    bbox_wgs84: tuple[float, float, float, float],
    *,
    log: LogFn | None = None,
    force: bool = False,  # noqa: ARG001 – stejný podpis jako příprava DTM (data se necachují mezi joby)
) -> Path | None:
    """Budovy Catastra pro výřez → soubory ``work_dir/dtm``; None, když ve výřezu nic není."""
    from pyproj import Transformer

    from app.pipeline.bgt_nl import write_dtm_files
    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fetch_openzu import VECTOR_FETCH_BUFFER_M, crop_bounds_5514
    from app.pipeline.fmzk_at import reproject_features

    west, south, east, north = bbox_wgs84
    bounds = crop_bounds_5514(west, south, east, north, buffer_m=VECTOR_FETCH_BUFFER_M)
    fetch_box = Transformer.from_crs(CRS_LABEL, SOURCE_CRS, always_xy=True).transform_bounds(*bounds, densify_pts=21)
    t0 = time.monotonic()
    build_stats.note_background("dtm", source="es_catastro")
    buildings, nbytes = fetch_buildings(fetch_box, log=log)
    data = {"buildings": buildings}
    reproject_features(data, SOURCE_CRS, CRS_LABEL)
    build_stats.note_bytes("es_catastro", nbytes, cached=False, key="catastro_es")
    count = len(data["buildings"])
    build_stats.note_background("dtm", packages=1, regions=["ES"], source="es_catastro", objects=count)
    if log:
        log(f"Catastro: {count} budov ({nbytes / 1e6:.1f} MB, {time.monotonic() - t0:.0f} s)")
    if not count:
        if log:
            log("Catastro: ve výřezu nic, kresba z OSM.")
        return None
    return write_dtm_files(
        work_dir, classify(data["buildings"]), bounds, log=log, source="es_catastro", label="Catastro",
        labels=LOG_LABELS, yard_label="zahrady (v sadě nejsou)",
    )
