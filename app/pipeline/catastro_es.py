"""Španělsko: budovy z katastru Catastro (INSPIRE BU) jako obdoba české DTM pro kresbu.

Petr 2026-12-11 (sprint Sanlúcar la Mayor, job ad988575f4bf): OSM má ve španělských městech často jen zlomek budov
(výřez 1,4 km² jen 69), bloky jsou přitom samé střechy. Porost mimo Česko je z rastru CHM (MDS − MDT), takže střechy
vycházely jako zeleň, bílý les a 401 a detekce zpevněných ploch z ortofota (``open_paved``) dávala 501 na terasách.

Dirección General del Catastro vede obrysy budov pro celé Španělsko kromě Navarry a Baskicka (vlastní katastry). Feed
ATOM k nim uvádí: „used free of charge in every instance, as long as the D. G. of the Cadastre (Ministry of Finance) is
mentioned as author and owner“ (katalog CODSI ``ES_SDGC_BU``: CC BY 4.0).

**Hlavně ATOM po obcích** (sonda z PC 2026-12-11; ATOM je na stahování určený, WFS ne): hlavní feed má územní
pracoviště (provincie) s obálkou, feed provincie obce s obálkou a odkazem na ZIP. Stáhnou se ZIPy obcí, jejichž obálka
protíná výřez (Sanlúcar 3,3 MB za 2 s, Sevilla 35 MB za 15 s), do cache ``cache/es_catastro/<kód>/``; jednou za
``VERSION_CHECK_DAYS`` se hlavičkou (ETag, Last-Modified, velikost) ověří nový export. ``building.gml`` se čte proudově
přímo ze ZIPu (Sevilla 277 MB) a bere se jen budova, jejíž ``gml:Envelope`` protíná výřez. GML je v nativní zóně UTM
obce (Sanlúcar 25829), zóna se čte ze ``srsName``. Kód v URL je katastrální, ne INE, proto se URL bere vždy z feedu.
Neexistující soubor vrací 200 s HTML: ZIP se pozná podpisem ``PK``.

**Záloha WFS INSPIRE**, když ATOM selže (``GetFeature`` typu ``bu:Building`` s BBOX, GML 3.2). Dotaz nad ~1 km²
služba odmítne a 300–600 m čtverec trvá 20–40 s, proto po dlaždicích ``TILE_M`` po ``WORKERS`` a jen do
``MAX_AREA_KM2``. Bere se jen ``Building`` v provozu (``conditionOfConstruction`` functional, prázdný nebo „-“);
silnice, chodníky a ploty dál kreslí OSM.

**Baskicko (forální katastry, Petr 2026-12-17):** DG Catastro Baskicko nevede, budovy mají tři provincie ve vlastních
WFS INSPIRE BU (``FORAL_WFS``; tip z rešerše Freemapperu, služby ověřené z cloudu 2026-12-17: Bizkaia 1 km² ~3 s
a stránky po 1000, Araba 4 km² 12 s, Gipuzkoa 4 km² 43 s / 34 MB). Výřez, který zasahuje obálku provincie, bere
budovy z jejích služeb po dlaždicích ``FORAL_TILE_M`` (budova přes hranici dlaždic jen jednou); co provincie nemá
(enkláva Treviño patří Burgosu), kreslí OSM. Stav budovy bývá v ``xlink:href`` / ``xlink:title`` (kódový seznam INSPIRE).
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
import urllib.parse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from app.pipeline import build_stats

WFS_URL = "https://ovc.catastro.meh.es/INSPIRE/wfsBU.aspx"
SOURCE_EPSG = 25830  # ETRS89 / UTM 30N; služba přepočítá i pro Katalánsko (31N), os v pořadí východ, sever
SOURCE_CRS = f"EPSG:{SOURCE_EPSG}"
SOURCE_LABEL = "Catastro (DG Catastro)"
TILE_M = 600.0  # 600 × 600 m za ~40 s, 1 km² služba nestihne (HTTP 500)
MAX_AREA_KM2 = 6.0  # dlaždice ~30–40 s, po dvou ~10 min; limit z plochy, ne z počtu dlaždic (zaokrouhlení nahoru)
WORKERS = 2
MAX_FAILED_FIRST = 2  # tolik dlaždic WFS bez jediné úspěšné = služba mimo provoz
HTTP_TIMEOUT_S = 120
HTTP_RETRIES = 2
REACH_TIMEOUT_S = 20  # ověření serveru před stahováním: jinak výpadek drží job desítky minut (120 s × pokusy × dlaždice)
MAX_RESPONSE_BYTES = 200_000_000

ATOM_FEED_URL = "https://www.catastro.hacienda.gob.es/INSPIRE/buildings/ES.SDGC.BU.atom.xml"
CACHE_SUBDIR = "es_catastro"
FEEDS_DIR = "feeds"
META_NAME = "meta.json"
FEED_MAX_AGE_DAYS = 7  # export je jednou za měsíce (updated 2026-08-21), feed stačí obnovit týdně
VERSION_CHECK_DAYS = 30
MAX_MUNICIPALITIES = 16
MAX_ZIP_BYTES = 300_000_000  # Sevilla 35 MB
MAX_FEED_BYTES = 20_000_000
CHUNK = 1 << 20

GML = "{http://www.opengis.net/gml/3.2}"
ATOM = "{http://www.w3.org/2005/Atom}"
GEORSS = "{http://www.georss.org/georss}"
BUILDING_TAG = "Building"
BUILDING_TAGS = frozenset({BUILDING_TAG, "BU.Building"})  # Araba: INSPIRE_BU:BU.Building
XLINK = "{http://www.w3.org/1999/xlink}"
IN_SERVICE = frozenset({"functional", "", "-"})

LogFn = Callable[[str], None]

# Forální katastry Baskicka: (provincie, URL WFS, typ budovy, obálka WGS84 s rezervou, velikost stránky nebo None).
FORAL_WFS: tuple[tuple[str, str, str, tuple[float, float, float, float], int | None], ...] = (
    (
        "Bizkaia",
        "https://geo.bizkaia.eus/arcgisserverinspire/rest/services/Catastro/Buildings/MapServer/exts/InspireFeatureDownload/service",
        "bu-core2d:Building",
        (-3.46, 42.97, -2.40, 43.47),
        1000,  # ArcGIS vrací nejvýš 1000 budov, další přes startIndex
    ),
    ("Gipuzkoa", "https://b5m.gipuzkoa.eus/inspire/wfs/gipuzkoa_wfs_bu", "bu-ext2d:Building", (-2.62, 42.88, -1.72, 43.41), None),
    ("Araba", "https://geo.araba.eus/WFS_INSPIRE_BU", "INSPIRE_BU:BU.Building", (-3.30, 42.46, -2.23, 43.23), None),
)
FORAL_LABEL = "katastry Bizkaia, Gipuzkoa, Araba"
FORAL_TILE_M = 1000.0  # Gipuzkoa ~8 MB / km² (GML s atributy), 1 km² ~10 s
FORAL_WORKERS = 3
FORAL_MAX_AREA_KM2 = 40.0
FORAL_MAX_PAGES = 30  # pojistka stránkování (1 km² centra Bilbaa ~950 budov), služba ignorující startIndex nezacyklí job


def wfs_url(bounds: tuple[float, float, float, float]) -> str:
    """GetFeature budov v obálce UTM 30N (GML 3.2; vrací budovy, které obálku protínají, neořezané)."""
    x0, y0, x1, y1 = bounds
    query = {
        "service": "wfs",
        "version": "2.0.0",
        "request": "GetFeature",
        "TYPENAMES": "bu:Building",
        "SRSNAME": f"EPSG::{SOURCE_EPSG}",
        "BBOX": f"{x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}",
    }
    return f"{WFS_URL}?{urllib.parse.urlencode(query)}"


def foral_wfs_url(url: str, typename: str, bounds: tuple[float, float, float, float], *, count: int | None = None,
                  start: int = 0) -> str:
    """GetFeature budov forálního katastru v obálce UTM 30N (GML 3.2)."""
    x0, y0, x1, y1 = bounds
    crs = f"urn:ogc:def:crs:EPSG::{SOURCE_EPSG}"
    query = {
        "service": "WFS",
        "version": "2.0.0",
        "request": "GetFeature",
        "typeNames": typename,
        "srsName": crs,
        "bbox": f"{x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f},{crs}",
    }
    if count:
        query.update({"count": str(count), "startIndex": str(start)})
    return f"{url}?{urllib.parse.urlencode(query)}"


def foral_services(bbox_wgs84: tuple[float, float, float, float]) -> list[tuple]:
    """Forální katastry, jejichž obálka protíná výřez (prázdný seznam mimo Baskicko)."""
    return [svc for svc in FORAL_WFS if _intersects(svc[3], bbox_wgs84)]


def probe_url() -> str:
    """Lehký dotaz pro stav zdrojů: hlavička hlavního feedu ATOM (WFS je pomalé i na malé obálky)."""
    return ATOM_FEED_URL


def tiles(bounds: tuple[float, float, float, float], tile_m: float = TILE_M) -> list[tuple[float, float, float, float]]:
    """Obálka rozdělená na čtverce nejvýš ``tile_m`` (poslední řada / sloupec menší)."""
    x0, y0, x1, y1 = bounds
    nx = max(1, math.ceil((x1 - x0) / tile_m))
    ny = max(1, math.ceil((y1 - y0) / tile_m))
    dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
    return [(x0 + i * dx, y0 + j * dy, x0 + (i + 1) * dx, y0 + (j + 1) * dy) for j in range(ny) for i in range(nx)]


def _get(url: str) -> bytes:
    from app.pipeline.fetch_openzu import USER_AGENT

    last: Exception | None = None
    for attempt in range(HTTP_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RuntimeError(f"Catastro: odpověď větší než {MAX_RESPONSE_BYTES // 1_000_000} MB")
            return raw
        except Exception as exc:  # síť / 5xx: krátce počkat a zkusit znovu
            last = exc
            if attempt < HTTP_RETRIES:
                time.sleep(2.0 * (attempt + 1))
    assert last is not None
    raise last


def _reachable(url: str) -> bool:
    """Odpovídá server vůbec (i chybou HTTP)? Dva krátké pokusy; při výpadku se dál nečeká na dlouhé limity stahování."""
    from app.pipeline.fetch_openzu import USER_AGENT

    for _attempt in range(2):
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=REACH_TIMEOUT_S):
                return True
        except urllib.error.HTTPError:
            return True
        except (OSError, http.client.HTTPException):
            continue
    return False


def _wfs_ready() -> bool:
    """Vrací WFS opravdu popis služby? Při výpadku server žije, ale odpovídá jen chybovou stránkou."""
    from app.pipeline.fetch_openzu import USER_AGENT

    try:
        req = urllib.request.Request(f"{WFS_URL}?service=WFS&version=2.0.0&request=GetCapabilities", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=REACH_TIMEOUT_S) as resp:
            return b"WFS_Capabilities" in resp.read(MAX_FEED_BYTES)
    except (OSError, http.client.HTTPException):
        return False


def _offline(url: str, *_args) -> bytes:
    """Místo stahování při výpadku serveru: projde jen to, co je v cache."""
    raise ConnectionError("server Catastra neodpovídá")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _ring(pos_list: str | None) -> list[list[float]]:
    vals = [float(v) for v in (pos_list or "").split()]
    pts = [[vals[i], vals[i + 1]] for i in range(0, len(vals) - 1, 2)]
    return pts if len(pts) >= 4 else []


def _polygon_rings(surface: ET.Element) -> list[list[list[float]]]:
    """Vnější a vnitřní kruhy jedné plochy (``gml:PolygonPatch`` nebo ``gml:Polygon``)."""
    rings = []
    for part in ("exterior", "interior"):
        for boundary in surface.findall(f"{GML}{part}"):
            pos = boundary.find(f".//{GML}posList")
            ring = _ring(pos.text if pos is not None else None)
            if ring:
                rings.append(ring)
            elif part == "exterior":
                return []
    return rings


def building_feature(el: ET.Element) -> dict | None:
    """Jedna ``Building`` jako GeoJSON ``Feature`` (MultiPolygon ze všech ploch, ``condition``, ``id``)."""
    gid = el.get(f"{GML}id") or ""
    condition = ""
    for child in el.iter():
        if _local(child.tag) == "conditionOfConstruction":
            # Catastro a Araba text, Gipuzkoa xlink:href kódového seznamu, Bizkaia xlink:title
            link = child.get(f"{XLINK}href") or child.get(f"{XLINK}title") or ""
            condition = (child.text or "").strip() or link.rstrip("/").rsplit("/", 1)[-1].strip()
            break
    polys = []
    for surface in el.iter():
        if surface.tag in (f"{GML}PolygonPatch", f"{GML}Polygon"):
            rings = _polygon_rings(surface)
            if rings:
                polys.append(rings)
    if not polys:
        return None
    return {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": polys},
        "properties": {"condition": condition, "id": gid},
    }


def parse_buildings(raw: bytes) -> list[dict]:
    """Budovy z odpovědi WFS jako GeoJSON ``Feature``."""
    root = ET.fromstring(raw)
    if _local(root.tag) == "ExceptionReport":
        text = " ".join(t.strip() for t in root.itertext() if t.strip())
        raise RuntimeError(f"Catastro WFS: {text[:200]}")
    feats = []
    for el in root.iter():
        if _local(el.tag) in BUILDING_TAGS:
            feat = building_feature(el)
            if feat:
                feats.append(feat)
    return feats


# --- ATOM po obcích ---------------------------------------------------------------------------------------------


def cache_root() -> Path:
    from app import settings

    return Path(settings.DOWNLOADS_DIR) / CACHE_SUBDIR


def _georss_box(text: str | None) -> tuple[float, float, float, float] | None:
    """Obálka (západ, jih, východ, sever) z ``georss:polygon`` (dvojice šířka délka)."""
    vals = [float(v) for v in (text or "").split()]
    if len(vals) < 4:
        return None
    lats, lons = vals[0::2], vals[1::2]
    return (min(lons), min(lats), max(lons), max(lats))


def parse_feed(raw: bytes) -> list[dict]:
    """Položky feedu ATOM: ``title``, ``url`` (enclosure, jinak alternate / id), ``box`` WGS84, ``updated``."""
    root = ET.fromstring(raw)
    out = []
    for entry in root.iter(f"{ATOM}entry"):
        url = ""
        for link in entry.findall(f"{ATOM}link"):
            if link.get("rel") in ("enclosure", "alternate", None) and link.get("href"):
                url = link.get("href") or ""
                if link.get("rel") == "enclosure":
                    break
        if not url:
            url = (entry.findtext(f"{ATOM}id") or "").strip()
        box = _georss_box(entry.findtext(f"{GEORSS}polygon"))
        if url and box:
            out.append(
                {
                    "title": (entry.findtext(f"{ATOM}title") or "").strip(),
                    "url": url.strip().replace("http://", "https://", 1),
                    "box": box,
                    "updated": (entry.findtext(f"{ATOM}updated") or "").strip(),
                }
            )
    return out


def _intersects(a, b) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def _feature_box(feat: dict) -> tuple[float, float, float, float]:
    pts = [p for poly in feat["geometry"]["coordinates"] for ring in poly for p in ring]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _quote_url(url: str) -> str:
    """Mezery a diakritika v cestě (názvy obcí) zakódované, schéma a host beze změny."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(parts._replace(path=urllib.parse.quote(parts.path, safe="/%")))


def _cached_feed(url: str, *, fetch, now: float) -> bytes:
    """Feed z cache ``feeds/`` (obnova po ``FEED_MAX_AGE_DAYS``; při výpadku i starší)."""
    folder = cache_root() / FEEDS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (re.sub(r"[^A-Za-z0-9_.-]", "_", url.rsplit("/", 1)[-1]) or "feed.xml")
    fresh = path.is_file() and now - path.stat().st_mtime < FEED_MAX_AGE_DAYS * 86400
    if not fresh:
        try:
            raw = fetch(_quote_url(url))
            if len(raw) > MAX_FEED_BYTES or b"<feed" not in raw[:4000]:
                raise RuntimeError(f"Catastro ATOM: feed není ATOM ({len(raw)} B)")
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, path)
            return raw
        except Exception:
            if not path.is_file():
                raise
    os.utime(path)  # čas použití pro úklid cache
    return path.read_bytes()


def municipalities(bbox_wgs84, *, fetch=None, now: float | None = None) -> list[dict]:
    """Obce (položky feedů provincií), jejichž obálka protíná výřez."""
    fetch = fetch or _get
    now = time.time() if now is None else now
    out: list[dict] = []
    seen: set[str] = set()
    for province in parse_feed(_cached_feed(ATOM_FEED_URL, fetch=fetch, now=now)):
        if not _intersects(province["box"], bbox_wgs84):
            continue
        for muni in parse_feed(_cached_feed(province["url"], fetch=fetch, now=now)):
            if _intersects(muni["box"], bbox_wgs84) and muni["url"] not in seen and muni["url"].lower().endswith(".zip"):
                seen.add(muni["url"])
                out.append(muni)
    return out


def _muni_code(url: str) -> str:
    m = re.search(r"A\.ES\.SDGC\.BU\.(\d+)\.zip$", url)
    return m.group(1) if m else re.sub(r"[^A-Za-z0-9]", "_", url.rsplit("/", 1)[-1])


def _read_meta(folder: Path) -> dict:
    try:
        return json.loads((folder / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_meta(folder: Path, meta: dict) -> None:
    tmp = folder / (META_NAME + ".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    os.replace(tmp, folder / META_NAME)


def _head(url: str) -> dict:
    from app.pipeline.fetch_openzu import USER_AGENT

    req = urllib.request.Request(_quote_url(url), method="HEAD", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        h = resp.headers
        return {"etag": h.get("ETag") or "", "last_modified": h.get("Last-Modified") or "", "size": int(h.get("Content-Length") or 0)}


def _download(url: str, dest: Path) -> int:
    from app.pipeline.fetch_openzu import USER_AGENT

    req = urllib.request.Request(_quote_url(url), headers={"User-Agent": USER_AGENT})
    total = 0
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ZIP_BYTES:
                raise RuntimeError(f"Catastro: ZIP obce větší než {MAX_ZIP_BYTES // 1_000_000} MB")
            out.write(chunk)
    return total


def ensure_zip(url: str, *, head=_head, download=_download, now: float | None = None, log: LogFn | None = None) -> tuple[Path, int]:
    """ZIP obce v cache (stáhne při první potřebě, po ``VERSION_CHECK_DAYS`` ověří nový export); vrátí (cesta, stažené B)."""
    from app.slot_lock import file_lock

    now = time.time() if now is None else now
    folder = cache_root() / _muni_code(url)
    folder.mkdir(parents=True, exist_ok=True)
    zip_path = folder / "buildings.zip"
    with file_lock(folder / ".lock"):
        meta = _read_meta(folder) if zip_path.is_file() else {}
        if meta and now - float(meta.get("checked") or 0) < VERSION_CHECK_DAYS * 86400:
            _write_meta(folder, meta)  # čas použití pro úklid cache
            return zip_path, 0
        remote: dict = {}
        if meta:
            try:
                remote = head(url)
            except Exception as exc:  # server nedostupný: starší export je lepší než žádný
                if log:
                    log(f"Catastro {_muni_code(url)}: kontrola nového exportu selhala ({type(exc).__name__}), použita cache")
                return zip_path, 0
            key = "etag" if remote.get("etag") and meta.get("etag") else "last_modified"
            same = remote.get("size") == meta.get("size") and bool(remote.get(key)) and remote.get(key) == meta.get(key)
            if same:
                _write_meta(folder, {**meta, "checked": now})
                return zip_path, 0
        part = folder / "buildings.zip.part"
        try:
            nbytes = download(url, part)
            with open(part, "rb") as fh:
                if fh.read(2) != b"PK":  # neexistující soubor = 200 s HTML stránkou
                    raise RuntimeError(f"Catastro: {url.rsplit('/', 1)[-1]} není ZIP")
            os.replace(part, zip_path)
        finally:
            part.unlink(missing_ok=True)
        if not remote:
            try:
                remote = head(url)
            except Exception:
                remote = {"size": nbytes}
        _write_meta(folder, {**remote, "size": nbytes, "checked": now, "url": url})
        return zip_path, nbytes


_EPSG_RE = re.compile(r"EPSG(?::\d*)?:+(\d{4,5})|EPSG/0/(\d{4,5})")


def _epsg(srs_name: str | None) -> int | None:
    m = _EPSG_RE.search(srs_name or "")
    return int(m.group(1) or m.group(2)) if m else None


def read_zip_buildings(zip_path: Path, box_for_epsg: Callable[[int], tuple[float, float, float, float]]) -> tuple[list[dict], int | None]:
    """Budovy z ``*.building.gml`` v ZIPu, jejichž ``gml:Envelope`` protíná výřez; čte proudově (Sevilla 277 MB).

    ``box_for_epsg(epsg)`` vrátí obálku výřezu v nativní zóně souboru (zóna z prvního ``srsName``)."""
    with zipfile.ZipFile(zip_path) as zf:
        member = next((n for n in zf.namelist() if n.lower().endswith(".building.gml")), None)
        if member is None:
            raise RuntimeError(f"Catastro: v {zip_path.parent.name} chybí building.gml")
        feats: list[dict] = []
        epsg: int | None = None
        box = None
        with zf.open(member) as src:
            for _event, el in ET.iterparse(src, events=("end",)):
                tag = _local(el.tag)
                if tag == "Envelope" and epsg is None:
                    epsg = _epsg(el.get("srsName"))
                    if epsg:
                        box = box_for_epsg(epsg)
                if tag != BUILDING_TAG:
                    continue
                env = el.find(f".//{GML}Envelope")
                keep = box is None
                if env is not None and box is not None:
                    try:
                        lo = [float(v) for v in (env.findtext(f"{GML}lowerCorner") or "").split()]
                        hi = [float(v) for v in (env.findtext(f"{GML}upperCorner") or "").split()]
                        keep = _intersects((lo[0], lo[1], hi[0], hi[1]), box)
                    except (ValueError, IndexError):
                        keep = True
                if keep:
                    feat = building_feature(el)
                    if feat:
                        feats.append(feat)
                el.clear()
        return feats, epsg


def fetch_buildings_atom(
    bbox_wgs84,
    bounds_5514,
    *,
    fetch=None,
    head=_head,
    download=_download,
    log: LogFn | None = None,
) -> tuple[list[dict], int, int]:
    """Budovy výřezu ze ZIPů obcí v EPSG:5514; vrátí (budovy, stažené B, počet obcí)."""
    from pyproj import Transformer

    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fmzk_at import reproject_features

    munis = municipalities(bbox_wgs84, fetch=fetch)
    if len(munis) > MAX_MUNICIPALITIES:
        raise RuntimeError(f"Catastro ATOM: výřez zasahuje {len(munis)} obcí (víc než {MAX_MUNICIPALITIES})")
    feats: list[dict] = []
    seen: set[str] = set()
    nbytes = 0
    for muni in munis:
        zip_path, n = ensure_zip(muni["url"], head=head, download=download, log=log)
        nbytes += n

        def box_for(epsg: int):
            tr = Transformer.from_crs(CRS_LABEL, f"EPSG:{epsg}", always_xy=True)
            return tr.transform_bounds(*bounds_5514, densify_pts=21)

        batch, epsg = read_zip_buildings(zip_path, box_for)
        if not epsg:
            raise RuntimeError(f"Catastro: neznámá zóna v ZIPu {zip_path.parent.name}")
        reproject_features({"b": batch}, f"EPSG:{epsg}", CRS_LABEL)
        for f in batch:
            if not _intersects(_feature_box(f), bounds_5514):  # obálka v UTM je u natočeného Křováka větší (rohy)
                continue
            key = f["properties"].get("id") or repr(f["geometry"]["coordinates"])
            if key not in seen:
                seen.add(key)
                feats.append(f)
    return feats, nbytes, len(munis)


# --- WFS (záloha) -----------------------------------------------------------------------------------------------


def fetch_buildings(
    bounds: tuple[float, float, float, float],
    *,
    workers: int = WORKERS,
    fetch: Callable[[str], bytes] = _get,
    log: LogFn | None = None,
) -> tuple[list[dict], int]:
    """Budovy v obálce UTM 30N po dlaždicích; budova přes hranici dlaždic jen jednou (podle ``gml:id``)."""
    area_km2 = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) / 1e6
    if area_km2 > MAX_AREA_KM2:
        if log:
            log(f"Catastro: výřez {area_km2:.1f} km² (víc než {MAX_AREA_KM2:.0f} km²), budovy jen z OSM")
        return [], 0
    boxes = tiles(bounds)

    failed: list[str] = []
    passed: list[int] = []

    def one(box):
        if len(failed) >= MAX_FAILED_FIRST and not passed:  # služba nedodá nic: nečekat na limity všech dlaždic
            failed.append("vynecháno")
            return [], 0
        try:
            raw = fetch(wfs_url(box))
            feats = parse_buildings(raw)
            passed.append(1)
            return feats, len(raw)
        except Exception as exc:  # jedna dlaždice nesmí shodit celou technickou mapu
            failed.append(f"{type(exc).__name__}: {exc}"[:160])
            return [], 0

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="catastro-es") as ex:
        results = list(ex.map(one, boxes))
    seen: set[str] = set()
    feats: list[dict] = []
    for batch, _n in results:
        for f in batch:
            key = f["properties"].get("id") or repr(f["geometry"]["coordinates"])
            if key not in seen:
                seen.add(key)
                feats.append(f)
    if failed and len(failed) == len(boxes):
        raise RuntimeError(f"Catastro WFS: žádná dlaždice neprošla ({failed[0]})")
    if failed and log:
        log(f"Catastro: {len(failed)} z {len(boxes)} dlaždic nedostupných ({failed[0]}), jejich část z OSM")
    return feats, sum(n for _b, n in results)


_RETURNED_RE = re.compile(rb'numberReturned="(\d+)"')


def fetch_foral(
    bounds: tuple[float, float, float, float],
    services: list[tuple],
    *,
    workers: int = FORAL_WORKERS,
    fetch: Callable[[str], bytes] = _get,
    log: LogFn | None = None,
) -> tuple[list[dict], int]:
    """Budovy forálních katastrů v obálce UTM 30N po dlaždicích (a stránkách); budova jen jednou podle ``gml:id``."""
    area_km2 = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]) / 1e6
    if area_km2 > FORAL_MAX_AREA_KM2:
        if log:
            log(f"Katastry Baskicka: výřez {area_km2:.1f} km² (víc než {FORAL_MAX_AREA_KM2:.0f} km²), budovy jen z OSM")
        return [], 0
    jobs = [(svc, box) for svc in services for box in tiles(bounds, FORAL_TILE_M)]
    failed: list[str] = []

    def one(job):
        (name, url, typename, _bbox, page), box = job
        feats: list[dict] = []
        nbytes, start = 0, 0
        try:
            while True:
                raw = fetch(foral_wfs_url(url, typename, box, count=page, start=start))
                nbytes += len(raw)
                feats.extend(parse_buildings(raw))
                if not page:
                    break
                m = _RETURNED_RE.search(raw[:4000])
                returned = int(m.group(1)) if m else 0
                if returned < page:
                    break
                start += page
                if start >= page * FORAL_MAX_PAGES:
                    raise RuntimeError(f"víc než {FORAL_MAX_PAGES} stránek po {page}")
        except Exception as exc:  # jedna dlaždice nesmí shodit celou technickou mapu
            failed.append(f"{name}: {type(exc).__name__}: {exc}"[:160])
        return feats, nbytes

    with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="catastro-pv") as ex:
        results = list(ex.map(one, jobs))
    seen: set[str] = set()
    feats: list[dict] = []
    for batch, _n in results:
        for f in batch:
            key = f["properties"].get("id") or repr(f["geometry"]["coordinates"])
            if key not in seen:
                seen.add(key)
                feats.append(f)
    if failed and len(failed) == len(jobs):
        raise RuntimeError(f"Katastry Baskicka: žádná dlaždice neprošla ({failed[0]})")
    if failed and log:
        log(f"Katastry Baskicka: {len(failed)} z {len(jobs)} dlaždic nedostupných ({failed[0]}), jejich část z OSM")
    return feats, sum(n for _b, n in results)


def classify(buildings: list[dict]) -> dict[str, list]:
    from app.pipeline.bgt_nl import clean_polygons, feature_polygons

    polys = clean_polygons(
        [
            p
            for f in buildings
            if (f.get("properties") or {}).get("condition", "") in IN_SERVICE
            for p in feature_polygons(f)
        ]
    )
    return {"buildings": polys}


LOG_LABELS = {"buildings": "budovy"}


def _fetch_dg(west, south, east, north, bounds, *, log: LogFn | None = None, wfs_fallback: bool = True) -> tuple[list[dict], int, str]:
    """Budovy DG Catastro: ATOM po obcích, při selhání WFS; vrátí (budovy v EPSG:5514, stažené B, způsob)."""
    from pyproj import Transformer

    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fmzk_at import reproject_features

    try:
        # Server mimo provoz: feedy a ZIPy obcí z cache, bez čekání na limity stahování.
        offline = {} if _reachable(ATOM_FEED_URL) else {"fetch": _offline, "head": _offline, "download": _offline}
        buildings, nbytes, n_muni = fetch_buildings_atom((west, south, east, north), bounds, log=log, **offline)
        how = f"ATOM, obce: {n_muni}"
    except Exception as exc:  # ATOM nedostupný: menší výřez ještě přes WFS
        if not wfs_fallback:
            raise
        if not _wfs_ready():
            raise
        if log:
            log(f"Catastro ATOM selhal ({type(exc).__name__}: {str(exc)[:160]}), zkouším WFS")
        fetch_box = Transformer.from_crs(CRS_LABEL, SOURCE_CRS, always_xy=True).transform_bounds(*bounds, densify_pts=21)
        wfs, nbytes = fetch_buildings(fetch_box, log=log)
        buildings = reproject_features({"b": wfs}, SOURCE_CRS, CRS_LABEL)["b"]
        how = "WFS"
    return buildings, nbytes, how


def _overture_fallback(work_dir: Path, bbox_wgs84, reason: str, *, log: LogFn | None) -> Path | None:
    """Catastro mimo provoz: budovy, které OSM nemá, doplní Overture Maps (do mapy je pustí ``overture_buildings.finalize``)."""
    from app.pipeline import overture_buildings

    if log:
        log(f"Catastro nedostupné ({reason}), budovy, které v OSM chybí, doplní Overture Maps")
    return overture_buildings.prepare(work_dir, bbox_wgs84, log=log)


def prepare(
    work_dir: Path,
    bbox_wgs84: tuple[float, float, float, float],
    *,
    log: LogFn | None = None,
    force: bool = False,  # noqa: ARG001 – stejný podpis jako příprava DTM
) -> Path | None:
    """Budovy Catastra pro výřez → soubory ``work_dir/dtm``; None, když ve výřezu nic není."""
    from pyproj import Transformer

    from app.pipeline import overture_buildings
    from app.pipeline.bgt_nl import write_dtm_files
    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fetch_openzu import VECTOR_FETCH_BUFFER_M, crop_bounds_5514
    from app.pipeline.fmzk_at import reproject_features

    west, south, east, north = bbox_wgs84
    bounds = crop_bounds_5514(west, south, east, north, buffer_m=VECTOR_FETCH_BUFFER_M)
    t0 = time.monotonic()
    overture_buildings.candidates_path(work_dir).unlink(missing_ok=True)  # záloha z dřívějšího běhu jobu
    build_stats.note_background("dtm", source="es_catastro")
    buildings: list[dict] = []
    nbytes = 0
    foral = foral_services((west, south, east, north))
    if foral:
        # Baskicko: DG Catastro ho nevede, budovy z WFS provincií. Obálky provincií přesahují do Kantábrie, Burgosu,
        # Riojy a Navarry, proto se okolí ještě doplní z DG Catastro (v Baskicku nic nevrátí, výpadek nevadí).
        fetch_box = Transformer.from_crs(CRS_LABEL, SOURCE_CRS, always_xy=True).transform_bounds(*bounds, densify_pts=21)
        wfs, nbytes = fetch_foral(fetch_box, foral, log=log)
        buildings = reproject_features({"b": wfs}, SOURCE_CRS, CRS_LABEL)["b"]
        how = "WFS " + ", ".join(svc[0] for svc in foral)
        try:
            dg, n_dg, how_dg = _fetch_dg(west, south, east, north, bounds, log=log, wfs_fallback=False)
        except Exception as exc:  # okolí mimo Baskicko jen z OSM
            if log:
                log(f"Catastro mimo Baskicko nedostupný ({type(exc).__name__}: {str(exc)[:120]}), okolí z OSM")
            dg, n_dg, how_dg = [], 0, ""
        if dg:
            buildings += dg
            how += f" + DG Catastro ({how_dg})"
        nbytes += n_dg
    else:
        try:
            buildings, nbytes, how = _fetch_dg(west, south, east, north, bounds, log=log)
        except Exception as exc:
            return _overture_fallback(work_dir, bbox_wgs84, f"{type(exc).__name__}: {str(exc)[:120]}", log=log)
        if how == "WFS" and not buildings:  # ATOM selhal a WFS nic nedal (velký výřez)
            return _overture_fallback(work_dir, bbox_wgs84, "ATOM selhal, WFS bez budov", log=log)
    build_stats.note_bytes("es_catastro", nbytes, cached=nbytes == 0, key="catastro_es")
    count = len(buildings)
    build_stats.note_background("dtm", packages=1, regions=["ES"], source="es_catastro", objects=count)
    if log:
        log(f"Catastro ({how}): {count} budov ({nbytes / 1e6:.1f} MB staženo, {time.monotonic() - t0:.0f} s)")
    if not count:
        if log:
            log("Catastro: ve výřezu nic, kresba z OSM.")
        return None
    data = {"buildings": buildings}
    return write_dtm_files(
        work_dir, classify(data["buildings"]), bounds, log=log, source="es_catastro", label="Catastro",
        labels=LOG_LABELS, yard_label="zahrady (v sadě nejsou)",
    )
