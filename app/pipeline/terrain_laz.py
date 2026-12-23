"""Volitelné mračno bodů (.laz) do ZIPu pro výškový model v OCADu (podnět mapaře, Petr 2026-12-17).

Obsah (varianta E ze zkoušky mapaře Adama, Petr 2026-12-23): terén DMR 5G celý (třída 2) a nad ním budovy (6)
a vegetace (5) z DMP OK prořídlé na nejvyšší bod v buňce ``VEG_CELL_M``. OCAD z toho udělá terén (DTM) i povrch
(DSM, feature map); plné DMP OK (mřížka 0,2 m) bylo 3× větší a ve výškách vegetace se nelišilo (Harrachov).

Vstupy jsou ořezy, které job už má (``ground_merged.laz`` / ``dmr_ground_*.laz`` přetříděné na 2 a
``dmp_veg_N.laz`` s třídami 5–6). Výřez mapy + ``PAD_M``, LAS 1.4 formát 6 (poloha, výška, třída), čte se
po blocích. Jen Česko: mimo Česko job z mračna nevychází. Nic se nestahuje navíc a kresba se nemění.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np

from app.pipeline import zip_texts_en

# Okraj ořezu kolem výřezu (m) – OCAD dopočítá mřížku i na okraji mapy.
PAD_M = 30.0
# Buňka prořídnutí budov a vegetace (m): nejvyšší bod v buňce (varianta E).
VEG_CELL_M = 0.5
ZIP_DIR = "laz"
FILE_NAME = "teren_budovy_vegetace.laz"
CHUNK_POINTS = 5_000_000
# Buněk mřížky povrchu na jeden zapsaný blok bodů.
BLOCK_CELLS = 2_000_000
GROUND_CLASS = 2
SURFACE_CLASSES = (5, 6)


def wanted(options: dict | None, *, cz_sources: bool) -> bool:
    """Volba ``output_laz`` platí jen pro české zdroje (mračno DMR 5G + DMP OK)."""
    return bool(cz_sources and (options or {}).get("output_laz"))


def _padded(bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    xmin, ymin, xmax, ymax = bounds
    return xmin - PAD_M, ymin - PAD_M, xmax + PAD_M, ymax + PAD_M


def _header(box: tuple[float, float, float, float]):
    import laspy
    import pyproj

    header = laspy.LasHeader(point_format=6, version="1.4")
    header.scales = np.array([0.01, 0.01, 0.01])
    header.offsets = np.array([math.floor(box[0]), math.floor(box[1]), 0.0])
    header.add_crs(pyproj.CRS.from_epsg(5514))
    return header


def _write(writer, header, x, y, z, cls) -> None:
    import laspy

    if len(x) == 0:
        return
    rec = laspy.ScaleAwarePointRecord.zeros(len(x), header=header)
    rec.x = x
    rec.y = y
    rec.z = z
    rec.classification = cls
    writer.write_points(rec)


def _chunks_in_box(path: Path, box: tuple[float, float, float, float]):
    """Bloky (x, y, z, třída) bodů souboru uvnitř ``box``."""
    import laspy

    xmin, ymin, xmax, ymax = box
    with laspy.open(str(path)) as reader:
        hx0, hy0 = reader.header.mins[:2]
        hx1, hy1 = reader.header.maxs[:2]
        if hx1 < xmin or hx0 > xmax or hy1 < ymin or hy0 > ymax:
            return
        for pts in reader.chunk_iterator(CHUNK_POINTS):
            x = np.asarray(pts.x)
            y = np.asarray(pts.y)
            keep = (x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax)
            if not keep.any():
                continue
            yield x[keep], y[keep], np.asarray(pts.z)[keep], np.asarray(pts.classification)[keep]


class _TopGrid:
    """Mřížka ``cell`` nad ``box``: nejvyšší výška (float32) a její třída (uint8), 5 B na buňku."""

    def __init__(self, box: tuple[float, float, float, float], cell: float):
        self.cell = cell
        self.x0 = math.floor(box[0] / cell) * cell
        self.y0 = math.floor(box[1] / cell) * cell
        self.nx = int(math.ceil((box[2] - self.x0) / cell)) + 1
        self.ny = int(math.ceil((box[3] - self.y0) / cell)) + 1
        self.zmax = np.full(self.nx * self.ny, -np.inf, dtype=np.float32)
        self.ctop = np.zeros(self.nx * self.ny, dtype=np.uint8)

    def add(self, x, y, z, c) -> None:
        surf = np.isin(c, SURFACE_CLASSES)
        if not surf.any():
            return
        x, y, c = x[surf], y[surf], c[surf]
        z = z[surf].astype(np.float32)
        ix = np.clip(((x - self.x0) / self.cell).astype(np.int64), 0, self.nx - 1)
        iy = np.clip(((y - self.y0) / self.cell).astype(np.int64), 0, self.ny - 1)
        idx = iy * self.nx + ix
        np.maximum.at(self.zmax, idx, z)
        top = z >= self.zmax[idx]
        self.ctop[idx[top]] = c[top]

    def blocks(self, max_cells: int = BLOCK_CELLS):
        """Obsazené buňky po blocích řádků: (x středu, y středu, výška, třída)."""
        rows = max(1, max_cells // self.nx)
        for r0 in range(0, self.ny, rows):
            a, b = r0 * self.nx, min(self.ny, r0 + rows) * self.nx
            filled = np.flatnonzero(np.isfinite(self.zmax[a:b])) + a
            if not len(filled):
                continue
            iy, ix = np.divmod(filled, self.nx)
            yield (
                self.x0 + (ix + 0.5) * self.cell,
                self.y0 + (iy + 0.5) * self.cell,
                self.zmax[filled].astype(np.float64),
                self.ctop[filled],
            )


def top_per_cell(
    paths: list[Path],
    box: tuple[float, float, float, float],
    cell: float = VEG_CELL_M,
    *,
    max_cells: int = BLOCK_CELLS,
):
    """Nejvyšší bod tříd ``SURFACE_CLASSES`` v každé buňce mřížky ``cell``, po blocích řádků mřížky.

    Paměť drží jen mřížku (5 B na buňku, 25 km² ~0,5 GB); body se skládají a zapisují po blocích.
    """
    grid = _TopGrid(box, cell)
    for path in paths:
        for x, y, z, c in _chunks_in_box(path, box):
            grid.add(x, y, z, c)
    yield from grid.blocks(max_cells)


def export_terrain_laz(
    ground: Path | None,
    bounds_5514: tuple[float, float, float, float] | None,
    dest: Path,
    *,
    log=None,
) -> Path | None:
    """Terén + budovy a vegetace (DMP OK ze složky ``ground``) do ``dest``; None (a řádek logu) při chybě."""
    if ground is None or not Path(ground).is_file() or bounds_5514 is None:
        if log:
            log("LAZ do ZIPu: ořez mračna v jobu není, soubor se nepřidá.")
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    n_ground = n_surface = 0
    try:
        import laspy

        from app.download_cache import lidar_veg_parts

        box = _padded(bounds_5514)
        veg_parts = lidar_veg_parts(Path(ground).parent)
        header = _header(box)
        with laspy.open(str(part), mode="w", header=header, do_compress=True) as writer:
            for x, y, z, _c in _chunks_in_box(Path(ground), box):
                _write(writer, header, x, y, z, np.full(len(x), GROUND_CLASS, dtype=np.uint8))
                n_ground += len(x)
            if veg_parts:
                for sx, sy, sz, sc in top_per_cell(veg_parts, box):
                    _write(writer, header, sx, sy, sz, sc)
                    n_surface += len(sx)
        os.replace(part, dest)
    except Exception as exc:  # volitelný soubor nesmí shodit job
        if log:
            log(f"LAZ do ZIPu se nepodařilo připravit: {exc}")
        part.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)
        return None
    if log:
        log(
            f"LAZ do ZIPu: {dest.stat().st_size / 1e6:.1f} MB "
            f"(terén {n_ground} bodů, budovy a vegetace {n_surface} bodů)"
        )
    return dest


README_CS = """Mračno bodů pro výškový model v OCADu
=====================================

teren_budovy_vegetace.laz je oříznuté na výřez mapy s okrajem {pad} m:
- terén DMR 5G (ČÚZK), všechny body, třída 2 (Ground),
- budovy (třída 6) a vegetace (třída 5) z DMP OK (ČÚZK), nejvyšší bod na {cell} m.
Souřadnice S-JTSK / Křovák (EPSG:5514) jako mapa, výšky v metrech (Bpv).

OCAD z něj udělá výškový model terénu (.ocdDem) pro stoupání a Route Analyzer a povrch (DSM) pro výšku
porostu a feature map. Pro kreslení mapy v OpenOrienteering Mapperu ho nepotřebujete,
vrstevnice a stínování jsou v ZIPu hotové.

Postup v OCADu:
1. DEM → DEM Import Wizard (nebo soubor přetáhnout do okna OCADu).
2. V LAS Settings ponechat výchozí DTM a DSM; velikost buňky 1 m, pro detail 0,5 m.
3. OCAD uloží .ocdDem a načte ho k mapě (mapa musí mít nastavený S-JTSK / Křovák).
4. Staviteli lze předat menší .ocdCsDem: DEM → Create optimized DEM for Course Setting.

Návod OCADu: https://www.ocad.com/wiki/ocad/en/index.php?title=DEM_Import_Wizard
Zdroj: © ČÚZK, DMR 5G a DMP OK (licence CC BY 4.0).
"""

README_EN = """Point cloud for an elevation model in OCAD
==========================================

terrain_buildings_vegetation.laz is cropped to the map area with a {pad} m margin:
- DMR 5G terrain (ČÚZK, Czech Republic), all points, class 2 (Ground),
- buildings (class 6) and vegetation (class 5) from DMP OK (ČÚZK), highest point per {cell} m.
Coordinates S-JTSK / Krovak (EPSG:5514) like the map, heights in metres (Bpv).

OCAD builds a terrain model (.ocdDem) from it for climb and the Route Analyzer, and a surface (DSM)
for vegetation height and the feature map. You do not need it to draw the map in OpenOrienteering Mapper,
contours and hillshading are in the ZIP already.

In OCAD:
1. DEM → DEM Import Wizard (or drag the file into the OCAD window).
2. In LAS Settings keep the default DTM and DSM; cell size 1 m, 0.5 m for detail.
3. OCAD saves an .ocdDem and loads it with the map (the map needs S-JTSK / Krovak set).
4. A smaller .ocdCsDem for the course setter: DEM → Create optimized DEM for Course Setting.

OCAD help: https://www.ocad.com/wiki/ocad/en/index.php?title=DEM_Import_Wizard
Source: © ČÚZK, DMR 5G and DMP OK (licence CC BY 4.0).
"""


def readme_text(metadata: dict | None) -> str:
    en = zip_texts_en.zip_lang(metadata) == "en"
    cell = f"{VEG_CELL_M:g}"
    text = README_EN if en else README_CS
    return text.format(pad=int(PAD_M), cell=cell if en else cell.replace(".", ","))
