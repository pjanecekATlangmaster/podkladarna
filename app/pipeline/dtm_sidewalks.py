"""Plochy z DTM kraje (ZPS_OPL: chodníky, silnice, budovy, schodiště, parkoviště …) sjednocené s OSM.

Načtení typů ploch (úroveň 0), jejich sloučení s OSM / ZABAGED a geometrické pomocné funkce
(ořez o silnice, střední osa schodiště, přeřazení chybně zařazených ploch). Souhrn viz DEV.md.

DTM kreslí chodníky jako plochy (detail sídlišť, dlažby), OSM jako čáry (aktuálnější, ale
hrubší). Postup: DTM plochy (úroveň 0) se vyčistí a sloučí; čáry chodníků z OSM / ZABAGED se
o DTM plochy (+ ``OSM_COVER_M``) ořežou; zbytky delší než ``OSM_MIN_REMAINDER_M`` (to, co DTM
nezná) se rozšíří na šířku chodníku a sloučí s DTM do jedné plochy. Tvar má přednost z DTM.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.fsutil import atomic_write_text
from app.pipeline import zone_index
from app.pipeline.jvf_reader import iter_records

SIDEWALK_TYPES = ("ChodnikPlocha",)
CACHE_SUFFIX = ".sidewalk1.json"
# Silnice: provozní plocha pozemní komunikace a manipulační plocha (sprint 501.20, těžký provoz).
ROAD_TYPES = ("ProvozniPlochaPozemniKomunikacePlocha", "ManipulacniPlochaPlocha")
ROAD_CACHE_SUFFIX = ".road1.json"
BUILDING_TYPES = ("BudovaPlocha",)
# Parkoviště a odstavné plochy (sprint 501.0, samostatná část).
# Udržovaná zeleň: z OSM zpevněných ploch (parkoviště, hřiště …) se vystřihne (DTM má přednost).
GREEN_TYPES = ("UdrzovanaPlochaZelenePlocha",)
GREEN_CACHE_SUFFIX = ".green1.json"
# Jiný kryt než zahrada / sad (les, nevyužívaná plocha, orná půda, chmelnice, TTP): ZABAGED sad pod ním se nekreslí.
# ``TypZemedelskePlochy`` (JVF DTM): 1 orná půda, 2 vinice, 3 chmelnice, 4 ovocný sad, 5 TTP, 98 jiný, 99 nezjištěno.
OTHER_COVER_TYPES = ("LesPlocha", "HospodarskyNevyuzivanaPlochaPlocha", "ZemedelskaPlochaPlocha")
OTHER_COVER_FARM_CODES = frozenset({"1", "3", "5"})
OTHER_COVER_CACHE_SUFFIX = ".othercover1.json"
# Zahrady a sady (potvrzují ZABAGED ``OvocnySadZahrada``): ZahradaPlocha a zemědělská plocha vinice / ovocný sad.
GARDEN_COVER_TYPES = ("ZahradaPlocha", "ZemedelskaPlochaPlocha")
GARDEN_FARM_CODES = frozenset({"2", "4"})
GARDEN_COVER_CACHE_SUFFIX = ".gardencover1.json"
PARKING_TYPES = ("ParkovisteOdstavnaPlochaPlocha",)
PARKING_CACHE_SUFFIX = ".park1.json"
# Nájezdy (vjezdy přes chodník, plochy před garážemi, přístupové plochy; Petr 2026-11-19, Chvaletice): jen sprint, 501.0.
# ``PrevazujiciPovrch`` (pořadí podle vyhlášky, ověřeno na ortofotu): 1 asfalt, 2 beton, 3 dlažba, 4 R-materiál,
# 5 písek, 6 drcené kamenivo, 7 nezpevněný, 99 nezjištěno. Štěrk a nezpevněné (5–7) se nekreslí.
DRIVEWAY_TYPES = ("NajezdPlocha",)
DRIVEWAY_PAVED_CODES = frozenset({"1", "2", "3", "4", "99", ""})
DRIVEWAY_CACHE_SUFFIX = ".najezd1.json"
# Škvíry užší než tato hodnota (m) mezi chodníkem a silnicí se zacelí (hranice je jedna čára).
ROAD_EDGE_GAP_M = 0.5
# MTBO koridor silnice (silnice + přilehlé chodníky jedním polygonem): pruh zeleně mezi silnicí a chodníkem
# do ``CORRIDOR_GAP_M`` m se přeskočí, chodník se bere do ``CORRIDOR_NEAR_M`` m od silnice, chodník se
# sdíleným provozem (kolo povoleno) se nesloučí (okolí ``CORRIDOR_BIKE_PROTECT_M`` m od jeho čáry).
# Koridor se kreslí jen tam, kde je širší než ``CORRIDOR_MIN_WIDTH_MM`` mm mapy a delší než
# ``CORRIDOR_MIN_LEN_M`` m (plochou i délkou kusu – krátký uzel u rozbočky se nekreslí); užší silnice zůstávají čárou 502.x.
CORRIDOR_GAP_M = 3.0
CORRIDOR_NEAR_M = 8.0
CORRIDOR_BIKE_PROTECT_M = 1.5
# Parkoviště přiléhající k silnici (do ``CORRIDOR_PARKING_NEAR_M`` m od ní) patří ke koridoru: bývá mezi
# silnicí a chodníkem. Chodník se pak bere do ``CORRIDOR_NEAR_M`` m od silnice nebo takového parkoviště.
CORRIDOR_PARKING_NEAR_M = 12.0
# Koridor vzniká jen kolem skutečné jízdní plochy široké aspoň ``CORRIDOR_MIN_ROADWAY_M`` m (užší vedlejší
# silnice zůstávají čárou 502.x, jinak by se k nim přilepily chodníčky ke vchodům) a výsledek se vyhladí
# (výběžky užší než 2 × ``CORRIDOR_SMOOTH_M`` m se odříznou).
CORRIDOR_MIN_ROADWAY_M = 5.0
CORRIDOR_SMOOTH_M = 1.5
CORRIDOR_MIN_WIDTH_MM = 0.9
CORRIDOR_MIN_LEN_M = 50.0
# Hystereze: k širokým kusům koridoru se připojí navazující část do ``CORRIDOR_BRIDGE_M`` m, která je
# aspoň ``CORRIDOR_MIN_ROADWAY_M`` m široká (silnice 7–9 m jinak střídavě vypadává z koridoru a kreslí se po kouscích).
CORRIDOR_BRIDGE_M = 60.0
# Varianta E (Petr 2026-10-25): plochou se kreslí jen souvisle široká silnice (semínko aspoň ``CORRIDOR_SEED_WIDTH_M`` m
# na ``CORRIDOR_SEED_LEN_M`` m) nebo rozšíření u parkoviště; jinde čára 502.x podle základní šířky. False = semínka podle
# ``CORRIDOR_MIN_WIDTH_MM`` / ``CORRIDOR_MIN_LEN_M`` jako do 2.34.4.
CORRIDOR_SEEDS_E = True
CORRIDOR_SEED_WIDTH_M = 12.0
CORRIDOR_SEED_LEN_M = 100.0
CORRIDOR_SEED_PARKING_M2 = 100.0
CORRIDOR_AXIS_GAP_M = 20.0  # zúžení koridoru pod kresbu 502 do této délky se podél osy silnice doplní (jinak kusy „kapslí“)
BUILDING_CACHE_SUFFIX = ".bld1.json"
# Schody, rampy, zápraží u vchodů: v DTM bez atributu druhu, kreslí se jako zpevněná plocha 501.0.
SMALL_PAVED_TYPES = ("StavbaProZpevneniPovrchuPlocha",)
SMALL_PAVED_CACHE_SUFFIX = ".stavba1.json"
STAIRS_TYPES = ("SchodistePlocha",)
STAIRS_CACHE_SUFFIX = ".stairs1.json"
# Schody kratší než toto (m) se nekreslí; schodiště z DTM se do ``STAIRS_ZONE_M`` m rozšíří a
# OSM čára schodů se v něm nekreslí (schodiště kreslí DTM).
STAIRS_MIN_LEN_M = 1.0
STAIRS_ZONE_M = 0.5
# Krátké schodiště z DTM je „s OSM schody“, vede-li čára OSM schodů do této vzdálenosti (m) od něj (bývá vedle, ne skrz).
STAIRS_OSM_STEPS_NEAR_M = 2.0
# Spodní schodiště se pod mostem nekreslí; od hrany mostu končí s tímto odstupem (m), ať se neslévá s trojúhelníky.
STAIRS_DECK_CLEAR_M = 0.6
# Složité schodiště (polygon zahnutý do „C“ / „U“, více ramen s podestou, např. kolem hlavy lávky) se jednou čárou
# nenakreslí: jeho plocha / obrys 501.0 se nechá mapaři. Mírou je podíl plochy polygonu a jeho konvexního obalu.
STAIRS_COMPLEX_SOLIDITY = 0.72
# Složité schodiště menší než tato plocha (m²) je střep: nekreslí se (ani čárou, ani plochou).
STAIRS_COMPLEX_MIN_AREA_M2 = 4.0
# Cesta, která končí v zpevněné ploše, se ukončí přesně na její hraně; cesta, která k ploše nedosáhne
# o méně než ``EDGE_SNAP_M`` m, se k hraně prodlouží.
EDGE_SNAP_M = 1.5
# Les a MTBO (1:7500–1:15000): schodiště z DTM kratší než toto (m) se nekreslí.
STAIRS_MIN_LEN_NONSPRINT_M = 3.0
# Les a MTBO: schody kratší než toto (m) ≈ jeden dílek schodišťového symbolu → kreslit jako pěšinu.
STAIRS_AS_PATH_MAX_M = 10.0
# Směr schodů se bere z nejbližší cesty do této vzdálenosti (m); osa se na každé straně prodlouží.
STAIRS_REF_NEAR_M = 3.0
# Schodiště protáhlejší než tento poměr stran se kreslí po střední ose (zachová zahnutí).
STAIRS_LONG_ELONGATION = 6.0
# ChodnikPlocha, ve které leží OSM silnice, je ve skutečnosti silnice (chyba v DTM); viz
# ``reclassify_sidewalks_as_roads``.
RECLASS_MIN_WIDTH_M = 4.0
RECLASS_MIN_ROAD_M = 30.0
RECLASS_ROAD_ONLY_M = 150.0
# ChodnikPlocha v přírodě (Petr 2026-11-02, ID 1000194429416 v Prokopském údolí: louka a les 14 000 m²): DTM vede
# jako „chodník“ i nezpevněné lesní a polní cesty, často v šířce celého pruhu. Taková plocha se nebere jako zpevněná,
# cestu kreslí OSM čára (``drop_nature_sidewalks``). Praha: 0,7 % ploch, vzorek 20 / 20 nezpevněné cesty.
NATURE_SIDEWALKS = True
NATURE_COVER_SHARE = 0.5  # podíl plochy v přírodním krytu OSM (les, louka, pole …)
NATURE_PAVED_SHARE = 0.1  # zpevněné OSM čáry nejvýš takový podíl délky čar uvnitř
NATURE_ROAD_MAX_M = 10.0  # OSM silnice uvnitř nejvýš tolik m
NATURE_UNPAVED_MIN_M = 10.0  # nezpevněné OSM čáry uvnitř aspoň tolik m (bez OSM čáry plocha zůstává)
NATURE_LINE_BUFFER_M = 1.0  # čáry se počítají v ploše rozšířené o tolik m (OSM bývá posunuté)
CENTERLINE_STEP_M = 0.25
STAIRS_AXIS_EXTRA_M = 0.3
# Sloučení sousedních ploch a zacelení škvír užších než 2 × tato hodnota (m).
CLOSE_M = 0.5
# Díry menší než tato plocha (m²) se zacelí (drobné záhonky, sloupky).
MIN_HOLE_M2 = 2.0
SIMPLIFY_M = 0.1
# OSM / ZABAGED čára blíž než tato vzdálenost (m) k ploše z DTM je duplicitní.
OSM_COVER_M = 0.5
# Zbytek OSM čáry kratší než toto (m) se zahodí (střepy po ořezu).
OSM_MIN_REMAINDER_M = 3.0
# Zbytek OSM čáry, jehož aspoň ``PARALLEL_SHARE`` délky leží do ``PARALLEL_NEAR_M`` od plochy z DTM,
# je souběžný duplikát (OSM chodník posunutý proti DTM) a zahodí se. Krátké pokračování chodníku
# za koncem plochy (míří pryč) tímto filtrem neprojde, protože se od plochy rychle vzdaluje.
PARALLEL_NEAR_M = 2.5
PARALLEL_SHARE = 0.75
# OSM zpevněná plocha (stejný symbol 501.0) překrývající chodníky z DTM aspoň takto (m²)
# se s nimi sloučí do jedné plochy, aby se nekreslila dvakrát.
ABSORB_MIN_OVERLAP_M2 = 1.0
# Šířka chodníku z OSM čáry (m) – jako symbol 501.10.
OSM_WIDTH_M = 1.4
# Plochy menší než tato (m²) se po sloučení zahodí.
MIN_AREA_M2 = 1.0


def load_sidewalk_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Plochy chodníků na povrchu (úroveň 0) z balíku ZPS_OPL: ``[[vnější obrys, díra, …], …]``.

    Chodníky na mostech (úroveň > 0) a pod povrchem se nepoužijí – ty kreslí cesty z OSM.
    Výsledek se cachuje u balíku.
    """
    return load_polygons(opl_zip, SIDEWALK_TYPES, CACHE_SUFFIX, use_cache=use_cache)


def load_road_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Plochy silnic / manipulačních ploch na povrchu (úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, ROAD_TYPES, ROAD_CACHE_SUFFIX, use_cache=use_cache)


def load_building_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Půdorysy budov na povrchu (``BudovaPlocha``, úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, BUILDING_TYPES, BUILDING_CACHE_SUFFIX, use_cache=use_cache)


def load_green_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Udržovaná zeleň na povrchu (úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, GREEN_TYPES, GREEN_CACHE_SUFFIX, use_cache=use_cache)


def _farm_code_filter(codes: frozenset):
    """Filtr záznamů: ``ZemedelskaPlochaPlocha`` jen s ``TypZemedelskePlochy`` v ``codes``, ostatní typy vždy."""

    def keep(rec) -> bool:
        if rec.type_name != "ZemedelskaPlochaPlocha":
            return True
        return str(rec.attrs.get("TypZemedelskePlochy", "")).strip() in codes

    return keep


def load_other_cover_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Jiný kryt než zahrada / sad (les, nevyužívaná plocha, orná půda, chmelnice, TTP) z balíku ZPS_OPL."""
    return load_polygons(
        opl_zip, OTHER_COVER_TYPES, OTHER_COVER_CACHE_SUFFIX, use_cache=use_cache,
        keep=_farm_code_filter(OTHER_COVER_FARM_CODES),
    )


def load_garden_cover_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Zahrady a sady (ZahradaPlocha, vinice, ovocný sad) z balíku ZPS_OPL."""
    return load_polygons(
        opl_zip, GARDEN_COVER_TYPES, GARDEN_COVER_CACHE_SUFFIX, use_cache=use_cache,
        keep=_farm_code_filter(GARDEN_FARM_CODES),
    )


def load_parking_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Parkoviště a odstavné plochy na povrchu (úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, PARKING_TYPES, PARKING_CACHE_SUFFIX, use_cache=use_cache)


def _driveway_filter(rec) -> bool:
    """Nájezd jen se zpevněným nebo nezjištěným převažujícím povrchem (``DRIVEWAY_PAVED_CODES``)."""
    return str(rec.attrs.get("PrevazujiciPovrch", "")).strip() in DRIVEWAY_PAVED_CODES


def load_driveway_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Zpevněné nájezdy (``NajezdPlocha``) na povrchu (úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, DRIVEWAY_TYPES, DRIVEWAY_CACHE_SUFFIX, use_cache=use_cache, keep=_driveway_filter)


def _touching_both(pieces: list, a, b) -> list:
    """Polygony z ``pieces``, které protínají ``a`` i ``b`` (v pořadí). Velké ``a`` a ``b`` se připraví a testují
    jako první argument – po kusech proti celé ploše to bylo kvadratické (BGT Delft: 1 800 kusů, 2 min)."""
    import shapely

    polys = [p for p in pieces if p.geom_type == "Polygon"]
    if not polys:
        return []
    for g in (a, b):
        shapely.prepare(g)
    hit = shapely.intersects(a, polys) & shapely.intersects(b, polys)
    return [p for p, h in zip(polys, hit.tolist()) if h]


# Mřížka (m) pro opakování rozdílů a sjednocení po chybě GEOS „non-noded intersection“: plochy BGT mají po
# zjednodušení hrany sousedních ploch téměř, ale ne přesně shodné (sprint Delft).
ROBUST_GRID_M = 0.01


def _polygonal(geom):
    """Jen plošná část geometrie: kolekce po přichycení na mřížku (``_retry_snapped``) nebo sjednocení může nést
    i čáry a body, a ``boundary`` kolekce je v shapely None (sprint Curych, AV)."""
    import shapely

    if geom is None or geom.geom_type in ("Polygon", "MultiPolygon"):
        return geom
    parts = [p for p in shapely.get_parts(geom) if p.geom_type in ("Polygon", "MultiPolygon")]
    return shapely.union_all(parts) if parts else shapely.Polygon()


def _retry_snapped(fn):
    """Při chybě GEOS zopakuje ``fn`` se vstupními plochami přichycenými na mřížku ``ROBUST_GRID_M``."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        import shapely
        from shapely.errors import GEOSException

        try:
            return fn(*args, **kwargs)
        except GEOSException:
            def snap(v):
                return shapely.set_precision(v, ROBUST_GRID_M) if isinstance(v, shapely.Geometry) else v

            return fn(*[snap(a) for a in args], **{k: snap(v) for k, v in kwargs.items()})

    return wrapper


@_retry_snapped
def separate_from_roads(geom, roads, gap_m: float = ROAD_EDGE_GAP_M):
    """Plocha ``geom`` (chodník) po ořezu o silnice ``roads`` a zacelení škvír užších než ``gap_m``.

    Překryv se odebere ploše, škvíra mezi plochou a silnicí se přidá ploše, takže obě sousedí na
    jedné hraně (jedna čára obrysu místo dvou těsně vedle sebe).
    """
    from shapely.ops import unary_union

    if geom is None or roads is None or roads.is_empty:
        return geom
    both = unary_union([geom, roads])
    # „zacelení“ obou ploch dohromady; z toho, co přibylo, jen kusy dotýkající se chodníku i silnice
    # (ne rohy na koncích ploch a ne škvíry uvnitř jedné z nich)
    fill = both.buffer(gap_m / 2, join_style=2).buffer(-gap_m / 2, join_style=2).difference(both)
    pieces = [fill] if fill.geom_type == "Polygon" else list(getattr(fill, "geoms", []))
    near_geom, near_roads = geom.buffer(0.02), roads.buffer(0.02)
    gaps = _touching_both(pieces, near_geom, near_roads)
    return unary_union([geom, *gaps]).difference(roads)


# Chodník do této vzdálenosti (m) od silnice se sloučí do společné zpevněné plochy (sprint 501.1 + 501.100).
MERGE_SIDEWALK_NEAR_M = CORRIDOR_NEAR_M
# Škvíra mezi silnicí a chodníkem do této šířky (m) se při sloučení zacelí (širší než pouhý obrubník).
MERGE_GAP_M = CORRIDOR_GAP_M
# Společná hrana silnice×chodník: část hranice silnice do tolika m od upraveného chodníku.
MERGE_INTERFACE_TOL_M = 0.15


@_retry_snapped
def merge_sidewalk_with_road(
    roads,
    sidewalks,
    *,
    near_m: float = MERGE_SIDEWALK_NEAR_M,
    gap_m: float = MERGE_GAP_M,
    wide_gap_m: float = 0.0,
    wide_gap_zone=None,
):
    """Sloučí chodník vedle silnice do jedné plochy.

    ``wide_gap_zone`` (shapely) + ``wide_gap_m``: škvíra do ``wide_gap_m``, která zónu protíná, se zacelí také
    (sprint mimo Česko: asfaltový tramvajový pás mezi vozovkou a chodníkem, Vídeň Ring).

    Vrací ``(merged, interface, sidewalk_rest)``:
    - ``merged``: silnice ∪ přilehlý chodník (vč. zacelených škvír), nebo ``None`` když není co sloučit
      (žádný chodník v ``near_m``) — volající nechá oddělené symboly;
    - ``interface``: společná hrana silnice×chodník (pro 501.100), nebo ``None``;
    - ``sidewalk_rest``: část chodníku mimo pás u silnice (zůstane samostatný chodník), nebo ``None``.
    """
    from shapely.ops import unary_union

    roads, sidewalks = _polygonal(roads), _polygonal(sidewalks)
    if roads is None or roads.is_empty or sidewalks is None or sidewalks.is_empty:
        return None, None, sidewalks
    near_zone = roads.buffer(near_m)
    near = sidewalks.intersection(near_zone)
    rest = sidewalks.difference(near_zone)
    if near.is_empty:
        return None, None, sidewalks
    both = unary_union([near, roads])
    fill = both.buffer(gap_m / 2, join_style=2).buffer(-gap_m / 2, join_style=2).difference(both)
    pieces = [fill] if fill.geom_type == "Polygon" else list(getattr(fill, "geoms", []))
    near_g, near_r = near.buffer(0.02), roads.buffer(0.02)
    gaps = _touching_both(pieces, near_g, near_r)
    if wide_gap_zone is not None and not wide_gap_zone.is_empty and wide_gap_m > gap_m:
        wide = both.buffer(wide_gap_m / 2, join_style=2).buffer(-wide_gap_m / 2, join_style=2).difference(both)
        wide_pieces = [wide] if wide.geom_type == "Polygon" else list(getattr(wide, "geoms", []))
        gaps += [g for g in _touching_both(wide_pieces, near_g, near_r) if g.intersects(wide_gap_zone)]
    near_closed = unary_union([near, *gaps])
    near_adj = near_closed.difference(roads)
    merged = unary_union([roads, near_adj]) if not near_adj.is_empty else roads
    interface = None
    if not near_adj.is_empty:
        hit = roads.boundary.intersection(near_adj.buffer(MERGE_INTERFACE_TOL_M))
        if not hit.is_empty:
            interface = hit
    rest_out = rest if rest is not None and not rest.is_empty else None
    return merged, interface, rest_out


def _long_side(poly) -> float:
    """Delší strana opsaného (otočeného) obdélníku polygonu (m) – délka kusu koridoru."""
    rect = poly.minimum_rotated_rectangle
    if rect.is_empty or rect.geom_type != "Polygon":
        return 0.0
    pts = list(rect.exterior.coords)[:4]
    a = ((pts[1][0] - pts[0][0]) ** 2 + (pts[1][1] - pts[0][1]) ** 2) ** 0.5
    b = ((pts[2][0] - pts[1][0]) ** 2 + (pts[2][1] - pts[1][1]) ** 2) ** 0.5
    return max(a, b)


def road_corridor(
    roads,
    sidewalks,
    bike_lines=None,
    *,
    scale: int,
    min_width_mm: float = CORRIDOR_MIN_WIDTH_MM,
    parking=None,
    min_drawn_m: float = 0.0,
    axes=None,
):
    """Koridor silnice pro MTBO: silnice + přilehlé chodníky jedním polygonem (shapely) nebo None.

    Chodník se bere jen do ``CORRIDOR_NEAR_M`` m od silnice a ne tam, kde se smí jezdit na kole
    (``bike_lines`` = čáry OSM chodníků se sdíleným provozem). ``parking``: plocha parkovišť (DTM + OSM);
    část do ``CORRIDOR_PARKING_NEAR_M`` m od silnice patří ke koridoru (chodník za parkovištěm se tak
    taky sloučí). Mezera do ``CORRIDOR_GAP_M`` m (pruh zeleně) se zacelí. Zůstanou jen části širší než
    ``min_width_mm`` mm mapy (v ``scale``) a delší než ``CORRIDOR_MIN_LEN_M`` m.
    ``sidewalks`` None: koridor je jen silnice (+ parkoviště). ``min_drawn_m``: kreslená šířka silnice 502, kterou
    koridor nahrazuje; užší než ona nesmí být nikde. ``axes``: osy silnic (čáry); zúžení a krátké mezery mezi kusy
    koridoru se podél nich doplní pásem šířky ``min_drawn_m`` (jinak se koridor rozpadne na samostatné kusy).
    """
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    if roads is None or roads.is_empty:
        return None
    # jízdní plocha: jen části silnice široké aspoň CORRIDOR_MIN_ROADWAY_M (otevření plochy)
    h = CORRIDOR_MIN_ROADWAY_M / 2
    roads = roads.buffer(-h, join_style=2).buffer(h, join_style=2).intersection(roads)
    if roads.is_empty:
        return None
    parts = [roads]
    base = roads
    park_near = None
    if parking is not None and not parking.is_empty:
        park_near = parking.intersection(roads.buffer(CORRIDOR_PARKING_NEAR_M))
        if not park_near.is_empty:
            parts.append(park_near)
            base = unary_union([roads, park_near])
    if sidewalks is not None and not sidewalks.is_empty:
        near = sidewalks.intersection(base.buffer(CORRIDOR_NEAR_M))
        if bike_lines:
            protect = unary_union([LineString(c) for c in bike_lines if len(c) >= 2]).buffer(CORRIDOR_BIKE_PROTECT_M)
            near = near.difference(protect)
        if not near.is_empty:
            parts.append(near)
    union = unary_union(parts)
    g = CORRIDOR_GAP_M / 2
    corridor = union.buffer(g, join_style=2).buffer(-g, join_style=2)
    s = CORRIDOR_SMOOTH_M
    corridor = corridor.buffer(-s).buffer(s)  # odříznutí úzkých výběžků (chodníčky ke vchodům)
    corridor = corridor.simplify(0.15, preserve_topology=True)
    width = min_width_mm * scale / 1000.0
    wide = corridor.buffer(-width / 2, join_style=2).buffer(width / 2, join_style=2)
    wide = wide.intersection(corridor)
    pieces = [wide] if wide.geom_type == "Polygon" else [x for x in getattr(wide, "geoms", []) if x.geom_type == "Polygon"]
    keep = [x for x in pieces if x.area >= width * CORRIDOR_MIN_LEN_M and _long_side(x) >= CORRIDOR_MIN_LEN_M]
    if CORRIDOR_SEEDS_E and keep:
        keep = _seeds_e(keep, corridor, park_near)
    if not keep:
        return None
    seeds = unary_union(keep)
    # navazující užší úseky (aspoň jízdní šířky) – bez nich se silnice kreslí střídavě plochou a čárou
    r = max(CORRIDOR_MIN_ROADWAY_M, min_drawn_m) / 2
    soft = corridor.buffer(-r, join_style=2).buffer(r, join_style=2).intersection(corridor)
    ext = soft.intersection(seeds.buffer(CORRIDOR_BRIDGE_M))
    merged = unary_union([seeds, ext]).buffer(0.05).buffer(-0.05)
    comps = [merged] if merged.geom_type == "Polygon" else [x for x in getattr(merged, "geoms", []) if x.geom_type == "Polygon"]
    kept = [x for x in comps if x.intersects(seeds)]
    if not kept:
        return None
    result = unary_union(kept)
    if min_drawn_m > 0:
        h = min_drawn_m / 2
        if axes is not None and not axes.is_empty:
            result = _fill_along_axes(result, corridor, axes, h + 0.1)  # rezerva, ať pás přežije otevření šířkou kresby
        # nikde užší než kresba silnice: zbylé zúžení (semínka, napojení) se odřízne
        result = result.buffer(-h, join_style=2).buffer(h, join_style=2).intersection(result)
        # kruhový objezd: otevřením se prstenec rozpadne na tříšť malých kusů, ty musí splnit kritéria jako semínka
        pieces = [result] if result.geom_type == "Polygon" else [x for x in getattr(result, "geoms", []) if x.geom_type == "Polygon"]
        pieces = [x for x in pieces if x.area >= width * CORRIDOR_MIN_LEN_M and _long_side(x) >= CORRIDOR_MIN_LEN_M]
        if not pieces:
            return None
        result = unary_union(pieces)
    return result


def _seeds_e(pieces, corridor, parking):
    """Varianta E: semínka koridoru jen ze souvisle široké silnice nebo u parkoviště.

    Kus zůstane, obsahuje-li část širokou aspoň ``CORRIDOR_SEED_WIDTH_M`` m a dlouhou ``CORRIDOR_SEED_LEN_M`` m,
    nebo leží-li v něm aspoň ``CORRIDOR_SEED_PARKING_M2`` m² parkoviště u silnice (``parking``, None = bez parkovišť).
    """
    h = CORRIDOR_SEED_WIDTH_M / 2
    wide = corridor.buffer(-h, join_style=2).buffer(h, join_style=2).intersection(corridor)
    wide = [wide] if wide.geom_type == "Polygon" else [x for x in getattr(wide, "geoms", []) if x.geom_type == "Polygon"]
    wide = [x for x in wide if _long_side(x) >= CORRIDOR_SEED_LEN_M]
    out = []
    for x in pieces:
        if any(x.intersects(w) for w in wide):
            out.append(x)
        elif parking is not None and x.intersection(parking).area >= CORRIDOR_SEED_PARKING_M2:
            out.append(x)
    return out


def _fill_along_axes(result, roadway, axes, h: float):
    """Koridor ``result`` doplněný pásem šířky 2·``h`` podél os silnic ``axes``: uvnitř koridoru (zúžení)
    a v mezerách do ``CORRIDOR_AXIS_GAP_M`` m mezi kusy, kde osa vede po jízdní ploše ``roadway`` a oba konce úseku leží v koridoru."""
    from shapely.ops import unary_union

    add = [axes.intersection(result).buffer(h, cap_style=2)]
    gaps = axes.intersection(roadway.buffer(0.5)).difference(result)
    for ln in [gaps] if gaps.geom_type == "LineString" else [x for x in getattr(gaps, "geoms", []) if x.geom_type == "LineString"]:
        if ln.length < 1.0 or ln.length > CORRIDOR_AXIS_GAP_M:
            continue
        ends = ln.boundary
        if len(getattr(ends, "geoms", [])) == 2 and all(result.distance(p) <= 0.1 for p in ends.geoms):
            add.append(ln.buffer(h, cap_style=2))
    return unary_union([result, *add]).buffer(0.05).buffer(-0.05)


# Les a MTBO: generalizace ploch z DTM podle mm mapy (tvar z DTM jako ve sprintu, ale zjednodušený pro měřítko).
# Petr 2026-10-26: v lese a MTBO se okraje ploch a zálivy smějí zjednodušit víc (dřív 0,2 / 0,15 / 0,05 mm).
GENERALIZE_CLOSE_MM = 0.3  # zálivy a škvíry užší než 2× se zacelí
GENERALIZE_OPEN_MM = 0.25  # výběžky užší než 2× se odříznou
GENERALIZE_SIMPLIFY_MM = 0.08  # zjednodušení obrysu (Douglas–Peucker)
GENERALIZE_MIN_HOLE_MM2 = 1.0  # díry (ostrůvky, záhonky) menší se zacelí
GENERALIZE_MIN_PART_MM2 = 0.5  # samostatné kusy menší se zahodí


def generalize_area(geom, scale: int, blockers=None):
    """Plocha z DTM zjednodušená pro měřítko ``scale`` (shapely) nebo None.

    Zacelí zálivy a škvíry, odřízne úzké výběžky, zjednoduší obrys a zahodí malé díry i kusy (prahy v mm mapy).
    ``blockers`` (shapely, např. budovy): zacelení do nich nezasáhne.
    """
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    if geom is None or geom.is_empty or scale <= 0:
        return geom
    m = scale / 1000.0
    c = GENERALIZE_CLOSE_MM * m
    o = GENERALIZE_OPEN_MM * m
    closed = geom.buffer(c, join_style=2, mitre_limit=2.0).buffer(-c, join_style=2, mitre_limit=2.0)
    if blockers is not None and not blockers.is_empty:
        closed = unary_union([geom, closed.difference(blockers)])
    # otevření s ostrými rohy (mitre): kulatý buffer zaobloval každý roh parkoviště na 0,25 mm (Petr 2026-10-31)
    opened = closed.buffer(-o, join_style=2, mitre_limit=2.0).buffer(o, join_style=2, mitre_limit=2.0)
    g = opened.intersection(closed)
    g = g.simplify(GENERALIZE_SIMPLIFY_MM * m, preserve_topology=True)
    if not g.is_valid:
        g = g.buffer(0)
    min_hole = GENERALIZE_MIN_HOLE_MM2 * m * m
    min_part = GENERALIZE_MIN_PART_MM2 * m * m
    out = []
    for p in [g] if g.geom_type == "Polygon" else [x for x in getattr(g, "geoms", []) if x.geom_type == "Polygon"]:
        if p.is_empty or p.area < min_part:
            continue
        out.append(Polygon(p.exterior, [h for h in p.interiors if Polygon(h).area >= min_hole]))
    return unary_union(out) if out else None


def wide_parts(geom, width_m: float, min_area_m2: float = 0.0):
    """Části plochy ``geom`` (shapely) široké aspoň ``width_m`` m (otevření) a s plochou aspoň ``min_area_m2``; None bez nich."""
    from shapely.ops import unary_union

    if geom is None or geom.is_empty:
        return None
    h = width_m / 2
    wide = geom.buffer(-h, join_style=2).buffer(h, join_style=2).intersection(geom)
    pieces = [wide] if wide.geom_type == "Polygon" else [x for x in getattr(wide, "geoms", []) if x.geom_type == "Polygon"]
    keep = [x for x in pieces if not x.is_empty and x.area >= min_area_m2]
    return unary_union(keep) if keep else None


def load_small_paved_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Malé stavby pro zpevnění povrchu (schody, rampy, zápraží u vchodů), úroveň 0."""
    return load_polygons(opl_zip, SMALL_PAVED_TYPES, SMALL_PAVED_CACHE_SUFFIX, use_cache=use_cache)


def load_stairs_polygons(opl_zip: str | Path, *, use_cache: bool = True) -> list[list[list[tuple[float, float]]]]:
    """Plochy schodišť na povrchu (``SchodistePlocha``, úroveň 0) z balíku ZPS_OPL."""
    return load_polygons(opl_zip, STAIRS_TYPES, STAIRS_CACHE_SUFFIX, use_cache=use_cache)


# Plocha pro ``end_at_edge`` a zóna ``steps_keep`` jsou pro celou mapu stejné – počítají se jednou (dřív u každé čáry,
# sprint cf5b78724d57: 2 800 s sjednocování), ne znovu pro každou čáru.
_EDGE_AREAS: dict[int, tuple[object, object]] = {}
_STAIRS_BLOCKED: dict[tuple[int, int, float | None], tuple[object, object, object]] = {}


def release_zone_memos() -> None:
    """Uvolní zapamatované zóny (konec skládání mapy)."""
    _EDGE_AREAS.clear()
    _STAIRS_BLOCKED.clear()
    zone_index.clear()


def _edge_area(area):
    """Plocha s hranou: GeometryCollection → sjednocení jejích ploch (None bez ploch)."""
    if area.geom_type != "GeometryCollection":  # jen ta nemá hranu (boundary None); hranu celé plochy nepočítat
        return area
    hit = _EDGE_AREAS.get(id(area))
    if hit is not None and hit[0] is area:
        return hit[1]
    from shapely.ops import unary_union

    polys = [g for g in getattr(area, "geoms", []) if g.geom_type in ("Polygon", "MultiPolygon")]
    merged = unary_union(polys) if polys else None
    if len(_EDGE_AREAS) >= 8:
        _EDGE_AREAS.clear()
    _EDGE_AREAS[id(area)] = (area, merged)  # drží odkaz, id nepřipadne jinému objektu
    return merged


def _stairs_blocked(stair_zone, cover, cover_near_m):
    """Zóna, kde se OSM schody nekreslí (``steps_keep``), jednou pro dvojici zón."""
    from shapely.ops import unary_union

    key = (id(stair_zone), id(cover), cover_near_m)
    hit = _STAIRS_BLOCKED.get(key)
    if hit is not None and hit[0] is stair_zone and hit[1] is cover:
        return hit[2]
    near = cover
    if near is not None and cover_near_m is not None:
        near = near.intersection(stair_zone.buffer(cover_near_m))
    blocked = stair_zone if near is None else unary_union([stair_zone, near])
    if len(_STAIRS_BLOCKED) >= 8:
        _STAIRS_BLOCKED.clear()
    _STAIRS_BLOCKED[key] = (stair_zone, cover, blocked)
    return blocked


# Prodloužení konce čáry na hranu plochy (``end_at_edge(extend_m=…)``): paprsek musí hranu protnout aspoň pod tímto
# úhlem (°), jinak jde o souběh s hranou a konec se jen přichytí na nejbližší bod.
EDGE_RAY_MIN_DEG = 30.0


def _ray_hit(pts: list[tuple[float, float]], idx: int, boundary, extend_m: float):
    """První průsečík paprsku z krajního bodu ``pts[idx]`` (směr krajního úseku) s ``boundary`` do ``extend_m`` m,
    ne tečný (``EDGE_RAY_MIN_DEG``); jinak None."""
    import math

    from shapely.geometry import LineString, Point

    (x0, y0), (x1, y1) = (pts[0], pts[1]) if idx == 0 else (pts[-1], pts[-2])
    d = math.hypot(x0 - x1, y0 - y1)
    if d <= 1e-9:
        return None
    ux, uy = (x0 - x1) / d, (y0 - y1) / d
    ray = LineString([(x0, y0), (x0 + ux * extend_m, y0 + uy * extend_m)])
    hit = ray.intersection(boundary)
    pts_hit = [hit] if hit.geom_type == "Point" else [g for g in getattr(hit, "geoms", []) if g.geom_type == "Point"]
    if not pts_hit:
        return None
    q = min(pts_hit, key=lambda g: ray.project(g))
    if ray.project(q) <= 1e-6:
        return None
    # směr hrany v místě protnutí: body ±1 m po hranici
    ring = min(getattr(boundary, "geoms", [boundary]), key=lambda r: r.distance(q))
    t = ring.project(q)
    a, b = ring.interpolate(max(0.0, t - 1.0)), ring.interpolate(min(ring.length, t + 1.0))
    ex, ey = b.x - a.x, b.y - a.y
    e = math.hypot(ex, ey)
    if e > 1e-9:
        cross = abs(ux * ey - uy * ex) / e
        if cross < math.sin(math.radians(EDGE_RAY_MIN_DEG)):
            return None
    return (float(q.x), float(q.y))


def end_at_edge(
    coords: list[tuple[float, float]],
    area,
    snap_m: float = EDGE_SNAP_M,
    min_len_m: float = STAIRS_MIN_LEN_M,
    extend_m: float = 0.0,
):
    """Čára ukončená přesně na hraně zpevněné plochy ``area`` (shapely): seznam souřadnic (0–1 čára).

    - Začíná-li / končí-li čára uvnitř plochy, odřízne se část uvnitř po první / poslední hranu.
    - Končí-li čára mimo plochu do ``snap_m`` m od její hrany, prodlouží se na nejbližší bod hrany.
    - ``extend_m`` > 0: konec se nejdřív zkusí prodloužit ve směru krajního úseku až o tolik m, pokud tak hranu
      protne (ne tečně, ``EDGE_RAY_MIN_DEG``) – silnice končící kus před plochou (OSM) pokračuje rovně, bez zalomení.
    - Čára procházející plochou (oba konce venku) se nemění. Čára celá uvnitř zmizí.
    """
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points, substring

    if area is None or area.is_empty or len(coords) < 2:
        return [coords]
    line = LineString(coords)
    if line.length <= 0:
        return [coords]
    area = _edge_area(area)
    if area is None:
        return [coords]
    # okolí čáry: hrany výřezu jsou dál než přichycení ke hraně, výsledek je stejný jako s celou plochou
    area = zone_index.local_zone(area, line, max(snap_m, extend_m) + 1.0)
    boundary = area.boundary
    start_in = area.contains(Point(coords[0]))
    end_in = area.contains(Point(coords[-1]))
    s, e = 0.0, line.length
    if start_in or end_in:
        crossing = line.intersection(boundary)
        pts = [crossing] if crossing.geom_type == "Point" else [g for g in getattr(crossing, "geoms", []) if g.geom_type == "Point"]
        if not pts:
            return []  # celá uvnitř
        params = sorted(line.project(p) for p in pts)
        if start_in:
            s = params[0]
        if end_in:
            e = params[-1]
        if e - s < min_len_m:
            return []
        line = substring(line, s, e)
    pts_out = [(float(x), float(y)) for x, y in line.coords]
    for idx in (0, -1):
        p = Point(pts_out[idx])
        if area.contains(p) or area.touches(p):
            continue
        d = p.distance(area)
        if extend_m > 0 and 1e-6 < d <= extend_m:
            hit = _ray_hit(pts_out, idx, boundary, extend_m)
            if hit is not None:
                if idx == 0:
                    pts_out.insert(0, hit)
                else:
                    pts_out.append(hit)
                continue
        if 1e-6 < d <= snap_m:
            q = nearest_points(boundary, p)[0]
            new = (float(q.x), float(q.y))
            if idx == 0:
                pts_out.insert(0, new)
            else:
                pts_out.append(new)
    return [pts_out]


def steps_keep(
    coords: list[tuple[float, float]],
    stair_zone,
    cover,
    min_len_m: float = STAIRS_MIN_LEN_M,
    cover_near_m: float | None = None,
):
    """Části OSM čáry schodů, které se mají kreslit, jako seznamy souřadnic.

    Zůstává jen to, co leží mimo schodiště z DTM (``stair_zone``; ta se kreslí z DTM) a mimo
    plochy chodníků a silnic z DTM (``cover``; uvnitř nich DTM o schodech nic neví, takže OSM
    schody „přes“ celý chodník odpadnou – DTM má přednost).

    ``cover_near_m`` (sprint): OSM schody uvnitř ``cover`` se kreslí, pokud v okolí tolik metrů
    není schodiště z DTM (Trnkovo nám. – DTM schody v ploše chodníku nemá); u schodiště z DTM dál odpadnou.
    """
    from shapely.geometry import LineString
    from shapely.ops import linemerge

    line = LineString(coords)
    blocked = _stairs_blocked(stair_zone, cover, cover_near_m)
    merged = line.difference(zone_index.local_zone(blocked, line, 1.0))
    if merged.is_empty:
        return []
    if merged.geom_type == "MultiLineString":
        merged = linemerge(merged)  # unary_union uzlí čáru v místech průniku → zpět na souvislé kusy
    pieces = [merged] if merged.geom_type == "LineString" else [g for g in getattr(merged, "geoms", []) if g.geom_type == "LineString"]
    return [[(float(x), float(y)) for x, y in g.coords] for g in pieces if g.length >= min_len_m]


def polygon_centerline(g, step_m: float = CENTERLINE_STEP_M):
    """Střední čára protáhlého polygonu (i zakřiveného): ``[(x, y), …]`` nebo None.

    Voronoiův diagram hustě vzorkovaného obrysu → hrany uvnitř polygonu tvoří kostru (strom);
    střední čára je nejdelší cesta v ní. Konce se prodlouží až k obrysu polygonu.
    """
    import heapq
    import math

    from shapely import MultiPoint
    from shapely.geometry import LineString, Point
    from shapely.ops import voronoi_diagram

    if g.is_empty or g.geom_type != "Polygon":
        return None
    ring = g.exterior
    n = max(8, int(ring.length / step_m))
    pts = [ring.interpolate(ring.length * i / n) for i in range(n)]
    try:
        edges = voronoi_diagram(MultiPoint(pts), edges=True)
    except Exception:
        return None
    inner = g.buffer(1e-6)
    adj: dict[tuple[float, float], list[tuple[tuple[float, float], float]]] = {}
    def lines_of(geom):
        if geom.geom_type == "LineString":
            yield geom
        else:
            for part in getattr(geom, "geoms", []):
                yield from lines_of(part)

    for e in lines_of(edges):
        if not inner.contains(e):
            continue
        a, b = e.coords[0], e.coords[-1]
        a, b = (round(a[0], 4), round(a[1], 4)), (round(b[0], 4), round(b[1], 4))
        w = math.dist(a, b)
        adj.setdefault(a, []).append((b, w))
        adj.setdefault(b, []).append((a, w))
    if len(adj) < 2:
        return None

    def far(start):
        dist = {start: 0.0}
        prev: dict = {}
        heap = [(0.0, start)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for v, w in adj[u]:
                nd = d + w
                if nd < dist.get(v, math.inf):
                    dist[v], prev[v] = nd, u
                    heapq.heappush(heap, (nd, v))
        end = max(dist, key=dist.get)
        return end, prev

    u, _ = far(next(iter(adj)))
    v, prev = far(u)
    path = [v]
    while path[-1] != u:
        path.append(prev[path[-1]])
    if len(path) < 2:
        return None
    line = LineString(path).simplify(0.05)
    coords = list(line.coords)
    # prodloužení obou konců až k obrysu (kostra končí o půl šířky před koncem polygonu)
    for idx, sign in ((0, 1), (-1, -1)):
        p = coords[idx]
        q = coords[1] if idx == 0 else coords[-2]
        dx, dy = p[0] - q[0], p[1] - q[1]
        nrm = math.hypot(dx, dy)
        if nrm < 1e-9:
            continue
        ray = LineString([p, (p[0] + dx / nrm * 3.0, p[1] + dy / nrm * 3.0)]).intersection(inner)
        segs = [ray] if ray.geom_type == "LineString" else [x for x in getattr(ray, "geoms", []) if x.geom_type == "LineString"]
        segs = [s for s in segs if s.distance(Point(p)) < 1e-6]
        if segs:
            far_pt = max(segs[0].coords, key=lambda c: math.dist(c, p))
            if idx == 0:
                coords.insert(0, far_pt)
            else:
                coords.append(far_pt)
    return [(float(x), float(y)) for x, y in coords]


def is_complex_stairs(poly: list[list[tuple[float, float]]], foot=None) -> bool:
    """Složité schodiště (více ramen, zahnuté do „C“) nebo schodiště pod půdorysem mostu ``foot`` (víc úrovní)."""
    from shapely.geometry import Polygon

    try:
        g = Polygon(poly[0], poly[1:])
        g = g if g.is_valid else g.buffer(0)
    except (ValueError, IndexError):
        return False
    if g.is_empty or g.geom_type != "Polygon" or g.area <= 0:
        return False
    if g.convex_hull.area > 0 and g.area / g.convex_hull.area < STAIRS_COMPLEX_SOLIDITY:
        return True
    return foot is not None and not foot.is_empty and g.intersection(foot).area > 0.3 * g.area


def stairs_axis(poly: list[list[tuple[float, float]]], ref_lines: list | None = None):
    """Osa schodiště z DTM: ``[(x, y), (x, y)]`` nebo None.

    Vede středem schodiště ve směru nejbližší cesty z ``ref_lines`` (shapely čáry; nejdřív OSM
    schody, pak ostatní cesty do ``STAIRS_REF_NEAR_M`` m), takže navazuje na cestu před a za
    schodištěm. Bez cesty v okolí po delší straně opsaného obdélníku. Délka = průměr schodiště
    ve zvoleném směru (+ ``STAIRS_AXIS_EXTRA_M`` na každé straně).
    """
    from shapely.geometry import LineString, Point, Polygon

    try:
        g = Polygon(poly[0], poly[1:])
        g = g if g.is_valid else g.buffer(0)
        rect = g.minimum_rotated_rectangle
    except (ValueError, IndexError):
        return None
    if g.is_empty or rect.is_empty or rect.geom_type != "Polygon":
        return None
    # protáhlost (délka / šířka)^~: (půl obvodu)² / plocha; čtverec 4, obdélník 4 : 1 ≈ 6,25
    elongation = (g.length / 2.0) ** 2 / max(g.area, 1e-6)
    if elongation >= STAIRS_LONG_ELONGATION and g.geom_type == "Polygon":
        # Dlouhé schodiště (i zahnuté): čára po jeho střední ose, ne přímka.
        center = polygon_centerline(g)
        if center is not None and len(center) >= 2 and LineString(center).length >= STAIRS_MIN_LEN_M:
            return center
    c = g.centroid
    ux = uy = None
    best = None
    for rank, lines in enumerate(ref_lines or []):  # skupiny: 0 = schody, 1 = ostatní cesty
        for ln in lines:
            d = ln.distance(g)
            if d <= STAIRS_REF_NEAR_M and (best is None or (rank, d) < best[:2]):
                best = (rank, d, ln)
        if best is not None:
            break
    if best is not None:
        ln = best[2]
        s = ln.project(Point(c.x, c.y))
        a, b = ln.interpolate(max(0.0, s - 1.0)), ln.interpolate(min(ln.length, s + 1.0))
        dx, dy = b.x - a.x, b.y - a.y
        n = (dx * dx + dy * dy) ** 0.5
        if n > 1e-6:
            ux, uy = dx / n, dy / n
    if ux is None:
        pts = list(rect.exterior.coords)[:4]
        e1 = (pts[1][0] - pts[0][0], pts[1][1] - pts[0][1])
        e2 = (pts[2][0] - pts[1][0], pts[2][1] - pts[1][1])
        l1, l2 = (e1[0] ** 2 + e1[1] ** 2) ** 0.5, (e2[0] ** 2 + e2[1] ** 2) ** 0.5
        ex, ey, ln_ = (e1[0], e1[1], l1) if l1 >= l2 else (e2[0], e2[1], l2)
        if ln_ < 1e-6:
            return None
        ux, uy = ex / ln_, ey / ln_
    # průměr schodiště ve směru (ux, uy) středem těžiště
    probe = LineString([(c.x - ux * 100, c.y - uy * 100), (c.x + ux * 100, c.y + uy * 100)]).intersection(g)
    chords = [probe] if probe.geom_type == "LineString" else [x for x in getattr(probe, "geoms", []) if x.geom_type == "LineString"]
    if not chords:
        return None
    chord = max(chords, key=lambda x: x.length)
    if chord.length < STAIRS_MIN_LEN_M - 2 * STAIRS_AXIS_EXTRA_M:
        return None
    (x0, y0), (x1, y1) = chord.coords[0], chord.coords[-1]
    e = STAIRS_AXIS_EXTRA_M
    return [(x0 - ux * e, y0 - uy * e), (x1 + ux * e, y1 + uy * e)]


def load_polygons(
    opl_zip: str | Path, types: tuple[str, ...], cache_suffix: str, *, use_cache: bool = True, keep=None
) -> list[list[list[tuple[float, float]]]]:
    opl_zip = Path(opl_zip)
    cache = opl_zip.with_name(opl_zip.name + cache_suffix)
    if use_cache and cache.is_file() and cache.stat().st_mtime >= opl_zip.stat().st_mtime:
        try:
            raw = json.loads(cache.read_text(encoding="utf-8"))
            return [[[(x, y) for x, y in ring] for ring in poly] for poly in raw]
        except (OSError, ValueError, TypeError):
            pass
    out: list[list[list[tuple[float, float]]]] = []
    for rec in iter_records(opl_zip, set(types)):
        if rec.geom_type != "Polygon" or not rec.coords or rec.level != 0:
            continue
        if keep is not None and not keep(rec):
            continue
        poly = [[(float(c[0]), float(c[1])) for c in ring] for ring in rec.coords if len(ring) >= 4]
        if poly:
            out.append(poly)
    if use_cache:
        try:
            atomic_write_text(
                cache,
                json.dumps([[[list(p) for p in ring] for ring in poly] for poly in out]), encoding="utf-8"
            )
        except OSError:
            pass
    return out


def _clean(geom, *, close_m: float, min_hole_m2: float, simplify_m: float):
    """Zacelí škvíry, odstraní drobné díry a zjednoduší tvar."""
    from shapely.geometry import MultiPolygon, Polygon

    if geom.is_empty:
        return geom
    if close_m > 0:
        geom = geom.buffer(close_m, join_style=2).buffer(-close_m, join_style=2)
    polys = [geom] if geom.geom_type == "Polygon" else [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
    cleaned = []
    for p in polys:
        holes = [r for r in p.interiors if Polygon(r).area >= min_hole_m2]
        cleaned.append(Polygon(p.exterior, holes))
    geom = MultiPolygon(cleaned) if len(cleaned) != 1 else cleaned[0]
    if simplify_m > 0 and not geom.is_empty:
        geom = geom.simplify(simplify_m, preserve_topology=True)
    return geom


def reclassify_sidewalks_as_roads(
    sidewalk_polys: list[list[list[tuple[float, float]]]],
    road_lines: list[list[tuple[float, float]]],
    *,
    min_width_m: float = RECLASS_MIN_WIDTH_M,
    min_road_m: float = RECLASS_MIN_ROAD_M,
    road_only_m: float = RECLASS_ROAD_ONLY_M,
):
    """Chybně zařazené ``ChodnikPlocha`` (ve skutečnosti silnice) → ``(chodníky, silnice)``.

    Polygon se přeřadí mezi silnice, když uvnitř leží OSM silnice: aspoň ``road_only_m`` m délky,
    nebo aspoň ``min_road_m`` m a střední šířka polygonu (2 × plocha / obvod) ≥ ``min_width_m``.
    Chodník, který silnici jen kříží, má uvnitř málo silnice a je úzký, takže se nepřeřadí.
    """
    from shapely import STRtree
    from shapely.geometry import LineString, Polygon

    if not road_lines or not sidewalk_polys:
        return sidewalk_polys, []
    lines = [LineString(c) for c in road_lines if len(c) >= 2]
    if not lines:
        return sidewalk_polys, []
    tree = STRtree(lines)
    keep, moved = [], []
    for poly in sidewalk_polys:
        try:
            g = Polygon(poly[0], poly[1:])
            g = g if g.is_valid else g.buffer(0)
        except (ValueError, IndexError):
            keep.append(poly)
            continue
        if g.is_empty or g.geom_type != "Polygon" or g.length <= 0:
            keep.append(poly)
            continue
        inside = sum(lines[int(k)].intersection(g).length for k in tree.query(g))
        width = 2.0 * g.area / g.length
        if inside >= road_only_m or (inside >= min_road_m and width >= min_width_m):
            moved.append(poly)
        else:
            keep.append(poly)
    return keep, moved


def drop_nature_sidewalks(
    sidewalk_polys: list[list[list[tuple[float, float]]]],
    cover_polys: list[list[list[tuple[float, float]]]],
    lines: list[tuple[list[tuple[float, float]], str, bool]],
):
    """``ChodnikPlocha`` v přírodě (nezpevněná cesta, louka) → ``(chodníky, vyřazené)``.

    ``cover_polys``: přírodní kryt OSM (les, louka, travní porost, křoviny, pole, sad …), ``[obrys, díra, …]``.
    ``lines``: OSM čáry na povrchu ``(souřadnice, povrch, silnice)``, povrch ``paved`` / ``unpaved`` / ``unknown``.
    Plocha se vyřadí, když leží aspoň z ``NATURE_COVER_SHARE`` v přírodním krytu, nevede jí OSM silnice
    (nejvýš ``NATURE_ROAD_MAX_M``), zpevněné čáry mají nejvýš ``NATURE_PAVED_SHARE`` délky a nezpevněných
    je aspoň ``NATURE_UNPAVED_MIN_M`` m a víc než čar bez povrchu. Bez OSM čáry uvnitř plocha zůstává.
    """
    from shapely import STRtree
    from shapely.geometry import LineString, Polygon

    if not sidewalk_polys or not cover_polys or not lines:
        return sidewalk_polys, []

    def _poly(rings):
        try:
            g = Polygon(rings[0], [r for r in rings[1:] if len(r) >= 4])
            return g if g.is_valid else g.buffer(0)
        except (ValueError, IndexError, TypeError):
            return None

    cover = [g for g in (_poly(r) for r in cover_polys) if g is not None and not g.is_empty]
    segs = [(LineString(c), surf, road) for c, surf, road in lines if len(c) >= 2]
    if not cover or not segs:
        return sidewalk_polys, []
    cover_tree = STRtree(cover)
    line_tree = STRtree([s[0] for s in segs])
    keep, dropped = [], []
    for rings in sidewalk_polys:
        g = _poly(rings)
        if g is None or g.is_empty or g.area <= 0:
            keep.append(rings)
            continue
        near = [cover[int(i)] for i in cover_tree.query(g)]
        covered = g.intersection(_union_of(near)).area if near else 0.0
        if covered < NATURE_COVER_SHARE * g.area:
            keep.append(rings)
            continue
        zone = g.buffer(NATURE_LINE_BUFFER_M)
        length = {"paved": 0.0, "unpaved": 0.0, "unknown": 0.0}
        road = 0.0
        for i in line_tree.query(zone):
            line, surf, is_road = segs[int(i)]
            inside = line.intersection(zone).length
            if inside <= 0:
                continue
            length[surf if surf in length else "unknown"] += inside
            if is_road:
                road += inside
        total = sum(length.values())
        if (
            road <= NATURE_ROAD_MAX_M
            and length["unpaved"] >= NATURE_UNPAVED_MIN_M
            and length["unpaved"] >= length["unknown"]
            and length["paved"] <= NATURE_PAVED_SHARE * total
        ):
            dropped.append(rings)
        else:
            keep.append(rings)
    return keep, dropped


def _union_of(geoms):
    from shapely.ops import unary_union

    return unary_union(geoms) if len(geoms) != 1 else geoms[0]


def dtm_union(dtm_polys: list[list[list[tuple[float, float]]]]):
    """Vyčištěné sjednocení ploch chodníků z DTM (shapely) nebo None."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    parts = []
    for poly in dtm_polys:
        try:
            g = Polygon(poly[0], poly[1:])
        except (ValueError, IndexError):
            continue
        g = g if g.is_valid else g.buffer(0)
        if not g.is_empty:
            parts.append(g)
    if not parts:
        return None
    return _clean(unary_union(parts), close_m=CLOSE_M, min_hole_m2=MIN_HOLE_M2, simplify_m=SIMPLIFY_M)


def clip_outside(coords: list[tuple[float, float]], cover, min_len_m: float = OSM_MIN_REMAINDER_M):
    """Části čáry mimo ``cover`` (kratší než ``min_len_m`` se zahodí) jako seznamy souřadnic."""
    from shapely.geometry import LineString

    line = LineString(coords)
    rest = line.difference(zone_index.local_zone(cover, line, 1.0))
    pieces = [rest] if rest.geom_type == "LineString" else [g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"]
    return [[(float(x), float(y)) for x, y in g.coords] for g in pieces if g.length >= min_len_m]


def _drop_band_stubs(pieces, band, width_m: float):
    """Pahýly: kusy kratší než ``1.5 * width_m`` ležící celé v pásu podél koridoru se zahodí."""
    from shapely.geometry import LineString

    out = []
    for piece in pieces:
        if len(piece) >= 2:
            ln = LineString(piece)
            if ln.length < 1.5 * width_m and band.covers(ln):
                continue
        out.append(piece)
    return out


def trim_along_corridor(
    coords: list[tuple[float, float]], corridor, width_m: float, touch_m: float = 0.1, band=None, boundary=None
):
    """Čára mimo ``corridor`` (shapely) bez úseků, které vedou podél jeho hrany v pásu ``width_m / 2`` (kresba čáry
    široká ``width_m`` by tam překrývala plochu): souvislé části uvnitř pásu delší než ``width_m`` se odstraní.

    Konec zbytku, který navazoval na odstraněný úsek při konci čáry dotýkajícím se koridoru (do ``touch_m``), se
    prodlouží rovně k nejbližšímu bodu hrany. Kratší průniky (napojení napříč) se nemění. Seznam souřadnic kusů.

    ``band`` (``corridor.buffer(width_m / 2)``) a ``boundary`` (``corridor.boundary``) lze předat předpočítané,
    když se funkce volá pro mnoho čar nad týmž koridorem.
    """
    import shapely
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points, substring

    if corridor is None or corridor.is_empty or len(coords) < 2 or width_m <= 0:
        return [coords]
    line = LineString(coords)
    if line.length <= 0:
        return [coords]
    if band is None:
        band = corridor.buffer(width_m / 2)
    shapely.prepare(band)  # opakované ``intersects`` nad velkým pásem; opakované volání nic nestojí
    if not band.intersects(line):
        return [coords]
    inside = line.intersection(band)
    parts = [inside] if inside.geom_type == "LineString" else [g for g in getattr(inside, "geoms", []) if g.geom_type == "LineString"]
    parts = [g for g in parts if not g.is_empty]  # čára pás neprotne → prázdný LineString
    spans = sorted(
        (min(line.project(Point(g.coords[0])), line.project(Point(g.coords[-1]))), max(line.project(Point(g.coords[0])), line.project(Point(g.coords[-1]))))
        for g in parts
    )
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1] + 1e-6:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    start_touch = corridor.distance(Point(coords[0])) <= touch_m
    end_touch = corridor.distance(Point(coords[-1])) <= touch_m
    removed = []
    for a, b in merged:
        # konec dotýkající se koridoru se zkracuje, dokud je osa v pásu, i když je úsek kratší než ``width_m``;
        # skoro kolmé napojení (úsek ≤ 1,5 × půlka šířky) se nemění
        at_end = (start_touch and a <= 1e-6) or (end_touch and b >= line.length - 1e-6)
        if b - a > width_m or (at_end and b - a > 0.75 * width_m):
            removed.append((a, b))
    if not removed:
        return _drop_band_stubs([coords], band, width_m)
    if boundary is None:
        boundary = corridor.boundary
    result = []
    pos = 0.0
    for a, b in [*removed, (line.length, line.length)]:
        if a - pos > 1e-6:
            piece = [(float(x), float(y)) for x, y in substring(line, pos, a).coords]
            # konec zbytku po odstraněném úseku u začátku / konce čáry, který se dotýkal koridoru, se napojí na hranu
            if pos > 1e-6 and start_touch and removed[0][0] <= 1e-6 and abs(removed[0][1] - pos) < 1e-6:
                q = nearest_points(boundary, Point(piece[0]))[0]
                piece = [(float(q.x), float(q.y)), *piece]
            if a < line.length - 1e-6 and end_touch and removed[-1][1] >= line.length - 1e-6 and abs(removed[-1][0] - a) < 1e-6:
                q = nearest_points(boundary, Point(piece[-1]))[0]
                piece = [*piece, (float(q.x), float(q.y))]
            result.append(piece)
        pos = b
    return _drop_band_stubs(result, band, width_m)


def unify_sidewalks(
    dtm_polys: list[list[list[tuple[float, float]]]],
    osm_lines: list[list[tuple[float, float]]],
    *,
    osm_width_m: float = OSM_WIDTH_M,
    cover_m: float = OSM_COVER_M,
    min_remainder_m: float = OSM_MIN_REMAINDER_M,
    extra_areas: list | None = None,
    widths: list[float] | None = None,
):
    """Jedna plocha chodníků: DTM (tvar) + zbytky OSM čar (aktuálnost); shapely geometrie nebo None."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    dtm = dtm_union(dtm_polys)
    covered = dtm.buffer(cover_m) if dtm is not None and not dtm.is_empty else None
    near_zone = dtm.buffer(PARALLEL_NEAR_M) if covered is not None else None
    extra = []
    for i, coords in enumerate(osm_lines):
        if len(coords) < 2:
            continue
        width = widths[i] if widths else osm_width_m
        line = LineString(coords)
        rest = line.difference(covered) if covered is not None else line
        pieces = [rest] if rest.geom_type == "LineString" else [g for g in getattr(rest, "geoms", []) if g.geom_type == "LineString"]
        for piece in pieces:
            if piece.length < min_remainder_m:
                continue
            if near_zone is not None and piece.intersection(near_zone).length >= PARALLEL_SHARE * piece.length:
                continue  # souběžná čára vedle plochy z DTM = tentýž chodník, jen posunutý
            # Zbytek leží ≥ cover_m od DTM; kulatý konec široký ``width`` do něj
            # kousek zasáhne, takže se po sjednocení napojí.
            extra.append(piece.buffer(width / 2.0, cap_style=1, join_style=1))
    items = ([dtm] if dtm is not None and not dtm.is_empty else []) + extra + list(extra_areas or [])
    if not items:
        return None
    # Sloučení škvír mezi OSM zbytkem a DTM (≤ 2 × cover_m − šířka) + stejné čištění jako u DTM.
    merged = _clean(unary_union(items), close_m=0.2, min_hole_m2=MIN_HOLE_M2, simplify_m=SIMPLIFY_M)
    polys = [merged] if merged.geom_type == "Polygon" else list(getattr(merged, "geoms", []))
    polys = [p for p in polys if p.geom_type == "Polygon" and p.area >= MIN_AREA_M2]
    if not polys:
        return None
    from shapely.geometry import MultiPolygon

    return polys[0] if len(polys) == 1 else MultiPolygon(polys)


def polygon_rings(geom) -> list[list[list[tuple[float, float]]]]:
    """``[[vnější obrys, díra, …], …]`` z (Multi)Polygonu."""
    if geom is None or geom.is_empty:
        return []
    polys = [geom] if geom.geom_type == "Polygon" else [g for g in geom.geoms if g.geom_type == "Polygon"]
    return [
        [[(float(x), float(y)) for x, y in p.exterior.coords]]
        + [[(float(x), float(y)) for x, y in r.coords] for r in p.interiors]
        for p in polys
    ]
