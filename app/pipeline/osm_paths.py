"""OSM pěšiny a objekty (studny, hřiště, lavičky, tabule, mokřad, …) do OOM."""

from __future__ import annotations

from app.pipeline import build_stats

import copy
import json
import math
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from zipfile import ZipFile

from app.pipeline import zone_index
from app.pipeline.crs_5514 import CRS_LABEL, wgs84_to_projected, write_prj
from app.pipeline.fetch_openzu import USER_AGENT, VECTOR_FETCH_BUFFER_M, crop_bounds_5514, expand_bbox_wgs84
from app.pipeline.geom_clip import Bounds, clip_polyline, clip_ring, point_inside
from app.pipeline.oom_coords import projected_to_map_coord
from app.pipeline.oom_import import (
    MAP_COORD_DASH_POINT,
    OomObjectPart,
    _area_object_with_holes,
    _hole_rings_as_area_objects,
    _path_object,
    _point_object,
    _pyogrio_layer_rows,
    _wkb_parts,
)
from app.pipeline.oom_symbol_map import (
    describe_code,
    preset_uses_catalog,
    symbol_index_for_code,
)
from app.pipeline.prepare_lidar import log_step
from app.pipeline.job_progress import SOURCE_OSM, confirm_source, log_issue
from app.tool_env import gis_subprocess_env, which_tool
# Veřejná zrcadla (seznam z wiki.openstreetmap.org/wiki/Overpass_API, ověřeno
# 2026-10-09) – hlavní DE často hlásí 504, rotujeme rychle. Pořadí: nejčerstvější
# data první; private.coffee (dřív kumi.systems) vrací 500 a data o měsíce
# starší, proto až poslední. overpass.openstreetmap.ru neodpovídá (timeout)
# a na wiki už není.
# Měření 2026-10-17 (dlaždice 0,05° u Brna, ~25 tis. prvků): openstreetmap.fr
# 13–18 s a spolehlivě; overpass-api.de a lz4/z aliasy 40–70 s a občas 502;
# maps.mail.ru 38 s nebo 504; private.coffee i kumi.systems vždy 500.
OVERPASS_URLS = (
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
# Stejné jako Export na openstreetmap.org – celý bbox, filtrujeme relevantní highway.
OSM_API_MAP_URL = "https://api.openstreetmap.org/api/0.6/map"
# Těžší dlaždice trvají na veřejných zrcadlech běžně 40–70 s; kratší limit by
# úspěšné odpovědi zahazoval. Rychle selhávající zrcadla (502/500) nezdržují.
QUERY_TIMEOUT_S = 90
OVERPASS_QL_TIMEOUT_S = 80
# Zrcadlo, které selhalo, se po tuto dobu zkouší až nakonec (sdíleno napříč
# dlaždicemi a joby v jednom procesu).
MIRROR_COOLDOWN_S = 300
# Zrcadlo se zastaralými daty (``osm3s.timestamp_osm_base`` starší než limit) nebo
# s cestami bez geometrie (rozbitá replikace) se bere jen jako záloha, když žádné
# jiné neodpoví. overpass.openstreetmap.fr 2026-11-08 vracelo stav z 2026-08-21
# a K Lahovské (way/133144771) bez geometrie – nová ulice v mapě chyběla.
OVERPASS_MAX_AGE_HOURS = 48.0
# Zastaralé zrcadlo se zkouší až nakonec delší dobu než jen selhané (replikace
# se obvykle nespraví za minuty).
MIRROR_STALE_COOLDOWN_S = 6 * 3600
OSM_API_TIMEOUT_S = 45
# Kola opakování, když selžou všechny zdroje (Overpass zrcadla i API map);
# prodlevy před 2. a 3. kolem (s). Chyby bývají přechodné (přetížení, 504).
OSM_FETCH_ROUNDS = 3
OSM_RETRY_DELAYS_S = (10, 30)
# Větší výřez se stahuje po dlaždicích (stupně); menší dotazy méně timeoutují
# a vejdou se do limitu API map (0,25 °²).
OSM_TILE_DEG = 0.05

# path/footway nestačí – v ČR je spousta použitelných cest jako track/bridleway.
# Ulice/silnice primárně ze ZABAGED; OSM road_* doplní mixed, když ZABAGED má
# jen Cestu / nic (asfaltový track, service+asphalt, unclassified, …).
# Režim path_source=osm bere všechny OSM_ROAD_HIGHWAYS.
# pedestrian = náměstí / pěší zóny (hlavně sprint).
OSM_HIGHWAYS = frozenset(
    {"path", "footway", "steps", "bridleway", "cycleway", "track", "pedestrian"}
)
# Jen režim „pouze OSM“: silnice a ulice taky z OSM (ZABAGED cesty v omap vypnout).
OSM_ROAD_HIGHWAYS = frozenset(
    {
        "motorway",
        "motorway_link",
        "trunk",
        "trunk_link",
        "primary",
        "primary_link",
        "secondary",
        "secondary_link",
        "tertiary",
        "tertiary_link",
        "unclassified",
        "residential",
        "living_street",
        "service",
        "road",
    }
)
# Syntetické šířky po refine (rank 0→road_1 … rank 3→road_4).
ROAD_DRAW_HIGHWAYS = frozenset({f"road_{i}" for i in range(1, 5)})
TRACK_DRAW_HIGHWAYS = frozenset({"track", "track_fast", "track_slow"})
# Výrazná pěšina po refine (pevný nezpevněný povrch / výborná viditelnost) → les 505,
# jinde se chová jako ``path`` (path_draw_highway ji vrací jako path).
PATH_MAJOR_HIGHWAY = "path_major"
PATH_MAJOR_BASES = frozenset({"path"})
PATH_MAJOR_SURFACES = frozenset({"compacted", "fine_gravel", "gravel", "pebblestone"})
# highway base → výchozí rank 0–3 (před lanes/surface).
# secondary+ = silnice II. třídy / vyšší → rank 3 → les 502.1.
_ROAD_BASE_RANK: dict[str, int] = {
    "motorway": 3,
    "motorway_link": 3,
    "trunk": 3,
    "trunk_link": 3,
    "primary": 3,
    "primary_link": 3,
    "secondary": 3,
    "secondary_link": 3,
    "tertiary": 2,
    "tertiary_link": 2,
    "unclassified": 1,
    "residential": 1,
    "living_street": 1,
    "road": 1,
    "service": 0,
}
# Zpevněný surface → +1 rank (širší footprint / les 503 místo 504 u service).
_PAVED_ROAD_BUMP = frozenset(
    {
        "residential",
        "unclassified",
        "living_street",
        "tertiary",
        "tertiary_link",
        "secondary",
        "secondary_link",
        "service",
        "road",
    }
)
# Typická silnice: i bez surface=* očekávej zpevněný povrch (ne service/track).
# service jen při surface=asphalt/paved/…; track řeší refine_track_highway.
_EXPECTED_PAVED_ROAD_HIGHWAYS = frozenset(
    {
        "motorway",
        "motorway_link",
        "trunk",
        "trunk_link",
        "primary",
        "primary_link",
        "secondary",
        "secondary_link",
        "tertiary",
        "tertiary_link",
        "unclassified",
        "residential",
        "living_street",
        "road",
    }
)
# Místní silnice bez surface → +1 rank (unclassified→road_3→les 502, ne 503).
# tertiary/secondary už mají vyšší base; service/track nepatří sem.
_LOCAL_EXPECTED_PAVED_BUMP = frozenset(
    {
        "residential",
        "unclassified",
        "living_street",
        "road",
    }
)
# Po refine do mixed: silnice (ne road_1 = service bez surface — to necháme ZABAGED).
_MIXED_ROAD_DRAW_HIGHWAYS = frozenset({"road_2", "road_3", "road_4"})

PATH_SOURCE_MIXED = "mixed"
PATH_SOURCE_ZABAGED = "zabaged"
PATH_SOURCE_OSM = "osm"
PATH_SOURCE_CHOICES = frozenset(
    {PATH_SOURCE_MIXED, PATH_SOURCE_ZABAGED, PATH_SOURCE_OSM}
)

# Priorita zdroje střednic cest při překryvu (vyšší vyhraje).
# DTM je připravené na budoucí feed střednic silnic/chodníků; zatím se neplní
# (DTM má plochy, ne osy; feed cest nezapínat naplocho). Po zapojení DTM stačí
# přidat položky se ``PATH_LINE_SOURCE_DTM`` do ``dedup_path_lines``.
# Pořadí: DTM > OSM > ZABAGED (mixed už dnes bere OSM před Pesina/Cesta).
PATH_LINE_SOURCE_DTM = "dtm"
PATH_LINE_SOURCE_OSM = "osm"
PATH_LINE_SOURCE_ZABAGED = "zabaged"
PATH_LINE_SOURCE_PRIORITY: dict[str, int] = {
    PATH_LINE_SOURCE_DTM: 30,
    PATH_LINE_SOURCE_OSM: 20,
    PATH_LINE_SOURCE_ZABAGED: 10,
}
# Dvě souběžné highway=pedestrian (way/60592678 × way/60592718) → jedna zpevněná plocha.
PEDESTRIAN_CORRIDOR_MAX_GAP_M = 12.0
PEDESTRIAN_CORRIDOR_MIN_LEN_M = 25.0
# Nejvýš tolik metrů silnice z OSM smí ležet uvnitř slučovaného koridoru.
PEDESTRIAN_CORRIDOR_MAX_ROAD_M = 3.0
PEDESTRIAN_CORRIDOR_MIN_OVERLAP_M = 20.0
# Koridor jen ze zpevněných linií (podíl délky na čarách se zpevněným ``surface``) a ne přes budovy.
PEDESTRIAN_CORRIDOR_PAVED_SHARE = 0.8
# Osy koridorů (``merge_parallel_pedestrian_to_areas``) pro les / MTBO, vedle ``paths_osm.geojson``.
CORRIDOR_AXES_NAME = "corridor_axes.geojson"
# Jednosměrné silnice s názvem z přípravy OSM (les a MTBO: rozdělená vozovka jedním symbolem 502.0, viz ``dual_carriageway``).
ONEWAY_ROADS_NAME = "oneway_roads.geojson"
PEDESTRIAN_CORRIDOR_MAX_BUILDING_SHARE = 0.05
# Sousední pěší zóny se sloučí, škvíra do tolika m se zacelí (navázání okrajů).
PEDESTRIAN_AREA_MERGE_GAP_M = 1.5


def resolve_path_source(raw: str | None) -> str:
    val = (raw or PATH_SOURCE_MIXED).strip().lower()
    return val if val in PATH_SOURCE_CHOICES else PATH_SOURCE_MIXED


def path_line_source_rank(source: str | None) -> int:
    """Priorita zdroje střednice; neznámý zdroj = OSM (zpětná kompatibilita)."""
    return PATH_LINE_SOURCE_PRIORITY.get(
        (source or PATH_LINE_SOURCE_OSM).strip().lower(),
        PATH_LINE_SOURCE_PRIORITY[PATH_LINE_SOURCE_OSM],
    )


def osm_highway_set(path_source: str = PATH_SOURCE_MIXED) -> frozenset[str]:
    if resolve_path_source(path_source) == PATH_SOURCE_OSM:
        return OSM_HIGHWAYS | OSM_ROAD_HIGHWAYS
    return OSM_HIGHWAYS

# Vrstvy ZABAGED, vůči kterým bereme OSM jako duplicitní.
ZABAGED_PATH_LAYERS = frozenset(
    {
        "Cesta",
        "Pesina",
        "Ulice",
        "SilniceDalnice",
        "SilniceNeevidovana",
        "Lavka",
        "Most",
        "Podjezd",
        "Zabrana",
    }
)
# Při path_source=osm vynechat z OOM (zůstanou ve ZIPu zabaged/ pro ruční import).
ZABAGED_OMIT_PATH_LAYERS = ZABAGED_PATH_LAYERS | frozenset({"Tunel"})
# Priorita OSM / sprint: ořezávat OSM jen proti pevným komunikacím (ne Pesina/Cesta).
ZABAGED_PATH_LAYERS_PRIORITY = frozenset(
    {
        "Ulice",
        "SilniceDalnice",
        "Lavka",
        "Most",
        "Podjezd",
        "Tunel",
    }
)
# Sprint OOM: tyto ZABAGED vrstvy ustoupí OSM (KP PNG beze změny).
ZABAGED_PATH_LAYERS_OSM_FIRST = frozenset({"Pesina", "Cesta", "Zabrana"})
# Stejná středová čára (ne „něco v okolí“): OSM a ZABAGED přes sebe.
MATCH_M = 6.0
COVER_DROP = 0.70
# Zbytek ZABAGED čáry po ořezu souběžného úseku s OSM, který nikam nevede, se zahodí pod touto délkou.
ZABAGED_REMNANT_MIN_M = 15.0
# Les / MTBO: ZABAGED Cesta / Pěšina bývá posunutá vůči OSM až o ~10 m (Ochoza); souběh do 1 mm mapy
# je jen zdvojená kresba, proto se proti OSM cestám porovnává se širší tolerancí než MATCH_M.
ZABAGED_PARALLEL_MATCH_M = 10.0
# Les / MTBO: souběh v širším pásu (2,5 mm mapy 1:10 000) – ZABAGED čára z ≥ COVER_DROP délky souběžná s OSM se zahodí
# celá (stejná cesta / ulice s jiným tvarem; reference E1–E3 mají kresbu hlavně na místě OSM, Ochoza ulice ~15 m vedle).
ZABAGED_CORRIDOR_MATCH_M = 25.0
# Zeď ZABAGED do této vzdálenosti od OSM zdi je táž zeď (Barrandov: polovina délky zdí ZABAGED do 2 m od OSM, mezi
# 2 a 10 m skoro nic); kus zbylý po ořezu kratší než ``ZABAGED_WALL_REMNANT_MM`` mapy se zahodí.
ZABAGED_WALL_MATCH_M = 2.5
ZABAGED_WALL_REMNANT_MM = 0.5
# Les / MTBO: ulice ZABAGED do této vzdálenosti od kreslené OSM čáry (i chodníku, polní cesty) je táž věc. Chodník
# vedle ulice leží dál (půlka vozovky), proto ulici nenahradí.
ZABAGED_ROAD_ON_OSM_LINE_M = 2.5
# Krátká linie (schody, spojka) leží vždy blízko delší cesty; za duplicitu se bere jen při těsné shodě.
SHORT_LINE_M = 12.0
SHORT_LINE_MATCH_M = 1.5
# Min. |cos| úhlu tečen – paralelní i protisměr; kolmá cesta se neshoduje.
MIN_DIR_DOT = 0.5
SAMPLE_M = 5.0
MIN_LENGTH_M = 1.0
# Společný práh – odřízne jen drobný šum, ne krátké lávky/spojky.
MIN_LENGTH_SHORT_M = 1.0
MIN_LENGTH_FOOT_M = 1.0
# Syntetický highway po načtení OSM (bridge=* na way).
# Hodnota ``bridge`` nebo ``bridge:<base>`` (base = původní highway pro značku).
OSM_BRIDGE_HIGHWAY = "bridge"
# Totéž pro tunel / podchod / cestu na nižší úrovni (``tunnel:<base>``).
OSM_TUNNEL_HIGHWAY = "tunnel"
_STRUCTURE_HIGHWAYS = (OSM_BRIDGE_HIGHWAY, OSM_TUNNEL_HIGHWAY)


def is_bridge_highway(highway: str) -> bool:
    """Most **nebo tunel** (křížení úrovní) – takové úseky se nikdy nezahazují
    kvůli překryvu ani délce; konkrétní symbol řeší ``osm_oom_code``."""
    hw = (highway or "").lower()
    return any(hw == s or hw.startswith(f"{s}:") for s in _STRUCTURE_HIGHWAYS)


def is_tunnel_highway(highway: str) -> bool:
    hw = (highway or "").lower()
    return hw == OSM_TUNNEL_HIGHWAY or hw.startswith(f"{OSM_TUNNEL_HIGHWAY}:")


def bridge_highway(base_highway: str) -> str:
    """Ulož most s původním highway (sprint kreslí jako navazující cestu)."""
    base = (base_highway or "path").lower() or "path"
    if is_bridge_highway(base):
        base = "path"
    return f"{OSM_BRIDGE_HIGHWAY}:{base}"


def is_road_bridge_highway(highway: str) -> bool:
    """Most (ne tunel), který nese silnici (``bridge:road_*`` / ``bridge:road_dual`` / legacy jméno silnice)."""
    if not is_bridge_highway(highway) or is_tunnel_highway(highway):
        return False
    base = path_draw_highway(highway)
    return base.startswith("road_") or base in OSM_ROAD_HIGHWAYS


def tunnel_highway(base_highway: str) -> str:
    """Ulož tunel / podchod s původním highway (mimo sprint se kreslí jako dřív)."""
    base = (base_highway or "path").lower() or "path"
    if is_bridge_highway(base):
        base = "path"
    return f"{OSM_TUNNEL_HIGHWAY}:{base}"


def path_draw_highway(highway: str) -> str:
    """Highway pro OOM značku (u mostu / tunelu vrátí původní typ cesty)."""
    hw = (highway or "path").lower()
    for s in _STRUCTURE_HIGHWAYS:
        if hw.startswith(f"{s}:"):
            hw = hw.split(":", 1)[1] or "path"
            break
        if hw == s:
            return "path"
    if hw == PATH_MAJOR_HIGHWAY:
        return "path"
    return hw or "path"
GRID_M = 30.0
# Mřížka obálek ponechaných linií v ``dedup_path_lines`` (m).
DEDUP_GRID_M = 250.0
# crossing / přechody bereme (pod silnicemi); dřív se zahazovaly.
SKIP_FOOTWAY_ALWAYS = frozenset()
SKIP_CYCLEWAY = frozenset({"sidewalk", "crossing", "lane", "share_busway", "track"})
# Lineární railway=platform (2 uzly) → buffer na plochu.
PLATFORM_LINE_HALF_WIDTH_M = 1.5

# Plochy → OOM zpevněná (501 / 501.1), ne žlutá 401.
# leisure=track = běžecká dráha (ne highway=track).
OSM_PAVED_AREA_LEISURE = frozenset(
    {"playground", "pitch", "track", "sports_centre", "ice_rink", "multi"}
)
# area:highway=* – obrys plochy chodníku / pěší (micromapping vedle střednice).
_AREA_HIGHWAY_WALK = frozenset(
    {"footway", "pedestrian", "path", "steps", "cycleway"}
)
# area:highway=service – obratiště / smyčka (konečná autobusu Klukovice, way/60596451) často nemá střednici.
# Plochy běžných silnic (primary, residential …) ne: silnice se v lese a MTBO kreslí čarou.
_AREA_HIGHWAY_SERVICE = frozenset({"service"})
# Areál typicky ohraničený plotem (bez barrier=*) → plot po vnějším obrysu.
_FENCED_COMPOUND_LANDUSE = frozenset({"recreation_ground"})


# Druhy kolejí z OSM, jejichž úseky v tunelu ořezávají ZABAGED železnici / tramvaj (les, MTBO).
OSM_RAIL_KINDS = frozenset({"rail", "tram", "light_rail", "narrow_gauge", "subway"})
RAIL_TUNNELS_NAME = "rail_tunnels.geojson"
# Tunely / podchody cest, které v OSM nejsou silnicí (track, path …): asfaltový track je po refine ``road_*``,
# sprint ho ale jako silniční tunel nezahazuje (way/160570380, lyžařský podchod).
WALK_TUNNELS_NAME = "walk_tunnels.geojson"
WALK_TUNNEL_BASES = frozenset({"track", "path", "footway", "cycleway", "bridleway", "steps", "pedestrian"})
WALK_TUNNEL_TOL_M = 1.0
# Kryté průchody (``covered=yes`` / ``tunnel=building_passage``): sprint je v budově kreslí jako zastřešení 522
# (``sprint_building_passages`` v ``path_clearance.py``).
COVERED_PASSAGES_NAME = "covered_passages.geojson"
# Přírodní kryt (les, louka, travní porost, křoviny, pole, sad, vinice, mokřad) – jen pro rozpoznání ``ChodnikPlocha``
# z DTM v přírodě (``dtm_sidewalks.drop_nature_sidewalks``), sám se nekreslí. Povrch OSM čar k tomu je v ``PATH_SURFACES_NAME``.
NATURAL_COVER_NAME = "natural_cover.geojson"
NATURAL_COVER_LANDUSE = frozenset({"forest", "meadow", "orchard", "vineyard", "farmland"})
NATURAL_COVER_NATURAL = frozenset({"wood", "grassland", "scrub", "heath", "wetland"})
PATH_SURFACES_NAME = "path_surfaces.geojson"
# Pláž a písek (natural=beach / sand) jen mimo Česko: zpevněné plochy z ortofota (``open_paved``) je nesmějí vzít
# za dlažbu (Scheveningen). Vlastní seznam, ne ``natural_cover`` – Česko beze změny.
SAND_AREAS_NAME = "sand_areas.geojson"
# Sad a vinice z OSM jako plocha (jen mimo Česko): kind → kód generátoru (ISOM / ISSprOM / ISMTBOM 2022 Sad 413, Vinice 414).
OSM_ORCHARD_KINDS = {"orchard": "413", "vineyard": "414"}
SAND_NATURAL = frozenset({"beach", "sand", "mud"})
# Nezpevněný povrch čáry (surface=*) pro ``path_surface_class``.
_UNPAVED_LINE_SURFACES = frozenset(
    {
        "dirt", "ground", "grass", "gravel", "fine_gravel", "compacted", "earth", "mud", "sand", "unpaved",
        "pebblestone", "woodchips", "grass_paver", "rock", "soil", "clay",
    }
)


def is_natural_cover(tags: dict) -> bool:
    """Plocha přírodního krytu OSM (``NATURAL_COVER_LANDUSE`` / ``NATURAL_COVER_NATURAL``)?"""
    return (tags.get("landuse") or "").lower() in NATURAL_COVER_LANDUSE or (
        tags.get("natural") or ""
    ).lower() in NATURAL_COVER_NATURAL


def path_surface_class(tags: dict) -> str:
    """Povrch OSM cesty: ``paved`` (asfalt, dlažba …), ``unpaved`` (hlína, štěrk, track grade2+) nebo ``unknown``."""
    if _is_paved_surface(tags):
        return "paved"
    surface = (tags.get("surface") or "").lower()
    parts = [p.strip() for p in surface.split(";") if p.strip()]
    if parts and all(p in _UNPAVED_LINE_SURFACES for p in parts):
        return "unpaved"
    if not parts and (tags.get("highway") or "").lower() == "track" and (tags.get("tracktype") or "grade2").lower() != "grade1":
        return "unpaved"
    return "unknown"


# Podloubí a kolonády (``covered=arcade``, Bern „Lauben“, italské portici; nestandardně i ``tunnel=arcade``): krytý
# průchod jako ``covered=yes``. Dřív šly jako footway s ``layer=-1`` do kresby podchodem přes blok domů
# (Bern 35 úseků). V Česku od 3.59.0 (Petr 2026-11-16, podloubí ve sprintu jako 522 v plné šířce).
_ARCADE_VALUES = frozenset({"arcade", "colonnade"})


def is_covered_passage(tags: dict) -> bool:
    """Cesta pod střechou (průchod domem, podloubí): ``covered=yes`` nebo ``tunnel=building_passage``;
    i ``covered`` / ``tunnel`` = ``arcade`` / ``colonnade`` (Bern; v Česku od 3.59.0, Petr 2026-11-16)."""
    covered = (tags.get("covered") or "").lower()
    tunnel = (tags.get("tunnel") or "").lower()
    if covered == "yes" or tunnel == "building_passage":
        return True
    return covered in _ARCADE_VALUES or tunnel in _ARCADE_VALUES
# Trať ZABAGED do tolika m od osy OSM tratě v tunelu se nekreslí.
RAIL_TUNNEL_NEAR_M = 4.0
# Druhy OSM kolejí v tunelu, které skryjí čáru vrstvy ZABAGED (``rail_tunnel_geometry``). Metro (subway)
# neskryje nic: vede pod ulicí s tramvají / pod tratí na povrchu (Vinohradská). Joby bez druhu berou všechny.
RAIL_TUNNEL_KINDS_BY_LAYER = {
    "TramvajovaDraha": frozenset({"tram", "light_rail"}),
    "ZeleznicniTrat": frozenset({"rail", "narrow_gauge", "light_rail"}),
    "ZeleznicniVlecka": frozenset({"rail", "narrow_gauge", "light_rail"}),
    "Tunel:silnice": frozenset({"tram", "light_rail", "rail", "narrow_gauge"}),
}


def _overpass_ql(
    south: float,
    west: float,
    north: float,
    east: float,
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    path_source: str = PATH_SOURCE_MIXED,
) -> str:
    bbox = f"{south},{west},{north},{east}"
    # Jedna regex vrstva – méně Overpass zátěže než 6 samostatných way[...].
    hw = "|".join(sorted(osm_highway_set(path_source)))
    paved = "|".join(sorted(OSM_PAVED_AREA_LEISURE))
    area_hw = "|".join(sorted(_AREA_HIGHWAY_WALK | _AREA_HIGHWAY_SERVICE))
    area_road_hw = "|".join(sorted(_HIGHWAY_AREA_PAVED | _HIGHWAY_AREA_IF_SURFACE))
    rails = "|".join(sorted(OSM_RAIL_KINDS))
    parts = [
        f'way["highway"~"^({hw})$"]({bbox});',
        f'way["man_made"="boardwalk"]({bbox});',
        # Obrys mostu (man_made=bridge, i jako outline relace type=bridge) – podkres mostovky.
        f'way["man_made"="bridge"]({bbox});',
        f'way["man_made"="water_well"]({bbox});',
        f'node["man_made"="water_well"]({bbox});',
        f'node["amenity"="fountain"]({bbox});',
        f'way["amenity"="fountain"]({bbox});',
        f'node["natural"="spring"]({bbox});',
        f'way["natural"="spring"]({bbox});',
        f'way["leisure"~"^({paved})$"]({bbox});',
        # Hřiště / běžecká dráha / … i jako multipolygon (díra uvnitř).
        f'relation["type"="multipolygon"]["leisure"~"^({paved})$"]({bbox});',
        # Parkoviště → zpevněná plocha 501 (stejně jako hřiště).
        f'way["amenity"="parking"]({bbox});',
        f'relation["type"="multipolygon"]["amenity"="parking"]({bbox});',
        # Autobusové nádraží (plocha) → zpevněná 501.
        f'way["amenity"="bus_station"]({bbox});',
        f'relation["type"="multipolygon"]["amenity"="bus_station"]({bbox});',
        # Pěší zóna / náměstí jako plocha (ne linie).
        f'way["highway"="pedestrian"]["area"="yes"]({bbox});',
        f'relation["type"="multipolygon"]["highway"="pedestrian"]({bbox});',
        # Plocha silnice / chodníku (highway=service + area=yes apod.), i když silnice z OSM nebereme.
        f'way["highway"~"^({area_road_hw})$"]["area"="yes"]({bbox});',
        f'relation["type"="multipolygon"]["highway"~"^({area_road_hw})$"]({bbox});',
        # Plocha chodníku / pěší (area:highway) – micromapping, vč. děr (relation).
        f'way["area:highway"~"^({area_hw})$"]({bbox});',
        f'relation["type"="multipolygon"]["area:highway"~"^({area_hw})$"]({bbox});',
        # Nástupiště (tram/vlak/bus) → zpevněná plocha 501.
        f'way["railway"="platform"]({bbox});',
        f'way["public_transport"="platform"]({bbox});',
        f'way["highway"="platform"]({bbox});',
        f'relation["type"="multipolygon"]["railway"="platform"]({bbox});',
        f'relation["type"="multipolygon"]["public_transport"="platform"]({bbox});',
        f'way["natural"="wetland"]({bbox});',
        # Přírodní kryt jen pro rozpoznání „chodníků“ z DTM v přírodě (``NATURAL_COVER_NAME``), nekreslí se.
        f'way["landuse"~"^(forest|meadow|orchard|vineyard)$"]({bbox});',
        f'way["natural"~"^(wood|grassland|scrub|heath)$"]({bbox});',
        f'relation["type"="multipolygon"]["landuse"~"^(forest|meadow|orchard|vineyard|farmland)$"]({bbox});',
        f'relation["type"="multipolygon"]["natural"~"^(wood|grassland|scrub|heath|wetland)$"]({bbox});',
        # Koleje v tunelu / pod terénem: ZABAGED trať se v lese a MTBO v tunelu nekreslí.
        f'way["railway"~"^({rails})$"]["tunnel"]({bbox});',
        f'way["railway"~"^({rails})$"]["layer"~"^-"]({bbox});',
        # Vodní plochy → OOM 301 (nepřekonatelné). ČÚZK často nemá celou nádrž.
        f'way["natural"="water"]({bbox});',
        # Velké řeky a jezera jsou multipolygony; v Česku kreslí vodu ZABAGED (dotaz beze změny kvůli cache).
        *([] if _cz_process() else [f'relation["type"="multipolygon"]["natural"="water"]({bbox});']),
        f'way["landuse"~"^(reservoir|basin)$"]({bbox});',
        # Vodní toky (potok, řeka, kanál, příkop) → 306 jako ZABAGED VodniTok; v Česku je kreslí ZABAGED.
        *([] if _cz_process() else [f'way["waterway"~"^({"|".join(sorted(OSM_WATERWAY_LINES))})$"]({bbox});']),
        # Moře: OSM ho nemá jako plochu, jen pobřežní čáru (pevnina vlevo) → plocha 301 (``sea_features``). Česko moře nemá.
        *([] if _cz_process() else [f'way["natural"="coastline"]({bbox});']),
        # Pláž, písek a bahno mimo Česko (``SAND_AREAS_NAME``) → písčitá půda 213 (kind ``sand``), ``wetland=tidalflat``
        # přichází s mokřady výše; přílivovou zónu bez OSM plochy doplní ``coast_tidal`` z DTM.
        *([] if _cz_process() else [f'way["natural"~"^(beach|sand|mud)$"]({bbox});',
                                    f'relation["type"="multipolygon"]["natural"~"^(beach|sand|mud)$"]({bbox});']),
        # Železnice a tramvaje → 509 / 515 jako ZABAGED ZeleznicniTrat / TramvajovaDraha; v Česku je kreslí ZABAGED.
        *([] if _cz_process() else [f'way["railway"~"^({"|".join(sorted(OSM_RAIL_LINE_KINDS))})$"]({bbox});']),
        # Náhrady vrstev ZABAGED mimo Česko (hřbitovy, kolonie, věže, lanovky, hradby, balvany, pomníky, stromy).
        *([] if _cz_process() else _abroad_zabaged_substitute_ql(bbox)),
        # Obdělávaná půda → ISOM 412 (zdroj OSM, ne ZABAGED).
        f'way["landuse"="farmland"]({bbox});',
        # Rezidenční plocha – subject pro inverzní 501 (ne kreslí se samostatně).
        f'way["landuse"="residential"]({bbox});',
        f'relation["type"="multipolygon"]["landuse"="residential"]({bbox});',
        # Zahrady → oliva 520 (vč. multipolygon relation s dírou na dům).
        f'way["leisure"="garden"]({bbox});',
        f'relation["type"="multipolygon"]["leisure"="garden"]({bbox});',
        f'node["natural"="cave_entrance"]({bbox});',
        f'way["natural"="cave_entrance"]({bbox});',
        # Skály / kameny → jen osm/ podklad (ne auto .omap); LiDAR 206 je jinde.
        # way/553090030 / 746567272 bare_rock; way/373494169 cliff.
        f'way["natural"~"^(cliff|bare_rock|rock|scree)$"]({bbox});',
        f'relation["type"="multipolygon"]["natural"~"^(bare_rock|rock|scree)$"]({bbox});',
        # Posed / vodojem (les + MTBO; ve sprintu taky OK).
        f'node["amenity"="hunting_stand"]({bbox});',
        f'node["man_made"="water_tower"]({bbox});',
        f'way["man_made"="water_tower"]({bbox});',
        # Elektrické vedení + sloupy (DashPoint fousy v OOM).
        f'way["power"~"^(line|minor_line)$"]({bbox});',
        f'node["power"~"^(tower|pole)$"]({bbox});',
    ]
    if include_playground_equipment:
        parts.extend(
            [
                f'node["leisure"="playground"]({bbox});',
                f'node["playground"]({bbox});',
                f'way["playground"]({bbox});',
                # bazén u hřiště = soukromá zahrada (herní prvky se tam nehledají)
                f'way["leisure"="swimming_pool"]({bbox});',
            ]
        )
    if include_benches:
        parts.extend(
            [
                f'node["amenity"="bench"]({bbox});',
                f'way["amenity"="bench"]({bbox});',
                f'node["leisure"="picnic_table"]({bbox});',
                f'node["tourism"="information"]({bbox});',
                f'way["tourism"="information"]({bbox});',
                f'node["information"~"^(board|map|trail_board)$"]({bbox});',
                f'way["information"~"^(board|map|trail_board)$"]({bbox});',
                f'node["leisure"="firepit"]({bbox});',
                f'way["leisure"="firepit"]({bbox});',
                f'node["amenity"="bbq"]({bbox});',
                f'way["amenity"="bbq"]({bbox});',
            ]
        )
    if include_lamps:
        parts.append(f'node["highway"="street_lamp"]({bbox});')
    # Budovy vždy (osm/budovy.geojson) – ne do auto OOM.
    parts.extend(
        [
            f'way["building"]({bbox});',
            f'relation["type"="multipolygon"]["building"]({bbox});',
        ]
    )
    # Ploty, zdi, živé ploty vždy (Petr 2026-11-02) – bez volby, v každém presetu.
    parts.extend(
        [
            f'way["barrier"~"^(fence|wall|hedge|retaining_wall)$"]({bbox});',
            # Aleje (stromořadí) – kreslí je až ``tree_rows`` (body 418 podle CHM), Petr 2026-11-08.
            f'way["natural"="tree_row"]({bbox});',
            # Areály (recreation_ground…) – plot po vnějším obrysu, ne výplň.
            f'way["landuse"~"^({"|".join(sorted(_FENCED_COMPOUND_LANDUSE))})$"]({bbox});',
            f'relation["type"="multipolygon"]["landuse"~"^({"|".join(sorted(_FENCED_COMPOUND_LANDUSE))})$"]({bbox});',
        ]
    )
    if osm_priority:
        # Další objekty OSM (jedna volba s lavičkami a lampami): brány, přístřešky, pomníky, fitness…
        parts.extend(
            [
                f'node["barrier"~"^(gate|bollard|stile|cycle_barrier|block|lift_gate)$"]({bbox});',
                f'way["barrier"~"^(gate|bollard|stile|cycle_barrier|block|lift_gate)$"]({bbox});',
                f'node["historic"~"^(memorial|monument|wayside_cross|wayside_shrine)$"]({bbox});',
                f'way["historic"~"^(memorial|monument|wayside_cross|wayside_shrine)$"]({bbox});',
                f'node["man_made"="cross"]({bbox});',
                # Socha / plastika jako bod (ne malba, instalace ani plastika na fasádě s building=*).
                f'node["tourism"="artwork"]["artwork_type"~"^({"|".join(sorted(_ARTWORK_MEMORIAL_TYPES))})$"]({bbox});',
                f'node["amenity"="shelter"]({bbox});',
                f'way["amenity"="shelter"]({bbox});',
                f'node["man_made"="canopy"]({bbox});',
                f'way["man_made"="canopy"]({bbox});',
                f'node["leisure"="fitness_station"]({bbox});',
                f'way["leisure"="fitness_station"]({bbox});',
                f'node["natural"="tree"]["denotation"~"^(landmark|natural_monument)$"]({bbox});',
            ]
        )
    return (
        f"[out:json][timeout:{OVERPASS_QL_TIMEOUT_S}];"
        f"("
        + "".join(parts)
        + ");"
        "out geom;"
    )


def _abroad_zabaged_substitute_ql(bbox: str) -> list[str]:
    """Části dotazu Overpass s OSM náhradami za vrstvy ZABAGED (jen mimo Česko)."""
    olive = "|".join(sorted(OSM_OLIVE_LANDUSE_ABROAD))
    towers = "|".join(sorted(OSM_TOWERS_ABROAD))
    lifts = "|".join(sorted(OSM_AERIALWAYS_ABROAD))
    return [
        f'way["landuse"~"^({olive})$"]({bbox});',
        f'relation["type"="multipolygon"]["landuse"~"^({olive})$"]({bbox});',
        f'way["amenity"="grave_yard"]({bbox});',
        f'relation["type"="multipolygon"]["amenity"="grave_yard"]({bbox});',
        f'node["man_made"~"^({towers})$"]({bbox});',
        f'way["man_made"~"^({towers})$"]({bbox});',
        f'way["aerialway"~"^({lifts})$"]({bbox});',
        f'way["barrier"="city_wall"]({bbox});',
        f'node["natural"="stone"]({bbox});',
        f'way["natural"="stone"]({bbox});',
        f'node["historic"~"^(memorial|monument|wayside_cross|wayside_shrine)$"]({bbox});',
        f'way["historic"~"^(memorial|monument|wayside_cross|wayside_shrine)$"]({bbox});',
        f'node["man_made"="cross"]({bbox});',
        f'node["natural"="tree"]["denotation"~"^(landmark|natural_monument)$"]({bbox});',
        f'way["historic"="ruins"]({bbox});',
        f'relation["type"="multipolygon"]["historic"="ruins"]({bbox});',
    ]


def _abroad_substitute_kind(tags: dict, *, is_node: bool) -> tuple[str, str] | None:
    """OSM náhrada za vrstvu ZABAGED mimo Česko (hřbitov, kolonie, věž, lanovka, hradba, balvan, zřícenina), jinak None."""
    landuse = (tags.get("landuse") or "").lower()
    man_made = (tags.get("man_made") or "").lower()
    building = _is_osm_building(tags)
    if not is_node and _is_osm_ruin(tags, building=building):
        return "ruin", "523"  # RozvalinaZricenina: les 523, MTBO 530, sprint 521 (``feature_oom_code``)
    if (landuse in OSM_OLIVE_LANDUSE_ABROAD or (tags.get("amenity") or "").lower() == "grave_yard") and not is_node:
        return None if building else ("garden", "520")
    if man_made in OSM_TOWERS_ABROAD and not (building and not is_node):
        if (tags.get("tower:type") or "").lower() in _TOWER_SKIP_TYPES:
            return None
        if (tags.get("location") or "").lower() in {"roof", "rooftop", "indoor"}:
            return None
        height = _height_m(tags.get("height"))
        if height is not None and height < TOWER_MIN_HEIGHT_M:
            return None
        return "water_tower", "524"
    if (tags.get("aerialway") or "").lower() in OSM_AERIALWAYS_ABROAD and not is_node:
        return "aerialway", "510"
    if (tags.get("barrier") or "").lower() == "city_wall" and not is_node:
        return "wall", "513.2"
    if (tags.get("natural") or "").lower() == "stone":
        return "boulder", "204"
    return None


def _is_osm_ruin(tags: dict, *, building: bool) -> bool:
    """Zřícenina jako plocha: ``building=ruins``, budova s ``ruins=yes`` nebo ``historic=ruins``."""
    if (tags.get("historic") or "").lower() == "ruins":
        return True
    if (tags.get("building") or "").lower() == "ruins":
        return True
    return building and (tags.get("ruins") or "").lower() in {"yes", "true", "1"}


def _height_m(raw) -> float | None:
    """Výška z tagu ``height`` v metrech (``12``, ``12 m``, ``12.5``), jinak None."""
    text = str(raw or "").strip().lower().removesuffix("m").strip().replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


_INFO_BOARD_VALUES = frozenset({"board", "map", "trail_board"})
# Pamětní deska na zdi, kámen v dlažbě (stolperstein) – nejsou to samostatné objekty v terénu, 526 se nekreslí.
_MEMORIAL_SKIP_TYPES = frozenset({"plaque", "blue_plaque", "stolperstein"})
# tourism=artwork, které je v terénu výrazný objekt jako pomník (526).
_ARTWORK_MEMORIAL_TYPES = frozenset({"statue", "sculpture", "bust", "stone"})
# Povrch / výplň uvnitř leisure=playground – ne samostatný křížek.
_PLAYGROUND_SURFACE = frozenset({"sandpit", "no"})
_BARRIER_LINES = frozenset({"fence", "wall", "hedge", "retaining_wall"})
_BARRIER_POINTS = frozenset(
    {"gate", "bollard", "stile", "cycle_barrier", "block", "lift_gate"}
)
# Sprint nekreslí brány a sloupky (křížek 531 jen u zábran, přelezů a závor pro kola).
_SPRINT_SKIP_BARRIERS = frozenset({"gate", "wicket_gate", "lift_gate", "bollard"})


def sprint_skips_barrier_point(preset_id: str, kind: str, props: dict) -> bool:
    """True, pokud se bod brány / sloupku ve sprintu nekreslí (starší data bez tagu ``barrier`` se kreslí)."""
    return (
        preset_id.startswith("sprint")
        and kind == "barrier_point"
        and str(props.get("barrier") or "").lower() in _SPRINT_SKIP_BARRIERS
    )
# Volitelné skupiny (rozšířená nastavení).
_BENCH_KINDS = frozenset({"bench", "info_board", "guidepost", "picnic_table", "firepit"})
# Základní sada objektů OSM, ve sprintu výchozí (``objects_basic_only``; Petr 2026-11-06): lavičky, stoly, rozcestníky,
# pomníky / kříže / sochy, památné stromy, od 3.23.0 i herní prvky, přístřešky a střechy (522), fitness, ohniště
# a zábrany (sprint z ``barrier_point`` kreslí jen bloky, přelezy a zábrany pro kola). Jen s volbou „vše“ zůstávají
# lampy a informační tabule – lamp je v ulicích stovky (Barrandov 53 / km²), tabule bývají drobné a na plotech.
OSM_BASIC_OBJECT_KINDS = frozenset(
    {
        "bench",
        "picnic_table",
        "guidepost",
        "memorial",
        "landmark_tree",
        "playground_equipment",
        "shelter",
        "fitness",
        "firepit",
        "barrier_point",
    }
)
_LAMP_KINDS = frozenset({"lamp"})
_PLAYGROUND_EQUIPMENT_KINDS = frozenset({"playground_equipment"})
# Plochy z OSM_PAVED_AREA_LEISURE / pěší zóna / parkoviště / nástupiště → kind … (501).
_PAVED_AREA_KINDS = frozenset(
    {"playground", "pitch", "pedestrian_area", "parking", "platform", "paved_dtm"}
)  # ``paved_dtm``: plochy z DTM v síti zpevněných ploch (``paved_surface.DTM_PAVED_KIND``)
# OSM zpevněná plocha, která je jen sliver (plocha < ``SLIVER_MIN_AREA_M2`` nebo užší než ``SLIVER_MIN_WIDTH_M``,
# např. nástupiště nakreslené téměř do přímky), se nekreslí.
SLIVER_MIN_AREA_M2 = 3.0
SLIVER_MIN_WIDTH_M = 0.8


def is_sliver_polygon(coords_rings: list) -> bool:
    """Je polygon (první prstenec ``[[x, y], …]``) zdegenerovaný: plocha nebo šířka pod limitem?"""
    try:
        from shapely.geometry import Polygon

        g = Polygon(coords_rings[0], coords_rings[1:])
        g = g if g.is_valid else g.buffer(0)
    except (ValueError, IndexError):
        return False
    if g.is_empty or g.geom_type != "Polygon":
        return g.is_empty
    if g.area < SLIVER_MIN_AREA_M2:
        return True
    pts = list(g.minimum_rotated_rectangle.exterior.coords)[:4]
    side_a = ((pts[1][0] - pts[0][0]) ** 2 + (pts[1][1] - pts[0][1]) ** 2) ** 0.5
    side_b = ((pts[2][0] - pts[1][0]) ** 2 + (pts[2][1] - pts[1][1]) ** 2) ** 0.5
    return min(side_a, side_b) < SLIVER_MIN_WIDTH_M


def _pedestrian_corridor_polygon(coords_a: list, coords_b: list):
    """Polygon mezi dvěma souběžnými čarami (shapely), nebo None."""
    from shapely.geometry import LineString, Point, Polygon

    if len(coords_a) < 2 or len(coords_b) < 2:
        return None
    a, b = LineString(coords_a), LineString(coords_b)
    if a.length < PEDESTRIAN_CORRIDOR_MIN_LEN_M or b.length < PEDESTRIAN_CORRIDOR_MIN_LEN_M:
        return None
    # Stejný směr: začátek B blíž k začátku A než ke konci A.
    if Point(b.coords[0]).distance(Point(a.coords[0])) > Point(b.coords[0]).distance(Point(a.coords[-1])):
        b = LineString(list(b.coords)[::-1])
    gap = a.distance(b)
    if gap <= 0 or gap > PEDESTRIAN_CORRIDOR_MAX_GAP_M:
        return None
    # Překryv podél delší čáry: společná projekce.
    overlap = min(a.length, b.length)
    if overlap < PEDESTRIAN_CORRIDOR_MIN_OVERLAP_M:
        return None
    ring = list(a.coords) + list(b.coords)[::-1] + [a.coords[0]]
    try:
        poly = Polygon(ring)
        poly = poly if poly.is_valid else poly.buffer(0)
    except (ValueError, TypeError):
        return None
    if poly.is_empty or poly.geom_type not in {"Polygon", "MultiPolygon"}:
        return None
    if poly.area < gap * PEDESTRIAN_CORRIDOR_MIN_OVERLAP_M * 0.5:
        return None
    # Koridor je úzký pruh: plocha nad šířka × délka (se zdvojnásobením rozevření) = zkroucený prstenec.
    if poly.area > 2.0 * PEDESTRIAN_CORRIDOR_MAX_GAP_M * max(a.length, b.length):
        return None
    # Průměrná šířka (plocha / délka kratší čáry) nad limit = čáry se rozbíhají, ne souběžná osa jedné zóny.
    if poly.area > PEDESTRIAN_CORRIDOR_MAX_GAP_M * min(a.length, b.length):
        return None
    return poly


def _corridor_axis(coords_a: list, coords_b: list, step_m: float = 2.0) -> list[tuple[float, float]]:
    """Osa mezi dvěma souběžnými čarami po celé délce delší čáry.

    Body delší čáry (po ``step_m`` m) se posunou o půl vzdálenosti ke kratší; za koncem kratší čáry se drží
    posun z nejbližšího bodu, kde kratší čára ještě byla (osa tak nekončí s kratší čárou).
    """
    from shapely.geometry import LineString

    a, b = LineString(coords_a), LineString(coords_b)
    if b.length > a.length:
        a, b = b, a
    n = max(2, int(a.length / step_m) + 1)
    pts = []
    shifts: list[tuple[float, float] | None] = []
    for k in range(n):
        p = a.interpolate(a.length * k / (n - 1))
        t = b.project(p)
        q = b.interpolate(t)
        pts.append((p.x, p.y))
        shifts.append(None if t <= 1e-6 or t >= b.length - 1e-6 else ((q.x - p.x) / 2.0, (q.y - p.y) / 2.0))
    known = [i for i, sh in enumerate(shifts) if sh is not None]
    if not known:
        return []
    out = []
    for i, (x, y) in enumerate(pts):
        sh = shifts[i] if shifts[i] is not None else shifts[min(known, key=lambda j: abs(j - i))]
        out.append((x + sh[0], y + sh[1]))
    return [(float(x), float(y)) for x, y in LineString(out).simplify(0.2).coords]


def corridor_axis_features(axes: list[dict], preset_id: str, scale: int) -> list[dict]:
    """Les / MTBO: místo osy koridoru obě původní čáry, jsou-li v mapě čitelně od sebe.

    Čitelně = medián vzdálenosti čar ≥ půlky kreseb obou čar + ``LINE_MIN_GAP_MM`` (Trnkovo nám. way/1033591396
    × way/1033591397 7,2 m od sebe: v lese 1:10000 dvě čáry). Jinak osa (čáry by v mapě splynuly). Starší joby
    bez ``lines`` kreslí osu.
    """
    from shapely.geometry import LineString

    out: list[dict] = []
    for ax in axes:
        lines = (ax.get("properties") or {}).get("lines") or []
        pair = [
            (LineString(ln["coordinates"]), str(ln.get("highway") or "pedestrian"))
            for ln in lines
            if len(ln.get("coordinates") or []) >= 2
        ]
        if len(pair) == 2:
            (a, hw_a), (b, hw_b) = sorted(pair, key=lambda it: it[0].length)
            n = max(2, int(a.length / 2.0) + 1)
            dists = sorted(b.distance(a.interpolate(a.length * k / (n - 1))) for k in range(n))
            need = (
                drawn_symbol_width_m(hw_a, preset_id, scale) / 2.0
                + drawn_symbol_width_m(hw_b, preset_id, scale) / 2.0
                + mm_to_ground_m(LINE_MIN_GAP_MM, scale)
            )
            if dists[len(dists) // 2] >= need:
                for ln in lines:
                    out.append(
                        {
                            "type": "Feature",
                            "properties": {"source": "osm", "highway": ln.get("highway") or "pedestrian"},
                            "geometry": {"type": "LineString", "coordinates": ln["coordinates"]},
                        }
                    )
                continue
        props = {k: v for k, v in (ax.get("properties") or {}).items() if k != "lines"}
        out.append({**ax, "properties": props})
    return out


def merge_parallel_pedestrian_to_areas(
    osm_items: list[tuple[list[tuple[float, float]], str]],
    *,
    paved_lines: list[list[tuple[float, float]]] | None = None,
    buildings: list | None = None,
    axes_out: list | None = None,
    pairs_out: list | None = None,
) -> tuple[list[tuple[list[tuple[float, float]], str]], list[list[list[tuple[float, float]]]]]:
    """Souběžné ``sidewalk``/``pedestrian`` linie → polygony pěší zóny; zbylé položky beze změny.

    Typicky dvě osy téhož koridoru (way/60592678 × way/60592718) se nahradí jednou plochou 501
    s okrajem místo čtyř překrytých čar.

    - Mosty a tunely se neslučují (lávka way/31191318 by zmizela v ploše náměstí).
    - ``paved_lines``: čáry se zpevněným povrchem (OSM ``surface``); je-li zadáno, obě linie koridoru musí
      ležet aspoň z ``PEDESTRIAN_CORRIDOR_PAVED_SHARE`` na nich (cesta je plochou jen při pevném povrchu).
    - ``buildings``: polygony budov; koridor, který z víc než ``PEDESTRIAN_CORRIDOR_MAX_BUILDING_SHARE``
      leží v budově, se zahodí (umělý mnohoúhelník kolem budovy).
    - ``axes_out``: doplní se osa každého koridoru ``(body, highway)`` – les / MTBO ji kreslí tam, kde je koridor
      užší než kresba silnice a plocha odpadne (``open_narrow_walk_areas``).
    - ``pairs_out``: ke každé ose v ``axes_out`` (stejné pořadí) obě původní čáry ``((body, highway), (body, highway))``
      – les / MTBO je kreslí místo osy, jsou-li v mapě čitelně od sebe (``corridor_axis_features``).
    """
    walk_idx = [
        i
        for i, (_pts, hw) in enumerate(osm_items)
        if path_draw_highway(hw) in {"sidewalk", "pedestrian"}
        and not is_bridge_highway(hw)
        and not is_tunnel_highway(hw)
        and len(_pts) >= 2
    ]
    paved_zone = None
    building_zone = None
    try:
        from shapely.geometry import LineString as _LSp
        from shapely.ops import unary_union as _uup

        if paved_lines is not None:
            _pl = [_LSp(c) for c in paved_lines if len(c) >= 2]
            paved_zone = _uup(_pl).buffer(0.5) if _pl else None
            if paved_zone is None:
                return osm_items, []
            walk_idx = [
                i
                for i in walk_idx
                if _LSp(osm_items[i][0]).intersection(paved_zone).length
                >= PEDESTRIAN_CORRIDOR_PAVED_SHARE * _LSp(osm_items[i][0]).length
            ]
        if buildings:
            building_zone = _uup(buildings)
    except ImportError:
        pass
    # Koridor nesmí vést přes silnici (dva chodníky na opačných stranách ulice by dal plochu přes vozovku).
    try:
        from shapely.geometry import LineString as _LS
        from shapely.ops import unary_union as _uu

        _road_lines = [
            _LS(pts) for pts, hw in osm_items if path_draw_highway(hw).startswith("road_") and len(pts) >= 2
        ]
        roads = _uu(_road_lines) if _road_lines else None
    except ImportError:
        roads = None
    if len(walk_idx) < 2:
        return osm_items, []
    used: set[int] = set()
    areas: list[list[list[tuple[float, float]]]] = []
    for ai, i in enumerate(walk_idx):
        if i in used:
            continue
        best_j = None
        best_poly = None
        for j in walk_idx[ai + 1 :]:
            if j in used:
                continue
            poly = _pedestrian_corridor_polygon(osm_items[i][0], osm_items[j][0])
            if poly is None:
                continue
            if roads is not None and poly.intersection(roads).length > PEDESTRIAN_CORRIDOR_MAX_ROAD_M:
                continue
            if (
                building_zone is not None
                and poly.intersection(building_zone).area > PEDESTRIAN_CORRIDOR_MAX_BUILDING_SHARE * poly.area
            ):
                continue
            if best_poly is None or poly.area > best_poly.area:
                best_poly, best_j = poly, j
        if best_j is None or best_poly is None:
            continue
        used.add(i)
        used.add(best_j)
        if axes_out is not None:
            axis = _corridor_axis(osm_items[i][0], osm_items[best_j][0])
            if axis:
                axes_out.append((axis, osm_items[i][1]))
                if pairs_out is not None:
                    pairs_out.append((osm_items[i], osm_items[best_j]))
        polys = [best_poly] if best_poly.geom_type == "Polygon" else list(best_poly.geoms)
        for poly in polys:
            if poly.geom_type != "Polygon" or poly.is_empty:
                continue
            exterior = [(float(x), float(y)) for x, y in poly.exterior.coords]
            holes = [[(float(x), float(y)) for x, y in r.coords] for r in poly.interiors]
            areas.append([exterior, *holes])
    if not used:
        return osm_items, []
    kept = [item for i, item in enumerate(osm_items) if i not in used]
    return kept, areas


def merge_adjacent_pedestrian_area_features(
    features: list[dict],
    *,
    gap_m: float = PEDESTRIAN_AREA_MERGE_GAP_M,
) -> list[dict]:
    """Sloučí sousední ``pedestrian_area`` (škvíra ≤ ``gap_m``) do souvislé zpevněné plochy s jedním okrajem."""
    try:
        from shapely.geometry import mapping, shape
        from shapely.ops import unary_union
    except ImportError:
        return features
    paved: list = []
    rest: list[dict] = []
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if (
            props.get("kind") != "pedestrian_area"
            or props.get("structure")
            or geom.get("type") not in ("Polygon", "MultiPolygon")
        ):
            rest.append(feat)
            continue
        try:
            g = shape(geom)
            paved.append(g if g.is_valid else g.buffer(0))
        except (ValueError, TypeError):
            rest.append(feat)
    if len(paved) < 2:
        return features
    merged = unary_union(paved)
    if gap_m > 0:
        merged = merged.buffer(gap_m / 2, join_style=2).buffer(-gap_m / 2, join_style=2)
    if merged.is_empty:
        return features
    out = list(rest)
    polys = [merged] if merged.geom_type == "Polygon" else [g for g in getattr(merged, "geoms", []) if g.geom_type == "Polygon"]
    for poly in polys:
        if poly.is_empty or poly.area < SLIVER_MIN_AREA_M2:
            continue
        gj = mapping(poly)
        out.append(
            {
                "type": "Feature",
                "properties": {"source": "osm", "kind": "pedestrian_area", "oom_code": "501"},
                "geometry": gj,
            }
        )
    return out


# OSM plochy s ořezem proti ZABAGED (priorita ZABAGED).
# farmland (412) se neořezává – zdroj je OSM, OrnaPuda se do OOM neimportuje.
_OSM_AREA_DEDUP_LAYERS: dict[str, frozenset[str]] = {
    "water_body": frozenset({"VodniPlocha"}),
    "parking": frozenset({"ParkovisteOdpocivka"}),
}
# Budovy z OSM do auto OOM i do osm/OSM_budovy.shp (ruční import).
_OSM_BUILDING_KINDS = frozenset({"building", "water_well_building"})

# Les a MTBO: budova menší než tolik mm² mapy (ISOM / ISMTBOM minimální velikost 0,5 × 0,5 mm) se kreslí bodovou značkou
# 521.3 „Budova (minimální velikost)“ v těžišti, ne plochou: kiosek 8 m² na okraji parkoviště dělal v okraji plochy zub
# a díru (Barrandov u Lidlu, Petr Retest 6 2026-10-28). Sprint beze změny. Totéž v ``paved_surface`` – generalizace sítě
# zpevněných ploch takové budovy nebere jako překážku.
BUILDING_MIN_AREA_MM2 = 0.25
BUILDING_MIN_SIZE_CODE = "521.3"
BUILDING_SMALL_KIND = "building_small"


def building_min_area_m2(preset_id: str, scale: int) -> float:
    """Plocha (m²), pod kterou se budova v lese a MTBO kreslí bodem 521.3; 0 = všechny plochou (sprint)."""
    if not preset_id or preset_id.startswith("sprint") or scale <= 0:
        return 0.0
    return BUILDING_MIN_AREA_MM2 * (scale / 1000.0) ** 2


def small_buildings_as_points(feats: list[dict], preset_id: str, scale: int) -> list[dict]:
    """Les a MTBO: budovy pod ``building_min_area_m2`` jako bodové prvky ``building_small`` (kód 521.3) v těžišti."""
    min_area = building_min_area_m2(preset_id, scale)
    if min_area <= 0:
        return feats
    from shapely.geometry import shape

    out: list[dict] = []
    for f in feats:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        if props.get("kind") in _OSM_BUILDING_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
            except (ValueError, TypeError):
                g = None
            if g is not None and not g.is_empty and g.area < min_area:
                c = g.representative_point()
                out.append(
                    {
                        **f,
                        "geometry": {"type": "Point", "coordinates": [float(c.x), float(c.y)]},
                        "properties": {**props, "kind": BUILDING_SMALL_KIND, "oom_code": BUILDING_MIN_SIZE_CODE},
                    }
                )
                continue
        out.append(f)
    return out
# Drobné objekty OSM (lavičky, rozcestníky, pomníky…; 3.19.0, Petr 2026-11-06): body téže značky blíž než
# ``OBJECT_MIN_GAP_MM`` mapy se nelepí – zůstane ten s vyšší prioritou (pomník, strom, rozcestník, stůl, lavička).
# Bod uvnitř budovy (dál než ``OBJECT_IN_BUILDING_M`` od obrysu: socha na nádvoří pod střechou, lavička v obchodním
# centru) se nekreslí. Krumlov centrum 2 km²: 359 laviček → ~215 (1:4000), Barrandov 135 → ~100.
OBJECT_MIN_GAP_MM = 2.5
OBJECT_IN_BUILDING_M = 0.5
_OBJECT_PRIORITY = ("memorial", "landmark_tree", "guidepost", "picnic_table", "bench")


def thin_object_points(feats: list[dict], scale: int, preset_id: str = "") -> list[dict]:
    """Volitelné bodové objekty OSM: bez bodů uvnitř budov a bez bodů téže značky blíž než ``OBJECT_MIN_GAP_MM``."""
    from shapely.geometry import Point, shape
    from shapely.strtree import STRtree

    # Brány a sloupky, které sprint nekreslí, nesmí vytlačit sousední body.
    feats = [
        f
        for f in feats
        if not sprint_skips_barrier_point(preset_id, str((f.get("properties") or {}).get("kind") or ""), f.get("properties") or {})
    ]
    pts_idx = [
        i
        for i, f in enumerate(feats)
        if (f.get("properties") or {}).get("kind") in _OPTIONAL_OBJECT_KINDS
        and (f.get("properties") or {}).get("kind") != "shelter"
        and (f.get("geometry") or {}).get("type") == "Point"
    ]
    if not pts_idx:
        return feats
    buildings = []
    for f in feats:
        geom = f.get("geometry") or {}
        if (f.get("properties") or {}).get("kind") in _OSM_BUILDING_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                g = shape(geom)
                g = g if g.is_valid else g.buffer(0)
            except (ValueError, TypeError):
                continue
            if not g.is_empty:
                inner = g.buffer(-OBJECT_IN_BUILDING_M)
                if not inner.is_empty:
                    buildings.append(inner)
    tree = STRtree(buildings) if buildings else None
    gap = OBJECT_MIN_GAP_MM * max(int(scale), 1) / 1000.0
    rank = {k: i for i, k in enumerate(_OBJECT_PRIORITY)}
    order = sorted(
        pts_idx,
        key=lambda i: (rank.get(str(feats[i]["properties"].get("kind")), len(rank)), i),
    )
    drop: set[int] = set()
    kept: dict[tuple, list[tuple[float, float]]] = defaultdict(list)  # (značka, buňka) → body
    for i in order:
        props = feats[i]["properties"]
        x, y = (float(c) for c in feats[i]["geometry"]["coordinates"][:2])
        if tree is not None:
            p = Point(x, y)
            if any(buildings[j].contains(p) for j in tree.query(p)):
                drop.add(i)
                continue
        code = str(props.get("oom_code") or props.get("kind"))
        cx, cy = int(math.floor(x / gap)), int(math.floor(y / gap))
        near = any(
            math.hypot(x - qx, y - qy) < gap
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for qx, qy in kept.get((code, cx + dx, cy + dy), ())
        )
        if near:
            drop.add(i)
            continue
        kept[(code, cx, cy)].append((x, y))
    return [f for i, f in enumerate(feats) if i not in drop]


# OSM skály / srázy: jen užitečný podklad (osm/*.shp), ne do auto .omap.
# Ve výstupu zůstávají jen LiDAR/DEM skály (206) z cliffs_rock.dxf.
# way/553090030 bare_rock; way/373494169 cliff; way/746567272 bare_rock.
_OSM_ROCK_UNDERLAY_KINDS = frozenset({"cliff", "bare_rock", "rock_area", "scree"})
# residential = jen subject pro residual_paved (ne do auto OOM jako plocha).
_CLOSED_AREA_KINDS = frozenset(
    {
        "wetland",
        "wetland_indistinct",  # zamokřená půda z Maastotietokanta (jen Finsko, ``mtk_fi``)
        "sand",  # pláž, písek, bahno a přílivová zóna (jen mimo Česko)
        "orchard",  # sad (jen mimo Česko)
        "vineyard",  # vinice (jen mimo Česko)
        "water_body",
        "fountain",
        "farmland",
        "residential",
        "garden",
        "building",
        "water_well_building",
        "ruin",
        "bare_rock",
        "rock_area",
        "scree",
    }
) | _PAVED_AREA_KINDS
# Jen se zapnutými dalšími objekty OSM (``kp_osm_objects``); ploty, zdi a živé ploty vždy.
_PRIORITY_KINDS = frozenset(
    {
        "barrier_point",
        "memorial",
        "shelter",
        "fitness",
        "landmark_tree",
    }
)
# Všechny volitelné objekty OSM (mimo ně se kreslí vždy).
_OPTIONAL_OBJECT_KINDS = _BENCH_KINDS | _LAMP_KINDS | _PLAYGROUND_EQUIPMENT_KINDS | _PRIORITY_KINDS
_POINT_FEATURE_KINDS = frozenset(
    {
        "bench",
        "info_board",
        "guidepost",
        "cave_entrance",
        "water_well",
        "spring",
        "lamp",
        "picnic_table",
        "firepit",
        "playground_equipment",
        "barrier_point",
        "memorial",
        "shelter",
        "fitness",
        "landmark_tree",
        "hunting_stand",
        "water_tower",
        "boulder",
    }
)
_LINE_FEATURE_KINDS = frozenset(
    {"fence", "wall", "hedge", "power_line", "power_line_major", "cliff", "cliff_mtk", "tree_row", "waterway",
     "rail_line", "tram_line", "aerialway"}
)
# Vodní toky OSM (jen mimo Česko, tam kreslí toky ZABAGED): kreslí se 306 jako ZABAGED VodniTok, úsek v propustku /
# tunelu ne, a uvnitř vodní plochy (řeka s obrysem) se tok ořízne (``clip_waterways_by_water``).
OSM_WATERWAY_LINES = frozenset({"river", "stream", "canal", "ditch", "drain"})
OSM_WATERWAY_CODE = "306"
# Koleje OSM (jen mimo Česko, tam kreslí železnici a tramvaj ZABAGED): druh → kind; symbol jako ZABAGED
# (``feature_oom_code``: sprint 509.1 / 509.2, les 509, MTBO 515). Úsek v tunelu, metro, zrušené a rozestavěné ne.
OSM_RAIL_LINE_KINDS: dict[str, str] = {
    "rail": "rail_line",
    "narrow_gauge": "rail_line",
    "tram": "tram_line",
    "light_rail": "tram_line",
}
# Kolejiště nádraží a vlečky (desítky souběžných kolejí, nečitelné 509): kreslí se jen průběžné tratě.
OSM_RAIL_SKIP_SERVICE = frozenset({"yard", "siding"})
# Klíče, se kterými prvek není čistý vodní tok (klíče dotazu Overpass v Česku + plocha vody a relace).
_WATERWAY_EXCLUDE_KEYS = frozenset({
    "amenity", "area:highway", "barrier", "building", "highway", "historic", "information", "landuse", "leisure",
    "man_made", "natural", "playground", "power", "public_transport", "railway", "tourism", "type", "water",
})
# Mimo Česko OSM náhrady za vrstvy ZABAGED (audit zdrojů 2026-11-15); v Česku je kreslí ZABAGED a dotaz zůstává beze změny.
# Hřbitov (ZABAGED Hrbitov) a zahrádkářská kolonie (OvocnySadZahrada) → oliva jako zahrada.
OSM_OLIVE_LANDUSE_ABROAD = frozenset({"cemetery", "allotments"})
# Věž, stožár, komín (ZABAGED VezovitaStavba) → bod 524 / MTBO 535 jako vodojem; ne zvonice ani osvětlovací stožár.
OSM_TOWERS_ABROAD = frozenset({"tower", "mast", "chimney", "communications_tower"})
_TOWER_SKIP_TYPES = frozenset({"bell_tower", "minaret", "lighting", "siren", "clock"})
TOWER_MIN_HEIGHT_M = 10.0  # s udanou výškou pod 10 m není nápadná
# Lanovka, sedačka, vlek (ZABAGED LanovaDrahaLyzarskyVlek) → čára 510 / MTBO 516 jako ZABAGED.
OSM_AERIALWAYS_ABROAD = frozenset(
    {"cable_car", "gondola", "mixed_lift", "chair_lift", "drag_lift", "t-bar", "j-bar", "platter", "rope_tow"}
)
# Kříže, pomníky a památné stromy kreslí ZABAGED v Česku v každém presetu; mimo Česko je OSM kreslí vždy (i les a MTBO).
OSM_ZABAGED_POINT_KINDS_ABROAD = frozenset({"memorial", "landmark_tree"})
# Sloupy/stožáry OSM → DashPoint na vedení (MapCoord flag 32).
POWER_SUPPORT_MATCH_M = 1.5
# ISOM 511 = velké stožárové vedení; 110 kV distribuční (ČEZ) = 510.
POWER_MAJOR_VOLTAGE_V = 220_000
ZABAGED_OMIT_WHEN_OSM_POWER = frozenset({"ElektrickeVedeni"})


def _is_boardwalk(tags: dict) -> bool:
    return (
        (tags.get("footway") or "").lower() == "boardwalk"
        or (tags.get("man_made") or "").lower() == "boardwalk"
        or (tags.get("bridge") or "").lower() == "boardwalk"
    )


def _is_osm_bridge(tags: dict) -> bool:
    """OSM bridge=* (ne boardwalk) – i krátké lávky chceme v mapě."""
    if _is_boardwalk(tags):
        return False
    bridge = (tags.get("bridge") or "").lower()
    return bool(bridge) and bridge not in {"no", "false", "0"}


def _osm_layer(tags: dict) -> int | None:
    """Číslo ``layer=*`` (při ``-1;0`` apod. nejnižší hodnota); None bez/neplatné."""
    raw = str(tags.get("layer") or "").strip()
    if not raw:
        return None
    vals: list[int] = []
    for part in raw.replace(",", ";").split(";"):
        try:
            vals.append(int(part.strip()))
        except ValueError:
            continue
    return min(vals) if vals else None


def _is_osm_tunnel(tags: dict) -> bool:
    """Tunel / podchod / průchod domem nebo cesta na nižší úrovni (layer < 0).

    Most má přednost (``bridge`` + záporná vrstva je chyba v datech). ``culvert``
    je propustek vodního toku, ne průchod pro lidi.
    """
    if _is_osm_bridge(tags):
        return False
    tunnel = (tags.get("tunnel") or "").lower()
    if tunnel in {"yes", "building_passage"}:
        return True
    layer = _osm_layer(tags)
    return layer is not None and layer < 0


def _is_track_cutting(tags: dict) -> bool:
    """Polní / lesní cesta jen s ``layer`` < 0 (bez ``tunnel`` / ``covered``) vede v zářezu, ne v tunelu (way/530615139)."""
    if (tags.get("highway") or "").lower() != "track":
        return False
    if (tags.get("tunnel") or "").lower() not in {"", "no"}:
        return False
    return (tags.get("covered") or "").lower() in {"", "no"}


def paved_area_structure(tags: dict) -> str | None:
    """Zpevněná plocha na mostě / nad terénem (``bridge``) nebo v tunelu / pod terénem (``tunnel``), jinak None."""
    if _is_osm_bridge(tags) or (tags.get("man_made") or "").lower() == "bridge":
        return "bridge"
    if _is_osm_tunnel(tags):
        return "tunnel"
    layer = _osm_layer(tags)
    if layer is not None and layer > 0:
        return "bridge"
    return None


def path_min_length_m(highway: str) -> float:
    """Min. délka střednice před zahozením (krátké lávky/schody/spojky)."""
    hw = (highway or "path").lower()
    if is_bridge_highway(hw) or hw in {"steps", "sidewalk"}:
        return MIN_LENGTH_SHORT_M
    draw = path_draw_highway(hw)
    if draw in {"footway", "path", "cycleway", "cycleway_paved", "bridleway", "pedestrian"}:
        return MIN_LENGTH_FOOT_M
    return MIN_LENGTH_M


def _is_osm_building(tags: dict) -> bool:
    building = (tags.get("building") or "").lower()
    return bool(building) and building not in {"no", "false", "0"}


# Zpevněný povrch – ve sprintu kreslíme jako chodník (501.10), ne jako 507.
_PAVED_SURFACES = frozenset(
    {
        "asphalt",
        "paved",
        "concrete",
        "paving_stones",
        "sett",
        "cobblestone",
        "concrete:plates",
        "concrete:lanes",
        "chipseal",
    }
)
# Cyklostezka se „sjízdným“ povrchem → široká zpevněná (501.13), ne 506.
_PAVED_CYCLEWAY_SMOOTHNESS = frozenset(
    {"excellent", "good", "intermediate", "very_good"}
)


# Nezpevněný povrch (surface=*): hřiště je 401, parkoviště se nekreslí (ISOM 501 = tvrdý povrch).
_OPEN_SURFACES = frozenset(
    {"grass", "ground", "dirt", "earth", "mud", "sand", "clay", "gravel", "fine_gravel", "unpaved", "artificial_turf", "woodchips"}
)
# parking=* bez building=*: plocha 501 by byla střecha / podzemí.
_COVERED_PARKING = frozenset({"underground", "multi-storey", "rooftop", "carports", "garage_boxes"})


def _is_open_surface(tags: dict) -> bool:
    surface = (tags.get("surface") or "").lower()
    return bool(surface) and all(part.strip() in _OPEN_SURFACES for part in surface.split(";") if part.strip())


def _is_paved_surface(tags: dict) -> bool:
    surface = (tags.get("surface") or "").lower()
    if not surface:
        return False
    if surface in _PAVED_SURFACES:
        return True
    # „asphalt;paving_stones“ apod.
    return any(part.strip() in _PAVED_SURFACES for part in surface.split(";"))


_BIKE_ALLOWED = frozenset({"yes", "designated", "permissive"})
# Cesty (po refine), na kterých se může jezdit na kole, ale nekreslí se jako cyklostezka:
# chodník / pěšina / pěší zóna se sdíleným provozem (bicycle=yes|designated|permissive).
BIKE_SHARED_BASES = frozenset({"sidewalk", "footway", "path", "pedestrian"})


def is_bike_allowed(tags: dict) -> bool:
    """Značí OSM tag, že po cestě smějí jet cyklisté (``bicycle`` = yes / designated / permissive)?"""
    return (tags.get("bicycle") or "").strip().lower() in _BIKE_ALLOWED


def _is_paved_cycleway(tags: dict) -> bool:
    """highway=cycleway se zpevněným surface / dobrou smoothness (např. way/81797165)."""
    if _is_paved_surface(tags):
        return True
    sm = (tags.get("smoothness") or "").lower()
    return sm in _PAVED_CYCLEWAY_SMOOTHNESS


def sprint_line_highway(
    tags: dict, highway: str, *, all_footways_as_sidewalk: bool = False
) -> str:
    """Sidewalk / zpevněný footway / pěší zóna / zpevněná cyklostezka → vnitřní druh.

    ``all_footways_as_sidewalk``: všechny ``highway=footway`` jako chodník
    (sprint 501.10; les/MTBO zůstává linie pěšiny 506/834), i bez surface /
    footway=sidewalk. Dřevěný chodník (boardwalk) zůstává pěšinou.
    Zpevněná ``cycleway`` → ``cycleway_paved`` (sprint 501.13).
    """
    hw = (highway or "").lower()
    footway = (tags.get("footway") or "").lower()
    if footway == "boardwalk" or _is_boardwalk(tags):
        return hw or "path"
    if footway == "sidewalk" or (
        hw == "footway" and (_is_paved_surface(tags) or all_footways_as_sidewalk)
    ):
        return "sidewalk"
    # highway=pedestrian (i liniová pěší zóna) – typicky zpevněná; surface=paving_stones apod.
    if hw == "pedestrian":
        return "sidewalk"
    if hw == "cycleway" and _is_paved_cycleway(tags):
        return "cycleway_paved"
    return hw or "path"


def _lanes_total(tags: dict) -> int | None:
    """Počet jízdních pruhů (lanes, nebo forward+backward)."""
    raw = (tags.get("lanes") or "").strip()
    if raw:
        try:
            n = int(float(raw.replace(",", ".")))
            if n > 0:
                return n
        except ValueError:
            pass
    fwd = (tags.get("lanes:forward") or "").strip()
    back = (tags.get("lanes:backward") or "").strip()
    if not fwd and not back:
        return None
    total = 0
    for part in (fwd, back):
        if not part:
            continue
        try:
            total += int(float(part.replace(",", ".")))
        except ValueError:
            return None
    return total if total > 0 else None


def road_width_rank(tags: dict, highway: str) -> int:
    """Rank 0–3 → sprint footprint 1.4/2/3/4 m (heavy).

    Base z OSM highway; +1 při lanes≥2, jinak +1 u zpevněného surface
    nebo u místní typické silnice i bez surface (unclassified/residential).
    """
    hw = path_draw_highway(highway).lower()
    if hw in ROAD_DRAW_HIGHWAYS:
        try:
            return max(0, min(3, int(hw.split("_", 1)[1]) - 1))
        except ValueError:
            return 1
    base = _ROAD_BASE_RANK.get(hw, 1)
    lanes = _lanes_total(tags)
    if lanes is not None and lanes >= 2:
        base += 1
    elif _is_paved_surface(tags) and hw in _PAVED_ROAD_BUMP:
        base += 1
    elif hw in _LOCAL_EXPECTED_PAVED_BUMP:
        # way/46779630 unclassified bez surface → road_3 → les 502 (ne 503).
        base += 1
    return max(0, min(3, base))


def is_expected_paved_road_highway(highway: str) -> bool:
    """Typická silnice (residential/unclassified/tertiary/…) → zpevněná i bez surface.

    Ne service (jen s asphalt/paved), ne track/footway/sidewalk.
    """
    return path_draw_highway(highway).lower() in _EXPECTED_PAVED_ROAD_HIGHWAYS


def refine_track_highway(tags: dict) -> str:
    """tracktype / surface → road_* (zpevněný) | track_fast | track | track_slow.

    Zpevněný surface (asphalt, concrete, paving_stones, …) má přednost před
    tracktype: kreslí se jako silnice (les 503), ne vozová 504. way/46779621.
    """
    if _is_paved_surface(tags):
        lanes = _lanes_total(tags)
        if lanes is not None and lanes >= 2:
            return "road_3"
        return "road_2"
    tt = (tags.get("tracktype") or "").lower()
    if tt == "grade1":
        return "track_fast"
    if tt in {"grade4", "grade5"}:
        return "track_slow"
    # grade2/3 i netagované → stejné chování jako dřívější „track“.
    return "track"


def is_major_path_tags(tags: dict) -> bool:
    """Výrazná pěšina: pevný nezpevněný povrch nebo trail_visibility=excellent (ne asfalt)."""
    if _is_paved_surface(tags):
        return False
    surface = (tags.get("surface") or "").lower()
    visibility = (tags.get("trail_visibility") or "").lower()
    return surface in PATH_MAJOR_SURFACES or visibility == "excellent"


def refine_path_highway(tags: dict, highway: str) -> str:
    """Silnice → road_1..road_4; track → road_*/track_*; výrazná pěšina → path_major; jinak beze změny."""
    hw = (highway or "path").lower() or "path"
    draw = path_draw_highway(hw)
    if draw in OSM_ROAD_HIGHWAYS:
        rank = road_width_rank(tags, draw)
        return f"road_{rank + 1}"
    if draw == "track":
        return refine_track_highway(tags)
    if hw in PATH_MAJOR_BASES and is_major_path_tags(tags):
        return PATH_MAJOR_HIGHWAY
    return hw


def keep_highway_in_mixed(highway: str) -> bool:
    """Mixed: pěšiny/track_* + silnice po refine (road_2..4), ne sidewalk blowup.

    Asfaltový track / service+asphalt / unclassified i bez surface končí jako
    ``road_*`` — dřív vypadly z mixed (jen OSM_HIGHWAYS), zůstala ZABAGED Cesta.
    ``track_fast``/``track_slow`` taky vznikají refine a musí zůstat.
    ``road_1`` (typicky service bez surface) necháváme ZABAGED.
    """
    if is_bridge_highway(highway):
        return True
    draw = path_draw_highway(highway)
    if draw in TRACK_DRAW_HIGHWAYS or draw in _MIXED_ROAD_DRAW_HIGHWAYS:
        return True
    mixed = osm_highway_set(PATH_SOURCE_MIXED) | frozenset(
        {"sidewalk", "cycleway_paved"}
    )
    return draw in mixed


def _is_pedestrian_area_tags(tags: dict) -> bool:
    """Pěší zóna / náměstí jako plocha (highway=pedestrian + area nebo multipolygon)."""
    if (tags.get("highway") or "").lower() != "pedestrian":
        return False
    area = (tags.get("area") or "").lower()
    if area in {"yes", "true", "1"}:
        return True
    return (tags.get("type") or "").lower() == "multipolygon"


# highway=* + area=yes (náměstí, dvůr, točna – např. way/532655852 service + area) → zpevněná plocha.
# Silnice a chodník jsou zpevněné i bez surface, pěšina / cyklostezka / polní cesta jen se zpevněným surface.
_HIGHWAY_AREA_PAVED = OSM_ROAD_HIGHWAYS | {"footway"}
_HIGHWAY_AREA_IF_SURFACE = frozenset({"path", "cycleway", "bridleway", "track"})


def _is_highway_area_paved_tags(tags: dict) -> bool:
    """Plocha silnice / chodníku (highway=service|residential|footway|… + area=yes nebo multipolygon)."""
    hw = (tags.get("highway") or "").lower()
    if hw not in _HIGHWAY_AREA_PAVED and hw not in _HIGHWAY_AREA_IF_SURFACE:
        return False
    area = (tags.get("area") or "").lower()
    if area not in {"yes", "true", "1"} and (tags.get("type") or "").lower() != "multipolygon":
        return False
    if _is_paved_surface(tags):
        return True
    # Nezpevněný surface (gravel, grass …) → ne 501; bez surface jen silnice a chodník.
    return hw in _HIGHWAY_AREA_PAVED and not (tags.get("surface") or "").strip()


def _is_area_highway_paved_tags(tags: dict) -> bool:
    """area:highway=footway|… – plocha chodníku; zpevněný surface, nebo typicky chodník/pěší."""
    ah = (tags.get("area:highway") or "").lower()
    if ah in _AREA_HIGHWAY_SERVICE:
        # Jako highway=service + area=yes: bez surface zpevněná, nezpevněný surface ne.
        return _is_paved_surface(tags) or not (tags.get("surface") or "").strip()
    if ah not in _AREA_HIGHWAY_WALK:
        return False
    if _is_paved_surface(tags):
        return True
    # Chodník / pěší zóna je skoro vždy zpevněná i bez surface=*.
    return ah in {"footway", "pedestrian"}


def _is_platform_area_tags(tags: dict) -> bool:
    """Tram/vlak/bus nástupiště jako zpevněná plocha (railway/public_transport/highway=platform)."""
    if (tags.get("railway") or "").lower() == "platform":
        return True
    if (tags.get("public_transport") or "").lower() == "platform":
        return True
    return (tags.get("highway") or "").lower() == "platform"


def _max_voltage_v(tags: dict) -> int | None:
    """Nejvyšší voltage=* v voltech (``110000;22000`` → 110000)."""
    raw = (tags.get("voltage") or "").strip()
    if not raw:
        return None
    best: int | None = None
    for part in raw.replace(",", ";").split(";"):
        part = part.strip().lower().replace(" ", "")
        if not part:
            continue
        mult = 1
        if part.endswith("kv"):
            part = part[:-2]
            mult = 1000
        elif part.endswith("v"):
            part = part[:-1]
        try:
            val = int(float(part) * mult)
        except ValueError:
            continue
        if val > 0 and (best is None or val > best):
            best = val
    return best


def _int_tag(tags: dict, key: str) -> int | None:
    raw = (tags.get(key) or "").strip()
    if not raw:
        return None
    try:
        n = int(float(raw.split(";")[0].strip()))
    except ValueError:
        return None
    return n if n > 0 else None


def _is_major_power_line(tags: dict) -> bool:
    """Major = vysoké napětí / víc okruhů / víc fází; minor_line vždy ne."""
    power = (tags.get("power") or "").lower()
    if power == "minor_line":
        return False
    if power != "line":
        return False
    voltage = _max_voltage_v(tags)
    if voltage is not None and voltage >= POWER_MAJOR_VOLTAGE_V:
        return True
    circuits = _int_tag(tags, "circuits")
    if circuits is not None and circuits >= 2:
        return True
    cables = _int_tag(tags, "cables")
    if cables is not None and cables >= 6:
        return True
    return False


def _dash_indices_near_supports(
    pts: list[tuple[float, float]],
    supports: list[tuple[float, float]],
    *,
    match_m: float = POWER_SUPPORT_MATCH_M,
) -> list[int]:
    """Indexy vrcholů way blízko power=tower/pole."""
    if not pts or not supports:
        return []
    match_m2 = match_m * match_m
    out: list[int] = []
    for i, (x, y) in enumerate(pts):
        for sx, sy in supports:
            dx = x - sx
            dy = y - sy
            if dx * dx + dy * dy <= match_m2:
                out.append(i)
                break
    return out


def classify_osm_feature(
    tags: dict, *, geom: str = "way"
) -> tuple[str, str] | None:
    """(kind, výchozí OOM kód) – kód může přepsat feature_oom_code podle presetu.

    Dřevěný chodník sem nepatří – mapuje se jako běžná pěšina.
    Nábytek filtruje prepare podle include_benches / include_lamps /
    include_playground_equipment. PRIORITY pack (brány, pomníky, …) podle osm_priority, ploty a zdi vždy.
    Lampy → 530 (kolečko); lavičky/ohniště/herní prvky/… → 531 (křížek).
    """
    leisure = (tags.get("leisure") or "").lower()
    man_made = (tags.get("man_made") or "").lower()
    amenity = (tags.get("amenity") or "").lower()
    tourism = (tags.get("tourism") or "").lower()
    information = (tags.get("information") or "").lower()
    natural = (tags.get("natural") or "").lower()
    highway = (tags.get("highway") or "").lower()
    playground = (tags.get("playground") or "").lower()
    barrier = (tags.get("barrier") or "").lower()
    historic = (tags.get("historic") or "").lower()
    denotation = (tags.get("denotation") or "").lower()
    landuse = (tags.get("landuse") or "").lower()
    water = (tags.get("water") or "").lower()
    is_node = geom == "node"

    if not _cz_process():
        abroad = _abroad_substitute_kind(tags, is_node=is_node)
        if abroad is not None:
            return abroad

    if amenity == "bench":
        return "bench", "531"
    if leisure == "picnic_table":
        return "picnic_table", "531"
    if highway == "street_lamp":
        return "lamp", "530"
    if leisure == "firepit" or amenity == "bbq":
        return "firepit", "531"
    # Herní prvek (houpačka, skluzavka, …) nebo bodové hřiště → křížek.
    # Pískoviště apod. přeskočit – je to povrch uvnitř leisure=playground.
    if playground:
        if playground in _PLAYGROUND_SURFACE:
            return None
        return "playground_equipment", "531"
    if leisure == "playground" and is_node:
        return "playground_equipment", "531"
    if leisure == "fitness_station":
        return "fitness", "531"
    if barrier in _BARRIER_LINES:
        if barrier in {"wall", "retaining_wall"}:
            return "wall", "513.2"
        if barrier == "hedge":
            return "hedge", "518"
        return "fence", "518"
    if barrier in _BARRIER_POINTS:
        return "barrier_point", "531"
    # Areál (recreation_ground…) bez vlastního barrier=* → plot po obrysu.
    if landuse in _FENCED_COMPOUND_LANDUSE and not is_node:
        return "fence", "518"
    if historic in {"memorial", "monument"} or man_made == "cross":
        if historic == "memorial" and (tags.get("memorial") or "").lower() in _MEMORIAL_SKIP_TYPES:
            return None
        return "memorial", "526"
    # Boží muka, kříž u cesty; kaplička s building=* je budova (kreslí se plochou).
    if historic in {"wayside_cross", "wayside_shrine"} and (is_node or not _is_osm_building(tags)):
        return "memorial", "526"
    if (
        tourism == "artwork"
        and is_node
        and (tags.get("artwork_type") or "").lower() in _ARTWORK_MEMORIAL_TYPES
    ):
        return "memorial", "526"
    if amenity == "shelter" or man_made == "canopy":
        return "shelter", "522"
    # building=roof = střecha bez stěn (zastřešení nástupiště, průchodu, parkoviště): ne budova.
    if (tags.get("building") or "").lower() == "roof" and not is_node:
        return "shelter", "522"
    if natural == "tree" and denotation in {"landmark", "natural_monument"}:
        return "landmark_tree", "417"
    if natural == "tree_row" and not is_node:
        return "tree_row", "418"  # alej: čárou se nekreslí, body 418 dělá ``tree_rows``
    if information == "guidepost" and is_node:
        return "guidepost", "531"
    if (
        tourism == "information" or information in _INFO_BOARD_VALUES
    ) and information not in {"office", "visitor_centre", "visitor_center"}:
        # Budova s tabulemi → 521 (ne křížek); jinak info board.
        if not _is_osm_building(tags):
            return "info_board", "531"
    if not is_node and (
        natural in SAND_NATURAL or (natural == "wetland" and (tags.get("wetland") or "").lower() == "tidalflat")
    ) and not _cz_process():
        # V Česku beze změny: plážový volejbal (leisure=pitch + natural=sand) zůstává hřištěm, tidalflat mokřadem.
        # Pláž, písek, bahno a přílivová plocha = písčitá půda (dotaz jen mimo Česko); slaná bažina zůstává mokřadem.
        return "sand", "213"
    if natural == "wetland":
        return "wetland", "308"
    if natural == "cave_entrance":
        return "cave_entrance", "203.1"
    if natural == "spring":
        return "spring", "312"
    # Skála / kámen: klasifikace pro osm/ SHP podklad (ne auto .omap).
    # Doporučené symboly: cliff → 201 linie; bare_rock/rock/scree → 206 plocha.
    # way/553090030 bare_rock; way/373494169 cliff. LiDAR skály = 206 z DEM.
    if natural == "cliff" and not is_node:
        return "cliff", "201"
    if natural in {"bare_rock", "rock"} and not is_node:
        return "bare_rock", "201.2"
    if natural == "scree" and not is_node:
        return "scree", "201.2"
    # Vodní plocha / nádrž / basin → nepřekonatelné vodní těleso (301).
    # Stačí natural=water (v ČR často bez water=reservoir); ořez proti VodniPlocha.
    if (
        natural == "water"
        or landuse in {"reservoir", "basin"}
        or water in {"reservoir", "basin", "pond", "lake", "lagoon", "oxbow", "moat"}
    ):
        if is_node:
            return None
        return "water_body", "301"
    # Sad a vinice mimo Česko (ISOM 413 / 414, Lagnes 2026-11-25): řady stromů a révy jsou v CHM porost, zeleň
    # z výšek v nich kreslí ``vegetation_gdal`` jako 401. V Česku beze změny (ZABAGED OvocnySadZahrada = oliva).
    if landuse in OSM_ORCHARD_KINDS and not _cz_process():
        if is_node:
            return None
        return landuse, OSM_ORCHARD_KINDS[landuse]
    # Obdělávaná půda (ISOM 412) – kreslí se z OSM, pod KP vegetací.
    if landuse == "farmland":
        if is_node:
            return None
        return "farmland", "412"
    # Rezidenční (šedá OSM) – subject pro inverzní zpevněnou 501, ne vlastní plocha.
    if landuse == "residential":
        if is_node:
            return None
        return "residential", "501"
    # Zahrada (ISSprOM/ISOM 520 oliva) – nepřístupné / soukromé plochy.
    if leisure == "garden":
        if is_node:
            return None
        return "garden", "520"
    # Hřiště / sportoviště / dráha / … = zpevněná plocha (501), ne žlutá 401.
    # S building=* jde o budovu (521), ne o zpevněnou plochu – dřív se zahodilo.
    if leisure in OSM_PAVED_AREA_LEISURE and not _is_osm_building(tags):
        if is_node:
            return None
        if leisure != "playground" and _is_open_surface(tags):
            return "pitch_open", "401"  # travnaté / škvárové hřiště není tvrdý povrch (ISOM 501), kreslí se 401 (Petr 2026-11-01)
        kind = "playground" if leisure == "playground" else "pitch"
        return kind, "501"
    # Parkoviště (vč. street_side) → zpevněná 501; budova garáže zůstane 521.
    if amenity == "parking" and not _is_osm_building(tags):
        if is_node:
            return None
        if (tags.get("parking") or "").lower() in _COVERED_PARKING or _is_open_surface(tags):
            return None  # podzemní / patrové parkoviště bez building=* a nezpevněné parkoviště nejsou plocha 501
        return "parking", "501"
    # Autobusové nádraží (plocha) → zpevněná 501, jako parkoviště; bod zůstává zastávkou.
    if amenity == "bus_station" and not _is_osm_building(tags):
        if is_node:
            return None
        return "parking", "501"
    # Pěší zóna / náměstí (area) → zpevněná 501; linie bez area zůstane cestou.
    if _is_pedestrian_area_tags(tags) and not is_node:
        if _is_osm_building(tags):
            return "building", "521"
        return "pedestrian_area", "501"
    # Plocha silnice / chodníku (highway=service + area=yes apod.) → zpevněná 501.
    if _is_highway_area_paved_tags(tags) and not is_node:
        if _is_osm_building(tags):
            return "building", "521"
        return "pedestrian_area", "501"
    # area:highway=footway (+ surface) – plocha chodníku (např. relation/19273440).
    if _is_area_highway_paved_tags(tags) and not is_node:
        return "pedestrian_area", "501"
    # Nástupiště (tram/vlak/bus) → zpevněná 501 (např. way/180964461).
    if _is_platform_area_tags(tags) and not is_node:
        return "platform", "501"
    if amenity == "fountain":
        # Uzavřená kašna (netypický tvar) → vodní plocha 301.1; bod / otevřená linie → studna 311.
        if is_node:
            return "water_well", "311"
        if _is_osm_building(tags):
            return "water_well_building", "521"
        return "fountain", "301.1"
    if man_made == "water_well":
        if _is_osm_building(tags):
            return "water_well_building", "521"
        return "water_well", "311"
    # Posed (amenity=hunting_stand) → ISOM 531 × / MTBO 539.
    if amenity == "hunting_stand":
        return "hunting_stand", "531"
    # Vodojem / vysoká věž – vždy bod (i když je to way), ne plocha budovy.
    if man_made == "water_tower":
        return "water_tower", "524"
    # Elektrické vedení (OSM) – major/minor; sloupy se neklasifikují (jen DashPoint).
    power = (tags.get("power") or "").lower()
    if power in {"line", "minor_line"} and not is_node:
        if _is_major_power_line(tags):
            return "power_line_major", "511"
        return "power_line", "510"
    # OSM budova (kavárna/kiosk/building=yes) → 521; ZABAGED má přednost v dedupu.
    if not is_node and _is_osm_building(tags):
        return "building", "521"
    # Vodní tok jen jako čistá linie: prvek s jiným klíčem (plocha vody, les, most, cesta …) ani relace (``type``)
    # se tokem nestane – v Česku se takové prvky stahují kvůli jinému klíči a na kresbě musí zůstat beze změny.
    if (
        (tags.get("waterway") or "").lower() in OSM_WATERWAY_LINES
        and not is_node
        and not any(k in tags for k in _WATERWAY_EXCLUDE_KEYS)
        and (tags.get("area") or "no").lower() != "yes"
    ):
        if (tags.get("tunnel") or "no").lower() != "no" or (tags.get("location") or "").lower() == "underground":
            return None  # propustek / zatrubněný tok se nekreslí
        return "waterway", OSM_WATERWAY_CODE
    rail_kind = OSM_RAIL_LINE_KINDS.get((tags.get("railway") or "").lower())
    if (
        rail_kind
        and not is_node
        and not tags.get("highway")  # tramvaj v ose silnice (jedna way) zůstává silnicí
        and not _is_osm_tunnel(tags)
        and (tags.get("area") or "no").lower() != "yes"
        and (tags.get("service") or "").lower() not in OSM_RAIL_SKIP_SERVICE
    ):
        return rail_kind, feature_oom_code(rail_kind, "")
    return None


# Les a MTBO: 501.1 = jen výplň zpevněné plochy bez okraje; okraj nese čára 501.2.
ISOM_PAVED_FILL_CODE = "501.1"
ISOM_PAVED_EDGE_CODE = "501.2"
# MTBO: okraj zpevněné plochy je 501.100 (Petr 2026-10-26); 501.2 je v sadě ISMTBOM pozůstatek slučování symbolů.
MTBO_PAVED_EDGE_CODE = "501.100"


def paved_edge_code(preset_id: str) -> str:
    """Kód okraje zpevněné plochy kreslené výplní 501.1: les 501.2, MTBO 501.100."""
    return MTBO_PAVED_EDGE_CODE if preset_id.startswith("mtbo") else ISOM_PAVED_EDGE_CODE


def _closed_edge_object(symbol_index: int, coords: list[tuple[int, int]]) -> str:
    """Uzavřená čára (okraj plochy) po jednom prstenci; None-like ``""`` pro < 3 body."""
    ring = list(coords)
    if len(ring) >= 2 and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) < 3:
        return ""
    return _path_object(symbol_index, [*ring, (ring[0][0], ring[0][1], 18)])


# Zbytek okraje 501.2 kratší než tolik m (mezi dvěma vynechanými úseky u silnice) se nekreslí.
PAVED_EDGE_MIN_PIECE_M = 3.0


def _paved_edge_objects(
    edge_index: int,
    rings: list[list[tuple[float, float]]],
    clip_bounds: Bounds | None,
    to_map,
    omit_zone=None,
) -> list[str]:
    """Okraj 501.2 po SKUTEČNÉ hranici plochy.

    Prstenec celý uvnitř výřezu → uzavřená čára; prstenec protínající hranici výřezu
    → jen otevřené kusy uvnitř (podél ořezu na výřez žádná falešná čára).
    ``omit_zone`` (shapely): tam se okraj nekreslí (splýval by se silnicí), zbytek jako otevřené kusy.
    """
    out: list[str] = []
    for ring in rings:
        if len(ring) < 3:
            continue
        if omit_zone is not None:
            from shapely.geometry import LineString

            closed = list(ring) if ring[0] == ring[-1] else [*ring, ring[0]]
            edge = LineString(closed)
            if edge.intersects(omit_zone):
                rest = edge.difference(omit_zone)
                pieces = [rest] if rest.geom_type == "LineString" else [
                    g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"
                ]
                for g in pieces:
                    if g.length < PAVED_EDGE_MIN_PIECE_M:
                        continue
                    coords = [(float(x), float(y)) for x, y in g.coords]
                    for piece in clip_polyline(coords, clip_bounds) if clip_bounds else [coords]:
                        if len(piece) >= 2:
                            obj = _path_object(edge_index, to_map(piece))
                            if obj:
                                out.append(obj)
                continue
        if clip_bounds is None or all(
            point_inside(x, y, clip_bounds) for x, y in ring
        ):
            obj = _closed_edge_object(edge_index, to_map(ring))
            if obj:
                out.append(obj)
            continue
        closed = list(ring) if ring[0] == ring[-1] else [*ring, ring[0]]
        for piece in clip_polyline(closed, clip_bounds):
            if len(piece) >= 2:
                obj = _path_object(edge_index, to_map(piece))
                if obj:
                    out.append(obj)
    return out


def feature_oom_code(kind: str, preset_id: str, stored_code: str = "") -> str:
    """OOM kód podle druhu objektu a presetu (sprint / les / MTBO)."""
    sprint = preset_id.startswith("sprint")
    mtbo = preset_id.startswith("mtbo")
    if kind == "cave_entrance":
        if sprint:
            return "203.1"
        if mtbo:
            return "205"
        return "203.2"
    if kind in ("cliff", "cliff_mtk"):
        # ISOM/ISSprOM linie 201; MTBO taky 201 (impassable cliff).
        return "201"
    if kind == "bare_rock":
        # OSM natural=bare_rock = holá skála 214 (ISOM/ISSprOM); MTBO 214 nemá,
        # tam zůstává jen podklad. 206 z OSM nemapujeme (skály = naše detekce).
        return "214"
    if kind in {"rock_area", "scree"}:
        # Jen podklad (SHP), do auto .omap nejdou; kód 206 je pouze štítek.
        return "206"
    if kind == "fence":
        if sprint:
            return "518"
        if mtbo:
            return "522"
        return "516"
    if kind == "wall":
        if sprint:
            return "513.2"
        if mtbo:
            return "521"  # ISMTBOM Stone wall
        return "513"
    if kind == "hedge":
        return "518" if sprint else "416"
    if kind == "power_line_major":
        # ISOM/ISSprOM 511; ISMTBOM 517 Major power line.
        return "517" if mtbo else "511"
    if kind == "power_line":
        # ISOM/ISSprOM 510; ISMTBOM 516 Power line.
        return "516" if mtbo else "510"
    if kind in {"rail_line", "tram_line"}:
        # Jako ZABAGED railway / tramway (``oom_symbol_map``): sprint 509.1 / 509.2, les 509, MTBO 515.
        if sprint:
            return "509.1" if kind == "rail_line" else "509.2"
        return "515" if mtbo else "509"
    if kind == "parking":
        # Stejně jako ZABAGED Ostatní plocha – CRT pod silnicemi (ne 529/501.1).
        if sprint:
            return "501.0"
        # Les a MTBO: výplň 501.1 + samostatný okraj 501.2 (vypadá jako 501.0), aby se parkoviště
        # sloučilo s ostatními zpevněnými plochami a okraj šel vynechat u silnice.
        return ISOM_PAVED_FILL_CODE
    if kind in _PAVED_AREA_KINDS:
        # Zpevněná plocha – žlutá 401 splyne se ZABAGED open land.
        if sprint:
            return "501.0"
        return ISOM_PAVED_FILL_CODE  # les a MTBO: výplň + okraj 501.2 zvlášť (viz parkoviště)
    if kind == "water_body":
        return "301"
    if kind == "fountain":
        # ISOM/ISSprOM/ISMTBOM výplň 301.1 (plocha bez okraje v sadě).
        return "301.1"
    if kind == "farmland":
        # ISOM 412 Cultivated land; ISMTBOM 412 = Orchard → 415.
        return "415" if mtbo else "412"
    if kind == "residential":
        # Jen subject pro residual_paved – do OOM se nekreslí.
        return ""
    if kind == "garden":
        # ISOM/ISSprOM 520 oliva; ISMTBOM 527 Settlement.
        return "527" if mtbo else "520"
    if kind == "building" or kind == "water_well_building":
        return "526" if mtbo else "521"
    if kind == "ruin":
        # OSM zřícenina mimo Česko jako ZABAGED RozvalinaZricenina (``oom_symbol_map``): sprint budova,
        # les 523 (obrys čárkovaně), MTBO 530 (katalog → 523.0 Zřícenina).
        if sprint:
            return "521"
        return "530" if mtbo else "523"
    if kind == "water_well":
        return "312" if mtbo else "311"
    if kind == "spring":
        return "313" if mtbo else "312"
    if kind == "wetland":
        return "310" if mtbo else "308"
    if kind in OSM_ORCHARD_KINDS:
        # ISOM 413 Orchard / 414 Vineyard; ISSprOM a ISMTBOM 2022 (česká sada) 413.0 Sad / 414.0 Vinice.
        return OSM_ORCHARD_KINDS[kind]
    if kind == "sand":
        # ISOM 213 Sandy ground, ISSprOM i ISMTBOM 2022 213 Open sandy ground (katalog symbolů).
        return "213"
    if kind == "wetland_indistinct":
        # Zamokřená půda (MTK soistuma): ISOM/ISSprOM 310 Indistinct marsh; ISMTBOM má jen 310 Marsh.
        return "310"
    if kind == "memorial":
        return "537" if mtbo else "526"
    if kind == "shelter":
        # ISOM canopy 522; ISMTBOM 522 = Fence → special man-made.
        return "539" if mtbo else "522"
    if kind == "landmark_tree":
        return "418" if mtbo else "417"
    if kind == "hunting_stand":
        # ISOM/ISSprOM 531 ×; ISMTBOM 531 = Firing range → 539.
        return "539" if mtbo else "531"
    if kind == "water_tower":
        # ISOM/ISSprOM 524 High tower; ISMTBOM 524 = High fence → 535.
        return "535" if mtbo else "524"
    if kind == "aerialway":
        # Jako ZABAGED LanovaDrahaLyzarskyVlek (power line): ISOM/ISSprOM 510, ISMTBOM 516.
        return "516" if mtbo else "510"
    if kind == "boulder":
        # Jako ZABAGED OsamelyBalvanSkalaSkalniSuk: 204 ve všech sadách.
        return "204"
    if kind in {
        "bench",
        "info_board",
        "guidepost",
        "lamp",
        "picnic_table",
        "firepit",
        "playground_equipment",
        "barrier_point",
        "fitness",
    }:
        # ISOM 530/531; ISMTBOM ty kódy znamenají něco jiného → 539.
        return "539" if mtbo else ("530" if kind == "lamp" else "531")
    if stored_code:
        return stored_code
    defaults = {
        "bench": "531",
        "info_board": "531",
        "guidepost": "531",
        "lamp": "530",
        "picnic_table": "531",
        "firepit": "531",
        # ISSprOM/ISOM prominent man-made ×.
        "playground_equipment": "531",
        "barrier_point": "531",
        "fitness": "531",
        "hunting_stand": "531",
        "water_tower": "524",
        "memorial": "526",
        "shelter": "522",
        "landmark_tree": "417",
        "wetland": "308",
        "sand": "213",
        "orchard": "413",
        "vineyard": "414",
        "water_body": "301",
        "waterway": OSM_WATERWAY_CODE,
        "fountain": "301.1",
        "farmland": "412",
        "garden": "520",
        "playground": "501",
        "pitch": "501",
        "pitch_open": "401",
        "pedestrian_area": "501",
        "parking": "501",
        "platform": "501",
        "building": "521",
        "water_well": "311",
        "water_well_building": "521",
        "spring": "312",
        "power_line": "510",
        "power_line_major": "511",
    }
    return defaults.get(kind, stored_code or "")


def parse_osm_api_map_xml(
    xml_text: str,
    *,
    highways: frozenset[str] | None = None,
) -> list[dict]:
    """Vyfiltruje highway + OSM objekty z OSM API map call (.osm XML)."""
    hw_set = highways if highways is not None else OSM_HIGHWAYS
    root = ET.fromstring(xml_text)
    nodes: dict[str, tuple[float, float]] = {}
    node_tags: dict[str, dict] = {}
    for node in root.findall("node"):
        nid = node.get("id")
        lat = node.get("lat")
        lon = node.get("lon")
        if nid is None or lat is None or lon is None:
            continue
        nodes[nid] = (float(lat), float(lon))
        tags = {t.get("k"): t.get("v") for t in node.findall("tag") if t.get("k")}
        if tags:
            node_tags[nid] = tags

    elements: list[dict] = []
    for nid, tags in node_tags.items():
        power = (tags.get("power") or "").lower()
        keep_support = power in {"tower", "pole"}
        if not classify_osm_feature(tags, geom="node") and not keep_support:
            continue
        lat, lon = nodes[nid]
        elements.append(
            {
                "type": "node",
                "tags": tags,
                "lat": lat,
                "lon": lon,
            }
        )
    for way in root.findall("way"):
        tags = {t.get("k"): t.get("v") for t in way.findall("tag") if t.get("k")}
        hw = (tags.get("highway") or "").lower()
        is_path = hw in hw_set or _is_boardwalk(tags)
        is_feat = classify_osm_feature(tags, geom="way") is not None
        if not is_path and not is_feat:
            continue
        geometry: list[dict] = []
        for nd in way.findall("nd"):
            ref = nd.get("ref")
            if ref is None or ref not in nodes:
                continue
            lat, lon = nodes[ref]
            geometry.append({"lat": lat, "lon": lon})
        if is_path and len(geometry) < 2:
            continue
        if is_feat and len(geometry) < 1:
            continue
        elements.append(
            {"type": "way", "id": way.get("id"), "tags": tags, "geometry": geometry}
        )
    return elements

_MIRROR_FAILED_AT: dict[str, float] = {}
_MIRROR_STALE_AT: dict[str, float] = {}


def overpass_mirrors() -> list[str]:
    """Zrcadla v pořadí zkoušení: vlastní z PODKLADARNA_OVERPASS_URLS (čárkami
    oddělené, např. s API klíčem) první, pak zdravá, nedávno selhaná nakonec."""
    import os
    import time

    custom = [
        u.strip()
        for u in os.environ.get("PODKLADARNA_OVERPASS_URLS", "").split(",")
        if u.strip()
    ]
    urls = custom + [u for u in OVERPASS_URLS if u not in custom]
    now = time.monotonic()
    healthy = [
        u
        for u in urls
        if now - _MIRROR_FAILED_AT.get(u, -MIRROR_COOLDOWN_S) >= MIRROR_COOLDOWN_S
        and now - _MIRROR_STALE_AT.get(u, -MIRROR_STALE_COOLDOWN_S)
        >= MIRROR_STALE_COOLDOWN_S
    ]
    return healthy + [u for u in urls if u not in healthy]


def _overpass_data_age_hours(data: dict) -> float | None:
    """Stáří dat zrcadla podle ``osm3s.timestamp_osm_base`` (h); None = neznámé."""
    from datetime import datetime, timezone

    meta = data.get("osm3s")
    raw = str(meta.get("timestamp_osm_base") or "") if isinstance(meta, dict) else ""
    if not raw:
        return None
    try:
        base = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - base).total_seconds() / 3600.0


def _keep_relation(tags: dict) -> bool:
    """Relace z odpovědi Overpass: kreslený prvek, mimo Česko i přírodní kryt (``NATURAL_COVER_NAME``).

    Velké lesy bývají multipolygony (Forêt de Soignes); bez nich chyběl les v ``natural_cover.geojson``.
    V Česku beze změny (relace přírodního krytu se tam dál zahazují).
    """
    if classify_osm_feature(tags, geom="way") is not None:
        return True
    return not _cz_process() and is_natural_cover(tags)


def _ways_without_geometry(data: dict) -> int:
    """Počet cest v odpovědi ``out geom`` bez souřadnic (zrcadlu chybí uzly)."""
    return sum(
        1
        for e in (data.get("elements") or [])
        if isinstance(e, dict) and e.get("type") == "way" and not e.get("geometry")
    )


def _mirror_result(url: str, ok: bool) -> None:
    import time

    if ok:
        _MIRROR_FAILED_AT.pop(url, None)
    else:
        _MIRROR_FAILED_AT[url] = time.monotonic()


def _fetch_overpass(
    west: float,
    south: float,
    east: float,
    north: float,
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    path_source: str = PATH_SOURCE_MIXED,
    log=None,
    status: dict | None = None,
) -> tuple[list[dict] | None, Exception | None]:
    ql = _overpass_ql(
        south,
        west,
        north,
        east,
        include_benches=include_benches,
        include_lamps=include_lamps,
        include_playground_equipment=include_playground_equipment,
        osm_priority=osm_priority,
        path_source=path_source,
    )
    body = urllib.parse.urlencode({"data": ql}).encode("utf-8")
    last_err: Exception | None = None
    # Záloha ze zastaralého / neúplného zrcadla: (bez geometrie, stáří h, prvky, host).
    fallback: tuple[int, float, list[dict], str] | None = None
    for url in overpass_mirrors():
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=QUERY_TIMEOUT_S) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            # Přetížené zrcadlo občas vrátí HTTP 200 s tělem ``null`` – chyba zrcadla, zkus další.
            if not isinstance(data, dict):
                raise OSError("Overpass: neplatná odpověď (není JSON objekt)")
            # Přetížený server občas vrátí HTTP 200 s neúplnou odpovědí a chybou
            # jen v „remark“ – to by se jinak tiše zacachovalo jako úplné.
            remark = str(data.get("remark") or "")
            if "runtime error" in remark.lower():
                raise OSError(f"Overpass: {remark[:120]}")
            elements = [
                e
                for e in (data.get("elements") or [])
                if isinstance(e, dict)  # null prvek z přetíženého zrcadla
                if (
                    e.get("type") in {"way", "node"}
                    and (
                        e.get("geometry")
                        or (e.get("type") == "node" and e.get("lat") is not None)
                    )
                )
                or (
                    e.get("type") == "relation"
                    and e.get("members")
                    and _keep_relation(e.get("tags") or {})
                )
            ]
            host = url.split("/")[2]
            age_h = _overpass_data_age_hours(data)
            broken = _ways_without_geometry(data)
            stale = age_h is not None and age_h > OVERPASS_MAX_AGE_HOURS
            if stale or broken:
                import time

                _MIRROR_STALE_AT[url] = time.monotonic()
                why = []
                if stale:
                    why.append(f"data stará {age_h / 24:.0f} dní")
                if broken:
                    why.append(f"{broken} cest bez geometrie")
                if log:
                    log(f"OSM Overpass ({host}): {', '.join(why)} – zkouším další zrcadlo")
                cand = (broken, age_h if age_h is not None else 0.0, elements, host)
                if fallback is None or cand[:2] < fallback[:2]:
                    fallback = cand
                continue
            if log:
                log(f"OSM Overpass ({host}): {len(elements)} prvků")
            _MIRROR_STALE_AT.pop(url, None)
            _mirror_result(url, True)
            return elements, None
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            json.JSONDecodeError,
            OSError,
        ) as exc:
            last_err = exc
            _mirror_result(url, False)
            if log:
                log(f"OSM Overpass {url}: {exc}")
    if fallback is not None:
        broken, age_h, elements, host = fallback
        if log:
            log(
                f"!!! OSM: žádné zrcadlo nemá aktuální úplná data – použito {host} "
                f"({len(elements)} prvků, stáří {age_h / 24:.0f} dní, bez geometrie {broken}); "
                "nové nebo upravené cesty mohou chybět."
            )
        if status is not None:
            # Stejně jako záloha API map: necachovat, příští job zkusí zrcadla znovu.
            status["fallback"] = True
        return elements, None
    return None, last_err


def _fetch_osm_api_map(
    west: float,
    south: float,
    east: float,
    north: float,
    *,
    path_source: str = PATH_SOURCE_MIXED,
    log=None,
) -> list[dict]:
    """Export z openstreetmap.org – API map call, pak filtr highway typů."""
    bbox = f"{west},{south},{east},{north}"
    url = f"{OSM_API_MAP_URL}?bbox={bbox}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=OSM_API_TIMEOUT_S) as resp:
        xml_text = resp.read().decode("utf-8")
    elements = parse_osm_api_map_xml(
        xml_text, highways=osm_highway_set(path_source)
    )
    if log:
        log(
            f"OSM API map: {len(elements)} prvků "
            f"(cesty + objekty)"
        )
    return elements


def osm_cache_max_age_hours() -> float:
    """Platnost cache OSM odpovědi (h). 0 = bez cache."""
    import os

    try:
        return max(0.0, float(os.environ.get("PODKLADARNA_OSM_CACHE_HOURS", "24")))
    except ValueError:
        return 24.0


def _osm_cache_path(
    bbox_wgs84: tuple[float, float, float, float], **params
) -> Path:
    """Klíč = výřez + parametry dotazu + text Overpass QL (změna kódu → nový klíč)."""
    import hashlib

    from app import settings

    west, south, east, north = bbox_wgs84
    ql = _overpass_ql(
        south,
        west,
        north,
        east,
        include_benches=params["include_benches"],
        include_lamps=params["include_lamps"],
        include_playground_equipment=params["include_playground_equipment"],
        osm_priority=params["osm_priority"],
        path_source=params["path_source"],
    )
    raw = json.dumps(
        {
            "bbox": [round(float(v), 6) for v in bbox_wgs84],
            "ql": ql,
            "api_highways": sorted(osm_highway_set(params["path_source"])),
            "v": 1,
        },
        sort_keys=True,
    )
    key = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]
    return settings.DOWNLOADS_DIR / "osm" / f"{key}.json"


def fetch_osm_path_elements(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    path_source: str = PATH_SOURCE_MIXED,
    force_refresh: bool = False,
    log=None,
) -> list[dict]:
    """OSM prvky pro výřez; úspěšná odpověď se cachuje (opakovaný job = bez sítě).

    Overpass mirrory často timeoutují (~35–50 s / job), iterace stejného
    výřezu by je čekala znovu.
    """
    import time

    params = dict(
        include_benches=include_benches,
        include_lamps=include_lamps,
        include_playground_equipment=include_playground_equipment,
        osm_priority=osm_priority,
        path_source=path_source,
    )
    max_age_h = osm_cache_max_age_hours()
    cache_path: Path | None = None
    if max_age_h > 0:
        try:
            cache_path = _osm_cache_path(bbox_wgs84, **params)
        except Exception:
            cache_path = None
    if cache_path is not None and not force_refresh and cache_path.is_file():
        age_h = (time.time() - cache_path.stat().st_mtime) / 3600.0
        if age_h <= max_age_h:
            try:
                elements = json.loads(cache_path.read_text(encoding="utf-8"))
                if log:
                    log(
                        f"OSM cache zásah ({len(elements)} prvků, stáří {age_h:.1f} h) "
                        "– Overpass přeskakuji"
                    )
                build_stats.note_file("osm", cache_path, cached=True)
                confirm_source(SOURCE_OSM)
                return elements
            except (OSError, json.JSONDecodeError):
                pass
    status: dict = {}
    elements = _fetch_osm_path_elements_net(
        bbox_wgs84, log=log, status=status, **params
    )
    if status.get("complete"):  # všechny dlaždice stažené (i přes záložní zrcadlo / Export API)
        confirm_source(SOURCE_OSM)
    raw = json.dumps(elements) if elements else ""
    if raw:
        build_stats.note_bytes(
            "osm", len(raw.encode("utf-8")), cached=False,
            key=f"osm:{cache_path.resolve() if cache_path is not None else id(elements)}",
        )
    if cache_path is not None and elements and status.get("complete", True):
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(raw, encoding="utf-8")
            tmp.replace(cache_path)
        except OSError:
            pass
    return elements


def split_bbox_tiles(
    bbox_wgs84: tuple[float, float, float, float], tile_deg: float = OSM_TILE_DEG
) -> list[tuple[float, float, float, float]]:
    """Rozdělí (west, south, east, north) na dlaždice o hraně nejvýš tile_deg."""
    import math

    west, south, east, north = bbox_wgs84
    nx = max(1, math.ceil((east - west) / tile_deg - 1e-9))
    ny = max(1, math.ceil((north - south) / tile_deg - 1e-9))
    dx, dy = (east - west) / nx, (north - south) / ny
    return [
        (west + i * dx, south + j * dy, west + (i + 1) * dx, south + (j + 1) * dy)
        for j in range(ny)
        for i in range(nx)
    ]


def _osm_element_key(el: dict):
    if el.get("id") is not None:
        return (el.get("type"), el.get("id"))
    geom = el.get("geometry") or []
    return (
        el.get("type"),
        json.dumps(el.get("tags") or {}, sort_keys=True),
        json.dumps(geom[:1] + geom[-1:]),
        len(geom),
    )


def _fetch_osm_path_elements_net(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    path_source: str = PATH_SOURCE_MIXED,
    log=None,
    status: dict | None = None,
) -> list[dict]:
    """Stáhne výřez po dlaždicích; selhání jedné dlaždice neshodí ostatní.

    status["complete"] = False, pokud některá dlaždice selhala (výsledek se
    pak necachuje).
    """
    tiles = split_bbox_tiles(bbox_wgs84)
    merged: list[dict] = []
    seen: set = set()
    failed = 0
    tile_status: dict = {}
    for idx, tile in enumerate(tiles, 1):
        if log and len(tiles) > 1:
            log(f"OSM dlaždice {idx}/{len(tiles)}…")
        els = _fetch_osm_tile(
            tile,
            include_benches=include_benches,
            include_lamps=include_lamps,
            include_playground_equipment=include_playground_equipment,
            osm_priority=osm_priority,
            path_source=path_source,
            log=log,
            status=tile_status,
        )
        if els is None:
            failed += 1
            continue
        for el in els:
            key = _osm_element_key(el)
            if key in seen:
                continue
            seen.add(key)
            merged.append(el)
    if status is not None:
        status["complete"] = failed == 0 and not tile_status.get("fallback")
    if failed:
        log_issue(
            log,
            f"OSM: {failed} z {len(tiles)} dlaždic se nepodařilo stáhnout z žádného zdroje – "
            "výsledek je neúplný, spusťte job později znovu."
        )
    return merged


def _fetch_osm_tile(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    path_source: str = PATH_SOURCE_MIXED,
    log=None,
    status: dict | None = None,
) -> list[dict] | None:
    """Jedna dlaždice s opakováním; None = všechny pokusy selhaly.

    status["fallback"] = True, když data přišla ze zálohy API map (bez relací
    – multipolygonů), tedy neúplná.
    """
    import time

    west, south, east, north = bbox_wgs84
    last_err: Exception | None = None
    api_err: Exception | None = None
    for attempt in range(OSM_FETCH_ROUNDS):
        if attempt > 0:
            delay = OSM_RETRY_DELAYS_S[min(attempt - 1, len(OSM_RETRY_DELAYS_S) - 1)]
            if log:
                log(
                    f"OSM: všechny zdroje selhaly, další pokus "
                    f"{attempt + 1}/{OSM_FETCH_ROUNDS} za {delay} s…"
                )
            time.sleep(delay)
        elements, last_err = _fetch_overpass(
            west,
            south,
            east,
            north,
            include_benches=include_benches,
            include_lamps=include_lamps,
            include_playground_equipment=include_playground_equipment,
            osm_priority=osm_priority,
            path_source=path_source,
            log=log,
            status=status,
        )
        if elements is not None:
            return elements
        try:
            if log:
                log("OSM Overpass selhal – zkouším Export API (api.openstreetmap.org)…")
            els = _fetch_osm_api_map(
                west, south, east, north, path_source=path_source, log=log
            )
            if status is not None:
                status["fallback"] = True
            if log:
                log(
                    "!!! OSM: data ze zálohy API map jsou neúplná (chybí "
                    "multipolygony); výsledek se necachuje."
                )
            return els
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            ET.ParseError,
            OSError,
        ) as exc:
            api_err = exc
            if log:
                log(f"OSM API map: {exc}")
    if log:
        log(
            f"OSM: dlaždice selhala po {OSM_FETCH_ROUNDS} kolech – Overpass "
            f"({last_err}), API map ({api_err})"
        )
    return None


def _way_skip_reason(
    tags: dict,
    *,
    allow_sidewalk: bool = False,
    highways: frozenset[str] = OSM_HIGHWAYS,
) -> str | None:
    footway = (tags.get("footway") or "").lower()
    railway = (tags.get("railway") or "").lower()
    if railway in {"subway", "subway_entrance"}:
        return "metro"
    # Dřevěný chodník mapujeme jako pěšinu (ne jako most).
    if _is_boardwalk(tags):
        return None
    if footway in SKIP_FOOTWAY_ALWAYS:
        return "přejezd"
    if footway == "sidewalk" and not allow_sidewalk:
        return "chodník"
    hw = (tags.get("highway") or "").lower()
    # cycleway=lane / track na silnici popisuje cyklopruh vedle jízdního pásu, ne samostatnou čáru: silnice zůstává
    # (Most, Slovenského národního povstání way/284331788 v režimu OSM chyběla celá).
    if (tags.get("cycleway") or "").lower() in SKIP_CYCLEWAY and hw not in OSM_ROAD_HIGHWAYS:
        return "cyklo pruh/chodník"
    if (tags.get("area") or "").lower() == "yes":
        return "area"
    if (tags.get("indoor") or "").lower() == "yes":
        return "indoor"
    if hw not in highways:
        return "highway"
    # Čistě silniční cycleway u silnice – ne pěšina v lese.
    if hw == "cycleway" and (tags.get("foot") or "").lower() in {"no", "private"}:
        return "cycleway bez pěších"
    return None


def osm_oom_code(highway: str, preset_id: str) -> str:
    """ISOM/ISSprOM/ISMTBOM kód podle OSM highway (vč. road_1..4 / track_*).

    Sprint (OCAD ISSprOM): chodník 501.10, silnice 501.30–501.33 (heavy).
    Les: 502.1 II.+ třída / 502 široká / 503 úzká silnice / 504 vozová.
    MTBO (ISMTBOM 2022, kódy se překládají katalogem): road_4 → 502.1 (>7 m),
    road_3 a asfaltová road_2 → 502.2 (5–7 m), road_1 a track_fast → 815, track → 817,
    pěšiny a chodníky 816.
    """
    raw = highway or "path"
    sprint = preset_id.startswith("sprint")
    mtbo = preset_id.startswith("mtbo")

    if is_tunnel_highway(raw):
        # Sprint: ISSprOM 512.200 Podchod nebo tunel (černá „underpass“); les
        # a MTBO beze změny (cesta se kreslí jako navazující).
        if sprint:
            return "512.200"
        return osm_oom_code(path_draw_highway(raw), preset_id)

    if is_bridge_highway(raw):
        # Stejná značka jako navazující cesta (silnice na mostě je plynulá silnice, vozová cesta vozová cesta;
        # Harrachov, Petr 2026-11-20). Les a MTBO kreslí most hranami 512 po obou stranách čáry
        # (``path_clearance.bridge_edges``, Petr 2026-11-23); dřív les kreslil pěší most jednou čarou 512 po ose.
        return osm_oom_code(path_draw_highway(raw), preset_id)

    hw = path_draw_highway(raw)
    if raw.split(":", 1)[-1] == PATH_MAJOR_HIGHWAY and not sprint and not mtbo:
        return "505"  # les: výrazná pěšina (compacted / gravel / trail_visibility=excellent)
    if hw == "road_dual" and not sprint:
        return "502.0"  # les a MTBO: rozdělená vozovka jedním symbolem (``dual_carriageway``)

    # Legacy OSM road names (starší geojson) → rank podle base (bez tagů).
    if hw in OSM_ROAD_HIGHWAYS:
        hw = f"road_{road_width_rank({}, hw) + 1}"

    if hw in ROAD_DRAW_HIGHWAYS:
        try:
            rank = int(hw.split("_", 1)[1]) - 1
        except ValueError:
            rank = 1
        rank = max(0, min(3, rank))
        if sprint:
            # OOM 501.17/18/19 → OCAD 501.30/31 (2 m / 4 m); 501.32–33 v klíči pro editaci.
            return ("501.30", "501.31", "501.31", "501.31")[rank]
        if mtbo:
            # Jako les: široké a vyšší třídy 502.1 / 502 (ISMTBOM 502.1 >7 m, 502.2 5–7 m),
            # asfaltové servisní "503" (→ 502.2), nezpevněná vozová road_1 → track 831 (815).
            return ("831", "503", "502", "502.1")[rank]
        # Les: road_1→504, road_2→503 (service/track asphalt),
        # road_3→502 (unclassified/residential), road_4→502.1 (secondary+).
        return ("504", "503", "502", "502.1")[rank]

    if hw == "steps":
        if sprint:
            return "532.7"
        if mtbo:
            return "843"
        return "532"

    if hw in TRACK_DRAW_HIGHWAYS:
        if hw == "track_fast":
            if sprint:
                return "505.1"
            if mtbo:
                return "831"
            return "504"
        if hw == "track_slow":
            if sprint:
                return "506"
            if mtbo:
                return "834"
            return "506"
        # track (medium / netagované)
        if sprint:
            return "505.1"
        if mtbo:
            return "833"
        return "504"

    if hw == "sidewalk":
        # Chodník: sprint OCAD 501.10 (1.4 m); les/MTBO linie pěšiny.
        if sprint:
            return "501.10"
        if mtbo:
            return "834"
        return "506"

    # Zpevněná cyklostezka (asphalt / good smoothness) – široký footprint s okrajem.
    # Les i MTBO: asfalt je asfalt → 503 jako asfaltová service (way/1011527251).
    if hw == "cycleway_paved":
        if sprint:
            return "501.13"
        return "503"

    if mtbo:
        return "834"
    return "506"


def osm_steps_draw_code(preset_id: str, length_m: float) -> str:
    """Kód pro kreslení schodů: les/MTBO krátké (~jeden dílek) jako pěšina, sprint beze změny.

    Prah délky je ``STAIRS_AS_PATH_MAX_M`` (~10 m). Delší schody zůstávají schodišťovým symbolem.
    """
    from app.pipeline.dtm_sidewalks import STAIRS_AS_PATH_MAX_M

    if not preset_id.startswith("sprint") and length_m < STAIRS_AS_PATH_MAX_M:
        return osm_oom_code("path", preset_id)
    return osm_oom_code("steps", preset_id)


def highway_width_rank(highway: str) -> int:
    """Vyšší = širší / preferovanější při překryvu střednic."""
    hw = (highway or "path").lower()
    if is_bridge_highway(hw):
        return 32
    draw = path_draw_highway(hw)
    if draw in ROAD_DRAW_HIGHWAYS:
        try:
            return 50 + int(draw.split("_", 1)[1])
        except ValueError:
            return 52
    if draw in OSM_ROAD_HIGHWAYS:
        return {
            "motorway": 62,
            "motorway_link": 61,
            "trunk": 60,
            "trunk_link": 59,
            "primary": 58,
            "primary_link": 57,
            "secondary": 56,
            "secondary_link": 55,
            "tertiary": 54,
            "tertiary_link": 53,
            "unclassified": 52,
            "residential": 51,
            "living_street": 50,
            "service": 50,
            "road": 50,
        }.get(draw, 52)
    return {
        "track_fast": 42,
        "track": 40,
        "track_slow": 38,
        "steps": 35,
        "bridleway": 30,
        "cycleway_paved": 26,
        "cycleway": 25,
        "pedestrian": 20,
        "sidewalk": 12,
        "path": 10,
        "footway": 10,
    }.get(draw, 10)


def merge_osm_items_same_class(
    items: list[tuple[list[tuple[float, float]], str]],
    *,
    tol_m: float = 0.01,
) -> tuple[list[tuple[list[tuple[float, float]], str]], int]:
    """Spojí úseky téže cesty, které OSM rozdělilo (jiný chodník, jmenné tagy, …).

    Spojují se jen linie **stejné kresebné třídy** (``hw``), které se potkávají
    koncovým bodem, v němž končí právě dvě linie této třídy. V křižovatce tří a
    více úseků stejné třídy se nespojuje. Uzavřené linie a lávky/mosty jiné třídy
    se neslučují. Vrací ``(nové položky, počet zaniklých úseků)``.
    """
    ndigits = max(0, int(round(-math.log10(tol_m))))

    def key(hw: str, p: tuple[float, float]) -> tuple[str, float, float]:
        return (hw, round(p[0], ndigits), round(p[1], ndigits))

    ends: dict[tuple[str, float, float], list[tuple[int, int]]] = defaultdict(list)
    for i, (pts, hw) in enumerate(items):
        if len(pts) < 2 or key(hw, pts[0]) == key(hw, pts[-1]):
            continue
        ends[key(hw, pts[0])].append((i, 0))
        ends[key(hw, pts[-1])].append((i, 1))
    partner: dict[tuple[int, int], tuple[int, int]] = {}
    for lst in ends.values():
        if len(lst) == 2 and lst[0][0] != lst[1][0]:
            partner[lst[0]] = lst[1]
            partner[lst[1]] = lst[0]
    if not partner:
        return items, 0

    used: set[int] = set()
    out: list[tuple[list[tuple[float, float]], str]] = []
    for i in range(len(items)):
        if i in used:
            continue
        # Volný konec řetězce: od konce 0 přes sousedy až na konec bez partnera.
        start = (i, 0)
        seen = {i}
        while start in partner:
            j, f = partner[start]
            if j in seen:
                break
            seen.add(j)
            start = (j, 1 - f)
        cur_line, cur_end = start
        chain: list[tuple[float, float]] = []
        visited: set[int] = set()
        while True:
            visited.add(cur_line)
            pts = items[cur_line][0]
            seg = pts if cur_end == 0 else pts[::-1]
            chain.extend(seg if not chain else seg[1:])
            nxt = partner.get((cur_line, 1 - cur_end))
            if nxt is None or nxt[0] in visited:
                break
            cur_line, cur_end = nxt
        used |= visited
        out.append((chain, items[i][1]))
    return out, len(items) - len(out)


def dedup_path_lines(
    items: list[tuple[list[tuple[float, float]], str, str]],
    *,
    match_m: float = MATCH_M,
    cover_drop: float = COVER_DROP,
) -> tuple[list[tuple[list[tuple[float, float]], str, str]], int]:
    """Dedup střednic cest napříč zdroji: priorita zdroje, pak šířka, pak max. délka.

    Položka = ``(souřadnice, highway, source)`` kde ``source`` je klíč z
    ``PATH_LINE_SOURCE_PRIORITY`` (``dtm`` / ``osm`` / ``zabaged``).

    Při shodné střednici zůstane jedna linie: vyšší ``PATH_LINE_SOURCE_PRIORITY``,
    jinak širší (``highway_width_rank``), jinak delší. Překryv se měří vůči
    **jedné** už ponechané linii (ne celé síti) – krátké spojky mezi cestami
    (Motol way/806853877) se nezahazují. Lávky (``bridge``) nikdy.

    Budoucí DTM feed: přidej střednice se ``source=PATH_LINE_SOURCE_DTM``;
    při překryvu s OSM/ZABAGED vyhraje DTM a delší OSM úsek bez překryvu
    zůstane jen pokud cover < ``cover_drop`` (max. pokrytí bez dvojité čáry).
    """
    ordered = sorted(
        items,
        key=lambda it: (
            -path_line_source_rank(it[2]),
            -highway_width_rank(it[1]),
            -polyline_length(it[0]),
        ),
    )
    kept: list[tuple[list[tuple[float, float]], str, str]] = []
    # Ponechané linie v mřížce podle obálky: překryv se počítá jen s linií, jejíž obálka je do ``match_m``
    # (dál je pokrytí 0, výsledek stejný jako při procházení všech), index segmentů se staví jednou.
    kept_idx: list[_SegmentIndex] = []
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)

    def _cells(x0: float, y0: float, x1: float, y1: float):
        for ii in range(int(math.floor(x0 / DEDUP_GRID_M)), int(math.floor(x1 / DEDUP_GRID_M)) + 1):
            for jj in range(int(math.floor(y0 / DEDUP_GRID_M)), int(math.floor(y1 / DEDUP_GRID_M)) + 1):
                yield ii, jj

    dropped = 0
    for pts, hw, source in ordered:
        if polyline_length(pts) < path_min_length_m(hw):
            dropped += 1
            continue
        if not pts:
            kept_idx.append(_SegmentIndex())
            kept.append((pts, hw, source))
            continue
        xs, ys = [x for x, _y in pts], [y for _x, y in pts]
        if not is_bridge_highway(hw) and kept:
            max_cover = 0.0
            line_match_m = (
                min(match_m, SHORT_LINE_MATCH_M) if polyline_length(pts) < SHORT_LINE_M else match_m
            )
            near = sorted(
                {
                    k
                    for c in _cells(
                        min(xs) - line_match_m, min(ys) - line_match_m, max(xs) + line_match_m, max(ys) + line_match_m
                    )
                    for k in grid.get(c, ())
                }
            )
            for k in near:
                max_cover = max(
                    max_cover,
                    centerline_cover_fraction(pts, kept_idx[k], match_m=line_match_m),
                )
                if max_cover >= cover_drop:
                    break
            if max_cover >= cover_drop:
                dropped += 1
                continue
        idx = _SegmentIndex()
        idx.add_line(pts)
        for c in _cells(min(xs), min(ys), max(xs), max(ys)):
            grid[c].append(len(kept))
        kept_idx.append(idx)
        kept.append((pts, hw, source))
    return kept, dropped


def dedup_osm_prefer_wider(
    items: list[tuple[list[tuple[float, float]], str]],
    *,
    match_m: float = MATCH_M,
    cover_drop: float = COVER_DROP,
) -> tuple[list[tuple[list[tuple[float, float]], str]], int]:
    """OSM×OSM obálka ``dedup_path_lines`` (source=OSM): širší / delší při překryvu."""
    tagged = [(pts, hw, PATH_LINE_SOURCE_OSM) for pts, hw in items]
    kept, dropped = dedup_path_lines(tagged, match_m=match_m, cover_drop=cover_drop)
    return [(pts, hw) for pts, hw, _src in kept], dropped


def osm_way_to_5514(
    element: dict,
    *,
    allow_sidewalk: bool = False,
    highways: frozenset[str] = OSM_HIGHWAYS,
) -> list[tuple[float, float]] | None:
    tags = element.get("tags") or {}
    if _way_skip_reason(tags, allow_sidewalk=allow_sidewalk, highways=highways):
        return None
    pts: list[tuple[float, float]] = []
    for node in element.get("geometry") or []:
        if not isinstance(node, dict):  # Overpass občas vrátí null uzel
            continue
        lat = node.get("lat")
        lon = node.get("lon")
        if lat is None or lon is None:
            continue
        pts.append(wgs84_to_projected(float(lat), float(lon)))
    if len(pts) < 2:
        return None
    return pts


def polyline_length(pts: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(1, len(pts)):
        dx = pts[i][0] - pts[i - 1][0]
        dy = pts[i][1] - pts[i - 1][1]
        total += math.hypot(dx, dy)
    return total


def sample_polyline(pts: list[tuple[float, float]], step_m: float) -> list[tuple[float, float]]:
    if len(pts) < 2:
        return list(pts)
    out = [pts[0]]
    remain = float(step_m)
    for i in range(1, len(pts)):
        x0, y0 = pts[i - 1]
        x1, y1 = pts[i]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg <= 1e-6:
            continue
        t = 0.0
        while remain <= seg - t:
            t += remain
            f = t / seg
            out.append((x0 + f * (x1 - x0), y0 + f * (y1 - y0)))
            remain = float(step_m)
        remain -= seg - t
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    return out


def _point_seg_dist(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 < 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


class _SegmentIndex:
    def __init__(self, cell_m: float = GRID_M) -> None:
        self.cell_m = cell_m
        self.cells: dict[tuple[int, int], list[tuple[float, float, float, float]]] = (
            defaultdict(list)
        )

    def add_line(self, pts: list[tuple[float, float]]) -> None:
        for i in range(1, len(pts)):
            ax, ay = pts[i - 1]
            bx, by = pts[i]
            xmin, xmax = min(ax, bx), max(ax, bx)
            ymin, ymax = min(ay, by), max(ay, by)
            i0 = int(math.floor(xmin / self.cell_m))
            i1 = int(math.floor(xmax / self.cell_m))
            j0 = int(math.floor(ymin / self.cell_m))
            j1 = int(math.floor(ymax / self.cell_m))
            seg = (ax, ay, bx, by)
            for ii in range(i0, i1 + 1):
                for jj in range(j0, j1 + 1):
                    self.cells[(ii, jj)].append(seg)

    def on_centerline(
        self,
        x: float,
        y: float,
        tx: float,
        ty: float,
        *,
        match_m: float = MATCH_M,
        min_dir_dot: float = MIN_DIR_DOT,
    ) -> bool:
        """True, když bod leží na ZABAGED střednici se stejným směrem (ne kolmá křižovatka)."""
        i = int(math.floor(x / self.cell_m))
        j = int(math.floor(y / self.cell_m))
        radius = max(1, int(math.ceil(match_m / self.cell_m)))
        tang = math.hypot(tx, ty)
        ux, uy = (tx / tang, ty / tang) if tang > 1e-9 else (0.0, 0.0)
        for di in range(-radius, radius + 1):
            for dj in range(-radius, radius + 1):
                for ax, ay, bx, by in self.cells.get((i + di, j + dj), ()):
                    if _point_seg_dist(x, y, ax, ay, bx, by) > match_m:
                        continue
                    sx, sy = bx - ax, by - ay
                    sl = math.hypot(sx, sy)
                    if sl < 1e-9:
                        if ux == 0.0 and uy == 0.0:
                            return True
                        continue
                    # |cos| – stejný i opačný směr střednice.
                    if abs((ux * sx + uy * sy) / sl) >= min_dir_dot or (
                        ux == 0.0 and uy == 0.0
                    ):
                        return True
        return False


def _sample_tangents(
    samples: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Jednotková tečna v každém vzorku (dopředná / zpětná na koncích)."""
    n = len(samples)
    out: list[tuple[float, float]] = []
    for i in range(n):
        if i + 1 < n:
            dx = samples[i + 1][0] - samples[i][0]
            dy = samples[i + 1][1] - samples[i][1]
        elif i > 0:
            dx = samples[i][0] - samples[i - 1][0]
            dy = samples[i][1] - samples[i - 1][1]
        else:
            dx, dy = 0.0, 0.0
        L = math.hypot(dx, dy)
        out.append((dx / L, dy / L) if L > 1e-9 else (0.0, 0.0))
    return out


def centerline_cover_fraction(
    osm_pts: list[tuple[float, float]],
    index: _SegmentIndex,
    *,
    match_m: float = MATCH_M,
    sample_m: float = SAMPLE_M,
) -> float:
    """Podíl délky OSM, který leží na stejné střednici jako ZABAGED."""
    samples = sample_polyline(osm_pts, sample_m)
    if not samples:
        return 0.0
    tangents = _sample_tangents(samples)
    hit = sum(
        1
        for (x, y), (tx, ty) in zip(samples, tangents)
        if index.on_centerline(x, y, tx, ty, match_m=match_m)
    )
    return hit / len(samples)


def _polyline_substring(
    pts: list[tuple[float, float]], s0: float, s1: float
) -> list[tuple[float, float]]:
    """Část lomené čáry mezi vzdálenostmi s0 a s1 od začátku (vrcholy zůstanou, konce přesně)."""
    total = polyline_length(pts)
    s0, s1 = max(0.0, s0), min(total, s1)
    out: list[tuple[float, float]] = [pts[0]] if s0 <= 0.0 else []
    acc = 0.0
    for i in range(1, len(pts)):
        x0, y0 = pts[i - 1]
        x1, y1 = pts[i]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg <= 1e-9:
            continue
        if not out and acc + seg > s0:
            f = (s0 - acc) / seg
            out.append((x0 + f * (x1 - x0), y0 + f * (y1 - y0)))
        if out:
            if acc + seg >= s1:
                if s1 >= total:
                    out.append(pts[-1])
                else:
                    f = (s1 - acc) / seg
                    out.append((x0 + f * (x1 - x0), y0 + f * (y1 - y0)))
                break
            out.append((x1, y1))
        acc += seg
    return out


# Souběh užší silnice se širší, který začíná v uzlu, odkud širší vychází (rozvětvení: Wassermannova a nájezdy
# na K Barrandovu), do této délky (m) není zdvojení – užší se tam neořízne a navazuje na uzel (Petr 2026-10-27).
FORK_RUN_MAX_M = 40.0
# Totéž pro konec užší silnice na širší (šikmé napojení souběžné obslužné komunikace) a jejich křížení, jen kratší souběh.
FORK_END_RUN_MAX_M = 20.0


def clip_parallel_to_centerlines(
    pts: list[tuple[float, float]],
    index: _SegmentIndex,
    *,
    match_m: float = MATCH_M,
    sample_m: float = 2.0,
    fork_dists: list[tuple[float, float]] | None = None,
) -> list[list[tuple[float, float]]]:
    """Kusy čáry po odstranění úseků souběžných s cizí střednicí (délka úseku > ~2·sample_m).

    Vzorkování i test „na střednici“ jako ``centerline_cover_fraction``; kolmé křížení
    (jiný směr) se nezkrátí. Bez souběžného úseku vrací původní čáru.
    ``fork_dists``: ``(vzdálenost po čáře, nejdelší souběh)`` uzlů, kde se čára s cizí střednicí větví (``_fork_dists``);
    souběh do té délky, který tam začíná nebo končí, je jen rozbíhání čar u uzlu a nezkrátí se.
    """
    samples = sample_polyline(pts, sample_m)
    if len(samples) < 2:
        return [pts]
    tangents = _sample_tangents(samples)
    total = polyline_length(pts)
    dist = [min(k * sample_m, total) for k in range(len(samples))]
    dist[-1] = total
    hit = [
        index.on_centerline(x, y, tx, ty, match_m=match_m)
        for (x, y), (tx, ty) in zip(samples, tangents)
    ]
    cuts: list[tuple[float, float]] = []
    k = 0
    n = len(samples)
    while k < n:
        if not hit[k]:
            k += 1
            continue
        j = k
        while j + 1 < n and hit[j + 1]:
            j += 1
        run = dist[j] - dist[k]
        at_fork = any(dist[k] - sample_m <= fd <= dist[j] + sample_m and run <= max_run for fd, max_run in fork_dists or ())
        if run >= 2.0 * sample_m - 1e-6 and not at_fork:
            cuts.append((dist[k], dist[j]))
        k = j + 1
    if not cuts:
        return [pts]
    out: list[list[tuple[float, float]]] = []
    start = 0.0
    for c0, c1 in cuts + [(total, total)]:
        # kus končí před prvním vzorkem běhu (ten už leží na střednici)
        end = max(start, c0 - sample_m) if c0 < total else total
        if end - start > 1e-6:
            piece = _polyline_substring(pts, start, end)
            if len(piece) >= 2:
                out.append(piece)
        start = min(total, c1 + sample_m)
    return out


def _zabaged_shp_members(
    zabaged_clean: Path,
    *,
    layers: frozenset[str] | None = None,
) -> list[tuple[str, str]]:
    """[(kanonický název vrstvy, cesta uvnitř ZIPu k .shp), ...]."""
    layer_set = layers if layers is not None else ZABAGED_PATH_LAYERS
    wanted = {name.lower(): name for name in layer_set}
    found: dict[str, str] = {}
    with ZipFile(zabaged_clean) as zf:
        for name in zf.namelist():
            path = Path(name)
            if path.suffix.lower() != ".shp":
                continue
            canon = wanted.get(path.stem.lower())
            if canon is None:
                continue
            # Preferuj soubor přímo v kořeni ZIPu.
            prev = found.get(canon)
            if prev is None or "/" not in name.replace("\\", "/"):
                found[canon] = name
    return [(canon, member) for canon, member in sorted(found.items())]


def _iter_line_parts_from_shp(shp_ref: str | Path):
    """Výtěž linií ze SHP – pyogrio, jinak GDAL/OGR (Docker image má OGR)."""
    try:
        import pyogrio.raw  # noqa: F401

        use_pyogrio = True
    except ImportError:
        use_pyogrio = False

    if use_pyogrio:
        for _props, wkb in _pyogrio_layer_rows(shp_ref):
            parts, _ = _wkb_parts(wkb)
            for part in parts:
                if part[0] == "line":
                    pts = [(float(x), float(y)) for x, y in part[1]]  # type: ignore[misc]
                    if len(pts) >= 2:
                        yield pts
        return

    try:
        from osgeo import ogr
    except ImportError:
        return

    ds = ogr.Open(str(shp_ref))
    if not ds:
        return
    layer = ds.GetLayer(0)
    if layer is None:
        return

    def emit(geom) -> list[list[tuple[float, float]]]:
        if geom is None:
            return []
        name = geom.GetGeometryName()
        out: list[list[tuple[float, float]]] = []
        if name == "LINESTRING":
            pts = [
                (float(geom.GetX(i)), float(geom.GetY(i)))
                for i in range(geom.GetPointCount())
            ]
            if len(pts) >= 2:
                out.append(pts)
        elif name in {"MULTILINESTRING", "GEOMETRYCOLLECTION"}:
            for i in range(geom.GetGeometryCount()):
                out.extend(emit(geom.GetGeometryRef(i)))
        return out

    for feature in layer:
        geom = feature.GetGeometryRef()
        for pts in emit(geom):
            yield pts


def _zabaged_path_lines(
    zabaged_clean: Path,
    *,
    log=None,
    layers: frozenset[str] | None = None,
) -> list[list[tuple[float, float]]]:
    """Načte ZABAGED cesty/pěšiny pro dedup – extrakce do temp (spolehlivější než /vsizip/)."""
    lines: list[list[tuple[float, float]]] = []
    try:
        import pyogrio.raw  # noqa: F401

        backend = "pyogrio"
    except ImportError:
        try:
            from osgeo import ogr  # noqa: F401

            backend = "ogr"
        except ImportError:
            if log:
                log("OSM dedup: chybí pyogrio i GDAL/OGR – dedup proti ZABAGED vypnut")
            return lines

    members = _zabaged_shp_members(zabaged_clean, layers=layers)
    if not members:
        if log:
            log("OSM dedup: v ZABAGED ZIPu nejsou vrstvy cest/pěšin")
        return lines

    import shutil
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix="osm_zab_"))
    try:
        with ZipFile(zabaged_clean) as zf:
            names = set(zf.namelist())
            for _canon, member in members:
                stem = Path(member).stem
                for n in names:
                    nn = n.replace("\\", "/")
                    if Path(nn).stem.lower() != stem.lower():
                        continue
                    if Path(nn).suffix.lower() not in {
                        ".shp",
                        ".shx",
                        ".dbf",
                        ".prj",
                        ".cpg",
                    }:
                        continue
                    dest = stage / Path(nn).name
                    if not dest.exists():
                        dest.write_bytes(zf.read(n))
        for shp in sorted(stage.glob("*.shp")):
            if shp.stem.lower() not in {n.lower() for n in ZABAGED_PATH_LAYERS}:
                continue
            try:
                before = len(lines)
                lines.extend(_iter_line_parts_from_shp(shp))
                if log:
                    log(
                        f"OSM dedup ({backend}): {shp.stem} → {len(lines) - before} linií"
                    )
            except Exception as exc:
                if log:
                    log(f"OSM dedup: {shp.name} selhalo ({exc})")
                continue
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    if not lines:
        # Poslední pokus: /vsizip/ (když extrakce sidecars selže).
        zip_posix = zabaged_clean.resolve().as_posix()
        for canon, member in members:
            vsi = f"/vsizip/{zip_posix}/{member.replace(chr(92), '/')}"
            try:
                before = len(lines)
                lines.extend(_iter_line_parts_from_shp(vsi))
                if log and len(lines) > before:
                    log(f"OSM dedup: {canon} (/vsizip/) → {len(lines) - before} linií")
            except Exception as exc:
                if log:
                    log(f"OSM dedup: {canon} /vsizip/ selhalo ({exc})")
                continue
    return lines


def _iter_polygon_rings_from_shp(shp_ref: str | Path):
    """Vnější prstence polygonů ze SHP (S-JTSK)."""
    try:
        import pyogrio.raw  # noqa: F401

        use_pyogrio = True
    except ImportError:
        use_pyogrio = False

    if use_pyogrio:
        for _props, wkb in _pyogrio_layer_rows(shp_ref):
            parts, _ = _wkb_parts(wkb)
            for part in parts:
                # Polygon exterior = closed line ring (viz _wkb_parts base_type 3).
                if part[0] == "line" and len(part) >= 3 and part[2]:
                    ring = [(float(x), float(y)) for x, y in part[1]]  # type: ignore[misc]
                    if len(ring) >= 3:
                        yield ring
        return

    try:
        from osgeo import ogr
    except ImportError:
        return

    ds = ogr.Open(str(shp_ref))
    if not ds:
        return
    layer = ds.GetLayer(0)
    if layer is None:
        return

    def emit(geom) -> list[list[tuple[float, float]]]:
        if geom is None:
            return []
        name = geom.GetGeometryName()
        out: list[list[tuple[float, float]]] = []
        if name == "POLYGON":
            ring = geom.GetGeometryRef(0)
            if ring is not None:
                pts = [
                    (float(ring.GetX(i)), float(ring.GetY(i)))
                    for i in range(ring.GetPointCount())
                ]
                if len(pts) >= 3:
                    out.append(pts)
        elif name in {"MULTIPOLYGON", "GEOMETRYCOLLECTION"}:
            for i in range(geom.GetGeometryCount()):
                out.extend(emit(geom.GetGeometryRef(i)))
        return out

    for feature in layer:
        geom = feature.GetGeometryRef()
        for ring in emit(geom):
            yield ring


def _zabaged_polygons(
    zabaged_clean: Path,
    *,
    layers: frozenset[str],
    log=None,
) -> list[list[tuple[float, float]]]:
    """Načte polygonové vrstvy ZABAGED pro ořez OSM ploch."""
    polys: list[list[tuple[float, float]]] = []
    if not layers:
        return polys
    members = _zabaged_shp_members(zabaged_clean, layers=layers)
    if not members:
        return polys

    import shutil
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix="osm_zab_poly_"))
    try:
        with ZipFile(zabaged_clean) as zf:
            names = set(zf.namelist())
            for _canon, member in members:
                stem = Path(member).stem
                for n in names:
                    nn = n.replace("\\", "/")
                    if Path(nn).stem.lower() != stem.lower():
                        continue
                    if Path(nn).suffix.lower() not in {
                        ".shp",
                        ".shx",
                        ".dbf",
                        ".prj",
                        ".cpg",
                    }:
                        continue
                    dest = stage / Path(nn).name
                    if not dest.exists():
                        dest.write_bytes(zf.read(n))
        want = {n.lower() for n in layers}
        for shp in sorted(stage.glob("*.shp")):
            if shp.stem.lower() not in want:
                continue
            try:
                before = len(polys)
                polys.extend(_iter_polygon_rings_from_shp(shp))
                if log:
                    log(
                        f"OSM plocha dedup: {shp.stem} → {len(polys) - before} polygonů"
                    )
            except Exception as exc:
                if log:
                    log(f"OSM plocha dedup: {shp.name} selhalo ({exc})")
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return polys


def _point_in_ring(x: float, y: float, ring: list[tuple[float, float]]) -> bool:
    """Ray casting; ring může být otevřený i uzavřený."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-15) + xi
        ):
            inside = not inside
        j = i
    return inside


def _ring_centroid(ring: list[tuple[float, float]]) -> tuple[float, float]:
    pts = ring[:-1] if len(ring) >= 2 and ring[0] == ring[-1] else ring
    if not pts:
        return 0.0, 0.0
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def filter_osm_area_features_against_zabaged(
    features: list[dict],
    zabaged_clean: Path | None,
    *,
    log=None,
) -> tuple[list[dict], int]:
    """Zahodí OSM plochy, jejichž těžiště leží v prioritní ZABAGED vrstvě."""
    if not zabaged_clean or not zabaged_clean.is_file():
        return features, 0
    needed: set[str] = set()
    for feat in features:
        kind = str((feat.get("properties") or {}).get("kind") or "")
        needed |= set(_OSM_AREA_DEDUP_LAYERS.get(kind) or ())
    if not needed:
        return features, 0
    polys_by_layer: dict[str, list[list[tuple[float, float]]]] = {}
    for layer in sorted(needed):
        polys_by_layer[layer] = _zabaged_polygons(
            zabaged_clean, layers=frozenset({layer}), log=log
        )
    kept: list[dict] = []
    dropped = 0
    for feat in features:
        props = feat.get("properties") or {}
        kind = str(props.get("kind") or "")
        layers = _OSM_AREA_DEDUP_LAYERS.get(kind)
        geom = feat.get("geometry") or {}
        if not layers or geom.get("type") != "Polygon":
            kept.append(feat)
            continue
        coords = (geom.get("coordinates") or [[]])[0] or []
        if len(coords) < 3:
            dropped += 1
            continue
        ring = [(float(x), float(y)) for x, y in coords]
        cx, cy = _ring_centroid(ring)
        covered = False
        for layer in layers:
            for poly in polys_by_layer.get(layer) or []:
                if _point_in_ring(cx, cy, poly):
                    covered = True
                    break
            if covered:
                break
        if covered:
            dropped += 1
            continue
        kept.append(feat)
    if log and dropped:
        log(
            f"OSM plocha dedup: {dropped} oříznuto (ZABAGED priorita: "
            + ", ".join(sorted(needed))
            + ")"
        )
    return kept, dropped


def filter_osm_items_against_zabaged(
    osm_items: list[tuple[list[tuple[float, float]], str]],
    zabaged_lines: list[list[tuple[float, float]]],
    *,
    near_m: float = MATCH_M,
    overlap_drop: float = COVER_DROP,
) -> tuple[list[tuple[list[tuple[float, float]], str]], int]:
    """Dedup celých střednic se zachováním highway tagu.

    Neořezává konce / úseky – jen zahodí linii, když je skoro celá shodná
    se ZABAGED. ``steps``, ``sidewalk``, zpevněná cyklostezka a lávky (``bridge``)
    se proti ZABAGED nefiltrují.
    """
    def _keep_vs_zabaged(hw: str) -> bool:
        return is_bridge_highway(hw) or hw in {
            "steps",
            "sidewalk",
            "cycleway_paved",
        }
    if not zabaged_lines:
        kept = [
            (pts, hw)
            for pts, hw in osm_items
            if polyline_length(pts) >= path_min_length_m(hw)
        ]
        return kept, len(osm_items) - len(kept)
    index = _SegmentIndex()
    for line in zabaged_lines:
        index.add_line(line)
    kept: list[tuple[list[tuple[float, float]], str]] = []
    dropped = 0
    for line, hw in osm_items:
        if polyline_length(line) < path_min_length_m(hw):
            dropped += 1
            continue
        if _keep_vs_zabaged(hw):
            kept.append((line, hw))
            continue
        if centerline_cover_fraction(line, index, match_m=near_m) >= overlap_drop:
            dropped += 1
            continue
        kept.append((line, hw))
    return kept, dropped


def centerline_index(lines: list[list[tuple[float, float]]]) -> "_SegmentIndex":
    """Prostorový index střednic pro ``filter_lines_against_centerlines``."""
    index = _SegmentIndex()
    for line in lines:
        index.add_line(line)
    return index


def filter_lines_against_centerlines(
    lines: list[list[tuple[float, float]]],
    blockers: list[list[tuple[float, float]]],
    *,
    near_m: float = MATCH_M,
    overlap_drop: float = COVER_DROP,
    min_length_m: float = MIN_LENGTH_M,
    index: "_SegmentIndex | None" = None,
) -> tuple[list[list[tuple[float, float]]], int]:
    """Zahodí jen celé linie se shodnou střednicí ``blockers``; konce neořezává.

    ``index``: předpočítaný ``centerline_index(blockers)`` – volající s mnoha
    dávkami proti stejným blockers ho nestaví znovu (dřív ~25 s / velký job).
    """
    if not blockers:
        kept = [ln for ln in lines if polyline_length(ln) >= min_length_m]
        return kept, len(lines) - len(kept)
    if index is None:
        index = centerline_index(blockers)
    kept: list[list[tuple[float, float]]] = []
    dropped = 0
    for line in lines:
        if polyline_length(line) < min_length_m:
            dropped += 1
            continue
        if centerline_cover_fraction(line, index, match_m=near_m) >= overlap_drop:
            dropped += 1
            continue
        kept.append(line)
    return kept, dropped


def load_osm_path_lines(
    work_dir: Path, *, corridor_lines: bool = False, ground_only: bool = False
) -> list[list[tuple[float, float]]]:
    """Načte dedupované OSM cesty z ``work/osm_paths/paths.geojson``.

    ``ground_only``: bez mostů a lávek (OSM tam most nemá), ze všech OSM cest (``paths_osm.geojson``, v mixed
    i silnice, které kresbu přenechaly ZABAGED nebo DTM).
    ``corridor_lines`` (les / MTBO): i osy koridorů a jejich původní čáry (``corridor_axis_features``) a OSM silnice
    chybějící v mixed (``mixed_osm_roads_missing``), aby se pod nimi nekreslila ZABAGED pěšina / ulice podruhé.
    """
    gj_path = work_dir / "osm_paths" / "paths.geojson"
    if ground_only and (work_dir / "osm_paths" / "paths_osm.geojson").is_file():
        gj_path = work_dir / "osm_paths" / "paths_osm.geojson"
    if not gj_path.is_file():
        return []
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    feats = list(data.get("features") or [])
    if corridor_lines:
        feats += mixed_osm_roads_missing(work_dir)  # les / MTBO: ulice z OSM, ZABAGED Ulice pod nimi ustoupí
    axes_path = work_dir / "osm_paths" / CORRIDOR_AXES_NAME
    if corridor_lines and axes_path.is_file():
        try:
            for ax in json.loads(axes_path.read_text(encoding="utf-8")).get("features") or []:
                feats.append(ax)
                for ln in (ax.get("properties") or {}).get("lines") or []:
                    feats.append({"geometry": {"type": "LineString", "coordinates": ln.get("coordinates") or []}})
        except (OSError, ValueError):
            pass
    out: list[list[tuple[float, float]]] = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        if ground_only and is_bridge_highway(str((feat.get("properties") or {}).get("highway") or "")):
            continue
        out.append([(float(x), float(y)) for x, y in coords])
    return out


def _close_ring_5514(
    pts: list[tuple[float, float]],
) -> list[tuple[float, float]] | None:
    if len(pts) < 3:
        return None
    out = list(pts)
    if out[0] != out[-1]:
        if math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) < 1.5:
            out = out[:-1] + [out[0]]
        else:
            out.append(out[0])
    return out if len(out) >= 4 else None


def _line_buffer_ring_5514(
    pts: list[tuple[float, float]],
    *,
    half_width_m: float = PLATFORM_LINE_HALF_WIDTH_M,
) -> list[tuple[float, float]] | None:
    """Obdélníkový / pásový buffer kolem linie (lineární nástupiště = 2 uzly)."""
    if len(pts) < 2 or half_width_m <= 0:
        return None
    left: list[tuple[float, float]] = []
    right: list[tuple[float, float]] = []
    n = len(pts)
    for i in range(n):
        if i == 0:
            dx = pts[1][0] - pts[0][0]
            dy = pts[1][1] - pts[0][1]
        elif i == n - 1:
            dx = pts[i][0] - pts[i - 1][0]
            dy = pts[i][1] - pts[i - 1][1]
        else:
            dx = (pts[i][0] - pts[i - 1][0]) + (pts[i + 1][0] - pts[i][0])
            dy = (pts[i][1] - pts[i - 1][1]) + (pts[i + 1][1] - pts[i][1])
        length = math.hypot(dx, dy) or 1.0
        nx = -dy / length * half_width_m
        ny = dx / length * half_width_m
        x, y = pts[i]
        left.append((x + nx, y + ny))
        right.append((x - nx, y - ny))
    ring = left + list(reversed(right))
    if ring[0] != ring[-1]:
        ring.append(ring[0])
    return ring if len(ring) >= 4 else None


def _nodes_geometry_to_5514(geometry: list[dict] | None) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for node in geometry or []:
        if not isinstance(node, dict):  # Overpass občas vrátí null uzel (way/287894939)
            continue
        lat = node.get("lat")
        lon = node.get("lon")
        if lat is None or lon is None:
            continue
        pts.append(wgs84_to_projected(float(lat), float(lon)))
    return pts


def osm_area_polygons_5514(
    element: dict,
    *,
    buffer_line_m: float | None = None,
) -> list[list[list[tuple[float, float]]]]:
    """Uzavřené plochy z way nebo multipolygon relation → seznam [outer, *holes].

    ``buffer_line_m``: když way nejde uzavřít (např. 2uzlové nástupiště),
    udělej pásový buffer kolem střednice.
    """
    el_type = element.get("type")
    if el_type == "way":
        pts = _nodes_geometry_to_5514(element.get("geometry"))
        ring = _close_ring_5514(pts)
        if not ring and buffer_line_m and len(pts) >= 2:
            ring = _line_buffer_ring_5514(pts, half_width_m=buffer_line_m)
        return [[ring]] if ring else []
    if el_type != "relation":
        return []
    if not _cz_process():
        return _relation_polygons_assembled(element)
    outers: list[list[tuple[float, float]]] = []
    inners: list[list[tuple[float, float]]] = []
    for mem in element.get("members") or []:
        if mem.get("type") != "way":
            continue
        ring = _close_ring_5514(_nodes_geometry_to_5514(mem.get("geometry")))
        if not ring:
            continue
        role = (mem.get("role") or "outer").lower()
        if role == "inner":
            inners.append(ring)
        else:
            outers.append(ring)
    if not outers:
        return []
    if len(outers) == 1:
        return [[outers[0]] + inners]
    # Více outerů: díry nepřiřazujeme (vzácné) – každý outer zvlášť.
    return [[outer] for outer in outers]


def _cz_process() -> bool:
    from app.pipeline.country_profile import process_uses_cz_sources

    return process_uses_cz_sources()


def _relation_polygons_assembled(element: dict) -> list[list[list[tuple[float, float]]]]:
    """Multipolygon relation → [[outer, *holes], …] i z obrysu složeného z více otevřených cest.

    Velké řeky a jezera (Aare v Bernu, IJ v Amsterdamu) mají obrys z desítek cest; skládání po jednotlivých
    uzavřených cestách je vynechalo. V Česku kreslí vodu ZABAGED, proto jen mimo Česko (``_cz_process``).
    """
    import shapely
    from shapely.geometry import LineString

    by_role: dict[str, list] = {"outer": [], "inner": []}
    for mem in element.get("members") or []:
        if mem.get("type") != "way":
            continue
        pts = _nodes_geometry_to_5514(mem.get("geometry"))
        if len(pts) >= 2:
            role = "inner" if (mem.get("role") or "outer").lower() == "inner" else "outer"
            by_role[role].append(LineString(pts))

    def faces(lines: list):
        if not lines:
            return None
        merged = shapely.line_merge(shapely.union_all(lines))
        polys = shapely.polygonize(list(shapely.get_parts(merged)))
        return shapely.union_all(list(shapely.get_parts(polys))) if not polys.is_empty else None

    try:
        outer = faces(by_role["outer"])
        if outer is None or outer.is_empty:
            return []
        inner = faces(by_role["inner"])
        if inner is not None and not inner.is_empty:
            outer = shapely.difference(outer, inner)
    except Exception:  # poškozená relace se vynechá
        return []
    out: list[list[list[tuple[float, float]]]] = []
    for part in shapely.get_parts(outer):
        if part.geom_type == "Polygon" and not part.is_empty:
            out.append(
                [[(float(x), float(y)) for x, y in part.exterior.coords]]
                + [[(float(x), float(y)) for x, y in r.coords] for r in part.interiors]
            )
    return out


def osm_perimeter_lines_5514(element: dict) -> list[list[tuple[float, float]]]:
    """Vnější obrysy jako uzavřené linie (plot kolem recreation_ground apod.)."""
    el_type = element.get("type")
    if el_type == "way":
        pts = _nodes_geometry_to_5514(element.get("geometry"))
        ring = _close_ring_5514(pts)
        if ring:
            return [ring]
        return [pts] if len(pts) >= 2 else []
    if el_type != "relation":
        return []
    lines: list[list[tuple[float, float]]] = []
    for rings in osm_area_polygons_5514(element):
        if rings and len(rings[0]) >= 2:
            lines.append(rings[0])
    return lines


def osm_feature_to_5514(
    element: dict,
) -> tuple[str, str, list[tuple[float, float]]] | None:
    """(kind, oom_code, ring_or_point) v S-JTSK, nebo None."""
    tags = element.get("tags") or {}
    # Metro / podzemní dráha – do podkladu nepatří.
    railway = (tags.get("railway") or "").lower()
    if railway in {"subway", "subway_entrance"}:
        return None
    geom = "node" if element.get("type") == "node" else "way"
    if element.get("type") == "relation":
        geom = "way"
    classified = classify_osm_feature(tags, geom=geom)
    if not classified:
        return None
    kind, code = classified
    pts: list[tuple[float, float]] = []
    if element.get("type") == "node":
        lat, lon = element.get("lat"), element.get("lon")
        if lat is None or lon is None:
            return None
        pts = [wgs84_to_projected(float(lat), float(lon))]
    elif element.get("type") == "relation":
        return None  # plochy z relation řeší osm_area_rings_5514
    else:
        pts = _nodes_geometry_to_5514(element.get("geometry"))
    if not pts:
        return None
    # Ploty / zdi / živé ploty – celá linie (i uzavřený ring jako LineString).
    if kind in _LINE_FEATURE_KINDS:
        if len(pts) < 2:
            return None
        return kind, code, pts
    # Bodové symboly – vždy jeden bod (těžiště).
    if kind in _POINT_FEATURE_KINDS:
        if len(pts) == 1:
            return kind, code, pts
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        return kind, code, [(cx, cy)]
    # Mokřad / nádrž / orná / hřiště / zahrada – jen uzavřená plocha.
    if kind in _CLOSED_AREA_KINDS:
        if len(pts) < 3:
            return None
        if pts[0] != pts[-1]:
            if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1.5:
                pts = pts[:-1] + [pts[0]]
            else:
                pts.append(pts[0])
        return kind, code, pts
    # Uzavřený ring → plocha; jinak bod (těžiště / jediný uzel).
    if len(pts) >= 3:
        if pts[0] != pts[-1]:
            # téměř uzavřený?
            if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1.5:
                pts = pts[:-1] + [pts[0]]
            else:
                pts.append(pts[0])
        return kind, code, pts
    if len(pts) == 1:
        return kind, code, pts
    # krátká linie → střed
    mid = len(pts) // 2
    return kind, code, [pts[mid]]


def osm_features_have_power_lines(work_dir: Path) -> bool:
    """True, pokud features.geojson obsahuje OSM elektrické vedení."""
    gj_path = work_dir / "osm_paths" / "features.geojson"
    if not gj_path.is_file():
        return False
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    for feat in data.get("features") or []:
        kind = str((feat.get("properties") or {}).get("kind") or "")
        if kind in {"power_line", "power_line_major"}:
            return True
    return False


class OsmPrefetch:
    """Stažení OSM prvků na pozadí; ``result()`` počká na dokončení."""

    def __init__(self, future, executor) -> None:
        self.future = future
        self._executor = executor

    def result(self) -> list[dict]:
        try:
            return self.future.result()
        finally:
            self._executor.shutdown(wait=False)


def start_osm_prefetch(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    force_refresh: bool = False,
    log=None,
) -> OsmPrefetch:
    """Spustí stahování OSM ve vlákně hned na začátku jobu.

    Dotaz na Overpass trvá desítky sekund a při výpadku zrcadel i minuty;
    ``prepare_osm_paths(prefetched=…)`` pak jen převezme hotový výsledek místo
    čekání (parametry musí odpovídat těm, které by použil sám).
    """
    from concurrent.futures import ThreadPoolExecutor

    fetch_bbox = expand_bbox_wgs84(bbox_wgs84, VECTOR_FETCH_BUFFER_M)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="osm-dl")
    if log:
        log("Start stahování OSM na pozadí; výsledek se převezme v kroku OSM.")
    def _fetch():
        from app.pipeline.job_progress import background_task

        with background_task(log, "Data OpenStreetMap"):
            return fetch_osm_path_elements(
                fetch_bbox,
                include_benches=include_benches,
                include_lamps=include_lamps,
                include_playground_equipment=include_playground_equipment,
                osm_priority=osm_priority,
                path_source=PATH_SOURCE_OSM,
                force_refresh=force_refresh,
                log=log,
            )

    future = executor.submit(_fetch)
    return OsmPrefetch(future, executor)


def prepare_osm_paths(
    work_dir: Path,
    bbox_wgs84: tuple[float, float, float, float],
    zabaged_clean: Path | None,
    *,
    include_benches: bool = False,
    include_lamps: bool = False,
    include_playground_equipment: bool = False,
    osm_priority: bool = False,
    objects_basic_only: bool = False,
    all_footways_as_sidewalk: bool = False,
    preset_id: str = "",
    force_refresh: bool = False,
    log=None,
    prefetched: OsmPrefetch | None = None,
    keep_osm_tags: bool = False,
) -> None:
    highways = osm_highway_set(PATH_SOURCE_OSM)
    fetch_bbox = expand_bbox_wgs84(bbox_wgs84, VECTOR_FETCH_BUFFER_M)
    if prefetched is not None:
        if log and not prefetched.future.done():
            log("Čekám na stažení OSM z pozadí…")
        elements = prefetched.result()
        if log:
            log(f"OSM: převzato z pozadí ({len(elements)} prvků)")
    else:
        elements = fetch_osm_path_elements(
            fetch_bbox,
            include_benches=include_benches,
            include_lamps=include_lamps,
            include_playground_equipment=include_playground_equipment,
            osm_priority=osm_priority,
            path_source=PATH_SOURCE_OSM,
            force_refresh=force_refresh,
            log=log,
        )
    if keep_osm_tags:  # volba osm_tags: prvky s tagy pro párování nad hotovou mapou (osm_tags.attach_osm_tags)
        try:
            from app.pipeline.osm_tags import write_tagged_elements

            write_tagged_elements(work_dir, elements)
        except Exception as exc:
            if log:
                log(f"OSM tagy: prvky se neuložily ({exc})")
    osm_items: list[tuple[list[tuple[float, float]], str]] = []
    # Chodníky / pěšiny, po kterých smějí jezdit cyklisté (sdílený provoz) – pro MTBO koridor silnice.
    bike_lines: list[list[tuple[float, float]]] = []
    rail_tunnels: list[tuple[list[tuple[float, float]], str]] = []
    walk_tunnels: list[list[tuple[float, float]]] = []
    covered_passages: list[list[tuple[float, float]]] = []
    natural_cover: list[tuple[list[list[tuple[float, float]]], str]] = []
    sand_areas: list[list[list[tuple[float, float]]]] = []
    path_surfaces: list[dict] = []
    # Cesty se zpevněným povrchem (surface=asphalt, paving_stones …) – jen z nich vzniká koridor pěší zóny.
    paved_walk_lines: list[list[tuple[float, float]]] = []
    # Jednosměrné silnice s názvem (``ONEWAY_ROADS_NAME``): les a MTBO z nich skládají rozdělenou vozovku (502.0).
    oneway_roads: list[dict] = []
    features: list[dict] = []
    skipped = 0
    # Sloupy/stožáry pro DashPoint na vedení (nejsou samostatné OOM objekty).
    power_supports: list[tuple[float, float]] = []
    for el in elements:
        if el.get("type") != "node":
            continue
        tags = el.get("tags") or {}
        if (tags.get("power") or "").lower() not in {"tower", "pole"}:
            continue
        lat, lon = el.get("lat"), el.get("lon")
        if lat is None or lon is None:
            continue
        power_supports.append(wgs84_to_projected(float(lat), float(lon)))
    # Obrysy mostů (man_made=bridge): celá plocha mostovky pro vystřižení vody.
    bridge_decks: list[list[tuple[float, float]]] = []
    for el in elements:
        if el.get("type") != "way":
            continue
        if ((el.get("tags") or {}).get("man_made") or "").lower() != "bridge":
            continue
        ring = [
            wgs84_to_projected(float(g["lat"]), float(g["lon"]))
            for g in (el.get("geometry") or [])
            if isinstance(g, dict) and g.get("lat") is not None and g.get("lon") is not None
        ]
        if len(ring) >= 4 and ring[0] == ring[-1]:
            bridge_decks.append(ring)
    # Soukromé zahrady a bazény: hřiště v nich je soukromé (herní prvky se nehledají).
    private_gardens: list = []
    private_pools: list = []
    # Chodník / zpevněný footway bereme ve všech disciplínách (symbolika se liší).
    allow_sidewalk = True
    for el in elements:
        tags = el.get("tags") or {}
        if (
            (tags.get("railway") or "").lower() in OSM_RAIL_KINDS
            and el.get("type") == "way"
            and not tags.get("highway")  # tramvaj v ose silnice (jedna way) zůstává silnicí
        ):
            # Kolej v tunelu → jen pro ořez ZABAGED (sama se nekreslí).
            if _is_osm_tunnel(tags):
                rail_pts = _nodes_geometry_to_5514(el.get("geometry"))
                if len(rail_pts) >= 2:
                    rail_tunnels.append((rail_pts, (tags.get("railway") or "").lower()))
                continue
            # V Česku kreslí koleje ZABAGED; mimo Česko jde kolej na povrchu do kresby (``OSM_RAIL_LINE_KINDS``).
            if _cz_process() or (tags.get("railway") or "").lower() not in OSM_RAIL_LINE_KINDS:
                continue
        # Metro do podkladu nepatří (ani jako cesta, ani jako objekt).
        railway = (tags.get("railway") or "").lower()
        if railway in {"subway", "subway_entrance"}:
            skipped += 1
            continue
        # power=tower/pole – jen podklady pro DashPoint, ne samostatný symbol.
        if (tags.get("power") or "").lower() in {"tower", "pole"}:
            continue
        el_geom = "node" if el.get("type") == "node" else "way"
        if el.get("type") == "relation":
            el_geom = "way"
        classified = classify_osm_feature(tags, geom=el_geom)
        if el.get("type") != "node":
            from app.pipeline.playground_equipment import is_private_garden_tags

            leisure_tag = (tags.get("leisure") or "").lower()
            if leisure_tag == "swimming_pool":
                private_pools.extend(osm_area_polygons_5514(el))
            elif is_private_garden_tags(tags):
                private_gardens.extend(osm_area_polygons_5514(el))
        if el.get("type") != "node" and (tags.get("natural") or "").lower() in SAND_NATURAL and not _cz_process():
            sand_areas.extend(osm_area_polygons_5514(el))
        if el.get("type") != "node" and is_natural_cover(tags):
            cover_kind = (tags.get("landuse") or "").lower()
            if cover_kind not in NATURAL_COVER_LANDUSE:
                cover_kind = (tags.get("natural") or "").lower()
            natural_cover.extend((rings, cover_kind) for rings in osm_area_polygons_5514(el))
            if not classified and not tags.get("highway"):
                continue
        if classified:
            kind, _code = classified
            if kind in _BENCH_KINDS and not include_benches:
                skipped += 1
                continue
            if kind in _LAMP_KINDS and not include_lamps:
                skipped += 1
                continue
            if kind in _PLAYGROUND_EQUIPMENT_KINDS and not include_playground_equipment:
                skipped += 1
                continue
            if kind in _PRIORITY_KINDS and not osm_priority and not (
                kind in OSM_ZABAGED_POINT_KINDS_ABROAD and not _cz_process()
            ):
                skipped += 1
                continue
            if (
                objects_basic_only
                and kind in _OPTIONAL_OBJECT_KINDS
                and kind not in OSM_BASIC_OBJECT_KINDS
            ):
                skipped += 1  # sprint ve výchozím režimu: jen základní sada objektů
                continue
            if kind in _LINE_FEATURE_KINDS and el.get("type") == "relation":
                # Multipolygon areál → plot/zeď jen po outer (ne díry).
                code = classified[1]
                lines = osm_perimeter_lines_5514(el)
                if not lines:
                    skipped += 1
                    continue
                for pts in lines:
                    features.append(
                        {
                            "type": "Feature",
                            "properties": {
                                "source": "osm",
                                "kind": kind,
                                "oom_code": code,
                            },
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [[x, y] for x, y in pts],
                            },
                        }
                    )
                continue
            if kind in _CLOSED_AREA_KINDS:
                buf = (
                    PLATFORM_LINE_HALF_WIDTH_M if kind == "platform" else None
                )
                polygons = osm_area_polygons_5514(el, buffer_line_m=buf)
                if not polygons:
                    skipped += 1
                    continue
                code = classified[1]
                # area:highway / pěší zóna zůstává plochou (reálná šířka 501 + okraj).
                # Dedup proti souběžné linii: clip/potlačení chodníku u plochy
                # (``path_cut_zone`` / ``osm_paved_beside_geometry``), ne převod na střednici.
                props_area: dict = {"source": "osm", "kind": kind, "oom_code": code}
                if kind == "playground" and tags.get("name"):
                    props_area["name"] = tags.get("name")  # dopravní hřiště nemá herní prvky
                if kind == "playground" and tags.get("access"):
                    props_area["access"] = str(tags.get("access")).lower()  # soukromé hřiště bez herních prvků
                structure = paved_area_structure(tags) if kind in _PAVED_AREA_KINDS else None
                if structure:
                    props_area["structure"] = structure  # most / tunel se s okolními plochami neslučuje
                for rings in polygons:
                    coords = [[[x, y] for x, y in ring] for ring in rings]
                    features.append(
                        {
                            "type": "Feature",
                            "properties": dict(props_area),
                            "geometry": {"type": "Polygon", "coordinates": coords},
                        }
                    )
                continue
            feat = osm_feature_to_5514(el)
            if feat is None:
                skipped += 1
                continue
            kind, code, pts = feat
            closed = len(pts) >= 3 and pts[0] == pts[-1]
            if kind in _LINE_FEATURE_KINDS and len(pts) >= 2:
                geometry = {
                    "type": "LineString",
                    "coordinates": [[x, y] for x, y in pts],
                }
            elif closed and kind not in _POINT_FEATURE_KINDS:
                coords = [[x, y] for x, y in pts]
                geometry = {"type": "Polygon", "coordinates": [coords]}
            else:
                x, y = pts[0]
                geometry = {"type": "Point", "coordinates": [x, y]}
            props: dict = {
                "source": "osm",
                "kind": kind,
                "oom_code": code,
            }
            if kind == "barrier_point":
                props["barrier"] = (tags.get("barrier") or "").lower()  # sprint brány a sloupky nekreslí
            if kind == "wall":
                # Mimo Česko oplocuje i zeď (``dtm_import.osm_enclosure_wall_lines``); opěrná zeď a hradba ne.
                props["barrier"] = (tags.get("barrier") or "").lower()
                if tags.get("wall"):
                    props["wall"] = str(tags.get("wall")).lower()
            if kind == "water_tower" and (tags.get("man_made") or "").lower() in OSM_TOWERS_ABROAD:
                props["tower"] = (tags.get("man_made") or "").lower()  # věž mimo Česko: v budově se nekreslí
            if kind == "playground_equipment":
                props["playground"] = (tags.get("playground") or "").lower()  # výběr při generalizaci
            elif kind == "playground":
                if tags.get("name"):
                    props["name"] = tags.get("name")
                if tags.get("access"):
                    props["access"] = str(tags.get("access")).lower()
            if kind in {"power_line", "power_line_major"} and len(pts) >= 2:
                dash = _dash_indices_near_supports(pts, power_supports)
                if dash:
                    props["dash_indices"] = dash
            features.append(
                {
                    "type": "Feature",
                    "properties": props,
                    "geometry": geometry,
                }
            )
            continue
        if el.get("type") == "relation":
            skipped += 1
            continue
        pts = osm_way_to_5514(
            el, allow_sidewalk=allow_sidewalk, highways=highways
        )
        if pts is None:
            skipped += 1
            continue
        hw = ((el.get("tags") or {}).get("highway") or "").lower()
        if not hw and _is_boardwalk(tags):
            hw = "footway"
        if allow_sidewalk:
            hw = sprint_line_highway(
                tags,
                hw,
                all_footways_as_sidewalk=all_footways_as_sidewalk,
            )
        elif not hw:
            hw = "path"
        # Šířka silnice / track podle lanes + surface (road_1..4, track_*).
        hw = refine_path_highway(tags, hw)
        if is_covered_passage(tags):
            covered_passages.append(list(pts))
        # Krátké lávky (bridge=yes) – zachovej typ cesty pro sprint značku.
        if _is_osm_bridge(tags):
            hw = bridge_highway(hw or "path")
        elif _is_osm_tunnel(tags) and not _is_track_cutting(tags):
            hw = tunnel_highway(hw or "path")
            if (tags.get("highway") or "").lower() in WALK_TUNNEL_BASES:
                walk_tunnels.append(list(pts))
        # Uzavřená pěší zóna i bez area=yes → zpevněná plocha (ne střednicová pěšina).
        # Kontrola podle tagů – sprint_line_highway už pedestrian přemapuje na sidewalk.
        if (tags.get("highway") or "").lower() == "pedestrian" and len(pts) >= 3:
            ring = list(pts)
            if ring[0] != ring[-1]:
                if math.hypot(ring[0][0] - ring[-1][0], ring[0][1] - ring[-1][1]) < 1.5:
                    ring = ring[:-1] + [ring[0]]
                else:
                    ring = []
            if len(ring) >= 4 and ring[0] == ring[-1]:
                ped_props: dict = {"source": "osm", "kind": "pedestrian_area", "oom_code": "501"}
                if paved_area_structure(tags):
                    ped_props["structure"] = paved_area_structure(tags)
                features.append(
                    {
                        "type": "Feature",
                        "properties": ped_props,
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[x, y] for x, y in ring]],
                        },
                    }
                )
                continue
        osm_items.append((pts, hw))
        if not is_bridge_highway(hw) and not is_tunnel_highway(hw) and len(pts) >= 2:
            path_surfaces.append(
                {
                    "type": "Feature",
                    "properties": {"surface": path_surface_class(tags), "road": path_draw_highway(hw).startswith("road_")},
                    "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in pts]},
                }
            )
        _rb = (tags.get("junction") or "").lower() == "roundabout"
        if ((tags.get("oneway") or "").lower() == "yes" or _rb) and path_draw_highway(hw).startswith("road_") and len(pts) >= 2:
            oneway_roads.append(
                {
                    "type": "Feature",
                    "properties": {
                        "source": "osm",
                        "highway": hw,
                        "name": tags.get("name") or "",
                        "roundabout": _rb,
                        "lanes": tags.get("lanes") or "",
                    },
                    "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in pts]},
                }
            )
        if is_bike_allowed(tags) and path_draw_highway(hw) in BIKE_SHARED_BASES:
            bike_lines.append(list(pts))
        if _is_paved_surface(tags):
            paved_walk_lines.append(list(pts))
    # Úseky téže cesty rozdělené v OSM (např. jiný chodník) → jedna linie.
    osm_items, merged_split_ways = merge_osm_items_same_class(osm_items)
    if merged_split_ways and log:
        log(f"OSM cesty: {merged_split_ways} rozdělených úseků spojeno do souvislých linií")
    # Souběžné pěší zóny (dvě linie vedle sebe) → jedna zpevněná plocha s okrajem.
    _buildings = []
    try:
        from shapely.geometry import shape as _shape

        for _f in features:
            if (_f.get("properties") or {}).get("kind") in _OSM_BUILDING_KINDS and (_f.get("geometry") or {}).get("type") == "Polygon":
                _g = _shape(_f["geometry"])
                _buildings.append(_g if _g.is_valid else _g.buffer(0))
    except (ImportError, ValueError, TypeError):
        _buildings = []
    corridor_axes: list = []
    corridor_pairs: list = []
    osm_items, ped_corridors = merge_parallel_pedestrian_to_areas(
        osm_items, paved_lines=paved_walk_lines, buildings=_buildings, axes_out=corridor_axes, pairs_out=corridor_pairs
    )
    for rings in ped_corridors:
        features.append(
            {
                "type": "Feature",
                "properties": {"source": "osm", "kind": "pedestrian_area", "oom_code": "501"},
                "geometry": {"type": "Polygon", "coordinates": [[[x, y] for x, y in ring] for ring in rings]},
            }
        )
    if ped_corridors and log:
        log(f"OSM pěší zóny: {len(ped_corridors)} koridorů z paralelních linií sloučeno do plochy 501")
    features = merge_adjacent_pedestrian_area_features(features)
    zabaged_lines: list[list[tuple[float, float]]] = []
    if zabaged_clean and zabaged_clean.is_file():
        # Stejný dedup pro všechny disciplíny: OSM > Pesina/Cesta (Ulice zůstává).
        dedup_layers = ZABAGED_PATH_LAYERS_PRIORITY
        zabaged_lines = _zabaged_path_lines(
            zabaged_clean, log=log, layers=dedup_layers
        )
        if log:
            log(f"OSM dedup (OSM > Pesina/Cesta): {len(zabaged_lines)} ZABAGED linií")
        if not zabaged_lines and log:
            log(
                "OSM dedup: varování – ZABAGED ZIP je, ale 0 cestovních linií; "
                "OSM pěšiny se neoříznou proti ZABAGED"
            )

    # 1. Varianta OSM: všechny cesty vč. silnic, bez ořezu proti ZABAGED
    #    i bez OSM×OSM dedupu (ten je jen u kombinace – jinak krátká lávka
    #    u delšího tracku zmizí, Motol way/551847479).
    kept_osm = [
        (pts, hw)
        for pts, hw in osm_items
        if polyline_length(pts) >= path_min_length_m(hw)
    ]
    dropped_short_osm = len(osm_items) - len(kept_osm)

    # 2. Varianta MIXED: pěšiny + lávky + zpevněné silnice (road_2..4),
    #    ořez proti ZABAGED Ulice + OSM×OSM širší>užší.
    # sidewalk / cycleway_paved / road_* vznikají až refine.
    osm_items_mixed = [
        (pts, hw) for pts, hw in osm_items if keep_highway_in_mixed(hw)
    ]
    kept_mixed, dropped_mixed = filter_osm_items_against_zabaged(osm_items_mixed, zabaged_lines)
    kept_mixed, dropped_self_mixed = dedup_osm_prefer_wider(kept_mixed)
    dropped_mixed += dropped_self_mixed

    # Priorita OSM: OSM plochy (voda, parkoviště) se nezahazují kvůli ZABAGED;
    # naopak ZABAGED polygon pod / menší než OSM plocha se vynechá při sestavení
    # mapy (viz ``osm_priority_area_geometries`` a ``build_zabaged_object_parts``).
    dropped_areas = 0
    if log:
        by_hw: dict[str, int] = defaultdict(int)
        for _pts, hw in kept_mixed:
            by_hw[hw] += 1
        summary = ", ".join(f"{k}={v}" for k, v in sorted(by_hw.items())) or "—"
        log(
            f"OSM cesty (mix): {len(kept_mixed)} ponecháno ({summary}), "
            f"{dropped_mixed} duplicit/krátkých"
            + (f" (z toho {dropped_self_mixed} OSM×OSM širší>užší)" if dropped_self_mixed else "")
            + f", {skipped} přeskočeno (tag)"
        )
        log(
            f"OSM cesty (jen OSM): {len(kept_osm)} ponecháno "
            f"(bez ZABAGED/OSM×OSM dedup"
            + (f", {dropped_short_osm} krátkých" if dropped_short_osm else "")
            + ")"
        )
        by_feat: dict[str, int] = defaultdict(int)
        for feat in features:
            by_feat[str((feat.get("properties") or {}).get("kind") or "?")] += 1
        if features or dropped_areas:
            feat_summary = (
                ", ".join(f"{k}={v}" for k, v in sorted(by_feat.items())) or "—"
            )
            extra = (
                f", {dropped_areas} ploch oříznuto (ZABAGED priorita)"
                if dropped_areas
                else ""
            )
            log(f"OSM objekty: {len(features)} ({feat_summary}){extra}")
    
    dest_dir = work_dir / "osm_paths"
    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "bridge_decks.geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"source": "osm", "man_made": "bridge"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[x, y] for x, y in ring]],
                        },
                    }
                    for ring in bridge_decks
                ],
            }
        ),
        encoding="utf-8",
    )
    
    def write_geojson(kept_list, filename):
        gj = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"source": "osm", "highway": hw},
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[x, y] for x, y in line],
                    },
                }
                for line, hw in kept_list
            ],
        }
        (dest_dir / filename).write_text(json.dumps(gj), encoding="utf-8")

    write_geojson(kept_mixed, "paths_mixed.geojson")
    (dest_dir / "bike_paths.geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"source": "osm", "bike": True}, "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in line]}}
                    for line in bike_lines
                    if len(line) >= 2
                ],
            }
        ),
        encoding="utf-8",
    )
    write_geojson(kept_osm, "paths_osm.geojson")
    (dest_dir / ONEWAY_ROADS_NAME).write_text(
        json.dumps({"type": "FeatureCollection", "features": oneway_roads}), encoding="utf-8"
    )
    (dest_dir / CORRIDOR_AXES_NAME).write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "source": "osm",
                            "highway": hw,
                            # Původní čáry koridoru (``corridor_axis_features``).
                            "lines": [{"highway": l_hw, "coordinates": [[x, y] for x, y in l_pts]} for l_pts, l_hw in pair],
                        },
                        "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in line]},
                    }
                    for (line, hw), pair in zip(corridor_axes, corridor_pairs)
                ],
            }
        ),
        encoding="utf-8",
    )
    # Lávky i do režimu jen-ZABAGED (krátké OSM bridge často v ČÚZK chybí).
    write_geojson(
        [(pts, hw) for pts, hw in kept_osm if is_bridge_highway(hw)],
        "paths_bridges.geojson",
    )
    # Zpětná kompatibilita (např. pro testy)
    write_geojson(kept_mixed, "paths.geojson")

    # OSM budovy: v features.geojson (auto OOM) i buildings.geojson (SHP do osm/).
    building_feats = [
        f
        for f in features
        if str((f.get("properties") or {}).get("kind") or "") in _OSM_BUILDING_KINDS
    ]
    (dest_dir / "buildings.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": building_feats}),
        encoding="utf-8",
    )

    (dest_dir / RAIL_TUNNELS_NAME).write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"source": "osm", "railway_tunnel": True, "railway": kind},
                     "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in pts]}}
                    for pts, kind in rail_tunnels
                ],
            }
        ),
        encoding="utf-8",
    )
    (dest_dir / WALK_TUNNELS_NAME).write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"source": "osm", "walk_tunnel": True},
                     "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in pts]}}
                    for pts in walk_tunnels
                ],
            }
        ),
        encoding="utf-8",
    )
    (dest_dir / COVERED_PASSAGES_NAME).write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"source": "osm", "covered": True},
                     "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in pts]}}
                    for pts in covered_passages
                ],
            }
        ),
        encoding="utf-8",
    )
    (dest_dir / NATURAL_COVER_NAME).write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "properties": {"source": "osm", "natural_cover": True, "cover": cover},
                     "geometry": {"type": "Polygon", "coordinates": [[[x, y] for x, y in ring] for ring in rings]}}
                    for rings, cover in natural_cover
                ],
            }
        ),
        encoding="utf-8",
    )
    if not _cz_process():
        (dest_dir / SAND_AREAS_NAME).write_text(
            json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "properties": {"source": "osm"},
                         "geometry": {"type": "Polygon", "coordinates": [[[x, y] for x, y in ring] for ring in rings]}}
                        for rings in sand_areas
                    ],
                }
            ),
            encoding="utf-8",
        )
    (dest_dir / PATH_SURFACES_NAME).write_text(
        json.dumps({"type": "FeatureCollection", "features": path_surfaces}),
        encoding="utf-8",
    )
    if include_playground_equipment:
        from app.pipeline.playground_equipment import mark_private_playgrounds

        mark_private_playgrounds(features, private_gardens, private_pools)
    features.extend(sea_features(elements, crop_bounds_5514(*fetch_bbox)))
    features = clip_waterways_by_water(features)
    features = drop_towers_in_buildings(features)
    feat_out = dest_dir / "features.geojson"
    feat_out.write_text(
        # ``playground_equipment``: herní prvky byly v dotazu (sprint je doplní detekcí; starší joby bez klíče ne).
        json.dumps(
            {"type": "FeatureCollection", "playground_equipment": bool(include_playground_equipment), "features": features}
        ),
        encoding="utf-8",
    )


# Ruční skládání mapy (jako zabaged/): kind → (stem SHP, popis, výchozí ISOM kód).
OSM_MANUAL_LAYER_SPECS: dict[str, tuple[str, str, str]] = {
    "water_well": ("OSM_studny", "studny / kašny", "311"),
    "spring": ("OSM_prameny", "prameny", "312"),
    "water_body": ("OSM_voda", "vodní plochy", "301"),
    "waterway": ("OSM_vodni_toky", "vodní toky", OSM_WATERWAY_CODE),
    "rail_line": ("OSM_zeleznice", "železnice", "509"),
    "tram_line": ("OSM_tramvaje", "tramvaje", "509"),
    "fountain": ("OSM_kasny", "kašny (301.1)", "301.1"),
    "farmland": ("OSM_orna", "obdělávaná půda", "412"),
    "orchard": ("OSM_sady", "sady (413)", "413"),
    "vineyard": ("OSM_vinice", "vinice (414)", "414"),
    "garden": ("OSM_zahrady", "zahrady (oliva)", "520"),
    "playground": ("OSM_hriste", "hřiště (zpevněná)", "501"),
    "pitch": ("OSM_sport", "sportoviště (zpevněná)", "501"),
    "pitch_open": ("OSM_sport_trava", "sportoviště travnaté (401)", "401"),
    "pedestrian_area": ("OSM_pesi_zony", "pěší zóny (zpevněná)", "501"),
    "parking": ("OSM_parkoviste", "parkoviště (zpevněná)", "501"),
    "platform": ("OSM_nastupiste", "nástupiště (zpevněná)", "501"),
    "playground_equipment": ("OSM_herni_prvky", "herní prvky", "531"),
    "wetland": ("OSM_mokrad", "mokřad", "308"),
    "wetland_indistinct": ("MTK_soistuma", "zamokřená půda (Maastotietokanta)", "310"),
    "sand": ("OSM_pisek", "pláž, písek, bahno a přílivová zóna (213)", "213"),
    "cliff_mtk": ("MTK_jyrkanne", "skalní stěny (Maastotietokanta)", "201"),
    "cave_entrance": ("OSM_jeskyne", "vstup do jeskyně", "203.2"),
    # Jen podklad (ne v auto .omap) – skály ve výstupu jsou LiDAR 206.
    "cliff": ("OSM_skaly_linie", "skála / sráz OSM (podklad)", "201"),
    "bare_rock": ("OSM_skaly", "holá skála / bare rock OSM", "214"),
    "scree": ("OSM_sutina", "sutina OSM (podklad)", "206"),
    "fence": ("OSM_ploty", "ploty", "516"),
    "wall": ("OSM_zdi", "zdi", "513"),
    "hedge": ("OSM_zive_ploty", "živé ploty", "416"),
    "power_line": ("OSM_vedeni", "elektrické vedení", "510"),
    "power_line_major": ("OSM_vedeni_velke", "velké elektrické vedení", "511"),
    "shelter": ("OSM_pristresky", "přístřešky", "522"),
    "memorial": ("OSM_pomniky", "pomníky", "526"),
    "landmark_tree": ("OSM_stromy", "významné stromy", "417"),
    "tree_row": ("OSM_aleje", "aleje (stromořadí)", "418"),
    "water_tower": ("OSM_veze", "vodojemy / vysoké věže", "524"),
    "aerialway": ("OSM_lanovky", "lanovky a vleky", "510"),
    "boulder": ("OSM_balvany", "balvany", "204"),
    "hunting_stand": ("OSM_posedy", "posedy", "531"),
    "info_board": ("OSM_tabule", "informační tabule", "531"),
    "guidepost": ("OSM_rozcestniky", "rozcestníky", "531"),
    "bench": ("OSM_lavicky", "lavičky", "531"),
    "lamp": ("OSM_lampy", "lampy", "530"),
    "picnic_table": ("OSM_stoly", "stoly", "531"),
    "firepit": ("OSM_ohniste", "ohniště", "531"),
    "barrier_point": ("OSM_brany", "brány / sloupky", "531"),
    "fitness": ("OSM_fitness", "fitness", "531"),
}


def _shapefile_nlt(features: list[dict]) -> str:
    types = {
        str((f.get("geometry") or {}).get("type") or "")
        for f in features
        if f.get("geometry")
    }
    types.discard("")
    if types <= {"Point", "MultiPoint"}:
        return "POINT"
    if types <= {"LineString", "MultiLineString"}:
        return "LINESTRING"
    if types <= {"Polygon", "MultiPolygon"}:
        return "POLYGON"
    return "GEOMETRY"


def _props_for_shapefile(props: dict | None) -> dict:
    """DBF/SHP nezná IntegerList – seznamy (dash_indices) → CSV string."""
    out: dict = {}
    for key, val in (props or {}).items():
        if isinstance(val, (list, tuple)):
            out[key] = ",".join(str(v) for v in val)
        elif isinstance(val, dict):
            continue
        elif val is None:
            continue
        else:
            out[key] = val
    return out


def _geojson_to_shapefile(
    features: list[dict],
    dest_shp: Path,
    *,
    nlt: str,
    log=None,
    label: str = "OSM",
) -> bool:
    """Zapíše Feature list do SHP (EPSG:5514). Při chybě/ogr2ogr vrátí False."""
    if not features:
        return False
    ogr2ogr = which_tool("ogr2ogr")
    if not ogr2ogr:
        if log:
            log(f"{label}→SHP: chybí ogr2ogr")
        return False
    dest_shp.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="osm_shp_"))
    try:
        safe_feats = [
            {
                **feat,
                "properties": _props_for_shapefile(feat.get("properties")),
            }
            for feat in features
            if isinstance(feat, dict)
        ]
        if not safe_feats:
            return False
        gj_path = stage / "layer.geojson"
        gj_path.write_text(
            json.dumps({"type": "FeatureCollection", "features": safe_feats}),
            encoding="utf-8",
        )
        staged = stage / dest_shp.name
        cmd = [
            ogr2ogr,
            "-f",
            "ESRI Shapefile",
            "-overwrite",
            "-s_srs",
            CRS_LABEL,
            "-t_srs",
            CRS_LABEL,
            "-lco",
            "ENCODING=UTF-8",
            "-mapFieldType",
            "IntegerList=String,RealList=String,StringList=String",
            "-nlt",
            nlt,
            str(staged),
            str(gj_path),
        ]
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            env=gis_subprocess_env(ogr2ogr),
        )
        if result.returncode != 0 or not staged.is_file():
            err = (result.stderr or result.stdout or "ogr2ogr failed").strip()
            if log:
                log(f"{label}→SHP: ogr2ogr selhal ({err[:200]})")
            return False
        write_prj(staged)
        for path in stage.iterdir():
            if path.suffix.lower() in {".shp", ".shx", ".dbf", ".prj", ".cpg"}:
                shutil.copy2(path, dest_shp.parent / path.name)
        return dest_shp.is_file()
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def write_osm_buildings_shapefile(
    work_dir: Path,
    *,
    log=None,
) -> Path | None:
    """Převede ``osm_paths/buildings.geojson`` na SHP pro import v OOM (CRT dialog)."""
    gj = work_dir / "osm_paths" / "buildings.geojson"
    if not gj.is_file():
        return None
    try:
        data = json.loads(gj.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    feats = list(data.get("features") or [])
    if not feats:
        return None
    # Stejné skládání budov jako v .omap: budovy z DTM mají přednost, OSM jen bez protějšku.
    from app.pipeline.dtm_import import dtm_owns_buildings, merge_dtm_buildings

    if dtm_owns_buildings(work_dir):
        feats = merge_dtm_buildings(work_dir, feats)
    dest_dir = work_dir / "osm_paths" / "manual"
    shp = dest_dir / "OSM_budovy.shp"
    ok = _geojson_to_shapefile(
        feats, shp, nlt="POLYGON", log=log, label="OSM budovy"
    )
    if ok and log:
        log(f"OSM budovy→SHP: {len(feats)} polygonů → osm_paths/manual/")
    return shp if ok else None


def write_osm_manual_shapefiles(
    work_dir: Path,
    *,
    log=None,
) -> int:
    """SHP vrstvy pro ruční skládání mapy (obdoba zabaged/).

    Cesty, objekty (posedy, studny, …) a budovy → ``osm_paths/manual/`` (+ budovy/).
    """
    dest = work_dir / "osm_paths" / "manual"
    dest.mkdir(parents=True, exist_ok=True)
    log_step(log, "Ukládám ruční OSM vrstvy do shapefile (import do mapy)")
    written = 0

    paths_gj = work_dir / "osm_paths" / "paths_osm.geojson"
    if not paths_gj.is_file():
        paths_gj = work_dir / "osm_paths" / "paths.geojson"
    if paths_gj.is_file():
        try:
            pdata = json.loads(paths_gj.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pdata = {}
        pfeats = list(pdata.get("features") or [])
        if pfeats and _geojson_to_shapefile(
            pfeats,
            dest / "OSM_cesty.shp",
            nlt="LINESTRING",
            log=log,
            label="OSM cesty",
        ):
            written += 1

    feat_gj = work_dir / "osm_paths" / "features.geojson"
    by_kind: dict[str, list[dict]] = defaultdict(list)
    if feat_gj.is_file():
        try:
            fdata = json.loads(feat_gj.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            fdata = {}
        for feat in fdata.get("features") or []:
            kind = str((feat.get("properties") or {}).get("kind") or "")
            if not kind or kind in _OSM_BUILDING_KINDS:
                continue
            by_kind[kind].append(feat)

    for kind, feats in sorted(by_kind.items()):
        spec = OSM_MANUAL_LAYER_SPECS.get(kind)
        stem = spec[0] if spec else f"OSM_{kind}"
        nlt = _shapefile_nlt(feats)
        if _geojson_to_shapefile(
            feats,
            dest / f"{stem}.shp",
            nlt=nlt,
            log=log,
            label=f"OSM {kind}",
        ):
            written += 1

    if write_osm_buildings_shapefile(work_dir, log=log):
        written += 1

    readme = dest / "README.txt"
    lines = [
        "OSM vrstvy pro ruční skládání mapy (obdoba zabaged/)",
        "====================================================",
        "",
        "Importuj vybrané SHP do OOM (File → Importovat…) a přiřaď symbol.",
        "Většina objektů je i v .omap; sem patří pro volné poskládání / doladění.",
        f"OSM_skaly (bare_rock) → {describe_code('214')} v auto .omap; OSM_skaly_linie / "
        f"OSM_sutina: jen podklad (skály = LiDAR {describe_code('206')}).",
        "",
        "Vrstva              Typ        Doporučený symbol (les/sprint; MTBO se liší)",
        "-----              ---        ---------------------------------------------",
        f"OSM_cesty          linie      {describe_code('506')} (pěšina) / silnice dle highway",
        f"OSM_budovy         polygony   {describe_code('521')} (les/sprint) nebo 526 (MTBO)",
    ]
    for kind, feats in sorted(by_kind.items()):
        spec = OSM_MANUAL_LAYER_SPECS.get(kind)
        if spec:
            stem, desc, code = spec
        else:
            stem, desc, code = f"OSM_{kind}", kind, "?"
        nlt = _shapefile_nlt(feats)
        geom = {"POINT": "body", "LINESTRING": "linie", "POLYGON": "polygony"}.get(
            nlt, "smíšené"
        )
        lines.append(f"{stem:<18} {geom:<10} {describe_code(code)}  ({desc})")
    lines.append("")
    lines.append(f"Souřadnice: {CRS_LABEL}.")
    lines.append("")
    readme.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if log:
        log(f"OSM ruční vrstvy: {written} SHP → osm_paths/manual/")
    return written


def bridge_deck_geometry(work_dir: Path, *, margin_m: float = 0.5):
    """Plocha mostovek (lávky, silnice, … s ``bridge=*``) jako Shapely geometrie.

    Šířka podle kresby cesty + malá rezerva. Slouží k vystřižení vodní plochy
    pod mostem: voda (modrá) má v ISSprOM vyšší prioritu než výplň zpevněných
    ploch, takže by most přes řeku překryla. None, když žádný most není.
    """
    try:
        from shapely.geometry import LineString, Polygon
        from shapely.ops import unary_union
    except ImportError:
        return None
    decks = []
    outlines = work_dir / "osm_paths" / "bridge_decks.geojson"
    if outlines.is_file():
        try:
            for feat in json.loads(outlines.read_text(encoding="utf-8")).get("features") or []:
                rings = (feat.get("geometry") or {}).get("coordinates") or []
                if rings and len(rings[0]) >= 4:
                    poly = Polygon(rings[0], rings[1:])
                    if not poly.is_valid:
                        poly = poly.buffer(0)
                    decks.append(poly.buffer(margin_m))
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    for name in ("paths_osm.geojson", "paths_mixed.geojson", "paths.geojson"):
        gj_path = work_dir / "osm_paths" / name
        if gj_path.is_file():
            break
    else:
        gj_path = None
    try:
        data = (
            json.loads(gj_path.read_text(encoding="utf-8")) if gj_path else {}
        )
    except (OSError, json.JSONDecodeError):
        data = {}
    for feat in data.get("features") or []:
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if not is_bridge_highway(hw) or is_tunnel_highway(hw):
            continue
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if len(coords) < 2:
            continue
        decks.append(
            LineString(coords).buffer(
                drawn_width_m(hw) / 2.0 + margin_m, cap_style="flat"
            )
        )
    try:  # mostovky z DTM kraje (sprint kreslí mosty z DTM; voda pod nimi se vystřihne)
        from app.pipeline.dtm_import import deck_footprint_geometry

        dtm_foot = deck_footprint_geometry(work_dir)
        if dtm_foot is not None and not dtm_foot.is_empty:
            decks.append(dtm_foot.buffer(margin_m))
    except Exception:
        pass
    return unary_union(decks) if decks else None


def osm_water_area_geometry(work_dir: Path):
    """Vodní plochy z OSM (``water_body``) jako Shapely geometrie, nebo None.

    Slouží k tomu, aby se tok (ZABAGED VodniTok → 306) nekreslil pod vodní
    plochou 301.x.
    """
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union
    except ImportError:
        return None
    gj_path = work_dir / "osm_paths" / "features.geojson"
    if not gj_path.is_file():
        return None
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    polys = []
    for feat in data.get("features") or []:
        if (feat.get("properties") or {}).get("kind") != "water_body":
            continue
        geom = feat.get("geometry") or {}
        rings = geom.get("coordinates") or []
        if geom.get("type") != "Polygon" or not rings or len(rings[0]) < 4:
            continue
        poly = Polygon(rings[0], rings[1:])
        polys.append(poly if poly.is_valid else poly.buffer(0))
    return unary_union(polys) if polys else None


# ZABAGED vrstva → druh OSM plochy, která ji při překryvu přebíjí (priorita OSM).
OSM_PRIORITY_AREA_LAYERS: dict[str, str] = {
    "VodniPlocha": "water_body",
    "ParkovisteOdpocivka": "parking",
}
# Bodové ZABAGED objekty se stejným OSM objektem do ``OSM_PRIORITY_POINT_NEAR_M`` se nekreslí (OSM je základ;
# kříž / pomník / strom by jinak byl dvakrát vedle sebe). Maska = okolí OSM bodů téhož druhu.
OSM_PRIORITY_POINT_LAYERS: dict[str, str] = {
    "KrizSloupKulturnihoVyznamu": "memorial",
    "MohylaPomnikNahrobek": "memorial",
    "VyznamnyStromLesik": "landmark_tree",
}
OSM_PRIORITY_POINT_NEAR_M = 10.0
# ZABAGED plocha, která ustoupí jinému krytu z OSM / DTM (les, křoviny, louka, pole), když ji nepotvrzuje zahrada / sad.
ZABAGED_COVER_YIELD_LAYERS = ("OvocnySadZahrada",)
OSM_OTHER_COVER = frozenset({"forest", "wood", "scrub", "heath", "wetland", "meadow", "grassland", "farmland"})
OSM_GARDEN_COVER = frozenset({"orchard", "vineyard"})


def with_aopk_tree_priority(areas: dict, aopk_points: list[tuple[float, float]]) -> dict:
    """K masce ZABAGED stromů (``VyznamnyStromLesik``) přidá okolí památných stromů AOPK (``OSM_PRIORITY_POINT_NEAR_M``)."""
    if not aopk_points:
        return areas
    try:
        from shapely.geometry import Point
        from shapely.ops import unary_union
    except ImportError:
        return areas
    layer = "VyznamnyStromLesik"
    zone = unary_union([Point(x, y).buffer(OSM_PRIORITY_POINT_NEAR_M, 8) for x, y in aopk_points])
    prev = (areas or {}).get(layer)
    return {**(areas or {}), layer: zone if prev is None else unary_union([prev, zone])}


def rail_tunnel_geometry(work_dir: Path, layer: str | None = None):
    """Okolí (``RAIL_TUNNEL_NEAR_M``) OSM kolejí v tunelu jobu (shapely) nebo None (starší joby soubor nemají).

    S ``layer`` (vrstva ZABAGED) jen koleje druhu z ``RAIL_TUNNEL_KINDS_BY_LAYER``; kolej bez druhu (starší joby) vždy.
    """
    path = work_dir / "osm_paths" / RAIL_TUNNELS_NAME
    if not path.is_file():
        return None
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union

        feats = json.loads(path.read_text(encoding="utf-8")).get("features") or []
    except (ImportError, OSError, ValueError):
        return None
    lines = [
        LineString(f["geometry"]["coordinates"])
        for f in feats
        if (f.get("geometry") or {}).get("type") == "LineString" and len(f["geometry"].get("coordinates") or []) >= 2
        and (
            layer is None
            or not (f.get("properties") or {}).get("railway")
            or f["properties"]["railway"] in RAIL_TUNNEL_KINDS_BY_LAYER.get(layer, ())
        )
    ]
    return unary_union(lines).buffer(RAIL_TUNNEL_NEAR_M) if lines else None


def rail_tunnel_zones(work_dir: Path) -> dict:
    """{vrstva ZABAGED: okolí OSM kolejí v tunelu, které ji skryjí} (jen neprázdné) pro ``build_zabaged_object_parts``."""
    zones = {layer: rail_tunnel_geometry(work_dir, layer) for layer in RAIL_TUNNEL_KINDS_BY_LAYER}
    return {k: v for k, v in zones.items() if v is not None and not v.is_empty}


def osm_priority_area_geometries(work_dir: Path) -> dict:
    """{ZABAGED vrstva: Shapely sjednocení OSM ploch téhož druhu, u bodových vrstev okolí OSM bodů} (jen neprázdné)."""
    try:
        from shapely.geometry import Point, Polygon
        from shapely.ops import unary_union
    except ImportError:
        return {}
    gj_path = work_dir / "osm_paths" / "features.geojson"
    if not gj_path.is_file():
        return {}
    try:
        data = json.loads(gj_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    by_kind: dict[str, list] = defaultdict(list)
    near_pts: dict[str, list] = defaultdict(list)
    for feat in data.get("features") or []:
        kind = str((feat.get("properties") or {}).get("kind") or "")
        geom = feat.get("geometry") or {}
        if geom.get("type") == "Point" and kind in OSM_PRIORITY_POINT_LAYERS.values():
            x, y = (float(c) for c in (geom.get("coordinates") or [0, 0])[:2])
            near_pts[kind].append(Point(x, y).buffer(OSM_PRIORITY_POINT_NEAR_M, 8))
            continue
        rings = geom.get("coordinates") or []
        if geom.get("type") != "Polygon" or not rings or len(rings[0]) < 4:
            continue
        if kind not in OSM_PRIORITY_AREA_LAYERS.values():
            continue
        poly = Polygon(rings[0], rings[1:])
        by_kind[kind].append(poly if poly.is_valid else poly.buffer(0))
    out = {
        layer: unary_union(by_kind[kind])
        for layer, kind in OSM_PRIORITY_AREA_LAYERS.items()
        if by_kind.get(kind)
    }
    out.update(
        {layer: unary_union(near_pts[kind]) for layer, kind in OSM_PRIORITY_POINT_LAYERS.items() if near_pts.get(kind)}
    )
    return out


def zabaged_other_cover_geometries(work_dir: Path) -> dict:
    """{vrstva z ``ZABAGED_COVER_YIELD_LAYERS``: maska jiného krytu (OSM + DTM) mínus zahrady a sady} (jen neprázdné).

    Jiný kryt = OSM ``natural_cover.geojson`` s ``cover`` v ``OSM_OTHER_COVER`` (starší joby bez ``cover`` se ignorují)
    a DTM ``other_cover.json``; potvrzení = OSM sad / vinice / zahrada a DTM ``garden_cover.json``.
    """
    try:
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        from . import dtm_import
    except ImportError:
        return {}

    def _polys(rings_list) -> list:
        out = []
        for rings in rings_list:
            if not rings or len(rings[0]) < 4:
                continue
            poly = Polygon(rings[0], rings[1:])
            out.append(poly if poly.is_valid else poly.buffer(0))
        return out

    def _geojson(path: Path) -> list[dict]:
        try:
            return json.loads(path.read_text(encoding="utf-8")).get("features") or []
        except (OSError, ValueError):
            return []

    other: list = []
    confirm: list = []
    for feat in _geojson(work_dir / "osm_paths" / NATURAL_COVER_NAME):
        cover = (feat.get("properties") or {}).get("cover")
        geom = feat.get("geometry") or {}
        if geom.get("type") != "Polygon" or not cover:
            continue
        if cover in OSM_OTHER_COVER:
            other += _polys([geom.get("coordinates")])
        elif cover in OSM_GARDEN_COVER:
            confirm += _polys([geom.get("coordinates")])
    for feat in _geojson(work_dir / "osm_paths" / "features.geojson"):
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") == "garden" and geom.get("type") == "Polygon":
            confirm += _polys([geom.get("coordinates")])
    try:
        other += _polys(dtm_import._load_polygons_file(dtm_import.other_cover_path(work_dir)) or [])
        confirm += _polys(dtm_import._load_polygons_file(dtm_import.garden_cover_path(work_dir)) or [])
    except (OSError, ValueError):
        pass
    if not other:
        return {}
    mask = unary_union(other)
    if confirm:
        mask = mask.difference(unary_union(confirm))
    if mask.is_empty:
        return {}
    return {layer: mask for layer in ZABAGED_COVER_YIELD_LAYERS}


SEA_SIDE_PROBE_M = 0.5  # vzorek kousek vpravo / vlevo od pobřežní čáry


def sea_features(elements: list[dict], bounds: tuple[float, float, float, float]) -> list[dict]:
    """Moře ve výřezu jako plochy 301 z OSM ``natural=coastline`` (pevnina vlevo od směru čáry, moře vpravo).

    Obdélník výřezu se pobřežními čarami rozdělí na stěny; o každé rozhodne většina vzorků vpravo (moře) a vlevo
    (pevnina) od úseků pobřeží, které ji ohraničují. Bez pobřeží ve výřezu nic (celý výřez na moři se nekreslí).
    """
    try:
        from shapely.geometry import LineString, Point, box, mapping
        from shapely.ops import polygonize, unary_union
        from shapely.strtree import STRtree
    except ImportError:
        return []
    area = box(*bounds)
    lines = []
    for el in elements:
        if el.get("type") != "way" or ((el.get("tags") or {}).get("natural") or "").lower() != "coastline":
            continue
        pts = [
            wgs84_to_projected(float(g["lat"]), float(g["lon"]))
            for g in (el.get("geometry") or [])
            if isinstance(g, dict) and g.get("lat") is not None and g.get("lon") is not None
        ]
        if len(pts) >= 2:
            lines.append(LineString(pts))
    coast = [ln for ln in lines if ln.intersects(area)]
    if not coast:
        return []
    faces = list(polygonize(unary_union([area.boundary, *[ln.intersection(area) for ln in coast]])))
    if len(faces) < 2:
        return []
    tree = STRtree(faces)
    votes = [0] * len(faces)
    for ln in coast:
        cs = list(ln.coords)
        for (x0, y0), (x1, y1) in zip(cs, cs[1:]):
            dx, dy = x1 - x0, y1 - y0
            length = (dx * dx + dy * dy) ** 0.5
            if length < 2 * SEA_SIDE_PROBE_M:
                continue
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            if not area.contains(Point(mx, my)):
                continue
            nx, ny = dy / length * SEA_SIDE_PROBE_M, -dx / length * SEA_SIDE_PROBE_M  # vpravo od směru
            for px, py, vote in ((mx + nx, my + ny, 1), (mx - nx, my - ny, -1)):
                pt = Point(px, py)
                for i in tree.query(pt):
                    if faces[i].contains(pt):
                        votes[i] += vote
                        break
    out = []
    for face, vote in zip(faces, votes):
        if vote <= 0:
            continue
        geom = mapping(face)
        out.append({"type": "Feature", "properties": {"source": "osm", "kind": "water_body", "oom_code": "301",
                                                      "sea": True}, "geometry": geom})
    return out


TOWER_IN_BUILDING_M = 0.5


def drop_towers_in_buildings(feats: list[dict]) -> list[dict]:
    """Věž / stožár / komín z OSM (``props.tower``, jen mimo Česko) uvnitř budovy pryč – anténa na střeše, zvonice.

    Samostatná věž s vlastním obrysem budovy zůstává budovou (``_abroad_substitute_kind``).
    """
    towers = [i for i, f in enumerate(feats) if (f.get("properties") or {}).get("tower")]
    if not towers:
        return feats
    from shapely import STRtree
    from shapely.geometry import Point, shape

    bldgs = []
    for f in feats:
        geom = f.get("geometry") or {}
        if (f.get("properties") or {}).get("kind") in _OSM_BUILDING_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
            try:
                bldgs.append(shape(geom).buffer(TOWER_IN_BUILDING_M))
            except (ValueError, TypeError):
                continue
    if not bldgs:
        return feats
    tree = STRtree(bldgs)
    drop = set()
    for i in towers:
        pt = Point(feats[i]["geometry"]["coordinates"][:2])
        if any(bldgs[j].contains(pt) for j in tree.query(pt)):
            drop.add(i)
    return [f for i, f in enumerate(feats) if i not in drop]


def clip_waterways_by_water(feats: list[dict]) -> list[dict]:
    """Vodní toky (``waterway``) bez úseků uvnitř vodních ploch (``water_body``): řeka s obrysem je plocha 301."""
    try:
        from shapely.geometry import LineString, Polygon, mapping
        from shapely.ops import unary_union
    except ImportError:
        return feats
    polys = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") == "water_body" and geom.get("type") == "Polygon":
            rings = geom.get("coordinates") or []
            if rings and len(rings[0]) >= 4:
                poly = Polygon(rings[0], rings[1:])
                polys.append(poly if poly.is_valid else poly.buffer(0))
    if not polys:
        return feats
    water = unary_union(polys)
    out: list[dict] = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") != "waterway" or geom.get("type") != "LineString":
            out.append(feat)
            continue
        line = LineString(geom.get("coordinates") or [])
        if not line.intersects(water):
            out.append(feat)
            continue
        rest = line.difference(water)
        for piece in getattr(rest, "geoms", [rest]):
            if piece.geom_type == "LineString" and piece.length >= 1.0:
                out.append({**feat, "properties": dict(props), "geometry": mapping(piece)})
    return out


def cut_water_features_by_decks(feats: list[dict], deck) -> list[dict]:
    """Vodní plochy (``water_body``) bez mostovek – kus po kusu jako Polygon."""
    try:
        from shapely.geometry import Polygon
    except ImportError:
        return feats
    out: list[dict] = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") != "water_body" or geom.get("type") != "Polygon":
            out.append(feat)
            continue
        rings = geom.get("coordinates") or []
        if not rings or len(rings[0]) < 4:
            out.append(feat)
            continue
        try:
            poly = Polygon(rings[0], rings[1:])
            if not poly.is_valid:
                poly = poly.buffer(0)
            cut = poly.difference(deck)
        except Exception:
            out.append(feat)
            continue
        if cut.is_empty:
            continue
        pieces = list(cut.geoms) if hasattr(cut, "geoms") else [cut]
        for piece in pieces:
            if piece.geom_type != "Polygon" or piece.is_empty:
                continue
            new_rings = [[list(c) for c in piece.exterior.coords]] + [
                [list(c) for c in r.coords] for r in piece.interiors
            ]
            out.append(
                {**feat, "geometry": {"type": "Polygon", "coordinates": new_rings}}
            )
    return out


BRIDGE_EDGE_CODE = "512.100"
# Hrana se vede přes šířku křižované cesty (nejvýš tolik m po každé straně od křížení).
_BRIDGE_EDGE_MAX_HALF_M = 15.0
# Úhel křížení, pod kterým se cesty berou jako rovnoběžné (sin úhlu).
_BRIDGE_EDGE_MIN_SIN = 0.2
# Křížení blíž než tolik m ke konci lávky je její napojení na cestu (sdílí ``osm_bridge_decks.END_CLEAR_M``).
_BRIDGE_EDGE_END_CLEAR_M = 1.5


# Les a MTBO (1:7500–1:15000): chodník souběžný se silnicí se nekreslí (1,4 m je pod šířkou čáry).
# Zahazuje se čára chodníku, jejíž aspoň ``SIDEWALK_ROAD_SHARE`` délky leží do ``SIDEWALK_ROAD_NEAR_M`` m
# od osy silnice. Chodník / pěšina v parku mimo silnici zůstává.
SIDEWALK_ROAD_NEAR_M = 12.0
SIDEWALK_ROAD_SHARE = 0.7


# OSM lávka / most, který se s mostem z DTM překrývá aspoň tolik (m), patří DTM: nekreslí se uvnitř mostu a
# zpevněných ploch ani k ní OSM hrany 512.100 (viz ``build_dtm_bridge_parts``).
DTM_BRIDGE_OVERLAP_M = 5.0


def _line_overlap_m(coords: list, zone) -> float:
    """Délka (m) čáry uvnitř ``zone`` (shapely); 0 bez zóny."""
    if zone is None or len(coords) < 2:
        return 0.0
    from shapely.geometry import LineString

    return float(LineString(coords).intersection(zone).length)


def _line_in_zone(coords: list, zone) -> bool:
    """Leží aspoň 90 % délky čáry v ``zone`` (shapely)? Bez zóny nikdy."""
    if zone is None or len(coords) < 2:
        return False
    from shapely.geometry import LineString

    line = LineString(coords)
    return line.length > 0 and line.intersection(zone_index.local_zone(zone, line, 1.0)).length >= 0.9 * line.length


# Chodník těsně u zpevněné plochy (do tolika m od jejího okraje) se počítá jako chodník vedle silnice.
SIDEWALK_PARKING_NEAR_M = 3.0
# OSM zpevněné plochy, u kterých se v lese/MTBO potlačí souběžný chodník (ne hřiště / pitch).
SIDEWALK_BESIDE_PAVED_KINDS = frozenset({"parking", "pedestrian_area", "platform"})


def osm_parking_geometry(work_dir: Path):
    """OSM parkoviště (``kind == "parking"``) jako shapely plocha nebo None.

    Zůstává pro volající, kteří chtějí jen parkoviště; pro potlačení chodníku u zpevněných ploch
    použij ``osm_paved_beside_geometry``.
    """
    return osm_paved_beside_geometry(work_dir, kinds=frozenset({"parking"}))


def drawn_osm_parking_geometry(work_dir: Path, preset_id: str):
    """OSM parkoviště, která se v presetu opravdu kreslí (bez těch, která kreslí DTM), jako shapely plocha nebo None.

    Spojka silnice → parkoviště se nekreslí čárou, jen pruhem plochy (``extend_parking_by_links``); u parkoviště, které
    nahradilo parkoviště z DTM, by spojka zmizela úplně (Barrandov, revize skládání silnic 2026-11-05, chyba B).
    """
    from app.pipeline.dtm_import import dtm_area_preset, drop_osm_parking_covered_by_dtm

    if not dtm_area_preset(preset_id):
        return osm_parking_geometry(work_dir)
    try:
        from shapely.geometry import shape
        from shapely.ops import unary_union

        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (ImportError, OSError, ValueError):
        return None
    feats = [f for f in feats if (f.get("properties") or {}).get("kind") == "parking"]
    polys = []
    for feat in drop_osm_parking_covered_by_dtm(work_dir, feats) if feats else []:
        geom = feat.get("geometry") or {}
        if geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            polys.append(g if g.is_valid else g.buffer(0))
        except (ValueError, TypeError):
            continue
    return unary_union(polys) if polys else None


def osm_paved_beside_geometry(work_dir: Path, kinds: frozenset[str] | None = None):
    """OSM zpevněné plochy (parkoviště, pěší zóna, nástupiště) jako shapely plocha nebo None.

    U těchto ploch se v lese/MTBO nekreslí souběžný chodník (stejně jako u silnice).
    """
    want = kinds if kinds is not None else SIDEWALK_BESIDE_PAVED_KINDS
    try:
        from shapely.geometry import shape
        from shapely.ops import unary_union

        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (ImportError, OSError, ValueError):
        return None
    polys = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") not in want or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            polys.append(g if g.is_valid else g.buffer(0))
        except (ValueError, TypeError):
            continue
    return unary_union(polys) if polys else None


# Sprint: OSM schody v ploše chodníku z DTM se kreslí, pokud do tolika m není schodiště z DTM.
SPRINT_STEPS_COVER_NEAR_M = 3.0
# Pěšina (ne silnice) se přes zpevněnou plochu / silnici nekreslí — ořez na hraně.
PATH_CUT_BASES = frozenset({"footway", "path", "sidewalk", "pedestrian"})


def road_carriageway_geometry(features: list[dict]):
    """Pás jízdní šířky kolem os silnic (``road_*``) z prvků cest — shapely nebo None."""
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    parts = []
    for feat in features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        if not path_draw_highway(hw).startswith("road_"):
            continue
        half = max(1.0, drawn_width_m(hw) / 2.0)
        parts.append(LineString([(float(x), float(y)) for x, y in coords]).buffer(half, cap_style=2, join_style=2))
    return unary_union(parts) if parts else None


def path_cut_zone_geometry(work_dir: Path, path_features: list[dict], extra=None, paved=None):
    """Zóna, přes kterou se pěšina nekreslí: OSM zpevněné plochy + pás silnic (+ ``extra`` DTM/koridor).

    ``paved``: hotová plocha zpevněných (les/MTBO síť ``paved_network_geometry``); bez ní syrové OSM plochy.
    Vrací shapely geometrii nebo None.
    """
    from shapely.ops import unary_union

    parts = []
    if paved is None:
        paved = osm_paved_beside_geometry(work_dir, kinds=_PAVED_AREA_KINDS)
    if paved is not None and not paved.is_empty:
        parts.append(paved)
    roads = road_carriageway_geometry(path_features)
    if roads is not None and not roads.is_empty:
        parts.append(roads)
    if extra is not None and not getattr(extra, "is_empty", True):
        parts.append(extra)
    return unary_union(parts) if parts else None


# Les a MTBO: sousední zpevněné plochy (parkoviště, pěší zóny, area:highway, nástupiště, hřiště) se
# při sestavení mapy sloučí do jedné plochy; mezera do tolika m se zacelí. Spoj nevede přes silnici
# (pás ``road_carriageway_geometry``) ani přes most / tunel (plochy s ``structure`` zůstávají samostatně).
PAVED_MERGE_GAP_M = 3.5


def _paths_features_for_network(work_dir: Path) -> list[dict]:
    """Prvky cest pro síť zpevněných ploch (silnice); nejdřív OSM (všechny silnice, i ty, které v mixed nahradila
    ZABAGED Ulice), pak mixed, pak starý ``paths.geojson``."""
    for name in ("paths_osm.geojson", "paths_mixed.geojson", "paths.geojson"):
        path = work_dir / "osm_paths" / name
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8")).get("features") or []
            except (OSError, ValueError):
                return []
    return []


# Úklid sloučené plochy: mitre buffery a rozdíly s blokery nechávají vlásečnice a hroty, které po zaokrouhlení
# na souřadnice mapy dají sebeprotínající obrys (Praha 5: 31 nevalidních 501.1). Plocha se zarovná na mřížku
# ``PAVED_GRID_M`` a krčky užší než 2 × ``PAVED_NECK_M`` se odříznou.
PAVED_GRID_M = 0.05
PAVED_NECK_M = 0.1


def _clean_paved_geometry(g, neck_m: float = 0.0):
    """Validní plocha (make_valid, mřížka ``PAVED_GRID_M``), volitelně bez krčků užších než 2 × ``neck_m``."""
    import shapely

    if g is None or g.is_empty:
        return g
    g = shapely.make_valid(g)
    g = shapely.unary_union([p for p in getattr(g, "geoms", [g]) if p.geom_type in ("Polygon", "MultiPolygon")])
    if neck_m > 0 and not g.is_empty:
        g = shapely.make_valid(g.buffer(-neck_m, join_style=2).buffer(neck_m, join_style=2))
    g = shapely.set_precision(g, PAVED_GRID_M)
    return shapely.unary_union([p for p in getattr(g, "geoms", [g]) if p.geom_type in ("Polygon", "MultiPolygon")])


def build_paved_network(feats: list[dict], path_features: list[dict], *, gap_m: float = PAVED_MERGE_GAP_M):
    """Sloučí zpevněné plochy (``_PAVED_AREA_KINDS``) do souvislé sítě: ``(prvky, plocha sítě)``.

    - Plochy se sjednotí a mezery do ``gap_m`` m se zacelí; zacelení se nepoužije v pásu silnice,
      takže se plochy na opačných stranách ulice nespojí.
    - Plochy na mostě / v tunelu (``structure``) zůstávají beze změny a do sítě se nepočítají.
    - Sloučená plocha dostane ``kind`` největší původní plochy (vrstva v mapě), ``merged = True``.

    Vrací nový seznam prvků (ostatní beze změny) a shapely geometrii sítě (nebo None bez ploch).
    """
    try:
        from shapely.geometry import mapping, shape
        from shapely.ops import unary_union
    except ImportError:
        return feats, None
    paved: list[tuple[object, str]] = []
    rest: list[dict] = []
    structures = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") not in _PAVED_AREA_KINDS or geom.get("type") not in ("Polygon", "MultiPolygon"):
            rest.append(feat)
            continue
        try:
            g = shape(geom)
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, TypeError):
            rest.append(feat)
            continue
        if props.get("structure"):
            rest.append(feat)
            structures.append(g)
            continue
        if g.is_empty:
            continue
        paved.append((g, str(props.get("kind"))))
    if not paved:
        return feats, None
    union = _clean_paved_geometry(unary_union([g for g, _k in paved]))
    merged = union
    if gap_m > 0:
        closed = _clean_paved_geometry(union.buffer(gap_m / 2, join_style=2).buffer(-gap_m / 2, join_style=2))
        fill = closed.difference(union)
        blockers = []
        roads = road_carriageway_geometry(path_features)
        if roads is not None and not roads.is_empty:
            blockers.append(roads)
        if structures:
            blockers.append(unary_union(structures))
        if blockers and not fill.is_empty:
            fill = fill.difference(unary_union(blockers))
        if not fill.is_empty:
            merged = unary_union([union, fill])
    merged = _clean_paved_geometry(merged, PAVED_NECK_M)
    polys = [merged] if merged.geom_type == "Polygon" else [g for g in getattr(merged, "geoms", []) if g.geom_type == "Polygon"]
    out = list(rest)
    kept = []
    for poly in polys:
        if poly.is_empty or poly.area < SLIVER_MIN_AREA_M2:
            continue
        kept.append(poly)
        best_kind, best_area = paved[0][1], -1.0
        for g, kind in paved:
            if not g.intersects(poly):
                continue
            a = g.intersection(poly).area
            if a > best_area:
                best_kind, best_area = kind, a
        out.append(
            {
                "type": "Feature",
                "properties": {"source": "osm", "kind": best_kind, "oom_code": "501", "merged": True},
                "geometry": mapping(poly),
            }
        )
    return out, (unary_union(kept) if kept else None)


def paved_edge_omit_zone(path_features: list[dict], road_clip, *, preset_id: str, scale: int):
    """Les a MTBO: pás kolem kreslených silnic, ve kterém by okraj zpevněné plochy 501.2 splynul se silnicí (shapely / None).

    Půlka kresby silnice + půlka okraje + ``LINE_MIN_GAP_MM``. Silnice se berou až po ořezu zpevněnou plochou
    (``clip_road_in_paved``), takže jízdní pruh uvnitř parkoviště okraj nemaže; mosty a tunely se nepočítají.
    """
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    reach = paved_edge_width_m(preset_id, scale) / 2.0 + mm_to_ground_m(LINE_MIN_GAP_MM, scale)
    core = road_clip.buffer(-ROAD_IN_PAVED_EDGE_M) if road_clip is not None else None
    widths: dict[str, float] = {}
    parts = []
    for feat in path_features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") != "LineString" or len(coords) < 2 or not path_draw_highway(hw).startswith("road_"):
            continue
        if is_bridge_highway(hw) or is_tunnel_highway(hw):
            continue
        if hw not in widths:
            widths[hw] = drawn_symbol_width_m(hw, preset_id, scale) / 2.0
        line = [(float(x), float(y)) for x, y in coords]
        for piece in clip_road_in_paved(line, road_clip, core=core) if road_clip is not None else [line]:
            if len(piece) >= 2:
                # Rovné konce (ne kulaté): okraj plochy, do které silnice vchází, vede až k její kresbě
                # (ulice slitá s podélným stáním navazuje na čáru 502 bez mezery v okraji).
                ext = _extend_ends(piece, PAVED_EDGE_MOUTH_M)
                parts.append(LineString(ext).buffer(widths[hw] + reach, cap_style=2))
    return unary_union(parts) if parts else None


# O kolik se pás silnice prodlouží za konec kresby, aby okraj plochy přes ústí silnice vypadl.
PAVED_EDGE_MOUTH_M = 1.0


def _extend_ends(coords: list, dist: float) -> list:
    """Čára prodloužená na obou koncích o ``dist`` m ve směru krajních úseků."""
    out = [tuple(c) for c in coords]
    for idx, nxt in ((0, 1), (-1, -2)):
        (x0, y0), (x1, y1) = out[idx], out[nxt]
        d = math.hypot(x0 - x1, y0 - y1)
        if d <= 1e-9:
            continue
        p = (x0 + (x0 - x1) / d * dist, y0 + (y0 - y1) / d * dist)
        if idx == 0:
            out.insert(0, p)
        else:
            out.append(p)
    return out


# Silnice se ořezávají jen plochami, kde jízdní pruh uvnitř nedává v mapě smysl (parkoviště, pěší zóna, nástupiště).
# Hřiště / sportoviště ne: silnice přes ně je spíš nepřesnost OSM (Praha 5: 0,5 km silnic přes pitch).
ROAD_CLIP_KINDS = frozenset({"parking", "pedestrian_area", "platform", "paved_dtm"})


def road_clip_geometry(feats: list[dict]):
    """Sjednocení OSM ploch ``ROAD_CLIP_KINDS`` (bez mostů / tunelů) – přes ně se silnice nekreslí; shapely / None."""
    try:
        from shapely.geometry import shape
        from shapely.ops import unary_union
    except ImportError:
        return None
    polys = []
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("kind") not in ROAD_CLIP_KINDS or props.get("structure"):
            continue
        if geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            polys.append(g if g.is_valid else g.buffer(0))
        except (ValueError, TypeError):
            continue
    return unary_union(polys) if polys else None


_PAVED_NETWORK_CACHE: dict[tuple, tuple] = {}


def uses_dtm_widths(preset_id: str) -> bool:
    """Bere se šířka cest z DTM (les; MTBO jen se zapnutým ``MTBO_USE_DTM``; sprint kreslí DTM plochou sám)?"""
    from app.pipeline.dtm_import import mtbo_dtm_off

    return not preset_id.startswith("sprint") and not mtbo_dtm_off(preset_id)


def _minus_mtbo_dtm_areas(work_dir: Path, geom, scale: int, preset_id: str = "mtbo"):
    from app.pipeline.dtm_import import dtm_area_geometry_for
    from app.pipeline.paved_surface import unified

    if unified(preset_id):
        return geom  # plochy z DTM jsou součástí sítě
    zone = dtm_area_geometry_for(work_dir, preset_id, scale, "mixed")
    if zone is None or zone.is_empty:
        return geom
    # Rozdíl může vrátit GeometryCollection s čarami po hraně (její ``boundary`` je None) – jen plochy.
    from shapely.ops import unary_union

    rest = geom.difference(zone)
    polys = [g for g in getattr(rest, "geoms", [rest]) if g.geom_type in ("Polygon", "MultiPolygon") and not g.is_empty]
    return unary_union(polys) if polys else None


def _plus_dtm_parking(work_dir: Path, geom, preset_id: str, scale: int):
    """Les a MTBO: ke ``geom`` (shapely / None) přidá parkoviště kreslená z DTM (jen polygony), ať se přes ně nekreslí silnice ani cesty."""
    from app.pipeline.dtm_import import dtm_area_preset, dtm_parking_geometry
    from app.pipeline.paved_surface import unified

    if not dtm_area_preset(preset_id) or unified(preset_id):
        return geom  # sjednocený režim: parkoviště z DTM jsou součástí sítě
    parking = dtm_parking_geometry(work_dir, scale, "mixed", preset_id)
    if parking is None or parking.is_empty:
        return geom
    if geom is None or geom.is_empty:
        return parking
    from shapely.ops import unary_union

    both = unary_union([geom, parking])
    polys = [g for g in getattr(both, "geoms", [both]) if g.geom_type in ("Polygon", "MultiPolygon") and not g.is_empty]
    return unary_union(polys) if polys else geom


def cut_paved_by_mtbo_dtm_areas(work_dir: Path, feats: list[dict], preset_id: str, scale: int) -> list[dict]:
    """Les a MTBO: zpevněné plochy z OSM (i sloučená síť) bez ploch kreslených z DTM (koridor, parkoviště, MTBO i chodníky)."""
    from app.pipeline.dtm_import import cut_osm_paved_by_geometry, dtm_area_geometry_for, dtm_area_preset
    from app.pipeline.paved_surface import unified

    if not dtm_area_preset(preset_id) or unified(preset_id):
        return feats  # sjednocený režim: plochy z DTM se do sítě přidají, neořezávají ji
    from shapely.geometry import mapping, shape

    zone = dtm_area_geometry_for(work_dir, preset_id, scale, "mixed")
    if zone is None or zone.is_empty:
        return feats
    out = []
    for feat in cut_osm_paved_by_geometry(feats, zone):
        geom = feat.get("geometry") or {}
        if (feat.get("properties") or {}).get("kind") in _PAVED_AREA_KINDS and geom.get("type") in ("Polygon", "MultiPolygon"):
            # Ořez nechává u hrany ploch z DTM tenké pruhy a vlásečnice (nevalidní po zaokrouhlení na mapu).
            g = _clean_paved_geometry(shape(geom), PAVED_NECK_M)
            if g is None or g.is_empty or g.area < 1.0:
                continue
            for part in getattr(g, "geoms", [g]):
                if part.geom_type == "Polygon" and part.area >= 1.0:
                    out.append({**feat, "geometry": mapping(part)})
            continue
        out.append(feat)
    return out


# Les a MTBO: plochy ZABAGED ``OstatniPlochaVSidlech`` se kreslí jako součást sítě zpevněných ploch (silnice se uvnitř
# ořízne, okraj se u silnice přeruší), ne samostatným symbolem 501.0 s pevným obrysem (Sedlčany, Petr 2026-10-25).
# Hodnota: ``(zabaged_clean.zip, max. výměra m²)`` po dobu sestavení mapy (``zabaged_paved_areas``), jinak None.
ZABAGED_PAVED_LAYER = "OstatniPlochaVSidlech"
# Les a MTBO: i ZABAGED parkoviště jde do sítě (bez limitu výměry) – jinak přes ně vedla čára 502.1 a okraj se nepřerušil
# (K Barrandovu 50.030003, 14.379914, nedodělek D14E č. 3).
ZABAGED_PAVED_LAYERS = (ZABAGED_PAVED_LAYER, "ParkovisteOdpocivka")
_ZABAGED_PAVED: ContextVar[tuple[str, float] | None] = ContextVar("zabaged_paved", default=None)


@contextmanager
def zabaged_paved_areas(archive: Path | None, max_m2: float | None):
    """Po dobu bloku les a MTBO berou ``ZABAGED_PAVED_LAYER`` z ``archive`` (do ``max_m2`` m²) do sítě zpevněných ploch.

    ``archive`` None / neexistující nebo ``max_m2`` None (vrstva se nekreslí) = beze změny.
    """
    if archive is None or max_m2 is None or not Path(archive).is_file():
        yield
        return
    token = _ZABAGED_PAVED.set((str(archive), float(max_m2)))
    _PAVED_NETWORK_CACHE.clear()
    try:
        yield
    finally:
        _ZABAGED_PAVED.reset(token)
        _PAVED_NETWORK_CACHE.clear()


def zabaged_paved_active(preset_id: str) -> bool:
    """Kreslí se ``ZABAGED_PAVED_LAYER`` v síti zpevněných ploch (les a MTBO uvnitř ``zabaged_paved_areas``)?"""
    return bool(preset_id) and not preset_id.startswith("sprint") and _ZABAGED_PAVED.get() is not None


def with_zabaged_paved_areas(feats: list[dict], preset_id: str) -> list[dict]:
    """Les a MTBO: k prvkům přidá plochy ``ZABAGED_PAVED_LAYER`` jako ``pedestrian_area`` (zdroj ``zabaged``)."""
    if not zabaged_paved_active(preset_id):
        return feats
    archive, max_m2 = _ZABAGED_PAVED.get()
    try:
        import io

        import shapefile
        from shapely.geometry import mapping, shape

        from app.pipeline.fetch_zabaged import ostatni_plocha_too_large

        extra = []
        with ZipFile(archive) as zf:
            names = set(zf.namelist())
            for stem in ZABAGED_PAVED_LAYERS:
                if not {f"{stem}.shp", f"{stem}.shx", f"{stem}.dbf"} <= names:
                    continue
                reader = shapefile.Reader(
                    shp=io.BytesIO(zf.read(f"{stem}.shp")),
                    shx=io.BytesIO(zf.read(f"{stem}.shx")),
                    dbf=io.BytesIO(zf.read(f"{stem}.dbf")),
                )
                kind = "parking" if stem == "ParkovisteOdpocivka" else "pedestrian_area"
                for rec in reader.iterShapeRecords():
                    if rec.shape.shapeType == 0:
                        continue
                    try:
                        g = shape(rec.shape.__geo_interface__)
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if g.geom_type not in ("Polygon", "MultiPolygon"):
                        continue
                    g = g if g.is_valid else g.buffer(0)
                    if g.is_empty:
                        continue
                    if stem == ZABAGED_PAVED_LAYER and ostatni_plocha_too_large(
                        rec.record.as_dict(), geom_area_m2=g.area, max_area_m2=max_m2
                    ):
                        continue
                    extra.append(
                        {
                            "type": "Feature",
                            "properties": {"source": "zabaged", "kind": kind, "oom_code": "501"},
                            "geometry": mapping(g),
                        }
                    )
    except Exception:  # bez pyshp / s vadným archivem zůstane kresba z OSM
        return feats
    return feats + extra if extra else feats


def with_dtm_walk_areas(work_dir: Path, feats: list[dict], preset_id: str, scale: int) -> list[dict]:
    """Les a MTBO: k prvkům přidá čitelné široké chodníky z DTM, které OSM nemá (``dtm_walk_area_legible_geometry``).

    Se zapnutým ``FOREST_DTM_WALK_AREAS`` les všechny široké pěší plochy (``dtm_widths.wide_walk_area_features``);
    MTBO se zapnutým ``MTBO_SIDEWALK_AREAS`` nic (kreslí je ``dtm_import.mtbo_sidewalk_geometry``).
    """
    from app.pipeline import dtm_import

    mtbo = preset_id.startswith("mtbo")
    if uses_dtm_widths(preset_id) and (not dtm_import.FOREST_DTM_WALK_AREAS if not mtbo else not dtm_import.MTBO_SIDEWALK_AREAS):
        # Les a MTBO (od 3.102.0): jen čitelné široké chodníky, které OSM nemá, mimo pás silnic (Petr 2026-11-20).
        from shapely.geometry import mapping

        geom = dtm_import.dtm_walk_area_legible_geometry(work_dir, preset_id, scale)
        if geom is None or geom.is_empty:
            return feats
        return feats + [
            {"type": "Feature", "properties": {"source": "dtm", "kind": "pedestrian_area", "oom_code": "501"}, "geometry": mapping(g)}
            for g in getattr(geom, "geoms", [geom])
            if g.geom_type == "Polygon"
        ]
    if not uses_dtm_widths(preset_id) or preset_id.startswith("mtbo") or not dtm_import.FOREST_DTM_WALK_AREAS:
        return feats
    from app.pipeline.dtm_widths import wide_walk_area_features

    extra = wide_walk_area_features(work_dir, scale)
    if extra:
        extra = _minus_corridor_sidewalk_zone(work_dir, extra, preset_id, scale)
    return feats + extra if extra else feats


def _minus_corridor_sidewalk_zone(work_dir: Path, extra: list[dict], preset_id: str, scale: int) -> list[dict]:
    """Bez chodníků v koridoru (``CORRIDOR_WITH_SIDEWALKS`` False) odečte od pěších ploch z DTM pás ``CORRIDOR_NEAR_M`` m
    od silnic z DTM (chodník podél silnice se nekreslí); zůstanou polygony aspoň (``WALK_AREA_MIN_MM``)²."""
    from app.pipeline import dtm_import, dtm_sidewalks
    from app.pipeline.dtm_widths import WALK_AREA_MIN_MM

    if dtm_import.CORRIDOR_WITH_SIDEWALKS or not dtm_import.dtm_area_preset(preset_id):
        return extra
    roads = dtm_import.road_geometry(work_dir, "mixed")
    if roads is None or roads.is_empty:
        return extra
    from shapely.geometry import mapping, shape

    near = roads.buffer(dtm_sidewalks.CORRIDOR_NEAR_M)
    t = WALK_AREA_MIN_MM * scale / 1000.0
    out: list[dict] = []
    for feat in extra:
        rest = shape(feat["geometry"]).difference(near)
        for g in getattr(rest, "geoms", [rest]):
            if g.geom_type == "Polygon" and g.area >= t * t:
                out.append({**feat, "geometry": mapping(g)})
    return out


# Les a MTBO: úzký pruh parkoviště, který z větší části leží pod kresbou silnice (podélné stání, way/1452628243
# u Hilmarovy), se s ulicí slije do jedné zpevněné plochy (``merge_parking_into_road``). Běžné parkoviště
# (Lidl way/128405208, uvnitř s obslužnou komunikací) zůstává samostatně: je široké.
PARKING_IN_ROAD_SHARE = 0.6
# šířka pruhu ≈ 2 · plocha / obvod (Hilmarova 4,0 m, Schránilova 4,6 m – pruh šikmo; kolmé stání ~5 m); od 3.6.5
# i měření šířky silnice z DTM bez stání (``ROAD_WIDTH_WITHOUT_PARKING``)
PARKING_STRIP_MAX_WIDTH_M = 6.0
PARKING_ROAD_SLACK_M = 1.0  # nepřesnost polohy OSM osy silnice a stání
# Parkoviště, které z takového podílu leží pod kresbou silnice + ``PARKING_ROAD_SLACK_M``, se slije s ulicí bez ohledu
# na šířku pruhu (kolmé stání 5,3 m u Lohniského: samostatná plocha vedle čáry silnice vypadala jako zdvojená silnice).
PARKING_UNDER_ROAD_SHARE = 0.8


# Les a MTBO: pěší plocha (OSM i DTM) se kreslí plochou jen tam, kde je aspoň tak široká jako kresba silnice 502;
# užší výběžky (Trnkovo nám., relation/12302035) by se v mapě zužovaly do nečitelného klínu – tam kreslí čára cesty.
NARROW_WALK_MIN_PIECE_FACTOR = 1.0  # zbylý kus plochy aspoň (šířka 502)² · faktor
# Odříznutá úzká část, kterou do tolika m nevede žádná čára cesty, zůstává plochou (dvůr / obratiště bez střednice).
NARROW_WALK_LINE_M = 2.0
# Úzká část bez čáry, která z tohoto podílu leží v pásu kresby silnice, je chodník u silnice – odpadne.
NARROW_WALK_ROAD_SHARE = 0.5


def _narrow_walk_line_features(work_dir: Path) -> list[dict]:
    """Čáry pro ``open_narrow_walk_areas``: cesty sítě + osy a původní linie koridorů (``corridor_axes.geojson``) –
    koridor ze dvou souběžných linií je úzká plocha, kterou po otevření kreslí čáry."""
    feats = list(_paths_features_for_network(work_dir))
    axes_path = work_dir / "osm_paths" / CORRIDOR_AXES_NAME
    if axes_path.is_file():
        try:
            for f in json.loads(axes_path.read_text(encoding="utf-8")).get("features") or []:
                feats.append(f)
                for ln in (f.get("properties") or {}).get("lines") or []:
                    feats.append({"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": ln.get("coordinates") or []}})
        except (OSError, ValueError):
            pass
    return feats


def open_narrow_walk_areas(
    feats: list[dict], preset_id: str, scale: int, path_features: list[dict] | None = None
) -> list[dict]:
    """OSM pěší plochy (``pedestrian_area``, ne mosty / tunely, ne DTM) bez částí užších než kresba silnice 502 (otevření).

    ``path_features``: čáry cest; odříznutá část, kterou nevede žádná čára do ``NARROW_WALK_LINE_M`` m (dvůr
    ``highway=service`` + ``area=yes``, obratiště ``area:highway=service`` – bez střednice) a která neleží v pásu
    kresby silnice (pruh podél ulice = nalepený chodník), zůstává plochou, jinak by na mapě chyběla celá.
    Bez ``path_features`` se odřízne všechno (starší chování).
    """
    if preset_id.startswith("sprint"):
        return feats
    try:
        from shapely.geometry import LineString, mapping, shape
        from shapely.ops import unary_union
    except ImportError:
        return feats
    width = drawn_symbol_width_m("road_3", preset_id, scale)
    r = width / 2.0
    min_area = NARROW_WALK_MIN_PIECE_FACTOR * width * width
    lines = None
    if path_features is not None:
        _ls = [
            LineString([(float(x), float(y)) for x, y, *_ in c])
            for f in path_features
            for c in [((f.get("geometry") or {}).get("coordinates") or [])]
            if (f.get("geometry") or {}).get("type") == "LineString" and len(c) >= 2
        ]
        lines = unary_union(_ls).buffer(NARROW_WALK_LINE_M) if _ls else None
        # pás kresby silnic: úzký pruh plochy podél silnice je chodník nalepený na silnici – nekreslí se (Petr 2026-10-22)
        road_zone = sidewalk_road_zone_geometry(path_features, None, preset_id=preset_id, scale=scale)
    out: list[dict] = []
    for f in feats:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        if (
            props.get("kind") != "pedestrian_area"
            or props.get("structure")
            or props.get("source") in ("dtm", "zabaged")  # DTM / ZABAGED plocha nemá čáru, která by ji nahradila (je už otevřená 0,5 mm)
            or geom.get("type") not in ("Polygon", "MultiPolygon")
        ):
            out.append(f)
            continue
        try:
            g = shape(geom)
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, TypeError):
            out.append(f)
            continue
        opened = g.buffer(-r, join_style=2).buffer(r, join_style=2).intersection(g)
        pieces = [opened] if opened.geom_type == "Polygon" else list(getattr(opened, "geoms", []))
        kept = [p for p in pieces if p.geom_type == "Polygon" and not p.is_empty and p.area >= min_area]
        if path_features is not None:
            # úzká část bez čáry zůstává (nic jiného by ji nenakreslilo); s čárou ji kreslí čára
            removed = g.difference(unary_union(kept)) if kept else g
            removed = removed.difference(zone_index.local_zone(lines, g, 1.0)) if lines is not None else removed
            stay = [p for p in getattr(removed, "geoms", [removed]) if p.geom_type == "Polygon" and p.area >= min_area]
            if road_zone is not None and stay:
                _rz = zone_index.local_zone(road_zone, g, 1.0)
                stay = [p for p in stay if p.intersection(_rz).area < NARROW_WALK_ROAD_SHARE * p.area]
            if stay:
                merged = unary_union(kept + stay)
                kept = [p for p in getattr(merged, "geoms", [merged]) if p.geom_type == "Polygon" and not p.is_empty]
        for piece in kept:
            out.append({"type": "Feature", "properties": dict(props), "geometry": mapping(piece)})
    return out


def _runs_along(strip, band) -> bool:
    """Pruh stání leží podél pásu silnice: dotýká se ho aspoň polovinou své délky (≈ obvod / 2)."""
    edge = strip.exterior if strip.geom_type == "Polygon" else strip.boundary
    return edge.intersection(band).length >= 0.25 * strip.length


def _parking_merges_with_road(g, band) -> bool:
    """Slije se parkoviště ``g`` s ulicí? Úzký pruh (do ``PARKING_STRIP_MAX_WIDTH_M``) z větší části pod kresbou nebo
    podél ní, širší jen když skoro celý leží pod kresbou silnice (``PARKING_UNDER_ROAD_SHARE``)."""
    share = g.intersection(band).area / g.area
    if 2.0 * g.area / g.length <= PARKING_STRIP_MAX_WIDTH_M:
        return share >= PARKING_IN_ROAD_SHARE or _runs_along(g, band)
    return share >= PARKING_UNDER_ROAD_SHARE


# Úsek ulice slitý se stáním (``merge_parking_into_road``) jen v rozsahu stání podél osy; False = pás přesahuje
# konec stání o půlku kresby + rezervu jako dřív.
PARKING_SPAN_ONLY = True


def _parking_span(line, g, half: float):
    """Pás kolmý k ose ``line`` v rozsahu průmětu stání ``g`` na osu (široký 2 · (``half`` + 50 m))."""
    from shapely.geometry import Point
    from shapely.ops import substring

    ts = [line.project(Point(c)) for poly in getattr(g, "geoms", [g]) for c in poly.exterior.coords]
    a, b = min(ts), max(ts)
    if b - a <= 1e-6:
        return g
    return substring(line, a, b).buffer(half + 50.0, cap_style=2)


# Stání, které kresbu nejbližší silnice přesahuje méně než o tolik mm mapy, leží pod symbolem: neslévá se a nekreslí,
# pohltí ho čára (Černokostelecká v Říčanech: 502.1 11,7 m, podélné stání přesahuje 0–1 m a slitím se ulice rozpadla na
# kusy ploch; Petr 2026-11-02 „fáze 1“). Barrandov (Lohniského, Hilmarova, Schránilova) přesahuje 2,5–5 m – slévá se dál.
PARKING_ABSORB_MM = 0.15
# Osamělé krátké stání (průmět na osu ulice pod tolik mm mapy, žádné jiné slévané stání do 1,2× té vzdálenosti) se
# také neslévá a nekreslí: krátká plocha uprostřed čáry dává dva přechody plocha / čára.
PARKING_ISOLATED_MM = 3.0


def _near_roads(g, roads):
    """Silnice z ``roads`` ([(LineString, půlka kresby)]), jejichž kresba + ``PARKING_ROAD_SLACK_M`` sahá k ``g``.
    Prostorový index se drží u seznamu (``id(roads)``), dotaz je lokální i na velké mapě."""
    from shapely.strtree import STRtree

    cached = _NEAR_ROADS_TREE.get(id(roads))
    if cached is None or cached[0] is not roads:
        _NEAR_ROADS_TREE.clear()
        cached = (roads, STRtree([line for line, _ in roads]), max((h for _, h in roads), default=0.0))
        _NEAR_ROADS_TREE[id(roads)] = cached
    _, tree, hmax = cached
    idx = tree.query(g, predicate="dwithin", distance=hmax + PARKING_ROAD_SLACK_M)
    return [roads[int(i)] for i in idx if roads[int(i)][0].distance(g) <= roads[int(i)][1] + PARKING_ROAD_SLACK_M]


_NEAR_ROADS_TREE: dict = {}


def _parking_overhang_m(g, roads) -> float:
    """O kolik m stání ``g`` nejvýš přesahuje kresbu nejbližší silnice (vrcholy obrysu mimo pás kresby = kladně)."""
    from shapely.geometry import Point

    near = _near_roads(g, roads)
    if not near:
        return float("inf")
    best = 0.0
    for poly in getattr(g, "geoms", [g]):
        for c in poly.exterior.coords:
            p = Point(c)
            best = max(best, min(line.distance(p) - half for line, half in near))
    return best


def _isolated_parking(cands: dict, roads: list, span_m: float) -> set:
    """Indexy osamělých krátkých stání z ``cands`` ({index: geometrie}): průmět na osu nejbližší silnice pod ``span_m``
    a žádné jiné stání z ``cands`` do ``1,2 · span_m``."""
    if span_m <= 0 or not cands:
        return set()
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    keys = list(cands)
    tree = STRtree([cands[k] for k in keys])
    out = set()
    for i, k in enumerate(keys):
        g = cands[k]
        near = _near_roads(g, roads)
        if not near:
            continue
        line = min(near, key=lambda lh: lh[0].distance(g))[0]
        ts = [line.project(Point(c)) for poly in getattr(g, "geoms", [g]) for c in poly.exterior.coords]
        if max(ts) - min(ts) >= span_m:
            continue
        if any(int(j) != i for j in tree.query(g, predicate="dwithin", distance=1.2 * span_m)):
            continue
        out.add(k)
    return out


def merge_parking_into_road(
    work_dir: Path, feats: list[dict], path_features: list[dict], preset_id: str, scale: int
) -> list[dict]:
    """Podélné stání + ulice jako jedna zpevněná plocha (les a MTBO).

    Úzké parkoviště (pruh do ``PARKING_STRIP_MAX_WIDTH_M`` m), které aspoň z ``PARKING_IN_ROAD_SHARE`` leží v kresbě
    silnice (les: šířka symbolu podle DTM) rozšířené o ``PARKING_ROAD_SLACK_M`` m, nebo k ní přiléhá dlouhou stranou
    (way/1452628250 leží vedle kresby), se sloučí s úsekem silnice podél
    něj v šířce její kresby. Silnice se pak přes plochu nekreslí (``clip_road_in_paved``) a plocha s okrajem 501.2
    vypadá v mapě stejně jako čára 502 (Hilmarova way/28405724 + way/1452628243 / way/1452628250).

    Od 3.17.0 (``street_profile.STREET_PROFILE``) o ploše ulice nerozhoduje každý kus stání zvlášť, ale profil
    přesahu stání (OSM + parkoviště z DTM, plocha silnic z DTM jen u potvrzeného stání) za kresbu čáry podél osy.
    """
    from app.pipeline import street_profile

    if preset_id.startswith("sprint") or not (
        any((f.get("properties") or {}).get("kind") == "parking" for f in feats) or street_profile.enabled(preset_id)
    ):
        return feats
    try:
        from shapely.geometry import mapping, shape
        from shapely.ops import unary_union
    except ImportError:
        return feats
    road_widths = None
    if uses_dtm_widths(preset_id):
        from app.pipeline.dtm_widths import dtm_width_indexes

        road_widths = dtm_width_indexes(work_dir)[0]
    roads = [
        (line, half)
        for line, half, hw in road_drawn_halfwidths(path_features, preset_id, scale, road_widths)
        if not is_bridge_highway(hw) and not is_tunnel_highway(hw)
    ]
    if not roads:
        return feats
    band = unary_union([line.buffer(half + PARKING_ROAD_SLACK_M) for line, half in roads])
    if road_widths is not None and ROAD_WIDTH_WITHOUT_PARKING:
        # O slití rozhoduje i kresba podle celé plochy silnice z DTM (se stáním, jako před 3.7.1): ulice zúžená
        # na vozovku bez stání by jinak pustila kolmé stání, které dřív leželo pod kresbou (2026-11-02).
        _full = [
            {**f, "properties": {k: v for k, v in (f.get("properties") or {}).items() if k != STROKE_CODE_PROP}}
            for f in path_features
        ]
        band = unary_union(
            [band]
            + [
                line.buffer(half + PARKING_ROAD_SLACK_M)
                for line, half, hw in road_drawn_halfwidths(_full, preset_id, scale, road_widths)
                if not is_bridge_highway(hw) and not is_tunnel_highway(hw)
            ]
        )
    from shapely.prepared import prep

    band_p = prep(band)
    # Kandidáti na slití: (index prvku, geometrie). Stání pod kresbou silnice a osamělé krátké stání pohltí čára.
    cands: dict[int, object] = {}
    for k, f in enumerate(feats):
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        if props.get("kind") != "parking" or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, TypeError):
            continue
        if g.area > 0 and g.length > 0 and band_p.intersects(g) and _parking_merges_with_road(g, band):
            cands[k] = g
    if street_profile.enabled(preset_id):
        # Ulice se stáním jako celek (Petr 2026-11-06): stání ke slití nahradí plochy ulic z profilu přesahu
        # (``street_profile``) – rozšíření jen tam, kde je v měřítku vidět, jinak stání pohltí čára.
        return [f for k, f in enumerate(feats) if k not in cands] + street_profile.street_areas(
            work_dir, roads, list(cands.values()), scale, use_dtm=street_profile.uses_dtm(preset_id)
        )
    absorbed = {
        k for k, g in cands.items() if _parking_overhang_m(g, roads) < mm_to_ground_m(PARKING_ABSORB_MM, scale)
    }
    absorbed |= _isolated_parking(
        {k: g for k, g in cands.items() if k not in absorbed}, roads, mm_to_ground_m(PARKING_ISOLATED_MM, scale)
    )
    out = []
    merged_idx: list[int] = []
    for k, f in enumerate(feats):
        if k in absorbed:
            continue  # stání pod kresbou / osamělé krátké stání: pohltí ho čára silnice, samostatně se nekreslí
        g = cands.get(k)
        if g is not None:
            props = f.get("properties") or {}
            pieces = [g]
            for line, half in roads:
                if line.distance(g) > half + PARKING_ROAD_SLACK_M:
                    continue
                seg = line.intersection(g.buffer(half + PARKING_ROAD_SLACK_M + 0.5))
                if PARKING_SPAN_ONLY and not seg.is_empty:
                    # úsek ulice jen v rozsahu stání: přesah pásu za konec stání dával klínový přechod
                    # z čáry na plochu (Schránilova, Petr 2026-11-02, DTM rozšíření kolmé)
                    seg = seg.intersection(_parking_span(line, g, half))
                if not seg.is_empty and seg.length > 0:
                    pieces.append(seg.buffer(half, cap_style=2))
            merged = unary_union(pieces)
            if merged.geom_type in ("Polygon", "MultiPolygon") and not merged.is_empty:
                merged_idx.append(len(out))
                out.append({"type": "Feature", "properties": dict(props), "geometry": mapping(merged)})
                continue
        out.append(f)
    if merged_idx:
        # Zpevněná plocha, přes kterou vede osa ulice (silnice se v ní nekreslí, ``clip_road_in_paved``), se se slitým
        # stáním zacelí také – jinak zbyl mezi nimi pahýl čáry a ulice byla přerušená (Lohniského: úzké stání
        # a vedle za 4 m vjezdem široké parkoviště, Petr 2026-11-05).
        for k, f in enumerate(out):
            if k in merged_idx or (f.get("properties") or {}).get("kind") not in _PAVED_AREA_KINDS:
                continue
            if (f.get("properties") or {}).get("structure") or (f.get("geometry") or {}).get("type") not in ("Polygon", "MultiPolygon"):
                continue
            try:
                g = shape(f["geometry"])
            except (ValueError, TypeError):
                continue
            if any(line.intersection(g).length > PARKING_AXIS_INSIDE_M for line, _h in roads if line.distance(g) == 0):
                merged_idx.append(k)
    return _bridge_parking_gaps(out, merged_idx, roads, mm_to_ground_m(PARKING_GAP_BRIDGE_MM, scale))


# Plocha se k zacelení mezery podél ulice (``_bridge_parking_gaps``) bere, vede-li jí osa ulice aspoň tolik m.
PARKING_AXIS_INSIDE_M = 2.0


# Mezera podél ulice mezi dvěma úseky slitými se stáním (``merge_parking_into_road``) do tolika mm mapy se zacelí pásem
# ulice v šířce kresby: zbylý kus čáry silnice mezi plochami je pahýl (``road_ends.STUB_MAX_MM``) a zahodil se –
# ulice byla v mapě přerušená (Černokostelecká v Říčanech, stání po obou stranách po kusech, Petr 2026-11-02).
PARKING_GAP_BRIDGE_MM = 2.0


def _bridge_parking_gaps(out: list[dict], merged_idx: list[int], roads: list, gap_m: float) -> list[dict]:
    """Slité plochy stání + ulice (``out[i]`` pro ``i`` z ``merged_idx``) ležící na téže ose ulice s mezerou do
    ``gap_m`` (podél osy) spojí pásem ulice v šířce kresby do jedné plochy. Osa = OSM silnice téže šířky kresby
    spojené přes prosté uzly (``linemerge``), takže se zacelí i mezera přes hranici dvou OSM ways."""
    if len(merged_idx) < 2 or not roads or gap_m <= 0:
        return out
    from shapely.geometry import Point, mapping, shape
    from shapely.ops import linemerge, substring, unary_union

    geoms = {i: shape(out[i]["geometry"]) for i in merged_idx}
    parent = {i: i for i in merged_idx}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    bands: dict[int, list] = {}
    by_half: dict[float, list] = {}
    for line, half in roads:
        by_half.setdefault(round(half, 3), []).append(line)
    for half, lines in by_half.items():
        _u = unary_union(lines)
        chains = linemerge(_u) if _u.geom_type == "MultiLineString" else _u
        for chain in getattr(chains, "geoms", [chains]):
            if chain.geom_type != "LineString" or chain.length <= 0:
                continue
            spans = []
            for i in merged_idx:
                g = geoms[i]
                if chain.distance(g) > 0.5:
                    continue
                inside = chain.intersection(g)
                parts = [p for p in getattr(inside, "geoms", [inside]) if p.geom_type == "LineString" and p.length > 0]
                if not parts:
                    continue
                ts = [chain.project(Point(c)) for p in parts for c in (p.coords[0], p.coords[-1])]
                spans.append((min(ts), max(ts), i))
            spans.sort()
            for (a0, a1, i), (b0, b1, j) in zip(spans, spans[1:]):
                if find(i) == find(j) or not (0.0 < b0 - a1 <= gap_m):
                    continue
                piece = substring(chain, a1, b0).buffer(half, cap_style=2)
                if piece.is_empty:
                    continue
                parent[find(j)] = find(i)
                bands.setdefault(i, []).append(piece)
    if not bands:
        return out
    groups: dict[int, list[int]] = {}
    for i in merged_idx:
        groups.setdefault(find(i), []).append(i)
    drop: set[int] = set()
    for root, members in groups.items():
        if len(members) < 2:
            continue
        geom = unary_union([geoms[i] for i in members] + [b for i in members for b in bands.get(i, [])])
        first = min(members)
        out[first] = {"type": "Feature", "properties": dict(out[first].get("properties") or {}), "geometry": mapping(geom)}
        drop.update(m for m in members if m != first)
    return [f for k, f in enumerate(out) if k not in drop]


def _paved_network_cached(work_dir: Path, preset_id: str = "", scale: int = 0) -> tuple:
    gj = work_dir / "osm_paths" / "features.geojson"
    if not gj.is_file():
        return None, None, None
    try:
        key = (str(gj), gj.stat().st_mtime_ns, preset_id, scale, _ZABAGED_PAVED.get())
    except OSError:
        return None, None, None
    if key not in _PAVED_NETWORK_CACHE:
        try:
            feats = json.loads(gj.read_text(encoding="utf-8")).get("features") or []
        except (OSError, ValueError):
            feats = []
        _path_feats = _paths_features_for_network(work_dir)
        if preset_id and not preset_id.startswith("sprint"):
            # Pravidlo tahu jako při kresbě: pásy silnic (blokery sítě, slití parkoviště s ulicí, ústí) mají šířku
            # kresleného symbolu, ne symbolu z tagů (oponentura 2026-10-31, mezera 7).
            _widths = None
            if uses_dtm_widths(preset_id):
                from app.pipeline.dtm_widths import dtm_width_indexes

                _widths = dtm_width_indexes(work_dir)[0]
            _apply_road_strokes(
                _path_feats, preset_id, scale, road_widths=_widths, parking_strips=street_parking_strips(work_dir, preset_id)
            )
        if preset_id:
            from app.pipeline.dtm_import import dtm_area_preset, drop_osm_parking_covered_by_dtm

            if dtm_area_preset(preset_id):
                feats = drop_osm_parking_covered_by_dtm(work_dir, feats)  # jako v ``build_osm_feature_parts``
            feats = with_zabaged_paved_areas(feats, preset_id)
            feats = with_dtm_walk_areas(work_dir, feats, preset_id, scale)
            feats = open_narrow_walk_areas(feats, preset_id, scale, _narrow_walk_line_features(work_dir))
            feats = merge_parking_into_road(work_dir, feats, _path_feats, preset_id, scale)
            feats = extend_parking_by_links(work_dir, feats, _path_feats, preset_id, scale)
            feats = cut_paved_by_mtbo_dtm_areas(work_dir, feats, preset_id, scale)
            from app.pipeline.paved_surface import dtm_area_features

            feats = feats + dtm_area_features(work_dir, preset_id, scale)  # sjednocený režim: plochy z DTM v síti
        _PAVED_NETWORK_CACHE.clear()
        clip = road_clip_geometry(feats)  # z původních ploch, před sloučením
        merged_feats, network = build_paved_network(feats, _path_feats)
        if preset_id:
            merged_feats = cut_paved_by_mtbo_dtm_areas(work_dir, merged_feats, preset_id, scale)  # zacelené mezery sítě také
        # Kreslené plochy sítě (bez sliverů) – výplň i okraj z téže geometrie (``paved_surface``).
        paved_feats = [
            f
            for f in merged_feats
            if (f.get("properties") or {}).get("kind") in _PAVED_AREA_KINDS
            and (f.get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon")
            and not ((f["geometry"].get("type") == "Polygon") and is_sliver_polygon(f["geometry"].get("coordinates") or [[]]))
        ]
        if network is not None and preset_id:
            network = _minus_mtbo_dtm_areas(work_dir, network, scale, preset_id)
            from app.pipeline.paved_surface import generalize_paved_feats, restore_junction_mouths, square_road_mouths, unified

            if unified(preset_id):
                paved_feats = generalize_paved_feats(work_dir, paved_feats, preset_id, scale)
                paved_feats = restore_junction_mouths(work_dir, paved_feats, preset_id, scale)
                from shapely.geometry import shape as _shape
                from shapely.ops import unary_union as _uu_net

                def _union(fs):
                    polys = [_shape(f["geometry"]) for f in fs if not (f.get("properties") or {}).get("structure")]
                    return _uu_net([g if g.is_valid else g.buffer(0) for g in polys]) if polys else None

                # Zóna ořezu silnic ze sítě před úpravou ústí: pás ústí doplněný do plochy (``square_road_mouths``)
                # nesmí zónu rozšířit, silnice vedoucí těsně u hrany plochy by se jinak uvnitř zahodila (Barrandov).
                network = _union(paved_feats)
                paved_feats = square_road_mouths(work_dir, paved_feats, preset_id, scale, _path_feats)
                drawn_network = _union(paved_feats)
                # Silnice se nekreslí jen tam, kde plocha opravdu je: výběžek uříznutý generalizací (špička smyčky
                # konečné Klukovice, 3,9 m) by jinak zůstal mezerou mezi koncem silnice a plochou (Petr 2026-10-31).
                # Zacelené zátoky a mezery sítě do zóny patří také (silnice jinak končila pahýlem uvnitř výplně): zóna je
                # kreslená síť bez ploch druhů mimo ``ROAD_CLIP_KINDS`` (hřiště), ne průnik s původními plochami.
                if clip is not None and network is not None and not clip.is_empty:
                    from shapely import get_parts

                    _other = [
                        _shape(f["geometry"])
                        for f in feats
                        if (f.get("properties") or {}).get("kind") in _PAVED_AREA_KINDS - ROAD_CLIP_KINDS
                        and (f.get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon")
                    ]
                    _zone = network.difference(_uu_net([g if g.is_valid else g.buffer(0) for g in _other])) if _other else network
                    kept = [g for g in get_parts(_zone) if g.geom_type in ("Polygon", "MultiPolygon")]
                    clip = _uu_net(kept) if kept else None
                network = drawn_network
        if preset_id:
            clip = _plus_dtm_parking(work_dir, clip, preset_id, scale)
        _PAVED_NETWORK_CACHE[key] = (network, clip, paved_feats)
    return _PAVED_NETWORK_CACHE[key]


def paved_network_geometry(work_dir: Path, preset_id: str = "", scale: int = 0):
    """Plocha sítě zpevněných ploch (``build_paved_network``) z ``features.geojson`` jobu (les i s DTM); cache."""
    return _paved_network_cached(work_dir, preset_id, scale)[0]


def paved_network_feats(work_dir: Path, preset_id: str, scale: int) -> list[dict]:
    """Prvky zpevněných ploch po sloučení do sítě (les a MTBO), stejná geometrie jako ``paved_network_geometry``; cache."""
    return _paved_network_cached(work_dir, preset_id, scale)[2] or []


def road_clip_zone(work_dir: Path, preset_id: str = "", scale: int = 0):
    """Plochy jobu, přes které se silnice nekreslí (``road_clip_geometry``); cache podle mtime."""
    return _paved_network_cached(work_dir, preset_id, scale)[1]


# Sprint: parkoviště z DTM je přesné, silnice (ulička podélného stání) se uvnitř řeže už od 0,5 m od hrany
# (OSM parkoviště 2 m, ``ROAD_IN_PAVED_EDGE_M``); úzké stání 5–6 m by jinak jádro po odečtení 2 m nemělo.
SPRINT_DTM_PARKING_EDGE_M = 0.5


def sprint_parking_zone(work_dir: Path):
    """Sprint: sjednocení OSM parkovišť (``kind == "parking"``, bez mostů / tunelů) z ``features.geojson``
    a parkovišť z DTM – ``(zóna, jádro)`` shapely / None.

    OSM parkoviště kryté DTM parkovištěm se nekreslí (``drop_osm_parking_covered_by_dtm``), kreslí se plocha z DTM;
    bez ní v zóně by se OSM ulička uvnitř stání kreslila navíc přes plochu (Barrandov, DTM 1000257277884).
    Jádro = OSM zóna − ``ROAD_IN_PAVED_EDGE_M`` ∪ DTM − ``SPRINT_DTM_PARKING_EDGE_M`` (viz ``clip_road_in_paved``).
    """
    from shapely.ops import unary_union

    from app.pipeline.dtm_import import parking_geometry

    gj = work_dir / "osm_paths" / "features.geojson"
    try:
        feats = json.loads(gj.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        feats = []
    osm = road_clip_geometry([f for f in feats if (f.get("properties") or {}).get("kind") == "parking"])
    try:
        dtm = parking_geometry(work_dir)
    except Exception:
        dtm = None
    zones = [g for g in (osm, dtm) if g is not None and not g.is_empty]
    if not zones:
        return None, None
    cores = []
    if osm is not None and not osm.is_empty:
        cores.append(osm.buffer(-ROAD_IN_PAVED_EDGE_M))
    if dtm is not None and not dtm.is_empty:
        cores.append(dtm.buffer(-SPRINT_DTM_PARKING_EDGE_M))
    return unary_union(zones), unary_union(cores)


# Les a MTBO: silnice přes zpevněnou plochu (typicky jízdní pruh na parkovišti) se uvnitř plochy nekreslí,
# zůstane jen napojení na hranu. Kratší průchod nebo silnice jen podél okraje (do ``ROAD_IN_PAVED_EDGE_M`` m
# od hrany, nepřesnost OSM) se neřeže.
ROAD_IN_PAVED_MIN_M = 6.0
ROAD_IN_PAVED_EDGE_M = 2.0
# Silnice končící kus před plochou sítě (OSM konec nedotažený k parkovišti): konec se prodlouží rovně až o tolik mm
# mapy k hraně plochy (``end_at_edge(extend_m=…)``), dřív jen přichycení do 1,5 m na nejbližší bod.
ROAD_EDGE_REACH_MM = 0.5


def clip_road_in_paved(
    coords: list, paved, min_run_m: float = ROAD_IN_PAVED_MIN_M, edge_m: float = ROAD_IN_PAVED_EDGE_M, core=None
) -> list[list[tuple[float, float]]]:
    """Části silnice mimo zpevněnou plochu ``paved`` (shapely).

    Vnitřní úsek se vynechá celý (od hrany k hraně), je-li delší než ``min_run_m`` a zasahuje-li dál než
    ``edge_m`` od hrany plochy; jinak silnice zůstává. ``core`` = předpočítané ``paved.buffer(-edge_m)``.
    """
    if paved is None or paved.is_empty or len(coords) < 2:
        return [coords]
    from shapely.geometry import LineString
    from shapely.ops import linemerge, unary_union

    line = LineString(coords)
    inside = line.intersection(zone_index.local_zone(paved, line, 1.0))
    if inside.is_empty:
        return [coords]
    parts = [inside] if inside.geom_type == "LineString" else [g for g in getattr(inside, "geoms", []) if g.geom_type == "LineString"]
    if len(parts) > 1:
        merged = linemerge(parts)
        parts = [merged] if merged.geom_type == "LineString" else list(merged.geoms)
    if core is None:
        core = paved.buffer(-edge_m) if edge_m > 0 else paved
    runs = [p for p in parts if p.length >= min_run_m and not core.is_empty and p.intersects(core)]
    if not runs:
        return [coords]
    from app.pipeline.dtm_sidewalks import clip_outside

    return clip_outside(coords, unary_union(runs).buffer(0.01, cap_style=2), min_len_m=1.0)


def road_zone_geometry(features: list[dict], parking=None):
    """Pás ``SIDEWALK_ROAD_NEAR_M`` m kolem os silnic (``road_*``, i mosty) z prvků cest, sečtený se zpevněnou
    plochou (``parking`` = shapely, rozšířená o ``SIDEWALK_PARKING_NEAR_M`` m); None bez silnic i plochy."""
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    lines = []
    for feat in features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") == "LineString" and len(coords) >= 2 and path_draw_highway(hw).startswith("road_"):
            lines.append(LineString(coords))
    parts = [unary_union(lines).buffer(SIDEWALK_ROAD_NEAR_M)] if lines else []
    if parking is not None and not parking.is_empty:
        parts.append(parking.buffer(SIDEWALK_PARKING_NEAR_M))
    return unary_union(parts) if parts else None


def road_drawn_halfwidths(features: list[dict], preset_id: str, scale: int, road_widths=None) -> list[tuple]:
    """Silnice z prvků cest jako ``(LineString, půlka šířky kresby v m, highway)``.

    ``road_widths`` (les, ``dtm_widths.WidthIndex``): šířka symbolu zvoleného podle DTM (502.1 je širší než kód z tagu).
    """
    from shapely.geometry import LineString

    widths: dict[str, float] = {}
    out = []
    for feat in features:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") != "LineString" or len(coords) < 2 or not path_draw_highway(hw).startswith("road_"):
            continue
        key = hw
        if (feat.get("properties") or {}).get(STROKE_CODE_PROP) or (
            road_widths is not None and not is_bridge_highway(hw) and not is_tunnel_highway(hw)
        ):
            tag_code = osm_oom_code(hw, preset_id)
            if tag_code:
                # symbol po pravidle tahu (``stroke_code``), jinak podle šířky z DTM
                code = _osm_line_code(-1, feat, preset_id, road_widths=road_widths)
                if code != tag_code:
                    key = "code:" + code
                    if key not in widths:
                        from app.pipeline.oom_symbol_map import symbol_line_width_mm

                        mm = symbol_line_width_mm(preset_id, scale, code)
                        widths[key] = (
                            mm_to_ground_m(mm, scale) / 2.0 if mm else drawn_symbol_width_m(hw, preset_id, scale) / 2.0
                        )
        if key not in widths:
            widths[key] = drawn_symbol_width_m(hw, preset_id, scale) / 2.0
        out.append((LineString(coords), widths[key], hw))
    return out


# Les a MTBO: plocha silnic z DTM dál než tolik m od každé OSM silnice je silnice, která v OSM chybí (kreslí ji ZABAGED);
# chodník podél ní se zahazuje jako u silnic z OSM. Kusy menší než ``DTM_ONLY_ROAD_MIN_M2`` / kratší než ``DTM_ONLY_ROAD_MIN_LEN_M``
# jsou zbytky rozšíření a zálivů, ne silnice.
DTM_ONLY_ROAD_OSM_M = 8.0
DTM_ONLY_ROAD_MIN_M2 = 30.0
DTM_ONLY_ROAD_MIN_LEN_M = 15.0


# Silnice jen v DTM se bere jen tam, kde ji opravdu kreslí ZABAGED (osa Ulice / SilniceDalnice do tolika m od plochy);
# jinak by se zahodil chodník podél silnice, kterou mapa vůbec nekreslí (D23: pěšina 216 m u 50.024969, 14.380944).
DTM_ONLY_ROAD_ZABAGED_M = 6.0
_ZABAGED_ROAD_LAYERS = ("Ulice", "SilniceDalnice", "SilniceNeevidovana")


def _zabaged_road_lines(archive: Path):
    """Osy ZABAGED Ulice / SilniceDalnice z archivu (shapely) nebo None."""
    try:
        import io

        import shapefile
        from shapely.geometry import LineString
        from shapely.ops import unary_union

        lines = []
        with ZipFile(archive) as zf:
            names = set(zf.namelist())
            for stem in _ZABAGED_ROAD_LAYERS:
                if not {f"{stem}.shp", f"{stem}.shx", f"{stem}.dbf"} <= names:
                    continue
                reader = shapefile.Reader(
                    shp=io.BytesIO(zf.read(f"{stem}.shp")),
                    shx=io.BytesIO(zf.read(f"{stem}.shx")),
                    dbf=io.BytesIO(zf.read(f"{stem}.dbf")),
                )
                for shp in reader.iterShapes():
                    if shp.shapeType == 0 or len(shp.points) < 2:
                        continue
                    parts = list(shp.parts) + [len(shp.points)]
                    for a, b in zip(parts, parts[1:]):
                        pts = [(float(x), float(y)) for x, y in shp.points[a:b]]
                        if len(pts) >= 2:
                            lines.append(LineString(pts))
        return unary_union(lines) if lines else None
    except Exception:
        return None


def dtm_only_road_geometry(work_dir: Path, road_feats: list[dict]):
    """Části plochy silnic z DTM bez OSM silnice do ``DTM_ONLY_ROAD_OSM_M`` m, které kreslí ZABAGED (shapely) nebo None."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    from app.pipeline import dtm_import as di
    from app.pipeline.dtm_sidewalks import _long_side

    zab = _ZABAGED_PAVED.get()
    zab_roads = _zabaged_road_lines(Path(zab[0])) if zab else None
    if zab_roads is None or zab_roads.is_empty:
        return None  # bez ZABAGED mapa takovou silnici nekreslí → chodník zůstává
    roads = di.road_geometry(work_dir, "mixed")
    if roads is None or roads.is_empty:
        return None
    lines = []
    for feat in road_feats:
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") == "LineString" and len(coords) >= 2 and path_draw_highway(hw).startswith("road_"):
            lines.append(LineString([(float(x), float(y)) for x, y in coords]))
    rest = roads.difference(unary_union(lines).buffer(DTM_ONLY_ROAD_OSM_M)) if lines else roads
    near_zab = zab_roads.buffer(DTM_ONLY_ROAD_ZABAGED_M)
    polys = [
        g
        for g in getattr(rest, "geoms", [rest])
        if g.geom_type == "Polygon"
        and g.area >= DTM_ONLY_ROAD_MIN_M2
        and _long_side(g) >= DTM_ONLY_ROAD_MIN_LEN_M
        and g.intersects(near_zab)
    ]
    return unary_union(polys) if polys else None


def sidewalk_road_zone_geometry(
    features: list[dict],
    paved,
    *,
    preset_id: str,
    scale: int,
    sidewalk_highway: str = "sidewalk",
    road_widths=None,
    reach_m: float | None = None,
):
    """Les / MTBO: pás, ve kterém by chodník splynul se silnicí nebo okrajem zpevněné plochy (shapely nebo None).

    Šířka podle skutečných symbolů: půlka kresby silnice (okraje plochy) + půlka kresby chodníku
    + ``LINE_MIN_GAP_MM``; v metrech podle měřítka. Nahrazuje pevných ``SIDEWALK_ROAD_NEAR_M`` m.
    ``road_widths`` (les, ``dtm_widths.WidthIndex``): silnice má šířku symbolu zvoleného podle DTM
    (silnice přepnutá na 502.1 dostane širší pás). ``reach_m`` místo půlky chodníku a mezery (0 = jen kresba silnice).
    """
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    reach = (
        reach_m
        if reach_m is not None
        else drawn_symbol_width_m(sidewalk_highway, preset_id, scale) / 2.0 + mm_to_ground_m(LINE_MIN_GAP_MM, scale)
    )
    parts = [line.buffer(half + reach) for line, half, _hw in road_drawn_halfwidths(features, preset_id, scale, road_widths)]
    if paved is not None and not paved.is_empty:
        # Jen pás vně plochy: cesta přes plochu se řeže na hraně (``path_cut_zone``), ne tady o kus dřív.
        parts.append(paved.buffer(paved_edge_width_m(preset_id, scale) / 2.0 + reach).difference(paved))
    return unary_union(parts) if parts else None


# Les a MTBO: kromě chodníku (``footway=sidewalk``) se u silnice zahazuje i pěšina bez tagu chodníku
# (way/227971133 u Brichtovy je jen ``highway=footway``) – v měřítku se slije stejně.
SIDEWALK_DEDUP_BASES = frozenset({"sidewalk", "footway", "path"})
# Les: i cyklostezka souběžná se silnicí (way/69720778 u Ke Smíchovu); MTBO ji kvůli jezdcům nechává.
SIDEWALK_DEDUP_BASES_LES = SIDEWALK_DEDUP_BASES | {"cycleway", "cycleway_paved"}


def sidewalk_dedup_bases(preset_id: str) -> frozenset[str]:
    """Třídy cest, které se u silnice zahazují (les širší než MTBO)."""
    return SIDEWALK_DEDUP_BASES if preset_id.startswith("mtbo") else SIDEWALK_DEDUP_BASES_LES


def is_sidewalk_beside_road(
    highway: str, coords: list, road_zone, bases: frozenset[str] = SIDEWALK_DEDUP_BASES, bridge_zone=None
) -> bool:
    """Chodník (na povrchu) souběžný se silnicí: aspoň ``SIDEWALK_ROAD_SHARE`` délky v pásu kolem silnice.

    Chodník na mostě se posuzuje jen proti pásu silnic na mostě (``bridge_zone``, ``road_bridge_zone``): chodník
    silničního mostu (way/1157857315 u way/4878104) se zahodí, lávka přes silnici nebo vedle ní zůstane."""
    if len(coords) < 2 or path_draw_highway(highway) not in bases or is_tunnel_highway(highway):
        return False
    from shapely.geometry import LineString

    if is_bridge_highway(highway):
        if bridge_zone is None or is_road_bridge_highway(highway):
            return False
        line = LineString(coords)
        return line.length > 0 and line.intersection(bridge_zone).length >= SIDEWALK_ROAD_SHARE * line.length
    if road_zone is None:
        return False
    line = LineString(coords)
    local = zone_index.local_zone(road_zone, line, 1.0)  # pás silnic celé mapy jen v okolí čáry
    if line.length <= 0 or line.intersection(local).length < SIDEWALK_ROAD_SHARE * line.length:
        return False
    # Zbytek mimo pás, který je sám o sobě souvislá cesta (way/1451823252: chodník podél K Barrandovu pokračuje
    # kolem hřiště), se nezahazuje s celou čárou – souběžné úseky ořízne ``sidewalk_parallel_zone``.
    rest = line.difference(local)
    pieces = [rest] if rest.geom_type == "LineString" else [g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"]
    return not any(p.length >= SIDEWALK_KEEP_REST_M for p in pieces)


# Chodník je „vedle silnice“, když v jejím pásu (``road_zone``) běží souvisle aspoň tolik m (kratší průchod = přechod / křížení).
SIDEWALK_BESIDE_MIN_RUN_M = 40.0
# Souvislý zbytek chodníku mimo pás silnice aspoň tolik m je samostatná cesta: čára se nezahodí celá, jen souběžné úseky.
SIDEWALK_KEEP_REST_M = 30.0


def sidewalk_parallel_zone(highway: str, coords: list, road_zone, bases: frozenset[str] = SIDEWALK_DEDUP_BASES):
    """Úseky chodníku souběžné se silnicí / parkovištěm (shapely) nebo None.

    Souvislé části čáry v ``road_zone`` delší než ``SIDEWALK_BESIDE_MIN_RUN_M`` m; sloučený chodník (stovky metrů) se tak
    ořízne jen tam, kde skutečně vede podél silnice, a zbytek zůstane.
    """
    if road_zone is None or len(coords) < 2:
        return None
    if (
        path_draw_highway(highway) not in bases
        or is_bridge_highway(highway)
        or is_tunnel_highway(highway)
    ):
        return None
    from shapely.geometry import LineString
    from shapely.ops import linemerge, unary_union

    line = LineString(coords)
    if line.length <= 0:
        return None
    inside = line.intersection(zone_index.local_zone(road_zone, line, 1.0))
    if inside.is_empty:
        return None
    parts = [inside] if inside.geom_type == "LineString" else [g for g in getattr(inside, "geoms", []) if g.geom_type == "LineString"]
    if len(parts) > 1:
        merged = linemerge(parts)
        parts = [merged] if merged.geom_type == "LineString" else list(merged.geoms)
    runs = [p for p in parts if p.length >= SIDEWALK_BESIDE_MIN_RUN_M]
    return unary_union(runs).buffer(0.02) if runs else None


def drawn_width_m(highway: str) -> float:
    """Přibližná šířka kresby cesty v terénu (m) – pro ohraničení lávek."""
    base = path_draw_highway(highway)
    if base in {"sidewalk", "steps"}:
        return 1.4
    if base == "cycleway_paved":
        return 4.0
    if base == "road_1":
        return 2.0
    if base.startswith("road_"):
        return 4.0
    if base in {"track", "track_fast"}:
        return 2.0
    return 1.0


# Les a MTBO: cesta v tunelu / pod terénem delší než tolik m se nekreslí (podchod pod silnicí zůstává).
TUNNEL_MAX_DRAW_M = 40.0
# Les a MTBO: mezi kresbou dvou souběžných čar (silnice × chodník, okraj plochy × silnice) musí zůstat aspoň
# tolik mm bílé, jinak čáry splynou a nejsou čitelné.
LINE_MIN_GAP_MM = 0.35
# MTBO: pěšina podél okraje ploch z DTM (koridor, chodníky) se zahodí jen do této mezery od obrubníku 501.100;
# 0,35 mm by v Praze 5 zahodilo i chodníky za pásem zeleně a samostatné cesty (čitelné od 0,15 mm).
MTBO_DTM_EDGE_GAP_MM = 0.15
# Les: koridor z DTM je širší než dřívější čára silnice a chodník 3,5 m od jeho hrany by v 1:10000 splýval s okrajem 501.2,
# proto stejná mezera jako u pásu podél čáry silnice.
FOREST_DTM_EDGE_GAP_MM = LINE_MIN_GAP_MM
# Okraj zpevněné plochy (ISOM 501.2 0,14 mm), když ho sada nemá (MTBO kreslí okraj v 501.0).
PAVED_EDGE_FALLBACK_MM = 0.14


def mm_to_ground_m(mm: float, scale: int) -> float:
    """Délka na papíře (mm) → metry v terénu pro dané měřítko."""
    return mm * scale / 1000.0


def drawn_symbol_width_m(highway: str, preset_id: str, scale: int) -> float:
    """Šířka kresby cesty v terénu (m) podle skutečné šířky symbolu v sadě; bez symbolu ``drawn_width_m``."""
    from app.pipeline.oom_symbol_map import symbol_line_width_mm

    code = osm_oom_code(highway, preset_id)
    mm = symbol_line_width_mm(preset_id, scale, code) if code else None
    if not mm and code:
        from app.pipeline.oom_symbol_map import symbol_width_mm

        mm = symbol_width_mm(preset_id, scale, code)  # kombinovaný symbol (502.0 dálnice: nejširší část)
    if not mm:
        return drawn_width_m(highway)
    return mm_to_ground_m(mm, scale)


def paved_edge_width_m(preset_id: str, scale: int) -> float:
    """Šířka okraje zpevněné plochy (les 501.2, MTBO 501.100) v terénu (m)."""
    from app.pipeline.oom_symbol_map import symbol_line_width_mm

    mm = symbol_line_width_mm(preset_id, scale, paved_edge_code(preset_id)) or PAVED_EDGE_FALLBACK_MM
    return mm_to_ground_m(mm, scale)


def bridge_entrance_edges(
    items: list[tuple[list[tuple[float, float]], str]],
) -> list[list[tuple[float, float]]]:
    """Hrany lávek pro symbol 512.100 (S-JTSK), kde lávka kříží jinou cestu.

    Dvě krátké hrany podél okrajů kresby lávky (offset = půlka šířky kresby),
    každá dlouhá jako šířka křižované cesty. Směr čáry určuje, na kterou stranu
    míří trojúhelníky symbolu. Rovnoběžné cesty (sin < 0,2), tunely a další
    lávky se nepočítají.
    """
    try:
        from shapely.geometry import LineString
    except ImportError:
        return []

    def tangent(line, d):
        a = line.interpolate(max(0.0, d - 1.0))
        b = line.interpolate(min(line.length, d + 1.0))
        dx, dy = b.x - a.x, b.y - a.y
        n = math.hypot(dx, dy) or 1.0
        return dx / n, dy / n

    bridges = []
    lower = []
    for pts, hw in items:
        if len(pts) < 2:
            continue
        line = LineString(pts)
        if is_tunnel_highway(hw):
            continue
        if is_bridge_highway(hw):
            bridges.append((line, hw))
        else:
            lower.append((line, hw))
    edges: list[list[tuple[float, float]]] = []
    for bridge, bhw in bridges:
        hb = drawn_width_m(bhw) / 2.0
        bminx, bminy, bmaxx, bmaxy = bridge.bounds
        for line, lhw in lower:
            lminx, lminy, lmaxx, lmaxy = line.bounds
            if lminx > bmaxx or lmaxx < bminx or lminy > bmaxy or lmaxy < bminy:
                continue
            inter = bridge.intersection(line)
            points = (
                [inter]
                if inter.geom_type == "Point"
                else [g for g in getattr(inter, "geoms", []) if g.geom_type == "Point"]
            )
            for p in points:
                s_b = bridge.project(p)
                if s_b <= _BRIDGE_EDGE_END_CLEAR_M or bridge.length - s_b <= _BRIDGE_EDGE_END_CLEAR_M:
                    continue  # křížení u konce lávky je napojení na cestu, ne průchod
                s_l = line.project(p)
                if (s_l <= _BRIDGE_EDGE_END_CLEAR_M or line.length - s_l <= _BRIDGE_EDGE_END_CLEAR_M) and sum(
                    1 for other, _ohw in lower if other.distance(p) <= 0.5
                ) < 2:
                    continue  # cesta končí na lávce a dál nepokračuje (schody na lávku)
                tb = tangent(bridge, s_b)
                tl = tangent(line, line.project(p))
                sin = abs(tb[0] * tl[1] - tb[1] * tl[0])
                if sin < _BRIDGE_EDGE_MIN_SIN:
                    continue
                half = min(
                    _BRIDGE_EDGE_MAX_HALF_M, (drawn_width_m(lhw) / 2.0 + 0.5) / sin
                )
                nx, ny = -tb[1], tb[0]
                for side in (1, -1):
                    cx, cy = p.x + side * hb * nx, p.y + side * hb * ny
                    a = (cx - half * tb[0], cy - half * tb[1])
                    c = (cx + half * tb[0], cy + half * tb[1])
                    edges.append([c, a] if side == 1 else [a, c])
    return edges


# Les a MTBO: malé zalomené schody (do „L“, „C“, typicky o patro níž na pár metrech) se nekreslí – v měřítku
# z nich zbude nečitelný háček. Obdoba ``dtm_sidewalks.is_complex_stairs`` ze sprintu (tam pro schodiště z DTM).
COMPLEX_STEPS_MAX_EXTENT_M = 15.0
COMPLEX_STEPS_MIN_SPREAD_M = 2.0
_STEPS_JOIN_M = 0.5


def small_complex_steps(features: list[dict]) -> set[int]:
    """Indexy prvků OSM schodů (na povrchu), které tvoří malé zalomené schodiště.

    Navazující čáry schodů (konce do ``_STEPS_JOIN_M`` m) tvoří jedno schodiště. Je zalomené, když jeho nejmenší
    otočený obdélník má kratší stranu aspoň ``COMPLEX_STEPS_MIN_SPREAD_M`` m (rovné schody ~0), a malé, když delší
    strana nepřesáhne ``COMPLEX_STEPS_MAX_EXTENT_M`` m.
    """
    try:
        from shapely.geometry import LineString, MultiLineString
    except ImportError:
        return set()
    from app.pipeline.dtm_import import is_surface_steps

    idx: list[int] = []
    for i, feat in enumerate(features):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") == "LineString" and len(coords) >= 2 and is_surface_steps(hw):
            idx.append(i)
    if not idx:
        return set()
    lines = {i: LineString(features[i]["geometry"]["coordinates"]) for i in idx}
    parent = {i: i for i in idx}

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for n, i in enumerate(idx):
        for j in idx[n + 1 :]:
            if lines[i].distance(lines[j]) <= _STEPS_JOIN_M:
                parent[find(i)] = find(j)
    groups: dict[int, list[int]] = {}
    for i in idx:
        groups.setdefault(find(i), []).append(i)
    out: set[int] = set()
    for members in groups.values():
        rect = MultiLineString([lines[i] for i in members]).minimum_rotated_rectangle
        if rect.geom_type != "Polygon":
            continue  # rovná čára
        pts = list(rect.exterior.coords)
        sides = sorted(LineString(pts[k : k + 2]).length for k in range(2))
        if sides[0] >= COMPLEX_STEPS_MIN_SPREAD_M and sides[1] <= COMPLEX_STEPS_MAX_EXTENT_M:
            out.update(members)
    return out


# Les a MTBO: krátká účelová komunikace (service), která napojuje silnici kreslenou 502 na zpevněnou plochu
# nebo budovu (garáže), se kreslí jako silnice 502 – plynule navazuje (way/1032671443, way/1126936158).
# Jen když se kresba vejde: mezi budovami musí být místo na šířku symbolu 502.
SERVICE_LINK_MAX_M = 60.0
SERVICE_LINK_SNAP_M = 1.5
SERVICE_LINK_END_FREE_M = 3.0  # konce (vjezd do garáže pod budovou) se na místo nekontrolují


def service_link_indexes(
    features: list[dict],
    paved,
    buildings,
    *,
    preset_id: str,
    scale: int,
    to_buildings: bool = True,
    road_features: list[dict] | None = None,
) -> set[int]:
    """Indexy čar ``road_1`` / ``road_2`` (service), které kreslit jako 502 (viz ``SERVICE_LINK_MAX_M``).

    ``to_buildings=False``: jen spojky končící na ``paved`` (budovy slouží jen ke kontrole, zda se kresba vejde).
    ``road_features``: silnice 502 / 502.1 z jiného seznamu (mixed: ulice kreslí ZABAGED, v ``features`` nejsou).
    """
    try:
        from shapely.geometry import LineString, Point
        from shapely.ops import substring, unary_union
    except ImportError:
        return set()
    major = []
    cand = []
    for src, items in (("cand", features), ("major", features if road_features is None else road_features)):
        for i, feat in enumerate(items):
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            hw = str((feat.get("properties") or {}).get("highway") or "")
            if geom.get("type") != "LineString" or len(coords) < 2 or is_bridge_highway(hw) or is_tunnel_highway(hw):
                continue
            base = path_draw_highway(hw)
            if src == "major" and base in {"road_3", "road_4"}:
                major.append(LineString(coords))
            elif src == "cand" and base in {"road_1", "road_2"}:
                cand.append((i, LineString(coords)))
    if not major or not cand:
        return set()
    majors = unary_union(major)
    targets = [g for g in (paved, buildings if to_buildings else None) if g is not None and not g.is_empty]
    if not targets:
        return set()
    target = unary_union(targets)
    half = drawn_symbol_width_m("road_3", preset_id, scale) / 2.0
    out: set[int] = set()
    for i, line in cand:
        if line.length > SERVICE_LINK_MAX_M:
            continue
        a, b = Point(line.coords[0]), Point(line.coords[-1])
        da, db = a.distance(majors), b.distance(majors)
        far = b if da <= db else a
        if min(da, db) > SERVICE_LINK_SNAP_M or far.distance(target) > SERVICE_LINK_SNAP_M:
            continue
        if far.distance(majors) <= SERVICE_LINK_SNAP_M:
            continue  # spojka dvou silnic, ne vjezd
        if buildings is not None and not buildings.is_empty and line.length > 2 * SERVICE_LINK_END_FREE_M:
            mid = substring(line, SERVICE_LINK_END_FREE_M, line.length - SERVICE_LINK_END_FREE_M)
            if mid.buffer(half, cap_style=2).intersection(buildings).area > 1.0:
                continue  # kresba 502 by vedla přes budovu
        out.add(i)
    return out


def parking_link_strips(
    feats: list[dict], path_features: list[dict], *, preset_id: str, scale: int, road_widths=None
) -> dict[int, object]:
    """Les a MTBO: účelové spojky silnice → parkoviště (``service_link_indexes``) jako pruh zpevněné plochy.

    Pruh v šířce kresby 502 od okraje kresby silnice (les: šířka podle DTM) k parkovišti; index čáry → plocha.
    Čára spojky se pak nekreslí, plocha se napojí na parkoviště a okraj 501.2 se u silnice přeruší.
    """
    try:
        from shapely.geometry import LineString, shape
        from shapely.ops import unary_union
    except ImportError:
        return {}

    def _polys(kinds):
        out = []
        for f in feats:
            geom = f.get("geometry") or {}
            if (f.get("properties") or {}).get("kind") in kinds and geom.get("type") in ("Polygon", "MultiPolygon"):
                try:
                    g = shape(geom)
                except (ValueError, TypeError):
                    continue
                out.append(g if g.is_valid else g.buffer(0))
        return unary_union(out) if out else None

    parking = _polys({"parking"})
    if parking is None or parking.is_empty:
        return {}
    links = service_link_indexes(
        path_features, parking, _polys(_OSM_BUILDING_KINDS), preset_id=preset_id, scale=scale, to_buildings=False
    )
    if not links:
        return {}
    band = major_road_band(path_features, preset_id=preset_id, scale=scale, road_widths=road_widths)
    half = drawn_symbol_width_m("road_3", preset_id, scale) / 2.0
    out: dict[int, object] = {}
    for i in sorted(links):
        strip = LineString(path_features[i]["geometry"]["coordinates"]).buffer(half, cap_style=2)
        if band is not None:
            strip = strip.difference(band)
        if not strip.is_empty and strip.area > 0:
            out[i] = strip
    return out


def extend_parking_by_links(
    work_dir: Path, feats: list[dict], path_features: list[dict], preset_id: str, scale: int
) -> list[dict]:
    """Les a MTBO: k parkovištím přidá pruhy účelových spojek ze silnice (``parking_link_strips``)."""
    if preset_id.startswith("sprint"):
        return feats
    road_widths = None
    if uses_dtm_widths(preset_id):
        from app.pipeline.dtm_widths import dtm_width_indexes

        road_widths = dtm_width_indexes(work_dir)[0]
    strips = parking_link_strips(feats, path_features, preset_id=preset_id, scale=scale, road_widths=road_widths)
    if not strips:
        return feats
    from shapely.geometry import mapping

    return feats + [
        {"type": "Feature", "properties": {"kind": "parking", "link": True}, "geometry": mapping(g)}
        for g in strips.values()
    ]


def major_road_band(
    features: list[dict], *, preset_id: str, scale: int, road_widths=None, service_links=frozenset()
):
    """Les a MTBO: kresba silnic 502 / 502.1 (pás půlky šířky symbolu, rovné konce) – shapely nebo None.

    Kód se volí stejně jako při kreslení (šířka z DTM, krátká účelová komunikace bez DTM, spojky 502). Černé
    cesty (menší silnice, vozové cesty, pěšiny) přes tento pás nevedou, končí na jeho okraji.
    """
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return None
    from app.pipeline.oom_symbol_map import symbol_line_width_mm

    parts = []
    widths: dict[str, float] = {}
    for i, feat in enumerate(features):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((feat.get("properties") or {}).get("highway") or "")
        if geom.get("type") != "LineString" or len(coords) < 2 or not path_draw_highway(hw).startswith("road_"):
            continue
        if is_bridge_highway(hw) or is_tunnel_highway(hw):
            continue
        code = _osm_line_code(i, feat, preset_id, road_widths=road_widths, service_links=service_links)
        if not is_major_road_code(code, preset_id, scale):
            continue
        if code not in widths:
            mm = symbol_line_width_mm(preset_id, scale, code)
            widths[code] = mm_to_ground_m(mm, scale) / 2.0 if mm else drawn_symbol_width_m("road_3", preset_id, scale) / 2.0
        parts.append(LineString(coords).buffer(widths[code], cap_style=2))
    return unary_union(parts) if parts else None


# Souběh kopie silnice s kreslenou černou silnicí delší než tohle se do pásu silnic s výplní nebere (křížení je kratší).
OWN_BLACK_RUN_M = 15.0
OWN_BLACK_TOL_M = 1.0


def drop_own_black_runs(
    band_feats: list[dict], drawn_feats: list[dict], *, preset_id: str, scale: int, road_widths=None, service_links=frozenset()
) -> list[dict]:
    """Prvky pro ``major_road_band`` bez úseků, kde kopie silnice (``paths_osm``) leží na kreslené černé silnici.

    Pás silnic s výplní se staví z jiné kopie silnic než kresba; pravidlo tahu na ní může dát jiný symbol
    (``stroke_code``). Úsek kreslený černě by pak ořízl pás jeho vlastní kopie a silnice by zmizela (Barrandov,
    revize skládání silnic 2026-11-05, chyba A). Vyřadí se jen souběhy delší než ``OWN_BLACK_RUN_M``; křížení
    s černou silnicí v pásu zůstane, aby černá končila na okraji.
    """
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union
    except ImportError:
        return band_feats
    from app.pipeline.dtm_sidewalks import clip_outside

    black = []
    for i, f in enumerate(drawn_feats):
        g = f.get("geometry") or {}
        c = g.get("coordinates") or []
        hw = str((f.get("properties") or {}).get("highway") or "")
        if g.get("type") != "LineString" or len(c) < 2 or not path_draw_highway(hw).startswith("road_"):
            continue
        if is_bridge_highway(hw) or is_tunnel_highway(hw) or (f.get("properties") or {}).get("source") == "zabaged":
            continue
        code = _osm_line_code(i, f, preset_id, road_widths=road_widths, service_links=service_links)
        if code is None or is_major_road_code(code, preset_id, scale):
            continue
        black.append(LineString([(float(p[0]), float(p[1])) for p in c]))
    if not black:
        return band_feats
    zone = unary_union(black).buffer(OWN_BLACK_TOL_M)
    from shapely.prepared import prep

    zp = prep(zone)
    out = []
    for f in band_feats:
        g = f.get("geometry") or {}
        c = g.get("coordinates") or []
        if g.get("type") != "LineString" or len(c) < 2:
            out.append(f)
            continue
        ln = LineString([(float(p[0]), float(p[1])) for p in c])
        if not zp.intersects(ln):
            out.append(f)
            continue
        hit = ln.intersection(zone)
        runs = [h for h in getattr(hit, "geoms", [hit]) if h.geom_type == "LineString" and h.length >= OWN_BLACK_RUN_M]
        if not runs:
            out.append(f)
            continue
        cut = unary_union(runs).buffer(0.05, cap_style=2)
        for seg in clip_outside([(float(p[0]), float(p[1])) for p in c], cut):
            if len(seg) >= 2:
                out.append(
                    {
                        "type": "Feature",
                        "properties": dict(f.get("properties") or {}),
                        "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in seg]},
                    }
                )
    return out


def _road_feature_key(f: dict) -> tuple:
    return tuple(tuple(round(float(v), 2) for v in c[:2]) for c in ((f.get("geometry") or {}).get("coordinates") or []))


def _fork_dists(
    pts: list[tuple[float, float]], others: list[list[tuple[float, float]]], tol_m: float = 0.5
) -> list[tuple[float, float]]:
    """Uzly rozvětvení na čáře ``pts`` jako ``(vzdálenost po čáře, nejdelší souběh)``: konce čar ``others``, které na ní
    leží (do ``tol_m``, ``FORK_RUN_MAX_M``), konce ``pts`` ležící na některé z ``others`` a křížení s nimi (``FORK_END_RUN_MAX_M``)."""
    if len(pts) < 2 or not others:
        return []
    from shapely.geometry import LineString, Point

    ln = LineString(pts)
    lines = [LineString(o) for o in others if len(o) >= 2]
    out = []
    for o in lines:
        for e in (o.coords[0], o.coords[-1]):
            p = Point(e)
            if ln.distance(p) <= tol_m:
                out.append((ln.project(p), FORK_RUN_MAX_M))
    for d, e in ((0.0, pts[0]), (ln.length, pts[-1])):
        if any(o.distance(Point(e)) <= tol_m for o in lines):
            out.append((d, FORK_END_RUN_MAX_M))
    for o in lines:
        # křížení v uzlu (Do Klukovic × Tréglova × Werichova: rameno užší leží v prodloužení ramene širší)
        hit = ln.intersection(o)
        for g in getattr(hit, "geoms", [hit]):
            if g.geom_type == "Point":
                out.append((ln.project(g), FORK_END_RUN_MAX_M))
    return out


# Výsledek ``mixed_osm_road_fix`` podle (work_dir, stav souborů) – během sestavení mapy se volá několikrát.
_MIXED_ROAD_FIX_CACHE: dict[tuple, tuple[list[dict], set]] = {}


def mixed_osm_road_fix(work_dir: Path) -> tuple[list[dict], set]:
    """``(vrácené OSM silnice, klíče silnic z paths_mixed, které nahradí širší vrácená)`` – viz ``mixed_osm_roads_missing``.

    Výsledek se pamatuje, dokud se ``paths_osm`` / ``paths_mixed`` nezmění (volání vrací hluboké kopie).
    """
    paths = [work_dir / "osm_paths" / "paths_osm.geojson", work_dir / "osm_paths" / "paths_mixed.geojson"]
    try:
        key = (str(work_dir.resolve()), *((st.st_mtime_ns, st.st_size) for st in (q.stat() for q in paths)))
    except OSError:
        return [], set()
    if key not in _MIXED_ROAD_FIX_CACHE:
        if len(_MIXED_ROAD_FIX_CACHE) >= 8:
            _MIXED_ROAD_FIX_CACHE.clear()
        _MIXED_ROAD_FIX_CACHE[key] = _mixed_osm_road_fix(work_dir)
    added, superseded = _MIXED_ROAD_FIX_CACHE[key]
    return copy.deepcopy(added), set(superseded)  # volající prvky upravují


def _mixed_osm_road_fix(work_dir: Path) -> tuple[list[dict], set]:
    """Výpočet pro ``mixed_osm_road_fix``.

    OSM silnice z ``paths_osm``, které v ``paths_mixed`` nejsou, se s jejími silnicemi (jen ``road_*``, ne chodníky –
    souběžný chodník by tertiary way/930887514 „pokryl“) dedupují jako v mixed (``dedup_osm_prefer_wider``): užší
    souběžná se nevrací, a když je vrácená širší než silnice z mixed (primary + service, 50.03286, 14.38235), užší
    z mixed se nekreslí.
    """
    try:
        osm = json.loads((work_dir / "osm_paths" / "paths_osm.geojson").read_text(encoding="utf-8")).get("features") or []
        mixed = json.loads((work_dir / "osm_paths" / "paths_mixed.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return [], set()

    def _is_road(f):
        geom = f.get("geometry") or {}
        return (
            geom.get("type") == "LineString"
            and len(geom.get("coordinates") or []) >= 2
            and path_draw_highway(str((f.get("properties") or {}).get("highway") or "")).startswith("road_")
        )

    mixed_roads = [f for f in mixed if _is_road(f)]
    have = {_road_feature_key(f) for f in mixed}
    cand = [f for f in osm if _is_road(f) and _road_feature_key(f) not in have]
    if not cand:
        return [], set()
    both = mixed_roads + cand
    items = [
        ([(float(x), float(y)) for x, y, *_ in f["geometry"]["coordinates"]], str((f.get("properties") or {}).get("highway") or ""))
        for f in both
    ]
    kept, _dropped = dedup_osm_prefer_wider(items)
    keep = {tuple(tuple(round(v, 2) for v in c) for c in pts) for pts, _hw in kept}
    added = [f for f in cand if _road_feature_key(f) in keep]
    superseded = {_road_feature_key(f) for f in mixed_roads if _road_feature_key(f) not in keep} if added else set()
    if not added:
        return added, superseded
    # Souběh jen na části (service 118 m vedle primary 775 m, 50.03286, 14.38235) celá čára nepokryje:
    # užší silnice se ořízne po úsecích o širší, kde aspoň jedna z dvojice je vrácená z paths_osm.
    mixed_kept = [f for f in mixed_roads if _road_feature_key(f) not in superseded]

    def _pts(f):
        return [(float(c[0]), float(c[1])) for c in f["geometry"]["coordinates"]]

    def _hw(f):
        return str((f.get("properties") or {}).get("highway") or "")

    def _clippable(f):
        return not is_bridge_highway(_hw(f)) and not is_tunnel_highway(_hw(f))

    roads = [(f, False) for f in mixed_kept] + [(f, True) for f in added]
    ranks = sorted({highway_width_rank(_hw(f)) for f, _a in roads})
    idx_cache: dict[tuple[int, bool], _SegmentIndex | None] = {}

    def _wider_index(rank: int, added_only: bool):
        key = (rank, added_only)
        if key not in idx_cache:
            idx = None
            for f, is_added in roads:
                if (is_added or not added_only) and _clippable(f) and highway_width_rank(_hw(f)) > rank:
                    idx = idx or _SegmentIndex()
                    idx.add_line(_pts(f))
            idx_cache[key] = idx
        return idx_cache[key]

    # Kandidáti pro ``_fork_dists`` jen z okolí čáry (obálka + tolerance), ne všechny širší silnice mapy.
    from shapely.geometry import LineString, box
    from shapely.strtree import STRtree

    fork_cand = [(_pts(g), g_added, highway_width_rank(_hw(g))) for g, g_added in roads if _clippable(g)]
    fork_tree = STRtree([LineString(c[0]) for c in fork_cand]) if fork_cand else None

    def _fork_others(pts, rank: int, is_added: bool):
        if fork_tree is None:
            return []
        xs, ys = [x for x, _y in pts], [y for _x, y in pts]
        near = fork_tree.query(box(min(xs) - 1.0, min(ys) - 1.0, max(xs) + 1.0, max(ys) + 1.0))
        return [fork_cand[i][0] for i in sorted(int(i) for i in near) if (fork_cand[i][1] or is_added) and fork_cand[i][2] > rank]

    out_added: list[dict] = []
    for f, is_added in roads:
        if not _clippable(f) or highway_width_rank(_hw(f)) >= ranks[-1]:
            if is_added:
                out_added.append(f)
            continue
        idx = _wider_index(highway_width_rank(_hw(f)), not is_added)
        pts = _pts(f)
        forks = _fork_dists(pts, _fork_others(pts, highway_width_rank(_hw(f)), is_added))
        pieces = clip_parallel_to_centerlines(pts, idx, fork_dists=forks) if idx is not None else [pts]
        if len(pieces) == 1 and pieces[0] is pts:
            if is_added:
                out_added.append(f)
            continue
        for piece in pieces:
            cut_end = piece[0] != pts[0] or piece[-1] != pts[-1]
            if len(piece) < 2 or (cut_end and polyline_length(piece) < ZABAGED_REMNANT_MIN_M):
                continue
            out_added.append({**f, "geometry": {"type": "LineString", "coordinates": [list(c) for c in piece]}})
        if not is_added:
            superseded.add(_road_feature_key(f))
    return out_added, superseded


def mixed_osm_roads_missing(work_dir: Path) -> list[dict]:
    """OSM silnice (``road_*``) z ``paths_osm``, které v ``paths_mixed`` nejsou (zahozené proti ZABAGED Ulice, service).

    Les / MTBO: mixed je OSM doplněné o detaily ze ZABAGED, ulice tedy kreslí OSM (šířka z DTM, symbol podle tagů)
    a ZABAGED Ulice / SilniceDalnice se vynechají tam, kde je OSM má. Příprava OSM (sdílená se sprintem) zůstává.
    """
    return mixed_osm_road_fix(work_dir)[0]


def load_osm_wall_lines(work_dir: Path) -> list[list[tuple[float, float]]]:
    """OSM zdi (``kind == "wall"`` v ``features.geojson``) jako čáry v S-JTSK; ZABAGED Zed na nich ustoupí."""
    try:
        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return []
    out: list[list[tuple[float, float]]] = []
    for f in feats:
        geom = f.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if (f.get("properties") or {}).get("kind") != "wall" or geom.get("type") != "LineString" or len(coords) < 2:
            continue
        out.append([(float(x), float(y)) for x, y, *_ in coords])
    return out


def load_osm_road_lines(work_dir: Path) -> list[list[tuple[float, float]]]:
    """Les / MTBO (mixed): kreslené OSM silnice (``road_*`` z ``paths.geojson`` + ``mixed_osm_roads_missing``).

    ZABAGED Ulice / SilniceDalnice se dedupují jen proti nim, ne proti OSM chodníku vedle ulice (ten se často
    sám nekreslí – dedup u silnice – a ulice by zmizela úplně, 50.02916, 14.36073).
    """
    try:
        feats = json.loads((work_dir / "osm_paths" / "paths.geojson").read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        feats = []
    out: list[list[tuple[float, float]]] = []
    for f in feats + mixed_osm_roads_missing(work_dir):
        geom = f.get("geometry") or {}
        coords = geom.get("coordinates") or []
        hw = str((f.get("properties") or {}).get("highway") or "")
        if geom.get("type") == "LineString" and len(coords) >= 2 and path_draw_highway(hw).startswith("road_"):
            out.append([(float(x), float(y)) for x, y, *_ in coords])
    return out


def mixed_osm_road_band(work_dir: Path, preset_id: str, scale: int):
    """Les / MTBO v mixed: kresba OSM silnic z ``paths_mixed`` (pás půlky šířky symbolu, rovné konce) – shapely / None.

    ZABAGED Ulice / SilniceDalnice (a cesty) se o něj ořežou: OSM silnice zůstala v mixed, protože ji ZABAGED
    nepokryla z ``COVER_DROP`` celou (spojená z více ways), a ulice se kreslila dvakrát (Strakonická: ZABAGED 503
    na ose OSM 502.1). Šířka podle DTM jako při kreslení; mosty a tunely se nepočítají.
    """
    if preset_id.startswith("sprint"):
        return None
    gj = work_dir / "osm_paths" / "paths_mixed.geojson"
    try:
        feats = json.loads(gj.read_text(encoding="utf-8")).get("features") or []
    except (OSError, ValueError):
        return None
    feats = feats + mixed_osm_roads_missing(work_dir)
    try:
        from shapely.ops import unary_union
    except ImportError:
        return None
    road_widths = None
    if uses_dtm_widths(preset_id):
        from app.pipeline.dtm_widths import dtm_width_indexes

        road_widths = dtm_width_indexes(work_dir)[0]
    parts = [
        line.buffer(half, cap_style=2)
        for line, half, hw in road_drawn_halfwidths(feats, preset_id, scale, road_widths)
        if not is_bridge_highway(hw) and not is_tunnel_highway(hw)
    ]
    return unary_union(parts) if parts else None


# Kódy silnic kreslených dvojčarou s výplní (502 / 502.1); přes ně černé cesty nevedou.
MAJOR_ROAD_CODES = frozenset({"502", "502.0", "502.1", "502.2"})


def is_major_road_code(code: str | None, preset_id: str, scale: int) -> bool:
    """Kreslí se ``code`` v sadě presetu silnicí s výplní (502.x)? MTBO kreslí i ``503`` (asfaltová účelová) symbolem
    502.2 – taková silnice nekončí na okraji jiné jako černá cesta, ale navazuje do její výplně (Petr 2026-10-27)."""
    if not code:
        return False
    if code in MAJOR_ROAD_CODES:
        return True
    from app.pipeline.oom_symbol_map import _translate, _uses_catalog, symbol_set_path

    path = symbol_set_path(preset_id, scale)
    return _uses_catalog(path) and _translate(path, code) in MAJOR_ROAD_CODES  # bez počítání nepřeložených kódů


# Konce kusů čar do této vzdálenosti (m) se před spojením přitáhnou k sobě (po ořezech končí sousední kusy
# v různých bodech – kruhový objezd z 11 kusů 502.1 vypadal čárkovaně).
JOIN_SNAP_M = 0.2


def join_line_pieces(pieces: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Spojí čáry, které na sebe navazují konci (v uzlu stupně 2); konce do ``JOIN_SNAP_M`` m se nejdřív
    přitáhnou k sobě. Jinak beze změny."""
    try:
        from shapely import STRtree
        from shapely.geometry import LineString, MultiLineString, Point
        from shapely.ops import linemerge
    except ImportError:
        return pieces
    coords = [[(round(x, 3), round(y, 3)) for x, y in p] for p in pieces if len(p) >= 2]
    coords = [c for c in coords if LineString(c).length > 0]
    if len(coords) < 2:
        return pieces
    ends = [Point(c[k]) for c in coords for k in (0, -1)]
    tree = STRtree(ends)
    rep: dict[int, tuple[float, float]] = {}
    for i, pt in enumerate(ends):
        if i in rep:
            continue
        rep[i] = ends[i].coords[0]
        for j in tree.query(pt.buffer(JOIN_SNAP_M)):
            j = int(j)
            if j not in rep and ends[j].distance(pt) <= JOIN_SNAP_M:
                rep[j] = rep[i]
    lines = []
    for n, c in enumerate(coords):
        c = [rep[2 * n], *c[1:-1], rep[2 * n + 1]]
        ln = LineString(c)
        if ln.length > 0:
            lines.append(ln)
    if len(lines) < 2:
        return pieces
    merged = linemerge(MultiLineString(lines))
    geoms = [merged] if merged.geom_type == "LineString" else list(getattr(merged, "geoms", []))
    out = [[(float(x), float(y)) for x, y in g.coords] for g in geoms if g.geom_type == "LineString"]
    return _join_through_junctions(out)


# Spojení přes křižovatku: pokračování, které se od směru čáry odchyluje nejvýš o tolik stupňů.
JOIN_MAX_TURN_DEG = 45.0


def _end_dir(coords: list[tuple[float, float]], at_start: bool) -> tuple[float, float] | None:
    """Jednotkový směr od krajního bodu dovnitř čáry (přes duplicitní vrcholy)."""
    pts = coords if at_start else coords[::-1]
    x0, y0 = pts[0]
    for x, y in pts[1:]:
        d = math.hypot(x - x0, y - y0)
        if d > 0.01:
            return ((x - x0) / d, (y - y0) / d)
    return None


def _join_through_junctions(lines: list[list[tuple[float, float]]]) -> list[list[tuple[float, float]]]:
    """Les a MTBO: v uzlu, kde se potkává víc kusů téhož symbolu (křižovatka, rameno kruhového objezdu), se spojí
    dvojice s nejpřímějším pokračováním (odchylka do ``JOIN_MAX_TURN_DEG``); ``linemerge`` spojuje jen uzly stupně 2.
    Prstenec (objezd) se uzavře. Opakuje se, dokud je co spojovat."""
    lines = [list(ln) for ln in lines]
    cos_max = math.cos(math.radians(JOIN_MAX_TURN_DEG))
    while True:
        nodes: dict[tuple[float, float], list[tuple[int, bool]]] = {}
        for i, ln in enumerate(lines):
            if len(ln) < 2 or ln[0] == ln[-1]:
                continue
            nodes.setdefault(ln[0], []).append((i, True))
            nodes.setdefault(ln[-1], []).append((i, False))
        used: set[int] = set()
        merges: list[tuple[tuple[int, bool], tuple[int, bool]]] = []
        for inc in nodes.values():
            if len(inc) < 2:
                continue
            best = None
            for a in range(len(inc)):
                for b in range(a + 1, len(inc)):
                    (i, si), (j, sj) = inc[a], inc[b]
                    if i in used or j in used:
                        continue
                    da, db = _end_dir(lines[i], si), _end_dir(lines[j], sj)
                    if da is None or db is None:
                        continue
                    straight = -(da[0] * db[0] + da[1] * db[1])  # 1 = přímé pokračování
                    if straight >= cos_max and (best is None or straight > best[0]):
                        best = (straight, inc[a], inc[b])
            if best is not None:
                merges.append((best[1], best[2]))
                used.add(best[1][0])
                used.add(best[2][0])
        if not merges:
            return lines
        drop: set[int] = set()
        for (i, si), (j, sj) in merges:
            a = lines[i][::-1] if si else lines[i]  # ``a`` končí v uzlu
            if i == j:
                lines[i] = [*lines[i], lines[i][0]]  # oba konce téže čáry v uzlu → uzavřený prstenec
                continue
            b = lines[j] if sj else lines[j][::-1]  # ``b`` v uzlu začíná
            lines[i] = [*a, *b[1:]]
            drop.add(j)
        lines = [ln for k, ln in enumerate(lines) if k not in drop]


# Les a MTBO: cesta, která končila na zahozeném chodníku, se prodlouží k okraji kresby silnice nejvýš o tolik m.
SIDEWALK_END_EXTEND_M = 10.0
# Konec cesty do této vzdálenosti od zahozeného chodníku se pokládá za napojený na něj.
SIDEWALK_END_NEAR_M = 1.0
# Začátek prodloužení se při kontrole křížení vynechá (v uzlu na konci cesty se potkávají i jiné čáry).
SIDEWALK_END_JOIN_M = 0.3


def dropped_sidewalk_geometry(
    features: list[dict], road_zone, bike_zone, bases: frozenset[str], bike_road_zone=None, bike_bases: frozenset[str] | None = None
):
    """Zahozené chodníky u silnice (celé čáry i souběžné úseky) jako shapely geometrie nebo None.

    Stejné podmínky jako při kreslení v ``build_osm_path_parts`` (``is_sidewalk_beside_road`` /
    ``sidewalk_parallel_zone``); vrací i množinu indexů prvků, které mají zahozenou aspoň část.
    Smíšená stezka (v ``bike_zone``) se posuzuje v užším pásu ``bike_road_zone`` (bez něj zůstává).
    """
    if road_zone is None:
        return None, set()
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    geoms = []
    owners: set[int] = set()
    for i, feat in enumerate(features):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        zone_i, bases_i = road_zone, bases
        if _line_in_zone(coords, bike_zone):
            if bike_road_zone is None:
                continue
            zone_i, bases_i = bike_road_zone, bike_bases or bases
        if is_sidewalk_beside_road(hw, coords, zone_i, bases_i):
            geoms.append(LineString(coords))
            owners.add(i)
            continue
        zone = sidewalk_parallel_zone(hw, coords, zone_i, bases_i)
        if zone is not None:
            part = LineString(coords).intersection(zone)
            if not part.is_empty:
                geoms.append(part)
                owners.add(i)
    return (unary_union(geoms) if geoms else None), owners


def extend_ends_to_road_band(
    line: list[tuple[float, float]],
    dropped,
    band,
    *,
    near_m: float = SIDEWALK_END_NEAR_M,
    max_m: float = SIDEWALK_END_EXTEND_M,
    others=None,
) -> list[tuple[float, float]]:
    """Konec čáry do ``near_m`` od zahozeného chodníku prodlouží ve směru posledního úseku na okraj kresby silnice.

    Nejvýš o ``max_m``; když prodloužení na ``band`` nenarazí (nebo konec už leží v ní), čára zůstane beze změny.
    ``others`` (shapely, prepared): ostatní kreslené čáry; prodloužení, které by některou křížilo, se nedělá.
    """
    if dropped is None or band is None or len(line) < 2:
        return line
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points

    out = list(line)
    for at_start in (False, True):
        seq = out[::-1] if at_start else out
        ex, ey = seq[-1]
        end = Point(ex, ey)
        if end.distance(dropped) > near_m or band.contains(end):
            continue
        dx = dy = 0.0
        for k in range(len(seq) - 1, 0, -1):
            dx, dy = ex - seq[k - 1][0], ey - seq[k - 1][1]
            if math.hypot(dx, dy) > 1e-6:
                break
        norm = math.hypot(dx, dy)
        if norm <= 1e-6:
            continue
        ray = LineString([(ex, ey), (ex + dx / norm * max_m, ey + dy / norm * max_m)])
        hit = ray.intersection(band)
        if hit.is_empty:
            continue
        nx, ny = nearest_points(hit, end)[0].coords[0][:2]
        ext_len = math.hypot(nx - ex, ny - ey)
        if others is not None and ext_len > SIDEWALK_END_JOIN_M:
            f = SIDEWALK_END_JOIN_M / ext_len
            probe = LineString([(ex + (nx - ex) * f, ey + (ny - ey) * f), (nx, ny)])
            if others.intersects(probe):
                continue  # přes ponechaný chodník / schody / jinou cestu se neprodlužuje
        seq = seq + [(float(nx), float(ny))]
        out = seq[::-1] if at_start else seq
    return out


def _inside_zone(coords, zone) -> list[list[tuple[float, float]]]:
    """Části čáry uvnitř ``zone`` (seznamy souřadnic), kratší než 1 m vynechá."""
    from shapely.geometry import LineString

    inter = LineString([(float(c[0]), float(c[1])) for c in coords]).intersection(zone)
    parts = [inter] if inter.geom_type == "LineString" else [g for g in getattr(inter, "geoms", []) if g.geom_type == "LineString"]
    return [[(float(x), float(y)) for x, y in g.coords] for g in parts if g.length >= 1.0]


def _walk_tunnel_zone(work_dir: Path):
    """Pás kolem tunelů cest, které v OSM nejsou silnicí (``walk_tunnels.geojson``), nebo None."""
    gj = work_dir / "osm_paths" / WALK_TUNNELS_NAME
    if not gj.is_file():
        return None
    try:
        from shapely.geometry import LineString
        from shapely.ops import unary_union

        lines = [
            LineString([(float(c[0]), float(c[1])) for c in (f.get("geometry") or {}).get("coordinates") or []])
            for f in json.loads(gj.read_text(encoding="utf-8")).get("features") or []
            if len((f.get("geometry") or {}).get("coordinates") or []) >= 2
        ]
    except (OSError, ValueError, ImportError):
        return None
    return unary_union([ln.buffer(WALK_TUNNEL_TOL_M) for ln in lines]) if lines else None


def _in_walk_tunnel(coords, zone) -> bool:
    """Leží tunel ``coords`` z většiny v pásu pěších tunelů ``zone``?"""
    if zone is None or len(coords) < 2:
        return False
    from shapely.geometry import LineString

    ln = LineString([(float(c[0]), float(c[1])) for c in coords])
    return ln.length > 0 and ln.intersection(zone_index.local_zone(zone, ln, 1.0)).length >= 0.8 * ln.length


STROKE_CODE_PROP = "stroke_code"
# Kódy symbolů, kterými se v lese a MTBO kreslí silnice (``osm_oom_code`` pro road_1–4 a osa 502.0).
_ROAD_CODES = frozenset({"502.0", "502.1", "502", "503", "504", "831"})


def _code_highway(code: str, preset_id: str) -> str:
    """``road_x`` pro kód silnice, jinak ``path`` (pro filtr silnic podle kódu)."""
    return "road_3" if code in _ROAD_CODES else "path"


def _osm_line_code(
    feat_i: int,
    feat: dict,
    preset_id: str,
    *,
    road_widths=None,
    walk_widths=None,
    service_links=frozenset(),
    width_exclude=None,
    width_exclude_key=None,
) -> str | None:
    """Symbol čáry OSM: podle tagů, u lesa / MTBO podle šířky z DTM, účelová spojka 502; silnice po pravidle tahu
    (``road_strokes``, vlastnost ``stroke_code`` z ``_apply_road_strokes``) má symbol už rozhodnutý."""
    props = feat.get("properties") or {}
    hw = str(props.get("highway") or "path")
    if props.get(STROKE_CODE_PROP):
        return str(props[STROKE_CODE_PROP])
    coords = (feat.get("geometry") or {}).get("coordinates") or []
    code = osm_oom_code(hw, preset_id)
    if (
        code is not None
        and (road_widths or walk_widths)
        and not is_bridge_highway(hw)
        and not is_tunnel_highway(hw)
        and path_draw_highway(hw) != "road_dual"  # rozdělená vozovka má symbol 502.0 pevně
        and not (path_draw_highway(hw) in {"road_1", "road_2"} and polyline_length(coords) <= SERVICE_LINK_MAX_M)
    ):
        from app.pipeline.dtm_widths import width_line_code

        # Krátká účelová komunikace šířku z DTM nebere: řez zachytí těleso sousední ulice (way/1032671443).
        _index = road_widths if path_draw_highway(hw).startswith("road_") else walk_widths
        if _index is not None:
            code = width_line_code(hw, _index.line_width(coords, exclude=width_exclude, exclude_key=width_exclude_key), code)
    if feat_i in service_links and code not in {"502", "502.1"}:
        code = "502"  # účelová spojka silnice → parkoviště / garáž jako silnice
    return code


# Šířka silnice z DTM se měří na ploše silnic bez pruhů stání z OSM, které se slévají s ulicí do plochy
# (``street_parking_strips``, ``_parking_merges_with_road``): DTM vede stání jako část plochy silnice, takže ulice se
# stáním vycházela 502.1 (Schránilova 15,5 m místo 6 m vozovky) a pás slití i zbytky čáry u konců stání byly širší
# než navazující silnice – klínový přechod z čáry na plochu (Petr 2026-11-02). Široká vozovka (≥ 9 m bez stání)
# zůstává 502.1. False = měří se celá plocha silnice z DTM jako dřív.
ROAD_WIDTH_WITHOUT_PARKING = True
_WIDTHS_NO_PARKING: dict = {}


def street_parking_strips(work_dir: Path, preset_id: str) -> tuple:
    """``(pruhy OSM stání (shapely Polygon), klíč do cache)``: parkoviště užší než ``PARKING_STRIP_MAX_WIDTH_M``, která
    zůstanou v síti zpevněných ploch (u presetů s plochami z DTM ne ta, která DTM vede jako parkoviště – ta se
    nekreslí a šířka ulice je dál nese). Které se s ulicí opravdu slijí, rozhodne ``_apply_road_strokes``."""
    if not ROAD_WIDTH_WITHOUT_PARKING or preset_id.startswith("sprint"):
        return (), None
    try:
        from shapely.geometry import shape

        feats = json.loads((work_dir / "osm_paths" / "features.geojson").read_text(encoding="utf-8")).get("features") or []
    except (ImportError, OSError, ValueError):
        return (), None
    feats = [f for f in feats if (f.get("properties") or {}).get("kind") == "parking"]
    from app.pipeline.dtm_import import dtm_area_preset, drop_osm_parking_covered_by_dtm

    if feats and dtm_area_preset(preset_id):
        feats = drop_osm_parking_covered_by_dtm(work_dir, feats)
    strips = []
    for feat in feats:
        geom = feat.get("geometry") or {}
        if geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom)
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, TypeError):
            continue
        for poly in getattr(g, "geoms", [g]):
            if poly.geom_type == "Polygon" and poly.length > 0 and 2.0 * poly.area / poly.length <= PARKING_STRIP_MAX_WIDTH_M:
                strips.append(poly)
    return tuple(strips), tuple(sorted(tuple(round(v, 2) for v in p.bounds) for p in strips))


def _widths_without_parking(road_widths, lines: list, codes: list, preset_id: str, scale: int, strips: tuple, key):
    """``WidthIndex`` ploch silnic z DTM bez pruhů stání ``strips``, které se slijí s kresbou silnic ``lines`` /
    ``codes`` (symboly podle celé plochy DTM, jako slití před 3.7.1); ``road_widths``, když se žádný neslije."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union
    from shapely.strtree import STRtree

    from app.pipeline.dtm_widths import WidthIndex
    from app.pipeline.oom_symbol_map import symbol_line_width_mm

    bands = []
    for ln, code in zip(lines, codes):
        mm = symbol_line_width_mm(preset_id, scale, code) if code else None
        half = mm_to_ground_m(mm, scale) / 2.0 if mm else drawn_symbol_width_m("road_3", preset_id, scale) / 2.0
        bands.append(LineString(ln).buffer(half + PARKING_ROAD_SLACK_M))
    tree = STRtree(bands)
    merged = []
    for g in strips:
        near = [bands[int(k)] for k in tree.query(g)]
        if near and _parking_merges_with_road(g, unary_union(near)):
            merged.append(g)
    if not merged:
        return road_widths
    ckey = (id(road_widths), preset_id, scale, key, tuple(sorted(tuple(round(v, 2) for v in g.bounds) for g in merged)))
    if ckey not in _WIDTHS_NO_PARKING:
        if len(_WIDTHS_NO_PARKING) >= 8:
            _WIDTHS_NO_PARKING.clear()
        stree = STRtree(merged)
        polys = []
        for poly in road_widths.polys:
            near = [merged[int(k)] for k in stree.query(poly)]
            if near:
                try:
                    poly = poly.difference(unary_union(near))
                except Exception:  # noqa: BLE001 – geometrie z dat; při chybě se měří celá plocha
                    pass
            polys.extend(p for p in getattr(poly, "geoms", [poly]) if p.geom_type == "Polygon" and not p.is_empty)
        _WIDTHS_NO_PARKING[ckey] = (road_widths, WidthIndex(polys))  # road_widths drží id platné
    return _WIDTHS_NO_PARKING[ckey][1]


def _apply_road_strokes(
    features: list[dict],
    preset_id: str,
    scale: int,
    *,
    road_widths=None,
    service_links=frozenset(),
    parking_strips: tuple = ((), None),
) -> None:
    """Les a MTBO: silnicím (``road_*`` včetně mostů, mimo tunely) zapíše ``stroke_code`` po pravidle tahu (``road_strokes``):
    jeden symbol na souvislý úsek, krátké kusy jiné šířky převezmou symbol souseda; osa 502.0 je pevná.
    ``parking_strips`` (``street_parking_strips``): šířka z DTM se měří bez pruhů stání, které se s ulicí slijí."""
    from app.pipeline.road_strokes import JUNCTION_EXCL_MM, MIN_RUN_MM, junction_zone, stroke_codes

    idx, lines, fixed = [], [], set()
    for i, feat in enumerate(features):
        props = feat.get("properties") or {}
        hw = str(props.get("highway") or "")
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if (
            (feat.get("geometry") or {}).get("type") != "LineString"
            or len(coords) < 2
            or not path_draw_highway(hw).startswith("road_")
            or (is_bridge_highway(hw) and not is_road_bridge_highway(hw))  # silnice na mostě je součástí tahu
            or is_tunnel_highway(hw)
        ):
            continue
        if path_draw_highway(hw) == "road_dual":
            fixed.add(len(idx))
        idx.append(i)
        lines.append([(float(x), float(y)) for x, y in coords])
    if not idx:
        return
    # šířka z DTM se měří mimo okolí křižovatek (řez tam měří rozšíření křižovatky, ne silnici)
    exclude = exclude_key = None
    if road_widths is not None:
        _r = mm_to_ground_m(JUNCTION_EXCL_MM, scale)
        exclude, _pts = junction_zone(lines, _r)
        exclude_key = (_r, tuple(sorted(_pts)))
    _strips, _skey = parking_strips
    if road_widths is not None and _strips:
        codes0 = [
            _osm_line_code(
                i, features[i], preset_id, road_widths=road_widths, service_links=service_links,
                width_exclude=exclude, width_exclude_key=exclude_key,
            )
            for i in idx
        ]
        road_widths = _widths_without_parking(road_widths, lines, codes0, preset_id, scale, _strips, _skey)
    codes = [
        _osm_line_code(
            i,
            features[i],
            preset_id,
            road_widths=road_widths,
            service_links=service_links,
            width_exclude=exclude,
            width_exclude_key=exclude_key,
        )
        for i in idx
    ]
    keep = [k for k, c in enumerate(codes) if c is not None]
    idx, lines, codes = [idx[k] for k in keep], [lines[k] for k in keep], [codes[k] for k in keep]
    fixed = {keep.index(k) for k in fixed if k in keep}
    for i, code in zip(idx, stroke_codes(lines, codes, min_run_m=mm_to_ground_m(MIN_RUN_MM, scale), fixed=fixed)):
        features[i].setdefault("properties", {})[STROKE_CODE_PROP] = code


def build_osm_path_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    path_source: str = PATH_SOURCE_MIXED,
    road_report: dict | None = None,
) -> list[OomObjectPart]:
    """OSM cesty jako objekty OOM. ``road_report`` (les / MTBO): naplní se kreslenými silnicemi v metrech před a po
    ``road_ends`` (klíče ``before``, ``after``, ``fixed``) pro měření napojení (``road_graph``); kresbu nemění."""
    if path_source == PATH_SOURCE_ZABAGED:
        filename = "paths_bridges.geojson"
    elif path_source == PATH_SOURCE_OSM:
        filename = "paths_osm.geojson"
    else:
        filename = "paths_mixed.geojson"
    gj_path = work_dir / "osm_paths" / filename
    if not gj_path.is_file():
        # Fallback for older jobs
        gj_path = work_dir / "osm_paths" / "paths.geojson"
        if not gj_path.is_file():
            return []
    data = json.loads(gj_path.read_text(encoding="utf-8"))
    if not preset_id.startswith("sprint") and path_source == PATH_SOURCE_MIXED and gj_path.name == filename:
        # Les / MTBO: mixed = OSM + detaily ze ZABAGED; ulice kreslí OSM (``mixed_osm_road_fix``).
        _added, _superseded = mixed_osm_road_fix(work_dir)
        data["features"] = [
            f for f in data.get("features") or [] if not _superseded or _road_feature_key(f) not in _superseded
        ] + _added
    if not preset_id.startswith("sprint") and path_source != PATH_SOURCE_ZABAGED:
        # Les / MTBO: osy koridorů pěších zón; kreslí se jen tam, kde koridor jako úzká plocha odpadl
        # (jinde je ořízne síť zpevněných ploch).
        axes_path = work_dir / "osm_paths" / CORRIDOR_AXES_NAME
        if axes_path.is_file():
            try:
                data["features"] = list(data.get("features") or []) + corridor_axis_features(
                    json.loads(axes_path.read_text(encoding="utf-8")).get("features") or [], preset_id, scale
                )
            except (OSError, ValueError):
                pass
    if not preset_id.startswith("sprint") and path_source != PATH_SOURCE_ZABAGED:
        # Les / MTBO: úzké chodníky z DTM, které OSM nemá (spojnice mimo pás silnice), jako čára chodníku.
        from app.pipeline.dtm_import import dtm_sidewalk_line_features

        _dtm_lines = dtm_sidewalk_line_features(work_dir, preset_id, scale)
        if _dtm_lines:
            data["features"] = list(data.get("features") or []) + _dtm_lines
    # Les / MTBO: rozdělená vozovka (dva souběžné jednosměrné pásy) jedním 502.0 po střední ose; pásy se v jejím pásu nekreslí.
    dual_zone = None
    _dual_axes: list = []
    if not preset_id.startswith("sprint") and path_source != PATH_SOURCE_ZABAGED:
        from app.pipeline.dual_carriageway import DUAL_HIGHWAY, dual_axes

        _dual_axes, dual_zone = dual_axes(work_dir, preset_id, scale)
        if _dual_axes:
            data["features"] = list(data.get("features") or []) + [
                {
                    "type": "Feature",
                    "properties": {"source": "osm", "highway": DUAL_HIGHWAY},
                    "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in c]},
                }
                for c in _dual_axes
            ]
    # Les / MTBO: krátké rozvětvení ze dvou jednosměrných ramen jednou čarou po středu; ramena se v jejich pásu nekreslí.
    lane_zone = dual_zone
    if not preset_id.startswith("sprint") and path_source != PATH_SOURCE_ZABAGED:
        from app.pipeline.dual_carriageway import FORK_LINK_PROP, fork_links

        _fork_links, fork_zone = fork_links(work_dir, preset_id, scale)
        if _fork_links:
            data["features"] = list(data.get("features") or []) + [
                {
                    "type": "Feature",
                    "properties": {"source": "osm", "highway": hw, FORK_LINK_PROP: True},
                    "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in c]},
                }
                for c, hw in _fork_links
            ]
        if fork_zone is not None:
            lane_zone = fork_zone if lane_zone is None else lane_zone.union(fork_zone)
        from app.pipeline.dual_carriageway import slip_lane_zone

        # odbočovací rampy u křižovatky (trojúhelník vedle ní) se nekreslí, křižovatku nese hlavní čára
        slip_zone = slip_lane_zone(work_dir, preset_id, scale)
        if slip_zone is not None:
            lane_zone = slip_zone if lane_zone is None else lane_zone.union(slip_zone)
    # Zóna nahrazených čar pro silnice s výplní: pásy a osy rozdělené vozovky (do 1 m) uvnitř zóny 502.0 + ramena + rampy.
    narrow_lane_zone = None
    if dual_zone is not None and _dual_axes:
        from shapely.geometry import LineString as _LS_lane
        from shapely.ops import unary_union as _uu_lane

        from app.pipeline.dual_carriageway import _load as _load_lanes

        _lane_geoms = [
            _LS_lane([(float(x), float(y)) for x, y in (f.get("geometry") or {}).get("coordinates") or []])
            for f in _load_lanes(work_dir)
            if len((f.get("geometry") or {}).get("coordinates") or []) >= 2
        ] + [_LS_lane(c) for c in _dual_axes if len(c) >= 2]
        narrow_lane_zone = _uu_lane(_lane_geoms).buffer(0.3, cap_style=2).intersection(dual_zone)
    if lane_zone is not None and lane_zone is not dual_zone:
        # ramena rozvětvení a rampy jsou v zóně jen úzkým pásem kolem nahrazených čar
        _rest = lane_zone.difference(dual_zone) if dual_zone is not None else lane_zone
        narrow_lane_zone = _rest if narrow_lane_zone is None else narrow_lane_zone.union(_rest)
    objects: list[str] = []
    symbol_cache: dict[str, int | None] = {}
    # Jsou-li data DTM kraje, kreslí chodníky (plocha DTM + zbytky OSM) dtm_import.build_dtm_sidewalk_parts.
    from app.pipeline.dtm_import import (
        road_dtm_geometry,
        road_residue_lines,
        dtm_owns_roads,
        dtm_owns_sidewalks,
        is_surface_road,
        dtm_cover_geometry,
        dtm_owns_stairs,
        is_surface_sidewalk,
        is_surface_steps,
        stairs_zone_geometry,
    )
    from app.pipeline.dtm_sidewalks import clip_outside, end_at_edge, steps_keep, trim_along_corridor

    sidewalks_from_dtm = preset_id.startswith("sprint") and dtm_owns_sidewalks(work_dir)
    roads_from_dtm = preset_id.startswith("sprint") and dtm_owns_roads(work_dir)
    # Pěšina (footway) uvnitř plochy chodníku nebo silnice z DTM se nekreslí (přechod přes silnici
    # ani pěšina v ploše chodníku): jen části mimo plochy.
    sidewalk_cover = dtm_cover_geometry(work_dir, 0.0) if (sidewalks_from_dtm or roads_from_dtm) else None
    walk_tunnel_zone = _walk_tunnel_zone(work_dir) if preset_id.startswith("sprint") else None
    road_dtm = road_dtm_geometry(work_dir, path_source) if roads_from_dtm else None
    # Sprint: úzká stejně široká plocha podél čáry 501.xxx se nekreslí, kreslí ji čára (``sprint_narrow``).
    from app.pipeline.sprint_narrow import minus_zone as _minus_narrow, narrow_line_zone

    narrow_zone = (
        narrow_line_zone(work_dir, path_source, preset_id, scale) if (sidewalks_from_dtm or roads_from_dtm) else None
    )
    sidewalk_cover = _minus_narrow(sidewalk_cover, narrow_zone)
    narrow_band = (
        narrow_line_zone(work_dir, path_source, preset_id, scale, draw=True) if narrow_zone is not None else None
    )
    # OSM schody uvnitř schodišť z DTM se nekreslí (schodiště kreslí build_dtm_stairs_parts; všechny presety).
    from app.pipeline.dtm_import import mtbo_dtm_off

    stairs_zone = (
        stairs_zone_geometry(work_dir) if dtm_owns_stairs(work_dir) and not mtbo_dtm_off(preset_id) else None
    )
    if stairs_zone is not None:
        # krátké schodiště z DTM s OSM schody se z DTM nekreslí → OSM schody se o ně neřežou (celá čára)
        from app.pipeline.dtm_import import short_stairs_with_osm_steps
        from app.pipeline.dtm_sidewalks import STAIRS_ZONE_M as _stairs_zone_m

        _short = short_stairs_with_osm_steps(work_dir, preset_id, path_source)
        if _short is not None:
            stairs_zone = stairs_zone.difference(_short.buffer(_stairs_zone_m + 0.01))
            if stairs_zone.is_empty:
                stairs_zone = None
    # Les a MTBO: uvnitř koridoru silnice (silnice + přilehlé chodníky z DTM) se čára 502.x nekreslí.
    corridor_zone = None
    bike_zone = None
    from app.pipeline.dtm_import import dtm_area_preset

    if dtm_area_preset(preset_id):
        from app.pipeline.dtm_import import corridor_geometry_for

        _corridor = corridor_geometry_for(work_dir, preset_id, scale, path_source)
        corridor_zone = _corridor  # přesná hrana: cesty končí přímo na ní
        # Sdílený provoz (kolo povoleno): chodník / pěšina se nezahazuje ani neořezává koridorem.
        from shapely.geometry import LineString as _LS
        from shapely.ops import unary_union as _uu

        from app.pipeline.dtm_import import _load_bike_lines

        _bike = [_LS(c) for c in _load_bike_lines(work_dir)]
        bike_zone = _uu(_bike).buffer(1.0) if _bike else None
    # MTBO: chodníky a zpevněné cesty z DTM (plocha 501.0 mimo silnice) – čára uvnitř se nekreslí.
    mtbo_sidewalk_zone = None
    if preset_id.startswith("mtbo"):
        from app.pipeline.dtm_import import mtbo_sidewalk_geometry

        mtbo_sidewalk_zone = mtbo_sidewalk_geometry(work_dir, scale, path_source, preset_id)
    # Zóna ořezu pěšin: OSM zpevněné + pás silnic + DTM/koridor (pěšina přes ně se nekreslí, končí na hraně).
    _cut_extra = None
    _dtm_parking_zone = _plus_dtm_parking(work_dir, None, preset_id, scale)
    for _g in (sidewalk_cover, corridor_zone, mtbo_sidewalk_zone, _dtm_parking_zone):
        if _g is None or getattr(_g, "is_empty", True):
            continue
        if _cut_extra is None:
            _cut_extra = _g
        else:
            from shapely.ops import unary_union as _uu_cut

            _cut_extra = _uu_cut([_cut_extra, _g])
    # Les a MTBO: zpevněné plochy jako sloučená síť (``build_paved_network``): přes ni se silnice ani menší
    # cesty nekreslí, končí na její hraně.
    paved_network = None if preset_id.startswith("sprint") else paved_network_geometry(work_dir, preset_id, scale)
    _cut_paved = paved_network
    if _cut_paved is None and not preset_id.startswith("sprint"):
        from shapely.geometry import Polygon as _EmptyPoly

        _cut_paved = _EmptyPoly()  # síť je prázdná (např. jen úzké plochy) – ne syrové OSM plochy
    path_cut_zone = path_cut_zone_geometry(
        work_dir, data.get("features") or [], extra=_cut_extra, paved=_cut_paved
    )
    # Sprint: čára, která nahrazuje úzkou plochu chodníku z DTM (``narrow_line_zone``), se neřeže o OSM zpevněné
    # plochy (plocha za ni už vynechaná, jinak by tam nebylo nic – Trnkovo nám.); silnice a plochy z DTM ořez drží.
    narrow_cut_zone = None
    if sidewalks_from_dtm:
        from shapely.geometry import Polygon as _NoPaved

        narrow_cut_zone = path_cut_zone_geometry(
            work_dir, data.get("features") or [], extra=_cut_extra, paved=_NoPaved()
        )
    # Síť je o plochy z DTM ořezaná; menší cesty se přerušují i na parkovištích z DTM.
    minor_clip_zone = None if preset_id.startswith("sprint") else _plus_dtm_parking(work_dir, paved_network, preset_id, scale)
    # Zóna i bez sítě, jsou-li parkoviště z DTM (síť o ně ořezaná): silnici přeruší, i když je síť prázdná.
    road_clip = (
        None
        if paved_network is None and _dtm_parking_zone is None
        else road_clip_zone(work_dir, preset_id, scale)
    )
    if mtbo_sidewalk_zone is not None and not mtbo_sidewalk_zone.is_empty:
        # MTBO: chodníky a pěší plochy z DTM (501.0) jsou jako síť v lese – silnice i vozové cesty přes ně
        # se nekreslí, končí na hraně.
        from shapely.ops import unary_union as _uu_msz

        minor_clip_zone = mtbo_sidewalk_zone if minor_clip_zone is None else _uu_msz([minor_clip_zone, mtbo_sidewalk_zone])
        road_clip = mtbo_sidewalk_zone if road_clip is None else _uu_msz([road_clip, mtbo_sidewalk_zone])
    # Les: šířka cest z ploch DTM → symbol podle skutečné šířky (``dtm_widths``).
    road_widths = walk_widths = None
    if uses_dtm_widths(preset_id):
        from app.pipeline.dtm_widths import dtm_width_indexes, width_line_code

        road_widths, walk_widths = dtm_width_indexes(work_dir)
    if preset_id.startswith("sprint"):
        # Sprint: silnice se uvnitř parkoviště (OSM i DTM) nekreslí (uličky mezi místy).
        road_clip, paved_core = sprint_parking_zone(work_dir)
    else:
        paved_core = road_clip.buffer(-ROAD_IN_PAVED_EDGE_M) if road_clip is not None else None
    # Obecné ukončení cest na hraně zpevněné (i silnice / DTM).
    edge_area = path_cut_zone
    # Sprint: pod mostem z DTM se cesty nekreslí (kreslí se most a hrany 512.100), mostní čáry uvnitř DTM mostu také ne.
    deck_zone = None
    deck_zone_steps = None
    deck_cover_zone = None
    if preset_id.startswith("sprint"):
        from app.pipeline.dtm_import import deck_footprint_geometry

        deck_zone = deck_footprint_geometry(work_dir)
        if deck_zone is not None:
            from app.pipeline.dtm_sidewalks import STAIRS_DECK_CLEAR_M

            deck_zone_steps = deck_zone.buffer(STAIRS_DECK_CLEAR_M)
        if deck_zone is not None and sidewalk_cover is not None:
            from shapely.ops import unary_union as _uu2

            deck_cover_zone = _uu2([deck_zone, sidewalk_cover])
    # Les a MTBO: chodníky vedle silnic / zpevněných ploch se nekreslí (viz ``is_sidewalk_beside_road``);
    # „vedle“ = čáry by se v měřítku mapy slily (``sidewalk_road_zone_geometry``).
    # Les / MTBO: silnice pro dedup chodníků, spojky a pás kresby 502 z OSM (mixed: ulice v ``data`` nejsou,
    # kreslí je ZABAGED – bez nich by dedup ani ukončení cest u silnice nefungovalo).
    road_feats = (
        []
        if preset_id.startswith("sprint")
        else _paths_features_for_network(work_dir) or (data.get("features") or [])
    )
    # Plochy jen tam, kde se opravdu kreslí (síť po otevření úzkých částí): čáry odpadlého úzkého koridoru
    # (``corridor_axis_features``) leží na jeho okraji a zmizely by jako „chodník podél plochy“.
    beside_paved = None if preset_id.startswith("sprint") else osm_paved_beside_geometry(work_dir)
    if beside_paved is not None:
        beside_paved = None if paved_network is None else beside_paved.intersection(paved_network)
    # Pravidlo tahu před pásy silnic: dedup chodníků, pás kresby 502 i blokery sítě berou šířku kresleného symbolu
    # (oponentura 2026-10-31, mezera 7).
    service_links = (
        set()
        if preset_id.startswith("sprint")
        else service_link_indexes(
            data.get("features") or [],
            paved_network,
            osm_paved_beside_geometry(work_dir, kinds=_OSM_BUILDING_KINDS),
            preset_id=preset_id,
            scale=scale,
            road_features=road_feats,
        )
    )
    # Les / MTBO: spojka silnice → parkoviště se nekreslí čárou, kreslí ji pruh zpevněné plochy (``extend_parking_by_links``).
    parking_links = (
        set()
        if preset_id.startswith("sprint") or not service_links
        else service_link_indexes(
            data.get("features") or [],
            drawn_osm_parking_geometry(work_dir, preset_id),
            osm_paved_beside_geometry(work_dir, kinds=_OSM_BUILDING_KINDS),
            preset_id=preset_id,
            scale=scale,
            to_buildings=False,
            road_features=road_feats,
        )
    )
    # Les / MTBO: černé cesty přes kresbu silnice 502 / 502.1 nevedou, končí na jejím okraji.
    # Pás se bere z kreslených silnic: u rozdělené vozovky z osy 502.0 (šířka 502.0), ne z pásů, které se nekreslí –
    # boční ulice tak dojde až k okraji kresby 502.0 (Petr 2026-10-26, D23).
    if not preset_id.startswith("sprint"):
        # Pravidlo tahu: jeden symbol na souvislý úsek (``road_strokes``); platí pro kresbu i pás silnic níže.
        _parking_strips = street_parking_strips(work_dir, preset_id) if road_widths is not None else ((), None)
        _apply_road_strokes(
            data.get("features") or [],
            preset_id,
            scale,
            road_widths=road_widths,
            service_links=service_links,
            parking_strips=_parking_strips,
        )
        if road_feats is not (data.get("features") or []):
            _extra = [
                f
                for f in data.get("features") or []
                if path_draw_highway(str((f.get("properties") or {}).get("highway") or "")) == "road_dual"
                or (f.get("properties") or {}).get("fork_link")
            ]
            _apply_road_strokes(road_feats + _extra, preset_id, scale, road_widths=road_widths, parking_strips=_parking_strips)
    road_zone = (
        None
        if preset_id.startswith("sprint")
        else sidewalk_road_zone_geometry(
            road_feats,
            beside_paved,
            preset_id=preset_id,
            scale=scale,
            road_widths=road_widths,
        )
    )
    # Les a MTBO: chodník na silničním mostě se nekreslí (most kreslí silnice s hranami 512 po obou stranách).
    bridge_zone = None
    if road_zone is not None:
        _bridge_roads = [
            f for f in road_feats if is_road_bridge_highway(str((f.get("properties") or {}).get("highway") or ""))
        ]
        if _bridge_roads:
            bridge_zone = sidewalk_road_zone_geometry(
                _bridge_roads, None, preset_id=preset_id, scale=scale, road_widths=road_widths
            )
    if dtm_area_preset(preset_id):
        # Les a MTBO: chodník / pěšina podél koridoru nebo plochy chodníku z DTM by splynula s jejím okrajem;
        # a podél silnice, která je jen v DTM (v OSM chybí, kreslí ji ZABAGED), se zahodí jako u silnic z OSM (Petr 2026-10-26).
        _mtbo_areas = [
            g
            for g in (corridor_zone, mtbo_sidewalk_zone, dtm_only_road_geometry(work_dir, road_feats))
            if g is not None and not g.is_empty
        ]
        if _mtbo_areas:
            from shapely.ops import unary_union as _uu_mtbo

            _band = sidewalk_road_zone_geometry(
                [],
                _uu_mtbo(_mtbo_areas),
                preset_id=preset_id,
                scale=scale,
                reach_m=drawn_symbol_width_m("sidewalk", preset_id, scale) / 2.0
                + mm_to_ground_m(
                    MTBO_DTM_EDGE_GAP_MM if preset_id.startswith("mtbo") else FOREST_DTM_EDGE_GAP_MM,
                    scale,
                ),
            )
            if _band is not None:
                road_zone = _band if road_zone is None else _uu_mtbo([road_zone, _band])
    dedup_bases = sidewalk_dedup_bases(preset_id)
    # Smíšená stezka (chodník s povoleným kolem, cyklostezka) se nezahazuje kvůli mezeře mezi kresbami, jen když
    # by čárou zasahovala do kresby silnice / okraje plochy (pás bez ``LINE_MIN_GAP_MM``; Petr 2026-10-25).
    bike_road_zone = None
    if road_zone is not None and bike_zone is not None:
        from shapely.ops import unary_union as _uu_bike

        _half = drawn_symbol_width_m("sidewalk", preset_id, scale) / 2.0
        _bike_parts = [
            g
            for g in (
                sidewalk_road_zone_geometry(road_feats, beside_paved, preset_id=preset_id, scale=scale, road_widths=road_widths, reach_m=_half),
                sidewalk_road_zone_geometry(
                    [],
                    _uu_bike([g for g in (corridor_zone, mtbo_sidewalk_zone) if g is not None and not g.is_empty]),
                    preset_id=preset_id,
                    scale=scale,
                    reach_m=_half,
                )
                if dtm_area_preset(preset_id) and (corridor_zone is not None or mtbo_sidewalk_zone is not None)
                else None,
            )
            if g is not None and not g.is_empty
        ]
        bike_road_zone = _uu_bike(_bike_parts) if _bike_parts else None
    bike_bases = dedup_bases | {"cycleway", "cycleway_paved"}

    def _dedup_args(coords):
        """(pás, třídy) pro dedup čáry u silnice: smíšená stezka jen při zásahu do kresby silnice."""
        if _line_in_zone(coords, bike_zone):
            return bike_road_zone, bike_bases
        return road_zone, dedup_bases

    skip_steps = set() if preset_id.startswith("sprint") else small_complex_steps(data.get("features") or [])
    _major_feats = road_feats
    if lane_zone is not None:
        _major_feats = []
        for _f in road_feats:
            _g = _f.get("geometry") or {}
            _c = _g.get("coordinates") or []
            _hw = str((_f.get("properties") or {}).get("highway") or "")
            if _g.get("type") != "LineString" or len(_c) < 2:
                continue
            if path_draw_highway(_hw).startswith("road_") and not is_bridge_highway(_hw) and not is_tunnel_highway(_hw):
                for _seg in clip_outside([(float(x), float(y)) for x, y in _c], lane_zone):
                    _major_feats.append(
                        {
                            "type": "Feature",
                            "properties": dict(_f.get("properties") or {}),
                            "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in _seg]},
                        }
                    )
            else:
                _major_feats.append(_f)
        _major_feats += [
            {
                "type": "Feature",
                "properties": {"source": "osm", "highway": DUAL_HIGHWAY},
                "geometry": {"type": "LineString", "coordinates": [[x, y] for x, y in c]},
            }
            for c in _dual_axes
        ] + [f for f in data.get("features") or [] if (f.get("properties") or {}).get("fork_link")]
    if not preset_id.startswith("sprint"):
        _major_feats = drop_own_black_runs(
            _major_feats,
            data.get("features") or [],
            preset_id=preset_id,
            scale=scale,
            road_widths=road_widths,
            service_links=service_links,
        )
    major_band = (
        None
        if preset_id.startswith("sprint")
        else major_road_band(
            _major_feats + [(data.get("features") or [])[i] for i in sorted(service_links - parking_links)],
            preset_id=preset_id,
            scale=scale,
            road_widths=road_widths,
            service_links=frozenset(range(len(_major_feats), len(_major_feats) + len(service_links - parking_links))),
        )
    )
    # Les / MTBO: cesta, která končila na zahozeném chodníku, se prodlouží na okraj kresby silnice
    # (jinak by končila „ve vzduchu“ pár metrů od silnice).
    dropped_sidewalks, dropped_owners = (None, set())
    road_band = other_lines = None
    if road_zone is not None:
        dropped_sidewalks, dropped_owners = dropped_sidewalk_geometry(
            data.get("features") or [], road_zone, bike_zone, dedup_bases, bike_road_zone, bike_bases
        )
        if dropped_sidewalks is not None:
            from shapely.ops import unary_union as _uu_band

            _bands = [
                ln.buffer(half, cap_style=2)
                for ln, half, rhw in road_drawn_halfwidths(road_feats, preset_id, scale, road_widths)
                if not is_bridge_highway(rhw) and not is_tunnel_highway(rhw)
            ]
            road_band = _uu_band(_bands) if _bands else None
            from shapely.geometry import LineString as _LS_other
            from shapely.prepared import prep as _prep_other

            # Překážky jako při kreslení: chodník u silnice celý pryč, částečně zahozený jen ponechané kusy.
            _other = []
            for f in data.get("features") or []:
                _g = f.get("geometry") or {}
                _c = _g.get("coordinates") or []
                _hw = str((f.get("properties") or {}).get("highway") or "")
                if _g.get("type") != "LineString" or len(_c) < 2 or path_draw_highway(_hw).startswith("road_"):
                    continue
                _ln = [(float(x), float(y)) for x, y, *_ in _c]
                _rz, _bases = _dedup_args(_c)
                if _rz is not None:
                    if is_sidewalk_beside_road(_hw, _c, _rz, _bases, bridge_zone):
                        continue
                    _bz = sidewalk_parallel_zone(_hw, _c, _rz, _bases)
                    if _bz is not None:
                        _other.extend(_LS_other(seg) for seg in clip_outside(_ln, _bz) if len(seg) >= 2)
                        continue
                _other.append(_LS_other(_ln))
            other_lines = _prep_other(_uu_band(_other)) if _other else None
    # Les / MTBO: navazující kusy se stejným symbolem (úseky OSM, krátké schody převedené na pěšinu) jako jedna čára.
    join_pieces: dict[int, list] | None = None if preset_id.startswith("sprint") else {}
    unjoined_pieces: dict[int, list] = {}  # mosty, tunely, schody (kreslí se rovnou) – jen napojení pro ``road_ends``
    _corridor_bands: dict[float, object] = {}  # pás ``corridor_zone.buffer(w / 2)`` podle šířky (jednou na šířku, ne na čáru)
    _corridor_boundary = corridor_zone.boundary if corridor_zone is not None else None
    for feat_i, feat in enumerate(data.get("features") or []):
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") != "LineString" or len(coords) < 2:
            continue
        if feat_i in skip_steps:
            continue  # les / MTBO: malé zalomené schody se nekreslí
        if feat_i in parking_links:
            continue  # les / MTBO: vjezd na parkoviště kreslí zpevněná plocha
        hw = str((feat.get("properties") or {}).get("highway") or "path")
        narrow_pieces = None
        if sidewalks_from_dtm and is_surface_sidewalk(hw):
            if narrow_zone is None:
                continue
            narrow_pieces = _inside_zone(coords, narrow_band)  # jen úseky, kde úzkou plochu nahrazuje čára
            if not narrow_pieces:
                continue
        if roads_from_dtm and is_surface_road(hw):
            # silnici kreslí plocha DTM (build_dtm_road_parts); kde DTM plochu nemá, kreslí ji čára 501.3x
            # stejně široká po celé délce (way/160570420), dotažená na hranu plochy
            narrow_pieces = road_residue_lines([(float(c[0]), float(c[1])) for c in coords], road_dtm)
            if not narrow_pieces:
                continue
        if (
            preset_id.startswith("sprint")
            and is_tunnel_highway(hw)
            and path_draw_highway(hw).startswith("road_")
            and not _in_walk_tunnel(coords, walk_tunnel_zone)
        ):
            continue  # silniční tunel ve sprintu nekreslíme; pěší podchody (i asfaltový track) zůstávají
        if (
            not preset_id.startswith("sprint")
            and is_tunnel_highway(hw)
            and polyline_length(coords) > TUNNEL_MAX_DRAW_M
        ):
            continue  # les / MTBO: dlouhý tunel se nekreslí (krátký podchod ano)
        beside_zone = None
        _rz, _bases = _dedup_args(coords)
        if _rz is not None:
            if is_sidewalk_beside_road(hw, coords, _rz, _bases, bridge_zone):
                continue
            beside_zone = sidewalk_parallel_zone(hw, coords, _rz, _bases)
        # Symbol u schodů se volí až podle délky dílku (les/MTBO krátké → pěšina).
        steps_piece = is_surface_steps(hw)
        code = (
            _osm_line_code(feat_i, feat, preset_id, road_widths=road_widths, walk_widths=walk_widths, service_links=service_links)
            if not steps_piece
            else None
        )
        symbol_index = None
        if code is not None:
            if code not in symbol_cache:
                symbol_cache[code] = symbol_index_for_code(preset_id, scale, code)
            symbol_index = symbol_cache[code]
            if symbol_index is None and not preset_uses_catalog(preset_id, scale):
                # Fallback (jen staré sady): les/sprint 506; MTBO Path medium 834 (504–507
                # jsou skryté). U katalogových sad se chybějící kód nenahrazuje – je
                # zaznamenán v počítadle a vypsán varováním v logu jobu.
                fallback = "834" if preset_id.startswith("mtbo") else "506"
                if fallback not in symbol_cache:
                    symbol_cache[fallback] = symbol_index_for_code(
                        preset_id, scale, fallback
                    )
                symbol_index = symbol_cache[fallback]
            if symbol_index is None:
                continue
        line = [(float(x), float(y)) for x, y in coords]
        if (
            road_band is not None
            and feat_i not in dropped_owners
            and not path_draw_highway(hw).startswith("road_")
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            line = extend_ends_to_road_band(line, dropped_sidewalks, road_band, others=other_lines)
        lines = narrow_pieces if narrow_pieces is not None else [line]
        _lanes = dual_zone if (feat.get("properties") or {}).get("fork_link") else lane_zone
        if (
            _lanes is not None
            and narrow_lane_zone is not None
            and not (feat.get("properties") or {}).get("fork_link")
            and is_major_road_code(code, preset_id, scale)
        ):
            # Vedlejší silnice s výplní jde do výplně 502.0 (k pásu, tj. až k ose), ne jen na okrajovou linku – výplň je
            # v sadách nad okrajovými linkami, dotažení dá čisté ústí (Petr 2026-10-28). Nekreslí se jen nahrazené
            # čáry: pásy a osy rozdělené vozovky, ramena rozvětvení, rampy.
            _lanes = narrow_lane_zone
        if (
            _lanes is not None
            and path_draw_highway(hw).startswith("road_")
            and path_draw_highway(hw) != "road_dual"
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # původní jízdní pásy rozdělené vozovky kreslí 502.0 po ose, ramena rozvětvení čára po jejich středu
            lines = [seg for ln in lines for seg in clip_outside(ln, _lanes)]
        if sidewalk_cover is not None and path_draw_highway(hw) in {"footway", "pedestrian", "cycleway_paved"}:
            # Pěšina / zpevněná cyklostezka uvnitř plochy chodníku nebo silnice z DTM by se kreslila dvakrát
            # (plocha už je nakreslená) → jen části mimo plochu.
            lines = [seg for ln in lines for seg in clip_outside(ln, sidewalk_cover)]
        elif corridor_zone is not None and is_surface_road(hw):
            # z ``lines`` (ne ``line``): pásy rozdělené vozovky už oříznuté zónou 502.0 se nesmí vrátit (Lamačova, D25)
            lines = [seg for ln in lines for seg in clip_outside(ln, corridor_zone)]
            # čára podél hrany koridoru by svou šířkou překrývala plochu → úseky podél hrany pryč (viz ``corridor_junction_omit``)
            _w = drawn_symbol_width_m(path_draw_highway(hw), preset_id, scale)
            _band = _corridor_bands.get(round(_w, 3))
            if _band is None:
                _band = _corridor_bands[round(_w, 3)] = corridor_zone.buffer(_w / 2)
            lines = [seg for ln in lines for seg in trim_along_corridor(ln, corridor_zone, _w, band=_band, boundary=_corridor_boundary)]
        elif (
            corridor_zone is not None
            and path_draw_highway(hw) in {"sidewalk", "footway", "pedestrian", "cycleway", "cycleway_paved"}
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Chodník / pěšina / stezka uvnitř koridoru je jeho součástí (i smíšená – v ploše silnice není čitelná).
            lines = [seg for ln in lines for seg in clip_outside(ln, corridor_zone)]
        elif stairs_zone is not None and steps_piece:
            # Schody z OSM jen tam, kde je schodiště z DTM, nebo mimo plochy DTM (DTM má pravdu).
            lines = steps_keep(
                line,
                stairs_zone,
                sidewalk_cover,
                cover_near_m=SPRINT_STEPS_COVER_NEAR_M if preset_id.startswith("sprint") else None,
            )
        if deck_zone is not None and not is_tunnel_highway(hw):
            if is_bridge_highway(hw):
                if _line_in_zone(line, deck_zone):
                    continue  # most kreslí DTM (mostovka + hrany 512.100)
                if _line_overlap_m(line, deck_zone) >= DTM_BRIDGE_OVERLAP_M:
                    # OSM lávka částečně mimo půdorys z DTM: nekreslí se uvnitř mostu ani na plochách z DTM (silnice, chodníky)
                    bridge_zone = deck_cover_zone if deck_cover_zone is not None else deck_zone
                    lines = [seg for ln in lines for seg in clip_outside(ln, bridge_zone)]
            else:
                # pod mostem se cesta nekreslí (schody s odstupem od hrany mostu)
                zone = deck_zone_steps if steps_piece and deck_zone_steps is not None else deck_zone
                lines = [seg for ln in lines for seg in clip_outside(ln, zone)]
        if beside_zone is not None:
            # Chodník souběžný se silnicí / parkovištěm jen na části: tam se nekreslí, zbytek zůstává.
            lines = [seg for ln in lines for seg in clip_outside(ln, beside_zone)]
        if (
            mtbo_sidewalk_zone is not None
            and path_draw_highway(hw) in {"sidewalk", "footway", "pedestrian", "cycleway_paved"}
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Chodník / pěšina / zpevněná cyklostezka uvnitř plochy z DTM (501.0) se nekreslí podruhé čárou.
            lines = [seg for ln in lines for seg in clip_outside(ln, mtbo_sidewalk_zone)]
        if (
            path_cut_zone is not None
            and path_draw_highway(hw) in PATH_CUT_BASES
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Pěšina křížící zpevněnou plochu / silnici: přes překryv se nekreslí, končí na hraně.
            _cut = narrow_cut_zone if sidewalks_from_dtm and narrow_pieces is not None and is_surface_sidewalk(hw) else path_cut_zone
            if _cut is not None:
                lines = [seg for ln in lines for seg in clip_outside(ln, _cut)]
                lines = [seg for ln in lines for seg in end_at_edge(ln, _cut)]
        elif (
            edge_area is not None
            and not path_draw_highway(hw).startswith("road_")
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Ostatní cesty končící na zpevněné ploše (nebo kousek před ní) se ukončí přesně na její hraně.
            # Silnice ne: zóna obsahuje jejich vlastní jízdní pás, ořez by je zahodil (≈ 84 % délky).
            if minor_clip_zone is not None and not steps_piece:
                # Les/MTBO: menší cesta (vozová, cyklostezka …) se přes zpevněnou plochu (i parkoviště z DTM) přeruší.
                lines = [seg for ln in lines for seg in clip_outside(ln, minor_clip_zone)]
            lines = [seg for ln in lines for seg in end_at_edge(ln, edge_area)]
        elif (
            road_clip is not None
            and path_draw_highway(hw).startswith("road_")
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Les/MTBO: silnice přes zpevněnou plochu (parkoviště) se uvnitř nekreslí, jen napojení na hranu.
            # Zóna je jen plocha, bez jízdního pásu silnic (ten by silnici zahodil celou).
            lines = [seg for ln in lines for seg in clip_road_in_paved(ln, road_clip, core=paved_core)]
            lines = [seg for ln in lines for seg in end_at_edge(ln, road_clip, extend_m=mm_to_ground_m(ROAD_EDGE_REACH_MM, scale))]
        if (
            major_band is not None
            and not is_major_road_code(code, preset_id, scale)
            and not is_bridge_highway(hw)
            and not is_tunnel_highway(hw)
        ):
            # Černá cesta (menší silnice, vozová cesta, pěšina) končí na okraji kresby silnice 502 / 502.1.
            lines = [seg for ln in lines for seg in clip_outside(ln, major_band)]
            lines = [seg for ln in lines for seg in end_at_edge(ln, major_band)]
        pieces = [p for ln in lines for p in (clip_polyline(ln, clip_bounds) if clip_bounds else [ln])]
        for piece in pieces:
            piece_idx = symbol_index
            if steps_piece:
                piece_code = osm_steps_draw_code(preset_id, polyline_length(piece))
                if piece_code not in symbol_cache:
                    symbol_cache[piece_code] = symbol_index_for_code(preset_id, scale, piece_code)
                piece_idx = symbol_cache[piece_code]
                if piece_idx is None and not preset_uses_catalog(preset_id, scale):
                    fallback = "834" if preset_id.startswith("mtbo") else "506"
                    if fallback not in symbol_cache:
                        symbol_cache[fallback] = symbol_index_for_code(
                            preset_id, scale, fallback
                        )
                    piece_idx = symbol_cache[fallback]
                if piece_idx is None:
                    continue
            if (
                join_pieces is not None
                and (not is_bridge_highway(hw) or is_road_bridge_highway(hw))  # silnice na mostě v tahu se sousedy
                and not is_tunnel_highway(hw)
                and not (steps_piece and piece_code == osm_oom_code("steps", preset_id))
            ):
                join_pieces.setdefault(piece_idx, []).append(piece)
                continue
            if join_pieces is not None:
                unjoined_pieces.setdefault(piece_idx, []).append(piece)  # most, tunel, schody: napojení pro ``road_ends``
            mapped = [
                projected_to_map_coord(
                    x,
                    y,
                    ref_x=ref_x,
                    ref_y=ref_y,
                    scale=scale,
                    grivation_deg=grivation_deg,
                )
                for x, y in piece
            ]
            obj = _path_object(piece_idx, mapped)
            if obj:
                objects.append(obj)
    joined = {piece_idx: join_line_pieces(group) for piece_idx, group in (join_pieces or {}).items()}
    if joined and not preset_id.startswith("sprint"):
        # Les / MTBO: volné konce silnic se dotáhnou k jiné silnici, pahýly, které nikam nevedou, pryč (``road_ends``).
        from app.pipeline.road_ends import tidy_road_ends

        idx_to_code = {v: k for k, v in symbol_cache.items() if v is not None}
        by_code = {
            idx_to_code[i]: pieces
            for i, pieces in joined.items()
            if i in idx_to_code and path_draw_highway(_code_highway(idx_to_code[i], preset_id)).startswith("road_")
        }
        if by_code:
            osm_roads = [
                [(float(x), float(y)) for x, y in (f.get("geometry") or {}).get("coordinates") or []]
                for f in data.get("features") or []
                if (f.get("geometry") or {}).get("type") == "LineString"
                and len((f.get("geometry") or {}).get("coordinates") or []) >= 2
                and path_draw_highway(str((f.get("properties") or {}).get("highway") or "")).startswith("road_")
                and (
                    not is_bridge_highway(str((f.get("properties") or {}).get("highway") or ""))
                    or is_road_bridge_highway(str((f.get("properties") or {}).get("highway") or ""))
                )
                and not is_tunnel_highway(str((f.get("properties") or {}).get("highway") or ""))
            ]
            # Silnice vrácené z ``paths_osm`` jsou už oříznuté o souběh (``_mixed_osm_road_fix``): opora pro dotažení
            # je původní OSM čára (rampa po ořezu vede dál podél pruhu až do uzlu).
            try:
                _orig = json.loads((work_dir / "osm_paths" / "paths_osm.geojson").read_text(encoding="utf-8")).get("features") or []
            except (OSError, ValueError):
                _orig = []
            _have = {tuple(tuple(round(float(v), 2) for v in c[:2]) for c in ln) for ln in osm_roads}
            for f in _orig:
                _hw = str((f.get("properties") or {}).get("highway") or "")
                _coords = (f.get("geometry") or {}).get("coordinates") or []
                if (
                    (f.get("geometry") or {}).get("type") == "LineString"
                    and len(_coords) >= 2
                    and path_draw_highway(_hw).startswith("road_")
                    and (not is_bridge_highway(_hw) or is_road_bridge_highway(_hw))
                    and not is_tunnel_highway(_hw)
                    and tuple(tuple(round(float(v), 2) for v in c[:2]) for c in _coords) not in _have
                ):
                    osm_roads.append([(float(x), float(y)) for x, y, *_ in _coords])
            from app.pipeline.dtm_import import _buildings_zone

            # plochy, ke kterým čára smí vést (pahýl k nim zůstává): zpevněné plochy, budovy, plochy z DTM
            _blockers = [
                g
                for g in (paved_network, _buildings_zone(work_dir, tol_m=0.0), sidewalk_cover, mtbo_sidewalk_zone, corridor_zone, _dtm_parking_zone)
                if g is not None and not g.is_empty
            ]
            from shapely.ops import unary_union as _uu_blk

            # ostatní kreslené čáry (pěšiny, vozové cesty…) jsou napojení; samy se jen zbaví pahýlů (``stub_by_code``);
            # mosty, tunely a schody (``unjoined_pieces``) jsou jen napojení
            others_by_code = {idx_to_code[i]: pieces for i, pieces in joined.items() if i in idx_to_code and idx_to_code[i] not in by_code}
            fixed_by_code = {f"_{i}": pieces for i, pieces in unjoined_pieces.items()}
            tidy = tidy_road_ends(
                by_code,
                osm_roads,
                preset_id=preset_id,
                scale=scale,
                blockers=_uu_blk(_blockers) if _blockers else None,
                fixed_by_code=fixed_by_code or None,
                stub_by_code=others_by_code or None,
                bounds=tuple(clip_bounds) if clip_bounds else None,
            )
            if road_report is not None:
                road_report["before"] = {c: [list(p) for p in ps] for c, ps in by_code.items()}
                road_report["after"] = {c: [list(p) for p in ps] for c, ps in tidy.items() if c in by_code}
                road_report["fixed"] = {c: [list(p) for p in ps] for c, ps in fixed_by_code.items()}
                _areas = [
                    g
                    for g in (paved_network, sidewalk_cover, mtbo_sidewalk_zone, corridor_zone, _dtm_parking_zone)
                    if g is not None and not g.is_empty
                ]
                road_report["areas"] = _uu_blk(_areas) if _areas else None  # plochy, na kterých silnice smí končit
            for code, pieces in tidy.items():
                joined[symbol_cache[code]] = pieces
    for piece_idx, group in joined.items():
        for piece in group:
            mapped = [
                projected_to_map_coord(x, y, ref_x=ref_x, ref_y=ref_y, scale=scale, grivation_deg=grivation_deg)
                for x, y in piece
            ]
            obj = _path_object(piece_idx, mapped)
            if obj:
                objects.append(obj)
    # Sprint: ohraničení lávek přes jiné cesty symbolem 512.100 (vstup pod most).
    if preset_id.startswith("sprint"):
        edge_index = symbol_index_for_code(preset_id, scale, BRIDGE_EDGE_CODE)
        if edge_index is not None:
            items = [
                (
                    [(float(x), float(y)) for x, y in (f["geometry"]["coordinates"])],
                    str((f.get("properties") or {}).get("highway") or "path"),
                )
                for f in data.get("features") or []
                if (f.get("geometry") or {}).get("type") == "LineString"
                and len((f["geometry"].get("coordinates") or [])) >= 2
                and not (
                    deck_zone is not None
                    and is_bridge_highway(str((f.get("properties") or {}).get("highway") or ""))
                    and _line_overlap_m(f["geometry"]["coordinates"], deck_zone) >= DTM_BRIDGE_OVERLAP_M
                )  # most z DTM: hrany kreslí build_dtm_bridge_parts
            ]
            for edge in bridge_entrance_edges(items):
                pieces = clip_polyline(edge, clip_bounds) if clip_bounds else [edge]
                for piece in pieces:
                    mapped = [
                        projected_to_map_coord(
                            x,
                            y,
                            ref_x=ref_x,
                            ref_y=ref_y,
                            scale=scale,
                            grivation_deg=grivation_deg,
                        )
                        for x, y in piece
                    ]
                    obj = _path_object(edge_index, mapped)
                    if obj:
                        objects.append(obj)
    if not objects:
        return []
    part_name = (
        "OSM lávky"
        if path_source == PATH_SOURCE_ZABAGED
        else "OSM cesty"
    )
    return [
        OomObjectPart(
            name=part_name,
            objects_xml="\n".join(objects),
            count=len(objects),
        )
    ]


def _sprint_playground_points(work_dir: Path, feats: list[dict], scale: int, bbox_wgs84, log=None) -> list[dict]:
    """Sprint: herní prvky v hřištích = OSM + detekce z výšky (DMP OK v obrysech hřišť, záloha CHM) a ortofota
    (0,125 m v obrysech hřišť, záloha ortofoto jobu), generalizované (``playground_equipment``)."""
    from app.pipeline import playground_equipment as pe

    if not any((f.get("properties") or {}).get("kind") == "playground" for f in feats):
        return feats

    def _height(grounds):
        return pe.dmpok_height(work_dir, grounds, log=log)

    def _fine_ortho(geom):
        from app.pipeline.orthophoto import fetch_orthophoto
        from app.pipeline.residual_verify import Raster

        x0, y0, x1, y1 = (round(v, 1) for v in geom.buffer(pe.FINE_PAD_M).bounds)
        got = fetch_orthophoto(
            work_dir, (x0, y0, x1, y1), pe.FINE_MPP, subdir=f"orthophoto_playgrounds/{int(x0)}_{int(y0)}"
        )
        if got is None:
            return None
        rgb, gt = got
        return Raster(rgb, gt[0], gt[3], gt[1], -gt[5])

    ortho = chm = None
    if pe.DETECT or pe.FALLBACK:
        try:
            from app.pipeline.residual_verify import load_evidence

            ev = load_evidence(work_dir, bbox_wgs84, [], log=None)
            ortho, chm = ev.ortho, ev.chm
        except Exception as exc:  # bez podkladů jen OSM a záložní křížek
            if log:
                log(f"Herní prvky: ortofoto / CHM nedostupné ({exc})")
    try:
        return pe.playground_points(feats, ortho, chm, scale, log=log, height=_height, fine_ortho=_fine_ortho)
    except Exception as exc:
        if log:
            log(f"Herní prvky: detekce přeskočena ({exc})")
        return feats


def build_osm_feature_parts(
    work_dir: Path,
    *,
    preset_id: str,
    scale: int,
    ref_x: float,
    ref_y: float,
    grivation_deg: float,
    clip_bounds: Bounds | None = None,
    aopk_tree_points: list[tuple[float, float]] | None = None,
    path_source: str = "mixed",
    bbox_wgs84: tuple[float, float, float, float] | None = None,
    log=None,
) -> list[OomObjectPart]:
    gj_path = work_dir / "osm_paths" / "features.geojson"
    if not gj_path.is_file():
        return []
    data = json.loads(gj_path.read_text(encoding="utf-8"))
    feats = list(data.get("features") or [])
    if preset_id.startswith("sprint") and data.get("playground_equipment"):
        feats = _sprint_playground_points(work_dir, feats, scale, bbox_wgs84, log=log)
    dtm_buildings = False
    if aopk_tree_points:
        from app.pipeline.aopk_trees import filter_osm_landmark_trees_near_aopk

        feats, _dropped = filter_osm_landmark_trees_near_aopk(feats, aopk_tree_points)
    from app.pipeline.dtm_import import mtbo_dtm_off

    if preset_id.startswith("sprint"):
        # Most přes vodu: voda (modrá) by jinak překryla výplň silnice / chodníku.
        deck = bridge_deck_geometry(work_dir)
        if deck is not None:
            feats = cut_water_features_by_decks(feats, deck)
        # Jsou-li data DTM kraje, kreslí ploty (DTM i OSM) společně dtm_import.build_dtm_fence_parts
        # (spojení konců, vnitřní ploty, orientace čárek, výplň oplocení, odsun od cest).
        from app.pipeline.dtm_import import dtm_owns_fences

        if dtm_owns_fences(work_dir):
            feats = [f for f in feats if (f.get("properties") or {}).get("kind") != "fence"]
        else:
            # Mimo Česko bez technické mapy: oplocení z OSM plotů a zdí se vyplní olivou (Česko beze změny).
            from app.pipeline.dtm_import import with_osm_enclosure_fills

            feats = with_osm_enclosure_fills(work_dir, feats)
        # OSM parkoviště překrývající parkoviště z DTM se nekreslí (DTM má přednost, kreslí je
        # build_dtm_parking_parts).
        from app.pipeline.dtm_import import apply_dtm_priority_to_paved

        feats = apply_dtm_priority_to_paved(work_dir, feats)
        # Zpevněné plochy zasahující do chodníků z DTM se kreslí společně s nimi (build_dtm_sidewalk_parts).
        from app.pipeline.dtm_import import (
            dtm_owns_buildings,
            dtm_owns_sidewalks,
            merge_dtm_buildings,
            sidewalk_dtm_geometry,
            split_absorbed_areas,
        )

        # Budovy z DTM mají přednost (přesný tvar); OSM budova bez protějšku v DTM zůstává.
        dtm_buildings = dtm_owns_buildings(work_dir)
        if dtm_buildings:
            feats = merge_dtm_buildings(work_dir, feats)
        if dtm_owns_sidewalks(work_dir):
            dtm_geom = sidewalk_dtm_geometry(work_dir)
            if dtm_geom is not None:
                _absorbed, feats = split_absorbed_areas(feats, dtm_geom)
    elif not mtbo_dtm_off(preset_id):
        # Les (a MTBO, je-li zapnuté ``MTBO_USE_DTM``): z DTM jen budovy (přesný tvar, OSM bez protějšku)
        # a ploty (kreslí je společně dtm_import.build_dtm_fence_parts, včetně orientace čárek k olivě).
        from app.pipeline.dtm_import import dtm_owns_buildings, dtm_owns_fences, merge_dtm_buildings

        if dtm_owns_fences(work_dir):
            feats = [f for f in feats if (f.get("properties") or {}).get("kind") != "fence"]
        dtm_buildings = dtm_owns_buildings(work_dir)
        if dtm_buildings:
            feats = merge_dtm_buildings(work_dir, feats)
        from app.pipeline.dtm_import import dtm_area_preset

        if dtm_area_preset(preset_id):
            # OSM parkoviště překrývající parkoviště z DTM se nekreslí (kreslí je build_dtm_parking_parts).
            from app.pipeline.dtm_import import drop_osm_parking_covered_by_dtm

            feats = drop_osm_parking_covered_by_dtm(work_dir, feats)
    edge_omit_zone = None
    if not preset_id.startswith("sprint"):
        feats = small_buildings_as_points(feats, preset_id, scale)  # drobné budovy bodem 521.3
        # Les a MTBO: zpevněné plochy jako souvislá síť (sloučené, ne přes silnici ani most).
        _path_feats = _paths_features_for_network(work_dir)
        from app.pipeline.paved_surface import unified as _unified_paved

        if _unified_paved(preset_id):
            # Sjednocený režim: plochy sítě (OSM + ZABAGED + DTM) z téže cache jako okraj (``paved_network_feats``),
            # ať výplň a okraj sedí na stejné geometrii. Plochy na mostě / v tunelu (``structure``) jsou v cache také.
            _road_clip = None
            feats = [
                f
                for f in feats
                if (f.get("properties") or {}).get("kind") not in _PAVED_AREA_KINDS
                or (f.get("geometry") or {}).get("type") not in ("Polygon", "MultiPolygon")
            ] + paved_network_feats(work_dir, preset_id, scale)
        else:
            feats = with_zabaged_paved_areas(feats, preset_id)  # ZABAGED ostatní plochy v sídlech do sítě
            feats = with_dtm_walk_areas(work_dir, feats, preset_id, scale)  # les: široké pěší plochy z DTM
            feats = open_narrow_walk_areas(feats, preset_id, scale, _narrow_walk_line_features(work_dir))  # úzké výběžky pěších ploch kreslí čára
            feats = merge_parking_into_road(work_dir, feats, _path_feats, preset_id, scale)  # podélné stání = silnice
            feats = extend_parking_by_links(work_dir, feats, _path_feats, preset_id, scale)  # vjezd na parkoviště = plocha
            feats = cut_paved_by_mtbo_dtm_areas(work_dir, feats, preset_id, scale)  # MTBO: plochy z DTM mají přednost
            _road_clip = road_clip_geometry(feats)  # z původních ploch, před sloučením
            feats, _network = build_paved_network(feats, _path_feats)
            feats = cut_paved_by_mtbo_dtm_areas(work_dir, feats, preset_id, scale)  # zacelené mezery sítě také
        # Les a MTBO: okraj 501.2 se nekreslí tam, kde by splýval se silnicí (vjezd silnice do plochy).
        # Sjednocený režim: okraj kreslí až ``paved_surface.build_paved_edge_parts`` nad hotovými čarami.
        edge_omit_zone = (
            None if _unified_paved(preset_id) else paved_edge_omit_zone(_path_feats, _road_clip, preset_id=preset_id, scale=scale)
        )
        # ani na hranici s koridorem silnice z DTM (plochy splynou, okraj kreslí jen koridor)
        from app.pipeline.dtm_import import corridor_shared_edge_zone, dtm_area_preset as _dap

        if _dap(preset_id) and not _unified_paved(preset_id):
            _shared = corridor_shared_edge_zone(work_dir, preset_id, scale, path_source)
            if _shared is not None:
                from shapely.ops import unary_union as _uu_edge

                edge_omit_zone = _shared if edge_omit_zone is None else _uu_edge([edge_omit_zone, _shared])
        # Les a MTBO: OSM ploty (pokud je nekreslí DTM) se spojí, otočí čárkami k olivě jako ve sprintu
        # a odsunou od kreslených cest podle šířky symbolů.
        from app.pipeline.dtm_import import join_and_orient_osm_fences

        feats = join_and_orient_osm_fences(work_dir, feats, preset_id=preset_id, scale=scale, path_source=path_source)
    feats = thin_object_points(feats, scale, preset_id)  # lavičky, pomníky…: ne v budově, ne nalepené na sebe
    feats = [
        f
        for f in feats
        if not (
            (f.get("properties") or {}).get("kind") in _PAVED_AREA_KINDS
            and (f.get("geometry") or {}).get("type") == "Polygon"
            and is_sliver_polygon((f["geometry"].get("coordinates") or [[]]))
        )
    ]  # zdegenerované plošky (sliver) se nekreslí
    grouped: dict[str, list[str]] = defaultdict(list)
    kind_codes: dict[str, str] = {}
    courtyard_objects: list[str] = []
    names = {
        "building": "OSM budovy",
        "building_small": "Budovy – minimální velikost (521.3)",
        "water_well_building": "OSM budovy (studny)",
        "ruin": "OSM zříceniny",
        "playground": "OSM hřiště (501 zpevněná)",
        "pitch": "OSM sportoviště (501 zpevněná)",
        "pitch_open": "OSM sportoviště travnaté (401)",
        "pedestrian_area": "OSM pěší zóny (501 zpevněná)",
        "parking": "OSM parkoviště (501 zpevněná)",
        "platform": "OSM nástupiště (501 zpevněná)",
        "paved_dtm": "DTM – silnice, parkoviště a chodníky (501 zpevněná)",
        "playground_equipment": "OSM herní prvky (531 ×)",
        "water_body": "OSM vodní nádrž (301)",
        "waterway": "OSM vodní toky (306)",
        "rail_line": "OSM železnice",
        "tram_line": "OSM tramvaje",
        "fountain": "OSM kašny (301.1)",
        "farmland": "OSM obdělávaná půda (412)",
        "orchard": "OSM sady (413)",
        "vineyard": "OSM vinice (414)",
        "garden": "OSM zahrady (520 oliva)",
        "water_well": "OSM studny",
        "spring": "OSM prameny",
        "bench": "OSM lavičky",
        "info_board": "OSM informační tabule",
        "guidepost": "OSM rozcestníky",
        "lamp": "OSM lampy",
        "picnic_table": "OSM stoly",
        "firepit": "OSM ohniště",
        "wetland": "OSM mokřad",
        "wetland_indistinct": "Zamokřená půda (310)",
        "sand": "Písčitá půda u moře (213)",
        "cliff_mtk": "Skalní stěny Maastotietokanta (201)",
        "cave_entrance": "OSM vstup do jeskyně",
        "cliff": "OSM skála / sráz (201)",
        "bare_rock": "OSM holá skála (214)",
        "scree": "OSM sutina (206)",
        "fence": "OSM ploty",
        "wall": "OSM zdi",
        "hedge": "OSM živé ploty",
        "power_line": "OSM elektrické vedení (510)",
        "power_line_major": "OSM velké elektrické vedení (511)",
        "barrier_point": "OSM brány/sloupky",
        "memorial": "OSM pomníky",
        "shelter": "OSM přístřešky",
        "fitness": "OSM fitness",
        "landmark_tree": "OSM významné stromy",
        "hunting_stand": "OSM posedy (531 ×)",
        "water_tower": "OSM vodojemy / vysoké věže (524)",
        "aerialway": "OSM lanovky a vleky",
        "boulder": "OSM balvany (204)",
    }
    if dtm_buildings:
        names["building"] = "Budovy (DTM + OSM)"
    kind_order = (
        "building",
        "building_small",
        "water_well_building",
        "ruin",
        "water_well",
        "spring",
        "water_body",
        "waterway",
        "rail_line",
        "tram_line",
        "fountain",
        "farmland",
        "orchard",
        "vineyard",
        "pitch_open",
        "garden",
        "playground",
        "pitch",
        "pedestrian_area",
        "parking",
        "platform",
        "paved_dtm",
        "playground_equipment",
        "wetland",
        "wetland_indistinct",
        "sand",
        "cave_entrance",
        "cliff",
        "cliff_mtk",
        "bare_rock",
        "scree",
        "fence",
        "wall",
        "hedge",
        "power_line",
        "power_line_major",
        "shelter",
        "memorial",
        "landmark_tree",
        "water_tower",
        "aerialway",
        "boulder",
        "hunting_stand",
        "info_board",
        "guidepost",
        "bench",
        "lamp",
        "picnic_table",
        "firepit",
        "barrier_point",
        "fitness",
    )
    symbol_cache: dict[str, int | None] = {}
    from app.pipeline.paved_surface import unified as _unified_edge

    _edge_late = _unified_edge(preset_id)  # okraj sítě kreslí ``paved_surface.build_paved_edge_parts``
    # Díra v budově = nepřístupný dvůr: stejná značka jako budova (ISSprOM 521).

    def to_map(pts):
        return [
            projected_to_map_coord(
                x,
                y,
                ref_x=ref_x,
                ref_y=ref_y,
                scale=scale,
                grivation_deg=grivation_deg,
            )
            for x, y in pts
        ]

    for feat in feats:
        props = feat.get("properties") or {}
        kind = str(props.get("kind") or "")
        # residential = subject residual 501; OSM skály (cliff, sutina) = jen osm/
        # podklad, holá skála (bare_rock → 214) jde do mapy.
        if (
            not kind
            or kind == "residential"
            or (kind in _OSM_ROCK_UNDERLAY_KINDS and kind != "bare_rock")
        ):
            continue
        if sprint_skips_barrier_point(preset_id, kind, props):
            continue
        if kind == "tree_row":
            continue  # alej kreslí až ``tree_rows.add_tree_row_parts`` (body 418 podle CHM)
        code = feature_oom_code(kind, preset_id, str(props.get("oom_code") or ""))
        if not code:
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        if code not in symbol_cache:
            symbol_cache[code] = symbol_index_for_code(preset_id, scale, code)
        symbol_index = symbol_cache[code]
        if symbol_index is None:
            continue
        if gtype == "Point":
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            x, y = float(coords[0]), float(coords[1])
            if clip_bounds and not point_inside(x, y, clip_bounds):
                continue
            mx, my = to_map([(x, y)])[0]
            obj = _point_object(symbol_index, mx, my)
            if obj:
                grouped[kind].append(obj)
                kind_codes[kind] = code
        elif gtype == "LineString":
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            line = [(float(x), float(y)) for x, y in coords]
            dash_raw = props.get("dash_indices") or []
            dash_pts: list[tuple[float, float]] = []
            if isinstance(dash_raw, list):
                for idx in dash_raw:
                    try:
                        i = int(idx)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= i < len(line):
                        dash_pts.append(line[i])
            match_m2 = POWER_SUPPORT_MATCH_M * POWER_SUPPORT_MATCH_M
            for piece in clip_polyline(line, clip_bounds) if clip_bounds else [line]:
                mapped: list[tuple[int, int] | tuple[int, int, int]] = []
                for x, y in piece:
                    mx, my = projected_to_map_coord(
                        x,
                        y,
                        ref_x=ref_x,
                        ref_y=ref_y,
                        scale=scale,
                        grivation_deg=grivation_deg,
                    )
                    flags = 0
                    for dx, dy in dash_pts:
                        ddx = x - dx
                        ddy = y - dy
                        if ddx * ddx + ddy * ddy <= match_m2:
                            flags = MAP_COORD_DASH_POINT
                            break
                    if flags:
                        mapped.append((mx, my, flags))
                    else:
                        mapped.append((mx, my))
                obj = _path_object(symbol_index, mapped)
                if obj:
                    grouped[kind].append(obj)
                    kind_codes[kind] = code
        elif gtype == "Polygon":
            raw_rings = geom.get("coordinates") or []
            if not raw_rings:
                continue
            rings = [[(float(x), float(y)) for x, y in r] for r in raw_rings]
            orig_rings = rings  # skutečná hranice plochy (před ořezem na výřez)
            if clip_bounds:
                rings = [clip_ring(r, clip_bounds) for r in rings]
                if len(rings[0]) < 3:
                    continue
                rings = [rings[0]] + [r for r in rings[1:] if len(r) >= 3]
            obj = _area_object_with_holes(symbol_index, [to_map(r) for r in rings])
            if obj:
                grouped[kind].append(obj)
                kind_codes[kind] = code
                if code == ISOM_PAVED_FILL_CODE and not preset_id.startswith("sprint") and not _edge_late:
                    # ISOM 501.1 je jen výplň bez okraje → černý okraj (les 501.2, MTBO 501.100) po skutečné
                    # hranici plochy (vnější obrys i díry); podél ořezu na výřez se nekreslí.
                    _edge_code = paved_edge_code(preset_id)
                    if _edge_code not in symbol_cache:
                        symbol_cache[_edge_code] = symbol_index_for_code(preset_id, scale, _edge_code)
                    edge_index = symbol_cache[_edge_code]
                    if edge_index is not None:
                        grouped[kind].extend(
                            _paved_edge_objects(
                                edge_index, orig_rings, clip_bounds, to_map, omit_zone=edge_omit_zone
                            )
                        )
            fill_index = symbol_index
            if (
                fill_index is not None
                and kind in _OSM_BUILDING_KINDS
                and len(rings) > 1
            ):
                outer = rings[0]
                holes = rings[1:]
                hole_parts: list = [("line", outer, True)]
                for h in holes:
                    hole_parts.append(("hole", h))
                courtyard_objects.extend(
                    _hole_rings_as_area_objects(
                        hole_parts,
                        fill_index,
                        ref_x=ref_x,
                        ref_y=ref_y,
                        scale=scale,
                        grivation_deg=grivation_deg,
                        clip_bounds=None,
                    )
                )
    parts: list[OomObjectPart] = []
    for kind in kind_order:
        objects = grouped.get(kind) or []
        if objects:
            parts.append(
                OomObjectPart(
                    name=names.get(kind, f"OSM {kind_codes.get(kind, kind)}"),
                    objects_xml="\n".join(objects),
                    count=len(objects),
                )
            )
    if courtyard_objects:
        parts.append(
            OomObjectPart(
                name="OSM – dvory (budova)",
                objects_xml="\n".join(courtyard_objects),
                count=len(courtyard_objects),
            )
        )
    return parts
