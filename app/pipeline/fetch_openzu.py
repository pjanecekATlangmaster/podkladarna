from __future__ import annotations

import email.utils
import http.client
import json
import math
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from app import settings
from app.i18n import Msg
from app.pipeline import build_stats
from app.slot_lock import file_lock
from app.download_cache import (
    age_days,
    is_fresh,
    laz_looks_truncated,
    lidar_sheet_dir,
    read_meta,
    touch_last_used,
    utcnow_iso,
    write_meta,
)

KLAD_QUERY_URL = (
    "https://ags.cuzk.gov.cz/arcgis/rest/services/"
    "KladyMapovychListu/MapServer/24/query"
)
OPENZU_DMR = "https://openzu.cuzk.gov.cz/opendata/DMR5G/epsg-5514/{mapnom}.zip"
OPENZU_DMPOK = "https://openzu.cuzk.gov.cz/opendata/DMPOK-LAZ/epsg-5514/{mapnom}.zip"
OPENZU_DMP1G = "https://openzu.cuzk.gov.cz/opendata/DMP1G/epsg-5514/{mapnom}.zip"
# Identifikace klienta vůči mapovým serverům (jde i do XML online šablon v ZIPu): web služby, ne repozitář.
USER_AGENT = "Podkladarna/1.2 (+https://podkladarna.kibos.link)"
# WGS obálka je vůči mřížce SM5 (2,5 × 2 km v S-JTSK) pootočená o ~7–10°,
# takže 25 km² podle polohy protne až ~18 listů; 20 = rezerva, ne hlavní limit.
MAX_SHEETS = 20
# Plocha výřezu (km²) – např. 5×5, 7×3,5; ne tvrdý strop na jednu stranu. 25 km² (3.2.2) je absolutní
# strop. Od 4.48.4: 1:7500 vždy settings.FOREST_MAX_BBOX_AREA_KM2 (15 km²), les bez MTBO taky 15 km²,
# MTBO v 1:10 000 a 1:15 000 settings.MTBO_MAX_BBOX_AREA_KM2 (20 km²). Sprint má
# settings.SPRINT_MAX_BBOX_AREA_KM2 (4 km²).
MAX_BBOX_AREA_KM2 = 25.0
# Zpětná kompatibilita / odkaz v textech („cca 5 km“).
MAX_BBOX_KM = 5.0
CROP_BUFFER_M = 30.0
# Polohopis (ZABAGED/OSM/RÚIAN/AOPK) stahovat s přesahu přes AOI –
# LiDAR/KP mají ~CROP_BUFFER_M + KP pad; radši přesah než holé kraje.
VECTOR_FETCH_BUFFER_M = 80.0
# Odhad délky jobu (min). Schválně mírně nadsazené: radši doběhne dřív, než slíbí tlačítko.
# Kalibrace 3.1 (joby NAS 2026-10-27 až 29): skládání .omap je 60–85 % jobu a liší se podle druhu mapy a DTM, proto
# se počítá zvlášť (``estimate_map_minutes``); krok OSM čeká ~3 min na podklady stahované na pozadí (DTM, ortofoto).
_EST_FIXED_MIN = 3.5  # ZABAGED, OSM + čekání na podklady na pozadí, RÚIAN/AOPK, web náhled, ZIP
_EST_DOWNLOAD_MIN_PER_SHEET = 1.0  # DMR5G + DMPOK ~350 MB; ČÚZK 0,5–2,2 min
_EST_CROP_MIN_PER_SHEET = 1.25  # PDAL ořez (dekomprese celého listu)
_EST_MIN_PER_KM2 = 0.5  # sloučení mračna, DEM/DSM/CHM, vegetace, srázy (bez skládání .omap)
# Skládání jedné .omap (min/km²) podle druhu mapy a toho, zda kreslí z DTM. Les a MTBO jsou dvě mapy.
# NAS: sprint z DTM 11,6 km² 27 min (Final 2, po zrychlení 3.2.0), les / MTBO z DTM 8,9 km² 8–9 min (Retest 6),
# les bez DTM 3,6 km² 2,5 min (Barrandov); venkov bez DTM bývá výrazně rychlejší (ostrý server), odhad je spíš horní.
_EST_MAP_MIN_PER_KM2 = {
    ("sprint", True): 2.0,
    ("sprint", False): 1.0,
    ("forest", True): 1.0,
    ("forest", False): 0.4,
}
_EST_MAP_FIXED_MIN = 0.5  # načtení podkladů a zápis jedné .omap + OCD
# Georef GeoTIFF @ 300 DPI: Mapper + GeoTIFF/náhledy na variantu (sprint 1, les + MTBO 2).
_EST_GEOREF_MIN_PER_VARIANT = 0.5
_EST_GEOREF_MIN_PER_PAPER_M2 = 2.5  # 600 DPI bylo 7 (4× víc px); s rezervou
# Referenční PNG (orto/OSM/ZTM/…) se stahují souběžně s buildem.
REF_PNG_ESTIMATE_MINUTES = 1
QUERY_TIMEOUT_S = 30
DOWNLOAD_TIMEOUT_S = 180
# HEAD na OpenZU (ověření novější verze listu); při výpadku se bere cache.
VERSION_CHECK_TIMEOUT_S = 15
# Stažení listu z OpenZU občas skončí useknutým nebo vadným souborem (job 046c4604c4cf,
# „File is not a zip file“ u DMP OK); list se pak stáhne znovu (pauzy mezi pokusy v s).
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_RETRY_WAIT_S = (10, 30)
# Pomalý zdroj (OpenZU 2026-12-03: ~25 kB/s a spojení utnuté po pár MB): po ``SLOW_CHECK_AFTER_S`` se
# odhadne doba stažení zbytku; delší než strop = chyba „slow“ bez dalších pokusů. DMP OK má zálohu
# DMP 1G, proto kratší strop; DMR 5G zálohu nemá (job raději selže hned, než by hodiny držel frontu).
SLOW_CHECK_AFTER_S = 60.0
DOWNLOAD_MAX_PROJECTED_S = 45 * 60
DMPOK_MAX_PROJECTED_S = 15 * 60
# Po pomalém / utnutém DMP OK jdou další listy téhož procesu rovnou na DMP 1G (bez čekání na pokusy).
DMPOK_SKIP_AFTER_FAIL_S = 10 * 60
_READ_CHUNK = 256 * 1024

# Obdélník Česka + cca 15 km (listy SM5 u hranic).
CZ_WEST = 11.85
CZ_SOUTH = 48.35
CZ_EAST = 19.10
CZ_NORTH = 51.25


class FetchError(RuntimeError):
    pass


def parse_bbox(raw: str) -> tuple[float, float, float, float]:
    """Očekává west,south,east,north (WGS84)."""
    parts = [p.strip() for p in (raw or "").split(",")]
    if len(parts) != 4:
        raise FetchError(Msg("api.bbox.parts"))
    try:
        west, south, east, north = (float(p) for p in parts)
    except ValueError as exc:
        raise FetchError(Msg("api.bbox.not_number")) from exc
    # float() přijme i „nan“ / „inf“ – porovnání s NaN jsou vždy nepravdivá a kontroly by prošly.
    if not all(math.isfinite(v) for v in (west, south, east, north)):
        raise FetchError(Msg("api.bbox.not_number"))
    if west >= east or south >= north:
        raise FetchError(Msg("api.bbox.inverted"))
    if west < -180 or east > 180 or south < -90 or north > 90:
        raise FetchError(Msg("api.bbox.range"))
    # Povolené území (polygon země, podíl výřezu v ní) kontroluje app.countries.check_bbox.
    return west, south, east, north


# Křovák zkresluje délky a plochy jen v okolí Česka a Slovenska; dál (zahraniční build) se plocha
# a rozměry výřezu měří v lokální stejnoploché projekci se středem ve výřezu.
KROVAK_LON_RANGE = (11.5, 23.0)


def _bbox_corners_5514(
    west: float, south: float, east: float, north: float
) -> list[tuple[float, float]]:
    """Čtyři rohy WGS bboxu v S-JTSK (SW, SE, NE, NW); mimo dosah Křováka v lokální LAEA (metry)."""
    corners = ((west, south), (east, south), (east, north), (west, north))
    mid_lon = (west + east) / 2
    if KROVAK_LON_RANGE[0] <= mid_lon <= KROVAK_LON_RANGE[1]:
        return [wgs84_to_5514(lon, lat) for lon, lat in corners]
    from pyproj import Transformer

    local = f"+proj=laea +lat_0={(south + north) / 2:.6f} +lon_0={mid_lon:.6f} +ellps=WGS84 +units=m +no_defs"
    t = Transformer.from_crs("EPSG:4326", local, always_xy=True)
    return [tuple(float(v) for v in t.transform(lon, lat)) for lon, lat in corners]


def bbox_area_km2(
    west: float, south: float, east: float, north: float
) -> float:
    """Plocha výřezu v km² (shoelace na projektovaných rozích – obsah mapy)."""
    sw, se, ne, nw = _bbox_corners_5514(west, south, east, north)
    pts = (sw, se, ne, nw, sw)
    twice = 0.0
    for i in range(4):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        twice += x0 * y1 - x1 * y0
    return abs(twice) * 0.5 / 1_000_000.0


def bbox_size_km(
    west: float, south: float, east: float, north: float
) -> tuple[float, float]:
    """Šířka a výška výřezu v km (průměr protilehlých hran v S-JTSK)."""
    sw, se, ne, nw = _bbox_corners_5514(west, south, east, north)

    def _len_km(a: tuple[float, float], b: tuple[float, float]) -> float:
        return math.hypot(a[0] - b[0], a[1] - b[1]) / 1000.0

    width_km = (_len_km(sw, se) + _len_km(nw, ne)) / 2.0
    height_km = (_len_km(sw, nw) + _len_km(se, ne)) / 2.0
    return width_km, height_km


def bbox_exceeds_limit(west: float, south: float, east: float, north: float) -> bool:
    return bbox_area_km2(west, south, east, north) > MAX_BBOX_AREA_KM2 + 1e-6


def sprint_max_area_km2() -> float:
    """Strop plochy výřezu pro sprint (1:4000), nejvýš obecný limit."""
    return min(float(settings.SPRINT_MAX_BBOX_AREA_KM2), MAX_BBOX_AREA_KM2)


def forest_max_area_km2() -> float:
    """Strop plochy výřezu pro les bez MTBO a pro celé 1:7500, nejvýš obecný limit."""
    return min(float(settings.FOREST_MAX_BBOX_AREA_KM2), MAX_BBOX_AREA_KM2)


def mtbo_max_area_km2() -> float:
    """Strop MTBO v 1:10 000 a 1:15 000 (i spolu s lesem), nejvýš obecný limit."""
    return min(float(settings.MTBO_MAX_BBOX_AREA_KM2), MAX_BBOX_AREA_KM2)


def selection_max_area_km2(
    scale: int, map_types: list[str] | None = None, preset_id: str = ""
) -> float:
    """Strop plochy podle měřítka a typů map.

    Sprint 4 km². 1:7500 vždy 15 km². Les bez MTBO do 1:15 000 15 km². MTBO v 1:10 000 a hrubším a les hrubší než 1:15 000 20 km².
    """
    scale = int(scale)
    # U 1:15000 je kmenový preset mtbo_*, i když uživatel chce jen les. Rozhodují typy mapy.
    if map_types is None:
        has_mtbo = str(preset_id).startswith("mtbo")
    else:
        has_mtbo = "mtbo" in map_types
    # Typ podle presetu (les a MTBO jdou i ve vlastním 1:5000); 1:4000 a bez presetu do 1:5000 sprint jako dřív.
    sprint = str(preset_id).startswith("sprint") or scale == 4000 or (not preset_id and scale <= 5000)
    if sprint:
        return sprint_max_area_km2()
    # Les hrubší než 1:15 000 (vlastní měřítko, Petr 2026-12-18) má strop jako MTBO.
    if scale <= 7500 or (not has_mtbo and scale <= 15000):
        return forest_max_area_km2()
    return mtbo_max_area_km2()


def sprint_area_hint(area_km2: float, width_km: float, height_km: float) -> Msg:
    """Hláška pro sprint nad limitem (GUI i API; jako str česky)."""
    lim = float(sprint_max_area_km2())
    return Msg(
        "api.hint.sprint_area",
        width=float(width_km),
        height=float(height_km),
        area=float(area_km2),
        max=lim,
        side=math.sqrt(lim),
    )


def forest_area_hint(area_km2: float, width_km: float, height_km: float) -> Msg:
    """Hláška pro les (bez MTBO) nad limitem (GUI i API; jako str česky)."""
    return Msg(
        "api.hint.forest_area",
        max=float(forest_max_area_km2()),
        width=float(width_km),
        height=float(height_km),
        area=float(area_km2),
        mtbo_max=float(mtbo_max_area_km2()),
    )


def mtbo_area_hint(area_km2: float, width_km: float, height_km: float, scale: int) -> Msg:
    """Hláška pro MTBO v 1:10 000 / 1:15 000 nad limitem (jako str česky)."""
    return Msg(
        "api.hint.mtbo_area",
        scale=int(scale),
        max=float(mtbo_max_area_km2()),
        width=float(width_km),
        height=float(height_km),
        area=float(area_km2),
    )


def _prep_minutes(
    n_sheets: int, missing: int, area_km2: float, include_references: bool = False
) -> float:
    """Příprava (vše kromě skládání map), nezaokrouhleno, bez kalibrace."""
    minutes = (
        _EST_FIXED_MIN
        + missing * _EST_DOWNLOAD_MIN_PER_SHEET
        + n_sheets * _EST_CROP_MIN_PER_SHEET
        + max(0.0, float(area_km2)) * _EST_MIN_PER_KM2
    )
    if include_references:
        minutes += REF_PNG_ESTIMATE_MINUTES
    return minutes


def estimate_job_parts(options: dict, area_km2: float) -> tuple[float, float]:
    """(příprava, skládání map) v minutách pro skutečné volby jobu; nezaokrouhleno, bez kalibrace."""
    sheets = list(options.get("sm5_sheets") or [])
    n = max(len(sheets), 1)
    missing = n - len(dmpok_cached_mapnoms(sheets))
    prep = _prep_minutes(n, missing, area_km2, bool(options.get("output_references")))
    scale = int(options.get("map_scale") or 10000)
    kind = options.get("map_kind")
    sprint = kind == "sprint" if kind else scale <= 5000
    use_dtm = bool(options.get("dtm_sprint" if sprint else "dtm_forest", True))
    share = 1.0 if sprint else max(len(options.get("map_types") or ["les", "mtbo"]), 1) / 2
    maps = _map_minutes(area_km2, scale, use_dtm, sprint) * share
    if options.get("output_georef"):
        maps += estimate_georef_minutes(area_km2, scale, sprint=sprint) * share
    return prep, maps


def estimate_minutes(
    sheet_names: list[str],
    *,
    area_km2: float = 0.0,
    include_references: bool = False,
    include_maps: bool = True,
    prep_factor: float = 1.0,
    maps_factor: float = 1.0,
    prep_extra: float = 0.0,
) -> int:
    """Odhad délky jobu v minutách (bez georef náhledů – viz ``estimate_georef_minutes``).

    ``include_maps``: přičte skládání .omap pro ``DEFAULT_ESTIMATE_MAP``; GUI si podle měřítka a volby DTM přičte
    ``estimate_map_minutes`` k odhadu bez map.

    Každý list se celý dekomprimuje při ořezu, i když do výřezu zasahuje jen
    rohem; nestažený list navíc ~350 MB z ČÚZK. Zbytek roste s plochou výřezu.
    """
    n = max(len(sheet_names), 1)
    missing = n - len(dmpok_cached_mapnoms(sheet_names))
    minutes = (
        _prep_minutes(n, missing, area_km2, include_references) * prep_factor
        + prep_extra
        + (_map_minutes(area_km2, *DEFAULT_ESTIMATE_MAP) * maps_factor if include_maps else 0.0)
    )
    return math.ceil(round(minutes, 9))


# Odhad bez zvoleného měřítka: les + MTBO z OSM + ZABAGED (výchozí volba DTM „podle presetu“).
DEFAULT_ESTIMATE_MAP = (10000, False)


def _map_minutes(area_km2: float, scale: int, use_dtm: bool, sprint: bool | None = None) -> float:
    if sprint is None:
        sprint = int(scale) <= 5000
    kind = "sprint" if sprint else "forest"
    maps = 1 if kind == "sprint" else 2  # les + MTBO
    return maps * (_EST_MAP_FIXED_MIN + max(0.0, float(area_km2)) * _EST_MAP_MIN_PER_KM2[(kind, bool(use_dtm))])


def estimate_map_minutes(area_km2: float, scale: int, use_dtm: bool, factor: float = 1.0) -> float:
    """Skládání .omap (všechny mapy presetu) v minutách – nezaokrouhleno, sčítá se k ``estimate_minutes(include_maps=False)``."""
    return round(_map_minutes(area_km2, scale, use_dtm) * factor, 2)


def estimate_georef_minutes(
    area_km2: float, scale: int, factor: float = 1.0, *, sprint: bool | None = None
) -> int:
    """Příplatek za georef GeoTIFF @ 300 DPI (roste s plochou papíru)."""
    paper_m2 = max(0.0, float(area_km2)) * 1_000_000.0 / float(scale) ** 2
    if sprint is None:
        sprint = int(scale) <= 5000
    variants = 1 if sprint else 2  # sprint / les + MTBO
    return math.ceil(
        round(
            variants
            * (_EST_GEOREF_MIN_PER_VARIANT + paper_m2 * _EST_GEOREF_MIN_PER_PAPER_M2)
            * factor,
            9,
        )
    )


def dmpok_cached_mapnoms(mapnoms: list[str]) -> set[str]:
    """Listy SM5, u kterých je v cache DMPOK.laz (od 3.9.0 se podle stáří znovu nestahuje)."""
    cached: set[str] = set()
    for mapnom in mapnoms:
        laz = lidar_sheet_dir(mapnom) / "DMPOK.laz"
        if laz.is_file() and laz.stat().st_size >= 1000:
            cached.add(mapnom)
    return cached


def estimate_note(sheet_names: list[str]) -> Msg | None:
    """Krátká poznámka k odhadu (cache DMP OK / první stažení)."""
    if not sheet_names:
        return None
    cached = dmpok_cached_mapnoms(sheet_names)
    missing = len(sheet_names) - len(cached)
    if missing <= 0:
        return Msg("api.estimate.cached")
    if missing == len(sheet_names):
        return Msg("api.estimate.first_run", missing=missing)
    return Msg("api.estimate.partial", missing=missing)


def query_sm5_sheets(west: float, south: float, east: float, north: float) -> list[dict]:
    params = {
        "geometry": f"{west},{south},{east},{north}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "MAPNOM,MAPNAME",
        "returnGeometry": "false",
        "f": "json",
    }
    url = KLAD_QUERY_URL + "?" + urllib.parse.urlencode(params)
    data = _http_json(url, timeout=QUERY_TIMEOUT_S)
    if data.get("error"):
        raise FetchError(f"ArcGIS klad SM5: {data['error']}")
    sheets: list[dict] = []
    seen: set[str] = set()
    for feat in data.get("features") or []:
        attrs = feat.get("attributes") or {}
        mapnom = (attrs.get("MAPNOM") or "").strip().upper()
        if not mapnom or mapnom in seen:
            continue
        seen.add(mapnom)
        sheets.append({"mapnom": mapnom, "name": (attrs.get("MAPNAME") or mapnom).strip()})
    sheets.sort(key=lambda s: s["mapnom"])
    return sheets


def wgs84_to_5514(lon: float, lat: float) -> tuple[float, float]:
    from pyproj import Transformer

    from app.pipeline.crs_5514 import CRS_LABEL

    # Souřadnice jobu (S-JTSK, v zahraničním buildu EPSG země z ``PODKLADARNA_JOB_CRS``).
    transformer = Transformer.from_crs("EPSG:4326", CRS_LABEL, always_xy=True)
    x, y = transformer.transform(lon, lat)
    return float(x), float(y)


def crop_bounds_5514(
    west: float, south: float, east: float, north: float, buffer_m: float = CROP_BUFFER_M
) -> tuple[float, float, float, float]:
    corners = [
        wgs84_to_5514(west, south),
        wgs84_to_5514(east, south),
        wgs84_to_5514(east, north),
        wgs84_to_5514(west, north),
    ]
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    return (
        min(xs) - buffer_m,
        min(ys) - buffer_m,
        max(xs) + buffer_m,
        max(ys) + buffer_m,
    )


def expand_bbox_wgs84(
    bbox: tuple[float, float, float, float],
    buffer_m: float,
) -> tuple[float, float, float, float]:
    """Rozšíří WGS84 bbox o buffer_m (přes EPSG:5514) pro stažení vektorů."""
    if buffer_m <= 0:
        return bbox
    west, south, east, north = bbox
    xmin, ymin, xmax, ymax = crop_bounds_5514(
        west, south, east, north, buffer_m=buffer_m
    )
    from pyproj import Transformer

    from app.pipeline.crs_5514 import CRS_LABEL

    to_wgs = Transformer.from_crs(CRS_LABEL, "EPSG:4326", always_xy=True)
    lons: list[float] = []
    lats: list[float] = []
    for x, y in (
        (xmin, ymin),
        (xmax, ymin),
        (xmax, ymax),
        (xmin, ymax),
    ):
        lon, lat = to_wgs.transform(x, y)
        lons.append(float(lon))
        lats.append(float(lat))
    return min(lons), min(lats), max(lons), max(lats)


class LidarDownload:
    """Stahování listů SM5 na pozadí (souběžně, ``LIDAR_DOWNLOAD_WORKERS``): nejdřív DMR (malé), pak DMP.

    ``merge_dmr_dmp`` dostane futures a ořez listu začne, jakmile je jeho soubor stažený
    (místo čekání na všechny listy). Pořadí listů v ``dmr`` / ``dmp`` je jako ``names``."""

    def __init__(self, names: list[str], dmr: list[Future], dmp: list[Future]) -> None:
        self.names = names
        self.dmr = dmr
        self.dmp = dmp

    def wait(self) -> tuple[list[Path], list[Path], list[str]]:
        """Počká na všechny listy (při chybě zruší zbytek a vyhodí ji)."""
        try:
            return [f.result() for f in self.dmr], [f.result() for f in self.dmp], self.names
        except BaseException:
            self.cancel()
            raise

    def cancel(self) -> None:
        for fut in (*self.dmr, *self.dmp):
            fut.cancel()


def start_lidar_download(
    bbox: tuple[float, float, float, float],
    log: callable | None = None,
    *,
    force_refresh: bool = False,
) -> LidarDownload:
    """Ověří výřez a listy (hned, chyby jako dřív) a stahuje LAZ na pozadí (souběžně, ``LIDAR_DOWNLOAD_WORKERS``)."""
    west, south, east, north = bbox
    if bbox_exceeds_limit(west, south, east, north):
        width_km, height_km = bbox_size_km(west, south, east, north)
        area = bbox_area_km2(west, south, east, north)
        raise FetchError(
            f"Výřez je moc velký ({width_km:.1f} × {height_km:.1f} km, "
            f"{area:.1f} km²; max {MAX_BBOX_AREA_KM2:.0f} km²)."
        )
    sheets = query_sm5_sheets(west, south, east, north)
    if not sheets:
        raise FetchError("Výřez neprotíná žádný list SM5")
    if len(sheets) > MAX_SHEETS:
        names = ", ".join(s["mapnom"] for s in sheets)
        raise FetchError(
            f"Výřez je moc velký ({len(sheets)} listů SM5, max {MAX_SHEETS}): {names}"
        )

    names = [s["mapnom"] for s in sheets]
    if log:
        log(f"Listy SM5 ({len(names)}): {', '.join(names)}")

    # Několik souběžných spojení (``LIDAR_DOWNLOAD_WORKERS``): jedno spojení na OpenZU je pomalé
    # a ořez listu čeká jen na svůj soubor. Malé DMR jdou první, pak velké DMP OK.
    executor = ThreadPoolExecutor(
        max_workers=settings.LIDAR_DOWNLOAD_WORKERS, thread_name_prefix="lidar-dl"
    )
    dmr = [
        executor.submit(
            _cached_laz,
            mapnom,
            "DMR5G",
            OPENZU_DMR.format(mapnom=mapnom),
            log,
            force_refresh=force_refresh,
        )
        for mapnom in names
    ]
    dmp = [
        executor.submit(_cached_dmp_laz, mapnom, log, force_refresh=force_refresh)
        for mapnom in names
    ]
    executor.shutdown(wait=False)
    return LidarDownload(names, dmr, dmp)


def fetch_lidar_for_bbox(
    bbox: tuple[float, float, float, float],
    log: callable | None = None,
    *,
    force_refresh: bool = False,
) -> tuple[list[Path], list[Path], list[str]]:
    """Vrátí cesty k LAZ v sdílené cache (stáhne jen chybějící / zastaralé listy)."""
    return start_lidar_download(bbox, log, force_refresh=force_refresh).wait()


def _sheet_lock(mapnom: str, name: str):
    """Zámek listu v cache: předstažení (``app.prefetch``) a běžící job nestahují týž soubor naráz."""
    return file_lock(lidar_sheet_dir(mapnom) / f".{name}.lock")


def _cached_dmp_laz(
    mapnom: str,
    log: callable | None,
    *,
    force_refresh: bool = False,
) -> Path:
    """Model povrchu: primárně DMP OK (obrazová korelace), záloha DMP 1G."""
    with _sheet_lock(mapnom, "DMP"):
        return _cached_dmp_laz_locked(mapnom, log, force_refresh=force_refresh)


def _cached_dmp_laz_locked(
    mapnom: str,
    log: callable | None,
    *,
    force_refresh: bool = False,
) -> Path:
    folder = lidar_sheet_dir(mapnom)
    dmpok = folder / "DMPOK.laz"
    if not force_refresh and _sheet_laz_current(
        folder, dmpok, "DMPOK", OPENZU_DMPOK.format(mapnom=mapnom), mapnom, log
    ):
        write_meta(
            folder,
            dmp_product="DMPOK",
            dmp_mode="ok",
            dmp_degraded=False,
            mapnom=mapnom,
        )
        return dmpok

    try:
        skip = None if dmpok.is_file() else _dmpok_skip_reason()
        if skip:
            raise FetchError(skip)
        path = _cached_laz(
            mapnom,
            "DMPOK",
            OPENZU_DMPOK.format(mapnom=mapnom),
            log,
            force_refresh=force_refresh,
            max_projected_s=DMPOK_MAX_PROJECTED_S,
        )
        write_meta(
            folder,
            dmp_product="DMPOK",
            dmp_mode="ok",
            dmp_degraded=False,
            mapnom=mapnom,
        )
        return path
    except FetchError as exc:
        if getattr(exc, "transfer_kind", None) in _SKIP_KINDS:
            _note_dmpok_failure(str(exc))
        dmp1g = folder / "DMP1G.laz"
        if not force_refresh and is_fresh(
            folder, dmp1g, settings.LIDAR_CACHE_MAX_AGE_DAYS
        ):
            if log:
                log(
                    f"DMP OK {mapnom} nedostupný ({exc}) – používám cache DMP 1G "
                    "(degradace: není tichý fallback)"
                )
            write_meta(
                folder,
                dmp_product="DMP1G",
                dmp_mode="1g",
                dmp_degraded=True,
                mapnom=mapnom,
            )
            build_stats.note_file("lidar_dmp", dmp1g, cached=True)
            return dmp1g
        if log:
            log(
                f"DMP OK {mapnom} nedostupný ({exc}) – zkouším DMP 1G "
                "(degradace: není tichý fallback) …"
            )
        path = _cached_laz(
            mapnom,
            "DMP1G",
            OPENZU_DMP1G.format(mapnom=mapnom),
            log,
            force_refresh=force_refresh,
        )
        write_meta(
            folder,
            dmp_product="DMP1G",
            dmp_mode="1g",
            dmp_degraded=True,
            mapnom=mapnom,
        )
        return path


# Druhy selhání přenosu, po kterých další listy DMP OK jdou rovnou na DMP 1G.
_SKIP_KINDS = frozenset({"slow", "incomplete", "interrupted", "network"})
_dmpok_failed: dict = {}


def _note_dmpok_failure(text: str) -> None:
    _dmpok_failed["at"] = time.monotonic()
    _dmpok_failed["text"] = text


def _dmpok_skip_reason() -> str | None:
    at = _dmpok_failed.get("at")
    if at is None or time.monotonic() - at > DMPOK_SKIP_AFTER_FAIL_S:
        return None
    return f"stahování DMP OK před chvílí selhalo, další list nezkouším ({_dmpok_failed.get('text')})"


def _cached_laz(
    mapnom: str,
    kind: str,
    url: str,
    log: callable | None,
    *,
    force_refresh: bool = False,
    max_projected_s: float = DOWNLOAD_MAX_PROJECTED_S,
) -> Path:
    with _sheet_lock(mapnom, kind):
        return _cached_laz_locked(
            mapnom, kind, url, log, force_refresh=force_refresh, max_projected_s=max_projected_s
        )


def _cached_laz_locked(
    mapnom: str,
    kind: str,
    url: str,
    log: callable | None,
    *,
    force_refresh: bool = False,
    max_projected_s: float = DOWNLOAD_MAX_PROJECTED_S,
) -> Path:
    folder = lidar_sheet_dir(mapnom)
    folder.mkdir(parents=True, exist_ok=True)
    laz = folder / f"{kind}.laz"
    stats_source = "lidar_dmr" if kind.upper().startswith("DMR") else "lidar_dmp"
    if laz.is_file() and laz_looks_truncated(laz):
        # Neúplně rozbalený list (plný disk, ostrá A 2026-11-15) – stáhnout znovu.
        if log:
            log(f"{kind} {mapnom}: list v cache je poškozený – stahuji znovu")
        laz.unlink(missing_ok=True)
    if not force_refresh and _sheet_laz_current(folder, laz, kind, url, mapnom, log):
        build_stats.note_file(stats_source, laz, cached=True)
        return laz

    zpath = folder / f"{kind}.zip"
    if log:
        log(f"Stahuji {kind} {mapnom} …")
    try:
        remote = _download_and_extract(
            url, zpath, laz, f"{kind} {mapnom}", log, max_projected_s=max_projected_s
        )
    except FetchError as exc:
        # Novější verze listu nejde stáhnout – starší list v cache je lepší než žádný (DMR 5G nemá zálohu).
        if laz.is_file() and not laz_looks_truncated(laz):
            if log:
                log(f"LiDAR {mapnom} {kind}: novější verzi nejde stáhnout ({exc}) – používám list z cache")
            build_stats.note_file(stats_source, laz, cached=True)
            touch_last_used(folder)
            return laz
        raise
    if laz_looks_truncated(laz):
        laz.unlink(missing_ok=True)
        raise OSError(f"{kind} {mapnom}: stažený LAZ je neúplný (plný disk nebo přerušené stažení)")
    build_stats.note_file(stats_source, laz, cached=False)
    # Rozbalený LAZ zůstává v cache, ZIP je jen jeho kopie (~350 MB u DMP OK).
    zpath.unlink(missing_ok=True)
    now = utcnow_iso()
    write_meta(
        folder,
        kind=kind,
        mapnom=mapnom,
        url=url,
        source="openzu",
        downloaded_at=now,
        **{
            f"{kind}_downloaded_at": now,
            f"{kind}_checked_at": now,
            f"{kind}_remote": remote,
        },
    )
    touch_last_used(folder)
    if log:
        log(f"OK {laz.name} ({laz.stat().st_size / 1e6:.1f} MB)")
    return laz


def _remote_version(url: str) -> dict | None:
    """Verze souboru na OpenZU (HEAD): Last-Modified + velikost; None = nezjištěno."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=VERSION_CHECK_TIMEOUT_S) as resp:
            return _version_from_headers(resp.headers)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _version_from_headers(headers) -> dict | None:
    last_modified = (headers.get("Last-Modified") or "").strip()
    size = (headers.get("Content-Length") or "").strip()
    if not last_modified and not size:
        return None
    return {"last_modified": last_modified, "size": int(size) if size.isdigit() else None}


def _remote_is_newer(remote: dict, stored: dict | None, laz: Path) -> bool:
    if stored:
        return (remote.get("last_modified"), remote.get("size")) != (
            stored.get("last_modified"),
            stored.get("size"),
        )
    # Cache z doby před ověřováním verzí: novější je, když ČÚZK soubor změnil po rozbalení našeho LAZ.
    try:
        published = email.utils.parsedate_to_datetime(remote.get("last_modified") or "")
    except (TypeError, ValueError):
        return False
    if published is None:
        return False
    return published.timestamp() > laz.stat().st_mtime


def _sheet_laz_current(
    folder: Path, laz: Path, kind: str, url: str, mapnom: str, log: callable | None
) -> bool:
    """List v cache je použitelný a aktuální (jednou za ``LIDAR_VERSION_CHECK_DAYS`` se ověří u ČÚZK).

    Podle stáří se list znovu nestahuje; novější verze na OpenZU → False (stáhne se znovu).
    Ověření nevyjde (výpadek) → bere se cache a ověří se při dalším jobu."""
    if not laz.is_file() or laz.stat().st_size < 1000:
        return False
    meta = read_meta(folder) or {}
    checked = meta.get(f"{kind}_checked_at") or meta.get(f"{kind}_downloaded_at") or meta.get("downloaded_at")
    age = age_days(checked)
    stamp = (meta.get(f"{kind}_downloaded_at") or meta.get("downloaded_at") or "?")[:10]
    interval = settings.LIDAR_VERSION_CHECK_DAYS
    if interval > 0 and (age is None or age > interval):
        remote = _remote_version(url)
        if remote is None:
            if log:
                log(f"LiDAR {mapnom} {kind}: novější verzi u ČÚZK nejde ověřit, beru cache (staženo {stamp})")
        elif _remote_is_newer(remote, meta.get(f"{kind}_remote"), laz):
            if log:
                log(
                    f"LiDAR {mapnom} {kind}: ČÚZK vydal novější verzi ({remote.get('last_modified')}), "
                    f"stahuji znovu (v cache z {stamp})"
                )
            return False
        else:
            write_meta(folder, **{f"{kind}_checked_at": utcnow_iso(), f"{kind}_remote": remote})
    _drop_redundant_zip(folder, kind)
    touch_last_used(folder)
    if log:
        log(f"LiDAR cache {mapnom} {kind} (staženo {stamp})")
    return True


def _drop_redundant_zip(folder: Path, kind: str) -> None:
    """ZIP vedle rozbaleného LAZ (stažení před 3.9.0) je jen kopie – uvolní místo."""
    (folder / f"{kind}.zip").unlink(missing_ok=True)


def _download_and_extract(
    url: str,
    zpath: Path,
    laz: Path,
    label: str,
    log: callable | None,
    *,
    max_projected_s: float = DOWNLOAD_MAX_PROJECTED_S,
) -> dict | None:
    """Stáhne ZIP listu a rozbalí LAZ; useknutý / vadný soubor stáhne znovu (``DOWNLOAD_ATTEMPTS``).

    Utnuté stažení pokračuje dalším pokusem od staženého místa (Range), pomalé (``slow``) se už nezkouší.
    LAZ se rozbalí vedle a starý list v cache nahradí až po úspěchu.
    Po posledním neúspěchu FetchError (u DMP OK pak nastoupí DMP 1G)."""
    part = zpath.with_suffix(zpath.suffix + ".part")
    tmp_laz = laz.with_suffix(laz.suffix + ".new")
    resume: dict | None = None
    try:
        for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
            try:
                remote = _http_download(
                    url, zpath, resume=resume, max_projected_s=max_projected_s, keep_partial=True
                )
                _extract_laz(zpath, tmp_laz)
                tmp_laz.replace(laz)
                return remote
            except FetchError as exc:
                zpath.unlink(missing_ok=True)
                tmp_laz.unlink(missing_ok=True)
                kind = getattr(exc, "transfer_kind", None)
                resume = getattr(exc, "resume", None) if kind in ("incomplete", "interrupted") else None
                if resume is None:
                    part.unlink(missing_ok=True)
                if attempt >= DOWNLOAD_ATTEMPTS or kind == "slow":
                    raise
                wait = DOWNLOAD_RETRY_WAIT_S[min(attempt, len(DOWNLOAD_RETRY_WAIT_S)) - 1]
                if log:
                    log(f"Stažení {label} selhalo ({exc}), pokus {attempt + 1}/{DOWNLOAD_ATTEMPTS} za {wait} s …")
                time.sleep(wait)
    finally:
        part.unlink(missing_ok=True)
        tmp_laz.unlink(missing_ok=True)
    raise AssertionError("nedosažitelné")


def _extract_laz(zpath: Path, dest_laz: Path) -> None:
    try:
        _extract_laz_unchecked(zpath, dest_laz)
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        dest_laz.unlink(missing_ok=True)
        raise FetchError(f"Stažený {zpath.name} není platný ZIP ({exc})") from exc


def _extract_laz_unchecked(zpath: Path, dest_laz: Path) -> None:
    with zipfile.ZipFile(zpath) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith((".laz", ".las"))]
        if not names:
            raise FetchError(f"ZIP {zpath.name} neobsahuje LAZ/LAS")
        names.sort(key=lambda n: (0 if n.lower().endswith(".laz") else 1, len(n)))
        with zf.open(names[0]) as src, dest_laz.open("wb") as out:
            shutil.copyfileobj(src, out)
    if dest_laz.stat().st_size < 1000:
        dest_laz.unlink(missing_ok=True)
        raise FetchError(f"Rozbalený {dest_laz.name} je podezřele malý")


def _request(url: str, timeout: int) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": USER_AGENT})


def _http_json(url: str, timeout: int) -> dict:
    try:
        with urllib.request.urlopen(_request(url, timeout), timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code} při dotazu na klad SM5") from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"Síťová chyba (klad SM5): {exc.reason}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FetchError("ArcGIS vrátil neplatný JSON") from exc


# Rychlost a neúplná stažení ze zdroje se hlásí do stavu zdrojů (``source_status.report_transfer``, web „pomalé“).
SPEED_SOURCE_KEY = "lidar"
SPEED_REPORT_AFTER_S = 30.0


def _report_transfer(nbytes: int, seconds: float, failed: str | None = None) -> None:
    try:
        from app import source_status

        source_status.report_transfer(SPEED_SOURCE_KEY, nbytes, seconds, failed=failed)
    except Exception:  # jen informace pro web
        pass


def _copy_measured(
    resp,
    out,
    *,
    remaining: int | None = None,
    max_projected_s: float | None = None,
) -> tuple[int, float]:
    """Kopie těla odpovědi; po ``SPEED_REPORT_AFTER_S`` jednou nahlásí průběžnou rychlost (pomalý přenos trvá hodiny).

    Se známým zbytkem ``remaining`` po ``SLOW_CHECK_AFTER_S`` odhadne dobu do konce; delší než
    ``max_projected_s`` = chyba ``slow`` (čte se po kusech, co přijde – kapající spojení neblokuje)."""
    t0 = time.monotonic()
    got = 0
    reported = False
    read = getattr(resp, "read1", None) or resp.read
    while True:
        chunk = read(_READ_CHUNK)
        if not chunk:
            break
        out.write(chunk)
        got += len(chunk)
        elapsed = time.monotonic() - t0
        if not reported and elapsed >= SPEED_REPORT_AFTER_S:
            reported = True
            _report_transfer(got, elapsed)
        if remaining and max_projected_s and elapsed >= SLOW_CHECK_AFTER_S and got < remaining:
            rate = got / elapsed
            left_s = (remaining - got) / rate if rate > 0 else float("inf")
            if left_s > max_projected_s:
                raise _transfer_error(
                    "slow",
                    f"Zdroj stahuje pomalu ({rate / 1024:.0f} kB/s, zbývá odhadem {left_s / 60:.0f} min)",
                    got=got,
                    seconds=elapsed,
                )
    return got, time.monotonic() - t0


def _http_download(
    url: str,
    dest: Path,
    *,
    resume: dict | None = None,
    max_projected_s: float | None = None,
    keep_partial: bool = False,
) -> dict | None:
    """Stáhne soubor; vrací verzi z hlaviček odpovědi (``_version_from_headers``).

    ``keep_partial``: utnuté stažení nechá ``.part`` a chyba nese ``resume`` (úklid dělá volající);
    ``resume`` (z ``FetchError.resume``) = pokračovat v ``.part`` od staženého místa.
    Rychlost a selhání (neúplné / přerušené / pomalé stažení) jdou do stavu zdrojů pro web."""
    t0 = time.monotonic()
    try:
        version, got, seconds = _http_download_raw(
            url, dest, resume=resume, max_projected_s=max_projected_s, keep_partial=keep_partial
        )
    except FetchError as exc:
        kind = getattr(exc, "transfer_kind", None)
        if kind:  # HTTP chyby (chybějící list DMP OK = 404, výpadek 5xx) řeší sonda a source_gate
            if kind == "slow":
                _report_transfer(getattr(exc, "got", 0), getattr(exc, "seconds", 0.0))
            _report_transfer(0, time.monotonic() - t0, failed=kind)
        raise
    _report_transfer(got, seconds)
    return version


def _transfer_error(kind: str, text: str, **extra) -> FetchError:
    exc = FetchError(text)
    exc.transfer_kind = kind
    for key, value in extra.items():
        setattr(exc, key, value)
    return exc


def _content_range(headers) -> tuple[int, int] | None:
    """(začátek, celková velikost) z ``Content-Range: bytes A-B/N``; None = nečitelné."""
    raw = (headers.get("Content-Range") or "").strip() if headers is not None else ""
    if not raw.startswith("bytes ") or "/" not in raw:
        return None
    span, total = raw[6:].split("/", 1)
    start = span.split("-", 1)[0]
    if not start.isdigit() or not total.isdigit():
        return None
    return int(start), int(total)


def _http_download_raw(
    url: str,
    dest: Path,
    *,
    resume: dict | None = None,
    max_projected_s: float | None = None,
    keep_partial: bool = False,
) -> tuple[dict | None, int, float]:
    tmp = dest.with_suffix(dest.suffix + ".part")
    have = tmp.stat().st_size if resume and tmp.is_file() else 0
    req = _request(url, DOWNLOAD_TIMEOUT_S)
    if have and resume.get("last_modified"):
        # If-Range: změnil-li se soubor mezitím, server pošle celý nový (200) a začne se znovu.
        req.add_header("Range", f"bytes={have}-")
        req.add_header("If-Range", resume["last_modified"])
    else:
        have = 0
    version: dict | None = None
    got = 0
    seconds = 0.0
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_S) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise FetchError(f"Stažení selhalo HTTP {status}: {url}")
            headers = getattr(resp, "headers", None)
            version = _version_from_headers(headers) if headers is not None else None
            mode = "wb"
            if have and status == 206:
                span = _content_range(headers)
                if span is None or span[0] != have:
                    raise _transfer_error("interrupted", f"Server navázal stahování jinde ({span}): {url}")
                version = {"last_modified": resume["last_modified"], "size": span[1]}
                mode = "ab"
            expected = (version or {}).get("size")
            remaining = expected - (have if mode == "ab" else 0) if expected else None
            with tmp.open(mode) as out:
                got, seconds = _copy_measured(
                    resp, out, remaining=remaining, max_projected_s=max_projected_s
                )
    except urllib.error.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise FetchError(f"HTTP {exc.code} při stahování {url}") from exc
    except urllib.error.URLError as exc:
        tmp.unlink(missing_ok=True)
        raise _transfer_error("network", f"Síťová chyba při stahování: {exc.reason}") from exc
    except FetchError:
        tmp.unlink(missing_ok=True)
        raise
    except (http.client.HTTPException, OSError) as exc:
        # Spojení přerušené uprostřed těla (reset, timeout čtení, IncompleteRead).
        resume_next = (
            version if keep_partial and version and version.get("last_modified") and tmp.is_file() else None
        )
        if resume_next is None:
            tmp.unlink(missing_ok=True)
        raise _transfer_error(
            "interrupted", f"Stahování přerušeno ({exc!r}): {url}", resume=resume_next
        ) from exc
    expected = (version or {}).get("size")
    size = tmp.stat().st_size
    if expected and size != expected:
        # urllib při předčasném konci těla nevyhodí chybu – useknutý soubor by prošel dál.
        resume_next = version if keep_partial and size < expected and version.get("last_modified") else None
        if resume_next is None:
            tmp.unlink(missing_ok=True)
        raise _transfer_error(
            "incomplete", f"Neúplné stažení ({size} z {expected} B): {url}", resume=resume_next
        )
    tmp.replace(dest)
    if dest.stat().st_size < 1000:
        dest.unlink(missing_ok=True)
        raise _transfer_error("tiny", f"Stažený soubor je podezřele malý: {url}")
    return version, got, seconds
