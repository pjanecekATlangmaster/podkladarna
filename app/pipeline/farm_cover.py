"""Vinice, sady a pole z národních registrů zemědělské půdy tam, kde OSM nemá žádný kryt (Rakousko, Slovensko).

OSM je základ, registr ho jen doplňuje (Petr 2026-12-29): z registru se vezmou vinice 414, sady 413 a orná půda 412
(MTBO 415), odečtou se plochy OSM a zbytek se přidá do ``osm_paths/features.geojson`` stejnými druhy jako OSM,
takže ho kresba bere bez dalších pravidel. Louky se neberou (otevřený terén kreslí výšky). Tytéž plochy jdou
i do ``natural_cover.geojson``: řady révy a stromů se pak z výšek nekreslí jako zeleň
(``vegetation_gdal.ORCHARD_COVERS``) a pole se ve sprintu nebere za dlažbu (``open_paved``).

- ``at_invekos``: INVEKOS (Agrarmarkt Austria, CC BY 4.0) z OGC API Features výřezem, bez účtu. Vinice a pole jsou
  z ``feldstuecke`` (celky), sady z ``schlaege`` (parcely s plodinou; celky je vedou společně se školkami a bobulovinami).
- ``sk_lpis``: LPIS – diely pôdnych blokov (PPA, CC BY 4.0). Výřez přes službu nejde: celostátní ZIP se SHP (~0,4 GB)
  se stáhne do běžné cache, převede na GeoPackage jen s potřebnými kulturami a dál se čte ogr2ogr výřezem.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

LogFn = Callable[[str], None]

SOURCE = "farm_register"
LABELS = {"at_invekos": "INVEKOS (AMA)", "sk_lpis": "LPIS (PPA)"}
# Pořadí = přednost, kde se plochy registru překrývají.
KIND_CODES = {"vineyard": "414", "orchard": "413", "farmland": "412"}
MIN_AREA_M2 = 500.0
MIN_WIDTH_M = 6.0  # užší zbytek po odečtení OSM je jen nepřesnost hranic
MERGE_GAP_M = 1.5  # sousední parcely téhož druhu do této mezery jsou jedna plocha
# Plošné prvky OSM, které kryt nejsou (nekreslí se nebo leží nad polem i vinicí).
NOT_COVER_KINDS = frozenset({"residential", "building", "building_small", "water_well_building", "ruin", "shelter"})
HTTP_TIMEOUT_S = 60
RETRIES = 2

INVEKOS_API = "https://gis.lfrz.gv.at/api/geodata/i009501/ogc/features/v1"
INVEKOS_PAGE = 100  # server víc na stránku nevrátí
INVEKOS_MAX_FEATURES = 20_000
INVEKOS_WORKERS = 4
INVEKOS_PROBE = f"{INVEKOS_API}/conformance?f=application%2Fjson"
INVEKOS_FIELD_KINDS = {"WI": "vineyard", "WT": "vineyard", "A": "farmland"}  # fnar_code
# Ovocné a ořechové stromy v názvu plodiny (snar_bezeichnung).
INVEKOS_ORCHARD_WORDS = (
    "OBST", "ÄPFEL", "BIRNE", "KIRSCHE", "WEICHSEL", "MARILLE", "PFIRSICH", "NEKTARINE", "ZWETSCHKE", "PFLAUME",
    "QUITTE", "WALNÜSSE", "HASELNÜSSE", "KASTANIE",
)

LPIS_URL = "https://data.slovensko.sk/download?id=cd339c0c-4fec-48a9-ba2d-9bbf3be7a476"  # vydání 2024 (export 8/2026)
LPIS_CACHE = "sk_lpis"
LPIS_GPKG = "lpis.gpkg"
LPIS_LAYER = "lpis"
LPIS_CRS = "EPSG:5514"
LPIS_KINDS = {4: "vineyard", 6: "orchard", 2: "farmland"}  # KULTURA_CI
LPIS_CHECK_DAYS = 30


def _get_json(url: str) -> dict:
    from app.pipeline.fetch_openzu import USER_AGENT

    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            if not (exc.code >= 500 or exc.code == 429):
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as exc:
            last = exc
        if attempt < RETRIES:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"INVEKOS: {last}")


def latest_edition(collection_ids: list[str]) -> str:
    """Nejnovější společné vydání celků a parcel (``2026_1``) ze seznamu kolekcí."""
    def editions(pattern: str) -> set[str]:
        return {m.group(1) for i in collection_ids if (m := re.search(pattern, i))}

    common = editions(r"invekos_feldstuecke_(\d{4}(?:_\d)?)$") & editions(r"invekos_schlaege_(\d{4}(?:_\d)?)_polygon$")
    if not common:
        raise RuntimeError("INVEKOS: v seznamu kolekcí není žádné vydání")
    return max(common)


def _invekos_items(collection: str, bbox, cql: str, *, get=_get_json) -> list[dict]:
    """Všechny prvky kolekce ve výřezu (WGS84) po stránkách ``INVEKOS_PAGE``."""
    def page(start: int) -> dict:
        query = urllib.parse.urlencode({
            "f": "application/geo+json", "limit": INVEKOS_PAGE, "startIndex": start,
            "bbox": ",".join(f"{v:.6f}" for v in bbox), "filter-lang": "cql2-text", "filter": cql,
        })
        return get(f"{INVEKOS_API}/collections/i009501:{collection}/items?{query}")

    first = page(0)
    total = int(first.get("numberMatched") or 0)
    if total > INVEKOS_MAX_FEATURES:
        raise RuntimeError(f"INVEKOS: výřez má {total} ploch, strop je {INVEKOS_MAX_FEATURES}")
    feats = list(first.get("features") or [])
    with ThreadPoolExecutor(INVEKOS_WORKERS) as pool:
        for data in pool.map(page, range(INVEKOS_PAGE, total, INVEKOS_PAGE)):
            feats.extend(data.get("features") or [])
    if len(feats) < total:
        raise RuntimeError(f"INVEKOS: server vrátil {len(feats)} z {total} ploch")
    return feats


def read_invekos(bbox_wgs84, *, get=_get_json) -> dict[str, list]:
    """Plochy INVEKOS podle druhu v souřadnicích jobu."""
    from shapely import transform
    from shapely.geometry import shape

    from app.pipeline.crs_5514 import wgs84_to_projected

    def to_job(coords):
        import numpy as np

        return np.array([wgs84_to_projected(lat, lon) for lon, lat in coords]).reshape(-1, 2)

    ids = [str(c.get("id") or "") for c in get(f"{INVEKOS_API}/collections?f=application%2Fjson").get("collections") or []]
    edition = latest_edition(ids)
    codes = ",".join(f"'{c}'" for c in INVEKOS_FIELD_KINDS)
    fruit = " OR ".join(f"snar_bezeichnung LIKE '%{w}%'" for w in INVEKOS_ORCHARD_WORDS)
    out: dict[str, list] = {k: [] for k in KIND_CODES}
    for feat in _invekos_items(f"invekos_feldstuecke_{edition}", bbox_wgs84, f"fnar_code IN ({codes})", get=get):
        kind = INVEKOS_FIELD_KINDS.get(str((feat.get("properties") or {}).get("fnar_code") or ""))
        if kind and feat.get("geometry"):
            out[kind].append(transform(shape(feat["geometry"]), to_job))
    for feat in _invekos_items(f"invekos_schlaege_{edition}_polygon", bbox_wgs84, fruit, get=get):
        if feat.get("geometry"):
            out["orchard"].append(transform(shape(feat["geometry"]), to_job))
    return out


def lpis_dir() -> Path:
    from app import settings

    return Path(settings.DOWNLOADS_DIR) / LPIS_CACHE / "dpb"


def _install_lpis(folder: Path, remote: dict, *, now: float, download) -> None:
    """ZIP se SHP → GeoPackage jen s kulturami ``LPIS_KINDS`` (prostorový index, zlomek velikosti)."""
    from app.pipeline import build_stats
    from app.pipeline.prepare_lidar import find_tool, run_cmd
    from app.pipeline.zbgis_sk import _write_meta

    with tempfile.TemporaryDirectory(prefix="install_", dir=folder) as tmp:
        tmp_dir = Path(tmp)
        nbytes = download(LPIS_URL, tmp_dir / "lpis.zip")
        shp: Path | None = None
        with zipfile.ZipFile(tmp_dir / "lpis.zip") as zf:
            for name in zf.namelist():
                suffix = Path(name).suffix.lower()
                if suffix not in {".shp", ".shx", ".dbf", ".prj", ".cpg"}:
                    continue
                target = tmp_dir / f"lpis{suffix}"  # cesta z archivu se nepoužije
                with zf.open(name) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                shp = target if suffix == ".shp" else shp
        (tmp_dir / "lpis.zip").unlink()
        if shp is None:
            raise RuntimeError("LPIS: ve staženém ZIPu není SHP")
        gpkg = tmp_dir / LPIS_GPKG
        run_cmd([
            find_tool("ogr2ogr"), "-f", "GPKG", "-a_srs", LPIS_CRS, "-nln", LPIS_LAYER, "-nlt", "PROMOTE_TO_MULTI",
            "-where", f"KULTURA_CI IN ({','.join(str(k) for k in sorted(LPIS_KINDS))})", "-select", "KULTURA_CI",
            str(gpkg), str(shp),
        ])
        os.replace(gpkg, folder / LPIS_GPKG)
    _write_meta(folder, {**remote, "checked": now, "url": LPIS_URL})
    build_stats.note_bytes("sk_lpis", nbytes, cached=False, key="sk_lpis")


def ensure_lpis(*, log: LogFn | None = None, head=None, download=None, now: float | None = None) -> Path:
    """GeoPackage LPIS v cache; jednou za ``LPIS_CHECK_DAYS`` se ověří hlavička, při chybě zůstává starší kopie."""
    from app.pipeline import zbgis_sk
    from app.slot_lock import file_lock

    head = head or zbgis_sk._head
    download = download or zbgis_sk._download
    now = time.time() if now is None else now
    folder = lpis_dir()
    folder.mkdir(parents=True, exist_ok=True)
    gpkg = folder / LPIS_GPKG
    with file_lock(folder / ".lock"):
        meta = zbgis_sk._read_meta(folder) if gpkg.is_file() else {}
        if meta.get("url") == LPIS_URL and now - float(meta.get("checked") or 0) < LPIS_CHECK_DAYS * 86400:
            zbgis_sk._write_meta(folder, meta)  # čas použití pro úklid cache
            return gpkg
        try:
            remote = head(LPIS_URL)
            same = meta.get("url") == LPIS_URL and all(remote.get(k) == meta.get(k) for k in ("last_modified", "size"))
            if same:
                zbgis_sk._write_meta(folder, {**meta, "checked": now})
            else:
                t0 = time.monotonic()
                _install_lpis(folder, remote, now=now, download=download)
                if log:
                    log(f"LPIS: staženo do cache ({time.monotonic() - t0:.0f} s)")
        except Exception as exc:
            if not gpkg.is_file():
                raise
            if log:
                log(f"LPIS: kontrola novější verze selhala ({type(exc).__name__}), použita data z cache")
    return gpkg


def read_lpis(window, *, log: LogFn | None = None) -> dict[str, list]:
    """Plochy LPIS podle druhu ve výřezu (EPSG:5514 = souřadnice jobu)."""
    from shapely.geometry import shape

    from app.pipeline.prepare_lidar import find_tool, run_cmd

    gpkg = ensure_lpis(log=log)
    with tempfile.TemporaryDirectory(prefix="lpis_") as tmp:
        dest = Path(tmp) / "lpis.geojson"
        run_cmd([
            find_tool("ogr2ogr"), "-f", "GeoJSON", "-a_srs", LPIS_CRS, "-spat", *(f"{v:.1f}" for v in window),
            str(dest), str(gpkg), LPIS_LAYER,
        ])
        feats = json.loads(dest.read_text(encoding="utf-8")).get("features") or []
    out: dict[str, list] = {k: [] for k in KIND_CODES}
    for feat in feats:
        kind = LPIS_KINDS.get(int((feat.get("properties") or {}).get("KULTURA_CI") or 0))
        if kind and feat.get("geometry"):
            out[kind].append(shape(feat["geometry"]))
    return out


def _polygons(geom) -> list:
    return [p for p in getattr(geom, "geoms", [geom]) if p.geom_type == "Polygon" and not p.is_empty]


def fill_gaps(areas: dict[str, list], cover: list, window) -> dict[str, list]:
    """Plochy registru mimo kryt OSM: sousední parcely sloučené, úzké zbytky a drobné kusy pryč."""
    from shapely import make_valid
    from shapely.geometry import box
    from shapely.ops import unary_union

    clip = box(*window)
    taken = unary_union([make_valid(g) for g in cover]) if cover else None
    out: dict[str, list] = {}
    for kind in KIND_CODES:
        geoms = [make_valid(g) for g in areas.get(kind) or []]
        if not geoms:
            continue
        half = MERGE_GAP_M / 2
        merged = unary_union(geoms).buffer(half, join_style="mitre").buffer(-half, join_style="mitre").intersection(clip)
        if taken is not None:
            merged = merged.difference(taken)
        core = merged.buffer(-MIN_WIDTH_M / 2)
        opened = merged.intersection(core.buffer(MIN_WIDTH_M / 2 + 0.5, join_style="mitre"))
        out[kind] = [p for p in _polygons(opened) if p.area >= MIN_AREA_M2]
        taken = unary_union([merged] if taken is None else [taken, merged])
    return out


def _load(path: Path) -> dict:
    """Geojson z přípravy OSM bez dřívějších ploch registru (opakované spuštění je nahradí)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        data = {}
    feats = [f for f in data.get("features") or [] if (f.get("properties") or {}).get("source") != SOURCE]
    return {**data, "type": "FeatureCollection", "features": feats}


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".geojson.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def add_farm_cover(work_dir: Path, areas: dict[str, list], window, *, label: str, log: LogFn | None = None) -> int:
    """Doplní plochy registru do ``features.geojson`` a ``natural_cover.geojson``; vrátí počet ploch."""
    from shapely.geometry import mapping, shape

    from app.pipeline.osm_paths import NATURAL_COVER_NAME

    osm_dir = Path(work_dir) / "osm_paths"
    feat_path, cover_path = osm_dir / "features.geojson", osm_dir / NATURAL_COVER_NAME
    if not feat_path.is_file() or not cover_path.is_file():
        if log:
            log(f"{label}: přeskočeno, chybí kryt z OSM")  # bez OSM nejde poznat, co je doplněk
        return 0
    feats, covers = _load(feat_path), _load(cover_path)
    taken: list = []
    for feat in [*covers["features"], *feats["features"]]:
        geom = feat.get("geometry") or {}
        if geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        if (feat.get("properties") or {}).get("kind") in NOT_COVER_KINDS:
            continue
        try:
            taken.append(shape(geom))
        except (ValueError, TypeError, AttributeError):
            continue
    found = fill_gaps(areas, taken, window)
    for kind, polys in found.items():
        for poly in polys:
            geometry = mapping(poly)
            feats["features"].append({"type": "Feature", "geometry": geometry,
                                      "properties": {"source": SOURCE, "kind": kind, "oom_code": KIND_CODES[kind]}})
            covers["features"].append({"type": "Feature", "geometry": geometry,
                                       "properties": {"source": SOURCE, "natural_cover": True, "cover": kind}})
    _save(feat_path, feats)
    _save(cover_path, covers)
    if log:
        counts = [len(found.get(k) or []) for k in KIND_CODES]
        if any(counts):
            hectares = sum(p.area for v in found.values() for p in v) / 1e4
            log(f"{label}: doplněno mimo kryt OSM {counts[0]} vinic, {counts[1]} sadů a {counts[2]} polí ({hectares:.1f} ha)")
        else:
            log(f"{label}: ve výřezu nic navíc proti OSM")
    return sum(len(v) for v in found.values())


def prepare(work_dir: Path, bbox_wgs84, source: str, *, log: LogFn | None = None) -> int:
    """Vstup z ``run_job`` po přípravě OSM (``source`` = ``terrain_vectors`` země)."""
    from app.pipeline import crs_5514
    from app.pipeline.fetch_openzu import VECTOR_FETCH_BUFFER_M, crop_bounds_5514

    label = LABELS[source]
    west, south, east, north = bbox_wgs84
    window = tuple(float(v) for v in crop_bounds_5514(west, south, east, north, buffer_m=VECTOR_FETCH_BUFFER_M))
    if source == "sk_lpis":
        if crs_5514.CRS_LABEL != LPIS_CRS:
            if log:
                log(f"{label}: přeskočeno (souřadnice jobu {crs_5514.CRS_LABEL}, ne {LPIS_CRS})")
            return 0
        areas = read_lpis(window, log=log)
    else:
        corners = [crs_5514.projected_to_wgs84(x, y) for x in (window[0], window[2]) for y in (window[1], window[3])]
        lats, lons = [c[0] for c in corners], [c[1] for c in corners]
        areas = read_invekos((min(lons), min(lats), max(lons), max(lats)))
    return add_farm_cover(work_dir, areas, window, label=label, log=log)
