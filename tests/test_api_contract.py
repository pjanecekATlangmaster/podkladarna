"""Stabilní kontrakt API pro externí klienty (Stavitel) – bez dohody neměnit.

Popis: DEV.md „API pro externí klienty (Stavitel) – stabilní kontrakt“.
"""
from __future__ import annotations

import importlib
from pathlib import Path
import zipfile

import pytest

API_KEY = "test-klic-stavitel-0123456789"
BBOX = "14.40,50.08,14.42,50.09"


@pytest.fixture()
def api_client(data_dir, monkeypatch):
    monkeypatch.setenv("API_CLIENT_KEY", API_KEY)
    monkeypatch.setenv("API_KEY_MAX_ACTIVE_JOBS", "1")
    import app.settings as settings

    importlib.reload(settings)
    import app.rate_limit as rate_limit

    importlib.reload(rate_limit)
    import app.db as db
    import app.main as main
    import app.worker as worker

    importlib.reload(db)
    importlib.reload(worker)
    importlib.reload(main)
    db.init_db()
    monkeypatch.setattr(
        main, "query_sm5_sheets", lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}]
    )
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "start_drain_watch", lambda: None)  # viz conftest.client
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        yield client


def _post(client, key: str | None = API_KEY, **data):
    form = {"name": "Stavitel projekt", "map_scale": "10000", "bbox": BBOX, **data}
    headers = {"X-Api-Key": key} if key is not None else {}
    return client.post("/api/jobs", data=form, headers=headers)


@pytest.mark.parametrize(
    "scale, extra, expected_types",
    [
        ("10000", {}, ["les"]),
        ("7500", {"map_types": "les"}, ["les"]),
        ("15000", {}, ["mtbo"]),
        ("10000", {"map_types": ["les", "mtbo"]}, ["les", "mtbo"]),
        ("4000", {"map_types": "sprint"}, None),  # sprint = měřítko, map_types se ignoruje
    ],
)
def test_create_private_job_with_key(api_client, scale, extra, expected_types):
    r = _post(api_client, map_scale=scale, **extra)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] in {"pending", "queued"}
    assert body["private"] is True
    assert body["download_token"]
    assert body["options"]["map_scale"] == int(scale)
    assert body["options"]["bbox_wgs84"] == [14.40, 50.08, 14.42, 50.09]
    assert body["options"].get("map_types") == expected_types
    assert API_KEY not in r.text
    listed = api_client.get("/api/jobs").json()["jobs"]
    assert body["id"] not in {j["id"] for j in listed}


@pytest.mark.parametrize("key", ["spatny-klic", ""])
def test_wrong_key_rejected(api_client, key):
    r = _post(api_client, key=key)
    assert r.status_code == 401
    assert API_KEY not in r.text


@pytest.mark.parametrize(
    "keys_env, key, expected",
    [
        ("", API_KEY, "default"),  # jen starý API_CLIENT_KEY = klient „default“
        ("stavitel:klic-stavitel-0123456789,ohry:klic-ohry-0123456789", "klic-ohry-0123456789", "ohry"),
        ("stavitel:klic-stavitel-0123456789", API_KEY, "default"),  # starý klíč platí vedle nových
        ("stavitel:klic-stavitel-0123456789,bez-klice:,:sirotek", "sirotek", None),  # neplatné položky se ignorují
    ],
)
def test_named_keys_record_client(api_client, monkeypatch, keys_env, key, expected):
    import app.db as db
    import app.main as main

    monkeypatch.setattr(main.app_settings, "API_CLIENT_KEYS", keys_env)
    r = _post(api_client, key=key)
    if expected is None:
        assert r.status_code == 401
        return
    assert r.status_code == 200, r.text
    # Název klienta se z detailu jobu ven neposílá.
    assert "api_client_name" not in api_client.get(f"/api/jobs/{r.json()['id']}").json()["options"]
    job = db.get_job(r.json()["id"])
    assert job["options"]["api_client_name"] == expected
    log = "\n".join(x["line"] for x in db.get_logs(job["id"]))
    assert f"API klient {expected}" in log and key not in log
    with db.connect() as conn:
        row = conn.execute("SELECT api_client, api_client_name FROM job_origin WHERE job_id = ?", (job["id"],)).fetchone()
    assert tuple(row) == (1, expected)


def test_key_header_rejected_when_not_configured(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main.app_settings, "API_CLIENT_KEY", "")
    r = client.post(
        "/api/jobs",
        data={"name": "x", "map_scale": "10000", "bbox": BBOX},
        headers={"X-Api-Key": "cokoli"},
    )
    assert r.status_code == 401


def test_key_limit_replaces_ip_limit(api_client):
    first = _post(api_client)
    assert first.status_code == 200
    # Limit podle IP (2 aktivní) se na klíč neuplatní, platí vlastní (zde 1 aktivní job).
    second = _post(api_client, map_scale="15000")
    assert second.status_code == 429
    import app.db as db

    db.update_job(first.json()["id"], status="done")
    third = _post(api_client, map_scale="15000")
    assert third.status_code == 200


def test_duplicate_returns_token(api_client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "check_create_api_job", lambda: None)
    first = _post(api_client).json()
    again = _post(api_client)
    assert again.status_code == 200
    body = again.json()
    assert body["duplicate_skipped"] is True
    assert body["id"] == first["id"]
    assert body["download_token"] == first["download_token"]


def test_download_requires_token(api_client):
    import app.db as db
    from app.settings import JOBS_DIR

    job = _post(api_client).json()
    job_id, token = job["id"], job["download_token"]
    assert api_client.get(f"/api/jobs/{job_id}/download", params={"token": token}).status_code == 409
    out = JOBS_DIR / job_id / "output"
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out / "podkladarna_output.zip", "w") as zf:
        zf.writestr("StavitelProj-les.omap", "<map/>")
    db.update_job(job_id, status="done")
    assert api_client.get(f"/api/jobs/{job_id}").json()["status"] == "done"
    assert api_client.get(f"/api/jobs/{job_id}/download").status_code == 404
    assert api_client.get(f"/api/jobs/{job_id}/download", params={"token": "x"}).status_code == 404
    ok = api_client.get(f"/api/jobs/{job_id}/download", params={"token": token})
    assert ok.status_code == 200
    assert ok.content[:2] == b"PK"


def test_job_status_values():
    from app import db

    assert db.JOB_DONE_STATUSES == {"done", "done_with_errors"}
    assert db.JOB_FINISHED_STATUSES == {"done", "done_with_errors", "failed"}


@pytest.mark.parametrize(
    "scale, map_types, expected",
    [
        (4000, None, ["StavitelProj-sprint.omap"]),
        (7500, ["les"], ["StavitelProj-les.omap"]),
        (10000, ["les"], ["StavitelProj-les.omap"]),
        (10000, ["mtbo"], ["StavitelProj-mtbo.omap"]),
        (10000, ["les", "mtbo"], ["StavitelProj-les.omap", "StavitelProj-mtbo.omap"]),
        (15000, ["mtbo"], ["StavitelProj-mtbo.omap"]),
    ],
)
def test_omap_names_in_zip(scale, map_types, expected):
    from app.pipeline.package_oom import (
        BUILD_CERTAIN_MAPS,
        omap_variant_filename,
        resolve_discipline_presets,
    )
    from app.pipeline.job_options import load_presets

    assert BUILD_CERTAIN_MAPS is False
    discs = resolve_discipline_presets(
        "", load_presets(), map_scale=scale, map_types=map_types
    )
    names = [omap_variant_filename(tag, map_name="Stavitel projekt") for tag, _p, _s in discs]
    assert names == expected


def test_omap_stem_rules():
    from app.pipeline.package_oom import omap_map_stem

    assert omap_map_stem("Česká lípa park") == "CeskaLipaPar"
    assert omap_map_stem("") == "Mapa"


# --------------------------------------------------------------------------- služba výšek (GET /api/dtm*)

AT_BBOX_WGS = "16.30,48.20,16.32,48.21"  # Vídeň
AT_GRID = {"bbox": "600000,5340000,602000,5341000", "crs": "EPSG:25833", "res": "5"}


@pytest.fixture()
def dtm_client(api_client, monkeypatch):
    from app import countries, dtm_api

    monkeypatch.setattr(countries, "offered_codes", lambda: frozenset({"CZ", "AT", "ES-CL"}))
    monkeypatch.setattr(dtm_api, "_queue", __import__("collections").deque())
    monkeypatch.setattr(dtm_api, "_running", {})
    monkeypatch.setattr(dtm_api, "_starts", {})
    computed: list[str] = []

    def fake_start_next():
        # Místo procesu se zdrojem rovnou zapíše výsledek (síť ani GDAL v testu nejsou).
        while dtm_api._queue:
            key = dtm_api._queue.popleft()
            d = dtm_api.entry_dir(key)
            (d / dtm_api.RESULT_NAME).write_bytes(b"II*\x00fake-tiff")
            (d / dtm_api.META_NAME).write_text('{"valid_share": 1.0}', encoding="utf-8")
            computed.append(key)

    monkeypatch.setattr(dtm_api, "_start_next", fake_start_next)
    api_client.computed = computed
    return api_client


def _dtm_get(client, path, key: str | None = API_KEY, **params):
    return client.get(path, params=params, headers={"X-Api-Key": key} if key is not None else {})


@pytest.mark.parametrize("path", ["/api/dtm/coverage", "/api/dtm"])
@pytest.mark.parametrize("key", [None, "spatny-klic"])
def test_dtm_requires_key(dtm_client, path, key):
    r = _dtm_get(dtm_client, path, key=key, bbox=AT_BBOX_WGS, crs="EPSG:25833")
    assert r.status_code == 401


@pytest.mark.parametrize(
    "bbox, available, reason, source",
    [
        (AT_BBOX_WGS, True, None, "at_bev"),
        (BBOX, False, "country", None),  # Česko bere Stavitel přímo z ČÚZK
        ("-4.75,41.63,-4.73,41.64", False, "disabled", None),  # ITACyL jen nekomerčně (license restricted)
        ("-30.00,10.00,-29.98,10.01", False, "country", None),  # oceán
        ("16.00,48.00,16.50,48.30", False, "too_large", None),  # nad 25 km²
    ],
)
def test_dtm_coverage(dtm_client, bbox, available, reason, source):
    r = _dtm_get(dtm_client, "/api/dtm/coverage", bbox=bbox)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is available
    if available:
        assert body["country"] == "AT" and body["source"] == source
        assert body["resolution_m"] == 1.0 and body["vertical_datum"] == "GHA (Adria)"
        assert "BEV" in body["attribution"]
    else:
        assert body["reason"] == reason


def test_dtm_coverage_country_not_enabled(dtm_client, monkeypatch):
    from app import countries

    monkeypatch.setattr(countries, "offered_codes", lambda: frozenset({"CZ"}))
    body = _dtm_get(dtm_client, "/api/dtm/coverage", bbox=AT_BBOX_WGS).json()
    assert body == {**body, "available": False, "reason": "disabled"}


@pytest.mark.parametrize(
    "params, status",
    [
        ({**AT_GRID, "crs": "EPSG:4326"}, 400),  # zeměpisné souřadnice
        ({**AT_GRID, "crs": "UTM33"}, 400),
        ({**AT_GRID, "res": "20"}, 400),
        ({**AT_GRID, "bbox": "602000,5340000,600000,5341000"}, 400),
        ({**AT_GRID, "bbox": "600000,5340000,605000,5345000", "res": "1"}, 413),  # 5000 px
        ({**AT_GRID, "bbox": "590000,5330000,600000,5340000", "res": "5"}, 413),  # 100 km²
        ({**AT_GRID, "bbox": "-460000,-1050000,-458000,-1049000", "crs": "EPSG:5514"}, 404),  # Praha
        ({**AT_GRID, "bbox": "590000,5330000,595000,5335000"}, 202),  # přesně 25 km² (obálka ve WGS84 je větší)
        ({**AT_GRID, "bbox": "1000000000,1000000000,1000001000,1000001000", "crs": "EPSG:3035"}, 400),  # mimo CRS
    ],
)
def test_dtm_bad_request(dtm_client, params, status):
    r = _dtm_get(dtm_client, "/api/dtm", **params)
    assert r.status_code == status, r.text
    assert status == 202 or r.json().get("reason") or r.json().get("detail")


def test_dtm_attribution_has_data_date():
    """Citace s datem dat (IGN, Dolní Sasko…) jde ke klientovi vyplněná, ne se zástupným textem."""
    from datetime import date

    from app import countries, dtm_api

    for c in countries.load_countries().values():
        assert "[data" not in dtm_api._attribution(c, date(2026, 12, 21)), c.code
    france = dtm_api._attribution(countries.load_countries()["FR"], date(2026, 12, 21))
    assert "2026-12-21" in france


def test_dtm_ellipsoidal_heights_are_not_served(monkeypatch, tmp_path):
    """Bez mřížky geoidu jsou výšky o ~45 m jinde: výpadek (503), ne výsledek do cache."""
    from app import dtm_api
    from app.pipeline import elevation_raster

    def provider(bounds, out_dir, log=None):
        log("⚠ Geoid EGM08-REDNAP se nestáhl (x): výšky zůstanou elipsoidické (o ~50 m vyšší).")
        return elevation_raster.SourceRasters(dtm=out_dir / "x.tif")

    monkeypatch.setattr(elevation_raster, "resolve_provider", lambda source, log=None: provider)
    grid = dtm_api.Grid("EPSG:25830", 600000.0, 4740000.0, 601000.0, 4741000.0, 5.0)
    (tmp_path / dtm_api.REQUEST_NAME).write_text(
        __import__("json").dumps({"source": "es_nav", **grid.as_dict()}), encoding="utf-8")
    dtm_api.compute(tmp_path)
    assert '"status": 503' in (tmp_path / dtm_api.ERROR_NAME).read_text(encoding="utf-8")
    assert not (tmp_path / dtm_api.RESULT_NAME).exists()


def test_dtm_pending_then_tiff(dtm_client):
    first = _dtm_get(dtm_client, "/api/dtm", **AT_GRID)
    assert first.status_code == 202
    assert int(first.headers["Retry-After"]) > 0
    ok = _dtm_get(dtm_client, "/api/dtm", **AT_GRID)
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/tiff"
    assert ok.content == b"II*\x00fake-tiff"
    assert ok.headers["X-Dtm-Source"] == "at_bev"
    assert ok.headers["X-Dtm-Resolution"] == "5"
    import urllib.parse

    assert "BEV" in urllib.parse.unquote(ok.headers["X-Dtm-Attribution"])
    assert len(dtm_client.computed) == 1  # druhý dotaz z cache


def test_dtm_cached_error_and_rate_limit(dtm_client, monkeypatch):
    from app import dtm_api

    grid = dtm_api.parse_grid(AT_GRID["bbox"], AT_GRID["crs"], AT_GRID["res"])
    key = grid.key("at_bev")
    dtm_api._write_error(dtm_api.entry_dir(key), dtm_api.DtmError(404, "none", "no data"))
    r = _dtm_get(dtm_client, "/api/dtm", **AT_GRID)
    assert r.status_code == 404 and r.json()["reason"] == "none"
    monkeypatch.setenv("DTM_API_MAX_PER_HOUR", "1")
    assert _dtm_get(dtm_client, "/api/dtm", **{**AT_GRID, "res": "2"}).status_code == 202
    limited = _dtm_get(dtm_client, "/api/dtm", **{**AT_GRID, "res": "4"})
    assert limited.status_code == 429 and limited.json()["reason"] == "rate_limited"


def test_dtm_grid_exact(monkeypatch, tmp_path):
    """Mřížka přesně na obálce: -te obálka, -ts round(šířka / res), float32, NoData −9999."""
    from app import dtm_api
    from app.pipeline import elevation_raster, prepare_lidar

    grid = dtm_api.Grid("EPSG:25833", 600000.0, 5340000.0, 602003.0, 5341000.0, 5.0)
    assert (grid.width, grid.height) == (401, 200)
    seen: list[list[str]] = []

    def fake_run(cmd, log=None):
        seen.append(cmd)
        Path(cmd[-1]).write_bytes(b"x")

    monkeypatch.setattr(prepare_lidar, "run_cmd", fake_run)
    monkeypatch.setattr(elevation_raster, "_gdal_tool", lambda name: name)
    monkeypatch.setattr(elevation_raster, "_is_krovak", lambda _p: False)
    dtm_api._warp_exact(tmp_path / "src.tif", tmp_path / "out.tif", grid, resampling="average")
    cmd = seen[0]
    te = cmd.index("-te")
    assert cmd[te + 1:te + 5] == ["600000.000", "5340000.000", "602003.000", "5341000.000"]
    ts = cmd.index("-ts")
    assert cmd[ts + 1:ts + 3] == ["401", "200"]
    assert "-tr" not in cmd and cmd[cmd.index("-dstnodata") + 1] == "-9999"
