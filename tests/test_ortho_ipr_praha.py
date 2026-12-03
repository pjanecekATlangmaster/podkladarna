"""Mimovegetační ortofoto IPR Praha jako podklad v ZIPu (4.44.0)."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from app.pipeline import ortho_ipr_praha as ipr
from app.pipeline.oom_layers import collect_oom_templates


@pytest.mark.parametrize(
    "description, expected",
    [
        ("<p>Rozlišení je 7 cm/px Termíny snímkování: 7.–8. 4. 2026</p>", {"month": 4, "year": 2026, "cm": 7}),
        ("Rozlišení je 5 cm/px  Datumy snímkování: 5.3.2025, 8.3.2025 a 10.3.2025.", {"month": 3, "year": 2025, "cm": 5}),
        ("bez termínu", {}),
    ],
)
def test_parse_survey(description, expected):
    assert ipr.parse_survey(description) == expected


def test_survey_info_takes_newest_description():
    pages = {
        ipr.ITEM_URL: {"description": "Rozlišení je 7 cm/px Termíny snímkování: 7.–8. 4. 2026"},
        ipr.SERVICE_URL + "?f=json": {"description": "Rozlišení je 5 cm/px 10.3.2025"},
    }
    info = ipr.survey_info(lambda url, _t: json.dumps(pages[url]).encode())
    assert info == {"month": 4, "year": 2026, "cm": 7}
    assert ipr.survey_label(info) == "Ortofoto IPR Praha bez listí 4/2026"


@pytest.mark.parametrize(
    "bounds, expected",
    [
        ((-745000, -1046000, -744000, -1045000), True),  # Praha
        ((-760000, -1046000, -758000, -1045000), False),  # západně od obálky
        ((-600000, -1150000, -599000, -1149000), False),  # Brno
    ],
)
def test_covers(bounds, expected):
    assert ipr.covers(bounds) is expected


def _png(alpha: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (40, 40), (10, 20, 30, alpha)).save(buf, "PNG")
    return buf.getvalue()


def test_tile_kind_drops_fully_transparent_png():
    assert ipr._tile_kind(_png(0)) is None
    assert ipr._tile_kind(_png(255)) == "png"
    assert ipr._tile_kind(b"\xff\xd8" + b"x" * 600) == "jpg"


def test_outside_prague_downloads_nothing(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("mimo Prahu se nestahuje")

    monkeypatch.setattr("app.pipeline.reference_layers._http_get_bytes", boom)
    got = ipr.build_ipr_praha_reference((-600000, -1150000, -599000, -1149000), tmp_path / "t.png", tmp_path / "t.pgw", tmp_path)
    assert got == {}


def test_templates_and_readme(tmp_path):
    refs = {}
    for name in ("ipr_praha_ortofoto_r0c0.jpg", "ipr_praha_ortofoto_r0c1.png", "orthophoto.jpg"):
        p = tmp_path / name
        p.write_bytes(b"x")
        refs[p.stem] = p
    (tmp_path / ipr.INFO_NAME).write_text(
        json.dumps({"month": 4, "year": 2026, "cm": 7, "files": ["ipr_praha_ortofoto_r0c0.jpg"]}), encoding="utf-8"
    )
    tpls = [t for t in collect_oom_templates(tmp_path, built_refs=refs) if "IPR" in t.label]
    assert [t.label for t in tpls] == ["Ortofoto IPR Praha bez listí 4/2026 r0c0", "Ortofoto IPR Praha bez listí 4/2026 r0c1"]
    assert all(not t.visible for t in tpls)
    assert tpls[1].relpath == "references/ipr_praha_ortofoto_r0c1.png"

    from app.pipeline.package_oom import oom_readme

    readme = oom_readme({"reference_layers": ["orthophoto.jpg"]}, reference_dir=tmp_path)
    assert "snímkování 4/2026" in readme and "© IPR Praha" in readme and "CC BY 4.0" in readme
    readme_en = oom_readme({"reference_layers": ["orthophoto.jpg"], "lang": "en"}, reference_dir=tmp_path)
    assert "survey 4/2026" in readme_en and "snímkování" not in readme_en
    assert "IPR Praha" not in oom_readme({"reference_layers": ["orthophoto.jpg"]})


def test_ipr_tiles_not_read_as_cuzk_orthophoto(tmp_path):
    """Vegetace a masky čtou jen ``orthophoto*`` – dlaždice IPR do kresby nejdou."""
    from app.pipeline.reference_layers import orthophoto_items

    p = tmp_path / "ipr_praha_ortofoto.jpg"
    p.write_bytes(b"x")
    assert orthophoto_items({"ipr_praha_ortofoto": p}) == []
    assert not list(tmp_path.glob("orthophoto*.jpg"))
