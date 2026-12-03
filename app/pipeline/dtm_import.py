"""DTM kraje v pipeline: ploty z ZPS_KR (sprint) – příprava na pozadí a objekty do .omap.

1. ``start_dtm_prefetch`` (vlákno hned na začátku jobu): najde balíky pro výřez
   (``dtm_sources``), stáhne je do cache, načte ploty (``dtm_fences``), napojí je
   a uloží do ``work/dtm/fences.json``.
2. ``build_dtm_fence_parts`` (sestavení mapy): objekty ploty 518 / živý plot 416.
3. ``subtract_dtm_from_osm_fences``: OSM ploty se ořežou tam, kde už je zaměřený
   plot z DTM (ZABAGED / OSM jsou méně přesné; priorita DTM).
4. Plochy z OPL (chodníky, silnice, budovy, schodiště, parkoviště, malé stavby, zeleň) se uloží do
   ``work/dtm/*.json`` a v ``build_dtm_*_parts`` se sloučí s OSM (viz DEV.md, „DTM kraje ve sprintu“).

Chyba (výpadek DMVS, oblast bez DTM) nikdy neshodí job – jen se zaloguje a mapa
zůstane z OSM.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from app.pipeline import build_stats, dtm_fences, dtm_sidewalks, dtm_sources, zone_index
from app.pipeline.job_progress import background_task, log_issue
from app.pipeline.fetch_openzu import VECTOR_FETCH_BUFFER_M, crop_bounds_5514
from app.pipeline.geom_clip import Bounds, clip_polyline
from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline.oom_import import OomObjectPart
from app.pipeline.oom_symbol_map import symbol_index_for_code

FENCES_NAME = "fences.json"
SIDEWALKS_NAME = "sidewalks.json"
ROADS_NAME = "roads.json"
BUILDINGS_NAME = "buildings.json"
SMALL_PAVED_NAME = "small_paved.json"
STAIRS_NAME = "stairs.json"
PARKING_NAME = "parking.json"
DRIVEWAYS_NAME = "driveways.json"
GREEN_NAME = "green.json"
OTHER_COVER_NAME = "other_cover.json"
GARDEN_COVER_NAME = "garden_cover.json"
DECKS_NAME = "decks.json"
ROAD_AXES_NAME = "road_axes.json"
# OSM budova, jejíž aspoň tento podíl plochy kryjí budovy z DTM, je duplicita (DTM má přednost).
BUILDING_TWIN_SHARE = 0.5
# Budovy z DTM, jejichž hrany jsou blíž než 2 × tato hodnota (m), se sloučí do jednoho objektu.
BUILDING_FUSE_M = 0.1
# Šířka kresby OSM silnice (m) – podle symbolu: road_1 = 501.30 (2 m), ostatní 501.31 (4 m).
ROAD_CODE = "501.20"
# OSM plot do této vzdálenosti (m) od plotu z DTM se bere jako duplicitní.
OSM_DEDUP_BUFFER_M = 3.0
# Zbytek OSM plotu po ořezu kratší než toto (m) se zahodí (střepy).
OSM_MIN_REMAINDER_M = 2.0
# Les a MTBO (1:7500–1:15000): ploty kratší než tato délka (m) se nekreslí (zahradní oplocení by zahltilo mapu).
NONSPRINT_FENCE_MIN_LEN_M = 20.0
# Les a MTBO: mezera mezi okrajem symbolu cesty a čárou plotu (mm na mapě) a největší odsun plotu (mm na mapě).
NONSPRINT_PATH_GAP_MM = 0.2
NONSPRINT_AVOID_MAX_SHIFT_MM = 0.9
# MTBO: parkoviště z DTM se kreslí jen od této plochy (m²), menší jsou v 1:10000–1:15000 nečitelná.
MTBO_PARKING_MIN_M2 = 300.0
# MTBO: silnice s přilehlými chodníky jednou plochou (koridor); False = jen čáry 502.x jako dřív.
MTBO_ROAD_CORRIDOR = True
# Petr 2026-10-24: tvary chodníků podél silnice se do koridoru nepřidávají (koridor je jen silnice + parkoviště).
CORRIDOR_WITH_SIDEWALKS = False
# MTBO bere z DTM to, co je v 1:10000–1:15000 čitelné (budovy, ploty, koridor silnice, široké chodníky, velká
# parkoviště, schodiště, šířky cest): False = MTBO se kreslí z ZABAGED / OSM jako před zavedením DTM (``mtbo_dtm_off``).
MTBO_USE_DTM = True


# Les kreslí z DTM koridor silnice a velká parkoviště plochou jako MTBO (výplň 501.1 + okraj 501.2); False = jen čáry.
FOREST_DTM_AREAS = True


# Volba jobu „kreslit z OSM + ZABAGED“ (bez DTM) pro les / MTBO či sprint: data DTM v jobu zůstanou (jiná disciplína
# je může kreslit), ale po dobu sestavení té mapy je pipeline nevidí (``dtm_disabled``) – kreslí se jako bez DTM.
_DTM_OFF: ContextVar[bool] = ContextVar("podkladarna_dtm_off", default=False)
DTM_OFF_DIR = "dtm_off"  # neexistující složka místo ``dtm`` (všechny ``*_path`` pak vrací chybějící soubor)


# Plochy cest z DTM (silnice, chodníky, jejich sloučení) se v jedné mapě počítají několikrát a pro plnou i „čistou“
# mapu stejně (Barrandov sprint: ~5 min na mapu). Výsledky se pamatují pro work_dir; klíč je i otisk vstupů
# (soubory v ``dtm*/`` a ``osm_paths/``) a kontext (DTM vypnuté, ZABAGED plochy), změna = nový výpočet.
_JOB_MEMO: dict[str, tuple] = {}
_JOB_MEMO_MAX_DIRS = 4


def _inputs_stamp(work_dir: Path) -> tuple:
    out = []
    for sub in ("dtm", DTM_OFF_DIR, "osm_paths"):
        try:
            with os.scandir(work_dir / sub) as it:
                out.extend(sorted((sub, e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in it if e.is_file()))
        except OSError:
            continue
    return tuple(out)


def _module_settings() -> tuple:
    """Modulové konstanty (přepínače a prahy) ``dtm_import`` a ``dtm_sidewalks`` – testy a ladění je přepínají."""
    out = []
    for mod in (globals(), vars(dtm_sidewalks)):
        out.extend(
            (k, v)
            for k, v in mod.items()
            if k.isupper() and isinstance(v, (bool, int, float, str, tuple, frozenset))
        )
    return tuple(sorted(out, key=lambda kv: kv[0]))


def clear_job_memo() -> None:
    """Vyprázdní paměť ploch (na začátku a konci jobu)."""
    _JOB_MEMO.clear()


def _memo_arg(value):
    if hasattr(value, "wkb"):  # shapely: obsah, ne id (to se po uvolnění objektu recykluje)
        return ("geom", hashlib.blake2b(value.wkb, digest_size=16).digest())
    return value


def _job_memo(fn):
    """Výsledek ``fn(work_dir, …)`` v rámci jobu; geometrie shapely jsou neměnné, sdílení je bezpečné."""

    @functools.wraps(fn)
    def wrapper(work_dir, *args, **kwargs):
        from app.pipeline import osm_paths as op

        work_dir = Path(work_dir)
        wd = str(work_dir.resolve())
        stamp = (_inputs_stamp(work_dir), _DTM_OFF.get(), op._ZABAGED_PAVED.get(), _module_settings())
        entry = _JOB_MEMO.get(wd)
        if entry is None or entry[0] != stamp:
            if wd not in _JOB_MEMO and len(_JOB_MEMO) >= _JOB_MEMO_MAX_DIRS:
                _JOB_MEMO.clear()
            entry = (stamp, {})
            _JOB_MEMO[wd] = entry
        key = (
            fn.__name__,
            tuple(_memo_arg(a) for a in args),
            tuple(sorted((k, _memo_arg(v)) for k, v in kwargs.items())),
        )
        cache = entry[1]
        if key not in cache:
            cache[key] = fn(work_dir, *args, **kwargs)
        return cache[key]

    wrapper.uncached = fn
    return wrapper


def dtm_dir(work_dir: Path) -> Path:
    """Složka s připravenými daty DTM jobu (``dtm``), při ``dtm_disabled`` neexistující ``dtm_off``."""
    return work_dir / (DTM_OFF_DIR if _DTM_OFF.get() else "dtm")


def dtm_is_disabled() -> bool:
    return _DTM_OFF.get()


@contextmanager
def dtm_disabled(off: bool = True):
    """Po dobu bloku se DTM jobu nepoužívá (``off``); paměťové cache geometrií se vyprázdní na vstupu i výstupu."""
    if not off:
        yield
        return
    from app.pipeline import osm_paths as op

    token = _DTM_OFF.set(True)
    _MTBO_GEOMETRY_CACHE.clear()
    _JOB_MEMO.clear()
    op._PAVED_NETWORK_CACHE.clear()
    try:
        yield
    finally:
        _DTM_OFF.reset(token)
        _MTBO_GEOMETRY_CACHE.clear()
        op._PAVED_NETWORK_CACHE.clear()


def mtbo_dtm_off(preset_id: str) -> bool:
    """Je to MTBO a DTM se pro něj nepoužívá (``MTBO_USE_DTM`` = False)?"""
    return preset_id.startswith("mtbo") and not MTBO_USE_DTM
# MTBO: chodníky a zpevněné cesty z DTM mimo silnice jako plocha 501.0 (False = jen čáry z OSM jako dřív);
# jen části široké aspoň tolik mm mapy a s plochou aspoň ``MTBO_SIDEWALK_MIN_LEN_M`` × šířka. 0,5 mm jako v lese
# (``dtm_widths.WALK_AREA_MIN_MM``): užší pruh by v 1:10000 byl jen dvojitá tenká čára kolem čáry cesty (Praha 5).
# Od 3.100.0 vypnuto (Petr 2026-11-20, Harrachov): v měřítku MTBO z chodníků z DTM zbývaly cáry podél silnic a černé
# cesty na nich končily; zpevněné plochy v MTBO kreslí jen OSM (viz i ``MTBO_DTM_PARKING``).
MTBO_SIDEWALK_AREAS = False
# MTBO a les: velká parkoviště z DTM (False = parkoviště jen z OSM; Petr 2026-11-20, Harrachov).
MTBO_DTM_PARKING = False
FOREST_DTM_PARKING = False
# Bez plného převzetí (výše False) se z DTM berou jen parkoviště jednoduchého tvaru – obdélník nebo tvar mu blízký
# (typicky stání u silnice); složitý obrys s mnoha hranami ne (Petr 2026-11-20, Harrachov). False = žádná.
DTM_PARKING_SIMPLE = True
SIMPLE_AREA_MIN_M2 = 100.0  # menší stání pohltí čára silnice
SIMPLE_RECT_FILL = 0.85  # plocha / nejmenší opsaný (otočený) obdélník
SIMPLE_MAX_VERTICES = 8  # vrcholů obrysu po zjednodušení o ``SIMPLE_TOL_M``
SIMPLE_TOL_M = 0.5
# Čitelnost v měřítku: část mimo kresbu silnice musí být široká aspoň tolik mm mapy a mít plochu aspoň (tolik mm)²,
# jinak stání jen nepatrně rozšiřuje silnici a nekreslí se (Petr 2026-11-20).
SIMPLE_VISIBLE_WIDTH_MM = 0.8
SIMPLE_VISIBLE_AREA_MM = 1.0


_OSM_PAVED_COVER_KINDS = frozenset({"parking", "pedestrian_area", "platform", "playground", "pitch", "building"})


def _osm_paved_cover(work_dir: Path):
    """OSM zpevněné plochy a budovy (``osm_paths/features.geojson``) jako shapely geometrie nebo None."""
    from shapely.geometry import shape
    from shapely.ops import unary_union

    path = work_dir / "osm_paths" / "features.geojson"
    try:
        feats = json.loads(path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return None
    geoms = []
    for f in feats:
        if (f.get("properties") or {}).get("kind") not in _OSM_PAVED_COVER_KINDS:
            continue
        if (f.get("geometry") or {}).get("type") not in {"Polygon", "MultiPolygon"}:
            continue
        try:
            g = shape(f["geometry"])
        except (ValueError, TypeError, KeyError):
            continue
        if not g.is_valid:
            g = g.buffer(0)
        geoms.append(g)
    return unary_union(geoms) if geoms else None


def is_simple_area(poly) -> bool:
    """Polygon jednoduchého tvaru: bez děr, skoro vyplní opsaný obdélník a má málo vrcholů."""
    if poly.is_empty or poly.geom_type != "Polygon" or len(poly.interiors):
        return False
    rect = poly.minimum_rotated_rectangle
    if rect.area <= 0 or poly.area / rect.area < SIMPLE_RECT_FILL:
        return False
    return len(poly.simplify(SIMPLE_TOL_M).exterior.coords) - 1 <= SIMPLE_MAX_VERTICES


# Les: široké pěší plochy z DTM (``osm_paths.with_dtm_walk_areas``); False = jen z OSM (Petr 2026-11-20, Harrachov).
FOREST_DTM_WALK_AREAS = False
# Les a MTBO: chodníky z DTM mimo pás kresby silnice, které OSM nemá (Petr 2026-11-20: spojnice mezi silnicemi;
# OSM je může mít, ale nemusí). Úzký chodník = čára cesty po střední ose (``dtm_sidewalk_line_features``), široký
# (aspoň ``SIMPLE_VISIBLE_WIDTH_MM``) = pěší plocha (``osm_paths.with_dtm_walk_areas``). False = nic z toho.
DTM_SIDEWALK_LINES = True
DTM_WALK_AREAS_LEGIBLE = True
SIDEWALK_LINE_MIN_MM = 3.0  # nejkratší čára (mm mapy)
SIDEWALK_LINE_MAX_WIDTH_MM = 0.8  # širší kus je plocha, ne čára
SIDEWALK_OSM_MATCH_M = 3.0  # OSM čára cesty do tolika m od chodníku = chodník už má
SIDEWALK_BUILDING_M = 3.0  # okapový chodník kolem budovy se nebere
SIDEWALK_CONNECT_M = 6.0  # konec čáry tak blízko silnice nebo cesty se k ní dotáhne; jinak čára není spojnice
SIDEWALK_OSM_PARALLEL_M = 10.0  # čára, která z ``SIDEWALK_OSM_PARALLEL_SHARE`` vede do tolika m od OSM cesty, je táž cesta
SIDEWALK_OSM_PARALLEL_SHARE = 0.5
SIDEWALK_BUILDING_NEAR_M = 8.0  # čára, která z ``SIDEWALK_BUILDING_SHARE`` vede do tolika m od budov, obchází dům
SIDEWALK_BUILDING_SHARE = 0.6
SIDEWALK_NATURE_SHARE = 0.5  # v zástavbě: čára z takového podílu v přírodním krytu OSM je polní / lesní cesta
# Zástavba = čára aspoň z ``SIDEWALK_BUILT_SHARE`` do ``SIDEWALK_BUILT_M`` od budov. Mimo ni vede DTM jako chodník i lesní
# cesty (Barrandov, Klukovice); Petr 2026-11-20 je chce také, jen s širším dedupem: OSM cesta tam bývá posunutá o desítky m.
SIDEWALK_BUILT_M = 50.0
SIDEWALK_BUILT_SHARE = 0.5
SIDEWALK_NATURE_OSM_PARALLEL_M = 20.0


def _sidewalk_near_road_zone(work_dir: Path, preset_id: str, scale: int):
    """Pás, kde chodník z DTM patří k silnici (plocha silnic z DTM + ``CORRIDOR_NEAR_M``, osy silnic v kresbě
    + ``CORRIDOR_NEAR_M``), a osy silnic (shapely, None)."""
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    roads = road_geometry(work_dir, "mixed")
    axes = _corridor_road_axes(work_dir)
    parts = []
    if roads is not None and not roads.is_empty:
        parts.append(roads.buffer(dtm_sidewalks.CORRIDOR_NEAR_M))
    if axes is not None and not axes.is_empty:
        parts.append(axes.buffer(corridor_min_drawn_m(preset_id, scale) / 2.0 + dtm_sidewalks.CORRIDOR_NEAR_M))
    return (unary_union(parts) if parts else None), axes


def _dtm_sidewalks_without_osm(work_dir: Path, preset_id: str, scale: int):
    """Chodníky z DTM mimo pás silnic, bez míst, kde vede OSM cesta, OSM zpevněných ploch a okolí budov (shapely)
    + ``(pás silnic, osy silnic, OSM čáry cest)``; None bez chodníků."""
    from shapely.geometry import LineString, Polygon
    from shapely.ops import unary_union

    from app.pipeline import osm_paths as op

    polys = []
    for p in _load_sidewalk_polygons(work_dir):
        if len(p[0]) >= 3:
            g = Polygon(p[0], [r for r in p[1:] if len(r) >= 3])
            polys.append(g if g.is_valid else g.buffer(0))
    if not polys:
        return None
    geom = unary_union(polys)
    near, axes = _sidewalk_near_road_zone(work_dir, preset_id, scale)
    if near is not None:
        geom = geom.difference(near)
    osm_lines = [
        LineString(f["geometry"]["coordinates"])
        for f in op._paths_features_for_network(work_dir)
        if (f.get("geometry") or {}).get("type") == "LineString"
        and len(f["geometry"].get("coordinates") or []) >= 2
        and not op.path_draw_highway(str((f.get("properties") or {}).get("highway") or "")).startswith("road_")
    ]
    osm = unary_union(osm_lines) if osm_lines else None
    if osm is not None:
        geom = geom.difference(osm.buffer(SIDEWALK_OSM_MATCH_M))
    cover = _osm_paved_cover(work_dir)
    if cover is not None:
        geom = geom.difference(cover)
    bz = _buildings_zone(work_dir, tol_m=SIDEWALK_BUILDING_M)
    if bz is not None:
        geom = geom.difference(bz)
    geom = geom.buffer(-0.5, join_style=2).buffer(0.5, join_style=2)  # bez proužků a vlásečnic
    return (None if geom.is_empty else geom), (near, axes, osm)


def dtm_sidewalk_line_features(work_dir: Path, preset_id: str, scale: int) -> list[dict]:
    """Les a MTBO: úzké chodníky z DTM, které OSM nemá, jako čáry ``sidewalk`` (zdroj ``dtm``) po střední ose.

    Jen spojnice: oba konce do ``SIDEWALK_CONNECT_M`` od pásu silnice nebo OSM cesty (dotáhnou se k ose), délka
    aspoň ``SIDEWALK_LINE_MIN_MM`` mm mapy. Chodník podél silnice odpadne v pásu silnic a pak i dedupem chodníků.
    """
    if not DTM_SIDEWALK_LINES or preset_id.startswith("sprint") or mtbo_dtm_off(preset_id):
        return []
    if not sidewalks_path(work_dir).is_file():
        return []
    return [dict(f) for f in _dtm_sidewalk_lines_memo(work_dir, preset_id, scale)]


@_job_memo
def _dtm_sidewalk_lines_memo(work_dir: Path, preset_id: str, scale: int):
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points

    from app.pipeline import dtm_sidewalks

    res = _dtm_sidewalks_without_osm(work_dir, preset_id, scale)
    if res is None or res[0] is None:
        return []
    geom, (near, axes, osm) = res
    min_len = SIDEWALK_LINE_MIN_MM * scale / 1000.0
    max_w = SIDEWALK_LINE_MAX_WIDTH_MM * scale / 1000.0
    axis_reach = corridor_min_drawn_m(preset_id, scale) / 2.0 + dtm_sidewalks.CORRIDOR_NEAR_M + SIDEWALK_CONNECT_M
    cover_polys, _lines = _nature_inputs(work_dir)
    nature = None
    if cover_polys:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        nature = unary_union([Polygon(p[0], [r for r in p[1:] if len(r) >= 3]).buffer(0) for p in cover_polys if len(p[0]) >= 3])
    osm_band = osm.buffer(SIDEWALK_OSM_PARALLEL_M) if osm is not None else None
    osm_band_nature = osm.buffer(SIDEWALK_NATURE_OSM_PARALLEL_M) if osm is not None else None
    near_band = near.buffer(SIDEWALK_CONNECT_M) if near is not None else None
    bnear = _buildings_zone(work_dir, tol_m=SIDEWALK_BUILDING_NEAR_M)
    built = _buildings_zone(work_dir, tol_m=SIDEWALK_BUILT_M)
    out = []
    for g in getattr(geom, "geoms", [geom]):
        if g.geom_type != "Polygon" or g.area < min_len:
            continue
        center = dtm_sidewalks.polygon_centerline(g, 0.5)
        if not center or len(center) < 2:
            continue
        line = LineString(center).simplify(0.3)
        if line.length < min_len or g.area / line.length > max_w:
            continue
        if near_band is not None and line.intersection(near_band).length >= SIDEWALK_OSM_PARALLEL_SHARE * line.length:
            continue  # vede podél silnice (chodník u ulice), ne spojnice
        in_town = built is not None and line.intersection(built).length >= SIDEWALK_BUILT_SHARE * line.length
        band = osm_band if in_town else osm_band_nature
        if band is not None and line.intersection(band).length >= SIDEWALK_OSM_PARALLEL_SHARE * line.length:
            continue  # souběžně s OSM cestou (posunutá táž cesta)
        if in_town and nature is not None and line.intersection(nature).length >= SIDEWALK_NATURE_SHARE * line.length:
            continue
        if bnear is not None and line.intersection(bnear).length >= SIDEWALK_BUILDING_SHARE * line.length:
            continue  # chodník kolem domu
        coords = [tuple(c[:2]) for c in line.coords]
        ok = True
        for end in (0, -1):
            pt = Point(coords[end])
            best = None
            if near is not None and axes is not None and near.distance(pt) <= SIDEWALK_CONNECT_M and axes.distance(pt) <= axis_reach:
                best = nearest_points(pt, axes)[1]  # k ose silnice (čára přes chodník u silnice)
            elif osm is not None and osm.distance(pt) <= SIDEWALK_CONNECT_M:
                best = nearest_points(pt, osm)[1]
            if best is None:
                ok = False
                break
            if end == 0:
                coords.insert(0, (best.x, best.y))
            else:
                coords.append((best.x, best.y))
        if not ok:
            continue
        out.append(
            {
                "type": "Feature",
                "properties": {"source": "dtm", "highway": "sidewalk", "dtm_sidewalk_line": True},
                "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in coords]},
            }
        )
    return out


def dtm_walk_area_legible_geometry(work_dir: Path, preset_id: str, scale: int):
    """Les a MTBO: široké chodníky z DTM, které OSM nemá, mimo pás silnic – jen části široké aspoň
    ``SIMPLE_VISIBLE_WIDTH_MM`` mm mapy s plochou aspoň (``SIMPLE_VISIBLE_AREA_MM``)² (shapely) nebo None."""
    if not DTM_WALK_AREAS_LEGIBLE or preset_id.startswith("sprint") or mtbo_dtm_off(preset_id):
        return None
    if not sidewalks_path(work_dir).is_file():
        return None
    return _dtm_walk_area_legible_memo(work_dir, preset_id, scale)


@_job_memo
def _dtm_walk_area_legible_memo(work_dir: Path, preset_id: str, scale: int):
    res = _dtm_sidewalks_without_osm(work_dir, preset_id, scale)
    if res is None or res[0] is None:
        return None
    w = SIMPLE_VISIBLE_WIDTH_MM * scale / 1000.0
    a = (SIMPLE_VISIBLE_AREA_MM * scale / 1000.0) ** 2
    wide = res[0].buffer(-w / 2.0, join_style=2).buffer(w / 2.0, join_style=2)
    # jen jednoduchý tvar jako u parkovišť (Petr 2026-11-20: složité polygony nechceme)
    built = _buildings_zone(work_dir, tol_m=SIDEWALK_BUILT_M)  # plochy jen v zástavbě
    polys = [
        g
        for g in getattr(wide, "geoms", [wide])
        if g.geom_type == "Polygon" and g.area >= a and is_simple_area(g) and built is not None and g.intersects(built)
    ]
    if not polys:
        return None
    from shapely.ops import unary_union

    return _generalized(unary_union(polys), work_dir, scale)


MTBO_SIDEWALK_MIN_WIDTH_MM = 0.5
MTBO_SIDEWALK_MIN_LEN_M = 15.0


# Některé obce mají v ZPS_OPL neúplné plochy (Jihlava: 932 budov proti 11 661 bodům budov v ZPS_KR; Telč a Praha
# odpovídají zhruba 1:1). Plochy z OPL takové obce se do ploch DTM neberou, kreslí je OSM.
OPL_COMPLETE_MIN_SHARE = 0.5
OPL_COMPLETE_MIN_POINTS = 50


def incomplete_opl_units(packages, files, log=None) -> set[tuple[str, int]]:
    """Jednotky (druh, kód), jejichž ZPS_OPL má méně než ``OPL_COMPLETE_MIN_SHARE`` budov proti bodům budov v ZPS_KR."""
    by_unit: dict[tuple[str, int], dict[str, object]] = {}
    for pkg in packages:
        by_unit.setdefault((pkg.unit_kind, pkg.unit_code), {})[pkg.set_name] = files[pkg.filename]
    out: set[tuple[str, int]] = set()
    for unit, sets in by_unit.items():
        opl_file, kr_file = sets.get(dtm_sources.SET_OPL), sets.get(dtm_sources.SET_KR)
        if opl_file is None or kr_file is None:
            continue
        try:
            polygons = len(dtm_sidewalks.load_building_polygons(opl_file))
            points = dtm_fences.load_building_points_count(kr_file)
        except Exception as exc:  # úplnost je jen heuristika, při chybě plochy ponecháme
            if log:
                log(f"DTM: úplnost ploch obce {unit[1]} nelze ověřit ({type(exc).__name__}: {exc})")
            continue
        if points >= OPL_COMPLETE_MIN_POINTS and polygons / points < OPL_COMPLETE_MIN_SHARE:
            out.add(unit)
            if log:
                log(f"DTM: plochy obce {unit[1]} neúplné (budovy {polygons} / {points} bodů), plochy kreslí OSM")
    return out


def fences_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / FENCES_NAME


class DtmPrefetch:
    """Příprava dat DTM na pozadí; ``result()`` počká a vrátí cestu k ``fences.json`` (nebo None)."""

    def __init__(self, future: Future, executor: ThreadPoolExecutor) -> None:
        self.future = future
        self._executor = executor
        self._failed = threading.Event()  # příprava skončila výjimkou (nastaví ``start_dtm_prefetch``)

    @property
    def failed(self) -> bool:
        return self._failed.is_set()

    def result(self) -> Path | None:
        try:
            return self.future.result()
        finally:
            self._executor.shutdown(wait=False)


def prepare_dtm_fences(
    work_dir: Path,
    bbox_wgs84: tuple[float, float, float, float],
    *,
    log=None,
    force: bool = False,
) -> Path | None:
    """Ploty z DTM pro výřez → ``work_dir/dtm/fences.json``; None, když data nejsou."""
    west, south, east, north = bbox_wgs84
    units: list = []
    packages = dtm_sources.find_packages_for_bbox(
        bbox_wgs84, sets=(dtm_sources.SET_KR, dtm_sources.SET_OPL, dtm_sources.SET_DI), force=force, log=log, units_out=units
    )
    # Sada DI (osy komunikací) je jen doplněk pro potvrzení ZABAGED Silnice neevidovaná; mimo hlavní seznam balíků.
    di_packages = [p for p in packages if p.set_name == dtm_sources.SET_DI]
    packages = [p for p in packages if p.set_name != dtm_sources.SET_DI]
    if not packages:
        if log:
            log("DTM: pro výřez nejsou datové sady (ploty zůstanou z OSM)")
        return None
    bounds = crop_bounds_5514(west, south, east, north, buffer_m=VECTOR_FETCH_BUFFER_M)
    # Stažení více balíků souběžně (I/O); parsování a cache JSON pak postupně.
    build_stats.note_background(
        "dtm",
        packages=len(packages),
        regions=sorted({p.kraj for p in packages}),
        date=max(p.date for p in packages),
    )
    files = dtm_sources.download_packages(packages, log=log)
    kr_packages = [p for p in packages if p.set_name == dtm_sources.SET_KR]
    if not kr_packages:
        return None
    all_fences: list[dtm_fences.Fence] = []
    for pkg in kr_packages:
        all_fences.extend(
            dtm_fences.fences_in_bounds(dtm_fences.load_fences(files[pkg.filename]), bounds)
        )
    oriented = False
    dubious = 0
    dubious_lines: list[dict] = []
    areas: dict[str, list] = {"olive": [], "public": [], "building": [], "open": []}
    try:
        for pkg in (p for p in packages if p.set_name == dtm_sources.SET_OPL):
            part = dtm_fences.load_orientation_areas(files[pkg.filename])
            for key in areas:
                areas[key].extend(part.get(key, []))
    except Exception as exc:  # plochy jsou jen doplněk, ploty se kreslí i bez nich
        if log:
            log(f"DTM: plochy z OPL nelze načíst ({type(exc).__name__}: {exc})")
    if areas["olive"] or areas["building"]:
        # Podezřelé „ploty“ (stará migrace s neznámým původem, jen hranice jiného objektu).
        construction: list[list[tuple[float, float]]] = []
        try:
            for pkg in kr_packages:
                construction.extend(dtm_fences.load_construction_borders(files[pkg.filename]))
        except Exception as exc:  # hranice staveb jsou doplněk, filtr funguje i bez nich
            if log:
                log(f"DTM: hranice staveb z KR nelze načíst ({type(exc).__name__}: {exc})")
        all_fences, removed = dtm_fences.filter_dubious_fences(all_fences, areas, construction=construction)
        dubious = len(removed)
        # Vynechané úseky se uloží; při kreslení se vrátí ty, které leží na hraně kreslené olivy (ZABAGED / OSM).
        dubious_lines = [{"code": f.code, "coords": [list(p) for p in f.coords]} for f in removed if f.level >= 0]
        if removed and log:
            ids = ", ".join(f.oid for f in removed[:3] if f.oid)
            log(f"DTM ploty: vynecháno {dubious} podezřelých úseků (neznámý původ, bez soukromé hranice; např. {ids})")
    merged = dtm_fences.merged_fences(all_fences)
    inner_dropped = 0
    try:
        merged, inner_dropped = dtm_fences.drop_fences_inside_enclosures(merged)
        if inner_dropped and log:
            log(f"DTM ploty: zahozeno {inner_dropped} plotů uvnitř většího oplocení")
    except Exception as exc:  # filtr je doplněk, ploty se kreslí i bez něj
        if log:
            log(f"DTM: filtr plotů uvnitř oplocení přeskočen ({type(exc).__name__}: {exc})")
    fill_rings: list[list[tuple[float, float]]] = []
    try:
        fill_rings = dtm_fences.private_enclosure_rings(merged, areas)
        if log:
            log(f"DTM ploty: {len(fill_rings)} oplocení k vyplnění olivou")
    except Exception as exc:  # výplň olivou je doplněk
        if log:
            log(f"DTM: výplň oplocení přeskočena ({type(exc).__name__}: {exc})")
    try:
        # bez ploch se otočí jen uzavřené ploty (čárky dovnitř)
        merged = dtm_fences.orient_fences(merged, areas, bounds=bounds, setback_m=dtm_fences.FENCE_SETBACK_M)
        oriented = bool(areas["olive"] or areas["public"])
    except Exception as exc:  # orientace je jen kosmetika
        if log:
            log(f"DTM: orientace plotů přeskočena ({type(exc).__name__}: {exc})")
    incomplete: set[tuple[str, int]] = set()
    try:
        incomplete = incomplete_opl_units(packages, files, log)
    except Exception as exc:  # kontrola úplnosti je doplněk, plochy se pak berou ze všech OPL
        if log:
            log(f"DTM: kontrola úplnosti ploch přeskočena ({type(exc).__name__}: {exc})")
    # Plochy pro budovy, chodníky, silnice atd. jen z úplných OPL; ploty a orientace výše berou všechny.
    area_opl_files = [
        files[p.filename]
        for p in packages
        if p.set_name == dtm_sources.SET_OPL and (p.unit_kind, p.unit_code) not in incomplete
    ]
    try:
        _write_decks(work_dir, area_opl_files, bounds, log)
    except Exception as exc:  # mosty z DTM jsou doplněk, kreslí se i z OSM
        if log:
            log(f"DTM: mosty přeskočeny ({type(exc).__name__}: {exc})")
    try:
        _write_road_axes(work_dir, di_packages, bounds, log)
    except Exception as exc:  # osy komunikací jsou doplněk, job nesmí spadnout
        if log:
            log(f"DTM: osy komunikací (DI) přeskočeny ({type(exc).__name__}: {exc})")
    try:
        _write_sidewalks(work_dir, area_opl_files, bounds, log)
    except Exception as exc:  # chodníky z DTM jsou doplněk, kreslí se i z OSM
        if log:
            log(f"DTM: chodníky přeskočeny ({type(exc).__name__}: {exc})")
    dest = fences_path(work_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        json.dumps(
            {
                "packages": [p.filename for p in packages],
                "source_pieces": len(all_fences),
                "oriented": oriented,
                "dubious_removed": dubious,
                "dubious": dubious_lines,
                "inner_removed": inner_dropped,
                "incomplete_opl": sorted(f"{kind}_{code}" for kind, code in incomplete),
                "units": _summary_units(units, packages),
                "opl_files": [str(files[p.filename]) for p in packages if p.set_name == dtm_sources.SET_OPL],
                "fences": [{"code": code, "coords": [list(p) for p in line]} for code, line in merged],
                "fills": [[list(p) for p in ring] for ring in fill_rings],
            }
        ),
        encoding="utf-8",
    )
    if log:
        log(f"DTM ploty: {len(all_fences)} úseků → {len(merged)} napojených čar ({len(packages)} balíků)")
    return dest


def _summary_units(units: list, packages: list) -> list[dict]:
    """Jednotky výřezu pro souhrn DTM; když jsou balíky po MOMC, obce (OBEC) se vynechají."""
    have = {(p.unit_kind, p.unit_code) for p in packages}
    have_momc = any(kind == "MOMC" for kind, _code in have)
    return [
        {"kind": u.kind, "code": u.code, "name": u.name, "has_data": (u.kind, u.code) in have}
        for u in units
        if not (u.kind == "OBEC" and have_momc)
    ]


def sidewalks_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / SIDEWALKS_NAME


def roads_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / ROADS_NAME


def road_axes_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / ROAD_AXES_NAME


def load_road_axes(di_zip) -> list[dict]:
    """Osy pozemních komunikací (``OsaPozemniKomunikace``) z balíku DI: ``[{"id", "oznaceni", "kategorie", "coords"}, …]``."""
    from app.pipeline.jvf_reader import iter_records

    out = []
    for rec in iter_records(di_zip, {"OsaPozemniKomunikace"}):
        if rec.geom_type != "LineString" or len(rec.coords) < 2:
            continue
        out.append(
            {
                "id": rec.attrs.get("ID", ""),
                "oznaceni": rec.attrs.get("OznaceniKomunikace", ""),
                "kategorie": rec.attrs.get("KategoriePozemniKomunikace", ""),
                "coords": [(float(c[0]), float(c[1])) for c in rec.coords],
            }
        )
    return out


def _write_road_axes(work_dir: Path, di_packages: list, bounds: Bounds, log=None) -> None:
    """Osy pozemních komunikací z DI zasahující do výřezu → ``dtm/road_axes.json``; selhání stažení jen do logu."""
    dest = road_axes_path(work_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    if not di_packages:
        return
    try:
        files = dtm_sources.download_packages(di_packages, log=log)
    except Exception as exc:  # DI je doplněk; ZABAGED Silnice neevidovaná se pak potvrdí plochou / ortofotem
        if log:
            log(f"DTM: balík DI (osy komunikací) se nepodařilo stáhnout ({type(exc).__name__}: {exc})")
        return
    xmin, ymin, xmax, ymax = bounds
    lines: list[list[tuple[float, float]]] = []
    ids: list[str] = []
    for pkg in di_packages:
        for ax in load_road_axes(files[pkg.filename]):
            xs = [p[0] for p in ax["coords"]]
            ys = [p[1] for p in ax["coords"]]
            if max(xs) < xmin or min(xs) > xmax or max(ys) < ymin or min(ys) > ymax:
                continue
            lines.append(ax["coords"])
            ids.append(ax["id"])
    if not lines:
        return
    dest.write_text(json.dumps({"lines": [[list(p) for p in line] for line in lines], "ids": ids}), encoding="utf-8")
    if log:
        log(f"DTM osy komunikací (DI): {len(lines)} os")


def decks_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / DECKS_NAME


def _write_decks(work_dir: Path, opl_files: list, bounds: Bounds, log=None) -> None:
    """Plochy mostů (úroveň ≥ 1) zasahující do výřezu → ``dtm/decks.json``."""
    from app.pipeline import dtm_bridges

    xmin, ymin, xmax, ymax = bounds
    decks = []
    for name in opl_files:
        for d in dtm_bridges.load_deck_polygons(name):
            xs = [p[0] for p in d["p"][0]]
            ys = [p[1] for p in d["p"][0]]
            if max(xs) < xmin or min(xs) > xmax or max(ys) < ymin or min(ys) > ymax:
                continue
            decks.append(d)
    dest = decks_path(work_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not decks:
        dest.unlink(missing_ok=True)
        return
    dest.write_text(
        json.dumps({"decks": [{"l": d["l"], "t": d["t"], "p": [[list(p) for p in ring] for ring in d["p"]]} for d in decks]}),
        encoding="utf-8",
    )
    if log:
        log(f"DTM mosty: {len(decks)} ploch (úrovně {sorted({d['l'] for d in decks})})")


def dtm_owns_decks(work_dir: Path) -> bool:
    """Má výřez mosty / více úrovní z DTM? Pak je kreslí ``build_dtm_bridge_parts`` (sprint)."""
    return decks_path(work_dir).is_file()


def _dtm_deck_list(work_dir: Path) -> list[dict]:
    try:
        data = json.loads(decks_path(work_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [{"l": d["l"], "t": d["t"], "p": [[(x, y) for x, y in ring] for ring in d["p"]]} for d in data.get("decks") or []]


@_job_memo
def dtm_deck_levels(work_dir: Path):
    """``{úroveň: {"light", "heavy", "all"}}`` (shapely) jen z ``decks.json`` (DTM); prázdný dict bez mostů."""
    from app.pipeline import dtm_bridges

    return dtm_bridges.level_decks(_dtm_deck_list(work_dir))


@_job_memo
def deck_levels(work_dir: Path):
    """Jako ``dtm_deck_levels`` + mostovky OSM lávek křížících cestu, které DTM nemá (``osm_bridge_decks``)."""
    from app.pipeline import dtm_bridges, osm_bridge_decks

    return dtm_bridges.level_decks(_dtm_deck_list(work_dir) + list(osm_bridge_decks.osm_decks(work_dir)))


def deck_footprint_geometry(work_dir: Path):
    """Sjednocený půdorys mostů z DTM a OSM lávek (shapely) nebo None."""
    from app.pipeline import dtm_bridges

    return dtm_bridges.footprint(deck_levels(work_dir))


def _minus_decks(geom, work_dir: Path):
    """Plocha ``geom`` bez půdorysu mostů (spodní úroveň pod mostem)."""
    if geom is None or geom.is_empty:
        return geom
    foot = deck_footprint_geometry(work_dir)
    if foot is None or foot.is_empty:
        return geom
    cut = geom.difference(foot)
    return None if cut.is_empty else cut


def buildings_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / BUILDINGS_NAME


def small_paved_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / SMALL_PAVED_NAME


def stairs_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / STAIRS_NAME


def parking_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / PARKING_NAME


def driveways_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / DRIVEWAYS_NAME


def green_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / GREEN_NAME


def other_cover_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / OTHER_COVER_NAME


def garden_cover_path(work_dir: Path) -> Path:
    return dtm_dir(work_dir) / GARDEN_COVER_NAME


def dtm_owns_stairs(work_dir: Path) -> bool:
    """Má výřez schodiště z DTM? Pak se OSM čáry schodů ořežou na ně (DTM má přednost)."""
    return stairs_path(work_dir).is_file()


def stairs_zone_geometry(work_dir: Path):
    """Schodiště z DTM rozšířená o ``STAIRS_ZONE_M`` (shapely) nebo None."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    geoms = []
    for poly in _load_polygons_file(stairs_path(work_dir)):
        try:
            g = Polygon(poly[0], poly[1:])
            geoms.append(g if g.is_valid else g.buffer(0))
        except (ValueError, IndexError):
            continue
    geoms = [g for g in geoms if not g.is_empty]
    return unary_union(geoms).buffer(dtm_sidewalks.STAIRS_ZONE_M) if geoms else None


def short_stairs_with_osm_steps(work_dir: Path, preset_id: str, path_source: str = "mixed"):
    """Les a MTBO: krátká schodiště z DTM (pod ``STAIRS_AS_PATH_MAX_M``, kreslila by se jako pěšina), kterými vede OSM
    čára schodů (shapely) nebo None. Schody tu kreslí celé OSM: DTM dílek jako pěšina + zbytek OSM schodů vedle něj
    byly dvě překrývající se čáry a zub (zastávka na Lamačově, Petr Retest 6, 2026-10-28)."""
    if preset_id.startswith("sprint"):
        return None
    from shapely.geometry import LineString, Polygon
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    steps = []
    for feat in _path_features(work_dir, path_source):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "LineString" and len(coords) >= 2 and is_surface_steps(str((feat.get("properties") or {}).get("highway") or "")):
            steps.append(LineString(coords))
    if not steps:
        return None
    steps_zone = unary_union(steps).buffer(dtm_sidewalks.STAIRS_OSM_STEPS_NEAR_M)
    short = []
    for poly in _load_polygons_file(stairs_path(work_dir)):
        try:
            g = Polygon(poly[0], poly[1:])
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, IndexError):
            continue
        if not g.is_empty and dtm_sidewalks._long_side(g) < dtm_sidewalks.STAIRS_AS_PATH_MAX_M and g.intersects(steps_zone):
            short.append(g)
    return unary_union(short) if short else None


def is_surface_steps(highway: str) -> bool:
    """Schody na povrchu (ne lávka, tunel)."""
    from app.pipeline import osm_paths as op

    return (
        op.path_draw_highway(highway) == "steps"
        and not op.is_bridge_highway(highway)
        and not op.is_tunnel_highway(highway)
    )


def build_dtm_stairs_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Schodiště z DTM jako čáry (jedna čára na schodiště; sprint 532.7, les 532, MTBO 843).

    Čára vede středem schodiště ve směru nejbližší cesty (OSM schody, pak ostatní cesty), takže
    navazuje na cestu. OSM čáry schodů se uvnitř schodišť z DTM nekreslí (viz ``build_osm_path_parts``).
    Les a MTBO: krátké schody (~jeden dílek, pod ``STAIRS_AS_PATH_MAX_M``) jako pěšina, ne schodiště.
    """
    from shapely.geometry import LineString, Polygon

    from app.pipeline import dtm_sidewalks
    from app.pipeline.osm_paths import _path_object, osm_steps_draw_code, polyline_length

    if mtbo_dtm_off(preset_id) or not dtm_owns_stairs(work_dir):
        return []

    sprint = preset_id.startswith("sprint")
    # Les a MTBO bez drobných schodišť; symbol (schody vs pěšina) podle délky osy.
    min_len = dtm_sidewalks.STAIRS_MIN_LEN_M if sprint else dtm_sidewalks.STAIRS_MIN_LEN_NONSPRINT_M
    deck_clear = None
    foot = deck_footprint_geometry(work_dir) if sprint else None
    if foot is not None and not foot.is_empty:
        deck_clear = foot.buffer(dtm_sidewalks.STAIRS_DECK_CLEAR_M)
    complex_polys = []
    steps_refs, path_refs = [], []
    for feat in _path_features(work_dir, path_source):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        if is_surface_steps(hw):
            steps_refs.append(LineString(coords))
        elif not is_surface_road(hw):
            path_refs.append(LineString(coords))
    ref_lines = [steps_refs, path_refs]
    symbol_cache: dict[str, int | None] = {}
    objects_by_code: dict[str, list[str]] = {}
    osm_short = short_stairs_with_osm_steps(work_dir, preset_id, path_source)
    for poly in _load_polygons_file(stairs_path(work_dir)):
        try:
            g = Polygon(poly[0], poly[1:])
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, IndexError):
            continue
        if g.is_empty:
            continue
        if osm_short is not None and osm_short.intersects(g) and osm_short.intersection(g).area >= 0.9 * g.area:
            continue  # krátké schodiště s OSM schody: kreslí je OSM celé
        if dtm_sidewalks.is_complex_stairs(poly, foot):
            if g.area >= dtm_sidewalks.STAIRS_COMPLEX_MIN_AREA_M2:
                complex_polys.append(g)  # více ramen / u mostu: čáru nelze spolehlivě odvodit, plocha pro mapaře
            continue  # střepy do 4 m² se nekreslí
        axis = dtm_sidewalks.stairs_axis(poly, ref_lines)
        if axis is None or LineString(axis).length < min_len:
            continue
        # schodiště pod mostem (spodní úroveň) se pod mostem nekreslí; s odstupem od hrany mostu
        axes = dtm_sidewalks.clip_outside(axis, deck_clear, min_len) if deck_clear is not None else [axis]
        for ax in axes:
            for piece in clip_polyline(ax, clip_bounds) if clip_bounds else [ax]:
                code = osm_steps_draw_code(preset_id, polyline_length(piece))
                if code not in symbol_cache:
                    symbol_cache[code] = symbol_index_for_code(preset_id, scale, code)
                idx = symbol_cache[code]
                if idx is None:
                    continue
                mapped = [
                    projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                    for x, y in piece
                ]
                obj = _path_object(idx, mapped)
                if obj:
                    objects_by_code.setdefault(code, []).append(obj)
    parts: list[OomObjectPart] = []
    for code, objects in objects_by_code.items():
        if code in {"532", "532.7", "843"}:
            name = f"DTM – schodiště ({code})"
        else:
            name = f"DTM – krátké schodiště jako pěšina ({code})"
        parts.append(OomObjectPart(name=name, objects_xml="\n".join(objects), count=len(objects)))
    if complex_polys and sprint:
        from shapely.ops import unary_union

        parts.extend(
            _geometry_part(
                unary_union(complex_polys),
                name="DTM – složitá schodiště (plocha 501.0, schody doplnit ručně)",
                code="501.0",
                preset_id=preset_id,
                scale=scale,
                ref_x=ref_x,
                ref_y=ref_y,
                grivation_deg=grivation_deg,
                clip_bounds=clip_bounds,
            )
        )
    return parts


def _write_sidewalks(work_dir: Path, opl_files: list, bounds: Bounds, log=None) -> None:
    """Plochy chodníků a silnic z DTM (úroveň 0) zasahující do výřezu → ``dtm/sidewalks.json``, ``dtm/roads.json``."""
    from app.pipeline import dtm_sidewalks

    for dest, loader, label in (
        (sidewalks_path(work_dir), dtm_sidewalks.load_sidewalk_polygons, "chodníky"),
        (roads_path(work_dir), dtm_sidewalks.load_road_polygons, "silnice"),
        (buildings_path(work_dir), dtm_sidewalks.load_building_polygons, "budovy"),
        (small_paved_path(work_dir), dtm_sidewalks.load_small_paved_polygons, "malé zpevněné stavby"),
        (stairs_path(work_dir), dtm_sidewalks.load_stairs_polygons, "schodiště"),
        (parking_path(work_dir), dtm_sidewalks.load_parking_polygons, "parkoviště"),
        (driveways_path(work_dir), dtm_sidewalks.load_driveway_polygons, "nájezdy"),
        (green_path(work_dir), dtm_sidewalks.load_green_polygons, "udržovaná zeleň"),
        (other_cover_path(work_dir), dtm_sidewalks.load_other_cover_polygons, "jiný kryt (les, pole, louka)"),
        (garden_cover_path(work_dir), dtm_sidewalks.load_garden_cover_polygons, "zahrady a sady"),
    ):
        xmin, ymin, xmax, ymax = bounds
        polys = []
        for name in opl_files:
            for poly in loader(name):
                xs = [p[0] for p in poly[0]]
                ys = [p[1] for p in poly[0]]
                if max(xs) < xmin or min(xs) > xmax or max(ys) < ymin or min(ys) > ymax:
                    continue
                polys.append(poly)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not polys:
            dest.unlink(missing_ok=True)
            continue
        dest.write_text(
            json.dumps({"polygons": [[[list(p) for p in ring] for ring in poly] for poly in polys]}),
            encoding="utf-8",
        )
        if log:
            log(f"DTM {label}: {len(polys)} ploch")


def _load_polygons_file(path: Path) -> list[list[list[tuple[float, float]]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [[[(float(x), float(y)) for x, y in ring] for ring in poly] for poly in data.get("polygons") or []]


def _load_sidewalk_polygons(work_dir: Path) -> list[list[list[tuple[float, float]]]]:
    """Chodníky z DTM bez ploch v přírodě (``dtm_sidewalks.drop_nature_sidewalks``); vlastní kopie seznamů."""
    return [[list(r) for r in p] for p in _surface_sidewalks_memo(work_dir)]


@_job_memo
def _surface_sidewalks_memo(work_dir: Path):
    import logging

    from app.pipeline import dtm_sidewalks

    polys = _load_polygons_file(sidewalks_path(work_dir))
    if not polys or not dtm_sidewalks.NATURE_SIDEWALKS:
        return tuple(tuple(tuple(r) for r in p) for p in polys)
    cover, lines = _nature_inputs(work_dir)
    polys, dropped = dtm_sidewalks.drop_nature_sidewalks(polys, cover, lines)
    if dropped:
        logging.getLogger(__name__).info(
            "DTM: %s ploch chodníků v přírodě (nezpevněná cesta / louka podle OSM) se nebere jako zpevněná plocha",
            len(dropped),
        )
    return tuple(tuple(tuple(r) for r in p) for p in polys)


def _nature_inputs(work_dir: Path):
    """Přírodní kryt OSM ``[[obrys, díra, …], …]`` a OSM čáry ``[(souřadnice, povrch, silnice), …]`` z přípravy OSM.

    Starší joby soubory nemají – pak se nic nevyřazuje.
    """
    from app.pipeline import osm_paths as op

    def _features(name: str) -> list[dict]:
        try:
            return json.loads((work_dir / "osm_paths" / name).read_text(encoding="utf-8")).get("features") or []
        except (OSError, ValueError):
            return []

    cover = []
    for f in _features(op.NATURAL_COVER_NAME):
        geom = f.get("geometry") or {}
        if geom.get("type") == "Polygon" and geom.get("coordinates"):
            cover.append([[(float(x), float(y)) for x, y in ring] for ring in geom["coordinates"]])
    lines = []
    for f in _features(op.PATH_SURFACES_NAME):
        geom = f.get("geometry") or {}
        props = f.get("properties") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "LineString" and len(coords) >= 2:
            lines.append(([(float(x), float(y)) for x, y in coords], str(props.get("surface") or "unknown"), bool(props.get("road"))))
    return cover, lines


def _load_road_polygons(work_dir: Path) -> list[list[list[tuple[float, float]]]]:
    return _load_polygons_file(roads_path(work_dir))


def dtm_owns_buildings(work_dir: Path) -> bool:
    """Má výřez půdorysy budov z DTM? Pak budovy kreslí DTM a OSM jen tam, kde DTM budova chybí."""
    return buildings_path(work_dir).is_file()


# Sloučené budovy z DTM pro ``merge_dtm_buildings``: volá se v jedné mapě 5× a v lese i MTBO znovu, vstupem je jen soubor
# ``buildings.json`` (memo podle cesty, času a velikosti).
_FUSED_BUILDINGS: dict[str, tuple[tuple, object]] = {}


def _robust_union(geoms):
    """Sjednocení polygonů; při GEOS „non-noded intersection“ (FMZK Vídeň: body budov o zlomky mm vedle sebe) na mřížce 1 cm."""
    import shapely
    from shapely.ops import unary_union

    try:
        return unary_union(geoms)
    except shapely.errors.GEOSException:
        valid = [g if g.is_valid else shapely.make_valid(g) for g in geoms]
        return shapely.union_all(valid, grid_size=0.01)


def _polygon_parts(geom) -> list:
    """Polygony z geometrie (i z kolekce po ``make_valid``)."""
    if geom.geom_type == "Polygon":
        return [geom]
    return [p for g in getattr(geom, "geoms", []) for p in _polygon_parts(g)]


def _fused_dtm_buildings(path: Path):
    """``(budovy po sloučení, jejich sjednocení)`` z DTM, nebo None bez budov."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    hit = _FUSED_BUILDINGS.get(str(path))
    if stamp is not None and hit is not None and hit[0] == stamp:
        return hit[1]
    dtm_polys = _load_polygons_file(path)
    result = None
    if dtm_polys:
        dtm_geoms = []
        for poly in dtm_polys:
            try:
                g = Polygon(poly[0], poly[1:])
                g = g if g.is_valid else g.buffer(0)
            except (ValueError, IndexError):
                continue
            if not g.is_empty:
                dtm_geoms.append(g)
        # Těsně navazující části jedné budovy (společná stěna, škvíra pár cm) se kreslí jako jeden objekt.
        union = _robust_union(dtm_geoms)
        fused = union.buffer(BUILDING_FUSE_M, join_style=2).buffer(-BUILDING_FUSE_M, join_style=2)
        if not fused.is_valid:  # buffer nad téměř dotýkajícími se stěnami (FMZK Vídeň)
            import shapely

            fused = shapely.make_valid(fused)
        dtm_geoms = [g for g in _polygon_parts(fused) if not g.is_empty]
        result = (dtm_geoms, _robust_union(dtm_geoms))
    if stamp is not None:
        _FUSED_BUILDINGS.clear()  # jen poslední výřez
        _FUSED_BUILDINGS[str(path)] = (stamp, result)
    return result


def merge_dtm_buildings(work_dir: Path, features: list[dict]) -> list[dict]:
    """OSM prvky bez OSM budov, které mají v DTM protějšek, plus budovy z DTM jako prvky ``building``.

    OSM budova se zahodí, když aspoň ``BUILDING_TWIN_SHARE`` její plochy kryjí budovy z DTM.
    Budovy z DTM (přesné zaměření) tak mají přednost, OSM zůstává pro novější budovy.
    """
    from shapely.geometry import mapping, shape

    fused_buildings = _fused_dtm_buildings(buildings_path(work_dir))
    if fused_buildings is None:
        return features
    dtm_geoms, dtm_union = fused_buildings
    kept = []
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") == "building" and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
                # okolí budovy stačí (průnik leží v její obálce), celé sjednocení budov výřezu by se procházelo pokaždé
                if g.area > 0 and g.intersection(zone_index.local_zone(dtm_union, g, 1.0)).area / g.area >= BUILDING_TWIN_SHARE:
                    continue
            except (ValueError, TypeError):
                pass
        kept.append(feat)
    for g in dtm_geoms:
        for part in [g] if g.geom_type == "Polygon" else list(getattr(g, "geoms", [])):
            if part.geom_type == "Polygon":
                kept.append(
                    {
                        "type": "Feature",
                        "properties": {"source": "dtm", "kind": "building", "oom_code": "521"},
                        "geometry": mapping(part),
                    }
                )
    return kept


def dtm_mask_wkbs(work_dir: Path) -> list[bytes]:
    """WKB ploch z DTM (budovy, chodníky, silnice, malé stavby, nájezdy), které se odečítají při výpočtu
    zbytkové zpevněné plochy (``residual_paved``), aby se nekreslila pod ně ani přes ně."""
    from shapely.geometry import Polygon

    out: list[bytes] = []
    for path in (
        buildings_path(work_dir), sidewalks_path(work_dir), roads_path(work_dir), small_paved_path(work_dir),
        driveways_path(work_dir),
    ):
        for poly in _load_polygons_file(path):
            try:
                g = Polygon(poly[0], poly[1:])
                g = g if g.is_valid else g.buffer(0)
            except (ValueError, IndexError):
                continue
            if not g.is_empty:
                out.append(g.wkb)
    return out


def build_dtm_small_paved_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
) -> list[OomObjectPart]:
    """Malé stavby pro zpevnění povrchu z DTM (schody, rampy, zápraží u vchodů) jako plochy 501.0.

    Záměrně samostatná část (jedna plocha = jeden objekt), aby se dala později snadno opravit.
    """
    from shapely.geometry import Polygon, box

    from app.pipeline import dtm_sidewalks
    from app.pipeline.oom_import import _area_object_with_holes

    if not preset_id.startswith("sprint") or not small_paved_path(work_dir).is_file():
        return []
    idx = symbol_index_for_code(preset_id, scale, "501.0")
    if idx is None:
        return []
    clip = box(*clip_bounds) if clip_bounds is not None else None
    objects = []
    for poly in _load_polygons_file(small_paved_path(work_dir)):
        try:
            g = Polygon(poly[0], poly[1:])
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, IndexError):
            continue
        if clip is not None:
            g = g.intersection(clip)
        for rings in dtm_sidewalks.polygon_rings(g):
            mapped = [
                [
                    projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                    for x, y in ring
                ]
                for ring in rings
            ]
            obj = _area_object_with_holes(idx, mapped)
            if obj:
                objects.append(obj)
    if not objects:
        return []
    return [OomObjectPart(name="DTM – malé zpevněné stavby (501.0)", objects_xml="\n".join(objects), count=len(objects))]


def dtm_owns_roads(work_dir: Path) -> bool:
    """Má výřez plochy silnic z DTM? Pak silnice kreslí ``build_dtm_road_parts``."""
    return roads_path(work_dir).is_file()


def dtm_owns_sidewalks(work_dir: Path) -> bool:
    """Má výřez plochy chodníků z DTM? Pak chodníky kreslí ``build_dtm_sidewalk_parts``."""
    return sidewalks_path(work_dir).is_file()


def _path_features(work_dir: Path, path_source: str) -> list[dict]:
    from app.pipeline import osm_paths as op

    src = op.resolve_path_source(path_source)
    name = {
        op.PATH_SOURCE_ZABAGED: "paths_bridges.geojson",
        op.PATH_SOURCE_OSM: "paths_osm.geojson",
    }.get(src, "paths_mixed.geojson")
    gj_path = work_dir / "osm_paths" / name
    if not gj_path.is_file():
        gj_path = work_dir / "osm_paths" / "paths.geojson"
    if not gj_path.is_file():
        return []
    try:
        return json.loads(gj_path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []


def sidewalk_dtm_geometry(work_dir: Path, path_source: str = "mixed"):
    """Vyčištěná plocha chodníků z DTM (po přeřazení chybně zařazených ploch) nebo None."""
    from app.pipeline import dtm_sidewalks

    return dtm_sidewalks.dtm_union(classified_polygons(work_dir, path_source)[0])


def split_absorbed_areas(features: list[dict], dtm) -> tuple[list, list[dict]]:
    """OSM zpevněné plochy (hřiště, pěší zóna, parkoviště …) zasahující do plochy chodníků z DTM.

    Kreslí se stejným symbolem 501.0 jako chodníky, takže by vznikla zdvojená plocha (větší
    plocha a její část). Takové plochy se proto sloučí s chodníky: ``(shapely plochy, ostatní prvky)``.
    """
    from shapely.geometry import shape

    from app.pipeline import dtm_sidewalks
    from app.pipeline import osm_paths as op

    absorbed, rest = [], []
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") in op._PAVED_AREA_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
                if g.intersection(dtm).area >= dtm_sidewalks.ABSORB_MIN_OVERLAP_M2:
                    absorbed.append(g)
                    continue
            except (ValueError, TypeError):
                pass
        rest.append(feat)
    return absorbed, rest


def is_surface_sidewalk(highway: str) -> bool:
    """Zpevněný chodník na povrchu (ne lávka, tunel, schody ani nezpevněná pěšina)."""
    from app.pipeline import osm_paths as op

    return (
        op.path_draw_highway(highway) == "sidewalk"
        and not op.is_bridge_highway(highway)
        and not op.is_tunnel_highway(highway)
        and highway != "steps"
    )


def sidewalk_osm_lines(work_dir: Path, path_source: str) -> list[list[tuple[float, float]]]:
    """Osy chodníků z OSM / ZABAGED (podle zdroje cest), které se sjednocují s DTM."""
    lines = []
    for feat in _path_features(work_dir, path_source):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        if is_surface_sidewalk(str((feat.get("properties") or {}).get("highway") or "path")):
            lines.append([(float(x), float(y)) for x, y in coords])
    return lines


@_job_memo
def road_geometry(work_dir: Path, path_source: str = "mixed", cut_decks: bool = False, osm_residue: bool = True):
    """Sjednocená plocha silnic (DTM + zbytky OSM; shapely) nebo None.

    ``cut_decks``: bez půdorysu mostů (sprint; pod mostem se kreslí most).
    ``osm_residue`` False (sprint): bez pásů OSM silnic mimo DTM – kreslí je čára 501.3x (``road_residue_lines``).
    """
    from app.pipeline import dtm_sidewalks

    polys = classified_polygons(work_dir, path_source)[1]  # vč. chodníků přeřazených mezi silnice
    if not polys:
        return None
    lines, widths = road_osm_lines(work_dir, path_source) if osm_residue else ([], [])
    geom = dtm_sidewalks.unify_sidewalks(polys, lines, widths=widths)
    return _minus_decks(geom, work_dir) if cut_decks else geom


@_job_memo
def road_dtm_geometry(work_dir: Path, path_source: str = "mixed"):
    """Plocha silnic jen z DTM (po přeřazení chodníků; shapely) nebo None."""
    from app.pipeline import dtm_sidewalks

    polys = classified_polygons(work_dir, path_source)[1]
    return dtm_sidewalks.dtm_union(polys) if polys else None


def road_residue_lines(coords, road_dtm) -> list[list[tuple[float, float]]]:
    """Sprint: části OSM silnice mimo plochu silnic z DTM (čára 501.3x místo pásu), dotažené na její hranu.

    Stejný výběr jako zbytky v ``unify_sidewalks``: krátké kusy a čára souběžná těsně vedle plochy se nekreslí.
    """
    from shapely.geometry import LineString

    from app.pipeline import dtm_sidewalks as ds

    from shapely import clip_by_rect

    if road_dtm is None or road_dtm.is_empty:
        return [list(coords)]
    cover, near = _residue_zones(road_dtm)
    line = LineString(coords)
    # Plocha celého výřezu je velká: pracuje se jen s výřezem kolem čáry (okraj > přichycení na hranu).
    x0, y0, x1, y1 = line.bounds
    m = max(ds.PARALLEL_NEAR_M, ds.EDGE_SNAP_M) + 5.0
    rect = (x0 - m, y0 - m, x1 + m, y1 + m)
    rest = line.difference(clip_by_rect(cover, *rect))
    pieces = [rest] if rest.geom_type == "LineString" else [g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"]
    near_local = clip_by_rect(near, *rect)
    area_local = None
    out = []
    for piece in pieces:
        if piece.length < ds.OSM_MIN_REMAINDER_M or piece.intersection(near_local).length >= ds.PARALLEL_SHARE * piece.length:
            continue
        if area_local is None:
            area_local = clip_by_rect(road_dtm, *rect)
        out.extend(seg for seg in ds.end_at_edge([(float(x), float(y)) for x, y in piece.coords], area_local) if len(seg) >= 2)
    return out


# Pásy kolem plochy silnic z DTM pro ``road_residue_lines`` – jednou na plochu, ne na každou čáru.
_RESIDUE_ZONES: tuple | None = None  # (plocha, (pás krytí, pás souběhu)) – jedno přiřazení, bez zámku


def _residue_zones(road_dtm):
    from app.pipeline import dtm_sidewalks as ds

    global _RESIDUE_ZONES

    cached = _RESIDUE_ZONES
    if cached is not None and cached[0] is road_dtm:
        return cached[1]
    zones = (road_dtm.buffer(ds.OSM_COVER_M), road_dtm.buffer(ds.PARALLEL_NEAR_M))
    _RESIDUE_ZONES = (road_dtm, zones)
    return zones


@_job_memo
def sidewalk_geometry(work_dir: Path, path_source: str = "mixed", roads=None, cut_decks: bool = False):
    """Sjednocená plocha chodníků (DTM + OSM / ZABAGED; shapely) po ořezu o silnice, nebo None.

    ``roads``: plocha silnic z ``road_geometry``; chodník se o ni ořízne a škvíry do
    ``ROAD_EDGE_GAP_M`` se zacelí (jedna hranice místo dvou čar těsně vedle sebe).
    """
    from app.pipeline import dtm_sidewalks

    polys, road_polys = classified_polygons(work_dir, path_source)
    if not polys:
        return None
    extra_areas: list = []
    dtm = dtm_sidewalks.dtm_union(polys)
    feats_path = work_dir / "osm_paths" / "features.geojson"
    if dtm is not None and feats_path.is_file():
        try:
            feats = json.loads(feats_path.read_text(encoding="utf-8")).get("features") or []
            feats = apply_dtm_priority_to_paved(work_dir, feats)
            extra_areas, _rest = split_absorbed_areas(feats, dtm)
        except (OSError, ValueError):
            pass
    osm_lines = sidewalk_osm_lines(work_dir, path_source)
    road = dtm_sidewalks.dtm_union(road_polys)
    if road is not None and not road.is_empty:
        # Přechody přes silnici se nekreslí (silnice je souvislá plocha): jen části mimo ni.
        osm_lines = [seg for ln in osm_lines for seg in dtm_sidewalks.clip_outside(ln, road)]
    geom = dtm_sidewalks.unify_sidewalks(polys, osm_lines, extra_areas=extra_areas)
    if geom is None:
        return None
    geom = dtm_sidewalks.separate_from_roads(geom, roads)
    return _minus_decks(geom, work_dir) if cut_decks else geom


def parking_geometry(work_dir: Path, roads=None, sidewalks=None, cut_decks: bool = False):
    """Plocha parkovišť z DTM po ořezu o silnice a chodníky (shapely) nebo None."""
    from app.pipeline import dtm_sidewalks

    park = dtm_sidewalks.dtm_union(_load_polygons_file(parking_path(work_dir)))
    if park is None or park.is_empty:
        return None
    for other in (roads, sidewalks):
        if other is not None and not other.is_empty:
            park = park.difference(other)
    if cut_decks:
        park = _minus_decks(park, work_dir)
    return park if park is not None and not park.is_empty else None


def apply_dtm_priority_to_paved(work_dir: Path, features: list[dict]) -> list[dict]:
    """OSM zpevněné plochy s přednostní DTM: parkoviště kryté DTM parkovištěm pryč, udržovaná zeleň
    z DTM se z OSM zpevněných ploch (parkoviště, pěší zóna …) vystřihne; dětská hřiště zůstávají z OSM (přesnější tvar)."""
    features = drop_osm_parking_covered_by_dtm(work_dir, features)
    return cut_osm_paved_by_dtm_green(work_dir, features)


# OSM zpevněné plochy, které DTM zeleň nevystřihuje (hřiště bývá v OSM přesnější než udržovaná zeleň v DTM).
DTM_GREEN_KEEP_KINDS = frozenset({"playground"})


def cut_osm_paved_by_dtm_green(work_dir: Path, features: list[dict]) -> list[dict]:
    """Udržovaná zeleň z DTM se odečte od OSM zpevněných ploch (kromě ``DTM_GREEN_KEEP_KINDS``); plochy bez zbytku (< 1 m²) se zahodí."""
    from app.pipeline import dtm_sidewalks

    green = dtm_sidewalks.dtm_union(_load_polygons_file(green_path(work_dir)))
    return cut_osm_paved_by_geometry(features, green, keep_kinds=DTM_GREEN_KEEP_KINDS)


def cut_osm_paved_by_geometry(features: list[dict], green, keep_kinds: frozenset = frozenset()) -> list[dict]:
    """Plochu ``green`` (shapely) odečte od OSM zpevněných ploch (kromě druhů ``keep_kinds``); zbytek < 1 m² se zahodí."""
    from shapely.geometry import mapping, shape

    from app.pipeline import dtm_sidewalks
    from app.pipeline import osm_paths as op

    if green is None or green.is_empty:
        return features
    out = []
    for feat in features:
        geom = feat.get("geometry") or {}
        kind = (feat.get("properties") or {}).get("kind")
        if kind in op._PAVED_AREA_KINDS and kind not in keep_kinds and geom.get("type") in (
            "Polygon",
            "MultiPolygon",
        ):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
                if g.intersects(green):
                    rest = g.difference(green)
                    if rest.is_empty or rest.area < dtm_sidewalks.MIN_AREA_M2:
                        continue
                    polys = [rest] if rest.geom_type == "Polygon" else [x for x in getattr(rest, "geoms", []) if x.geom_type == "Polygon" and x.area >= dtm_sidewalks.MIN_AREA_M2]
                    for part in polys:
                        out.append({**feat, "geometry": mapping(part)})
                    continue
            except (ValueError, TypeError):
                pass
        out.append(feat)
    return out


def drop_osm_parking_covered_by_dtm(work_dir: Path, features: list[dict]) -> list[dict]:
    """OSM parkoviště, které se překrývá s parkovištěm z DTM (aspoň 1 m²), se zahodí (DTM má přednost)."""
    from shapely.geometry import shape

    from app.pipeline import dtm_sidewalks

    park = dtm_sidewalks.dtm_union(_load_polygons_file(parking_path(work_dir)))
    if park is None or park.is_empty:
        return features
    kept = []
    for feat in features:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") == "parking" and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
                if g.intersection(park).area >= dtm_sidewalks.ABSORB_MIN_OVERLAP_M2:
                    continue
            except (ValueError, TypeError):
                pass
        kept.append(feat)
    return kept


# Plochy 501.0 / 501.20 mají v symbolu obrys. Velký polygon (síť chodníků přes celé sídliště) by byl
# jeden objekt s tisíci vrcholů, který OCAD / Mapper brzdí. Takový polygon se vyplní bezobrysovým
# symbolem (501.1 / 501.21), rozřeže se (řezy nejsou vidět) a obrys se nakreslí zvlášť čárou 501.100.
AREA_SPLIT_VERTICES = 1000
# Díly rozřezané výplně se přes řez překryjí, jinak Mapper na styku kreslí světlý šev (Petr 2026-11-19). Přesah v mm mapy
# musí být větší než tolerance zjednodušení (``oom_simplify.SIMPLIFY_TOLERANCE_MM``), jinak úzký pás zjednodušení vyhladí.
AREA_SPLIT_OVERLAP_MM = 0.15


def area_split_overlap_m(scale: int) -> float:
    """Přesah dílů rozřezané výplně v metrech terénu pro měřítko ``scale``."""
    return AREA_SPLIT_OVERLAP_MM * scale / 1000.0
OUTLINE_CHUNK_VERTICES = 800
FILL_ONLY_CODE = {"501.0": "501.1", ROAD_CODE: "501.21"}
EDGE_CODE = "501.100"
# Šířka pásu kolem hrany mostu (m), v němž se obrys spodní plochy nekreslí.
EDGE_EXCLUDE_BUFFER_M = 0.15
# Kus obrysu kratší než tohle (mm mapy) se po zkrácení o ``edge_omit`` (napojení cest) zahodí – vypadá jako úlomek.
# Jen opravdu drobný: okraj ostrůvku mezi dvěma jízdními pásy (K Barrandovu, 2–4 m) musí zůstat.
EDGE_STUB_MIN_MM = 0.15
# Les / MTBO, okraj sítě zpevněných ploch: kus obrysu kratší než tohle (mm mapy) se nekreslí vůbec – mezi blízkými
# ústími cest (parkoviště s vjezdy) zůstávaly úlomky 1–10 m (Petr 2026-10-26, D25 Barrandov).
EDGE_PIECE_MIN_MM = 0.8


def _chunk_line(coords: list[tuple[float, float]], size: int) -> list[list[tuple[float, float]]]:
    """Dlouhou čáru rozdělí na kusy do ``size`` vrcholů (sousední kusy sdílí krajní vrchol)."""
    if len(coords) <= size:
        return [coords]
    out, i = [], 0
    while i < len(coords) - 1:
        out.append(coords[i : i + size])
        i += size - 1
    return out


def _geometry_part(
    geom,
    *,
    name: str,
    code: str,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None,
    outline_separate: bool = False,
    edge_exclude=None,
    edge_omit=None,
    fill_code: str | None = None,
    edge_code: str = EDGE_CODE,
    edge_lines=None,
    edge_only: bool = False,
) -> list[OomObjectPart]:
    """Plocha (shapely) jako části .omap se symbolem ``code``; prázdný seznam bez geometrie / symbolu.

    ``edge_only``: jen obrys (výplň kreslí někdo jiný), platí s ``outline_separate``.

    ``fill_code`` / ``edge_code``: bezobrysová výplň a obrys místo ``FILL_ONLY_CODE[code]`` / 501.100 (les: 501.1 + 501.2).

    ``outline_separate``: vždy bezobrysová výplň + zvláštní obrys 501.100 (i u malých polygonů).
    ``edge_exclude``: plocha (půdorys mostu, shapely); obrys podél její hrany se nekreslí a polygony, které se jí
    dotýkají, se kreslí s obrysem zvlášť (spodní plocha pod mostem končí u trojúhelníků, ne obrysovou čárou).

    ``edge_omit``: plocha (shapely); obrys se o ni zkrátí (napojení kreslené cesty na hranu koridoru), výplň zůstává.
    Kus obrysu kratší než ``EDGE_STUB_MIN_MM`` mezi dvěma přerušeními se zahodí.
    ``edge_lines``: čáry obrysu (shapely) místo hranice polygonů, bere se jejich část do ``EDGE_LINES_REACH_M`` m od polygonu
    (koridor: obrys sloučený s přiléhající plochou, viz ``build_mtbo_corridor_parts``).

    Polygony nad ``AREA_SPLIT_VERTICES`` vrcholů: bezobrysová výplň rozřezaná na díly + zvláštní část
    s obrysem (čára 501.100) po skutečné hranici (ne podél ořezu na výřez ani podél řezů).
    """
    from shapely.geometry import LineString, box
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks
    from app.pipeline.area_split import split_area
    from app.pipeline.oom_import import _area_object_with_holes

    if geom is None or geom.is_empty:
        return []
    clip = box(*clip_bounds) if clip_bounds is not None else None
    if clip is not None:
        geom = geom.intersection(clip)
    idx = symbol_index_for_code(preset_id, scale, code)
    if idx is None:
        return []
    fill_code = fill_code or FILL_ONLY_CODE.get(code)
    fill_idx = symbol_index_for_code(preset_id, scale, fill_code) if fill_code else None
    edge_idx = symbol_index_for_code(preset_id, scale, edge_code)

    def to_map(ring):
        return [
            projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
            for x, y in ring
        ]

    objects: list[str] = []
    edges: list[str] = []
    exclude_zone = None
    if edge_exclude is not None and not edge_exclude.is_empty:
        exclude_zone = edge_exclude.boundary.buffer(EDGE_EXCLUDE_BUFFER_M)
    for rings in dtm_sidewalks.polygon_rings(geom):
        touches_deck = False
        if exclude_zone is not None:
            from shapely.geometry import Polygon as _Poly

            touches_deck = _Poly(rings[0], rings[1:]).boundary.intersects(exclude_zone)
        if (
            (outline_separate or touches_deck or sum(len(r) for r in rings) > AREA_SPLIT_VERTICES)
            and fill_idx is not None
            and edge_idx is not None
        ):
            for ring, holes in ([] if edge_only else split_area(rings[0], rings[1:], AREA_SPLIT_VERTICES, overlap_m=area_split_overlap_m(scale))):
                obj = _area_object_with_holes(fill_idx, [to_map(ring), *[to_map(h) for h in holes]])
                if obj:
                    objects.append(obj)
            if edge_lines is not None:
                from shapely.geometry import Polygon as _EdgePoly

                outline = edge_lines.intersection(_EdgePoly(rings[0], rings[1:]).buffer(EDGE_LINES_REACH_M))
            else:
                outline = unary_union([LineString(r) for r in rings])
            if clip is not None:
                outline = outline.difference(clip.exterior.buffer(0.02))
            if exclude_zone is not None:
                outline = outline.difference(exclude_zone)  # podél hrany mostu obrys není (trojúhelníky)
            if edge_omit is not None and not edge_omit.is_empty:
                outline = outline.difference(edge_omit)
            lines = [outline] if outline.geom_type == "LineString" else [g for g in getattr(outline, "geoms", []) if g.geom_type == "LineString"]
            lines = [ln for ln in lines if not ln.is_empty and len(ln.coords) >= 2]
            if edge_omit is not None and not edge_omit.is_empty:
                # pahýl mezi dvěma přerušeními pryč; kus navazující na obrys jiné plochy (``edge_lines``) zůstává
                from shapely.geometry import Point as _StubPt

                stub_m = EDGE_STUB_MIN_MM * scale / 1000.0
                piece_m = EDGE_PIECE_MIN_MM * scale / 1000.0 if edge_only else 0.0  # síť ploch: úlomky mezi ústími pryč
                lines = [
                    ln
                    for ln in lines
                    if ln.is_closed
                    or (
                        ln.length >= piece_m
                        and (ln.length >= stub_m or not all(edge_omit.distance(_StubPt(c)) <= 0.05 for c in (ln.coords[0], ln.coords[-1])))
                    )
                ]
            for ln in lines:
                coords = [(float(x), float(y)) for x, y in ln.coords]
                if ln.is_closed and len(coords) <= OUTLINE_CHUNK_VERTICES:
                    from app.pipeline.osm_paths import _closed_edge_object

                    obj = _closed_edge_object(edge_idx, to_map(coords))  # celý prstenec jako uzavřená cesta
                    if obj:
                        edges.append(obj)
                    continue
                for piece in _chunk_line(coords, OUTLINE_CHUNK_VERTICES):
                    obj = _path_object_mapped(edge_idx, to_map(piece))
                    if obj:
                        edges.append(obj)
            continue
        obj = _area_object_with_holes(idx, [to_map(r) for r in rings])
        if obj:
            objects.append(obj)
    parts = []
    if objects:
        parts.append(OomObjectPart(name=name, objects_xml="\n".join(objects), count=len(objects)))
    if edges:
        parts.append(OomObjectPart(name=f"{name} – obrys ({edge_code})", objects_xml="\n".join(edges), count=len(edges)))
    return parts


def _outline_part(
    geom,
    *,
    name: str,
    code: str,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None,
) -> list[OomObjectPart]:
    """Obrys plochy (shapely) čárou ``code`` (jen obvod a díry, ne podél ořezu na výřez); po kusech do 800 vrcholů."""
    from shapely.geometry import LineString, box
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    if geom is None or geom.is_empty:
        return []
    idx = symbol_index_for_code(preset_id, scale, code)
    if idx is None:
        return []
    clip = box(*clip_bounds) if clip_bounds is not None else None
    objects: list[str] = []
    for rings in dtm_sidewalks.polygon_rings(geom):
        outline = unary_union([LineString(r) for r in rings])
        if clip is not None:
            outline = outline.intersection(clip).difference(clip.exterior.buffer(0.02))
        lines = [outline] if outline.geom_type == "LineString" else [g for g in getattr(outline, "geoms", []) if g.geom_type == "LineString"]
        for ln in lines:
            for piece in _chunk_line([(float(x), float(y)) for x, y in ln.coords], OUTLINE_CHUNK_VERTICES):
                mapped = [
                    projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                    for x, y in piece
                ]
                obj = _path_object_mapped(idx, mapped)
                if obj:
                    objects.append(obj)
    return [OomObjectPart(name=name, objects_xml="\n".join(objects), count=len(objects))] if objects else []


def _lines_part(
    geom,
    *,
    name: str,
    code: str,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None,
) -> list[OomObjectPart]:
    """Lineární geometrie (shapely LineString / MultiLineString / …) čárou ``code``."""
    from shapely.geometry import box

    if geom is None or geom.is_empty:
        return []
    idx = symbol_index_for_code(preset_id, scale, code)
    if idx is None:
        return []
    clip = box(*clip_bounds) if clip_bounds is not None else None
    if clip is not None:
        geom = geom.intersection(clip)
        if geom.is_empty:
            return []
    lines = [geom] if geom.geom_type == "LineString" else [g for g in getattr(geom, "geoms", []) if g.geom_type == "LineString"]
    objects: list[str] = []
    for ln in lines:
        for piece in _chunk_line([(float(x), float(y)) for x, y in ln.coords], OUTLINE_CHUNK_VERTICES):
            mapped = [
                projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                for x, y in piece
            ]
            obj = _path_object_mapped(idx, mapped)
            if obj:
                objects.append(obj)
    return [OomObjectPart(name=name, objects_xml="\n".join(objects), count=len(objects))] if objects else []


@_job_memo
def _sprint_merged_road_sidewalk(work_dir: Path, path_source: str = "mixed"):
    """Sprint: sloučení silnice + přilehlého chodníku, nebo ``None`` když není co sloučit.

    Vrací ``(merged, interface, sidewalk_rest)`` ze ``merge_sidewalk_with_road``, nebo ``None``
    (oddělené kreslení 501.20 / 501.0).
    """
    from app.pipeline import dtm_sidewalks

    if not dtm_owns_sidewalks(work_dir) and not dtm_owns_roads(work_dir):
        return None
    roads = road_geometry(work_dir, path_source, cut_decks=True, osm_residue=False)
    if roads is None or roads.is_empty:
        return None
    if not dtm_owns_sidewalks(work_dir):
        return None
    sidewalks = sidewalk_geometry(work_dir, path_source, roads=None, cut_decks=True)
    merged, interface, rest = dtm_sidewalks.merge_sidewalk_with_road(
        roads, sidewalks, gap_m=SPRINT_MERGE_GAP_M, wide_gap_m=SPRINT_TRAM_GAP_M, wide_gap_zone=_osm_tram_zone(work_dir)
    )
    if merged is None:
        return None
    merged, rest = _absorb_touching(merged, rest)
    return merged, interface, rest


def _osm_tram_zone(work_dir: Path):
    """Sprint mimo Česko: pás OSM tramvají (``kind == "tram_line"``, ``SPRINT_TRAM_HALF_M``) – shapely / None.

    Koleje OSM jsou jen mimo Česko (v Česku kreslí ZABAGED), v Česku tedy vždy None (český build beze změny).
    """
    from app.pipeline.country_profile import process_uses_cz_sources

    if not SPRINT_TRAM_GAPS or process_uses_cz_sources():
        return None
    from shapely.geometry import shape
    from shapely.ops import unary_union

    try:
        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return None
    lines = []
    for f in feats:
        if (f.get("properties") or {}).get("kind") != "tram_line" or not f.get("geometry"):
            continue
        try:
            lines.append(shape(f["geometry"]).buffer(SPRINT_TRAM_HALF_M))
        except Exception:
            continue
    return unary_union(lines) if lines else None


# Sprint: škvíra mezi silnicí a chodníkem do této šířky (m) se při sloučení zacelí. Jen obrubník – travní pás 1–3 m
# je v 1:4000 čitelný (0,25–0,75 mm) a s DTM-first (úzké chodníky plochou) by ho zacelení 3 m (MTBO koridor) zalilo
# zpevněnou plochou (Petr 2026-12-03, Tilleho nám. u ID 1000185812734).
SPRINT_MERGE_GAP_M = 1.0
# Sprint mimo Česko: škvíra vozovka–chodník do 3 m, ve které leží OSM tramvaj (pás ± ``SPRINT_TRAM_HALF_M``), se
# zacelí jako před 4.42.0 – zdroj (FMZK Vídeň) vede tramvajový pás na asfaltu mimo vozovku i chodník a po 4.42.0
# z něj zůstávaly bílé proužky 0,6–0,8 m (Petr 2026-12-03, Ring: 1 418 m² ze 2 938 m² nových škvír).
SPRINT_TRAM_GAPS = True
SPRINT_TRAM_GAP_M = 3.0
SPRINT_TRAM_HALF_M = 1.5
# Kusy zbytku chodníku blíž než tohle (m) ke sloučené ploše silnice s chodníkem k ní patří.
REST_TOUCH_M = 0.01
# Mikroskopické škvíry po sjednocení (numerika řezu) se zacelí uzavřením o tolik (m).
REST_SEAM_CLOSE_M = 0.005


def _absorb_touching(merged, rest):
    """Kusy zbytku chodníku, které navazují na sloučenou plochu, se k ní přidají: ``(merged, zbytek)``.

    Souvislý chodník řezaný v ``MERGE_SIDEWALK_NEAR_M`` od silnice byl dvěma objekty; Mapper na jejich styku kreslí
    světlý šev a dřív i obrys přes chodník (Chvaletice, Petr 2026-11-19). Samostatně zůstanou jen kusy bez dotyku.
    """
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    if rest is None or rest.is_empty or merged is None or merged.is_empty:
        return merged, rest
    zone = merged.buffer(REST_TOUCH_M)
    touching, alone = [], []
    for rings in dtm_sidewalks.polygon_rings(rest):
        from shapely.geometry import Polygon

        piece = Polygon(rings[0], rings[1:])
        (touching if piece.intersects(zone) else alone).append(piece)
    if not touching:
        return merged, rest
    c = REST_SEAM_CLOSE_M
    grown = unary_union([merged, *touching]).buffer(c, join_style=2).buffer(-c, join_style=2)
    grown = grown.union(merged) if not grown.is_empty else merged  # uzavření nesmí nic ubrat
    return grown, (unary_union(alone) if alone else None)


def _path_object_mapped(symbol_index: int, mapped) -> str:
    from app.pipeline.osm_paths import _path_object

    return _path_object(symbol_index, mapped)


def _load_bike_lines(work_dir: Path) -> list[list[tuple[float, float]]]:
    """Čáry OSM chodníků / pěšin se sdíleným provozem (``osm_paths/bike_paths.geojson``)."""
    path = work_dir / "osm_paths" / "bike_paths.geojson"
    try:
        feats = json.loads(path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []
    out = []
    for f in feats:
        geom = f.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "LineString" and len(coords) >= 2:
            out.append([(float(x), float(y)) for x, y in coords])
    return out


# MTBO: geometrie z DTM (koridor, chodníky, parkoviště) se počítá z velkých ploch a volá se z více míst buildu
# (Praha 5: bez cache 14× delší MTBO). Klíč = výřez, měřítko, zdroj cest a časy změn vstupních souborů.
_MTBO_GEOMETRY_CACHE: dict[tuple, object] = {}


def _mtbo_cached(name: str, work_dir: Path, scale: int, path_source: str, compute, extra: tuple = ()):
    stamps = []
    for sub in (dtm_dir(work_dir).name, "osm_paths"):
        d = work_dir / sub
        if d.is_dir():
            stamps.extend((f.name, f.stat().st_mtime_ns) for f in sorted(d.iterdir()) if f.is_file())
    key = (name, str(work_dir), scale, path_source, MTBO_USE_DTM, FOREST_DTM_AREAS, MTBO_ROAD_CORRIDOR, MTBO_SIDEWALK_AREAS, CORRIDOR_WITH_SIDEWALKS, extra, tuple(stamps))
    if key not in _MTBO_GEOMETRY_CACHE:
        if len(_MTBO_GEOMETRY_CACHE) > 32:
            _MTBO_GEOMETRY_CACHE.clear()
        _MTBO_GEOMETRY_CACHE[key] = compute()
    return _MTBO_GEOMETRY_CACHE[key]


def _clean_area(g):
    """Validní plocha bez krčků, zarovnaná na mřížku (jako síť zpevněných ploch); None z prázdné."""
    if g is None or g.is_empty:
        return None
    from app.pipeline.osm_paths import PAVED_NECK_M, _clean_paved_geometry

    g = _clean_paved_geometry(g, PAVED_NECK_M)
    return None if g is None or g.is_empty else g


# MTBO koridor jen podél kreslených silnic: plocha silnice z DTM do tolika m od osy silnice z OSM / ZABAGED.
# ``ManipulacniPlocha`` (areály, dvory, údolí – Praha 5 až 12 ha) a plochy kolem lesních cest se tak koridorem nezalijí.
CORRIDOR_ROAD_AXIS_M = 10.0
CORRIDOR_ROAD_BASES = frozenset({"road_2", "road_3", "road_4"})
# Napojení kreslené cesty na koridor: okraj koridoru se vynechá kolem průsečíku osy cesty s jeho hranou.
JUNCTION_BASES = frozenset({"road_1", "road_2", "road_3", "road_4"})
JUNCTION_EXTRA_M = 0.3
JUNCTION_END_TOL_M = 0.5  # konec čáry z hotové mapy do této vzdálenosti od hrany koridoru = napojení
# Hlavní čísla kódů čar, jejichž napojení přeruší okraj koridoru (les 502–504, MTBO navíc 815 = road_1 / track_fast).
JUNCTION_MAJORS = frozenset({502, 503, 504, 815})
# Okraj koridoru a přiléhající zpevněné plochy (parkoviště, síť OSM) se na společné hranici nekreslí (m).
CORRIDOR_SHARED_EDGE_M = 0.5
EDGE_LINES_REACH_M = CORRIDOR_SHARED_EDGE_M + 0.1  # obrys koridoru zasahuje k rohu přiléhající plochy dál, než ta svůj vynechá


def _corridor_road_axes(work_dir: Path):
    """Osy silnic (OSM / ZABAGED, mimo mosty a tunely) sloučené do jedné geometrie (shapely) nebo None."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    from app.pipeline import osm_paths as op

    lines = []
    for feat in op._paths_features_for_network(work_dir):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") != "LineString" or len(coords) < 2 or op.is_bridge_highway(hw) or op.is_tunnel_highway(hw):
            continue
        if op.path_draw_highway(hw) in CORRIDOR_ROAD_BASES:
            lines.append(LineString(coords))
    return unary_union(lines) if lines else None


def dtm_area_preset(preset_id: str) -> bool:
    """Kreslí preset koridor silnice a parkoviště z DTM plochou? (MTBO s ``MTBO_USE_DTM``, les s ``FOREST_DTM_AREAS``.)"""
    if preset_id.startswith("sprint"):
        return False
    if preset_id.startswith("mtbo"):
        return MTBO_USE_DTM
    return FOREST_DTM_AREAS


MTBO_CORRIDOR_PRESET = "mtbo_10000"  # preset pro šířku kresby silnice, když funkce MTBO nedostane ``preset_id``


def corridor_min_drawn_m(preset_id: str | None, scale: int) -> float:
    """Kreslená šířka silnice 502 (m) v presetu = nejmenší šířka koridoru, který ji nahrazuje."""
    from app.pipeline.osm_paths import drawn_symbol_width_m

    return round(drawn_symbol_width_m("road_3", preset_id or MTBO_CORRIDOR_PRESET, scale), 3)


def corridor_geometry_for(work_dir: Path, preset_id: str, scale: int, path_source: str = "mixed"):
    """Koridor silnice z DTM pro les / MTBO (``dtm_corridor_geometry``), None u presetu bez ploch z DTM.

    Ve sjednoceném režimu (``paved_surface``) s ``junction_areas.JUNCTION_AREAS`` je koridorem jen plocha silnic z DTM
    u složitých křižovatek; jinde se silnice kreslí čarou podle šířky (Petr 2026-10-26). Bez
    ``junction_areas.ROAD_AREAS`` žádný koridor – silnice jen čarou (Petr 2026-10-28)."""
    if not dtm_area_preset(preset_id):
        return None
    from app.pipeline import junction_areas, paved_surface

    if not junction_areas.ROAD_AREAS:
        return None

    if paved_surface.unified(preset_id) and junction_areas.JUNCTION_AREAS:
        return junction_areas.junction_area_geometry(work_dir, preset_id, scale, path_source)
    return dtm_corridor_geometry(work_dir, scale, path_source, corridor_min_drawn_m(preset_id, scale))


def mtbo_corridor_geometry(work_dir: Path, scale: int, path_source: str = "mixed", preset_id: str | None = None):
    """Koridor silnice pro MTBO (silnice, jen dost široké části; s ``CORRIDOR_WITH_SIDEWALKS`` i chodníky; shapely) nebo None."""
    if not MTBO_USE_DTM:
        return None
    return dtm_corridor_geometry(work_dir, scale, path_source, corridor_min_drawn_m(preset_id, scale))


def _generalized(g, work_dir: Path, scale: int):
    """Plocha z DTM generalizovaná pro měřítko (zacelení nezasáhne do kreslených budov) a vyčištěná."""
    from app.pipeline import dtm_sidewalks

    if g is None or g.is_empty:
        return None
    return _clean_area(dtm_sidewalks.generalize_area(g, scale, blockers=_buildings_zone(work_dir, tol_m=0.0)))


def dtm_corridor_geometry(work_dir: Path, scale: int, path_source: str = "mixed", min_drawn_m: float = 0.0):
    """Koridor silnice z DTM (silnice, s ``CORRIDOR_WITH_SIDEWALKS`` i přilehlé chodníky; jen dost široké části,
    generalizovaný; shapely) nebo None. ``min_drawn_m``: nejmenší šířka (kresba silnice 502), viz ``corridor_min_drawn_m``."""
    from app.pipeline import dtm_sidewalks

    if not MTBO_ROAD_CORRIDOR or not (dtm_owns_roads(work_dir) or dtm_owns_sidewalks(work_dir)):
        return None

    def compute():
        roads = road_geometry(work_dir, path_source)
        if roads is None:
            return None
        axes = _corridor_road_axes(work_dir)
        if axes is None:
            return None
        roads = roads.intersection(axes.buffer(CORRIDOR_ROAD_AXIS_M, cap_style=2))
        if roads.is_empty:
            return None
        sidewalks = sidewalk_geometry(work_dir, path_source, roads=None) if CORRIDOR_WITH_SIDEWALKS else None
        return _generalized(
            dtm_sidewalks.road_corridor(
                roads,
                sidewalks,
                _load_bike_lines(work_dir),
                scale=scale,
                parking=corridor_parking_geometry(work_dir),
                min_drawn_m=min_drawn_m,
                axes=axes,
            ),
            work_dir,
            scale,
        )

    return _mtbo_cached("corridor", work_dir, scale, path_source, compute, (min_drawn_m,))


def mtbo_sidewalk_geometry(work_dir: Path, scale: int, path_source: str = "mixed", preset_id: str | None = None):
    """Chodníky a zpevněné cesty z DTM mimo silnice pro MTBO (shapely) nebo None.

    Jako ve sprintu tvar bere DTM (+ zbytky OSM), ale jen části široké aspoň ``MTBO_SIDEWALK_MIN_WIDTH_MM`` mm mapy
    a mimo koridor silnice. Chodník do ``CORRIDOR_NEAR_M`` m od silnice se nekreslí (kromě sdíleného provozu –
    cyklostezky); užší cesty zůstávají čárou 834 / 503.
    """
    if not MTBO_USE_DTM or not MTBO_SIDEWALK_AREAS or not dtm_owns_sidewalks(work_dir):
        return None
    return _mtbo_cached(
        "sidewalks",
        work_dir,
        scale,
        path_source,
        lambda: _mtbo_sidewalk_geometry(work_dir, scale, path_source, preset_id),
        (corridor_min_drawn_m(preset_id, scale),),
    )


def _mtbo_sidewalk_geometry(work_dir: Path, scale: int, path_source: str, preset_id: str | None = None):
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    sidewalks = sidewalk_geometry(work_dir, path_source, roads=None)
    if sidewalks is None or sidewalks.is_empty:
        return None
    corridor = mtbo_corridor_geometry(work_dir, scale, path_source, preset_id)
    if corridor is not None and not corridor.is_empty:
        sidewalks = sidewalks.difference(corridor)
    roads = road_geometry(work_dir, path_source)
    if roads is not None and not roads.is_empty:
        near = roads.buffer(dtm_sidewalks.CORRIDOR_NEAR_M)
        bike = [LineString(c) for c in _load_bike_lines(work_dir) if len(c) >= 2]
        if bike:
            near = near.difference(unary_union(bike).buffer(dtm_sidewalks.CORRIDOR_BIKE_PROTECT_M))
        sidewalks = sidewalks.difference(near)
    width = MTBO_SIDEWALK_MIN_WIDTH_MM * scale / 1000.0
    return _generalized(dtm_sidewalks.wide_parts(sidewalks, width, min_area_m2=width * MTBO_SIDEWALK_MIN_LEN_M), work_dir, scale)


def mtbo_parking_geometry(work_dir: Path, scale: int, path_source: str = "mixed", preset_id: str | None = None):
    """MTBO: velká parkoviště z DTM (od ``MTBO_PARKING_MIN_M2``) mimo koridor silnice (shapely) nebo None."""
    if not MTBO_USE_DTM:
        return None
    return dtm_parking_geometry(work_dir, scale, path_source, preset_id)


def dtm_parking_geometry(work_dir: Path, scale: int, path_source: str = "mixed", preset_id: str | None = None):
    """Les a MTBO: parkoviště z DTM mimo koridor silnice, generalizovaná (shapely) nebo None. S ``MTBO_DTM_PARKING`` /
    ``FOREST_DTM_PARKING`` velká (od ``MTBO_PARKING_MIN_M2``), jinak s ``DTM_PARKING_SIMPLE`` jen jednoduchého tvaru."""
    from shapely.ops import unary_union

    if not parking_path(work_dir).is_file():
        return None
    full = MTBO_DTM_PARKING if (preset_id or "").startswith("mtbo") else FOREST_DTM_PARKING
    if not full and not DTM_PARKING_SIMPLE:
        return None

    def compute():
        geom = parking_geometry(work_dir)
        if geom is None:
            return None
        corridor = dtm_corridor_geometry(work_dir, scale, path_source, corridor_min_drawn_m(preset_id, scale))
        if corridor is not None and not corridor.is_empty:
            geom = geom.difference(corridor)  # část v koridoru kreslí koridor
        polys = [geom] if geom.geom_type == "Polygon" else [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
        if full:
            big = [g for g in polys if g.area >= MTBO_PARKING_MIN_M2]
        else:
            big = [g for g in polys if g.area >= SIMPLE_AREA_MIN_M2 and is_simple_area(g)]
            axes = _corridor_road_axes(work_dir)
            band = axes.buffer(corridor_min_drawn_m(preset_id, scale) / 2.0) if axes is not None else None
            w = SIMPLE_VISIBLE_WIDTH_MM * scale / 1000.0
            a = (SIMPLE_VISIBLE_AREA_MM * scale / 1000.0) ** 2
            osm = _osm_paved_cover(work_dir)  # OSM je základ: z DTM jen to, co OSM nemá

            def legible_part(g):
                own = g.difference(osm) if osm is not None else g
                own = own.buffer(-w / 2.0).buffer(w / 2.0, join_style=2)  # jen části široké aspoň w (bez proužků)
                rest = own.difference(band) if band is not None else own
                rest = rest.buffer(-w / 2.0).buffer(w / 2.0)
                return own if not rest.is_empty and rest.area >= a else None

            big = [p for p in (legible_part(g) for g in big) if p is not None and not p.is_empty]
        return _generalized(unary_union(big), work_dir, scale) if big else None

    return _mtbo_cached(
        "parking", work_dir, scale, path_source, compute, (corridor_min_drawn_m(preset_id, scale), full, DTM_PARKING_SIMPLE)
    )


def mtbo_dtm_area_geometry(work_dir: Path, scale: int, path_source: str = "mixed", preset_id: str | None = None):
    """MTBO: plochy kreslené z DTM (koridor silnice, široké chodníky, velká parkoviště; shapely) nebo None.

    Síť zpevněných ploch z OSM se o ně ořízne, aby se tatáž plocha nekreslila dvakrát.
    """
    from shapely.ops import unary_union

    if not MTBO_USE_DTM:
        return None

    def compute():
        geoms = [
            g
            for g in (
                mtbo_corridor_geometry(work_dir, scale, path_source, preset_id),
                mtbo_sidewalk_geometry(work_dir, scale, path_source, preset_id),
                mtbo_parking_geometry(work_dir, scale, path_source, preset_id),
            )
            if g is not None and not g.is_empty
        ]
        return unary_union(geoms) if geoms else None

    return _mtbo_cached("areas", work_dir, scale, path_source, compute, (corridor_min_drawn_m(preset_id, scale),))


def dtm_area_geometry_for(work_dir: Path, preset_id: str, scale: int, path_source: str = "mixed"):
    """Plochy kreslené z DTM v presetu (shapely) nebo None: MTBO ``mtbo_dtm_area_geometry``, les koridor + parkoviště
    (široké pěší plochy z DTM jsou v lese součástí sítě zpevněných ploch, viz ``osm_paths.with_dtm_walk_areas``)."""
    from shapely.ops import unary_union

    if not dtm_area_preset(preset_id):
        return None
    if preset_id.startswith("mtbo"):
        return mtbo_dtm_area_geometry(work_dir, scale, path_source, preset_id)

    def compute():
        geoms = [
            g
            for g in (
                corridor_geometry_for(work_dir, preset_id, scale, path_source),
                dtm_parking_geometry(work_dir, scale, path_source, preset_id),
            )
            if g is not None and not g.is_empty
        ]
        return unary_union(geoms) if geoms else None

    return _mtbo_cached("forest_areas", work_dir, scale, path_source, compute, (corridor_min_drawn_m(preset_id, scale),))


def corridor_parking_geometry(work_dir: Path):
    """Parkoviště pro koridor: parkoviště z DTM + OSM parkoviště, které z DTM nemá protějšek (shapely) nebo None."""
    from shapely.geometry import shape
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    geoms = []
    dtm_park = dtm_sidewalks.dtm_union(_load_polygons_file(parking_path(work_dir)))
    if dtm_park is not None and not dtm_park.is_empty:
        geoms.append(dtm_park)
    feats_path = work_dir / "osm_paths" / "features.geojson"
    if feats_path.is_file():
        try:
            feats = json.loads(feats_path.read_text(encoding="utf-8")).get("features") or []
        except (OSError, ValueError):
            feats = []
        feats = drop_osm_parking_covered_by_dtm(work_dir, feats)
        for feat in feats:
            geom = feat.get("geometry") or {}
            if (feat.get("properties") or {}).get("kind") == "parking" and geom.get("type") in ("Polygon", "MultiPolygon"):
                try:
                    g = shape(geom)
                    geoms.append(g if g.is_valid else g.buffer(0))
                except (ValueError, TypeError):
                    continue
    return unary_union(geoms) if geoms else None


def corridor_junction_omit(work_dir: Path, corridor, preset_id: str, scale: int, road_ends=None, road_bands=None):
    """Ústí kreslených silnic a cest (road_1..road_4, ne mosty a tunely) v hraně koridoru (shapely) nebo None:
    obrys koridoru se tam nekreslí, ať čára cesty plynule naváže.

    ``road_bands``: kreslené čáry z hotové mapy ``[(osa, půlka šířky m)]`` (``path_clearance.drawn_path_bands``): ústí je pás
    čáry (půlka šířky + 0,3 m, konce o ``JUNCTION_END_TOL_M`` m prodloužené) – okraj se vynechá přesně tam, kde by ho kresba
    čáry překryla, na konci koridoru jen napříč, ne po bocích. ``road_ends`` (starší): kruhy kolem konců čar
    ``[(x, y, půlka šířky m, …)]`` u hrany. Bez obojího se konce odhadnou z OSM os.
    """
    if corridor is None or corridor.is_empty:
        return None
    from shapely.geometry import LineString, Point
    from shapely.ops import unary_union

    boundary = corridor.boundary
    if road_bands is not None:
        from app.pipeline.osm_paths import _extend_ends

        mouths = []
        for band in road_bands:
            coords, half = band[0], band[1]
            if len(coords) < 2:
                continue
            r = half + JUNCTION_EXTRA_M
            line = LineString(coords)
            if line.distance(boundary) > r:
                continue
            mouths.append(LineString(_extend_ends(coords, JUNCTION_END_TOL_M)).buffer(r, cap_style=2))
        return unary_union(mouths) if mouths else None
    if road_ends is not None:
        circles = [Point(e[0], e[1]).buffer(e[2] + JUNCTION_EXTRA_M) for e in road_ends if boundary.distance(Point(e[0], e[1])) <= JUNCTION_END_TOL_M]
        return unary_union(circles) if circles else None

    from app.pipeline import osm_paths as op
    from app.pipeline.dtm_sidewalks import clip_outside, trim_along_corridor

    boundary = corridor.boundary
    bands: dict[float, object] = {}
    circles = []
    for feat in op._paths_features_for_network(work_dir):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        base = op.path_draw_highway(hw)
        if (
            geom.get("type") != "LineString"
            or len(coords) < 2
            or base not in JUNCTION_BASES
            or op.is_bridge_highway(hw)
            or op.is_tunnel_highway(hw)
        ):
            continue
        w = op.drawn_symbol_width_m(base, preset_id, scale)
        # stejné kusy čáry jako při kreslení (``build_osm_path_parts``): mimo koridor a bez úseků podél hrany
        band = bands.get(round(w, 3))
        if band is None:
            band = bands[round(w, 3)] = corridor.buffer(w / 2)
        pieces = [
            seg for part in clip_outside(coords, corridor) for seg in trim_along_corridor(part, corridor, w, band=band, boundary=boundary)
        ]
        r = w / 2 + JUNCTION_EXTRA_M
        for seg in pieces:
            for pt in (Point(seg[0]), Point(seg[-1])):
                if boundary.distance(pt) <= 0.1:
                    circles.append(pt.buffer(r))
    return unary_union(circles) if circles else None


def corridor_shared_edge_zone(work_dir: Path, preset_id: str, scale: int, path_source: str = "mixed"):
    """Pás ``CORRIDOR_SHARED_EDGE_M`` m kolem koridoru (shapely) nebo None: okraj přiléhající zpevněné plochy se v něm nekreslí.
    Ve sjednoceném režimu (``paved_surface``) None – koridor je součástí sítě a samostatný okraj nemá."""
    from app.pipeline.paved_surface import unified

    if unified(preset_id):
        return None
    corridor = corridor_geometry_for(work_dir, preset_id, scale, path_source)
    if corridor is None or corridor.is_empty:
        return None
    return corridor.buffer(CORRIDOR_SHARED_EDGE_M)


def _corridor_adjacent_paved(work_dir: Path, corridor, preset_id: str, scale: int, path_source: str):
    """Zpevněné plochy z DTM mimo koridor do ``CORRIDOR_SHARED_EDGE_M`` m od něj (parkoviště, MTBO chodníky; shapely) nebo None.

    OSM síť ne: její okraj se místy nekreslí (nástupiště, napojení silnice), obrys koridoru by tam zůstal otevřený.
    """
    if corridor is None or corridor.is_empty:
        return None
    from shapely.ops import unary_union

    sidewalks = mtbo_sidewalk_geometry(work_dir, scale, path_source, preset_id) if preset_id.startswith("mtbo") else None
    areas = [
        g
        for g in (
            dtm_parking_geometry(work_dir, scale, path_source, preset_id),
            sidewalks,  # MTBO: pěší a zpevněné plochy z DTM (ulice bez silnice v DTM)
        )
        if g is not None and not g.is_empty
    ]
    if not areas:
        return None
    h = CORRIDOR_SHARED_EDGE_M
    outside = unary_union(areas).difference(corridor)
    outside = outside.buffer(-h, join_style=2).buffer(h, join_style=2)  # pruhy podél hrany (zbytky ořezu) se nepočítají
    near = corridor.buffer(h)
    pieces = [g for g in getattr(outside, "geoms", [outside]) if g.geom_type == "Polygon" and g.intersects(near)]
    return unary_union(pieces) if pieces else None


def build_mtbo_corridor_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
    road_ends=None,
    road_bands=None,
) -> list[OomObjectPart]:
    """MTBO a les: silnice s přilehlými chodníky jednou plochou (výplň 501.1) + obrys (MTBO obrubník 501.100, les 501.2).

    Jen tam, kde je koridor dost široký (viz ``dtm_sidewalks.road_corridor``); užší silnice kreslí
    čára 502.x z OSM cest. Čáry 502.x se uvnitř koridoru nekreslí (``build_osm_path_parts``).
    ``road_ends``: konce kreslených čar z hotové mapy (viz ``corridor_junction_omit``). Na hranici s přiléhající
    zpevněnou plochou (parkoviště z DTM, síť OSM) se okraj nekreslí, plochy tak splynou.
    """
    from app.pipeline.paved_surface import unified

    if not dtm_area_preset(preset_id) or unified(preset_id):
        return []  # sjednocený režim: koridor je v síti zpevněných ploch (``paved_surface``)
    corridor = corridor_geometry_for(work_dir, preset_id, scale, path_source)
    mtbo = preset_id.startswith("mtbo")
    edge_lines = None
    adjacent = _corridor_adjacent_paved(work_dir, corridor, preset_id, scale, path_source)
    if adjacent is not None:
        # obrys po hranici koridoru sloučeného s přiléhajícími plochami: společná hranice bez okraje, u rohu navazuje
        from shapely.ops import unary_union

        c = CORRIDOR_SHARED_EDGE_M / 2
        merged = unary_union([corridor, adjacent]).buffer(c, join_style=2).buffer(-c, join_style=2)
        edge_lines = merged.boundary.intersection(corridor.buffer(EDGE_LINES_REACH_M))
    return _geometry_part(
        corridor,
        edge_omit=corridor_junction_omit(work_dir, corridor, preset_id, scale, road_ends, road_bands),
        edge_lines=edge_lines,
        name="MTBO – silnice s chodníky (koridor)" if mtbo else "Les – silnice s chodníky z DTM (koridor)",
        code="501.0" if mtbo else "501.1",
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
        outline_separate=True,
        **({} if mtbo else {"fill_code": "501.1", "edge_code": "501.2"}),
    )


def dtm_sidewalks_union(polys):
    from app.pipeline import dtm_sidewalks

    return dtm_sidewalks.dtm_union(polys) if polys else None


def _osm_water_geometry(work_dir: Path):
    """Vodní plochy z OSM (``water_body``) jako shapely geometrie nebo None (voda pod mostem)."""
    from app.pipeline import osm_paths as op

    try:
        return op.osm_water_area_geometry(work_dir)
    except Exception:
        return None


def bridge_entrance_edge_lines(work_dir: Path, path_source: str = "mixed") -> list[list[tuple[float, float]]]:
    """Hrany 512.100 pod mosty z DTM (S-JTSK): přes chodník pod mostem, jinak přes silnici (viz ``dtm_bridges``); + OSM lávky."""
    from app.pipeline import dtm_bridges, dtm_sidewalks, osm_bridge_decks

    edges = list(osm_bridge_decks.osm_entrance_edges(work_dir))
    foot = dtm_bridges.footprint(dtm_deck_levels(work_dir))
    if foot is None:
        return edges
    sw_polys, road_polys = classified_polygons(work_dir, path_source)
    edges = dtm_bridges.entrance_edges(foot, dtm_sidewalks.dtm_union(sw_polys), dtm_sidewalks.dtm_union(road_polys)) + edges
    # průchody podle čar cest pod mostem, které plochy z DTM nezachytily (cesta podél řeky, silnice pod ostrým úhlem)
    return edges + dtm_bridges.line_entrance_edges(foot, _lines_under_bridges(work_dir), edges)


def _lines_under_bridges(work_dir: Path) -> list[tuple[object, float]]:
    """Čáry cest na úrovni 0 (OSM, bez mostů a tunelů) se šířkou kresby (m) pro průchody pod mosty z DTM."""
    from app.pipeline import osm_bridge_decks
    from app.pipeline import osm_paths as op

    return [
        (line, op.drawn_width_m(hw))
        for line, hw in osm_bridge_decks._read_lines(work_dir)
        if not op.is_bridge_highway(hw) and not op.is_tunnel_highway(hw)
    ]


def _bridge_lower_surfaces(work_dir: Path, sw_polys, road_polys) -> list:
    """Spodní zpevněné plochy pod mosty (chodníky, silnice, parkoviště z DTM + OSM čáry pod lávkami); bez mostovek lávek."""
    from app.pipeline import osm_bridge_decks

    sources = osm_bridge_decks.deck_sources(work_dir)  # chodník, který tvoří mostovku lávky, není pod mostem
    out = []
    for g in (
        dtm_sidewalks_union(sw_polys),
        dtm_sidewalks_union(road_polys),
        dtm_sidewalks_union(_load_polygons_file(parking_path(work_dir))),
    ):
        if g is not None and sources is not None:
            g = g.difference(sources)
        if g is not None and not g.is_empty:
            out.append(g)
    osm_lower = osm_bridge_decks.osm_lower_paved(work_dir)
    if osm_lower is not None and not osm_lower.is_empty:
        out.append(osm_lower)
    return out


def build_dtm_bridge_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Mosty z DTM (jen sprint): mostovka po úrovních barvou povrchu + hrany 512.100 pod mostem.

    Chodníkové mostovky 501.0, silniční 501.20 (úrovně od nejnižší; vyšší úroveň vystřihuje nižší).
    Hrany 512.100 jsou orientované tak, že vnitřek mostu leží vlevo od směru kreslení.
    """
    from app.pipeline.osm_paths import _path_object

    if not preset_id.startswith("sprint"):
        return []
    from app.pipeline import dtm_bridges

    levels = deck_levels(work_dir)
    if not levels:
        return []

    kw = dict(
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
    )
    parts: list[OomObjectPart] = []
    # Části mostů nad spodní zpevněnou plochou kreslí celé 512.311 (a obrys 501.100), ne mostovka 501.0 / 501.20.
    # Nad vodou se křížení úrovní nekreslí (pod mostem se neběží): mostovka tam má barvu svého povrchu.
    foot0 = dtm_bridges.footprint(levels)
    sw_polys0, road_polys0 = classified_polygons(work_dir, path_source)
    paved_parts0 = _bridge_lower_surfaces(work_dir, sw_polys0, road_polys0)
    from shapely.ops import unary_union as _uu0

    lower0 = dtm_bridges.lower_level_areas(foot0, _uu0(paved_parts0) if paved_parts0 else None, _osm_water_geometry(work_dir))
    covered = lower0.get("paved")
    for level in sorted(levels):
        for key, code, label in (("light", "501.0", "chodník 501.0"), ("heavy", ROAD_CODE, "silnice 501.20")):
            geom = levels[level][key]
            if geom is not None and covered is not None:
                geom = geom.difference(covered)  # tuto část mostu kreslí 512.3xx (níže)
            if geom is None or geom.is_empty:
                continue
            polys = [geom] if geom.geom_type == "Polygon" else [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
            polys = [g for g in polys if g.area >= dtm_bridges.MIN_DECK_AREA_M2]
            if not polys:
                continue
            from shapely.ops import unary_union

            parts.extend(
                _geometry_part(
                    unary_union(polys),
                    name=f"Mosty (DTM) úr. +{level} – {label}",
                    code=code,
                    **kw,
                )
            )
    # Křížení úrovní: spodní zpevněná plocha pod mostem symbolem 512.311 (bílý základ + barva spodní plochy).
    if covered is not None:
        outline_lines = [g for lv in levels.values() if lv["all"] is not None for g in [lv["all"].intersection(covered)] if not g.is_empty]
        if outline_lines:
            parts.extend(
                _outline_part(
                    _uu0(outline_lines),
                    name="Mosty (DTM) – obrys mostu (501.100)",
                    code=EDGE_CODE,
                    **kw,
                )
            )
    if covered is not None:
        parts.extend(
            _geometry_part(covered, name="Mosty (DTM) – nižší úroveň, zpevněná plocha 512.311", code=dtm_bridges.LOWER_PAVED_CODE, **kw)
        )
    edge_idx = symbol_index_for_code(preset_id, scale, "512.100")
    if edge_idx is not None:
        objects: list[str] = []
        for line in bridge_entrance_edge_lines(work_dir, path_source):
            for piece in clip_polyline(line, clip_bounds) if clip_bounds else [line]:
                mapped = [
                    projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                    for x, y in piece
                ]
                obj = _path_object(edge_idx, mapped)
                if obj:
                    objects.append(obj)
        if objects:
            parts.append(OomObjectPart(name="Hrany pod mosty (DTM, 512.100)", objects_xml="\n".join(objects), count=len(objects)))
    return parts


def build_dtm_sidewalk_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Chodníky (sprint, MTBO) jako jedna plocha 501.0: DTM tvar + doplňky z OSM / ZABAGED, ořezaná o silnice.

    Sprint: přilehlý chodník u silnice se sloučí do společné zpevněné plochy (viz ``build_dtm_road_parts``);
    zde zůstane jen část mimo silnici. MTBO: jen široké části mimo silnice a koridor
    (``mtbo_sidewalk_geometry``), obrys zvlášť čárou 501.100.
    """
    if mtbo_dtm_off(preset_id):
        return []
    if preset_id.startswith("mtbo"):
        from app.pipeline.paved_surface import unified

        if unified(preset_id):
            return []  # sjednocený režim: chodníky z DTM jsou v síti zpevněných ploch
        return _geometry_part(
            mtbo_sidewalk_geometry(work_dir, scale, path_source, preset_id),
            name="MTBO – chodníky a zpevněné cesty z DTM",
            code="501.0",
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation_deg,
            clip_bounds=clip_bounds,
            outline_separate=True,
            edge_omit=corridor_shared_edge_zone(work_dir, preset_id, scale, path_source),  # s koridorem splývá
        )
    if not preset_id.startswith("sprint") or not dtm_owns_sidewalks(work_dir):
        return []
    kw = dict(
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
    )
    from app.pipeline.sprint_narrow import minus_zone, narrow_line_zone

    narrow = narrow_line_zone(work_dir, path_source, preset_id, scale)  # úzký pás kreslí čára OSM
    merged = _sprint_merged_road_sidewalk(work_dir, path_source)
    if merged is not None:
        _fill, _interface, rest = merged
        rest = minus_zone(rest, narrow)
        if rest is None or rest.is_empty:
            return []
        # Jen kusy bez dotyku se sloučenou plochou (navazující jsou v ní, ``_absorb_touching``); 501.1 + 501.100 jako ona.
        return _geometry_part(
            rest,
            edge_exclude=deck_footprint_geometry(work_dir),
            name="Chodníky mimo silnici (DTM + OSM)",
            code="501.0",
            outline_separate=True,
            **kw,
        )
    geom = sidewalk_geometry(
        work_dir,
        path_source,
        roads=road_geometry(work_dir, path_source, osm_residue=False),
        cut_decks=True,
    )
    geom = minus_zone(geom, narrow)
    return _geometry_part(
        geom,
        edge_exclude=deck_footprint_geometry(work_dir),
        name="Chodníky (DTM + OSM)",
        code="501.0",
        **kw,
    )


def build_dtm_parking_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Parkoviště a odstavné plochy z DTM jako samostatná část.

    Sprint: 501.0, ořezaná o silnice a chodníky. Les a MTBO: jen velká parkoviště (od ``MTBO_PARKING_MIN_M2``)
    mimo koridor, generalizovaná, výplní 501.1 s okrajem 501.2 jako OSM zpevněné plochy.
    """
    if mtbo_dtm_off(preset_id):
        return []
    if dtm_area_preset(preset_id):
        from app.pipeline.paved_surface import unified

        if not parking_path(work_dir).is_file() or unified(preset_id):
            return []  # sjednocený režim: parkoviště z DTM jsou v síti zpevněných ploch
        from app.pipeline.osm_paths import paved_edge_code

        return _geometry_part(
            dtm_parking_geometry(work_dir, scale, path_source, preset_id),
            name="DTM – velká parkoviště",
            code="501.1",
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation_deg,
            clip_bounds=clip_bounds,
            outline_separate=True,
            fill_code="501.1",
            edge_code=paved_edge_code(preset_id),
            edge_omit=corridor_shared_edge_zone(work_dir, preset_id, scale, path_source),
        )
    if not preset_id.startswith("sprint") or not parking_path(work_dir).is_file():
        return []
    roads = road_geometry(work_dir, path_source, osm_residue=False)
    sidewalks = sidewalk_geometry(work_dir, path_source, roads=roads) if dtm_owns_sidewalks(work_dir) else None
    return _geometry_part(
        parking_geometry(work_dir, roads, sidewalks, cut_decks=True),
        edge_exclude=deck_footprint_geometry(work_dir),
        name="DTM – parkoviště (501.0)",
        code="501.0",
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
    )


def build_dtm_driveway_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Zpevněné nájezdy z DTM (``NajezdPlocha``) jako samostatná část 501.0, jen sprint.

    Ořežou se o silnice, chodníky a parkoviště z DTM (ty kreslí vlastní části) a o mostovky. Les a MTBO beze změny.
    """
    from app.pipeline import dtm_sidewalks

    if not preset_id.startswith("sprint") or not driveways_path(work_dir).is_file():
        return []
    geom = dtm_sidewalks.dtm_union(_load_polygons_file(driveways_path(work_dir)))
    if geom is None or geom.is_empty:
        return []
    roads = road_geometry(work_dir, path_source, osm_residue=False)
    sidewalks = sidewalk_geometry(work_dir, path_source, roads=roads) if dtm_owns_sidewalks(work_dir) else None
    parking = parking_geometry(work_dir) if parking_path(work_dir).is_file() else None
    for other in (roads, sidewalks, parking):
        if other is not None and not other.is_empty:
            geom = geom.difference(other)
    geom = _minus_decks(geom, work_dir)
    if geom is None or geom.is_empty:
        return []
    return _geometry_part(
        geom,
        edge_exclude=deck_footprint_geometry(work_dir),
        name="DTM – nájezdy (501.0)",
        code="501.0",
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
    )


# DTM plocha komunikace, ve které OSM vede jen nezpevněnou cestu (štěrková lesní / lyžařská cesta,
# way/256370567), se nekreslí jako silnice 501 – kreslí ji čára OSM. Nezpevněná = ``highway`` po refine
# bez zpevněného surface (zpevněný track je už ``road_*``); ``track_fast`` (grade1) se počítá jako silnice.
UNPAVED_TRACK_BASES = frozenset({"track", "track_slow", "path", "path_major", "bridleway"})
UNPAVED_TRACK_MIN_M = 20.0
# OSM silnice uvnitř plochy smí mít nejvýš tolik délky nezpevněné cesty (napojení na křižovatce).
UNPAVED_TRACK_ROAD_SHARE = 0.25


def drop_unpaved_track_roads(
    work_dir: Path, path_source: str, polys: list[list[list[tuple[float, float]]]]
) -> list[list[list[tuple[float, float]]]]:
    """Plochy silnic z DTM bez těch, ve kterých OSM vede jen nezpevněnou cestu (ne silnici)."""
    from shapely.geometry import LineString, Polygon
    from shapely.strtree import STRtree

    from app.pipeline import osm_paths as op

    if not polys:
        return polys
    src = path_source
    if op.resolve_path_source(path_source) != op.PATH_SOURCE_ZABAGED and (work_dir / "osm_paths" / "paths_osm.geojson").is_file():
        src = op.PATH_SOURCE_OSM
    unpaved, roads = [], []
    for feat in _path_features(work_dir, src):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        line = LineString([(float(c[0]), float(c[1])) for c in coords])
        if is_surface_road(hw) or hw == "track_fast":
            roads.append(line)  # zpevněná polní cesta (grade1) drží plochu jako silnice
        elif not op.is_bridge_highway(hw) and not op.is_tunnel_highway(hw) and hw in UNPAVED_TRACK_BASES:
            unpaved.append(line)
    if not unpaved:
        return polys
    unpaved_tree = STRtree(unpaved)
    road_tree = STRtree(roads) if roads else None
    out = []
    for rings in polys:
        try:
            poly = Polygon(rings[0], rings[1:])
            if not poly.is_valid:
                poly = poly.buffer(0)
        except (ValueError, TypeError):
            out.append(rings)
            continue
        inside_unpaved = sum(unpaved[i].intersection(poly).length for i in unpaved_tree.query(poly))
        inside_road = (
            sum(roads[i].intersection(poly).length for i in road_tree.query(poly)) if road_tree is not None else 0.0
        )
        if inside_unpaved >= UNPAVED_TRACK_MIN_M and inside_road <= UNPAVED_TRACK_ROAD_SHARE * inside_unpaved:
            continue
        out.append(rings)
    return out


def classified_polygons(work_dir: Path, path_source: str):
    """Viz ``_classified_polygons``; v rámci jobu se počítá jednou, volající dostanou vlastní seznamy."""
    sidewalks, roads = _classified_polygons_memo(work_dir, path_source)
    return [[list(r) for r in p] for p in sidewalks], [[list(r) for r in p] for p in roads]


@_job_memo
def _classified_polygons_memo(work_dir: Path, path_source: str):
    """Neměnná kopie (n-tice) – volající nemohou změnit paměť."""
    sidewalks, roads = _classified_polygons(work_dir, path_source)
    return (
        tuple(tuple(tuple(r) for r in p) for p in sidewalks),
        tuple(tuple(tuple(r) for r in p) for p in roads),
    )


def _classified_polygons(
    work_dir: Path, path_source: str
) -> tuple[list[list[list[tuple[float, float]]]], list[list[list[tuple[float, float]]]]]:
    """``(chodníky, silnice)`` z DTM po přeřazení chybně zařazených ploch.

    ``ChodnikPlocha`` s OSM silnicemi uvnitř (viz ``dtm_sidewalks.reclassify_sidewalks_as_roads``)
    se bere jako silnice; v mixed se počítají i OSM silnice, které kresbu přenechaly ZABAGED (``paths_osm``).
    """
    import logging

    from app.pipeline import dtm_sidewalks

    sidewalks = _load_sidewalk_polygons(work_dir)
    roads = _load_road_polygons(work_dir)
    if sidewalks:
        from app.pipeline import osm_paths as op

        # mixed: OSM silnice nahrazené ZABAGED Ulice v ``paths_mixed`` chybí, o zařazení plochy rozhoduje i tak OSM
        src = path_source
        if op.resolve_path_source(path_source) != op.PATH_SOURCE_ZABAGED and (work_dir / "osm_paths" / "paths_osm.geojson").is_file():
            src = op.PATH_SOURCE_OSM
        road_lines, _widths = road_osm_lines(work_dir, src)
        sidewalks, moved = dtm_sidewalks.reclassify_sidewalks_as_roads(sidewalks, road_lines)
        if moved:
            roads = roads + moved
            logging.getLogger(__name__).info(
                "DTM: %s ploch chodníků s OSM silnicí uvnitř přeřazeno mezi silnice", len(moved)
            )
    return sidewalks, drop_unpaved_track_roads(work_dir, path_source, roads)


def is_surface_road(highway: str) -> bool:
    """Silnice na povrchu (``road_1..4``; ne most, tunel)."""
    from app.pipeline import osm_paths as op

    return (
        op.path_draw_highway(highway).startswith("road_")
        and not op.is_bridge_highway(highway)
        and not op.is_tunnel_highway(highway)
    )


def road_osm_lines(
    work_dir: Path, path_source: str
) -> tuple[list[list[tuple[float, float]]], list[float]]:
    """Osy silnic z OSM (podle zdroje cest) a šířky jejich kresby (m)."""
    from app.pipeline import osm_paths as op

    lines, widths = [], []
    for feat in _path_features(work_dir, path_source):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        if is_surface_road(hw):
            lines.append([(float(x), float(y)) for x, y in coords])
            widths.append(op.drawn_width_m(hw))
    return lines, widths


def build_dtm_road_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Silnice (jen sprint) jako plocha: DTM tvar + doplňky z OSM.

    Je-li vedle silnice chodník, sloučí se do výplně 501.1 (bez okraje) + vnější obrys a rozhraní
    chodník×silnice čárou 501.100. Jinak zůstává těžký provoz 501.20.
    """
    if not preset_id.startswith("sprint") or not (dtm_owns_roads(work_dir) or dtm_owns_sidewalks(work_dir)):
        return []
    kw = dict(
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
    )
    from app.pipeline.sprint_narrow import minus_zone, narrow_line_zone

    narrow = narrow_line_zone(work_dir, path_source, preset_id, scale)  # úzký pás kreslí čára OSM
    merged = _sprint_merged_road_sidewalk(work_dir, path_source)
    if merged is not None:
        fill, interface, _rest = merged
        fill = minus_zone(fill, narrow)
        interface = minus_zone(interface, narrow)
        parts = _geometry_part(
            fill,
            edge_exclude=deck_footprint_geometry(work_dir),
            name="Silnice s chodníkem (DTM + OSM, 501.1)",
            code="501.0",
            outline_separate=True,
            **kw,
        )
        if interface is not None and not interface.is_empty:
            parts.extend(
                _lines_part(
                    interface,
                    name="Rozhraní chodník×silnice (501.100)",
                    code=EDGE_CODE,
                    **kw,
                )
            )
        return parts
    return _geometry_part(
        minus_zone(road_geometry(work_dir, path_source, cut_decks=True, osm_residue=False), narrow),
        edge_exclude=deck_footprint_geometry(work_dir),
        name="Silnice (DTM + OSM)",
        code=ROAD_CODE,
        **kw,
    )


def dtm_cover_geometry(work_dir: Path, buffer_m: float | None = None):
    """Plochy chodníků a silnic z DTM rozšířené o ``buffer_m`` (výchozí ``OSM_COVER_M``; shapely) nebo None.

    Čáry cest se o ně ořežou, aby se uvnitř ploch nekreslily podruhé; s ``buffer_m=0`` končí přesně na hraně.
    """
    from shapely.ops import unary_union

    from app.pipeline import dtm_sidewalks

    parts = []
    road_polys = drop_unpaved_track_roads(work_dir, "mixed", _load_road_polygons(work_dir))
    for polys in (_load_sidewalk_polygons(work_dir), road_polys):
        dtm = dtm_sidewalks.dtm_union(polys)
        if dtm is not None and not dtm.is_empty:
            parts.append(dtm)
    if not parts:
        return None
    grow = dtm_sidewalks.OSM_COVER_M if buffer_m is None else buffer_m
    union = unary_union(parts)
    return union.buffer(grow) if grow else union


def start_dtm_prefetch(
    work_dir: Path,
    bbox_wgs84: tuple[float, float, float, float],
    *,
    log=None,
    force: bool = False,
    source: str = "cz_dtm",
) -> DtmPrefetch:
    """Příprava dat technické mapy na pozadí: ``cz_dtm`` (DMVS ČÚZK) nebo obdoba z ``technical_maps`` (BGT, AV)."""
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dtm-dl")
    # Příznak přes Event: vlákno může skončit dřív, než se vytvoří DtmPrefetch (dřív se pak ``failed`` ztratil).
    failed = threading.Event()
    from app.pipeline.technical_maps import foreign

    spec = foreign(source)
    if spec is not None:
        prepare, task_name = spec.prepare_fn(), spec.background
    else:
        prepare, task_name = prepare_dtm_fences, "Data DTM kraje"

    def _run() -> Path | None:
        t0 = time.monotonic()
        try:
            with background_task(log, task_name) as task:
                try:
                    out = prepare(work_dir, bbox_wgs84, log=log, force=force)
                except Exception as exc:  # výpadek DMVS / poškozený balík nesmí shodit job
                    # Na pozadí „nedostupné“, ne „selhalo“: bez DTM se kreslí z OSM a ZABAGED (problém hlásí
                    # jen souhrn DTM u sprintu, dtm_summary.finalize_summary).
                    task.state = "nedostupné"
                    if log:
                        log(f"DTM: ploty přeskočeny ({type(exc).__name__}: {exc})")
                    if spec is not None:
                        # Mimo Česko: výpadek technické mapy země do souhrnu jobu (kresba jen z OSM), ne jen do logu.
                        log_issue(log, f"Technická mapa {spec.short}: nedostupná, kreslí se z OSM ({type(exc).__name__})")
                    build_stats.note_background("dtm", failed=True)
                    failed.set()
                    return None
                if out is None:
                    task.state = "nedostupné"
                return out
        finally:
            build_stats.note_background("dtm", seconds=time.monotonic() - t0)

    if log:
        log(f"Start přípravy {spec.short} na pozadí." if spec is not None else "Start přípravy DTM (ploty) na pozadí.")
    prefetch = DtmPrefetch(executor.submit(_run), executor)
    prefetch._failed = failed
    return prefetch


def _load_fence_data(
    work_dir: Path,
) -> tuple[list[tuple[str, list[tuple[float, float]]]], list[list[tuple[float, float]]]]:
    """``(ploty, obrysy oplocení k vyplnění olivou)`` z ``fences.json``."""
    path = fences_path(work_dir)
    if not path.is_file():
        return [], []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    lines = []
    for f in data.get("fences") or []:
        coords = [(float(x), float(y)) for x, y in f.get("coords") or []]
        if len(coords) >= 2:
            lines.append((str(f.get("code") or dtm_fences.CODE_FENCE), coords))
    fills = []
    for ring in data.get("fills") or []:
        pts = [(float(x), float(y)) for x, y in ring]
        if len(pts) >= 4:
            fills.append(pts)
    return lines, fills


def _load_dubious_fences(work_dir: Path) -> list[tuple[str, list[tuple[float, float]]]]:
    """Podezřelé ploty vynechané při přípravě (``fences.json`` → ``dubious``)."""
    try:
        data = json.loads(fences_path(work_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for f in data.get("dubious") or []:
        coords = [(float(x), float(y)) for x, y in f.get("coords") or []]
        if len(coords) >= 2:
            out.append((str(f.get("code") or dtm_fences.CODE_FENCE), coords))
    return out


# Podezřelý plot (neznámý původ, hranice jiného objektu) se vrátí, když z aspoň ``FENCE_OLIVE_EDGE_SHARE`` délky leží do
# ``FENCE_OLIVE_EDGE_TOL_M`` m od okraje kreslené olivy (zahrada, zastavěná plocha …) – je to hranice soukromého pozemku.
FENCE_OLIVE_EDGE_TOL_M = 0.5
FENCE_OLIVE_EDGE_SHARE = 0.8


def fences_on_olive_edge(
    lines: list[tuple[str, list[tuple[float, float]]]], olive, *, tol_m: float = FENCE_OLIVE_EDGE_TOL_M, share: float = FENCE_OLIVE_EDGE_SHARE
) -> list[tuple[str, list[tuple[float, float]]]]:
    """Ploty ležící na okraji olivy ``olive`` (shapely; prázdná = žádné)."""
    from shapely.geometry import LineString

    if olive is None or olive.is_empty:
        return []
    zone = olive.boundary.buffer(tol_m)
    out = []
    for code, ln in lines:
        g = LineString(ln)
        if g.length > 0 and g.intersection(zone).length >= share * g.length:
            out.append((code, ln))
    return out


# Plot, který z aspoň ``SPRINT_FENCE_INSIDE_OLIVE_SHARE`` délky leží uvnitř kreslené olivy dál než
# ``SPRINT_FENCE_INSIDE_OLIVE_M`` m od jejího okraje (oliva po obou stranách), je dělicí plot zahrad uvnitř olivového bloku.
# Sprint od 2.36.0, les a MTBO od 3.6.2 (Petr 2026-11-02) – tam navíc zůstává plot souběžný s kreslenou cestou.
SPRINT_FENCE_INSIDE_OLIVE_M = 1.5
SPRINT_FENCE_INSIDE_OLIVE_SHARE = 0.8
# Les a MTBO: pás kolem osy kreslené cesty, ve kterém plot uvnitř olivy platí za okrajový (m navíc k požadovanému
# odstupu plotu od cesty z ``path_clearances``) – plot podél ulice uvnitř obce zůstane.
NONSPRINT_FENCE_PATH_KEEP_M = 3.0


# Sprint: plot přes plochu chodníku z DTM (dál než tolik m od okraje) se na ní přeruší – chodník tudy prochází
# (Trnkovo nám.). OSM plot celý (povrch z DTM má přednost), plot z DTM jen v krátkých přechodech napříč chodníkem
# (do ``SPRINT_DTM_FENCE_CROSSING_MAX_M``); delší souběh s chodníkem je posun dat a plot zůstává.
SPRINT_OSM_FENCE_SIDEWALK_INSET_M = 0.3
SPRINT_DTM_FENCE_CROSSING_MAX_M = 6.0


def cut_fences_in_sidewalks(
    lines: list[tuple[str, list[tuple[float, float]]]],
    osm_keys: set,
    sidewalks,
    *,
    inset_m: float = SPRINT_OSM_FENCE_SIDEWALK_INSET_M,
    crossing_max_m: float = SPRINT_DTM_FENCE_CROSSING_MAX_M,
    min_piece_m: float = 1.5,
) -> list[tuple[str, list[tuple[float, float]]]]:
    """Ploty přerušené na ploše chodníků ``sidewalks`` (shapely); ``osm_keys`` = souřadnice čar z OSM."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    if sidewalks is None or sidewalks.is_empty:
        return lines
    core = sidewalks.buffer(-inset_m)
    if core.is_empty:
        return lines
    out: list[tuple[str, list[tuple[float, float]]]] = []
    for code, ln in lines:
        if len(ln) < 2:
            continue
        if _line_key(ln) in osm_keys:
            out.extend(cut_fences_by_buildings([(code, ln)], core, min_piece_m))
            continue
        inside = LineString(ln).intersection(core)
        crossings = [g for g in getattr(inside, "geoms", [inside]) if g.geom_type == "LineString" and 0 < g.length <= crossing_max_m]
        if not crossings:
            out.append((code, ln))
            continue
        out.extend(cut_fences_by_buildings([(code, ln)], unary_union([g.buffer(0.05) for g in crossings]), min_piece_m))
    return out


def _fills_outside_sidewalks(fill_rings, sidewalks, min_area_m2: float = 1.0):
    """Výplně oplocení jako ``[vnější obrys, díry …]``; se ``sidewalks`` (sprint) bez ploch chodníků z DTM – chodník
    oplocením prochází, oliva se přes něj nekreslí (Trnkovo nám., hřiště)."""
    if sidewalks is None or sidewalks.is_empty:
        return [[r] for r in fill_rings]
    from shapely.geometry import Polygon

    out = []
    for ring in fill_rings:
        try:
            poly = Polygon(ring).buffer(0)
            if not poly.intersects(sidewalks):
                out.append([ring])
                continue
            rest = poly.difference(sidewalks)
        except Exception:  # výplň se kreslí, jak byla
            out.append([ring])
            continue
        for p in getattr(rest, "geoms", [rest]):
            if p.geom_type == "Polygon" and p.area >= min_area_m2:
                out.append([list(p.exterior.coords)] + [list(r.coords) for r in p.interiors])
    return out


def _line_key(ln) -> frozenset:
    """Klíč čáry nezávislý na směru (ploty se otáčejí čárkami k olivě)."""
    pts = tuple((round(float(x), 2), round(float(y), 2)) for x, y in ln)
    return frozenset({pts, pts[::-1]})


def drop_fences_inside_olive(
    lines: list[tuple[str, list[tuple[float, float]]]],
    olive,
    *,
    inset_m: float = SPRINT_FENCE_INSIDE_OLIVE_M,
    share: float = SPRINT_FENCE_INSIDE_OLIVE_SHARE,
    keep_zone=None,
    cut: bool = False,
    min_piece_m: float = 3.0,
) -> list[tuple[str, list[tuple[float, float]]]]:
    """Ploty bez těch, které leží uvnitř olivy ``olive`` (shapely) dál než ``inset_m`` od okraje; ploty na okraji zůstávají.

    ``keep_zone`` (shapely, les a MTBO: pás kreslených cest) se z vnitřku olivy vyjme – plot v něm platí za okrajový.
    ``cut`` (les a MTBO): z každého plotu se vyřízne část uvnitř olivy a zůstanou jen kusy na okraji (od ``min_piece_m``),
    takže zmizí i krátké výběžky plotů od okraje dovnitř bloku, které sdílené kritérium podílu délky nechá."""
    from shapely.geometry import LineString

    if olive is None or olive.is_empty:
        return lines
    core = olive.buffer(-inset_m)
    if keep_zone is not None and not keep_zone.is_empty and not core.is_empty:
        core = core.difference(keep_zone)
    if core.is_empty:
        return lines
    if cut:
        return cut_fences_by_buildings(lines, core, min_piece_m)
    out = []
    for code, ln in lines:
        g = LineString(ln) if len(ln) >= 2 else None
        if g is not None and g.length > 0 and g.intersection(core).length >= share * g.length:
            continue
        out.append((code, ln))
    return out


def _fence_path_keep_zone(work_dir: Path, path_source: str, preset_id: str, scale: int, extra_m: float = NONSPRINT_FENCE_PATH_KEEP_M):
    """Pás kolem os kreslených cest (odstup plotu podle symbolu + ``extra_m``); bez cest ``None``."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    bands = [
        LineString(c).buffer(need + extra_m)
        for c, need in path_clearances(work_dir, path_source, preset_id=preset_id, scale=scale)
        if len(c) >= 2
    ]
    return unary_union(bands) if bands else None


def load_fence_lines(work_dir: Path) -> list[tuple[str, list[tuple[float, float]]]]:
    return _load_fence_data(work_dir)[0]


def path_clearances(
    work_dir: Path, path_source: str, *, preset_id: str = "", scale: int = 0
) -> list[tuple[list[tuple[float, float]], float]]:
    """Osy kreslených cest a požadovaná vzdálenost osy plotu od nich (m).

    Sprint (a bez ``preset_id``): černě kreslené cesty (pěšina, chodník, schody …) mají mezeru
    navíc; u asfaltových (silnice, zpevněná cyklostezka) stačí plot nezasahovat do osy – dotyk
    s okrajem je menší problém. Les a MTBO: podle skutečné šířky symbolů v měřítku mapy –
    půlka symbolu cesty + půlka čáry plotu + mezera ``NONSPRINT_PATH_GAP_MM``, aby byl plot
    vedle cesty čitelný. Tunely se přeskakují.
    """
    from app.pipeline import osm_paths as op

    src = op.resolve_path_source(path_source)
    name = {
        op.PATH_SOURCE_ZABAGED: "paths_bridges.geojson",
        op.PATH_SOURCE_OSM: "paths_osm.geojson",
    }.get(src, "paths_mixed.geojson")
    gj_path = work_dir / "osm_paths" / name
    if not gj_path.is_file():
        gj_path = work_dir / "osm_paths" / "paths.geojson"
    if not gj_path.is_file():
        return []
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if preset_id and not preset_id.startswith("sprint") and scale > 0:
        from app.pipeline.oom_symbol_map import symbol_width_mm

        m_per_mm = scale / 1000.0
        fence_half_mm = (symbol_width_mm(preset_id, scale, feature_code_for_fence(preset_id)) or 0.0) / 2.0
        return [
            (coords, (width_mm / 2.0 + fence_half_mm + NONSPRINT_PATH_GAP_MM) * m_per_mm)
            for coords, width_mm in drawn_path_axes(work_dir, path_source, preset_id=preset_id, scale=scale)
        ]
    out = []
    for feat in data.get("features") or []:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        if op.is_tunnel_highway(hw):
            continue
        base = op.path_draw_highway(hw)
        half = op.drawn_width_m(hw) / 2.0
        asphalt = base.startswith("road_") or base == "cycleway_paved"
        if asphalt:
            need = half + 0.2
        else:
            need = half + dtm_fences.FENCE_HALF_WIDTH_M + dtm_fences.PATH_GAP_M
        out.append(([(float(x), float(y)) for x, y in coords], need))
    return out


def drawn_path_axes(
    work_dir: Path, path_source: str, *, preset_id: str, scale: int
) -> list[tuple[list[tuple[float, float]], float]]:
    """Osy kreslených cest (S-JTSK) a šířka jejich symbolu v mm na mapě (sada presetu); tunely a cesty bez symbolu ne."""
    from app.pipeline import osm_paths as op
    from app.pipeline.oom_symbol_map import symbol_width_mm

    src = op.resolve_path_source(path_source)
    name = {
        op.PATH_SOURCE_ZABAGED: "paths_bridges.geojson",
        op.PATH_SOURCE_OSM: "paths_osm.geojson",
    }.get(src, "paths_mixed.geojson")
    gj_path = work_dir / "osm_paths" / name
    if not gj_path.is_file():
        gj_path = work_dir / "osm_paths" / "paths.geojson"
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    width_cache: dict[str, float] = {}
    out = []
    for feat in data.get("features") or []:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        if op.is_tunnel_highway(hw):
            continue
        code = op.osm_oom_code(hw, preset_id)
        if code not in width_cache:
            width_cache[code] = symbol_width_mm(preset_id, scale, code) or 0.0
        if width_cache[code] > 0:
            out.append(([(float(x), float(y)) for x, y, *_ in coords], width_cache[code]))
    return out


def valid_fill_rings(rings: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Obrysy výplní po odsunu od cest: sebeprotínající se obrys se opraví (největší kus), prázdný zahodí."""
    from shapely.geometry import Polygon

    out = []
    for ring in rings:
        try:
            poly = Polygon(ring)
        except ValueError:
            continue
        if not poly.is_valid:
            fixed = poly.buffer(0)
            parts = [g for g in getattr(fixed, "geoms", [fixed]) if g.geom_type == "Polygon" and not g.is_empty]
            if not parts:
                continue
            poly = max(parts, key=lambda g: g.area)
            ring = [(float(x), float(y)) for x, y in poly.exterior.coords]
        if poly.area > 0:
            out.append(ring)
    return out


def feature_code_for_fence(preset_id: str) -> str:
    """Kód symbolu plotu pro preset (518 sprint, 516 les, 522 MTBO)."""
    from app.pipeline.osm_paths import feature_oom_code

    return feature_oom_code("fence", preset_id)


def nonsprint_avoid_shift_m(scale: int) -> float:
    """Největší odsun plotu od cesty v lese a MTBO (m v terénu)."""
    return NONSPRINT_AVOID_MAX_SHIFT_MM * scale / 1000.0


def dtm_owns_fences(work_dir: Path) -> bool:
    """Jsou pro výřez data DTM? Pak ploty (DTM i OSM) kreslí společně ``build_dtm_fence_parts``."""
    return fences_path(work_dir).is_file()


def _osm_fence_lines(work_dir: Path) -> list[tuple[str, list[tuple[float, float]]]]:
    """OSM ploty (``kind == "fence"``) po ořezu o ploty z DTM, s napojenými konci."""
    gj_path = work_dir / "osm_paths" / "features.geojson"
    if not gj_path.is_file():
        return []
    try:
        feats = json.loads(gj_path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []
    feats = [f for f in feats if (f.get("properties") or {}).get("kind") == "fence"]
    feats = subtract_dtm_from_osm_fences(feats, dtm_fence_buffer(work_dir))
    pieces = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "LineString" and len(coords) >= 2:
            pieces.append([(float(x), float(y)) for x, y in coords])
    return [(dtm_fences.CODE_FENCE, ln) for ln in dtm_fences.merge_lines(pieces)]


# Mimo Česko oplocuje pozemek i zeď (Petr 2026-11-23, Barcelona: zahrady řadových domů obehnané zdí). OSM ``barrier=wall``
# se pro hledání oplocení k výplni olivou bere jako plot – stejné podmínky (``dtm_fences.private_enclosure_rings``);
# kreslí se dál jako zeď. Opěrná zeď (``retaining_wall``), hradba (``city_wall``) a zdi podle ``wall=*`` níže ne.
# Česko beze změny (zdi z DTM / ZABAGED). ``False`` = zdi oplocení netvoří (jako do 4.27).
WALL_ENCLOSURES = True
WALL_ENCLOSURE_SKIP_TYPES = frozenset({"noise_barrier", "retaining_wall", "flood_wall", "castle_wall", "city_wall"})


def wall_enclosures_enabled() -> bool:
    from app.pipeline.country_profile import process_uses_cz_sources

    return WALL_ENCLOSURES and not process_uses_cz_sources()


def osm_enclosure_wall_lines_from_feats(feats: list[dict]) -> list[tuple[str, list[tuple[float, float]]]]:
    """OSM zdi, které oplocují (``barrier=wall``, mimo Česko), jako spojené čáry s kódem plotu; jen pro hledání
    oplocení k výplni olivou. Starší joby bez tagu ``barrier`` u zdí nic."""
    if not wall_enclosures_enabled():
        return []
    pieces = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") != "wall" or props.get("barrier") != "wall" or props.get("wall") in WALL_ENCLOSURE_SKIP_TYPES:
            continue
        coords = geom.get("coordinates") or []
        if geom.get("type") == "LineString" and len(coords) >= 2:
            pieces.append([(float(x), float(y)) for x, y, *_ in coords])
    return [(dtm_fences.CODE_FENCE, ln) for ln in dtm_fences.merge_lines(pieces)] if pieces else []


def osm_enclosure_wall_lines(work_dir: Path) -> list[tuple[str, list[tuple[float, float]]]]:
    """``osm_enclosure_wall_lines_from_feats`` nad ``osm_paths/features.geojson`` jobu."""
    if not wall_enclosures_enabled():
        return []
    try:
        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []
    return osm_enclosure_wall_lines_from_feats(feats)


def _load_opl_areas(work_dir: Path) -> dict[str, list]:
    areas: dict[str, list] = {"olive": [], "public": [], "building": [], "open": []}
    try:
        data = json.loads(fences_path(work_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return areas
    for key in areas:  # BGT (``bgt_nl``) nese plochy přímo v souboru, DTM je čte z balíků OPL
        for poly in (data.get("areas") or {}).get(key) or []:
            rings = [[(float(x), float(y)) for x, y in ring] for ring in poly]
            if rings and len(rings[0]) >= 4:
                areas[key].append(rings)
    for name in data.get("opl_files") or []:
        try:
            part = dtm_fences.load_orientation_areas(name)
        except Exception:  # plochy jsou doplněk (orientace, výplň)
            continue
        for key in areas:
            areas[key].extend(part.get(key, []))
    return areas


# Plot vedoucí po obrysu budovy (do tolika m) se nekreslí – budova má přednost; zbytky kratší než ``FENCE_BUILDING_MIN_PIECE_M`` pryč.
FENCE_BUILDING_TOL_M = 0.5
FENCE_BUILDING_MIN_PIECE_M = 1.5


@_job_memo
def _buildings_zone(work_dir: Path, tol_m: float = FENCE_BUILDING_TOL_M, min_area_m2: float = 0.0):
    """Budovy tak, jak se kreslí (DTM budovy + OSM bez protějšku), rozšířené o ``tol_m`` m (shapely) nebo None.

    ``min_area_m2``: menší budovy se nepočítají (les a MTBO je kreslí bodem, ``osm_paths.small_buildings_as_points``).
    """
    from shapely.geometry import shape
    from shapely.ops import unary_union

    feats_path = work_dir / "osm_paths" / "features.geojson"
    try:
        feats = json.loads(feats_path.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        feats = []
    if dtm_owns_buildings(work_dir):
        feats = merge_dtm_buildings(work_dir, feats)
    polys = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") != "building" or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, TypeError):
            continue
        if min_area_m2 > 0 and g.area < min_area_m2:
            continue
        polys.append(g)
    return unary_union(polys).buffer(tol_m) if polys else None


def load_yard_polygons(work_dir: Path) -> list[list[list[tuple[float, float]]]]:
    """Soukromé pozemky kreslené olivou 520 (BGT ``erf``, ``fences.json`` → ``yards``); DTM je nemá."""
    try:
        data = json.loads(fences_path(work_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for poly in data.get("yards") or []:
        rings = [[(float(x), float(y)) for x, y in ring] for ring in poly if len(ring) >= 4]
        if rings:
            out.append(rings)
    return out


def _yard_geometry(work_dir: Path):
    """Sjednocení soukromých pozemků (BGT ``erf``) nebo None."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    polys = []
    for rings in load_yard_polygons(work_dir):
        try:
            g = Polygon(rings[0], rings[1:])
            polys.append(g if g.is_valid else g.buffer(0))
        except ValueError:
            continue
    return unary_union(polys) if polys else None


def _olive_geometry(work_dir: Path, fill_rings: list[list[tuple[float, float]]]):
    """Kreslené olivy (shapely, i prázdná): zahrady z OSM (``kind == "garden"``), oplocení vyplněná olivou z DTM,
    soukromé pozemky BGT (``yards``) a olivové vrstvy ZABAGED (``ZABAGED_OLIVE_LAYERS``)."""
    from shapely.geometry import Polygon, shape
    from shapely.ops import unary_union

    polys = []
    try:
        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        feats = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") != "garden" or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            polys.append(g if g.is_valid else g.buffer(0))
        except (ValueError, TypeError):
            continue
    for ring in fill_rings:
        if len(ring) >= 4:
            try:
                g = Polygon(ring)
                polys.append(g if g.is_valid else g.buffer(0))
            except ValueError:
                continue
    yards = _yard_geometry(work_dir)
    if yards is not None and not yards.is_empty:
        polys.append(yards)
    polys.extend(_zabaged_olive_polygons(work_dir))
    return unary_union(polys) if polys else Polygon()


# Vrstvy ZABAGED, které se v sadě symbolů kreslí jako olivová plocha (zastavěná plocha, zahrady, hřbitov; viz ``configs/zabaged.txt``).
ZABAGED_OLIVE_LAYERS = ("ArealUceloveZastavby", "OvocnySadZahrada", "Hrbitov")


@_job_memo
def zabaged_yield_masks(work_dir: Path) -> dict:
    """``osm_paths.zabaged_other_cover_geometries`` v rámci jobu jednou (maska krytu přes celou mapu)."""
    from app.pipeline import osm_paths

    return osm_paths.zabaged_other_cover_geometries(work_dir)


def _zabaged_olive_polygons(work_dir: Path) -> list:
    """Polygony olivových vrstev ZABAGED z ``zabaged_clean.zip`` (shapely); bez archivu nebo pyshp prázdný seznam."""
    import io
    import zipfile

    from shapely.geometry import shape

    archive = work_dir / "zabaged_clean.zip"
    if not archive.is_file():
        return []
    # Sad pokrytý jiným krytem z OSM / DTM se nekreslí (``osm_priority_areas``), plot k němu proto nepatří.
    from app.pipeline import oom_import

    yield_masks = zabaged_yield_masks(work_dir)
    try:
        import shapefile

        out = []
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            for stem in ZABAGED_OLIVE_LAYERS:
                if not {f"{stem}.shp", f"{stem}.shx", f"{stem}.dbf"} <= names:
                    continue
                reader = shapefile.Reader(
                    shp=io.BytesIO(zf.read(f"{stem}.shp")),
                    shx=io.BytesIO(zf.read(f"{stem}.shx")),
                    dbf=io.BytesIO(zf.read(f"{stem}.dbf")),
                )
                for sh in reader.iterShapes():
                    if sh.shapeType == 0:
                        continue
                    try:
                        g = shape(sh.__geo_interface__)
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if g.geom_type in ("Polygon", "MultiPolygon"):
                        g = g if g.is_valid else g.buffer(0)
                        mask = yield_masks.get(stem)
                        if mask is not None and g.area > 0 and mask.intersection(g).area >= oom_import.OSM_COVER_MIN * g.area:
                            continue
                        out.append(g)
        return out
    except Exception:  # olivy ze ZABAGED jsou doplněk podmínky, bez nich se spojuje podle ostatních zdrojů
        return []


# Sprint bez technické mapy: oplocení z ≥ ``SPRINT_ENCLOSURE_PUBLIC_SHARE`` plochy kryté přístupnou OSM plochou se nevyplní.
SPRINT_ENCLOSURE_PUBLIC_KINDS = frozenset({"pitch", "playground", "pedestrian_area", "parking"})
SPRINT_ENCLOSURE_PUBLIC_SHARE = 0.5


def with_osm_enclosure_fills(work_dir: Path, feats: list[dict]) -> list[dict]:
    """Sprint mimo Česko bez technické mapy (ploty nekreslí ``build_dtm_fence_parts``): oplocení z OSM plotů a zdí
    se vyplní olivou (``kind == "garden"``, ``fence_fill``) podle týchž podmínek jako jinde
    (``dtm_fences.private_enclosure_rings``; oliva = OSM zahrady, budovy z OSM). Ploty a zdi se nemění.
    Česko a ``WALL_ENCLOSURES = False`` beze změny; při chybě ``feats`` beze změny."""
    if not wall_enclosures_enabled():
        return feats
    try:
        from shapely.geometry import shape

        fences = [
            [(float(x), float(y)) for x, y, *_ in f["geometry"]["coordinates"]]
            for f in feats
            if (f.get("properties") or {}).get("kind") == "fence"
            and (f.get("geometry") or {}).get("type") == "LineString"
            and len((f.get("geometry") or {}).get("coordinates") or []) >= 2
        ]
        lines = [(dtm_fences.CODE_FENCE, ln) for ln in dtm_fences.merge_lines(fences)] if fences else []
        lines += osm_enclosure_wall_lines_from_feats(feats)
        if not lines:
            return feats
        olive_rings, buildings, public = [], [], []
        for feat in feats:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            if props.get("kind") in SPRINT_ENCLOSURE_PUBLIC_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
                g = shape(geom)
                public.append(g if g.is_valid else g.buffer(0))
            if props.get("kind") == "garden" and geom.get("type") in ("Polygon", "MultiPolygon"):
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
                for p in [g] if g.geom_type == "Polygon" else list(getattr(g, "geoms", [])):
                    if p.geom_type == "Polygon" and not p.is_empty:
                        olive_rings.append([list(p.exterior.coords)] + [list(r.coords) for r in p.interiors])
            elif props.get("kind") == "building" and geom.get("type") == "Polygon":
                buildings.append([[(float(x), float(y)) for x, y, *_ in ring] for ring in geom.get("coordinates") or []])
        rings = valid_fill_rings(dtm_fences.private_enclosure_rings(lines, {"olive": olive_rings, "building": buildings}))
        if public and rings:
            # Oplocené hřiště, sportoviště, pěší zóna nebo parkoviště je přístupné – olivou ne (Petr 2026-11-23).
            from shapely.geometry import Polygon
            from shapely.ops import unary_union

            pub = unary_union(public)
            rings = [
                r
                for r in rings
                if (g := Polygon(r)).area <= 0 or g.intersection(pub).area < SPRINT_ENCLOSURE_PUBLIC_SHARE * g.area
            ]
    except Exception:  # výplň je doplněk
        return feats
    fills = [
        {"type": "Feature", "properties": {"kind": "garden", "fence_fill": True}, "geometry": {"type": "Polygon", "coordinates": [[list(p) for p in r]]}}
        for r in rings
        if len(r) >= 4
    ]
    return feats + fills


def join_and_orient_osm_fences(
    work_dir: Path, feats: list[dict], *, preset_id: str = "", scale: int = 0, path_source: str = "mixed"
) -> list[dict]:
    """Les a MTBO bez plotů z DTM: OSM ploty (``kind == "fence"``) se spojí do souvislých čar a otočí tak,
    aby čárky symbolu mířily k olivě – stejně jako ve sprintu. Se ``scale`` se pak odsunou od kreslených
    cest podle šířky symbolů (``path_clearances``).

    Oliva = zahrady z OSM (``kind == "garden"``) a olivové vrstvy ZABAGED. Bez olivy se ploty jen spojí;
    při chybě se vrátí ``feats`` beze změny.
    """
    fences = [
        f
        for f in feats
        if (f.get("properties") or {}).get("kind") == "fence"
        and (f.get("geometry") or {}).get("type") == "LineString"
        and len((f.get("geometry") or {}).get("coordinates") or []) >= 2
    ]
    wall_lines = osm_enclosure_wall_lines_from_feats(feats)  # mimo Česko oplocuje i zeď (jen hledání výplně)
    if not fences and not wall_lines:
        return feats
    try:
        from shapely.geometry import shape

        lines = dtm_fences.merge_lines(
            [[(float(x), float(y)) for x, y, *_ in f["geometry"]["coordinates"]] for f in fences]
        )
        olive = []
        for feat in feats:
            geom = feat.get("geometry") or {}
            if (feat.get("properties") or {}).get("kind") == "garden" and geom.get("type") in ("Polygon", "MultiPolygon"):
                try:
                    g = shape(geom)
                    olive.append(g if g.is_valid else g.buffer(0))
                except (ValueError, TypeError):
                    continue
        olive.extend(_zabaged_olive_polygons(work_dir))
        polys = [p for g in olive for p in ([g] if g.geom_type == "Polygon" else getattr(g, "geoms", [])) if p.geom_type == "Polygon" and not p.is_empty]
        tagged = [(dtm_fences.CODE_FENCE, ln) for ln in lines]
        # uzavřené ploty se otočí čárkami dovnitř i bez olivy kolem
        areas = {"olive": [[list(p.exterior.coords)] + [list(r.coords) for r in p.interiors] for p in polys]}
        tagged = dtm_fences.orient_fences(tagged, areas)
    except Exception:  # spojení a orientace jsou doplněk, ploty se kreslí i bez nich
        return feats
    fill_rings: list[list[tuple[float, float]]] = []
    try:
        # Uzavřené ploty se vyplní olivou (jako ve sprintu); budovy z OSM pro parcely dovřené cestou.
        buildings = []
        for feat in feats:
            geom = feat.get("geometry") or {}
            if (feat.get("properties") or {}).get("kind") == "building" and geom.get("type") == "Polygon":
                buildings.append([[(float(x), float(y)) for x, y, *_ in ring] for ring in geom.get("coordinates") or []])
        olive_rings = [[list(p.exterior.coords)] + [list(r.coords) for r in p.interiors] for p in polys]
        if polys:
            # Mezery mezi konci plotů u olivy se nejdřív propojí (ne přes budovu ani cestu), pak se hledá oplocení.
            from shapely.geometry import LineString as _LS, Polygon as _P
            from shapely.ops import unary_union as _uu

            blockers = [_P(r[0], r[1:]).buffer(0) for r in buildings if r and len(r[0]) >= 4]
            blockers.extend(_LS(c).buffer(0.2) for c, _need in path_clearances(work_dir, path_source) if len(c) >= 2)
            connectors = dtm_fences.fence_gap_connectors(tagged, forbidden=_uu(blockers) if blockers else None, near=_uu(polys), same_line=True)
            if connectors:
                joined_lines = dtm_fences.merge_lines([ln for _c, ln in tagged + connectors])
                tagged = dtm_fences.orient_fences([(dtm_fences.CODE_FENCE, ln) for ln in joined_lines], {"olive": olive_rings})
        fill_rings = valid_fill_rings(
            dtm_fences.private_enclosure_rings(tagged + wall_lines, {"olive": olive_rings, "building": buildings})
        )
    except Exception:  # výplň je doplněk
        fill_rings = []
    try:
        paths = path_clearances(work_dir, path_source, preset_id=preset_id, scale=scale) if preset_id and scale else []
        if paths:
            moved = dtm_fences.avoid_paths(
                tagged + [("520", r) for r in fill_rings], paths, max_shift=nonsprint_avoid_shift_m(scale), keep_crossings=True
            )
            tagged, fill_rings = moved[: len(tagged)], valid_fill_rings([r for _c, r in moved[len(tagged) :]])
    except Exception:  # odsun je kosmetika
        pass
    drop = {id(f) for f in fences}
    joined = [
        {"type": "Feature", "properties": {"kind": "fence"}, "geometry": {"type": "LineString", "coordinates": [list(p) for p in ln]}}
        for _code, ln in tagged
    ]
    fills = [
        {"type": "Feature", "properties": {"kind": "garden", "fence_fill": True}, "geometry": {"type": "Polygon", "coordinates": [[list(p) for p in r]]}}
        for r in fill_rings
        if len(r) >= 4
    ]
    return [f for f in feats if id(f) not in drop] + fills + joined


def cut_fences_by_buildings(
    lines: list[tuple[str, list[tuple[float, float]]]], zone, min_piece_m: float = FENCE_BUILDING_MIN_PIECE_M
) -> list[tuple[str, list[tuple[float, float]]]]:
    """Části plotů ležící na obrysu budovy / uvnitř ní (``zone``) se odříznou; ploty mimo ni zůstanou beze změny."""
    from shapely.geometry import LineString

    if zone is None or zone.is_empty:
        return lines
    import shapely

    shapely.prepare(zone)  # připravená zóna jako první argument: test každého plotu bez průchodu celou zónou
    out = []
    for code, ln in lines:
        if len(ln) < 2:
            continue
        line = LineString(ln)
        if not zone.intersects(line):
            out.append((code, ln))
            continue
        rest = line.difference(zone_index.local_zone(zone, line, 1.0))
        pieces = [rest] if rest.geom_type == "LineString" else [g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"]
        out.extend((code, [(float(x), float(y)) for x, y in g.coords]) for g in pieces if g.length >= min_piece_m)
    return out


def build_dtm_fence_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = "mixed",
) -> list[OomObjectPart]:
    """Objekty plotů z DTM i OSM: jedna síť, společné zpracování.

    OSM ploty (po ořezu o DTM) se spojí a vnitřní se zahodí. Navazující úseky (i přes spojky mezer)
    se slijí do jedné čáry a ta se otočí tak, aby čárky plotu mířily k olivě (soukromý pozemek) –
    ve všech presetech. Sprint navíc odsune ploty od kreslených cest. Les a MTBO kreslí jen ploty
    (516 / 522, živý plot 416) delší než ``NONSPRINT_FENCE_MIN_LEN_M`` (po spojení); oplocení se
    olivou vyplňuje ve všech presetech.
    """
    from app.pipeline.oom_import import _area_object_with_holes
    from app.pipeline.osm_paths import _path_object, feature_oom_code

    if mtbo_dtm_off(preset_id) or not dtm_owns_fences(work_dir):
        return []
    sprint = preset_id.startswith("sprint")
    fill_olive = True  # výplň oplocení olivou (520): sprint, les i MTBO
    dtm_lines, fill_rings = _load_fence_data(work_dir)
    osm_lines = _osm_fence_lines(work_dir)
    areas = _load_opl_areas(work_dir)
    if not fill_olive:
        fill_rings = []
    # Uvnitř se pracuje s kódy sprintu (518 plot, 416 živý plot – podle nich se ploty spojují a orientují);
    # na symboly presetu (plot 516 les / 522 MTBO) se převedou až při kreslení.
    code_map = (
        {}
        if sprint
        else {
            dtm_fences.CODE_FENCE: feature_oom_code("fence", preset_id),
            dtm_fences.CODE_HEDGE: feature_oom_code("hedge", preset_id),
        }
    )
    lines = list(dtm_lines)
    osm_keys: set = set()
    sidewalk_area = None
    if osm_lines:
        try:
            tagged =[(c, ln, False) for c, ln in dtm_lines] + [(c, ln, True) for c, ln in osm_lines]
            dropped = dtm_fences.fences_inside_enclosures([(c, ln) for c, ln, _o in tagged])
            tagged = [item for i, item in enumerate(tagged) if i not in dropped]
            keep_dtm = [(c, ln) for c, ln, is_osm in tagged if not is_osm]
            keep_osm = [(c, ln) for c, ln, is_osm in tagged if is_osm]
            if keep_osm:  # bez ploch se otočí jen uzavřené ploty (čárky dovnitř)
                keep_osm = dtm_fences.orient_fences(keep_osm, areas)
            lines = keep_dtm + keep_osm
            osm_keys = {_line_key(ln) for _c, ln in keep_osm}
        except Exception:  # sjednocení je doplněk, ploty se kreslí i bez něj
            lines = dtm_lines + osm_lines
            osm_keys = {_line_key(ln) for _c, ln in osm_lines}
    wall_lines = osm_enclosure_wall_lines(work_dir) if fill_olive else []  # mimo Česko oplocuje i zeď
    if not lines and not wall_lines and not _load_dubious_fences(work_dir) and not load_yard_polygons(work_dir):
        return []
    if fill_olive and osm_lines and (areas["olive"] or areas["building"]):
        try:
            fill_rings = dtm_fences.private_enclosure_rings(lines, areas)
        except Exception:
            pass
    if wall_lines and (areas["olive"] or areas["building"]):
        try:
            fill_rings = merge_fill_rings(fill_rings, dtm_fences.private_enclosure_rings(lines + wall_lines, areas))
        except Exception:  # výplň oplocení zdí je doplněk
            pass
    try:
        olive_geom = _olive_geometry(work_dir, fill_rings if fill_olive else [])
        # Podezřelé ploty ležící na hraně kreslené olivy se vracejí (hranice soukromého pozemku).
        dubious_back = fences_on_olive_edge(_load_dubious_fences(work_dir), olive_geom)
        lines = lines + dubious_back
        # Plot na obrysu budovy se nekreslí (budova má přednost, kreslí se z DTM / OSM).
        buildings_zone = _buildings_zone(work_dir)
        uncut_lines = lines
        lines = cut_fences_by_buildings(lines, buildings_zone)
        if sprint:
            # Sprint: dělicí ploty zahrad uvnitř olivového bloku se nekreslí (oliva po obou stranách).
            lines = drop_fences_inside_olive(lines, olive_geom)
        else:
            # Les a MTBO: z plotů se vyřízne část uvnitř olivy (zůstane obvod); plot podél kreslené cesty uvnitř olivy
            # (ulice v obci) zůstává.
            lines = drop_fences_inside_olive(
                lines, olive_geom, keep_zone=_fence_path_keep_zone(work_dir, path_source, preset_id, scale), cut=True
            )
        if sprint:
            # Sprint: plot přes plochu chodníku z DTM se na ní přeruší (chodník tudy prochází); výplň olivou
            # se hledala už před tím, takže oliva v oplocení zůstává.
            sidewalk_area = dtm_sidewalks.dtm_union(_load_sidewalk_polygons(work_dir))
            lines = cut_fences_in_sidewalks(lines, osm_keys, sidewalk_area)
        # Data DTM bývají neúplná: mezery mezi konci plotů, které na sebe míří, se propojí (ne přes budovu ani cestu).
        from shapely.geometry import LineString as _LS
        from shapely.ops import unary_union as _uu

        blockers = [buildings_zone] if buildings_zone is not None else []
        if sprint and sidewalk_area is not None and not sidewalk_area.is_empty:
            blockers.append(sidewalk_area.buffer(-SPRINT_OSM_FENCE_SIDEWALK_INSET_M))  # mezeru na chodníku spojka nezavře
        blockers.extend(_LS(c).buffer(0.2) for c, _need in path_clearances(work_dir, path_source) if len(c) >= 2)
        connectors = dtm_fences.fence_gap_connectors(
            lines, forbidden=_uu(blockers) if blockers else None, near=olive_geom, same_line=not sprint
        )
        if connectors or dubious_back or not sprint:
            # Spojky se slijí s ploty do jedné linie (po kódu symbolu); celá linie se pak otočí tak, aby
            # čárky plotu mířily do olivy (OPL zahrady + kreslená oliva z OSM / ZABAGED / DTM).
            # Les a MTBO spojují a orientují vždy (sprint beze změny: jen když přibyla spojka nebo vrácený plot).
            joined: list[tuple[str, list[tuple[float, float]]]] = []
            for code in dict.fromkeys(c for c, _ln in lines + connectors):
                group = [ln for c, ln in lines + connectors if c == code]
                joined.extend((code, ln) for ln in dtm_fences.merge_lines(group))
            lines = joined
            # i bez olivy: uzavřené ploty se otočí čárkami dovnitř
            polys = [olive_geom] if olive_geom.geom_type == "Polygon" else list(getattr(olive_geom, "geoms", []))
            olive_polys = [
                [list(p.exterior.coords)] + [list(r.coords) for r in p.interiors]
                for p in polys
                if p.geom_type == "Polygon" and not p.is_empty
            ]
            lines = dtm_fences.orient_fences(lines, {**areas, "olive": list(areas["olive"]) + olive_polys})
        if fill_olive and not sprint and connectors:
            # Les a MTBO: oplocení k výplni olivou se hledá znovu až po dedupu a napojení mezer – spojky uzavřou
            # další parcely. Ploty před ořezem o budovy, ať obrys budovy oplocení neotevře; oliva i kreslená.
            drawn = [olive_geom] if olive_geom.geom_type == "Polygon" else list(getattr(olive_geom, "geoms", []))
            fill_areas = {
                **areas,
                "olive": list(areas["olive"])
                + [[list(p.exterior.coords)] + [list(r.coords) for r in p.interiors] for p in drawn if p.geom_type == "Polygon" and not p.is_empty],
            }
            fill_rings = merge_fill_rings(fill_rings, dtm_fences.private_enclosure_rings(uncut_lines + connectors, fill_areas))
    except Exception:  # dedup a propojení jsou doplněk, ploty se kreslí i bez nich
        pass
    if not sprint:
        # Krátké kousky se v lese a MTBO nekreslí (posuzuje se až spojená čára); symboly presetu.
        from shapely.geometry import LineString

        lines = [
            (code_map.get(c, c), ln)
            for c, ln in lines
            if len(ln) >= 2 and LineString(ln).length >= NONSPRINT_FENCE_MIN_LEN_M
        ]
    try:
        # Odsun od kreslených cest až po spojení, dedupu a orientaci (sprint beze změny; les a MTBO podle šířky symbolů).
        paths = path_clearances(work_dir, path_source, preset_id=preset_id, scale=scale)
        if paths:
            # Obrysy výplní se posouvají stejnou funkcí polohy jako ploty → zůstanou na plotech.
            avoid_kw = {} if sprint else {"max_shift": nonsprint_avoid_shift_m(scale), "keep_crossings": True}
            moved = dtm_fences.avoid_paths(lines + [("520", r) for r in fill_rings], paths, **avoid_kw)
            lines, fill_rings = moved[: len(lines)], valid_fill_rings([r for _c, r in moved[len(lines) :]])
    except Exception:  # odsun je kosmetika, ploty se kreslí i bez něj
        pass
    symbol_cache: dict[str, int | None] = {}
    objects: list[str] = []
    area_objects: list[str] = []
    olive_idx = symbol_index_for_code(preset_id, scale, "520") if fill_olive else None
    if olive_idx is not None:
        for raw_rings in _fills_outside_sidewalks(fill_rings, sidewalk_area if sprint else None):
            outer = _fill_ring(raw_rings[0], clip_bounds)
            if not outer:
                continue
            rings = [outer] + [h for h in (_fill_ring(raw, clip_bounds) for raw in raw_rings[1:]) if h]
            mapped = [
                [projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg) for x, y in ring]
                for ring in rings
            ]
            obj = _area_object_with_holes(olive_idx, mapped)
            if obj:
                area_objects.append(obj)
        area_objects.extend(
            _yard_objects(work_dir, olive_idx, sidewalk_area if sprint else None, clip_bounds, ref_x, ref_y, scale, grivation_deg)
        )
    for code, line in lines:
        if code not in symbol_cache:
            symbol_cache[code] = symbol_index_for_code(preset_id, scale, code)
        idx = symbol_cache[code]
        if idx is None:
            continue
        for piece in clip_polyline(line, clip_bounds) if clip_bounds else [line]:
            mapped = [
                projected_to_map_coord(
                    x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg
                )
                for x, y in piece
            ]
            obj = _path_object(idx, mapped)
            if obj:
                objects.append(obj)
    parts: list[OomObjectPart] = []
    if area_objects:
        parts.append(
            OomObjectPart(
                name="DTM – oplocené plochy", objects_xml="\n".join(area_objects), count=len(area_objects)
            )
        )
    if objects:
        parts.append(OomObjectPart(name="Ploty (DTM + OSM)", objects_xml="\n".join(objects), count=len(objects)))
    return parts


# Soukromý pozemek BGT menší než tolik m² se olivou nekreslí (zbytky mezi budovami a chodníky).
YARD_MIN_AREA_M2 = 4.0


def _yard_objects(work_dir: Path, olive_idx: int, sidewalks, clip_bounds, ref_x, ref_y, scale, grivation_deg) -> list[str]:
    """Soukromé pozemky BGT (``erf``) jako plochy oliva 520 s dírami; ve sprintu bez ploch chodníků."""
    from shapely.geometry import box

    from app.pipeline import dtm_sidewalks
    from app.pipeline.oom_import import _area_object_with_holes

    geom = _yard_geometry(work_dir)
    if geom is None or geom.is_empty:
        return []
    try:
        if sidewalks is not None and not sidewalks.is_empty:
            geom = geom.difference(sidewalks)
        if clip_bounds is not None:
            geom = geom.intersection(box(*clip_bounds))
    except Exception:  # ořez je doplněk, pozemky se kreslí celé
        pass
    out = []
    for poly in getattr(geom, "geoms", [geom]):
        if poly.geom_type != "Polygon" or poly.area < YARD_MIN_AREA_M2:
            continue
        for rings in dtm_sidewalks.polygon_rings(poly):
            mapped = [
                [projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg) for x, y in ring]
                for ring in rings
            ]
            obj = _area_object_with_holes(olive_idx, mapped)
            if obj:
                out.append(obj)
    return out


# Nové oplocení se k výplni přidá, jen když je z menší části než tolik pokryté už vyplněnými.
FILL_RING_NEW_MAX_COVER = 0.5


def merge_fill_rings(
    rings: list[list[tuple[float, float]]], extra: list[list[tuple[float, float]]]
) -> list[list[tuple[float, float]]]:
    """``rings`` doplněné o obrysy z ``extra``, které se s nimi (z většiny) nepřekrývají."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    def poly(r):
        try:
            g = Polygon(r)
        except ValueError:
            return None
        g = g if g.is_valid else g.buffer(0)
        return None if g.is_empty or g.area <= 0 else g

    have = [g for g in (poly(r) for r in rings if len(r) >= 4) if g is not None]
    covered = unary_union(have) if have else None
    out = list(rings)
    for r in valid_fill_rings(extra):
        g = poly(r)
        if g is None:
            continue
        if covered is not None and g.intersection(covered).area > FILL_RING_NEW_MAX_COVER * g.area:
            continue
        out.append(r)
        covered = g if covered is None else covered.union(g)
    return out


def _fill_ring(line, clip_bounds):
    """Vnější obrys oplocení (ořezaný na výřez) pro výplň; prázdný seznam, když nic nezbude."""
    from shapely.geometry import Polygon, box

    poly = dtm_fences._closed_ring_polygon(line)
    if poly is None:
        return []
    if clip_bounds:
        poly = poly.intersection(box(*clip_bounds))
        if poly.is_empty:
            return []
        if poly.geom_type != "Polygon":
            parts = [g for g in getattr(poly, "geoms", []) if g.geom_type == "Polygon"]
            if not parts:
                return []
            poly = max(parts, key=lambda g: g.area)
    return [(float(x), float(y)) for x, y in poly.exterior.coords]


def dtm_fence_buffer(work_dir: Path, buffer_m: float = OSM_DEDUP_BUFFER_M):
    """Sjednocený pás kolem plotů z DTM (Shapely), nebo None."""
    lines = load_fence_lines(work_dir)
    if not lines:
        return None
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    return unary_union([LineString(line).buffer(buffer_m) for _code, line in lines])


def subtract_dtm_from_osm_fences(feats: list[dict], buffer) -> list[dict]:
    """OSM ploty (``kind == "fence"``) bez částí, které leží u plotu z DTM."""
    if buffer is None:
        return feats
    from shapely.geometry import LineString

    out: list[dict] = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") != "fence" or geom.get("type") != "LineString":
            out.append(feat)
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            out.append(feat)
            continue
        line = LineString(coords)
        rest = line.difference(zone_index.local_zone(buffer, line, 1.0))
        if rest.is_empty:
            continue
        if rest.equals(line):
            out.append(feat)
            continue
        pieces = list(rest.geoms) if hasattr(rest, "geoms") else [rest]
        for piece in pieces:
            if piece.geom_type != "LineString" or piece.length < OSM_MIN_REMAINDER_M:
                continue
            out.append({**feat, "geometry": {"type": "LineString", "coordinates": [list(c) for c in piece.coords]}})
    return out
