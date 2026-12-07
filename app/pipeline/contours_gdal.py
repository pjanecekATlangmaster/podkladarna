from __future__ import annotations

import json
import math
import re
from pathlib import Path

from app.pipeline.cliff_merge import _point_seg_dist
from app.pipeline.dem_prep import DEM_DIR_NAME, _pick_ground_laz
from app.pipeline.job_grid import resolve_job_extent
from app.pipeline.job_options import FORMLINE_MODE_DEFAULT, FORMLINE_MODES
from app.pipeline.oom_import import (
    OomObjectPart,
    _geom_parts_to_objects,
    _pyogrio_layer_rows,
    _wkb_parts,
)
from app.pipeline.oom_symbol_map import _has_symbol, preset_uses_catalog, symbol_index_for_code
from app.pipeline.prepare_lidar import find_tool, log_step, run_cmd
from app.pipeline.reference_layers import _fill_dem_nodata, _pdal_dem_from_laz

CONTOUR_META_NAME = "contour_meta.json"
# Souhrn adaptivního vyhlazení posledního běhu podle složky (pro contour_meta).
_LAST_ADAPTIVE: dict[str, dict | None] = {}
FORMLINES_ALL_NAME = "formlines_all.shp"
# Kroužky ve ¼ a ¾ ekvidistance – kandidáti uzavřené pomocné (contour_shapes, jen sparse / more).
FORMLINES_QUARTER_NAME = "formlines_quarter.shp"

# Pomocné vrstevnice 103 (volba jobu contour_formlines, viz job_options).
# Výběr: kreslit jen kde půlová linie není uprostřed mezi sousedními
# vrstevnicemi (výběžek, žlábek, vrchol mezi úrovněmi) a je na ni místo.
#   asym      |d_dolní − d_horní| / (d_dolní + d_horní) – 0 = přesně uprostřed
#   room_mm   min. rozestup sousedních vrstevnic na papíře (hustě = netřeba)
#   ext_mm    prodloužení jádra podél linie na každou stranu
#   bridge_mm spojit kousky s mezerou do této délky
#   min_mm    kratší kousky zahodit
_FORMLINE_PARAMS: dict[str, dict[str, float]] = {
    "sparse": {"asym": 0.55, "room_mm": 1.2, "ext_mm": 1.0, "bridge_mm": 1.5, "min_mm": 3.0},
    "more": {"asym": 0.4, "room_mm": 0.8, "ext_mm": 1.5, "bridge_mm": 2.0, "min_mm": 2.0},
}
# Režim „all“: jen zahodit útržky kratší než tohle (mm papíru).
_FORMLINE_ALL_MIN_MM = 1.5


def _formlines_on(mode: str) -> bool:
    return mode in FORMLINE_MODES and mode != "off"

# Les: jemnější DEM (1 m) + blur 6 m (spojuje útržky) + Chaikin 1
# (dřív ×2 densifikovalo před Bézier → bloat; ×1 stačí před DP).
# Pipeline OOM: Chaikin → DP simplify (~0,08 mm papíru) → convertToCurves.
# + post: stitch blízkých konců / drop krátkých zbytků.
_CELL_M_AT_SF1 = 1.0
_SMOOTH_WINDOW_M_AT_SF1 = 6.0
_CHAIKIN_ITERS = 1
# Sprint (sf≈0.4): dřív window ~1,6 m → zubaté křivky; držet vyhlazení.
_SPRINT_SF_MAX = 0.55
_SPRINT_CELL_MIN_M = 1.0
_SPRINT_SMOOTH_MIN_M = 4.0
_SPRINT_CHAIKIN_ITERS = 1
# Post-processing linií (metry v terénu).
_MIN_CONTOUR_LEN_M = 15.0
_STITCH_GAP_FACTOR = 1.1  # × smooth window
# Mapper N používá 0,08 mm papíru po křivkách; u nás DP *před* křivkami
# (stejný řád jako Ctrl+M 0,1 mm) → málo handlů, ne 3× Chaikin bloat.
_SIMPLIFY_PAPER_MM = 0.08


def contour_dem_params(
    scalefactor: float,
    interval_m: float,
) -> tuple[float, float, int]:
    """(cell_m, smooth_window_m, chaikin_iters) podle měřítka / ekvidistance."""
    sf = float(scalefactor) if scalefactor else 1.0
    interval = max(float(interval_m), 0.1)
    if sf <= _SPRINT_SF_MAX:
        cell_m = max(_SPRINT_CELL_MIN_M, _CELL_M_AT_SF1 * sf)
        window_m = max(_SPRINT_SMOOTH_MIN_M, 2.0 * interval)
        return cell_m, window_m, _SPRINT_CHAIKIN_ITERS
    cell_m = max(_SPRINT_CELL_MIN_M, _CELL_M_AT_SF1 * sf)
    window_m = max(_SMOOTH_WINDOW_M_AT_SF1 * sf, _SPRINT_SMOOTH_MIN_M)
    return cell_m, window_m, _CHAIKIN_ITERS


def contour_line_params(
    scalefactor: float,
    interval_m: float,
) -> tuple[float, float]:
    """(min_length_m, stitch_gap_m) – čištění linií po gdal_contour."""
    _cell, window_m, _ = contour_dem_params(scalefactor, interval_m)
    interval = max(float(interval_m), 0.1)
    min_len = max(_MIN_CONTOUR_LEN_M, 2.5 * interval)
    gap = max(6.0, _STITCH_GAP_FACTOR * window_m)
    return min_len, gap


def contour_oom_code(
    elev: float,
    *,
    interval_m: float,
    formline: float = 0,
    index_m: float | None = None,
) -> str:
    """101 běžná plná, 102 index (typicky každá 5.).

    Pomocné 103 jdou zvlášť (``select_formlines`` z půlových linií).
    Parametr ``formline`` je ignorován (kompatibilita).
    """
    del formline

    def on_step(step: float) -> bool:
        if step <= 0:
            return False
        return abs(elev - round(elev / step) * step) < 0.05

    if index_m and on_step(index_m) and on_step(interval_m):
        return "102"
    return "101"


def chaikin(
    pts: list[tuple[float, float]], iterations: int = _CHAIKIN_ITERS
) -> list[tuple[float, float]]:
    if iterations <= 0 or len(pts) < 3:
        return pts
    for _ in range(iterations):
        out: list[tuple[float, float]] = [pts[0]]
        for i in range(len(pts) - 1):
            x0, y0 = pts[i]
            x1, y1 = pts[i + 1]
            out.append((0.75 * x0 + 0.25 * x1, 0.75 * y0 + 0.25 * y1))
            out.append((0.25 * x0 + 0.75 * x1, 0.25 * y0 + 0.75 * y1))
        out.append(pts[-1])
        pts = out
    return pts


def paper_mm_to_ground_m(threshold_mm: float, scale: int) -> float:
    """Tolerance na papíře (mm) → metry v terénu při daném mapovém měřítku."""
    return float(threshold_mm) * float(scale) / 1000.0


def contour_simplify_tol_m(
    scale: int, *, threshold_mm: float = _SIMPLIFY_PAPER_MM
) -> float:
    """Douglas–Peucker práh před převodem na Bézier (~Mapper 0,08 mm)."""
    return paper_mm_to_ground_m(threshold_mm, scale)


def simplify_polyline_dp(
    pts: list[tuple[float, float]], tol_m: float
) -> list[tuple[float, float]]:
    """Douglas–Peucker na otevřené polylinii (metry).

    Numpy verze (velký job: ~30 M volání ``_point_seg_dist`` v Pythonu).
    Stejné vzdálenosti i volba prvního maxima jako ``_simplify_polyline_dp_py``.
    """
    if len(pts) <= 2 or tol_m <= 0:
        return pts
    if len(pts) < 32:
        return _simplify_polyline_dp_py(pts, tol_m)
    import numpy as np

    xy = np.asarray(pts, dtype=np.float64)
    x = xy[:, 0]
    y = xy[:, 1]
    keep = np.zeros(len(pts), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 - i0 < 2:
            continue
        ax, ay = x[i0], y[i0]
        bx, by = x[i1], y[i1]
        px_ = x[i0 + 1 : i1]
        py_ = y[i0 + 1 : i1]
        dx = bx - ax
        dy = by - ay
        denom = dx * dx + dy * dy
        if denom < 1e-18:
            d = np.hypot(px_ - ax, py_ - ay)
        else:
            t = np.clip(((px_ - ax) * dx + (py_ - ay) * dy) / denom, 0.0, 1.0)
            d = np.hypot(px_ - (ax + t * dx), py_ - (ay + t * dy))
        k = int(np.argmax(d))
        if d[k] > tol_m:
            idx = i0 + 1 + k
            keep[idx] = True
            stack.append((idx, i1))
            stack.append((i0, idx))
    return [pts[i] for i in np.nonzero(keep)[0]]


def _simplify_polyline_dp_py(
    pts: list[tuple[float, float]], tol_m: float
) -> list[tuple[float, float]]:
    """Rekurzivní referenční DP (krátké linie + testy)."""
    if len(pts) <= 2 or tol_m <= 0:
        return pts
    max_d = -1.0
    idx = 0
    ax, ay = pts[0]
    bx, by = pts[-1]
    for i in range(1, len(pts) - 1):
        d = _point_seg_dist(pts[i][0], pts[i][1], ax, ay, bx, by)
        if d > max_d:
            max_d = d
            idx = i
    if max_d > tol_m:
        left = _simplify_polyline_dp_py(pts[: idx + 1], tol_m)
        right = _simplify_polyline_dp_py(pts[idx:], tol_m)
        return left[:-1] + right
    return [pts[0], pts[-1]]


def simplify_contour_polyline(
    pts: list[tuple[float, float]], tol_m: float
) -> list[tuple[float, float]]:
    """DP simplify; uzavřené prstence rozdělí na dvě půlky (jako cliff merge)."""
    if len(pts) < 3 or tol_m <= 0:
        return pts
    closed = is_closed_polyline(pts) or (
        len(pts) >= 4 and pts[0][0] == pts[-1][0] and pts[0][1] == pts[-1][1]
    )
    if not closed:
        return simplify_polyline_dp(pts, tol_m)

    ring = list(pts[:-1]) if pts[0] == pts[-1] else list(pts)
    if len(ring) <= 4:
        out = ring
    else:
        ax, ay = ring[0]
        far = max(
            range(1, len(ring)),
            key=lambda i: (ring[i][0] - ax) ** 2 + (ring[i][1] - ay) ** 2,
        )
        first = simplify_polyline_dp(ring[: far + 1], tol_m)
        second = simplify_polyline_dp(ring[far:] + [ring[0]], tol_m)
        out = first[:-1] + second[:-1]
        if len(out) < 3:
            out = ring
    if out[0] != out[-1]:
        out = out + [out[0]]
    return out


def polyline_length_m(pts: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        total += math.hypot(x1 - x0, y1 - y0)
    return total


def _endpoints_close(
    a: tuple[float, float], b: tuple[float, float], gap_m: float
) -> bool:
    return math.hypot(a[0] - b[0], a[1] - b[1]) <= gap_m


def is_closed_polyline(
    pts: list[tuple[float, float]], *, tol_m: float = 0.75
) -> bool:
    if len(pts) < 4:
        return False
    return _endpoints_close(pts[0], pts[-1], tol_m)


def stitch_open_polylines(
    lines: list[list[tuple[float, float]]],
    *,
    gap_m: float,
) -> list[list[tuple[float, float]]]:
    """Spojí otevřené linie stejné výšky, jejichž konce jsou do ``gap_m``.

    Uzavřené prstence nechá beze změny. Po spojení uzavře linii, pokud
    její vlastní konce padnou do mezery.
    """
    if gap_m <= 0 or not lines:
        return [list(p) for p in lines if len(p) >= 2]

    closed: list[list[tuple[float, float]]] = []
    open_lines: list[list[tuple[float, float]]] = []
    for raw in lines:
        pts = list(raw)
        if len(pts) < 2:
            continue
        if is_closed_polyline(pts):
            if pts[0] != pts[-1]:
                pts = pts + [pts[0]]
            closed.append(pts)
        else:
            open_lines.append(pts)

    changed = True
    while changed and len(open_lines) > 1:
        changed = False
        best: tuple[float, int, int, str, str] | None = None
        for i in range(len(open_lines)):
            for j in range(i + 1, len(open_lines)):
                a, b = open_lines[i], open_lines[j]
                candidates = (
                    (
                        math.hypot(a[0][0] - b[0][0], a[0][1] - b[0][1]),
                        "start",
                        "start",
                    ),
                    (
                        math.hypot(a[0][0] - b[-1][0], a[0][1] - b[-1][1]),
                        "start",
                        "end",
                    ),
                    (
                        math.hypot(a[-1][0] - b[0][0], a[-1][1] - b[0][1]),
                        "end",
                        "start",
                    ),
                    (
                        math.hypot(a[-1][0] - b[-1][0], a[-1][1] - b[-1][1]),
                        "end",
                        "end",
                    ),
                )
                for dist, ea, eb in candidates:
                    if dist > gap_m:
                        continue
                    if best is None or dist < best[0]:
                        best = (dist, i, j, ea, eb)
        if best is None:
            break
        _dist, i, j, ea, eb = best
        a = open_lines[i]
        b = open_lines[j]
        if ea == "start":
            a = list(reversed(a))
        if eb == "end":
            b = list(reversed(b))
        merged = a + b[1:] if _endpoints_close(a[-1], b[0], gap_m) else a + b
        open_lines.pop(j)
        open_lines.pop(i)
        open_lines.append(merged)
        changed = True

    out = closed
    for pts in open_lines:
        if len(pts) >= 3 and _endpoints_close(pts[0], pts[-1], gap_m):
            if pts[0] != pts[-1]:
                pts = pts + [pts[0]]
        out.append(pts)
    return out


def filter_short_polylines(
    lines: list[list[tuple[float, float]]],
    *,
    min_length_m: float,
) -> list[list[tuple[float, float]]]:
    if min_length_m <= 0:
        return lines
    kept: list[list[tuple[float, float]]] = []
    for pts in lines:
        if len(pts) < 2:
            continue
        if polyline_length_m(pts) < min_length_m:
            continue
        kept.append(pts)
    return kept


def refine_contour_polylines(
    lines: list[list[tuple[float, float]]],
    *,
    min_length_m: float,
    stitch_gap_m: float,
) -> list[list[tuple[float, float]]]:
    """Stitch → drop krátkých (před Chaikinem)."""
    stitched = stitch_open_polylines(lines, gap_m=stitch_gap_m)
    return filter_short_polylines(stitched, min_length_m=min_length_m)


def _kept_runs(
    keep,
    arc,
    *,
    bridge_m: float,
    min_len_m: float,
) -> list[tuple[int, int]]:
    """Souvislé úseky ``keep`` (indexy vrcholů vč.), mezery ≤ bridge spojené."""
    runs: list[list[int]] = []
    i = 0
    n = len(keep)
    while i < n:
        if not keep[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and keep[j + 1]:
            j += 1
        if runs and arc[i] - arc[runs[-1][1]] <= bridge_m:
            runs[-1][1] = j
        else:
            runs.append([i, j])
        i = j + 1
    return [(a, b) for a, b in runs if arc[b] - arc[a] >= min_len_m]


def select_formlines(
    formlines: list[tuple[float, list[tuple[float, float]]]],
    contours: list[tuple[float, list[tuple[float, float]]]],
    *,
    interval_m: float,
    scale: int,
    mode: str = "sparse",
) -> list[tuple[float, list[tuple[float, float]], bool]]:
    """Z půlových linií nechá jen kusy, které ukážou tvar navíc (103).

    Pro každý vrchol půlové linie ve výšce (k+½)·I se změří vzdálenost
    k vrstevnici k·I a (k+1)·I. V rovnoměrném svahu leží uprostřed a nic
    nepřidá; u výběžku/žlábku se přimkne k jedné z nich, na vrcholu mezi
    úrovněmi horní soused chybí úplně. Jádra se prodlouží podél linie,
    blízké kusy spojí a krátké zahodí. Vrací (výška, body, uzavřená).
    """
    import numpy as np
    from scipy.spatial import cKDTree

    if mode == "all":
        # Vodítko jako OCAD z LAZ: celá půlová linie, jen bez drobných útržků.
        min_all = paper_mm_to_ground_m(_FORMLINE_ALL_MIN_MM, scale)
        return [
            (elev, list(pts), is_closed_polyline(pts))
            for elev, pts in formlines
            if len(pts) >= 2 and polyline_length_m(pts) >= min_all
        ]
    params = _FORMLINE_PARAMS.get(mode)
    if not params or not formlines:
        return []
    interval = max(float(interval_m), 0.1)

    def mm(key: str) -> float:
        return paper_mm_to_ground_m(params[key], scale)

    room_m, ext_m, bridge_m, min_m = mm("room_mm"), mm("ext_mm"), mm("bridge_mm"), mm("min_mm")

    by_level: dict[int, list[tuple[float, float]]] = {}
    for elev, pts in contours:
        by_level.setdefault(int(round(elev / interval)), []).extend(pts)
    trees = {k: cKDTree(np.asarray(v, dtype=np.float64)) for k, v in by_level.items() if v}
    all_pts = [p for _e, pts in contours for p in pts] + [p for _e, pts in formlines for p in pts]
    xs = np.asarray([p[0] for p in all_pts])
    ys = np.asarray([p[1] for p in all_pts])
    # U okraje výřezu soused „chybí“ jen proto, že vrstevnice odešla z mapy.
    xmin, xmax, ymin, ymax = xs.min(), xs.max(), ys.min(), ys.max()

    out: list[tuple[float, list[tuple[float, float]], bool]] = []
    for elev, pts in formlines:
        if len(pts) < 3:
            continue
        xy = np.asarray(pts, dtype=np.float64)
        closed = is_closed_polyline(pts)
        k = int(math.floor(elev / interval + 1e-6))
        dists = []
        for level in (k, k + 1):
            tree = trees.get(level)
            if tree is None:
                dists.append(np.full(len(xy), np.inf))
            else:
                dists.append(tree.query(xy)[0])
        d_lo, d_hi = dists
        total = d_lo + d_hi
        with np.errstate(invalid="ignore"):
            asym = np.where(np.isfinite(total), np.abs(d_lo - d_hi) / np.maximum(total, 1e-6), 1.0)
        inner = (
            (xy[:, 0] - xmin > room_m)
            & (xmax - xy[:, 0] > room_m)
            & (xy[:, 1] - ymin > room_m)
            & (ymax - xy[:, 1] > room_m)
        )
        core = (asym > params["asym"]) & (total > room_m) & inner
        if not core.any():
            continue
        if closed:
            # Kroužek rozříznout v nevybraném místě, ať úseky nepřetékají přes začátek.
            if core.mean() >= 0.6:
                ring_len = polyline_length_m(pts)
                if ring_len >= min_m:
                    out.append((elev, list(pts), True))
                continue
            start = int(np.argmin(core))
            ring = list(pts[:-1]) if pts[0] == pts[-1] else list(pts)
            pts = ring[start:] + ring[:start] + [ring[start]]
            xy = np.asarray(pts, dtype=np.float64)
            core = np.concatenate([core[: len(ring)][start:], core[: len(ring)][:start], [False]])
        seg = np.hypot(np.diff(xy[:, 0]), np.diff(xy[:, 1]))
        arc = np.concatenate([[0.0], np.cumsum(seg)])
        core_arc = arc[core]
        pos = np.searchsorted(core_arc, arc)
        before = np.abs(arc - core_arc[np.clip(pos - 1, 0, len(core_arc) - 1)])
        after = np.abs(core_arc[np.clip(pos, 0, len(core_arc) - 1)] - arc)
        keep = np.minimum(before, after) <= ext_m
        for a, b in _kept_runs(keep.tolist(), arc.tolist(), bridge_m=bridge_m, min_len_m=min_m):
            out.append((elev, [tuple(p) for p in pts[a : b + 1]], False))
    return out


def _smooth_dem(
    src: Path,
    dest: Path,
    *,
    cell_m: float,
    window_m: float,
    log,
) -> Path:
    """Average na okno, lehký mid-average, cubicspline na jemnou buňku."""
    gdalwarp = find_tool("gdalwarp")
    coarse_m = max(cell_m * 2.0, float(window_m))
    mid_m = max(cell_m * 1.5, float(window_m) * 0.55)
    coarse = dest.with_name(dest.stem + "_coarse.tif")
    mid = dest.with_name(dest.stem + "_mid.tif")
    log_step(log, "Vyhlazuji DEM (plynulejší vrstevnice)")
    run_cmd(
        [
            gdalwarp,
            "-r",
            "average",
            "-tr",
            str(coarse_m),
            str(coarse_m),
            "-of",
            "GTiff",
            "-overwrite",
            str(src),
            str(coarse),
        ],
        log=log,
    )
    run_cmd(
        [
            gdalwarp,
            "-r",
            "average",
            "-tr",
            str(mid_m),
            str(mid_m),
            "-of",
            "GTiff",
            "-overwrite",
            str(coarse),
            str(mid),
        ],
        log=log,
    )
    run_cmd(
        [
            gdalwarp,
            "-r",
            "cubicspline",
            "-tr",
            str(cell_m),
            str(cell_m),
            "-of",
            "GTiff",
            "-overwrite",
            str(mid),
            str(dest),
        ],
        log=log,
    )
    return dest


def shared_dem_filled(work_dir: Path) -> Path | None:
    """Kanonický filled DEM z ``dem_prep`` (DMR) – stejný zdroj jako hillshade."""
    path = Path(work_dir) / DEM_DIR_NAME / "dem_filled.tif"
    if path.is_file() and path.stat().st_size > 500:
        return path
    return None


def _write_contour_meta(
    contours_dir: Path,
    *,
    dem_source: str,
    dem_path: Path | None,
    interval_m: float,
    scalefactor: float,
    adaptive: dict | None = None,
) -> Path:
    meta = {
        "dem_source": dem_source,
        "dem_path": str(dem_path) if dem_path else None,
        "surface": "DMR",
        "interval_m": float(interval_m),
        "scalefactor": float(scalefactor),
        "single_truth": True,
    }
    if adaptive:
        # Jen v režimu „adaptivní“ – „jako dosud“ má meta beze změny.
        meta["contour_smooth"] = adaptive
    path = contours_dir / CONTOUR_META_NAME
    path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def load_contour_meta(work_dir: Path) -> dict | None:
    path = Path(work_dir) / "contours" / CONTOUR_META_NAME
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def qa_contours_vs_shared_dem(work_dir: Path, *, log=None) -> bool:
    """Levná QA: vrstevnice sedí na stejném dem_filled jako shade (ne DMP)."""
    dem = shared_dem_filled(work_dir)
    meta = load_contour_meta(work_dir)
    if dem is None:
        if log:
            log("QA vrstevnice↔shade: chybí dem/dem_filled.tif")
        return False
    if not meta:
        if log:
            log("QA vrstevnice↔shade: chybí contour_meta.json")
        return False
    src = str(meta.get("dem_source") or "")
    path_txt = str(meta.get("dem_path") or "")
    ok = src == "shared_dem" and (
        not path_txt or Path(path_txt).resolve() == dem.resolve()
    )
    if log:
        if ok:
            log(
                "QA vrstevnice↔hillshade: OK – společný DMR dem_filled "
                f"({dem.name}), ne DMP"
            )
        else:
            log(
                f"QA vrstevnice↔hillshade: VAROVÁNÍ – dem_source={src!r}, "
                f"očekáván shared_dem / {dem.name}"
            )
    return ok


def _run_gdal_contour(
    dem_smooth: Path,
    dest_shp: Path,
    *,
    interval_m: float,
    offset_m: float = 0.0,
    label: str = "Kandidáti pomocných vrstevnic (půl ekvidistance)",
    log=None,
) -> Path:
    gdal_contour = find_tool("gdal_contour")
    for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        dest_shp.with_suffix(suffix).unlink(missing_ok=True)
    if offset_m:
        log_step(log, label)
    else:
        log_step(log, "Kreslím vrstevnice z DEM (ekvidistance do mapy)")
    run_cmd(
        [
            gdal_contour,
            "-a",
            "elev",
            "-i",
            str(float(interval_m)),
            *(["-off", str(float(offset_m))] if offset_m else []),
            "-nln",
            dest_shp.stem,
            str(dem_smooth),
            str(dest_shp),
        ],
        log=log,
    )
    if not dest_shp.is_file():
        raise RuntimeError("gdal_contour nevytvořil shapefile")
    return dest_shp


def _contour_source_dem(
    dem_smooth: Path,
    *,
    contour_smooth: int,
    interval_m: float,
    scalefactor: float,
    log=None,
) -> tuple[Path, dict | None]:
    """DEM pro gdal_contour: 0 = ``dem_smooth.tif`` jako dosud, 1 = adaptivní ``dem_contour.tif``.

    ``dem_smooth.tif`` zůstává vždy beze změny (čte ho i import srázů).
    """
    from app.pipeline.contours_adaptive import (
        DEM_CONTOUR_NAME,
        write_adaptive_contour_dem,
    )

    adaptive = dem_smooth.with_name(DEM_CONTOUR_NAME)
    if not contour_smooth:
        adaptive.unlink(missing_ok=True)
        return dem_smooth, None
    log_step(log, "Adaptivně vyhlazuji DEM pro vrstevnice (rovina víc, členitý terén jako dosud)")
    try:
        summary = write_adaptive_contour_dem(
            dem_smooth,
            adaptive,
            interval_m=interval_m,
            scale=int(round(10000 * float(scalefactor or 1.0))),
            scalefactor=scalefactor,
            # contours/ leží ve work/ jobu vedle zabaged_clean.zip (hotový před vrstevnicemi).
            zabaged_zip=dem_smooth.parent.parent / "zabaged_clean.zip",
            log=log,
        )
    except Exception as exc:  # noqa: BLE001 – adaptivní je výchozí, job kvůli němu nesmí spadnout
        # Včetně MemoryError u velkých výřezů: vrstevnice pak jdou z dem_smooth.tif jako
        # při volbě „méně vyhlazení“.
        adaptive.unlink(missing_ok=True)
        log_step(
            log,
            f"Varování: adaptivní vyhlazení vrstevnic selhalo ({type(exc).__name__}: {exc}); "
            "vrstevnice se kreslí s menším vyhlazením (původní).",
        )
        return dem_smooth, None
    return adaptive, summary


def generate_contours_from_dem(
    dem_filled: Path,
    dest_shp: Path,
    *,
    interval_m: float,
    scalefactor: float,
    contour_smooth: int = 0,
    log=None,
) -> Path:
    """Vrstevnice z filled DMR DEM (sdílený dem_prep / shade) – nikdy z DMP."""
    cell_m, window_m, _ = contour_dem_params(scalefactor, interval_m)
    work = dest_shp.parent
    work.mkdir(parents=True, exist_ok=True)
    dem_smooth = work / "dem_smooth.tif"
    _smooth_dem(
        dem_filled, dem_smooth, cell_m=cell_m, window_m=window_m, log=log
    )
    source, summary = _contour_source_dem(
        dem_smooth,
        contour_smooth=contour_smooth,
        interval_m=interval_m,
        scalefactor=scalefactor,
        log=log,
    )
    _run_gdal_contour(source, dest_shp, interval_m=interval_m, log=log)
    _LAST_ADAPTIVE[str(dest_shp.parent)] = summary
    return dest_shp


def generate_contours_shapefile(
    laz: Path,
    bounds: tuple[float, float, float, float],
    dest_shp: Path,
    *,
    interval_m: float,
    formline: float,
    scalefactor: float,
    contour_smooth: int = 0,
    log=None,
) -> Path:
    """Fallback: DEM z ground LAZ (DMR Classification), ne z vegetace/DMP."""
    cell_m, window_m, _ = contour_dem_params(scalefactor, interval_m)
    # OOM: jen plná ekvidistance (+ index). Formline (poloviční krok) necháváme KP PNG.
    del formline
    work = dest_shp.parent
    work.mkdir(parents=True, exist_ok=True)
    dem_raw = work / "dem_raw.tif"
    dem_filled = work / "dem_filled.tif"
    dem_smooth = work / "dem_smooth.tif"
    log_step(log, "Připravuji DEM z ground LAZ (záložní terén pro vrstevnice)")
    _pdal_dem_from_laz(laz, bounds, dem_raw, resolution_m=cell_m, log=log)
    _fill_dem_nodata(dem_raw, dem_filled, log=log)
    _smooth_dem(
        dem_filled, dem_smooth, cell_m=cell_m, window_m=window_m, log=log
    )
    source, summary = _contour_source_dem(
        dem_smooth,
        contour_smooth=contour_smooth,
        interval_m=interval_m,
        scalefactor=scalefactor,
        log=log,
    )
    _run_gdal_contour(source, dest_shp, interval_m=interval_m, log=log)
    _LAST_ADAPTIVE[str(dest_shp.parent)] = summary
    return dest_shp


def generate_job_contours(
    work_dir: Path,
    laz: Path,
    *,
    interval_m: float,
    formline: float,
    scalefactor: float,
    crop_bounds: tuple[float, float, float, float] | None,
    formlines: str = FORMLINE_MODE_DEFAULT,
    contour_smooth: int = 0,
    log=None,
) -> Path:
    """Jediná pravda vrstevnic: GDAL z DMR (sdílený dem_filled), ne KP DXF / DMP."""
    bounds = resolve_job_extent(work_dir, crop_bounds=crop_bounds)
    dest = work_dir / "contours" / "contours.shp"
    del formline
    cell_m, window_m, iters = contour_dem_params(scalefactor, interval_m)
    min_len, gap = contour_line_params(scalefactor, interval_m)
    shared = shared_dem_filled(work_dir)
    if log:
        log(
            f"Vrstevnice GDAL: interval {interval_m:g} m "
            f"(pomocné 103: {formlines}), DEM {cell_m:g} m, smooth {window_m:g} m, "
            f"Chaikin {iters}, min_délka {min_len:g} m, stitch {gap:g} m"
        )
    if shared is not None:
        if log:
            log(
                f"Vrstevnice: sdílený DMR dem_filled ({shared.as_posix()}) "
                "– stejný zdroj jako hillshade (ne DMP)"
            )
        generate_contours_from_dem(
            shared,
            dest,
            interval_m=interval_m,
            scalefactor=scalefactor,
            contour_smooth=contour_smooth,
            log=log,
        )
        _write_contour_meta(
            dest.parent,
            adaptive=_LAST_ADAPTIVE.pop(str(dest.parent), None),
            dem_source="shared_dem",
            dem_path=shared,
            interval_m=interval_m,
            scalefactor=scalefactor,
        )
        _formline_candidates(dest.parent, interval_m=interval_m, mode=formlines, log=log)
        return dest

    # Fallback jen ground LAZ (DMR); merged dostane Classification[2:2] filtr.
    ground = _pick_ground_laz(work_dir / "lidar") or laz
    if log:
        log(
            f"Vrstevnice: dem_filled chybí – fallback PDAL z {ground.name} "
            "(DMR ground, ne DMP)"
        )
    generate_contours_shapefile(
        ground,
        bounds,
        dest,
        interval_m=interval_m,
        formline=0,
        scalefactor=scalefactor,
        contour_smooth=contour_smooth,
        log=log,
    )
    _write_contour_meta(
        dest.parent,
        adaptive=_LAST_ADAPTIVE.pop(str(dest.parent), None),
        dem_source="laz_ground_fallback",
        dem_path=ground,
        interval_m=interval_m,
        scalefactor=scalefactor,
    )
    _formline_candidates(dest.parent, interval_m=interval_m, mode=formlines, log=log)
    return dest


def _formline_candidates(
    contours_dir: Path,
    *,
    interval_m: float,
    mode: str,
    log=None,
) -> Path | None:
    """Půlové linie ze stejného vyhlazeného DEM jako vrstevnice (výběr až v OOM)."""
    dest = contours_dir / FORMLINES_ALL_NAME
    quarter = contours_dir / FORMLINES_QUARTER_NAME
    if mode not in _FORMLINE_PARAMS:
        for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            quarter.with_suffix(suffix).unlink(missing_ok=True)
    if not _formlines_on(mode):
        for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            dest.with_suffix(suffix).unlink(missing_ok=True)
        return None
    from app.pipeline.contours_adaptive import DEM_CONTOUR_NAME

    # Půlové linie ze stejného DEM jako vrstevnice (i v adaptivním režimu).
    dem_smooth = contours_dir / DEM_CONTOUR_NAME
    if not dem_smooth.is_file():
        dem_smooth = contours_dir / "dem_smooth.tif"
    if not dem_smooth.is_file():
        return None
    out = _run_gdal_contour(
        dem_smooth, dest, interval_m=interval_m, offset_m=interval_m / 2.0, log=log
    )
    if mode in _FORMLINE_PARAMS:
        # Úrovně k+¼ a k+¾: interval I/2 s posunem I/4.
        try:
            _run_gdal_contour(
                dem_smooth,
                quarter,
                interval_m=interval_m / 2.0,
                offset_m=interval_m / 4.0,
                label="Kandidáti uzavřených pomocných vrstevnic (¼ a ¾ ekvidistance)",
                log=log,
            )
        except Exception as exc:  # noqa: BLE001 – bez nich jen bez uzavřených 103
            log_step(log, f"Varování: kandidáti uzavřených pomocných selhali ({exc})")
    return out


def _iter_contour_rows(shp: Path):
    """(props, wkb) – v Docker image je osgeo/GDAL, pyogrio tam není."""
    try:
        from osgeo import ogr
    except ImportError:
        ogr = None
    if ogr is not None:
        ds = ogr.Open(str(shp))
        if ds:
            layer = ds.GetLayer(0)
            if layer is not None:
                for feature in layer:
                    geom = feature.GetGeometryRef()
                    if geom is None:
                        continue
                    props: dict[str, object] = {}
                    for i in range(feature.GetFieldCount()):
                        defn = feature.GetFieldDefnRef(i)
                        if defn:
                            props[defn.GetName()] = feature.GetField(i)
                    yield props, bytes(geom.ExportToWkb())
                return
    try:
        import pyogrio
    except ImportError:
        return
    for layer_name, _t in pyogrio.list_layers(shp):
        yield from _pyogrio_layer_rows(shp, layer=layer_name)


def _elev_from_props(props: dict) -> float | None:
    for key in ("elev", "ELEV", "elevation", "HEIGHT"):
        if key not in props:
            continue
        try:
            return float(props[key])
        except (TypeError, ValueError):
            continue
    return None


# Geometrie vrstevnic do OOM (Chaikin → DP, výběr 103) nezávisí na sadě
# symbolů ani na zdroji cest: les + MTBO × plná + „čistá“ = 4 .omap z jednoho
# contours.shp. Počítá se jednou, symbol a XML se doplní pro každou mapu zvlášť.
_GEOMETRY_CACHE: dict[tuple, dict] = {}
_GEOMETRY_CACHE_MAX = 2


def _file_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _contour_geometry(
    shp: Path,
    *,
    scale: int,
    interval_m: float,
    index_m: float | None,
    scalefactor: float,
) -> dict:
    """Vyhlazené linie 101/102 podle (kód, výška) – sdílené mezi .omap jobu."""
    key = (
        str(shp.resolve()),
        _file_stamp(shp),
        int(scale),
        float(interval_m),
        index_m,
        float(scalefactor),
    )
    cached = _GEOMETRY_CACHE.get(key)
    if cached is not None:
        cached["hits"] += 1
        return cached

    _cell, _window, chaikin_iters = contour_dem_params(scalefactor, interval_m)
    min_len, stitch_gap = contour_line_params(scalefactor, interval_m)

    by_key: dict[tuple[str, float | None], list[list[tuple[float, float]]]] = {}
    for props, wkb in _iter_contour_rows(shp):
        elev = _elev_from_props(props)
        if elev is None:
            code = "101"
        else:
            code = contour_oom_code(
                elev,
                interval_m=interval_m,
                formline=0,
                index_m=index_m,
            )
        geom_parts, _ = _wkb_parts(wkb)
        bucket = by_key.setdefault((code if code in ("101", "102", "103") else "101", elev), [])
        for part in geom_parts:
            if part[0] == "line" and len(part[1]) >= 2:
                bucket.append(list(part[1]))  # type: ignore[arg-type]

    simplify_tol = contour_simplify_tol_m(scale)
    smoothed_by_key: list[tuple[str, list]] = []
    rings_by_key: list[tuple[str, float, list]] = []
    short_rings: list[tuple[str, float, list]] = []
    for (code, _elev), lines in by_key.items():
        refined = refine_contour_polylines(
            lines, min_length_m=min_len, stitch_gap_m=stitch_gap
        )
        if _elev is not None:
            # Kroužky kratší než min. délka: vrstevnice je zahodí, malé kupy / prohlubně se
            # vrátí jako značka minimální velikosti (_min_size_ring_objects).
            short_rings.extend(
                (code, _elev, pts)
                for pts in lines
                if len(pts) >= 4 and is_closed_polyline(pts) and polyline_length_m(pts) < min_len
            )
        smoothed: list = []
        for pts in refined:
            pts = chaikin(pts, iterations=chaikin_iters)
            pts = simplify_contour_polyline(pts, simplify_tol)
            if len(pts) < 2:
                continue
            closed = is_closed_polyline(pts)
            smoothed.append(("line", pts, closed))
        smoothed_by_key.append((code, smoothed))
        rings_by_key.extend((code, _elev, p[1]) for p in smoothed if p[2] and _elev is not None)

    entry = {
        "by_key": by_key,
        "smoothed": smoothed_by_key,
        "rings": rings_by_key,
        "short_rings": short_rings,
        "simplify_tol": simplify_tol,
        "chaikin_iters": chaikin_iters,
        "formlines": {},
        "hits": 0,
    }
    while len(_GEOMETRY_CACHE) >= _GEOMETRY_CACHE_MAX:
        _GEOMETRY_CACHE.pop(next(iter(_GEOMETRY_CACHE)))
    _GEOMETRY_CACHE[key] = entry
    return entry


def _formline_geometry(
    entry: dict,
    formline_shp: Path,
    *,
    interval_m: float,
    scale: int,
    mode: str,
) -> tuple[list, int, list, int]:
    """(vyhlazené kusy 103, počet půlových linií, uzavřené kusy (výška, body), počet
    uzavřených ze ¼ / ¾) – v rámci položky cache."""
    fkey = (
        str(formline_shp.resolve()),
        _file_stamp(formline_shp),
        _file_stamp(formline_shp.with_name(FORMLINES_QUARTER_NAME)),
        mode,
    )
    cached = entry["formlines"].get(fkey)
    if cached is not None:
        return cached
    candidates: list[tuple[float, list[tuple[float, float]]]] = []
    for props, wkb in _iter_contour_rows(formline_shp):
        elev = _elev_from_props(props)
        if elev is None:
            continue
        geom_parts, _ = _wkb_parts(wkb)
        for part in geom_parts:
            if part[0] == "line" and len(part[1]) >= 3:
                candidates.append((elev, list(part[1])))  # type: ignore[arg-type]
    main_lines = [
        (elev, pts)
        for (_code, elev), lines in entry["by_key"].items()
        if elev is not None
        for pts in lines
    ]
    pieces = select_formlines(
        candidates, main_lines, interval_m=interval_m, scale=scale, mode=mode
    )
    n_half = len(pieces)
    quarter_shp = formline_shp.with_name(FORMLINES_QUARTER_NAME)
    if mode in _FORMLINE_PARAMS and quarter_shp.is_file():
        from app.pipeline.contour_shapes import select_closed_formlines

        quarter: list[tuple[float, list[tuple[float, float]]]] = []
        for props, wkb in _iter_contour_rows(quarter_shp):
            elev = _elev_from_props(props)
            if elev is None:
                continue
            geom_parts, _ = _wkb_parts(wkb)
            for part in geom_parts:
                if part[0] == "line" and len(part[1]) >= 5:
                    quarter.append((elev, list(part[1])))  # type: ignore[arg-type]
        pieces = pieces + select_closed_formlines(
            quarter,
            main_lines,
            [pts for _e, pts, _c in pieces],
            interval_m=interval_m,
            scale=scale,
            mode=mode,
        )
    smoothed = []
    rings = []
    for elev, pts, _closed in pieces:
        pts = chaikin(pts, iterations=entry["chaikin_iters"])
        pts = simplify_contour_polyline(pts, entry["simplify_tol"])
        if len(pts) >= 2:
            closed = is_closed_polyline(pts)
            smoothed.append(("line", pts, closed))
            if closed:
                rings.append((elev, pts))
    result = (smoothed, len(candidates), rings, len(pieces) - n_half)
    entry["formlines"][fkey] = result
    return result


# Mimo Česko: vrstevnice uvnitř OSM vodní plochy (dno nádrže / interpolace přes hladinu z DMR) se nekreslí,
# vrstevnice přes břeh končí na břehu; ostrov (díra ve vodě) zůstává. Česko beze změny.
WATER_CLIP = True


def contour_water_mask(work_dir: Path):
    """OSM vodní plochy (``water_body``, i moře) pro ořez vrstevnic, nebo None (Česko, vypnuto, bez vody)."""
    if not WATER_CLIP:
        return None
    from app.pipeline.country_profile import process_uses_cz_sources

    if process_uses_cz_sources():
        return None
    from app.pipeline.osm_paths import osm_water_area_geometry

    water = osm_water_area_geometry(work_dir)
    if water is None or water.is_empty:
        return None
    import shapely

    shapely.prepare(water)  # mnoho dotazů intersects (spádnice na uzavřených vrstevnicích)
    return water


def clip_lines_outside_water(smoothed: list, water, *, min_length_m: float) -> tuple[list, int]:
    """Kusy ``("line", body, uzavřená)`` mimo vodu; ořezané zbytky kratší než ``min_length_m`` pryč.

    Vrací (kusy, počet zasažených linií). Linie bez průniku s vodou zůstávají beze změny (stejné body)."""
    from shapely import STRtree
    from shapely.geometry import LineString
    from shapely.prepared import prep

    if water is None or water.is_empty or not smoothed:
        return smoothed, 0
    polys = list(getattr(water, "geoms", [water]))
    tree = STRtree(polys)
    out: list = []
    touched = 0
    for item in smoothed:
        pts = item[1]
        line = LineString(pts)
        hits = [polys[i] for i in tree.query(line, predicate="intersects")]
        if not hits:
            out.append(item)
            continue
        touched += 1
        rest = line
        for poly in hits:
            if prep(poly).contains(rest):
                rest = None
                break
            rest = rest.difference(poly)
            if rest.is_empty:
                break
        if rest is None or rest.is_empty:
            continue
        if rest.geom_type == "MultiLineString":
            # Uzavřená vrstevnice přes břeh: oblouk přes počáteční bod jako jeden kus.
            from shapely.ops import linemerge

            rest = linemerge(rest)
        for piece in getattr(rest, "geoms", [rest]):
            if piece.geom_type != "LineString" or piece.length < min_length_m:
                continue
            coords = [(float(x), float(y)) for x, y, *_ in piece.coords]
            out.append(("line", coords, is_closed_polyline(coords)))
    return out, touched


def build_gdal_contour_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    interval_m: float,
    formline: float = 0,
    index_m: float | None = None,
    scalefactor: float | None = None,
    formlines: str = FORMLINE_MODE_DEFAULT,
    clip_bounds=None,
    log=None,
) -> list[OomObjectPart]:
    del formline
    shp = work_dir / "contours" / "contours.shp"
    if not shp.is_file():
        return []

    grouped: dict[str, list[str]] = {"101": [], "102": [], "103": []}
    names = {
        "101": "Vrstevnice (GDAL)",
        "102": "Indexové vrstevnice (GDAL)",
        "103": "Pomocné vrstevnice (GDAL)",
    }
    if scalefactor is None:
        scalefactor = float(scale) / 10000.0 if scale else 1.0

    entry = _contour_geometry(
        shp,
        scale=scale,
        interval_m=interval_m,
        index_m=index_m,
        scalefactor=scalefactor,
    )
    simplify_tol = entry["simplify_tol"]
    if entry["hits"]:
        log_step(
            log,
            "Importuji vrstevnice do OOM: geometrie z předchozí mapy jobu "
            "(stejné vrstevnice, jen jiná sada symbolů)",
        )
    else:
        log_step(
            log,
            "Importuji vrstevnice do OOM: Chaikin → DP simplify "
            f"({_SIMPLIFY_PAPER_MM:g} mm ≈ {simplify_tol:.2f} m) → Bézier",
        )
    water = contour_water_mask(work_dir)
    min_len, _gap = contour_line_params(scalefactor, interval_m)
    n_water = 0
    smoothed_by_key, min_size = _min_size_ring_objects(
        work_dir,
        entry,
        water,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
        log=log,
    )
    for code, smoothed in smoothed_by_key:
        if water is not None:
            smoothed, hit = clip_lines_outside_water(smoothed, water, min_length_m=min_len)
            n_water += hit
        symbol_index = symbol_index_for_code(preset_id, scale, code)
        if symbol_index is None and not preset_uses_catalog(preset_id, scale):
            # Jen staré sady; u katalogových se chybějící kód nenahrazuje.
            symbol_index = symbol_index_for_code(preset_id, scale, "101")
        if symbol_index is None:
            continue
        if not smoothed:
            continue
        grouped[code].extend(
            _geom_parts_to_objects(
                smoothed,
                symbol_index,
                ref_x=ref_x,
                ref_y=ref_y,
                scale=scale,
                grivation_deg=grivation_deg,
                # Křivky až po DP: handly jen na zjednodušených uzlech (ne Chaikin densita).
                as_curves=True,
                clip_bounds=clip_bounds,
            )
        )

    formline_shp = work_dir / "contours" / FORMLINES_ALL_NAME
    symbol_103 = symbol_index_for_code(preset_id, scale, "103")
    formline_rings: list = []
    if _formlines_on(formlines) and formline_shp.is_file() and symbol_103 is not None:
        smoothed, n_candidates, formline_rings, extra = _formline_geometry(
            entry, formline_shp, interval_m=interval_m, scale=scale, mode=formlines
        )
        if water is not None:
            smoothed, hit = clip_lines_outside_water(smoothed, water, min_length_m=min_len)
            n_water += hit
            formline_rings = [(elev, pts) for elev, pts in formline_rings if not _ring_hits(water, pts)]
        if log:
            log(
                f"Pomocné vrstevnice 103 ({formlines}): {len(smoothed)} kusů "
                f"z {n_candidates} půlových linií, z toho {extra} uzavřených ve ¼ / ¾"
            )
        if smoothed:
            grouped["103"].extend(
                _geom_parts_to_objects(
                    smoothed,
                    symbol_103,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                    as_curves=True,
                    clip_bounds=clip_bounds,
                )
            )

    if water is not None and log and n_water:
        log(f"Vrstevnice ve vodě: {n_water} linií ořezáno na břehu nebo vynecháno (OSM vodní plochy)")
    slope = _slope_line_objects(
        work_dir,
        [
            (code, elev, pts)
            for code, elev, pts in entry.get("rings", [])
            if water is None or not _ring_hits(water, pts)
        ]
        + [("103", elev, pts) for elev, pts in formline_rings],
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation_deg,
        clip_bounds=clip_bounds,
        log=log,
    )

    parts: list[OomObjectPart] = []
    for code in ("101", "102", "103"):
        objects = grouped[code]
        if objects:
            parts.append(
                OomObjectPart(
                    name=names[code],
                    objects_xml="\n".join(objects),
                    count=len(objects),
                )
            )
    if slope:
        parts.append(
            OomObjectPart(name="Spádnice (GDAL)", objects_xml="\n".join(slope), count=len(slope))
        )
    if min_size:
        parts.append(
            OomObjectPart(
                name=MIN_SIZE_PART_NAME, objects_xml="\n".join(min_size), count=len(min_size)
            )
        )
    return parts


MIN_SIZE_PART_NAME = "Malé kroužky vrstevnic (GDAL)"
# Kupka / ďolík / jáma z DEM (dotknolls / dotdepressions / dotpits): značka kroužku v jejich dosahu ustoupí.
DEM_POINT_CODES = ("109", "110", "111", "112")
MIN_SIZE_DEM_POINT_GAP_MM = 1.0  # půl délky oválku 101.3 (~0,75 mm) + polovina bodové značky

_POINT_OBJ_RE = re.compile(
    r'<object type="0" symbol="(\d+)"[^>]*>\s*<coords count="1">(-?\d+) (-?\d+)[^<]*</coords>\s*</object>'
)


def drop_min_size_near_dem_points(
    parts: list, *, preset_id: str, scale: int, log=None, dropped_out: list[str] | None = None
) -> int:
    """Značka malého kroužku (101.2 / 101.3 …) do 1 mm od kupky / ďolíku / jámy z DEM se nekreslí.

    Tentýž tvar terénu by byl dvakrát (Petr 2026-11-26, job b4465cdf3698: 101.3 přes 111).
    Přednost má bod z DEM (už prošel všemi filtry včetně zástavby ve sprintu). Volá se nad hotovými
    objekty, před tagy (``osm_tags`` vkládá ``<tags>`` do objektu). Vynechané objekty se přidají do
    ``dropped_out`` – čistá verze body z DEM nemá a značky kroužků do ní vrací. Objekt, který
    neodpovídá tvaru bodu, zůstane. Mění ``parts`` na místě, vrací počet.
    """
    idx = next((i for i, p in enumerate(parts) if p.name == MIN_SIZE_PART_NAME), None)
    if idx is None:
        return 0
    dem_syms = {
        str(i)
        for code in DEM_POINT_CODES
        if _has_symbol(preset_id, scale, code)
        for i in [symbol_index_for_code(preset_id, scale, code)]
        if i is not None
    }
    if not dem_syms:
        return 0
    dem_pts = [
        (int(m.group(2)), int(m.group(3)))
        for j, p in enumerate(parts)
        if j != idx
        for m in _POINT_OBJ_RE.finditer(p.objects_xml)
        if m.group(1) in dem_syms
    ]
    if not dem_pts:
        return 0
    gap = MIN_SIZE_DEM_POINT_GAP_MM * 1000.0  # souřadnice mapy v 1/1000 mm
    removed: list[str] = []

    def _sub(m: re.Match) -> str:
        x, y = int(m.group(2)), int(m.group(3))
        if any(math.hypot(x - px, y - py) <= gap for px, py in dem_pts):
            removed.append(m.group(0))
            return ""
        return m.group(0)

    part = parts[idx]
    xml = _POINT_OBJ_RE.sub(_sub, part.objects_xml)
    dropped = len(removed)
    if dropped:
        left = part.count - dropped
        if left > 0:
            xml = "\n".join(line for line in xml.split("\n") if line.strip())
            parts[idx] = OomObjectPart(name=MIN_SIZE_PART_NAME, objects_xml=xml, count=left)
        else:
            del parts[idx]
        if dropped_out is not None:
            dropped_out.extend(removed)
        if log:
            log(f"Malé kroužky vrstevnic: {dropped} značek vynecháno u kupky / ďolíku / jámy z DEM")
    return dropped


# Bod z DEM uvnitř malé uzavřené vrstevnice téhož druhu (ďolík / jáma v prohlubni, kupka na kupě) je
# tentýž tvar dvakrát; ISOM 109 / 111 / 112 jsou pro tvary, které vrstevnice nezobrazí (Petr 2026-11-26).
# Ve větší prohlubni (obvod od RING_DEM_POINT_MAX_PERIMETER_MM) jáma zůstane – samostatný tvar uvnitř.
RING_DEM_POINT_MAX_PERIMETER_MM = 6.0
_CONTOUR_PART_NAMES = ("Vrstevnice (GDAL)", "Indexové vrstevnice (GDAL)")
_SLOPE_PART_NAME = "Spádnice (GDAL)"
_LINE_OBJ_RE = re.compile(r'<object type="1" symbol="\d+"[^>]*>\s*<coords count="\d+">([^<]*)</coords>', re.S)


def _flatten_oom_coords(text: str) -> list[tuple[float, float]]:
    """Souřadnice objektu OOM (s příznakem křivky 1 = Bézier ze 4 bodů) → lomená čára."""
    pts: list[tuple[int, int]] = []
    flags: list[int] = []
    for tok in text.strip().strip(";").split(";"):
        a = tok.split()
        if len(a) >= 2:
            pts.append((int(a[0]), int(a[1])))
            flags.append(int(a[2]) if len(a) > 2 else 0)
    if not pts:
        return []
    out: list[tuple[float, float]] = [pts[0]]
    i = 0
    while i < len(pts) - 1:
        if flags[i] & 1 and i + 3 < len(pts):
            p0, p1, p2, p3 = pts[i : i + 4]
            for k in range(1, 9):
                u = k / 8.0
                v = 1.0 - u
                out.append(
                    (
                        v**3 * p0[0] + 3 * v * v * u * p1[0] + 3 * v * u * u * p2[0] + u**3 * p3[0],
                        v**3 * p0[1] + 3 * v * v * u * p1[1] + 3 * v * u * u * p2[1] + u**3 * p3[1],
                    )
                )
            i += 3
        else:
            out.append(pts[i + 1])
            i += 1
    return out


def drop_dem_points_in_small_rings(parts: list, *, preset_id: str, scale: int, log=None) -> int:
    """Kupka 109 uvnitř malé uzavřené vrstevnice kupy, ďolík 111 / jáma 112 uvnitř malé vrstevnice
    prohlubně (obvod pod RING_DEM_POINT_MAX_PERIMETER_MM) se nekreslí – tvar už ukazuje vrstevnice.

    Prohlubeň = kroužek se spádnicí (každá prohlubeň od 2 mm obvodu ji má, kupa nikdy).
    Volá se nad hotovými objekty jako ``drop_min_size_near_dem_points``. Mění ``parts``, vrací počet.
    """
    from shapely import STRtree
    from shapely.geometry import Point, Polygon

    codes = {}
    for code in DEM_POINT_CODES:
        if _has_symbol(preset_id, scale, code):
            i = symbol_index_for_code(preset_id, scale, code)
            if i is not None:
                codes[str(i)] = code
    if not codes:
        return 0
    ticks = [
        Point(int(m.group(2)), int(m.group(3)))
        for p in parts
        if p.name == _SLOPE_PART_NAME
        for m in _POINT_OBJ_RE.finditer(p.objects_xml)
    ]
    tick_tree = STRtree(ticks) if ticks else None
    max_len = RING_DEM_POINT_MAX_PERIMETER_MM * 1000.0  # souřadnice mapy v 1/1000 mm
    rings: list[tuple[Polygon, bool]] = []
    for p in parts:
        if p.name not in _CONTOUR_PART_NAMES:
            continue
        for m in _LINE_OBJ_RE.finditer(p.objects_xml):
            pts = _flatten_oom_coords(m.group(1))
            if len(pts) < 4 or math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 5:
                continue
            poly = Polygon(pts)
            if not poly.is_valid or poly.length >= max_len or poly.area <= 0:
                continue
            depression = tick_tree is not None and len(
                tick_tree.query(poly.exterior, predicate="dwithin", distance=150.0)  # tvar po zjednodušení (0,1 mm)
            ) > 0
            rings.append((poly, depression))
    if not rings:
        return 0
    ring_tree = STRtree([r[0] for r in rings])
    dropped = {"109": 0, "dep": 0}

    def _sub(m: re.Match) -> str:
        code = codes.get(m.group(1))
        if code is None or code == "110":
            return m.group(0)
        pt = Point(int(m.group(2)), int(m.group(3)))
        want_dep = code in ("111", "112")
        for j in ring_tree.query(pt, predicate="within"):
            if rings[j][1] == want_dep:
                dropped["dep" if want_dep else "109"] += 1
                return ""
        return m.group(0)

    total = 0
    for k, p in enumerate(parts):
        if p.name in _CONTOUR_PART_NAMES or p.name == _SLOPE_PART_NAME or p.name == MIN_SIZE_PART_NAME:
            continue
        before = sum(dropped.values())
        xml = _POINT_OBJ_RE.sub(_sub, p.objects_xml)
        n = sum(dropped.values()) - before
        if n:
            total += n
            xml = "\n".join(line for line in xml.split("\n") if line.strip())
            parts[k] = OomObjectPart(name=p.name, objects_xml=xml, count=p.count - n)
    if log and total:
        log(
            f"Kupky / ďolíky z DEM uvnitř malé uzavřené vrstevnice téhož tvaru: {dropped['109']} kupek"
            f" a {dropped['dep']} ďolíků / jam nekresleno (tvar ukazuje vrstevnice)"
        )
    return total


def _min_size_ring_objects(
    work_dir: Path,
    entry: dict,
    water,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds=None,
    log=None,
) -> tuple[list[tuple[str, list]], list[str]]:
    """Malé uzavřené kroužky 101 / 102 → bodová značka minimální velikosti (contour_shapes).

    Kupa 101.2 / 102.1, prohlubeň 101.3 / 102.2 (se spádnicí), natočená po delší ose kroužku.
    Kroužek se z čar vyjme; bez značky v sadě (sprint), bez DEM nebo u vody zůstane čárou.
    Cache geometrie (``entry``) se nemění – vrací nové seznamy čar.
    """
    from app.pipeline import contour_shapes as cs

    smoothed_by_key = entry["smoothed"]
    if not cs.MIN_SIZE_RINGS:
        return smoothed_by_key, []
    sym: dict[str, tuple[int | None, int | None]] = {}
    for code, (knoll, dep) in cs.MIN_SIZE_CODES.items():
        k = symbol_index_for_code(preset_id, scale, knoll) if _has_symbol(preset_id, scale, knoll) else None
        d = symbol_index_for_code(preset_id, scale, dep) if _has_symbol(preset_id, scale, dep) else None
        if k is not None and d is not None:
            sym[code] = (k, d)
    if not sym:
        return smoothed_by_key, []
    elev_of = {id(pts): elev for code, elev, pts in entry.get("rings", []) if code in sym}
    from app.pipeline.geom_clip import point_inside
    from app.pipeline.oom_import import projected_to_map_coord

    def to_map(x: float, y: float) -> tuple[int, int]:
        return projected_to_map_coord(
            x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg
        )

    out_lines: list[tuple[str, list]] = []
    objects: list[str] = []
    counts = [0, 0]  # kupy, prohlubně
    dem_box: list = []

    def emit(code: str, elev: float, pts, *, min_relief: float | None = None) -> bool:
        """Značka místo kroužku; False = kroužek zůstane (u vody, bez DEM, mělký vrácený)."""
        from shapely.geometry import Polygon

        if water is not None and _ring_hits(water, pts):
            return False
        if not dem_box:
            dem_box.append(cs.load_dem(work_dir / "contours"))
        dem = dem_box[0]
        axis = cs.ring_axis(pts) if dem is not None else None
        if axis is None:
            return False
        if min_relief is not None:
            relief = dem.inside_relief(Polygon(pts), elev)
            if relief is None or relief < min_relief:
                return False
        depression = cs.is_depression(dem, pts, elev)
        x, y, dx, dy = axis
        if clip_bounds is not None and not point_inside(x, y, clip_bounds):
            return False
        mx, my = to_map(x, y)
        rot = cs.ocad_rotation(to_map, x, y, dx, dy)
        objects.append(
            f'            <object type="0" symbol="{sym[code][1 if depression else 0]}" rotation="{rot:.6f}">\n'
            f'                <coords count="1">{mx} {my};</coords>\n'
            f"            </object>"
        )
        counts[1 if depression else 0] += 1
        return True
    for code, smoothed in smoothed_by_key:
        if code not in sym:
            out_lines.append((code, smoothed))
            continue
        kept = []
        for part in smoothed:
            pts = part[1]
            elev = elev_of.get(id(pts))
            if elev is None or not cs.is_min_size_ring(pts, scale=scale) or not emit(code, elev, pts):
                kept.append(part)
        out_lines.append((code, kept))
    n_rescued = 0
    short = [r for r in entry.get("short_rings", []) if r[0] in sym] if cs.MIN_SIZE_RESCUE else []
    if short:
        from shapely import STRtree
        from shapely.geometry import LineString, Point

        drawn = [LineString(part[1]) for _c, lines in out_lines for part in lines if len(part[1]) >= 2]
        tree = STRtree(drawn) if drawn else None
        clear_m = cs.MIN_SIZE_RESCUE_CLEAR_MM * float(scale) / 1000.0
        for code, elev, pts in short:
            axis = cs.ring_axis(pts)
            if axis is None:
                continue
            if tree is not None and len(tree.query(Point(axis[0], axis[1]), predicate="dwithin", distance=clear_m)):
                continue
            if emit(code, elev, pts, min_relief=cs.MIN_SIZE_RESCUE_RELIEF_M):
                n_rescued += 1
    if log and objects:
        log(
            f"Malé kroužky vrstevnic: {counts[0]} kup a {counts[1]} prohlubní značkou minimální velikosti"
            f" (z toho {n_rescued} vrácených kroužků kratších než min. délka vrstevnice)"
        )
    return out_lines, objects


def _ring_hits(water, pts) -> bool:
    """Uzavřená vrstevnice zasahuje do vody → spádnice ne (kreslená část už není prohlubeň)."""
    from shapely.geometry import LineString

    return bool(water.intersects(LineString(pts)))


def slope_line_codes(preset_id: str, scale: int) -> dict[str, str]:
    """{kód vrstevnice: kód spádnice} pro sadu presetu.

    ISMTBOM 2022 nemá spádnici na doplňkové vrstevnici (103.1) – v MTBO se proto na 103
    nedotazujeme (dřív to dalo v logu falešné „!!! … 103.1×1“; kresba stejná, spádnice
    na 103 v MTBO nevznikala ani dřív).
    """
    out = {"101": "101.1"}
    if _has_symbol(preset_id, scale, "103.1"):
        out["103"] = "103.1"
    return out


def _slope_line_objects(
    work_dir: Path,
    rings: list[tuple[str, float, list[tuple[float, float]]]],
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds=None,
    log=None,
) -> list[str]:
    """Spádnice 101.1 / 103.1 na uzavřených vrstevnicích prohlubní (contour_shapes)."""
    from app.pipeline import contour_shapes as cs

    if not cs.SLOPE_LINES or not rings:
        return []
    codes = slope_line_codes(preset_id, scale)
    sym = {k: symbol_index_for_code(preset_id, scale, c) for k, c in codes.items()}
    sym.setdefault("103", None)
    sym["102"] = sym["101"]
    if not any(v is not None for v in sym.values()):
        return []
    dem = cs.load_dem(work_dir / "contours")
    if dem is None:
        return []
    from app.pipeline.geom_clip import point_inside
    from app.pipeline.oom_import import projected_to_map_coord

    def to_map(x: float, y: float) -> tuple[int, int]:
        return projected_to_map_coord(
            x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg
        )

    out: list[str] = []
    n_dep = 0
    for code, elev, pts in rings:
        symbol_index = sym.get(code)
        if symbol_index is None or not cs.is_depression(dem, pts, elev):
            continue
        n_dep += 1
        for x, y, dx, dy in cs.slope_ticks(pts, scale=scale):
            if clip_bounds is not None and not point_inside(x, y, clip_bounds):
                continue
            mx, my = to_map(x, y)
            rot = cs.ocad_rotation(to_map, x, y, dx, dy)
            out.append(
                f'            <object type="0" symbol="{symbol_index}" rotation="{rot:.6f}">\n'
                f'                <coords count="1">{mx} {my};</coords>\n'
                f"            </object>"
            )
    if log and out:
        log(f"Spádnice: {len(out)} na {n_dep} uzavřených vrstevnicích prohlubní")
    return out
