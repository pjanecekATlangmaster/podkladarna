"""Mimovegetační ortofoto IPR Praha jako referenční podklad (Petr 2026-12-03, jen podklad v ZIPu, kresbu nemění).

IPR Praha snímkuje Prahu každé jaro bez listí (5–7 cm/px) a ImageServer „poslední snímkování“ ukazuje na stejné
adrese vždy nejnovější nálet. Otevřená data IPR pod CC BY 4.0 (položka ArcGIS Online ve skupině otevřených dat IPR,
licence „CC BY“), citace „© IPR Praha“. Mapař na něm vidí cesty a terén pod korunami.

Stahuje se jen se zapnutými referenčními podklady (``zip_ortho``) a jen když výřez zasahuje do pokrytí služby.
Vegetace, maska zeleně ani jiná kresba ho nečtou (jméno souboru mimo vzor ``orthophoto*``); při výpadku nic
nechybí, ortofoto ČÚZK zůstává. Mimo Prahu služba vrací průhlednost: plně průhledná dlaždice se zahodí,
dlaždice přes hranici Prahy je PNG s průhledností, celé uvnitř JPEG.
"""

from __future__ import annotations

import io
import json
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SERVICE_URL = "https://gs-pub.praha.eu/imgs/rest/services/ort/mimovegetacni_letecke_snimkovani/ImageServer"
# Položka katalogu otevřených dat IPR (popis s termínem snímkování bývá aktuálnější než popis služby).
ITEM_URL = "https://www.arcgis.com/sharing/rest/content/items/58f81453af4143b8be33d7dbab9dd387?f=json"
# Obálka služby v S-JTSK (EPSG:5514); mimo ni se nic nestahuje.
SERVICE_EXTENT_5514 = (-757500.0, -1060000.0, -722500.0, -1034000.0)
FILE_STEM = "ipr_praha_ortofoto"
INFO_NAME = "ipr_praha_ortofoto.json"
LABEL = "Ortofoto IPR Praha bez listí"
LABEL_EN = "IPR Prague leaf-off orthophoto"
ATTRIBUTION_CS = "Ortofoto © IPR Praha (mimovegetační snímkování), CC BY 4.0."
ATTRIBUTION_EN = "Orthophoto © IPR Praha (leaf-off aerial survey), CC BY 4.0."
# ImageServer: maxImageWidth 15000, maxImageHeight 4100.
TILE_MAX_PX = 4000
TILE_WORKERS = 2
_DATE_RE = re.compile(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(20\d\d)")
_RES_RE = re.compile(r"Rozlišení je\s*(\d+)\s*cm")
_TAG_RE = re.compile(r"<[^>]+>")


def covers(bounds_5514) -> bool:
    """Zasahuje výřez do obálky služby?"""
    xmin, ymin, xmax, ymax = bounds_5514
    sx0, sy0, sx1, sy1 = SERVICE_EXTENT_5514
    return xmin < sx1 and xmax > sx0 and ymin < sy1 and ymax > sy0


def parse_survey(description: str) -> dict:
    """``{"month": 4, "year": 2026, "cm": 7}`` z popisu služby / položky (co se najde)."""
    text = _TAG_RE.sub(" ", description or "")
    out: dict = {}
    dates = _DATE_RE.findall(text)
    if dates:
        _day, month, year = dates[-1]
        out["month"], out["year"] = int(month), int(year)
    res = _RES_RE.search(text)
    if res:
        out["cm"] = int(res.group(1))
    return out


def survey_info(get_bytes) -> dict:
    """Termín a rozlišení posledního snímkování: novější z popisu položky katalogu a popisu služby."""
    best: dict = {}
    for url in (ITEM_URL, SERVICE_URL + "?f=json"):
        try:
            info = parse_survey(json.loads(get_bytes(url, 30).decode("utf-8")).get("description") or "")
        except Exception:
            continue
        if info.get("year") and (info["year"], info.get("month", 0)) > (best.get("year", 0), best.get("month", 0)):
            best = info
    return best


def survey_label(info: dict, lang: str = "cs") -> str:
    label = LABEL_EN if lang == "en" else LABEL
    if info.get("year"):
        return f"{label} {info['month']}/{info['year']}" if info.get("month") else f"{label} {info['year']}"
    return label


def export_url(bounds, width: int, height: int) -> str:
    params = {
        "bbox": ",".join(f"{v:.3f}" for v in bounds),
        "bboxSR": "5514",
        "imageSR": "5514",
        "size": f"{width},{height}",
        # JPEG uvnitř Prahy, PNG s průhledností tam, kde dlaždice přesahuje mimo snímkování
        "format": "jpgpng",
        "compressionQuality": "90",
        "f": "image",
    }
    return SERVICE_URL + "/exportImage?" + urllib.parse.urlencode(params)


def _tile_kind(data: bytes) -> str | None:
    """``"jpg"`` / ``"png"`` podle obsahu; ``None`` = chyba nebo dlaždice celá mimo snímkování."""
    if len(data) >= 500 and data[:2] == b"\xff\xd8":
        return "jpg"
    if len(data) >= 100 and data[:8] == b"\x89PNG\r\n\x1a\n":
        import numpy as np
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            if im.mode in ("RGBA", "LA") or "transparency" in im.info:
                alpha = np.asarray(im.convert("RGBA"))[..., 3]
                if not alpha.any():
                    return None
        return "png"
    return None


def build_ipr_praha_reference(
    bounds_5514,
    template_png: Path,
    template_pgw: Path,
    out_dir: Path,
    *,
    log=None,
) -> dict[str, Path]:
    """Dlaždice ortofota IPR do ``out_dir`` (``ipr_praha_ortofoto[_rXcY].jpg|png`` + world file + JSON s termínem).

    Krok stejný jako ortofoto ČÚZK (``_ortho_target_size``). Vrací ``{klíč: soubor}``; selhání kterékoli dlaždice
    smaže vše a vrátí ``{}`` (podklad je navíc, job pokračuje)."""
    from app.pipeline.reference_layers import (
        _http_get_bytes,
        _ortho_target_size,
        _pixel_window_bounds,
        _split_ortho_tiles,
        _write_pgw_for_extent,
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{FILE_STEM}*"):
        old.unlink(missing_ok=True)
    if not covers(bounds_5514):
        return {}
    tw, th, mpp = _ortho_target_size(template_png, template_pgw)
    grid = _split_ortho_tiles(tw, th, TILE_MAX_PX)
    single = len(grid) == 1
    info = survey_info(_http_get_bytes)
    if log:
        log(f"Stahuji {survey_label(info)} ({tw}×{th} px, {mpp:.3f} m/px, {len(grid)} dlaždic)…")

    def _tile(cell):
        r, c, x0, y0, x1, y1 = cell
        tb = _pixel_window_bounds(bounds_5514, tw, th, (x0, y0, x1, y1))
        data = _http_get_bytes(export_url(tb, x1 - x0, y1 - y0))
        kind = _tile_kind(data)
        if kind is None:
            if data[:2] in (b"\xff\xd8", b"\x89P"):
                return None  # celá mimo snímkování
            raise RuntimeError(f"dlaždice r{r}c{c}: neplatná odpověď")
        stem = FILE_STEM if single else f"{FILE_STEM}_r{r}c{c}"
        path = out_dir / f"{stem}.{kind}"
        path.write_bytes(data)
        _write_pgw_for_extent(path.with_suffix(".jgw" if kind == "jpg" else ".pgw"), *tb, x1 - x0, y1 - y0)
        return stem, path

    built: dict[str, Path] = {}
    try:
        with ThreadPoolExecutor(max_workers=min(TILE_WORKERS, len(grid)), thread_name_prefix="ipr-ortho") as pool:
            for got in pool.map(_tile, grid):
                if got:
                    built[got[0]] = got[1]
    except Exception:
        for old in out_dir.glob(f"{FILE_STEM}*"):
            old.unlink(missing_ok=True)
        raise
    if not built:
        if log:
            log("Ortofoto IPR Praha: výřez je mimo snímkované území")
        return {}
    meta = {**info, "mpp": mpp, "files": sorted(p.name for p in built.values())}
    (out_dir / INFO_NAME).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    if log:
        log(f"Ortofoto IPR Praha: {len(built)} dlaždic")
    return built


def _load_info(reference_dir: Path | None) -> dict | None:
    path = Path(reference_dir) / INFO_NAME if reference_dir else None
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def template_label(reference_dir: Path | None, lang: str = "cs") -> str:
    """Název šablony v .omap s termínem snímkování (z JSON vedle dlaždic)."""
    return survey_label(_load_info(reference_dir) or {}, lang)


def readme_text(reference_dir: Path | None, lang: str = "cs") -> str:
    """Odstavec do README_OOM o ortofotu IPR (prázdný, když ve výřezu není)."""
    meta = _load_info(reference_dir)
    if meta is None:
        return ""
    when = f"{meta['month']}/{meta['year']}" if meta.get("month") and meta.get("year") else str(meta.get("year") or "?")
    files = ", ".join(meta.get("files") or [])
    if lang == "en":
        return (
            f"Prague leaf-off orthophoto (IPR Praha, survey {when}; base layer for mappers, not used for drawing)\n"
            f"- {files}\n"
            "Paths and terrain under the tree crowns, state of the latest spring survey; outside Prague transparent.\n"
            f"{ATTRIBUTION_EN}\n"
        )
    return (
        f"Ortofoto Prahy bez listí (IPR Praha, snímkování {when}; podklad pro mapaře, kresba ho nepoužívá)\n"
        f"- {files}\n"
        "Cesty a terén pod korunami, stav z posledního jarního snímkování; mimo Prahu průhledné.\n"
        f"{ATTRIBUTION_CS}\n"
    )
