"""Stínování terénu (DTM) a povrchu (DSM) z rastrů jobu jako PNG šablony mimo Česko.

V Česku se hillshade DMR 5G a náhled DMP OK stahují z WMS ČÚZK (``reference_layers``). V zahraničí ty služby nejsou,
ale job má vlastní výšky z rastru země: ``work/dem/dem_filled.tif`` (terén) a ``work/dem/dsm_filled.tif`` (povrch,
obdoba DMP OK). Z nich se spočte šedé stínování (azimut a výška slunce jako u WMS ČÚZK) a přibalí se do
``references/`` jako ostatní PNG podklady. Do kresby nevstupuje.

Vlastní výšky zadavatele (``app.user_sources``) jemnější než mřížka mapy (1 m) se stínují přímo ze zdrojových souborů
v jejich rozlišení a se světlem z více směrů (Petr 2026-12-23: drobné tvary, které kresba na 1 m nezachytí, dokreslí mapař
podle reliéfu). Polovinu výšek ze zdroje země se to netýká.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from app.pipeline.georef import PgwGeoref
from app.pipeline.gdal_cli_raster import read_float32_geotiff

# (klíč v built_refs, zdrojový rastr ve work/dem, výstupní PNG, popisek šablony v OOM, průhlednost)
TERRAIN_SHADES: tuple[tuple[str, str, str, str, float], ...] = (
    ("hillshade_dtm", "dem_filled.tif", "hillshade_dtm.png", "Hillshade DTM", 0.55),
    ("hillshade_dsm", "dsm_filled.tif", "hillshade_dsm.png", "Hillshade DSM", 0.65),
)
AZIMUTH_DEG = 315.0
ALTITUDE_DEG = 45.0
# Jemnější než 1 m/px šablona nepotřebuje (NL AHN má 0,5 m); strop strany PNG jako u výšky vegetace.
MIN_PIXEL_M = 1.0
MAX_PX = 8192
# Vlastní data v plném rozlišení: půl světla z 315° jako jinde, půl ze čtyř směrů vážených orientací svahu (jako
# ``gdaldem -multidirectional``). Strmé svahy odvrácené od slunce nezčernají; jen čtyři směry jsou moc šedé (Ballenberg). Počítá se po pásech řádků kvůli paměti.
MULTI_AZIMUTHS_DEG = (225.0, 270.0, 315.0, 360.0)
FINE_BLOCK_ROWS = 1024


def _downsample_mean(arr: np.ndarray, factor: int) -> np.ndarray:
    """Zmenšení průměrem bloku (NaN se nepočítá); okraj doplněný NaN."""
    if factor <= 1:
        return arr
    rows = math.ceil(arr.shape[0] / factor) * factor
    cols = math.ceil(arr.shape[1] / factor) * factor
    padded = np.full((rows, cols), np.nan, dtype=np.float32)
    padded[: arr.shape[0], : arr.shape[1]] = arr
    blocks = padded.reshape(rows // factor, factor, cols // factor, factor)
    with np.errstate(all="ignore"):
        return np.nanmean(blocks, axis=(1, 3)).astype(np.float32)


def hillshade(
    elev: np.ndarray, pixel_x: float, pixel_y: float, *, azimuth: float = AZIMUTH_DEG, altitude: float = ALTITUDE_DEG
) -> np.ndarray:
    """Stínování 0–255 (uint8) a maska platných buněk (Lambert jako ``gdaldem hillshade``, sever nahoře)."""
    z = np.asarray(elev, dtype=np.float32)
    valid = np.isfinite(z)
    if not valid.any():
        return np.zeros(z.shape, dtype=np.uint8), valid
    filled = np.where(valid, z, np.nanmean(z[valid])).astype(np.float32)
    dz_south, dz_east = np.gradient(filled, abs(pixel_y), abs(pixel_x))
    dz_north = -dz_south  # řádky rastru jdou k jihu
    # normála povrchu (−dz/dx, −dz/dy, 1) · směr ke slunci (azimut po směru hodin od severu)
    az, alt = math.radians(azimuth), math.radians(altitude)
    sun_e, sun_n, sun_z = math.sin(az) * math.cos(alt), math.cos(az) * math.cos(alt), math.sin(alt)
    shade = (sun_z - dz_east * sun_e - dz_north * sun_n) / np.sqrt(1.0 + dz_east**2 + dz_north**2)
    out = np.clip(shade * 255.0, 0, 255).round().astype(np.uint8)
    return out, valid


def multidirectional_hillshade(elev: np.ndarray, pixel_x: float, pixel_y: float) -> np.ndarray:
    """Stínování 0–255: průměr světla z 315° a čtyř směrů s vahou sin² úhlu k orientaci svahu (rovina jako jeden směr)."""
    dz_south, dz_east = np.gradient(elev, abs(pixel_y), abs(pixel_x))
    dz_north = -dz_south
    slope2 = dz_east**2 + dz_north**2
    alt = math.radians(ALTITUDE_DEG)
    total = np.zeros(elev.shape, dtype=np.float32)
    main = total
    for azimuth in MULTI_AZIMUTHS_DEG:
        az = math.radians(azimuth)
        toward = dz_east * math.sin(az) + dz_north * math.cos(az)  # stoupání ke slunci
        # součet vah čtyř směrů po 45° je vždy 2; rovina nemá orientaci → všechny směry stejně (0,5)
        weight = np.where(slope2 > 0, 1.0 - toward**2 / np.maximum(slope2, 1e-12), 0.5)
        light = np.maximum(math.sin(alt) - toward * math.cos(alt), 0.0)
        total += weight * light
        if azimuth == AZIMUTH_DEG:
            main = light
    shade = (total / 2.0 + main) / 2.0 / np.sqrt(1.0 + slope2)
    return np.clip(shade * 255.0, 0, 255).round().astype(np.uint8)


def _save_png(gray: np.ndarray, valid: np.ndarray, gt, px: float, py: float, out_png: Path, *, optimize: bool, log=None) -> Path:
    from PIL import Image

    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if valid.all():
        Image.fromarray(gray, "L").save(out_png, optimize=optimize)
    else:
        alpha = np.where(valid, 255, 0).astype(np.uint8)
        Image.fromarray(np.dstack([gray, alpha]), "LA").save(out_png, optimize=optimize)
    PgwGeoref(
        pixel_x=px, rot_row=0.0, rot_col=0.0, pixel_y=py, origin_x=gt[0] + px / 2, origin_y=gt[3] + py / 2
    ).write(out_png.with_suffix(".pgw"))
    if log:
        log(f"Stínování: {out_png.name} {gray.shape[1]}×{gray.shape[0]} px ({abs(px):g} m/px)")
    return out_png


def user_height_sources(dem_dir: Path) -> dict[str, Path]:
    """Mozaiky výšek nahraných zadavatelem (``dtm``, ``dsm``) z ``elevation_source.json``; jiné zdroje nic."""
    from app.pipeline.elevation_raster import USER_UPLOAD

    try:
        meta = json.loads((Path(dem_dir) / "elevation_source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    source = str(meta.get("source") or "")
    if source.split("+")[0] != USER_UPLOAD:
        return {}
    out = {kind: Path(meta[kind]) for kind in ("dtm", "dsm") if meta.get(kind)}
    if "+" in source:  # druhou polovinu dodal zdroj země: vlastní je jen ``user_<druh>.vrt``
        out = {kind: path for kind, path in out.items() if path.name == f"user_{kind}.vrt"}
    return {kind: path for kind, path in out.items() if path.is_file()}


def write_fine_shade_png(src: Path, grid_tif: Path, out_png: Path, *, log=None) -> Path | None:
    """Stínování vlastních výšek ``src`` v jejich rozlišení v rozsahu ``grid_tif``; None, když nejsou jemnější než 1 m."""
    from app.pipeline.elevation_raster import _fill, _warp_to_grid
    from app.pipeline.gdal_cli_raster import _gdalinfo_json

    if not Path(grid_tif).is_file():
        return None
    pixel = abs(float(_gdalinfo_json(src)["geoTransform"][1]))
    grid = _gdalinfo_json(grid_tif)
    gt, (cols, rows) = grid["geoTransform"], grid["size"]
    width, height = cols * abs(gt[1]), rows * abs(gt[5])
    # Celý počet buněk na metr: hrany výřezu jsou na celých metrech a šablona se nenatáhne.
    per_m = min(math.ceil(1.0 / pixel - 1e-6), math.floor(MAX_PX / max(width, height)))
    if pixel > 0.95 * MIN_PIXEL_M or per_m < 2:
        return None
    res = 1.0 / per_m
    bounds = (gt[0], gt[3] - height, gt[0] + width, gt[3])
    tmp = Path(grid_tif).parent / "shade"
    raw = _warp_to_grid(src, tmp / f"{out_png.stem}.tif", bounds, res, resampling="bilinear", log=log)
    arr, fine_gt, nodata = read_float32_geotiff(raw, log=log)
    valid = np.isfinite(arr) if nodata is None else np.isfinite(arr) & (arr != np.float32(nodata))
    if not valid.any():
        return None
    if not valid.all():  # díry (budovy, voda) doplnit jako v terénu mapy, zbytek zůstane průhledný
        arr, fine_gt, nodata = read_float32_geotiff(_fill(raw, raw.with_name(f"{raw.stem}_filled.tif"), log=log), log=log)
        valid = np.isfinite(arr) & (arr != np.float32(nodata if nodata is not None else np.nan))
        arr = np.where(valid, arr, arr[valid].mean()).astype(np.float32)
    px, py = fine_gt[1], fine_gt[5]
    gray = np.empty(arr.shape, dtype=np.uint8)
    for r0 in range(0, arr.shape[0], FINE_BLOCK_ROWS):
        r1 = min(r0 + FINE_BLOCK_ROWS, arr.shape[0])
        a, b = max(r0 - 1, 0), min(r1 + 1, arr.shape[0])
        gray[r0:r1] = multidirectional_hillshade(arr[a:b], px, py)[r0 - a : r1 - a]
    return _save_png(gray, valid, fine_gt, px, py, out_png, optimize=False, log=log)


def write_shade_png(src_tif: Path, out_png: Path, *, log=None) -> Path | None:
    """PNG (šedá, mimo data průhledná) + ``.pgw`` ze zdrojového GeoTIFF; None, když rastr chybí nebo je prázdný."""
    src_tif = Path(src_tif)
    if not src_tif.is_file():
        return None
    arr, gt, nodata = read_float32_geotiff(src_tif, log=log)
    if nodata is not None:
        arr = np.where(arr == np.float32(nodata), np.nan, arr)
    if gt[2] or gt[4]:
        raise RuntimeError("rastr s rotací nepodporováno")
    factor = max(1, math.ceil(MIN_PIXEL_M / max(abs(gt[1]), 1e-9) - 1e-6), math.ceil(max(arr.shape) / MAX_PX))
    arr = _downsample_mean(arr, factor)
    px, py = gt[1] * factor, gt[5] * factor
    gray, valid = hillshade(arr, px, py)
    if not valid.any():
        return None
    return _save_png(gray, valid, gt, px, py, out_png, optimize=True, log=log)


def write_terrain_shades(dem_dir: Path, out_dir: Path, *, log=None) -> dict[str, Path]:
    """``{klíč: png}`` stínování terénu a povrchu, které se podařilo spočítat (chyba jedné vrstvy jen do logu)."""
    from app.pipeline.job_progress import log_issue

    built: dict[str, Path] = {}
    own = user_height_sources(dem_dir)
    for key, src, png_name, _label, _opacity in TERRAIN_SHADES:
        kind = key.rsplit("_", 1)[-1]
        if kind in own:
            try:
                png = write_fine_shade_png(own[kind], Path(dem_dir) / src, Path(out_dir) / png_name, log=log)
            except Exception as exc:  # zůstane stínování z mřížky mapy
                png = None
                if log:
                    log(f"Stínování {png_name} v plném rozlišení nevyšlo ({exc}), kreslí se v 1 m")
            if png is not None:
                built[key] = png
                continue
        try:
            png = write_shade_png(Path(dem_dir) / src, Path(out_dir) / png_name, log=log)
        except Exception as exc:  # podklad nesmí shodit job
            log_issue(log, f"Stínování {png_name}: přeskočeno ({exc})")
            continue
        if png is not None:
            built[key] = png
    return built
