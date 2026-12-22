"""Japonsko: profily, hranice, sondy a výšky prefektur Hjógo (texty v ZIPech), Kanagawa a Tojama (dlaždice PNG)."""

import io

import numpy as np
import pytest

from app import countries, source_status
from app.pipeline import elevation_raster as er
from app.pipeline import reference_jp as jp

SOURCES = {"JP-28": ("jp_hyogo", "EPSG:6673"), "JP-14": ("jp_kanagawa", "EPSG:6677"), "JP-16": ("jp_toyama", "EPSG:6675")}


@pytest.mark.parametrize("code", SOURCES)
def test_profile_and_probe(code):
    c = countries.load_countries()[code]
    key, crs = SOURCES[code]
    assert (c.elevation, c.crs, c.status, c.cz_sources, c.technical_map) == (key, crs, "beta", False, "none")
    assert key in er.PROVIDERS and key in er.COVERAGE
    p = next(p for p in source_status.PROBES if p.countries == (code,))
    assert p.fatal and p.key == f"jp{code[-2:]}_elevation"


@pytest.mark.parametrize(
    "lon,lat,code",
    [
        (135.17, 34.72, "JP-28"),  # Kóbe nad městem
        (134.85, 34.40, "JP-28"),  # Awadži
        (139.62, 35.42, "JP-14"),  # Jokohama
        (139.03, 35.24, "JP-14"),  # Hakone
        (136.90, 36.45, "JP-16"),  # Nanto
        (135.195, 34.692, None),  # centrum Kóbe – nálet ho nemá
        (134.69, 34.83, None),  # centrum Himedži
        (139.76, 35.69, None),  # Tokio
        (135.50, 34.69, None),  # Ósaka
        (14.41, 50.08, None),  # Praha
    ],
)
def test_boundary(lon, lat, code):
    bbox = (lon - 0.005, lat - 0.005, lon + 0.005, lat + 0.005)
    inside = [k for k in SOURCES if countries.bbox_share(bbox, countries.load_countries()[k]) > 0.9]
    assert inside == ([code] if code else [])


# ----------------------------------------------------------------------------- Hjógo


@pytest.mark.parametrize(
    "code,bounds",  # rozsahy skutečných textů z bucketu
    [("LE2324", (15000, -37500, 16000, -36750)), ("OF8913", (76000, -145500, 77000, -144750))],
)
def test_hyogo_cell_is_quarter_of_quarter(code, bounds):
    assert jp.hyogo_cell_bounds(code) == bounds
    x, y = bounds[0] + 10, bounds[1] + 10
    assert jp.hyogo_cells((x, y, x + 5, y + 5)) == [code]


def test_hyogo_cells_cover_window():
    window = (75_500.0, -145_600.0, 77_200.0, -143_900.0)
    cells = [jp.hyogo_cell_bounds(c) for c in jp.hyogo_cells(window)]
    area = sum((min(b[2], window[2]) - max(b[0], window[0])) * (min(b[3], window[3]) - max(b[1], window[1])) for b in cells)
    assert area == pytest.approx((window[2] - window[0]) * (window[3] - window[1]))


HYOGO_FULL = 91_241_462  # skutečný plný text OF7943


def _entry(size=HYOGO_FULL):
    return [0, 1, 8, 0, size]


def test_hyogo_index_prefers_newer_year_for_both_models(tmp_path, monkeypatch):
    monkeypatch.setattr(jp.settings, "CACHE_DIR", tmp_path)

    def members(url):
        if "/2025/" in url:
            return {"OF8911": _entry()} if "/DEM/" in url else None  # nový nálet tu má jen terén
        return {"OF8911": _entry(), "OF8912": _entry()}

    index = jp.hyogo_sheet_index("OF89", members=members)
    assert "/2025/" in index["dtm"]["OF8911"][0] and "OF8911" not in index["dsm"]  # nemíchat roky
    assert "/2022/" in index["dtm"]["OF8912"][0] and "/2022/" in index["dsm"]["OF8912"][0]
    assert jp.hyogo_sheet_index("OF89", members=lambda u: pytest.fail("z cache")) == index


def test_hyogo_share_counts_missing_and_partial_cells(monkeypatch):
    index = {"dtm": {"OF8911": ["u", *_entry()], "OF8912": ["u", *_entry(HYOGO_FULL // 2)]}, "dsm": {}}
    monkeypatch.setattr(jp, "hyogo_sheet_index", lambda sheet: index)
    assert jp.hyogo_share((76_000.0, -145_500.0, 78_000.0, -144_000.0)) == pytest.approx(0.375, abs=0.01)


def test_hyogo_fill_matches_real_cells():
    # OF8914 a OF8921 na hraně náletu: skutečně platných 42,7 % a 46,8 % buněk
    assert jp.hyogo_fill("OF8914", 38_460_384) == pytest.approx(0.427, abs=0.02)
    assert jp.hyogo_fill("OF8921", 42_097_170) == pytest.approx(0.468, abs=0.02)


def test_hyogo_grid_and_wrong_sheet():
    text = b"76000.250 -145499.750 21.409\r\n76999.750 -144750.250 37.191\r\n"
    grid = jp.hyogo_grid(text, "OF8913")
    assert grid.shape == (1500, 2000)
    assert grid[-1, 0] == pytest.approx(21.409) and grid[0, -1] == pytest.approx(37.191)
    assert (grid == jp.NODATA).sum() == grid.size - 2
    with pytest.raises(RuntimeError, match="mimo svůj list"):
        jp.hyogo_grid(text, "OF8912")


# ----------------------------------------------------------------------------- Kanagawa a Tojama


def _png(rgba):
    from PIL import Image

    a = np.zeros((256, 256, 4), dtype="uint8")
    a[:] = rgba
    buf = io.BytesIO()
    Image.fromarray(a, "RGBA").save(buf, "PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    "rgba,gsi,value",
    [
        ((0, 39, 16, 255), True, 100.0),
        ((255, 255, 156, 255), True, -1.0),  # záporná výška
        ((128, 0, 0, 255), True, None),  # NoData GSI
        ((0, 39, 16, 0), True, None),  # průhledný pixel
        ((1, 138, 136, 255), False, 100.0),  # Terrain-RGB
        ((0, 0, 0, 255), False, None),
    ],
)
def test_decode_png(rgba, gsi, value):
    h = jp.decode_png(_png(rgba), gsi=gsi)
    assert np.isnan(h).all() if value is None else h[0, 0] == pytest.approx(value, abs=0.01)


def test_rinya_provider_outside_coverage(tmp_path, monkeypatch):
    monkeypatch.setattr(jp, "rinya_mosaic", lambda *a, **k: (np.full((8, 8), np.nan, "float32"), 0.0, 8.0, 1.0))
    monkeypatch.setattr(er, "_buffered", lambda *a: (0.0, 0.0, 8.0, 8.0))
    with pytest.raises(er.ElevationUnavailable, match="Kanagawa"):
        er.PROVIDERS["jp_kanagawa"]((0, 0, 1, 1), tmp_path)


def test_toyama_surface_is_terrain_plus_canopy(tmp_path, monkeypatch):
    def mosaic(layer, window, *, gsi, **k):
        return np.full((8, 8), 50.0 if gsi else 12.0, "float32"), 0.0, 8.0, 1.0

    written = {}
    monkeypatch.setattr(jp, "rinya_mosaic", mosaic)
    monkeypatch.setattr(er, "_buffered", lambda *a: (0.0, 0.0, 8.0, 8.0))
    monkeypatch.setattr(er, "_write_tif", lambda path, grid, *a: written.__setitem__(path.name, float(grid[0, 0])))
    er.PROVIDERS["jp_toyama"]((0, 0, 1, 1), tmp_path)
    assert written == {"jp_toyama_dtm.tif": 50.0, "jp_toyama_dsm.tif": 62.0}
    er.PROVIDERS["jp_kanagawa"]((0, 0, 1, 1), tmp_path)
    assert written["jp_kanagawa_dsm.tif"] == 12.0
