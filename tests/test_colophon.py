"""Tiráž v .omap: text, umístění pod výřezem, samostatná část a náhled bez ní."""

import re
import xml.etree.ElementTree as ET

import pytest

from app.pipeline import colophon
from app.pipeline.build_oom_map import build_oom_map_xml
from app.pipeline.oom_import import OomObjectPart


@pytest.mark.parametrize(
    "lang,country,citation,site,expected",
    [
        ("cs", "CZ", "Podklad: Podkladárna · ČÚZK · OSM, [rok]", "",
         ["Mapový podklad: Podkladárna · podkladarna.kibos.link", "© ČÚZK · © OpenStreetMap openstreetmap.org/copyright, 2026"]),
        ("cs", "CZ", "Podklad: Podkladárna · ČÚZK · OSM, [rok]", "https://omapic.ulvi.app/",
         ["Mapový podklad: Omapic · omapic.ulvi.app", "© ČÚZK · © OpenStreetMap openstreetmap.org/copyright, 2026"]),
        ("en", "CZ", "Podklad: Podkladárna · ČÚZK · OSM, [rok]", "https://omapic.ulvi.app",
         ["Base map: Omapic · omapic.ulvi.app", "© ČÚZK · © OpenStreetMap openstreetmap.org/copyright, 2026"]),
        ("en", "CH", "Base map: Omapic · © swisstopo · OSM, [year]", "",
         ["Base map: Omapic", "© swisstopo · © OpenStreetMap openstreetmap.org/copyright, 2026"]),
    ],
)
def test_colophon_lines(lang, country, citation, site, expected):
    assert colophon.colophon_lines(
        lang=lang, country_code=country, citation=citation, site_url=site, year=2026
    ) == expected


@pytest.mark.parametrize("preset,scale", [("forest_10k", 10000), ("sprint_4k", 4000), ("mtbo_10k", 10000)])
def test_colophon_part_below_aoi_and_outside_main_part(preset, scale):
    corners = [(-50_000, 40_000), (50_000, 40_000), (50_000, -40_000), (-50_000, -40_000)]
    part = colophon.build_colophon_part(
        corners, preset_id=preset, scale=scale, lines=["Mapový podklad: Podkladárna", "© ČÚZK · © OSM, 2026"]
    )
    assert part is not None and part.name == colophon.PART_NAME_CS
    x, y = map(int, re.search(r"<coords count=\"1\">(-?\d+) (-?\d+);", part.objects_xml).groups())
    assert x == -50_000
    assert y > 40_000 + colophon.GAP_M * 1_000_000 / scale - 1  # pod výřezem i s přesahem dat

    xml = build_oom_map_xml(
        map_name="t", scale=scale, ref_x=0, ref_y=0, ref_lat=50, ref_lon=14, declination=0, grivation=0,
        templates=[], preset_id=preset,
        object_parts=[OomObjectPart(name="x", objects_xml='<object type="1" symbol="0"/>', count=1)],
        hidden_object_parts=[part],
    )
    root = ET.fromstring(xml)
    ns = {"m": "http://openorienteering.org/apps/mapper/xml/v2"}
    parts = root.findall(".//m:parts/m:part", ns)
    assert [p.get("name") for p in parts] == ["Mapa", colophon.PART_NAME_CS]
    text_obj = parts[1].find(".//m:object", ns)
    assert text_obj.get("type") == "4"
    assert text_obj.find("m:text", ns).text == "Mapový podklad: Podkladárna\n© ČÚZK · © OSM, 2026"
    sym = root.find(f".//m:symbol[@id='{text_obj.get('symbol')}']", ns)
    assert sym.get("code") == colophon.TEXT_SYMBOL_CODE and sym.get("type") == "8"
    assert 'is_hidden="true"' not in ET.tostring(sym, encoding="unicode")

    plain = colophon.strip_colophon_part(xml)
    proot = ET.fromstring(plain)
    assert [p.get("name") for p in proot.findall(".//m:parts/m:part", ns)] == ["Mapa"]
    assert proot.find(".//m:parts", ns).get("count") == "1"
    assert colophon.strip_colophon_part(plain) == plain
