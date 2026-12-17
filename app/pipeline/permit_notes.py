"""Volitelné poznámky k povolení vstupu do terénu (``output_permits``, Petr 2026-11-18 a 2026-12-17).

Pro pořadatele: komu výřez mapy patří a kdo k akci něco říká. Do ZIPu přibude složka ``povoleni/`` (anglický ZIP
``permits/``) se stránkou HTML a v Česku i se seznamem parcel CSV. Kresba ani mapa se nemění.

Česko (veřejný RÚIAN MapServer ČÚZK, dotazy omezené na výřez):

* obce, městské části, katastrální území, obce s rozšířenou působností (orgán státní správy lesů) a kraj,
  každé s podílem plochy výřezu;
* zvláště chráněná území, zóny a klidová území NP, Natura 2000 a smluvně chráněná území s odkazem do AOPK (pole
  ``odkaz``) a orgánem, na který se obrátit;
* parcely souhrnně podle druhu pozemku a v CSV všechny s odkazem do Nahlížení do KN. **Bez jmen vlastníků**
  (osobní údaje; hromadné čtení Nahlížení do KN ČÚZK nepovoluje) – vlastníka si pořadatel otevře odkazem.

Mimo Česko: chráněná území z OSM (``boundary=protected_area``, ``leisure=nature_reserve``; jen název, druh, správce
a web z tagů) a odkaz na katastr země, kde ho známe. Jména a kontakty osob se nikam nezapisují.

Vše je informativní (data se mění, orgány i pravidla se liší) – stránka to říká hned nahoře.
Stahuje se na pozadí od startu jobu; chyba ani výpadek job nezastaví (složka chybí nebo je neúplná s poznámkou).
"""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import math
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from app.pipeline import zip_texts_en

logger = logging.getLogger(__name__)

OPTION = "output_permits"
WORK_SUBDIR = "permits"
ZIP_DIR = {"cs": "povoleni", "en": "permits"}
PAGE_NAME = {"cs": "povoleni_terenu.html", "en": "land_access.html"}
CSV_NAME = {"cs": "parcely.csv", "en": "parcels.csv"}
# Sestavení mapy na poznámky počká nejvýš tolik (s); pak se ZIP zabalí bez nich.
WAIT_S = 240

RUIAN = "https://ags.cuzk.gov.cz/arcgis/rest/services/RUIAN/MapServer"
KN_PARCEL_URL = "https://nahlizenidokn.cuzk.gov.cz/ZobrazObjekt.aspx?typ=parcela&id={id}"
KN_HOME_URL = "https://nahlizenidokn.cuzk.gov.cz/"
DRUSOP_URL = "https://drusop.aopk.gov.cz/"
HTTP_TIMEOUT_S = 90
PARCEL_PAGE = 1000
PARCEL_MAX_PAGES = 40  # 40 000 parcel; víc = seznam neúplný s poznámkou
# Hranice chráněných území a správních celků stačí zjednodušené (podíl plochy), parcely přesně.
GENERALIZE_M = 2.0
MIN_SHARE = 0.0005  # dotyk hranou (pod 0,05 % výřezu) se nevypisuje
PAGE_TOP_PARCELS = 40

# Správní celky RÚIAN: (vrstva, klíč).
ADMIN_LAYERS = ((17, "kraj"), (14, "orp"), (12, "obec"), (8, "mc"), (7, "ku"))
# Chráněná území RÚIAN: (vrstva, klíč druhu).
PROTECTED_LAYERS = (
    (30, "np"),
    (34, "np_zone"),
    (38, "np_quiet"),
    (40, "chko"),
    (42, "chko_zone"),
    (44, "npr"),
    (48, "npp"),
    (52, "pr"),
    (56, "pp"),
    (60, "evl"),
    (62, "po"),
    (67, "schu"),
)

# Zóny podle ``subtypkod`` (legenda vrstev 34 a 42 MapServeru RÚIAN, ověřeno 2026-12-17).
ZONE_NAMES = {
    12: ("I. zóna", "zone I"),
    13: ("II. zóna", "zone II"),
    14: ("III. zóna", "zone III"),
    15: ("IV. zóna", "zone IV"),
    8: ("zóna přírodní (A)", "natural zone (A)"),
    9: ("zóna přírodě blízká (B)", "near-natural zone (B)"),
    10: ("zóna soustředěné péče (C)", "zone of focused care (C)"),
    11: ("zóna kulturní krajiny (D)", "cultural landscape zone (D)"),
}

# Číselníky RÚIAN (domény vrstvy Parcela, ověřeno 2026-12-17).
LAND_TYPES = {
    2: ("orná půda", "arable land"),
    3: ("chmelnice", "hop field"),
    4: ("vinice", "vineyard"),
    5: ("zahrada", "garden"),
    6: ("ovocný sad", "orchard"),
    7: ("trvalý travní porost", "permanent grassland"),
    8: ("trvalý travní porost", "permanent grassland"),
    10: ("lesní pozemek", "forest land"),
    11: ("vodní plocha", "water area"),
    13: ("zastavěná plocha a nádvoří", "built-up area and courtyard"),
    14: ("ostatní plocha", "other area"),
}
LAND_USES = {
    1: "skleník, pařeniště", 2: "školka", 3: "plantáž dřevin", 4: "les jiný než hospodářský",
    5: "lesní pozemek, na kterém je budova", 6: "rybník", 7: "koryto vodního toku přirozené nebo upravené",
    8: "koryto vodního toku umělé", 9: "vodní nádrž přírodní", 10: "vodní nádrž umělá", 11: "zamokřená plocha",
    12: "společný dvůr", 13: "zbořeniště", 14: "dráha", 15: "dálnice", 16: "silnice", 17: "ostatní komunikace",
    18: "ostatní dopravní plocha", 19: "zeleň", 20: "sportoviště a rekreační plocha", 21: "pohřebiště",
    22: "kulturní a osvětová plocha", 23: "manipulační plocha", 24: "dobývací prostor", 25: "skládka",
    26: "jiná plocha", 27: "neplodná půda", 28: "vodní plocha, na které je budova",
    29: "fotovoltaická elektrárna", 30: "mez, stráň",
}

# Odkaz na katastr země (jen ověřené veřejné stránky; jinde obecná věta).
FOREIGN_CADASTRE = {
    "SK": "https://zbgis.skgeodesy.sk/",
    "AT": "https://www.bev.gv.at/",
    "PL": "https://www.geoportal.gov.pl/",
    "NL": "https://www.kadaster.nl/",
    "FR": "https://www.cadastre.gouv.fr/",
    "CH": "https://www.cadastre.ch/",
    "LI": "https://www.cadastre.ch/",
    "ES": "https://www.sedecatastro.gob.es/",
    "GB": "https://www.gov.uk/search-property-information-land-registry",
    "FI": "https://www.maanmittauslaitos.fi/",
    "SI": "https://ipi.eprostor.gov.si/",
    "LU": "https://www.geoportail.lu/",
}

T = {
    "cs": {
        "title": "Poznámky k povolení vstupu do terénu",
        "warn": (
            "Informativní přehled z veřejných dat ke dni vytvoření mapy. Neříká, co je dovoleno – data i pravidla se "
            "mění a příslušnost úřadů může být jiná. Vše ověřte u vlastníků a úřadů včas před akcí."
        ),
        "area": "Výřez mapy: {km2} km²",
        "admin": "Obce a správní celky",
        "protected": "Chráněná území",
        "protected_none": "Do výřezu nezasahuje žádné chráněné území vedené v RÚIAN.",
        "parcels": "Pozemky podle druhu",
        "parcels_top": "Největší parcely ve výřezu",
        "parcels_note": (
            "Vlastníka parcely zobrazíte odkazem do Nahlížení do katastru nemovitostí (list vlastnictví). Jména "
            "vlastníků sem záměrně nepíšeme: jsou to osobní údaje a hromadné čtení katastru ČÚZK nepovoluje. "
            "Všech {n} parcel je v souboru {csv} (otevřete v Excelu nebo LibreOffice)."
        ),
        "parcels_truncated": "Seznam parcel je neúplný (výřez má víc než {n} parcel).",
        "who": "Koho žádat",
        "col_type": "Druh",
        "col_name": "Název",
        "col_area": "Plocha ve výřezu",
        "col_share": "Podíl výřezu",
        "col_contact": "Na koho se obrátit",
        "col_count": "Parcel",
        "col_parcel": "Parcela",
        "col_ku": "Katastrální území",
        "col_landtype": "Druh pozemku",
        "col_link": "Katastr",
        "link": "otevřít",
        "detail": "podrobnosti",
        "failed": "Část údajů se nepodařilo stáhnout ({what}); přehled je neúplný.",
        "source": "Zdroj: RÚIAN © ČÚZK (CC BY 4.0), údaje o chráněných územích AOPK ČR v RÚIAN.",
        "admin_kinds": {
            "kraj": "Kraj",
            "orp": "Obec s rozšířenou působností",
            "obec": "Obec",
            "mc": "Městská část / obvod",
            "ku": "Katastrální území",
        },
        "kinds": {
            "np": "Národní park",
            "np_zone": "Zóna národního parku",
            "np_quiet": "Klidové území NP",
            "chko": "CHKO",
            "chko_zone": "Zóna CHKO",
            "npr": "Národní přírodní rezervace",
            "npp": "Národní přírodní památka",
            "pr": "Přírodní rezervace",
            "pp": "Přírodní památka",
            "evl": "Natura 2000 – evropsky významná lokalita",
            "po": "Natura 2000 – ptačí oblast",
            "schu": "Smluvně chráněné území",
        },
        "contact_np": "Správa národního parku",
        "contact_aopk": "AOPK ČR (regionální pracoviště)",
        "contact_kraj": "krajský úřad ({kraj})",
        "contact_praha": "Magistrát hl. m. Prahy",
        "contact_natura": "orgán ochrany přírody – stanovisko, zda akce může lokalitu ovlivnit",
        "contact_np_quiet": "Správa národního parku – vstup mimo vyznačené cesty bývá zakázaný",
        "who_items": [
            (
                "Vlastníci pozemků",
                "Souhlas potřebujete na pozemcích, kudy vedou tratě, i na shromaždišti, startu a cíli. Vlastníka "
                "zjistíte odkazem u parcely. Lesy ve vlastnictví státu obvykle spravují Lesy České republiky, s. p., "
                "nebo Vojenské lesy a statky ČR, obecní lesy obec.",
            ),
            (
                "Orgán státní správy lesů",
                "Organizovanou sportovní akci v lese je podle lesního zákona (č. 289/1995 Sb., § 20) třeba oznámit "
                "orgánu státní správy lesů aspoň 30 dní předem a doložit souhlas vlastníka lesa. Bývá to obecní "
                "úřad obce s rozšířenou působností: {orp}. Aktuální znění zákona ověřte.",
            ),
            (
                "Ochrana přírody",
                "Ve chráněných územích platí bližší ochranné podmínky; souhlas nebo stanovisko vydává orgán uvedený "
                "v tabulce výše. Podrobnosti o každém území jsou v Ústředním seznamu ochrany přírody (odkaz u území).",
            ),
            (
                "Obec",
                "Akci v obci, zábor veřejného prostranství nebo parkování projednejte s obecním úřadem "
                "(úřadem městské části): {obce}.",
            ),
            (
                "Myslivci",
                "Doporučujeme včas informovat uživatele honitby; jeho kontakt zná obec nebo vlastník lesa.",
            ),
        ],
    },
    "en": {
        "title": "Notes on land access permits",
        "warn": (
            "Informative overview from public data as of the map's creation. It does not say what is allowed – data and "
            "rules change and the competent offices may differ. Check everything with the landowners and authorities "
            "well before the event."
        ),
        "area": "Map area: {km2} km²",
        "admin": "Municipalities and administrative units",
        "protected": "Protected areas",
        "protected_none": "No protected area recorded in the source reaches into the map area.",
        "parcels": "Land by type",
        "parcels_top": "Largest parcels in the map area",
        "parcels_note": (
            "Open the owner of a parcel with the link to the Czech cadastre (Nahlížení do KN). Owner names are left out "
            "on purpose: they are personal data and bulk reading of the cadastre is not allowed. All {n} parcels are in "
            "{csv} (open in Excel or LibreOffice)."
        ),
        "parcels_truncated": "The parcel list is incomplete (more than {n} parcels in the area).",
        "who": "Whom to ask",
        "col_type": "Type",
        "col_name": "Name",
        "col_area": "Area in map",
        "col_share": "Share of map",
        "col_contact": "Whom to contact",
        "col_count": "Parcels",
        "col_parcel": "Parcel",
        "col_ku": "Cadastral area",
        "col_landtype": "Land type",
        "col_link": "Cadastre",
        "link": "open",
        "detail": "details",
        "failed": "Some data could not be downloaded ({what}); the overview is incomplete.",
        "source": "Source: RÚIAN © ČÚZK (CC BY 4.0), protected area data of AOPK ČR in RÚIAN.",
        "source_osm": "Source: protected areas © OpenStreetMap contributors (ODbL).",
        "admin_kinds": {
            "kraj": "Region",
            "orp": "Municipality with extended powers",
            "obec": "Municipality",
            "mc": "City district",
            "ku": "Cadastral area",
        },
        "kinds": {
            "np": "National park",
            "np_zone": "National park zone",
            "np_quiet": "National park quiet area",
            "chko": "Protected landscape area (CHKO)",
            "chko_zone": "CHKO zone",
            "npr": "National nature reserve",
            "npp": "National nature monument",
            "pr": "Nature reserve",
            "pp": "Nature monument",
            "evl": "Natura 2000 – site of community importance",
            "po": "Natura 2000 – special protection area",
            "schu": "Contractually protected area",
        },
        "contact_np": "National park administration",
        "contact_aopk": "AOPK ČR (Nature Conservation Agency, regional office)",
        "contact_kraj": "regional authority ({kraj})",
        "contact_praha": "Prague City Hall",
        "contact_natura": "nature conservation authority – opinion on whether the event may affect the site",
        "contact_np_quiet": "National park administration – entry off marked paths is usually forbidden",
        "who_items": [
            (
                "Landowners",
                "You need consent for land used by courses, the assembly area, start and finish. Open the owner with "
                "the parcel link. State forests are usually managed by Lesy České republiky, s. p., or Vojenské lesy "
                "a statky ČR, municipal forests by the municipality.",
            ),
            (
                "Forest authority",
                "An organised sports event in a forest must be notified to the forest authority at least 30 days in "
                "advance with the forest owner's consent (Forest Act No. 289/1995 Coll., section 20). Usually the "
                "office of the municipality with extended powers: {orp}. Check the current wording of the act.",
            ),
            (
                "Nature conservation",
                "Protected areas have their own rules; consent or an opinion is issued by the authority in the table "
                "above. Details of each area are in the Central List of Nature Conservation (link at the area).",
            ),
            (
                "Municipality",
                "Discuss an event in the village, use of public space or parking with the municipal (district) office: "
                "{obce}.",
            ),
            (
                "Hunters",
                "We recommend informing the hunting ground user in time; the municipality or the forest owner knows "
                "the contact.",
            ),
        ],
        # Mimo Česko.
        "foreign_who": [
            (
                "Landowners",
                "You need the landowners' consent for land used by courses, the assembly area, start and finish. "
                "Ownership is recorded in the national land register or cadastre{cadastre}.",
            ),
            (
                "Nature conservation",
                "Protected areas listed above may need a permit or an opinion of their administration; the rules "
                "depend on the country and the area.",
            ),
            (
                "Forest and local authorities",
                "Many countries regulate organised events in forests (notice to the forest authority or the forest "
                "owner) and in public spaces (municipality). Check the national rules and your orienteering "
                "federation's guidance.",
            ),
        ],
        "osm_protected_note": (
            "Protected areas from OpenStreetMap (name, type and operator as tagged; list may be incomplete, no area "
            "share)."
        ),
        "col_operator": "Operator",
        "col_web": "Website",
        "cadastre_link": " – {url}",
    },
}
# Česká stránka mimo Česko (Omapic česky) – krátké texty, zbytek anglicky by mátl; vlastní překlad.
T["cs"].update(
    {
        "source_osm": "Zdroj: chráněná území © přispěvatelé OpenStreetMap (ODbL).",
        "foreign_who": [
            (
                "Vlastníci pozemků",
                "Souhlas vlastníků potřebujete na pozemcích, kudy vedou tratě, i na shromaždišti, startu a cíli. "
                "Vlastnictví vede katastr nebo pozemková kniha země{cadastre}.",
            ),
            (
                "Ochrana přírody",
                "Chráněná území výše mohou vyžadovat povolení nebo stanovisko své správy; pravidla se liší podle "
                "země i území.",
            ),
            (
                "Lesy a obce",
                "Řada zemí upravuje organizované akce v lese (oznámení lesnímu úřadu nebo vlastníkovi lesa) "
                "i na veřejných prostranstvích (obec). Ověřte národní pravidla a pokyny svazu orientačního běhu.",
            ),
        ],
        "osm_protected_note": (
            "Chráněná území z OpenStreetMap (název, druh a správce podle tagů; seznam nemusí být úplný, bez podílu "
            "plochy)."
        ),
        "col_operator": "Správce",
        "col_web": "Web",
        "cadastre_link": " – {url}",
    }
)


def wanted(options: dict | None) -> bool:
    return bool((options or {}).get(OPTION))


# --- stahování ---------------------------------------------------------------------------------------------------


def _get_json(url: str, params: dict) -> dict:
    from app.pipeline.fetch_zabaged import USER_AGENT

    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(str(data["error"].get("message") or data["error"]))
    return data


def _ruian_query(layer: int, bounds, *, generalize: bool, out_fields: str = "*", offset: int = 0, count: int = 0):
    xmin, ymin, xmax, ymax = bounds
    params = {
        "geometry": f"{xmin},{ymin},{xmax},{ymax}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "5514",
        "outSR": "5514",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": out_fields,
        "returnGeometry": "true",
        "f": "geojson",
    }
    if generalize:
        params["maxAllowableOffset"] = str(GENERALIZE_M)
    if count:
        params["resultOffset"] = str(offset)
        params["resultRecordCount"] = str(count)
    return _get_json(f"{RUIAN}/{layer}/query", params)


def _clip_area(geom_json: dict | None, box) -> float:
    from shapely.geometry import shape

    if not geom_json:
        return 0.0
    try:
        g = shape(geom_json)
        if not g.is_valid:
            g = g.buffer(0)
        return float(g.intersection(box).area)
    except Exception:  # vadná geometrie zdroje – nevypisovat podíl
        return 0.0


@dataclass
class Report:
    country: str
    lang: str
    area_m2: float
    admin: list[dict] = field(default_factory=list)
    protected: list[dict] = field(default_factory=list)
    parcels: list[dict] = field(default_factory=list)
    parcels_truncated: bool = False
    osm_protected: list[dict] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def collect_cz(bounds_5514, lang: str, log=None) -> Report:
    """Údaje pro Česko z RÚIAN (výřez v S-JTSK)."""
    from shapely.geometry import box as shp_box

    box = shp_box(*bounds_5514)
    rep = Report(country="CZ", lang=lang, area_m2=float(box.area))
    for layer, key in ADMIN_LAYERS:
        try:
            for f in _ruian_query(layer, bounds_5514, generalize=True, out_fields="kod,nazev").get("features") or []:
                a = _clip_area(f.get("geometry"), box)
                if a / rep.area_m2 < MIN_SHARE:
                    continue
                p = f.get("properties") or {}
                rep.admin.append({"kind": key, "code": p.get("kod"), "name": p.get("nazev") or "", "area": a})
        except Exception as exc:
            rep.failed.append(T[lang]["admin_kinds"][key])
            logger.warning("permit_notes RÚIAN %s: %s", layer, exc)
    for layer, key in PROTECTED_LAYERS:
        try:
            feats = (
                _ruian_query(layer, bounds_5514, generalize=True, out_fields="kod,nazev,odkaz,subtypkod").get("features")
                or []
            )
        except Exception as exc:
            rep.failed.append(T[lang]["kinds"][key])
            logger.warning("permit_notes RÚIAN %s: %s", layer, exc)
            continue
        for f in feats:
            a = _clip_area(f.get("geometry"), box)
            if a / rep.area_m2 < MIN_SHARE:
                continue
            p = f.get("properties") or {}
            link = str(p.get("odkaz") or "")
            name = p.get("nazev") or ""
            zone = ZONE_NAMES.get(p.get("subtypkod")) if key in ("np_zone", "chko_zone") else None
            if zone:
                name = f"{name} – {zone[0 if lang == 'cs' else 1]}"
            rep.protected.append(
                {
                    "kind": key,
                    "code": p.get("kod"),
                    "name": name,
                    "area": a,
                    "link": link if link.startswith("https://") else "",
                }
            )
    try:
        _collect_parcels(rep, bounds_5514, box)
    except Exception as exc:
        rep.failed.append("parcely" if lang == "cs" else "parcels")
        logger.warning("permit_notes parcely: %s", exc)
    if log:
        log(
            f"Poznámky k povolení: {len(rep.admin)} správních celků, {len(rep.protected)} chráněných území, "
            f"{len(rep.parcels)} parcel"
        )
        if rep.failed:
            log(f"Poznámky k povolení: nestaženo {', '.join(rep.failed)}")
    return rep


def _collect_parcels(rep: Report, bounds_5514, box) -> None:
    fields = "id,cisloparcely,druhcislovanikod,druhpozemkukod,zpusobyvyuzitipozemku,katastralniuzemi,vymeraparcely"
    for page in range(PARCEL_MAX_PAGES):
        data = _ruian_query(
            5, bounds_5514, generalize=False, out_fields=fields, offset=page * PARCEL_PAGE, count=PARCEL_PAGE
        )
        batch = data.get("features") or []
        for f in batch:
            a = _clip_area(f.get("geometry"), box)
            if a < 1.0:
                continue
            p = f.get("properties") or {}
            rep.parcels.append(
                {
                    "id": p.get("id"),
                    "number": str(p.get("cisloparcely") or ""),
                    "building": p.get("druhcislovanikod") == 1,
                    "land_type": p.get("druhpozemkukod"),
                    "land_use": p.get("zpusobyvyuzitipozemku"),
                    "ku": p.get("katastralniuzemi"),
                    "total_m2": p.get("vymeraparcely"),
                    "area": a,
                }
            )
        if not batch or not data.get("exceededTransferLimit"):
            return
    rep.parcels_truncated = True


OVERPASS_QL = (
    "[out:json][timeout:60];"
    "(nwr[boundary=protected_area]({s},{w},{n},{e});nwr[leisure=nature_reserve]({s},{w},{n},{e}););out tags;"
    "is_in({lat},{lon})->.a;"
    "(area.a[boundary=protected_area];area.a[leisure=nature_reserve];);out tags;"
)


def collect_foreign(bbox_wgs84, country: str, lang: str, log=None) -> Report:
    """Mimo Česko: chráněná území z OSM (jen tagy) a odkaz na katastr země."""
    from app.pipeline.osm_paths import overpass_mirrors
    from app.pipeline.fetch_zabaged import USER_AGENT

    w, s, e, n = bbox_wgs84
    lat = (s + n) / 2
    area = abs(e - w) * 111_320 * math.cos(math.radians(lat)) * abs(n - s) * 110_574
    rep = Report(country=country, lang=lang, area_m2=area)
    ql = OVERPASS_QL.format(s=s, w=w, n=n, e=e, lat=lat, lon=(w + e) / 2)
    body = urllib.parse.urlencode({"data": ql}).encode("utf-8")
    elements = None
    for url in overpass_mirrors():
        try:
            req = urllib.request.Request(
                url, data=body, method="POST",
                headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                elements = json.loads(resp.read().decode("utf-8")).get("elements") or []
            break
        except Exception as exc:
            logger.warning("permit_notes Overpass %s: %s", url, exc)
    if elements is None:
        rep.failed.append("OpenStreetMap")
    else:
        seen: set[tuple[str, str]] = set()
        for el in elements:
            tags = el.get("tags") or {}
            name = tags.get(f"name:{lang}") or tags.get("name") or ""
            kind = (
                tags.get("protection_title") or tags.get("designation") or tags.get("leisure")
                or tags.get("boundary") or ""
            )
            if not name or (name, kind) in seen:
                continue
            seen.add((name, kind))
            web = tags.get("website") or tags.get("contact:website") or ""
            rep.osm_protected.append(
                {
                    "name": name,
                    "type": kind,
                    "operator": tags.get("operator") or "",
                    "web": web if web.startswith(("https://", "http://")) else "",
                }
            )
        rep.osm_protected.sort(key=lambda r: r["name"].lower())
    if log:
        log(f"Poznámky k povolení: {len(rep.osm_protected)} chráněných území z OSM")
        if rep.failed:
            log(f"Poznámky k povolení: nestaženo {', '.join(rep.failed)}")
    return rep


# --- výstup ------------------------------------------------------------------------------------------------------


def _fmt_area(m2: float, lang: str) -> str:
    if m2 >= 10_000:
        s = f"{m2 / 10_000:.1f} ha" if m2 < 1_000_000 else f"{m2 / 1_000_000:.2f} km²"
    else:
        s = f"{m2:.0f} m²"
    return s.replace(".", ",") if lang == "cs" else s


def _fmt_share(share: float, lang: str) -> str:
    s = f"{share * 100:.1f} %" if share >= 0.001 else "< 0.1 %"
    return s.replace(".", ",") if lang == "cs" else s


def parcel_label(p: dict) -> str:
    return ("st. " if p.get("building") else "") + (p.get("number") or "")


def land_type_name(code, lang: str) -> str:
    names = LAND_TYPES.get(code)
    return names[0 if lang == "cs" else 1] if names else ""


def _protected_contact(item: dict, rep: Report) -> str:
    t = T[rep.lang]
    kind = item["kind"]
    kinds_present = {p["kind"] for p in rep.protected}
    in_np = "np" in kinds_present
    in_chko = "chko" in kinds_present
    praha = any(a["kind"] == "obec" and a["code"] == 554782 for a in rep.admin)
    kraje = [a["name"] for a in rep.admin if a["kind"] == "kraj"]
    kraj_office = t["contact_praha"] if praha else t["contact_kraj"].format(kraj=", ".join(kraje) or "?")
    if kind == "np_quiet":
        return t["contact_np_quiet"]
    if kind in ("np", "np_zone"):
        return t["contact_np"]
    if kind in ("chko", "chko_zone", "npr", "npp"):
        return t["contact_np"] if (in_np and kind in ("npr", "npp")) else t["contact_aopk"]
    if kind in ("pr", "pp", "schu"):
        if in_np:
            return t["contact_np"]
        return t["contact_aopk"] if in_chko else kraj_office
    if kind in ("evl", "po"):
        office = t["contact_np"] if in_np else (t["contact_aopk"] if in_chko else kraj_office)
        return f"{office}; {t['contact_natura']}"
    return ""


def _table(head: list[str], rows: list[list[str]]) -> str:
    out = ["<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"]
    for row in rows:
        out.append("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>")
    out.append("</tbody></table>")
    return "\n".join(out)


def _a(url: str, text: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(text)}</a>'


STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#222;"
    "line-height:1.45}h1{font-size:1.5rem}h2{font-size:1.15rem;margin-top:1.8rem}"
    ".warn{background:#fff4d6;border-left:4px solid #e0a100;padding:.6rem .9rem}"
    "table{border-collapse:collapse;width:100%;font-size:.92rem}th,td{border-bottom:1px solid #ddd;"
    "padding:.3rem .45rem;text-align:left;vertical-align:top}td.n{text-align:right;white-space:nowrap}"
    ".muted{color:#666;font-size:.85rem}@media print{a{color:#000}}"
)


def render_html(rep: Report, *, map_name: str = "", created: str = "") -> str:
    t = T[rep.lang]
    lang = rep.lang
    esc = html.escape
    parts = [
        f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">',
        f"<title>{esc(t['title'])}</title><style>{STYLE}</style></head><body>",
        f"<h1>{esc(t['title'])}</h1>",
    ]
    km2 = f"{rep.area_m2 / 1e6:.2f}"
    if lang == "cs":
        km2 = km2.replace(".", ",")
    sub = " · ".join(x for x in (map_name, created, t["area"].format(km2=km2)) if x)
    parts.append(f'<p class="muted">{esc(sub)}</p>')
    parts.append(f'<p class="warn">{esc(t["warn"])}</p>')
    if rep.failed:
        parts.append(f'<p class="warn">{esc(t["failed"].format(what=", ".join(rep.failed)))}</p>')

    share = lambda a: _fmt_share(a / rep.area_m2, lang) if rep.area_m2 else ""  # noqa: E731

    if rep.country == "CZ":
        # Chráněná území.
        parts.append(f"<h2>{esc(t['protected'])}</h2>")
        if rep.protected:
            order = {k: i for i, (_l, k) in enumerate(PROTECTED_LAYERS)}
            rows = []
            for p in sorted(rep.protected, key=lambda r: (order[r["kind"]], -r["area"])):
                name = esc(p["name"]) + (" (" + _a(p["link"], t["detail"]) + ")" if p["link"] else "")
                rows.append(
                    [esc(t["kinds"][p["kind"]]), name, f'<span class="n">{_fmt_area(p["area"], lang)}</span>',
                     share(p["area"]), esc(_protected_contact(p, rep))]
                )
            parts.append(_table([t["col_type"], t["col_name"], t["col_area"], t["col_share"], t["col_contact"]], rows))
        else:
            parts.append(f"<p>{esc(t['protected_none'])}</p>")
        # Správní celky.
        parts.append(f"<h2>{esc(t['admin'])}</h2>")
        order = {k: i for i, (_l, k) in enumerate(ADMIN_LAYERS)}
        rows = [
            [esc(t["admin_kinds"][a["kind"]]), esc(a["name"]), _fmt_area(a["area"], lang), share(a["area"])]
            for a in sorted(rep.admin, key=lambda r: (order[r["kind"]], -r["area"]))
        ]
        parts.append(_table([t["col_type"], t["col_name"], t["col_area"], t["col_share"]], rows))
        # Pozemky.
        parts.append(f"<h2>{esc(t['parcels'])}</h2>")
        by_type: dict[str, list[float]] = {}
        for p in rep.parcels:
            key = land_type_name(p["land_type"], lang) or "?"
            acc = by_type.setdefault(key, [0, 0.0])
            acc[0] += 1
            acc[1] += p["area"]
        rows = [
            [esc(k), str(v[0]), _fmt_area(v[1], lang), share(v[1])]
            for k, v in sorted(by_type.items(), key=lambda kv: -kv[1][1])
        ]
        parts.append(_table([t["col_landtype"], t["col_count"], t["col_area"], t["col_share"]], rows))
        if rep.parcels_truncated:
            parts.append(f'<p class="warn">{esc(t["parcels_truncated"].format(n=len(rep.parcels)))}</p>')
        parts.append(f"<h3>{esc(t['parcels_top'])}</h3>")
        parts.append(f"<p>{esc(t['parcels_note'].format(n=len(rep.parcels), csv=CSV_NAME[lang]))}</p>")
        ku_names = {a["code"]: a["name"] for a in rep.admin if a["kind"] == "ku"}
        rows = []
        for p in sorted(rep.parcels, key=lambda r: -r["area"])[:PAGE_TOP_PARCELS]:
            rows.append(
                [esc(parcel_label(p)), esc(ku_names.get(p["ku"], str(p["ku"] or ""))),
                 esc(land_type_name(p["land_type"], lang)), _fmt_area(p["area"], lang), share(p["area"]),
                 _a(KN_PARCEL_URL.format(id=p["id"]), t["link"]) if p.get("id") else ""]
            )
        parts.append(
            _table([t["col_parcel"], t["col_ku"], t["col_landtype"], t["col_area"], t["col_share"], t["col_link"]], rows)
        )
        # Koho žádat.
        orp = ", ".join(a["name"] for a in rep.admin if a["kind"] == "orp") or "?"
        if any(a["kind"] == "obec" and a["code"] == 554782 for a in rep.admin):
            orp = t["contact_praha"]
        obce = ", ".join(
            a["name"] for a in sorted(rep.admin, key=lambda r: -r["area"]) if a["kind"] in ("obec", "mc")
        ) or "?"
        parts.append(f"<h2>{esc(t['who'])}</h2><ol>")
        for head, text in t["who_items"]:
            parts.append(f"<li><b>{esc(head)}.</b> {esc(text.format(orp=orp, obce=obce))}</li>")
        parts.append("</ol>")
        parts.append(
            f'<p class="muted">{esc(t["source"])} {_a(KN_HOME_URL, "Nahlížení do KN")} · '
            f'{_a(DRUSOP_URL, "AOPK ČR – ÚSOP")}</p>'
        )
    else:
        parts.append(f"<h2>{esc(t['protected'])}</h2>")
        parts.append(f"<p>{esc(t['osm_protected_note'])}</p>")
        if rep.osm_protected:
            rows = [
                [esc(p["name"]), esc(p["type"]), esc(p["operator"]), _a(p["web"], p["web"]) if p["web"] else ""]
                for p in rep.osm_protected
            ]
            parts.append(_table([t["col_name"], t["col_type"], t["col_operator"], t["col_web"]], rows))
        else:
            parts.append(f"<p>{esc(t['protected_none'])}</p>")
        cad = FOREIGN_CADASTRE.get(rep.country.split("-")[0])
        cad_text = t["cadastre_link"].format(url=cad) if cad else ""
        parts.append(f"<h2>{esc(t['who'])}</h2><ol>")
        for head, text in t["foreign_who"]:
            body = esc(text.format(cadastre="§CAD§"))
            body = body.replace("§CAD§", (" – " + _a(cad, cad)) if cad_text else "")
            parts.append(f"<li><b>{esc(head)}.</b> {body}</li>")
        parts.append("</ol>")
        parts.append(f'<p class="muted">{esc(t["source_osm"])}</p>')
    parts.append("</body></html>")
    return "\n".join(parts) + "\n"


def render_csv(rep: Report) -> str:
    """Všechny parcely ve výřezu (UTF-8 s BOM a středníkem, aby je Excel otevřel česky správně)."""
    t = T[rep.lang]
    ku_names = {a["code"]: a["name"] for a in rep.admin if a["kind"] == "ku"}
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    if rep.lang == "cs":
        head = ["katastralni_uzemi", "kod_ku", "parcela", "druh_pozemku", "zpusob_vyuziti", "vymera_m2",
                "plocha_ve_vyrezu_m2", "podil_vyrezu_pct", "odkaz_katastr"]
    else:
        head = ["cadastral_area", "ku_code", "parcel", "land_type", "land_use_cz", "parcel_area_m2",
                "area_in_map_m2", "share_of_map_pct", "cadastre_link"]
    w.writerow(head)
    for p in sorted(rep.parcels, key=lambda r: -r["area"]):
        pct = p["area"] / rep.area_m2 * 100 if rep.area_m2 else 0.0
        pct_s = f"{pct:.2f}".replace(".", ",") if rep.lang == "cs" else f"{pct:.2f}"
        w.writerow(
            [
                ku_names.get(p["ku"], ""),
                p["ku"] or "",
                parcel_label(p),
                land_type_name(p["land_type"], rep.lang),
                LAND_USES.get(p["land_use"], ""),
                p["total_m2"] if p["total_m2"] is not None else "",
                round(p["area"]),
                pct_s,
                KN_PARCEL_URL.format(id=p["id"]) if p.get("id") else "",
            ]
        )
    del t
    return "\ufeff" + buf.getvalue()


def write_files(rep: Report, dest_dir: Path, *, map_name: str = "", created: str = "") -> list[Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = []
    page = dest_dir / PAGE_NAME[rep.lang]
    page.write_text(render_html(rep, map_name=map_name, created=created), encoding="utf-8")
    out.append(page)
    if rep.country == "CZ" and rep.parcels:
        csv_path = dest_dir / CSV_NAME[rep.lang]
        csv_path.write_text(render_csv(rep), encoding="utf-8", newline="")
        out.append(csv_path)
    return out


# --- běh v jobu --------------------------------------------------------------------------------------------------


class PermitNotesJob:
    """Vlákno na pozadí od startu jobu; ``wait`` vrátí složku se soubory (nebo None)."""

    def __init__(self, work_dir: Path, bbox_wgs84, options: dict, *, log=None):
        self.dest = Path(work_dir) / WORK_SUBDIR
        self.result: Path | None = None
        self._bbox = tuple(bbox_wgs84)
        self._options = dict(options or {})
        self._log = log
        self._thread = threading.Thread(target=self._run, name="permit-notes", daemon=True)

    def start(self) -> "PermitNotesJob":
        self._thread.start()
        return self

    def _run(self) -> None:
        try:
            from app.pipeline.country_profile import job_country_code, uses_cz_sources
            from app.pipeline.fetch_openzu import crop_bounds_5514

            lang = zip_texts_en.zip_lang(self._options)
            if uses_cz_sources(self._options):
                rep = collect_cz(crop_bounds_5514(*self._bbox, buffer_m=0.0), lang, log=self._log)
            else:
                rep = collect_foreign(self._bbox, job_country_code(self._options), lang, log=self._log)
            write_files(rep, self.dest, map_name=str(self._options.get("job_name") or ""))
            self.result = self.dest
        except Exception as exc:  # poznámky nesmí shodit job
            logger.exception("permit_notes")
            if self._log:
                self._log(f"Poznámky k povolení: přeskočeno ({exc})")

    def wait(self, timeout: float = WAIT_S) -> Path | None:
        self._thread.join(timeout)
        if self._thread.is_alive():
            if self._log:
                self._log("Poznámky k povolení: nestihly se připravit, ZIP je bez nich.")
            return None
        return self.result


def start(work_dir: Path, bbox_wgs84, options: dict, *, log=None) -> PermitNotesJob | None:
    if not wanted(options) or not bbox_wgs84:
        return None
    return PermitNotesJob(work_dir, bbox_wgs84, options, log=log).start()


def zip_entries(src_dir: Path | None, lang: str) -> list[tuple[Path, str]]:
    """(soubor, cesta v ZIPu) – stránka a CSV pod složkou podle jazyka."""
    if src_dir is None or not Path(src_dir).is_dir():
        return []
    folder = ZIP_DIR["cs" if lang == "cs" else "en"]
    return [(p, f"{folder}/{p.name}") for p in sorted(Path(src_dir).iterdir()) if p.is_file()]
