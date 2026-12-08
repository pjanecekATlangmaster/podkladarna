"""Tiráž v .omap: text, umístění v horním rohu výřezu, samostatná část a náhled bez ní."""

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


def _spot_name(colors: list[ET.Element], color: ET.Element) -> str:
    comp = color.find("spotcolors/component")
    assert comp is not None
    return colors[int(comp.get("spotcolor"))].get("name")


def test_colophon_keeps_meadow_and_black_spot_colors():
    """Barvy tiráže se vkládají na začátek seznamu. Louka i černá jsou příměs spot barvy,
    odkaz musí pořád mířit na PMS žlutou a procesní černou, ne na barvu, která tam
    seděla před vložením."""
    from app.pipeline.colophon_logo import append_logo_colors_and_symbols
    from app.pipeline.oom_symbols import colors_and_symbols_xml, symbol_set_path

    colors_xml, symbols_xml = colors_and_symbols_xml(symbol_set_path("forest_10k", 10000))
    before = list(ET.fromstring(colors_xml))
    yellow_spot = _spot_name(before, next(c for c in before if c.get("name") == "Yellow"))
    black_spot = _spot_name(before, next(c for c in before if c.get("name") == "Black"))

    new_colors, new_symbols, _ids = append_logo_colors_and_symbols(colors_xml, symbols_xml)
    after = list(ET.fromstring(new_colors))
    assert _spot_name(after, next(c for c in after if c.get("name") == "Yellow")) == yellow_spot
    assert _spot_name(after, next(c for c in after if c.get("name") == "Black")) == black_spot

    meadow = next(s for s in ET.fromstring(new_symbols) if s.get("code") == "401.0")
    index = int(meadow.find("area_symbol").get("inner_color"))
    assert after[index].get("name") == "Yellow"
    assert int(after[index].get("priority")) == index


def test_drawing_extent():
    parts = [
        OomObjectPart(name="a", objects_xml='<coords count="2">-5 10;20 30 18;</coords>', count=1),
        OomObjectPart(name="b", objects_xml='<coords count="1">7 -40;</coords>', count=1),
    ]
    assert colophon.drawing_extent(parts) == (-5, -40, 20, 30)


def _box_pairs(xml: str) -> list[tuple[int, int]]:
    return [(int(a), int(b)) for a, b in re.findall(r"(-?\d+) (-?\d+)(?: \d+)?;", xml)]


def _at_top_outside(corners, pairs, *, right: bool) -> None:
    """Blok je vlevo nebo vpravo nahoře a celý mimo kresbu."""
    from shapely.geometry import Polygon, box

    inset = round(colophon.INSET_MM * 1000)
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    min_x = min(x for x, _y in pairs)
    min_y = min(y for _x, y in pairs)
    max_x = max(x for x, _y in pairs)
    max_y = max(y for _x, y in pairs)
    if right:
        assert abs(max_x - (max(xs) - inset)) <= 1
    else:
        assert abs(min_x - (min(xs) + inset)) <= 1
    poly = Polygon(corners)
    if not poly.is_valid:
        poly = poly.buffer(0)
    assert not poly.intersects(box(min_x, min_y, max_x, max_y))
    # V klínu, nebo výš nad mapou. Dolů do kresby se neposouvá.
    assert min_y <= min(ys) + inset


@pytest.mark.parametrize("preset,scale", [("forest_10k", 10000), ("sprint_4k", 4000), ("mtbo_10k", 10000)])
def test_colophon_box_inside_top_corner(preset, scale):
    # y dolů: horní hrana je y = -50 000.
    corners = [(-80_000, 50_000), (80_000, 50_000), (80_000, -50_000), (-80_000, -50_000)]
    kw = dict(
        preset_id=preset, scale=scale, title="Harrachov", info_line="Les · 1 : 10 000",
        lines=["Mapový podklad: Podkladárna", "© ČÚZK · © OpenStreetMap, 2026"],
    )
    part = colophon.build_colophon_part(corners, grivation_deg=4.0, **kw)
    assert part is not None and part.name == colophon.PART_NAME_CS
    pairs = _box_pairs(part.objects_xml)
    _at_top_outside(corners, pairs, right=False)
    # Malý rovný výřez nemá bílý klín, tiráž je celá nad ním.
    assert max(y for _x, y in pairs) < min(p[1] for p in corners)

    right = colophon.build_colophon_part(corners, grivation_deg=-4.0, **kw)
    _at_top_outside(corners, _box_pairs(right.objects_xml), right=True)

    # Velký nakloněný výřez: klín stačí, tiráž zůstane v obdélníku mapy.
    import math

    big = [(-400_000, 250_000), (400_000, 250_000), (400_000, -250_000), (-400_000, -250_000)]
    g = math.radians(8)
    rotated = [
        (round(x * math.cos(g) - y * math.sin(g)), round(x * math.sin(g) + y * math.cos(g)))
        for x, y in big
    ]
    tilted = colophon.build_colophon_part(rotated, grivation_deg=4.0, **kw)
    tilted_pairs = _box_pairs(tilted.objects_xml)
    _at_top_outside(rotated, tilted_pairs, right=False)
    assert min(y for _x, y in tilted_pairs) >= min(p[1] for p in rotated)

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
    colors = root.findall(".//m:colors/m:color", ns)
    names = [c.get("name") for c in colors]
    paper = next(int(c.get("priority")) for c in colors if c.get("name") == "Tiráž – pozadí")
    frame = next(int(c.get("priority")) for c in colors if c.get("name") == "Logo – rámeček")
    map_prios = [int(c.get("priority")) for c in colors if not c.get("name", "").startswith(("Logo", "Tiráž"))]
    assert frame < paper < min(map_prios)  # bílé pozadí nad kresbou, text a rámeček nad ním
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
