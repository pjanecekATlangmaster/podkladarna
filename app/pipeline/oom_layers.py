from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from app.pipeline.country_profile import process_lang, process_uses_cz_sources
from app.pipeline.online_templates import online_labels
from app.pipeline.ortho_ipr_praha import FILE_STEM as IPR_FILE_STEM, template_label as ipr_label
from app.pipeline.reference_layers import HILLSHADE_VARIANTS, orthophoto_items
from app.pipeline.terrain_shade_png import TERRAIN_SHADES
from app.pipeline.zip_names import localize_arcname

# Skupiny v okně šablon OOM (atribut group=).
GROUP_REFERENCE = 1
GROUP_OSM = 2


@dataclass(frozen=True)
class OomTemplate:
    kind: str  # image | ogr | gdal (online šablona GDAL WMS)
    label: str
    relpath: str
    visible: bool = True
    opacity: float = 1.0
    group: int | None = None
    # open= v .omap: šablona je v seznamu podkladů (i když visible=false).
    loaded: bool = True

    @property
    def filename(self) -> str:
        return Path(self.relpath).name


OOM_REFERENCE_SPECS: tuple[tuple[str, str, str, float, bool], ...] = (
    # Všechny PNG vypnuté – výchozí pohled = jen vektorové objekty mapy.
    ("orthophoto", "Ortofoto ČÚZK", "references/orthophoto.jpg", 1.0, False),
    ("ztm", "Základní mapa ČÚZK (ZTM)", "references/mapa_ztm.png", 0.88, False),
    ("katastr", "Katastrální mapa", "references/katastr.png", 0.9, False),
    ("dtm_plochy", "DTM kraje – plochy (ZPS)", "references/dtm_plochy.png", 0.8, False),
    ("dtm_linie", "DTM kraje – linie a body (ZPS)", "references/dtm_linie.png", 1.0, False),
    ("dmpok", "Náhled DMP OK", "references/dmpok_nahled.png", 0.65, False),
    ("vyska_vegetace", "Výška vegetace (DMP OK − DMR 5G)", "references/vyska_vegetace.png", 0.7, False),
    *(
        (key, label, f"references/{filename}", opacity, False)
        for key, _layer, filename, label, opacity, _visible in HILLSHADE_VARIANTS
    ),
    # Mimo Česko: stínování z výšek jobu (terén, povrch) místo hillshade DMR 5G a náhledu DMP OK.
    *(
        (key, label, f"references/{filename}", opacity, False)
        for key, _src, filename, label, opacity in TERRAIN_SHADES
    ),
)

FOREIGN_VEGETATION_LABEL = "Výška vegetace (DSM − DTM)"

OOM_OSM_REF_SPEC = (
    "osm",
    "OpenStreetMap",
    "references/osm.png",
    0.55,
    False,
)


def collect_oom_templates(
    work_dir: Path,
    *,
    built_refs: dict[str, Path] | None = None,
) -> list[OomTemplate]:
    """Referenční šablony zdola nahoru (všechny pod mapou).

    Vektory (LiDAR, ZABAGED, OSM) jdou do .omap jako editovatelné objekty
    (viz oom_import), ne jako šablony – kromě katastru, ten je jen podklad.
    """
    del work_dir
    templates: list[OomTemplate] = []

    if built_refs:
        for key, label, relpath, opacity, visible in OOM_REFERENCE_SPECS:
            if key == "orthophoto":
                # JPEG dlaždice (orthophoto.jpg nebo orthophoto_rXcY.jpg) = každá šablona zvlášť.
                tiles = [
                    (k, p) for k, p in orthophoto_items(built_refs) if p.is_file()
                ]
                for tkey, tpath in tiles:
                    tlabel = label if len(tiles) == 1 else f"{label} {tkey[len('orthophoto_'):]}"
                    templates.append(
                        OomTemplate(
                            "image",
                            tlabel,
                            f"references/{tpath.name}",
                            visible=visible,
                            opacity=opacity,
                            group=GROUP_REFERENCE,
                        )
                    )
                continue
            path = built_refs.get(key)
            if path and path.is_file():
                if key == "vyska_vegetace" and not process_uses_cz_sources():
                    label = FOREIGN_VEGETATION_LABEL  # mimo Česko nejde o DMP OK a DMR 5G
                templates.append(
                    OomTemplate(
                        "image",
                        label,
                        relpath,
                        visible=visible,
                        opacity=opacity,
                        group=GROUP_REFERENCE,
                    )
                )
        # Vektorový katastr (GeoPackage, EPSG:5514) jako podklad nad rastry –
        # jde zapnout/vypnout a nastavit průhlednost, do mapy nezasahuje.
        km_vector = built_refs.get("katastr_vector")
        if km_vector and km_vector.is_file():
            templates.append(
                OomTemplate(
                    "ogr",
                    "Katastrální mapa (křivky)",
                    f"references/{km_vector.name}",
                    visible=False,
                    opacity=1.0,
                    group=GROUP_REFERENCE,
                )
            )
        # Sentinel-2 (sentinel2_<datum>, pravé barvy) – skryté šablony od nejnovějšího, datum v názvu.
        for skey in sorted((k for k in built_refs if k.startswith("sentinel2_")), reverse=True):
            spath = built_refs[skey]
            if not spath.is_file():
                continue
            templates.append(
                OomTemplate(
                    "image",
                    f"Sentinel-2 {skey[len('sentinel2_'):]}",
                    f"references/{spath.name}",
                    visible=False,
                    opacity=1.0,
                    group=GROUP_REFERENCE,
                )
            )
        # Ortofoto IPR Praha bez listí (ipr_praha_ortofoto[_rXcY], jen výřez v Praze) – skryté šablony, termín v názvu.
        ipr = sorted((k, p) for k, p in built_refs.items() if k.startswith(IPR_FILE_STEM) and p.is_file())
        if ipr:
            ilabel = ipr_label(Path(ipr[0][1]).parent, process_lang())
            for ikey, ipath in ipr:
                templates.append(
                    OomTemplate(
                        "image",
                        ilabel if len(ipr) == 1 else f"{ilabel} {ikey[len(IPR_FILE_STEM) + 1:]}",
                        f"references/{ipath.name}",
                        visible=False,
                        opacity=1.0,
                        group=GROUP_REFERENCE,
                    )
                )
        # Online šablony (GDAL WMS): v seznamu šablon, ale skryté – Mapper načítá jen zobrazené šablony,
        # podklad se tak stáhne až po zapnutí (Petr 2026-11-08).
        for okey, olabel in online_labels().items():
            opath = built_refs.get(okey)
            if opath and opath.is_file():
                templates.append(
                    OomTemplate(
                        # stažený rastr (zahraničí se „Stáhnout předem“) je obyčejný obrázek s world file
                        "image" if opath.suffix.lower() in {".jpg", ".png"} else "gdal",
                        olabel,
                        f"references/{opath.name}",
                        visible=False,
                        opacity=1.0,
                        group=GROUP_OSM if okey.startswith("online_osm") else GROUP_REFERENCE,
                    )
                )
        key, label, relpath, opacity, visible = OOM_OSM_REF_SPEC
        path = built_refs.get(key)
        if path and path.is_file():
            templates.append(
                OomTemplate(
                    "image",
                    label,
                    relpath,
                    visible=visible,
                    opacity=opacity,
                    group=GROUP_OSM,
                )
            )

    # Anglický výstup: cesty šablon jako v anglickém ZIPu (zip_names), ať .omap podklady najde.
    lang = process_lang()
    if lang != "cs":
        templates = [replace(t, relpath=localize_arcname(t.relpath, lang)) for t in templates]
    return templates
