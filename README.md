# Podkladárna · Omapic

Webová služba, která z otevřených dat vygeneruje podklad pro kreslení orientační mapy (sprint, les, MTBO).
Na mapě vyberete výřez a měřítko, za chvíli stáhnete ZIP pro
[OpenOrienteering Mapper](https://www.openorienteering.org/apps/mapper/) (a `.ocd` pro OCAD):
mapu s vrstevnicemi, vegetací, srázy, cestami, budovami a dalšími objekty v sadě symbolů ISOM / ISSprOM /
ISMTBOM, georeferencované náhledy a podkladové vrstvy (ortofoto, stínování reliéfu, OSM …).

## Vyzkoušejte online

| Služba | Adresa | Pro koho |
|---|---|---|
| **Podkladárna** – česká verze | **<https://podkladarna.kibos.link>** | Česko, česky; LiDAR ČÚZK, ZABAGED®, RÚIAN a DTM krajů |
| **Omapic** – mezinárodní verze | **<https://omapic.ulvi.app>** | další země Evropy (a USA), anglicky i česky; národní výškové modely a mapy, kde jsou volně dostupné |

Obě služby běží z téhož kódu, jazyk a nabízené země určuje konfigurace domény. Server je sdílený,
proto prosím začněte menším výřezem a jedním měřítkem. Hotové joby se drží omezenou dobu, ZIP si uložte u sebe.

> *English:* **Omapic** (<https://omapic.ulvi.app>) generates orienteering base maps (sprint, forest, MTBO)
> for OpenOrienteering Mapper and OCAD from open LiDAR, OpenStreetMap and national topographic data;
> the Czech version is **Podkladárna** (<https://podkladarna.kibos.link>). Maps you create are licensed
> CC BY 4.0 – please credit the source printed in the text file of your ZIP.

## Co dostanete

- `.omap` (OpenOrienteering Mapper) a stejnojmenný `.ocd` (OCAD) podle měřítka: sprint, les, MTBO.
  Les a MTBO i ve verzi bez vegetace (`*_novege`) jen s jistými daty, do které mapař dokreslí zeleň sám.
- Mapa je georeferencovaná v souřadnicovém systému země (Česko S-JTSK, EPSG:5514) včetně magnetické
  deklinace a grivace, podklady tak v Mapperu i OCADu sedí bez lícování.
- Podkladové vrstvy (ortofoto, stínování, katastr kde je dostupný), DXF srázů, vrstevnice a SHP z OSM.

Výstup je *pracovní podklad*, ne hotová mapa: data nejsou dokonalá a vegetace je výška a hustota porostu
z LiDARu, ne průběžnost. Kresbu doladí mapař v Mapperu a v terénu.

## Zdroje dat

- **OpenStreetMap** je základ kresby (cesty, budovy, vodstvo, plochy). Kreslí se plnohodnotně i bez dalších zdrojů.
- **Výšková data (LiDAR)** dávají reliéf a výšku porostu: v Česku DMR 5G + DMP OK z ČÚZK, v dalších zemích
  národní modely terénu a povrchu.
- **Národní polohopis a technické mapy** kresbu z OSM doplňují: v Česku ZABAGED®, RÚIAN a DTM krajů (DMVS),
  v dalších zemích obdobné velkoměřítkové mapy tam, kde jsou volně dostupné.
- Přehled zdrojů, licencí a stavu po zemích: **[docs/zdroje-dat.md](./docs/zdroje-dat.md)**
  (generováno z registru `configs/data_sources.yaml`), seznam zemí: `configs/countries.yaml`.

Volně inspirováno [Karttapullautinem](https://github.com/karttapullautin/karttapullautin) a
[mapant.net](https://mapant.net/); pipeline jde vlastní cestou (vegetace z hustoty LiDAR odrazů, srázy a skály
z DMR, vrstevnice GDAL).

## Vstup a presety

Výřez se vybírá na mapě. Výchozí stropy plochy: v 1:7500 vždy 15 km², les bez MTBO 15 km², MTBO v 1:10 000 a 1:15 000 20 km², sprint 4 km². Absolutní strop je 25 km².

- Sprint 1:4000 · 2 m / 2,5 m
- Lesní 1:7500 / 1:10 000 · 5 m
- MTBO 1:10 000 / 1:15 000 · 5 m

## Sady symbolů

Lesní a sprintové mapy používají sady **ISOM 2017-2 (Revize 6)** a **ISSprOM 2019-2 (Revize 6)** vycházející
z oficiálních OCAD sad, MTBO **ISMTBOM 2022**; české i anglické názvy symbolů
(`configs/oom/`, generuje `scripts/build_symbol_sets.py`). Postup přegenerování: **[DEV.md](./DEV.md)**,
původ a licence: **[LICENSES.md](./LICENSES.md)**.

## Vlastní provoz

Pro běžné použití stačí webové služby výše. Kdo chce službu provozovat sám nebo na ní vyvíjet, může ji
spustit lokálně z Docker image (obsahuje PDAL, GDAL i OpenOrienteering Mapper CLI):

```bash
cp .env.example .env
docker compose up -d --build   # pak http://localhost:8672
```

Konfigurace je popsaná v `.env.example`, vývoj a testy v **[DEV.md](./DEV.md)**, provoz se dvěma
instancemi v **[DEPLOY.md](./DEPLOY.md)**.

## Licence a uvedení zdroje

**Kód** je pod **[MIT](./LICENSE)** (© 2026 Petr Janeček).

**Vygenerovaná mapa** (`.omap`, `.ocd`, PNG / GeoTIFF, DXF, SHP) je pod
**[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/deed.cs)**. Při tisku, závodě, publikaci
nebo sdílení mapy **uveďte zdroj** – přesný řádek je v textovém souboru v ZIPu, v poznámce mapy
(Mapa → Poznámky) i na stránce `/licence`:

- Česko: `Podklad: Podkladárna · ČÚZK · OSM, [rok]`
- další země (Omapic): `Base map: Omapic (omapic.ulvi.app) · <národní zdroje> · OSM, [year]`

`[rok]` je rok aktuálnosti použitých dat; nevíte-li ho, stačí rok vytvoření mapy. Použitá data mají
vlastní licence (ČÚZK CC BY 4.0, OpenStreetMap ODbL, národní poskytovatelé podle země), přehled je
v **[LICENSES.md](./LICENSES.md)** a [docs/zdroje-dat.md](./docs/zdroje-dat.md).
