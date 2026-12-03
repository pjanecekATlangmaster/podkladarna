"""Sprint: velká louka 401 rozříznutá podél os silnic (Petr 2026-12-03, Barrandov).

Porost ve sprintu je z výšky porostu (CHM) a louka 401 leží záměrně i pod ulicemi a chodníky (501 se kreslí nad ní),
aby kolem ploch 501 nevznikaly bílé škvíry. Výsledkem byl jeden objekt 401 přes skoro celou mapu (Barrandov 53 ha,
polovina veškeré 401, 358 děr, 10 000 vrcholů), se kterým se v Mapperu špatně pracuje. Nad hotovou mapou se proto
objekt 401 větší než ``SPLIT_MIN_M2`` rozřízne čarami nulové šířky podél os OSM silnic. Řez vede pod kresbou silnice,
díly se přes řez překryjí o ``AREA_SPLIT_OVERLAP_MM`` (jinak Mapper na styku kreslí světlý šev, jako u ``area_split``),
takže kresba (barva i plocha 401) zůstává stejná, jen je po blocích mezi ulicemi. Vyřezávání 401 pod 501 Petr nechtěl
(bílé proužky a drobení, viz ``open_paved``).
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Záloha: False = louka 401 zůstane jedním objektem jako dřív.
OPEN_SPLIT = True
SPLIT_MIN_M2 = 20000.0  # rozřezává se jen objekt 401 větší než tohle (2 ha)
PIECE_MIN_MM2 = 1.0  # díl menší než tohle (mm² mapy) se připojí k sousednímu dílu (žádné drobky)
OPEN_CODE = "401"


def split_large_open(parts, work_dir: Path, *, preset_id: str, scale: int, ref_x: float, ref_y: float, grivation_deg: float, log=None):
    """Hotová mapa sprintu s velkými objekty 401 rozříznutými podél os silnic; jinak / při chybě beze změny."""
    if not OPEN_SPLIT or not str(preset_id).startswith("sprint") or not parts:
        return parts
    try:
        return _split(parts, Path(work_dir), preset_id=preset_id, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation_deg, log=log)
    except Exception as exc:  # mapa se kreslí i bez rozřezání
        logger.warning("open_split: přeskočeno (%s)", exc)
        if log:
            log(f"Rozdělení louky 401: přeskočeno ({exc})")
        return parts


def _road_lines_map(work_dir: Path, *, scale, ref_x, ref_y, grivation_deg):
    """Osy OSM silnic jobu v souřadnicích mapy (shapely LineString)."""
    from shapely.geometry import LineString

    from app.pipeline.oom_coords import projected_to_map_coord
    from app.pipeline.street_bands import road_half_width
    from app.pipeline.street_parcels import load_street_osm_lines

    out = []
    for coords, hw in load_street_osm_lines(work_dir):
        if road_half_width(hw) is None or len(coords) < 2:
            continue
        pts = [projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg) for x, y in coords]
        line = LineString(pts)
        if line.length > 0:
            out.append(line)
    return out


def split_polygon(poly, lines, *, min_piece: float, overlap: float) -> list:
    """Plochu ``poly`` rozřízne čarami ``lines`` (stejné souřadnice); díly pod ``min_piece`` připojí k sousedovi s nejdelší
    společnou hranou, díly se přes řez překryjí o ``overlap``. Bez řezu vrací ``[poly]``."""
    from shapely.ops import split, unary_union

    from app.pipeline.area_split import _overlapped, polygons_of

    cut = [ln for ln in lines if ln.intersects(poly)]
    if not cut:
        return [poly]
    try:
        pieces = polygons_of(split(poly, unary_union(cut)))
    except Exception:
        return [poly]
    if len(pieces) < 2:
        return [poly]
    small = [p for p in pieces if p.area < min_piece]
    pieces = [p for p in pieces if p.area >= min_piece]
    if not pieces:
        return [poly]
    for s in sorted(small, key=lambda g: -g.area):
        best, best_len = None, 0.0
        for i, p in enumerate(pieces):
            shared = s.boundary.intersection(p.boundary).length
            if shared > best_len:
                best, best_len = i, shared
        if best is not None:
            merged = polygons_of(unary_union([pieces[best], s]))
            pieces[best] = max(merged, key=lambda g: g.area) if merged else pieces[best]
    if len(pieces) < 2:
        return [poly]
    if overlap > 0:
        pieces = [_overlapped(p, poly, overlap) for p in pieces]
    return pieces


def _split(parts, work_dir: Path, *, preset_id, scale, ref_x, ref_y, grivation_deg, log):
    import time

    from app.pipeline.dtm_import import AREA_SPLIT_OVERLAP_MM
    from app.pipeline.oom_import import OomObjectPart, _area_object_with_holes
    from app.pipeline.oom_symbol_map import symbol_index_for_code
    from app.pipeline.path_clearance import _COORDS_RE, _OBJECT_RE, _parse_coords, _polygon, _rings
    from app.pipeline.street_trees import _poly_rings

    t0 = time.monotonic()
    idx_open = symbol_index_for_code(preset_id, scale, OPEN_CODE)
    if idx_open is None:
        return parts
    um = 1e6 / scale  # jednotek mapy na 1 m terénu
    min_area = SPLIT_MIN_M2 * um * um
    big = []  # (část, rozsah objektu, plocha)
    for pi, part in enumerate(parts):
        for m in _OBJECT_RE.finditer(part.objects_xml):
            if m.group(2) != "1" or int(m.group(3)) != idx_open:
                continue
            cm = _COORDS_RE.search(m.group(4))
            if not cm:
                continue
            pts = _parse_coords(cm.group(1))
            poly = _polygon(_rings(pts)) if pts else None
            if poly is None or poly.is_empty or poly.geom_type != "Polygon" or poly.area < min_area:
                continue
            big.append((pi, m.span(), poly))
    if not big:
        return parts
    lines = _road_lines_map(work_dir, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation_deg)
    if not lines:
        return parts
    min_piece = PIECE_MIN_MM2 * 1e6  # mm² mapy → jednotky² (1 mm = 1000 jednotek)
    overlap = AREA_SPLIT_OVERLAP_MM * 1000.0
    edits: dict[int, list[tuple[int, int, str]]] = {}
    n_split = n_pieces = 0
    for pi, span, poly in big:
        pieces = split_polygon(poly, lines, min_piece=min_piece, overlap=overlap)
        if len(pieces) < 2:
            continue
        n_split += 1
        n_pieces += len(pieces)
        xml = "\n".join(_area_object_with_holes(idx_open, _poly_rings(p)) for p in pieces)
        edits.setdefault(pi, []).append((span[0], span[1], xml))
    if not edits:
        return parts
    out = list(parts)
    for pi, ed in edits.items():
        txt, count = out[pi].objects_xml, out[pi].count
        for a, b, new in sorted(ed, reverse=True):
            txt = txt[:a] + new + txt[b:]
            count += new.count("<object ") - 1
        out[pi] = OomObjectPart(name=out[pi].name, objects_xml=txt, count=count)
    if log:
        log(f"Rozdělení louky 401: {n_split} velkých objektů podél os silnic na {n_pieces} dílů ({time.monotonic() - t0:.1f} s)")
    return out
