"""Vlastní výšková data zadavatele (app.user_sources): kontrola souborů, životnost a API jen mimo Česko."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app import user_sources
from app.pipeline import country_profile, elevation_raster

LYON = (4.825, 45.754, 4.840, 45.762)
TIFF = b"II*\x00" + b"\x00" * 64
UTM31_WKT = None


def _wkt(epsg: int) -> str:
    from pyproj import CRS

    return CRS.from_epsg(epsg).to_wkt()


def _gdalinfo(**over):
    """Výstup ``gdalinfo -json`` pro rastr 1 m pokrývající Lyon (EPSG:2154)."""
    x0, y0, x1, y1 = user_sources.bbox_in_crs(LYON, _wkt(2154))
    info = {
        "driverShortName": "GTiff",
        "files": ["dtm.upload"],
        "size": [int(x1 - x0) + 400, int(y1 - y0) + 400],
        "geoTransform": [x0 - 200, 1.0, 0.0, y1 + 200, 0.0, -1.0],
        "coordinateSystem": {"wkt": _wkt(2154)},
        "bands": [{"computedMin": 160.0, "computedMax": 310.0}],
    }
    info.update(over)
    return info


def _stub_gdal(monkeypatch, info):
    class _Res:
        stdout = json.dumps(info)

    monkeypatch.setattr(user_sources, "_gdal_tool", lambda name: name)
    monkeypatch.setattr(user_sources, "_run_gdal", lambda cmd, **_k: _Res())


def test_save_upload_checks_header_and_size(tmp_path):
    dest = tmp_path / "a.upload"
    assert user_sources.save_upload(io.BytesIO(TIFF), dest, max_bytes=1000) == len(TIFF)
    with pytest.raises(user_sources.UserSourceError) as exc:
        user_sources.save_upload(io.BytesIO(b"<VRTDataset>" + b"x" * 10), tmp_path / "b.upload", max_bytes=1000)
    assert exc.value.key == "api.user_sources.not_geotiff"
    with pytest.raises(user_sources.UserSourceError) as exc:
        user_sources.save_upload(io.BytesIO(TIFF + b"\x00" * 2_000_000), tmp_path / "c.upload", max_bytes=1_000_000)
    assert exc.value.key == "api.user_sources.too_big" and not (tmp_path / "c.upload").exists()


@pytest.mark.parametrize(
    "over, key",
    [
        ({}, None),
        ({"driverShortName": "VRT"}, "not_geotiff"),  # VRT by četl cizí soubory / síť
        ({"files": ["dtm.upload", "dtm.upload.ovr"]}, "not_geotiff"),  # žádné soubory vedle
        ({"size": [30_000, 100]}, "dimensions"),
        ({"geoTransform": [0, 1.0, 0.2, 0, 0.0, -1.0]}, "rotated"),
        ({"geoTransform": [0, 10.0, 0.0, 0, 0.0, -10.0]}, "resolution"),
        ({"coordinateSystem": {"wkt": ""}}, "no_crs"),
        ({"coordinateSystem": {"wkt": "EPSG:4326"}}, "not_projected"),
        ({"bands": [{"type": "Byte"}] * 3}, "picture"),  # obarvený náhled místo výšek
    ],
)
def test_inspect_rejects_bad_rasters(monkeypatch, tmp_path, over, key):
    info = _gdalinfo(**over)
    if over.get("coordinateSystem", {}).get("wkt") == "EPSG:4326":
        info["coordinateSystem"]["wkt"] = _wkt(4326)
    _stub_gdal(monkeypatch, info)
    path = tmp_path / "dtm.upload"
    path.write_bytes(TIFF)
    if key is None:
        tile = user_sources.inspect(path)
        assert tile.epsg == "EPSG:2154" and tile.pixel == 1.0 and not tile.crs_missing
        return
    with pytest.raises(user_sources.UserSourceError) as exc:
        user_sources.inspect(path)
    assert exc.value.key == f"api.user_sources.{key}"


def test_coverage_share():
    assert user_sources.coverage_share([(0, 0, 10, 10)], (5, 0, 15, 10)) == pytest.approx(0.5)
    assert user_sources.coverage_share([(0, 0, 10, 10), (8, 0, 20, 10)], (5, 0, 15, 10)) == pytest.approx(1.0)
    assert user_sources.coverage_share([(0, 0, 10, 10)], (20, 20, 30, 30)) == 0.0


@pytest.mark.parametrize("raw, expected", [("", None), ("2326", 2326), (" epsg:2326 ", 2326), ("abc", "bad"), ("7", "bad")])
def test_parse_user_epsg(raw, expected):
    if expected == "bad":
        with pytest.raises(user_sources.UserSourceError):
            user_sources.parse_user_epsg(raw)
    else:
        assert user_sources.parse_user_epsg(raw) == expected


# --- skutečné GDAL (v kontejneru aplikace vždy; bez nástrojů se přeskočí) ---------------------------------

HONGKONG = (114.170, 22.270, 114.176, 22.275)
needs_gdal = pytest.mark.skipif(
    not (shutil.which("gdal_translate") and shutil.which("gdalinfo")), reason="bez nástrojů GDAL"
)


def _write_tile(path: Path, x0, y1, w, h, value, *, epsg=2326, nodata_share=0.0, px=2.0, tagged_nodata=True):
    """GeoTIFF Float32 z XYZ mřížky přes gdal_translate (AAIGrid), ať test nepotřebuje osgeo."""
    asc = path.with_suffix(".asc")
    empty = int(w * nodata_share)
    row = " ".join(["-9999"] * empty + [f"{value + 0.01 * (i % 7):.2f}" for i in range(w - empty)])
    head = f"ncols {w}\nnrows {h}\nxllcorner {x0}\nyllcorner {y1 - h * px}\ncellsize {px}\n"
    asc.write_text(head + ("NODATA_value -9999\n" if tagged_nodata else "") + "\n".join([row] * h) + "\n")
    cmd = ["gdal_translate", "-q", "-of", "GTiff", "-ot", "Float32"] + (["-a_srs", f"EPSG:{epsg}"] if epsg else [])
    subprocess.run([*cmd, str(asc), str(path)], check=True)
    asc.unlink()


def _tiles(staging: Path, *, dsm=112.0, dtm=100.0, **kw):
    """Výřez v Hongkongu rozdělený na dvě sousední dlaždice terénu i povrchu."""
    x0, y0, x1, y1 = user_sources.bbox_in_crs(HONGKONG, _wkt(2326))
    w, h = int((x1 - x0) / 2 / 2) + 60, int((y1 - y0) / 2) + 120
    for kind, value in (("dtm", dtm), ("dsm", dsm)):
        for i in range(2):
            _write_tile(staging / f"{kind}_{i:02d}.upload", x0 - 100 + i * w * 2.0, y1 + 100, w, h, value, **kw)


@needs_gdal
def test_prepare_real_tiles_outside_countries(tmp_path):
    _tiles(tmp_path)
    info = user_sources.prepare(tmp_path, HONGKONG)
    assert info["dtm"].epsg == "EPSG:2326" and info["dtm"].files == 2
    assert info["dtm"].coverage == pytest.approx(1.0, abs=0.01)
    assert info["dsm"].mean_m - info["dtm"].mean_m == pytest.approx(12.0, abs=0.1)
    assert len(list((tmp_path / "dsm").glob("*.tif"))) == 2 and not list(tmp_path.glob("*.upload"))
    assert "2 dlaždic" in info["dtm"].log_text() and str(tmp_path) not in info["dtm"].log_text()


@needs_gdal
@pytest.mark.parametrize(
    "kw, epsg, key",
    [
        ({"dsm": 90.0}, None, "swapped"),
        ({"dsm": 100.0}, None, "swapped"),  # dvakrát tentýž soubor
        ({"nodata_share": 0.8}, None, "coverage"),  # rozsah sedí, ale výšky chybí
        ({"nodata_share": 0.3}, None, None),  # pobřeží: moře bez výšek
        ({"nodata_share": 0.3, "tagged_nodata": False}, None, "values"),
        ({"epsg": None}, None, "no_crs"),
        ({"epsg": None}, 2326, None),  # CRS doplněný z formuláře
    ],
)
def test_prepare_real_problems(tmp_path, kw, epsg, key):
    _tiles(tmp_path, **kw)
    if key is None:
        assert user_sources.prepare(tmp_path, HONGKONG, epsg=epsg)["dtm"].epsg == "EPSG:2326"
        return
    with pytest.raises(user_sources.UserSourceError) as exc:
        user_sources.prepare(tmp_path, HONGKONG, epsg=epsg)
    assert exc.value.key == f"api.user_sources.{key}"


@needs_gdal
def test_prepare_does_not_pad_with_zero(tmp_path):
    """Data končí uvnitř přesahu výřezu a nemají NoData: čistá kopie nesmí mimo ně dostat výšku 0 m."""
    _tiles(tmp_path, tagged_nodata=False)
    assert user_sources.prepare(tmp_path, HONGKONG)["dtm"].mean_m == pytest.approx(100.03, abs=0.02)


def test_lifecycle_attach_cleanup_and_prune(data_dir):
    from app import settings

    staging = user_sources.new_staging_dir()
    for kind in user_sources.KINDS:
        (staging / kind).mkdir()
        (staging / kind / f"{kind}.tif").write_bytes(TIFF)
    job_dir = settings.JOBS_DIR / "abc123"
    (job_dir / "work" / "dem" / "src").mkdir(parents=True)
    (job_dir / "work" / "dem" / "dem_filled.tif").write_bytes(TIFF)  # odvozený terén
    (job_dir / "work" / "build_stats.json").write_text("{}")
    (job_dir / "output").mkdir()
    (job_dir / "output" / "podkladarna_output.zip").write_bytes(b"zip")
    dest = user_sources.attach(staging, job_dir)
    assert (dest / "dtm" / "dtm.tif").is_file() and not staging.exists()
    # Zdroj výšek jobu míří do složky jobu, nikdy do cache.
    assert "cache" not in str(dest.relative_to(settings.DATA_ROOT))
    assert user_sources.cleanup_job(job_dir) is True
    assert not dest.exists() and [p.name for p in (job_dir / "work").iterdir()] == ["build_stats.json"]
    assert (job_dir / "output" / "podkladarna_output.zip").is_file()  # hotová mapa zůstává
    assert user_sources.cleanup_job(job_dir) is False

    old = user_sources.new_staging_dir()
    fresh = user_sources.new_staging_dir()
    past = time.time() - user_sources.STAGING_MAX_AGE_S - 10
    os.utime(old, (past, past))
    assert user_sources.prune_staging() == 1
    assert not old.exists() and fresh.exists()

    # Pojistka: data jobu, který už neběží (nebo v DB není), denní úklid smaže.
    (job_dir / user_sources.SOURCES_DIR_NAME / "dtm").mkdir(parents=True)
    assert user_sources.prune_finished_jobs() == 1


def test_user_upload_provider_reads_job_dir(data_dir, monkeypatch):
    from app import settings

    job_dir = settings.JOBS_DIR / "abc123"
    seen = {}
    monkeypatch.setattr(
        elevation_raster,
        "local_provider",
        lambda spec: (lambda b, o, log=None: seen.setdefault("spec", spec)),
    )
    elevation_raster.PROVIDERS["user_upload"](None, job_dir / "work" / "dem" / "src", None)
    assert Path(seen["spec"].split(":", 1)[1]) == (job_dir / "user_sources").resolve()


@pytest.mark.parametrize("country, kinds, expected, surface", [
    ("FR", None, "user_upload", "user_upload"),
    ("FR", ["dtm"], "user_upload+fr_lidarhd", "fr_lidarhd"),
    ("FR", ["dsm"], "user_upload+fr_lidarhd", "user_upload"),
    ("XX", ["dtm"], "user_upload", "user_upload"),
    ("CZ", ["dtm"], "cz_openzu", "cz_openzu"),
])
def test_elevation_source_only_outside_cz(monkeypatch, country, kinds, expected, surface):
    monkeypatch.setenv("COUNTRIES_BETA", "FR")
    opts = {"country": country, "user_sources": True, **({"user_source_kinds": kinds} if kinds else {})}
    assert country_profile.elevation_source(opts) == expected
    if country != "CZ":
        assert country_profile.surface_source(opts) == surface
        assert country_profile.country_elevation_used(opts) is ("+" in expected)
    assert country_profile.elevation_source({"country": country}) != "user_upload"


@needs_gdal
def test_mixed_provider_offsets_only_country_half(data_dir, monkeypatch):
    """Vlastní terén + povrch země: druhou polovinu dodá zdroj země, posun kvazigeoidu se vlastního kusu netýká."""
    from app import settings

    job_dir = settings.JOBS_DIR / "mix"
    (job_dir / "user_sources" / "dtm").mkdir(parents=True)
    _write_tile(job_dir / "user_sources" / "dtm" / "dtm_00.tif", 0, 200, 100, 100, 5.0)
    out = job_dir / "work" / "dem" / "src"
    out.mkdir(parents=True)
    ours = elevation_raster.SourceRasters(Path("o_dtm.tif"), Path("o_dsm.tif"), lambda *_: 40.0)
    monkeypatch.setitem(elevation_raster.PROVIDERS, "fr_lidarhd", lambda *_a, **_k: ours)
    got = elevation_raster.resolve_provider("user_upload+fr_lidarhd")(None, out, None)
    assert got.dtm == out / "user_dtm.vrt" and got.dsm == Path("o_dsm.tif")
    assert got.user_kinds == ("dtm",) and got.vertical_offset is ours.vertical_offset


@pytest.mark.parametrize("shift, water", [(0.0, None), (-0.6, None), (42.0, None), (2.3, -1.5), (2.3, -0.5), (-2.3, 1.5)])
def test_surface_shift_on_bare_ground(shift, water):
    """Posun povrchu proti terénu se měří na holé zemi; les, ploché střechy ani jinak vysoká hladina ho nezkreslí."""
    import numpy as np

    rng = np.random.default_rng(1)
    dem = np.fromfunction(lambda y, x: 100 + 0.1 * x + 0.05 * y, (300, 300))
    dsm = dem + shift + rng.normal(0, 0.02, dem.shape)
    dsm[:, :180] += rng.uniform(4, 20, (300, 180))  # les
    dsm[20:120, 200:290] += 8.0  # plochá střecha přes třetinu volné plochy
    if water is not None:  # urovnaná hladina, v povrchu z jiného náletu o ``water`` jinde
        dem[:, :90] = 95.0
        dsm[:, :90] = 95.0 + shift + water
    assert elevation_raster.surface_shift(dem, dsm) == pytest.approx(shift, abs=0.08)
    dsm[:] = dem + rng.uniform(4, 20, dem.shape)
    assert elevation_raster.surface_shift(dem, dsm) is None


def _post(client, files, **data):
    body = {"preset_id": "sprint_2m", "output_mode": "png", "name": "lyon", "bbox": ",".join(map(str, LYON))}
    body.update(data)
    return client.post("/api/jobs", data=body, files=files)


FILES = [("user_dtm", ("a.tif", TIFF, "image/tiff")), ("user_dsm", ("b.tif", TIFF, "image/tiff"))]


def test_api_rejects_when_disabled_or_in_czech(client, monkeypatch):
    import app.main as main

    monkeypatch.setenv("COUNTRIES_BETA", "FR")
    monkeypatch.setenv("SITES", "testserver=cs:free:*")
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setitem(elevation_raster.COVERAGE, "fr_lidarhd", lambda _b: 1.0)
    monkeypatch.setattr(elevation_raster, "_COVERAGE_CACHE", {})
    monkeypatch.setattr(user_sources, "enabled", lambda: False)
    r = _post(client, FILES, user_sources_consent="1", private="1", notify_email="a@b.cz")
    assert r.status_code == 400 and r.json().get("code") == "api.job.upload_unsupported"


def test_api_creates_private_job_and_skips_coverage_block(client, monkeypatch):
    import app.main as main
    from app import rate_limit

    monkeypatch.setattr(rate_limit, "MAX_PRIVATE_JOBS_PER_EMAIL_DAY", 0)  # tři joby na jeden e-mail; limit má svoje testy

    monkeypatch.setenv("COUNTRIES_BETA", "FR")
    monkeypatch.setenv("SITES", "testserver=cs:free:*")
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setitem(elevation_raster.COVERAGE, "fr_lidarhd", lambda _b: 0.1)  # bez vlastních dat by odmítla
    monkeypatch.setattr(elevation_raster, "_COVERAGE_CACHE", {})
    monkeypatch.setattr(user_sources, "enabled", lambda: True)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    def fake_prepare(staging, bbox, *, epsg=None):
        info = user_sources.RasterInfo("EPSG:2154", 1.0, 1200, 900, 1.0, 3.0)
        kinds = [k for k in user_sources.KINDS if (staging / f"{k}_00.upload").exists()]
        for kind in kinds:
            assert (staging / f"{kind}_00.upload").read_bytes() == TIFF
            (staging / kind).mkdir()
            (staging / kind / f"{kind}.tif").write_bytes(TIFF)
        return {kind: info for kind in kinds}

    monkeypatch.setattr(user_sources, "prepare", fake_prepare)

    assert _post(client, FILES, private="1", notify_email="a@b.cz").json()["code"] == "api.user_sources.consent_required"
    # Jen terén: povrch by dodal zdroj země, a ten výřez nepokrývá.
    assert _post(client, FILES[:1], user_sources_consent="1").status_code == 400
    assert _post(client, FILES, user_sources_consent="1").json()["code"] == "api.user_sources.private_required"

    r = _post(client, FILES, user_sources_consent="1", private="1", notify_email="a@b.cz")
    assert r.status_code == 200, r.text
    job = r.json()
    from app import db, settings

    full = db.get_job(job["id"])
    assert full["options"]["user_sources"] is True and full["options"]["private"] is True
    assert "area_probe" not in full["options"]
    assert (settings.JOBS_DIR / job["id"] / "user_sources" / "dsm" / "dsm.tif").is_file()
    log = (settings.JOBS_DIR / job["id"] / "log.txt").read_text(encoding="utf-8")
    assert "vlastní data zadavatele" in log and "a.tif" not in log
    assert not any(user_sources.staging_root().iterdir())
    # Nahrávky čekají na disku: další mapa z vlastních dat až po doběhnutí první, pak se s ní neslučuje.
    again = {"user_sources_consent": "1", "private": "1", "notify_email": "A@b.cz"}
    r2 = _post(client, FILES, **again)
    assert r2.status_code == 429 and r2.json()["code"] == "api.user_sources.one_at_a_time"
    db.update_job(job["id"], status="done")
    monkeypatch.setattr(user_sources, "has_free_space", lambda: False)
    assert _post(client, FILES, **again).json()["code"] == "api.user_sources.no_space"
    monkeypatch.setattr(user_sources, "has_free_space", lambda: True)
    r3 = _post(client, FILES, **again)
    assert r3.status_code == 200 and r3.json()["id"] != job["id"]
    # Jen terén v pokryté zemi: povrch dodá zdroj země.
    db.update_job(r3.json()["id"], status="done")
    monkeypatch.setitem(elevation_raster.COVERAGE, "fr_lidarhd", lambda _b: 1.0)
    monkeypatch.setattr(elevation_raster, "_COVERAGE_CACHE", {})
    gate = []  # bez zálohy: výpadek zdroje země job s polovinou vlastních dat odmítne
    monkeypatch.setattr(main.source_gate, "check", lambda _c, *, has_fallback: gate.append(has_fallback))
    r4 = _post(client, FILES[:1], **again)
    assert r4.status_code == 200 and gate == [False], r4.text
    opts = db.get_job(r4.json()["id"])["options"]
    assert opts["user_source_kinds"] == ["dtm"] and country_profile.elevation_source(opts) == "user_upload+fr_lidarhd"


def test_api_reports_invalid_file(client, monkeypatch):
    import app.main as main

    monkeypatch.setenv("COUNTRIES_BETA", "FR")
    monkeypatch.setenv("SITES", "testserver=cs:free:*")
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setitem(elevation_raster.COVERAGE, "fr_lidarhd", lambda _b: 1.0)
    monkeypatch.setattr(elevation_raster, "_COVERAGE_CACHE", {})
    monkeypatch.setattr(user_sources, "enabled", lambda: True)
    bad = [("user_dtm", ("a.vrt", b"<VRTDataset/>", "text/xml")), FILES[1]]
    r = _post(client, bad, user_sources_consent="1", private="1", notify_email="a@b.cz")
    assert r.status_code == 400 and r.json()["code"] == "api.user_sources.not_geotiff"
    assert "DTM" in r.json()["detail"]
    assert not any(user_sources.staging_root().iterdir())


def test_job_worker_always_cleans_up(data_dir, monkeypatch):
    from app import job_worker, settings

    job_dir = settings.JOBS_DIR / "abc123"
    (job_dir / "user_sources" / "dtm").mkdir(parents=True)
    monkeypatch.setattr(job_worker, "JOBS_DIR", settings.JOBS_DIR)
    monkeypatch.setattr(job_worker, "_run_job", lambda _id: 1)
    monkeypatch.setattr(job_worker.db, "append_log", lambda *_a: None)
    assert job_worker.run_job("abc123") == 1
    assert not (job_dir / "user_sources").exists()


@pytest.mark.parametrize(
    ("sites", "on", "shown"),
    [
        ("testserver=cs:free:*", True, True),  # Omapic se zapnutým vypínačem
        ("testserver=cs:free:*", False, False),  # vypnuto
        ("testserver=cs:free:CZ", True, False),  # česká doména beze změny
    ],
)
def test_index_upload_block_only_on_intl_site(client, monkeypatch, sites, on, shown):
    monkeypatch.setenv("SITES", sites)
    monkeypatch.setattr(user_sources, "enabled", lambda: on)
    html = client.get("/").text
    assert "PODKLADARNA_USER_SOURCES" not in html
    assert ('name="user_dtm"' in html) is shown and ('name="elevation_ui"' in html) is shown
    assert "PODKLADARNA_ELEVATION_CHOICE" not in html
    if shown:
        assert 'name="user_sources_consent"' in html and "{{" not in html.split('id="user-sources"')[1][:3000]
    guide = client.get("/own-data")
    assert guide.status_code == (200 if shown else 404)
    if shown:
        assert "gdalwarp" in guide.text and "{{" not in guide.text


def test_area_outside_countries_only_with_own_data(client, monkeypatch):
    """Hongkong není nabízená země: s nahráním vlastních výšek projde (UTM, kresba z OSM), jinak jako dosud ne."""
    import app.main as main
    from app import countries, db

    monkeypatch.setenv("COUNTRIES_BETA", "FR")
    monkeypatch.setenv("SITES", "testserver=cs:free:*")
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    box = ",".join(str(v) for v in HONGKONG)

    monkeypatch.setattr(user_sources, "enabled", lambda: False)
    assert client.get(f"/api/sheets?bbox={box}").status_code == 400
    assert "own_data" not in client.get("/api/coverage").json()

    monkeypatch.setattr(user_sources, "enabled", lambda: True)
    coverage = client.get("/api/coverage").json()
    assert coverage["own_data"] is True and coverage["portals"]
    sheets = client.get(f"/api/sheets?bbox={box}").json()
    assert sheets["country"] == "XX" and sheets["own_data_required"] is True and not sheets["too_large"]
    assert "portal.csdi.gov.hk" in sheets["portal"]["url"]
    # Nabízená země se nemění.
    lyon = client.get(f"/api/sheets?bbox={','.join(str(v) for v in LYON)}").json()
    assert lyon["country"] == "FR" and "own_data_required" not in lyon

    data = {"user_sources_consent": "1", "private": "1", "notify_email": "a@b.cz", "bbox": box}
    assert _post(client, [], **data).json()["code"] == "api.user_sources.needed"
    assert _post(client, FILES[1:], **data).json()["code"] == "api.user_sources.terrain_required"

    def fake_prepare(staging, bbox, *, epsg=None):
        assert epsg == 2326
        for kind in user_sources.KINDS:
            (staging / kind).mkdir()
        return {k: user_sources.RasterInfo("EPSG:2326", 0.5, 10, 10, 1.0, 3.0) for k in user_sources.KINDS}

    monkeypatch.setattr(user_sources, "prepare", fake_prepare)
    r = _post(client, FILES, user_epsg="2326", **data)
    assert r.status_code == 200, r.text
    opts = db.get_job(r.json()["id"])["options"]
    assert opts["country"] == "XX" and country_profile.elevation_source(opts) == "user_upload"
    country = country_profile.job_country(opts)
    assert country.job_crs(HONGKONG) == "EPSG:32650" and not country_profile.uses_cz_sources(opts)
    assert countries.utm_wgs84_label((174.7, -36.9, 174.8, -36.8)) == "EPSG:32760"
    # Výřez v Česku vlastní data nikdy nedostane.
    assert client.get("/api/sheets?bbox=14.38,50.03,14.39,50.04").json().get("country") != "XX"


def test_citation_names_own_elevation():
    """Mapa z vlastních výšek nesmí uvádět výškový zdroj země; ostatní zdroje a Česko beze změny."""
    plain, own = {"country": "FR"}, {"country": "FR", "user_sources": True}
    assert any(line.startswith("Elevation: LiDAR HD") for line in country_profile.attribution_lines(plain))
    lines = country_profile.attribution_lines(own)
    assert lines[0].startswith("Elevation: supplied by") and not any("LiDAR HD MNT" in ln for ln in lines)
    assert any("BD TOPO" in line for line in lines)
    assert "own data" in country_profile.citation(own) and "own data" not in country_profile.citation(plain)
    mixed = country_profile.attribution_lines({**own, "user_source_kinds": ["dtm"]})
    assert mixed[0].startswith("Elevation (terrain): supplied by") and any("LiDAR HD" in ln for ln in mixed)
    cz = {"country": "CZ"}
    assert country_profile.citation({**cz, "user_sources": True}) == country_profile.citation(cz)


def test_data_portals_from_registry(client, monkeypatch):
    """Výběr státu nabízí portály z registru zdrojů (Hongkong), jen veřejné https adresy a v jazyce stránky."""
    from app import data_portals

    en = data_portals.portals("en")
    names = [p["country"] for p in en]
    assert "Hong Kong" in names and names == sorted(names, key=str.casefold)
    assert len(names) == len(data_portals.portals("cs"))
    assert all(ln["url"].startswith("https://") and ln["note"] for p in en for ln in p["links"])

    monkeypatch.setenv("SITES", "testserver=cs:free:*")
    monkeypatch.setattr(user_sources, "enabled", lambda: True)
    html = client.get("/own-data").text
    assert "Hongkong" in html and "portal.csdi.gov.hk" in html and "PODKLADARNA_DATA_PORTALS" not in html


def test_portal_areas_cover_registry():
    """Modré oblasti mapy: každý portál registru má oblast a naopak; výřez dostane portál svého státu."""
    from app import data_portals

    features = json.loads(data_portals.AREAS_FILE.read_text(encoding="utf-8"))["features"]
    areas = {f["properties"]["source"] for f in features}
    assert areas == {e["id"] for e in data_portals._entries()}
    assert "Lantmäteriet" in data_portals.for_bbox((18, 59.3, 18.01, 59.31), "cs")["note"]
    assert data_portals.for_bbox((20.4, 44.8, 20.41, 44.81), "cs") is None
