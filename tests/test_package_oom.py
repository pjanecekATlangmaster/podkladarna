from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path

import pytest

from app.pipeline.build_oom_map import CRS_PROJ4
from app.pipeline.oom_layers import collect_oom_templates
from app.pipeline.package_oom import (
    build_oom_zip,
    map_scale_from_scalefactor,
    oom_metadata,
    oom_readme,
    prepare_oom_map,
)


@pytest.mark.parametrize(
    ("options", "preset_id", "expected"),
    [
        ({}, "forest_10000", "mixed"),  # GUI volbu neposílá → les kreslí mixed
        (None, "mtbo_10000", "mixed"),
        ({"path_source": "mixed"}, "forest_10000", "mixed"),
        ({"path_source": "osm"}, "forest_10000", "osm"),  # diagnostika
        ({"path_source": "nesmysl"}, "forest_10000", "mixed"),
        ({"path_source": "mixed"}, "sprint_2_5m", "osm"),  # sprint: ZABAGED Ulice by zdvojily OSM silnice
    ],
)
def test_oom_path_source_from_job_options(options, preset_id, expected):
    from app.pipeline.package_oom import oom_path_source

    assert oom_path_source(options, preset_id) == expected


@pytest.mark.parametrize(
    "scale, map_types, expected",
    [
        (10000, None, ["les", "mtbo"]),
        (10000, ["les"], ["les"]),
        (15000, ["mtbo"], ["mtbo"]),
        (7500, ("les", "mtbo"), ["les", "mtbo"]),
        (4000, ["mtbo"], ["sprint"]),  # sprint se nefiltruje
        (10000, [], ["les", "mtbo"]),  # pojistka
        (10000, ["xyz"], ["les", "mtbo"]),
    ],
)
def test_resolve_discipline_presets_map_types(scale, map_types, expected):
    from app.pipeline.job_options import load_presets
    from app.pipeline.package_oom import resolve_discipline_presets

    got = resolve_discipline_presets(
        "forest_10000",
        load_presets(),
        map_scale=scale,
        contour_interval=2.5 if scale == 4000 else 5,
        map_types=map_types,
    )
    assert [d[0] for d in got] == expected


@pytest.mark.parametrize(
    "scale, kind, contour, preset, tags, exp_contour",
    [
        (5000, "les", None, "forest_7500", ["les", "mtbo"], 2.5),
        (5000, None, None, "sprint_2_5m", ["sprint"], 2.5),  # bez karty do 1:5000 sprint
        (3000, "sprint", 2, "sprint_2m", ["sprint"], 2.0),
        (12500, "mtbo", None, "forest_10000", ["les", "mtbo"], 5.0),
        (20000, "mtbo", None, "mtbo_15000", ["les", "mtbo"], 10.0),  # filtr podle map_types
        (17500, "mtbo", 5, "mtbo_15000", ["les", "mtbo"], 5.0),
        (20000, "les", None, "mtbo_15000", ["les", "mtbo"], 10.0),  # les hrubší než 1:15 000 (raid)
        (25000, "les", 5, "mtbo_15000", ["les", "mtbo"], 5.0),
    ],
)
def test_resolve_omap_job_custom_scale(scale, kind, contour, preset, tags, exp_contour):
    from app.pipeline.job_options import load_presets
    from app.pipeline.package_oom import resolve_omap_job

    got = resolve_omap_job(scale, contour, presets=load_presets(), map_kind=kind)
    assert got["preset_id"] == preset
    assert [d[0] for d in got["disciplines"]] == tags
    assert all(d[2] == scale for d in got["disciplines"])
    assert got["contour_interval"] == exp_contour


@pytest.mark.parametrize(
    "scale, kind, contour",
    [(25500, "les", None), (6000, "sprint", None), (12700, "les", None), (30000, None, None), (20000, "mtbo", 2.5)],
)
def test_resolve_omap_job_custom_scale_rejected(scale, kind, contour):
    from app.pipeline.job_options import load_presets
    from app.pipeline.package_oom import resolve_omap_job

    with pytest.raises(ValueError):
        resolve_omap_job(scale, contour, presets=load_presets(), map_kind=kind)


def test_resolve_omap_job_by_scale():
    from app.pipeline.job_options import load_presets
    from app.pipeline.package_oom import (
        OOM_PATH_VARIANTS,
        omap_variant_filename,
        resolve_discipline_presets,
        resolve_omap_job,
    )

    presets = load_presets()

    sprint = resolve_omap_job(4000, 2.5, presets=presets)
    assert sprint["preset_id"] == "sprint_2_5m"
    assert sprint["disciplines"] == [("sprint", "sprint_2_5m", 4000)]
    assert sprint["indexcontours"] == 12.5

    sprint5 = resolve_omap_job(4000, 5, presets=presets)
    assert sprint5["preset_id"] == "sprint_2m"
    assert sprint5["contour_interval"] == 5.0

    s7500 = resolve_omap_job(7500, 5, presets=presets)
    assert s7500["preset_id"] == "forest_7500"
    assert s7500["disciplines"] == [
        ("les", "forest_7500", 7500),
        ("mtbo", "mtbo_10000", 7500),
    ]

    s10 = resolve_omap_job(10000, 5, presets=presets)
    assert [d[0] for d in s10["disciplines"]] == ["les", "mtbo"]
    assert all(d[2] == 10000 for d in s10["disciplines"])

    s15 = resolve_omap_job(15000, 5, presets=presets)
    assert s15["preset_id"] == "mtbo_15000"
    assert s15["disciplines"] == [
        ("les", "forest_10000", 15000),
        ("mtbo", "mtbo_15000", 15000),
    ]

    try:
        resolve_omap_job(10000, 2.5, presets=presets)
        assert False, "expected ValueError"
    except ValueError:
        pass

    # Fallback ze starého preset_id
    via_preset = resolve_omap_job(
        None, None, presets=presets, preset_id_fallback="forest_7500"
    )
    assert via_preset["map_scale"] == 7500
    assert via_preset["contour_interval"] == 5.0

    names = [
        omap_variant_filename(d, p, map_name="Veltrusy park")
        for d, _, _ in resolve_discipline_presets(
            "sprint_2m", presets, map_scale=4000, contour_interval=2
        )
        for p, _ in OOM_PATH_VARIANTS
    ]
    assert len(names) == 1
    assert names == ["VeltrusyPark-sprint.omap"]
    assert "podkladarna-sprint-cesty_zabaged.omap" not in names
    assert "podkladarna-sprint-cesty_osm.omap" not in names
    assert "podkladarna-sprint-kombinace.omap" not in names
    assert not any(n.startswith("podkladarna-les-") for n in names)

    from app.pipeline.package_oom import omap_map_stem

    assert omap_map_stem("Česká lípa sever") == "CeskaLipaSev"
    assert omap_map_stem("") == "Mapa"
    assert omap_variant_filename("les", map_name="A") == "A-les.omap"
    # Anglický výstup (Omapic): les → forest, ostatní disciplíny i česky beze změny.
    assert omap_variant_filename("les", map_name="A", lang="en") == "A-forest.omap"
    assert omap_variant_filename("les", map_name="A", lang="cs") == "A-les.omap"
    assert omap_variant_filename("mtbo", map_name="A", lang="en") == "A-mtbo.omap"
    assert omap_variant_filename("sprint", map_name="A", lang="en") == "A-sprint.omap"


def test_map_scale_from_scalefactor():
    assert map_scale_from_scalefactor(0.4) == 4000
    assert map_scale_from_scalefactor(0.75) == 7500
    assert map_scale_from_scalefactor(1.0) == 10000
    assert map_scale_from_scalefactor(1.5) == 15000


def test_oom_metadata_uses_interval_override():
    meta = oom_metadata(
        "forest_10000",
        {"label": "Les", "contour_interval": 5, "scalefactor": 1, "formline": 2},
        {"scalefactor": 1, "contour_interval": 2.5, "formline": 2},
    )
    assert meta["contour_interval_m"] == 2.5
    assert meta["scale"] == 10000


def test_oom_metadata_lidar_sources_and_no_kp_citation():
    from app.pipeline.source_meta import INDICATIVE_LABEL_CS

    lidar = {
        "sheets": [],
        "sheet_count": 0,
        "dmp_mode": "ok",
        "dmp_degraded": False,
    }
    meta = oom_metadata(
        "forest_10000",
        {"label": "Les", "contour_interval": 5, "scalefactor": 1},
        {"scalefactor": 1},
        lidar_sources=lidar,
    )
    assert "use_kp" not in meta
    assert meta["dmp_mode"] == "ok"
    assert meta["dmp_degraded"] is False
    assert meta["lidar_sources"] is lidar
    assert "Karttapullautin" not in meta["citation"]
    assert INDICATIVE_LABEL_CS in meta["citation"]
    readme = oom_readme(meta)
    assert INDICATIVE_LABEL_CS in readme
    assert "Karttapullautin" not in readme
    assert "ortofoto ČÚZK" in readme and "offline" in readme
    online = oom_readme({**meta, "reference_layers": ["ortofoto_cuzk.xml", "osm.vrt"]})
    assert "online šablony" in online and "ORTOFOTO/MapServer/WMSServer" in online
    assert "vlastní DEM" in readme
    assert "hustoty LiDAR" in readme
    assert "ne ze ZABAGED" in readme
    assert "jediná pravda" in readme
    assert "hustoty LiDAR odrazů" in readme
    assert "skála vs. zem" in readme
    assert "contours_kp.dxf" not in readme


def test_oom_readme_has_no_kp_archive():
    meta = oom_metadata(
        "forest_10000",
        {"label": "Les", "contour_interval": 5, "scalefactor": 1},
        {"scalefactor": 1},
    )
    readme = oom_readme(meta)
    assert "use_kp" not in meta
    assert "jediná pravda" in readme
    assert "archive/contours_kp.dxf" not in readme
    assert "Karttapullautin" not in readme

def test_build_oom_zip_layout(tmp_path: Path):
    kp = tmp_path / "work"
    kp.mkdir()
    (kp / "pullautus.png").write_bytes(b"png")
    (kp / "pullautus.pgw").write_text("1\n0\n0\n-1\n0\n0\n", encoding="utf-8")
    (kp / "pullautus_depr.png").write_bytes(b"depr")
    temp = kp / "temp"
    temp.mkdir()
    (temp / "out2.dxf").write_text("contours", encoding="utf-8")
    contours = kp / "contours"
    contours.mkdir()
    (contours / "contours.shp").write_bytes(b"shp")
    (contours / "contours.shx").write_bytes(b"shx")
    (temp / "contours03.dxf").write_text("huge", encoding="utf-8")

    zabaged = tmp_path / "zabaged_clean.zip"
    with zipfile.ZipFile(zabaged, "w") as zf:
        zf.writestr("nested/Cesta.shp", b"shp")
        zf.writestr("nested/Cesta.shx", b"shx")
        zf.writestr("nested/Cesta.dbf", b"dbf")

    osm_kp = kp / "osm_kp.zip"
    with zipfile.ZipFile(osm_kp, "w") as zf:
        zf.writestr("OSM_cesty.shp", b"oshp")
        zf.writestr("OSM_cesty.shx", b"oshx")
        zf.writestr("OSM_cesty.dbf", b"odbf")
        zf.writestr("OSM_cesty.prj", b"oprj")
        zf.writestr("readme.txt", b"ignore")

    manual = kp / "osm_paths" / "manual"
    manual.mkdir(parents=True)
    (manual / "README.txt").write_text("OSM vrstvy\n", encoding="utf-8")
    (manual / "OSM_cesty.shp").write_bytes(b"cesty")
    (manual / "OSM_cesty.shx").write_bytes(b"cesty")
    (manual / "OSM_cesty.dbf").write_bytes(b"cesty")
    (manual / "OSM_cesty.prj").write_bytes(b"cesty")
    (manual / "OSM_posedy.shp").write_bytes(b"posedy")
    (manual / "OSM_posedy.shx").write_bytes(b"posedy")
    (manual / "OSM_posedy.dbf").write_bytes(b"posedy")
    (manual / "OSM_posedy.prj").write_bytes(b"posedy")
    (manual / "OSM_budovy.shp").write_bytes(b"bud")
    (manual / "OSM_budovy.shx").write_bytes(b"bud")
    (manual / "OSM_budovy.dbf").write_bytes(b"bud")
    (manual / "OSM_budovy.prj").write_bytes(b"bud")
    (kp / "osm_paths" / "features.geojson").write_text(
        '{"type":"FeatureCollection","features":[]}', encoding="utf-8"
    )

    dest = tmp_path / "out" / "podkladarna_oom.zip"
    meta = oom_metadata(
        "sprint_2m",
        {"label": "Sprint 1:4000 · 2 m", "contour_interval": 2, "scalefactor": 0.4, "formline": 0},
        {"scalefactor": 0.4, "formline": 0},
        job_name="test-job",
    )
    build_oom_zip(kp, dest, zabaged_clean=zabaged, metadata=meta)
    assert dest.is_file()

    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
    assert "README_OOM.txt" in names
    assert "CO_JE_PODKLADARNA.txt" in names
    assert "metadata.json" in names
    # KP náhledy (pullautus*) do ZIPu nepatří, i kdyby v work/ ležely.
    assert not any(n.startswith("kp/") for n in names)
    # Materiálový ZIP: žádné mapové PNG náhledy (Pillow / Mapper georef).
    assert "preview/preview.png" not in names
    assert not any(n.startswith("preview/") and n.endswith(".png") for n in names)
    assert "base/contours_gdal.shp" in names
    assert "base/contours_kp.dxf" not in names
    assert "archive/contours_kp.dxf" not in names
    assert "base/contours.shp" not in names
    assert "contours/dem_filled.tif" not in names
    assert "kp/contours.dxf" not in names
    assert "base/contours.dxf" not in names
    assert "base/contours/contours.shp" not in names
    assert "base/vegetation/vegetation.shp" not in names
    assert "karttapullautin/contours.dxf" not in names
    assert "karttapullautin/contours03.dxf" not in names
    assert "zabaged/Cesta.shp" in names
    assert "zabaged/Cesta.shx" in names
    assert "vectors/Cesta.shp" not in names
    assert "doplnky/README.txt" not in names
    assert "osm/osm_kp.zip" not in names
    assert "osm/OSM_cesty.shp" in names
    assert "osm/OSM_cesty.prj" in names
    assert "osm/OSM_posedy.shp" in names
    assert "osm/OSM_budovy.shp" in names
    assert "osm/budovy/OSM_budovy.shp" not in names
    assert "zabaged/budovy/" not in "".join(names)
    assert "osm/README.txt" in names
    assert "osm/geojson/features.geojson" not in names
    assert "osm/readme.txt" not in names
    assert "uzitecne/README.txt" in names
    readme = zipfile.ZipFile(dest).read("README_OOM.txt").decode("utf-8")
    assert "zabaged/" in readme
    assert "vectors/" not in readme
    assert "uzitecne" in readme

    # Anglický ZIP (Omapic): anglické názvy souborů a složek, šablony .omap stejně (zip_names).
    refs = tmp_path / "refs"
    refs.mkdir()
    (refs / "vyska_vegetace.png").write_bytes(b"png")
    (refs / "vyska_vegetace.pgw").write_text("1\n0\n0\n-1\n0\n0\n", encoding="utf-8")
    dest_en = tmp_path / "out" / "omapic_oom.zip"
    meta_en = oom_metadata(
        "sprint_2m",
        {"label": "Sprint 1:4000 · 2 m", "contour_interval": 2, "scalefactor": 0.4, "formline": 0},
        {"scalefactor": 0.4, "formline": 0, "lang": "en"},
        job_name="test-job",
    )
    build_oom_zip(kp, dest_en, zabaged_clean=zabaged, metadata=meta_en, reference_dir=refs)
    with zipfile.ZipFile(dest_en) as zf:
        en_names = set(zf.namelist())
    assert {"osm/OSM_paths.shp", "osm/OSM_buildings.shp", "osm/OSM_hunting_stands.shp", "useful/README.txt"} <= en_names
    assert {"references/vegetation_height.png", "references/vegetation_height.pgw", "zabaged/Cesta.shp"} <= en_names
    assert not any(n.startswith("uzitecne/") or "OSM_budovy" in n or "vyska_vegetace" in n for n in en_names)
    about = zipfile.ZipFile(dest).read("CO_JE_PODKLADARNA.txt").decode("utf-8")
    assert "zabaged/" in about
    assert "vectors/" not in about
    assert "uzitecne" in about
    assert "Petr Janeček" in about
    assert "janecek@datais.cz" in about
    assert "733 575 541" in about
    assert "podkladarna.kibos.link" in about
    payload = json.loads(zipfile.ZipFile(dest).read("metadata.json"))
    assert payload["crs"] == "EPSG:5514"
    assert payload["scale"] == 4000
    assert payload["preset_id"] == "sprint_2m"
    assert "EPSG:5514" in readme
    assert "1:4000" in readme
    assert "ČÚZK" in readme
    assert "WMS" in readme
    assert "*-sprint.omap" in readme or "*-les.omap" in readme
    assert "*.ocd" in readme or ".ocd" in readme
    assert "OCD12" in readme
    assert "cesty_zabaged/cesty_osm" not in readme
    assert "kombinace" not in readme
    assert "Fialový obdélník" not in readme
    assert "oříznutá na vybraný výřez" in readme
    assert "github.com/pjanecekATlangmaster/podkladarna/issues" in readme
    assert oom_readme(meta).startswith("Podkladárna")


def test_build_oom_zip_includes_ocd_siblings(tmp_path: Path):
    """ZIP bere .ocd vedle každého .omap (stejný stem)."""
    kp = tmp_path / "kp"
    kp.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    omap = out / "Park-les.omap"
    ocd = out / "Park-les.ocd"
    omap.write_text("<map/>", encoding="utf-8")
    # Magic 0x0CAD + version 12
    ocd.write_bytes(b"\xad\x0c\x00\x00\x0c\x00" + b"\x00" * 32)
    meta = {"label": "test", "scale": 10000}
    dest = tmp_path / "out.zip"
    build_oom_zip(
        kp,
        dest,
        zabaged_clean=None,
        metadata=meta,
        omap_paths=[omap],
    )
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
    assert "Park-les.omap" in names
    assert "Park-les.ocd" in names


def test_oom_readme_mentions_ocd_for_ocad():
    from app.guide_text import ZIP_ABOUT_TXT

    meta = oom_metadata(
        "forest_10000",
        {"label": "Les", "contour_interval": 5, "scalefactor": 1},
        {"scalefactor": 1},
    )
    readme = oom_readme(meta)
    assert "OCD12" in readme
    assert ".ocd" in readme
    assert "OCAD" in readme
    assert ".ocd" in ZIP_ABOUT_TXT
    assert "OCD12" in ZIP_ABOUT_TXT


def test_build_oom_zip_includes_georef_when_requested(tmp_path: Path):
    kp = tmp_path / "kp"
    kp.mkdir()
    (kp / "pullautus.png").write_bytes(b"png")
    (kp / "pullautus.pgw").write_text("1\n0\n0\n-1\n0\n0\n", encoding="utf-8")
    preview = tmp_path / "preview"
    preview.mkdir()
    (preview / "Park-les.png").write_bytes(b"geo")
    (preview / "Park-les.pgw").write_text("1\n0\n0\n-1\n0\n0\n", encoding="utf-8")
    (preview / "Park-les.prj").write_text("PROJCS", encoding="utf-8")
    (preview / "oom_preview.png").write_bytes(b"web")  # nesmí do ZIPu
    meta = {"label": "test", "scale": 10000, "output_georef": True}
    dest = tmp_path / "out.zip"
    build_oom_zip(
        kp,
        dest,
        zabaged_clean=None,
        metadata=meta,
        georef_preview_dir=preview,
    )
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        readme = zf.read("README_OOM.txt").decode("utf-8")
    assert "preview/Park-les.png" in names
    assert "preview/Park-les.pgw" in names
    assert "preview/Park-les.prj" in names
    assert "preview/oom_preview.png" not in names
    assert "preview/" in readme and "GeoTIFF" in readme and "300 DPI" in readme


def test_build_oom_zip_georef_ships_only_geotiff(tmp_path: Path):
    kp = tmp_path / "kp"
    kp.mkdir()
    preview = tmp_path / "preview"
    preview.mkdir()
    (preview / "Park-les.tif").write_bytes(b"II*\x00" + b"\0" * 64)
    # Pracovní PNG+PGW u hotového GeoTIFFu se nebalí.
    (preview / "Park-les.png").write_bytes(b"huge")
    (preview / "Park-les.pgw").write_text("1\n0\n0\n-1\n0\n0\n", encoding="utf-8")
    (preview / "Park-les.prj").write_text("PROJCS", encoding="utf-8")
    dest = tmp_path / "out.zip"
    build_oom_zip(
        kp,
        dest,
        zabaged_clean=None,
        metadata={"label": "test", "scale": 10000, "output_georef": True},
        georef_preview_dir=preview,
    )
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
    assert "preview/Park-les.tif" in names
    assert not any(n.startswith("preview/Park-les.p") for n in names)


def test_prepare_oom_map_minimal(tmp_path):
    from app.pipeline.fetch_openzu import crop_bounds_5514

    kp = tmp_path / "work"
    kp.mkdir()
    dest = tmp_path / "podkladarna.omap"
    out = prepare_oom_map(
        kp,
        dest,
        map_name="test",
        scale=4000,
        preset_id="sprint_2m",
        bbox_wgs84=(14.4, 50.08, 14.42, 50.09),
        built_refs=None,
    )
    assert out == dest
    xml = dest.read_text(encoding="utf-8")
    assert "+proj=krovak" in xml
    assert CRS_PROJ4 in xml
    assert "<geographic_crs" in xml
    assert "ref_point_deg" in xml
    assert 'declination="' in xml
    assert 'grivation="' in xml
    assert 'grivation="0.00"' not in xml
    # Referenční bod = střed výřezu (AOI).
    xmin, ymin, xmax, ymax = crop_bounds_5514(14.4, 50.08, 14.42, 50.09)
    assert f'<ref_point x="{(xmin + xmax) / 2:.6f}" y="{(ymin + ymax) / 2:.6f}"/>' in xml
    assert '<symbols count="' in xml
    assert '<line_symbol' in xml
    # Hlavní část + tiráž vlevo nahoře v obdélníku mapy; fialový rám 708 v mapě není.
    assert 'parts count="2"' in xml
    assert '<part name="Tiráž (Podkladárna)">' in xml
    assert 'first_front_template="0"' in xml
    import xml.etree.ElementTree as ET

    from app.pipeline.oom_coords import projected_to_map_coord
    from app.pipeline.oom_georef import oom_north_angles
    from app.pipeline.oom_preview import aoi_frame_bbox

    root = ET.fromstring(xml)
    assert aoi_frame_bbox(root) is None
    ref_x, ref_y = (xmin + xmax) / 2, (ymin + ymax) / 2
    _, grivation = oom_north_angles(ref_x, ref_y)
    ax0, ay0, ax1, ay1 = crop_bounds_5514(14.4, 50.08, 14.42, 50.09, buffer_m=0.0)
    aoi = [
        projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=4000, grivation_deg=grivation)
        for x, y in ((ax0, ay0), (ax1, ay0), (ax1, ay1), (ax0, ay1))
    ]
    ns = {"m": "http://openorienteering.org/apps/mapper/xml/v2"}
    credit = root.find('.//m:part[@name="Tiráž (Podkladárna)"]', ns)
    coords = "".join(el.text or "" for el in credit.iter() if el.tag.endswith("coords"))
    pairs = [(int(a), int(b)) for a, b in re.findall(r"(-?\d+) (-?\d+)(?: \d+)?;", coords)]
    from shapely.geometry import Polygon, box

    from app.pipeline.colophon import INSET_MM

    inset = round(INSET_MM * 1000)
    assert pairs
    assert abs(min(x for x, _y in pairs) - (min(p[0] for p in aoi) + inset)) <= 1
    assert min(y for _x, y in pairs) <= min(p[1] for p in aoi) + inset
    block = box(
        min(x for x, _y in pairs),
        min(y for _x, y in pairs),
        max(x for x, _y in pairs),
        max(y for _x, y in pairs),
    )
    assert not Polygon(aoi).intersects(block)


def test_prepare_oom_map_vector_only_without_png_templates(tmp_path):
    """Bez referenčních PNG → .omap jen s vektory (ne None)."""
    kp = tmp_path / "work"
    kp.mkdir()
    dest = tmp_path / "vector-only.omap"
    out = prepare_oom_map(
        kp,
        dest,
        map_name="vector-only",
        scale=10000,
        preset_id="forest_10000",
        bbox_wgs84=(14.4, 50.08, 14.42, 50.09),
        built_refs=None,
    )
    assert out == dest
    assert dest.is_file()
    xml = dest.read_text(encoding="utf-8")
    assert 'templates count="0"' in xml
    assert "+proj=krovak" in xml
    assert "<geographic_crs" in xml
    assert 'parts count="' in xml


def test_collect_oom_templates_with_refs(tmp_path):
    kp = tmp_path / "work"
    refs = kp / "references"
    refs.mkdir(parents=True)
    (refs / "hillshade_dmr5g.png").write_bytes(b"x")
    built = {"hillshade": refs / "hillshade_dmr5g.png"}
    templates = collect_oom_templates(kp, built_refs=built)
    assert len(templates) == 1
    assert templates[0].relpath == "references/hillshade_dmr5g.png"
    assert templates[0].visible is False
    assert templates[0].loaded is True


def test_collect_oom_templates_osm_hidden_by_default(tmp_path):
    kp = tmp_path / "work"
    refs = kp / "references"
    refs.mkdir(parents=True)
    osm = refs / "osm.png"
    osm.write_bytes(b"x")
    templates = collect_oom_templates(kp, built_refs={"osm": osm})
    osm_t = [t for t in templates if t.relpath == "references/osm.png"]
    assert len(osm_t) == 1
    assert osm_t[0].visible is False
    assert osm_t[0].opacity == 0.55


def test_collect_oom_templates_katastr_hidden_by_default(tmp_path):
    kp = tmp_path / "work"
    refs = kp / "references"
    refs.mkdir(parents=True)
    km = refs / "katastr.png"
    km.write_bytes(b"x")
    templates = collect_oom_templates(kp, built_refs={"katastr": km})
    km_t = [t for t in templates if t.relpath == "references/katastr.png"]
    assert len(km_t) == 1
    assert km_t[0].label == "Katastrální mapa"
    assert km_t[0].visible is False
    assert km_t[0].opacity == 0.9

def test_oom_map_shows_main_objects_in_one_part(tmp_path):
    from app.pipeline.build_oom_map import write_oom_map
    from app.pipeline.oom_import import OomObjectPart
    from app.pipeline.oom_layers import OomTemplate

    dest = tmp_path / "m.omap"
    dummy = (
        '            <object type="1" symbol="0">\n'
        '                <coords count="2">0 0;1 1;</coords>\n'
        "            </object>"
    )
    write_oom_map(
        dest,
        map_name="t",
        scale=10000,
        ref_x=0,
        ref_y=0,
        ref_lat=50,
        ref_lon=14,
        templates=[OomTemplate("image", "ortho", "references/orthophoto.png", visible=False)],
        preset_id="forest_10000",
        object_parts=[
            OomObjectPart("Vrstevnice", dummy, 1),
            OomObjectPart("OSM pěšiny", dummy, 1),
        ],
    )
    xml = dest.read_text(encoding="utf-8")
    assert 'parts count="1"' in xml
    assert 'part name="Mapa"' in xml
    assert 'objects count="2"' in xml
    # Referenční PNG leží pod mapou (first_front = počet šablon).
    assert 'first_front_template="1"' in xml
    assert 'visible="false"' in xml


def test_oom_map_keeps_png_templates_loaded_but_hidden(tmp_path):
    from app.pipeline.build_oom_map import write_oom_map
    from app.pipeline.oom_layers import OomTemplate

    dest = tmp_path / "m.omap"
    write_oom_map(
        dest,
        map_name="t",
        scale=10000,
        ref_x=0,
        ref_y=0,
        ref_lat=50,
        ref_lon=14,
        templates=[
            OomTemplate(
                "image", "ortho", "references/orthophoto.png", visible=False
            ),
            OomTemplate(
                "image", "osm", "references/osm.png", visible=False, opacity=0.55
            ),
        ],
        preset_id="forest_10000",
    )
    xml = dest.read_text(encoding="utf-8")
    assert 'open="true" name="osm.png"' in xml
    assert 'open="true" name="orthophoto.png"' in xml
    assert xml.count('visible="false"') >= 2


def test_build_oom_zip_appears_only_when_complete(tmp_path: Path, monkeypatch):
    """Během balení ZIP pod finálním jménem neexistuje (web by ho nabídl ke stažení)."""
    import app.pipeline.uzitecne_vectors as uv

    kp = tmp_path / "work"
    kp.mkdir()
    dest = tmp_path / "out" / "podkladarna_output.zip"
    seen: list[bool] = []

    def spy(zf, work_dir, **_kw):
        seen.append(dest.exists())

    monkeypatch.setattr(uv, "add_uzitecne_to_zip", spy)
    build_oom_zip(kp, dest, zabaged_clean=None, metadata={"label": "t", "scale": 10000})
    assert seen == [False]
    assert dest.is_file()
    assert not dest.with_name(dest.name + ".part").exists()
    with zipfile.ZipFile(dest) as zf:
        assert "CO_JE_PODKLADARNA.txt" in zf.namelist()


def test_build_oom_zip_includes_ortho_jpeg_tiles_and_world_files(tmp_path: Path):
    kp = tmp_path / "kp"
    kp.mkdir()
    refs = tmp_path / "refs"
    refs.mkdir()
    for name in ("orthophoto_r0c0.jpg", "orthophoto_r0c1.jpg"):
        (refs / name).write_bytes(b"\xff\xd8" + b"j" * 100)
        (refs / name).with_suffix(".jgw").write_text("0.25\n0\n0\n-0.25\n0\n0\n")
    (refs / "katastr.png").write_bytes(b"png")
    (refs / "katastr.pgw").write_text("1\n0\n0\n-1\n0\n0\n")
    (refs / "_osm_wms").mkdir()
    dest = tmp_path / "out.zip"
    build_oom_zip(
        kp,
        dest,
        zabaged_clean=None,
        metadata={"label": "test", "scale": 10000},
        reference_dir=refs,
    )
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        assert zf.testzip() is None
    for name in (
        "references/orthophoto_r0c0.jpg",
        "references/orthophoto_r0c0.jgw",
        "references/orthophoto_r0c1.jpg",
        "references/orthophoto_r0c1.jgw",
        "references/katastr.png",
        "references/katastr.pgw",
    ):
        assert name in names


@pytest.mark.parametrize("lang, tag", [("cs", "sprint"), ("cs", "les"), ("en", "forest")])
def test_zip_has_no_ocad_symbol_sets(tmp_path: Path, lang, tag):
    # Originální sady symbolů OCAD se do ZIPu nepřibalují (licence OCAD, Petr 2026-12-17).
    kp = tmp_path / "kp"
    kp.mkdir()
    omap = tmp_path / f"mapa-{tag}.omap"
    omap.write_text("x")
    dest = tmp_path / "o.zip"
    meta = {"label": "test", "scale": 4000 if tag == "sprint" else 10000, "lang": lang}
    build_oom_zip(kp, dest, zabaged_clean=None, metadata=meta, omap_paths=[omap])
    with zipfile.ZipFile(dest) as zf:
        names = zf.namelist()
        texts = "".join(zf.read(n).decode("utf-8") for n in names if n.endswith(".txt"))
    assert omap.name in names
    assert not any(n.startswith(("ocad_symboly/", "ocad_symbols/")) or n.endswith(".ocd") for n in names)
    assert "ocad_symbol" not in texts
