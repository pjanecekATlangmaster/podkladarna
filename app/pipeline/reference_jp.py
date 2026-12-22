"""Japonsko (beta): terén a povrch 0,5 m z leteckého LiDARu prefektur Hjógo, Kanagawa a Tojama, bez účtu a klíče.

- **Hjógo** (JP-28, prefektura Hjógo, CC BY 4.0): DEM a DSM 0,5 m 2021–2022 pro prefekturu kromě center měst na
  pobřeží (Kóbe, Himedži), novější nálet 2025 na části. Veřejný bucket ``japan-pointcloud`` na AWS (AIGID, Registry of
  Open Data), ZIP na list 1 : 5000 (4 × 3 km, ~230 MB) s texty „X Y Z“ po čtvrtkilometrech 1 000 × 750 m. ZIP se
  nestahuje celý: z adresáře na konci se dotazem Range vezme jen potřebný text (~17 MB na model, ~45 MB na km²
  s povrchem). Souřadnice JGD2000 / rovinná zóna V; rozdíl proti JGD2011 je v Hjógu pod 0,1 m, proto se bere EPSG:6673
  a nic se nepřevádí.
- **Kanagawa** (JP-14) a **Tojama** (JP-16; prefektury, zpracovala Lesnická agentura Japonska, licence PDL 1.0 slučitelná
  s CC BY 4.0): dlaždice PNG ``rinya-geospatial.com`` ve Web Mercatoru. Terén je „PNG標高タイル“ (krok 0,01 m; dlaždice
  zoomu 17 je průměr zoomu 18, ověřeno), povrch Kanagawy DSM a Tojamy DCHM (= DSM − DEM, i budovy) jako Terrain-RGB
  (krok 0,1 m). Zoom 17 = pixel ~0,97 m, ~2 MB na km². Kde nálet není, dlaždice chybí (404) nebo je průhledná.

Výšky všude nad střední hladinou Tokijského zálivu (T.P.). Hranice zemí v ``configs/countries/jp_*.geojson`` jsou
obrysy skutečného pokrytí daty (2026-12-22), ne prefektur. Stav služeb hlídá ``app.source_status``.
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import threading
import time

import numpy as np

from app import settings

NODATA = -9999.0

# --------------------------------------------------------------------------- Hjógo: ZIPy po listech 1 : 5000

HYOGO_CRS = "EPSG:6673"
HYOGO_BUCKET = "https://japan-pointcloud.s3.ap-northeast-1.amazonaws.com"
HYOGO_YEARS = ("2025", "2022")  # nejnovější první; 2021 je celý obsažený v 2022
HYOGO_KINDS = {"dtm": "DEM", "dsm": "DSM"}
HYOGO_PX = 0.5
HYOGO_COLS, HYOGO_ROWS = 2000, 1500
HYOGO_INDEX_MAX_AGE_DAYS = 30
HYOGO_PROBE = f"{HYOGO_BUCKET}/Hyogo/2022/01/LP/DEM/TXT/05/LE/23/05LE23.zip"
_MEMBER_RE = re.compile(r"_05([A-T][A-H])(\d{2}[1-4]{2})[^/]*\.txt$", re.IGNORECASE)
_INDEX_LOCK = threading.Lock()


def hyogo_cell_bounds(code: str) -> tuple[float, float, float, float]:
    """Obdélník čtvrtkilometru ``LE2324`` v EPSG:6673: list ``LE`` 40 × 30 km, ``23`` řádek a sloupec listu 4 × 3 km,
    ``2`` čtvrtina listu a ``4`` čtvrtina té čtvrtiny (1 SZ, 2 SV, 3 JZ, 4 JV) → 1 000 × 750 m."""
    row, col = ord(code[0]) - 65, ord(code[1]) - 65
    r5, c5, half, quarter = (int(v) for v in code[2:6])
    r_half, c_half = divmod(half - 1, 2)
    r_quarter, c_quarter = divmod(quarter - 1, 2)
    left = -160_000 + col * 40_000 + c5 * 4_000 + (2 * c_half + c_quarter) * 1_000
    top = 300_000 - row * 30_000 - r5 * 3_000 - (2 * r_half + r_quarter) * 750
    return float(left), float(top - 750), float(left + 1_000), float(top)


def hyogo_cells(window: tuple[float, float, float, float]) -> list[str]:
    """Kódy čtvrtkilometrů zasahujících do okna v EPSG:6673."""
    xmin, ymin, xmax, ymax = window
    out = []
    for j in range(math.floor((300_000 - ymax) / 750), math.ceil((300_000 - ymin) / 750)):
        for i in range(math.floor((xmin + 160_000) / 1_000), math.ceil((xmax + 160_000) / 1_000)):
            if not (0 <= i < 320 and 0 <= j < 800):
                continue
            row, rest_r = divmod(j, 40)
            col, rest_c = divmod(i, 40)
            r5, r = divmod(rest_r, 4)
            c5, c = divmod(rest_c, 4)
            half, quarter = r // 2 * 2 + c // 2 + 1, r % 2 * 2 + c % 2 + 1
            out.append(f"{chr(65 + row)}{chr(65 + col)}{r5}{c5}{half}{quarter}")
    return out


def hyogo_zip_url(kind: str, year: str, sheet: str) -> str:
    return f"{HYOGO_BUCKET}/Hyogo/{year}/01/LP/{HYOGO_KINDS[kind]}/TXT/05/{sheet[:2]}/{sheet[2:]}/05{sheet}.zip"


def _zip_members(url: str) -> dict[str, list] | None:
    """{kód: [offset, komprimováno, metoda, CRC32, rozbaleno]} z adresáře ZIPu na serveru; None = ZIP není."""
    import urllib.error
    import urllib.request
    import zipfile

    from app.pipeline.elevation_raster import _RangeFile
    from app.pipeline.fetch_openzu import USER_AGENT

    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            size = int(resp.headers["Content-Length"])
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):  # bucket bez práva výpisu vrací u chybějícího souboru 403
            return None
        raise
    out: dict[str, list] = {}
    with zipfile.ZipFile(_RangeFile(url, size)) as zf:  # type: ignore[arg-type]
        for info in zf.infolist():
            m = _MEMBER_RE.search(info.filename)
            if m:
                out[(m.group(1) + m.group(2)).upper()] = [
                    info.header_offset, info.compress_size, info.compress_type, info.CRC, info.file_size]
    return out


def hyogo_sheet_index(sheet: str, *, members=_zip_members) -> dict[str, dict[str, list]]:
    """Obsah listu 1 : 5000: ``{"dtm": {kód: [URL, offset, …]}, "dsm": …}``, novější nálet má přednost (cache 30 dní).

    Terén a povrch čtvrtkilometru se berou ze stejného roku, jinak by rozdíl výšek nebyl porost."""
    path = settings.CACHE_DIR / "jp_hyogo_index" / f"{sheet}.json"
    with _INDEX_LOCK:
        try:
            if time.time() - path.stat().st_mtime < HYOGO_INDEX_MAX_AGE_DAYS * 86400:
                return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    index: dict[str, dict[str, list]] = {"dtm": {}, "dsm": {}}
    for year in HYOGO_YEARS:
        found = {}
        for kind in HYOGO_KINDS:
            url = hyogo_zip_url(kind, year, sheet)
            found[kind] = {code: [url, *entry] for code, entry in (members(url) or {}).items()}
        for code, entry in found["dtm"].items():
            if code in index["dtm"]:
                continue
            index["dtm"][code] = entry
            if code in found["dsm"]:
                index["dsm"][code] = found["dsm"][code]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(index), encoding="utf-8")
    tmp.replace(path)
    return index


def hyogo_fill(code: str, size: int) -> float:
    """Zaplněnost čtvrtkilometru z velikosti textu terénu: řádek „X Y Z“ má podle polohy 26–31 bajtů."""
    left, bottom, _right, _top = hyogo_cell_bounds(code)
    line = len(f"{left + 500:.3f}") + len(f"{bottom + 375:.3f}") + 6.5 + 4  # výška 5–8 znaků, dvě mezery, CR LF
    return min(size / (HYOGO_COLS * HYOGO_ROWS * line), 1.0)


def hyogo_share(window: tuple[float, float, float, float]) -> float:
    """Podíl okna (EPSG:6673) pokrytý terénem; zaplněnost čtvrtkilometru z velikosti textu."""
    from concurrent.futures import ThreadPoolExecutor

    cells = hyogo_cells(window)
    with ThreadPoolExecutor(max_workers=6) as ex:
        index = dict(zip(sheets := sorted({c[:4] for c in cells}), ex.map(hyogo_sheet_index, sheets)))
    covered = 0.0
    for code in cells:
        entry = index[code[:4]]["dtm"].get(code)
        if entry:
            x0, y0, x1, y1 = hyogo_cell_bounds(code)
            w = min(x1, window[2]) - max(x0, window[0])
            h = min(y1, window[3]) - max(y0, window[1])
            covered += w * h * hyogo_fill(code, entry[5])
    return covered / ((window[2] - window[0]) * (window[3] - window[1]))


def hyogo_grid(text: bytes, code: str) -> np.ndarray:
    """Text „X Y Z“ (středy pixelů 0,5 m, libovolné pořadí) → pole 1500 × 2000 (sever nahoře), chybějící body NoData."""
    vals = np.fromstring(text, dtype="float64", sep=" ")
    if not len(vals) or len(vals) % 3:
        raise RuntimeError(f"Hjógo {code}: text není X Y Z")
    vals = vals.reshape(-1, 3)
    left, _bottom, _right, top = hyogo_cell_bounds(code)
    col = np.floor((vals[:, 0] - left) / HYOGO_PX).astype("int64")
    row = np.floor((top - vals[:, 1]) / HYOGO_PX).astype("int64")
    ok = (col >= 0) & (col < HYOGO_COLS) & (row >= 0) & (row < HYOGO_ROWS) & (vals[:, 2] > -500) & (vals[:, 2] < 4500)
    if ok.mean() < 0.5:
        raise RuntimeError(f"Hjógo {code}: body leží mimo svůj list")
    grid = np.full((HYOGO_ROWS, HYOGO_COLS), NODATA, dtype="float32")
    grid[row[ok], col[ok]] = vals[ok, 2]
    return grid


# --------------------------------------------------------------------------- Kanagawa a Tojama: dlaždice PNG

RINYA_TILES = "https://rinya-geospatial.com/tiles"
RINYA_CRS = "EPSG:3857"
RINYA_ZOOM = 17
RINYA_MAX_TILES = 4000  # 25 km² ≈ 420 dlaždic; víc = chyba výřezu
WEB_HALF = 20037508.342789244
TILE_PX = 256
# zdroj → (terén PNG標高タイル, povrch Terrain-RGB, povrch je výška nad terénem?)
RINYA_LAYERS: dict[str, tuple[str, str, bool]] = {
    "jp_kanagawa": ("dem_14", "dsm_terrainRGB_14", False),
    "jp_toyama": ("dem_16", "dchm_terrainRGB_16", True),
}
RINYA_LABELS = {"jp_kanagawa": "Kanagawa", "jp_toyama": "Tojama"}
KANAGAWA_PROBE = f"{RINYA_TILES}/dem_14/10/909/403.png"
TOYAMA_PROBE = f"{RINYA_TILES}/dem_16/10/902/399.png"


def rinya_tile_range(window: tuple[float, float, float, float], zoom: int = RINYA_ZOOM) -> tuple[int, int, int, int]:
    """Rozsah dlaždic (x0, y0, x1, y1 včetně) pro okno v EPSG:3857."""
    size = 2 * WEB_HALF / 2**zoom
    last = 2**zoom - 1

    def clamp(v: float) -> int:
        return min(max(math.floor(v), 0), last)

    return (clamp((window[0] + WEB_HALF) / size), clamp((WEB_HALF - window[3]) / size),
            clamp((window[2] + WEB_HALF) / size), clamp((WEB_HALF - window[1]) / size))


def decode_png(raw: bytes, *, gsi: bool) -> np.ndarray:
    """Dlaždice PNG → výšky v metrech, bez dat NaN. ``gsi`` = PNG標高タイル (0,01 m, NoData 128,0,0), jinak Terrain-RGB."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as im:
        if im.size != (TILE_PX, TILE_PX):
            raise RuntimeError(f"dlaždice výšek má rozměr {im.size}")
        a = np.asarray(im.convert("RGBA")).astype("int64")
    v = (a[..., 0] << 16) + (a[..., 1] << 8) + a[..., 2]
    if gsi:
        h = np.where(v > 2**23, v - 2**24, v) * 0.01
        h[v == 2**23] = np.nan
    else:
        h = -10000.0 + v * 0.1
    h[a[..., 3] == 0] = np.nan
    h[(h < -500) | (h > 4500)] = np.nan
    return h.astype("float32")


def fetch_tile(url: str) -> bytes | None:
    """Obsah dlaždice; None = dlaždice není (404, mimo nálet). Přechodná chyba se dvakrát opakuje."""
    import urllib.error
    import urllib.request

    from app.pipeline.fetch_openzu import USER_AGENT

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read(2_000_000)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code < 500 and exc.code != 429 or attempt == 2:
                raise
        except OSError:
            if attempt == 2:
                raise
        time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def rinya_mosaic(
    layer: str, window: tuple[float, float, float, float], *, gsi: bool, zoom: int = RINYA_ZOOM, workers: int = 6,
    fetch=fetch_tile,
) -> tuple[np.ndarray, float, float, float]:
    """Mozaika dlaždic vrstvy přes okno (EPSG:3857) → (výšky s NaN, levý okraj, horní okraj, velikost pixelu)."""
    from concurrent.futures import ThreadPoolExecutor

    x0, y0, x1, y1 = rinya_tile_range(window, zoom)
    tiles = [(x, y) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1)]
    if len(tiles) > RINYA_MAX_TILES:
        raise RuntimeError(f"výřez potřebuje {len(tiles)} dlaždic výšek (strop {RINYA_MAX_TILES})")
    out = np.full(((y1 - y0 + 1) * TILE_PX, (x1 - x0 + 1) * TILE_PX), np.nan, dtype="float32")

    def one(t: tuple[int, int]) -> None:
        raw = fetch(f"{RINYA_TILES}/{layer}/{zoom}/{t[0]}/{t[1]}.png")
        if raw:
            r, c = (t[1] - y0) * TILE_PX, (t[0] - x0) * TILE_PX
            out[r:r + TILE_PX, c:c + TILE_PX] = decode_png(raw, gsi=gsi)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jp_rinya") as ex:
        list(ex.map(one, tiles))
    size = 2 * WEB_HALF / 2**zoom
    return out, -WEB_HALF + x0 * size, WEB_HALF - y0 * size, size / TILE_PX


def window_share(grid: np.ndarray, left: float, top: float, px: float, window) -> float:
    """Podíl platných pixelů mozaiky uvnitř okna."""
    r0, r1 = max(int((top - window[3]) / px), 0), max(math.ceil((top - window[1]) / px), 1)
    c0, c1 = max(int((window[0] - left) / px), 0), max(math.ceil((window[2] - left) / px), 1)
    part = grid[r0:r1, c0:c1]
    return float(np.isfinite(part).mean()) if part.size else 0.0
