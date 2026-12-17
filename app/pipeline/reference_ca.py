"""Kanada (beta): výšky HRDEM Mosaic 1 m (NRCan, CanElevation) z veřejného bucketu na AWS.

- **Výšky** (Natural Resources Canada, Open Government Licence – Canada 2.0, bez klíče): kolekce STAC
  ``hrdem-mosaic-1m`` na ``datacube.services.geo.ca`` = mozaika DTM a DSM 1 m z leteckého LiDARu (projekty 2005–2025,
  při překryvu novější). Položka = čtverec 500 × 500 km mřížky v Canada Atlas Lambert (EPSG:3979), jeden COG terénu
  a jeden povrchu (Float32, dlaždice 512, NoData −32767), výšky CGVD2013 – nic se nepřevádí. Čte se jen okno výřezu
  přes /vsicurl. Pokrytí je jen tam, kde byl nálet (hlavně jih země, města, údolí řek); díry hlídá kontrola pokrytí
  z přehledů COG. Seznam položek (58) se drží v cache, při výpadku STAC stačí cache.
- Hranice země ``configs/countries/ca.geojson`` = obrysy projektů ``hrdem-lidar`` (STAC, 950 projektů 2026-12-17),
  mezery do 2 km zacelené, +300 m, simplify 400 m, kusy pod 1 km² vynechané.

Stav služby hlídá ``app.source_status`` (GET kolekce STAC).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse

from app import settings

CA_CRS = "EPSG:3979"
CA_STAC = "https://datacube.services.geo.ca/stac/api"
CA_COLLECTION = "hrdem-mosaic-1m"
CA_ELEVATION_PROBE = f"{CA_STAC}/collections/{CA_COLLECTION}"
CA_ASSET_HOST = "canelevation-dem.s3.ca-central-1.amazonaws.com"
CA_INDEX_MAX_AGE_DAYS = 30
_INDEX_LOCK = threading.Lock()


def _default_fetch(url: str) -> str:
    import urllib.request

    from app.pipeline.fetch_openzu import USER_AGENT

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read(20_000_000).decode("utf-8")


def _asset_ok(href: str) -> bool:
    """Odkaz z odpovědi STAC jde do /vsicurl gdal_translate: jen HTTPS na bucketu CanElevation a GeoTIFF."""
    parts = urllib.parse.urlsplit(href)
    return parts.scheme == "https" and parts.netloc == CA_ASSET_HOST and parts.path.endswith(".tif")


def parse_items(features: list[dict]) -> list[dict]:
    """Položky STAC → ``[{"id", "bbox" (WGS84), "dtm", "dsm"}]``; bez platného terénu se položka zahodí."""
    out = []
    for f in features:
        assets = f.get("assets") or {}
        dtm = str((assets.get("dtm") or {}).get("href") or "")
        dsm = str((assets.get("dsm") or {}).get("href") or "")
        bbox = f.get("bbox") or []
        if not _asset_ok(dtm) or len(bbox) != 4:
            continue
        out.append({
            "id": str(f.get("id") or ""),
            "bbox": [float(v) for v in bbox],
            "dtm": dtm,
            "dsm": dsm if _asset_ok(dsm) else "",
        })
    return sorted(out, key=lambda i: i["id"])


def ca_index(*, fetch=None, max_age_days: float = CA_INDEX_MAX_AGE_DAYS) -> list[dict]:
    """Položky mozaiky z cache, jinak ze STAC (stránkování ``next``); prošlá cache poslouží při výpadku STAC."""
    path = settings.CACHE_DIR / "ca_hrdem" / "index.json"
    with _INDEX_LOCK:
        cached = None
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - path.stat().st_mtime < max_age_days * 86400:
                return cached
        except (OSError, ValueError):
            pass
        fetch = fetch or _default_fetch
        url: str | None = f"{CA_STAC}/collections/{CA_COLLECTION}/items?limit=100"
        features: list[dict] = []
        pages = 0
        try:
            while url and pages < 20:
                data = json.loads(fetch(url))
                pages += 1
                features.extend(data.get("features") or [])
                url = next((link.get("href") for link in data.get("links") or [] if link.get("rel") == "next"), None)
                if url and urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(CA_STAC).netloc:
                    url = None  # stránkování jen na témže serveru
        except Exception:
            if cached:
                return cached
            raise
        items = parse_items(features)
        if not items:
            if cached:
                return cached
            raise RuntimeError("Kanada: seznam položek HRDEM Mosaic je prázdný")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(items), encoding="utf-8")
        tmp.replace(path)
        return items


def item_urls(kind: str, bbox_wgs84: tuple[float, float, float, float], items: list[dict]) -> list[str]:
    """Adresy COG druhu ``kind`` (``dtm`` / ``dsm``) položek, jejichž obdélník zasahuje do výřezu (WGS84)."""
    w, s, e, n = bbox_wgs84
    out = []
    for it in items:
        x0, y0, x1, y1 = it["bbox"]
        if x0 < e and x1 > w and y0 < n and y1 > s and it.get(kind):
            out.append(it[kind])
    return out
