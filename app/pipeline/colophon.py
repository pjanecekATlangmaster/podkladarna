"""Tiráž mapy v .omap: odkaz na Podkladárnu / Omapic a povinné zdroje dat (Petr 2026-12-05).

Hotové OB mapy mají tiráž v rámečku (název, měřítko, ekvidistance, specifikace, „Mapové podklady: …“). Náš .omap
rámeček nemá, proto blok s černým rámečkem a bílým pozadím leží uvnitř vybraného výřezu v horním rohu
(při záporné deklinaci vpravo), aby nezvětšil mapu. Mapař ho přetáhne do svého rámečku nebo část smaže.
Logo, texty, rámeček a pozadí mají vlastní barvy a symboly 990.x na konci sady (colophon_logo). Kresba se nemění.

Podkladárna delší s odkazem na web, zdroje nejkratší („© ČÚZK · © OpenStreetMap“, CC BY 4.0 a ODbL je
vyžadují); na Omapicu značka Omapic s adresou webu a citace zdrojů země (licence chtějí přesné znění).
"""

from __future__ import annotations

import html
import os
import re
from datetime import date

from app.pipeline.oom_import import OomObjectPart

# Název části mapy s tiráží (oom_preview ji před exportem náhledu vynechá).
PART_NAME_CS = "Tiráž (Podkladárna)"
PART_NAME_EN = "Credits (Omapic)"
PART_NAMES = (PART_NAME_CS, PART_NAME_EN)
# Odsazení bloku od rohu výřezu (mm mapy). Blok leží celý uvnitř, mapu nezvětší.
INSET_MM = 2.0
CZ_WEB_HOST = "podkladarna.kibos.link"
# Adresa mezinárodní domény běžícího jobu (i anglicky zadaného), nastavuje country_profile.set_process_country.
JOB_SITE_URL_ENV = "PODKLADARNA_JOB_SITE_URL"
# Zástupné symboly objektů bloku (skutečné symboly doplní build_oom_map_xml, viz resolve_logo_symbols).
LOGO_SYMBOL_PREFIX = "logo-"
_MAP_TYPE = {"cs": {"sprint": "Sprint", "mtbo": "MTBO", "les": "Les"}, "en": {"sprint": "Sprint", "mtbo": "MTBO", "les": "Forest"}}
_SPEC = (("ISSprOM", "ISSprOM 2019-2"), ("ISMTBOM", "ISMTBOM 2022"), ("ISOM", "ISOM 2017-2"))
_COORD_RE = re.compile(r"(-?\d+) (-?\d+)(?: \d+)?;")

# OSMF Attribution Guidelines: stačí „© OpenStreetMap“ (zkratka „OSM“ ne). Reference a copyright podle
# použitých zdrojů doplní mapař do své mapy (Petr 2026-12-05: náš .omap se netiskne).
_OSM_CREDIT = "© OpenStreetMap"
_CZ_SOURCES = {"cs": f"© ČÚZK · {_OSM_CREDIT}, {{year}}", "en": f"© ČÚZK · {_OSM_CREDIT}, {{year}}"}
_CITATION_HEAD_RE = re.compile(r"^\s*(Podklad: Podkladárna|Base map: Omapic)\s*(\([^)]*\))?\s*·\s*")


def _host(url: str) -> str:
    return re.sub(r"^https?://", "", str(url or "")).strip().rstrip("/")


def colophon_lines(
    *,
    lang: str,
    country_code: str,
    citation: str,
    site_url: str = "",
    year: int | None = None,
) -> list[str]:
    """Dva řádky tiráže: kdo podklad vyrobil (s webem) a povinné zdroje dat.

    ``site_url`` = adresa Omapicu (mezinárodní doména); prázdná u české Podkladárny (česky)
    a u anglického jobu bez domény (API) – pak jen značka.
    """
    yr = str(year or date.today().year)
    host = _host(site_url)
    if lang == "en":
        head = "Base map: Omapic" + (f" · {host}" if host else "")
    elif host:
        head = f"Mapový podklad: Omapic · {host}"
    else:
        head = f"Mapový podklad: Podkladárna · {CZ_WEB_HOST}"
    if country_code == "CZ":
        sources = _CZ_SOURCES["en" if lang == "en" else "cs"].format(year=yr)
    else:
        sources = _CITATION_HEAD_RE.sub("", str(citation or "")).strip()
        sources = sources.replace("[year]", yr).replace("[rok]", yr)
        if "OpenStreetMap" not in sources:
            sources = re.sub(r"(?:©\s*)?\bOSM\b", _OSM_CREDIT, sources, count=1)
    return [head, sources] if sources else [head]


def process_colophon_lines() -> list[str]:
    """Řádky tiráže pro běžící job (země, jazyk a doména z proměnných procesu)."""
    from app.pipeline.country_profile import (
        JOB_COUNTRY_ENV,
        citation,
        process_cs_intl_url,
        process_lang,
    )
    from app.countries import DEFAULT_COUNTRY

    lang = process_lang()
    site = process_cs_intl_url() if lang == "cs" else os.environ.get(JOB_SITE_URL_ENV, "")
    return colophon_lines(
        lang=lang,
        country_code=os.environ.get(JOB_COUNTRY_ENV) or DEFAULT_COUNTRY,
        citation=citation(),
        site_url=site,
    )


def map_info_line(*, lang: str, preset_id: str, scale: int, contour_interval_m: float | None, symbol_set: str = "") -> str:
    """„Les · 1 : 10 000 · ekvidistance 5 m · ISOM 2017-2“ (anglicky „Forest · 1:10 000 · contour interval 5 m …“)."""
    pid = str(preset_id)
    kind = "sprint" if pid.startswith("sprint") else "mtbo" if pid.startswith("mtbo") else "les"
    lang = "en" if lang == "en" else "cs"
    parts = [_MAP_TYPE[lang][kind], f"1 : {int(scale):,}".replace(",", " ")]
    if contour_interval_m:
        iv = f"{float(contour_interval_m):g}".replace(".", "," if lang == "cs" else ".")
        parts.append(f"ekvidistance {iv} m" if lang == "cs" else f"contour interval {iv} m")
    spec = next((label for key, label in _SPEC if key in symbol_set), "")
    if spec:
        parts.append(spec)
    return " · ".join(parts)


def drawing_extent(parts) -> tuple[int, int, int, int] | None:
    """(min x, min y, max x, max y) souřadnic všech objektů částí (1/1000 mm mapy)."""
    box = None
    for part in parts or []:
        pairs = _COORD_RE.findall(part.objects_xml or "")
        if not pairs:
            continue
        xs = [int(a) for a, _b in pairs]
        ys = [int(b) for _a, b in pairs]
        cur = (min(xs), min(ys), max(xs), max(ys))
        box = cur if box is None else (min(box[0], cur[0]), min(box[1], cur[1]), max(box[2], cur[2]), max(box[3], cur[3]))
    return box


def _place_inside(
    corners: list[tuple[int, int]],
    width: float,
    height: float,
    *,
    right: bool,
) -> tuple[float, float]:
    """Levý horní roh bloku tak, aby obdélník ``width``×``height`` ležel ve výřezu.

    ``right``: blok co nejvíc vpravo (záporná deklinace). Jinak vlevo. Vždy co nejvýš.
    """
    from shapely.affinity import translate
    from shapely.geometry import Polygon

    poly = Polygon(corners)
    if not poly.is_valid:
        poly = poly.buffer(0)
    inset = INSET_MM * 1000.0
    shrunk = poly.buffer(-inset, join_style="mitre")
    if not shrunk.is_empty:
        poly = shrunk
    feasible = poly
    for dx, dy in ((width, 0.0), (0.0, height), (width, height)):
        feasible = feasible.intersection(translate(poly, xoff=-dx, yoff=-dy))
    if not feasible.is_empty and feasible.area > 0:
        geoms = [feasible] if feasible.geom_type == "Polygon" else list(feasible.geoms)
        pts = [c for g in geoms for c in g.exterior.coords]
        if right:
            return max(pts, key=lambda p: (p[0], -p[1]))[:2]
        return min(pts, key=lambda p: (p[1], p[0]))[:2]
    pts = list(Polygon(corners).exterior.coords)
    if right:
        x, y = max(pts, key=lambda p: (p[0], -p[1]))
        return x - width, y
    return min(pts, key=lambda p: (p[1], p[0]))[:2]


def build_colophon_part(
    aoi_corners_map: list[tuple[int, int]],
    *,
    preset_id: str,
    scale: int,
    lines: list[str] | None = None,
    lang: str = "cs",
    title: str = "",
    info_line: str = "",
    grivation_deg: float = 0.0,
) -> OomObjectPart | None:
    """Blok tiráže uvnitř výřezu, v horním rohu, s bílým pozadím nad kresbou.

    ``aoi_corners_map`` = rohy výřezu v souřadnicích mapy (y dolů). Při záporné
    deklinaci (``grivation_deg`` < 0) je blok vpravo, jinak vlevo. Mapu nezvětší.
    """
    del preset_id, scale  # symboly i rozměry jsou v mm mapy, na sadě nezávisí
    from app.pipeline import colophon_logo

    if not aoi_corners_map:
        return None
    lines = [ln for ln in (lines if lines is not None else process_colophon_lines()) if ln]
    if not lines:
        return None
    small = [ln for ln in [info_line, *lines] if ln]
    width_mm, height_mm = colophon_logo.block_size_mm(title.strip(), small)
    x, y = _place_inside(
        aoi_corners_map, width_mm * 1000.0, height_mm * 1000.0, right=grivation_deg < 0
    )
    keys = {k: f"{LOGO_SYMBOL_PREFIX}{k}" for k in colophon_logo.symbol_keys()}
    objects_xml, count = colophon_logo.box_objects_xml(keys, x, y, title=title.strip(), lines=small)
    return OomObjectPart(
        name=PART_NAME_EN if lang == "en" else PART_NAME_CS,
        objects_xml=objects_xml,
        count=count,
    )


def resolve_logo_symbols(colors_xml: str, symbols_xml: str, parts_xml: str) -> tuple[str, str, str]:
    """Má-li mapa objekty loga (zástupné symboly), doplní jeho barvy a symboly a odkazy přečísluje."""
    if f'symbol="{LOGO_SYMBOL_PREFIX}' not in parts_xml:
        return colors_xml, symbols_xml, parts_xml
    from app.pipeline import colophon_logo

    colors_xml, symbols_xml, ids = colophon_logo.append_logo_colors_and_symbols(colors_xml, symbols_xml)
    parts_xml = re.sub(
        r'symbol="' + re.escape(LOGO_SYMBOL_PREFIX) + r'(\w+)"', lambda m: f'symbol="{ids[m.group(1)]}"', parts_xml
    )
    return colors_xml, symbols_xml, parts_xml


_PART_RE = re.compile(
    r"\s*<part name=\"(?:" + "|".join(re.escape(html.escape(n)) for n in PART_NAMES) + r")\">.*?</part>",
    re.S,
)


def strip_colophon_part(omap_xml: str) -> str:
    """.omap bez části s tiráží (náhled webu a georef PNG počítají výřez jen z kresby)."""
    new, n = _PART_RE.subn("", omap_xml, count=1)
    if not n:
        return omap_xml
    return re.sub(
        r'<parts count="(\d+)"',
        lambda m: f'<parts count="{max(int(m.group(1)) - 1, 1)}"',
        new,
        count=1,
    )
