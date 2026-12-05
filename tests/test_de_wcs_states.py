"""Německé země s DGM1 + DOM1 z WCS 2.0.1 (``reference_de_states``): dlaždice, multipart odpověď, provider."""

from __future__ import annotations

import pytest
from pathlib import Path

from app.pipeline import elevation_raster as er
from app.pipeline.reference_de_states import DE_WCS_STATES, elevation_probe, ortho_probe, sn_zip_url, wcs_coverage_url


def test_every_state_is_a_country_with_provider_and_probes():
    from app import countries, source_status

    loaded = countries.load_countries()
    keys = {p.key for p in source_status.PROBES}
    for key, st in DE_WCS_STATES.items():
        assert loaded[st.code].elevation == key and loaded[st.code].crs == st.crs
        assert key in er.PROVIDERS and key in er.SOURCE_LABELS
        assert f"{key}_elevation" in keys and (f"{key}_dop" in keys) is bool(st.wms)
        assert ("REQUEST=GetCoverage" in elevation_probe(key)) is (st.tiles == "wcs")
        if st.wms:
            assert f"CRS={st.crs}" in ortho_probe(key)


def test_tiles_at_most_2km_on_whole_metres():
    urls = er.de_wcs_tile_urls("de_st", "dsm", (623000.4, 5743000.0, 626500.0, 5744000.0))
    assert len(urls) == 2  # 3,5 km + 2 × 20 m → dvě dlaždice ≤ 2 km
    for u in urls:
        assert "ows_WCS_ST_DOM1?" in u and "COVERAGEID=Coverage1" in u and "VERSION=2.0.1" in u
        x = u.split("SUBSET=x(")[1].split(")")[0].split(",")
        assert float(x[1]) - float(x[0]) <= 2000 and all(v == str(int(float(v))) for v in x)
    assert "SUBSET=y(5743000,5743016)" in wcs_coverage_url(DE_WCS_STATES["de_st"].dtm, (623000, 5743000, 623016, 5743016))


@pytest.mark.parametrize("nl", [b"\n", b"\r\n"])
def test_multipart_response_keeps_only_tiff(tmp_path, nl):
    tiff = b"II*\x00" + b"\x01" * 600 + nl + b"tail"
    raw = nl.join([b"--wcs", b"Content-Type: text/xml", b"", b"<gml/>", b"--wcs", b"Content-Type: image/tiff",
                   b"Content-ID: 1.tif", b"", tiff, b"--wcs--", b""])
    path = tmp_path / "t.tif"
    path.write_bytes(raw)
    assert er._multipart_tiff(path) == "image/tiff"
    assert path.read_bytes() == tiff
    plain = tmp_path / "p.tif"
    plain.write_bytes(b"II*\x00" + b"\x00" * 10)
    assert er._multipart_tiff(plain) is None  # obyčejný GeoTIFF beze změny


def test_provider_without_surface_keeps_terrain(tmp_path, monkeypatch):
    calls = []

    def fake_download(url, dest, log=None, **_kw):
        if "DOM1" in url:
            raise RuntimeError("503")
        dest.write_bytes(b"II*\x00")
        calls.append(url)
        return dest

    monkeypatch.setattr(er, "_download_retry", fake_download)
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: None)
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    issues = []
    bounds = er._bounds_in((623000, 5743000, 624000, 5744000), "EPSG:25832", er.CRS_WKT)
    out = er.PROVIDERS["de_st"](bounds, tmp_path, issues.append)
    assert out.dtm.name == "de_st_dtm.vrt" and out.dsm is None and calls
    assert any("výška porostu chybí" in str(m) for m in issues)


def test_meta4_index_maps_tiles_by_lower_left_km():
    text = (
        '<file name="dgm1_32_337_5553_1_rp_2025.tif"><url>https://x.example/dgm1/current/tif/'
        'dgm1_32_337_5553_1_rp_2025.tif</url></file><file name="dgm1_32_337_5553_1_rp_2025.tfw"><url>'
        'https://x.example/dgm1/current/tif/dgm1_32_337_5553_1_rp_2025.tfw</url></file>'
    )
    assert er.parse_meta4_tiles(text, "dgm1") == {(337, 5553): "https://x.example/dgm1/current/tif/dgm1_32_337_5553_1_rp_2025.tif"}
    assert er.parse_meta4_tiles(text, "dom1") == {}


def test_meta4_provider_downloads_only_tiles_in_window(tmp_path, monkeypatch):
    index = {(417, 5485): "https://x.example/a.tif", (418, 5485): "https://x.example/b.tif",
             (500, 5500): "https://x.example/far.tif"}
    got = []
    monkeypatch.setattr(er, "de_meta4_index", lambda url, prefix, log=None: index)
    monkeypatch.setattr(er, "_download_retry", lambda url, dest, log=None, **_k: got.append(url) or dest)
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: None)
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    bounds = er._bounds_in((417500, 5485200, 418500, 5485800), "EPSG:25832", er.CRS_WKT)
    out = er.PROVIDERS["de_rp"](bounds, tmp_path, None)
    assert out.dtm.name == "de_rp_dtm.vrt" and out.dsm.name == "de_rp_dsm.vrt"
    assert sorted(set(got)) == ["https://x.example/a.tif", "https://x.example/b.tif"]


def test_bw_tiles_on_odd_east_even_north_grid():
    assert er.bw_tiles((489500, 5402500, 492100, 5403100)) == [(489, 5402), (491, 5402)]
    assert er.bw_tiles((488100, 5401900, 488900, 5402100)) == [(487, 5400), (487, 5402)]


def test_xyz_grid_rows_from_north():
    text = b"10.5 21.5 1\r\n11.5 21.5 2\r\n10.5 20.5 3\r\n11.5 20.5 4\r\n"
    grid, left, top = er.xyz_grid(text)
    assert grid.tolist() == [[1.0, 2.0], [3.0, 4.0]] and (left, top) == (10.0, 22.0)
    assert er.xyz_grid(b"x y z\r\n11 21 1\r\n12 21 2\r\n11 20 3\r\n12 20 4\r\n")[1:] == (10.5, 21.5)  # hlavička Brém
    grid, left, top = er.xyz_grid(b"x y z\n32000011 21 1\n32000011 20 3\n32000012 21 2\n")  # pás 32, chybí bod
    assert (left, top) == (10.5, 21.5) and grid[1, 1] == er.NODATA and grid[1, 0] == 3.0
    with pytest.raises(RuntimeError, match="mřížka 1 m"):
        er.xyz_grid(b"10.5 21.5 1\n12.5 21.5 2\n")
    diagonal = b"".join(b"%d.5 %d.5 1\n" % (i, i) for i in range(er.XYZ_MAX_SIDE + 1))  # řídké body, obří pole
    with pytest.raises(RuntimeError, match="větší než"):
        er.xyz_grid(diagonal)


def test_bw_tile_rejects_oversized_member(tmp_path, monkeypatch):
    import io
    import urllib.request
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dgm1_32_489_5402_1_bw_2023.xyz", b"0" * 5000)  # malý ZIP, velký rozbalený soubor
    monkeypatch.setattr(er, "bw_tile_dir", lambda e, n: tmp_path / f"{e}_{n}")
    monkeypatch.setattr(er, "BW_MAX_MEMBER_BYTES", 1000)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: io.BytesIO(buf.getvalue()))
    with pytest.raises(RuntimeError, match="přes limit"):
        er._bw_tile("de_bw", 489, 5402)
    assert not (tmp_path / "489_5402" / ".complete").exists()


def test_bw_provider_uses_cached_tiles_in_window(tmp_path, monkeypatch):
    folder = tmp_path / "489_5402"
    folder.mkdir()
    for e, n in ((489, 5402), (490, 5402), (489, 5403), (490, 5403)):
        (folder / f"dtm_{e}_{n}.tif").touch()
    (folder / "ndom_489_5402.tif").touch()
    monkeypatch.setattr(er, "_bw_tile", lambda key, e, n, log=None: folder if (e, n) == (489, 5402) else None)
    monkeypatch.setattr(er, "_de_nw_surface", lambda dtm, ndom, dsm, dest, log=None, label="": dest)
    vrts = {}
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: vrts.setdefault(cmd[3], cmd[4:]))
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    issues = []
    bounds = er._bounds_in((489400, 5402400, 489600, 5402600), "EPSG:25832", er.CRS_WKT)
    out = er.PROVIDERS["de_bw"](bounds, tmp_path, issues.append)
    assert out.dtm.name == "de_bw_dtm.vrt" and out.dsm.name == "de_bw_dsm.vrt"
    assert [Path(p).name for p in vrts[str(out.dtm)]] == ["dtm_489_5402.tif"]  # jen km² ve výřezu (+20 m)
    assert [Path(p).name for p in vrts[str(out.dsm)]] == ["de_bw_surface_489_5402.tif"]
    assert not issues


def test_sn_tiles_even_grid():
    assert er.sn_tiles((409500, 5656500, 412500, 5657500)) == [(408, 5656), (410, 5656), (412, 5656)]
    assert sn_zip_url(DE_WCS_STATES["de_sn"].dtm, 410, 5656).endswith(
        "/dgm1_33410_5656_2_sn_tiff.zip")


def test_zip_tif_extracts_single_geotiff_and_skips_missing(tmp_path, monkeypatch):
    import zipfile

    src = tmp_path / "t.zip"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("dgm1_33410_5656_2_sn.tif", b"II*\x00data")
        zf.writestr("dgm1_33410_5656_2_sn.tfw", b"1")
    dest = tmp_path / "out" / "dtm.tif"
    dest.parent.mkdir()
    assert er._zip_tif(src.as_uri(), dest, 10_000, "test")
    assert dest.read_bytes() == b"II*\x00data" and sorted(p.name for p in dest.parent.iterdir()) == ["dtm.tif"]
    monkeypatch.setattr(er, "SN_MAX_MEMBER_BYTES", 4)
    with pytest.raises(RuntimeError, match="přes limit"):
        er._zip_tif(src.as_uri(), dest, 10_000, "test")


def test_sn_provider_uses_cached_tiles(tmp_path, monkeypatch):
    with_dsm, without = tmp_path / "410_5656", tmp_path / "412_5656"
    for folder in (with_dsm, without):
        folder.mkdir()
        (folder / "dtm.tif").touch()
    (with_dsm / "dsm.tif").touch()
    tiles = {(410, 5656): with_dsm, (412, 5656): without}
    monkeypatch.setattr(er, "_sn_tile", lambda key, e, n, log=None: tiles.get((e, n)))
    vrts = {}
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: vrts.setdefault(cmd[3], cmd[4:]))
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    issues = []
    bounds = er._bounds_in((411500, 5656500, 412500, 5657500), "EPSG:25833", er.CRS_WKT)
    out = er.PROVIDERS["de_sn"](bounds, tmp_path, issues.append)
    assert len(vrts[str(out.dtm)]) == 2 and vrts[str(out.dsm)] == [str(with_dsm / "dsm.tif")]
    assert issues and "1 z 2" in issues[0]


def test_wcs_axes_from_state():
    urls = er.de_wcs_tile_urls("de_he", "dtm", (480000.0, 5560000.0, 481000.0, 5561000.0))
    assert len(urls) == 1 and "SUBSET=E(479980,481020)" in urls[0] and "SUBSET=N(" in urls[0]


def test_zip_range_index_and_member(tmp_path, monkeypatch):
    import io
    import re
    import zipfile

    import random

    tile = b"II*\x00" + random.Random(1).randbytes(3000) + b"x" * 2000  # málo stlačitelné → dlouhý člen
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("DGM1_tif_NK/dgm1_32_350_5475_1_SL_2025.tif", tile)
        zf.writestr("DGM1_tif_NK/readme.txt", b"-")
    raw = buf.getvalue()
    monkeypatch.setattr(er, "_http_range", lambda url, start, end: raw[start:end + 1])
    with zipfile.ZipFile(er._RangeFile("u", len(raw))) as zf:
        index = er.parse_zip_tile_names(zf.infolist(), re.compile(r"dgm1_\d{2}_(\d+)_(\d+)_1_[^/]*\.tif$"))
    assert list(index) == ["350_5475"]
    assert er.zip_member_bytes("u", *index["350_5475"][:5]) == tile
    assert index["350_5475"][5] is False  # GeoTIFF, ne XYZ
    monkeypatch.setattr(er, "ZIP_RANGE_MAX_MEMBER_BYTES", 1000)  # deflate rozbalený nad limit
    with pytest.raises(RuntimeError, match="přes limit"):
        er.zip_member_bytes("u", *index["350_5475"][:5])
    monkeypatch.undo()
    # zkrácená odpověď (spojení skončilo dřív) se nesmí uložit jako dlaždice
    monkeypatch.setattr(er, "_http_range", lambda url, start, end: raw[start:min(end + 1, start + 75)])
    with pytest.raises(RuntimeError, match="zkrácen|neúplný|CRC"):
        er.zip_member_bytes("u", *index["350_5475"][:5])
    entry = list(index["350_5475"][:5])
    entry[3] ^= 1  # jiný CRC32
    monkeypatch.setattr(er, "_http_range", lambda url, start, end: raw[start:end + 1])
    with pytest.raises(RuntimeError, match="CRC"):
        er.zip_member_bytes("u", *entry)


@pytest.mark.parametrize("status, content_range, body, outcome", [
    (206, "bytes 10-19/100", b"x" * 10, b"x" * 10),        # celý rozsah
    (206, "bytes 10-14/15", b"x" * 5, b"x" * 5),           # za koncem souboru zkráceno podle Content-Range
    (206, "bytes 10-19/100", b"x" * 4, OSError),           # spojení skončilo dřív → opakování, pak chyba
    (200, None, b"x" * 100, RuntimeError),                 # server rozsahy neumí → bez opakování
])
def test_http_range_checks_length(monkeypatch, status, content_range, body, outcome):
    import io
    import urllib.request

    calls = []

    class Resp(io.BytesIO):
        def __init__(self):
            super().__init__(body)
            self.status, self.headers = status, {"Content-Range": content_range} if content_range else {}

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: calls.append(1) or Resp())
    monkeypatch.setattr("time.sleep", lambda s: None)
    if isinstance(outcome, bytes):
        assert er._http_range("https://example.invalid/z.zip", 10, 19) == outcome
    else:
        with pytest.raises(outcome):
            er._http_range("https://example.invalid/z.zip", 10, 19)
        assert len(calls) == (er.ZIP_RANGE_RETRIES if outcome is OSError else 1)


def test_zip_range_tile_passes_checks_and_converts_xyz(tmp_path, monkeypatch):
    monkeypatch.setattr(er.settings, "CACHE_DIR", tmp_path)
    index = {"dtm": {"487_5882": ["u1", 10, 20, 8, 123, 456, True]},  # XYZ Brém s CRC
             "dsm": {"487_5882": ["u2", 30, 40, 8, 789, 999]}}         # starší index bez příznaku xyz
    monkeypatch.setattr(er, "zip_range_index", lambda key, kind: index[kind])
    calls = []
    monkeypatch.setattr(er, "zip_member_bytes", lambda *a: calls.append(a) or b"data")
    monkeypatch.setattr(er, "xyz_grid", lambda data: ("grid", 0.0, 0.0))
    monkeypatch.setattr(er, "_write_tif", lambda path, *a: path.write_bytes(b"tif"))
    folder = er._zip_range_tile("de_hb", 487, 5882)
    assert calls == [("u1", 10, 20, 8, 123, 456), ("u2", 30, 40, 8, 789, 999)]
    assert (folder / "dtm.tif").read_bytes() == b"tif" and (folder / "dsm.tif").read_bytes() == b"data"
    assert (folder / ".complete").is_file()


def test_zip_range_tiles_and_probe():
    assert er.zip_range_tiles((349990.0, 5474990.0, 351020.0, 5475020.0)) == [
        (349, 5474), (349, 5475), (350, 5474), (350, 5475), (351, 5474), (351, 5475)]
    assert elevation_probe("de_sl").endswith("/DGM1_tif_WND_EPSG-25832_Entstehung-2025.zip")
    assert elevation_probe("de_hh").endswith("/dgm1_hh_2022-04-30_258334_snap_1.zip")


@pytest.mark.parametrize("url, configured, ids, want", [
    ("https://x/ows_WCS_ST_DGM1", "Coverage1", ["ST_DGM1"], "ST_DGM1"),           # jediná nabízená
    ("https://x/ows_WCS_ST_DGM1", "Coverage1", ["ST_DOM1", "ST_DGM1"], "ST_DGM1"),  # jméno v cestě služby
    ("https://x/ows_WCS_ST_DGM1", "ST_DGM1", ["ST_DGM1", "Other"], None),          # nastavená dál existuje
    ("https://x/ows_WCS_ST_DGM1", "Coverage1", ["A", "B"], None),                  # nic jistého
    ("https://x/ows_WCS_ST_DGM1", "Coverage1", [], None),
])
def test_pick_renamed_coverage(url, configured, ids, want):
    from app.pipeline.reference_de_states import pick_coverage_id

    assert pick_coverage_id(url, configured, ids) == want


def test_st_dgm1_coverage_and_capabilities_fallback(tmp_path, monkeypatch):
    import io
    import urllib.error

    from app.pipeline.reference_de_states import parse_coverage_ids

    assert DE_WCS_STATES["de_st"].dtm[1] == "ST_DGM1" and DE_WCS_STATES["de_st"].dsm[1] == "Coverage1"
    caps = "<wcs:Contents><wcs:CoverageSummary><wcs:CoverageId>NEW_DGM1</wcs:CoverageId></wcs:CoverageSummary></wcs:Contents>"
    assert parse_coverage_ids(caps) == ["NEW_DGM1"]
    calls = []

    def fake_download(url, dest, log=None, **_kw):
        calls.append(url)
        if "COVERAGEID=ST_DGM1" in url:  # služba coverage znovu přejmenovala
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b'exceptionCode="NoSuchCoverage"'))
        dest.write_bytes(b"II*\x00")
        return dest

    monkeypatch.setattr(er, "_DE_WCS_RENAMED", {})
    monkeypatch.setattr(er, "_download_retry", fake_download)
    monkeypatch.setattr(er, "_de_wcs_capabilities", lambda url: caps)
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: None)
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    logs = []
    bounds = er._bounds_in((623000, 5743000, 624000, 5744000), "EPSG:25832", er.CRS_WKT)
    out = er.PROVIDERS["de_st"](bounds, tmp_path, logs.append)
    assert out.dtm.name == "de_st_dtm.vrt" and out.dsm is not None
    assert any("COVERAGEID=NEW_DGM1" in u for u in calls)
    assert all("COVERAGEID=Coverage1" in u for u in calls if "DOM1" in u)
    assert any("NEW_DGM1 z GetCapabilities" in str(m) for m in logs)
