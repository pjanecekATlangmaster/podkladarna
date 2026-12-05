"""Tiráž mapy v .omap: odkaz na Podkladárnu / Omapic a povinné zdroje dat (Petr 2026-12-05).

Hotové OB mapy mají tiráž v rámečku („Mapové podklady: …“). Náš .omap rámeček nemá, proto blok leží pod
vybraným výřezem mimo kresbu (pod přesahem stahovaných dat) v samostatné části mapy; mapař ho přetáhne
do svého rámečku nebo část smaže. Text symbolem 902.0 „Text 8 pt“, který mají všechny sady. Kresba se nemění.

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
TEXT_SYMBOL_CODE = "902.0"  # Text 8 pt (ISOM, ISSprOM, ISMTBOM 2022 *_cz.omap)
# Odstup od výřezu: přesah polohopisu (fetch_openzu.VECTOR_FETCH_BUFFER_M 80 m) + rezerva.
GAP_M = 110.0
CZ_WEB_HOST = "podkladarna.kibos.link"
# Adresa mezinárodní domény běžícího jobu (i anglicky zadaného), nastavuje country_profile.set_process_country.
JOB_SITE_URL_ENV = "PODKLADARNA_JOB_SITE_URL"
# Logo vlevo od textu (colophon_logo, 8 mm) + mezera 2 mm; zástupné symboly objektů loga.
LOGO_TEXT_OFFSET_UM = 10_000
LOGO_SYMBOL_PREFIX = "logo-"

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


def text_object_xml(symbol_index: int, x: int, y: int, lines: list[str]) -> str:
    """Textový objekt Mapperu ukotvený vlevo nahoře (h_align 0 = vlevo, v_align 1 = nahoře)."""
    text = html.escape("\n".join(lines), quote=False)
    return (
        f'<object type="4" symbol="{symbol_index}" h_align="0" v_align="1">'
        f'<coords count="1">{int(x)} {int(y)};</coords><text>{text}</text></object>'
    )


def build_colophon_part(
    aoi_corners_map: list[tuple[int, int]],
    *,
    preset_id: str,
    scale: int,
    lines: list[str] | None = None,
    lang: str = "cs",
    with_logo: bool = True,
) -> OomObjectPart | None:
    """Část mapy s tiráží pod výřezem (``aoi_corners_map`` = rohy výřezu v souřadnicích mapy, y dolů)."""
    from app.pipeline.oom_symbol_map import _code_to_index
    from app.pipeline.oom_symbols import symbol_set_path

    if not aoi_corners_map:
        return None
    index = _code_to_index(symbol_set_path(preset_id, scale)).get(TEXT_SYMBOL_CODE)
    if index is None:
        return None
    lines = [ln for ln in (lines if lines is not None else process_colophon_lines()) if ln]
    if not lines:
        return None
    gap = GAP_M * 1_000_000.0 / float(scale)  # metry v terénu → 1/1000 mm mapy
    x = min(c[0] for c in aoi_corners_map)
    y = max(c[1] for c in aoi_corners_map) + gap
    objects = [text_object_xml(index, round(x + LOGO_TEXT_OFFSET_UM), round(y), lines)]
    count = 1
    if with_logo:
        from app.pipeline import colophon_logo

        # Symboly loga doplní až build_oom_map_xml (vlastní barvy na konci sady); tady zástupné klíče.
        logo_xml, n = colophon_logo.logo_objects_xml(
            {k: f"{LOGO_SYMBOL_PREFIX}{k}" for k, *_ in colophon_logo.SYMBOLS}, x, y
        )
        objects.append(logo_xml)
        count += n
    return OomObjectPart(
        name=PART_NAME_EN if lang == "en" else PART_NAME_CS,
        objects_xml="\n".join(objects),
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
