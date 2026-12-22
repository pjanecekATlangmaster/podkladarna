"""Výšky terénu pro výřez přes API (externí klient Stavitel, 4.57.0, Petr 2026-12-21).

Stavitel potřebuje ke každé mapě (i k vlastnímu ``.omap`` uživatele) jen terén, ne celý job. Tato služba vezme
stejné zdroje výšek jako zahraniční build (``elevation_raster.PROVIDERS`` podle ``elevation`` země
v ``configs/countries.yaml``) a vrátí GeoTIFF terénu přesně na mřížce obálky v CRS klienta:

- ``GET /api/dtm/coverage?bbox=W,S,E,N`` – bez stahování: zda a z jakého zdroje výšky jsou;
- ``GET /api/dtm?bbox=minx,miny,maxx,maxy&crs=EPSG:xxxx&res=5`` – rastr (float32, NoData −9999, řádek 0 = maxy,
  šířka = round((maxx − minx) / res)), výšky v národním výškovém systému. Dokud se počítá, ``202`` + ``Retry-After``.

Výpočet běží v samostatném procesu ``python -m app.dtm_api <složka>`` s ``PODKLADARNA_JOB_CRS`` = CRS klienta
(zdroje i ``_warp_to_grid`` počítají v souřadnicích jobu z ``crs_5514``, proces webu je v S-JTSK), souběžně
s jobem a nejvýš ``DTM_API_CONCURRENCY`` naráz. Výsledek se drží v ``DATA_ROOT/cache/dtm_api/<klíč>/`` podle
(zdroj, CRS, obálka, res). Česko služba nedává (``reason: country``, klient bere DMR 5G přímo z ČÚZK), takže
český build ani dotazy pro Česko se nemění. Zdroje s omezenou licencí (``license.class`` jiná než ``public``
v ``configs/data_sources.yaml``, např. ITACyL jen nekomerčně) se nevydávají (``reason: disabled``),
pokud záznam nemá ``dtm_api: true`` (API dává jen terén, takže stačí otevřená licence terénu: Santa Catarina).
Popis kontraktu: DEV.md „API pro externí klienty“, testy ``tests/test_api_contract.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from app import settings

logger = logging.getLogger(__name__)

NODATA = -9999.0
RES_MIN_M = 1.0
RES_MAX_M = 10.0
# Mezera kolem obálky pro zdroj (bilineární převzorkování na okraji, posun mezi CRS řeší ``_bounds_in`` zdroje).
SOURCE_BUFFER_M = 30.0
# Díry v terénu (budovy, voda) se zalijí jako u jobu: ``FILL_MAX_DISTANCE_PX`` po 1 m = 250 m.
FILL_MAX_M = 250.0
VALID_MIN_SHARE = 0.05  # méně platných buněk = výřez mimo data zdroje (404 ``none``)
RESULT_NAME = "dtm.tif"
META_NAME = "meta.json"
ERROR_NAME = "error.json"
REQUEST_NAME = "request.json"

# Nativní rozlišení a výškový systém zdrojů (komentáře ``elevation`` v countries.yaml, registr zdrojů).
SOURCE_INFO: dict[str, tuple[float, str | None]] = {
    "sk_ugkk_local": (1.0, "Bpv (Baltic after adjustment)"),
    "sk_ugkk": (1.0, "Bpv (Baltic after adjustment)"),
    "nl_ahn": (0.5, "NAP"),
    "ch_swisstopo": (0.5, "LN02"),
    "at_bev": (1.0, "GHA (Adria)"),
    "pl_gugik": (1.0, "PL-EVRF2007-NH"),
    "gb_ea": (1.0, "ODN (Newlyn)"),
    "gb_sct": (1.0, "ODN (Newlyn)"),
    "gb_wls": (1.0, "ODN (Newlyn)"),
    "fr_lidarhd": (0.5, "NGF-IGN69"),
    "ee_maaamet": (1.0, "EH2000"),
    "it_trentino": (0.5, None),
    "be_dhmv": (1.0, "TAW"),
    "fi_mml": (2.0, "N2000"),
    "lu_act": (0.5, None),
    "dk_dhm": (1.0, "DVR90"),
    "no_hoyde": (1.0, "NN2000"),
    "pt_dgt": (0.5, "Cascais"),
    "si_arso": (1.0, "SVS2010"),
    "si_clss": (1.0, "SVS2010"),
    "us_3dep": (1.0, "NAVD88"),
    "nz_linz": (1.0, "NZVD2016"),
    "ca_hrdem": (1.0, "CGVD2013"),
    "jp_hyogo": (0.5, "T.P. (Tokyo Peil)"),
    "jp_kanagawa": (1.0, "T.P. (Tokyo Peil)"),
    "jp_toyama": (1.0, "T.P. (Tokyo Peil)"),
    "br_sc": (1.0, "Imbituba"),
    "es_nav": (1.0, "REDNAP (Alicante)"),
    "es_pv": (1.0, "REDNAP (Alicante)"),
    "es_an": (1.0, "REDNAP (Alicante)"),
    "es_ct": (1.0, "REDNAP (Alicante)"),
    "es_vc": (1.0, "REDNAP (Alicante)"),
    "es_cl": (1.0, "REDNAP (Alicante)"),
}
DE_VERTICAL = "DHHN2016"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def max_km2() -> float:
    """Strop plochy obálky (Petr 2026-12-21: jako největší job, ``MAX_BBOX_AREA_KM2`` 25 km²)."""
    from app.pipeline.fetch_openzu import MAX_BBOX_AREA_KM2

    return _env_float("DTM_API_MAX_KM2", MAX_BBOX_AREA_KM2)


def max_px() -> int:
    return int(_env_float("DTM_API_MAX_PX", 4000))


def concurrency() -> int:
    return max(1, int(_env_float("DTM_API_CONCURRENCY", 1)))


def queue_max() -> int:
    return max(1, int(_env_float("DTM_API_QUEUE_MAX", 10)))


def per_key_hour() -> int:
    """Nové výpočty (ne odpovědi z cache) za hodinu na klíč API."""
    return max(1, int(_env_float("DTM_API_MAX_PER_HOUR", 30)))


def timeout_s() -> float:
    return _env_float("DTM_API_TIMEOUT_MIN", 20) * 60


def cache_days() -> float:
    return _env_float("DTM_API_CACHE_DAYS", 30)


def cache_max_bytes() -> float:
    return _env_float("DTM_API_CACHE_MAX_GB", 2) * 1e9


def retry_after_s() -> int:
    return max(1, int(_env_float("DTM_API_RETRY_AFTER_S", 10)))


def enabled() -> bool:
    return os.environ.get("DTM_API", "1").strip().lower() not in ("0", "false", "no", "off")


def sources_off() -> frozenset[str]:
    """Ručně vypnuté zdroje (``DTM_API_SOURCES_OFF=dk_dhm,…``)."""
    raw = os.environ.get("DTM_API_SOURCES_OFF", "")
    return frozenset(s.strip() for s in raw.replace(";", ",").split(",") if s.strip())


def cache_root() -> Path:
    return Path(settings.DATA_ROOT) / "cache" / "dtm_api"


class DtmError(Exception):
    """Odpověď s chybou: HTTP status, ``reason`` a text."""

    def __init__(self, status: int, reason: str, detail: str = ""):
        super().__init__(detail or reason)
        self.status = status
        self.reason = reason
        self.detail = detail or reason

    def payload(self) -> dict[str, Any]:
        return {"available": False, "reason": self.reason, "detail": self.detail}


# --------------------------------------------------------------------------- zdroj podle výřezu


@lru_cache(maxsize=1)
def _licensed_sources() -> dict[str, bool]:
    """``provider_key`` → smí se terén vydat (``license.class: public`` nebo ``dtm_api: true``), jen zdroje výšek."""
    import yaml

    path = Path(settings.APP_ROOT) / "configs" / "data_sources.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    out: dict[str, bool] = {}
    for item in data.get("sources") or []:
        if not isinstance(item, dict) or not item.get("provider_key"):
            continue
        kinds = item.get("kinds") or []
        if "elevation" not in kinds and "point_cloud" not in kinds:
            continue
        out[str(item["provider_key"])] = (
            item.get("dtm_api") is True or (item.get("license") or {}).get("class") == "public"
        )
    return out


def source_licensed(source: str) -> bool:
    return _licensed_sources().get(source, False)


def _attribution(country, day: date) -> str:
    """Řádek atribuce výšek; ``[data year]`` / ``[data date]`` = den stažení dat (jako ``attribution_lines`` jobu)."""
    lines = [
        line.replace("[data year]", str(day.year)).replace("[data date]", day.isoformat())
        for line in getattr(country, "attribution", ()) or ()
    ]
    for line in lines:
        low = line.lower()
        if "elevation" in low or "dmr" in low or "dhm" in low or "lidar" in low:
            return line
    return lines[0] if lines else ""


@dataclass
class Coverage:
    country: Any
    source: str

    def payload(self, day: date | None = None) -> dict[str, Any]:
        """``day`` = den stažení dat pro atribuci (výchozí dnes)."""
        res, vertical = SOURCE_INFO.get(self.source, (1.0, None))
        if vertical is None and self.source.startswith("de_"):
            vertical = DE_VERTICAL
        return {
            "available": True,
            "country": self.country.code,
            "source": self.source,
            "resolution_m": res,
            "years": self.country.elevation_years or None,
            "vertical_datum": vertical,
            "attribution": _attribution(self.country, day or date.today()),
        }


def resolve(bbox_wgs84: tuple[float, float, float, float], area_km2: float | None = None) -> Coverage:
    """Země a zdroj výšek výřezu; jinak ``DtmError`` 404 s ``reason`` (``country``, ``none``, ``disabled``, ``too_large``)."""
    from app import countries
    from app.pipeline import elevation_raster

    if not enabled():
        raise DtmError(404, "disabled", "DTM API is disabled on this server")
    if area_km2 is not None and area_km2 > max_km2() + 1e-6:
        raise DtmError(413, "too_large", f"bbox area {area_km2:.1f} km² exceeds {max_km2():g} km²")
    every = [c for c in countries.load_countries().values() if c.status != "off"]
    if not every:
        raise DtmError(404, "country", "no country covers the bbox")
    best, share = max(((c, countries.bbox_share(bbox_wgs84, c)) for c in every), key=lambda cs: cs[1])
    if share < countries.MIN_SHARE:
        raise DtmError(404, "country", "bbox is outside the supported countries")
    if best.code == countries.DEFAULT_COUNTRY:
        # Česko: klient bere DMR 5G přímo z ČÚZK (české výšky jsou LAZ, ne rastr zdroje).
        raise DtmError(404, "country", "Czechia is not served here – use ČÚZK DMR 5G directly")
    source = best.elevation
    if not source or source == "none":
        raise DtmError(404, "none", f"no elevation source for {best.code}")
    if best.code not in countries.offered_codes():
        raise DtmError(404, "disabled", f"{best.code} is not enabled on this server")
    if source in sources_off() or not source_licensed(source):
        raise DtmError(404, "disabled", f"elevation source {source} is not available through the API")
    if source not in elevation_raster.PROVIDERS and not source.startswith("local:"):
        raise DtmError(404, "none", f"elevation source {source} is not available")
    limit = elevation_raster.TILE_LIMITS.get(source)
    if limit is not None:
        try:
            count, cap = limit(tuple(bbox_wgs84))
        except Exception:  # noqa: BLE001 – jen pojistka
            count, cap = 0, 1
        if count > cap:
            raise DtmError(413, "too_large", f"bbox needs {count} source tiles (limit {cap})")
    return Coverage(best, source)


def bbox_area_km2(bbox_wgs84: tuple[float, float, float, float]) -> float:
    from app.pipeline.fetch_openzu import bbox_area_km2 as _area

    return float(_area(*bbox_wgs84))


# --------------------------------------------------------------------------- požadavek na rastr


@dataclass(frozen=True)
class Grid:
    crs: str  # EPSG:xxxx
    minx: float
    miny: float
    maxx: float
    maxy: float
    res: float

    @property
    def width(self) -> int:
        return int(round((self.maxx - self.minx) / self.res))

    @property
    def height(self) -> int:
        return int(round((self.maxy - self.miny) / self.res))

    def key(self, source: str) -> str:
        raw = f"{source}|{self.crs}|{self.minx:.3f}|{self.miny:.3f}|{self.maxx:.3f}|{self.maxy:.3f}|{self.res:g}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def as_dict(self) -> dict[str, Any]:
        return {"crs": self.crs, "bbox": [self.minx, self.miny, self.maxx, self.maxy], "res": self.res}


def parse_grid(bbox: str, crs: str, res: str | float) -> Grid:
    """Ověří parametry ``GET /api/dtm``; chyba = ``DtmError`` 400 / 413."""
    parts = [p.strip() for p in (bbox or "").split(",")]
    try:
        minx, miny, maxx, maxy = (float(p) for p in parts)
        res_m = float(res)
    except ValueError as exc:
        raise DtmError(400, "bad_request", "bbox must be minx,miny,maxx,maxy and res a number") from exc
    if not all(math.isfinite(v) for v in (minx, miny, maxx, maxy, res_m)):
        raise DtmError(400, "bad_request", "bbox and res must be finite numbers")
    if minx >= maxx or miny >= maxy:
        raise DtmError(400, "bad_request", "bbox must have minx < maxx and miny < maxy")
    if not RES_MIN_M <= res_m <= RES_MAX_M:
        raise DtmError(400, "bad_request", f"res must be {RES_MIN_M:g}–{RES_MAX_M:g} m")
    label = (crs or "").strip().upper()
    if not (label.startswith("EPSG:") and label[5:].isdigit()):
        raise DtmError(400, "bad_request", "crs must be EPSG:<code>")
    try:
        from pyproj import CRS

        parsed = CRS.from_user_input(label)
    except Exception as exc:  # noqa: BLE001 – neznámý kód
        raise DtmError(400, "bad_request", f"unknown crs {label}") from exc
    unit = (parsed.axis_info[0].unit_name if parsed.axis_info else "") or ""
    if not parsed.is_projected or unit.lower() not in ("metre", "meter"):
        raise DtmError(400, "bad_request", "crs must be a projected CRS in metres")
    grid = Grid(label, minx, miny, maxx, maxy, res_m)
    if grid.width < 1 or grid.height < 1:
        raise DtmError(400, "bad_request", "bbox is smaller than one cell")
    if grid.width > max_px() or grid.height > max_px():
        raise DtmError(413, "too_large", f"grid {grid.width} × {grid.height} px exceeds {max_px()} px")
    return grid


def grid_area_km2(grid: Grid) -> float:
    """Plocha obálky v CRS klienta. Obálka mřížky ve WGS84 je kvůli stočení sítě větší (5 × 5 km i o 7 %)."""
    return (grid.maxx - grid.minx) * (grid.maxy - grid.miny) / 1e6


def grid_wgs84(grid: Grid) -> tuple[float, float, float, float]:
    """Obálka mřížky ve WGS84 (hrany, ne jen rohy)."""
    from pyproj import Transformer

    t = Transformer.from_crs(grid.crs, "EPSG:4326", always_xy=True)
    xs, ys = [], []
    for i in range(11):
        f = i / 10
        x = grid.minx + f * (grid.maxx - grid.minx)
        y = grid.miny + f * (grid.maxy - grid.miny)
        for px, py in ((x, grid.miny), (x, grid.maxy), (grid.minx, y), (grid.maxx, y)):
            lon, lat = t.transform(px, py)
            xs.append(lon)
            ys.append(lat)
    if not all(math.isfinite(v) for v in (*xs, *ys)):
        raise DtmError(400, "bad_request", f"bbox is outside the area of {grid.crs}")
    return min(xs), min(ys), max(xs), max(ys)


# --------------------------------------------------------------------------- stav výpočtů (proces webu)

_lock = threading.Lock()
_running: dict[str, subprocess.Popen | None] = {}
_queue: deque[str] = deque()
_starts: dict[str, deque[float]] = {}


def entry_dir(key: str) -> Path:
    return cache_root() / key


def _fresh(path: Path, max_age_s: float) -> bool:
    try:
        return time.time() - path.stat().st_mtime < max_age_s
    except OSError:
        return False


# Jak dlouho platí uložená chyba: výpadek zdroje krátce, mimo data den.
ERROR_TTL_S = {503: 120.0, 500: 600.0, 404: 86400.0}


def cached_result(key: str) -> tuple[Path, dict] | None:
    d = entry_dir(key)
    tif, meta = d / RESULT_NAME, d / META_NAME
    if tif.is_file() and meta.is_file() and _fresh(tif, cache_days() * 86400):
        try:
            info = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        try:
            os.utime(meta)  # naposledy použité (úklid nad stropem maže nejstarší)
        except OSError:
            pass
        return tif, info
    return None


def cached_error(key: str) -> DtmError | None:
    path = entry_dir(key) / ERROR_NAME
    if not path.is_file():
        return None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        status = int(info.get("status") or 500)
    except (OSError, ValueError):
        return None
    if not _fresh(path, ERROR_TTL_S.get(status, 600.0)):
        return None
    return DtmError(status, str(info.get("reason") or "error"), str(info.get("detail") or ""))


def is_pending(key: str) -> bool:
    with _lock:
        return key in _running or key in _queue


def _rate_ok(client: str) -> bool:
    now = time.monotonic()
    with _lock:
        times = _starts.setdefault(client or "", deque())
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= per_key_hour():
            return False
        times.append(now)
        return True


def submit(key: str, source: str, grid: Grid, client: str) -> None:
    """Zařadí výpočet (nebo nic, když už běží / čeká). Plná fronta 503 ``busy``, limit klíče 429 ``rate_limited``."""
    if is_pending(key):
        return
    with _lock:
        if len(_queue) >= queue_max():
            raise DtmError(503, "busy", "too many elevation requests in progress, try again later")
    if not _rate_ok(client):
        raise DtmError(429, "rate_limited", f"limit {per_key_hour()} new elevation requests per hour")
    d = entry_dir(key)
    d.mkdir(parents=True, exist_ok=True)
    (d / ERROR_NAME).unlink(missing_ok=True)
    (d / REQUEST_NAME).write_text(
        json.dumps({"source": source, **grid.as_dict()}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    with _lock:
        if key in _running or key in _queue:
            return
        _queue.append(key)
    _start_next()


def _start_next() -> None:
    started: list[str] = []
    with _lock:
        while _queue and len(_running) < concurrency():
            key = _queue.popleft()
            _running[key] = None
            started.append(key)
    for key in started:
        threading.Thread(target=_run, args=(key,), daemon=True, name="dtm-api").start()


def _child_env(crs: str) -> dict[str, str]:
    from app.pipeline.crs_5514 import JOB_CRS_ENV, KROVAK_LABEL

    env = os.environ.copy()
    env.pop(JOB_CRS_ENV, None)
    if crs != KROVAK_LABEL:
        env[JOB_CRS_ENV] = crs
    return env


def _cmd(d: Path) -> list[str]:
    """Výpočet neběží ve frontě jobů ani nečeká na běžící job (Petr 2026-12-21: Stavitel nesmí čekat půl hodiny);
    výchozí bez snížené priority, ``DTM_API_NICE`` > 0 ji sníží."""
    cmd = [sys.executable, "-m", "app.dtm_api", str(d)]
    nice = int(_env_float("DTM_API_NICE", 0))
    if nice > 0 and os.name != "nt" and shutil.which("nice"):
        cmd = ["nice", "-n", str(nice), *cmd]
    return cmd


def _write_error(d: Path, err: DtmError) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / ERROR_NAME).write_text(
        json.dumps({"status": err.status, "reason": err.reason, "detail": err.detail}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _kill(proc: subprocess.Popen) -> None:
    """Ukončí výpočet i s nástroji GDAL, které spustil (vlastní skupina procesů)."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    proc.wait()


def _run(key: str) -> None:
    d = entry_dir(key)
    proc: subprocess.Popen | None = None
    try:
        req = json.loads((d / REQUEST_NAME).read_text(encoding="utf-8"))
        kwargs: dict[str, Any] = {"cwd": str(settings.APP_ROOT), "env": _child_env(str(req["crs"]))}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(_cmd(d), **kwargs)
        with _lock:
            if key in _running:
                _running[key] = proc
        try:
            proc.wait(timeout=timeout_s())
        except subprocess.TimeoutExpired:
            _kill(proc)
            shutil.rmtree(d / "work", ignore_errors=True)
            _write_error(d, DtmError(503, "timeout", "elevation source did not finish in time"))
        if not (d / RESULT_NAME).is_file() and not (d / ERROR_NAME).is_file():
            _write_error(d, DtmError(500, "error", f"elevation process failed (exit {proc.returncode})"))
    except Exception as exc:  # noqa: BLE001 – vlákno nesmí spadnout
        logger.exception("DTM API %s", key)
        _write_error(d, DtmError(500, "error", str(exc)))
    finally:
        if proc is not None and proc.poll() is None:
            _kill(proc)
        with _lock:
            _running.pop(key, None)
        try:
            prune_cache(keep=key)
        except Exception:  # noqa: BLE001
            logger.exception("Úklid cache DTM API")
        _start_next()


def prune_cache(keep: str | None = None) -> None:
    """Smaže výsledky starší než ``DTM_API_CACHE_DAYS`` a nad ``DTM_API_CACHE_MAX_GB`` nejdéle nepoužité."""
    root = cache_root()
    if not root.is_dir():
        return
    with _lock:
        busy = set(_running) | set(_queue)
    entries = []
    for d in root.iterdir():
        if not d.is_dir() or d.name in busy or d.name == keep:
            continue
        files = [p for p in d.iterdir() if p.is_file()]
        if not files:
            if not any(d.iterdir()):
                d.rmdir()
            continue
        used = max(p.stat().st_mtime for p in files)
        size = sum(p.stat().st_size for p in d.rglob("*") if p.is_file())
        entries.append((used, size, d))
    now = time.time()
    keep_s = cache_days() * 86400
    total = 0
    for used, size, d in sorted(entries, reverse=True):
        if now - used > keep_s or total + size > cache_max_bytes():
            shutil.rmtree(d, ignore_errors=True)
            continue
        total += size


# --------------------------------------------------------------------------- výpočet (samostatný proces)


def _warp_exact(src: Path, dest: Path, grid: Grid, *, resampling: str, log=None) -> Path:
    """Rastr přesně na obálku (``-te``) s počtem buněk ``round(šířka / res)`` (``-ts``), float32, bez komprese."""
    from app.pipeline import elevation_raster as er
    from app.pipeline.crs_5514 import CRS_WKT
    from app.pipeline.prepare_lidar import run_cmd

    srs = dest.parent / "grid_crs.wkt"
    srs.write_text(CRS_WKT + "\n", encoding="utf-8")
    same = ["-s_srs", str(srs)] if er._is_krovak(src) and "Krovak" in CRS_WKT else []
    run_cmd(
        [
            er._gdal_tool("gdalwarp"), "-overwrite", *same, "-t_srs", str(srs),
            "-te", *(f"{v:.3f}" for v in (grid.minx, grid.miny, grid.maxx, grid.maxy)),
            "-ts", str(grid.width), str(grid.height),
            "-r", resampling, "-dstnodata", f"{NODATA:g}", "-ot", "Float32",
            str(src), str(dest),
        ],
        log=log,
    )
    if not dest.is_file():
        raise RuntimeError(f"gdalwarp nevytvořil {dest.name}")
    return dest


def _finish(filled: Path, dest: Path) -> Path:
    """Konečný GeoTIFF: jedno pásmo float32, NoData −9999, bez komprese a bez dlaždic (čte ho Pillow)."""
    from app.pipeline import elevation_raster as er
    from app.pipeline.prepare_lidar import run_cmd

    run_cmd(
        [er._gdal_tool("gdal_translate"), "-q", "-of", "GTiff", "-b", "1", "-ot", "Float32", "-a_nodata", f"{NODATA:g}",
         "-co", "COMPRESS=NONE", "-co", "TILED=NO", str(filled), str(dest)],
    )
    return dest


def _is_outage(exc: BaseException) -> bool:
    import socket
    import urllib.error

    if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout, urllib.error.URLError)):
        return True
    text = str(exc).lower()
    return any(s in text for s in ("timed out", "timeout", "503", "502", "504", "connection", "výpadek", "odstávk"))


def compute(d: Path) -> None:
    """Spočte ``dtm.tif`` + ``meta.json`` ve složce požadavku, při chybě ``error.json``."""
    from app.pipeline import elevation_raster as er

    req = json.loads((d / REQUEST_NAME).read_text(encoding="utf-8"))
    source = str(req["source"])
    grid = Grid(str(req["crs"]), *(float(v) for v in req["bbox"]), float(req["res"]))
    work = d / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    lines: list[str] = []

    def log(msg: Any) -> None:
        lines.append(str(msg))

    try:
        provider = er.resolve_provider(source, log=log)
        buf = max(SOURCE_BUFFER_M, 3 * grid.res)
        bounds = (grid.minx - buf, grid.miny - buf, grid.maxx + buf, grid.maxy + buf)
        (work / "src").mkdir()
        src = provider(bounds, work / "src", log)
        if any("zůstanou elipsoidické" in line for line in lines):
            # Job by pokračoval s varováním; tady by se výšky o ~45 m jinde vydávaly z cache 30 dní.
            raise DtmError(503, "source_unavailable", "geoid grid is not available, try again later")
        native = SOURCE_INFO.get(source, (1.0, None))[0]
        resampling = "average" if grid.res >= 2 * native else "bilinear"
        raw = _warp_exact(src.dtm, work / "dtm_raw.tif", grid, resampling=resampling, log=log)
        if src.vertical_offset is not None:
            er._subtract_vertical_offset(raw, (grid.minx, grid.miny, grid.maxx, grid.maxy), src.vertical_offset)
        share = er._valid_share(raw)
        if share < VALID_MIN_SHARE:
            raise DtmError(404, "none", f"no elevation data in the bbox ({share:.0%} valid cells)")
        filled = work / "dtm_filled.tif"
        try:
            tool = er._gdal_tool("gdal_fillnodata")
            from app.pipeline.prepare_lidar import run_cmd

            md = max(1, int(round(FILL_MAX_M / grid.res)))
            run_cmd([tool, "-md", str(md), "-q", str(raw), str(filled)], log=log)
        except (RuntimeError, subprocess.CalledProcessError) as exc:
            log(f"Zalití děr terénu přeskočeno ({exc})")  # rastr zůstane s NoData v dírách
            filled = raw
        tmp = d / (RESULT_NAME + ".part")
        _finish(filled, tmp)
        meta = {"source": source, "valid_share": round(share, 4), **grid.as_dict(),
                "width": grid.width, "height": grid.height}
        (d / META_NAME).write_text(json.dumps(meta, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(d / RESULT_NAME)
    except DtmError as err:
        _write_error(d, err)
    except er.ElevationUnavailable as exc:
        text = str(exc)
        if "vypnut" in text:
            _write_error(d, DtmError(503, "disabled", text))
        elif "mimo pokrytí" in text:
            _write_error(d, DtmError(404, "none", text))
        else:
            _write_error(d, DtmError(503, "source_unavailable", text))
    except Exception as exc:  # noqa: BLE001
        logger.exception("DTM API výpočet %s", d.name)
        if _is_outage(exc):
            _write_error(d, DtmError(503, "source_unavailable", str(exc)[:300]))
        else:
            _write_error(d, DtmError(500, "error", str(exc)[:300]))
    finally:
        (d / "log.txt").write_text("\n".join(lines[-200:]) + "\n", encoding="utf-8")
        shutil.rmtree(work, ignore_errors=True)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO)
    if len(argv) != 1:
        print("použití: python -m app.dtm_api <složka požadavku>", file=sys.stderr)
        return 2
    compute(Path(argv[0]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
