"""Volitelný terén DMR 5G (.laz) v ZIPu pro OCAD DEM (``output_laz``, 4.52.0)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from app.pipeline import terrain_laz
from app.pipeline.package_oom import build_oom_zip


@pytest.mark.parametrize(
    "options, cz, expected",
    [
        ({}, True, False),  # výchozí: beze změny ZIPu
        ({"output_laz": True}, True, True),
        ({"output_laz": True}, False, False),  # mimo Česko mračno terénu není
    ],
)
def test_wanted(options, cz, expected):
    assert terrain_laz.wanted(options, cz_sources=cz) is expected


def test_pipeline_crops_with_pad_and_writes_minimal_format(tmp_path: Path):
    pipe = terrain_laz.pipeline_json(tmp_path / "g.laz", tmp_path / "o.laz", (-100.0, -200.0, 0.0, 50.0))
    crop, writer = pipe["pipeline"][1], pipe["pipeline"][2]
    assert crop["bounds"] == "([-130.0,30.0],[-230.0,80.0])"
    assert writer["dataformat_id"] == 6 and writer["minor_version"] == 4
    assert writer["a_srs"] == "EPSG:5514"


def test_export_without_ground_skips(tmp_path: Path):
    lines: list[str] = []
    assert terrain_laz.export_terrain_laz(None, (0, 0, 1, 1), tmp_path / "x.laz", log=lines.append) is None
    assert lines and "nepřidá" in lines[0]


@pytest.mark.parametrize("fails", [False, True])
def test_export_runs_pdal_and_survives_failure(tmp_path: Path, monkeypatch, fails):
    ground = tmp_path / "ground_merged.laz"
    ground.write_bytes(b"LASF")
    dest = tmp_path / "laz" / terrain_laz.FILE_NAME
    seen: list[dict] = []

    def fake_run(cmd, log=None, **_kw):
        seen.append(json.loads(Path(cmd[2]).read_text(encoding="utf-8")))
        if fails:
            raise RuntimeError("pdal boom")
        dest.write_bytes(b"x" * 10)

    monkeypatch.setattr(terrain_laz, "find_tool", lambda _n: "pdal")
    monkeypatch.setattr(terrain_laz, "run_cmd", fake_run)
    out = terrain_laz.export_terrain_laz(ground, (0.0, 0.0, 10.0, 10.0), dest, log=lambda _m: None)
    assert seen and seen[0]["pipeline"][0] == str(ground)
    assert (out is None) is fails
    assert not list(dest.parent.glob("*_pipeline.json"))


@pytest.mark.parametrize(
    "lang, laz_name",
    [("cs", "laz/teren_dmr5g.laz"), ("en", "laz/terrain_dmr5g.laz")],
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
