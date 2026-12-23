"""Santa Catarina (Brazílie): profil, hranice, sonda a výšky SIG@SC z WCS (díry = 0 → NoData)."""

import numpy as np
import pytest

from app import countries, data_notes, dtm_api, source_status
from app.pipeline import elevation_raster as er
from app.pipeline import reference_br as br


def test_profile_and_probe():
    c = countries.load_countries()["BR-SC"]
    assert c.elevation == "br_sc" and c.crs == br.SC_CRS and not c.cz_sources and c.status == "beta"
    assert "br_sc" in er.PROVIDERS
    assert dtm_api.source_licensed("br_sc")  # API dává jen terén, jeho licence je otevřená (registr dtm_api: true)
    assert not dtm_api.source_licensed("es_cl")  # jen nekomerční licence bez výslovného povolení
    assert data_notes.note_keys(c) == ["old", "photo_terrain", "photo"]
    p = next(p for p in source_status.PROBES if p.key == "brsc_elevation")
    assert p.countries == ("BR-SC",) and p.fatal and p.urls == (br.SC_ELEVATION_PROBE,)


@pytest.mark.parametrize(
    "bbox,inside",
    [
        ((-48.53, -27.61, -48.51, -27.59), True),  # Florianópolis
        ((-50.33, -27.82, -50.31, -27.80), True),  # Lages
        ((-49.28, -25.44, -49.26, -25.42), False),  # Curitiba (Paraná)
        ((14.40, 50.07, 14.42, 50.09), False),  # Praha
    ],
)
def test_boundary(bbox, inside):
    assert (countries.bbox_share(bbox, countries.load_countries()["BR-SC"]) > 0.9) is inside


def test_url_and_clean():
    url = br.sc_url("dsm", (743000.0, 6945000.0, 745000.0, 6946500.0))
    assert "COVERAGE=SIGSC:MDS-2012" in url and "BBOX=743000,6945000,745000,6946500&WIDTH=2000&HEIGHT=1500" in url
    grid = np.array([[0.0, -9999.0, -32767.0], [76075.0, np.nan, 0.06], [955.5, 1827.0, np.inf]], dtype="float32")
    assert br.sc_clean(grid, er.NODATA).tolist() == [
        [er.NODATA] * 3, [er.NODATA, er.NODATA, pytest.approx(0.06)], [955.5, 1827.0, er.NODATA]]


def test_provider_tiles_and_nodata(tmp_path, monkeypatch):
    """Okno přes 2 km jde po dlaždicích, nuly se zapíšou jako NoData a dlaždice nesou svůj levý horní roh."""
    monkeypatch.setattr(er, "_bounds_in", lambda *a: (743000.0, 6945000.0, 746000.0, 6946000.0))
    written, commands = {}, []
    urls = []
    monkeypatch.setattr(er, "_download_retry", lambda url, dest, log=None: (urls.append(url), dest.write_bytes(b"x"), dest)[2])
    monkeypatch.setattr(br, "fill_from_coarse", lambda fine, coarse, nodata: (fine, 0.0))
    monkeypatch.setattr(er, "_read", lambda p: np.array([[0.0, 12.5]], dtype="float32"))
    monkeypatch.setattr(er, "_write_tif", lambda dest, grid, left, top, crs: written.update({dest.name: (grid.tolist(), left, top, crs)}))
    monkeypatch.setattr(er, "_gdal_tool", lambda name: name)
    monkeypatch.setattr(er, "run_cmd", lambda cmd, log=None: commands.append(cmd))
    res = er.PROVIDERS["br_sc"]((0, 0, 1, 1), tmp_path)
    assert res.dtm.name == "br_sc_dtm.vrt" and res.dsm.name == "br_sc_dsm.vrt" and res.vertical_offset is None
    assert sorted(written) == ["br_sc_dsm_0.tif", "br_sc_dsm_1.tif", "br_sc_dtm_0.tif", "br_sc_dtm_1.tif"]
    assert written["br_sc_dtm_0.tif"] == ([[er.NODATA, 12.5]], 742980.0, 6946020.0, br.SC_CRS)
    assert [len([a for a in c if a.endswith(".tif")]) for c in commands] == [2, 2]
    assert not list(tmp_path.glob("*_raw.tif")) and not list(tmp_path.glob("*_coarse.tif"))
    # díra → totéž okno ještě z úrovně 2 m (jednou, ne opakování 1 m, které vrací tutéž díru)
    assert len(urls) == 8 and sum("WIDTH=760&" in u for u in urls) == 4


@pytest.mark.parametrize("shift", [(0, 0), (1, -2)])
def test_gap_filled_from_coarse_level_with_shift(shift):
    """Pruh bez dat se doplní z hrubší úrovně i s jejím posunem; platné buňky se nemění, moře zůstane bez dat."""
    r, c = np.mgrid[-10:310, -10:310]
    terrain = (200 + 30 * np.sin(r / 25) + 20 * np.cos(c / 18)).astype("float32")
    truth = terrain[10:310, 10:310]
    moved = terrain[10 - shift[0]:310 - shift[0], 10 - shift[1]:310 - shift[1]]
    coarse = moved.reshape(150, 2, 150, 2).mean(axis=(1, 3)).astype("float32")
    fine = truth.copy()
    fine[100:145] = er.NODATA
    fine[:, 280:] = er.NODATA
    coarse[:, 139:] = er.NODATA
    out, share = br.fill_from_coarse(fine, coarse, er.NODATA)
    valid = fine != er.NODATA
    assert (out[valid] == fine[valid]).all()
    assert np.abs(out[100:145, :270] - truth[100:145, :270]).max() < 0.5
    assert (out[:, 285:] == er.NODATA).all() and share == pytest.approx(45 * 278 / 90000, abs=0.01)
