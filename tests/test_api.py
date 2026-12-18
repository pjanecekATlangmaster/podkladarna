from __future__ import annotations

from pathlib import Path

import pytest

from app.settings import APP_VERSION


def test_index_cache_busts_static_assets(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert f'/static/app.js?v={APP_VERSION}' in html
    assert f'/static/style.css?v={APP_VERSION}' in html


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "disk_free_gb" in body
    assert "downloads_dir" in body
    assert isinstance(body["mail_configured"], bool)


def test_presets(client):
    r = client.get("/api/presets")
    assert r.status_code == 200
    presets = r.json()
    assert "sprint_2m" in presets
    assert "forest_7500" in presets
    assert "mtbo_10000" in presets
    assert "mtbo_15000" in presets
    assert presets["mtbo_10000"]["label"] == "MTBO 1:10000 · 5 m"
    assert presets["mtbo_15000"]["scalefactor"] == 1.5
    assert presets["mtbo_10000"]["group"] == "MTBO"


def test_create_job_rejects_laz_upload(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    r = client.post(
        "/api/jobs",
        data={
            "name": "upload",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
        },
        files=[
            ("dmr_files", ("DMR5G.laz", b"fake-laz-dmr", "application/octet-stream")),
            ("dmp_files", ("DMP1G.laz", b"fake-laz-dmp", "application/octet-stream")),
        ],
    )
    assert r.status_code == 400
    assert "upload" in r.json()["detail"].lower()


def test_create_job_output_mode_png_only(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    r = client.post(
        "/api/jobs",
        data={
            "name": "png-only",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png",
        },
    )
    assert r.status_code == 200
    assert r.json()["options"]["output_zip"] is False
    assert r.json()["options"]["output_georef"] is False


def test_create_job_output_georef_opt_in(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    off = client.post(
        "/api/jobs",
        data={
            "name": "georef-off",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
        },
    )
    assert off.status_code == 200
    assert off.json()["options"]["output_georef"] is False
    on = client.post(
        "/api/jobs",
        data={
            "name": "georef-on",
            "preset_id": "sprint_2m",
            "bbox": "14.41,50.08,14.43,50.09",
            "output_mode": "png_zip",
            "output_georef": "1",
        },
    )
    assert on.status_code == 200
    assert on.json()["options"]["output_georef"] is True
    assert on.json()["id"] != off.json()["id"]


def test_create_job_dedupes_same_bbox_while_active(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    data = {
        "name": "dup-a",
        "map_scale": "4000",
        "contour_interval": "2.5",
        "bbox": "14.40,50.08,14.42,50.09",
        "sm5_sheets": "PRAH77",
        "output_mode": "png_zip",
        "output_references": "1",
        "sprint_courtyard_olive": "1",
    }
    first = client.post("/api/jobs", data=data)
    assert first.status_code == 200
    job1 = first.json()
    second = client.post("/api/jobs", data={**data, "name": "dup-b"})
    assert second.status_code == 200
    job2 = second.json()
    assert job2["id"] == job1["id"]
    # Jiná volba = nový job.
    third = client.post(
        "/api/jobs",
        data={**data, "name": "dup-c", "output_mode": "png"},
    )
    assert third.status_code == 200
    assert third.json()["id"] != job1["id"]


def test_create_job_skips_reference_pngs(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    r = client.post(
        "/api/jobs",
        data={
            "name": "no-refs",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
            # bez volby = online šablony podkladů
        },
    )
    assert r.status_code == 200
    assert r.json()["options"]["output_references"] is False
    # Sentinel-2 jde i s online šablonami (online ho nahradit nejde).
    assert r.json()["options"]["output_sentinel"] is True

    r2 = client.post(
        "/api/jobs",
        data={
            "name": "with-refs",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
            "output_references": "1",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["options"]["output_references"] is True
    # Starší klient může Sentinel-2 vypnout zvlášť.
    assert r2.json()["options"]["output_sentinel"] is True
    r3 = client.post(
        "/api/jobs",
        data={
            "name": "refs-no-s2",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
            "output_references": "1",
            "output_sentinel": "0",
        },
    )
    assert r3.json()["options"]["output_sentinel"] is False




def test_create_job_dtm_source_options(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    def post(name: str, **extra: str):
        r = client.post(
            "/api/jobs",
            data={
                "name": name,
                "preset_id": "sprint_2m",
                "bbox": "14.40,50.08,14.42,50.09",
                "output_mode": "png_zip",
                "output_references": "1",
                **extra,
            },
        )
        assert r.status_code == 200, r.text
        return r.json()["options"]

    opts = post("dtm-default")
    assert opts["dtm_sprint"] is True
    assert opts["dtm_forest"] is True  # les a MTBO výchozí z DTM (3.18.0)
    opts = post("dtm-explicit", dtm_sprint="0", dtm_forest="1")
    assert opts["dtm_sprint"] is False
    assert opts["dtm_forest"] is True
    for dtm, expected in (("1", True), ("0", False)):  # jedna volba v GUI nastaví obě
        opts = post(f"dtm-all-{dtm}", dtm=dtm)
        assert opts["dtm_sprint"] is expected and opts["dtm_forest"] is expected
    opts = post("dtm-auto", dtm="auto")
    assert opts["dtm_sprint"] is True and opts["dtm_forest"] is False


def test_create_job_contour_formlines(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    def post(**extra: str):
        r = client.post(
            "/api/jobs",
            data={
                "name": "fl",
                "preset_id": "forest_10000",
                "bbox": "14.40,50.08,14.42,50.09",
                "output_mode": "png_zip",
                **extra,
            },
        )
        assert r.status_code == 200, r.text
        return r.json()["options"]["contour_formlines"]

    assert post() == "auto"
    assert post(contour_formlines="sparse") == "sparse"
    assert post(contour_formlines="more") == "more"
    assert post(contour_formlines="nonsense") == "auto"


def test_create_job_sprint_residual_paved(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    off = client.post(
        "/api/jobs",
        data={
            "name": "no-residual",
            "preset_id": "sprint_2m",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
            "output_references": "1",
            "sprint_courtyard_olive": "1",
        },
    )
    assert off.status_code == 200
    assert off.json()["options"]["sprint_residual_paved"] is False

    on = client.post(
        "/api/jobs",
        data={
            "name": "residual",
            "preset_id": "sprint_2m",
            "bbox": "14.56,50.10,14.58,50.11",
            "output_mode": "png_zip",
            "output_references": "1",
            "sprint_courtyard_olive": "1",
            "sprint_residual_paved": "1",
            "sprint_residual_size": "medium",
        },
    )
    assert on.status_code == 200
    assert on.json()["options"]["sprint_residual_paved"] is True
    assert on.json()["options"]["sprint_residual_size"] == "medium"


def test_create_job_duplicate_active_warns(client, monkeypatch):
    """Stejný aktivní job → nezaloží nový, vrátí duplicate_skipped + zprávu."""
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    payload = {
        "name": "Svedske sance MB",
        "map_scale": "10000",
        "contour_interval": "5",
        "bbox": "14.40,50.08,14.42,50.09",
        "output_mode": "png_zip",
        "output_references": "1",
        "sprint_courtyard_olive": "1",
        "kp_osm_priority": "1",
    }
    first = client.post("/api/jobs", data=payload)
    assert first.status_code == 200
    first_id = first.json()["id"]
    assert first.json().get("duplicate_skipped") is not True

    second = client.post("/api/jobs", data=payload)
    assert second.status_code == 200
    body = second.json()
    assert body["id"] == first_id
    assert body["duplicate_skipped"] is True
    assert body["duplicate_message"] == (
        f"Nový job se nezaložil – stejný výřez a volby už čekají (job {first_id[:8]}…, „Svedske sance MB“)."
    )

    # Stejný výřez z anglické stránky = jiný výstup (anglický ZIP) → vlastní job.
    english = client.post("/api/jobs?lang=en", data=payload)
    assert english.status_code == 200
    assert english.json().get("duplicate_skipped") is not True
    assert english.json()["id"] != first_id
    assert english.json()["options"]["lang"] == "en"
    again = client.post("/api/jobs?lang=en", data=payload).json()
    assert again["duplicate_message"].startswith("No new job was created – the same area and options are already")


def test_map_options(client):
    r = client.get("/api/map_options")
    assert r.status_code == 200
    body = r.json()
    assert body["scales"] == [4000, 7500, 10000, 15000]
    assert body["contours_by_scale"]["4000"] == [2.0, 2.5, 5.0]
    assert body["contours_by_scale"]["10000"] == [5.0]
    assert body["default_contour_by_scale"]["4000"] == 2.5
    assert body["custom"]["step"] == 500
    assert body["custom"]["ranges"] == {"sprint": [3000, 5000], "les": [5000, 25000], "mtbo": [5000, 25000]}


@pytest.mark.parametrize(
    "scale, extra, status, expected",
    [
        ("10000", {}, 200, ["les"]),
        ("15000", {}, 200, ["mtbo"]),
        ("10000", {"map_types": ["les", "mtbo"]}, 200, ["les", "mtbo"]),
        ("10000", {"map_types": "xyz"}, 400, None),
        ("10000", {"map_types_form": "1"}, 400, None),  # GUI bez zaškrtnutí
        # Vlastní měřítko posuvníkem: typ mapy z karty, rozsah podle typu (les i MTBO do 1:25 000).
        ("12500", {"map_kind": "les"}, 200, ["les"]),
        ("20000", {"map_kind": "mtbo"}, 200, ["mtbo"]),
        ("3000", {"map_kind": "sprint"}, 200, None),
        ("20000", {"map_kind": "mtbo", "map_types": ["les", "mtbo"]}, 200, ["les", "mtbo"]),
        ("20000", {"map_kind": "les", "map_types": ["les"]}, 200, ["les"]),
        ("25500", {"map_kind": "les", "map_types": ["les"]}, 400, None),
        ("20000", {"map_kind": "les"}, 200, ["les"]),  # API bez map_types: typ z karty
        ("12700", {}, 400, None),
    ],
)
def test_create_job_map_types(client, monkeypatch, scale, extra, status, expected):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    data = {
        "name": "mt-job",
        "map_scale": scale,
        "contour_interval": "5",
        "bbox": "14.40,50.08,14.42,50.09",
        "output_mode": "png_zip",
        **extra,
    }
    r = client.post("/api/jobs", data=data)
    assert r.status_code == status
    if expected is not None:
        assert r.json()["options"]["map_types"] == expected


def test_create_job_with_map_scale(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    r = client.post(
        "/api/jobs",
        data={
            "name": "scale-job",
            "map_scale": "10000",
            "contour_interval": "5",
            "bbox": "14.40,50.08,14.42,50.09",
            "output_mode": "png_zip",
            "output_references": "1",
            "sprint_courtyard_olive": "1",
            "kp_osm_priority": "1",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["preset_id"] == "forest_10000"
    assert body["options"]["map_scale"] == 10000
    assert body["options"]["contour_interval"] == 5.0
    assert body["options"]["scalefactor"] == 1.0
    # Les / 1:10000 → footway default OFF (pole chybí ve payloadu).
    assert body["options"]["kp_osm_footway_as_sidewalk"] is False

    bad = client.post(
        "/api/jobs",
        data={
            "name": "bad-contour",
            "map_scale": "10000",
            "contour_interval": "2.5",
            "bbox": "14.40,50.08,14.42,50.09",
        },
    )
    assert bad.status_code == 400
    assert "ekvidistance" in bad.json()["detail"].lower()


def test_footway_as_sidewalk_default_by_scale(client, monkeypatch):
    """Sprint 1:4000 → footway ON; les/MTBO → OFF; hodnota z formuláře se ignoruje."""
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    base = {
        "bbox": "14.40,50.08,14.42,50.09",
        "output_mode": "png_zip",
        "output_references": "1",
        "sprint_courtyard_olive": "1",
        "kp_osm_priority": "1",
    }

    sprint = client.post(
        "/api/jobs",
        data={
            **base,
            "name": "footway-sprint",
            "map_scale": "4000",
            "contour_interval": "2.5",
        },
    )
    assert sprint.status_code == 200
    assert sprint.json()["preset_id"].startswith("sprint")
    assert sprint.json()["options"]["kp_osm_footway_as_sidewalk"] is True

    forest = client.post(
        "/api/jobs",
        data={
            **base,
            "name": "footway-forest",
            "map_scale": "10000",
            "contour_interval": "5",
        },
    )
    assert forest.status_code == 200
    assert forest.json()["options"]["kp_osm_footway_as_sidewalk"] is False

    mtbo = client.post(
        "/api/jobs",
        data={
            **base,
            "name": "footway-mtbo",
            "map_scale": "15000",
            "contour_interval": "5",
        },
    )
    assert mtbo.status_code == 200
    assert mtbo.json()["options"]["kp_osm_footway_as_sidewalk"] is False

    # Pevný default: hodnota z formuláře se ignoruje.
    ignored = client.post(
        "/api/jobs",
        data={
            **base,
            "name": "footway-sprint-ignored",
            "map_scale": "4000",
            "contour_interval": "2.5",
            "kp_osm_footway_as_sidewalk": "0",
        },
    )
    assert ignored.status_code == 200
    assert ignored.json()["options"]["kp_osm_footway_as_sidewalk"] is True
    # Kupky a ďolíky: pevně vypnuto ve sprintu a MTBO, zapnuto v lese.
    assert sprint.json()["options"]["include_knolls"] is False
    assert mtbo.json()["options"]["include_knolls"] is False
    assert forest.json()["options"]["include_knolls"] is True


def test_create_job_rejects_missing_preset(client):
    r = client.post(
        "/api/jobs",
        data={
            "name": "bez-presetu",
            "bbox": "14.40,50.08,14.42,50.09",
        },
    )
    assert r.status_code == 400
    detail = r.json()["detail"].lower()
    assert "měřítko" in detail or "meritko" in detail


def test_create_job_rejects_missing_bbox(client):
    r = client.post(
        "/api/jobs",
        data={"name": "bez-vyrezu", "map_scale": "4000", "contour_interval": "2.5"},
    )
    assert r.status_code == 400
    assert "bbox" in r.json()["detail"].lower() or "výřez" in r.json()["detail"].lower()


def test_create_job_ignores_legacy_use_kp(client, monkeypatch):
    import app.main as main

    monkeypatch.setattr(
        main,
        "query_sm5_sheets",
        lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}],
    )
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)

    base = {
        "name": "kp-flag",
        "map_scale": "10000",
        "contour_interval": "5",
        "bbox": "14.40,50.08,14.42,50.09",
        "output_mode": "png_zip",
        "output_references": "1",
        "sprint_courtyard_olive": "1",
        "kp_osm_priority": "1",
    }
    r = client.post("/api/jobs", data={**base, "name": "kp-default"})
    assert r.status_code == 200
    assert "use_kp" not in r.json()["options"]

    # Starý klient posílající use_kp=1: pole se ignoruje, job vznikne.
    r1 = client.post("/api/jobs", data={**base, "name": "kp-on", "use_kp": "1"})
    assert r1.status_code == 200
    assert "use_kp" not in r1.json()["options"]


def test_create_job_osm_objects_option(client, monkeypatch):
    """Jedna volba „Objekty OSM“ (auto / vše / žádné); dílčí volby starších klientů ji zapnou, „OSM detaily“ se ignorují."""
    from app import main

    monkeypatch.setattr(main, "query_sm5_sheets", lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}])
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    base = {"name": "OSM objekty", "map_scale": "4000", "bbox": "14.40,50.08,14.401,50.081"}
    cases = [
        ({}, "auto"),  # výchozí: základní sada ve sprintu (3.19.0)
        ({"kp_osm_objects": "1"}, True),
        ({"kp_osm_objects": "none"}, "none"),
        ({"kp_osm_lamps": "1"}, True),
        ({"kp_osm_priority": "1"}, "auto"),
    ]
    for i, (extra, want) in enumerate(cases):
        r = client.post("/api/jobs", data={**base, **extra, "bbox": f"14.40,50.08,14.40{i + 1},50.081"})
        assert r.status_code == 200, r.text
        opts = r.json()["options"]
        assert opts["kp_osm_objects"] == want
        assert "kp_osm_priority" not in opts


def test_index_html(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Podkladárna" in r.text
    assert 'name="use_kp"' not in r.text
    assert 'id="use_kp"' not in r.text
    assert 'id="preset-bez-kp"' not in r.text
    assert "volitelný hybrid" not in r.text
    assert "volně inspirováno" in r.text
    assert '<option value="1" selected>' in r.text  # DTM výchozí pro všechny mapy (3.18.0)
    assert 'id="include_knolls"' not in r.text  # pevný default podle presetu, bez volby ve formuláři
    assert "Knolly z DMR" not in r.text
    assert 'id="knoll-hint"' not in r.text
    assert 'name="force_refresh"' in r.text
    assert 'id="estimate-warning"' in r.text
    assert "refreshEstimateWarning" in (Path(__file__).resolve().parent.parent / "web/static/app.js").read_text(encoding="utf-8")
    assert 'id="output-advanced"' in r.text
    assert "Znovu stáhnout a spočítat podklady" in r.text
    assert "Force refresh" not in r.text
    html = r.text
    assert "bbox-map" in html
    assert "O co jde" in html
    assert "Jak na to" in html
    assert "PNG náhled mapy" in html
    assert "privátní režim" in html
    assert "ocením" in html
    assert "indikativní" not in html
    assert "zeměměřičské" not in html
    assert "48 hodin" in html
    assert "spam" in html
    assert "obvykle hotové do hodiny" in html
    assert "Webový náhled" not in html
    assert "Jen PNG náhled" not in html
    assert 'name="map_scale"' in html
    assert 'name="contour_interval"' in html
    assert 'name="preset_id"' not in html
    assert 'name="output_georef"' in html
    assert 'id="output_georef" value="1"' in html
    assert 'id="output_georef" value="1" checked' not in html
    assert 'name="output_mode"' not in html
    assert "Formát" not in html
    assert "Georeferencovaný GeoTIFF do ZIPu" in html
    assert 'name="output_references"' in html
    assert 'id="output_references" value="1" aria-describedby' in html and "Stáhnout referenční šablony předem" in html
    assert 'name="sprint_courtyard_fill"' not in html
    assert "DTM kraje" in html
    assert "ZABAGED → OSM → DTM kraje" in html
    assert 'name="contour_formlines"' in html
    assert "Podle země – výchozí (v Česku ne, na severu víc)</option>" in html
    assert '<option value="2" selected>' in html
    assert 'name="sprint_residual_paved"' in html
    assert 'name="sprint_residual_size"' in html
    assert "OSM_residential_zbytek" in html
    assert "Objekty OSM" in html and "OSM detaily" not in html
    assert "kp_osm_priority" not in html and "kp_osm_benches" not in html
    assert "kp_osm_footway_as_sidewalk" not in html
    assert "Dřevěný chodník" not in html
    assert "boardwalk" not in html.lower()
    assert "courtyard-fill-wrap" not in html
    assert "residual-paved-wrap" in html
    assert 'id="residual-paved-options" class="hidden"' in html
    assert 'id="residual-paved-hint"' in html
    assert "pracovní podklad" in html
    assert "jasně danými" in html
    assert "postaru" in html
    assert "/static/logo.png" in html
    assert "/static/leaflet/leaflet.js" in html
    assert "unpkg.com" not in html
    assert 'name="run_vectors"' not in html
    assert 'name="zabaged_file"' not in html
    assert 'name="dmr_files"' not in html
    assert "job-detail" in html
    assert "jobs-view-detail" in html
    assert "jobs-list" in html
    assert f"Podkladárna v{APP_VERSION}" in html
    assert 'id="whats-new"' in html
    assert "github.com/pjanecekATlangmaster/podkladarna/issues" in html
    assert "zpětnou vazbu" in html
    assert 'id="job-feedback"' in html
    assert 'id="feedback-form"' in html
    assert "janecek@datais.cz" not in html
    assert "tel:+420733575541" not in html
    assert "733&nbsp;575&nbsp;541" not in html
    assert "jobs-live" in html
    assert "jobs-view-list" in html
    assert 'href="/licence"' in html
    assert 'href="/podpora"' in html
    assert "creativecommons.org/licenses/by/4.0" in html
    assert "DEPLOY.md" not in html
    assert "output-disciplines-hint" in html

def test_support_page(client):
    r = client.get("/podpora")
    assert r.status_code == 200
    html = r.text
    assert "78821001/5500" in html
    assert "/static/podpora-qr.svg" in html
    assert "dobrovolné" in html
    assert f"/static/style.css?v={APP_VERSION}" in html
    assert client.get("/static/podpora-qr.svg").status_code == 200


def test_licence_page(client):
    r = client.get("/licence")
    assert r.status_code == 200
    html = r.text
    assert "MIT" in html
    assert "ČÚZK" in html
    assert "ZABAGED" in html
    assert "Karttapullautin" in html
    assert "Leaflet" in html
    assert "OpenStreetMap" in html
    assert "Petr Janeček" in html
    assert f"/static/style.css?v={APP_VERSION}" in html


def test_download_oom_redirects_to_main_zip(client, tmp_path, monkeypatch):
    """Starší URL /download/oom vrací stejný balíček jako /download."""
    from app import db, main

    monkeypatch.setattr(main, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.sqlite")
    db.init_db()
    job = db.create_job("Nusle MTBO", "mtbo_10000", {})
    job_id = job["id"]
    out = tmp_path / "jobs" / job_id / "output"
    out.mkdir(parents=True, exist_ok=True)
    (out / "podkladarna_output.zip").write_bytes(b"zip")
    db.update_job(job_id, status="done", phase="done")

    r = client.get(f"/api/jobs/{job_id}/download/oom")
    assert r.status_code == 200
    assert r.content == b"zip"
    cd = r.headers.get("content-disposition", "")
    assert "podkladarna" in cd
    assert "nusle" in cd.casefold() and "mtbo" in cd.casefold()
    assert job_id not in cd


def test_download_georef_previews_zip(client, tmp_path, monkeypatch):
    from app import db, main

    monkeypatch.setattr(main, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.sqlite")
    db.init_db()
    job = db.create_job("Nusle park", "forest_10000", {})
    job_id = job["id"]
    out = tmp_path / "jobs" / job_id / "output"
    preview = out / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    (preview / "NuslePark-les.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    (preview / "NuslePark-les.pgw").write_text(
        "1\n0\n0\n-1\n-750000\n-1050000\n", encoding="utf-8"
    )
    (preview / "oom_preview.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 8)

    # Během běhu jobu se georef ZIP nenabízí ani nestaví (rozpracovaný výstup).
    db.update_job(job_id, status="running", phase="oom")
    assert client.get(f"/api/jobs/{job_id}").json()["has_georef_previews"] is False
    assert client.get(f"/api/jobs/{job_id}/download/georef-previews").status_code == 409
    db.update_job(job_id, status="done", phase="done")

    detail = client.get(f"/api/jobs/{job_id}")
    assert detail.status_code == 200
    assert detail.json()["has_georef_previews"] is True

    r = client.get(f"/api/jobs/{job_id}/download/georef-previews")
    assert r.status_code == 200
    import zipfile
    from io import BytesIO

    with zipfile.ZipFile(BytesIO(r.content)) as zf:
        names = set(zf.namelist())
    assert "NuslePark-les.png" in names
    assert "NuslePark-les.pgw" in names
    assert "oom_preview.png" not in names
    cd = r.headers.get("content-disposition", "")
    assert "georef" in cd.casefold()


def test_download_georef_previews_zip_geotiff_only(client, tmp_path, monkeypatch):
    from app import db, main

    monkeypatch.setattr(main, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.sqlite")
    db.init_db()
    job = db.create_job("Nusle park", "forest_10000", {})
    job_id = job["id"]
    preview = tmp_path / "jobs" / job_id / "output" / "preview"
    preview.mkdir(parents=True, exist_ok=True)
    # Po jobu zbyde jen GeoTIFF (pracovní PNG se maže).
    (preview / "NuslePark-les.tif").write_bytes(b"II*\x00" + b"\0" * 64)
    (preview / "oom_preview.jpg").write_bytes(b"\xff\xd8" + b"\0" * 8)
    db.update_job(job_id, status="done", phase="done")

    assert client.get(f"/api/jobs/{job_id}").json()["has_georef_previews"] is True
    r = client.get(f"/api/jobs/{job_id}/download/georef-previews")
    assert r.status_code == 200
    import zipfile
    from io import BytesIO

    with zipfile.ZipFile(BytesIO(r.content)) as zf:
        names = set(zf.namelist())
    assert names == {"README.txt", "NuslePark-les.tif"}


def test_zip_download_filename_uses_project_name(tmp_path, monkeypatch):
    from app import db

    monkeypatch.setattr(db, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "jobs.sqlite")
    db.init_db()
    a = db.create_job("Nusle", "forest_10000", {})
    b = db.create_job("Nusle", "forest_10000", {})
    c = db.create_job("Jiný", "forest_10000", {})
    assert db.zip_download_filename(a["id"], a["name"]) == "podkladarna-nusle.zip"
    assert db.zip_download_filename(b["id"], b["name"]) == "podkladarna-nusle-2.zip"
    assert db.zip_download_filename(c["id"], c["name"]) == "podkladarna-jiný.zip"
    assert db.safe_zip_stem("a/b:c*?.zip") == "abc.zip"
    assert db.safe_zip_stem("") == "podkladarna"
    assert db.zip_download_filename("x", "") == "podkladarna.zip"
    # Mezinárodní verze (zadání z anglické stránky) stahuje omapic-<projekt>.zip.
    assert db.zip_download_filename(a["id"], a["name"], "omapic") == "omapic-nusle.zip"
    from app.main import download_prefix

    assert download_prefix({"options": {"lang": "en"}}) == "omapic" and download_prefix({"options": {}}) == "podkladarna"
    # Česky zadaný job na mezinárodní doméně je také Omapic (Petr 2026-11-19).
    monkeypatch.setenv("SITES", "podkladarna.kibos.link=cs:free:CZ,omapic.example=en:paid:*")
    assert download_prefix({"options": {"lang": "cs", "site": "omapic.example"}}) == "omapic"
    assert download_prefix({"options": {"lang": "cs", "site": "podkladarna.kibos.link"}}) == "podkladarna"


def test_logo_png(client):
    r = client.get("/static/logo.png")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/png")
    assert len(r.content) > 100


def test_favicon(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")


def test_copy_reusable_lidar(data_dir):
    import app.db as db

    db.init_db()
    src = db.create_job("stary", "sprint_2m", {"bbox_wgs84": [14.4, 50.08, 14.42, 50.09]})
    dest = db.create_job("novy", "sprint_2m", {})
    lidar = db.JOBS_DIR / src["id"] / "work" / "lidar"
    lidar.mkdir(parents=True, exist_ok=True)
    (lidar / "merged_crop.laz").write_bytes(b"x" * 2000)
    zabaged = db.JOBS_DIR / src["id"] / "input" / "zabaged"
    zabaged.mkdir(parents=True, exist_ok=True)
    (zabaged / "Zabaged_ags.zip").write_bytes(b"old-zip")
    copied = db.copy_reusable_work(src["id"], dest["id"])
    assert any("merged_crop.laz" in name for name in copied)
    assert (db.JOBS_DIR / dest["id"] / "work" / "lidar" / "merged_crop.laz").exists()
    assert not any("zabaged" in name for name in copied)
    assert not (db.JOBS_DIR / dest["id"] / "input" / "zabaged" / "Zabaged_ags.zip").exists()
    assert db.get_job(src["id"])["has_reusable_lidar"] is True
    assert db.bbox_close(src["options"]["bbox_wgs84"], [14.4, 50.08, 14.42, 50.09])


def test_copy_reusable_lidar_pair_skips_kp_merged(data_dir):
    """S dvojicí ground + veg se KP merged_crop nepřenáší (velký a nepotřebný)."""
    import app.db as db

    db.init_db()
    src = db.create_job("stary", "sprint_2m", {})
    dest = db.create_job("novy", "sprint_2m", {})
    lidar = db.JOBS_DIR / src["id"] / "work" / "lidar"
    lidar.mkdir(parents=True, exist_ok=True)
    for name in ("ground_merged.laz", "veg_merged.laz", "merged_crop.laz"):
        (lidar / name).write_bytes(b"x" * 2000)
    copied = db.copy_reusable_work(src["id"], dest["id"])
    names = sorted(name.rsplit("/", 1)[-1] for name in copied)
    assert names == ["ground_merged.laz", "veg_merged.laz"]
    dest_lidar = db.JOBS_DIR / dest["id"] / "work" / "lidar"
    assert (dest_lidar / "ground_merged.laz").read_bytes() == b"x" * 2000


@pytest.mark.parametrize(
    "scale, contour, types, bbox, err",
    [
        ("4000", "2.5", None, "14.40,50.08,14.42,50.095", None),  # sprint ~2,4 km² pod limitem 4 km²
        ("4000", "2.5", None, "14.40,50.08,14.43,50.10", "max 4 km² (např. 2 × 2 km)"),  # sprint ~4,8 km²
        ("10000", "5", "les", "14.40,50.08,14.45,50.11", None),  # les ~11,9 km² pod limitem 15 km²
        ("10000", "5", "les", "14.40,50.08,14.456,50.116", "do 15 km²"),  # les ~16 km² nad limitem
        ("15000", "5", "les", "14.40,50.08,14.456,50.116", "do 15 km²"),
        ("7500", "5", "les,mtbo", "14.40,50.08,14.456,50.116", "do 15 km²"),  # 1:7500 vždy 15 km²
        ("7500", "5", "mtbo", "14.40,50.08,14.456,50.116", "do 15 km²"),
        ("10000", "5", "les,mtbo", "14.40,50.08,14.456,50.116", None),  # ~16 km², MTBO do 20
        ("10000", "5", "mtbo", "14.40,50.08,14.456,50.116", None),
        ("15000", "5", "mtbo", "14.40,50.08,14.456,50.116", None),
        ("10000", "5", "les,mtbo", "14.40,50.08,14.470,50.122", "20 km²"),  # ~23 km² nad 20
        ("15000", "5", "mtbo", "14.40,50.08,14.470,50.122", "20 km²"),
    ],
)
def test_create_job_area_limit_by_type(client, monkeypatch, scale, contour, types, bbox, err):
    """Sprint 4 km², 1:7500 vždy 15 km², les bez MTBO 15 km², MTBO v 1:10 000 a 1:15 000 20 km²."""
    from app import main

    monkeypatch.setattr(main, "query_sm5_sheets", lambda *a, **k: [{"mapnom": "PRAH77", "name": "Praha 7-7"}])
    monkeypatch.setattr(main, "check_create_job", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "enqueue", lambda *_a, **_k: None)
    monkeypatch.setattr(main.worker, "queue_position", lambda *_a, **_k: 0)
    data = {"name": f"limit-{scale}-{bbox}", "map_scale": scale, "contour_interval": contour, "bbox": bbox}
    if types:
        data["map_types"] = types
    r = client.post("/api/jobs", data=data)
    if err is None:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 400
        assert err in r.json()["detail"]


def test_mtbo_scale_7500_in_web():
    root = Path(__file__).resolve().parent.parent / "web"
    assert "mtbo: [7500, 10000, 15000]" in (root / "static" / "app.js").read_text(encoding="utf-8")
    from app.i18n import render_placeholders

    html = render_placeholders((root / "index.html").read_text(encoding="utf-8"), "cs")
    assert any("MTBO" in ln and "1:25 000" in ln for ln in html.splitlines() if "map-kind-card" in ln)


# (země předchozího jobu, země nového, převzít LAZ) – u hranice (České Velenice / Gmünd) je tentýž výřez
# na české doméně CZ a na mezinárodní AT; český LAZ v S-JTSK se do jiné země nepřebírá.
@pytest.mark.parametrize(
    "prev_country, country, reuse",
    [(None, "CZ", True), ("CZ", "CZ", True), ("CZ", "AT", False), ("AT", "AT", True)],
)
def test_reuse_lidar_only_same_country(prev_country, country, reuse):
    from app.main import can_reuse_lidar

    bbox = [14.95, 48.76, 14.97, 48.77]
    opts = {"bbox_wgs84": bbox, **({"country": prev_country} if prev_country else {})}
    assert can_reuse_lidar({"has_reusable_lidar": True, "options": opts}, bbox, country) is reuse
    assert can_reuse_lidar({"has_reusable_lidar": False, "options": opts}, bbox, country) is False


@pytest.mark.parametrize(
    "host, visible",
    [
        ("podkladarna.example", {"cz-old", "cz-site"}),  # česká doména: jen české joby
        ("omapic.example", {"intl"}),  # mezinárodní doména: jen své
        ("jina.example", {"cz-old", "cz-site"}),  # Host mimo SITES = Podkladárna
    ],
)
def test_jobs_list_only_own_site_jobs(client, monkeypatch, host, visible):
    """Joby Omapic nejsou v seznamu Podkladárny (a naopak); běžící cizí job jen anonymně."""
    import app.main as main
    from app import db

    monkeypatch.setenv("SITES", "podkladarna.example=cs:free:CZ,omapic.example=en:paid:*")
    ids = {
        "cz-old": db.create_job("cz-old", "sprint_2m", {})["id"],
        "cz-site": db.create_job("cz-site", "sprint_2m", {"site": "podkladarna.example", "lang": "cs"})["id"],
        "intl": db.create_job("intl", "sprint_2m", {"site": "omapic.example", "lang": "en"})["id"],
    }
    db.update_job(ids["intl"], status="running", started_at=db._utcnow())
    monkeypatch.setattr(main.worker, "queue_snapshot", lambda: {
        "busy": True, "current": ids["intl"], "queued": [ids["cz-site"]], "queue_size": 1,
    })
    data = client.get("/api/jobs", headers={"host": host}).json()
    assert {j["name"] for j in data["jobs"]} == visible
    if "intl" in visible:
        assert data["current"] == ids["intl"] and data["private_live"] is None
        assert data["queued"] == [] and data["queue_size"] == 1
    else:
        assert data["current"] is None and data["queued"] == [ids["cz-site"]]
        assert data["private_live"]["status"] == "running"  # vytížení serveru bez jména a výřezu
        assert set(data["private_live"]) == {"status", "started_at"}


@pytest.mark.parametrize("private_current", [True, False])
def test_jobs_list_hides_private_job_ids(client, monkeypatch, private_current):
    """ID privátního jobu téže domény není v seznamu ani ve snapshotu fronty; veřejné beze změny."""
    import app.main as main
    from app import db

    pub = [db.create_job(f"pub{i}", "sprint_2m", {})["id"] for i in range(3)]
    priv = [db.create_job(f"priv{i}", "sprint_2m", {"private": True})["id"] for i in range(3)]
    current = priv[0] if private_current else pub[0]
    db.update_job(current, status="running", started_at=db._utcnow())
    snap = {
        "busy": True, "current": current,
        "queued": [priv[1], pub[1]], "queue_size": 2,
        "prefetching": [pub[2], priv[2]], "prefetch_queued": [priv[1]],
    }
    monkeypatch.setattr(main.worker, "queue_snapshot", lambda: dict(snap))
    data = client.get("/api/jobs").json()
    assert not set(priv) & {j["id"] for j in data["jobs"]}
    assert {j["name"] for j in data["jobs"]} == {"pub0", "pub1", "pub2"}
    assert data["queued"] == [pub[1]] and data["queue_size"] == 2
    assert data["prefetching"] == [pub[2]] and data["prefetch_queued"] == []
    if private_current:
        assert data["current"] is None
        assert set(data["private_live"]) == {"status", "started_at"}
    else:
        assert data["current"] == pub[0] and data["private_live"] is None


def test_jobs_list_public_only_unchanged(client, monkeypatch):
    """Bez privátních a cizích jobů je snapshot fronty předán beze změny."""
    import app.main as main
    from app import db

    ids = [db.create_job(f"pub{i}", "sprint_2m", {})["id"] for i in range(3)]
    snap = {
        "busy": True, "draining": False, "shared_busy": False, "current": ids[0],
        "queued": [ids[1]], "queue_size": 1, "prefetching": [ids[2]], "prefetch_queued": [],
        "max_concurrent": 1, "max_queue_size": 5, "job_timeout_minutes": 60,
    }
    monkeypatch.setattr(main.worker, "queue_snapshot", lambda: dict(snap))
    data = client.get("/api/jobs").json()
    assert {k: data[k] for k in snap} == snap
    assert data["private_live"] is None
    assert [j["id"] for j in data["jobs"]] == [j["id"] for j in db.list_jobs(include_private=False)]
