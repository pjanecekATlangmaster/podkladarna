"""Družicový snímek Sentinel-2 jako podklad pro mapaře (šablona v .omap a soubor v ZIPu).

Petr 2026-11-05: „oko mapaře může vidět co my ne“ – bezoblačné snímky výřezu v pravých
barvách s datem snímku v názvu souboru, mezi ostatními referenčními podklady. Do kresby
nevstupuje (Sentinel-2 má 10 m/px, viz zamítnutý návrh pasek S1).

Zdroj: Sentinel-2 L2A jako Cloud Optimized GeoTIFF na AWS (Element84 earth-search STAC,
bez registrace, licence Copernicus – volné užití s uvedením zdroje). Čte se jen okno
výřezu přes ``/vsicurl/`` (GDAL), ne celé dlaždice 110 × 110 km.

Výběr snímků (Petr 2026-11-05: „poslední půl rok po 3 měsících“, bez NIR): v každém
z ``SLOT_COUNT`` období po ``SLOT_DAYS`` dnech od dneška zpět nejnovější snímek s jasným
výřezem podle masky SCL (mraky, stíny, sníh do ``MAX_BAD_SHARE``) – tedy nejnovější,
zhruba před 3 a před 6 měsíci. Období bez jasného snímku se vynechá.

Petr 2026-12-04 (co nejčerstvější snímek, řádově týdny): dlaždice a přelety téhož dne se
skládají do mozaiky (výřez na hraně záběru jinak padal na „bez dat“ a bral se snímek
o měsíc starší) a je-li v nejnovějším období novější snímek bez mraků, jen se sněhem,
přibalí se navíc (v zimě na horách bývá jediný čerstvý).

Petr 2026-12-13 (ostrá A, Francie a Polsko): S3 občas utne odpověď uprostřed dlaždice
COG („TIFFFillTile: Read error … got X bytes, expected Y“); ``GDAL_HTTP_MAX_RETRY`` to
neopakuje (HTTP status je 200/206). Čtení snímku se proto opakuje celé (``RENDER_ATTEMPTS``)
a když snímek nejde přečíst ani tak, vezme se další jasný kandidát téhož období; už
stažené snímky zůstávají. Výpadek jednoho snímku je jen informace v logu, ne chyba jobu.
"""

from __future__ import annotations

import json
import tempfile
import time
import urllib.request
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path

from app.pipeline.crs_5514 import CRS_LABEL, CRS_PROJ4, IS_KROVAK
from app.pipeline.fetch_openzu import USER_AGENT

STAC_SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"
STAC_COLLECTION = "sentinel-2-l2a"
# Období výběru: nejnovější jasný snímek v každém z SLOT_COUNT úseků po SLOT_DAYS dnech zpět.
SLOT_DAYS = 90
SLOT_COUNT = 3
SEARCH_DAYS = SLOT_DAYS
# Předfiltr podle oblačnosti celé dlaždice (%); přesně rozhoduje maska SCL ve výřezu.
TILE_CLOUD_MAX = 60
SEARCH_LIMIT = 100
# Kolik kandidátů v jednom období nejvýš ověřit maskou SCL (každý = jedno malé čtení COG).
MAX_SCL_CHECKS = 8
# SCL: 0 bez dat, 1 saturace, 3 stín mraku, 8 a 9 mraky, 10 cirrus, 11 sníh.
SCL_BAD = frozenset({0, 1, 3, 8, 9, 10, 11})
SCL_SNOW = 11
MAX_BAD_SHARE = 0.02
# Výstupní krok: nativně 10 m, 5 m s kubickým převzorkováním je v Mapperu příjemnější
# na oko a ZIP to zvětší jen o stovky kB.
OUT_MPP = 5.0
JPEG_QUALITY = 90
HTTP_TIMEOUT_S = 60
# GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR ne: platí i pro místní výstup (ENVI pak gdalwarp
# skončí chybou bez hlášky); vedlejší soubory u COG nehledá už povolená přípona.
GDAL_HTTP_CONFIG = (
    ("GDAL_HTTP_TIMEOUT", str(HTTP_TIMEOUT_S)),
    ("GDAL_HTTP_MAX_RETRY", "3"),
    ("GDAL_HTTP_RETRY_DELAY", "3"),
    ("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif"),
)
# Opakování čtení snímku (useknutá odpověď S3 uprostřed dlaždice) s pauzou mezi pokusy.
RENDER_ATTEMPTS = 3
RENDER_RETRY_WAIT_S = 5.0
FILE_PREFIX = "sentinel2_"
INFO_NAME = "sentinel2.txt"
BROWSER_URL = "https://browser.dataspace.copernicus.eu"
ATTRIBUTION = "Obsahuje upravená data Copernicus Sentinel {year} (ESA / EU Copernicus)."


@dataclass(frozen=True)
class Scene:
    item_id: str
    day: date
    tile_cloud: float
    assets: dict[str, str]
    dn_offset: float  # DN odpovídající nulové odrazivosti (1000 od baseline 04.00, jinak 0)
    # Další dlaždice / přelety téhož dne: mozaika (GDAL vyplní nodata 0 z dalších zdrojů).
    siblings: tuple["Scene", ...] = ()

    def hrefs(self, key: str) -> list[str]:
        """Zdroje mozaiky pro ``key``; tato scéna poslední (překryje ostatní, má nejmenší oblačnost)."""
        return [sib.assets[key] for sib in self.siblings] + [self.assets[key]]


def _gdal_config_args() -> list[str]:
    args: list[str] = []
    for key, value in GDAL_HTTP_CONFIG:
        args += ["--config", key, value]
    return args


def _scene_from_feature(feat: dict) -> Scene | None:
    props = feat.get("properties") or {}
    assets = feat.get("assets") or {}
    hrefs: dict[str, str] = {}
    for key in ("visual", "scl", "nir", "red", "green"):
        href = (assets.get(key) or {}).get("href", "")
        if not href.startswith("https://"):
            return None
        hrefs[key] = href
    try:
        day = date.fromisoformat(str(props["datetime"])[:10])
    except (KeyError, ValueError):
        return None
    bands = (assets.get("nir") or {}).get("raster:bands") or [{}]
    offset = float(bands[0].get("offset") or 0.0)
    scale = float(bands[0].get("scale") or 0.0001)
    return Scene(
        item_id=str(feat.get("id", "")),
        day=day,
        tile_cloud=float(props.get("eo:cloud_cover") or 0.0),
        assets=hrefs,
        dn_offset=-offset / scale if scale else 0.0,
    )


def search_scenes(
    bbox_wgs84: tuple[float, float, float, float],
    *,
    today: date | None = None,
    days: int = SEARCH_DAYS,
    opener=urllib.request.urlopen,
) -> list[Scene]:
    """Kandidáti za ``days`` dní do ``today`` od nejnovějšího (jen podle oblačnosti dlaždice)."""
    end = (today or date.today()) + timedelta(days=1)
    start = end - timedelta(days=days)
    body = {
        "collections": [STAC_COLLECTION],
        "bbox": [float(v) for v in bbox_wgs84],
        "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T00:00:00Z",
        "query": {"eo:cloud_cover": {"lt": TILE_CLOUD_MAX}},
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
        "limit": SEARCH_LIMIT,
    }
    req = urllib.request.Request(
        STAC_SEARCH_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with opener(req, timeout=HTTP_TIMEOUT_S) as resp:
        data = json.load(resp)
    scenes: list[Scene] = []
    for feat in data.get("features") or []:
        scene = _scene_from_feature(feat)
        if scene is not None:
            scenes.append(scene)
    scenes.sort(key=lambda s: (s.day, -s.tile_cloud), reverse=True)
    return scenes


def bad_share(scl_values: bytes) -> float:
    """Podíl pixelů SCL, které výřez kazí (mraky, stíny, sníh, bez dat)."""
    if not scl_values:
        return 1.0
    bad = sum(1 for v in scl_values if v in SCL_BAD)
    return bad / len(scl_values)


def snow_share(scl_values: bytes) -> float:
    """Podíl sněhu (SCL 11) ve výřezu."""
    if not scl_values:
        return 0.0
    return scl_values.count(SCL_SNOW) / len(scl_values)


def _warp(
    srcs: list[str],
    bounds_5514: tuple[float, float, float, float],
    dest: Path,
    *,
    mpp: float,
    resampling: str,
    out_format: str,
    run_cmd,
    gdal_tool,
    log=None,
) -> None:
    xmin, ymin, xmax, ymax = bounds_5514
    cmd = [
        gdal_tool("gdalwarp"),
        "-q",
        "-overwrite",
        *_gdal_config_args(),
        "-t_srs",
        CRS_PROJ4,
        "-te",
        f"{xmin:.3f}",
        f"{ymin:.3f}",
        f"{xmax:.3f}",
        f"{ymax:.3f}",
        "-tr",
        f"{mpp}",
        f"{mpp}",
        "-r",
        resampling,
        "-of",
        out_format,
        *[f"/vsicurl/{s}" for s in srcs],
        str(dest),
    ]
    run_cmd(cmd, log=log)


def scl_shares(scene: Scene, bounds_5514, tmp: Path, *, run_cmd, gdal_tool, log=None) -> tuple[float, float]:
    """(podíl vadných pixelů včetně sněhu, podíl sněhu) v mozaice SCL dne."""
    raw = tmp / f"scl_{scene.item_id}.bin"
    _warp(
        scene.hrefs("scl"),
        bounds_5514,
        raw,
        mpp=20.0,
        resampling="near",
        out_format="ENVI",
        run_cmd=run_cmd,
        gdal_tool=gdal_tool,
    )
    values = raw.read_bytes()
    return bad_share(values), snow_share(values)


def slot_ends(today: date) -> list[date]:
    """Konce období výběru: dnes, před SLOT_DAYS, před 2 · SLOT_DAYS dny …"""
    return [today - timedelta(days=k * SLOT_DAYS) for k in range(SLOT_COUNT)]


def day_mosaics(scenes: list[Scene]) -> list[Scene]:
    """Scény téhož dne jako jedna mozaika (od nejnovějšího dne); hlavní je ta s nejmenší oblačností."""
    by_day: dict[date, list[Scene]] = {}
    for scene in scenes:
        by_day.setdefault(scene.day, []).append(scene)
    out: list[Scene] = []
    for day in sorted(by_day, reverse=True):
        group = by_day[day]
        # Hlavní = první s nejmenší oblačností (jako dřív první scéna dne – open_paved a
        # winter_evergreen čtou jen ji); ostatní pod ni od nejzataženější.
        main = min(group, key=lambda sc: sc.tile_cloud)
        rest = sorted((sc for sc in group if sc is not main), key=lambda sc: sc.tile_cloud, reverse=True)
        out.append(replace(main, siblings=tuple(rest)))
    return out


def pick_newest_clear(scenes: list[Scene], is_clear) -> Scene | None:
    """Nejnovější jasný den (mozaika dlaždic dne, nejvýš ``MAX_SCL_CHECKS`` ověření, jeden den jednou)."""
    for scene in day_mosaics(scenes)[:MAX_SCL_CHECKS]:
        if is_clear(scene):
            return scene
    return None


def _render(
    scene: Scene,
    bounds_5514,
    out_dir: Path,
    tmp: Path,
    *,
    run_cmd,
    gdal_tool,
    write_world,
    log=None,
) -> list[tuple[str, Path]]:
    """Pravé barvy (TCI) jako JPEG + .jgw. Vrací (klíč, cesta)."""
    stamp = scene.day.isoformat()
    xmin, ymin, xmax, ymax = bounds_5514
    width = max(1, round((xmax - xmin) / OUT_MPP))
    height = max(1, round((ymax - ymin) / OUT_MPP))
    bounds = (xmin, ymax - height * OUT_MPP, xmin + width * OUT_MPP, ymax)
    out: list[tuple[str, Path]] = []

    def _to_jpeg(src_tif: Path, dest: Path, scale_args: list[str]) -> None:
        run_cmd(
            [
                gdal_tool("gdal_translate"),
                "-q",
                "-of",
                "JPEG",
                "-ot",
                "Byte",
                *scale_args,
                "-co",
                f"QUALITY={JPEG_QUALITY}",
                str(src_tif),
                str(dest),
            ],
            log=log,
        )
        write_world(dest.with_suffix(".jgw"), *bounds, width, height)
        aux = dest.with_name(dest.name + ".aux.xml")
        if aux.is_file():
            aux.unlink()

    tci = tmp / f"tci_{stamp}.tif"
    for attempt in range(1, RENDER_ATTEMPTS + 1):
        try:
            # Příkaz a chybový výstup GDAL jen u prvního pokusu (další by log zahltily).
            _warp(scene.hrefs("visual"), bounds, tci, mpp=OUT_MPP, resampling="cubic",
                  out_format="GTiff", run_cmd=run_cmd, gdal_tool=gdal_tool,
                  log=log if attempt == 1 else None)
            break
        except Exception as exc:
            tci.unlink(missing_ok=True)
            if attempt == RENDER_ATTEMPTS:
                raise
            if log:
                log(f"Sentinel-2 {stamp}: čtení snímku přerušené ({type(exc).__name__}),"
                    f" opakuji ({attempt + 1}/{RENDER_ATTEMPTS})")
            time.sleep(RENDER_RETRY_WAIT_S * attempt)
    rgb = out_dir / f"{FILE_PREFIX}{stamp}.jpg"
    _to_jpeg(tci, rgb, ["-b", "1", "-b", "2", "-b", "3"])
    out.append((f"sentinel2_{stamp}", rgb))

    return out


def info_text(scenes: list[Scene], snow: dict[date, float] | None = None) -> str:
    """``snow``: den → podíl sněhu ve výřezu u snímku přibaleného navíc se sněhem."""
    lines = [
        "Sentinel-2 L2A – družicové snímky v pravých barvách (podklad pro mapaře, do kresby nevstupují)",
        "",
    ]
    for scene in scenes:
        snow_note = f" – sníh ve výřezu {snow[scene.day] * 100:.0f} %" if snow and scene.day in snow else ""
        lines += [
            f"- {FILE_PREFIX}{scene.day.isoformat()}.jpg – datum snímku {scene.day.isoformat()}"
            f" ({scene.item_id}, oblačnost celé dlaždice {scene.tile_cloud:.1f} %){snow_note}",
        ]
    lines += [
        "",
        f"Rozlišení 10 m/px (převzorkováno na {OUT_MPP:g} m/px), {'S-JTSK Křovák (EPSG:5514)' if IS_KROVAK else CRS_LABEL}, world file .jgw.",
        f"Nejnovější snímek bez mraků ve výřezu (maska SCL) a starší po ~{SLOT_DAYS // 30} měsících"
        f" za posledních {SLOT_COUNT * SLOT_DAYS // 30} měsíců, jsou-li jasné;",
        "novější snímek bez mraků, ale se sněhem, je přibalený navíc.",
        "Hodí se k posouzení novějších změn (paseky, polomy,",
        "nové stavby, cesty) po datu ortofota a LiDARu; drobnosti pod ~20 m nerozliší.",
        f"Novější snímek (i částečně zatažený): {BROWSER_URL} – vyhledat místo,",
        "vybrat datum a pravé barvy, stáhnout jako GeoTIFF (zdarma, stažení s registrací)",
        "a v Mapperu otevřít jako šablonu (Šablony → Otevřít šablonu).",
        "Zdroj: Copernicus Sentinel-2 L2A přes Element84 earth-search (AWS Open Data).",
        ATTRIBUTION.format(year=", ".join(sorted({str(s.day.year) for s in scenes}))),
        "",
    ]
    return "\n".join(lines)


def build_sentinel2_reference(
    bbox_wgs84: tuple[float, float, float, float],
    bounds_5514: tuple[float, float, float, float],
    out_dir: Path,
    *,
    run_cmd,
    gdal_tool,
    write_world,
    log=None,
    today: date | None = None,
) -> dict[str, Path]:
    """Stáhne snímky do ``out_dir`` (JPEG + .jgw + ``sentinel2.txt``). Vrací {klíč: JPEG}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{FILE_PREFIX}*"):
        old.unlink()
    with tempfile.TemporaryDirectory(prefix="s2_", dir=out_dir.parent) as tmp_name:
        tmp = Path(tmp_name)

        # Nejnovější snímek bez mraků, jen se sněhem (hledá se jen v prvním období, před jasným).
        snowy: list[tuple[Scene, float]] = []
        first_slot = [True]

        def _clear(scene: Scene) -> bool:
            try:
                share, snow = scl_shares(scene, bounds_5514, tmp, run_cmd=run_cmd, gdal_tool=gdal_tool)
            except Exception as exc:
                if log:
                    log(f"Sentinel-2 {scene.day}: maska SCL nečitelná ({type(exc).__name__})")
                return False
            if log:
                log(
                    f"Sentinel-2 {scene.day}: mraky / sníh / bez dat ve výřezu {share * 100:.1f} %"
                    f" (sníh {snow * 100:.1f} %, dlaždic {1 + len(scene.siblings)})"
                )
            if first_slot[0] and not snowy and share > MAX_BAD_SHARE and share - snow <= MAX_BAD_SHARE:
                snowy.append((scene, snow))
            return share <= MAX_BAD_SHARE

        # Snímek se stahuje hned po ověření masky: nejde-li přečíst, zkusí se další jasný
        # kandidát téhož období a už stažené snímky zůstávají.
        rendered: dict[date, list[tuple[str, Path]]] = {}

        def _try_render(scene: Scene) -> bool:
            try:
                rendered[scene.day] = _render(
                    scene, bounds_5514, out_dir, tmp,
                    run_cmd=run_cmd, gdal_tool=gdal_tool, write_world=write_world, log=log,
                )
                return True
            except Exception as exc:
                stem = f"{FILE_PREFIX}{scene.day.isoformat()}"
                for leftover in (out_dir / f"{stem}.jpg", out_dir / f"{stem}.jgw"):
                    leftover.unlink(missing_ok=True)
                if log:
                    log(f"Sentinel-2 {scene.day}: snímek nečitelný ({type(exc).__name__}) – zkouším další")
                return False

        def _usable(scene: Scene) -> bool:
            if scene.day in rendered:
                return True  # týž den už z jiného období (do výběru se nepřidá znovu)
            return _clear(scene) and _try_render(scene)

        picked: list[Scene] = []
        search_errors: list[Exception] = []
        ends = slot_ends(today or date.today())
        for end in ends:
            try:
                scenes = search_scenes(bbox_wgs84, today=end, days=SLOT_DAYS)
            except Exception as exc:
                search_errors.append(exc)
                if log:
                    log(f"Sentinel-2: hledání snímků do {end} selhalo ({type(exc).__name__}) – období vynecháno")
                first_slot[0] = False
                continue
            if log:
                log(f"Sentinel-2: {len(scenes)} kandidátů za {SLOT_DAYS} dní do {end}")
            known = set(rendered)
            scene = pick_newest_clear(scenes, _usable)
            if first_slot[0] and snowy and _try_render(snowy[0][0]):
                picked.append(snowy[0][0])
            first_slot[0] = False
            if scene is not None and scene.day not in known and all(scene.day != p.day for p in picked):
                picked.append(scene)
        if len(search_errors) == len(ends):
            # Vyhledávání nejelo vůbec: výpadek zdroje (chyba jobu jako dřív).
            raise search_errors[-1]
        if not picked:
            if log:
                log("Sentinel-2: žádný jasný snímek výřezu – přeskočeno")
            return {}
        built: dict[str, Path] = {}
        for scene in picked:
            for key, path in rendered.get(scene.day, []):
                built[key] = path
    snow_days = {sc.day: share for sc, share in snowy}
    (out_dir / INFO_NAME).write_text(info_text(picked, snow_days), encoding="utf-8")
    if log:
        log("Sentinel-2: " + ", ".join(p.name for p in built.values()))
    return built
