"""Budovy z Overture Maps jako doplněk OSM mimo Česko, kde není technická mapa země (Petr 2026-12-23).

Overture vydává měsíčně budovy celého světa: OSM má přednost a kde budovu nemá, doplní se strojově rozpoznané půdorysy
(Google Open Buildings, Microsoft, východoasijský soubor) a otevřené sady (Esri, IGN España). Průzkum 2026-12-23
(přehled zdrojů kap. 0.10): v Santa Catarině, Portugalsku, Navaře, Hjógu nebo Karolínách chybí v OSM na velké části
zastavěných km² přes 30 % plochy budov; střechy tam vycházely jako zeleň a louka.

**OSM zůstává základ:** z Overture se bere jen to, co nemá zdroj ``OpenStreetMap``, a do ``work_dir/dtm`` se zapisují
jen budovy (``buildings.json``), takže cesty, ploty a plochy se kreslí stejně jako bez technické mapy.

**Stažení** (``prepare``, na pozadí): katalog STAC posledního vydání má obálky 512 souborů GeoParquet; ze souboru
výřezu se přes HTTP Range přečte zápatí (~1,5 MB) a jen skupiny řádků, jejichž statistika obálky protíná výřez
(4 km² ≈ 2–14 MB, ~1 s). Celek má 278 GB a nestahuje se. Drží se jen poslední dvě vydání, proto se adresa bere
z katalogu (cache ``INDEX_MAX_AGE_DAYS``) a při 404 se katalog obnoví.

**Úprava podle map** (``finalize``, před skládáním mapy, až jsou hotové OSM a výšky):

- posun: půdorysy jednoho zdroje bývají posunuté jako celek (Microsoft v Sandě ~4 m k jihu). Hledá se posun do
  ``SHIFT_MAX_M``, při kterém jich nejvíc leží na vysokém povrchu (DSM − DTM > ``HIGH_M``), a použije se jen při
  zřetelném zlepšení;
- budova, pod kterou povrch nic vysokého nemá, se nekreslí – jen když povrch v okolí budovy opravdu ukazuje
  (``SURFACE_TRUST``: Finsko má v povrchu jen porost) a není starý (``OLD_SURFACE``: Santa Catarina 2010–2012);
- budova na OSM budově se nekreslí, přesah se ořízne; budova přes OSM silnici se nekreslí (přerušila by ji).
"""

from __future__ import annotations

import io
import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from app.pipeline import build_stats

KEY = "overture"
CATALOG_URL = "https://stac.overturemaps.org/catalog.json"
COLLECTION_URL = "https://stac.overturemaps.org/{release}/buildings/building/collection.json"
ITEM_URL = "https://stac.overturemaps.org/{release}/buildings/building/{index:05d}/{index:05d}.json"
DATA_PREFIX = "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/"
OSM_DATASET = "OpenStreetMap"
CACHE_SUBDIR = "overture"
INDEX_MAX_AGE_DAYS = 7  # vydání jednou za měsíc, na serveru zůstávají poslední dvě
HTTP_TIMEOUT_S = 60
HTTP_RETRIES = 3
MAX_JSON_BYTES = 20_000_000
MAX_DOWNLOAD_BYTES = 400_000_000  # pojistka; 20 km² velkoměsta jsou desítky MB
CANDIDATES_NAME = "overture_candidates.json"

HIGH_M = 2.0
SHIFT_MAX_M = 6
SHIFT_MIN_BUILDINGS = 30
SHIFT_MIN_GAIN = 0.05  # o kolik se musí zvýšit podíl plochy budov nad ``HIGH_M``
SHIFT_MIN_SCORE = 0.6
SAMPLE_PIXELS = 200_000
MIN_HIGH_SHARE = 0.2  # budova s menším podílem vysokého povrchu se nekreslí
SURFACE_TRUST = 0.7  # tolik OSM budov (nebo budov Overture, když jich OSM nemá dost) musí povrch potvrdit
TRUST_MIN_BUILDINGS = 20
OLD_SURFACE = frozenset({"br_sc"})  # povrch starší než snímky, ze kterých jsou budovy: chybějící výška nic neříká
OSM_OVERLAP_MAX = 0.3
MIN_AREA_M2 = 10.0
ROAD_CROSS_M = 3.0

LogFn = Callable[[str], None]
Bounds = tuple[float, float, float, float]


# --- stažení ------------------------------------------------------------------------------------------------------


def _request(url: str, *, headers: dict[str, str] | None = None, limit: int = MAX_JSON_BYTES) -> bytes:
    from app.pipeline.fetch_openzu import USER_AGENT

    for attempt in range(HTTP_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                if headers and "Range" in headers and resp.status != 206:
                    raise RuntimeError("Overture: server nevrátil část souboru")
                raw = resp.read(limit + 1)
            if len(raw) > limit:
                raise RuntimeError(f"Overture: odpověď větší než {limit // 1_000_000} MB")
            return raw
        except urllib.error.HTTPError as exc:
            if attempt >= HTTP_RETRIES or not (exc.code == 429 or exc.code >= 500):
                raise
        except (OSError, TimeoutError):
            if attempt >= HTTP_RETRIES:
                raise
        time.sleep(2.0 * (attempt + 1))
    raise AssertionError("unreachable")


def cache_root() -> Path:
    from app import settings

    return Path(settings.DOWNLOADS_DIR) / CACHE_SUBDIR


def load_index(*, refresh: bool = False, fetch=_request, now: float | None = None) -> dict:
    """``{release, boxes}`` posledního vydání: obálky souborů budov v pořadí jejich čísel (cache, při výpadku starší)."""
    now = time.time() if now is None else now
    path = cache_root() / "index.json"
    cached = None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if not refresh and now - float(cached["checked"]) < INDEX_MAX_AGE_DAYS * 86400:
            os.utime(path)  # čas použití pro úklid cache
            return cached
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        release = str(json.loads(fetch(CATALOG_URL))["latest"])
        if not release.replace("-", "").replace(".", "").isdigit():
            raise RuntimeError(f"Overture: neznámé vydání {release[:40]!r}")
        boxes = json.loads(fetch(COLLECTION_URL.format(release=release)))["extent"]["spatial"]["bbox"][1:]
    except Exception:
        if cached and not refresh:
            return cached
        raise
    index = {"release": release, "boxes": boxes, "checked": now}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(index), encoding="utf-8")
    os.replace(tmp, path)
    return index


def _intersects(a, b) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


class RangeFile(io.RawIOBase):
    """Vzdálený soubor po částech (HTTP Range) pro čtečku Parquetu."""

    def __init__(self, url: str, size: int, fetch=_request):
        self.url, self.size, self.pos, self.nbytes, self._fetch = url, size, 0, 0, fetch

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = 0) -> int:
        self.pos = {0: 0, 1: self.pos, 2: self.size}[whence] + offset
        return self.pos

    def read(self, n: int = -1) -> bytes:
        n = self.size - self.pos if n is None or n < 0 else min(n, self.size - self.pos)
        if n <= 0:
            return b""
        if self.nbytes + n > MAX_DOWNLOAD_BYTES:
            raise RuntimeError(f"Overture: výřez potřebuje víc než {MAX_DOWNLOAD_BYTES // 1_000_000} MB")
        raw = self._fetch(self.url, headers={"Range": f"bytes={self.pos}-{self.pos + n - 1}"}, limit=n)
        self.pos += len(raw)
        self.nbytes += len(raw)
        return raw


def _row_groups(meta, box: Bounds) -> list[int]:
    """Skupiny řádků, jejichž statistika sloupců ``bbox`` protíná výřez (bez statistiky se skupina čte)."""
    names = [meta.schema.column(i).path for i in range(meta.num_columns)]
    cols = {k: names.index(f"bbox.{k}") for k in ("xmin", "ymin", "xmax", "ymax")}
    out = []
    for g in range(meta.num_row_groups):
        st = {k: meta.row_group(g).column(i).statistics for k, i in cols.items()}
        if all(s is not None and s.has_min_max for s in st.values()) and not _intersects(
            (st["xmin"].min, st["ymin"].min, st["xmax"].max, st["ymax"].max), box
        ):
            continue
        out.append(g)
    return out


def read_buildings(source, box: Bounds) -> list[dict]:
    """Budovy mimo OSM z GeoParquetu, jejichž obálka protíná výřez (WGS84), jako GeoJSON ``Feature``."""
    import pyarrow.parquet as pq
    from shapely import wkb
    from shapely.geometry import mapping

    pf = pq.ParquetFile(source, pre_buffer=True)
    feats: list[dict] = []
    for g in _row_groups(pf.metadata, box):
        table = pf.read_row_group(g, columns=["geometry", "bbox", "sources", "is_underground"])
        boxes = table["bbox"].combine_chunks()
        xmin, ymin, xmax, ymax = (boxes.field(k).to_numpy(zero_copy_only=False) for k in ("xmin", "ymin", "xmax", "ymax"))
        hits = ((xmin <= box[2]) & (xmax >= box[0]) & (ymin <= box[3]) & (ymax >= box[1])).nonzero()[0]
        for row in table.take(hits).select(["geometry", "sources", "is_underground"]).to_pylist():
            dataset = str(((row["sources"] or [{}])[0] or {}).get("dataset") or "")
            if dataset == OSM_DATASET or row["is_underground"]:
                continue
            geom = wkb.loads(row["geometry"])
            if geom.geom_type in ("Polygon", "MultiPolygon"):
                feats.append({"type": "Feature", "geometry": mapping(geom), "properties": {"dataset": dataset}})
    return feats


def fetch_buildings(box: Bounds, *, fetch=_request) -> tuple[list[dict], int, str]:
    """Budovy mimo OSM ve výřezu; vrátí (budovy WGS84, stažené B, vydání)."""
    for refresh in (False, True):
        index = load_index(refresh=refresh, fetch=fetch)
        feats: list[dict] = []
        nbytes = 0
        try:
            for i, file_box in enumerate(index["boxes"]):
                if not _intersects(file_box, box):
                    continue
                asset = json.loads(fetch(ITEM_URL.format(release=index["release"], index=i)))["assets"]["aws"]
                if not str(asset["href"]).startswith(DATA_PREFIX):
                    raise RuntimeError("Overture: neznámá adresa souboru budov")
                src = RangeFile(asset["href"], int(asset["file:size"]), fetch)
                feats += read_buildings(src, box)
                nbytes += src.nbytes
            return feats, nbytes, index["release"]
        except urllib.error.HTTPError as exc:  # vydání už na serveru není: jednou obnovit katalog
            if refresh or exc.code not in (403, 404):
                raise
    raise AssertionError("unreachable")


def candidates_path(work_dir: Path) -> Path:
    from app.pipeline import dtm_import

    return dtm_import.dtm_dir(Path(work_dir)) / CANDIDATES_NAME


def prepare(
    work_dir: Path,
    bbox_wgs84: Bounds,
    *,
    log: LogFn | None = None,
    force: bool = False,  # noqa: ARG001 – stejný podpis jako příprava DTM
) -> Path | None:
    """Stáhne budovy výřezu do ``dtm/overture_candidates.json`` (souřadnice mapy); do mapy je pustí až ``finalize``."""
    from pyproj import Transformer

    from app.pipeline import dtm_import
    from app.pipeline.bgt_nl import feature_polygons
    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fetch_openzu import VECTOR_FETCH_BUFFER_M, crop_bounds_5514
    from app.pipeline.fmzk_at import reproject_features

    dest = candidates_path(work_dir)
    dest.unlink(missing_ok=True)
    dtm_import.buildings_path(work_dir).unlink(missing_ok=True)
    t0 = time.monotonic()
    build_stats.note_background("dtm", source=KEY)
    bounds = crop_bounds_5514(*bbox_wgs84, buffer_m=VECTOR_FETCH_BUFFER_M)
    box = Transformer.from_crs(CRS_LABEL, "EPSG:4326", always_xy=True).transform_bounds(*bounds, densify_pts=21)
    feats, nbytes, release = fetch_buildings(box)
    build_stats.note_bytes(KEY, nbytes, cached=False, key="overture_buildings")
    build_stats.note_background("dtm", packages=1, source=KEY, objects=len(feats))
    if log:
        log(f"Overture {release}: {len(feats)} budov, které OSM nemá ({nbytes / 1e6:.1f} MB, {time.monotonic() - t0:.0f} s)")
    if not feats:
        return None
    reproject_features({"b": feats}, "EPSG:4326", CRS_LABEL)
    items = [{"d": f["properties"]["dataset"], "p": p} for f in feats for p in feature_polygons(f)]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"release": release, "buildings": items}), encoding="utf-8")
    return dest


# --- úprava podle OSM a výšek -------------------------------------------------------------------------------------


class Surface:
    """Vysoký povrch (DSM − DTM > ``HIGH_M``) na mřížce výšek jobu."""

    def __init__(self, chm, geotransform, nodata=None):
        import numpy as np

        self.gt = geotransform
        self.known = np.isfinite(chm) if nodata is None else np.isfinite(chm) & (chm != nodata)
        self.high = self.known & (chm > HIGH_M)

    def pixels(self, geoms):
        """Pixely se středem v ploše: (číslo plochy, řádek, sloupec)."""
        import numpy as np
        import shapely

        x0, dx, _rx, y0, _ry, dy = self.gt
        h, w = self.known.shape
        idx, rows, cols = [], [], []
        for i, g in enumerate(geoms):
            if g.is_empty:
                continue
            gx0, gy0, gx1, gy1 = g.bounds
            c = np.arange(max(0, math.floor((gx0 - x0) / dx)), min(w, math.ceil((gx1 - x0) / dx)))
            r = np.arange(max(0, math.floor((gy1 - y0) / dy)), min(h, math.ceil((gy0 - y0) / dy)))
            if not len(c) or not len(r):
                continue
            cc, rr = (a.ravel() for a in np.meshgrid(c, r))
            inside = shapely.contains_xy(g, x0 + (cc + 0.5) * dx, y0 + (rr + 0.5) * dy)
            rows.append(rr[inside])
            cols.append(cc[inside])
            idx.append(np.full(int(inside.sum()), i))
        if not idx:
            return (np.array([], dtype=int),) * 3
        return np.concatenate(idx), np.concatenate(rows), np.concatenate(cols)

    def shares(self, geoms):
        """Podíl vysokého povrchu pod každou plochou (NaN = povrch tam není znám nebo je plocha moc malá)."""
        import numpy as np

        idx, rows, cols = self.pixels(geoms)
        ok = self.known[rows, cols]
        idx = idx[ok]
        n = np.bincount(idx, minlength=len(geoms)).astype(float)
        high = np.bincount(idx, weights=self.high[rows[ok], cols[ok]].astype(float), minlength=len(geoms))
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(n >= 8, high / n, np.nan)

    def best_shift(self, geoms) -> tuple[float, float]:
        """Společný posun (východ, sever) v metrech, při kterém plochy nejlíp sedí na vysokém povrchu; (0, 0) = nechat."""
        import numpy as np

        if len(geoms) < SHIFT_MIN_BUILDINGS:
            return 0.0, 0.0
        _idx, rows, cols = self.pixels(geoms)
        if not len(rows):
            return 0.0, 0.0
        step = max(1, len(rows) // SAMPLE_PIXELS)
        rows, cols = rows[::step], cols[::step]
        h, w = self.known.shape
        dx, dy = self.gt[1], self.gt[5]

        def score(east: int, north: int) -> float:
            r, c = rows + round(north / dy), cols + round(east / dx)
            inside = (r >= 0) & (r < h) & (c >= 0) & (c < w)
            r, c = r[inside], c[inside]
            known = self.known[r, c]
            return float(self.high[r, c][known].mean()) if known.sum() >= len(rows) * 0.5 else 0.0

        base = score(0, 0)
        span = range(-SHIFT_MAX_M, SHIFT_MAX_M + 1)
        # při shodě menší posun
        best, _d, east, north = max(((score(e, n), -math.hypot(e, n), e, n) for e in span for n in span))
        if best - base < SHIFT_MIN_GAIN or best < SHIFT_MIN_SCORE or max(abs(east), abs(north)) == SHIFT_MAX_M:
            return 0.0, 0.0  # slabé zlepšení nebo maximum na kraji hledání: posun není jistý
        return float(east), float(north)


def _polygons(geom) -> list:
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom]
    return [p for g in getattr(geom, "geoms", []) for p in _polygons(g)]


def _osm_features(work_dir: Path, name: str) -> list[dict]:
    try:
        return json.loads((Path(work_dir) / "osm_paths" / name).read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []


def osm_buildings(work_dir: Path) -> list:
    import shapely
    from shapely.geometry import shape

    out = []
    for f in _osm_features(work_dir, "features.geojson"):
        geom = f.get("geometry") or {}
        if (f.get("properties") or {}).get("kind") == "building" and geom.get("type") in ("Polygon", "MultiPolygon"):
            out.append(shapely.make_valid(shape(geom)))
    return out


def osm_roads(work_dir: Path) -> list:
    """Osy OSM silnic na povrchu (mosty, tunely a průjezdy domem budovu křížit smějí; příjezd do garáže nebo dvora také)."""
    from shapely.geometry import shape

    from app.pipeline.coast_tidal import ROAD_HIGHWAYS

    out = []
    for f in _osm_features(work_dir, "paths_osm.geojson"):
        props, geom = f.get("properties") or {}, f.get("geometry") or {}
        if props.get("highway") not in ROAD_HIGHWAYS - {"service", "pedestrian"} or geom.get("type") not in ("LineString", "MultiLineString"):
            continue
        if any(str(props.get(k) or "no") not in ("no", "0", "") for k in ("bridge", "tunnel", "covered")):
            continue
        out.append(shape(geom))
    return out


def select_buildings(candidates: list[tuple[str, object]], osm: list, roads: list, surface: Surface | None,
                     *, old_surface: bool = False) -> tuple[list, dict]:
    """``(budovy k nakreslení, počty)`` z budov Overture ``(zdroj, geometrie)``; pravidla viz popis modulu."""
    import numpy as np
    from shapely import STRtree
    from shapely.affinity import translate

    stats: dict = {"shifts": {}, "low": 0, "osm": 0, "road": 0, "small": 0}
    geoms: list = []
    for dataset in sorted({d for d, _g in candidates}):
        mine = [g for d, g in candidates if d == dataset]
        east, north = surface.best_shift(mine) if surface is not None else (0.0, 0.0)
        if east or north:
            stats["shifts"][dataset] = (east, north)
            mine = [translate(g, east, north) for g in mine]
        geoms += mine

    if surface is not None and not old_surface and geoms:
        shares = surface.shares(geoms)
        reference = surface.shares(osm) if osm else np.array([])
        reference = reference[np.isfinite(reference)]
        if len(reference) < TRUST_MIN_BUILDINGS:
            reference = shares[np.isfinite(shares)]
        if len(reference) and float((reference > 0.5).mean()) >= SURFACE_TRUST:
            keep = ~(shares < MIN_HIGH_SHARE)  # NaN (neznámý povrch) zůstává
            stats["low"] = int((~keep).sum())
            geoms = [g for g, k in zip(geoms, keep) if k]

    osm_tree, road_tree = STRtree(osm), STRtree(roads)
    out: list = []
    for g in geoms:
        near = [osm[i] for i in osm_tree.query(g, predicate="intersects")]
        area = g.area
        for other in near:
            g = g.difference(other)
        if near and g.area < area * (1.0 - OSM_OVERLAP_MAX):
            stats["osm"] += 1
            continue
        parts = [p for p in _polygons(g) if p.area >= MIN_AREA_M2]
        if not parts:
            stats["small"] += 1
            continue
        body = max(parts, key=lambda p: p.area) if near else g
        if any(roads[i].intersection(body).length > ROAD_CROSS_M for i in road_tree.query(body, predicate="intersects")):
            stats["road"] += 1
            continue
        out += [body] if near else parts
    return out, stats


def finalize(work_dir: Path, *, elevation: str = "", log: LogFn | None = None) -> int:
    """Srovná a vybere stažené budovy a zapíše ``dtm/buildings.json``; vrátí jejich počet (0 = kreslí se jen OSM)."""
    import shapely
    from shapely.geometry import Polygon

    from app.pipeline import dtm_import
    from app.pipeline.dem_prep import DEM_DIR_NAME
    from app.pipeline.gdal_cli_raster import read_float32_geotiff

    work_dir = Path(work_dir)
    dest = dtm_import.buildings_path(work_dir)
    dest.unlink(missing_ok=True)
    try:
        items = json.loads(candidates_path(work_dir).read_text(encoding="utf-8")).get("buildings") or []
    except (OSError, ValueError):
        return 0
    candidates = []
    for it in items:
        g = Polygon(it["p"][0], it["p"][1:])
        candidates.append((it["d"], g if g.is_valid else shapely.make_valid(g)))
    surface = None
    chm = work_dir / DEM_DIR_NAME / "chm.tif"
    if chm.is_file():
        arr, gt, nodata = read_float32_geotiff(chm)
        surface = Surface(arr, gt, nodata)
    polys, stats = select_buildings(
        candidates, osm_buildings(work_dir), osm_roads(work_dir), surface, old_surface=elevation in OLD_SURFACE
    )
    if polys:
        rings = [[[list(c[:2]) for c in r.coords] for r in (p.exterior, *p.interiors)] for p in polys]
        dest.write_text(json.dumps({"source": KEY, "polygons": rings}), encoding="utf-8")
    if log:
        for dataset, (east, north) in stats["shifts"].items():
            log(f"Overture: budovy ze zdroje {dataset} posunuty podle výšek o {east:.0f} m na východ a {north:.0f} m na sever")
        log(
            f"Overture: do mapy {len(polys)} budov, vynecháno bez výšky {stats['low']}, na OSM budově {stats['osm']}, "
            f"přes silnici {stats['road']}, drobných {stats['small']}"
        )
    return len(polys)
