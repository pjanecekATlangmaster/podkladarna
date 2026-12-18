from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import zipfile
from collections.abc import Callable
from pathlib import Path

from app.pipeline.dxf_products import (
    collect_dxf_for_zip,
)
from app import i18n
from app.guide_text import CZ_ATTRIBUTION, zip_about_txt
from app.pipeline.aopk_trees import build_aopk_tree_parts, load_aopk_tree_points
from app.pipeline.contours_gdal import (
    build_gdal_contour_parts,
    drop_dem_points_in_small_rings,
    drop_min_size_near_dem_points,
)
from app.pipeline.osm_paths import (
    PATH_SOURCE_MIXED,
    PATH_SOURCE_OSM,
    ZABAGED_OMIT_WHEN_OSM_POWER,
    build_osm_feature_parts,
    build_osm_path_parts,
    load_osm_path_lines,
    load_osm_wall_lines,
    osm_features_have_power_lines,
    resolve_path_source,
)
from app.pipeline.build_oom_map import write_oom_map
from app.pipeline.job_progress import log_issue, map_phase
from app.pipeline.crs_5514 import CRS_LABEL, IS_KROVAK, crs_text_cs, projected_to_wgs84
from app.pipeline.fetch_openzu import crop_bounds_5514
from app.pipeline.geom_clip import expand
from app.pipeline.oom_georef import oom_north_angles
from app.pipeline.oom_import import (
    OomObjectPart,
    _path_object,
    build_dxf_object_part,
    build_zabaged_object_parts,
)
from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline import zip_names
from app.pipeline.oom_layers import collect_oom_templates
from app.pipeline.oom_symbol_map import (
    describe_code,
    display_code,
    drain_unmapped_codes,
    symbol_index_for_code,
    unmapped_codes_message,
)
from app.pipeline.residual_paved import build_residual_paved_parts, _RESIDUAL_BANDS_DIR
from app.pipeline.reference_layers import (
    list_reference_rasters,
    reference_metadata,
    world_file_for,
)
from app.pipeline.sentinel2 import INFO_NAME as SENTINEL_INFO_NAME
from app.pipeline.ruian_buildings import (
    ZABAGED_OMIT_BUILDING_LAYERS,
    write_ruian_buildings_shapefile,
)
from app.pipeline import dtm_summary
from app.pipeline.source_meta import (
    INDICATIVE_LABEL_CS,
    citation_line,
    format_source_epochs_readme,
)
from app.pipeline.vegetation_gdal import build_vegetation_parts
from app.pipeline import zip_texts_en
from app.pipeline import zip_images
from app.pipeline.zip_images import withheld_raster_names
from app.settings import APP_VERSION


OSM_FOLDER_README = f"""OSM – vrstvy pro ruční skládání mapy
====================================
Stejný účel jako složka zabaged/: vyber SHP a importuj do OOM
(File → Importovat…) s přiřazením symbolu.

Většina objektů je i v .omap; tady je máš jako zdroj pro volné poskládání.
Včetně OSM_budovy.shp (stejný zdroj jako auto budovy v .omap).

OSM skály: OSM_skaly (natural=bare_rock) jde do auto .omap jako holá skála {describe_code("214")}
(MTBO ji nemá, tam zůstává podklad). OSM_skaly_linie / OSM_sutina jsou jen
podklad. Ostatní skály ve výstupu jsou spočítané z LiDAR/DEM ({describe_code("206")}).

Residential zbytek: OSM_residential_zbytek_mensi / _stredni / _velke
a _ridke (řídce zmapované – v auto .omap nejsou). Symbol {describe_code("501")}.

Doporučené symboly jsou v README.txt uvnitř jobu (osm_paths/manual/).
Kódy symbolů jsou kódy OCAD sad ISOM / ISSprOM (MTBO má vlastní číslování).

Souřadnice: {"EPSG:5514 (S-JTSK)" if IS_KROVAK else CRS_LABEL}.
"""



OUTPUT_ZIP_NAME = "podkladarna_output.zip"
# Zdroje cest × disciplíny (počet disciplín závisí na měřítku).
# Jedna kresba cest do .omap; zdroj bere job z voleb (``oom_path_source``), výchozí mixed
# = OSM hlavní + ZABAGED Cesta / Pěšina jen tam, kde OSM chybí (Petr 2026-10-23, Vyšší Brod 2026-10-26); sprint OSM.
OOM_PATH_VARIANTS: tuple[tuple[str, str], ...] = (
    ("cesty", PATH_SOURCE_MIXED),
)


def oom_path_source(options: dict | None, preset_id: str = "") -> str:
    """Zdroj cest pro .omap jobu: ``options["path_source"]``, chybějící / neznámá hodnota = mixed.

    Sprint zůstává na OSM: ZABAGED Ulice tam OSM silnicím neustupují a kreslily by se podruhé vedle nich
    (otočka Barrandov po 2.39.4).
    """
    if preset_id.startswith("sprint"):
        return PATH_SOURCE_OSM
    return resolve_path_source((options or {}).get("path_source"))
MAP_SCALES: tuple[int, ...] = (4000, 7500, 10000, 15000)
# Povolené ekvidistance (m) podle zvoleného měřítka.
CONTOURS_BY_SCALE: dict[int, tuple[float, ...]] = {
    4000: (2.0, 2.5, 5.0),
    7500: (2.0, 2.5, 5.0),
    10000: (5.0,),
    15000: (5.0,),
}
DEFAULT_CONTOUR_BY_SCALE: dict[int, float] = {
    4000: 2.5,
    7500: 5.0,
    10000: 5.0,
    15000: 5.0,
}
# Vlastní měřítko (Petr 2026-12-18): posuvník po SCALE_STEP v rozsahu podle typu mapy. Presety
# MAP_SCALES jdou dál svou cestou v ``resolve_omap_job`` (kresba beze změny).
SCALE_STEP = 500
SCALE_RANGES: dict[str, tuple[int, int]] = {
    "sprint": (3000, 5000),
    "les": (5000, 25000),  # Petr 2026-12-18: les jako MTBO (raid / horský běh v 1:20 000)
    "mtbo": (5000, 25000),
}
# Bez volby typu (presety, API bez ``map_kind``) se měřítko hrubší než toto bere jako MTBO.
FOREST_DEFAULT_MAX_SCALE = 15000
MIN_MAP_SCALE = min(lo for lo, _ in SCALE_RANGES.values())
MAX_MAP_SCALE = max(hi for _, hi in SCALE_RANGES.values())
MAP_KINDS: tuple[str, ...] = ("sprint", "les", "mtbo")
# Ekvidistance vlastního měřítka: (nejvýš měřítko, povolené, výchozí); hrubá měřítka i 10 m.
CUSTOM_CONTOUR_RULES: tuple[tuple[int, tuple[float, ...], float], ...] = (
    (5000, (2.0, 2.5, 5.0), 2.5),
    (7500, (2.0, 2.5, 5.0), 5.0),
    (15000, (5.0,), 5.0),
    (19500, (5.0, 10.0), 5.0),
    (MAX_MAP_SCALE, (5.0, 10.0), 10.0),
)
# Kresba v .omap končí na vybraném obdélníku. Širší výřez (LiDAR, stažení vektorů)
# zůstává jen pro výpočet u okraje; do mapy se z něj nic nedostane.
CLIP_MARGIN_M = 0.0
VECTOR_CLIP_MARGIN_M = 0.0
# Konečný ořez hotových objektů přesně na výřez (``aoi_clip``): křivky u okraje přetékaly ven (Ottawa 2026-12-17).
AOI_FINAL_CLIP = True
# Tyto ZABAGED vegetační vrstvy se do auto .omap NEVKLÁDAJÍ – vegetace
# jde z hustoty LiDAR / CHM; ZABAGED louky zůstanou ve ZIP zabaged/ ručně.
_ZABAGED_UNDER_VEGETATION = frozenset(
    {
        "TrvalyTravniPorost",
        "UdrzovanaZelen",
    }
)
# Zpevněné „Ostatní plocha v sídlech“ / parkoviště jako nejspodnější podklad
# (pod loukami, vegetací i silnicemi) – jinak 529 přemaluje Ulice/Cesta.
_ZABAGED_BASE_PAVED = frozenset(
    {
        "OstatniPlochaVSidlech",
        "ParkovisteOdpocivka",
    }
)
# Obdělávaná půda z OSM (412) pod vegetací – hustníky zůstanou navrch.
_OSM_UNDER_VEGETATION_MARK = "(412)"
# Druhý .omap „jen čistá data“: bez vegetace a všeho generovaného
# z LiDAR/DEM (srázy, skály, ďolíky, knolly). Zbytek (ZABAGED, RÚIAN, OSM, AOPK,
# vrstevnice) zůstává.
CERTAIN_TAG = "-ciste"
# Petr 2026-10-28: čisté mapy job zatím neskládá (zdvojnásobují čas skládání);
# kód zůstává, ``True`` je vrátí.
BUILD_CERTAIN_MAPS = False
CERTAIN_MAP_NAME_SUFFIX = " (čistá data)"
# Dvory v budovách (oliva / značka budovy) až navrch – překryjí detaily uvnitř.
_COURTYARD_MARK = "dvory ("


def map_scale_from_scalefactor(scalefactor: float) -> int:
    return int(round(float(scalefactor) * 10000))


def parse_map_scale(raw: object) -> int | None:
    """Vrátí měřítko (presety MAP_SCALES nebo násobek SCALE_STEP v MIN–MAX), jinak None."""
    if raw is None or raw == "":
        return None
    try:
        if isinstance(raw, str):
            text = raw.strip().lower().replace(" ", "")
            if text.startswith("1:"):
                text = text[2:]
            value = int(round(float(text.replace(",", "."))))
        else:
            value = int(round(float(raw)))
    except (TypeError, ValueError):
        return None
    if value in MAP_SCALES:
        return value
    if MIN_MAP_SCALE <= value <= MAX_MAP_SCALE and value % SCALE_STEP == 0:
        return value
    return None


def parse_map_kind(raw: object) -> str | None:
    """Typ mapy z karty GUI (sprint / les / mtbo), jinak None."""
    text = str(raw or "").strip().lower()
    return text if text in MAP_KINDS else None


def parse_contour_interval(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        if isinstance(raw, str):
            value = float(raw.strip().replace(",", ".").replace("m", ""))
        else:
            value = float(raw)
    except (TypeError, ValueError):
        return None
    # Normalizuj 2.50 → 2.5 apod.
    for known in (2.0, 2.5, 5.0, 10.0):
        if abs(value - known) < 1e-6:
            return known
    return None


def _custom_contour_rule(map_scale: int) -> tuple[tuple[float, ...], float]:
    for top, allowed, default in CUSTOM_CONTOUR_RULES:
        if int(map_scale) <= top:
            return allowed, default
    return CUSTOM_CONTOUR_RULES[-1][1], CUSTOM_CONTOUR_RULES[-1][2]


def allowed_contours_for_scale(map_scale: int) -> tuple[float, ...]:
    if int(map_scale) in CONTOURS_BY_SCALE:
        return CONTOURS_BY_SCALE[int(map_scale)]
    return _custom_contour_rule(map_scale)[0]


def default_contour_for_scale(map_scale: int) -> float:
    if int(map_scale) in DEFAULT_CONTOUR_BY_SCALE:
        return DEFAULT_CONTOUR_BY_SCALE[int(map_scale)]
    return _custom_contour_rule(map_scale)[1]


def map_kind_for(map_scale: object, preset_id: str | None = None, map_kind: object = None) -> str:
    """Typ mapy: volba karty, u presetů podle měřítka, u vlastního měřítka podle presetu jobu, jinak podle měřítka."""
    kind = parse_map_kind(map_kind)
    if kind:
        return kind
    pid = str(preset_id or "").strip()
    scale = parse_map_scale(map_scale) or 0
    if scale in MAP_SCALES:  # presety drží svůj význam (1:4000 = sprint) bez ohledu na preset jobu
        return "sprint" if scale == 4000 else "les"
    if pid.startswith("sprint"):
        return "sprint"
    if pid and scale > FOREST_DEFAULT_MAX_SCALE:
        return "mtbo"
    if pid:
        return "les"
    if scale and scale <= SCALE_RANGES["sprint"][1]:
        return "sprint"
    return "mtbo" if scale > FOREST_DEFAULT_MAX_SCALE else "les"


def scale_in_range(map_scale: int, map_kind: str) -> bool:
    lo, hi = SCALE_RANGES.get(map_kind, (MIN_MAP_SCALE, MAX_MAP_SCALE))
    return lo <= int(map_scale) <= hi


def _pick_preset(preferred: str, fallbacks: tuple[str, ...], presets: dict) -> str:
    if not presets or preferred in presets:
        return preferred
    for fb in fallbacks:
        if fb in presets:
            return fb
    return preferred


def map_scale_from_preset_id(preset_id: str, presets: dict | None = None) -> int:
    """Odhad měřítka ze starého preset_id (zpětná kompatibilita)."""
    presets = presets or {}
    pid = (preset_id or "").strip()
    if pid.startswith("sprint"):
        return 4000
    if pid == "forest_7500":
        return 7500
    if pid.startswith("mtbo") and "15000" in pid:
        return 15000
    if pid in presets:
        try:
            return map_scale_from_scalefactor(float(presets[pid].get("scalefactor", 1)))
        except (TypeError, ValueError):
            pass
    return 10000


def resolve_omap_job(
    map_scale: object,
    contour_interval: object = None,
    *,
    presets: dict | None = None,
    preset_id_fallback: str | None = None,
    map_kind: object = None,
) -> dict:
    """Z měřítka + ekvidistance odvodí preset a seznam omap disciplín.

    ``map_kind`` (karta GUI sprint / les / mtbo) určuje typ mapy u vlastního měřítka a hlídá jeho
    rozsah (``SCALE_RANGES``); bez něj typ podle presetu jobu, jinak podle měřítka.

    Vrací dict:
      map_scale, preset_id, scalefactor, contour_interval, indexcontours,
      disciplines: [(tag, preset_id, scale), ...]

    Raises:
      ValueError: neplatné měřítko nebo nepovolená ekvidistance.
    """
    presets = presets or {}
    scale = parse_map_scale(map_scale)
    if scale is None and preset_id_fallback:
        scale = map_scale_from_preset_id(preset_id_fallback, presets)
    if scale is None:
        raise ValueError(
            f"Neplatné nebo chybějící měřítko (1:{MIN_MAP_SCALE}–1:{MAX_MAP_SCALE} po {SCALE_STEP})."
        )
    kind = map_kind_for(scale, preset_id_fallback, map_kind)
    explicit_kind = parse_map_kind(map_kind)
    if explicit_kind and not scale_in_range(scale, explicit_kind):
        lo, hi = SCALE_RANGES[explicit_kind]
        raise ValueError(i18n.Msg("api.job.scale_range", scale=scale, min=lo, max=hi))

    allowed = allowed_contours_for_scale(scale)
    contour = parse_contour_interval(contour_interval)
    if contour is None:
        if preset_id_fallback and preset_id_fallback in presets:
            try:
                contour = parse_contour_interval(
                    presets[preset_id_fallback].get("contour_interval")
                )
            except Exception:
                contour = None
        if contour is None or contour not in allowed:
            contour = default_contour_for_scale(scale)
    if contour not in allowed:
        allowed_txt = ", ".join(
            str(int(c)) if float(c).is_integer() else str(c).replace(".", ",")
            for c in allowed
        )
        raise ValueError(
            f"Pro měřítko 1:{scale} je ekvidistance {contour} m nepovolená "
            f"(povolené: {allowed_txt} m)."
        )

    indexcontours = 5.0 * float(contour)
    scalefactor = scale / 10000.0

    if scale not in MAP_SCALES or (kind == "sprint") != (scale == 4000):
        disciplines, kp_preset = _custom_scale_disciplines(scale, kind, contour, presets)
    elif scale == 4000:
        if abs(contour - 2.5) < 1e-6:
            kp_preset = _pick_preset(
                "sprint_2_5m", ("sprint_2m", "sprint_2_5m"), presets
            )
        else:
            kp_preset = _pick_preset(
                "sprint_2m", ("sprint_2m", "sprint_2_5m"), presets
            )
        disciplines = [("sprint", kp_preset, 4000)]
    elif scale == 7500:
        forest_id = _pick_preset(
            "forest_7500", ("forest_7500", "forest_10000"), presets
        )
        mtbo_id = _pick_preset(
            "mtbo_10000", ("mtbo_10000", "mtbo_15000"), presets
        )
        kp_preset = forest_id
        disciplines = [
            ("les", forest_id, 7500),
            ("mtbo", mtbo_id, 7500),
        ]
    elif scale == 10000:
        forest_id = _pick_preset(
            "forest_10000", ("forest_10000", "forest_7500"), presets
        )
        mtbo_id = _pick_preset(
            "mtbo_10000", ("mtbo_10000", "mtbo_15000"), presets
        )
        kp_preset = forest_id
        disciplines = [
            ("les", forest_id, 10000),
            ("mtbo", mtbo_id, 10000),
        ]
    else:  # 15000
        forest_id = _pick_preset(
            "forest_10000", ("forest_10000", "forest_7500"), presets
        )
        mtbo_id = _pick_preset(
            "mtbo_15000", ("mtbo_15000", "mtbo_10000"), presets
        )
        kp_preset = mtbo_id
        disciplines = [
            ("les", forest_id, 15000),
            ("mtbo", mtbo_id, 15000),
        ]

    return {
        "map_scale": scale,
        "map_kind": kind,
        "preset_id": kp_preset,
        "scalefactor": scalefactor,
        "contour_interval": float(contour),
        "indexcontours": indexcontours,
        "disciplines": disciplines,
    }


def _custom_scale_disciplines(
    scale: int, kind: str, contour: float, presets: dict
) -> tuple[list[tuple[str, str, int]], str]:
    """Disciplíny vlastního měřítka: presety podle typu mapy, sady značek vybere ``symbol_set_path`` podle měřítka.

    Hrubší než 1:15 000: kmenový preset MTBO jako u presetu 1:15 000, les jen s volbou typu (``map_types``).
    """
    if kind == "sprint":
        preferred = "sprint_2_5m" if abs(contour - 2.5) < 1e-6 else "sprint_2m"
        kp_preset = _pick_preset(preferred, ("sprint_2m", "sprint_2_5m"), presets)
        return [("sprint", kp_preset, scale)], kp_preset
    forest_id = _pick_preset(
        "forest_7500" if scale <= 7500 else "forest_10000", ("forest_10000", "forest_7500"), presets
    )
    mtbo_id = _pick_preset(
        "mtbo_10000" if scale < 15000 else "mtbo_15000", ("mtbo_10000", "mtbo_15000"), presets
    )
    if scale > FOREST_DEFAULT_MAX_SCALE:
        return [("les", forest_id, scale), ("mtbo", mtbo_id, scale)], mtbo_id
    return [("les", forest_id, scale), ("mtbo", mtbo_id, scale)], forest_id


def resolve_discipline_presets(
    selected_preset_id: str,
    presets: dict | None = None,
    *,
    map_scale: object = None,
    contour_interval: object = None,
    map_types: "list[str] | tuple[str, ...] | None" = None,
    map_kind: object = None,
) -> list[tuple[str, str, int]]:
    """Vrátí [(tag, preset_id, scale), ...] podle měřítka (ne vždy všechny disciplíny).

    ``map_types`` (les / mtbo) omezí lesní disciplíny; sprint se nefiltruje.
    """
    presets = presets or {}
    resolved = resolve_omap_job(
        map_scale,
        contour_interval,
        presets=presets,
        preset_id_fallback=selected_preset_id,
        map_kind=map_kind,
    )
    disciplines = list(resolved["disciplines"])
    if map_types is not None:
        wanted = {str(t).lower() for t in map_types}
        filtered = [d for d in disciplines if d[0] == "sprint" or d[0] in wanted]
        if filtered:  # pojistka: prázdný / neplatný výběr nevyřadí všechno
            return filtered
    return disciplines


def omap_map_stem(map_name: str, *, max_len: int = 12) -> str:
    """Název mapy → krátký stem pro .omap (bez diakritiky, CamelCase, max 12).

    „Česká lípa park“ → „CeskaLipaPar“; prázdný název → „Mapa“.
    """
    raw = unicodedata.normalize("NFD", (map_name or "").strip())
    raw = "".join(c for c in raw if unicodedata.category(c) != "Mn")
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f._]+', " ", raw)
    words: list[str] = []
    for token in re.split(r"\s+", raw):
        word = re.sub(r"[^A-Za-z0-9]", "", token)
        if word:
            words.append(word)
    if not words:
        return "Mapa"
    stem = words[0] + "".join(w[:1].upper() + w[1:] for w in words[1:])
    return stem[:max_len] or "Mapa"


def omap_variant_filename(
    discipline_tag: str,
    path_tag: str = "",
    map_name: str = "",
    *,
    certain_only: bool = False,
    lang: str = "cs",
) -> str:
    # Jediná kresba cest (viz ``OOM_PATH_VARIANTS``) – bez přípony cesty_*.
    del path_tag
    suffix = CERTAIN_TAG if certain_only else ""
    tag = discipline_file_tag(discipline_tag, lang)
    return f"{omap_map_stem(map_name)}-{tag}{suffix}.omap"


# Anglický výstup (Omapic, jazyk zadání en): les → forest v názvu souboru; česky beze změny.
DISCIPLINE_FILE_TAGS_EN = {"les": "forest"}


def discipline_file_tag(discipline_tag: str, lang: str = "cs") -> str:
    """Tag disciplíny v názvu ``.omap`` / ``.ocd`` podle jazyka výstupu."""
    if str(lang or "cs").strip().lower() == "cs":
        return discipline_tag
    return DISCIPLINE_FILE_TAGS_EN.get(discipline_tag, discipline_tag)


def build_aoi_boundary_part(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
) -> OomObjectPart | None:
    """Fialový obdélník vybraného AOI. Do mapy se už nevkládá; náhled starších souborů ho pořád hledá."""
    # 708 = Out-of-bounds boundary (purple) ve všech sadách (ISOM, ISSprOM, ISMTBOM 2022).
    code = "708"
    symbol_index = symbol_index_for_code(preset_id, scale, code)
    if symbol_index is None:
        return None
    xmin, ymin, xmax, ymax = crop_bounds_5514(
        *bbox_wgs84, buffer_m=0.0
    )
    ring = [
        (xmin, ymin),
        (xmax, ymin),
        (xmax, ymax),
        (xmin, ymax),
        (xmin, ymin),
    ]
    map_coords = [
        projected_to_map_coord(
            x,
            y,
            ref_x=ref_x,
            ref_y=ref_y,
            scale=scale,
            grivation_deg=grivation_deg,
        )
        for x, y in ring
    ]
    obj = _path_object(symbol_index, map_coords)
    if not obj:
        return None
    return OomObjectPart(
        name="AOI – vybraný výřez",
        objects_xml=obj,
        count=1,
    )


# Klíče ``reference_metadata()`` platné jen pro podklady ČÚZK.
CZ_REFERENCE_META_KEYS = (
    "hillshade_source",
    "hillshade_variants",
    "hillshade_tool",
    "map_layers",
    "orthophoto",
    "dmpok_preview",
)


def oom_metadata(
    preset_id: str,
    preset: dict,
    options: dict,
    job_name: str = "",
    *,
    reference_layers: list[str] | None = None,
    lidar_sources: dict | None = None,
) -> dict:
    sf = float(options.get("scalefactor", preset.get("scalefactor", 1)))
    meta = {
        "name": job_name,
        "app_version": APP_VERSION,
        "preset_id": preset_id,
        "label": preset.get("label", preset_id),
        "crs": CRS_LABEL,
        "scale": map_scale_from_scalefactor(sf),
        "scalefactor": sf,
        "contour_interval_m": options.get(
            "contour_interval", preset.get("contour_interval")
        ),
        "formline": options.get("formline", preset.get("formline")),
        "indicative_label": INDICATIVE_LABEL_CS,
        "citation": citation_line(options),
        **reference_metadata(),
    }
    from app.pipeline.country_profile import attribution_lines, citation, job_country_code

    meta["country"] = job_country_code(options)
    meta["citation_short"] = citation(options)
    meta["data_sources"] = list(attribution_lines(options))
    # Jazyk textů ZIPu = jazyk stránky zadání (mezinárodní verze anglicky).
    meta["lang"] = zip_texts_en.zip_lang(options)
    # Zadání z mezinárodní domény (``SITES`` s jinými zeměmi než Česko): texty ZIPu bez GitHubu a s adresou
    # webu, i česky (Petr 2026-11-19); česká doména a starší joby beze změny.
    from app import i18n

    site = i18n.sites().get(str(options.get("site") or "").strip().lower())
    if site is not None and tuple(site.countries) != ("CZ",):
        meta["intl_site"] = True
        meta["site_url"] = site.base_url.rstrip("/")
    cs_intl_url = zip_texts_en.cs_intl_site_url(meta)
    if cs_intl_url:
        # Česky na Omapicu: citace pod značkou Omapic s adresou webu (česká doména beze změny).
        meta["citation"] = zip_texts_en.omapic_cs(meta["citation"], cs_intl_url)
        meta["citation_short"] = zip_texts_en.omapic_cs(meta["citation_short"], cs_intl_url)
    if meta["lang"] == "en" and not meta.get("site_url"):
        # Adresa webu do ABOUT_OMAPIC.txt, ať se ví, odkud ZIP je (Petr 2026-11-19).
        meta["site_url"] = zip_texts_en.project_url(options)
    if meta["country"] != "CZ":
        # Podklady ČÚZK (stínování DMR 5G, ZTM, katastr, DTM, ortofoto ČÚZK) mimo Česko nejsou; skutečné vrstvy
        # nese ``reference_layers``.
        for key in CZ_REFERENCE_META_KEYS:
            meta.pop(key, None)
    if meta["lang"] == "en":
        meta["label"] = zip_texts_en.map_label_en(meta["label"])
        meta["indicative_label"] = zip_texts_en.INDICATIVE_LABEL_EN
        meta["citation"] = zip_texts_en.citation_line_en(
            zip_texts_en.citation_with_url(zip_texts_en.citation_en(meta["citation_short"]), meta["site_url"])
        )
    if reference_layers:
        meta["reference_layers"] = reference_layers
    meta["path_source"] = oom_path_source(options, preset_id)
    if lidar_sources:
        meta["lidar_sources"] = lidar_sources
        meta["dmp_mode"] = lidar_sources.get("dmp_mode")
        meta["dmp_degraded"] = bool(lidar_sources.get("dmp_degraded"))
        meta["dmp_leafless"] = bool(lidar_sources.get("dmp_leafless"))
    return meta


def _is_cz(meta: dict | None) -> bool:
    """Job v Česku (starší metadata bez země také); mezinárodní výstup neodkazuje na GitHub."""
    return ((meta or {}).get("country") or "CZ") == "CZ"


def _github_ok(meta: dict | None) -> bool:
    """Odkaz na GitHub Issues jen u české Podkladárny: job v Česku zadaný mimo mezinárodní doménu."""
    return _is_cz(meta) and not (meta or {}).get("intl_site")


def _country_citation(meta: dict | None) -> dict:
    """Citace pro CO_JE_PODKLADARNA.txt z metadat jobu (starší metadata bez země = Česko)."""
    meta = meta or {}
    out: dict = {}
    if meta.get("citation_short"):
        out["citation"] = meta["citation_short"]
    if meta.get("data_sources"):
        out["attribution"] = tuple(meta["data_sources"])
    out["github"] = _github_ok(meta)
    if meta.get("intl_site") and meta.get("site_url"):
        out["web_url"] = meta["site_url"]
    return out


CZ_DATA_SOURCES_EN = (
    "ČÚZK data (DMR 5G, DMP OK, ZABAGED®, RÚIAN/INSPIRE, DTM, orthophoto) – CC BY 4.0.",
    "AOPK memorial trees (CC BY 4.0). OSM © OpenStreetMap contributors (ODbL).",
)


def zip_about(meta: dict | None) -> tuple[str, str]:
    """Název a text úvodního souboru ZIPu podle jazyka zadání (CO_JE_PODKLADARNA.txt / ABOUT_OMAPIC.txt)."""
    meta = meta or {}
    kw = _country_citation(meta)
    if zip_texts_en.zip_lang(meta) == "en":
        attribution = kw.get("attribution") if not _is_cz(meta) else CZ_DATA_SOURCES_EN
        return zip_texts_en.ABOUT_NAME_EN, zip_texts_en.about_txt_en(
            kw.get("citation") or meta.get("citation_short") or "",
            tuple(attribution or CZ_DATA_SOURCES_EN),
            cz=_is_cz(meta),
            site_url=meta.get("site_url") or zip_texts_en.project_url(meta),
        )
    cs_intl_url = zip_texts_en.cs_intl_site_url(meta)
    if cs_intl_url:
        return zip_texts_en.ABOUT_NAME_CS_INTL, zip_texts_en.about_txt_cs_intl(
            kw.get("citation") or meta.get("citation_short") or "",
            tuple(kw.get("attribution") or CZ_ATTRIBUTION),
            cz=_is_cz(meta),
            site_url=cs_intl_url,
        )
    return "CO_JE_PODKLADARNA.txt", zip_about_txt(**kw, crs=crs_text_cs(meta.get("crs") or "EPSG:5514"))


def _data_sources_line_en(meta: dict) -> str:
    lines = meta.get("data_sources") or []
    if not lines or _is_cz(meta):
        return "Data: " + " ".join(CZ_DATA_SOURCES_EN)
    return "Data:\n" + "\n".join(f"- {line}" for line in lines) + "\n"


def _data_sources_line(meta: dict) -> str:
    """Zdroje dat s licencí v README (jak je vyžadují místní servery); bez země české znění."""
    lines = meta.get("data_sources") or []
    if not lines or (meta.get("country") or "CZ") == "CZ":
        return (
            "Data: ČÚZK (DMR 5G, DMP OK, ZABAGED®, RÚIAN/INSPIRE, DTM, ortofoto), CC BY 4.0. "
            "AOPK památné stromy (CC BY 4.0). "
            "OSM © přispěvatelé (ODbL)."
        )
    return "Data:\n" + "\n".join(f"- {line}" for line in lines) + "\n"


def _crs_readme(meta: dict) -> str:
    crs = meta.get("crs") or "EPSG:5514"
    return "EPSG:5514 (S-JTSK / Křovák)" if crs == "EPSG:5514" else crs


def oom_readme(meta: dict, *, sentinel_info: str = "", reference_dir: Path | None = None) -> str:
    """README_OOM.txt v jazyce zadání; česky na Omapicu pod značkou Omapic (``zip_texts_en.omapic_cs``)."""
    return zip_texts_en.omapic_cs(
        _oom_readme(meta, sentinel_info=sentinel_info, reference_dir=reference_dir), zip_texts_en.cs_intl_site_url(meta)
    )


def _oom_readme(meta: dict, *, sentinel_info: str = "", reference_dir: Path | None = None) -> str:
    """``sentinel_info``: popis snímků Sentinel-2 (datum, soubory, citace) do části o podkladech.
    ``reference_dir``: složka podkladů – popis a citace ortofota IPR Praha, je-li ve výřezu."""
    from app.pipeline.ortho_ipr_praha import readme_text as ipr_readme_text

    def _c(code: str) -> str:
        """Kód symbolu v sadě jobu (staré sady: beze změny)."""
        pid = meta.get("preset_id")
        sc = parse_map_scale(meta.get("scale"))
        if not pid or sc is None:
            return code
        try:
            return display_code(str(pid), sc, code)
        except FileNotFoundError:
            return code

    if zip_texts_en.zip_lang(meta) == "en":
        from app.pipeline.online_templates import wms_readme_lines

        return zip_texts_en.oom_readme_en(
            meta,
            sentinel_info=sentinel_info,
            extra_info=ipr_readme_text(reference_dir, "en"),
            code=_c,
            crs_text=_crs_readme(meta),
            data_sources=_data_sources_line_en(meta),
            wms_lines=lambda country: wms_readme_lines(country, "en"),
        )
    scale = meta.get("scale") or "?"
    label = meta.get("label") or meta.get("preset_id") or ""
    interval = meta.get("contour_interval_m")
    interval_txt = f"{interval} m" if interval is not None else "?"
    include_georef = bool(meta.get("output_georef"))
    if include_georef:
        georef_note = (
            "   Georef náhledy mapy jsou ve složce preview/ "
            f"(GeoTIFF v {meta.get('crs') or 'EPSG:5514'}, 300 DPI, s přehledkami; Mapper, jinak Pillow).\n"
        )
    else:
        georef_note = (
            "   Georef náhledy mapy (GeoTIFF, Mapper @ 300 DPI) v tomto ZIPu nejsou –\n"
            "   zapněte při generování volbu georeferencovaného rastru do ZIPu,\n"
            "   nebo je stáhněte zvlášť z webu („Stáhnout georef náhledy“),\n"
            "   pokud job georef vyrobil.\n"
        )
    refs = meta.get("reference_layers") or []
    citation = meta.get("citation") or citation_line()
    epochs_block = format_source_epochs_readme(meta.get("lidar_sources"))
    if epochs_block:
        epochs_block = "\n" + epochs_block + "\n"
    cz = (meta.get("country") or "CZ") == "CZ"
    dtm_block = dtm_summary.readme_block(meta.get("dtm")) if cz else ""
    notice_block = "".join(
        f"{dtm_summary.NOTICE_PREFIX}{line}\n\n" for line in (dtm_summary.notice_lines(meta.get("dtm")) if cz else [])
    )
    from app import data_notes

    notice_block += "".join(f"{dtm_summary.NOTICE_PREFIX}{line}\n\n" for line in data_notes.meta_lines(meta, "cs"))
    if dtm_block:
        epochs_block += "\n" + dtm_block + "\n"
    ref_block = ""
    ipr_info = ipr_readme_text(reference_dir, "cs")
    if refs or sentinel_info:
        ref_block = (
            "\nReferenční podklady (složka references/)\n"
            "----------------------------------------\n"
            + "".join(f"- {name}\n" for name in refs)
        )
        if sentinel_info:
            ref_block += "\n" + sentinel_info.strip() + "\n"
        if ipr_info:
            ref_block += "\n" + ipr_info.strip() + "\n"
    withheld = zip_images.notice_lines(meta.get("withheld_images") or [], "cs")
    if withheld:
        ref_block += "\n" + "\n".join(withheld) + "\n"
    online = any(str(name).endswith((".xml", ".vrt")) for name in refs)
    country = meta.get("country") or "CZ"
    if online and country != "CZ":
        from app.pipeline.online_templates import wms_readme_lines

        refs_intro = (
            "Podklady jsou online šablony (soubory .xml / .vrt ve složce references/, GDAL WMS) místních služeb\n"
            "země výřezu (a OpenStreetMap, když se obrázek nenakreslil), každý v maximálním a středním zoomu (_stredni, 4× hrubší). V OOM jsou\n"
            "v seznamu šablon vypnuté; po zapnutí se stáhnou z internetu. Výška vegetace (vyska_vegetace.png)\n"
            "a stínování terénu a povrchu (hillshade_dtm.png, hillshade_dsm.png) jsou z vlastních výšek jobu. OCAD soubory .xml neotevře – připojte si podklady jako WMS:\n"
            + "\n".join(wms_readme_lines(country))
            + "\n"
            + ("Obrázek OpenStreetMap (osm.png) je vlastní kresba z dat OSM (© OpenStreetMap contributors).\n"
               if "osm.png" in refs else "")
        )
    elif online:
        from app.pipeline.online_templates import wms_readme_lines

        refs_intro = (
            "Podklady jsou online šablony (soubory .xml / .vrt ve složce references/, GDAL WMS): ortofoto ČÚZK,\n"
            "archivní ortofoto 2003–2005, ZTM, katastr, DTM kraje, náhled DMP OK, stínovaný reliéf a sklon terénu\n"
            "DMR 5G (stínování základní, Z10, Z20) a OpenStreetMap (bez obrázku osm.png),\n"
            "každý v maximálním a středním zoomu (_stredni, 4× hrubší). V OOM jsou v seznamu šablon vypnuté;\n"
            "po zapnutí se stáhnou z internetu (maximální zoom chvíli trvá). Offline podklady: při generování\n"
            "zaškrtněte „Stáhnout referenční šablony předem“.\n"
            "OCAD soubory .xml neotevře – připojte si podklady jako WMS (Podklad → Online mapa):\n"
            + "\n".join(wms_readme_lines())
            + "\n"
            + ("Obrázek OpenStreetMap (osm.png) je vlastní kresba z dat OSM (© OpenStreetMap contributors).\n"
               if "osm.png" in refs else "")
        )
    elif country != "CZ":
        refs_intro = (
            "Podklady jsou stažené rastry ve složce references/ (fungují i offline a v OCADu). Výška vegetace\n"
            "(vyska_vegetace.png) a stínování terénu a povrchu (hillshade_dtm.png, hillshade_dsm.png) jsou z vlastních\n"
            "výšek jobu.\n"
            + ("Obrázek OpenStreetMap (osm.png) je vlastní kresba z dat OSM (© OpenStreetMap contributors).\n"
               if "osm.png" in refs else "")
        )
    else:
        refs_intro = (
            "Stínovaný reliéf DMR 5G (ČÚZK WMS): základní, Z10 a Z20 ve složce references/, sklon terénu DMR 5G\n"
            "(sklon_dmr5g.png: šedá rovina, žlutá až hnědá strmý svah).\n"
            "Mapové podklady: ortofoto ČÚZK, "
            + ("OpenStreetMap (osm.png, vlastní kresba z dat OSM), " if "osm.png" in refs else "")
            + "Základní topografická mapa ČR (ZTM), katastrální mapa\n"
            "a náhled DMP OK (stažené rastry, fungují i offline a v OCADu). Výška vegetace (vyska_vegetace.png,\n"
            "DMP OK − DMR 5G: žlutá keře, oranžová mlazina, zelená les, pod 0,5 m průhledná). Online šablona\n"
            "(.xml): archivní ortofoto 2003–2005.\n"
        )
    kp_steps = (
        "2. Podklady (ortofoto, OSM, hillshade, …) zapněte dle potřeby\n"
        "   v Šablony → Nastavení šablon (Template Setup).\n"
        "3. Budovy v .omap jsou z DTM kraje (kde je) doplněné OSM. Podklady: osm/OSM_budovy.shp, Budova* a\n"
        "   RUIAN_budovy.shp ve zabaged/. Cesty ZABAGED jsou ve zabaged/ pro ruční import.\n"
        "   Ve složce base/: vrstevnice GDAL (contours_gdal.* = jediná pravda, jen z DMR), "
        "vegetace z hustoty LiDAR odrazů (vegetation.*, záloha CHM), "
        f"srázy zem ({_c('104')}) / skála ({_c('206')}) "
        f"a volitelné knolly ({_c('109')}).\n"
        "   uzitecne/v_plne_mape vs uzitecne/vyrazene_filtry: stejné vrstvy po filtrech "
        "(min-size, occupancy, husté vrstevnice, …) – SHP k prohlížení.\n"
        "   ZABAGED louky nejsou auto-zdroj vegetace – jen v zabaged/ pro ruční import.\n"
        f"{georef_note}"
        "   Webový PNG náhled (Pillow) nepatří do materiálového balíčku.\n\n"
    )
    relief_line = (
        "Reliéf a vegetace: DMR 5G / DMP OK (ČÚZK) – vlastní DEM. "
        "Porosty z hustoty LiDAR odrazů (záloha: výška CHM), ne ze ZABAGED luk. "
        "Srázy: skála vs. zem podle sklonu schodu.\n\n"
    )
    if (meta.get("country") or "CZ") != "CZ":
        relief_line = (
            "Reliéf a vegetace: model terénu a povrchu země výřezu (viz Data) – vlastní DEM. "
            "Porosty z výšky povrchu nad terénem (CHM). Srázy: skála vs. zem podle sklonu schodu.\n\n"
        )
    return (
        "Podkladárna – balíček pro OpenOrienteering Mapper\n"
        "=================================================\n\n"
        "Nejprve přečtěte CO_JE_PODKLADARNA.txt v kořeni ZIPu.\n\n"
        f"{INDICATIVE_LABEL_CS}\n\n"
        f"{notice_block}"
        f"Typ mapy: {label}\n"
        f"Měřítko: 1:{scale}\n"
        f"Ekvidistance: {interval_txt}\n"
        f"Souřadnicový systém: {_crs_readme(meta)}\n"
        f"{epochs_block}\n"
        f"{refs_intro}"
        f"{ref_block}\n"
        "Doporučený postup v OOM\n"
        "-----------------------\n"
        "1. Rozbalte celý ZIP do jedné složky. Otevřete vybraný *-sprint.omap / *-les.omap / *-mtbo.omap\n"
        "   (podle měřítka; cesty z OSM) – nebo stejnojmenný *.ocd v OCAD.\n"
        "   Les a MTBO jsou ve dvou verzích: *-les.omap / *-mtbo.omap (a .ocd) je plná kresba;\n"
        "   *_novege.omap / *_novege.ocd je verze bez vegetace jen s jistými daty – bez zeleně a bez\n"
        "   luk a pasek (žluté) z výšek a bez srázů, skal, balvanů a kupek z DEM (data OSM, ZABAGED a DTM\n"
        "   a vrstevnice zůstávají). Vynechané objekty najdete v plné verzi a v podkladech (DXF, SHP, PNG).\n"
        "   Výchozí pohled: jen vektory (vrstevnice, zeleň, ZABAGED, OSM budovy, srázy, …).\n"
        "   Kresba je oříznutá na vybraný výřez.\n"
        f"   Vrstevnice ({_c('101')}/{_c('102')}): Chaikin → DP simplify (~0,08 mm) → Bézier; zamčené (is_protected)\n"
        "   – odemkni v panelu symbolů; v OOM volitelně Převést na křivky.\n"
        f"{kp_steps}"
        "OCAD: otevřete stejnojmenný *.ocd (OCD12 z Mapper convert; lossy OK).\n"
        "Soubor .omap OCAD nativně neotevře – zůstal pro OOM; případně DXF/SHP/PNG+PGW.\n\n"
        f"{_data_sources_line(meta)} Výstup jobu: CC BY 4.0 – mapa z podkladu musí uvést, že využila Podkladárnu:\n"
        f"{citation}\n"
        f"{relief_line}"
        "Podkladárna je experiment, proto ocením zpětnou vazbu a připomínky"
        + (":\nhttps://github.com/pjanecekATlangmaster/podkladarna/issues\n" if _github_ok(meta) else ".\n")
    )


def _osm_readme_en(meta: dict) -> str:
    return zip_texts_en.osm_folder_readme_en(describe_code, _crs_readme(meta))


def online_template_files(reference_dir: Path) -> list[Path]:
    """Online šablony v ``references`` (``.xml`` / ``.vrt``) bez pomocných ``*.aux.xml`` od GDAL."""
    return sorted(
        p
        for p in reference_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".xml", ".vrt"} and not p.name.lower().endswith(".aux.xml")
    )


def _write_if_exists(zf: zipfile.ZipFile, src: Path, arcname: str) -> bool:
    if src.is_file():
        zf.write(src, arcname)
        return True
    return False


def _add_shapefiles_from_zip(
    zf: zipfile.ZipFile,
    src_zip: Path,
    dest_dir: str,
    *,
    only_layers: frozenset[str] | set[str] | None = None,
    exclude_layers: frozenset[str] | set[str] | None = None,
) -> int:
    n = 0
    keep = {".shp", ".shx", ".dbf", ".prj", ".cpg"}
    only = {name.lower() for name in only_layers} if only_layers else None
    exclude = {name.lower() for name in exclude_layers} if exclude_layers else set()
    with zipfile.ZipFile(src_zip) as src:
        for info in src.infolist():
            if info.is_dir():
                continue
            name = Path(info.filename).name
            if not name or name.startswith("."):
                continue
            if Path(name).suffix.lower() not in keep:
                continue
            stem = Path(name).stem.lower()
            if only is not None and stem not in only:
                continue
            if stem in exclude:
                continue
            data = src.read(info)
            zf.writestr(f"{dest_dir}/{name}", data)
            n += 1
    return n


def _write_ostatni_band_shapefiles(
    zabaged_clean: Path,
    dest_dir: Path,
) -> list[Path]:
    """Rozdělí OstatniPlochaVSidlech do pásem mensi/stredni/velke (SHP)."""
    from app.pipeline.fetch_zabaged import (
        OSTATNI_LAYER_STEM,
        feature_area_m2,
        ostatni_band_stem,
    )

    try:
        from osgeo import ogr
    except ImportError:
        return []
    ogr.UseExceptions()

    dest_dir.mkdir(parents=True, exist_ok=True)
    # Extract source layer
    stage = dest_dir / "_ostatni_src"
    stage.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zabaged_clean) as zf:
        for info in zf.infolist():
            name = Path(info.filename).name
            if name.lower().startswith(OSTATNI_LAYER_STEM.lower() + "."):
                (stage / name).write_bytes(zf.read(info))
    src_shp = stage / f"{OSTATNI_LAYER_STEM}.shp"
    if not src_shp.is_file():
        return []
    src_ds = ogr.Open(str(src_shp))
    if not src_ds:
        return []
    src_lyr = src_ds.GetLayer(0)
    if src_lyr is None:
        return []

    buckets: dict[str, list] = {}
    for feat in src_lyr:
        geom = feat.GetGeometryRef()
        props = {feat.GetFieldDefnRef(i).GetName(): feat.GetField(i) for i in range(feat.GetFieldCount())}
        area = feature_area_m2(
            props,
            geom_area_m2=float(geom.GetArea()) if geom is not None else None,
        )
        if area is None:
            continue
        stem = ostatni_band_stem(area)
        buckets.setdefault(stem, []).append(feat.Clone())

    driver = ogr.GetDriverByName("ESRI Shapefile")
    written: list[Path] = []
    srs = src_lyr.GetSpatialRef()
    for stem, feats in buckets.items():
        if not feats:
            continue
        out_shp = dest_dir / f"{stem}.shp"
        if out_shp.exists():
            driver.DeleteDataSource(str(out_shp))
        out_ds = driver.CreateDataSource(str(out_shp))
        out_lyr = out_ds.CreateLayer(
            stem, srs=srs, geom_type=src_lyr.GetGeomType()
        )
        # copy fields from source
        defn = src_lyr.GetLayerDefn()
        for i in range(defn.GetFieldCount()):
            out_lyr.CreateField(defn.GetFieldDefn(i))
        for feat in feats:
            out_lyr.CreateFeature(feat)
        out_ds = None
        written.append(out_shp)
    src_ds = None
    return written


# Výchozí horní mez výměry ZABAGED ostatní plochy v sídlech (m²).
DEFAULT_MAX_OSTATNI_M2 = 50_000.0


def prepare_oom_map(kp_cwd: Path, dest: Path, *, use_dtm: bool = True, **kwargs) -> Path | None:
    """Sestaví .omap (``_prepare_oom_map``). ``use_dtm`` False: mapa se kreslí jen z OSM + ZABAGED, jako by výřez
    neměl data DTM (volba jobu; data DTM zůstávají pro ostatní disciplíny)."""
    from app.pipeline.dtm_import import dtm_disabled
    from app.pipeline.osm_paths import zabaged_paved_areas

    # Les a MTBO: ZABAGED ostatní plochy v sídlech (kreslené jako zpevněná plocha, ne 403) v síti zpevněných ploch.
    paved_zip = None if kwargs.get("ostatni_as_403") else kwargs.get("zabaged_clean")
    kwargs.pop("courtyard_fill", None)  # starší skripty otoček – dvory kreslí vždy budova
    from app.pipeline.dtm_sidewalks import release_zone_memos

    try:
        with dtm_disabled(not use_dtm), zabaged_paved_areas(paved_zip, kwargs.get("max_ostatni_m2", DEFAULT_MAX_OSTATNI_M2)):
            return _prepare_oom_map(kp_cwd, dest, **kwargs)
    finally:
        release_zone_memos()  # zóny ořezu čar patří jen k této mapě


def _prepare_oom_map(
    kp_cwd: Path,
    dest: Path,
    *,
    map_name: str,
    scale: int,
    preset_id: str,
    bbox_wgs84: tuple[float, float, float, float],
    built_refs: dict[str, Path] | Callable[[], dict[str, Path] | None] | None = None,
    zabaged_clean: Path | None = None,
    vectorconf_name: str = "zabaged.txt",
    include_dxf: bool = True,
    contour_interval_m: float | None = None,
    formline: float = 0,
    indexcontours_m: float | None = None,
    cliff_symbol: str = "auto",
    contour_formlines: str = "off",
    path_source: str = PATH_SOURCE_MIXED,
    aopk_trees: Path | None = None,
    max_ostatni_m2: float | None = DEFAULT_MAX_OSTATNI_M2,
    ostatni_as_403: bool = False,
    residual_paved: bool = False,
    max_residual_m2: float = 500.0,
    certain_only: bool = False,
    veg_smooth: int = 0,
    clean_dest: Path | None = None,
    osm_tags: bool = False,
    log=None,
) -> Path | None:
    """``certain_only``: jen čistá data – bez vegetace, OSM polí a LiDAR/DEM výstupů.

    ``clean_dest`` (les a MTBO): vedle plné mapy ``dest`` zapíše i čistou verzi z týchž hotových objektů
    (``clean_map.clean_object_parts``, bez 401 / 403 z výšek podle ``clean_map.CLEAN_KEEP_BIG_OPEN``).
    Vrací cestu k plné mapě."""
    del formline
    map_phase("polohopis a vegetace")
    drain_unmapped_codes()  # počítadlo chybějících symbolů jen pro tento job
    path_source = resolve_path_source(path_source)
    west, south, east, north = bbox_wgs84
    xmin, ymin, xmax, ymax = crop_bounds_5514(west, south, east, north)
    ref_x = (xmin + xmax) / 2
    ref_y = (ymin + ymax) / 2
    ref_lat, ref_lon = projected_to_wgs84(ref_x, ref_y)
    _, grivation = oom_north_angles(ref_x, ref_y)
    # LiDAR i stažené vektory jsou širší než výběr (okraj výpočtu, celé linie OSM).
    # Do mapy jde jen vybraný obdélník: dlouhá linie (VVN 155 km) by jinak
    # nafoukla export Mapperu na stovky tisíc pixelů.
    aoi_bounds = crop_bounds_5514(west, south, east, north, buffer_m=0.0)
    dxf_clip_bounds = expand(aoi_bounds, CLIP_MARGIN_M)
    vector_clip_bounds = expand(aoi_bounds, VECTOR_CLIP_MARGIN_M)

    object_parts: list[OomObjectPart] = []
    zabaged_base_paved: list[OomObjectPart] = []
    zabaged_rest: list[OomObjectPart] = []
    courtyard_parts: list[OomObjectPart] = []
    prefer_osm_paths: list[list[tuple[float, float]]] = []
    prefer_osm_roads: list[list[tuple[float, float]]] | None = None
    if path_source == PATH_SOURCE_MIXED:
        prefer_osm_paths = load_osm_path_lines(kp_cwd, corridor_lines=not preset_id.startswith("sprint"))
        if not preset_id.startswith("sprint"):
            from app.pipeline.osm_paths import load_osm_road_lines

            prefer_osm_roads = load_osm_road_lines(kp_cwd)
    if zabaged_clean and zabaged_clean.is_file():
        omit = set(ZABAGED_OMIT_BUILDING_LAYERS)
        if osm_features_have_power_lines(kp_cwd):
            omit |= set(ZABAGED_OMIT_WHEN_OSM_POWER)
        # ZABAGED louky/parková zeleň nesmí řídit vegetaci v auto .omap
        # (vegetace = hustota LiDAR odrazů / CHM záloha).
        omit |= set(_ZABAGED_UNDER_VEGETATION)
        from app.pipeline.osm_paths import ZABAGED_PAVED_LAYERS, zabaged_paved_active

        if zabaged_paved_active(preset_id):
            omit.update(ZABAGED_PAVED_LAYERS)  # les a MTBO: kreslí je síť zpevněných ploch (ostatní plocha i parkoviště)
        # Sprint: voda (modrá) by překryla výplň mostu → vodní plocha se pod mostovkami vystřihne.
        water_deck = None
        if preset_id.startswith("sprint"):
            from app.pipeline.osm_paths import bridge_deck_geometry

            water_deck = bridge_deck_geometry(kp_cwd)
        # Priorita OSM: ZABAGED voda / parkoviště pod OSM plochou se vynechá (jako u cest).
        from app.pipeline.osm_paths import osm_priority_area_geometries

        osm_priority_areas = osm_priority_area_geometries(kp_cwd)
        # Památný strom z AOPK je tentýž strom jako ZABAGED VyznamnyStromLesik vedle (Říčany 1,8 m): kreslí se jednou.
        from app.pipeline.osm_paths import with_aopk_tree_priority

        osm_priority_areas = with_aopk_tree_priority(osm_priority_areas, load_aopk_tree_points(aopk_trees))
        # ZABAGED sad / zahrada pokrytý jiným krytem z OSM nebo DTM (les, křoviny, pole) bez potvrzení zahradou se nekreslí.
        from app.pipeline.dtm_import import zabaged_yield_masks

        for _layer, _mask in zabaged_yield_masks(kp_cwd).items():
            _prev = osm_priority_areas.get(_layer)
            osm_priority_areas = {
                **osm_priority_areas,
                _layer: _mask if _prev is None else _prev.union(_mask),
            }
        # Tok 306 pod vodní plochou 301.x (ZABAGED i OSM) se nekreslí – ve všech sadách (les a MTBO od 3.103.1).
        from app.pipeline.osm_paths import osm_water_area_geometry

        osm_water_area = osm_water_area_geometry(kp_cwd)
        # Sprint: čáry cest ZABAGED se nekreslí uvnitř ploch chodníků a silnic z DTM.
        dtm_cover = None
        stub_cover = None
        if preset_id.startswith("sprint"):
            from app.pipeline.dtm_import import dtm_cover_geometry

            dtm_cover = dtm_cover_geometry(kp_cwd, 0.0)
        elif path_source == PATH_SOURCE_MIXED:
            # Les a MTBO (mixed): čáry ZABAGED se nekreslí v kresbě OSM silnic (ulice dvakrát), končí na jejím okraji.
            from app.pipeline.osm_paths import mixed_osm_road_band

            dtm_cover = mixed_osm_road_band(kp_cwd, preset_id, scale)
        road_join_band = dtm_cover  # ulice ZABAGED končící na kresbě OSM silnice se dotáhne do její výplně
        paved_clip = None
        if not preset_id.startswith("sprint"):
            # Les a MTBO: ZABAGED ulice přes zpevněnou plochu (parkoviště, podélné stání) jen napojení jako OSM silnice.
            from app.pipeline.osm_paths import _plus_dtm_parking, paved_network_geometry, road_clip_zone

            # Síť je o plochy z DTM ořezaná; pro ořez cest ZABAGED se k ní parkoviště z DTM přidá (kreslí se plochou).
            _network = _plus_dtm_parking(kp_cwd, paved_network_geometry(kp_cwd, preset_id, scale), preset_id, scale)
            if _network is not None:
                paved_clip = (road_clip_zone(kp_cwd, preset_id, scale), _network)
            # Les a MTBO s DTM: uvnitř koridoru silnice, ploch chodníků a parkovišť z DTM se čáry ZABAGED nekreslí.
            from app.pipeline.dtm_import import dtm_area_geometry_for

            _dtm_areas = dtm_area_geometry_for(kp_cwd, preset_id, scale, path_source)
            if _dtm_areas is not None and not _dtm_areas.is_empty:
                from shapely.ops import unary_union

                dtm_cover = _dtm_areas if dtm_cover is None else unary_union([dtm_cover, _dtm_areas])
                stub_cover = _dtm_areas
        # Železnice / tramvaj v tunelu (OSM) se nekreslí, jen vjezdy (les, MTBO i sprint).
        from app.pipeline.osm_paths import rail_tunnel_zones

        rail_tunnel_zone = rail_tunnel_zones(kp_cwd) or None
        for part in build_zabaged_object_parts(
            zabaged_clean,
            vectorconf_name=vectorconf_name,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            work_dir=kp_cwd.parent,
            cliff_work_dir=kp_cwd,
            clip_bounds=vector_clip_bounds,
            courtyard_olive=False,  # výplň dvorů z OSM budov
            prefer_osm_path_lines=prefer_osm_paths or None,
            # sprint: ZABAGED most na OSM cestě, která v OSM most není, se nekreslí
            osm_ground_lines=load_osm_path_lines(kp_cwd, ground_only=True) if preset_id.startswith("sprint") else None,
            prefer_osm_road_lines=prefer_osm_roads,
            omit_path_layers=path_source == PATH_SOURCE_OSM,
            omit_layers=omit,
            max_ostatni_m2=max_ostatni_m2,
            ostatni_as_403=ostatni_as_403,
            water_deck=water_deck,
            osm_water_area=osm_water_area,
            suppress_waterway_in_water=True,  # tok pod vodní plochou ne (les a MTBO od 3.103.1)
            osm_priority_areas=osm_priority_areas or None,
            dtm_cover=dtm_cover,
            stub_cover=stub_cover,
            rail_tunnel_zone=rail_tunnel_zone,
            paved_clip=paved_clip,
            road_join_band=None if preset_id.startswith("sprint") else road_join_band,
            prefer_osm_wall_lines=load_osm_wall_lines(kp_cwd) or None,
            log=log,
            # ortofoto k potvrzení ZABAGED Silnice neevidovaná jen ve vybraném výřezu
            ortho_bounds=expand(aoi_bounds, CLIP_MARGIN_M),
        ):
            if _COURTYARD_MARK in part.name:
                courtyard_parts.append(part)
                continue
            layer = part.name.removeprefix("ZABAGED – ").strip()
            if layer in _ZABAGED_UNDER_VEGETATION:
                continue  # už v omit; pojistka proti omylu
            if layer in _ZABAGED_BASE_PAVED:
                zabaged_base_paved.append(part)
            else:
                zabaged_rest.append(part)

    # Nejspodnější podklad: zpevněné plochy ze ZABAGED (501), pak inverze residential…
    object_parts.extend(zabaged_base_paved)
    if residual_paved:
        residual_parts = build_residual_paved_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            bbox_wgs84=bbox_wgs84,
            max_piece_m2=max_residual_m2,
            log=log,
        )
        if residual_parts:
            object_parts.extend(residual_parts)
    aopk_pts = load_aopk_tree_points(aopk_trees)
    osm_feat = build_osm_feature_parts(
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
        clip_bounds=vector_clip_bounds,
        aopk_tree_points=aopk_pts or None,
        path_source=path_source,
        bbox_wgs84=bbox_wgs84,
        log=log,
    )
    osm_under: list[OomObjectPart] = []
    osm_feat_rest: list[OomObjectPart] = []
    for part in osm_feat:
        if _COURTYARD_MARK in part.name:
            courtyard_parts.append(part)
            continue
        if _OSM_UNDER_VEGETATION_MARK in part.name:
            osm_under.append(part)
        else:
            osm_feat_rest.append(part)
    # OSM pole (412) jsou data z OSM, ne dohad → i v „čistých“.
    object_parts.extend(osm_under)
    if not certain_only:
        # Vegetace: vegetation.shp z hustoty LiDAR / CHM, bez ZABAGED meadow prior.
        object_parts.extend(
            build_vegetation_parts(
                kp_cwd,
                preset_id=preset_id,
                scale=scale,
                ref_x=ref_x,
                ref_y=ref_y,
                grivation_deg=grivation,
                smooth_level=veg_smooth,
                clip_bounds=aoi_bounds,
            )
        )
    object_parts.extend(
        build_gdal_contour_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            interval_m=float(contour_interval_m or 5),
            formline=0,
            index_m=float(indexcontours_m) if indexcontours_m else None,
            formlines=contour_formlines,
            clip_bounds=aoi_bounds,
            log=log,
        )
    )
    # DXF část = srázy, skály, ďolíky, knolly (vše z LiDAR/DEM) → ne v „čistých“.
    if include_dxf and not certain_only:
        dxf_part = build_dxf_object_part(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            cliff_symbol=cliff_symbol,
            clip_bounds=dxf_clip_bounds,
            zabaged_clean=zabaged_clean
            if zabaged_clean and zabaged_clean.is_file()
            else None,
            contour_interval_m=float(contour_interval_m or 5),
        )
        if dxf_part:
            object_parts.append(dxf_part)
    object_parts.extend(zabaged_rest)
    map_phase("silnice a cesty")
    # Chodníky z DTM kraje sjednocené s OSM / ZABAGED (jen sprint; bez DTM prázdné, chodníky pak kreslí OSM cesty).
    from app.pipeline.dtm_import import (
        build_dtm_bridge_parts,
        build_dtm_driveway_parts,
        build_dtm_parking_parts,
        build_dtm_road_parts,
        build_mtbo_corridor_parts,
        build_dtm_sidewalk_parts,
        build_dtm_small_paved_parts,
        build_dtm_stairs_parts,
    )

    object_parts.extend(
        build_dtm_stairs_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    object_parts.extend(
        build_dtm_small_paved_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
        )
    )
    object_parts.extend(
        build_dtm_bridge_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    # Koridor silnice z DTM se skládá až nad hotovými čarami cest (okraj se přeruší přesně u jejich konců),
    # ale kreslí se na tomto místě pořadí.
    corridor_at = len(object_parts)
    object_parts.extend(
        build_dtm_parking_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    object_parts.extend(
        build_dtm_driveway_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    object_parts.extend(
        build_dtm_road_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    object_parts.extend(
        build_dtm_sidewalk_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    # OSM cesty / u režimu jen-ZABAGED aspoň krátké lávky (ČÚZK je často nemá).
    _road_report: dict = {}
    osm_parts = build_osm_path_parts(
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
        clip_bounds=vector_clip_bounds,
        path_source=path_source,
        road_report=_road_report,
    )
    if _road_report.get("after") is not None and log:
        # Les / MTBO: kolik OSM napojení silnic kresba zachovala (``road_graph``; jen měření, kresbu nemění).
        try:
            from app.pipeline.road_graph import connection_report, drawn_road_lines, load_osm_road_graph, summary_line

            _graph = load_osm_road_graph(kp_cwd)
            if _graph is not None:
                _drawn = drawn_road_lines(_road_report["after"], preset_id, scale, _road_report.get("fixed"))
                log(summary_line(connection_report(_graph, _drawn, areas=_road_report.get("areas"))))
        except Exception as exc:  # noqa: BLE001 – měření nesmí shodit sestavení mapy
            log(f"Silnice: měření napojení selhalo ({exc})")
    if osm_parts:
        object_parts.extend(osm_parts)
    if osm_feat_rest:
        object_parts.extend(osm_feat_rest)
    from app.pipeline.dtm_import import JUNCTION_MAJORS, dtm_area_preset
    from app.pipeline.path_clearance import drawn_path_bands
    from app.pipeline.paved_surface import build_paved_edge_parts, unified as unified_paved

    _bands = (
        drawn_path_bands(
            object_parts,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            majors=JUNCTION_MAJORS,
        )
        if dtm_area_preset(preset_id) or unified_paved(preset_id)
        else None
    )
    _area_kw = dict(preset_id=preset_id, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation, clip_bounds=vector_clip_bounds)
    # Sjednocený režim (``paved_surface``): okraj jedné plochy zpevněného povrchu nad hotovými čarami; jinak koridor z DTM.
    object_parts[corridor_at:corridor_at] = build_mtbo_corridor_parts(
        kp_cwd, path_source=path_source, road_bands=_bands, **_area_kw
    ) + build_paved_edge_parts(kp_cwd, road_bands=_bands, **_area_kw)
    map_phase("ploty, budovy a oliva")
    # Zaměřené ploty z DTM kraje (sprint a les, MTBO jen se zapnutým DTM; chybějící DTM = prázdný seznam).
    from app.pipeline.dtm_import import build_dtm_fence_parts

    object_parts.extend(
        build_dtm_fence_parts(
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=vector_clip_bounds,
            path_source=path_source,
        )
    )
    if aopk_trees and aopk_trees.is_file():
        object_parts.extend(
            build_aopk_tree_parts(
                aopk_trees,
                preset_id=preset_id,
                scale=scale,
                ref_x=ref_x,
                ref_y=ref_y,
                grivation_deg=grivation,
                clip_bounds=vector_clip_bounds,
            )
        )
    if preset_id.startswith("sprint"):
        # Samostatný strom na zpevněné ploše (náměstí, parkoviště) = bod 417 ve středu koruny (CHM + ortofoto).
        from app.pipeline.sprint_trees import build_sprint_tree_parts, sprint_paved_tree_points

        object_parts.extend(
            build_sprint_tree_parts(
                sprint_paved_tree_points(kp_cwd, bbox_wgs84, existing=aopk_pts, log=log),
                preset_id=preset_id,
                scale=scale,
                ref_x=ref_x,
                ref_y=ref_y,
                grivation_deg=grivation,
                clip_bounds=vector_clip_bounds,
            )
        )
    # Výplň dvorů až nakonec – překryje vegetaci/OSM detaily uvnitř budov.
    object_parts.extend(courtyard_parts)
    map_phase("slučování zdrojů a odsun od cest")
    # Les a MTBO: objekty u cest (budovy, oliva, zdi, ploty, body) se odsunou od kreslených cest
    # podle šířky symbolů – až nad hotovou mapou, kdy jsou ploty spojené a deduplikované.
    from app.pipeline.path_clearance import displace_objects_from_paths

    # Les / MTBO: ulice ZABAGED na kreslené OSM čáře (chodník, polní cesta) je táž věc – kreslí se jednou (OSM).
    from app.pipeline.oom_import import zabaged_roads_off_osm_lines

    object_parts = zabaged_roads_off_osm_lines(object_parts, preset_id=preset_id, scale=scale)
    # Aleje (ZABAGED LiniovaVegetace, OSM tree_row): ne čárou 416, ale body 418 ve středech stromů (Petr 2026-11-08);
    # nad hotovou mapou, aby šlo poznat zelenou / bílou pod alejí; odsun od cest je hned potom.
    from app.pipeline.tree_rows import add_tree_row_parts

    object_parts = add_tree_row_parts(
        object_parts,
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
        clip_bounds=vector_clip_bounds,
        log=log,
    )
    object_parts = displace_objects_from_paths(
        object_parts,
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
        path_source=path_source,
    )
    # Sprint: čáry cest se v budovách nekreslí, kryté průchody domem jsou zastřešení 522 (les a MTBO beze změny).
    from app.pipeline.path_clearance import sprint_building_passages, sprint_knolls_outside_town, sprint_merge_buildings

    object_parts = sprint_merge_buildings(
        object_parts,
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
    )
    object_parts = sprint_building_passages(
        object_parts,
        kp_cwd,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
    )
    # USA planimetrics: okraje zpevněných ploch se o budovy neořezávají – uvnitř hotových budov se nekreslí.
    from app.pipeline.path_clearance import clip_edges_in_buildings

    object_parts = clip_edges_in_buildings(object_parts, kp_cwd, preset_id=preset_id, scale=scale)
    # Sprint: kupky, prohlubně a jámy jen v lese a na loukách (ne v zástavbě).
    object_parts = sprint_knolls_outside_town(object_parts, preset_id=preset_id, scale=scale)
    # Sprint: ulice historických center jako zpevněná plocha 501 z parcel katastru (pod ostatními objekty).
    from app.pipeline.street_parcels import sprint_street_parcel_part

    object_parts = sprint_street_parcel_part(
        object_parts,
        kp_cwd,
        bbox_wgs84,
        preset_id=preset_id,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        grivation_deg=grivation,
        clip_bounds=vector_clip_bounds,
        log=log,
    )
    # Sprint mimo Česko: zpevněná 401 z ortofota země a letního NDVI (501.1 nad 401) až nad hotovou kresbou: ostatní
    # kroky (ulice z katastru) se jí neřídí a ona nepřekryje vodu, olivu, zelené porosty ani jinou 501 (trim_to_drawn).
    if not certain_only:
        from app.pipeline import open_paved

        open_paved_part = open_paved.build_open_paved_part(
            kp_cwd,
            open_paved.prepare(kp_cwd, bbox_wgs84, preset_id=preset_id, log=log),
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            clip_bounds=aoi_bounds,
        )
        if open_paved_part is not None:
            object_parts = open_paved.trim_to_drawn(
                [*object_parts, open_paved_part], preset_id=preset_id, scale=scale, log=log
            )
    # Sprint v Česku: malá bílá díra po koruně u ulice se zaleje sousedem (501.1 / 401) a strom je bod 418.
    if not certain_only:
        from app.pipeline.street_trees import fill_street_crowns

        object_parts = fill_street_crowns(
            object_parts,
            kp_cwd,
            preset_id=preset_id,
            scale=scale,
            ref_x=ref_x,
            ref_y=ref_y,
            grivation_deg=grivation,
            bbox_wgs84=bbox_wgs84,
            log=log,
        )
    # Sprint: velká louka 401 (leží i pod ulicemi) se rozřízne podél os silnic na díly po blocích; kresba stejná.
    from app.pipeline.open_split import split_large_open

    object_parts = split_large_open(
        object_parts, kp_cwd, preset_id=preset_id, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation, log=log
    )
    # Sprint: strom z DMP OK na kreslené budově (i v zalitém dvoře) nebo v olivě se nekreslí.
    from app.pipeline.sprint_trees import drop_trees_in_buildings_and_olive

    object_parts = drop_trees_in_buildings_and_olive(object_parts, preset_id=preset_id, scale=scale)
    # Les a MTBO: výplň zpevněné plochy se pod olivou nekreslí, oliva zůstává celá (plocha jen okrajem).
    from app.pipeline.path_clearance import paved_fill_outside_olive

    object_parts = paved_fill_outside_olive(object_parts, preset_id=preset_id, scale=scale)
    # Les a MTBO: voda se pod silnicí / cestou na mostě vyřízne (barva vody je v sadě nad výplní silnice).
    from app.pipeline.path_clearance import water_under_bridges

    object_parts = water_under_bridges(
        object_parts, kp_cwd, preset_id=preset_id, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation
    )
    # Les a MTBO: hrany mostu 512 po obou stranách čáry na OSM mostě, zahnuté konce ven.
    from app.pipeline.path_clearance import bridge_edges

    object_parts = bridge_edges(
        object_parts, kp_cwd, preset_id=preset_id, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation
    )
    map_phase("zjednodušení a zápis mapy")
    # Zjednodušení tvaru jako Ctrl+M v Mapperu (0,1 mm mapy), až nad hotovými objekty.
    from app.pipeline.oom_simplify import SIMPLIFY_TOLERANCE_MM, simplify_object_parts

    simp_stats: dict = {}
    object_parts = simplify_object_parts(object_parts, stats=simp_stats)
    if log and simp_stats:
        log(
            f"OOM: zjednodušení tvaru ({SIMPLIFY_TOLERANCE_MM:g} mm): "
            f"{simp_stats['before']} → {simp_stats['after']} souřadnic"
        )
    # Konečný ořez na obdélník výřezu: křivky (táhla) a úpravy po importu nesmí přetékat za okraj.
    if AOI_FINAL_CLIP:
        from app.pipeline.aoi_clip import clip_object_parts_to_aoi

        clip_stats: dict = {}
        aoi_corners = [
            projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation)
            for x, y in (
                (aoi_bounds[0], aoi_bounds[1]),
                (aoi_bounds[2], aoi_bounds[1]),
                (aoi_bounds[2], aoi_bounds[3]),
                (aoi_bounds[0], aoi_bounds[3]),
            )
        ]
        object_parts = clip_object_parts_to_aoi(object_parts, aoi_corners, stats=clip_stats)
        if log and (clip_stats.get("changed") or clip_stats.get("dropped")):
            log(
                f"OOM: ořez na okraj výřezu – upraveno {clip_stats['changed']} objektů, "
                f"vynecháno {clip_stats['dropped']}"
            )
    # Kupka / ďolík z DEM a značka malého kroužku vrstevnice na témže místě – jen jedno (bod z DEM).
    # Nad hotovými objekty (po filtru zástavby ve sprintu), před tagy; čistá verze značky vrátí.
    min_size_near_dem: list[str] = []
    drop_min_size_near_dem_points(
        object_parts, preset_id=preset_id, scale=scale, log=log, dropped_out=min_size_near_dem
    )
    # Kupka / ďolík z DEM uvnitř malé uzavřené vrstevnice téhož tvaru – tvar už ukazuje vrstevnice.
    drop_dem_points_in_small_rings(object_parts, preset_id=preset_id, scale=scale, log=log)
    # Volba osm_tags: tagy zdrojů (OSM, DTM) k objektům mapy podle tvaru (kresbu nemění, viz osm_tags).
    if osm_tags:
        try:
            from app.pipeline import osm_tags as _osm_tags

            from app.pipeline import source_tags as _source_tags
            from app.pipeline import fetch_openzu as _fo
            from app.pipeline import oom_symbol_map as _osm_map
            from app.pipeline import oom_symbols as _oom_symbols

            tag_stats: dict = {}
            # Prvky DTM (v Česku s atributy, v cizině obdoba DTM podle tříd) se párují spolu s OSM a slučují na objektu.
            extra = _source_tags.source_records(
                kp_cwd, _fo.crop_bounds_5514(*bbox_wgs84, buffer_m=_fo.VECTOR_FETCH_BUFFER_M)
            )
            codes = {
                i: c for c, i in _osm_map._code_to_index(_oom_symbols.symbol_set_path(preset_id, scale)).items()
            }
            object_parts = _osm_tags.attach_osm_tags(
                object_parts, kp_cwd, scale=scale, ref_x=ref_x, ref_y=ref_y, grivation_deg=grivation,
                stats=tag_stats, symbol_codes=codes, extra_records=extra,
            )
            if log:
                log(_osm_tags.log_line(tag_stats))
        except Exception as exc:
            log_issue(log, f"OSM tagy: přeskočeno ({exc})")
    # Kódy generátoru, které katalogová sada nezná (u starých sad vždy prázdné).
    unmapped_msg = unmapped_codes_message(drain_unmapped_codes())
    if unmapped_msg and log:
        log(unmapped_msg)
    # Podklady (``built_refs``) jdou do .omap jen jako šablony; callable = stahování ještě běží na pozadí
    # a čeká se na něj až teď, těsně před zápisem (les a MTBO, viz ``run_job._package_output``).
    if callable(built_refs):
        t_wait = time.monotonic()
        built_refs = built_refs()
        if (waited := time.monotonic() - t_wait) >= 1.0:
            log(f"OOM: čekání na referenční podklady (šablony) {waited:.0f} s")
    templates = collect_oom_templates(kp_cwd, built_refs=built_refs)
    # Tiráž (název, údaje mapy, odkaz a zdroje) vlevo nahoře v obdélníku mapy.
    colophon_parts: list[OomObjectPart] = []
    try:
        from app.pipeline import colophon
        from app.pipeline.country_profile import process_lang
        from app.pipeline.oom_symbols import symbol_set_path

        lang_c = process_lang()
        xmin_c, ymin_c, xmax_c, ymax_c = crop_bounds_5514(*bbox_wgs84, buffer_m=0.0)
        corners = [
            projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation)
            for x, y in ((xmin_c, ymin_c), (xmax_c, ymin_c), (xmax_c, ymax_c), (xmin_c, ymax_c))
        ]
        part = colophon.build_colophon_part(
            corners,
            preset_id=preset_id,
            scale=scale,
            lang=lang_c,
            title=map_name,
            info_line=colophon.map_info_line(
                lang=lang_c, preset_id=preset_id, scale=scale, contour_interval_m=contour_interval_m,
                symbol_set=symbol_set_path(preset_id, scale).name,
            ),
            grivation_deg=grivation,
        )
        if part:
            colophon_parts.append(part)
    except Exception as exc:
        log_issue(log, f"OOM: tiráž přeskočena ({exc})")
    # Prázdné šablony jsou OK: bez referenčních PNG je výchozí pohled
    # jen vektorová mapa (vegetace/vrstevnice/OSM/ZABAGED objekty).
    written = write_oom_map(
        dest,
        map_name=map_name,
        scale=scale,
        ref_x=ref_x,
        ref_y=ref_y,
        ref_lat=ref_lat,
        ref_lon=ref_lon,
        templates=templates,
        object_parts=object_parts or None,
        hidden_object_parts=colophon_parts or None,
        preset_id=preset_id,
    )
    # Les a MTBO: čistá verze (bez zeleně, drobných luk a objektů z DEM) z týchž hotových objektů.
    if written and clean_dest is not None:
        # Volitelná verze nesmí shodit plnou mapu (už je na disku).
        try:
            from app.pipeline import clean_map

            clean_stats: dict = {}
            clean_min_open = clean_map.CLEAN_OPEN_MIN_M2 if clean_map.CLEAN_KEEP_BIG_OPEN else None
            clean_parts = clean_map.clean_object_parts(
                object_parts, scale=scale, min_open_m2=clean_min_open, stats=clean_stats
            )
            if min_size_near_dem and clean_map.CLEAN_DROP_DEM:
                # Čistá verze nemá body z DEM → značky kroužků, které jim v plné ustoupily, zpět.
                clean_parts.append(
                    OomObjectPart(
                        name="Malé kroužky vrstevnic u DEM bodů (GDAL)",
                        objects_xml="\n".join(min_size_near_dem),
                        count=len(min_size_near_dem),
                    )
                )
            write_oom_map(
                clean_dest,
                map_name=map_name,
                scale=scale,
                ref_x=ref_x,
                ref_y=ref_y,
                ref_lat=ref_lat,
                ref_lon=ref_lon,
                templates=templates,
                object_parts=clean_parts or None,
                hidden_object_parts=colophon_parts or None,
                preset_id=preset_id,
            )
            if log:
                log(clean_map.log_line(clean_stats, clean_min_open))
        except Exception as exc:
            Path(clean_dest).unlink(missing_ok=True)
            log_issue(log, f"OOM: čistá verze přeskočena ({exc})")
    return written


def build_oom_zip(
    kp_cwd: Path,
    dest_zip: Path,
    *,
    zabaged_clean: Path | None,
    metadata: dict,
    reference_dir: Path | None = None,
    omap_paths: list[Path] | None = None,
    include_zabaged_archive: bool = False,
    include_dxf: bool = True,
    include_cliffs: bool = True,
    ruian_buildings: Path | None = None,
    georef_preview_dir: Path | None = None,
    terrain_laz: Path | None = None,
    permit_notes_dir: Path | None = None,
) -> Path:
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    if dest_zip.exists():
        dest_zip.unlink()
    # Zápis pod dočasným jménem → web/API vidí ZIP až kompletní (os.replace).
    part_zip = dest_zip.with_name(dest_zip.name + ".part")
    part_zip.unlink(missing_ok=True)

    with zipfile.ZipFile(part_zip, "w", zipfile.ZIP_DEFLATED) as raw_zf:
        english = zip_texts_en.zip_lang(metadata) == "en"
        # Anglický ZIP: anglické názvy souborů a složek (zip_names); český beze změny.
        zf = zip_names.LocalizedZip(raw_zf, "en") if english else raw_zf
        zf.writestr(*zip_about(metadata))
        if omap_paths:
            for omap_path in omap_paths:
                if omap_path.is_file():
                    zf.write(omap_path, omap_path.name)
                    # Sourozenec .ocd (OCD12 přes Mapper convert) – stejný stem.
                    ocd_path = omap_path.with_suffix(".ocd")
                    if ocd_path.is_file():
                        zf.write(ocd_path, ocd_path.name)
        # Popis Sentinel-2 jde do společného README k podkladům, ne jako zvláštní soubor.
        sentinel_txt = reference_dir / SENTINEL_INFO_NAME if reference_dir else None
        sentinel_info = (
            sentinel_txt.read_text(encoding="utf-8")
            if sentinel_txt is not None and sentinel_txt.is_file()
            else ""
        )
        zf.writestr("README_OOM.txt", oom_readme(metadata, sentinel_info=sentinel_info, reference_dir=reference_dir))
        zf.writestr(
            "metadata.json",
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        )
        # Materiálový OOM ZIP: mapové PNG náhledy jen při opt-in georef
        # (output_georef). ČÚZK references/ níže zůstávají (šablony).
        if georef_preview_dir and Path(georef_preview_dir).is_dir():
            from app.pipeline.oom_preview import list_georef_preview_files

            for path in list_georef_preview_files(Path(georef_preview_dir)):
                zf.write(path, f"preview/{path.name}")
        # Stínování jobu (work/shade/hillshade.png) do ZIPu nejde: je to duplikát references/hillshade_dmr5g.png
        # (zahraničí hillshade_dtm.png), .omap ho nepoužívá (Petr 2026-11-21).
        if reference_dir and reference_dir.is_dir():
            # PNG (+ .pgw) a ortofoto JPEG dlaždice (+ .jgw); obrázky zdrojů, které licence do ZIPu nepouští,
            # ne (zip_images – pojistka, stahování je přeskakuje) a místo nich vysvětlení.
            withheld_names = withheld_raster_names(metadata.get("country") or "CZ")
            if metadata.get("withheld_images"):
                lang = zip_texts_en.zip_lang(metadata)
                zf.writestr(
                    f"references/{zip_images.notice_name(lang)}",
                    zip_images.notice_text(metadata["withheld_images"], lang),
                )
            for raster in list_reference_rasters(reference_dir):
                if raster.name in withheld_names:
                    continue
                zf.write(
                    raster,
                    f"references/{raster.name}",
                    # JPEG se už nezkomprimuje – deflate jen zdržuje.
                    compress_type=(
                        zipfile.ZIP_STORED
                        if raster.suffix.lower() == ".jpg"
                        else zipfile.ZIP_DEFLATED
                    ),
                )
                world = world_file_for(raster)
                if world.is_file():
                    zf.write(world, f"references/{world.name}")
            # Vektorový katastr: GeoPackage (podklad OOM) + DXF (OCAD).
            for name in ("katastr.gpkg", "katastr.dxf"):
                _write_if_exists(zf, reference_dir / name, f"references/{name}")
            # Online šablony podkladů (GDAL WMS .xml, OSM .vrt) – ne pomocné *.aux.xml od GDAL.
            for path in online_template_files(reference_dir):
                zf.write(path, f"references/{path.name}")
        # Volitelný terén DMR 5G pro OCAD DEM (``output_laz``): samostatná složka, není to podklad pod mapu.
        if terrain_laz is not None and Path(terrain_laz).is_file():
            from app.pipeline import terrain_laz as _terrain_laz

            # LAZ je už zkomprimovaný – deflate jen zdržuje.
            zf.write(
                terrain_laz,
                f"{_terrain_laz.ZIP_DIR}/{_terrain_laz.FILE_NAME}",
                compress_type=zipfile.ZIP_STORED,
            )
            zf.writestr(f"{_terrain_laz.ZIP_DIR}/README.txt", _terrain_laz.readme_text(metadata))
        # Volitelné poznámky k povolení vstupu do terénu (``output_permits``); složka už má jméno podle jazyka.
        if permit_notes_dir is not None:
            from app.pipeline import permit_notes as _permit_notes

            for path, arc in _permit_notes.zip_entries(permit_notes_dir, zip_texts_en.zip_lang(metadata)):
                raw_zf.write(path, arc)
        temp = kp_cwd / "temp"
        if include_dxf and temp.is_dir():
            for zip_name, src in sorted(
                collect_dxf_for_zip(
                    temp,
                    include_cliffs=include_cliffs,
                ).items()
            ):
                zf.write(src, f"base/{zip_name}")
        contours_dir = kp_cwd / "contours"
        if contours_dir.is_dir():
            for path in sorted(contours_dir.iterdir()):
                if path.is_file() and path.suffix.lower() in {
                    ".shp",
                    ".shx",
                    ".dbf",
                    ".prj",
                    ".cpg",
                }:
                    # Jediná sada vrstevnic ve výstupu (GDAL z DMR).
                    stem = path.stem.lower()
                    if stem == "contours":
                        arc = f"base/contours_gdal{path.suffix.lower()}"
                    else:
                        arc = f"base/{path.name}"
                    zf.write(path, arc)
            meta_json = contours_dir / "contour_meta.json"
            if meta_json.is_file():
                zf.write(meta_json, "base/contour_meta.json")
        vege_dir = kp_cwd / "vegetation"
        if vege_dir.is_dir():
            for path in sorted(vege_dir.iterdir()):
                if path.is_file() and path.suffix.lower() in {
                    ".shp",
                    ".shx",
                    ".dbf",
                    ".prj",
                    ".cpg",
                }:
                    zf.write(path, f"base/{path.name}")
        osm_dir = kp_cwd / "osm_paths"
        # SHP pro ruční skládání (jako zabaged/) – primární obsah osm/.
        manual_dir = osm_dir / "manual"
        if manual_dir.is_dir():
            for path in sorted(manual_dir.iterdir()):
                if path.name == "README.txt":
                    if english:
                        zf.writestr("osm/README.txt", _osm_readme_en(metadata))
                    else:
                        zf.write(path, "osm/README.txt")
                    continue
                if path.is_file() and path.suffix.lower() in {
                    ".shp",
                    ".shx",
                    ".dbf",
                    ".prj",
                    ".cpg",
                }:
                    zf.write(path, f"osm/{path.name}")
        else:
            zf.writestr("osm/README.txt", _osm_readme_en(metadata) if english else OSM_FOLDER_README)
        # Budovy: OSM_budovy.shp z osm_paths/budovy/ → přímo do osm/ (ne podsložka).
        budovy_shp = osm_dir / "budovy"
        if budovy_shp.is_dir():
            for path in sorted(budovy_shp.iterdir()):
                if path.is_file() and path.suffix.lower() in {
                    ".shp",
                    ".shx",
                    ".dbf",
                    ".prj",
                    ".cpg",
                }:
                    zf.write(path, f"osm/{path.name}")
        # Inverzní residential 501 – pásma + řídké (i ty nepoužité v auto .omap).
        residual_dir = kp_cwd / _RESIDUAL_BANDS_DIR
        if residual_dir.is_dir():
            for path in sorted(residual_dir.iterdir()):
                if path.is_file() and path.suffix.lower() in {
                    ".shp",
                    ".shx",
                    ".dbf",
                    ".prj",
                    ".cpg",
                }:
                    zf.write(path, f"osm/{path.name}")
        # Legacy osm_kp.zip; pokud chybí manual OSM_cesty, rozbal jako fallback.
        osm_kp = kp_cwd / "osm_kp.zip"
        if osm_kp.is_file() and not (manual_dir / "OSM_cesty.shp").is_file():
            _add_shapefiles_from_zip(zf, osm_kp, "osm")
        if zabaged_clean and zabaged_clean.is_file():
            from app.pipeline.fetch_zabaged import OSTATNI_LAYER_STEM
            from app.pipeline.crs_5514 import write_prj

            # Monolitickou Ostatní rozdělíme do pásem; prázdná pásma přeskočíme.
            _add_shapefiles_from_zip(
                zf,
                zabaged_clean,
                "zabaged",
                exclude_layers={OSTATNI_LAYER_STEM},
            )
            band_dir = kp_cwd / "_ostatni_bands"
            for shp in _write_ostatni_band_shapefiles(zabaged_clean, band_dir):
                write_prj(shp)
                for side in shp.parent.glob(shp.stem + ".*"):
                    if side.suffix.lower() in {".shp", ".shx", ".dbf", ".prj", ".cpg"}:
                        zf.write(side, f"zabaged/{side.name}")
            if include_zabaged_archive:
                zf.write(zabaged_clean, "zabaged_clean.zip")
        # RÚIAN budovy jako SHP do zabaged/ (ne do auto .omap – tam je OSM).
        if ruian_buildings and ruian_buildings.is_file():
            ruian_dir = kp_cwd / "ruian_shp"
            write_ruian_buildings_shapefile(ruian_buildings, ruian_dir)
            if ruian_dir.is_dir():
                for path in sorted(ruian_dir.iterdir()):
                    if path.is_file() and path.suffix.lower() in {
                        ".shp",
                        ".shx",
                        ".dbf",
                        ".prj",
                        ".cpg",
                    }:
                        zf.write(path, f"zabaged/{path.name}")
        # Vegetace / srázy / skály: použité vs vyhozené (prohlížení filtrů).
        from app.pipeline.uzitecne_vectors import (
            add_uzitecne_to_zip,
            finalize_uzitecne_vectors,
        )

        finalize_uzitecne_vectors(kp_cwd)
        add_uzitecne_to_zip(zf, kp_cwd, english=english)

    os.replace(part_zip, dest_zip)
    return dest_zip
