"""Konečný ořez hotových objektů na obdélník výřezu (``aoi_clip``)."""

from __future__ import annotations

import math

import pytest

from app.pipeline.aoi_clip import _Frame, clip_coords, clip_object_parts_to_aoi
from app.pipeline.oom_import import OomObjectPart, convert_polyline_to_curves

SQUARE = [(0, 0), (100_000, 0), (100_000, 100_000), (0, 100_000)]


def _rotated(deg: float) -> list[tuple[float, float]]:
    g = math.radians(deg)
    return [(x * math.cos(g) - y * math.sin(g), x * math.sin(g) + y * math.cos(g)) for x, y in SQUARE]


def _inside(co, corners, tol=3.0) -> bool:
    fr = _Frame(corners)
    return all(not fr.outside(*fr.local(x, y)) or abs(min(fr.local(x, y))) <= tol for x, y, _f in co)


def _curved_area(ring) -> list[tuple[int, int, int]]:
    return [(c[0], c[1], c[2] if len(c) > 2 else 0) for c in convert_polyline_to_curves(ring, closed=True)]


# Louka u rohu výřezu: dlouhé hrany po okraji, převod na křivky vyboulí táhla ven (Ottawa 2026-12-17).
CORNER_MEADOW = [(0, 0), (60_000, 0), (40_000, 30_000), (0, 70_000)]


@pytest.mark.parametrize("deg", [0.0, -12.05])
def test_curved_area_at_corner_stays_inside(deg):
    g = math.radians(deg)
    rot = [(round(x * math.cos(g) - y * math.sin(g)), round(x * math.sin(g) + y * math.cos(g))) for x, y in CORNER_MEADOW]
    co = _curved_area(rot)
    corners = _rotated(deg)
    assert not _inside(co, corners)  # před ořezem táhla mimo výřez
    new = clip_coords(co, _Frame(corners))
    assert new and _inside(new, corners)
    assert new[-1][2] & 2  # plocha zůstává uzavřená


@pytest.mark.parametrize(
    ("co", "expect"),
    [
        # celé uvnitř – beze změny
        ([(10_000, 10_000, 0), (20_000, 10_000, 0), (20_000, 20_000, 0), (10_000, 10_000, 18)], None),
        # celé mimo – objekt pryč
        ([(200_000, 10_000, 0), (300_000, 10_000, 0), (300_000, 20_000, 0), (200_000, 10_000, 18)], []),
    ],
)
def test_inside_unchanged_outside_dropped(co, expect):
    assert clip_coords(co, _Frame(SQUARE)) == expect


def test_curve_along_edge_is_straightened():
    # Křivka po spodní hraně s táhly dovnitř nechala u okraje bílou škvíru.
    co = [(0, 0, 1), (30_000, 5_000, 0), (70_000, 5_000, 0), (100_000, 0, 0), (50_000, 50_000, 0), (0, 0, 18)]
    new = clip_coords(co, _Frame(SQUARE))
    assert new is not None
    assert new[0] == (0, 0, 0) and new[1][:2] == (100_000, 0)


def test_open_line_split_into_parts():
    # Čára vyjde z výřezu a vrátí se: jeden objekt, dvě části (HolePoint mezi nimi, ne na konci).
    co = [(50_000, 50_000, 0), (150_000, 50_000, 0), (150_000, 60_000, 0), (50_000, 60_000, 0)]
    new = clip_coords(co, _Frame(SQUARE))
    assert [c[:2] for c in new] == [(50_000, 50_000), (100_000, 50_000), (100_000, 60_000), (50_000, 60_000)]
    assert [c[2] for c in new] == [0, 16, 0, 0]


def test_parts_xml_rewritten_and_dropped():
    inside = '<object type="1" symbol="3">\n<coords count="2">10 10;20 20;</coords>\n</object>'
    outside = '<object type="1" symbol="3">\n<coords count="2">-500 -500;-600 -600;</coords>\n</object>'
    point = '<object type="0" symbol="4">\n<coords count="1">-900 -900;</coords>\n</object>'
    crossing = '<object type="1" symbol="3">\n<coords count="2">50000 50000;150000 50000;</coords>\n</object>'
    part = OomObjectPart(name="x", objects_xml="\n".join([inside, outside, point, crossing]), count=4)
    stats: dict = {}
    (out,) = clip_object_parts_to_aoi([part], SQUARE, stats=stats)
    assert stats == {"changed": 1, "dropped": 1}
    assert out.count == 3
    assert inside in out.objects_xml and point in out.objects_xml  # body se neořezávají
    assert "-500 -500" not in out.objects_xml
    assert '<coords count="2">50000 50000;100000 50000;</coords>' in out.objects_xml


@pytest.mark.parametrize(
    "co",
    [
        # táhla v sobě (c1 == c2)
        [(-5000, 50000, 0), (20000, 50000, 1), (25000, 50000, 0), (25000, 50000, 0), (30000, 50000, 0)],
        # začátek křivky shodný s předchozím bodem
        [(-5000, 50000, 0), (20000, 50000, 0), (20000, 50000, 1), (25000, 50000, 0), (26000, 50000, 0), (30000, 50000, 0)],
    ],
)
def test_degenerate_curve_kept_whole(co):
    # Shodné body uvnitř křivky se nemažou: CurveStart musí mít za sebou dvě táhla a konec.
    new = clip_coords(co, _Frame(SQUARE))
    i = 0
    while i < len(new):
        if new[i][2] & 1:
            assert i + 3 < len(new)
            i += 3
        i += 1
    assert any(c[2] & 1 for c in new)


def test_piece_end_is_not_curve_start():
    # Křivka končí na vrcholu, za kterým další křivka vede ven: konec kusu nesmí nést CurveStart (Barrandov 102).
    co = [(50_000, 50_000, 1), (70_000, 50_000, 0), (90_000, 50_000, 0), (99_999, 50_000, 1),
          (99_999, 50_000, 0), (100_001, 50_000, 0), (100_001, 50_000, 0)]
    new = clip_coords(co, _Frame(SQUARE))
    assert new and not new[-1][2] & 1
