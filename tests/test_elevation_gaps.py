"""Varování o místech bez výškových dat (``elevation_gaps``): díry mimo vodu, ne řídká data ani terén pod budovami."""

import json

import numpy as np
import pytest

from app import log_i18n
from app.pipeline import dem_prep, elevation_gaps, gdal_cli_raster
from app.pipeline import elevation_raster as er


def _case(name):
    dem = np.full((200, 200), 100.0, dtype="float32")
    dsm = dem.copy()
    if name == "konec mračna":
        dem[:, 120:] = dsm[:, 120:] = er.NODATA
    elif name == "pruh povrchu":
        dsm[50:90] = er.NODATA
    elif name == "pruh terénu":
        dem[50:90] = er.NODATA
    elif name == "budova v terénu":
        dem[50:110, 50:110] = er.NODATA
    elif name == "řídká data":
        dem[::2, ::2] = dsm[::2, ::2] = er.NODATA
    return dem, dsm


@pytest.mark.parametrize("name,share,water,known,issue", [
    ("konec mračna", 0.4, None, 1.0, True),
    ("konec mračna", 0.4, None, None, True),
    ("konec mračna", 0.4, None, 0.6, False),  # ohlásila už sonda výřezu: jen řádek logu
    ("konec mračna", 0.0, (110, 0, 200, 200), 1.0, None),  # jezero / moře
    ("pruh povrchu", 0.2, None, 1.0, True),
    ("pruh terénu", 0.2, None, 1.0, True),
    ("budova v terénu", 0.0, None, 1.0, None),
    ("řídká data", 0.0, None, 1.0, None),
    ("úplná", 0.0, None, 1.0, None),
])
def test_report(tmp_path, monkeypatch, name, share, water, known, issue):
    dem, dsm = _case(name)
    folder = tmp_path / dem_prep.DEM_DIR_NAME
    folder.mkdir()
    grids = {"dem_raw.tif": dem, "dsm_raw.tif": dsm}
    for f in grids:
        (folder / f).write_bytes(b"x")
    monkeypatch.setattr(gdal_cli_raster, "read_float32_geotiff",
                        lambda p, **kw: (grids[p.name], (0.0, 1.0, 0.0, 200.0, 0.0, -1.0), er.NODATA))
    if water:
        x0, y0, x1, y1 = water
        ring = [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
        (tmp_path / "osm_paths").mkdir()
        (tmp_path / "osm_paths" / "features.geojson").write_text(json.dumps({"features": [
            {"properties": {"kind": "water_body"}, "geometry": {"type": "Polygon", "coordinates": [ring]}}]}))
    lines = []
    assert elevation_gaps.report_gaps(tmp_path, expected_share=known, log=lines.append) == pytest.approx(share, abs=0.011)
    assert [ln.startswith("⚠") for ln in lines] == ([] if issue is None else [issue])
    for ln in lines:
        assert "no elevation data for" in log_i18n.translate_line(ln, "en")
