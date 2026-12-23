"""Kontrola úplnosti výšek z rastrových zdrojů mimo Česko: místa, kde zdroj ve výřezu žádná data nemá.

Díra ve výškách se jinak v mapě neprojeví jako chyba: terén se do 250 m dopočítá z okolí a výška porostu je tam 0,
takže se kreslí louka; dál od dat chybí vrstevnice i porost (Florianópolis: pruhy mezi listy mozaiky, Greenville:
mračno končilo ve třetině výřezu, 2026-12-23). Hlásí se jen díry mimo vodu – nad vodou laser body nevrací.

- povrch: čtverce ``BLOCK_M`` bez jediné platné buňky (řídká místa a jednotlivé buňky ne),
- terén: jen celé pruhy řádků nebo sloupců bez dat (pod budovami terén u řady zdrojů chybí vždy).

Kresbu nemění.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

BLOCK_M = 10
MIN_SHARE = 0.01  # od tohoto podílu výřezu se díry hlásí
BAND_SHARE = 0.9  # řádek / sloupec bez dat v aspoň tomto podílu délky patří do pruhu
BAND_MIN_M = 5  # užší pruh zacelí dopočet bez vlivu na mapu


def band_mask(missing: np.ndarray, min_px: int) -> np.ndarray:
    """Buňky bez dat v souvislých pruzích aspoň ``min_px`` řádků (nebo sloupců), které jsou skoro celé bez dat."""
    from scipy import ndimage

    out = np.zeros_like(missing)
    for axis in (1, 0):
        labels, count = ndimage.label(missing.mean(axis=axis) >= BAND_SHARE)
        for k in range(1, count + 1):
            lines = labels == k
            if lines.sum() >= min_px:
                out |= missing & (lines[:, None] if axis == 1 else lines[None, :])
    return out


def _water_mask(work_dir: Path, shape: tuple[int, int], gt, grow_px: int) -> np.ndarray:
    """Buňky ve vodě OSM (i moře) a do ``grow_px`` od ní."""
    from PIL import Image, ImageDraw
    from scipy import ndimage

    from app.pipeline.osm_paths import osm_water_area_geometry

    water = osm_water_area_geometry(work_dir)
    img = Image.new("1", (shape[1], shape[0]), 0)
    if water is None or water.is_empty:
        return np.asarray(img, dtype=bool)
    draw = ImageDraw.Draw(img)

    def px(ring):
        return [((x - gt[0]) / gt[1], (y - gt[3]) / gt[5]) for x, y, *_ in ring.coords]

    polys = [g for g in getattr(water, "geoms", [water]) if g.geom_type == "Polygon" and not g.is_empty]
    for poly in polys:  # polygony sjednocené vody se nepřekrývají, ostrov s jezerem je až další polygon
        own = Image.new("1", img.size, 0) if poly.interiors else img
        pen = ImageDraw.Draw(own) if poly.interiors else draw
        pen.polygon(px(poly.exterior), fill=1)
        for hole in poly.interiors:
            pen.polygon(px(hole), fill=0)
        if own is not img:
            img.paste(1, (0, 0), own)
    return ndimage.maximum_filter(np.asarray(img, dtype=bool), size=2 * grow_px + 1)


def gap_mask(dem_raw: np.ndarray, dsm_raw: np.ndarray | None, px_m: float, nodata: float) -> np.ndarray:
    """Díry zdroje ve výřezu (i ve vodě): povrch po blocích, terén jen v pruzích; bez povrchu terén po blocích."""
    from app.pipeline.elevation_raster import empty_blocks

    block = max(1, int(round(BLOCK_M / px_m)))
    no_terrain = dem_raw <= nodata / 2
    if dsm_raw is None:
        return empty_blocks(~no_terrain, block)
    return empty_blocks(dsm_raw > nodata / 2, block) | band_mask(no_terrain, max(1, int(round(BAND_MIN_M / px_m))))


def report_gaps(work_dir: Path, *, expected_share: float | None = None, log=None) -> float:
    """Zapíše do logu jobu díry výšek mimo vodu; vrátí jejich podíl výřezu.

    Nad ``MIN_SHARE`` je to varování do souhrnu jobu (⚠). ``expected_share`` = podíl výřezu s výškami ze sondy při
    založení jobu: díra, o které zadavatel už ví (hranice země), je jen řádek logu."""
    from app.pipeline.dem_prep import DEM_DIR_NAME
    from app.pipeline.elevation_raster import NODATA, _read
    from app.pipeline.gdal_cli_raster import read_float32_geotiff
    from app.pipeline.job_progress import log_issue

    dem_dir = Path(work_dir) / DEM_DIR_NAME
    dem_path, dsm_path = dem_dir / "dem_raw.tif", dem_dir / "dsm_raw.tif"
    if not dem_path.is_file():
        return 0.0
    _arr, gt, _nd = read_float32_geotiff(dem_path)
    dem = _read(dem_path)
    dsm = _read(dsm_path) if dsm_path.is_file() else None
    if dsm is not None and dsm.shape != dem.shape:
        dsm = None
    px_m = abs(float(gt[1])) or 1.0
    gaps = gap_mask(dem, dsm, px_m, NODATA)
    if gaps.mean() < MIN_SHARE:
        return float(gaps.mean())
    gaps &= ~_water_mask(Path(work_dir), gaps.shape, gt, max(1, int(round(BLOCK_M / px_m))))
    share = float(gaps.mean())
    if share < MIN_SHARE:
        return share
    text = (f"Výškové modely: {share * 100:.0f} % výřezu ({gaps.sum() * px_m * px_m / 10_000:.1f} ha mimo vodu) nemá výšková "
            "data zdroje – vrstevnice tam chybí nebo jsou dopočítané z okolí a porost není podle výšky")
    known = expected_share is not None and share - (1.0 - float(expected_share)) < MIN_SHARE
    if not known:
        log_issue(log, text)
    elif log:
        log(text)
    return share
