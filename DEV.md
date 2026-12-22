# Lokální vývoj Podkladárny – workflow bez NAS

## Princip

1. **pytest** – API a upload (sekundy, bez Dockeru)
2. **docker compose dev** – plný stack s PDAL + GDAL lokálně
3. **smoke_e2e.py** – end-to-end proti běžící instanci
4. **GitHub Actions `test.yml`** – pytest na každý push
5. **Teprve pak** merge do `master` (test B se aktualizuje sám) a po ověření **Promote to stable** (viz sekce 4 a `DEPLOY.md` §9)

---

## 1. Rychlé testy API (doporučeno před každým commitem)

```powershell
# z kořene repozitáře
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -v
```

Ověří: health, presety, multipart upload, log jobu, chybové stavy a pravidla kresby. Celá sada běží zhruba 100 s; při vývoji spouštěj cíleně (`-k`).

---

## Testovací data (`testdata/`)

V repu jsou malé soubory pro celé kolečko (~2,5 MB):

- `DMR5G.laz`, `DMP1G.laz` (lokální test), `Zabaged.zip` — produkce stahuje DMP OK z openzu

```powershell
.\scripts\dev.ps1 up           # terminál 1 – Docker dev
.\scripts\dev.ps1 e2e-upload   # terminál 2 – jen upload
.\scripts\dev.ps1 e2e          # celá pipeline + čekání na ZIP (~5–30 min)
```

Nebo ručně:

```powershell
python scripts/smoke_e2e.py --wait-minutes 45
```

---

## 2. Lokální Docker (plná pipeline)

Vyžaduje Docker Desktop (WSL2).

Image (`Dockerfile`) bere GDAL z **conda-forge** (`gdal` + `libgdal-core`) — stejný
stack jako `ogr2ogr` / `gdalwarp`. C++ CLI včetně `gdal_translate` (GeoTIFF náhledy)
je v `libgdal-core`; build ověří `command -v gdal_translate`. **Neinstalovat** apt
`gdal-bin` vedle conda (dvojí PROJ/GDAL). Po změně Dockerfile u deploye:
`docker compose build` (lokální smoke loop bez Dockeru beze změny).

```powershell
docker compose -f docker-compose.dev.yml up --build
```

- http://localhost:8672
- změny v `app/`, `web/`, `configs/` → **automatický reload**
- data v `./data/`

Smoke test proti běžící instanci:

```powershell
python scripts/smoke_e2e.py --fake              # jen API upload
python scripts/smoke_e2e.py --wait-minutes 45   # testdata/ → celé kolečko
```

---

## 3. Skript `scripts/dev.ps1`

**Checkouty:** smoke testy běží z hlavního checkoutu, agenti editují jen samostatný git worktree
(např. `…\podkladarna-agent`) — neukládat do živého stromu, ze kterého běží server,
jinak `--reload` / file-watch zabije běžící job.

```powershell
.\scripts\dev.ps1 test        # pytest
.\scripts\dev.ps1 run         # uvicorn bez --reload (smoke / dlouhé joby)
.\scripts\dev.ps1 run-reload  # uvicorn s --reload (jen krátký UI vývoj)
.\scripts\dev.ps1 up          # docker compose dev
.\scripts\dev.ps1 smoke       # fake upload (API)
.\scripts\dev.ps1 e2e-upload  # testdata → upload
.\scripts\dev.ps1 e2e         # testdata → celá pipeline
.\scripts\dev.ps1 all         # pytest → docker → e2e
.\scripts\dev.ps1 down        # zastavit docker compose dev
.\scripts\dev.ps1 logs        # log docker compose dev
```

### Důležité: `--reload` zabíjí běžící joby

`run` **nepoužívá** `--reload`. Dřív reload restartoval uvicorn při každé změně
v `app/` / `web/` / `configs/` (uložení v editoru, agent, pytest) → běžící job
skončil jako *„Přerušeno restartem serveru…“*.

Pro lokální smoke / dlouhé joby:

```powershell
.\scripts\dev.ps1 run
```

`run-reload` jen když potřebujete hot-reload při krátkém UI vývoji **bez** běžícího jobu.
Docker `docker-compose.dev.yml` má `--reload` dál (mount zdrojů) – při e2e
v Dockeru neukládejte kód uprostřed jobu.

### Windows PROJ / QGIS (EPSG:5514)

QGIS `ogr2ogr` must use QGIS `proj.db`, not pip pyproj’s older copy
(`DATABASE.LAYOUT.VERSION.MINOR = 4` → GDAL expects `>= 6`).

`scripts/dev.ps1` and `app.tool_env.apply_local_gis_env()` set this automatically.
One-liner if you run tools outside the script:

```powershell
$env:PROJ_DATA = 'C:\QGIS\share\proj'; $env:PROJ_LIB = $env:PROJ_DATA
# optional: append (do not prepend) so system python stays first
$env:PATH = $env:PATH + ';C:\QGIS\bin'
gdalsrsinfo EPSG:5514   # must not mention pyproj\proj_dir
```

---

## Sady symbolů (ISOM, ISSprOM, ISMTBOM)

- **ISOM 2017-2 (Revize 6)** a **ISSprOM 2019-2 (Revize 6)** vycházejí z oficiálních
  OCAD sad (otevřených a uložených v Mapperu jako `.omap` do `configs/oom/ocad_src/`).
  Základní názvy symbolů jsou české podle oficiálních českých překladů ČSOS, názvy podsymbolů
  jsou odvozené (`review: true` v katalogu). Sady jsou
  v `configs/oom/ISOM_2017_10000_cz.omap`, `ISOM_2017_15000_cz.omap`,
  `ISSprOM_2019_4000_cz.omap`. Kódy zůstávají jako v OCAD (`101.0`, `203.100`, …),
  názvy barev se nepřekládají. Lesní presety 7500 i 10000 používají sadu 10000.
- **ISMTBOM 2022** (MTBO) je stejně z OCADu: `configs/oom/ISMTBOM_2022_10000_cz.omap`
  a `ISMTBOM_2022_15000_cz.omap` (presety `mtbo_10000` / `mtbo_15000`). Skryté symboly (`is_hidden`)
  se z ní mažou stejně jako u ISOM/ISSprOM, **kromě těch, jejichž kód generátor používá**
  (`generator_codes` v katalogu; `KEEP_HIDDEN_USED_ONLY` ve `scripts/build_symbol_sets.py`):
  ty zůstávají `is_hidden` jako v OCADu a `build_oom_map` při tvorbě mapy odkryje jen ty, které
  objekty skutečně používají. Kódy generátoru pro MTBO jsou dál v číslování dřívějšího ISMTBOM
  (`831`, `526`, …) a sekce `mtbo` v katalogu je překládá na kódy OCAD (`815.0`, `521.0`, …).
  Starší `configs/oom/ISMTBOM_*.omap` a `ISOM_2017-2_*.omap` presety nepoužívají (nemažou se).
- `_cz.omap` se nepíšou ručně, generuje je skript:

  ```powershell
  python scripts/build_symbol_sets.py
  ```

  Odstraní skryté symboly (`is_hidden`) a nestandardní pomocné kódy 799/999, přejmenuje
  symboly včetně vnořených částí podle katalogu a zapíše `configs/oom/symbol_catalog.yaml`.
  Opakovaný běh zachová ruční úpravy v katalogu a doplní jen nové symboly.

### Katalog `configs/oom/symbol_catalog.yaml`

Sekce `isom` (sdílí 10k i 15k) a `sprint`; pro každý symbol sady:

- `ocad_code` – kód symbolu v sadě (např. `501.0`, `505.0`),
- `cz_name` – český název (zapisuje se do `.omap`),
- `generator_codes` – kódy, které používá generátor (`osm_oom_code`, `oom_code_for_dxf`,
  vegetace, vrstevnice, …) a které se mapují na tento symbol. Jeden kód generátoru smí
  patřit jen jednomu symbolu (jinak `ValueError`); více kódů na jeden symbol je v pořádku,
- `geom` – `point` / `line` / `area` / `text` (kombinovaný symbol je `area`, jen když má
  plošnou část),
- `review: true` – název nebo přiřazení je odvozené a čeká na kontrolu; drží se jen u symbolů,
  které generátor používá (`generator_codes` neprázdné). U ostatních (varianty, např. zvětšení
  120 %, minimální velikosti) stačí odvozený název, takže `review: false`,
- `keep_reason` – proč je v sadě symbol, který generátor nepoužívá (řada 7xx, texty).

Za běhu **neexistuje implicitní překlad** (žádné „kód + .0“ ani fallback na syrový kód).
`set_code(preset, měřítko, kód_generátoru)` v `app/pipeline/oom_symbol_map.py` přeloží kód
přes katalog; neznámý kód vrátí `None`, objekt se nenakreslí a job log dostane varování
„kód generátoru bez symbolu“ (počet dotazů na symbol, ne přesně objektů). Výjimka: kód
z vectorconf (`kp`) odvozený ze souboru `zabaged*.txt`, který katalog nezná, se v
`oom_code_for_vectorconf_rule` jen přeskočí bez varování – tak se tiše zahazovaly vrstvy bez
symbolu i dřív; kódy, které generátor vyrábí, hlídá `tests/test_generator_codes_covered.py`.
Staré sady (MTBO) procházejí beze změny.

Zpevněné plochy v lese: ISOM `501.0` má okraj v symbolu, `501.1` je jen výplň a `501.2` okrajová
čára. OSM plochy kreslené jako `501.1` (hřiště, pěší zóny, nástupiště) proto dostanou navíc
čáru `501.2` po skutečné hranici plochy (`osm_paths.py`, `_paved_edge_objects`): prstenec celý
ve výřezu = uzavřená čára, prstenec protnutý výřezem = jen otevřené kusy uvnitř (podél ořezu
na výřez se okraj nekreslí). Sprint a MTBO to nedělají (sprint `501.0` je kombinovaný
a okraj `501.100` obsahuje; `501.1`/`501.2` mají v ISSprOM jiný význam).

Testy: `tests/test_symbol_catalog.py` (sady a katalog), `tests/test_set_code.py` (překlad),
`tests/test_generator_codes_covered.py` (každý kód, který generátor umí vyprodukovat, je
v katalogu a geometrie symbolu odpovídá použití).

### Změna nebo nová sada (např. ISOM 2030)

1. Otevři oficiální OCAD sadu v Mapperu a ulož jako `.omap` do `configs/oom/ocad_src/`.
2. V `scripts/build_symbol_sets.py` doplň položku do `SETS` (klíč katalogu, zdroj, výstup
   `*_cz.omap`); pro nový klíč doplň české názvy do `scripts/symbol_names_cz.py`
   (nezmapované symboly dostanou anglický název a `review: true`).
3. Spusť skript, projdi `symbol_catalog.yaml` (`review: true`) a ručně vyplň
   `generator_codes` – zkontroluj šířky a geometrii (např. starý footprint 1,4 m ≠ stejné číslo v OCAD).
4. Uprav `symbol_set_path` (`app/pipeline/oom_symbols.py`) a `catalog_key` (`app/pipeline/symbol_catalog.py`).
5. `python -m pytest tests/ -q` – výčtový test ukáže kódy generátoru bez mapování.

## DTM kraje (sprint; les a MTBO podle volby `dtm`; priorita DTM, doplněk OSM)

Jen tam, kde pro výřez existují data DMVS (jinak se kreslí OSM / ZABAGED jako dřív). Sprint kreslí z DTM
ve výchozím stavu, les a MTBO jen s volbou `dtm=1` (viz „Volby jobu a limity“ níže).
Příprava běží na pozadí na začátku jobu (`app/pipeline/dtm_import.py`, `prepare_dtm_fences`) a zapíše
`work/dtm/*.json`: `fences`, `sidewalks`, `roads`, `buildings`, `small_paved`, `stairs`, `parking`, `green`.
Pravidlo: **tvar bere DTM, aktuálnost OSM** – zbytky OSM, které DTM nezná, se k ploše přidají.

| Co | Zdroj z DTM | Kresba | Co se z OSM / ZABAGED nekreslí |
|---|---|---|---|
| Ploty | `Plot` | 518 / 416, výplň oplocení olivou | OSM ploty uvnitř oplocení, duplicity |
| Chodníky | `ChodnikPlocha` | plocha 501.0 (ořez o silnice) | čáry `sidewalk`, `footway` v ploše, přechody přes silnici |
| Silnice | `ProvozniPlochaPozemniKomunikacePlocha`, `ManipulacniPlochaPlocha` | plocha 501.20 | čáry `road_*` v ploše |
| Parkoviště | `ParkovisteOdstavnaPlochaPlocha` | samostatná část 501.0 | OSM parkoviště nad ním |
| Budovy | `BudovaPlocha` | 521, těsně navazující sloučené | OSM budova s ≥ 50 % krytím (platí i v `OSM_budovy.shp`) |
| Malé stavby | `StavbaProZpevneniPovrchuPlocha` | samostatná část 501.0 | – |
| Schodiště | `SchodistePlocha` | 532.7 po ose (i zahnutá) | OSM schody v schodišti a v plochách DTM |
| Zeleň | `UdrzovanaPlochaZelenePlocha` | nekreslí se | vystřihne se z OSM zpevněných ploch (parkoviště, pěší zóna …); **dětská hřiště z OSM se nevystřihují** (OSM je přesnější, `DTM_GREEN_KEEP_KINDS`) |
| Mosty (více úrovní) | `PlochaMostniKonstrukcePlocha` a povrchy na úrovni ≥ 1 (`ChodnikPlocha`, `SchodistePlocha`, `StavbaProZpevneniPovrchu`, `ProvozniPlocha…`) | mostovka po úrovních barvou povrchu (chodník 501.0, silnice 501.20) + hrany 512.100 pod mostem | spodní úroveň pod mostem (chodníky, silnice, parkoviště, voda), OSM cesty pod mostem a OSM lávky uvnitř mostu z DTM |

**MTBO používá DTM** (`MTBO_USE_DTM = True` v `dtm_import.py`, od 2.33.0): jen to, co je v měřítku čitelné (níže), včetně
šířek cest z DTM jako v lese. `False` vrátí kreslení z ZABAGED / OSM jako před zavedením DTM (`mtbo_dtm_off`).

**Les a MTBO** berou z DTM jen to, co je v 1:7500–1:15000 čitelné: **budovy** (stejné skládání jako ve sprintu, 521 / 526)
a **ploty** (516 / 522, živý plot 416; spojené, bez orientace a olivové výplně, jen delší než 20 m). MTBO navíc
**koridor silnice**: jízdní pás z DTM bez chodníků (`CORRIDOR_WITH_SIDEWALKS = False`) jednou plochou
(výplň 501.1) + černý obrubník (501.100), jen kde je širší než 0,9 mm mapy a delší než 50 m a jen do 10 m od osy silnice z OSM / ZABAGED (`CORRIDOR_ROAD_AXIS_M`; manipulační plochy a areály bez silnice se nezalijí); užší silnice zůstávají
čárou 502.x, uvnitř koridoru se čára nekreslí; chodník se sdíleným provozem (OSM `bicycle=yes|designated`, soubor
`osm_paths/bike_paths.geojson`) a cyklostezky se nesloučí (vypnutí: `MTBO_ROAD_CORRIDOR = False`). MTBO navíc
**velká parkoviště** z DTM (od 300 m², výplň 501.1 + okraj 501.2; OSM parkoviště pod nimi se zahodí). Od 2.34.0 kreslí koridor
silnice (501.1 + okraj 501.2) a velká parkoviště z DTM i les (`FOREST_DTM_AREAS = True`, `dtm_area_preset`); plochy z DTM se v lese
i MTBO generalizují podle mm mapy (`dtm_sidewalks.generalize_area`). **Schodiště z DTM** (po ose, 532 / 843, od 3 m; OSM schody v nich pryč). Šířky cest a silnic bere les i MTBO z DTM
(`app/pipeline/dtm_widths.py`, `uses_dtm_widths`); zpevněné plochy tvoří jednotnou síť (`paved_surface.py`, viz CLAUDE.md). MTBO navíc **chodníky a zpevněné cesty z DTM mimo silnice** (plocha 501.0 + obrys 501.100,
`mtbo_sidewalk_geometry`): jen části široké aspoň 0,5 mm mapy (5 m v 1:10000, užší pruh kreslí čára cesty), mimo koridor a dál než 8 m od silnice (sdílený provoz / cyklostezky zůstávají); OSM
chodník / pěšina / zpevněná cyklostezka uvnitř plochy se nekreslí a končí na její hraně, užší cesty zůstávají čárou 834 (vypnutí: `MTBO_SIDEWALK_AREAS = False`). Navíc se v lese i MTBO (jen z OSM, bez DTM) zahazuje **chodník souběžný
se silnicí** (≥ 70 % délky v pásu kolem silnice; pás se počítá ze skutečných šířek symbolů v sadě, `sidewalk_road_zone_geometry`, ne z pevných 12 m); k pásu kolem silnice se sčítá i OSM parkoviště
(+ 3 m od okraje, `osm_parking_geometry`), takže chodník podél parkoviště se také nekreslí.

- `ChodnikPlocha` s OSM silnicí uvnitř (≥ 150 m, nebo ≥ 30 m a šířka ≥ 4 m) se bere jako silnice
  (chyba v DTM, `reclassify_sidewalks_as_roads`); v mixed rozhodují i OSM ulice, které kresbu přenechaly ZABAGED (`paths_osm`).
- **Volba zdroje kresby (od 2.34.0):** formulář „Zdroj kresby“ – od 2.43.0 jedna volba `dtm` (auto / 1 / 0), která nastaví volby jobu `dtm_sprint` (výchozí ano) a `dtm_forest`
  (les + MTBO, od 3.18.0 výchozí ano, `auto` = jen sprint z DTM; 2.43.0–3.17.x výchozí ne, 2.38.1–2.42.x ano; `job_options.resolve_use_dtm`). API dál přijímá `dtm_sprint` / `dtm_forest` zvlášť. `prepare_oom_map(..., use_dtm=False)` sestaví mapu jako bez DTM
  (`dtm_import.dtm_disabled`: `dtm_dir` vrací neexistující `work/dtm_off`, paměťové cache se vyprázdní); data DTM v jobu
  zůstanou pro disciplínu, která je chce. DTM se stahuje, jen když ho některá disciplína jobu použije. Pozor: les bez DTM
  nebere z DTM ani ploty a budovy.
- **Koridor silnice z DTM (les a MTBO, varianta D):** jen jízdní pás (`CORRIDOR_WITH_SIDEWALKS = False`), nikde užší než
  kresba 502 (`corridor_min_drawn_m`; zúžení a mezery do 20 m se podél osy silnice doplní pásem, `_fill_along_axes`).
  Obrys se přeruší u konců čar z hotové mapy (`path_clearance.drawn_path_ends` → `corridor_junction_omit`, koridor se proto
  skládá až po čarách cest) a na společné hranici s parkovištěm / MTBO pěší plochou z DTM se nekreslí (`_corridor_adjacent_paved`,
  `corridor_shared_edge_zone`). MTBO: silnice a vozové cesty přes pěší plochy z DTM se nekreslí. Pahýly ZABAGED silnic
  pod 1 mm u ploch z DTM pryč (`_drop_cover_stubs`); ZABAGED `Tunel` v lese / MTBO jen do 40 m a mimo OSM koleje v tunelu.
- Čáry cest ZABAGED (`Ulice`, `SilniceDalnice`, `Cesta`, `Pesina`) se o plochy chodníků a silnic ořežou.
- **Mosty / více úrovní (jen sprint, `app/pipeline/dtm_bridges.py`):** mostovka není vždy `PlochaMostniKonstrukcePlocha` – lávky a rampy jsou často jen `ChodnikPlocha` na úrovni +1 (`UrovenUmisteniObjektuZPS`), proto se půdorys skládá z konstrukce i z povrchů téže úrovně; vyšší úroveň vystřihuje nižší. Hrany 512.100 (trojúhelníky) se kreslí tam, kde pod mostem **prochází** chodník (vstup a výstup na protějších okrajích, i šikmo do ~73° od kolmice), jinak silnice (jen tam, kde u ní do 5 m není chodník), a navíc tam, kde pod mostem napříč prochází čára cesty z OSM bez plochy z DTM (`line_entrance_edges`, ne souběžně pod 20°, ne konec čáry pod mostem; 3.8.1, Barrandovský a Branický most); orientace: vnitřek mostu vlevo od směru kreslení. Most, pod kterým prochází spodní zpevněná plocha (chodník / silnice / parkoviště), se kreslí **celý** (od napojení na cestu k další cestě) symbolem **512.311** (oblast průběžná v nižší úrovni, bílý základ + barva spodní plochy); část mostu nad vodou (OSM `water_body`) se odečte a kreslí mostovkou barvou povrchu – pod mostem nad vodou se neběží (Petr 2026-11-02, 3.8.1; dřív celý most 512.302) – a 512.311 dostane jen kus mostu na břehu, pod kterým vede zpevněná plocha; plus obrys mostu čarou 501.100 (mostovka 501.0 / 501.20 se pak zvlášť nekreslí; most nad ničím zůstává 501.0 / 501.20); spodní úroveň se jinak pod mostem nekreslí a obrys spodní plochy se nekreslí podél hrany mostu (plocha končí u trojúhelníků). Složitá schodiště pod 4 m² se nekreslí; OSM zpevněné plochy, které jsou sliver (plocha < 3 m² nebo užší než 0,8 m), také ne. Schodiště na úrovni 0 pod mostem nebo složité (zahnuté do „C“, více ramen: podíl plochy a konvexního obalu < 0,72) se čárou 532.7 nekreslí, kreslí se jako plocha 501.0 v samostatné části „složitá schodiště“ (schody doplní mapař). Podchody a tunely (úroveň < 0, metro) se nekreslí. Železnice a tramvaj mostovku neplní.
- Cesty končící na zpevněné ploše (chodníky / silnice z DTM ve sprintu, koridor v MTBO) se ukončí přesně na její hraně:
  konec uvnitř plochy se odřízne, konec do 1,5 m před plochou se k hraně prodlouží (`end_at_edge`); ořez je bez odstupu.
- Starší joby (bez `work/dtm/sidewalks.json` apod.) kreslí chodníky, silnice a budovy po staru z OSM.
- Cache balíků DTM má vlastní přípony (`.sidewalk1.json`, `.road1.json`, `.bld1.json`, …); při změně formátu
  zvyš číslo v příponě (A/B sdílí cache, viz `DEPLOY.md`).

### Ladění na testovací verzi B a dohledání DTM objektu podle ID

- **Testovací B verze:** `https://pt.kibos.link`, data jobů na NAS ve sdílené složce
  `\\<NAS>\docker\podkladarna\data-test\jobs\<id>\` (ostrá je vedle: `...\data\jobs\`; jen čtení, do produkce nesahat).
  Job obsahuje `log.txt` (první řádek = preset a listy, dál „[DTM] …“), `output/` (`.omap` les / mtbo / sprint, `podkladarna_output.zip`)
  a `work/` (`dtm/*.json` = polygony použité v jobu, `osm_paths/`, `job_grid.json`). Iterace („Iterace z jobu …“) berou LAZ z původního jobu.
  Poslední MTBO / LES se dohledá podle `output/*-mtbo.omap` a řádku `OOM: …mtbo_10000`.
- **Cache balíků DTM:** `data/cache/dtm/<kraj>/VS_<kraj>_<MOMC|OBEC>_<kód>_<YYYYMMDD>_<sada>.jvf.zip` (lokálně, gitignorované) a stejná struktura na NAS
  `\\<NAS>\docker\podkladarna\data\cache\dtm\`. Seznam URL kraje je v `urls_<kraj>.txt`. Stažení: `app/pipeline/dtm_sources.py`
  (`find_packages_for_bbox`, `download_package`; seznam URL přes DMVS API). Lokálně je stažená celá Praha (CZ010) pro sady OPL, KR a DI k 30. 9. 2026.
- **ID objektu z portálu DTM** (pole „ID objektu v rámci DTM ČR“) je v JVF XML jako `<atr:ID>…</atr:ID>` (12–13 číslic). Hledání: projdi `*.zip` v cache
  `zipfile` a v bajtech hledej `>ID<`. Sady: **ZPS_OPL** (odvozené plochy – chodníky, silnice, budovy), **ZPS_KR** (kresba – ploty, obvody),
  **DI** (dopravní infrastruktura, např. `ObvodPozemniKomunikace` = element `obvopk`). **DI pipeline nepoužívá** (`DEFAULT_SETS` = OPL + KR);
  např. ID 100056111929 / 100056111932 jsou DI „obvod pozemní komunikace“ v Praze 5 (MČ 500143). Portál ukazuje živý stav, balíky jsou měsíční export
  (k poslednímu dni měsíce) – čerstvě založený objekt v balíku být nemusí (ID 1000427416976 se v pražských OPL / KR / DI k 30. 9. 2026 nenašlo).
- Chybí-li balík pro místo, najdi kraj a MČ / obec podle bbox z `work/job_grid.json` nebo z řádku `ZABAGED cache (<lon>_<lat>_…)` v logu jobu.

## Souběžné sestavení map les ‖ MTBO (3.4.0)

Job s lesem i MTBO (ne sprint) staví obě mapy ve dvou procesech (`app/pipeline/discipline_maps.py`, spawn; OCD konverze běží v potomkovi). Vypnutí: `PARALLEL_DISCIPLINE_MAPS=0`.
Pojistka: při volné paměti (MemAvailable / limit cgroup v2) pod 6 GB se jede sériově a zapíše se to do logu; spadne-li celý pool, chybějící mapy se dostaví sériově.
Podklady (`built_refs`) předává rodič souborem `kp_cwd/_refs_built.json`. MTBO v souběhu nesdílí paměťové cache s lesem (`_SHAPED_MEMO`, vrstevnice, `_MERGE_MEMO` srázů, DEM), proto je zrychlení menší než 2×.
Špička paměti každého potomka je v logu („špička paměti … MB“); pro test bajtové shody spouštěj sériový i souběžný běh s `PYTHONHASHSEED=0`.

## 4. Nasazení až po zelených testech

Nasazení je A/B (podrobně `DEPLOY.md` §9):

1. Merge do `master` → workflow `docker.yml` publikuje `:latest`.
2. Test B (`pt.kibos.link`, port 8673, `docker-compose.nas-ab.yml`) se aktualizuje cronem `update-nas-ab.sh test --if-idle` (restart se odloží, dokud na B běží job).
3. Po ověření na B: GitHub akce **Promote to stable** (`promote-stable.yml`, `:latest` → `:stable`).
4. Petr na NAS: `cd /volume1/docker/podkladarna && sudo ./update-nas-ab.sh stable` (ostrá A, port 8672).

---

## Volby jobu a limity

- `veg_smooth` (0–3, výchozí 1): tvar hranic porostů 401–410 v lese a MTBO (`app/pipeline/job_options.py`, `app/pipeline/veg_smooth.py`);
  0 = kostičky 1:1 z rastru, 1 = hladký obrys bez posunu hranice (do ~1,5 m), 2 / 3 navíc zalijí zátoky a ustřihnou výběžky do 6 / 12 m. Sprint beze změny.
- `dtm` (`auto` / `1` / `0`, výchozí `auto`): zdroj kresby; `auto` = sprint z DTM, les a MTBO z OSM + ZABAGED, `1` = DTM všude, kde je k dispozici, `0` = jen OSM + ZABAGED (viz „Volba zdroje kresby“ výše).
- Velikost výběru: absolutně nejvýš 25 km² (`MAX_BBOX_AREA_KM2` v `app/pipeline/fetch_openzu.py`). Podle mapy: sprint 4 km², 1:7500 vždy 15 km², les bez MTBO 15 km², MTBO v 1:10 000 a 1:15 000 20 km² (`selection_max_area_km2`). `MAX_BBOX_KM = 5` je jen odkaz v textech.
- Časový limit jobu: `JOB_TIMEOUT_MINUTES` (výchozí 90, `app/settings.py`); další limity (`SHARED_SLOT_WAIT_MINUTES`, limity na IP, `JOB_RETENTION_HOURS`) viz `DEPLOY.md` §6.

---

## Ladění selhání

| Kde | Příkaz |
|-----|--------|
| pytest | `pytest tests/ -v --tb=short` |
| Docker log | `docker compose -f docker-compose.dev.yml logs -f` |
| Job log API | `curl http://127.0.0.1:8672/api/jobs/<id>/log` |
| NAS (A/B) | `docker compose -f docker-compose.nas-ab.yml logs --tail=100 podkladarna` (A) / `podkladarna-test` (B) |

---

## Co pytest neřeší

- PDAL merge / celá pipeline – to až `docker compose dev` + `.\scripts\dev.ps1 e2e`
- Reverse proxy limit – testujte HTTPS zvlášť po nasazení nginx conf

---

## Náhled PNG z `.omap`

Po zápisu `.omap` pipeline dělá dvě věci:

1. **Web „Otevřít PNG“** – vždy **Pillow + XML** (`work/preview.png` / `output/preview/oom_preview.png`), **bez deklinace**. Rychlé; Mapper se nevolá.
2. **Georef ZIP** – preferuje **OpenOrienteering Mapper CLI @ 300 DPI** (`--full-map`, konstanta `GEOREF_MAPPER_DPI`) → pracovní `output/preview/*-{les,mtbo,sprint}.png` + `.pgw`, z nich **GeoTIFF** `.tif` (dlaždice 512, DEFLATE+PREDICTOR=2, BIGTIFF=IF_SAFER, interní přehledky 2/4/8/16), **s grivací**. Obří PNG se po web náhledu maže a do ZIPu nejde; zůstane jen když GeoTIFF nevznikne (bez GDAL / `oom_geotiff=0`). Bez CLI buildu (typicky Windows tip se stock 0.9.6) job **explicitně** použije Pillow georef @ **300 DPI-eq** papíru (`map_per_px = 25400/DPI`, cap 10 000 px; override `PODKLADARNA_GEOREF_PILLOW_DPI`) → GeoTIFF, s grivací, a zapíše to do logu – tlačítko „Stáhnout georef náhledy“ zůstane. Malý ZIP: `podkladarna_georef_previews.zip` / API `/download/georef-previews`.

**Materiálový OOM ZIP** PNG náhledy mapy **neobsahuje** (ani Pillow, ani Mapper). ČÚZK WMS `references/` zůstávají.

Zapnout/vypnout OOM preview: `options.oom_preview=true|false` / `PODKLADARNA_OOM_PREVIEW=1|0`. GeoTIFF: `oom_geotiff=false` / `PODKLADARNA_OOM_GEOTIFF=0`.

### Mapper CLI (georef)

Stock Mapper **0.9.6** headless export **neumí** (otevřel by GUI). Potřeba build s CLI (upstream PR [#2523](https://github.com/OpenOrienteering/mapper/pull/2523) / `mfbehrens/oo-mapper` větev `cli`). Bez šablony job použije Pillow georef (jasný log, ne tiché „Mapper“).

```powershell
# Cesta k CLI binárce (ne stock 0.9.6, pokud nemá --cli)
$env:PODKLADARNA_MAPPER = "C:\cesta\k\Mapper.exe"
# Šablona – bez ní georef běží Pillow fallback (log), ne Mapper @ 300 DPI
$env:PODKLADARNA_MAPPER_EXPORT = '"{mapper}" --cli export --full-map -i "{omap}" -o "{png}" --dpi {dpi}'
# .omap → .ocd OCD12 do ZIPu (bez CONVERT se .ocd přeskočí; bez OCD12 flagu default v9)
$env:PODKLADARNA_MAPPER_CONVERT = '"{mapper}" --cli convert -i "{omap}" -o "{ocd}" --output-format OCD12'
# Volitelně timeout (s), default 600
$env:PODKLADARNA_MAPPER_TIMEOUT = "600"
```

Bez CLI: Pillow georef cílí **300 DPI papíru** (`map_per_px = 25400/DPI`), nejméně delší strana **4800 px** (3× starý cap), max **10 000 px**. Override: `PODKLADARNA_GEOREF_PILLOW_DPI`.

Na Linuxu CLI build defaultně nastaví `QT_QPA_PLATFORM=offscreen`. **Docker image** Mapper CLI už obsahuje (`/opt/mapper/bin/Mapper`, pin `mfbehrens/oo-mapper` `cli` @ `6dc1fd72`) a nastaví `PODKLADARNA_MAPPER` + `PODKLADARNA_MAPPER_EXPORT` + `PODKLADARNA_MAPPER_CONVERT` — viz `DEPLOY.md` / `Dockerfile`. Windows tip (`:8672`) bez CLI buildu dál padá na Pillow georef @ 300 DPI-eq (floor 4800) a bez `.ocd`; Docker změna je pro budoucí NAS/ostrý image, ne nutně lokální tip.

Vestavěný Pillow kreslí zjednodušenou symboliku. Orientace: nižší map Y nahoru. Nové mapy jsou oříznuté na vybraný výřez, webový náhled bere rozsah kresby. Starší soubory s fialovým rámem (708 / 705) se oříznou podle něj.

```powershell
python scripts/oom_export_png.py C:\cesta\Mapa-mtbo.omap -o preview.png
.\scripts\fetch_openorienteering_mapper.ps1
```

## API pro externí klienty (Stavitel) – stabilní kontrakt

Projekt Stavitel zakládá joby přes API a z výsledného `.omap` (S-JTSK) přenáší kontroly přes georeferenci.
Následující části API jsou **stabilní kontrakt**: bez dohody se nemění (zamyká je `tests/test_api_contract.py`).

- **Autentizace:** hlavička `X-Api-Key` = některý klíč z `API_CLIENT_KEYS` (`název:klíč,název:klíč`) nebo starý
  `API_CLIENT_KEY` (klient `default`) z `.env` (porovnání v konstantním čase, klíč se neloguje ani nevrací). Název
  klienta jde do jobu (`options.api_client_name`, ven se neposílá), do řádku „Výstup: … · API klient <název>“ v logu
  a do sloupce `api_client_name` statistiky původu (`python -m app.origin_stats` ukazuje „API <název>“). Limity
  `API_KEY_MAX_*` jsou společné pro všechny klíče. Bez hlavičky se job zakládá jako dosud; neplatný klíč nebo klíč nenastavený na serveru → `401`.
- **`POST /api/jobs`** (multipart / form): `name`, `map_scale` (`4000` sprint, `7500`, `10000`, `15000`),
  `bbox` = `W,S,E,N` ve WGS84 (stupně), volitelně `contour_interval` a `map_types` (`les`, `mtbo`, opakované pole
  nebo `les,mtbo`; jen u lesních měřítek, bez pole výchozí `les`, u 1:15000 `mtbo`; sprint 1:4000 se volí měřítkem
  a `map_types` ignoruje). Job s klíčem je vždy soukromý (mimo veřejný `GET /api/jobs`), e-mail není potřeba.
- **Odpověď:** `id`, `status`, `private: true`, `options.map_scale`, `options.bbox_wgs84`, `options.map_types`
  (lesní měřítka) a `download_token`. Stejný běžící job (týž výřez a volby) vrátí existující job
  s `duplicate_skipped: true` a jeho tokenem.
- **Stav:** `GET /api/jobs/{id}` → `status`: `pending` / `queued` / `running` → `done`, `done_with_errors`
  (ZIP je, něco chybí) nebo `failed`.
- **Stažení:** `GET /api/jobs/{id}/download?token=<download_token>` → ZIP (`409` dokud job běží, `404` bez
  platného tokenu, `410` po vypršení `PRIVATE_JOB_RETENTION_HOURS`, výchozí 48 h od založení).
- **ZIP:** mapy v kořeni jako `<Název>-les.omap`, `<Název>-mtbo.omap`, `<Název>-sprint.omap` (název bez diakritiky
  a mezer, CamelCase, nejvýš 12 znaků, prázdný → `Mapa`), vedle případně stejnojmenné `.ocd`.
- **Limit:** joby s klíčem mají vlastní limit místo limitu podle IP: `API_KEY_MAX_ACTIVE_JOBS` (3) běžících
  / čekajících a `API_KEY_MAX_JOBS_HOUR` (20) za hodinu, při překročení `429`. Plná fronta serveru dál vrací `503`.

### Výšky terénu pro výřez (`GET /api/dtm*`, 4.57.0)

Stavitel bere výšky mimo Česko z Podkladárny (v Česku dál přímo DMR 5G z ČÚZK). Kód `app/dtm_api.py`, testy
`tests/test_api_contract.py` (`test_dtm_*`). Obě cesty jen s platným `X-Api-Key` (jinak `401`).

- **`GET /api/dtm/coverage?bbox=W,S,E,N`** (WGS84), bez stahování:
  `{"available": true, "country": "AT", "source": "at_bev", "resolution_m": 1.0, "years": null,
  "vertical_datum": "GHA (Adria)", "attribution": "Elevation: ALS DTM and DSM, Datenquelle: BEV – …"}`
  (`resolution_m` = nativní rozlišení zdroje, `years` z `elevation_years` země, může být `null`). Jinak
  `{"available": false, "reason": …, "detail": …}`: `country` (mimo podporované země a **Česko**), `none` (země
  bez zdroje výšek), `disabled` (země na serveru nezapnutá, zdroj bez otevřené licence – `license.class` ≠ `public` a bez `dtm_api: true`
  v `configs/data_sources.yaml`, dnes ES-CL ITACyL –, ručně vypnutý `DTM_API_SOURCES_OFF`, nebo `DTM_API=0`),
  `too_large` (nad strop plochy nebo dlaždic zdroje). Země = povolená země s největším podílem obálky (aspoň
  polovina), bez ohledu na doménu (`offered_codes`, tj. `live` + beta z `COUNTRIES_BETA`, jen s daty na serveru).
- **`GET /api/dtm?bbox=minx,miny,maxx,maxy&crs=EPSG:xxxx&res=5`**: `bbox` v `crs` (projekční CRS v metrech),
  `res` 1–10 m. Odpověď `200` GeoTIFF: jedno pásmo float32, NoData −9999, bez komprese a bez dlaždic (čte Pillow),
  georeference v `crs`, přesně na obálce: šířka = `round((maxx − minx) / res)`, výška obdobně, řádek 0 nahoře
  (= `maxy`); velikost buňky = obálka / počet buněk (u obálky, která není násobkem `res`, se nepatrně liší).
  Výšky v národním výškovém systému (elipsoidické zdroje převedené kvazigeoidem jako u jobu), díry pod budovami
  a vodou zalité do 250 m jako u jobu; NoData jen mimo data zdroje.
  Hlavičky: `X-Dtm-Source`, `X-Dtm-Resolution` (požadované `res`), `X-Dtm-Years`, `X-Dtm-Attribution`,
  `X-Dtm-Vertical-Datum`, `X-Dtm-Valid-Share` (podíl buněk s daty před zalitím). Textové hodnoty jsou UTF-8
  kódované procenty (`urllib.parse.unquote`), hlavičky HTTP jsou jen latin-1.
- **Průběh:** první dotaz výpočet zařadí a vrátí `202` + `Retry-After` (s) a `{"status": "pending"}`; klient
  opakuje stejný dotaz, hotový výsledek přijde z cache (`DATA_ROOT/cache/dtm_api/<klíč>/`, klíč = zdroj, CRS,
  obálka, `res`; `DTM_API_CACHE_DAYS` 30, strop `DTM_API_CACHE_MAX_GB` 2, nejdéle nepoužité pryč). Mimo data zdroje
  `404` (`reason` jako u coverage, `none` = v obálce méně než 5 % buněk s daty), výpadek zdroje `503`
  (`source_unavailable`, `timeout`, `busy` = plná fronta; chyba se pamatuje 2 min), jiná chyba `500` (10 min).
  Chybné parametry `400`, nad strop `413` (`too_large`): plocha obálky v `crs` (u coverage ve WGS84) nad `DTM_API_MAX_KM2` (výchozí 25 km² =
  největší job, Petr 2026-12-21), mřížka nad `DTM_API_MAX_PX` (4000) buněk na stranu, nebo nad strop dlaždic zdroje.
- **Limity:** nové výpočty (ne odpovědi z cache) `DTM_API_MAX_PER_HOUR` (30) za hodinu na klíč → `429`
  (`rate_limited`); souběžně `DTM_API_CONCURRENCY` (1) procesů, fronta `DTM_API_QUEUE_MAX` (10), limit výpočtu
  `DTM_API_TIMEOUT_MIN` (20). Výpočet je samostatný proces `python -m app.dtm_api <složka>` mimo frontu jobů: na běžící job
  nečeká a běží souběžně s ním, bez snížené priority (Petr 2026-12-21; `DTM_API_NICE` > 0 ji sníží), `PODKLADARNA_JOB_CRS` = CRS klienta (zdroje počítají v souřadnicích jobu), stejné cache dlaždic zdrojů jako
  joby. Zdroje stahují i model povrchu (DSM), který se zahodí – zátěž zdroje je jako u přípravy výšek jobu.
- **Slovensko** (`sk_ugkk_local`) funguje jen na ostré A (data na disku); Stavitel má volat ostrou instanci.

## SMTP a privátní joby

Checkbox **„Privátní režim generování mapy…“** vyžaduje e-mail. Job se neobjeví ve veřejném `/api/jobs`, UI neukáže náhled ani ZIP. Po `done` worker pošle plain-text e-mail s odkazem `/d/{token}` (platí `PRIVATE_JOB_RETENTION_HOURS`, default 48). Expirované privátní joby maže startup/cleanup sweep (a 410 při přístupu po splatnosti).

Env (doporučeno v `.env` vedle checkoutu / compose; necommitujte hesla).
`app.settings` a `scripts/dev.ps1` `.env` načtou automaticky (nepřepisují
**neprázdné** proměnné; prázdný compose inject se z `/data/.env` doplní).
Na NAS `docker-compose.nas-ab.yml` předává `SMTP_*` /
`PUBLIC_BASE_URL` / `FEEDBACK_TO` z host `.env` do kontejneru; alternativně
stačí `/data/.env` uvnitř volume. Od **2.2.12** Docker image při prázdném
injectu doplní výchozí SMTP relay a adresu ostré instance (`app/settings.py`) — tip/lokál bez `/.dockerenv` ne.
Bez `SMTP_HOST` (a bez Docker defaultu) selže privátní mail i
`POST /api/feedback` (502). Bez `PUBLIC_BASE_URL` job doběhne, ale e-mail
s odkazem se neodešle. Health: `mail_configured` v `/api/health`.
Po restartu tipu se u `done` privátních jobů bez „E-mail s odkazem odeslán“ mail
zkusí znovu (`retry_missed_private_mails`).

| Proměnná | Význam | Příklad |
|----------|--------|---------|
| `SMTP_HOST` | SMTP server | `smtp.example.com` |
| `SMTP_PORT` | Port | `587` |
| `SMTP_ENCRYPTION` | `starttls` / `ssl` / `none` | `starttls` |
| `SMTP_USER` / `SMTP_PASSWORD` | Auth (prázdné = IP relay) | |
| `SMTP_FROM` | From adresa | `podkladarna@example.com` |
| `SMTP_FROM_NAME` | From jméno | `OB podklady` |
| `PUBLIC_BASE_URL` | Absolutní URL instance (bez `/`) | `https://podkladarna.example` |
| `PRIVATE_JOB_RETENTION_HOURS` | Platnost odkazu | `48` |
| `FEEDBACK_TO` / `OWNER_EMAIL` | Příjemce zpětné vazby z webu | `provozovatel@example.com` |
| `MAX_FEEDBACK_PER_IP_HOUR` | Rate limit zpětné vazby / IP | `5` |

Rychlý test SMTP (mockuje se v pytest; živý send):

```powershell
$env:SMTP_HOST='smtp.example.com'
$env:SMTP_PORT='587'
$env:SMTP_ENCRYPTION='starttls'
$env:SMTP_FROM='podkladarna@example.com'
$env:SMTP_FROM_NAME='OB podklady'
python -c "from app.mail import send_mail; send_mail('vas@email.cz', 'Podkladárna SMTP test', 'Funguje.')"
```

