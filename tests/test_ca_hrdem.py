"""Kanada: profil, hranice, sonda a výšky HRDEM Mosaic 1 m (NRCan) z COG položek STAC."""

import json

import pytest

from app import countries, source_status
from app.pipeline import elevation_raster as er
from app.pipeline import reference_ca as ca

_HOST = f"https://{ca.CA_ASSET_HOST}/hrdem-mosaic-1m"


def _item(name, bbox, dsm=True):
    assets = {"dtm": {"href": f"{_HOST}/{name}-mosaic-1m-dtm.tif"}}
    if dsm:
        assets["dsm"] = {"href": f"{_HOST}/{name}-mosaic-1m-dsm.tif"}
    return {"id": f"{name}-mosaic-1m", "bbox": bbox, "assets": assets}


def test_profile_and_probe():
    c = countries.load_countries()["CA"]
    assert c.elevation == "ca_hrdem" and c.crs == "UTM-NAD83" and not c.cz_sources and c.status == "beta"
    assert c.job_crs((-75.74, 45.39, -75.72, 45.41)) == "EPSG:26918"  # Ottawa, zóna 18
    assert "ca_hrdem" in er.PROVIDERS and "ca_hrdem" in er.COVERAGE
    p = next(p for p in source_status.PROBES if p.key == "ca_elevation")
    assert p.countries == ("CA",) and p.fatal and p.method == "GET" and p.urls == (ca.CA_ELEVATION_PROBE,)


@pytest.mark.parametrize(
    "bbox,inside",
    [
        ((-75.74, 45.39, -75.72, 45.41), True),  # Ottawa
        ((-79.41, 43.64, -79.39, 43.66), True),  # Toronto
        ((-123.13, 49.27, -123.11, 49.29), True),  # Vancouver
        ((14.40, 50.07, 14.42, 50.09), False),  # Praha
    ],
)
def test_boundary(bbox, inside):
    assert (countries.bbox_share(bbox, countries.load_countries()["CA"]) > 0.9) is inside


def test_parse_items_keeps_only_bucket_tiffs():
    bad = _item("1_1", [0, 0, 1, 1])
    bad["assets"]["dtm"]["href"] = "https://example.com/x-dtm.tif"
    other = _item("2_2", [0, 0, 1, 1])
    other["assets"]["dsm"]["href"] = "http://canelevation-dem.s3.ca-central-1.amazonaws.com/x.tif"
    items = ca.parse_items([bad, other, _item("9_2", [-77, 41, -69, 47], dsm=False)])
    assert [i["id"] for i in items] == ["2_2-mosaic-1m", "9_2-mosaic-1m"]
    assert items[0]["dsm"] == "" and items[1]["dsm"] == ""


def test_index_cache_and_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(ca.settings, "CACHE_DIR", tmp_path)
    calls = []
    page2 = f"{ca.CA_STAC}/collections/{ca.CA_COLLECTION}/items?token=next"

    def fetch(url):
        calls.append(url)
        if url == page2:
            return json.dumps({"features": [_item("8_2", [-82, 41, -75, 47])], "links": []})
        return json.dumps({"features": [_item("9_2", [-77, 41, -69, 47])], "links": [{"rel": "next", "href": page2}]})

    items = ca.ca_index(fetch=fetch)
    assert [i["id"] for i in items] == ["8_2-mosaic-1m", "9_2-mosaic-1m"] and len(calls) == 2
    assert ca.ca_index(fetch=lambda u: pytest.fail("z cache")) == items
    # Ottawa leží na hraně obou čtverců → obě položky, mimo nic
    assert ca.item_urls("dtm", (-75.74, 45.39, -75.72, 45.41), items) == [
        f"{_HOST}/8_2-mosaic-1m-dtm.tif",
        f"{_HOST}/9_2-mosaic-1m-dtm.tif",
    ]
    assert ca.item_urls("dsm", (-60.0, 50.0, -59.9, 50.1), items) == []


def test_stale_index_used_when_stac_down(tmp_path, monkeypatch):
    monkeypatch.setattr(ca.settings, "CACHE_DIR", tmp_path)
    items = ca.ca_index(fetch=lambda u: json.dumps({"features": [_item("9_2", [-77, 41, -69, 47])], "links": []}))

    def down(url):
        raise OSError("503")

    assert ca.ca_index(fetch=down, max_age_days=0) == items
    monkeypatch.setattr(ca.settings, "CACHE_DIR", tmp_path / "prazdna")
    with pytest.raises(OSError):
        ca.ca_index(fetch=down)


def test_provider_reads_dtm_and_dsm(tmp_path, monkeypatch):
    import numpy as np

    monkeypatch.setattr(ca, "ca_index", lambda **k: ca.parse_items([_item("9_2", [-77, 41, -69, 47])]))
    monkeypatch.setattr(er, "_buffered", lambda b, crs, m: (1_520_000, -200_000, 1_521_000, -199_000))
    monkeypatch.setattr(er, "_bounds_in", lambda b, f, t: (-75.74, 45.39, -75.72, 45.41))
    monkeypatch.setattr(er, "sct_valid_mask", lambda src, win: np.ones((2, 2), bool))
    calls = []

    def fake(urls, window, crs, out_dir, prefix, **kw):
        calls.append((urls, crs, prefix))
        return tmp_path / f"{prefix}.vrt"

    monkeypatch.setattr(er, "cog_windows", fake)
    res = er.PROVIDERS["ca_hrdem"]((0, 0, 1, 1), tmp_path)
    assert [c[0][0].rsplit("-", 1)[-1] for c in calls] == ["dtm.tif", "dsm.tif"]
    assert all(c[1] == "EPSG:3979" for c in calls)
    assert res.dtm.name == "ca_hrdem_dtm.vrt" and res.dsm.name == "ca_hrdem_dsm.vrt"


@pytest.mark.parametrize("case", ["no_item", "low_share"])
def test_provider_outside_raises(tmp_path, monkeypatch, case):
    import numpy as np

    items = [] if case == "no_item" else ca.parse_items([_item("9_2", [-77, 41, -69, 47])])
    monkeypatch.setattr(ca, "ca_index", lambda **k: items)
    monkeypatch.setattr(er, "_buffered", lambda b, crs, m: (1_520_000, -200_000, 1_521_000, -199_000))
    monkeypatch.setattr(er, "_bounds_in", lambda b, f, t: (-75.74, 45.39, -75.72, 45.41))
    monkeypatch.setattr(er, "sct_valid_mask", lambda src, win: np.zeros((2, 2), bool))
    monkeypatch.setattr(er, "cog_windows", lambda *a, **k: tmp_path / "x.vrt")
    with pytest.raises(er.ElevationUnavailable):
        er.PROVIDERS["ca_hrdem"]((0, 0, 1, 1), tmp_path)
