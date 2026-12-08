from __future__ import annotations

import html
import re
from pathlib import Path

from app.pipeline.crs_5514 import (
    CRS_EPSG,
    CRS_LABEL,
    CRS_PROJ4,
    GEOGRAPHIC_CRS_PROJ4,
    projected_to_wgs84,
)
from app.pipeline.oom_georef import oom_north_angles
from app.pipeline.oom_import import OomObjectPart
from app.pipeline.oom_layers import OomTemplate
from app.pipeline.oom_symbol_map import display_code
from app.pipeline.symbol_catalog import uses_catalog
from app.pipeline.oom_symbols import (
    colors_and_symbols_xml,
    english_symbol_names,
    drop_symbols_by_id,
    symbol_set_path,
    unhide_symbols_by_id,
    unused_hidden_template_symbol_ids,
)

__all__ = [
    "CRS_LABEL",
    "CRS_PROJ4",
    "GEOGRAPHIC_CRS_PROJ4",
    "build_oom_map_xml",
    "projected_to_wgs84",
    "write_oom_map",
]


def _citation_note(lang: str = "cs") -> str:
    """Citace zdrojů podle země běžícího jobu (licence místních dat vyžadují uvedení zdroje)."""
    from app.pipeline.country_profile import citation

    if lang == "en":
        from app.pipeline.zip_texts_en import citation_en

        return f"Maps made from this base must credit: {citation_en(citation())}"
    return f"Mapa z tohoto podkladu musí uvést: {citation()}"


def _data_notes(lang: str, sprint: bool) -> str:
    """Důsledky stáří a druhu dat země (``app.data_notes``) na konec poznámky; Česko nic."""
    from app import data_notes
    from app.pipeline.country_profile import process_country

    lines = data_notes.text_lines(process_country(), lang, sprint=sprint)
    return "".join(f"\n{html.escape(line)}" for line in lines)


def _made_with_note(lang: str) -> str:
    """Celá reference: tiráž (web, zdroje), verze a den vytvoření; tiráž leží v horním rohu výřezu."""
    from datetime import date

    from app.pipeline.colophon import process_colophon_lines
    from app.settings import APP_VERSION

    lines = " / ".join(process_colophon_lines())
    if lang == "en":
        return html.escape(f"{lines} (version {APP_VERSION}, {date.today().isoformat()}; credits block in the top corner of the area)")
    return html.escape(f"{lines} (verze {APP_VERSION}, {date.today().day}. {date.today().month}. {date.today().year}; tiráž je v horním rohu výřezu)")


def _notes(lang: str, safe_name: str, c101: str, c102: str, *, sprint: bool = False) -> str:
    """Poznámka mapy (Mapa → Poznámky) v jazyce výstupu."""
    if lang == "en":
        return (
            f"Omapic – {safe_name}\n"
            f"{_made_with_note(lang)}\n"
            f"Default view: vector map only. Contours {c101}/{c102} are locked.\n"
            "Switch on base maps (OSM, orthophoto, …) in Templates → Template setup.\n"
            f"{html.escape(_citation_note(lang))}"
            f"{_data_notes(lang, sprint)}"
        )
    from app.pipeline.country_profile import process_cs_intl_url
    from app.pipeline.zip_texts_en import omapic_cs

    cs_intl_url = process_cs_intl_url()  # česky na Omapicu pod značkou Omapic, jinak beze změny
    return (
        f"{omapic_cs('Podkladárna', cs_intl_url)} – {safe_name}\n"
        f"{_made_with_note(lang)}\n"
        f"Výchozí pohled: jen vektorová mapa. Vrstevnice {c101}/{c102} jsou zamčené.\n"
        "PNG podklady (OSM, ortofoto, …) zapni v Šablony → Nastavení šablon.\n"
        f"{html.escape(omapic_cs(_citation_note(), cs_intl_url))}"
        f"{_data_notes(lang, sprint)}"
    )


def _template_xml(tmpl: OomTemplate) -> str:
    # open = načtená v panelu podkladů; visible v <view> řídí kreslení.
    open_attr = "true" if tmpl.loaded else "false"
    fname = html.escape(tmpl.filename)
    relpath = html.escape(tmpl.relpath)
    group_attr = (
        f' group="{tmpl.group}"' if tmpl.group is not None else ""
    )
    if tmpl.kind == "ogr":
        return (
            f'            <template type="OgrTemplate" open="{open_attr}"'
            f' name="{fname}" path="{relpath}" relpath="{relpath}"'
            f' georef="true"{group_attr}/>'
        )
    crs = html.escape(CRS_PROJ4)
    # Online šablona (GDAL WMS .xml / .vrt): Mapper ji otevře jen jako GdalTemplate (Petr 2026-11-08).
    ttype = "GdalTemplate" if tmpl.kind == "gdal" else "TemplateImage"
    return (
        f'            <template type="{ttype}" open="{open_attr}"'
        f' name="{fname}" path="{relpath}" relpath="{relpath}"'
        f' georef="true"{group_attr}>\n'
        f"                <crs_spec>{crs}</crs_spec>\n"
        "            </template>"
    )


def _parts_xml(
    parts: list[OomObjectPart],
    *,
    hidden_parts: list[OomObjectPart] | None = None,
    main_name: str = "Mapa",
) -> tuple[str, int]:
    """Hlavní část current=0; skryté části až za ní (např. pomocné importy)."""
    nonempty = [p for p in parts if p.objects_xml and p.count]
    hidden = [p for p in (hidden_parts or []) if p.objects_xml and p.count]
    if not nonempty and not hidden:
        return (
            '        <parts count="1" current="0">\n'
            f'            <part name="{main_name}">\n'
            '                <objects count="0"/>\n'
            "            </part>\n"
            "        </parts>",
            0,
        )

    blocks: list[str] = []
    total = 0
    if nonempty:
        n = sum(p.count for p in nonempty)
        total += n
        objects_xml = "\n".join(p.objects_xml for p in nonempty)
        blocks.append(
            f'            <part name="{main_name}">\n'
            f'                <objects count="{n}">\n'
            f"{objects_xml}\n"
            "                </objects>\n"
            "            </part>"
        )
    else:
        blocks.append(
            f'            <part name="{main_name}">\n'
            '                <objects count="0"/>\n'
            "            </part>"
        )

    for part in hidden:
        total += part.count
        safe = html.escape(part.name)
        blocks.append(
            f'            <part name="{safe}">\n'
            f'                <objects count="{part.count}">\n'
            f"{part.objects_xml}\n"
            "                </objects>\n"
            "            </part>"
        )

    count = len(blocks)
    body = "\n".join(blocks)
    return (
        f'        <parts count="{count}" current="0">\n'
        f"{body}\n"
        "        </parts>",
        total,
    )


def _normalize_symbol_ids(symbols_xml: str, parts_xml: str) -> tuple[str, str]:
    """Přečísluje <symbol> podle pořadí od 0 a přemapuje všechny odkazy na symboly.

    Mapper očekává ``id="0"``, ``id="1"``, … v pořadí elementů. Regex musí
    matchovat běžnou mezeru před ``id=`` / ``symbol=`` (``\\sid=``, ne
    ``\\s id=`` — to by vyžadovalo dvě mezery a nic nenašlo).
    """
    id_translation: dict[str, str] = {}

    def _map_id(m: re.Match[str]) -> str:
        old = m.group(2)
        new = str(len(id_translation))
        id_translation[old] = new
        return f"{m.group(1)}{new}{m.group(3)}"

    symbols_xml = re.sub(r'(<symbol\b[^>]*?\sid=")(\d+)(")', _map_id, symbols_xml)

    def _map_ref(m: re.Match[str]) -> str:
        old = m.group(2)
        if old == "-1":
            return m.group(0)
        new = id_translation.get(old)
        if new is None:
            raise ValueError(f"Odkaz na neexistující ID symbolu: {old}")
        return f"{m.group(1)}{new}{m.group(3)}"

    ref_re = r'((?:part|object)\b[^>]*?\ssymbol=")(-?\d+)(")'
    symbols_xml = re.sub(ref_re, _map_ref, symbols_xml)
    parts_xml = re.sub(ref_re, _map_ref, parts_xml)
    return symbols_xml, parts_xml


def build_oom_map_xml(
    *,
    map_name: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    ref_lat: float,
    ref_lon: float,
    declination: float,
    grivation: float,
    templates: list[OomTemplate],
    object_parts: list[OomObjectPart] | None = None,
    hidden_object_parts: list[OomObjectPart] | None = None,
    preset_id: str,
) -> str:
    """.omap s kontrolním PNG a editovatelnými objekty mapy."""
    from app.pipeline.country_profile import process_lang

    lang = process_lang()
    set_path = symbol_set_path(preset_id, scale)
    colors_xml, symbols_xml = colors_and_symbols_xml(set_path)
    if lang == "en":
        # Mezinárodní verze: názvy symbolů anglicky (OCAD sady), kódy a vzhled beze změny.
        symbols_xml = english_symbol_names(symbols_xml, set_path)
    templates_xml = "\n".join(_template_xml(t) for t in templates)
    template_refs = "\n".join(
        f'                    <ref template="{i}" visible="{"true" if t.visible else "false"}"'
        f' opacity="{t.opacity:.2f}"/>'
        for i, t in enumerate(templates)
    )
    if template_refs:
        template_refs += "\n"
    parts_xml, _ = _parts_xml(
        object_parts or [],
        hidden_parts=hidden_object_parts,
        main_name="Map" if lang == "en" else "Mapa",
    )
    # Logo v tiráži (colophon): vlastní barvy a symboly na konec sady, kresbu mapy nemění.
    from app.pipeline.colophon import resolve_logo_symbols

    colors_xml, symbols_xml, parts_xml = resolve_logo_symbols(colors_xml, symbols_xml, parts_xml)
    used = set(re.findall(r'<object\b[^>]*\bsymbol="(\d+)"', parts_xml))
    if set_path.name.startswith("ISMTBOM"):
        if uses_catalog(set_path):
            # ISMTBOM 2022: hidden jako v OCADu, odkryjí se jen použité symboly.
            symbols_xml = unhide_symbols_by_id(symbols_xml, used)
        else:
            # Staré ISMTBOM_*.omap: zhasnuté v šabloně a nepoužité (legacy ISSOM, šipky …) pryč.
            symbols_xml = drop_symbols_by_id(
                symbols_xml, unused_hidden_template_symbol_ids(set_path, used)
            )
    # Normalizace ID symbolů: pořadí <symbol> musí odpovídat ID od 0.
    symbols_xml, parts_xml = _normalize_symbol_ids(symbols_xml, parts_xml)
    # Všechny šablony (referenční PNG) leží pod mapou.
    front = len(templates)
    safe_name = html.escape(map_name)
    crs = html.escape(CRS_PROJ4)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<map xmlns="http://openorienteering.org/apps/mapper/xml/v2" version="9">
    <notes>{_notes(lang, safe_name, display_code(preset_id, scale, "101"), display_code(preset_id, scale, "102"), sprint=str(preset_id).startswith("sprint"))}</notes>
    <georeferencing scale="{scale}" auxiliary_scale_factor="1" declination="{declination:.2f}" grivation="{grivation:.2f}">
        <projected_crs id="EPSG">
            <spec language="PROJ.4">{crs}</spec>
            <parameter>{CRS_EPSG}</parameter>
            <ref_point x="{ref_x:.6f}" y="{ref_y:.6f}"/>
        </projected_crs>
        <geographic_crs id="Geographic coordinates">
            <spec language="PROJ.4">{GEOGRAPHIC_CRS_PROJ4}</spec>
            <ref_point_deg lat="{ref_lat:.8f}" lon="{ref_lon:.8f}"/>
        </geographic_crs>
    </georeferencing>
    {colors_xml}
    <barrier version="6" required="0.6.0">
        {symbols_xml}
{parts_xml}
        <templates count="{len(templates)}" first_front_template="{front}">
{templates_xml}
            <defaults meters_per_pixel="0" dpi="0" scale="0"/>
        </templates>
        <view>
            <grid color="#646464" display="0" alignment="0" additional_rotation="0" unit="1" h_spacing="500" v_spacing="500" h_offset="0" snapping_enabled="true"/>
            <map_view zoom="1" position_x="0" position_y="0">
                <map opacity="1" visible="true"/>
                <templates count="{len(templates)}">
{template_refs}                </templates>
            </map_view>
        </view>
    </barrier>
</map>
"""


def write_oom_map(
    dest: Path,
    *,
    map_name: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    ref_lat: float,
    ref_lon: float,
    templates: list[OomTemplate],
    preset_id: str,
    object_parts: list[OomObjectPart] | None = None,
    hidden_object_parts: list[OomObjectPart] | None = None,
    declination: float | None = None,
    grivation: float | None = None,
) -> Path:
    if declination is None or grivation is None:
        declination, grivation = oom_north_angles(ref_x, ref_y)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(
        build_oom_map_xml(
            map_name=map_name,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            ref_lat=ref_lat,
            ref_lon=ref_lon,
            declination=declination,
            grivation=grivation,
            templates=templates,
            object_parts=object_parts,
            hidden_object_parts=hidden_object_parts,
            preset_id=preset_id,
        ),
        encoding="utf-8",
    )
    return dest
