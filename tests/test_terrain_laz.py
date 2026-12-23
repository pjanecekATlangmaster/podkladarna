"""Volitelné mračno (.laz) v ZIPu pro OCAD DEM (``output_laz``): terén + budovy a vegetace na 0,5 m (4.64.0)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import numpy as np
import pytest

laspy = pytest.importorskip("laspy")

from app.pipeline import terrain_laz  # noqa: E402
from app.pipeline.package_oom import build_oom_zip  # noqa: E402


def _laz(path: Path, x, y, z, cls) -> Path:
    header = laspy.LasHeader(point_format=6, version="1.4")
    header.scales = np.array([0.01, 0.01, 0.01])
    header.offsets = np.array([0.0, 0.0, 0.0])
    las = laspy.LasData(header)
    las.x, las.y, las.z = np.asarray(x, float), np.asarray(y, float), np.asarray(z, float)
    las.classification = np.asarray(cls, np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    las.write(str(path))
    return path


@pytest.mark.parametrize(
    "options, cz, expected",
    [
        ({}, True, False),  # výchozí: beze změny ZIPu
        ({"output_laz": True}, True, True),
        ({"output_laz": True}, False, False),  # mimo Česko mračno není
    ],
)
def test_wanted(options, cz, expected):
    assert terrain_laz.wanted(options, cz_sources=cz) is expected


def test_export_without_ground_skips(tmp_path: Path):
    lines: list[str] = []
    assert terrain_laz.export_terrain_laz(None, (0, 0, 1, 1), tmp_path / "x.laz", log=lines.append) is None
    assert lines and "nepřidá" in lines[0]


def test_export_crops_and_thins_surface(tmp_path: Path, monkeypatch):
    import app.download_cache as dc

    monkeypatch.setattr(dc, "LIDAR_MIN_BYTES", 0)  # malé testovací soubory
    lidar = tmp_path / "lidar"
    # terén (zdroj má třídu 8 jako DMR 5G): uvnitř, v okraji 30 m, za okrajem
    ground = _laz(lidar / "ground_merged.laz", [50, -20, -40], [50, 50, 50], [300, 301, 302], [8, 8, 8])
    # povrch: dva body v téže buňce 0,5 m (vyšší budova vyhraje), strom jinde, terén DMP a bod za okrajem se nevezmou
    _laz(
        lidar / "dmp_veg_1.laz",
        [10.1, 10.3, 20.0, 30.0, 200.0],
        [10.1, 10.2, 20.0, 30.0, 10.0],
        [305.0, 310.0, 315.0, 300.0, 320.0],
        [5, 6, 5, 2, 5],
    )
    lines: list[str] = []
    dest = tmp_path / "out" / terrain_laz.FILE_NAME
    out = terrain_laz.export_terrain_laz(ground, (0.0, 0.0, 100.0, 100.0), dest, log=lines.append)
    assert out == dest and not list(dest.parent.glob("*.part"))
    las = laspy.read(str(out))
    assert las.header.point_format.id == 6 and str(las.header.version) == "1.4"
    assert las.header.parse_crs().to_epsg() == 5514
    cls = np.asarray(las.classification)
    z = np.asarray(las.z)
    assert sorted(z[cls == 2].round(2)) == [300.0, 301.0]
    surf = sorted(zip(z[cls != 2].round(2), cls[cls != 2]))
    assert surf == [(310.0, 6), (315.0, 5)]
    assert "terén 2 bodů, budovy a vegetace 2 bodů" in lines[-1]


def test_top_per_cell_blocks_match_single_block(tmp_path: Path):
    rng = np.random.default_rng(1)
    n = 5000
    veg = _laz(tmp_path / "v.laz", rng.uniform(0, 40, n), rng.uniform(0, 30, n), rng.uniform(300, 330, n),
               rng.choice([2, 5, 6], n))
    box = (0.0, 0.0, 40.0, 30.0)
    one = [np.concatenate(a) for a in zip(*terrain_laz.top_per_cell([veg], box, max_cells=10**9))]
    many = list(terrain_laz.top_per_cell([veg], box, max_cells=100))
    assert len(many) > 5
    joined = [np.concatenate(a) for a in zip(*many)]
    for a, b in zip(one, joined):
        assert np.array_equal(a, b)
    assert set(np.unique(joined[3])) <= {5, 6}


def test_export_failure_does_not_raise(tmp_path: Path):
    bad = tmp_path / "lidar" / "ground_merged.laz"
    bad.parent.mkdir()
    bad.write_bytes(b"LASF" + b"\0" * 10)
    lines: list[str] = []
    dest = tmp_path / "out" / terrain_laz.FILE_NAME
    assert terrain_laz.export_terrain_laz(bad, (0.0, 0.0, 1.0, 1.0), dest, log=lines.append) is None
    assert not dest.exists() and "nepodařilo" in lines[-1]


@pytest.mark.parametrize(
    "lang, laz_name",
    [("cs", "laz/teren_budovy_vegetace.laz"), ("en", "laz/terrain_buildings_vegetation.laz")],
)
def test_zip_has_laz_folder_only_when_given(tmp_path: Path, lang, laz_name):
    kp = tmp_path / "kp"
    kp.mkdir()
    laz = tmp_path / terrain_laz.FILE_NAME
    laz.write_bytes(b"LASF" + b"\0" * 100)
    meta = {"label": "test", "scale": 4000, "lang": lang}

    plain = tmp_path / "plain.zip"
    build_oom_zip(kp, plain, zabaged_clean=None, metadata=meta)
    with zipfile.ZipFile(plain) as zf:
        assert not any(n.startswith("laz/") for n in zf.namelist())

    dest = tmp_path / "with.zip"
    build_oom_zip(kp, dest, zabaged_clean=None, metadata=meta, terrain_laz=laz)
    with zipfile.ZipFile(dest) as zf:
        info = zf.getinfo(laz_name)
        assert info.compress_type == zipfile.ZIP_STORED
        readme = zf.read("laz/README.txt").decode("utf-8")
    assert "DEM Import Wizard" in readme and "EPSG:5514" in readme
    assert ("0,5 m" if lang == "cs" else "0.5 m") in readme
