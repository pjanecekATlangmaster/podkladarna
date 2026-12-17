"""Volitelný ořez terénu DMR 5G (.laz) do ZIPu pro výškový model v OCADu (podnět mapaře, Petr 2026-12-17).

Job ořez terénu už má (``ground_merged.laz`` / ``dmr_ground_*.laz``, body přetříděné na 2 = Ground). Pro ZIP se
ořízne na výřez mapy + ``PAD_M`` a zapíše jen to, co OCAD potřebuje (LAS 1.4, formát 6: poloha, výška, třída).
Formát zdroje nese i RGB a čas; v horách byl soubor proto ~2,5× větší (měření Harrachov TANV48).
Jen Česko: mimo Česko job z mračna terénu nevychází (výšky z rastrů), volba se neukazuje.
Nic se nestahuje navíc a kresba se nemění.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.pipeline import zip_texts_en
from app.pipeline.prepare_lidar import find_tool, run_cmd

# Okraj ořezu kolem výřezu (m) – OCAD dopočítá mřížku i na okraji mapy.
PAD_M = 30.0
ZIP_DIR = "laz"
FILE_NAME = "teren_dmr5g.laz"


def wanted(options: dict | None, *, cz_sources: bool) -> bool:
    """Volba ``output_laz`` platí jen pro české zdroje (mračno DMR 5G)."""
    return bool(cz_sources and (options or {}).get("output_laz"))


def pipeline_json(src: Path, dest: Path, bounds: tuple[float, float, float, float]) -> dict:
    xmin, ymin, xmax, ymax = bounds
    return {
        "pipeline": [
            str(src),
            {
                "type": "filters.crop",
                "bounds": f"([{xmin - PAD_M},{xmax + PAD_M}],[{ymin - PAD_M},{ymax + PAD_M}])",
            },
            {
                "type": "writers.las",
                "filename": str(dest),
                "compression": "true",
                "minor_version": 4,
                "dataformat_id": 6,
                "a_srs": "EPSG:5514",
                "scale_x": 0.01,
                "scale_y": 0.01,
                "scale_z": 0.01,
                "offset_x": "auto",
                "offset_y": "auto",
                "offset_z": "auto",
            },
        ]
    }


def export_terrain_laz(
    ground: Path | None,
    bounds_5514: tuple[float, float, float, float] | None,
    dest: Path,
    *,
    log=None,
) -> Path | None:
    """Ořízne terén na výřez + okraj do ``dest``; None (a řádek logu), když chybí vstup nebo PDAL selže."""
    if ground is None or not Path(ground).is_file() or bounds_5514 is None:
        if log:
            log("LAZ terénu do ZIPu: ořez terénu v jobu není, soubor se nepřidá.")
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    pipe_path = dest.with_name(dest.stem + "_pipeline.json")
    pipe_path.write_text(json.dumps(pipeline_json(Path(ground), dest, bounds_5514)), encoding="utf-8")
    try:
        run_cmd([find_tool("pdal"), "pipeline", str(pipe_path), "--stream"], log=log)
    except Exception as exc:  # volitelný soubor nesmí shodit job
        if log:
            log(f"LAZ terénu do ZIPu se nepodařilo připravit: {exc}")
        dest.unlink(missing_ok=True)
        return None
    finally:
        pipe_path.unlink(missing_ok=True)
    if not dest.is_file():
        return None
    if log:
        log(f"LAZ terénu do ZIPu: {dest.stat().st_size / 1e6:.1f} MB")
    return dest


README_CS = """Terén DMR 5G pro výškový model v OCADu
=======================================

teren_dmr5g.laz je mračno bodů terénu DMR 5G (ČÚZK) oříznuté na výřez mapy s okrajem {pad} m.
Všechny body mají třídu 2 (Ground). Souřadnice S-JTSK / Křovák (EPSG:5514) jako mapa, výšky v metrech (Bpv).

Hodí se hlavně staviteli tratí: OCAD z něj udělá výškový model (.ocdDem) pro stoupání a Route Analyzer.
Pro kreslení mapy ho nepotřebujete, vrstevnice a stínování jsou v ZIPu hotové.
OpenOrienteering Mapper mračno bodů nepoužije.

Postup v OCADu:
1. DEM → DEM Import Wizard (nebo soubor přetáhnout do okna OCADu).
2. V LAS Settings ponechat výchozí volbu DTM, velikost buňky např. 1 m nebo 0,5 m.
3. OCAD uloží .ocdDem a načte ho k mapě (mapa musí mít nastavený S-JTSK / Křovák).
4. Staviteli lze předat menší .ocdCsDem: DEM → Create optimized DEM for Course Setting.

Návod OCADu: https://www.ocad.com/wiki/ocad/en/index.php?title=DEM_Import_Wizard
Zdroj: © ČÚZK, DMR 5G (licence CC BY 4.0).
"""

README_EN = """Terrain DMR 5G for an elevation model in OCAD
==============================================

terrain_dmr5g.laz is the DMR 5G terrain point cloud (ČÚZK, Czech Republic) cropped to the map area with a {pad} m margin.
All points are class 2 (Ground). Coordinates S-JTSK / Krovak (EPSG:5514) like the map, heights in metres (Bpv).

Mainly for course setters: OCAD builds an elevation model (.ocdDem) from it for climb and the Route Analyzer.
You do not need it to draw the map, contours and hillshading are in the ZIP already.
OpenOrienteering Mapper does not use point clouds.

In OCAD:
1. DEM → DEM Import Wizard (or drag the file into the OCAD window).
2. In LAS Settings keep the default DTM choice, cell size e.g. 1 m or 0.5 m.
3. OCAD saves an .ocdDem and loads it with the map (the map needs S-JTSK / Krovak set).
4. A smaller .ocdCsDem for the course setter: DEM → Create optimized DEM for Course Setting.

OCAD help: https://www.ocad.com/wiki/ocad/en/index.php?title=DEM_Import_Wizard
Source: © ČÚZK, DMR 5G (licence CC BY 4.0).
"""


def readme_text(metadata: dict | None) -> str:
    text = README_EN if zip_texts_en.zip_lang(metadata) == "en" else README_CS
    return text.format(pad=int(PAD_M))
