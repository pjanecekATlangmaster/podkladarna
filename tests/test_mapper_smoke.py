"""Prázdná smoke mapa musí mít čáru, jinak Mapper export v Docker buildu spadne."""

import pytest

from scripts.mapper_smoke import mark_empty_map_xml

_EMPTY = """
<symbol type="2" id="4" code="101.0" name="Základní vrstevnice"/>
<part name="Mapa">
    <objects count="0"/>
</part>
"""


def test_mark_empty_map_inserts_contour_through_origin():
    out = mark_empty_map_xml(_EMPTY)
    assert '<objects count="1">' in out
    assert 'symbol="4"' in out
    assert "-15000 -15000;15000 -15000;15000 15000;-15000 15000;-15000 -15000;" in out
    assert '<objects count="0"/>' not in out


def test_mark_leaves_map_that_already_has_objects():
    xml = '<symbol type="2" id="4" code="101.0"/><objects count="2"/>'
    assert mark_empty_map_xml(xml) == xml


def test_mark_empty_map_without_contour_symbol_fails():
    with pytest.raises(RuntimeError, match="101.0"):
        mark_empty_map_xml('<part name="Mapa"><objects count="0"/></part>')
