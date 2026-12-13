"""Sentinel-2 jako podklad: výběr snímku, maska SCL, šablony v .omap, ZIP."""

from __future__ import annotations

import io
import subprocess
import json
from datetime import date
from pathlib import Path

import pytest

from app.pipeline import sentinel2 as s2
from app.pipeline.oom_layers import collect_oom_templates


def _scene(day: str, cloud: float = 0.0) -> s2.Scene:
    return s2.Scene(f"S2_{day}", date.fromisoformat(day), cloud, {}, 1000.0)


@pytest.mark.parametrize(
    ("days", "clear", "expected"),
    [
        # nejnovější jasný v období
        (["2026-11-05", "2026-10-16"], {"2026-11-05", "2026-10-16"}, "2026-11-05"),
        # zatažené se přeskočí, druhá dlaždice téhož dne se neověřuje znovu
        (["2026-11-05", "2026-11-05", "2026-10-16"], {"2026-10-16"}, "2026-10-16"),
        # nic jasného
        (["2026-11-05"], set(), None),
    ],
)
def test_pick_newest_clear(days, clear, expected):
    calls = []

    def is_clear(sc):
        calls.append(sc.day)
        return sc.day.isoformat() in clear

    picked = s2.pick_newest_clear([_scene(d) for d in days], is_clear)
    assert (picked.day.isoformat() if picked else None) == expected
    assert len(calls) == len(set(calls))


def test_same_day_tiles_are_one_mosaic():
    a = s2.Scene("A", date(2026, 11, 5), 12.0, {"scl": "a.tif"}, 0.0)
    b = s2.Scene("B", date(2026, 11, 5), 3.0, {"scl": "b.tif"}, 0.0)
    old = s2.Scene("C", date(2026, 10, 3), 0.0, {"scl": "c.tif"}, 0.0)
    got = s2.day_mosaics([b, a, old])
    assert [sc.item_id for sc in got] == ["B", "C"]
    # nejméně zatažená dlaždice dne je hlavní a v mozaice poslední (překryje ostatní)
    assert got[0].hrefs("scl") == ["a.tif", "b.tif"]


def test_slots_last_half_year_by_three_months():
    assert s2.slot_ends(date(2026, 11, 5)) == [date(2026, 11, 5), date(2026, 8, 7), date(2026, 5, 9)]


def test_bad_share_counts_clouds_snow_and_nodata():
    # 4 = vegetace, 5 = holá půda, 8/9 mraky, 11 sníh, 0 bez dat
    assert s2.bad_share(bytes([4, 5, 4, 5])) == 0.0
    assert s2.bad_share(bytes([4, 8, 11, 0])) == 0.75
    assert s2.bad_share(b"") == 1.0
    assert s2.snow_share(bytes([4, 11, 11, 8])) == 0.5


def test_search_parses_stac_and_sorts_newest_first():
    def feat(iid, dt, cloud, href="https://x/"):
        assets = {k: {"href": href + k + ".tif"} for k in ("visual", "scl", "nir", "red", "green")}
        assets["nir"]["raster:bands"] = [{"offset": -0.1, "scale": 0.0001}]
        return {"id": iid, "properties": {"datetime": dt, "eo:cloud_cover": cloud}, "assets": assets}

    payload = {
        "features": [
            feat("old", "2026-09-26T10:00:00Z", 1.0),
            feat("new", "2026-11-05T10:00:00Z", 3.0),
            feat("s3", "2026-11-04T10:00:00Z", 0.0, href="s3://bucket/"),  # jen https
        ]
    }
    seen = {}

    def opener(req, timeout):
        seen["body"] = json.loads(req.data)
        return io.BytesIO(json.dumps(payload).encode())

    scenes = s2.search_scenes((14.0, 50.0, 14.1, 50.1), today=date(2026, 11, 5), opener=opener)
    assert [sc.item_id for sc in scenes] == ["new", "old"]
    assert scenes[0].dn_offset == pytest.approx(1000.0)
    assert seen["body"]["collections"] == ["sentinel-2-l2a"]


def test_sentinel_templates_hidden_with_date(tmp_path):
    refs = {}
    for name in ("sentinel2_2026-08-01.jpg", "sentinel2_2026-11-05.jpg"):
        p = tmp_path / name
        p.write_bytes(b"x")
        refs[p.stem] = p
    tpls = collect_oom_templates(tmp_path, built_refs=refs)
    assert [t.label for t in tpls] == ["Sentinel-2 2026-11-05", "Sentinel-2 2026-08-01"]
    assert all(not t.visible for t in tpls)
    assert tpls[0].relpath == "references/sentinel2_2026-11-05.jpg"


def test_info_text_has_date_and_attribution():
    text = s2.info_text([_scene("2026-11-05"), _scene("2025-09-26")])
    assert "sentinel2_2026-11-05.jpg – datum snímku 2026-11-05" in text
    assert "_nir" not in text
    assert "Copernicus Sentinel 2025, 2026" in text


def test_readme_lists_sentinel_with_other_references():
    from app.pipeline.package_oom import oom_readme

    info = s2.info_text([_scene("2026-11-05")])
    readme = oom_readme({"reference_layers": ["osm.png"]}, sentinel_info=info)
    refs = readme.split("Referenční podklady (složka references/)", 1)[1]
    assert "- osm.png" in refs and "sentinel2_2026-11-05.jpg" in refs and "Copernicus Sentinel 2026" in refs


@pytest.mark.parametrize(
    "options, expected",
    [
        ({"output_sentinel": True, "map_scale": 10000}, True),  # les + MTBO
        ({"output_sentinel": True, "map_scale": 4000, "contour_interval": 2.5}, False),  # sprint
        ({"output_sentinel": False, "map_scale": 10000}, False),
    ],
)
def test_sentinel_only_outside_sprint(options, expected):
    """Ve sprintu se snímky Sentinel-2 do ZIPu nebalí (Petr 2026-11-20), les a MTBO je mají dál."""
    from app.pipeline.run_job import job_wants_sentinel

    assert job_wants_sentinel("forest_10000", options) is expected


@pytest.mark.parametrize(
    ("tci_failures", "expected_days"),
    [
        # useknutá odpověď S3 jednou: opakování čtení stačí, snímek zůstane
        ({"2026-11-05": 1}, ["2026-11-05", "2026-08-20"]),
        # snímek nejde přečíst ani opakovaně: další jasný kandidát téhož období, starší snímek zůstává
        ({"2026-11-05": 99}, ["2026-10-16", "2026-08-20"]),
        # druhé období nemá jiného kandidáta: zůstane první snímek, bez výjimky
        ({"2026-08-20": 99}, ["2026-11-05"]),
    ],
)
def test_unreadable_scene_is_retried_then_next_candidate(tmp_path, monkeypatch, tci_failures, expected_days):
    monkeypatch.setattr(s2, "RENDER_RETRY_WAIT_S", 0)
    slots = {
        date(2026, 12, 1): [_scene("2026-11-05"), _scene("2026-10-16")],
        date(2026, 9, 2): [_scene("2026-08-20")],
        date(2026, 6, 4): [],
    }
    monkeypatch.setattr(s2, "search_scenes", lambda bbox, today, days: slots[today])
    monkeypatch.setattr(s2, "scl_shares", lambda *a, **k: (0.0, 0.0))
    monkeypatch.setattr(s2.Scene, "hrefs", lambda self, key: [self.day.isoformat()])
    left = dict(tci_failures)

    def run_cmd(cmd, log=None):
        dest = Path(cmd[-1])
        if cmd[0] == "gdalwarp":
            day = cmd[-2].removeprefix("/vsicurl/")
            if left.get(day, 0) > 0:
                left[day] -= 1
                raise subprocess.CalledProcessError(1, cmd)
        dest.write_bytes(b"x")

    lines: list[str] = []
    built = s2.build_sentinel2_reference(
        (14.0, 50.0, 14.1, 50.1), (0.0, 0.0, 100.0, 100.0), tmp_path / "ref",
        run_cmd=run_cmd, gdal_tool=lambda name: name, write_world=lambda *a: None,
        log=lines.append, today=date(2026, 12, 1),
    )
    assert sorted(built) == sorted(f"sentinel2_{d}" for d in expected_days)
    assert sorted(p.name for p in (tmp_path / "ref").glob("*.jpg")) == sorted(
        f"sentinel2_{d}.jpg" for d in expected_days
    )
