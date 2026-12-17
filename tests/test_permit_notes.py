"""Volitelné poznámky k povolení vstupu do terénu v ZIPu (``output_permits``, 4.54.0)."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

import pytest

from app.pipeline import permit_notes as pn
from app.pipeline.package_oom import build_oom_zip

BOUNDS = (0.0, 0.0, 1000.0, 1000.0)  # výřez 1 km²


def _square(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def _fake_ruian(layer, bounds, *, generalize, out_fields="*", offset=0, count=0):
    feats = {
        17: [({"kod": 19, "nazev": "Středočeský kraj"}, _square(-10, -10, 2000, 2000))],
        14: [({"kod": 2105, "nazev": "Beroun"}, _square(-10, -10, 2000, 2000))],
        12: [({"kod": 531057, "nazev": "Srbsko"}, _square(-10, -10, 2000, 2000))],
        7: [
            ({"kod": 1, "nazev": "Srbsko u Berouna"}, _square(0, 0, 600, 1000)),
            ({"kod": 2, "nazev": "Hostim"}, _square(600, 0, 1000, 1000)),
        ],
        40: [({"kod": 9, "nazev": "Český kras", "odkaz": "https://drusop.aopk.gov.cz/x"}, _square(-5, -5, 2000, 2000))],
        52: [({"kod": 7, "nazev": "Malá rezervace", "odkaz": "javascript:alert(1)"}, _square(0, 0, 100, 100))],
        42: [({"kod": 10, "nazev": "Český kras", "subtypkod": 12, "odkaz": ""}, _square(0, 0, 500, 500))],
        60: [({"kod": 8, "nazev": "Dotyk hranou", "odkaz": ""}, _square(999.9, 0, 2000, 1))],
    }
    if layer == 5:
        if offset:
            return {"features": []}
        return {
            "features": [
                {
                    "properties": {
                        "id": 111, "cisloparcely": "12/3", "druhcislovanikod": 2, "druhpozemkukod": 10,
                        "zpusobyvyuzitipozemku": None, "katastralniuzemi": 1, "vymeraparcely": 900000,
                    },
                    "geometry": _square(-100, -100, 600, 1000),
                },
                {
                    "properties": {
                        "id": 222, "cisloparcely": "45", "druhcislovanikod": 1, "druhpozemkukod": 13,
                        "zpusobyvyuzitipozemku": None, "katastralniuzemi": 2, "vymeraparcely": 400000,
                    },
                    "geometry": _square(600, 0, 1000, 1000),
                },
            ],
            "exceededTransferLimit": False,
        }
    return {"features": [{"properties": p, "geometry": g} for p, g in feats.get(layer, [])]}


@pytest.fixture
def report(monkeypatch):
    monkeypatch.setattr(pn, "_ruian_query", _fake_ruian)
    return pn.collect_cz(BOUNDS, "cs")


@pytest.mark.parametrize("options, expected", [({}, False), ({"output_permits": True}, True)])
def test_wanted_default_off(options, expected):
    assert pn.wanted(options) is expected
    assert (pn.start(Path("/nonexistent"), None, options) is None)


def test_collect_cz_shares_contacts_and_no_owner_names(report):
    assert {a["name"] for a in report.admin if a["kind"] == "ku"} == {"Srbsko u Berouna", "Hostim"}
    names = {p["name"] for p in report.protected}
    assert names == {"Český kras", "Český kras – I. zóna", "Malá rezervace"}  # dotyk hranou pod MIN_SHARE vynechán
    rezervace = next(p for p in report.protected if p["kind"] == "pr")
    assert rezervace["link"] == ""  # jen https odkazy
    page = pn.render_html(report)
    assert "AOPK ČR" in page  # PR uvnitř CHKO → AOPK
    assert "Beroun" in page and "Informativní" in page
    assert "12/3" in page and "st. 45" in page
    assert "ZobrazObjekt.aspx?typ=parcela&amp;id=111" in page
    assert "javascript:" not in page
    rows = list(csv.reader(io.StringIO(pn.render_csv(report).lstrip("\ufeff")), delimiter=";"))
    assert rows[0][0] == "katastralni_uzemi" and "vlastnik" not in ";".join(rows[0])
    assert rows[1][2] == "12/3" and rows[1][6] == "600000" and rows[1][7] == "60,00"


def test_failed_layer_is_reported_not_fatal(monkeypatch):
    def boom(layer, *a, **k):
        if layer == 5:
            raise RuntimeError("timeout")
        return _fake_ruian(layer, *a, **k)

    monkeypatch.setattr(pn, "_ruian_query", boom)
    rep = pn.collect_cz(BOUNDS, "en")
    assert rep.failed == ["parcels"] and rep.protected
    assert "incomplete" in pn.render_html(rep)


def _osm_area(aid, **tags):
    return {"type": "area", "id": aid, "tags": tags}


def test_foreign_report_from_osm_with_sampled_shares(monkeypatch):
    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    park = dict(name="Park X", boundary="protected_area", protection_title="Nationalpark",
                operator="Verwaltung", website="https://park.example")
    marker = lambda n: {"type": "p", "id": n}  # noqa: E731
    elements = [_osm_area(1, **park), _osm_area(2, name="Klein", leisure="nature_reserve"), marker(-1)]
    for i in range(4):  # mřížka 2 × 2: park ve 3 bodech, obec ve všech, dvě obce úrovně 8 napůl
        elements.append(_osm_area(10, name="Gemeinde A" if i < 2 else "Gemeinde B", boundary="administrative",
                                  admin_level="8"))
        elements.append(_osm_area(20, name="Land", boundary="administrative", admin_level="4",
                                  **{"name:prefix": "Bundesland"}))
        if i < 3:
            elements.append(_osm_area(1, **park))
        elements.append(marker(i))
    rep = pn.Report(country="AT", lang="en", area_m2=1e6)
    pn.parse_foreign(elements, rep, n=2)
    assert [(p["name"], p["share"]) for p in rep.osm_protected] == [("Park X", 0.75), ("Klein", 0.0)]
    land = next(a for a in rep.osm_admin if a["level"] == 4)
    assert land["share"] == 1.0 and land["title"] == "Bundesland"

    body = json.dumps({"elements": elements}).encode()
    monkeypatch.setattr("app.pipeline.osm_paths.overpass_mirrors", lambda: ["https://overpass.example/api"])
    monkeypatch.setattr(pn.urllib.request, "urlopen", lambda req, timeout=0: Resp(body))
    monkeypatch.setattr(pn, "SAMPLE_N", 2)
    rep = pn.collect_foreign((10.0, 50.0, 10.01, 50.01), "AT", "en")
    page = pn.render_html(rep)
    assert "Nationalpark" in page and "75.0 %" in page and "https://www.bev.gv.at/" in page
    assert "Bundesland" in page and "OpenStreetMap" in page


@pytest.mark.parametrize(
    "lang, names",
    [
        ("cs", {"povoleni/povoleni_terenu.html", "povoleni/parcely.csv"}),
        ("en", {"permits/land_access.html", "permits/parcels.csv"}),
    ],
)
def test_zip_has_permits_folder_only_when_given(tmp_path: Path, report, lang, names):
    report.lang = lang
    src = tmp_path / "permits"
    pn.write_files(report, src)
    kp = tmp_path / "kp"
    kp.mkdir()
    meta = {"label": "test", "scale": 10000, "lang": lang}

    plain = tmp_path / "plain.zip"
    build_oom_zip(kp, plain, zabaged_clean=None, metadata=meta)
    with zipfile.ZipFile(plain) as zf:
        assert not any(n.startswith(("povoleni/", "permits/")) for n in zf.namelist())

    dest = tmp_path / "with.zip"
    build_oom_zip(kp, dest, zabaged_clean=None, metadata=meta, permit_notes_dir=src)
    with zipfile.ZipFile(dest) as zf:
        assert names <= set(zf.namelist())
