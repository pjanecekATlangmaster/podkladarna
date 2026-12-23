"""Vlastní výšková data zadavatele (Omapic mimo Česko, návrh evropa-data/uzivatelske-zdroje-navrh.md, Petr 2026-11-18).

Některé zdroje nesmíme stahovat a sdílet za sebe (licence vázaná na uživatele, placená data) nebo je nejde číst
po výřezech. Zadavatel si je stáhne sám a k jobu nahraje GeoTIFFy terénu (DTM) a povrchu (DSM) – každý jako jeden soubor
nebo několik sousedních dlaždic, jak je vydává portál. Použijí se jen pro jeho job. Výřez smí ležet i mimo země, které
Omapic nabízí (``countries.own_data_country``: kresba z OSM, souřadnice WGS 84 / UTM):

- soubor je nedůvěryhodný: kontroluje se hlavička TIFF, otevírá jen ovladač GTiff (žádné VRT ani ``/vsi*`` odkazy),
  bez síťového přístupu GDAL, v samostatném procesu s časovým a paměťovým limitem; dál se pracuje jen s čistou
  kopií oříznutou na výřez (``gdal_translate``), originál se hned maže;
- uložení jen ve složce jobu ``jobs/<id>/user_sources/{dtm,dsm}/`` (nikdy pod ``cache/``), job je vždy soukromý,
  nenabízí se k převzetí dat a nededuplikuje se s jiným jobem;
- po doběhnutí jobu (úspěch i chyba) se nahraná data i vše z nich odvozené v ``work/`` smaže (``cleanup_job``), nespuštěné
  nahrávky po ``STAGING_MAX_AGE_S`` (``prune_staging``);
- stačí i jen terén nebo jen povrch: v nabízené zemi druhou polovinu stáhne Omapic (posun výšek mezi nimi srovná
  ``elevation_raster._align_surface``), mimo ni stačí terén (vegetace z OSM);
- log jobu nese jen velikost, CRS a rozlišení – žádné názvy souborů ani metadata z TIFF tagů.

Vypínač ``USER_SOURCES`` (výchozí vypnuto); v Česku se nahrávání nenabízí ani nepřijímá.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

try:  # jen POSIX; import v potomkovi po fork() (preexec_fn) může uváznout na zámku importu
    import resource
except ImportError:  # pragma: no cover – Windows
    resource = None  # type: ignore[assignment]

from app import settings

logger = logging.getLogger("podkladarna")

KINDS = ("dtm", "dsm")
SOURCES_DIR_NAME = "user_sources"
STAGING_DIR_NAME = "user_uploads"
# Cloudflare (zdarma) propustí tělo požadavku do 100 MB → oba soubory dohromady pod tímto stropem.
MAX_TOTAL_MB = settings.USER_SOURCE_MAX_MB
MAX_FILES_PER_KIND = 40
MAX_SIDE_PX = 20_000
MAX_TOTAL_PX = 400_000_000  # součet dlaždic jednoho druhu
PIXEL_MIN_M = 0.1
PIXEL_MAX_M = 5.0
MIN_COVERAGE = 0.5  # podíl výřezu s platnými výškami, jako u národních zdrojů (pobřeží: moře výšky nemá)
CROP_BUFFER_M = 200.0
ELEV_MIN_M = -500.0
ELEV_MAX_M = 9000.0
CHECK_TIMEOUT_S = 60
CHECK_TOTAL_S = 80  # celá kontrola; Cloudflare ukončí požadavek po 100 s
MAX_PARALLEL_CHECKS = 2  # každá smí vzít až CHECK_MEMORY_BYTES
MIN_FREE_BYTES = 3 * 1024**3  # volno na disku před přijetím dat (nahrávka, čistá kopie a rezerva pro běžící joby)
# DSM musí být v průměru nad DTM (o koruny a střechy): níž = prohozené soubory, totéž číslo = dvakrát stejný soubor.
# Na holé ploše se obě sady liší jen o šum v centimetrech, ten projde.
SWAPPED_BELOW_M = -0.1
SAME_WITHIN_M = 0.0005
CHECK_MEMORY_BYTES = 2 * 1024**3
STAGING_MAX_AGE_S = 2 * 3600
_CHUNK = 1024 * 1024
# Hlavičky TIFF a BigTIFF (little / big endian).
_TIFF_MAGIC = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")


class UserSourceError(ValueError):
    """Nahraný soubor nelze použít; ``key`` je klíč hlášky ``api.user_sources.*``, ``params`` její proměnné."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


@dataclass
class RasterInfo:
    epsg: str
    pixel_m: float
    width: int
    height: int
    coverage: float
    size_mb: float
    files: int = 1
    mean_m: float | None = None

    def log_text(self) -> str:
        tiles = f"{self.files} dlaždic, " if self.files > 1 else ""
        return f"{tiles}{self.epsg}, {self.pixel_m:g} m, pokrytí výřezu {self.coverage:.0%}, {self.size_mb:.0f} MB"


_checks = threading.BoundedSemaphore(MAX_PARALLEL_CHECKS)


def enabled() -> bool:
    return settings.USER_SOURCES_ENABLED


def has_free_space() -> bool:
    """Je na disku s daty místo na nahrávku? Neznámé volné místo neblokuje."""
    from app import disk_space

    free = disk_space.free_bytes()
    return free is None or free >= MIN_FREE_BYTES


def active_job_of(client_ip: str | None, email: str | None) -> bool:
    """Má zadavatel (IP nebo e-mail) už čekající či běžící job s vlastními daty? Nahrávky čekají na disku, proto
    nejvýš jeden naráz."""
    from app import db

    return db.has_active_user_sources_job(client_ip, email)


def staging_root() -> Path:
    return settings.DATA_ROOT / STAGING_DIR_NAME


def job_sources_dir(job_dir: Path) -> Path:
    return Path(job_dir) / SOURCES_DIR_NAME


def new_staging_dir() -> Path:
    path = staging_root() / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=False)
    return path


def save_upload(src: BinaryIO, dest: Path, *, max_bytes: int) -> int:
    """Zkopíruje nahraný soubor do ``dest`` se stropem velikosti; vrací počet bajtů. Kontroluje hlavičku TIFF."""
    head = src.read(4)
    if head not in _TIFF_MAGIC:
        raise UserSourceError("api.user_sources.not_geotiff")
    written = len(head)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as out:
        out.write(head)
        while True:
            chunk = src.read(_CHUNK)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                out.close()
                dest.unlink(missing_ok=True)
                raise UserSourceError("api.user_sources.too_big", max=MAX_TOTAL_MB)
            out.write(chunk)
    return written


def _gdal_env() -> dict[str, str]:
    """Prostředí GDAL bez sítě a bez čtení okolních souborů (jen nahraný TIFF)."""
    from app.tool_env import gis_subprocess_env

    env = dict(gis_subprocess_env("gdalinfo"))
    env.update(
        {
            "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
            "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".none-allowed",
            "GDAL_HTTP_MAX_RETRY": "0",
            "GDAL_HTTP_TIMEOUT": "1",
            "CPL_GS_CREDENTIALS_FILE": "",
            "GDAL_PAM_ENABLED": "NO",
            "GTIFF_REPORT_COMPD_CS": "YES",
            "GDAL_CACHEMAX": "256",
        }
    )
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        env.pop(key, None)
    env["NO_PROXY"] = env["no_proxy"] = "*"
    return env


def _limit_resources() -> None:  # pragma: no cover – běží v potomkovi
    try:
        if resource is not None:
            resource.setrlimit(resource.RLIMIT_AS, (CHECK_MEMORY_BYTES, CHECK_MEMORY_BYTES))
        os.nice(10)
    except Exception:
        pass


def _run_gdal(cmd: list[str], *, deadline: float | None = None) -> subprocess.CompletedProcess:
    """GDAL nástroj nad nedůvěryhodným souborem: vlastní proces, limit času a paměti, bez sítě."""
    timeout = float(CHECK_TIMEOUT_S)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise UserSourceError("api.user_sources.too_slow")
    kwargs: dict[str, Any] = {}
    if os.name == "posix":
        kwargs["preexec_fn"] = _limit_resources
    try:
        result = subprocess.run(
            cmd,
            check=False,
            text=True,
            capture_output=True,
            env=_gdal_env(),
            timeout=timeout,
            **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        raise UserSourceError("api.user_sources.too_slow") from exc
    if result.returncode != 0:
        raise UserSourceError("api.user_sources.unreadable")
    return result


def _gdal_tool(name: str) -> str:
    from app.pipeline.elevation_raster import _gdal_tool as tool

    return tool(name)


def _crs_check(wkt: str) -> str:
    """Projektovaný CRS v metrech → ``EPSG:xxxx`` (nebo „vlastní CRS“); jinak chyba."""
    from pyproj import CRS

    if not wkt.strip():
        raise UserSourceError("api.user_sources.no_crs")
    try:
        crs = CRS.from_wkt(wkt)
    except Exception as exc:  # noqa: BLE001 – nečitelný CRS = nepoužitelný soubor
        raise UserSourceError("api.user_sources.no_crs") from exc
    horizontal = crs.sub_crs_list[0] if crs.is_compound and crs.sub_crs_list else crs
    if not horizontal.is_projected:
        raise UserSourceError("api.user_sources.not_projected")
    units = {(ax.unit_name or "").lower() for ax in horizontal.axis_info[:2]}
    if not units or not units <= {"metre", "meter", "m"}:
        raise UserSourceError("api.user_sources.not_projected")
    epsg = horizontal.to_epsg(min_confidence=70)
    return f"EPSG:{epsg}" if epsg else "vlastní CRS"


def parse_user_epsg(raw: str | None) -> int | None:
    """Kód EPSG z formuláře pro soubory bez CRS (``2326``, ``EPSG:2326``); prázdné = None, nesmysl = chyba."""
    text = str(raw or "").strip().upper().removeprefix("EPSG:").strip()
    if not text:
        return None
    if not text.isdigit() or not 1024 <= int(text) <= 999_999:
        raise UserSourceError("api.user_sources.bad_epsg")
    return int(text)


def _wkt_of_epsg(epsg: int) -> str:
    from pyproj import CRS

    try:
        return CRS.from_epsg(epsg).to_wkt()
    except Exception as exc:  # noqa: BLE001 – neznámý kód
        raise UserSourceError("api.user_sources.bad_epsg") from exc


def bbox_in_crs(bbox_wgs84, wkt: str) -> tuple[float, float, float, float]:
    from pyproj import CRS, Transformer

    tr = Transformer.from_crs(CRS.from_epsg(4326), CRS.from_wkt(wkt), always_xy=True)
    return tuple(tr.transform_bounds(*bbox_wgs84, densify_pts=21))  # type: ignore[return-value]


def coverage_share(rasters, area_bounds) -> float:
    """Podíl plochy výřezu pod sjednocením obdélníků ``rasters`` (sousední dlaždice se smí překrývat)."""
    from shapely.geometry import box
    from shapely.ops import unary_union

    area = box(*area_bounds)
    if area.area <= 0:
        return 0.0
    return unary_union([box(*r) for r in rasters]).intersection(area).area / area.area


@dataclass
class _Tile:
    path: Path
    wkt: str
    crs_missing: bool
    epsg: str
    pixel: float
    size: tuple[int, int]
    bounds: tuple[float, float, float, float]
    nodata: Any


def inspect(path: Path, *, epsg: int | None = None, deadline: float | None = None) -> _Tile:
    """Kontrola jednoho nahraného TIFFu podle hlavičky (jen ovladač GTiff, nečte rastr). ``UserSourceError`` při chybě."""
    res = _run_gdal([_gdal_tool("gdalinfo"), "-json", "-if", "GTiff", "-nofl", "-nogcp", str(path)], deadline=deadline)
    try:
        info = json.loads(res.stdout)
    except ValueError as exc:
        raise UserSourceError("api.user_sources.unreadable") from exc
    if str(info.get("driverShortName") or "") != "GTiff":
        raise UserSourceError("api.user_sources.not_geotiff")
    files = [Path(f).name for f in (info.get("files") or [])]
    if files and files != [path.name]:
        raise UserSourceError("api.user_sources.not_geotiff")
    width, height = (int(v) for v in (info.get("size") or [0, 0]))
    if width <= 0 or height <= 0 or max(width, height) > MAX_SIDE_PX:
        raise UserSourceError("api.user_sources.dimensions", max=MAX_SIDE_PX)
    bands = info.get("bands") or []
    if not bands:
        raise UserSourceError("api.user_sources.unreadable")
    if len(bands) > 2 or str(bands[0].get("type") or "") in ("Byte", "UInt8", "Int8"):
        raise UserSourceError("api.user_sources.picture")  # obarvený náhled nebo stínovaný reliéf
    gt = info.get("geoTransform") or []
    if len(gt) != 6 or abs(float(gt[2])) > 1e-9 or abs(float(gt[4])) > 1e-9:
        raise UserSourceError("api.user_sources.rotated")
    wkt = str((info.get("coordinateSystem") or {}).get("wkt") or "")
    crs_missing = not wkt.strip()
    if crs_missing and epsg is not None:
        wkt = _wkt_of_epsg(epsg)
    label = _crs_check(wkt)
    pixel = abs(float(gt[1]))
    if not (PIXEL_MIN_M <= pixel <= PIXEL_MAX_M) or not (PIXEL_MIN_M <= abs(float(gt[5])) <= PIXEL_MAX_M):
        raise UserSourceError("api.user_sources.resolution", min=PIXEL_MIN_M, max=PIXEL_MAX_M)
    x0, y0 = float(gt[0]), float(gt[3])
    x1, y1 = x0 + width * float(gt[1]), y0 + height * float(gt[5])
    bounds = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    return _Tile(path, wkt, crs_missing, label, pixel, (width, height), bounds, bands[0].get("noDataValue"))


def clean_copy(tile: _Tile, dest: Path, area, *, deadline: float | None = None) -> bool:
    """Čistá kopie: první pásmo, Float32, oříznuté na výřez s přesahem; originál se smaže. Dlaždice mimo → False.

    Okno se ořízne i rozsahem rastru: mimo něj by ``gdal_translate`` bez NoData zapsal výšku 0 m.
    """
    b = CROP_BUFFER_M
    x0, y0 = max(area[0] - b, tile.bounds[0]), max(area[1] - b, tile.bounds[1])
    x1, y1 = min(area[2] + b, tile.bounds[2]), min(area[3] + b, tile.bounds[3])
    try:
        if x1 - x0 < tile.pixel or y1 - y0 < tile.pixel:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = [_gdal_tool("gdal_translate"), "-q", "-if", "GTiff", "-of", "GTiff", "-b", "1", "-ot", "Float32", "-nogcp"]
        if tile.crs_missing:
            cmd += ["-a_srs", tile.wkt]
        cmd += ["-projwin", *(f"{v:.3f}" for v in (x0, y1, x1, y0))]
        cmd += ["-co", "COMPRESS=DEFLATE", "-co", "TILED=YES", "-co", "BIGTIFF=IF_SAFER", str(tile.path), str(dest)]
        _run_gdal(cmd, deadline=deadline)
    finally:
        tile.path.unlink(missing_ok=True)
    if not dest.is_file() or dest.stat().st_size < 200:
        raise UserSourceError("api.user_sources.unreadable")
    return True


def _stats(path: Path, *, deadline: float | None = None) -> tuple[float, float, float, float] | None:
    """(min, max, průměr, podíl platných pixelů 0–1) čisté kopie; None = samé NoData."""
    res = _run_gdal([_gdal_tool("gdalinfo"), "-json", "-stats", "-if", "GTiff", str(path)], deadline=deadline)
    try:
        meta = ((json.loads(res.stdout).get("bands") or [{}])[0].get("metadata") or {}).get("") or {}
        return (
            float(meta["STATISTICS_MINIMUM"]),
            float(meta["STATISTICS_MAXIMUM"]),
            float(meta["STATISTICS_MEAN"]),
            float(meta.get("STATISTICS_VALID_PERCENT", 100.0)) / 100.0,
        )
    except (KeyError, ValueError):
        return None


def _prepare_kind(staging: Path, kind: str, bbox_wgs84, epsg: int | None, deadline: float) -> RasterInfo:
    raws = sorted(staging.glob(f"{kind}_*.upload"))
    size_mb = sum(p.stat().st_size for p in raws) / 1e6
    tiles = [inspect(p, epsg=epsg, deadline=deadline) for p in raws]
    if not tiles:
        raise UserSourceError("api.user_sources.terrain_required")
    if sum(t.size[0] * t.size[1] for t in tiles) > MAX_TOTAL_PX:
        raise UserSourceError("api.user_sources.dimensions", max=MAX_SIDE_PX)
    # Mozaika (gdalbuildvrt) cizí systém nebo výrazně jiné rozlišení tiše vynechá nebo zhrubí.
    if len({t.epsg for t in tiles}) > 1 or max(t.pixel for t in tiles) > 1.01 * min(t.pixel for t in tiles):
        raise UserSourceError("api.user_sources.mixed_tiles")
    try:
        area = bbox_in_crs(bbox_wgs84, tiles[0].wkt)
    except Exception as exc:  # noqa: BLE001
        raise UserSourceError("api.user_sources.no_crs") from exc
    used: list[tuple[_Tile, Path]] = []
    for i, tile in enumerate(tiles):
        dest = staging / kind / f"{kind}_{i:02d}.tif"
        if clean_copy(tile, dest, area, deadline=deadline):
            used.append((tile, dest))
    weight = valid = total = 0.0  # váha dlaždice = její plocha v oříznutém okně
    for tile, dest in used:
        st = _stats(dest, deadline=deadline)
        px = _overlap(tile.bounds, area, CROP_BUFFER_M)
        total += px
        if st is None:
            continue
        lo, hi, mean, share = st
        if lo < ELEV_MIN_M or hi > ELEV_MAX_M:
            raise UserSourceError("api.user_sources.values")
        valid += px * share
        weight += px * share * mean
    covered = coverage_share([t.bounds for t, _ in used], area) if used else 0.0
    share = covered * (valid / total if total > 0 else 0.0)
    if share < MIN_COVERAGE:
        raise UserSourceError("api.user_sources.coverage", share=round(share * 100), min=round(MIN_COVERAGE * 100))
    first = tiles[0]
    return RasterInfo(
        first.epsg, first.pixel, first.size[0], first.size[1], share, size_mb, len(used), weight / valid if valid else None
    )


def _overlap(bounds, area, buffer: float) -> float:
    w = min(bounds[2], area[2] + buffer) - max(bounds[0], area[0] - buffer)
    h = min(bounds[3], area[3] + buffer) - max(bounds[1], area[1] - buffer)
    return max(w, 0.0) * max(h, 0.0)


def prepare(staging: Path, bbox_wgs84, *, epsg: int | None = None) -> dict[str, RasterInfo]:
    """Kontrola a čisté kopie nahraných souborů ``staging/<kind>_<n>.upload`` → ``staging/<kind>/*.tif``."""
    if not _checks.acquire(timeout=20):
        raise UserSourceError("api.user_sources.busy")
    try:
        deadline = time.monotonic() + CHECK_TOTAL_S
        out: dict[str, RasterInfo] = {}
        for kind in KINDS:
            if not any(staging.glob(f"{kind}_*.upload")):
                continue  # druhou polovinu dodá zdroj země, bez povrchu se vegetace kreslí z OSM
            try:
                out[kind] = _prepare_kind(staging, kind, bbox_wgs84, epsg, deadline)
            except UserSourceError as exc:
                exc.params.setdefault("kind", kind.upper())
                raise
        if len(out) < 2:
            return out
        dtm, dsm = out["dtm"].mean_m, out["dsm"].mean_m
        # Průměry jen srovnatelné: obě sady kryjí výřez skoro stejně (jinak by rozhodl jiný kus terénu).
        if dtm is not None and dsm is not None and abs(out["dtm"].coverage - out["dsm"].coverage) < 0.02:
            if dsm - dtm < SWAPPED_BELOW_M or abs(dsm - dtm) < SAME_WITHIN_M:
                raise UserSourceError("api.user_sources.swapped", kind="DSM")
        return out
    finally:
        _checks.release()


def attach(staging: Path, job_dir: Path) -> Path:
    """Přesune připravená data do složky jobu."""
    dest = job_sources_dir(job_dir)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    for kind in KINDS:
        src = staging / kind
        if src.is_dir():
            shutil.move(str(src), str(dest / kind))
    shutil.rmtree(staging, ignore_errors=True)
    return dest


def discard(staging: Path | None) -> None:
    if staging is not None:
        shutil.rmtree(staging, ignore_errors=True)


def cleanup_job(job_dir: Path) -> bool:
    """Smaže nahraná data jobu i vše z nich odvozené ve ``work/`` (rastry terénu a porostu); vrací True, pokud něco smazal.

    Zůstane jen výstup zadavatele (ZIP, náhled) do konce platnosti soukromého odkazu a souhrny (``disk_space.WORK_KEEP``).
    """
    from app.disk_space import trim_job_work

    src = job_sources_dir(job_dir)
    if not src.exists():
        return False
    trim_job_work(Path(job_dir))
    shutil.rmtree(src, ignore_errors=True)
    return True


def prune_staging(*, now: float | None = None) -> int:
    """Nespuštěné nahrávky starší než ``STAGING_MAX_AGE_S`` pryč (start a denní úklid)."""
    root = staging_root()
    if not root.is_dir():
        return 0
    now = time.time() if now is None else now
    removed = 0
    for path in root.iterdir():
        try:
            if now - path.stat().st_mtime > STAGING_MAX_AGE_S:
                shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def prune_finished_jobs() -> int:
    """Pojistka: nahraná data jobů, které už neběží ani nečekají (pád workeru, smazaný job), pryč."""
    from app import db

    root = settings.JOBS_DIR
    if not root.is_dir():
        return 0
    removed = 0
    for src in root.glob(f"*/{SOURCES_DIR_NAME}"):
        job_dir = src.parent
        try:
            status = db.get_job(job_dir.name).get("status")
        except KeyError:
            status = None
        if status in ("running", "queued", "pending"):
            continue
        if cleanup_job(job_dir):
            removed += 1
    return removed
