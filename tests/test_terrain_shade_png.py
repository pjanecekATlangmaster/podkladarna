import numpy as np
import pytest

from app.pipeline import terrain_shade_png as ts
from app.pipeline.georef import read_pgw
from app.pipeline.oom_layers import FOREIGN_VEGETATION_LABEL, collect_oom_templates


@pytest.mark.parametrize(
    "sign, bright",
    [
        (1.0, True),  # terén stoupá k jihovýchodu: svah obrácený k severozápadu, ke slunci (azimut 315°)
        (-1.0, False),  # svah k jihovýchodu je ve stínu
    ],
)
def test_hillshade_lit_from_northwest(sign, bright):
    rows, cols = np.mgrid[0:20, 0:20].astype(np.float32)  # řádky k jihu, sloupce k východu
    gray, valid = ts.hillshade(sign * (rows + cols), 1.0, -1.0)
    flat, _ = ts.hillshade(np.zeros((20, 20), np.float32), 1.0, -1.0)
    assert valid.all()
    assert bool(gray.mean() > flat.mean()) is bright


def test_terrain_shades_png_georef_and_templates(tmp_path, monkeypatch):
    """Z DTM i DSM jobu vznikne PNG s .pgw (0,5 m → 1 m/px, NoData průhledné) a skrytá šablona v .omap."""
    elev = np.add.outer(np.arange(8, dtype=np.float32), np.arange(8, dtype=np.float32))
    elev[0, 0] = -9999.0
    gt = (380000.0, 0.5, 0.0, 6680000.0, 0.0, -0.5)
    dem_dir = tmp_path / "dem"
    dem_dir.mkdir()
    for _key, src, *_rest in ts.TERRAIN_SHADES:
        (dem_dir / src).write_bytes(b"x")
    monkeypatch.setattr(ts, "read_float32_geotiff", lambda path, log=None: (elev.copy(), gt, -9999.0))
    built = ts.write_terrain_shades(dem_dir, tmp_path / "references")
    assert set(built) == {"hillshade_dtm", "hillshade_dsm"}
    from PIL import Image

    img = Image.open(built["hillshade_dtm"])
    assert img.size == (4, 4) and img.mode == "L"  # blok 2×2 s jednou NoData buňkou je platný
    pgw = read_pgw(built["hillshade_dsm"].with_suffix(".pgw"))
    assert (pgw.origin_x, pgw.origin_y, pgw.pixel_x, pgw.pixel_y) == (380000.5, 6679999.5, 1.0, -1.0)

    labels = {t.relpath: t for t in collect_oom_templates(tmp_path, built_refs=built)}
    assert {"references/hillshade_dtm.png", "references/hillshade_dsm.png"} <= set(labels)
    assert not labels["references/hillshade_dsm.png"].visible

    # Chybějící rastr (job bez DSM) se přeskočí, prázdný rastr také.
    (dem_dir / "dsm_filled.tif").unlink()
    monkeypatch.setattr(
        ts, "read_float32_geotiff", lambda path, log=None: (np.full((4, 4), np.nan, np.float32), gt, None)
    )
    assert ts.write_terrain_shades(dem_dir, tmp_path / "prazdne") == {}


@pytest.mark.parametrize("country, foreign_label", [("CZ", False), ("FI", True)])
def test_vegetation_height_label_by_country(tmp_path, monkeypatch, country, foreign_label):
    from app.pipeline.country_profile import JOB_COUNTRY_ENV

    monkeypatch.setenv(JOB_COUNTRY_ENV, country)
    png = tmp_path / "vyska_vegetace.png"
    png.write_bytes(b"x")
    (veg,) = [t for t in collect_oom_templates(tmp_path, built_refs={"vyska_vegetace": png})]
    assert (veg.label == FOREIGN_VEGETATION_LABEL) is foreign_label


def test_multidirectional_keeps_detail_in_shadow():
    """Strmý svah odvrácený od slunce je s jedním světlem celý černý, ze čtyř směrů ne; rovina zůstává stejně světlá."""
    rows, cols = np.mgrid[0:20, 0:20].astype(np.float32)
    flat = np.zeros((20, 20), np.float32)
    away = -(rows + cols)  # klesá k jihovýchodu, sklon přes 45°
    assert abs(int(ts.multidirectional_hillshade(flat, 1.0, -1.0)[5, 5]) - int(ts.hillshade(flat, 1.0, -1.0)[0][5, 5])) <= 1
    assert ts.hillshade(away, 1.0, -1.0)[0][5, 5] == 0
    assert ts.multidirectional_hillshade(away, 1.0, -1.0)[5, 5] > 20
    assert ts.multidirectional_hillshade(-away, 1.0, -1.0)[5, 5] > ts.multidirectional_hillshade(away, 1.0, -1.0)[5, 5]


@pytest.mark.parametrize(
    "source, dtm, dsm, own",
    [
        ("user_upload", "src_dtm.vrt", "src_dsm.vrt", {"dtm", "dsm"}),
        ("user_upload", "src_dtm.vrt", None, {"dtm"}),
        ("user_upload+nl_ahn", "user_dtm.vrt", "ahn_dsm_05m.vrt", {"dtm"}),  # povrch ze zdroje země jako dosud
        ("ch_swisstopo", "src_dtm.vrt", "src_dsm.vrt", set()),
    ],
)
def test_only_uploaded_heights_are_fine(tmp_path, source, dtm, dsm, own):
    import json

    paths = {k: str(tmp_path / n) if n else None for k, n in (("dtm", dtm), ("dsm", dsm))}
    for p in paths.values():
        if p:
            open(p, "w").close()
    (tmp_path / "elevation_source.json").write_text(json.dumps({"source": source, **paths}), encoding="utf-8")
    assert set(ts.user_height_sources(tmp_path)) == own


@pytest.mark.parametrize(
    "pixel, max_px, size", [(0.5, 8192, 80), (0.25, 8192, 160), (0.25, 90, 80), (1.0, 8192, None), (0.5, 50, None)]
)
def test_fine_shade_keeps_source_resolution_and_grid(tmp_path, monkeypatch, pixel, max_px, size):
    """Výřez 40 × 40 m: rozlišení zdroje, strop strany PNG, roh přesně na mřížce mapy; od 1 m se nic nemění.
    Počítání po pásech dá totéž co vcelku."""
    from app.pipeline import elevation_raster, gdal_cli_raster

    grid = tmp_path / "dem_filled.tif"
    grid.write_bytes(b"x")
    infos = {
        "src.vrt": {"geoTransform": [0, pixel, 0, 0, 0, -pixel], "size": [1, 1]},
        "dem_filled.tif": {"geoTransform": [1000.0, 1.0, 0, 2000.0, 0, -1.0], "size": [40, 40]},
    }
    monkeypatch.setattr(gdal_cli_raster, "_gdalinfo_json", lambda path, log=None: infos[path.name])
    calls = {}

    def warp(src, dest, bounds, res, *, resampling, log=None):
        calls.update(bounds=bounds, res=res)
        return dest

    n = size or 1
    elev = np.random.default_rng(1).normal(size=(n, n)).astype(np.float32)
    monkeypatch.setattr(elevation_raster, "_warp_to_grid", warp)
    monkeypatch.setattr(ts, "MAX_PX", max_px)
    monkeypatch.setattr(ts, "FINE_BLOCK_ROWS", 7)
    monkeypatch.setattr(
        ts, "read_float32_geotiff",
        lambda path, log=None: (elev, (1000.0, calls["res"], 0, 2000.0, 0, -calls["res"]), -9999.0),
    )
    png = ts.write_fine_shade_png(tmp_path / "src.vrt", grid, tmp_path / "out" / "hillshade_dtm.png")
    if size is None:
        assert png is None and not calls
        return
    from PIL import Image

    assert calls == {"bounds": (1000.0, 1960.0, 1040.0, 2000.0), "res": 40 / size}
    img = np.asarray(Image.open(png))
    assert img.shape == (size, size)
    np.testing.assert_array_equal(img, ts.multidirectional_hillshade(elev, 40 / size, -40 / size))
    pgw = read_pgw(png.with_suffix(".pgw"))
    assert (pgw.origin_x, pgw.origin_y) == (1000.0 + 20 / size, 2000.0 - 20 / size)
