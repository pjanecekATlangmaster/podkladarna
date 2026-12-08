from __future__ import annotations

import math
import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.pipeline.cliff_height import (
    filter_by_drop,
    likely_closed_depression,
    rock_ring_is_closed_depression,
)
from app.pipeline.fetch_zabaged import (
    MAX_OSTATNI_PLOCHA_M2,
    ostatni_plocha_too_large,
)
from app.pipeline.geom_clip import Bounds, clip_polyline, clip_ring, pin_clip_edges, point_inside
from app.pipeline.cliff_merge import (
    filter_by_dense_contours,
    filter_cliffs_crossing_buildings,
    filter_earth_bank_lines,
    filter_overlapping_earth_banks,
    filter_rocks_overlapping_blockers,
    merge_cliff_ticks,
    min_line_length_m,
    polyline_is_simple_bank,
    resolve_rock_scarp_overlaps,
    shapely_available,
)
from app.pipeline.boulders_dem import DXF_BOULDERS, filter_boulder_points, parse_point_dxf
from app.pipeline.knolls_dem import DEPRESSION_DXFS, filter_depressions_near_lines
from app.pipeline.dxf_products import collect_dxf_for_zip
from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline.oom_symbol_map import (
    KP_CLIFF_206_CODE,
    KP_CLIFF_DENSE_CODE,
    KP_CLIFF_AUTO,
    KP_CLIFF_EARTH_BANK,
    KP_CLIFF_OFF,
    KP_CLIFF_SYMBOL_206,
    oom_code_for_dxf,
    display_code,
    oom_code_for_vectorconf_rule,
    resolve_rock_area_code,
    symbol_index_for_code,
)
from app.pipeline.oom_vectorconf import load_vectorconf, match_feature

# ('point', x, y) | ('line', [(x, y), ...], close)
_WkbPart = tuple[str, object]

_CLIFF_DXF_NAMES = frozenset(
    {"cliffs_small.dxf", "cliffs_large.dxf", "cliffs_rock.dxf"}
)
_TAG_SIDE_OFFSET_M = 2.0
# Čáry těchto vrstev ZABAGED se ořežou o plochy chodníků a silnic z DTM (nekreslí se podruhé).
_DTM_CLIPPED_PATH_LAYERS = frozenset({"Ulice", "SilniceDalnice", "SilniceNeevidovana", "Cesta", "Pesina"})
# Les / MTBO: silniční most ze ZABAGED (vrstva Most, road-path) se dedupuje proti OSM silnicím včetně mostů
# (way/4878104: ZABAGED Most 252 m nakreslený souběžně s OSM mostem). Železniční mosty ne.
_ROAD_BRIDGE_LAYER = "Most:silnice"
# Les / MTBO: silniční Tunel a Podjezd (road-path) se ořežou o plochy silnic a chodníků z DTM (koridor je kreslí plochou). Lávka a Most ne.
_DTM_CLIPPED_UNDER_LAYERS = frozenset({"Tunel:silnice", "Podjezd:silnice"})
# Les / MTBO: ZABAGED Pěšina, která po dedupu proti OSM zůstala (nemá OSM protějšek), se nekreslí – v ruční mapě
# (Harrachov, Ochoza) ji podporuje jen asi třetina délky. Platí jen když OSM data jsou; sprint beze změny.
_FOREST_ZABAGED_DROP_WITHOUT_OSM = frozenset({"Pesina"})


# ZABAGED aleje se čárou 416 nekreslí nikdy (Petr 2026-11-08): kreslí je ``tree_rows`` jako body 418; vrstva se dál stahuje.
ZABAGED_TREE_ROW_LAYERS = frozenset({"LiniovaVegetace"})


def forest_drops_zabaged_without_osm(layer_name: str, preset_id: str, has_osm: bool) -> bool:
    """True, když se ZABAGED vrstva bez OSM protějšku v lese / MTBO vůbec nekreslí."""
    return has_osm and not preset_id.startswith("sprint") and layer_name in _FOREST_ZABAGED_DROP_WITHOUT_OSM

# ZABAGED vrstvy, které skálu NEpřebíjejí (zelená / bílá / vegetační pozadí).
# Vrstevnice sem nepatří – nejsou v ZABAGED a do blockerů se vůbec nenačítají.
_ROCK_OCCUPANCY_EXCEPTION_LAYERS = frozenset(
    {
        "TrvalyTravniPorost",
        "UdrzovanaZelen",
        "LiniovaVegetace",
        "VyznamnyStromLesik",
    }
)
# Plošné ZABAGED objekty, které skálu potlačí (budovy, voda, zpevněné, …).
_ROCK_OCCUPANCY_POLY_LAYERS = frozenset(
    {
        "BudovaJednotlivaNeboBlokBudov",
        "KulnaSklenikFoliovnikPristresek",
        "ArealUceloveZastavby",
        "Hrad",
        "Zamek",
        "RozvalinaZricenina",
        "VezovitaStavba",
        "StavebniObjektZakryty",
        "Tribuna",
        "VodniPlocha",
        "Hrbitov",
        "ParkovisteOdpocivka",
        "OstatniPlochaVSidlech",
        "ArealZeleznicniStanice",
        "Koleiste",
        "OvocnySadZahrada",
        "SkupinaBalvanu",
    }
)
# Liniové ZABAGED objekty (cesty, hydro, srázy, zdi, kolej…); střednice + buffer.
_ROCK_OCCUPANCY_LINE_LAYERS = frozenset(
    {
        "VodniTok",
        "SilniceDalnice",
        "Cesta",
        "Most",
        "Ulice",
        "Pesina",
        "Lavka",
        "Tunel",
        "Podjezd",
        "TramvajovaDraha",
        "ZeleznicniTrat",
        "ZeleznicniVlecka",
        "LanovaDrahaLyzarskyVlek",
        "StupenSraz",
        "Zed",
        "HradbaVal",
        "ElektrickeVedeni",
        "Zabrana",
    }
)

def orient_polyline_tags_downhill(
    pts: list[tuple[float, float]],
    *,
    elev_at,
    to_map,
    offset_m: float = _TAG_SIDE_OFFSET_M,
) -> list[tuple[float, float]]:
    """Otočí lomenou čáru tak, aby tagy OOM (vlevo od směru) mířily ze svahu dolů.

    ``elev_at(x, y)`` → výška v metrech (projected), ``to_map(x, y)`` → map mm.
    """
    if len(pts) < 2 or elev_at is None or to_map is None:
        return pts
    a, b = pts[0], pts[-1]
    mx = (a[0] + b[0]) / 2.0
    my = (a[1] + b[1]) / 2.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return pts
    nx, ny = -dy / length, dx / length
    p_left = (mx + nx * offset_m, my + ny * offset_m)
    p_right = (mx - nx * offset_m, my - ny * offset_m)
    e_left = elev_at(*p_left)
    e_right = elev_at(*p_right)
    if e_left is None or e_right is None:
        return pts
    downhill = p_left if e_left <= e_right else p_right
    am = to_map(a[0], a[1])
    bm = to_map(b[0], b[1])
    dm = to_map(downhill[0], downhill[1])
    # Kladný cross = downhill je vlevo od am→bm v mapových souřadnicích.
    cross = (bm[0] - am[0]) * (dm[1] - am[1]) - (bm[1] - am[1]) * (dm[0] - am[0])
    if cross >= 0:
        return pts
    return list(reversed(pts))


class _DemElev:
    """Vzorkování výšky z GeoTIFF (GDAL)."""

    def __init__(self, path: Path):
        from osgeo import gdal

        self._ds = gdal.Open(str(path))
        if self._ds is None:
            raise RuntimeError(f"Nelze otevřít DEM: {path}")
        self._gt = self._ds.GetGeoTransform()
        self._band = self._ds.GetRasterBand(1)
        self._nodata = self._band.GetNoDataValue()
        self._w = self._ds.RasterXSize
        self._h = self._ds.RasterYSize
        # Měření výšky srázů dělá desetitisíce vzorků; po pixelech přes GDAL by
        # to bylo o řád pomalejší než držet celý rastr v paměti.
        self._grid = None
        # 100M pixelů = 400 MB ve float32: výřez 36 km² (i 12×3 km, pootočený
        # v S-JTSK) má po metru ~50–65M px. Docker má 12 GB; po pixelech až
        # extrémně protáhlé pásy.
        if self._w * self._h <= 100_000_000:
            try:
                self._grid = self._band.ReadAsArray().astype("float32", copy=False)
            except Exception:
                self._grid = None

    def __call__(self, x: float, y: float) -> float | None:
        gt = self._gt
        # Affine inverse for north-up / south-up without rotation.
        det = gt[1] * gt[5] - gt[2] * gt[4]
        if abs(det) < 1e-18:
            return None
        px = (gt[5] * (x - gt[0]) - gt[2] * (y - gt[3])) / det
        py = (-gt[4] * (x - gt[0]) + gt[1] * (y - gt[3])) / det
        col, row = int(px), int(py)
        if col < 0 or row < 0 or col >= self._w or row >= self._h:
            return None
        if self._grid is not None:
            val = float(self._grid[row, col])
        else:
            val = float(self._band.ReadAsArray(col, row, 1, 1)[0][0])
        if self._nodata is not None and abs(val - float(self._nodata)) < 1e-6:
            return None
        if math.isnan(val):
            return None
        return val


_dem_cache: dict[Path, "_DemElev | None"] = {}
_dem_cache_dir: Path | None = None


def _first_dem(
    work_dir: Path,
    names: tuple[str, ...],
    *,
    dirs: tuple[str, ...] = ("contours",),
):
    """Rastr se drží celý v paměti, tak stejný soubor otevírat jen jednou.

    Cache platí pro jeden job – při přechodu jinam se zahodí, jinak by ve worker
    procesu zůstaly viset stovky MB po každé zpracované mapě.

    ``dirs`` pořadí složek (typicky ``dem`` před ``contours`` pro srázy –
    shared ``dem/dem_filled.tif`` je nehlazený; v ``contours/`` bývá jen
    ``dem_smooth.tif``, který rozmazává sklon a dense-contour pak nestřílí).
    """
    global _dem_cache_dir
    if _dem_cache_dir != work_dir:
        _dem_cache.clear()
        _dem_cache_dir = work_dir
    for dem_dir in dirs:
        for name in names:
            dem = work_dir / dem_dir / name
            if not dem.is_file():
                continue
            if dem not in _dem_cache:
                try:
                    _dem_cache[dem] = _DemElev(dem)
                except Exception:
                    _dem_cache[dem] = None
            if _dem_cache[dem] is not None:
                return _dem_cache[dem]
    return None


def _load_dem_elev(work_dir: Path):
    # Side-of-slope u vrstevnic: smooth v contours/ stačí; fallback dem/.
    return _first_dem(
        work_dir,
        ("dem_smooth.tif", "dem_filled.tif"),
        dirs=("contours", "dem"),
    )


def _load_cliff_dem(work_dir: Path):
    """Nehlazený DEM – smooth schod / dense-contour grade rozmázne."""
    return _first_dem(
        work_dir,
        ("dem_filled.tif", "dem_raw.tif", "dem_smooth.tif"),
        dirs=("dem", "contours"),
    )


def _wkb_read_points(buf: bytes, offset: int, fmt: str, n: int) -> tuple[list[tuple[float, float]], int]:
    pts: list[tuple[float, float]] = []
    for _ in range(n):
        x, y = struct.unpack_from(fmt + "dd", buf, offset)
        offset += 16
        pts.append((x, y))
    return pts, offset


def _wkb_parts(buf: bytes, offset: int = 0) -> tuple[list[_WkbPart], int]:
    byte_order = buf[offset]
    fmt = "<" if byte_order == 1 else ">"
    offset += 1
    geom_type, = struct.unpack_from(fmt + "I", buf, offset)
    offset += 4
    base_type = geom_type % 1000
    parts: list[_WkbPart] = []

    if base_type == 1:
        x, y = struct.unpack_from(fmt + "dd", buf, offset)
        parts.append(("point", x, y))
        offset += 16
    elif base_type == 2:
        n, = struct.unpack_from(fmt + "I", buf, offset)
        offset += 4
        pts, offset = _wkb_read_points(buf, offset, fmt, n)
        parts.append(("line", pts, False))
    elif base_type == 3:
        nr, = struct.unpack_from(fmt + "I", buf, offset)
        offset += 4
        for ri in range(nr):
            n, = struct.unpack_from(fmt + "I", buf, offset)
            offset += 4
            pts, offset = _wkb_read_points(buf, offset, fmt, n)
            # Vnitřní prstence jdou hned za obrysem – ZABAGED tak vyřezává
            # třeba les z louky a bez díry by plocha les přikryla.
            parts.append(("line", pts, True) if ri == 0 else ("hole", pts))
    elif base_type in (4, 5):
        # MultiPoint (ZABAGED kříže, pomníky, stromy, balvany) / MultiLineString: po jednotlivých částech.
        ng, = struct.unpack_from(fmt + "I", buf, offset)
        offset += 4
        for _ in range(ng):
            sub, offset = _wkb_parts(buf, offset)
            parts.extend(sub)
    elif base_type == 6:
        ng, = struct.unpack_from(fmt + "I", buf, offset)
        offset += 4
        for _ in range(ng):
            sub, offset = _wkb_parts(buf, offset)
            for part in sub:
                if part[0] == "hole" or (part[0] == "line" and part[2]):
                    parts.append(part)
    return parts, offset


def _geom_parts_to_objects(
    parts: list[_WkbPart],
    symbol_index: int,
    *,
    ref_x: float,
    ref_y: float,
    scale: int,
    grivation_deg: float,
    as_area: bool = False,
    as_curves: bool = False,
    elev_at=None,
    clip_bounds: Bounds | None = None,
    max_area_vertices: int | None = None,
    max_area_m2: float | None = None,
    area_as_curves: bool = False,
) -> list[str]:
    def to_map(x: float, y: float) -> tuple[int, int]:
        return projected_to_map_coord(
            x,
            y,
            ref_x=ref_x,
            ref_y=ref_y,
            scale=scale,
            grivation_deg=grivation_deg,
        )

    out: list[str] = []
    index = 0
    while index < len(parts):
        part = parts[index]
        index += 1
        if part[0] == "hole":
            # Díra bez obrysu před sebou nedává smysl – zahodit.
            continue
        if part[0] == "point":
            _, x, y = part
            if clip_bounds is not None and not point_inside(
                float(x), float(y), clip_bounds
            ):
                continue
            mx, my = to_map(float(x), float(y))
            out.append(_point_object(symbol_index, mx, my))
            continue
        if part[0] != "line":
            continue

        _, pts, close = part
        proj = [(float(x), float(y)) for x, y in pts]  # type: ignore[union-attr]
        closed_shape = as_area or close
        holes: list[list[tuple[float, float]]] = []
        while index < len(parts) and parts[index][0] == "hole":
            if closed_shape:
                holes.append(
                    [(float(x), float(y)) for x, y in parts[index][1]]  # type: ignore[misc]
                )
            index += 1

        if clip_bounds is None:
            pieces = [proj]
        elif closed_shape:
            ring = clip_ring(proj, clip_bounds)
            if len(ring) >= 3:
                ring = pin_clip_edges(ring, clip_bounds)
            pieces = [ring] if len(ring) >= 3 else []
            clipped_holes = []
            for hole in holes:
                clipped = clip_ring(hole, clip_bounds)
                if len(clipped) >= 3:
                    clipped = pin_clip_edges(clipped, clip_bounds)
                if len(clipped) >= 3:
                    clipped_holes.append(clipped)
            holes = clipped_holes
        else:
            pieces = clip_polyline(proj, clip_bounds)

        for piece in pieces:
            if elev_at is not None and not close and len(piece) >= 2:
                piece = orient_polyline_tags_downhill(
                    piece, elev_at=elev_at, to_map=to_map
                )
            coords = [to_map(x, y) for x, y in piece]
            # Křivky jen když volající zapne as_curves (vrstevnice: po DP simplify).
            # Plochy s dírami necháme polygonální – srázy/cesty as_curves nezapínají.
            if as_curves and not holes:
                mapped = convert_polyline_to_curves(
                    coords, closed=bool(closed_shape)
                )
                obj = _path_object(symbol_index, mapped)
            elif closed_shape and max_area_vertices:
                for ring_part, hole_parts in split_area_by_vertices(
                    piece, holes, max_area_vertices, max_area=max_area_m2
                ):
                    rings = [[to_map(x, y) for x, y in ring_part]] + [
                        [to_map(x, y) for x, y in hole] for hole in hole_parts
                    ]
                    obj = _area_object_with_holes(
                        symbol_index, rings, as_curves=area_as_curves
                    )
                    if obj:
                        out.append(obj)
                continue
            elif closed_shape:
                rings = [coords] + [[to_map(x, y) for x, y in hole] for hole in holes]
                obj = _area_object_with_holes(
                    symbol_index, rings, as_curves=area_as_curves
                )
                if obj:
                    out.append(obj)
                continue
            else:
                obj = _path_object(symbol_index, coords)
            if obj:
                out.append(obj)
    return out


def _pyogrio_layer_rows(path: Path | str, *, layer: str | None = None, force_2d: bool = True):
    """Iteruje (props, wkb) přes pyogrio.raw.read (API 0.13+: meta, fids, geoms, fields)."""
    import pyogrio.raw as pyogrio_raw

    meta, _fids, geoms, field_arrays = pyogrio_raw.read(
        str(path), layer=layer, force_2d=force_2d
    )
    if geoms is None:
        return
    raw_fields = meta.get("fields")
    field_names = [str(n) for n in raw_fields] if raw_fields is not None else []
    arrays = list(field_arrays) if field_arrays is not None else []
    n = len(geoms)
    for i in range(n):
        props = {
            name: arrays[j][i]
            for j, name in enumerate(field_names)
            if j < len(arrays)
        }
        yield props, geoms[i]


@dataclass
class OomObjectPart:
    name: str
    objects_xml: str
    count: int


ZABAGED_ROAD_PARTS = frozenset({"ZABAGED – Ulice", "ZABAGED – SilniceDalnice", "ZABAGED – SilniceNeevidovana"})
_LINE_OBJECT_RE = re.compile(r'<object type="1" symbol="(-?\d+)"[^>]*>.*?</object>', re.S)
_LINE_COORDS_RE = re.compile(r"<coords[^>]*>(.*?)</coords>", re.S)


def _object_line_m(obj_xml: str, um_to_m: float) -> list[tuple[float, float]]:
    m = _LINE_COORDS_RE.search(obj_xml)
    pts: list[tuple[float, float]] = []
    for tok in (m.group(1) if m else "").split(";"):
        xy = tok.split()
        if len(xy) >= 2:
            pts.append((int(xy[0]) * um_to_m, int(xy[1]) * um_to_m))
    return pts


def zabaged_roads_off_osm_lines(parts: list[OomObjectPart], *, preset_id: str, scale: int) -> list[OomObjectPart]:
    """Les / MTBO: úseky ulic ZABAGED ležící přímo na kreslené OSM čáře se nekreslí – táž ulice, kterou OSM vede
    jako chodník, pěší ulici nebo polní cestu (OSM je základ). Proti OSM silnicím se ZABAGED dedupuje už při importu;
    tady jen proti tomu, co z OSM cest opravdu zůstalo v mapě (nekreslený chodník u silnice ulici nesmaže). Chodník
    vedle ulice leží dál než ``ZABAGED_ROAD_ON_OSM_LINE_M`` (půlka vozovky), ulici tedy nenahradí.
    """
    if preset_id.startswith("sprint"):
        return parts
    from app.pipeline.osm_paths import (
        COVER_DROP,
        ZABAGED_REMNANT_MIN_M,
        ZABAGED_ROAD_ON_OSM_LINE_M,
        centerline_cover_fraction,
        centerline_index,
        clip_parallel_to_centerlines,
        polyline_length,
    )

    um_to_m = scale / 1_000_000.0
    osm_lines = [
        pts
        for p in parts
        if p.name == "OSM cesty"
        for m in _LINE_OBJECT_RE.finditer(p.objects_xml)
        if len(pts := _object_line_m(m.group(0), um_to_m)) >= 2
    ]
    if not osm_lines or not any(p.name in ZABAGED_ROAD_PARTS for p in parts):
        return parts
    index = centerline_index(osm_lines)
    match_m = ZABAGED_ROAD_ON_OSM_LINE_M
    out: list[OomObjectPart] = []
    for p in parts:
        if p.name not in ZABAGED_ROAD_PARTS:
            out.append(p)
            continue
        objects: list[str] = []
        for m in _LINE_OBJECT_RE.finditer(p.objects_xml):
            pts = _object_line_m(m.group(0), um_to_m)
            if len(pts) < 2:
                objects.append(m.group(0))
                continue
            if centerline_cover_fraction(pts, index, match_m=match_m) >= COVER_DROP:
                continue
            pieces = clip_parallel_to_centerlines(pts, index, match_m=match_m, sample_m=1.0)
            if len(pieces) == 1 and pieces[0] is pts:
                objects.append(m.group(0))
                continue
            for piece in pieces:
                cut_end = piece[0] != pts[0] or piece[-1] != pts[-1]
                if cut_end and polyline_length(piece) < ZABAGED_REMNANT_MIN_M:
                    continue
                objects.append(
                    _object_xml(int(m.group(1)), [_fmt(round(x / um_to_m), round(y / um_to_m)) for x, y in piece])
                )
        if objects:
            out.append(OomObjectPart(name=p.name, objects_xml="\n".join(objects), count=len(objects)))
    return out


# Les / MTBO: zbytek ZABAGED silnice po ořezu plochami z DTM a kresbou OSM kratší než tolik mm mapy, s koncem
# u plochy z DTM, se nekreslí (pahýl u koridoru, jako ``trim_along_corridor`` u OSM).
ZABAGED_COVER_STUB_MM = 1.0
ZABAGED_COVER_STUB_NEAR_M = 3.0


ZABAGED_TUNNEL_RAIL_EXTRA_M = 4.0  # navíc k okolí OSM kolejí v tunelu pro ZABAGED Tunel


def _polyline_length(pts) -> float:
    return sum(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(pts, pts[1:]))


def _drop_cover_stubs(line_parts, cover, scale: int):
    """Kusy čar bez pahýlů kratších než ``ZABAGED_COVER_STUB_MM`` mm s koncem do ``ZABAGED_COVER_STUB_NEAR_M`` m od ``cover``."""
    from shapely.geometry import LineString, Point

    stub_m = ZABAGED_COVER_STUB_MM * scale / 1000.0
    out = []
    for pts in line_parts:
        if len(pts) >= 2:
            ln = LineString(pts)
            if ln.length < stub_m and any(
                cover.distance(Point(p)) <= ZABAGED_COVER_STUB_NEAR_M for p in (pts[0], pts[-1])
            ):
                continue
        out.append(pts)
    return out


# Les / MTBO (mixed): ulice ZABAGED oříznutá o kresbu OSM silnice (``mixed_osm_road_band``) končila na její vnější hraně,
# takže okrajová linka OSM silnice zůstala přes ústí jako černá příčka (test B Barrandov 2026-11-04: 217 z 229 takových
# konců). Konec se prodlouží o tolik mm mapy (okrajová linka 0,27 mm + rezerva) do výplně – výplň je v sadě nad
# okrajovými linkami, ústí otevře Mapper.
ZABAGED_ROAD_JOIN_MM = 0.4
# Konec je na hraně pásu, je-li od ní do tolika m.
ZABAGED_ROAD_JOIN_TOL_M = 0.5


def _join_into_road_band(line_parts, band, scale: int):
    """Konce kusů ``line_parts`` na hraně ``band`` (pás kresby OSM silnic) prodlouží ve směru čáry o
    ``ZABAGED_ROAD_JOIN_MM`` do pásu; konec, jehož prodloužení by z pásu vyšlo (čára hranu jen míjí), zůstane."""
    import math

    from shapely.geometry import Point
    from shapely.prepared import prep

    if band is None or band.is_empty:
        return line_parts
    reach = ZABAGED_ROAD_JOIN_MM * scale / 1000.0
    edge = band.boundary
    inside = prep(band)
    out = []
    for pts in line_parts:
        pts = [(float(x), float(y)) for x, y, *_ in pts]
        if len(pts) < 2:
            out.append(pts)
            continue
        for at_start in (True, False):
            seq = pts if at_start else pts[::-1]
            end = seq[0]
            if edge.distance(Point(end)) > ZABAGED_ROAD_JOIN_TOL_M:
                continue
            ref = next((q for q in seq[1:] if math.dist(q, end) >= 2.0), seq[-1])
            d = math.dist(ref, end)
            if d <= 0:
                continue
            new = (end[0] + (end[0] - ref[0]) / d * reach, end[1] + (end[1] - ref[1]) / d * reach)
            mid = ((end[0] + new[0]) / 2, (end[1] + new[1]) / 2)
            if not (inside.contains(Point(new)) and inside.contains(Point(mid))):
                continue
            pts = [new, *pts] if at_start else [*pts, new]
        out.append(pts)
    return out


def _fmt(x: int, y: int, flags: int = 0) -> str:
    if flags:
        return f"{x} {y} {flags}"
    return f"{x} {y}"


# OpenOrienteering MapCoord flags (map_coord.h) – hodnoty se nesmí měnit.
MAP_COORD_CURVE_START = 1  # první ze 4 bodů kubické Bézier
MAP_COORD_CLOSE_POINT = 2
MAP_COORD_HOLE_POINT = 16
# OpenOrienteering MapCoord::DashPoint – fousy sloupů na vedení / dash symbol.
MAP_COORD_DASH_POINT = 32
# util.h: BEZIER_KAPPA / sqrt(2) – délka handle při „Převést na křivky“.
_BEZIER_HANDLE_DISTANCE = 0.390524291729


def _normalize_xy(dx: float, dy: float) -> tuple[float, float]:
    length = math.hypot(dx, dy)
    if length < 1e-12:
        return 0.0, 0.0
    return dx / length, dy / length


def convert_polyline_to_curves(
    coords: list[tuple[int, int]],
    *,
    closed: bool = False,
) -> list[tuple[int, int] | tuple[int, int, int]]:
    """Stejný algoritmus jako Mapper ``PathObject::convertRangeToCurves``.

    Polygonální úseky → kubické Bézier: bod se flagem CurveStart (1), dva
    handly, koncový bod. Uzavřená linie dostane na konci ClosePoint|HolePoint
    (18), stejně jako Mapper u uzavřených PathPart.
    """
    if len(coords) < 2:
        return [(int(x), int(y)) for x, y in coords]

    pts: list[list[int]] = [[int(x), int(y), 0] for x, y in coords]
    if closed:
        if pts[0][0] != pts[-1][0] or pts[0][1] != pts[-1][1]:
            pts.append([pts[0][0], pts[0][1], 0])
        if len(pts) < 3:
            pts[-1][2] = MAP_COORD_CLOSE_POINT | MAP_COORD_HOLE_POINT
            return [
                (p[0], p[1], p[2]) if p[2] else (p[0], p[1]) for p in pts
            ]

    start_index = 0
    end_index = len(pts) - 1
    pts[start_index][2] |= MAP_COORD_CURVE_START

    if closed:
        dx = float(pts[start_index + 1][0] - pts[end_index - 1][0])
        dy = float(pts[start_index + 1][1] - pts[end_index - 1][1])
    else:
        dx = float(pts[end_index][0] - pts[end_index - 1][0])
        dy = float(pts[end_index][1] - pts[end_index - 1][1])
    tx, ty = _normalize_xy(dx, dy)
    baseline = (
        math.hypot(
            pts[end_index][0] - pts[end_index - 1][0],
            pts[end_index][1] - pts[end_index - 1][1],
        )
        * _BEZIER_HANDLE_DISTANCE
    )
    end_handle = [
        round(pts[end_index][0] - tx * baseline),
        round(pts[end_index][1] - ty * baseline),
        0,
    ]

    if closed:
        dx = float(pts[start_index + 1][0] - pts[end_index - 1][0])
        dy = float(pts[start_index + 1][1] - pts[end_index - 1][1])
    else:
        dx = float(pts[start_index + 1][0] - pts[start_index][0])
        dy = float(pts[start_index + 1][1] - pts[start_index][1])
    tx, ty = _normalize_xy(dx, dy)
    baseline = (
        math.hypot(
            pts[start_index + 1][0] - pts[start_index][0],
            pts[start_index + 1][1] - pts[start_index][1],
        )
        * _BEZIER_HANDLE_DISTANCE
    )
    pts.insert(
        start_index + 1,
        [
            round(pts[start_index][0] + tx * baseline),
            round(pts[start_index][1] + ty * baseline),
            0,
        ],
    )
    end_index += 1

    c = start_index + 2
    while c < end_index:
        dx = float(pts[c + 1][0] - pts[c - 2][0])
        dy = float(pts[c + 1][1] - pts[c - 2][1])
        tx, ty = _normalize_xy(dx, dy)

        baseline = (
            math.hypot(pts[c][0] - pts[c - 2][0], pts[c][1] - pts[c - 2][1])
            * _BEZIER_HANDLE_DISTANCE
        )
        pts.insert(
            c,
            [
                round(pts[c][0] - tx * baseline),
                round(pts[c][1] - ty * baseline),
                0,
            ],
        )
        c += 1
        end_index += 1

        pts[c][2] |= MAP_COORD_CURVE_START

        baseline = (
            math.hypot(pts[c + 1][0] - pts[c][0], pts[c + 1][1] - pts[c][1])
            * _BEZIER_HANDLE_DISTANCE
        )
        pts.insert(
            c + 1,
            [
                round(pts[c][0] + tx * baseline),
                round(pts[c][1] + ty * baseline),
                0,
            ],
        )
        c += 1
        end_index += 1
        c += 1  # for-loop ++c v Mapperu

    pts.insert(end_index, end_handle)
    end_index += 1

    if closed:
        # Uzavírací bod (shodný s prvním) – ClosePoint|HolePoint jako u ploch.
        pts[end_index][2] |= MAP_COORD_CLOSE_POINT | MAP_COORD_HOLE_POINT

    out: list[tuple[int, int] | tuple[int, int, int]] = []
    for x, y, flags in pts:
        if flags:
            out.append((x, y, flags))
        else:
            out.append((x, y))
    return out


def _object_xml(symbol_index: int, pts: list[str]) -> str:
    body = ";".join(pts) + ";"
    return (
        f'            <object type="1" symbol="{symbol_index}">\n'
        f'                <coords count="{len(pts)}">{body}</coords>\n'
        f'                <pattern rotation="0"><coord x="0" y="0"/></pattern>\n'
        f"            </object>"
    )


def _path_object(
    symbol_index: int,
    coords: list[tuple[int, int] | tuple[int, int, int]],
) -> str:
    """LineString v OOM. Volitelný 3. prvek souřadnice = MapCoord flags (např. DashPoint 32)."""
    if len(coords) < 2:
        return ""
    pts: list[str] = []
    for c in coords:
        if len(c) >= 3:
            pts.append(_fmt(int(c[0]), int(c[1]), int(c[2])))
        else:
            pts.append(_fmt(int(c[0]), int(c[1])))
    return _object_xml(symbol_index, pts)


def _area_object_with_holes(
    symbol_index: int,
    rings: list[list[tuple[int, int]]],
    *,
    as_curves: bool = False,
) -> str:
    """Plocha v OOM = PathObject (type=1), prstence oddělené bodem s flagem 18.

    Díra se v Mapperu vykreslí průhledně, takže se pod ní objeví bílé pozadí.
    Les se proto z okolní plochy musí vyříznout – kreslit na něj vlastní
    symbol nejde, bílá v ISOM žádný symbol nemá.
    """
    pts: list[str] = []
    for index, coords in enumerate(rings):
        # Duplicitní uzavírací bod z polygonize pryč – doplníme si ho s flagem.
        ring = list(coords)
        if len(ring) >= 2 and ring[0] == ring[-1]:
            ring = ring[:-1]
        if len(ring) < 3:
            if index == 0:
                return ""
            continue
        if as_curves and len(ring) >= 3:
            # „Převést na křivky“ z Mapperu; konec prstence nese flag 18 sám.
            pts.extend(
                _fmt(*c) for c in convert_polyline_to_curves(ring, closed=True)
            )
            continue
        pts.extend(_fmt(x, y) for x, y in ring)
        pts.append(_fmt(ring[0][0], ring[0][1], 18))
    if not pts:
        return ""
    return _object_xml(symbol_index, pts)


_Ring = list[tuple[float, float]]


def split_area_by_vertices(
    ring: _Ring,
    holes: list[_Ring],
    max_vertices: int,
    *,
    max_area: float | None = None,
) -> list[tuple[_Ring, list[_Ring]]]:
    """Plochu nad limitem vrcholů / plochy (m²) rozřízne – přednostně v hrdlech.

    OCAD při výběru / posunu obrazovky přepočítává celý objekt bod po bodu –
    louka přes celou mapu s tisíci vrcholy ho brzdí o sekundy. Jen pro výplně
    bez obrysu (vegetace), jinak by byly řezy vidět. Viz ``area_split``.
    """
    from app.pipeline.area_split import split_area

    return split_area(ring, holes, max_vertices, max_area=max_area)


def _point_object(symbol_index: int, x: int, y: int) -> str:
    return (
        f'            <object type="0" symbol="{symbol_index}">\n'
        f'                <coords count="1">{_fmt(x, y)};</coords>\n'
        f"            </object>"
    )


def _polygon_parts(poly, ring_pts) -> list[_WkbPart]:
    """Obrys + díry jednoho OGR polygonu, ve stejném pořadí jako z WKB."""
    parts: list[_WkbPart] = []
    for i in range(poly.GetGeometryCount()):
        ring = poly.GetGeometryRef(i)
        if not ring:
            continue
        pts = ring_pts(ring)
        parts.append(("line", pts, True) if i == 0 else ("hole", pts))
    return parts


def _geom_objects(
    geom,
    symbol_index: int,
    *,
    ref_x: float,
    ref_y: float,
    scale: int,
    grivation_deg: float,
    ogr,
    elev_at=None,
    clip_bounds: Bounds | None = None,
) -> list[str]:
    """Rozloží OGR geometrii na díly a předá je společné cestě do OOM."""
    from osgeo import ogr as ogr_mod

    gtype = geom.GetGeometryType()
    parts: list[_WkbPart] = []

    def ring_pts(line) -> list[tuple[float, float]]:
        return [(line.GetX(i), line.GetY(i)) for i in range(line.GetPointCount())]

    if gtype in (ogr_mod.wkbPoint, ogr_mod.wkbPoint25D):
        parts.append(("point", geom.GetX(), geom.GetY()))
    elif gtype in (ogr_mod.wkbMultiPoint, ogr_mod.wkbMultiPoint25D):
        # ZABAGED bodové vrstvy (kříže, pomníky, stromy, balvany) jsou MultiPoint – dřív se nekreslily vůbec.
        for i in range(geom.GetGeometryCount()):
            sub = geom.GetGeometryRef(i)
            if sub:
                parts.append(("point", sub.GetX(), sub.GetY()))
    elif gtype in (ogr_mod.wkbLineString, ogr_mod.wkbLineString25D):
        parts.append(("line", ring_pts(geom), False))
    elif gtype in (ogr_mod.wkbMultiLineString, ogr_mod.wkbMultiLineString25D):
        for i in range(geom.GetGeometryCount()):
            sub = geom.GetGeometryRef(i)
            if sub:
                parts.append(("line", ring_pts(sub), False))
    elif gtype in (ogr_mod.wkbPolygon, ogr_mod.wkbPolygon25D):
        parts.extend(_polygon_parts(geom, ring_pts))
    elif gtype in (ogr_mod.wkbMultiPolygon, ogr_mod.wkbMultiPolygon25D):
        for i in range(geom.GetGeometryCount()):
            poly = geom.GetGeometryRef(i)
            if poly:
                parts.extend(_polygon_parts(poly, ring_pts))

    return _geom_parts_to_objects(
        parts,
        symbol_index,
        ref_x=ref_x,
        ref_y=ref_y,
        scale=scale,
        grivation_deg=grivation_deg,
        elev_at=elev_at,
        clip_bounds=clip_bounds,
    )


def _extract_shp_from_zip(zabaged_clean: Path, shp_name: str, dest_dir: Path) -> Path | None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(shp_name).stem
    with zipfile.ZipFile(zabaged_clean) as zf:
        for info in zf.infolist():
            if Path(info.filename).name.startswith(stem + "."):
                out = dest_dir / Path(info.filename).name
                out.write_bytes(zf.read(info))
    shp = dest_dir / shp_name
    return shp if shp.is_file() else None


def feature_props(feature, *, layer_name: str) -> dict[str, object]:
    props: dict[str, object] = {}
    for i in range(feature.GetFieldCount()):
        name = feature.GetFieldDefnRef(i).GetName()
        if not name:
            continue
        props[name] = feature.GetField(i)
    if "vrstva" not in props:
        props["vrstva"] = layer_name
    return props


def _ogr_line_parts_5514(geom) -> list[list[tuple[float, float]]]:
    if geom is None:
        return []
    name = geom.GetGeometryName()
    out: list[list[tuple[float, float]]] = []
    if name == "LINESTRING":
        pts = [
            (float(geom.GetX(i)), float(geom.GetY(i)))
            for i in range(geom.GetPointCount())
        ]
        if len(pts) >= 2:
            out.append(pts)
    elif name in {"MULTILINESTRING", "GEOMETRYCOLLECTION"}:
        for i in range(geom.GetGeometryCount()):
            out.extend(_ogr_line_parts_5514(geom.GetGeometryRef(i)))
    return out


def _wkb_line_parts_5514(wkb: bytes) -> list[list[tuple[float, float]]]:
    parts, _ = _wkb_parts(wkb)
    out: list[list[tuple[float, float]]] = []
    for part in parts:
        if part[0] == "line":
            pts = [(float(x), float(y)) for x, y in part[1]]  # type: ignore[misc]
            if len(pts) >= 2:
                out.append(pts)
    return out


def _wkb_area_m2(wkb: bytes) -> float | None:
    """Plocha polygonů z WKB (shoelace); None když nejde spočítat."""
    try:
        parts, _ = _wkb_parts(wkb)
    except Exception:
        return None
    total = 0.0
    found = False
    for part in parts:
        if part[0] != "line" or not part[2]:
            continue
        pts = part[1]
        if not isinstance(pts, list) or len(pts) < 3:
            continue
        a = 0.0
        for i in range(len(pts) - 1):
            x1, y1 = float(pts[i][0]), float(pts[i][1])
            x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
            a += x1 * y2 - x2 * y1
        total += abs(a) * 0.5
        found = True
    return total if found else None


def _hole_rings_as_area_objects(
    parts: list[_WkbPart],
    symbol_index: int,
    *,
    ref_x: float,
    ref_y: float,
    scale: int,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
) -> list[str]:
    """Každou díru polygonu vykreslí jako samostatnou plnou plochu (např. oliva 520)."""

    def to_map(x: float, y: float) -> tuple[int, int]:
        return projected_to_map_coord(
            x,
            y,
            ref_x=ref_x,
            ref_y=ref_y,
            scale=scale,
            grivation_deg=grivation_deg,
        )

    out: list[str] = []
    index = 0
    while index < len(parts):
        part = parts[index]
        index += 1
        if part[0] != "line" or not part[2]:
            continue
        holes: list[list[tuple[float, float]]] = []
        while index < len(parts) and parts[index][0] == "hole":
            holes.append(
                [(float(x), float(y)) for x, y in parts[index][1]]  # type: ignore[misc]
            )
            index += 1
        for hole in holes:
            ring = clip_ring(hole, clip_bounds) if clip_bounds is not None else hole
            if len(ring) < 3:
                continue
            coords = [to_map(x, y) for x, y in ring]
            obj = _area_object_with_holes(symbol_index, [coords])
            if obj:
                out.append(obj)
    return out


# Podíl plochy ZABAGED polygonu, který musí ležet pod OSM plochou téhož druhu, aby se vynechal.
OSM_COVER_MIN = 0.7


# Liniové vrstvy kolejí ZABAGED (ořez o tratě v tunelu z OSM).
ZABAGED_RAIL_LAYERS = frozenset({"ZeleznicniTrat", "ZeleznicniVlecka", "TramvajovaDraha"})


# Sprint: kratší potvrzený kus ZABAGED terénního stupně se nekreslí (m).
SPRINT_BANK_MIN_PIECE_M = 5.0


# Tratě / vlečky ZABAGED se v okolí železničního Tunelu ZABAGED (vyplněný ``kod_zelez``) nekreslí – osa OSM tunelu
# bývá od tratě ZABAGED až ~6 m (Chuchelský tunel way/4827132), ořez jen podle OSM nechal střed tunelu na povrchu.
ZABAGED_RAIL_TUNNEL_CLIP_LAYERS = frozenset({"ZeleznicniTrat", "ZeleznicniVlecka"})
ZABAGED_RAIL_TUNNEL_NEAR_M = 4.0


def _union_zones(zones: list):
    from shapely.ops import unary_union

    return unary_union(zones)


def _zabaged_rail_tunnel_zones(zabaged_clean: Path, dest_dir: Path, *, use_ogr: bool) -> dict:
    """{``kod_zelez``: okolí (``ZABAGED_RAIL_TUNNEL_NEAR_M``) železničních Tunelů ZABAGED} – prázdné bez shapely / vrstvy."""
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return {}
    shp_path = _extract_shp_from_zip(zabaged_clean, "Tunel.shp", dest_dir)
    if not shp_path:
        return {}
    rows: list[tuple[dict, list[list[tuple[float, float]]]]] = []
    if use_ogr:
        from osgeo import ogr

        ds = ogr.Open(str(shp_path))
        layer = ds.GetLayer() if ds else None
        for feature in layer or []:
            rows.append((feature_props(feature, layer_name="Tunel"), _ogr_line_parts_5514(feature.GetGeometryRef())))
    else:
        rows = [(props, _wkb_line_parts_5514(wkb)) for props, wkb in _pyogrio_layer_rows(shp_path)]
    by_kod: dict[str, list] = {}
    for props, parts in rows:
        kod = str(props.get("kod_zelez") or "").strip()
        if kod:
            by_kod.setdefault(kod, []).extend(LineString(p) for p in parts)
    return {kod: unary_union(lines).buffer(ZABAGED_RAIL_TUNNEL_NEAR_M) for kod, lines in by_kod.items() if lines}


ZABAGED_ORCHARD_LAYER = "OvocnySadZahrada"
ZABAGED_ORCHARD_CODE = "413"


def is_zabaged_orchard(layer_name: str, props: dict) -> bool:
    """ZABAGED „Ovocný sad, zahrada“ s druhem pozemku ovocný sad (``typ_pudy_k`` OS), ne zahrada ani jiná kultura."""
    return layer_name == ZABAGED_ORCHARD_LAYER and str((props or {}).get("typ_pudy_k") or "").strip().upper() == "OS"


def build_zabaged_object_parts(zabaged_clean: Path, **kwargs) -> list[OomObjectPart]:
    """Objekty ZABAGED pro mapu; shp z ZIPu se rozbalují do vlastní dočasné složky volání
    (les a MTBO se mohou sestavovat souběžně v různých procesech), po návratu se smaže."""
    import shutil
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix="_oom_objects_", dir=kwargs["work_dir"]))
    try:
        return _build_zabaged_object_parts(zabaged_clean, stage=stage, **kwargs)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _build_zabaged_object_parts(
    zabaged_clean: Path,
    *,
    stage: Path,
    vectorconf_name: str,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    work_dir: Path,
    clip_bounds: Bounds | None = None,
    courtyard_olive: bool = False,
    prefer_osm_path_lines: list[list[tuple[float, float]]] | None = None,
    osm_ground_lines: list[list[tuple[float, float]]] | None = None,
    omit_path_layers: bool = False,
    omit_layers: frozenset[str] | set[str] | None = None,
    max_ostatni_m2: float | None = MAX_OSTATNI_PLOCHA_M2,
    ostatni_as_403: bool = False,
    water_deck=None,
    osm_water_area=None,
    suppress_waterway_in_water: bool = False,
    osm_priority_areas: dict | None = None,
    dtm_cover=None,
    stub_cover=None,
    rail_tunnel_zone=None,
    prefer_osm_road_lines: list[list[tuple[float, float]]] | None = None,
    paved_clip=None,
    cliff_work_dir: Path | None = None,
    road_join_band=None,
    prefer_osm_wall_lines: list[list[tuple[float, float]]] | None = None,
    log=None,
    ortho_bounds: Bounds | None = None,
) -> list[OomObjectPart]:
    """``log``: zápis do logu jobu (souhrn potvrzení ZABAGED Silnice neevidovaná).
    ``ortho_bounds``: obálka, pro kterou se načte ortofoto k potvrzení Silnice neevidovaná (vybraný výřez);
    bez ní ``clip_bounds``.
    ``prefer_osm_wall_lines``: OSM zdi; ZABAGED Zed na téže čáře (do ``ZABAGED_WALL_MATCH_M``) se nekreslí.
    ``dtm_cover``: plochy chodníků a silnic z DTM (shapely); čáry cest ZABAGED se o ně ořežou.
    ``road_join_band`` (les / MTBO mixed): pás kresby OSM silnic; ulice s výplní, která na něm končí, se dotáhne do
    výplně OSM silnice (``_join_into_road_band``).
    ``stub_cover``: les / MTBO plochy z DTM (koridor, parkoviště, chodníky); pahýl ZABAGED silnice u nich se nekreslí
    (``_drop_cover_stubs``). Bez DTM None – kresba beze změny.

    ``paved_clip`` (les / MTBO): ``(road_clip, paved_network)`` jako u OSM cest – Ulice / SilniceDalnice se přes
    zpevněnou plochu (parkoviště, podélné stání slité s ulicí) nekreslí, jen napojení na hranu (``clip_road_in_paved``);
    Cesta / Pesina končí na hraně sítě zpevněných ploch.

    ``rail_tunnel_zone``: okolí tratí v tunelu z OSM – shapely, nebo {vrstva ZABAGED: shapely}
    (``osm_paths.rail_tunnel_zones``, tramvaj jen u tramvaje v tunelu, metro nic); železnice a tramvaj ZABAGED
    se v něm nekreslí (všechny presety).

    ``prefer_osm_road_lines`` (les / MTBO): kreslené OSM silnice; ZABAGED Ulice / SilniceDalnice se dedupují jen proti
    nim (ne proti OSM chodníku vedle ulice). Bez nich proti ``prefer_osm_path_lines``.

    Sprint: ZABAGED ``StupenSraz`` (104) jen v okolí skoků z naší detekce srázů (``cliffs_dem.dem_step_zone``
    nad ``cliff_work_dir``, pracovní adresář s ``temp/``; bez něj ``work_dir``).
    """
    _bank_zone: list = []

    def _sprint_bank_confirmed(line_parts: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
        """Sprint: ZABAGED terénní stupeň jen tam, kde skok potvrdí naše detekce srázů z DEM (cizí data jen potvrzují)."""
        if not preset_id.startswith("sprint") or not line_parts:
            return line_parts
        if not _bank_zone:
            from app.pipeline.cliffs_dem import dem_step_zone

            _bank_zone.append(dem_step_zone(cliff_work_dir or work_dir))
        zone = _bank_zone[0]
        if zone is None:
            return line_parts  # bez detekce z DEM (job bez srázů) kresba beze změny
        from shapely.geometry import LineString

        out: list[list[tuple[float, float]]] = []
        for pts in line_parts:
            if len(pts) < 2:
                continue
            inside = LineString(pts).intersection(zone)
            for g in getattr(inside, "geoms", [inside]):
                if g.geom_type == "LineString" and g.length >= SPRINT_BANK_MIN_PIECE_M:
                    out.append([(c[0], c[1]) for c in g.coords])
        return out

    use_ogr = True
    try:
        from osgeo import ogr
    except ImportError:
        use_ogr = False
        try:
            import pyogrio.raw  # noqa: F401
        except ImportError:
            return []

    rules = load_vectorconf(vectorconf_name)
    # Cesta (širší) má přednost před Pesina na stejné střednici.
    from app.pipeline.osm_paths import (
        COVER_DROP,
        MATCH_M,
        MIN_LENGTH_M,
        ZABAGED_OMIT_PATH_LAYERS,
        ZABAGED_PATH_LAYERS_OSM_FIRST,
        _SegmentIndex,
        centerline_cover_fraction,
        ZABAGED_CORRIDOR_MATCH_M,
        ZABAGED_PARALLEL_MATCH_M,
        ZABAGED_REMNANT_MIN_M,
        ZABAGED_WALL_MATCH_M,
        ZABAGED_WALL_REMNANT_MM,
        centerline_index,
        clip_parallel_to_centerlines,
        filter_lines_against_centerlines,
        polyline_length,
    )

    fill_courtyards = bool(courtyard_olive)
    olive_code = "527" if preset_id.startswith("mtbo") else "520"
    olive_index = (
        symbol_index_for_code(preset_id, scale, olive_code) if fill_courtyards else None
    )
    courtyard_objects: list[str] = []
    building_codes = frozenset({"521", "526"})
    # Ovocný sad ZABAGED (``typ_pudy_k`` OS) má pod olivou i značku sadu 413 (Petr 2026-11-25: sad je sad, přes něj
    # oliva, dokud nejde zjistit, že je přístupný); oliva je v sadě barev nad tečkami sadu, mapa vypadá jako dřív.
    orchard_index = symbol_index_for_code(preset_id, scale, ZABAGED_ORCHARD_CODE)
    orchard_objects: list[str] = []

    # OSM pěšiny/cesty mají přednost před ZABAGED na stejné střednici (všechny disciplíny).
    osm_first = bool(prefer_osm_path_lines)
    osm_blockers = prefer_osm_path_lines if osm_first else None

    wider_paths = _SegmentIndex()
    parts: list[OomObjectPart] = []
    with zipfile.ZipFile(zabaged_clean) as zf:
        shp_names = sorted(
            Path(n).name for n in zf.namelist() if n.lower().endswith(".shp")
        )

    def _emit_line_objects(
        line_parts: list[list[tuple[float, float]]],
        symbol_index: int,
    ) -> list[str]:
        return _geom_parts_to_objects(
            [("line", pts, False) for pts in line_parts],
            symbol_index,
            ref_x=ref_x,
            ref_y=ref_y,
            scale=scale,
            grivation_deg=grivation_deg,
            clip_bounds=clip_bounds,
        )

    osm_index = None

    def _emit_water_cut(
        wkb_bytes: bytes, symbol_index: int
    ) -> list[str] | None:
        """Vodní plocha (301) bez mostovek (`water_deck`); None = neřešit zde."""
        if water_deck is None:
            return None
        try:
            from shapely import wkb as _shp_wkb

            cut = _shp_wkb.loads(wkb_bytes).difference(water_deck)
        except Exception:
            return None
        if cut.is_empty:
            return []
        pieces = list(cut.geoms) if hasattr(cut, "geoms") else [cut]
        out: list[str] = []
        for piece in pieces:
            if piece.geom_type != "Polygon" or piece.is_empty:
                continue
            geom_parts, _ = _wkb_parts(piece.wkb)
            out.extend(
                _geom_parts_to_objects(
                    geom_parts,
                    symbol_index,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    clip_bounds=clip_bounds,
                )
            )
        return out

    def _covered_by_osm_area(layer: str, wkb_bytes: bytes) -> bool:
        """Priorita OSM: ZABAGED plocha pod / menší než OSM plocha se vynechá, bod u stejného OSM bodu také."""
        mask = (osm_priority_areas or {}).get(layer)
        if mask is None:
            return False
        try:
            from shapely import wkb as _shp_wkb

            g = _shp_wkb.loads(wkb_bytes)
            if not g.is_empty and g.geom_type in ("Point", "MultiPoint"):
                return mask.covers(g)  # bodový objekt (kříž, pomník, strom) se stejným OSM bodem vedle
            if g.is_empty or g.area <= 0:
                return False
            if not g.is_valid:
                g = g.buffer(0)
            return g.intersection(mask).area / g.area >= OSM_COVER_MIN
        except Exception:
            return False

    water_union = None  # vodní plochy (ZABAGED + OSM) – tok 306 pod nimi se nekreslí
    water_union_ready = False

    def _water_union():
        """Sjednocení vodních ploch 301.x (původní, bez vystřižení pod mosty)."""
        nonlocal water_union, water_union_ready
        if water_union_ready:
            return water_union
        water_union_ready = True
        try:
            from shapely import wkb as _shp_wkb
            from shapely.ops import unary_union
        except ImportError:
            return None
        polys = []
        if osm_water_area is not None and not osm_water_area.is_empty:
            polys.append(osm_water_area)
        shp = _extract_shp_from_zip(
            zabaged_clean, "VodniPlocha.shp", stage / "_VodniPlocha_mask"
        )
        if shp:
            try:
                for _props, w in _pyogrio_layer_rows(shp):
                    g = _shp_wkb.loads(bytes(w))
                    if not g.is_empty:
                        polys.append(g if g.is_valid else g.buffer(0))
            except Exception:
                pass
        if polys:
            # malá tolerance: tok vedený po okraji plochy nezanechá střepy
            water_union = unary_union(polys).buffer(0.3)
        return water_union

    def _emit_waterway_cut(wkb_bytes: bytes, symbol_index: int) -> list[str] | None:
        """Tok (306) bez částí pod vodní plochou; None = neřešit zde.

        Jen když je zapnuto ``suppress_waterway_in_water`` (všechny sady, les a MTBO od 3.103.1).
        """
        if not suppress_waterway_in_water:
            return None
        mask = _water_union()
        if mask is None:
            return None
        try:
            from shapely import wkb as _shp_wkb

            line = _shp_wkb.loads(wkb_bytes)
            cut = line.difference(mask)
        except Exception:
            return None
        if cut.equals(line):
            return None  # nic se nemění → původní cesta
        if cut.is_empty:
            return []
        pieces = list(cut.geoms) if hasattr(cut, "geoms") else [cut]
        out: list[str] = []
        for piece in pieces:
            if piece.geom_type != "LineString" or piece.length < 1.5:
                continue
            geom_parts, _ = _wkb_parts(piece.wkb)
            out.extend(
                _geom_parts_to_objects(
                    geom_parts,
                    symbol_index,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    clip_bounds=clip_bounds,
                )
            )
        return out

    # Les / MTBO (mixed = OSM + detaily ze ZABAGED): i ulice ustoupí OSM; sprint beze změny.
    # SilniceNeevidovana ustoupí OSM i ve sprintu: není v ``ZABAGED_PATH_LAYERS_PRIORITY`` (nepotvrzená čára nesmí
    # ořezat OSM), takže OSM track vedle ní by jinak zůstal a kreslila by se dvakrát.
    osm_first_layers = ZABAGED_PATH_LAYERS_OSM_FIRST | frozenset({"SilniceNeevidovana"}) | (
        frozenset() if preset_id.startswith("sprint") else frozenset({"Ulice", "SilniceDalnice", _ROAD_BRIDGE_LAYER})
    )

    road_layers = frozenset({"Ulice", "SilniceDalnice", "SilniceNeevidovana", _ROAD_BRIDGE_LAYER})

    def _major_road(code: str | None) -> bool:
        from app.pipeline.osm_paths import is_major_road_code

        return is_major_road_code(code, preset_id, scale)
    road_index = None
    ground_index = None
    paved_core = None

    def _clip_by_paved(line_parts: list[list[tuple[float, float]]], is_road: bool) -> list[list[tuple[float, float]]]:
        nonlocal paved_core
        from app.pipeline.dtm_sidewalks import clip_outside, end_at_edge
        from app.pipeline.osm_paths import ROAD_IN_PAVED_EDGE_M, clip_road_in_paved

        road_clip, network = paved_clip
        zone = road_clip if is_road else network
        if zone is None or zone.is_empty:
            return line_parts
        if is_road:
            if paved_core is None:
                paved_core = road_clip.buffer(-ROAD_IN_PAVED_EDGE_M)
            line_parts = [seg for pts in line_parts for seg in clip_road_in_paved(pts, road_clip, core=paved_core)]
        else:
            line_parts = [seg for pts in line_parts for seg in clip_outside(pts, network, MIN_LENGTH_M)]
        return [seg for pts in line_parts for seg in end_at_edge(pts, zone) if len(seg) >= 2]

    wall_index = centerline_index(prefer_osm_wall_lines) if prefer_osm_wall_lines else None
    unreg_confirmer: list = []

    def _confirm_unregistered(line_parts: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
        """ZABAGED Silnice neevidovaná jen tam, kde ji potvrdí DTM (plocha / osa DI) nebo ortofoto."""
        if not unreg_confirmer:
            from app.pipeline.zabaged_unregistered_roads import UnregisteredRoadConfirmer

            unreg_confirmer.append(UnregisteredRoadConfirmer(
                    cliff_work_dir or work_dir, log=log, bounds=ortho_bounds or clip_bounds
                ))
        return unreg_confirmer[0].confirm(line_parts)

    def _clip_on_lines(line_parts, index, match_m: float, remnant_min_m: float):
        """Kusy ZABAGED čar mimo souběh s čarami indexu (do ``match_m``); krátký zbytek po ořezu se zahodí."""
        out: list[list[tuple[float, float]]] = []
        for pts in line_parts:
            if centerline_cover_fraction(pts, index, match_m=match_m) >= COVER_DROP:
                continue
            for piece in clip_parallel_to_centerlines(pts, index, match_m=match_m, sample_m=1.0):
                cut_end = piece[0] != pts[0] or piece[-1] != pts[-1]
                if cut_end and polyline_length(piece) < remnant_min_m:
                    continue
                out.append(piece)
        return out

    zabaged_rail_tunnels = (
        _zabaged_rail_tunnel_zones(zabaged_clean, stage / "_rail_tunnels", use_ogr=use_ogr)
        if "Tunel.shp" in shp_names
        else {}
    )

    def _rail_zone(layer: str, props: dict | None = None):
        """Okolí kolejí v tunelu, které skryje vrstvu ZABAGED ``layer`` (None = nic): OSM koleje v tunelu
        a u tratí / vleček i železniční Tunel ZABAGED téže tratě (``kod_zelez``; trať bez kódu všechny)."""
        osm = rail_tunnel_zone.get(layer) if isinstance(rail_tunnel_zone, dict) else rail_tunnel_zone
        if layer not in ZABAGED_RAIL_TUNNEL_CLIP_LAYERS or not zabaged_rail_tunnels:
            return osm
        kod = str((props or {}).get("kod_zelez") or "").strip()
        own = zabaged_rail_tunnels.get(kod) if kod else _union_zones(list(zabaged_rail_tunnels.values()))
        if own is None:
            return osm
        return own if osm is None else _union_zones([osm, own])

    def _filter_vs_osm(
        line_parts: list[list[tuple[float, float]]],
        layer_name: str,
    ) -> list[list[tuple[float, float]]]:
        nonlocal osm_index, road_index, ground_index
        if layer_name == "Zed":
            if wall_index is None:
                return line_parts
            # Zeď ZABAGED na čáře OSM zdi je táž zeď (OSM je základ); souběh dál než pár metrů zůstává.
            return _clip_on_lines(line_parts, wall_index, ZABAGED_WALL_MATCH_M, ZABAGED_WALL_REMNANT_MM * scale / 1000.0)
        if layer_name == "SilniceNeevidovana":
            line_parts = _confirm_unregistered(line_parts)
        if dtm_cover is not None and layer_name in _DTM_CLIPPED_PATH_LAYERS:
            from app.pipeline.dtm_sidewalks import clip_outside

            line_parts = [p for pts in line_parts for p in clip_outside(pts, dtm_cover, MIN_LENGTH_M)]
        elif dtm_cover is not None and layer_name in _DTM_CLIPPED_UNDER_LAYERS and not preset_id.startswith("sprint"):
            from app.pipeline.dtm_sidewalks import clip_outside

            line_parts = [p for pts in line_parts for p in clip_outside(pts, dtm_cover, MIN_LENGTH_M)]
        if layer_name == "Tunel:silnice":
            # Tunel ZABAGED bez kódu železnice (i tramvaj pod povrchem) se v okolí OSM kolejí v tunelu nekreslí
            # (všechny presety); les / MTBO ho jako OSM tunel kreslí jen krátký (podchod).
            from app.pipeline.dtm_sidewalks import clip_outside
            from app.pipeline.osm_paths import TUNNEL_MAX_DRAW_M

            zone = _rail_zone("Tunel:silnice")
            if zone is not None:
                # osa tunelu ZABAGED vede od OSM kolejí až ~8 m → širší okolí než u kolejí ZABAGED
                zone = zone.buffer(ZABAGED_TUNNEL_RAIL_EXTRA_M)
                line_parts = [p for pts in line_parts for p in clip_outside(pts, zone, MIN_LENGTH_M)]
            if not preset_id.startswith("sprint"):
                line_parts = [pts for pts in line_parts if _polyline_length(pts) <= TUNNEL_MAX_DRAW_M]
        if paved_clip is not None and layer_name in _DTM_CLIPPED_PATH_LAYERS:
            line_parts = _clip_by_paved(line_parts, layer_name in road_layers)
        if preset_id.startswith("sprint") and layer_name == _ROAD_BRIDGE_LAYER and osm_ground_lines:
            # Sprint: silniční most ZABAGED na střednici OSM cesty, která v OSM most není (cyklostezka nad
            # pěším tunelem way/160570380 → 8m čára 501.31), se nekreslí. Souběh s OSM mostem zůstává.
            if ground_index is None:
                ground_index = centerline_index(osm_ground_lines)
            return [
                pts
                for pts in line_parts
                if centerline_cover_fraction(pts, ground_index, match_m=MATCH_M) < COVER_DROP
            ]
        if not osm_blockers or layer_name not in osm_first_layers:
            return line_parts
        if forest_drops_zabaged_without_osm(layer_name, preset_id, bool(osm_blockers)):
            return []
        if osm_index is None:
            osm_index = centerline_index(osm_blockers)
        blockers, index = osm_blockers, osm_index
        # Les / MTBO: pěšiny a cesty ZABAGED proti OSM se širší tolerancí (ulice ne – ty řeší pás kresby silnice).
        match_m = MATCH_M if preset_id.startswith("sprint") or layer_name in road_layers else ZABAGED_PARALLEL_MATCH_M
        if prefer_osm_road_lines is not None and layer_name in road_layers:
            # Ulice jen proti OSM silnicím: chodník vedle ulice ji nesmí nahradit.
            if road_index is None:
                road_index = centerline_index(prefer_osm_road_lines)
            blockers, index = prefer_osm_road_lines, road_index
        kept, _dropped = filter_lines_against_centerlines(
            line_parts,
            blockers,
            near_m=match_m,
            overlap_drop=COVER_DROP,
            min_length_m=MIN_LENGTH_M,
            index=index,
        )
        if preset_id.startswith("sprint"):
            return kept
        # Les / MTBO: souběžné úseky posunuté o pár metrů od OSM (méně než MATCH_M) se ořežou po úsecích;
        # krátký zbytek, který vznikl ořezem a nikam nevede, se zahodí.
        out: list[list[tuple[float, float]]] = []
        for pts in kept:
            pieces = clip_parallel_to_centerlines(pts, index, match_m=match_m)
            if len(pieces) == 1 and pieces[0] is pts:
                out.append(pts)
                continue
            for piece in pieces:
                # aspoň jeden konec vznikl ořezem (není to původní konec čáry)
                cut_end = piece[0] != pts[0] or piece[-1] != pts[-1]
                if cut_end and polyline_length(piece) < ZABAGED_REMNANT_MIN_M:
                    continue
                out.append(piece)
        # Les / MTBO: ZABAGED čára, která z většiny vede souběžně s OSM čarou dál než match_m (táž cesta nebo ulice
        # s jiným tvarem, Ochoza ~15 m, Vyšší Brod / Harrachov 10–40 m), se zahodí celá – OSM má přednost.
        return [
            pts
            for pts in out
            if centerline_cover_fraction(pts, index, match_m=ZABAGED_CORRIDOR_MATCH_M) < COVER_DROP
        ]

    skip_layers = frozenset(omit_layers or ())
    for shp_name in shp_names:
        layer_name = Path(shp_name).stem
        # Metro (ZABAGED an012) a stanice metra do orienťáckého podkladu nepatří.
        if layer_name in {"Metro", "StaniceMetra"}:
            continue
        if layer_name in skip_layers or layer_name in ZABAGED_TREE_ROW_LAYERS:
            continue
        if omit_path_layers and layer_name in ZABAGED_OMIT_PATH_LAYERS:
            continue
        if layer_name == "OstatniPlochaVSidlech" and max_ostatni_m2 is None:
            continue
        shp_path = _extract_shp_from_zip(zabaged_clean, shp_name, stage / layer_name)
        if not shp_path:
            continue
        objects: list[str] = []
        if use_ogr:
            ds = ogr.Open(str(shp_path))
            if not ds:
                continue
            layer = ds.GetLayer()
            if not layer:
                continue
            for feature in layer:
                props = feature_props(feature, layer_name=layer_name)
                if layer_name == "OstatniPlochaVSidlech":
                    geom_probe = feature.GetGeometryRef()
                    geom_area = (
                        float(geom_probe.GetArea())
                        if geom_probe is not None
                        else None
                    )
                    if ostatni_plocha_too_large(
                        props,
                        geom_area_m2=geom_area,
                        max_area_m2=max_ostatni_m2
                        if max_ostatni_m2 is not None
                        else MAX_OSTATNI_PLOCHA_M2,
                    ):
                        continue
                rule = match_feature(props, rules)
                if not rule:
                    continue
                if layer_name == "Tunel" and rule.symbol_name in {"railway", "tramway"}:
                    continue  # železniční tunel: trať pod zemí se nekreslí (jen ořízne koleje, ``_rail_zone``)
                code = oom_code_for_vectorconf_rule(
                    rule.symbol_name,
                    rule.kp_code,
                    layer_name,
                    preset_id=preset_id,
                    scale=scale,
                )
                if (
                    layer_name == "OstatniPlochaVSidlech"
                    and ostatni_as_403
                    and code
                ):
                    code = "403"
                if not code:
                    continue
                symbol_index = symbol_index_for_code(preset_id, scale, code)
                if symbol_index is None:
                    continue
                geom = feature.GetGeometryRef()
                if geom is None:
                    continue
                if osm_priority_areas and _covered_by_osm_area(
                    layer_name, bytes(geom.ExportToWkb())
                ):
                    continue
                line_parts = _ogr_line_parts_5514(geom)
                flt_layer = (
                    f"{layer_name}:silnice"
                    if layer_name in ("Most", "Tunel", "Podjezd") and rule.symbol_name == "road-path"
                    else layer_name
                )
                line_parts = _filter_vs_osm(line_parts, flt_layer)
                if layer_name == "Pesina" and line_parts:
                    if all(
                        centerline_cover_fraction(pts, wider_paths, match_m=MATCH_M)
                        >= COVER_DROP
                        for pts in line_parts
                    ):
                        continue
                # StupenSraz → 104: stejný min-length + zamotané jako DEM (~50 m @ 10k).
                if layer_name == "StupenSraz":
                    line_parts = filter_earth_bank_lines(_sprint_bank_confirmed(line_parts), scale=scale)
                    if not line_parts:
                        continue
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name == "Zed" and wall_index is not None:
                    if line_parts:
                        objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif (
                    osm_first
                    and layer_name in ZABAGED_PATH_LAYERS_OSM_FIRST
                ):
                    if not line_parts:
                        continue
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif (
                    (dtm_cover is not None or paved_clip is not None or osm_first or flt_layer == "Tunel:silnice")
                    and not preset_id.startswith("sprint")
                    and (
                        layer_name in _DTM_CLIPPED_PATH_LAYERS
                        or flt_layer == _ROAD_BRIDGE_LAYER
                        or (flt_layer in _DTM_CLIPPED_UNDER_LAYERS and dtm_cover is not None)
                        or flt_layer == "Tunel:silnice"  # ořez kolejí v tunelu a délky (``_filter_vs_osm``) i bez DTM
                    )
                ):
                    # Les / MTBO (mixed): Ulice / SilniceDalnice ořezané o kresbu OSM silnic (``_filter_vs_osm``),
                    # ne původní geometrie (Strakonická dvakrát: ZABAGED 503 + OSM 502.1).
                    if stub_cover is not None and layer_name in road_layers:
                        line_parts = _drop_cover_stubs(line_parts, stub_cover, scale)
                    if road_join_band is not None and layer_name in road_layers and _major_road(code):
                        line_parts = _join_into_road_band(line_parts, road_join_band, scale)
                    if not line_parts:
                        continue
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif preset_id.startswith("sprint") and dtm_cover is not None and layer_name in _DTM_CLIPPED_PATH_LAYERS:
                    # Sprint: Ulice / SilniceDalnice ořezané o plochy z DTM (``_filter_vs_osm``), ne původní geometrie –
                    # jinak čára 501.31 přes plochu silnice z DTM (Vlachovická way/664421805, 718 m dvakrát).
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif preset_id.startswith("sprint") and flt_layer == _ROAD_BRIDGE_LAYER and osm_ground_lines:
                    # Sprint: silniční most bez protějšku v OSM (``_filter_vs_osm``)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name == "SilniceNeevidovana":
                    # Sprint bez ploch z DTM: jen potvrzené úseky (``_filter_vs_osm``), ne původní geometrie.
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name in ZABAGED_RAIL_LAYERS and _rail_zone(layer_name, props) is not None:
                    # Trať v tunelu (OSM tunnel / layer < 0, Tunel ZABAGED) se nekreslí, jen vjezd (les, MTBO i sprint).
                    from app.pipeline.dtm_sidewalks import clip_outside

                    zone = _rail_zone(layer_name, props)
                    kept = [p for pts in line_parts for p in clip_outside(pts, zone, MIN_LENGTH_M)]
                    objects.extend(_emit_line_objects(kept, symbol_index))
                else:
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    cut_objs = (
                        _emit_water_cut(bytes(geom.ExportToWkb()), symbol_index)
                        if code == "301"
                        else _emit_waterway_cut(bytes(geom.ExportToWkb()), symbol_index)
                        if code == "306"
                        else None
                    )
                    if cut_objs is not None:
                        objects.extend(cut_objs)
                    else:
                        objects.extend(
                            _geom_objects(
                                geom,
                                symbol_index,
                                ref_x=ref_x,
                                ref_y=ref_y,
                                scale=scale,
                                grivation_deg=grivation_deg,
                                clip_bounds=clip_bounds,
                                ogr=ogr,
                            )
                        )
                if orchard_index is not None and is_zabaged_orchard(layer_name, props):
                    geom_parts, _ = _wkb_parts(bytes(geom.ExportToWkb()))
                    orchard_objects.extend(
                        _geom_parts_to_objects(
                            geom_parts,
                            orchard_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                        )
                    )
                if fill_courtyards and olive_index is not None and code in building_codes:
                    # Budova s dírou = nepřístupný dvůr → plná oliva přes detaily uvnitř.
                    courtyard_objects.extend(
                        _hole_rings_as_area_objects(
                            _geom_to_parts(geom),
                            olive_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                        )
                    )
        else:
            for props, wkb in _pyogrio_layer_rows(shp_path):
                if "vrstva" not in props:
                    props["vrstva"] = layer_name
                if layer_name == "OstatniPlochaVSidlech" and ostatni_plocha_too_large(
                    props,
                    geom_area_m2=_wkb_area_m2(wkb),
                    max_area_m2=max_ostatni_m2
                    if max_ostatni_m2 is not None
                    else MAX_OSTATNI_PLOCHA_M2,
                ):
                    continue
                rule = match_feature(props, rules)
                if not rule:
                    continue
                if layer_name == "Tunel" and rule.symbol_name in {"railway", "tramway"}:
                    continue  # železniční tunel: trať pod zemí se nekreslí (jen ořízne koleje, ``_rail_zone``)
                code = oom_code_for_vectorconf_rule(
                    rule.symbol_name,
                    rule.kp_code,
                    layer_name,
                    preset_id=preset_id,
                    scale=scale,
                )
                if (
                    layer_name == "OstatniPlochaVSidlech"
                    and ostatni_as_403
                    and code
                ):
                    code = "403"
                if not code:
                    continue
                symbol_index = symbol_index_for_code(preset_id, scale, code)
                if symbol_index is None:
                    continue
                if osm_priority_areas and _covered_by_osm_area(layer_name, bytes(wkb)):
                    continue
                line_parts = _wkb_line_parts_5514(wkb)
                flt_layer = (
                    f"{layer_name}:silnice"
                    if layer_name in ("Most", "Tunel", "Podjezd") and rule.symbol_name == "road-path"
                    else layer_name
                )
                line_parts = _filter_vs_osm(line_parts, flt_layer)
                if layer_name == "Pesina" and line_parts:
                    if all(
                        centerline_cover_fraction(pts, wider_paths, match_m=MATCH_M)
                        >= COVER_DROP
                        for pts in line_parts
                    ):
                        continue
                if layer_name == "StupenSraz":
                    line_parts = filter_earth_bank_lines(_sprint_bank_confirmed(line_parts), scale=scale)
                    if not line_parts:
                        continue
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name == "Zed" and wall_index is not None:
                    if line_parts:
                        objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif (
                    osm_first
                    and layer_name in ZABAGED_PATH_LAYERS_OSM_FIRST
                ):
                    if not line_parts:
                        continue
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif (
                    (dtm_cover is not None or paved_clip is not None or osm_first or flt_layer == "Tunel:silnice")
                    and not preset_id.startswith("sprint")
                    and (
                        layer_name in _DTM_CLIPPED_PATH_LAYERS
                        or flt_layer == _ROAD_BRIDGE_LAYER
                        or (flt_layer in _DTM_CLIPPED_UNDER_LAYERS and dtm_cover is not None)
                        or flt_layer == "Tunel:silnice"  # ořez kolejí v tunelu a délky (``_filter_vs_osm``) i bez DTM
                    )
                ):
                    # Les / MTBO (mixed): Ulice / SilniceDalnice ořezané o kresbu OSM silnic (``_filter_vs_osm``),
                    # ne původní geometrie (Strakonická dvakrát: ZABAGED 503 + OSM 502.1).
                    if stub_cover is not None and layer_name in road_layers:
                        line_parts = _drop_cover_stubs(line_parts, stub_cover, scale)
                    if road_join_band is not None and layer_name in road_layers and _major_road(code):
                        line_parts = _join_into_road_band(line_parts, road_join_band, scale)
                    if not line_parts:
                        continue
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif preset_id.startswith("sprint") and dtm_cover is not None and layer_name in _DTM_CLIPPED_PATH_LAYERS:
                    # Sprint: Ulice / SilniceDalnice ořezané o plochy z DTM (``_filter_vs_osm``), ne původní geometrie –
                    # jinak čára 501.31 přes plochu silnice z DTM (Vlachovická way/664421805, 718 m dvakrát).
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif preset_id.startswith("sprint") and flt_layer == _ROAD_BRIDGE_LAYER and osm_ground_lines:
                    # Sprint: silniční most bez protějšku v OSM (``_filter_vs_osm``)
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name == "SilniceNeevidovana":
                    # Sprint bez ploch z DTM: jen potvrzené úseky (``_filter_vs_osm``), ne původní geometrie.
                    objects.extend(_emit_line_objects(line_parts, symbol_index))
                elif layer_name in ZABAGED_RAIL_LAYERS and _rail_zone(layer_name, props) is not None:
                    # Trať v tunelu (OSM tunnel / layer < 0, Tunel ZABAGED) se nekreslí, jen vjezd (les, MTBO i sprint).
                    from app.pipeline.dtm_sidewalks import clip_outside

                    zone = _rail_zone(layer_name, props)
                    kept = [p for pts in line_parts for p in clip_outside(pts, zone, MIN_LENGTH_M)]
                    objects.extend(_emit_line_objects(kept, symbol_index))
                else:
                    if layer_name == "Cesta":
                        for pts in line_parts:
                            wider_paths.add_line(pts)
                    cut_objs = (
                        _emit_water_cut(bytes(wkb), symbol_index)
                        if code == "301"
                        else _emit_waterway_cut(bytes(wkb), symbol_index)
                        if code == "306"
                        else None
                    )
                    if cut_objs is not None:
                        objects.extend(cut_objs)
                    else:
                        geom_parts, _ = _wkb_parts(wkb)
                        objects.extend(
                            _geom_parts_to_objects(
                                geom_parts,
                                symbol_index,
                                ref_x=ref_x,
                                ref_y=ref_y,
                                scale=scale,
                                grivation_deg=grivation_deg,
                                clip_bounds=clip_bounds,
                            )
                        )
                if orchard_index is not None and is_zabaged_orchard(layer_name, props):
                    geom_parts, _ = _wkb_parts(wkb)
                    orchard_objects.extend(
                        _geom_parts_to_objects(
                            geom_parts,
                            orchard_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                        )
                    )
                if fill_courtyards and olive_index is not None and code in building_codes:
                    geom_parts, _ = _wkb_parts(wkb)
                    courtyard_objects.extend(
                        _hole_rings_as_area_objects(
                            geom_parts,
                            olive_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                        )
                    )
        if objects:
            parts.append(
                OomObjectPart(
                    name=f"ZABAGED – {layer_name}",
                    objects_xml="\n".join(objects),
                    count=len(objects),
                )
            )
    if unreg_confirmer and log:
        log(unreg_confirmer[0].summary())
    if orchard_objects:
        parts.append(
            OomObjectPart(
                name="ZABAGED – ovocné sady (413)",
                objects_xml="\n".join(orchard_objects),
                count=len(orchard_objects),
            )
        )
    if courtyard_objects:
        parts.append(
            OomObjectPart(
                name="ZABAGED – dvory (oliva)",
                objects_xml="\n".join(courtyard_objects),
                count=len(courtyard_objects),
            )
        )
    return parts


def _geom_to_parts(geom) -> list[_WkbPart]:
    """OGR geometrie → stejné parts jako WKB (obrys + díry)."""
    gtype = geom.GetGeometryType() % 1000
    parts: list[_WkbPart] = []

    def ring_pts(ring) -> list[tuple[float, float]]:
        n = ring.GetPointCount()
        return [(ring.GetX(i), ring.GetY(i)) for i in range(n)]

    if gtype == 3:
        parts.extend(_polygon_parts(geom, ring_pts))
    elif gtype == 6:
        for i in range(geom.GetGeometryCount()):
            poly = geom.GetGeometryRef(i)
            if poly is not None:
                parts.extend(_polygon_parts(poly, ring_pts))
    return parts


def _collect_dxf_line_parts(path: Path, *, use_ogr: bool) -> list[list[tuple[float, float]]]:
    """Všechny LINESTRING z DXF (srázy = spousta 2bodových úseček).

    Cliff DXF z ``write_cliff_ticks_dxf`` čteme nativně – GDAL OGR na minimálním
    ASCII DXF (bez TABLES) v Dockeru často vrátí 0 prvků.
    """
    path = Path(path)
    name = path.name.lower()
    if name in {"c_rock.dxf", "c2g.dxf"} or name.startswith(
        "cliffs_"
    ):
        from app.pipeline.cliffs_dem import parse_cliff_ticks_dxf

        ticks = parse_cliff_ticks_dxf(path)
        if ticks:
            return [[a, b] for a, b in ticks]

    out: list[list[tuple[float, float]]] = []
    if use_ogr:
        from osgeo import ogr

        ds = ogr.Open(str(path))
        if not ds:
            return out
        for i in range(ds.GetLayerCount()):
            layer = ds.GetLayerByIndex(i)
            if not layer:
                continue
            for feature in layer:
                geom = feature.GetGeometryRef()
                if geom is None:
                    continue
                out.extend(_ogr_line_parts_5514(geom))
        return out
    import pyogrio

    for layer_name, _layer_type in pyogrio.list_layers(path):
        for _props, wkb in _pyogrio_layer_rows(path, layer=layer_name):
            out.extend(_wkb_line_parts_5514(wkb))
    return out


def _load_building_rings_for_cliffs(
    *,
    zabaged_clean: Path | None,
    work_dir: Path | None,
) -> list[list[tuple[float, float]]]:
    """Budovy ZABAGED (+ OSM fallback) v S-JTSK – filtr srázů přes dům."""
    rings: list[list[tuple[float, float]]] = []
    if zabaged_clean is not None and zabaged_clean.is_file():
        try:
            from app.pipeline.osm_paths import _zabaged_polygons
            from app.pipeline.ruian_buildings import ZABAGED_OMIT_BUILDING_LAYERS

            rings.extend(
                _zabaged_polygons(
                    zabaged_clean, layers=frozenset(ZABAGED_OMIT_BUILDING_LAYERS)
                )
            )
        except Exception:
            pass
    if work_dir is not None:
        gj = work_dir / "osm_paths" / "buildings.geojson"
        if gj.is_file():
            try:
                import json

                data = json.loads(gj.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = None
            if data:
                from app.pipeline.dtm_import import dtm_owns_buildings, merge_dtm_buildings

                feats_in = list(data.get("features") or [])
                if dtm_owns_buildings(work_dir):
                    feats_in = merge_dtm_buildings(work_dir, feats_in)
                for feat in feats_in:
                    geom = feat.get("geometry") or {}
                    gtype = geom.get("type")
                    coords = geom.get("coordinates") or []
                    if gtype == "Polygon" and coords:
                        ring = [(float(x), float(y)) for x, y in coords[0]]
                        if len(ring) >= 3:
                            rings.append(ring)
                    elif gtype == "MultiPolygon":
                        for poly in coords:
                            if not poly:
                                continue
                            ring = [(float(x), float(y)) for x, y in poly[0]]
                            if len(ring) >= 3:
                                rings.append(ring)
    return rings


def _load_zabaged_line_parts(
    zabaged_clean: Path,
    *,
    layers: frozenset[str],
) -> list[list[tuple[float, float]]]:
    """Liniové ZABAGED geometrie (S-JTSK) pro occupancy filtr skal."""
    if not layers or not zabaged_clean.is_file():
        return []
    try:
        from app.pipeline.osm_paths import (
            _iter_line_parts_from_shp,
            _zabaged_shp_members,
        )
    except Exception:
        return []
    members = _zabaged_shp_members(zabaged_clean, layers=layers)
    if not members:
        return []
    import shutil
    import tempfile
    from zipfile import ZipFile

    lines: list[list[tuple[float, float]]] = []
    stage = Path(tempfile.mkdtemp(prefix="rock_occ_ln_"))
    try:
        with ZipFile(zabaged_clean) as zf:
            names = set(zf.namelist())
            for _canon, member in members:
                stem = Path(member).stem
                for n in names:
                    nn = n.replace("\\", "/")
                    if Path(nn).stem.lower() != stem.lower():
                        continue
                    if Path(nn).suffix.lower() not in {
                        ".shp",
                        ".shx",
                        ".dbf",
                        ".prj",
                        ".cpg",
                    }:
                        continue
                    dest = stage / Path(nn).name
                    if not dest.exists():
                        dest.write_bytes(zf.read(n))
        want = {n.lower() for n in layers}
        for shp in sorted(stage.glob("*.shp")):
            if shp.stem.lower() not in want:
                continue
            try:
                lines.extend(_iter_line_parts_from_shp(shp))
            except Exception:
                continue
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return lines


def _load_rock_occupancy_blockers(
    *,
    zabaged_clean: Path | None,
    work_dir: Path | None,
) -> tuple[list[list[tuple[float, float]]], list[list[tuple[float, float]]]]:
    """Polygony + linie, které skálu potlačí (bez zeleně/bílé/vrstevnic)."""
    polys: list[list[tuple[float, float]]] = []
    lines: list[list[tuple[float, float]]] = []
    assert not (
        _ROCK_OCCUPANCY_POLY_LAYERS & _ROCK_OCCUPANCY_EXCEPTION_LAYERS
    ), "poly blockers must not include vegetation exceptions"
    assert not (
        _ROCK_OCCUPANCY_LINE_LAYERS & _ROCK_OCCUPANCY_EXCEPTION_LAYERS
    ), "line blockers must not include vegetation exceptions"

    if zabaged_clean is not None and zabaged_clean.is_file():
        try:
            from app.pipeline.osm_paths import _zabaged_polygons

            polys.extend(
                _zabaged_polygons(
                    zabaged_clean, layers=_ROCK_OCCUPANCY_POLY_LAYERS
                )
            )
        except Exception:
            pass
        try:
            lines.extend(
                _load_zabaged_line_parts(
                    zabaged_clean, layers=_ROCK_OCCUPANCY_LINE_LAYERS
                )
            )
        except Exception:
            pass

    if work_dir is not None:
        try:
            from app.pipeline.osm_paths import load_osm_path_lines

            lines.extend(load_osm_path_lines(work_dir))
        except Exception:
            pass
        # OSM vodní plochy / zpevněné z features.geojson (pokud jsou).
        feat_gj = work_dir / "osm_paths" / "features.geojson"
        if feat_gj.is_file():
            try:
                import json

                data = json.loads(feat_gj.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = None
            if data:
                blocker_kinds = frozenset(
                    {
                        "water_body",
                        "wetland",
                        "wetland_indistinct",
                        "parking",
                        "playground",
                        "pitch",
                        "pedestrian_area",
                        "platform",
                        "building",
                        "water_well_building",
                        "ruin",  # OSM zříceniny jen mimo Česko (jako ZABAGED RozvalinaZricenina)
                    }
                )
                # waterway = OSM vodní toky, rail_line / tram_line = OSM koleje (jen mimo Česko, v Česku je blokuje
                # ZABAGED VodniTok / ZeleznicniTrat / TramvajovaDraha)
                line_kinds = frozenset(
                    {"fence", "wall", "power_line", "power_line_major", "waterway", "rail_line", "tram_line"}
                )
                # hedge = vegetace → výjimka (neblokuje)
                for feat in data.get("features") or []:
                    props = feat.get("properties") or {}
                    kind = str(props.get("kind") or "").strip().lower()
                    geom = feat.get("geometry") or {}
                    gtype = geom.get("type")
                    coords = geom.get("coordinates") or []
                    if kind in blocker_kinds and gtype == "Polygon" and coords:
                        ring = [(float(x), float(y)) for x, y in coords[0]]
                        if len(ring) >= 3:
                            polys.append(ring)
                    elif kind in blocker_kinds and gtype == "MultiPolygon":
                        for poly in coords:
                            if not poly:
                                continue
                            ring = [(float(x), float(y)) for x, y in poly[0]]
                            if len(ring) >= 3:
                                polys.append(ring)
                    elif kind in line_kinds and gtype == "LineString" and len(coords) >= 2:
                        lines.append([(float(x), float(y)) for x, y in coords])
    return polys, lines


_DEPRESSION_LINE_LAYERS = frozenset(
    {"VodniTok", "SilniceDalnice", "Cesta", "Ulice", "Pesina", "TramvajovaDraha", "ZeleznicniTrat", "ZeleznicniVlecka"}
)
_DEPRESSION_OSM_LINE_KINDS = frozenset({"waterway", "rail_line", "tram_line"})


def _load_depression_blocker_lines(
    *, zabaged_clean: Path | None, work_dir: Path | None
) -> list[list[tuple[float, float]]]:
    """Osy cest, vodních toků a tratí (OSM + ZABAGED), u kterých se ďolík / jáma z DEM nekreslí."""
    lines: list[list[tuple[float, float]]] = []
    if zabaged_clean is not None and zabaged_clean.is_file():
        try:
            lines.extend(_load_zabaged_line_parts(zabaged_clean, layers=_DEPRESSION_LINE_LAYERS))
        except Exception:
            pass
    if work_dir is None:
        return lines
    try:
        from app.pipeline.osm_paths import load_osm_path_lines

        lines.extend(load_osm_path_lines(work_dir))
    except Exception:
        pass
    feat_gj = work_dir / "osm_paths" / "features.geojson"
    if feat_gj.is_file():
        try:
            import json

            data = json.loads(feat_gj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        for feat in (data or {}).get("features") or []:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if str(props.get("kind") or "").lower() in _DEPRESSION_OSM_LINE_KINDS and geom.get("type") == "LineString" and len(coords) >= 2:
                lines.append([(float(c[0]), float(c[1])) for c in coords])
    return lines


def _osm_boulder_points(work_dir: Path | None) -> list[tuple[float, float]]:
    """Balvany z OSM (``kind == "boulder"``, jen mimo Česko): balvan z DEM u nich se nekreslí podruhé."""
    if work_dir is None:
        return []
    path = work_dir / "osm_paths" / "features.geojson"
    if not path.is_file():
        return []
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out: list[tuple[float, float]] = []
    for feat in data.get("features") or []:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") == "boulder" and geom.get("type") == "Point":
            x, y = geom.get("coordinates")[:2]
            out.append((float(x), float(y)))
    return out


def build_dxf_object_part(
    kp_cwd: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    cliff_symbol: str = "auto",
    clip_bounds: Bounds | None = None,
    zabaged_clean: Path | None = None,
    building_rings: list[list[tuple[float, float]]] | None = None,
    contour_interval_m: float | None = None,
) -> OomObjectPart | None:
    use_ogr = True
    try:
        from osgeo import ogr
    except ImportError:
        use_ogr = False
        try:
            import pyogrio.raw  # noqa: F401
        except ImportError:
            return None

    temp = kp_cwd / "temp"
    if not temp.is_dir():
        return None
    include_cliffs = cliff_symbol != KP_CLIFF_OFF
    dxf_map = collect_dxf_for_zip(temp, include_cliffs=include_cliffs)
    if not dxf_map:
        return None

    objects: list[str] = []
    elev_at = _load_dem_elev(kp_cwd)
    cliff_dem = _load_cliff_dem(kp_cwd)
    cliff_groups: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {}
    had_dense_polys = False
    drop_dropped = 0
    drop_unmeasured = 0
    earth_tangled = 0
    earth_pit_skip = 0
    rock_depression_skip = 0
    rock_polys_n = 0
    rock_ticks_n = 0
    earth_lines_n = 0
    overlap_drop = 0
    earth_overlap_drop = 0
    building_drop = 0
    occupancy_drop = 0
    dense_contour_drop = 0
    boulder_pts: list[tuple[float, float]] = []
    boulder_index: int | None = None
    depression_pts: list[tuple[int, list[tuple[float, float]]]] = []
    for zip_name, path in sorted(dxf_map.items()):
        code = oom_code_for_dxf(
            zip_name, preset_id=preset_id, cliff_symbol=cliff_symbol
        )
        if not code:
            continue
        symbol_index = symbol_index_for_code(preset_id, scale, code)
        if symbol_index is None:
            continue
        if zip_name == DXF_BOULDERS:
            boulder_index = symbol_index
            boulder_pts = parse_point_dxf(path)
            continue
        if zip_name in DEPRESSION_DXFS:
            depression_pts.append((symbol_index, parse_point_dxf(path)))
            continue
        if zip_name in _CLIFF_DXF_NAMES:
            group = cliff_groups.setdefault(code, [])
            for pts in _collect_dxf_line_parts(path, use_ogr=use_ogr):
                if len(pts) == 2:
                    group.append((pts[0], pts[1]))
                elif len(pts) > 2:
                    for i in range(1, len(pts)):
                        group.append((pts[i - 1], pts[i]))
            continue
        if use_ogr:
            ds = ogr.Open(str(path))
            if not ds:
                continue
            for i in range(ds.GetLayerCount()):
                layer = ds.GetLayerByIndex(i)
                if not layer:
                    continue
                for feature in layer:
                    geom = feature.GetGeometryRef()
                    if geom is None:
                        continue
                    objects.extend(
                        _geom_objects(
                            geom,
                            symbol_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                            ogr=ogr,
                        )
                    )
        else:
            import pyogrio

            for layer_name, _layer_type in pyogrio.list_layers(path):
                for _props, wkb in _pyogrio_layer_rows(path, layer=layer_name):
                    geom_parts, _ = _wkb_parts(wkb)
                    objects.extend(
                        _geom_parts_to_objects(
                            geom_parts,
                            symbol_index,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                            clip_bounds=clip_bounds,
                        )
                    )

    if any(pts for _i, pts in depression_pts):
        dep_lines = _load_depression_blocker_lines(zabaged_clean=zabaged_clean, work_dir=kp_cwd)
        for dep_index, pts in depression_pts:
            pts, _dropped = filter_depressions_near_lines(pts, dep_lines)
            objects.extend(
                _geom_parts_to_objects(
                    [("point", x, y) for x, y in pts],
                    dep_index,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    clip_bounds=clip_bounds,
                )
            )

    # Nejdřív sloučit po kódech, pak společné filtry (budovy, překryv skála×104).
    pending_earth: list[list[tuple[float, float]]] = []
    pending_rocks: list[list[tuple[float, float]]] = []
    discarded_earth: list[tuple[list[tuple[float, float]], str]] = []
    discarded_rocks: list[tuple[list[tuple[float, float]], str]] = []
    rock_area_code = resolve_rock_area_code(preset_id, scale) or KP_CLIFF_DENSE_CODE
    if cliff_symbol == KP_CLIFF_SYMBOL_206:
        rock_area_code = KP_CLIFF_206_CODE

    from app.pipeline.uzitecne_vectors import (
        dropped_by_identity,
        write_cliff_inspection_vectors,
    )

    for cliff_line_code, cliff_ticks in cliff_groups.items():
        if not cliff_ticks or cliff_symbol == KP_CLIFF_OFF:
            continue
        # Zem (104) jen linie. Skála: hustý shluk → plocha 201.2/206; zbytek 201
        # (i dlouhé stěny) se zahazuje — viz merge_cliff_ticks(as_polygons=True).
        is_earth = cliff_line_code == "104"
        if not is_earth:
            rock_ticks_n += len(cliff_ticks)
        as_polygons = (
            cliff_symbol == KP_CLIFF_SYMBOL_206 or cliff_line_code == "201"
        )
        # Zamotané nejdřív necháme v merge projít (reject_tangled=False), ať
        # uzitecne/vyrazene_filtry dostane duvod=zamotany. Min-délka zůstává v merge.
        merged = merge_cliff_ticks(
            cliff_ticks,
            as_polygons=as_polygons,
            min_line_m=min_line_length_m(scale, earth=is_earth),
            reject_tangled=False,
        )
        raw_lines = merged.lines
        if is_earth:
            clean_lines = [pts for pts in raw_lines if polyline_is_simple_bank(pts)]
            for pts in dropped_by_identity(raw_lines, clean_lines):
                discarded_earth.append((pts, "zamotany"))
            earth_tangled += len(raw_lines) - len(clean_lines)
            raw_lines = clean_lines
        # KP výšku srázu nezapisuje, tak si ji doměříme z DEM a nízké schody
        # zahodíme. Bez DEM projde všechno – není podle čeho rozhodovat.
        before_drop = list(raw_lines)
        cliff_lines, drop_stats = filter_by_drop(raw_lines, cliff_dem)
        if is_earth:
            for pts in dropped_by_identity(before_drop, cliff_lines):
                discarded_earth.append((pts, "nizky_schod"))
        drop_dropped += int(drop_stats.get("zahozeno") or 0)
        drop_unmeasured += int(drop_stats.get("nezmereno") or 0)
        if is_earth and cliff_dem is not None:
            kept_earth: list[list[tuple[float, float]]] = []
            for pts in cliff_lines:
                pit = likely_closed_depression(pts, cliff_dem)
                if pit is True:
                    earth_pit_skip += 1
                    discarded_earth.append((pts, "deprese"))
                    continue
                kept_earth.append(pts)
            cliff_lines = kept_earth
        if is_earth:
            pending_earth.extend(cliff_lines)
        if merged.polygons and as_polygons:
            if cliff_dem is not None:
                kept_rocks: list[list[tuple[float, float]]] = []
                for ring in merged.polygons:
                    pit = rock_ring_is_closed_depression(ring, cliff_dem)
                    if pit is True:
                        rock_depression_skip += 1
                        discarded_rocks.append((ring, "deprese"))
                        continue
                    kept_rocks.append(ring)
                pending_rocks.extend(kept_rocks)
            else:
                pending_rocks.extend(merged.polygons)

    bldg = building_rings
    if bldg is None:
        bldg = _load_building_rings_for_cliffs(
            zabaged_clean=zabaged_clean, work_dir=kp_cwd
        )
    if bldg:
        before_e, before_r = list(pending_earth), list(pending_rocks)
        pending_earth, pending_rocks, building_drop = filter_cliffs_crossing_buildings(
            pending_earth, pending_rocks, bldg
        )
        for pts in dropped_by_identity(before_e, pending_earth):
            discarded_earth.append((pts, "budova"))
        for ring in dropped_by_identity(before_r, pending_rocks):
            discarded_rocks.append((ring, "budova"))
    if pending_rocks and pending_earth:
        before_r = list(pending_rocks)
        pending_rocks, pending_earth, overlap_drop = resolve_rock_scarp_overlaps(
            pending_rocks, pending_earth
        )
        for ring in dropped_by_identity(before_r, pending_rocks):
            discarded_rocks.append((ring, "prekryv_104"))
    blocker_polys: list[list[tuple[float, float]]] = []
    blocker_lines: list[list[tuple[float, float]]] = []
    if pending_rocks or boulder_pts:
        blocker_polys, blocker_lines = _load_rock_occupancy_blockers(
            zabaged_clean=zabaged_clean, work_dir=kp_cwd
        )
    if pending_rocks:
        if blocker_polys or blocker_lines:
            before_r = list(pending_rocks)
            pending_rocks, occupancy_drop = filter_rocks_overlapping_blockers(
                pending_rocks, blocker_polys, blocker_lines
            )
            for ring in dropped_by_identity(before_r, pending_rocks):
                discarded_rocks.append((ring, "occupancy"))
    # Husté vrstevnice → jen 104 pryč. Skály (201.2/206) ne – detekce skal je
    # právě na strmém schodu; dense-contour by je systematicky vymazal (Sachrův
    # 457/1859 ticků → 0 ploch i po morph). Petr 2026-10-06: 104 neměnit.
    interval = float(contour_interval_m) if contour_interval_m else 5.0
    dense_filter_ran = False
    if cliff_dem is not None and pending_earth:
        before_e = list(pending_earth)
        pending_earth, _ignored_rocks, dense_contour_drop = filter_by_dense_contours(
            pending_earth, [], cliff_dem, interval_m=interval
        )
        for pts in dropped_by_identity(before_e, pending_earth):
            discarded_earth.append((pts, "huste_vrstevnice"))
        dense_filter_ran = True

    if len(pending_earth) >= 2:
        before_e = list(pending_earth)
        pending_earth, earth_overlap_drop = filter_overlapping_earth_banks(pending_earth)
        for pts in dropped_by_identity(before_e, pending_earth):
            discarded_earth.append((pts, "prekryv_104x104"))

    try:
        write_cliff_inspection_vectors(
            kp_cwd,
            used_earth=pending_earth,
            used_rocks=pending_rocks,
            discarded_earth=discarded_earth,
            discarded_rocks=discarded_rocks,
            rock_code=display_code(preset_id, scale, rock_area_code),
            earth_code=display_code(preset_id, scale, "104"),
        )
    except Exception:
        pass

    if pending_earth:
        line_index = symbol_index_for_code(preset_id, scale, "104")
        if line_index is not None:
            earth_lines_n += len(pending_earth)
            line_parts = [("line", pts, False) for pts in pending_earth]
            objects.extend(
                _geom_parts_to_objects(
                    line_parts,
                    line_index,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    clip_bounds=clip_bounds,
                    elev_at=elev_at,
                )
            )

    if pending_rocks:
        poly_index = symbol_index_for_code(preset_id, scale, rock_area_code)
        if poly_index is not None:
            had_dense_polys = True
            rock_polys_n += len(pending_rocks)
            poly_parts = [("line", ring, True) for ring in pending_rocks]
            objects.extend(
                _geom_parts_to_objects(
                    poly_parts,
                    poly_index,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    clip_bounds=clip_bounds,
                    as_area=True,
                )
            )

    boulders_n = 0
    if boulder_pts and boulder_index is not None:
        knoll_path = dxf_map.get("dotknolls.dxf")
        boulder_pts, boulder_stats = filter_boulder_points(
            boulder_pts,
            rock_rings=pending_rocks,
            blocker_rings=list(blocker_polys) + list(bldg or []),
            blocker_lines=blocker_lines,
            knolls=(parse_point_dxf(knoll_path) if knoll_path else []) + _osm_boulder_points(kp_cwd),
        )
        boulders_n = len(boulder_pts)
        objects.extend(
            _geom_parts_to_objects(
                [("point", x, y) for x, y in boulder_pts],
                boulder_index,
                ref_x=ref_x,
                ref_y=ref_y,
                scale=scale,
                grivation_deg=grivation_deg,
                clip_bounds=clip_bounds,
            )
        )

    if not objects:
        return None
    codes = set(cliff_groups)
    # Kódy ve zprávách = kódy symbolů v použité sadě (ne kódy generátoru).
    rock_lbl = display_code(preset_id, scale, rock_area_code)
    earth_lbl = display_code(preset_id, scale, "104")
    if cliff_symbol == KP_CLIFF_SYMBOL_206:
        cliff_label = f"skály ({display_code(preset_id, scale, KP_CLIFF_206_CODE)} plocha)"
    elif cliff_symbol == KP_CLIFF_EARTH_BANK:
        cliff_label = f"zemní srázy ({earth_lbl})"
    elif cliff_symbol == KP_CLIFF_AUTO and "201" in codes and "104" in codes:
        cliff_label = (
            f"skála (plocha {rock_lbl}) a zem ({earth_lbl})"
            if had_dense_polys
            else f"skála (bez plochy) a zem ({earth_lbl})"
        )
    elif "201" in codes and "104" in codes:
        cliff_label = (
            f"skála (plocha {rock_lbl}) a zem ({earth_lbl})"
            if had_dense_polys
            else f"skála (bez plochy) a zem ({earth_lbl})"
        )
    elif "201" in codes:
        cliff_label = (
            f"skála (plocha {rock_lbl})" if had_dense_polys else "skála (bez plochy)"
        )
    else:
        cliff_label = "srázy"
    detail_bits: list[str] = []
    if rock_ticks_n:
        detail_bits.append(f"{rock_ticks_n} skalních ticků")
    if rock_polys_n:
        detail_bits.append(f"skála→{rock_polys_n} ploch {rock_lbl}")
    elif rock_ticks_n and not shapely_available():
        # Bez shapely morph vrátí 0 ploch a zbytky 201 se zahodí — typický
        # Docker bug před 2.2.21 (shapely chybělo v requirements.txt).
        detail_bits.append(
            "skála→0 ploch (chybí balíček shapely v image – morph neběží)"
        )
    if rock_depression_skip:
        detail_bits.append(
            f"{rock_depression_skip} skála=deprese (přednost vrstevnicím)"
        )
    if earth_lines_n or "104" in codes:
        bit = f"{earth_lbl}→{earth_lines_n} linií"
        extras = []
        if earth_tangled:
            extras.append(f"{earth_tangled} zamotaných zahozeno")
        if earth_pit_skip:
            extras.append(f"{earth_pit_skip} možná jáma (nejisté, zahozeno)")
        if extras:
            bit += f" ({', '.join(extras)})"
        detail_bits.append(bit)
    if overlap_drop:
        detail_bits.append(f"překryv skála×104→{overlap_drop} skal pryč (přednost srázu)")
    if earth_overlap_drop:
        detail_bits.append(
            f"překryv 104×104→{earth_overlap_drop} kratších srázů pryč"
        )
    if occupancy_drop:
        detail_bits.append(f"{occupancy_drop} skála přes jiný objekt zahozeno")
    if dense_filter_ran:
        # Vždy logovat (i 0) – ověření, že filtr běží (dřív ticho = bug).
        # Od 2.2.20 jen 104; skály dense-contour neřeší.
        detail_bits.append(
            f"{dense_contour_drop}×104 v hustých vrstevnicích zahozeno"
        )
    if building_drop:
        detail_bits.append(f"{building_drop} přes budovu zahozeno")
    if boulders_n:
        detail_bits.append(f"{boulders_n} balvanů {display_code(preset_id, scale, '204')} z DEM")
    if detail_bits:
        cliff_label += "; " + "; ".join(detail_bits)
    if drop_dropped:
        cliff_label += f", {drop_dropped} nízkých zahozeno dle DEM"
    elif drop_unmeasured:
        cliff_label += ", výška nezměřena (chybí DEM)"
    # Legacy temp/vegetation.pgw = starší rastrový zdroj; jinak kandidáti z DEM.
    from_legacy_raster = (temp / "vegetation.pgw").is_file()
    src_label = "legacy raster" if from_legacy_raster else "DEM kandidáti"
    return OomObjectPart(
        name=f"{src_label} – vektory ({cliff_label})",
        objects_xml="\n".join(objects),
        count=len(objects),
    )
