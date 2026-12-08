"""Logo Podkladárny / Omapic (Petr 2026-12-05, varianta H2 „vrstevnice jako dnes“) jako vektor do tiráže .omap.

Stejná kresba jako ``web/static/logo.svg`` (viewBox 0–64, dlaždice 5–59 se zaoblenými rohy): les, jezírko,
vrstevnice ze staršího loga a střelka buzoly. V .omap vlastní barvy a symboly „Logo – …“ (kód 990.x) na konci
sady, aby kresbu mapy neovlivnily; objekty jsou jen v části s tiráží, mapař je smaže spolu s ní.
"""

from __future__ import annotations

import math
import re

from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.geometry.base import BaseGeometry

TILE = (5.0, 5.0, 59.0, 59.0)
TILE_RX = 10.0
LOGO_SIZE_MM = 12.0  # výška dlaždice v mapě (blok tiráže: název + čtyři řádky textu)
# Blok tiráže (mm mapy): okraj, mezera logo–text, písmo názvu a řádků, řádkování.
BOX_PAD_MM = 2.5
BOX_GAP_MM = 3.0
TITLE_MM = 4.2
TEXT_MM = 2.5
TITLE_STEP_MM = 5.6
LINE_STEP_MM = 3.1
BOX_FRAME_MM = 0.25

_INNER = (5.0, 5.0, 0.84375)  # translate(5 5) scale(0.84375) vrstevnic a jezírka
_NEEDLE_ROT = (25.0, 32.0, 34.0)

FOREST = (
    ("light", "M26 -2 C30 12 38 20 48 24 C56 27 60 36 66 40 V-2 Z"),
    ("dark", "M40 -2 C42 8 48 13 56 16 C61 18 63 23 66 26 V-2 Z"),
)
LAKE = "M5 25.5 C7 24 10 24.5 11 26.5 C12 28 13.5 28.5 13.5 30 C13.5 32 11 33 8.5 32.5 C5.5 32 4 30 4 28 C4 27 4.3 26 5 25.5 Z"
CONTOURS = (
    "M9.5 6.3 C12 6.3 13 8 12.6 9.6 C12.2 11.2 10.2 11.6 8.6 11 C7 10.4 6.8 8.6 7.4 7.5 C7.9 6.7 8.6 6.3 9.5 6.3 Z",
    "M3 6 C4 3 9 2 13 4 C16 6 15 10 17 13 C19 16 17 19 13 18 C10 17 9 14 6 13 C3 12 2 9 3 6 Z",
    "M18 -1 C19 4 22 8 22 13 C22 19 18 22 13 21 C8 20 4 17 -1 18",
    "M24 -1 C25 5 27 10 26 16 C25 22 20 25 13 25 C8 25 3 23 -1 24",
    "M-1 34 C6 35 12 30 19 30 C24 29 25 34 23 38 C22 41 15 43 8 42 C4 42 1 42 -1 42",
    "M-1 50 C6 46 12 47 16 51 C19 55 16 59 10 60 C6 61 2 62 -1 63",
    "M51 55.4 C53.5 55.4 55 56.8 54.6 58.4 C54.2 60 52.2 60.6 50.4 60.2 C48.6 59.8 47.6 58.6 48 57.2 C48.4 56 49.6 55.4 51 55.4 Z",
    "M42 58 C42 53 47 50 53 50 C59 50 63 54 63 58 C63 62 58 64 52 64 C46 64 42 62 42 58 Z",
    "M30 66 C32 58 38 50 46 47 C54 44 62 45 66 47",
    "M24 66 C26 56 34 46 44 42 C52 39 60 40 66 41",
)
NEEDLE_RED = "M32 34 L36 34 L32 15 L28 34 Z"
NEEDLE_BLACK = "M32 34 L36 34 L32 53 L28 34 Z"
CENTER = (32.0, 34.0, 2.0)

# (klíč, název, c, m, y, k, r, g, b) – pořadí = pořadí v seznamu barev (první je nahoře).
COLORS = (
    ("frame", "Logo – rámeček", 0, 0, 0, 0.9, 0.11, 0.11, 0.11),
    ("white", "Logo – bílá", 0, 0, 0, 0, 1, 1, 1),
    ("black", "Logo – černá", 0, 0, 0, 0.9, 0.11, 0.11, 0.11),
    ("red", "Logo – červená", 0, 0.9, 0.8, 0.1, 0.84, 0.15, 0.17),
    ("brown", "Logo – vrstevnice", 0, 0.5, 0.85, 0.35, 0.63, 0.35, 0.12),
    ("blue", "Logo – voda", 1, 0.2, 0, 0, 0, 0.64, 0.88),
    ("dark", "Logo – les tmavý", 0.75, 0, 0.9, 0.1, 0.25, 0.69, 0.28),
    ("light", "Logo – les světlý", 0.45, 0, 0.6, 0, 0.55, 0.83, 0.48),
    ("paper", "Tiráž – pozadí", 0, 0, 0, 0, 1, 1, 1),
)
# (klíč symbolu, druh, barva, šířka čáry v jednotkách loga)
SYMBOLS = (
    ("light", "area", "light", 0),
    ("dark", "area", "dark", 0),
    ("blue", "area", "blue", 0),
    ("brown", "line", "brown", 1.0),
    ("red", "area", "red", 0),
    ("black", "area", "black", 0),
    ("white", "area", "white", 0),
    ("outline", "line", "black", 1.2),
    ("frame", "line", "frame", 2.5),
    ("paper", "area", "paper", 0),
    ("box", "line", "frame", -BOX_FRAME_MM),  # záporná šířka = mm mapy
    ("title", "text", "frame", TITLE_MM),
    ("text", "text", "frame", TEXT_MM),
)
_NAMES = {
    "light": "les světlý", "dark": "les tmavý", "blue": "voda", "brown": "vrstevnice", "red": "střelka červená",
    "black": "střelka černá", "white": "střed střelky", "outline": "obrys středu", "frame": "rámeček loga",
    "paper": "pozadí tiráže", "box": "rámeček tiráže", "title": "název mapy", "text": "text tiráže",
}


def symbol_keys() -> list[str]:
    return [k for k, *_ in SYMBOLS]


def _parse_path(d: str) -> list[list[tuple[float, float]]]:
    """Absolutní M/L/H/V/C/Z → seznam lomených čar (Bézier po 12 úsecích); uzavřené končí počátečním bodem."""
    tokens = re.findall(r"[MLHVCZ]|-?\d*\.?\d+", d)
    out: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    i, cmd = 0, ""
    x = y = 0.0
    while i < len(tokens):
        t = tokens[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd == "Z":
                if cur:
                    cur.append(cur[0])
                    out.append(cur)
                cur = []
            continue
        nums = lambda n: [float(v) for v in tokens[i : i + n]]  # noqa: E731
        if cmd == "M":
            if cur:
                out.append(cur)
            x, y = nums(2)
            cur = [(x, y)]
            i += 2
            cmd = "L"
        elif cmd == "L":
            x, y = nums(2)
            cur.append((x, y))
            i += 2
        elif cmd == "H":
            x = nums(1)[0]
            cur.append((x, y))
            i += 1
        elif cmd == "V":
            y = nums(1)[0]
            cur.append((x, y))
            i += 1
        elif cmd == "C":
            x1, y1, x2, y2, x3, y3 = nums(6)
            x0, y0 = x, y
            for k in range(1, 13):
                s = k / 12
                a, b, c, e = (1 - s) ** 3, 3 * s * (1 - s) ** 2, 3 * s * s * (1 - s), s**3
                cur.append((a * x0 + b * x1 + c * x2 + e * x3, a * y0 + b * y1 + c * y2 + e * y3))
            x, y = x3, y3
            i += 6
        else:
            i += 1
    if cur:
        out.append(cur)
    return out


def _inner(pts):
    tx, ty, s = _INNER
    return [(tx + px * s, ty + py * s) for px, py in pts]


def _rotate(pts):
    ang, cx, cy = _NEEDLE_ROT
    a = math.radians(ang)
    ca, sa = math.cos(a), math.sin(a)
    return [(cx + (px - cx) * ca - (py - cy) * sa, cy + (px - cx) * sa + (py - cy) * ca) for px, py in pts]


def _rounded_rect(x0, y0, x1, y1, r, n=8) -> list[tuple[float, float]]:
    pts = []
    for cx, cy, a0 in ((x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0), (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180)):
        for k in range(n + 1):
            a = math.radians(a0 + 90 * k / n)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    pts.append(pts[0])
    return pts


def _circle(cx, cy, r, n=24) -> list[tuple[float, float]]:
    pts = [(cx + r * math.cos(2 * math.pi * k / n), cy + r * math.sin(2 * math.pi * k / n)) for k in range(n)]
    return pts + [pts[0]]


def _polys(geom: BaseGeometry) -> list[list[tuple[float, float]]]:
    if geom.is_empty:
        return []
    parts = getattr(geom, "geoms", [geom])
    return [list(p.exterior.coords) for p in parts if isinstance(p, Polygon) and p.area > 0.05]


def _lines(geom: BaseGeometry) -> list[list[tuple[float, float]]]:
    if geom.is_empty:
        return []
    if isinstance(geom, LineString):
        return [list(geom.coords)]
    if isinstance(geom, MultiLineString):
        return [list(g.coords) for g in geom.geoms]
    return [list(g.coords) for g in getattr(geom, "geoms", []) if isinstance(g, LineString)]


def logo_shapes() -> list[tuple[str, list[tuple[float, float]]]]:
    """(klíč symbolu, souřadnice v jednotkách loga 0–64, y dolů) v pořadí kreslení."""
    tile = Polygon(_rounded_rect(*TILE, TILE_RX))
    out: list[tuple[str, list[tuple[float, float]]]] = []
    for key, d in FOREST:
        for ring in _parse_path(d):
            out += [(key, p) for p in _polys(Polygon(ring).intersection(tile))]
    for ring in _parse_path(LAKE):
        out += [("blue", p) for p in _polys(Polygon(_inner(ring)).intersection(tile))]
    for d in CONTOURS:
        for line in _parse_path(d):
            out += [("brown", ln) for ln in _lines(LineString(_inner(line)).intersection(tile)) if len(ln) >= 2]
    out.append(("red", _rotate(_parse_path(NEEDLE_RED)[0])))
    out.append(("black", _rotate(_parse_path(NEEDLE_BLACK)[0])))
    circle = _circle(*CENTER)
    out.append(("white", circle))
    out.append(("outline", circle))
    out.append(("frame", _rounded_rect(*TILE, TILE_RX)))
    return out


def append_logo_colors_and_symbols(colors_xml: str, symbols_xml: str) -> tuple[str, str, dict[str, int]]:
    """Barvy tiráže nad kresbu (nižší priority) a symboly 990.x na konec sady; vrací {klíč: id symbolu}."""
    m = re.search(r'<colors count="(\d+)"', colors_xml)
    n_colors = int(m.group(1)) if m else len(re.findall(r"<color\b", colors_xml))
    # Nižší priority je v Mapperu nahoře. Barvy tiráže jdou před kresbu, bílé pozadí
    # tak zakryje louku a text zůstane nad ním. Odkazy v sadě i spotcolor v definicích
    # barev jsou indexy do seznamu, takže se posunou o stejný krok. Bez toho by
    # žlutá louka (PMS136) mířila na bílou a v náhledu zbyla jen černá kresba.
    shift = len(COLORS)

    def _shift_attr(xml: str, attrs: str) -> str:
        def _bump(hit: re.Match[str]) -> str:
            value = int(hit.group(2))
            if value < 0:  # -1 = bez barvy, neposouvat
                return hit.group(0)
            return f'{hit.group(1)}="{value + shift}"'

        return re.sub(rf'({attrs})="(-?\d+)"', _bump, xml)

    colors_xml = _shift_attr(colors_xml, "priority|spotcolor")
    symbols_xml = _shift_attr(symbols_xml, "outer_color|inner_color|color")
    prio: dict[str, int] = {}
    color_xml = []
    for i, (key, name, c, mg, yl, k, r, g, b) in enumerate(COLORS):
        prio[key] = i
        color_xml.append(
            f'<color priority="{i}" name="{name}" c="{c}" m="{mg}" y="{yl}" k="{k}" opacity="1">'
            f'<cmyk method="custom"/><rgb method="custom" r="{r}" g="{g}" b="{b}"/></color>'
        )
    colors_xml = re.sub(
        r'(<colors count="\d+"[^>]*>)',
        lambda hit: hit.group(1) + "\n" + "\n".join(color_xml),
        colors_xml,
        count=1,
    )
    colors_xml = re.sub(r'<colors count="\d+"', f'<colors count="{n_colors + len(COLORS)}"', colors_xml, count=1)

    ids = [int(v) for v in re.findall(r'<symbol\b[^>]*?\sid="(\d+)"', symbols_xml)]
    next_id = (max(ids) + 1) if ids else 0
    unit_um = LOGO_SIZE_MM * 1000.0 / (TILE[3] - TILE[1])
    sym_ids: dict[str, int] = {}
    sym_xml = []
    for j, (key, kind, color, width) in enumerate(SYMBOLS):
        sid = next_id + j
        sym_ids[key] = sid
        name = f"Tiráž – {_NAMES.get(key, key)}"
        if kind == "text":
            bold = ' bold="true"' if key == "title" else ""
            sym_xml.append(
                f'<symbol type="8" id="{sid}" code="990.{j + 1}" name="{name}"><text_symbol icon_text="A">'
                f'<font family="Arial" size="{round(width * 1000)}"{bold}/>'
                f'<text color="{prio[color]}" line_spacing="{LINE_STEP_MM / TEXT_MM:.3f}" paragraph_spacing="0" '
                'character_spacing="0" kerning="true"/></text_symbol></symbol>'
            )
            continue
        if kind == "area":
            sym_xml.append(
                f'<symbol type="4" id="{sid}" code="990.{j + 1}" name="{name}">'
                f'<area_symbol inner_color="{prio[color]}" min_area="0" patterns="0"/></symbol>'
            )
        else:
            sym_xml.append(
                f'<symbol type="2" id="{sid}" code="990.{j + 1}" name="{name}">'
                f'<line_symbol color="{prio[color]}" line_width="{round(-width * 1000 if width < 0 else width * unit_um)}" minimum_length="0" '
                'join_style="2" cap_style="1" start_offset="0" end_offset="0" segment_length="0" end_length="0" '
                'show_at_least_one_symbol="true" minimum_mid_symbol_count="0" minimum_mid_symbol_count_when_closed="0" '
                'dash_length="4000" break_length="1000" dashes_in_group="1" in_group_break_length="500" '
                'mid_symbols_per_spot="1" mid_symbol_distance="0"/></symbol>'
            )
    m = re.search(r'<symbols count="(\d+)"', symbols_xml)
    if m:
        symbols_xml = re.sub(
            r'<symbols count="\d+"', f'<symbols count="{int(m.group(1)) + len(SYMBOLS)}"', symbols_xml, count=1
        )
    symbols_xml = symbols_xml.replace("</symbols>", "\n".join(sym_xml) + "\n</symbols>", 1)
    return colors_xml, symbols_xml, sym_ids


def _text_width_mm(text: str, em_mm: float, bold: bool = False) -> float:
    """Odhad šířky textu (DejaVu Sans je o něco širší než Arial, blok raději větší)."""
    try:
        from PIL import ImageFont

        font = ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", 100)
        return font.getlength(text) / 100.0 * em_mm
    except Exception:
        return len(text) * em_mm * (0.62 if bold else 0.56)


def _text_xml(sym, x: float, y: float, text: str) -> str:
    import html

    body = html.escape(text, quote=False)
    return (
        f'<object type="4" symbol="{sym}" h_align="0" v_align="1">'
        f'<coords count="1">{round(x)} {round(y)};</coords><text>{body}</text></object>'
    )


def _rect_coords(x0: float, y0: float, x1: float, y1: float) -> list[tuple[int, int]]:
    return [(round(x0), round(y0)), (round(x1), round(y0)), (round(x1), round(y1)), (round(x0), round(y1))]


def block_size_mm(title: str, lines: list[str]) -> tuple[float, float]:
    """Šířka a výška bloku tiráže v mm mapy."""
    text_x = BOX_PAD_MM + LOGO_SIZE_MM + BOX_GAP_MM
    widths = [_text_width_mm(ln, TEXT_MM) for ln in lines]
    if title:
        widths.append(_text_width_mm(title, TITLE_MM, bold=True))
    w = text_x + (max(widths) if widths else 0) + BOX_PAD_MM
    text_top = BOX_PAD_MM + (TITLE_STEP_MM if title else 0)
    h = max(2 * BOX_PAD_MM + LOGO_SIZE_MM, text_top + len(lines) * LINE_STEP_MM + BOX_PAD_MM - 0.4)
    return w, h


def box_objects_xml(sym_ids: dict, x0: float, y0: float, *, title: str, lines: list[str]) -> tuple[str, int]:
    """Blok tiráže s levým horním rohem v (x0, y0): pozadí, rámeček, logo, název a řádky textu."""
    mm = 1000.0
    w, h = block_size_mm(title, lines)
    text_x = BOX_PAD_MM + LOGO_SIZE_MM + BOX_GAP_MM
    text_top = BOX_PAD_MM + (TITLE_STEP_MM if title else 0)
    rect = _rect_coords(x0, y0, x0 + w * mm, y0 + h * mm)
    objs = [
        f'<object type="1" symbol="{sym_ids["paper"]}"><coords count="5">'
        + ";".join(f"{a} {b}" for a, b in rect) + f";{rect[0][0]} {rect[0][1]} 18;</coords>"
        '<pattern rotation="0"><coord x="0" y="0"/></pattern></object>',
        f'<object type="1" symbol="{sym_ids["box"]}"><coords count="5">'
        + ";".join(f"{a} {b}" for a, b in rect) + f";{rect[0][0]} {rect[0][1]} 18;</coords>"
        '<pattern rotation="0"><coord x="0" y="0"/></pattern></object>',
    ]
    logo_xml, n_logo = logo_objects_xml(sym_ids, x0 + BOX_PAD_MM * mm, y0 + BOX_PAD_MM * mm)
    objs.append(logo_xml)
    if title:
        objs.append(_text_xml(sym_ids["title"], x0 + text_x * mm, y0 + BOX_PAD_MM * mm, title))
    if lines:
        objs.append(_text_xml(sym_ids["text"], x0 + text_x * mm, y0 + text_top * mm, "\n".join(lines)))
    return "\n".join(objs), 2 + n_logo + (1 if title else 0) + (1 if lines else 0)


def logo_objects_xml(sym_ids: dict[str, int], x0: float, y0: float) -> tuple[str, int]:
    """Objekty loga s levým horním rohem dlaždice v (x0, y0) souřadnic mapy (1/1000 mm, y dolů)."""
    unit_um = LOGO_SIZE_MM * 1000.0 / (TILE[3] - TILE[1])
    area_keys = {k for k, kind, _c, _w in SYMBOLS if kind == "area"} - {"paper"}
    objs = []
    for key, pts in logo_shapes():
        mapped = [(round(x0 + (px - TILE[0]) * unit_um), round(y0 + (py - TILE[1]) * unit_um)) for px, py in pts]
        if key in area_keys:
            ring = mapped[:-1] if len(mapped) > 1 and mapped[0] == mapped[-1] else mapped
            if len(ring) < 3:
                continue
            body = ";".join(f"{x} {y}" for x, y in ring) + f";{ring[0][0]} {ring[0][1]} 18;"
            count = len(ring) + 1
        else:
            closed = len(mapped) > 2 and mapped[0] == mapped[-1]
            pts_s = [f"{x} {y}" for x, y in mapped]
            if closed:
                pts_s[-1] += " 18"
            body = ";".join(pts_s) + ";"
            count = len(mapped)
        objs.append(
            f'<object type="1" symbol="{sym_ids[key]}"><coords count="{count}">{body}</coords>'
            '<pattern rotation="0"><coord x="0" y="0"/></pattern></object>'
        )
    return "\n".join(objs), len(objs)


def logo_width_um() -> float:
    return LOGO_SIZE_MM * 1000.0
