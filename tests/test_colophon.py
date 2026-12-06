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
         ["Mapový podklad: Podkladárna · podkladarna.kibos.link", "© ČÚZK · © OpenStreetMap, 2026"]),
        ("cs", "CZ", "Podklad: Podkladárna · ČÚZK · OSM, [rok]", "https://omapic.ulvi.app/",
         ["Mapový podklad: Omapic · omapic.ulvi.app", "© ČÚZK · © OpenStreetMap, 2026"]),
        ("en", "CZ", "Podklad: Podkladárna · ČÚZK · OSM, [rok]", "https://omapic.ulvi.app",
         ["Base map: Omapic · omapic.ulvi.app", "© ČÚZK · © OpenStreetMap, 2026"]),
        ("en", "CH", "Base map: Omapic · © swisstopo · OSM, [year]", "",
         ["Base map: Omapic", "© swisstopo · © OpenStreetMap, 2026"]),
    ],
)
def test_colophon_lines(lang, country, citation, site, expected):
    assert colophon.colophon_lines(
        lang=lang, country_code=country, citation=citation, site_url=site, year=2026
    ) == expected


@pytest.mark.parametrize(
    "lang,preset,scale,interval,symbol_set,expected",
    [
        ("cs", "forest_10k", 10000, 5, "ISOM_2017_10000_cz.omap", "Les · 1 : 10 000 · ekvidistance 5 m · ISOM 2017-2"),
        ("cs", "sprint_2m", 4000, 2.5, "ISSprOM_2019_4000_cz.omap", "Sprint · 1 : 4 000 · ekvidistance 2,5 m · ISSprOM 2019-2"),
        ("en", "mtbo_15k", 15000, 5, "ISMTBOM_2022_15000_cz.omap", "MTBO · 1 : 15 000 · contour interval 5 m · ISMTBOM 2022"),
    ],
)
def test_map_info_line(lang, preset, scale, interval, symbol_set, expected):
    assert colophon.map_info_line(
        lang=lang, preset_id=preset, scale=scale, contour_interval_m=interval, symbol_set=symbol_set
    ) == expected


def test_drawing_extent():
    parts = [
        OomObjectPart(name="a", objects_xml='<coords count="2">-5 10;20 30 18;</coords>', count=1),
        OomObjectPart(name="b", objects_xml='<coords count="1">7 -40;</coords>', count=1),
    ]
    assert colophon.drawing_extent(parts) == (-5, -40, 20, 30)


@pytest.mark.parametrize("preset,scale", [("forest_10k", 10000), ("sprint_4k", 4000), ("mtbo_10k", 10000)])
def test_colophon_box_below_drawing_in_own_part(preset, scale):
    corners = [(-50_000, 40_000), (50_000, 40_000), (50_000, -40_000), (-50_000, -40_000)]
    part = colophon.build_colophon_part(
        corners, preset_id=preset, scale=scale, title="Harrachov",
        info_line="Les · 1 : 10 000", lines=["Mapový podklad: Podkladárna", "© ČÚZK · © OpenStreetMap, 2026"],
        below_y=300_000,
    )
    assert part is not None and part.name == colophon.PART_NAME_CS
    ys = [int(b) for _a, b in re.findall(r"(-?\d+) (-?\d+)(?: \d+)?;", part.objects_xml)]
    assert min(ys) >= 300_000 + colophon.GAP_MM * 1000 - 1  # celý blok pod kresbou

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
    objs = parts[1].findall(".//m:object", ns)
    texts = [o.find("m:text", ns).text for o in objs if o.get("type") == "4"]
    assert texts == ["Harrachov", "Les · 1 : 10 000\nMapový podklad: Podkladárna\n© ČÚZK · © OpenStreetMap, 2026"]
    # Vše vlastními symboly 990.x (pozadí, rámeček, logo, texty) s vlastními barvami na konci sady.
    codes = {root.find(f".//m:symbol[@id='{o.get('symbol')}']", ns).get("code") for o in objs}
    assert len(objs) > 10 and all(c.startswith("990.") for c in codes)
    names = [c.get("name") for c in root.findall(".//m:colors/m:color", ns)]
    assert names[-1] == "Tiráž – pozadí" and not names[0].startswith(("Logo", "Tiráž"))
    assert root.find(".//m:colors", ns).get("count") == str(len(names))
    assert root.find(".//m:symbols", ns).get("count") == str(len(root.findall(".//m:symbols/m:symbol", ns)))
    assert "logo-" not in xml
    # Bez tiráže sada beze změny (kresba mapy i barvy).
    plain_map = build_oom_map_xml(
        map_name="t", scale=scale, ref_x=0, ref_y=0, ref_lat=50, ref_lon=14, declination=0, grivation=0,
        templates=[], preset_id=preset,
        object_parts=[OomObjectPart(name="x", objects_xml='<object type="1" symbol="0"/>', count=1)],
    )
    assert "Tiráž" not in plain_map and "Logo" not in plain_map

    plain = colophon.strip_colophon_part(xml)
    proot = ET.fromstring(plain)
    assert [p.get("name") for p in proot.findall(".//m:parts/m:part", ns)] == ["Mapa"]
    assert proot.find(".//m:parts", ns).get("count") == "1"
    assert colophon.strip_colophon_part(plain) == plain
