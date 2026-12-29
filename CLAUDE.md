# CLAUDE.md — Podkladárna

## Co je tento projekt

Podkladárna je webová služba pro generování orientačních podkladů z ČÚZK LiDAR (DMR 5G + DMP OK) a ZABAGED. Výstupem je ZIP pro OpenOrienteering Mapper (`podkladarna_output.zip`).

- Backend: Python / FastAPI, vstupní bod `app.main:app`
- Frontend: statické soubory ve `web/`
- Geoprocessing: PDAL, GDAL, vlastní pipeline pro vegetaci, srázy a DEM
- Kontejnerizace: Docker / Docker Compose
- Testy: pytest v `tests/`, end-to-end smoke test `scripts/smoke_e2e.py`
- CI: GitHub Actions — `test.yml` (testy), `docker.yml` (build a push image do GHCR)

## Načítání kontextu

- Při navazování zjisti `git status` a rozsah změn; rozliš vlastní změny od cizí rozpracované práce.
- Začni konkrétním zadáním a cíleným hledáním symbolů (Grep), čti jen potřebné části souborů.
- `DEV.md`, `DEPLOY.md`, `TODO.md` čti jen pro konkrétní otázku, ne preventivně. Již načtený obsah nečti znovu.
- Nečti celé datové soubory, rozsáhlé logy ani celý repozitář; použij souhrn, výběr nebo skript.
- Úspora kontextu neruší bezpečnostní a doménová pravidla; chybějící důkazy cíleně doplň.

## Pravidla pro agenta

- Komunikuj česky se správnou diakritikou; commit zprávy také česky (prefix `docs:`, `fix:`, `feat:` apod.).
- Před úpravou si přečti relevantní soubory a krátce řekni plán; u drobnosti stačí jedna věta.
- Zachovávej stávající strukturu projektu, styl kódu a pojmenování. Dělej malé, cílené diffy.
- Nedělej rozsáhlý refaktoring bez výslovného souhlasu. Nesouvisející problémy neopravuj, jen je stručně zmiň, jsou-li podstatné.
- Nikdy necommituj tajemství, přihlašovací údaje ani lokální data.
- Před commitem spusť relevantní testy (viz „Vývoj a testy"); celou sadu před PR.
- Při změnách kódu a opravách chyb zvyš `APP_VERSION` v `app/settings.py` jednou za dokončenou logickou změnu (viz „Verze a Novinky"); u dokumentace ne.
- Lokalizace (`app/i18n.py`, katalogy `configs/i18n/*.json`): nový text pro uživatele webu = klíč v `cs.json` i `en.json` se stejnými `{proměnnými}` (HTML `{{t:klic}}` escapovaně, `{{h:klic}}` s HTML pro texty stránky `web.page.*`; `app.js` `t("klic")`). Hláška API / odpovědi pro uživatele = `i18n.Msg("api.…", **param)` (jako `str` česky, handler ji přeloží podle jazyka stránky a přidá `code`); celé stránky v jazyce ve `web/<jazyk>/`. Log jobu se zapisuje česky (web z něj parsuje průběh, `source_gate` výpadky); na webu v jiném jazyce (Omapic) ho `GET /api/jobs/{id}/log` překládá až při čtení šablonami řádků v `app/log_i18n.py` (`line` přeložený, `src` původní; nová / změněná česká hláška pro uživatele = pravidlo v `RULES`, jinak zůstane česky; Podkladárna beze změny). Návrh: `/mnt/project-files/evropa-data/lokalizace-navrh.md`.

### Jen se souhlasem Petra

- Spouštět `./update-nas-ab.sh` na ostré A (VM na Proxmoxu pve1) nebo na NAS, spouštět GitHub akci „Promote to stable“; do produkce (pve1, NAS) nesahat vůbec.
- Mazat data, joby, cache nebo Docker image.
- Měnit DNS, router, Synology reverse proxy, certifikáty nebo firewall.
- Měnit produkční `.env`, SMTP údaje nebo secrets (ani `.env` lokálně nepřepisovat).
- Měnit Dockerfile, `docker-compose*.yml`, deploy skripty ani GitHub Actions bez vysvětlení dopadu.
- Publikovat novou Docker image bez úspěšných testů.
- Měnit schéma SQLite databáze nebo formát uložených jobů bez migračního plánu.
- Mergovat PR, který mění `configs/source_fixes.yaml` (merge = nasazení opravy na ostrou A hlídačem); merguje jen Petr, review agent ho jen zreviduje.

## Dělba práce (agenti)

Agenti jsou v `.claude/agents/` (každý má `maxTurns` a nízký/střední `effort`). Pouhá existence agenta není důvod ho spustit. Výchozí tok: **jeden implementátor → cílené testy → stručné předání → commit**.

### Hlavní agent

- Zvol jednu cestu: úkol vyřeš sám, nebo ho deleguj jednomu implementátorovi. Neimplementuj paralelně totéž, co jsi delegoval.
- Před delegováním načti jen kontext nutný pro přesné zadání; nedělej analýzu, kterou subagent zopakuje.
- Výsledek ověř přiměřeně riziku (shrnutí, rozsah diffu, doložené testy), neopakuj automaticky celý postup subagenta.
- Verzi (`APP_VERSION`) zvyšuje jednou za logickou změnu; subagent jen na výslovné zadání.

### Role

- `junior-dev` (Sonnet) — výchozí implementátor: opravy, menší funkce, testy, UI. Testuje sám, takže `test-runner` k němu nepatří.
- `test-runner` (Haiku) — jen když testy neběžely u implementátora, nebo na samostatný testovací úkol.
- `opus-advisor` — jedna konkrétní návrhová nejistota (pipeline, API, formát jobů, geometrie), ne automatický plánovač.
- `opus-expert` — pouze DIAGNÓZA prokázaného algoritmického problému (nemá Edit/Write); opravu provede `junior-dev`.
- `opus-reviewer` — rizikové změny (pipeline, API, formát jobů, ZIP/cesty, souběh) nebo výslovně vyžádané druhé oči. Drobnosti a dokumentace bez review.

### Rozhodovací pravidla a rozpočet

- Drobnost, dokumentace, běžné UI, lokální oprava: bez Opusu.
- Nejasný algoritmus: krátká konzultace NEBO expertova diagnóza → implementátor; ne obojí automaticky.
- Za úkol nejvýše jedno volání Opus role, jen při prokázané nejistotě. Poradce/expert + následný reviewer v jednom úkolu jen s výslovným souhlasem Petra (nebo je-li předem schválen v zadání). Nutné review se nesmí tiše přeskočit; bez něj změnu neoznačuj za hotovou.
- Zadání Opus roli obsahuje konkrétní soubory/funkce, reprodukci a otázku; agent nezjišťuje kontext plošným čtením.
- Po dvou neúspěšných opravných iteracích stejného problému zastav a předej zjištění, hypotézy a překážku; další pokus jen s novým schváleným postupem.
- Subagenti nespouštějí další subagenty a necommitují, pokud to zadání výslovně nevyžaduje.
- Souběžní writeři nesmějí měnit stejné soubory.

### Předání

- Zadání obsahuje cíl, relevantní cesty, omezení, dosavadní zjištění a podmínku dokončení; ne celou historii ani kopie velkých souborů.
- Výstup subagenta do ~10 bodů: co se změnilo, výsledek testů, rizika. Rozsáhlé výstupy do souboru, vracej souhrn.
- Úsporné pokyny nejsou důvod zamlčet zásadní nález.

## Struktura repozitáře

- `app/` — FastAPI backend, business logika, pipeline
- `web/` — frontend, statické soubory a UI
- `configs/` — konfigurace aplikace
- `scripts/` — vývojové, testovací a pomocné skripty
- `tests/` — pytest testy
- `testdata/` — malá testovací data pro lokální e2e test
- `deploy/` — konfigurace pro Synology / nginx
- `Dockerfile` — produkční image včetně PDAL, GDAL a Mapper CLI
- `docker-compose.yml` — obecný compose
- `docker-compose.dev.yml` — lokální vývojový stack
- `docker-compose.nas-ab.yml` — A/B compose pro Synology NAS: A ostrá (`podkladarna`, port 8672, `:stable`, `./data`) a B test (`podkladarna-test`, port 8673, `:latest`, `./data-test`)
- `update-nas-ab.sh` — aktualizace A/B (`test` | `stable` | `both`); běžící job nepřeruší (`.deploy-drain`, čeká na `restart_safe: true` v `/api/health` a žádný proces jobu v `docker top`; neodpověď aplikace není volno), `--force` restart hned
- `nas-lib.sh` — sdílené funkce pro NAS deploy
- `.github/workflows/` — GitHub Actions (`test.yml`, `docker.yml`, `promote-stable.yml` — ruční přetagování `:latest` → `:stable`)
- `DEV.md` — podrobný vývojový workflow; sekce „Ladění na testovací verzi B a dohledání DTM objektu podle ID“ (pt.kibos.link, `data-test\jobs`, cache a stahování DTM balíků)
- `DEPLOY.md` — podrobný postup nasazení a provozu na NAS

## Vývoj a testy

Předpoklady: Windows + PowerShell, nainstalovaný QGIS v `C:\QGIS` (kvůli `proj.db`, viz níže).

### Testování — cíleně, celá sada až před PR

Z kořene repozitáře (závislosti: `python -m pip install -r requirements.txt -r requirements-dev.txt`, instaluj jen na žádost):

```powershell
python -m pytest tests/test_x.py -k "název" --tb=short -q   # při vývoji
python -m pytest tests/ --tb=short -q                       # celá sada: před PR / na zadání
```

- Začni nejmenším relevantním testem nebo výběrem `-k`; celý soubor, pokud odpovídá rozsahu změny. Soubory jsou pojmenované po modulech (`test_vegetation_*`, `test_cliff*`, `test_oom_*`, `test_api.py`, `test_worker.py` …).
- Jeden vlastník běhu testů; ostatní přebírají příkaz a výsledek. Testy opakuj jen po změně relevantního kódu nebo při konkrétní pochybnosti.
- Reportuj souhrn a relevantní traceback, ne celé logy. Při chybě prostředí uveď příčinu, neopakuj stejný příkaz beze změny podmínek.
- E2E a Docker (`dev.ps1 up`, `dev.ps1 e2e`) jen u změn pipeline, Dockerfile nebo závislostí.
- U změn skládání mapy (ořezy, dotazy proti zónám celé mapy) před PR pusť proti běžící instanci (`dev.ps1 run` nebo `dev.ps1 up`) škálovací test `python scripts/scaling_check.py` (vnořená území 0,5 / 1 / 2 km², limit 20 min, exponent růstu ≤ 1,3; sprint `--preset sprint_2m --map-scale 4000`). Kvadratický růst se ukáže už na malém území.
- Sada nemá bobtnat: jedno pravidlo kresby = jeden test. Nový případ téhož pravidla přidej jako řádek do existující tabulky (`pytest.mark.parametrize`), ne jako novou funkci. Když Petr pravidlo změní nebo zruší, test uprav nebo smaž, nepřidávej další vedle.
- Scénářové testy kresby ověřují vlastnosti (nakresleno / vynecháno, symbol, napojení, přibližná plocha), ne přesné souřadnice, které se mění s laděním.

### Pomocné příkazy

```powershell
.\scripts\dev.ps1 test         # pytest
.\scripts\dev.ps1 run          # uvicorn bez reload, vhodné pro smoke / dlouhé joby
.\scripts\dev.ps1 run-reload   # uvicorn s reload, jen krátký UI vývoj bez běžícího jobu
.\scripts\dev.ps1 up           # docker compose dev
.\scripts\dev.ps1 smoke        # fake upload přes API
.\scripts\dev.ps1 e2e-upload   # upload testdat
.\scripts\dev.ps1 e2e          # celá pipeline s testdaty
.\scripts\dev.ps1 all          # pytest + docker + e2e
```

### Lokální Docker

```powershell
docker compose -f docker-compose.dev.yml up --build
```

Lokální adresa: `http://localhost:8672`

Při e2e testu v Dockeru neukládej změny kódu uprostřed běžícího jobu, protože dev compose používá automatický reload.

### Důležité prostředí PROJ / GDAL

Pro QGIS nástroje a EPSG:5514 je nutné použít QGIS `proj.db`, nikoli starší `proj.db` z pip pyproj. Skript `scripts/dev.ps1` i `app.tool_env.apply_local_gis_env()` to nastavují automaticky.

Pokud se nástroje spouštějí mimo skript:

```powershell
$env:PROJ_DATA = 'C:\QGIS\share\proj'
$env:PROJ_LIB = $env:PROJ_DATA
$env:PATH = $env:PATH + ';C:\QGIS\bin'
```

### Diagnostika

```powershell
# pytest podrobněji
python -m pytest tests/ -v --tb=short

# lokální Docker log
docker compose -f docker-compose.dev.yml logs -f

# log jobu přes API
curl http://127.0.0.1:8672/api/jobs/<id>/log
```

```bash
# log na NAS
docker compose -f docker-compose.nas-ab.yml logs --tail=100 podkladarna
```

## Verze a Novinky

- Verze aplikace je `APP_VERSION` v `app/settings.py` (formát `MAJOR.MINOR.PATCH`).
- Při každé změně kódu včetně oprav chyb zvyš verzi (patch, např. `2.8.1` → `2.8.2`). Čistě dokumentační úpravy (CLAUDE.md, DEV.md, DEPLOY.md apod.) verzi nezvyšují.
- U velké změny zvyš minor o jedna a patch vynuluj (`2.8.2` → `2.9.0`). Zda jde o velkou změnu, posuzuje agent odhadem (nová funkce, změna výstupu pipeline, výrazné zrychlení apod.).
- Box „Co je nového" na webu: `configs/whats_new.yaml` je generovaný CI z git logu — neupravuj ho ručně. Ruční milníky jsou v `configs/whats_new_milestones.yaml`; zapisuj sem jen významné změny z posledního období, ne drobnosti.
- PR s viditelnou změnou pro uživatele (nová země nebo zdroj, změna kresby, nová volba) přidá do `configs/whats_new_milestones.yaml` záznam „Verze X.Y – …“ česky i anglicky (`title_en`) se `scope`: `cz` jen česká doména (DTM, ZABAGED, kresba jen v Česku), `intl` jen Omapic (země, změny jen mimo Česko), bez scope obě. Krátce, srozumitelně pro uživatele, bez interních detailů. Související změny slučuj do jednoho záznamu. Test `test_milestones_file_is_valid_and_current` selže, když nejnovější záznam zaostává o víc než 8 minor verzí.

## Rodina projektů (Stavitel, O-Hra, Mapař = anglicky OMapper, Roznos)

- Společný seznam `configs/related_projects.yaml` a vzhled `web/static/family.css` mají zdroj tady, ostatní weby si je kopírují
  (Petr 2026-12-23, Podkladárna má hlavní slovo). Do `family.css` nepatří nic jen pro Podkladárnu, to jde do `style.css`.
- Připomínky ostatních projektů chodí jako zpráva „Rodina: …“ koordinátorovi (záloha issue); před změnou vzhledu, která se jich dotkne, je nech vyjádřit.
  Pravidla: `docs/rodina-projektu.md`.

## Ostré prostředí

- Veřejná adresa: `https://podkladarna.kibos.link`
- Hosting ostré A (od 2026-11-07): VM na Proxmoxu `pve1` (jiná lokalita než NAS), Debian 13 + Docker (IP a síť v soukromé poznámce `/mnt/project-files/provoz-soukrome/ostra-a-sit.md`), složka `/opt/podkladarna/` (stejné `docker-compose.nas-ab.yml`, `update-nas-ab.sh`, `nas-lib.sh`, `.env`), data `./data` (cache `./data/cache` na vlastním disku, bez zálohy)
- Provoz A: Internet → Cloudflare (Origin Rule přepíše port na 8672, SSL Flexible pro hostname) → router (port 8672 jen z rozsahů Cloudflare) → VM `:8672` → Docker kontejner `podkladarna`
- Firewall: Proxmox (Datacenter + VM: správa jen z LAN a VPN, 8672 z rozsahů Cloudflare – statický IPSet, aktualizovat ručně) a router; podrobnosti v soukromé poznámce
- Interní port kontejneru: `8672`
- Návody pro Petra na ostrou A (Petr 2026-11-15): ve VM není `sudo` → začít `su -` a příkazy psát bez `sudo`; vždy uvést, zda jde o hostitele pve1 (`qm`, `zfs`, `lvs`) nebo o VM (`/opt/podkladarna`); krátké bloky s komentářem, co má vyjít (diagnostika → oprava → ověření `curl … :8672/` = 200), u nevratných kroků varování a záloha.
- Test B zůstává na Synology NAS: `https://pt.kibos.link` → `127.0.0.1:8673` (kontejner `podkladarna-test`, data `./data-test`), image `:latest`; NAS složka `/volume1/docker/podkladarna/`, kontejner ostré A na NAS zůstává zastavený jako záloha pro rollback
- Docker image: `ghcr.io/pjanecekatlangmaster/podkladarna` (soukromý balíček – pull potřebuje přihlášení ke GHCR) — ostrá A `:stable`, test B `:latest`
- Perzistentní data: `./data` vedle compose, uvnitř kontejneru `/data` (`podkladarna.db`, `origin_salt` – nemazat, `jobs/`)

## Release proces

Agent dělá kroky 1–7, ověření na B a Promote (od kroku 8) dělá Petr.

1. Vytvoř feature větev z aktuálního `master`.
2. Proveď změny, zvyš `APP_VERSION` (kromě čistě dokumentačních změn) a lokálně spusť `python -m pytest tests/ -v`.
3. Pro změny pipeline, Dockerfile nebo závislostí navíc `.\scripts\dev.ps1 up` a `.\scripts\dev.ps1 e2e`. U změn s vizuálním dopadem na mapu nabídni Petrovi lokální otočku s `.omap` (viz „Ověření novinky").
4. Commitni změny a pushni větev do GitHubu.
5. Vytvoř Pull Request do `master`.
6. Po merge do `master` workflow `docker.yml` sestaví a publikuje `ghcr.io/pjanecekatlangmaster/podkladarna:latest`; test B (`pt.kibos.link`) si ho bere cronem (`update-nas-ab.sh test --if-idle`, jen když neběží job).
7. Zkontroluj, že Actions workflow je zelené.
   Bez Actions (vyčerpaný kredit): testy před mergem na head SHA PR v cloudu nebo lokálně, výsledek (počet prošlých, SHA) do PR, review agent je spustí znovu; po mergi `.\scripts\release.ps1` (nebo `scripts/release.sh` ve WSL) na vývojovém PC (push `:latest` + `:<sha>`), Promote `.\scripts\promote-stable.ps1` (viz `DEPLOY.md` §2).
8. (Petr) Ověř změnu na testu B (`https://pt.kibos.link`).
9. (Petr) Spusť GitHub akci „Promote to stable“ (`.github/workflows/promote-stable.yml`, přetaguje `:latest` → `:stable`; bez Actions `scripts/promote-stable.ps1` / `.sh`). Ostrá A na pve1 si nový `:stable` vezme sama cronem do 5 minut (`update-nas-ab.sh stable --if-idle`, počká na doběhnutí jobu). Ručně hned:

```bash
cd /opt/podkladarna
./update-nas-ab.sh stable
```

10. (Petr) Ověř funkčnost ostré A na pve1, očekávaný výsledek je `200`, a verzi v patičce webu:

```bash
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8672/
```

## Kde se co spouští (Docker, pve1 a NAS)

- **Vývojový stroj (Windows):** tady je repozitář. `dev.ps1 up` / `dev.ps1 e2e` staví image z lokálního pracovního stromu (`docker-compose.dev.yml`) a zkouší tedy kód z aktuální větve. Je to volitelná kontrola před mergem; nutná je jen u změn pipeline, Dockerfile nebo závislostí (viz „Release proces").
- **pve1 (ostrá A) a NAS (test B):** repozitář se tam nestahuje. Běží jen hotový image `ghcr.io/pjanecekatlangmaster/podkladarna` sestavený workflow `docker.yml` po mergu do `master` (kopíruje se `configs/`, `app/`, `web/`): test B z `:latest`, ostrá A z `:stable` (po akci „Promote to stable“). Na pve1 ani na NAS se proto nikdy nezkouší kód z větve ani se tam nespouští `dev.ps1`; po `update-nas-ab.sh` se jen ověřuje nasazený image (health `200`, testovací job, log jobu, stažený ZIP).
- Agent proto při předávání pokynů „co pustit" vždy rozlišuje: před mergem = vývojový stroj, po mergu = test B (automaticky) a po Promote ostrá A na pve1 (cron do 5 min nebo `./update-nas-ab.sh stable` + ruční ověření podle `DEPLOY.md`).

## Ověření novinky: lokální otočka, nebo až po nasazení

U změn, jejichž výsledek se pozná jen na mapě (pipeline, symboly, geometrie, vegetace, srázy, DEM), se Petra před mergem zeptej, zda chce:

- **lokální otočku** — agent na vývojovém stroji z testdat (případně z dat zadaných Petrem) vygeneruje `.omap` / ZIP, uloží ho do session složky mimo git a předá cestu; Petr ho otevře v Mapperu a zkontroluje. Může ušetřit hodně času, než se chyba dostane do produkce;
- **ověření až po nasazení** — Petr změnu zkontroluje na ostrém podle `DEPLOY.md`.

Neptej se u drobností, dokumentace a změn bez vizuálního dopadu. Lokální otočka je výchozí doporučení u větších změn výstupu; spouštěj ji až po souhlasu, protože pipeline může trvat dlouho (e2e a Docker viz „Vývoj a testy").

## Nasazení A (pve1) a B (NAS) (dělá Petr)

Stejné `docker-compose.nas-ab.yml` a `update-nas-ab.sh` běží na dvou strojích: ostrá A na pve1 v `/opt/podkladarna` (cron `update-nas-ab.sh stable --if-idle` každých 5 min, `synowebapi` tam není a stop jde přes docker), test B na NAS (cron `update-nas-ab.sh test --if-idle`). Podrobně `DEPLOY.md` §0 a §9. `update-nas-ab.sh` na NAS:

```bash
cd /volume1/docker/podkladarna
sudo ./update-nas-ab.sh test            # B (pt.kibos.link, :latest) – výchozí
sudo ./update-nas-ab.sh stable          # A (podkladarna.kibos.link, :stable)
sudo ./update-nas-ab.sh both
sudo ./update-nas-ab.sh test --if-idle  # pro cron (čekání na doběhnutí jobu je výchozí i ručně)
```

- stáhne nový image a znovu vytvoří jen vybranou službu (druhá běží dál),
- kontejner s novým image nejdřív zastaví přes Synology API (jako Stop v Container Manageru), pak `up -d`,
- čeká na odpověď `200` na příslušném portu,
- nepřepisuje host `.env`.

Tok: merge do `master` → `:latest` → B na NAS (cron) → ověření → „Promote to stable“ → A na pve1 (cron, nebo ručně `./update-nas-ab.sh stable`).
Rollback A: na pve1 v `.env` `IMAGE_TAG_A=<sha tag nebo digest>` a `./update-nas-ab.sh stable` (pozor, cron pak drží tento tag); před větší změnou snapshot VM `qm snapshot <VMID> pred-stable-<datum>` na pve1. Nouzově lze A spustit i na NAS (zastavený kontejner `podkladarna`) a vrátit Origin Rule / DNS v Cloudflare.

Ruční test po deployi (job s testovacími daty, preset např. Sprint, stažení ZIP a otevření v OpenOrienteering Mapperu, u SMTP e-mail s odkazem) je popsán v `DEPLOY.md`.

## Důležité poznatky (DTM, MTBO, test B)

- **Testovací B verze** (`https://pt.kibos.link`, data na NAS ve sdílené složce `docker\podkladarna\data-test\jobs\`) se aktualizuje z `master`
  (`:latest` → `update-nas-ab.sh test`, cron jen když neběží job). „Push do testu“ = commit + push do `master`. Jak dohledat job, bbox a DTM balíky: `DEV.md`.
- **Zpevněný povrch v lese a MTBO je jedna plocha** (2.37.0, `app/pipeline/paved_surface.py`, `UNIFIED_PAVED`; návrh a diagnóza
  Barrandov 2026-10-26): koridor silnice, velká parkoviště a (MTBO) široké chodníky z DTM, OSM plochy a ZABAGED `OstatniPlochaVSidlech`
  i `ParkovisteOdpocivka` jdou jako prvky (kind `paved_dtm` / `parking` / `pedestrian_area`) do `build_paved_network`; výplň 501.1 i okraj
  (les 501.2, MTBO 501.100 – 501.2 je v ISMTBOM pozůstatek) vznikají z téže cache (`paved_network_feats`). Okraj kreslí až
  `build_paved_edge_parts` v `package_oom` nad hotovými čarami (`path_clearance.drawn_path_bands`): vynechá se v ústí = půlka výplně
  symbolu silnice (`symbol_fill_width_mm`, okraj končí na okrajové lince 502.x) a tam, kde čára vede souběžně s okrajem blíž než
  `LINE_MIN_GAP_MM`; u souběžné silnice se výplň dotáhne k vnější hraně její okrajové linky (`road_fill_strips`, 2.39.6), kus okraje
  pod 0,8 mm mezi ústími se nekreslí (`EDGE_PIECE_MIN_MM`). Plocha silnic z DTM se kreslí jen u **složitých křižovatek** (2.38.0, `app/pipeline/junction_areas.py`: shluk uzlů
  OSM silnic od třídy residential do 30 m s ostrůvkem ≥ 20 m² v ploše silnic z DTM, kruhovým objezdem nebo ≥ 4 jednosměrnými pásy od
  tertiary; Petr: jednoduché křižovatky čarami, napojení dělá OOMapper); jinde je silnice čára podle šířky. Od 2.45.0 (Petr 2026-10-28,
  ošklivé přechody plochy na čáru kolem objezdu na Lamačově) se plochou nekreslí kruhové objezdy (`ROUNDABOUT_AREAS = False`);
  plocha složité křižovatky bez objezdu nese detail z DTM a od 2.46.0 zůstává (`junction_areas.ROAD_AREAS = True`, `False` = les
  a MTBO kreslí silnice jen čarou, `corridor_geometry_for` vrací None). **Rozdělená vozovka**
  (`app/pipeline/dual_carriageway.py`): dva protisměrné jednosměrné pásy téže silnice s osami do 1,31 mm mapy souvisle ≥ 100 m kreslí
  jeden symbol 502.0 po střední ose (příprava OSM ukládá `osm_paths/oneway_roads.geojson`; starší joby bez něj kreslí pásy zvlášť).
  Kusy čar téhož symbolu se spojují i přes křižovatky (`_join_through_junctions`, nejpřímější pokračování do 45°). Metriky otoček
  (vynechané úseky okraje, dvojitý okraj, úlomky) jsou ve scratchpadu vlákna, mapy v `local_test\otocka_D2x_*`. Záložní režimy:
  `UNIFIED_PAVED = False` (2.35.4), `JUNCTION_AREAS = False` (koridor podle šířky).
- **MTBO používá DTM** (`MTBO_USE_DTM = True` v `app/pipeline/dtm_import.py` od 2.33.0, `mtbo_dtm_off`): koridor silnice (jen do 10 m od osy
  silnice), chodníky od 0,5 mm, parkoviště od 300 m², schodiště, budovy, ploty a šířky cest z DTM – vše s prahy čitelnosti v měřítku. `False` vrátí kreslení z ZABAGED / OSM.
  LES bere z DTM budovy, ploty (včetně výplně oplocení olivou 520), šířky cest a široké pěší plochy, sprint všechno.
  Od 2.34.0 les jako MTBO kreslí i koridor silnice a parkoviště od 300 m² z DTM (`FOREST_DTM_AREAS`, `dtm_area_preset`; les 501.1 + okraj 501.2,
  parkoviště z DTM v lese i MTBO 501.1 + 501.2). Plochy z DTM se v lese i MTBO generalizují podle mm mapy (`dtm_sidewalks.generalize_area`:
  zálivy do 0,4 mm, výběžky do 0,3 mm, díry pod 1 mm², kusy pod 0,5 mm²; ne do budov).
  Koridor je jen jízdní pás bez chodníků (`CORRIDOR_WITH_SIDEWALKS = False`, Petr 2026-10-24 po srovnání variant), nikde užší než kresba
  silnice 502 v presetu (`corridor_min_drawn_m`); okraj se u napojení čáry silnice přeruší (`corridor_junction_omit`). Les pak nebere
  široké pěší plochy z DTM do 8 m od silnice. Záloha „silnice jen čárou“: `MTBO_ROAD_CORRIDOR = False`.
  Ploty v lese a MTBO: výplň olivou se hledá až po dedupu a propojení mezer (`fence_gap_connectors(same_line=True)` uzavře i mezeru v jedné čáře, `merge_fill_rings`).
- **Dedup chodníků v lese a MTBO je jen z OSM:** chodník i pěšina bez tagu chodníku (`SIDEWALK_DEDUP_BASES`, v lese i cyklostezka) souběžná se silnicí nebo OSM zpevněnou plochou se zahodí (celý při ≥ 70 % délky v pásu,
  jinak jen souvislé úseky ≥ 40 m). Pás se počítá ze skutečných šířek symbolů v sadě (`sidewalk_road_zone_geometry`: půlka silnice – v lese podle symbolu zvoleného šířkou z DTM – / okraje 501.2
  + půlka chodníku + `LINE_MIN_GAP_MM`, v metrech podle měřítka), ne pevných 12 m. Chodník ≥ 70 % v pásu se zahodí celý jen bez souvislého
  zbytku ≥ 30 m mimo pás (`SIDEWALK_KEEP_REST_M`, way/1451823252). Od 2.38.2 (Petr 2026-10-26) se chodník zahazuje i podél silnice, která je
  jen v DTM (plocha silnic z DTM dál než 8 m od každé OSM silnice, `dtm_only_road_geometry`; v mixed ji kreslí ZABAGED).
- **Koridor pěší zóny ze dvou souběžných linií** (`merge_parallel_pedestrian_to_areas`) vzniká jen ze zpevněných čar (OSM `surface`), ne z mostů / tunelů,
  ne přes budovy a ne z rozbíhajících se čar (průměrná šířka ≤ 12 m).
- **Zpevněné plochy v lese a MTBO jsou síť** (`build_paved_network` při sestavení mapy): OSM parkoviště, pěší zóny, area:highway, nástupiště
  a hřiště se sloučí (mezera do 3,5 m), ne přes pás silnice a ne přes plochy na mostě / v tunelu (`structure` z přípravy OSM). Silnice přes
  plochu se uvnitř nekreslí (`clip_road_in_paved`, jen průchod ≥ 6 m a dál než 2 m od hrany), menší cesty se na ploše přeruší. V lese a MTBO (výplň 501.1 + okraj 501.2)
  se okraj vynechá tam, kde by splýval se silnicí (`paved_edge_omit_zone`); parkoviště je v lese 501.1 + 501.2. Úzké parkoviště (pruh do 4,5 m), které z ≥ 60 % leží
  pod kresbou silnice + 1 m nebo k ní přiléhá dlouhou stranou (podélné stání), se s úsekem ulice slije do jedné plochy 501.1 v šířce kresby silnice s okrajem 501.2 (`merge_parking_into_road`);
  silnice se tam nekreslí. Široká parkoviště zůstávají samostatně. Navazující kusy čar se stejným symbolem se spojí (`join_line_pieces`).
  Krátká účelová komunikace (service do 60 m) ze silnice 502 na zpevněnou plochu / budovu se kreslí 502, pokud se kresba vejde mezi budovy (`service_link_indexes`); krátká service šířku z DTM nebere. Pěší plochy
  z OSM se kreslí jen tam, kde jsou široké aspoň jako kresba silnice 502 (`open_narrow_walk_areas`); užší výběžky kreslí čára cesty (DTM plochy ne – nemají čáru). Koridor ze dvou souběžných čar
  má v přípravě uloženou osu (`corridor_axes.geojson`), les a MTBO ji kreslí tam, kde úzký koridor odpadne (sprint ne).
- **Les: symbol cesty podle skutečné šířky z DTM** (`app/pipeline/dtm_widths.py`, `uses_dtm_widths`): kolmé řezy ploch `roads.json` /
  `sidewalks.json` podél OSM čáry (medián). Silnice ≥ 9 m → 502.1, ≥ 5 m → 502 (užší podle tagů), zpevněná pěšina ≥ 2,5 m → 505; pěší plochy
  z DTM širší než 0,5 mm mapy se kreslí jako zpevněná plocha a napojí do sítě. MTBO jen se zapnutým `MTBO_USE_DTM`, sprint beze změny.
- **Tunely v lese a MTBO:** OSM cesta v tunelu / s `layer < 0` delší než 40 m (`TUNNEL_MAX_DRAW_M`) se nekreslí, krátký podchod ano.
  Železnice a tramvaj ze ZABAGED se nekreslí v okolí 4 m od OSM kolejí v tunelu (`rail_tunnels.geojson` z přípravy OSM, `ZABAGED_RAIL_LAYERS`);
  od 3.22.1 i ve sprintu (Petr 2026-11-06, Barrandov) a jen kolejí téhož druhu (`RAIL_TUNNEL_KINDS_BY_LAYER`: tramvaj tramvají, trať tratí,
  metro nic – Vinohradská má metro pod tramvají na povrchu); starší joby bez druhu v `rail_tunnels.geojson` skryjí vše jako dřív.
  Od 4.26.1 (Chuchelský tunel way/4827132: osa OSM až 6 m od tratě ZABAGED) se železniční `Tunel` ZABAGED (vyplněný `kod_zelez`)
  nekreslí jako trať a jeho okolí 4 m skryje trať / vlečku ZABAGED téhož `kod_zelez` (`_zabaged_rail_tunnel_zones`), i bez OSM tunelu.
- **Malé zalomené schody v lese a MTBO** (OSM, `small_complex_steps`): navazující čáry schodů tvaru „L“ / „C“ s rozsahem do 15 m (kratší strana
  otočeného obdélníku ≥ 2 m) se nekreslí. Složitá schodiště z DTM les nekreslí už dřív (`is_complex_stairs`, sprint je kreslí plochou).
- **Plochy pod olivou v lese a MTBO** (Petr 2026-10-25, `paved_fill_outside_olive`): výplň 501.1 se o kreslenou olivu do 5 000 m² ořízne (`PAVED_FILL_OLIVE_MAX_M2`; velké areály jako ateliéry Barrandov ne), plocha
  uvnitř olivy (vstup může být povolený) zůstane jen okrajem 501.2 a oliva se nevyřízne. ZABAGED `OstatniPlochaVSidlech` se v lese a MTBO
  kreslí v síti zpevněných ploch (`zabaged_paved_areas`, `with_zabaged_paved_areas`, kind `pedestrian_area`, zdroj `zabaged`), ne 501.0
  s pevným obrysem – silnice se v ní ořízne a okraj se u silnice přeruší (Sedlčany). Smíšená stezka zasahující čárou do kresby silnice
  nebo koridoru se nekreslí (`bike_road_zone`).
- **Tvar hranic porostů 401–410** (3.1.0, Petr + mapař Martin 2026-10-29, srovnání Janov Okrouhlice a Vyšší Brod E2): `vegetation.shp`
  nese přesný obrys z rastru (`_SIMPLIFY_M = 0`), tvar dělá až `veg_smooth.smooth_area` při sestavení mapy pro všechny porosty
  v lese a MTBO: středy hran pixelů → Gauss podél obvodu s posunem bodu ≤ 1,5 m → DP → dorovnání plochy i o zaoblení křivek.
  Volba `veg_smooth`: 0 kostičky 1:1, 1 výchozí (hladký obrys kostiček, nic nemaže, plocha ±0,6 %), 2 / 3 navíc zalití zátok a ustřižení
  výběžků do 6 / 12 m. Proti ručním mapám jsou všechny stupně stejně přesné (hrana do 0,1 m stejně, IoU v tisícinách, rozhoduje
  klasifikace); dřívější výchozí 2 (DP 3 m + křivky) mazal drobnosti do 12 m a nafukoval 410 o 3–5 %. Sprint beze
  změny (`smooth_area_legacy`, `_SPRINT_LEVEL`). Metriky a výřezy: `/mnt/project-files/porosty-vyhlazeni/`.
- **Adaptivní vyhlazení vrstevnic** (3.5.0, masky 3.5.1, Petr 2026-10-31, volba jobu `contour_smooth`: od 3.7.4 výchozí 1 adaptivní (i API a starší joby bez volby), 0 „méně vyhlazení“ = původní;
  `app/pipeline/contours_adaptive.py`): vyhlazuje se DEM, ne čáry – `dem_contour.tif` = `dem_smooth.tif` + w · clip(Gauss σ' − base, ±0,3·I),
  w podle rozestupu vrstevnic na papíře (les 2–5 mm, sprint 1–2 mm), ochrana tvarů nad 0,5–1,2 m; kde w = 0, pixel bit po bitu jako dosud.
  `dem_smooth.tif` zůstává (čte ho import srázů). Metriky: `scripts/contour_smooth_metrics.py <work>`; návrh, oponentura a výřezy
  `/mnt/project-files/vrstevnice-vyhlazeni/`. Masky ze ZABAGED (`zabaged_masks`): zástavba (budovy + 10 m, parkoviště, areály)
  silněji (σ' 12 m, sprint 6 m) i v mírném svahu, ve sprintu louky / parky / sady beze změny, dráhy a valy chráněné.
- **Chodníky z DTM v přírodě** (3.6.4, Petr 2026-11-02, ID 1000194429416 Prokopské údolí: louka a les 14 000 m²): DTM vede jako
  `ChodnikPlocha` i nezpevněné lesní / polní cesty (Praha 0,7 % ploch, vzorek 20 / 20). Plocha z ≥ 50 % v přírodním krytu OSM
  (`osm_paths/natural_cover.geojson`: les, louka, travní porost, křoviny, pole, sad) bez OSM silnice, se zpevněnými čarami pod 10 % a převahou
  nezpevněných (`path_surfaces.geojson`) se nebere jako chodník (`dtm_sidewalks.drop_nature_sidewalks` v `_load_sidewalk_polygons`), kreslí OSM čára;
  bez OSM čáry zůstává. Starší joby bez souborů beze změny. Měření: `/mnt/project-files/dtm-chodnik-vada/`.
- **Cache LiDAR listů** (3.9.0, Petr 2026-11-02: celou ČR nepředstahovat, málo místa): stažený list (DMR 5G, DMP OK) se podle stáří
  znovu nestahuje, jednou za `LIDAR_VERSION_CHECK_DAYS` (30) se HEAD na OpenZU ověří novější verze (Last-Modified + velikost);
  ZIP se po rozbalení maže, LAZ zůstává. První výřez v listu vyfiltruje celý list do `lidar_sheet_crop/<list>/<recept>/full_<zdroj>`,
  další výřezy se ořezávají z něj. Strop `LIDAR_CACHE_MAX_GB` (250) maže po přípravě LiDARu nejdéle nepoužité listy a AOI ořezy (`prune_lidar_cache`).
- **Stání pod kresbou silnice** (3.12.4, Petr 2026-11-02, Černokostelecká Říčany): stání, které kresbu nejbližší silnice přesahuje
  méně než `PARKING_ABSORB_MM` (0,15 mm), a osamělé krátké stání (průmět pod `PARKING_ISOLATED_MM` 3 mm) se v lese a MTBO neslévá
  s ulicí a nekreslí – pohltí ho čára (`merge_parking_into_road`). Slití po kusech stání pod 502.1 rozsekalo ulici na plochy
  s příčnými okraji. Mezery mezi slitými úseky do 2 mm zacelí `_bridge_parking_gaps` (3.9.1). Další krok (úseky ulice mezi
  křižovatkami) a srovnání návrhů: `/mnt/project-files/ulice-jako-celek/`.
- **Ulice se stáním jako celek** (3.17.0, Petr 2026-11-06 varianta A, `app/pipeline/street_profile.py`, `STREET_PROFILE`): v lese a MTBO
  o ploše ulice nerozhoduje každý kus stání (`merge_parking_into_road` po kusech je záloha `STREET_PROFILE = False`), ale profil podél osy:
  kolmé řezy po 1 m, přesah stání (OSM pruhy + parkoviště z DTM; plocha silnic z DTM jen do 20 m od potvrzeného stání) za kresbu čáry.
  Plocha jen kde přesah ≥ 0,3 mm souvisle ≥ 5 mm (mezery do 4 mm zacelit, hystereze 0,6), pruh konstantní šířky (medián), kolmé konce;
  jinak stání pohltí čára. Dřív se s DTM stání vedené jako malé parkoviště ztratilo úplně. Měření a výřezy `/mnt/project-files/ulice-stani/`.
- **Měření napojení silnic** (3.13.2, revize skládání silnic Petr 2026-11-05, `app/pipeline/road_graph.py`): les a MTBO
  zapíšou do logu jobu řádek „Silnice: napojení v křižovatkách …“ – graf OSM silnic z neoříznutého `paths_osm` (uzel = sdílený
  bod, i „T“ na průběžné čáře), díry (kreslené rameno bez napojení, mimo plochu) a ústí proti pravidlu (výplň do výplně, černá
  na okraj, na černou k ose). Kresbu nemění. Úpravy napojení silnic ověřuj těmito čísly před / po
  (`build_osm_path_parts(..., road_report={})` + `connection_report`). Revize a návrh: Claude Doc „Revize skládání silnic v lese
  a MTBO“, data `/mnt/project-files/silnice-skladani/`.
- **Statistika původu jobů** (3.14.0, Petr 2026-11-05): tabulka `job_origin` v `podkladarna.db` (čas, API / privátní,
  preset, typy map, bbox, konečný stav; IP, síť /24 a e-mail privátních jen jako HMAC značky se solí `origin_salt` vedle DB) přežije úklid jobů, maže se po `ORIGIN_RETENTION_DAYS` (365).
  API ani web ji nečtou; přehled ostré A na pve1 `docker exec podkladarna python -m app.origin_stats [od] [do]` (test B na NAS `sudo docker exec podkladarna-test …`).
  Na webu se o ní nepíše (Petr 2026-11-07: logy serveru jsou běžné).
- **Statistika použití v patičce** (3.25.0, Petr 2026-11-07): tabulka `usage_totals` v `podkladarna.db` (součty, nikdy se nemaže)
  a sloupce `usage_counted`, `build_seconds`, `output_bytes`, `source_bytes`, `downloads` v `job_origin`. Job se započítá jednou
  na konci běhu (`db.record_job_usage` z `build_stats.json`), joby dokončené starší image dopočítá start (`init_db`); stažení ZIPu
  `db.record_download`. Patička: mapy (podle `build_stats` maps, jinak `map_types`), zadání, hodiny výpočtu, zpracované podklady,
  stažení. `SHOW_USAGE_STATS` = `auto` / `1` zobrazit (od 3.32.1 i na testu B, s vlastními čísly a označením „Testovací verze“) / `0` nikdy; výpis i v `python -m app.origin_stats`.
  Od 3.32.0 (Petr 2026-11-12) box „Podkladárna v číslech“ v hlavičce jen na počítači (≥ 1101 px, `loadUsageBox` z `GET /api/usage_stats`):
  součty z `usage_totals` (i soukromé joby; nově `area_km2` z bbox, jednou dopočítaná z `job_origin`), za 30 dní a rok `db.recent_usage`
  (zadání, průměrný čas, odhad uživatelů = různé `ip_tag`). Pole `donations` je zatím `null` – box ho ukáže, až bude `{amount, currency}`.
- **Odhad času buildu se kalibruje z vlastních jobů instance** (3.34.0, Petr 2026-11-13; pevný vzorec v `fetch_openzu.py` byl nakalibrovaný na NAS
  a na pve1 přestřeloval 2–5×; změřeno MTBO 21 km² 26 min proti odhadu 72, sprint 1,2 km² 2,2 proti 11): `job_origin` má sloupce `est_prep_min`,
  `est_maps_min` (odhad vzorce při založení jobu, `estimate_job_parts`) a `maps_seconds` (součet kroků od „DTM kraje“ po „balení ZIP“ z `build_stats`, `MAP_ASSEMBLY_STEPS`; starší joby jeden krok „sestavení mapy a ZIP“). `db.estimate_calibration`
  = koeficient zvlášť pro přípravu a skládání map = p90 poměrů skutečnost / vzorec (raději nadhodnotit) z posledních 40 dokončených jobů za 90 dní, aspoň 5 poměrů (jinak 1,0),
  × 1,15, v mezích 0,25–1,5; `GET /api/sheets` jím násobí složky odhadu, přidá k přípravě +1 min, poznámku „Odhad podle posledních N jobů“ a pole
  `estimate_calibration`; cache 10 min v procesu. Joby s `reused_from` jsou ze statistiky vyloučené (NULL). Vypínač `ESTIMATE_CALIBRATION=0`.
- **Kroky průběhu jobu** (3.35.0, Petr 2026-11-13): dřívější krok „sestavení mapy a ZIP“ je rozdělený na „DTM kraje“ (čekání na
  přípravu DTM z pozadí, bez DTM přeskočeno), fáze mapy `MAP_PHASES` (`map_phase(...)` v `package_oom._prepare_oom_map` a před OCD),
  „náhled mapy“ a „balení ZIP“ (`app/pipeline/job_progress.py`). Při souběhu les ‖ MTBO posílá potomek fázi frontou logu (`PHASE_MARK`)
  a krok se posune, až fázi dosáhnou obě mapy (`MapPhaseTracker`). Úlohy na pozadí (jednotlivé referenční podklady, data DTM, OSM)
  píšou `with background_task(log, "<název>")` řádky „Na pozadí: <název> · běží / hotovo za m:ss / z mezipaměti / nedostupné / selhalo“
  a web je ukáže pod kroky v sekci „Souběžně na pozadí“. Web láme seznamy do sloupců podle šířky panelu (CSS columns).
- **Stav zdrojů dat** (3.33.0, Petr 2026-11-12, výpadek DMVS 503; od 3.33.1 líně při otevření stránky): `app/source_status.py`
  pošle na 8 zdrojů (LiDAR OpenZU HEAD listu PRAH77, DMVS `is-dtmk/info`, Overpass, ZABAGED, RÚIAN, ortofoto, katastr, Sentinel STAC)
  jeden lehký dotaz, jen když je uložený výsledek starší než `SOURCE_CHECK_TTL_MIN` (3, `0` vypne; testy vypínají v `conftest.py`):
  `GET /api/source_status` spustí kontrolu na pozadí (nejvýš jedna naráz, `checking`, web se doptá po 3 s), job ji na startu udělá
  sám. Žádná smyčka na pozadí. Výsledek v `DATA_ROOT/source_status.json` (job běží v jiném procesu). Mimo provoz = timeout / 5xx
  (po chybě jeden opakovaný pokus). Web ukáže stav před tlačítkem Spustit a při výpadku varuje (DTM jen se zapnutým DTM); job zapíše
  nedostupné zdroje do logu jako ⚠. `dtm_sources`: přechodné chyby (5xx, 429, síť) se opakují (`HTTP_RETRY_WAIT_S`,
  `DOWNLOAD_RETRY_WAIT_S`), po vyčerpání další dotazy na DMVS i na týž server kraje 10 min jen jednou; seznam krajů se ukládá
  (`dtm/regions.json`) a při výpadku se vezme z cache, takže výřez s balíky v cache se nakreslí s DTM i bez portálu.
  Od 3.33.2 (Petr 2026-11-13, odstávka DMVS kvůli JVF DTM 1.5): odpověď 5xx s textem „odstávka“ je plánovaná odstávka
  (`planned`, web i log jobu to tak napíšou). Výpadek trvající nepřetržitě `SOURCE_ALERT_AFTER_MIN` (30, test B výchozí 0) od
  `down_since` pošle na `FEEDBACK_TO` jeden e-mail a po obnovení druhý; měří se líně při kontrolách, dvojímu mailu z webu a jobu
  brání značky `DATA_ROOT/source_alerts/` (`O_EXCL`).
- **Odmítnutí jobu při výpadku výšek** (4.2.0, Petr 2026-11-20, `app/source_gate.py`): `POST /api/jobs` mimo Česko ověří zdroje
  výšek země bez zálohy (sondy `source_status` s `fatal` a rolí výšek; OSM ne, má zrcadla). Čerstvý `source_status.json` s „běží“ stačí,
  jinak `check_probe` (dva pokusy s pauzou); odmítne se (503, `api.job.source_down` / `source_planned`) až po dvou selháních.
  Cache v procesu `SOURCE_GATE_TTL_MIN` (5), výpadek 2 min (`DOWN_TTL_S`); vlastní data a převzatý LAZ = záloha. Job nevznikne,
  limity se nezvýší. Česko beze změny (LiDAR má cache listů a předstahování, sonda PRAH77 neříká nic o výřezu). `SOURCE_GATE=0` vypne.
  Job, který přesto selže na výpadku (`failed_job_outage`: selhání stahováním / „výšková služba má výpadek“ a zdroj potvrzený řádkem
  startovní kontroly v logu nebo dvěma dotazy teď), dostane hlášku `issue.failure.source_down` se jménem zdroje a značku
  `options.source_outage` (`db.mark_source_outage`): do limitů IP, /24 ani e-mailu se nepočítá. `/api/sheets` vrací
  `recent_source_outage` (tentýž výřez a země selhaly v poslední hodině), web ho ukáže nad stavem zdrojů; tlačítko „Zkusit zdroje znovu“
  (`POST /api/source_status/recheck`, `source_gate.recheck`) ověří zdroje mimo provoz, každý nejvýš jednou za minutu.
  Odmítnutí a selhání jobu jdou do deníku zdrojů jako události `rejected` / `job_failed` (`source_events.record_job_impact`, souhrn je sčítá).
- **Sonda zdrojů výřezu** (3.48.0, Petr 2026-11-15, `app/area_probe.py`): před jobem jedna sjednocená sonda pro konkrétní výřez –
  pokrytí výškami u neceloplošných zdrojů (`elevation_raster.COVERAGE`, FR LiDAR HD), podíl výřezu s technickou mapou
  (`technical_map_area` / `technical_map_gaps`) a v Česku kvalita DTM obcí (`dtm_coverage`, jen v POST /api/jobs, web ji má z `/api/dtm_coverage`).
  Dotazy omezené na výřez, souběžně s limitem (`DEADLINE_S` 8 s web, `JOB_DEADLINE_S` 3 s job); nestihnuté = neznámé, nic neblokuje,
  doběhnou na pozadí do cache. Výšky pod 50 % výřez odmítnou, jinak jen varování (`/api/sheets` pole `probe`, GUI `probe-note`, log jobu
  „Sonda výřezu: …“ z `options.area_probe`). Kresbu nemění. LLM za běhu ne (Petr); platí se až po ukázce, takže kontrola hotové mapy není.
- **Drobné objekty OSM ve sprintu** (3.19.0, Petr 2026-11-06): volba `kp_osm_objects` je `auto` (výchozí, i API) / `1` vše / `none`.
  `auto` = sprint kreslí základní sadu `OSM_BASIC_OBJECT_KINDS` (lavičky a stoly 531, rozcestníky `guidepost` 531, pomníky / boží muka /
  kříže / sochy 526, památné stromy 417; od 3.23.0 i herní prvky, fitness, ohniště a zábrany 531, přístřešky a `building=roof` 522),
  les a MTBO nic; `1` přidá lampy a informační tabule (Barrandov 53 lamp / km², tabule 5–23 / km², drobné a na plotech).
  Pamětní desky a stolpersteiny se nekreslí. `thin_object_points`: bod uvnitř budovy pryč, body téže značky do 2,5 mm mapy jen jednou
  (priorita pomník > strom > rozcestník > stůl > lavička). ZABAGED kříž / pomník / strom do 10 m od OSM bodu téhož druhu se nekreslí
  (`OSM_PRIORITY_POINT_LAYERS`). DTM má jen `DrobnaSakralniStavba*` / `DrobnaKulturniStavba*` a studny (málo, zatím nepoužito).
  Průzkum: Krumlov centrum 2 km² 359 laviček → 220 po ředění, Barrandov 5,5 km² 135 → 95.
- **Dedup stejné věci z více zdrojů** (3.20.0, Petr 2026-11-06): bodové vrstvy ZABAGED (kříže, pomníky, stromy, balvany) jsou
  MultiPoint a do 3.19 se nekreslily vůbec; teď se kreslí, u OSM bodu téhož druhu (`OSM_PRIORITY_POINT_LAYERS`) nebo památného stromu
  AOPK do 10 m ne (`with_aopk_tree_priority`). Zeď ZABAGED do 2,5 m od OSM zdi se nekreslí (`ZABAGED_WALL_MATCH_M`, Krumlov −3,1 km
  dvojitých zdí). Les / MTBO: úsek ulice ZABAGED ležící do 2,5 m na kreslené OSM čáře (chodník, pěší ulice, polní cesta) se nekreslí
  (`zabaged_roads_off_osm_lines` nad hotovou částí „OSM cesty“, chodník vedle ulice ji nesmaže). Měřicí skripty a výřezy
  `/mnt/project-files/dedup-zdroje/`.
- **Herní prvky na hřištích ve sprintu** (3.24.0, Petr 2026-11-06, `app/pipeline/playground_equipment.py`, výchozí i v `kp_osm_objects=auto`):
  v obrysu `leisure=playground` OSM body (vysoké konstrukce přednost, ploché jen jako záloha) + detekce: výška z bodů DMP OK
  0,5 m jen v obrysech hřišť (`dmpok_height`: laspy po blocích s maskou obrysů minus `dem_filled`, bez laspy PDAL, bez LAZ `chm.tif`;
  shluk 1–3,5 m o ploše 0,5–40 m², strom = zelený pixel, ne dotyk s korunou / střechou ≥ 15 m² kromě sytě barevného plastu, ne plná
  střecha ≥ 8 m²) a **vržený stín** na ortofotu 0,125 m stahovaném jen v obrysech hřišť (`work/orthophoto_playgrounds/`, Petr
  2026-11-06): tenký tmavý nezelený útvar (šedé uzavření jasu 1 m, pokles ≥ 18 %) na světlé ploše mimo korunu, protáhlý, rám nebo
  kompaktní 0,8–4 m²; směr stínu z korun ve výřezu (`sun_shadow_dir`, jinak k severu), křížek na konci stínu u slunce; dvě rovnoběžky
  1,2–6 m od sebe a pravoúhlý rám = pískoviště, ne. Dopadová plocha z ortofota jako dřív. Hřiště do 500 m² 1 křížek 531 na
  nejjistějším nálezu, větší doplní další nálezy s odstupem 4 mm a nejvýš 1 na 300 m²; bez nálezu záložní křížek ve středu otevřené
  nezelené části (`FALLBACK`), dopravní hřiště (`name`) nic. Soukromá hřiště se vynechávají úplně (bez detekce i zálohy, OSM body
  beze změny): `access` private / no / customers, nebo z ≥ 80 % v soukromé zahradě (OSM `leisure=garden` s `access=private` /
  `garden:type=residential`) či s bazénem do 10 m (`mark_private_playgrounds` v přípravě OSM, props `access`, `private_garden`).
  Starší joby bez klíče `playground_equipment` ve `features.geojson` (nebo bez těchto props) beze změny. Měření a výřezy
  `/mnt/project-files/herni-prvky-ortofoto/` (Barrandov: přesnost detekce 0,73, Krumlov 0,5, krok 9–30 s).
  Zálohy `DETECT = False` (jen OSM), `SHADOWS = False` (bez stínů).
- **Stromy na zpevněné ploše ve sprintu** (3.21.0, Petr 2026-11-06, `app/pipeline/sprint_trees.py`, `SPRINT_PAVED_TREES`): bod 417 ve
  středu koruny z `chm.tif` jobu: koruna > 3 m, vrchol ≥ 5 m, 12–250 m², kompaktní, do 10 m bez další vegetace, mimo budovy (OSM + DTM, +1,5 m);
  ortofoto: koruna ≥ 30 % zelená, okolí koruny (1,6–3 poloměry) ≥ 60 % mimo budovy a vodu a pod 25 % zelené = dlažba. Strom do 8 m
  od OSM / AOPK / ZABAGED stromu se nepřidá. Krumlov centrum 0,6 km² 6 stromů, Barrandov 7 (i stromy v zeleném pásu u velké silnice). Bez ortofota nic.
  Od 3.24.1 (Petr 2026-11-06, Tilleho nám.) je výška vegetací jen do 2 m od zeleně v ortofotu (`GREEN_REACH_M`): nezelený přesah
  patra u fasády nespojí dva stromy do „skupiny“; nezelená výška širší než 4 m (nezmapovaná budova) dál vadí v izolaci, volné
  okolí ≥ 0,5. Barrandov 57 → 77, Krumlov 63 → 88 (část nových jsou stromy v zahradách ve stínu budov).
  Od 3.24.2 (Petr 2026-11-06) nerozhoduje podíl budov v okolí koruny (Tilleho nám. s budovami z DTM 0,46 a 0,49), podklad se
  posuzuje mimo budovy a vodu; strom na kreslené budově (i v zalitém dvoře) nebo v olivě 520 zahodí nad hotovou mapou
  `drop_trees_in_buildings_and_olive` (po `sprint_merge_buildings`). Od 3.74.0 (Petr 2026-11-17) jsou body stromů z DMP OK
  ve sprintu 418 (`TREE_CODE`, vejde se i tam, kam 417 ne) a filtr platí pro stromy na dlažbě, u ulic i aleje: strom, jehož značka
  (`TREE_SYMBOL_R_MM` 0,4 mm) zasáhne do jakékoli olivy, se nekreslí (dřív jen oliva do 5 000 m² a 1,5 m od kraje).
  Průzkum a výřezy `/mnt/project-files/stromy-dmpok/`. Les a MTBO beze změny.
- **Stromy u ulic místo bílého lesa ve sprintu v Česku** (3.73.0, Petr 2026-11-17, Most, `app/pipeline/street_trees.py`, `STREET_TREES`):
  porost ve sprintu je z CHM a koruna stromu u ulice zůstávala bílou dírou v 501 / 401. Nad hotovou mapou (po `open_paved`, před
  `drop_trees_in_buildings_and_olive`) se díra uvnitř kreslených ploch do `HOLE_MAX_M2` (250 m²), která sousedí s 501 nebo s čarou
  505–508 (do 2 m) a jejíž obvod je z ≥ 60 % 501 + 401, zaleje převládajícím sousedem (501.1 / 401) a do koruny jde bod 418 ve vrcholu
  CHM (≥ 3 m, ředění 1 mm i proti 417 / 418). Bod, jehož značka (0,4 mm) by zasáhla vozovku (osa OSM silnice + `ROAD_HALF_M`), se
  nekreslí. Větší bílá (park) zůstává. Most (mapa z testu B): 360 korun, 170 bodů, 55 vynecháno u vozovky.
  Od 3.74.0 (Petr 2026-11-17, Most: koruna + trávník u domu, CHM holá zem) se budovy do plochy ani obvodu díry nepočítají,
  s CHM rozhoduje plocha porostu v díře (CHM ≥ 1 m do 250 m²) a celá díra do `HOLE_TOTAL_MAX_M2` (1 500 m²); výplň je 401,
  501.1 jen při obvodu z ≥ 80 % 501 (`PAVED_FILL_SHARE`). Chodník se nedetekuje. Most: 430 děr (136 501.1, 294 401), 192 bodů.
  Od 3.75.0 (Petr 2026-11-17) se louka v díře slije se sousední loukou 401 do jednoho objektu (`_merge_into_open`, křivky louky
  se převedou na lomenou čáru; Most: 271 z 294 výplní, 38 objektů louky → 14).
- **ZABAGED sad / zahrada ustoupí jinému krytu** (3.28.0, Petr 2026-11-08, Lochkov ZABAGED 155439 „ostatní trvalá kultura“, OSM křoviny,
  DTM orná půda): `OvocnySadZahrada` (oliva 520 / MTBO 527) se nekreslí, když ji z ≥ 70 % (`OSM_COVER_MIN`) kryje jiný kryt –
  OSM `natural_cover.geojson` s `cover` v `OSM_OTHER_COVER` (les, křoviny, louka, pole, mokřad) nebo DTM `other_cover.json` (Les,
  HospodarskyNevyuzivanaPlocha, ZemedelskaPlocha s `TypZemedelskePlochy` 1 / 3 / 5) – a nepotvrzuje ji OSM sad / vinice / zahrada
  ani DTM `garden_cover.json` (Zahrada, zemědělská 2 / 4) (`zabaged_other_cover_geometries`, maska v `osm_priority_areas`; ploty u olivy
  ji také neberou). Areály a hřbitovy ne (oplocený areál zůstává i s lesem uvnitř). Starší joby bez `cover` / DTM souborů beze změny.
  Měření: Lochkov −3 z 30 sadů, Krumlov −3 ze 123, Barrandov a Harrachov 0.
- **Aleje jako body 418** (3.29.0, Petr 2026-11-08, Lochkov, `app/pipeline/tree_rows.py`): ZABAGED `LiniovaVegetace` ani OSM
  `natural=tree_row` se čárou 416 nekreslí. Nad hotovou mapou: je-li pod linií z ≥ 75 % zelená (406–410) nebo bílá (`SUPPORT_SHARE`,
  vzorky v pásu kreslené cesty se nepočítají), nekreslí se nic; jinak body 418 ve vrcholech korun z CHM do 8 m od linie, prořídlé na
  1 mm mapy i proti kresleným 417 / 418; CHM bez stromů = nic, bez CHM záloha po 8 m. Les a MTBO body odsouvají od cest
  (`MOVED_PART_NAMES`). Pokus a výřezy `/mnt/project-files/aleje-418/`.
- **Plný disk s daty** (3.56.1, ostrá A 2026-11-15, job e38f9268e26f „běží“ navždy): `app/disk_space.py`. Stav jobu se při chybě
  zapisuje dřív než log (`job_worker.run_job`, `worker._fail_running_job`), `db.append_log` selhání `log.txt` spolkne a při plném disku
  se smaže rezerva `DATA_ROOT/.disk_reserve` (`DISK_RESERVE_MB` 64) a zápis stavu se zopakuje; hláška `issue.failure.disk`. Před jobem
  `ensure_job_space`: volno aspoň `DISK_JOB_BASE_GB` (3) + `DISK_JOB_GB_PER_KM2` (0,5) × km², jinak smaže nejdéle nepoužitou cache podle
  výřezu (references, surfaces, zabaged, ruian, aopk, osm) a pak listy LiDARu, jinak job skončí. Strop cache LiDARu je menší z `LIDAR_CACHE_MAX_GB`
  a `LIDAR_CACHE_MAX_DISK_SHARE` (0,5) disku; prošlá cache podle výřezu se maže při startu a v denním úklidu. Neúplně zapsaný LAZ
  (`laz_looks_truncated`: hlavička / VLR / tabulka chunků nesedí na velikost) se v cache nepoužije a smaže; PDAL výstup se kontroluje.
  Od 3.56.15 (revize zahraničí, Petr 2026-11-16): odpovědi Overpass `cache/osm` po `OSM_CACHE_MAX_AGE_DAYS` (2), dlaždice webu
  `cache/tiles` po `TILE_CACHE_MAX_AGE_DAYS` (30) a nad `TILE_CACHE_MAX_GB` (2) nejstarší (`tiles.prune_tile_cache`); `/tiles` stáhne
  mimo cache nejvýš `TILE_FETCH_PER_IP_MIN` (300) / `TILE_FETCH_PER_MIN` (1200) dlaždic za minutu, jinak 429. Hotový job objednávky
  smaže z `work/` vše kromě náhledu a souhrnů (`paid_flow.trim_order_work`). Úklid jobů prochází všechny řádky DB (dřív 500 / 1000).
- **Zpevněná 401 ve sprintu mimo Česko** (3.58.1, Petr 2026-11-16, revize zahraničí bod 1, `app/pipeline/open_paved.py`, `OPEN_PAVED`):
  porost mimo Česko je z CHM a nízký CHM je 401; bez parcel RÚIAN vycházely chodníky, náměstí a nábřeží žlutě (Berlín, Antverpy,
  Curych 24–30 % viditelné 401). Kus 401, který ortofoto země (online šablona podle `ORTHO_KEYS`, 0,5 m) vidí jako zpevněný (okno 5 m:
  zeleň ≤ 15 %, šedá ≥ 50 %, kus ≥ 25 m²) a letní NDVI Sentinel-2 potvrdí (B04 / B08, SCL ≤ 1 %, medián ≤ 0,3, kus pod 200 m² ≤ 0,2),
  se kreslí 501.1 pod ostatní kresbou. Barva 501.1 je nad olivou a zelenou, proto se od hotové části odečte, co kreslí jiné části
  (`trim_to_drawn`, po ulicích z katastru: voda, les, zelené porosty 406–411, sady, vinice, oliva 520 a jiná 501 mimo mosty, tj. i
  mezery `residual_paved`, které zůstávají jako v masteru; Scheveningen oliva dvorů). Kus se o 0,5 m rozšíří a ořízne přesně obrysem 401 (`fit_to_open`), zbytek řádku 401 menší než kus
  CHM (25 m²) připadne k ploše. Kandidáti nejsou v `exclude_zone`: pás OSM tratí 3 m, OSM voda (i moře), budovy (OSM i technická
  mapa; CHM pod nimi bývá 401), přírodní kryt OSM (`natural_cover.geojson`; suchá tráva dun) a OSM `natural=beach` / `sand`
  (`osm_paths.SAND_AREAS_NAME`, dotaz i soubor jen mimo Česko; review PR 340: světlý písek Scheveningen vypadal jako beton). Strop jasu ne: sebral by i světlý beton (Tempelhof pojezdová dráha −18 %
  nálezů). 401 se nevyřezává, zůstává pod 501.1 (barva nad žlutou) jako pod ulicemi z katastru v Česku: ořez po vyhlazení porostu
  nechal bílé proužky a rozdrobil 401 (Antverpy 661 → 8 597 objektů). Vstupy se stahují na pozadí od startu jobu (`start_open_paved_prefetch`, cache `work/open_paved/`); bez ortofota země nebo letního snímku beze
  změny. COG Element84 jsou bez posunu DN (`Scene.dn_offset` nepoužívat). Les, MTBO a Česko beze změny (samotné ortofoto v lese škodí:
  zimní vřesoviště 53 %). Měření a náhledy `/mnt/project-files/evropa-data/zahranicni-build/maska-zelene/`.
- **Zeleň ze zrnitosti porostu mimo Česko** (3.67.0, Petr 2026-11-16, Bambësch „chybí wow efekt“, `app/pipeline/veg_texture.py`): les a MTBO
  mimo Česko bez mračna byly skoro bílé. Zrnitost = směrodatná odchylka CHM v okně 9 m nad 4,5 m při průměru nad 6 m v lesním okolí;
  s dosavadní zelení a mladým porostem → 406, průnik → 408; maska uzavřená 3 m, většina 7 m, drobky a díry pod 400 m² (souvislé plochy, ne
  „nudle“). F1 zelené Bambësch 0,04 → 0,48, Haltern 0,26 → 0,54, hranice do 2 / 5 m jako z mračna COPC úrovně 0–1 (pokus v
  `lu/podrost/`, mračno kreslí víc zelené). `run_job`: `veg_texture` jen mimo `cz_sources` a mimo sprint. `countries.yaml` `green`
  (`points` CZ, `laser` výchozí, `photo` PL a Bavorsko – povrch ze snímků, slabší) → `/api/coverage` pole `green`, mapa v GUI šrafuje
  `photo` (legenda „Zeleň v lese“). Měření `/mnt/project-files/evropa-data/zahranicni-build/zelen/`.
- **Zimní výšky bez listí v Belgii** (3.70.0, Petr 2026-11-16, Soignes „všechno zelené, hustý les jako louka“): `countries.yaml`
  `green: leafoff` (DHMV II 2013–15, zima) vypne zrnitost (`veg_texture`) a po přípravě OSM přegeneruje `vegetation.shp` z CHM
  s nízkým porostem (třída 1) v lese OSM (`forest` / `wood` minus louky, vřesoviště, pole, mokřady a díry) jako bílý les
  (`vegetation_chm.regenerate_leafoff_vegetation`, jen porost z CHM). Mimo Česko se z Overpass nově drží i relace přírodního krytu
  (`osm_paths._keep_relation`; dřív se zahazovaly a velké lesy jako Forêt de Soignes v `natural_cover.geojson` chyběly, Česko beze změny).
  Soignes bílá 0,02 → 0,75 (ref. 0,60), louka 0,25 → 0,03; mladé porosty po 2015 chybí (data). `/mnt/project-files/evropa-data/zahranicni-build/be/`.
- **Předstažení velkých dat mimo frontu** (3.66.0, Petr 2026-11-16, `app/prefetch.py`): job v Česku s aspoň `PREFETCH_MIN_SHEETS` (2)
  listy LiDARu mimo cache při obsazeném serveru (běží job, fronta neprázdná nebo nasazení) nejde do fronty výpočtů, ale stahuje
  samostatným procesem `python -m app.prefetch <job>` s nižší prioritou (`nice`, ionice best-effort 7, `PREFETCH_CONCURRENCY` 1,
  `PREFETCH_DOWNLOAD_WORKERS` 2, limit `PREFETCH_TIMEOUT_MINUTES` 60), fáze `waiting_download` / `downloading`; po stažení (i po
  chybě) se zařadí. Volný server s prázdnou frontou si job ze stahování vezme hned. Listy jdou do téže cache, build je čte jako
  z cache → kresba beze změny; zámek listu (`slot_lock.file_lock`, `.DMR5G.lock` / `.DMP.lock`) brání dvojímu stažení.
  `/api/sheets` pole `big_download` (listy, MB, minuty, hláška) – GUI varuje hned u výřezu. Mimo Česko beze změny. Vypínač `PREFETCH_ENABLED=0`.
- **Slovensko z dat na disku** (3.70.1, Petr 2026-11-16, verze 2): ÚGKK dává DMR 5.0 i DMP 1.0 bez e-mailu, ale jen jako celostátní
  ZIP s jedním TIFFem (155 / 198 GB, výřez přes HTTP nejde). Na ostré A ručně stažené do `DATA_ROOT/cache/static/sk_ugkk/{dtm,dsm}`
  (úklid cache tuto složku nemaže, nemazat ručně), zdroj `sk_ugkk_local` (terén i povrch JTSK03 + Bpv, bez kvazigeoidu). Země se zdrojem
  z disku se nabízí jen tam, kde data jsou (`countries.elevation_ready`). Před zapnutím `docker exec podkladarna python -m app.local_elevation_check`
  (soubory, Křovák, bloky, výřez jako job, DSM − DTM na holé zemi ±0,3 m). Kontrola na ostré A prošla 2026-11-17 (výřez 2 km 3,5 s, 199 MB, 5. percentil 0,04 m), SK je od 3.75.3 `beta`.
  Budovy a šířky silnic (3.79.0, Petr 2026-11-19, `app/pipeline/zbgis_sk.py`, `technical_map: sk_zbgis`): plný ZBGIS je placený, zdarma
  jsou celostátní INSPIRE GeoPackage budov a dopravy (opendata.skgeodesy.sk, CC BY 4.0, 2 × 0,6 GB). Stahují se při prvním slovenském
  jobu do běžné cache `cache/sk_zbgis/{bu,tn}` (Petr: ne do `static`, data se mění), hlavička se ověří po 30 dnech, nepoužitá cache
  se smaže po `SK_ZBGIS_CACHE_MAX_AGE_DAYS` (90) a patří do úklidu při plném disku. Výřez přes rtree GeoPackage: budovy (ne zbořené
  a chátrající) a osy silnic se šířkou rozšířené na vozovku (`roads`, ne polní cesty); ploty, chodníky a zahrady kreslí OSM.
- **Ukázkové ZIPy se přegenerují na serveru** (3.90.0, Petr 2026-11-19, `app/samples_refresh.py`, seznam `configs/samples.yaml`):
  po změně minor verze, po `SAMPLES_REFRESH_MAX_AGE_DAYS` (30) nebo na žádost `docker exec podkladarna python -m app.samples_refresh`
  (`--status` jen stav) server založí joby ukázek po jednom sám sobě přes `POST /api/jobs` (interní token `DATA_ROOT/.samples_token`,
  jen z loopbacku; `options.sample`: soukromý, bez e-mailu, limitů, dedupu, statistik a kalibrace). Jen na volném serveru: v okně
  `SAMPLES_REFRESH_HOURS` (1-5, Europe/Prague) hned, přes den po `SAMPLES_REFRESH_IDLE_MIN` (60) min bez nového jobu. ZIP a popisek
  v `samples.json` se vymění atomicky jen po `done` ve správném jazyce a u `dtm: true` s balíky DTM; jinak zůstane stará ukázka,
  další pokus za den, nejvýš 3 za kolo. Stav `DATA_ROOT/samples/.refresh_state.json`, vypínač `SAMPLES_REFRESH=0`.
- **Les a MTBO bez zpevněných ploch z DTM** (3.100.0, Petr 2026-11-20, Harrachov 1:10 000 / 1:15 000): chodníky, parkoviště
  a profil ulice se stáním z DTM daly v měřítku cáry podél silnic a černé cesty na nich končily; zpevněné plochy kreslí OSM.
  Z DTM zůstávají budovy, ploty, šířky silnic pro volbu symbolu a plochy složitých křižovatek. Parkoviště z DTM jen jednoduchého
  tvaru (`is_simple_area`: obdélník ≥ 85 %, do 8 vrcholů, bez děr), a jen jeho část, kterou OSM nemá, čitelná mimo kresbu silnice
  (šířka ≥ 0,8 mm, plocha ≥ 1 mm², `DTM_PARKING_SIMPLE`). Přepínače `MTBO_SIDEWALK_AREAS`, `MTBO_DTM_PARKING`, `FOREST_DTM_PARKING`,
  `FOREST_DTM_WALK_AREAS`, `street_profile.MTBO_STREET_PROFILE_DTM` / `FOREST_STREET_PROFILE_DTM` (profil ulice se stáním zůstává, jen bez vstupů z DTM; True = jako 3.96). Silnice na mostě
  je v lese i MTBO plynulá silnice v tahu (`is_road_bridge_highway`), MTBO u mostů bere symbol navazující cesty (dřív 816).
  Od 3.100.1 se silnice na mostě spojuje se sousedními úseky do jedné čáry a voda (301, 302, 304–306) se pod čárou kreslenou
  po OSM mostě vyřízne v její šířce (`path_clearance.water_under_bridges`; barva vody je v sadě nad výplní silnice).
  Od 3.103.1 (Petr 2026-11-20, Mumlava pod můstky) se tok ZABAGED uvnitř vodní plochy (ZABAGED i OSM) nekreslí ani v lese a MTBO
  (`suppress_waterway_in_water`, dřív jen sprint), tok končí na břehu.
  Od 3.102.0 (Petr 2026-11-20) les a MTBO berou chodníky z DTM, které OSM nemá, mimo pás silnic (plocha silnic z DTM / osa
  v kresbě + `CORRIDOR_NEAR_M`); mimo zástavbu (dál než 50 m od budov, `SIDEWALK_BUILT_M`) jsou to lesní a polní cesty, kreslí se
  také (Petr: pěšina podle šířky), jen s dedupem s OSM cestou do 20 m (`SIDEWALK_NATURE_OSM_PARALLEL_M`); plochy jen v zástavbě;
  bez okolí budov (v zástavbě i bez přírodního krytu OSM): úzký jako čáru `sidewalk` po střední ose, jen spojnici
  (oba konce do 6 m od pásu silnice nebo OSM cesty, dotažené k ose; ne souběžně se silnicí ani s OSM cestou do 10 m,
  `dtm_sidewalk_line_features`, `DTM_SIDEWALK_LINES`), široký jen jednoduchého tvaru a čitelný (≥ 0,8 mm) jako pěší plochu
  (`dtm_walk_area_legible_geometry`, `DTM_WALK_AREAS_LEGIBLE`).
- **Moře, pláž a příliv mimo Česko** (3.101.0, Petr 2026-11-20, Culbin: bahnité a písčité plochy Findhorn Bay vycházely
  jako louka 401): OSM `natural=beach / sand / mud` a `wetland=tidalflat` jsou kind `sand` → písčitý povrch 213 ve všech sadách
  (dotaz jen mimo Česko), slaná bažina zůstává mokřadem. `app/pipeline/coast_tidal.py` po přípravě OSM doplní přílivovou zónu:
  výška pobřeží = 90. percentil DTM v pásu 3 m za OSM mořem (strop medián moře + 3,5 m), zóna = pixely pod ní s CHM < 1 m a sklonem
  < 4° souvisle napojené na moře (krok 2 m, kusy od 500 m²), mimo OSM zástavbu, zpevněné plochy, pole a silnice (`BUILT_KINDS`,
  `ROAD_HIGHWAYS`; přístav a nábřeží), kreslí se 213 (`intertidal`); písek se ořízne o moře. V Česku klasifikace beze změny.
- **Čistá verze les a MTBO** (4.10.0, Petr 2026-11-21, `app/pipeline/clean_map.py`, `CLEAN_MAPS`): mapa se skládá jednou,
  před zápisem vznikne z týchž hotových objektů druhá verze jen s „jistými“ daty pro mapaře, který domaluje sám: bez zeleně
  406–410 z výšek, bez 401 ∪ 403 z výšek / ortofota v souvislých plochách pod `CLEAN_OPEN_MIN_M2` (0,3 ha) a bez části z DEM
  (srázy, skály, balvany, kupky, `CLEAN_DROP_DEM`). Data OSM / ZABAGED / DTM a vrstevnice zůstávají. Plná nese hlavní jméno
  (`*-les.omap`, `.ocd`), čistá `*-les_novege.omap` (od 4.16.2, Petr 2026-11-22; dřív čistá hlavní a plná `_full`); náhled webu a ukázky z plné. Sprint beze změny.
- **Hrany mostů 512 v lese a MTBO** (4.27.0, Petr 2026-11-23, Chuchle way/4878104, `path_clearance.bridge_edges`): čára na OSM
  mostě (i lávka v lese, dřív jedna čára 512 po ose) se kreslí symbolem navazující cesty a most dostane hrany 512 po obou stranách
  (okraj kresby + `BRIDGE_EDGE_GAP_MM`), zahnuté konce ven; navazující mosty jeden pás, krátká boční větev rozvětvení
  (`BRIDGE_EDGE_BRANCH_MM`) hrany nemá, most kratší než `BRIDGE_EDGE_MIN_MM` (1 mm) jen čárou. Chodník silničního mostu se nekreslí
  (`is_sidewalk_beside_road(..., bridge_zone)`; MTBO ho kreslilo pěšinou vedle silnice). Tunely a sprint beze změny.
- **Vrstevnice ve vodě mimo Česko** (4.26.2, Petr 2026-11-23, Francie Truyère: dno nádrže z DMR): vrstevnice 101–103 uvnitř OSM vodní
  plochy (`water_body`, i moře a řeky jako plocha) se nekreslí, přes břeh končí na břehu, ořezaný zbytek pod min. délkou vrstevnice
  (`contour_line_params`) pryč, ostrov zůstává, spádnice na uzavřené vrstevnici zasahující do vody ne (`contours_gdal.contour_water_mask`,
  `clip_lines_outside_water`, vypínač `WATER_CLIP`). Česko beze změny (`process_uses_cz_sources`). Výřezy `/mnt/project-files/vrstevnice-voda/`.
- **Oliva v oplocení zdí mimo Česko** (4.28.0, Petr 2026-11-23, Barcelona job e728099ee094): OSM `barrier=wall` (ne `retaining_wall`,
  `city_wall`, `wall=noise_barrier` / `flood_wall` / `castle_wall`) se pro hledání oplocení k výplni olivou bere jako plot – tytéž podmínky
  `dtm_fences.private_enclosure_rings`; zeď se kreslí dál jako zeď (`dtm_import.osm_enclosure_wall_lines`, features.geojson nese u zdí
  `barrier` / `wall`, starší joby nic). Sprint bez technické mapy dřív nevyplňoval ani ploty; teď vyplní oplocení z OSM plotů i zdí
  (`with_osm_enclosure_fills`). Česko beze změny, vypínač `WALL_ENCLOSURES`. Výřezy `/mnt/project-files/oliva-zdi/`.
- **Rychlá oprava zdrojů bez image** (4.32.0, Petr 2026-11-25, varianta B, `app/source_overrides.py`, DEPLOY.md §10):
  `data/source_overrides/tuning.yaml` (`workers` 1–8, `disabled`, `note` pro klíč `elevation`; neplatný soubor = nic) a oprava kódu
  `install --source <klíč> --commit <sha>` = kopie `elevation_raster.py` z commitu v `master` (GitHub API: předek masteru, git blob,
  verze > image), načtená zvlášť jen pro uvedené zdroje v `resolve_provider`; po Promote s opravou neaktivní. Česko a vlastní data
  nikdy. Nový `max_workers` u providerů ber přes `_workers(<klíč>, výchozí)`.
  Od 4.34.0 (Petr 2026-11-25, bez připojení na server) totéž nasazuje hlídač `app/source_fixes.py`: každých 10 min čte
  `configs/source_fixes.yaml` z `master` (raw GitHub, jen čtení), `tuning` → `tuning_auto.yaml` (ruční má přednost), `patches`
  (zdroje + celé SHA) přes `install` jen bez běžícího jobu, zmizelé vrátí, po selhání jobu s opravou (mimo `source_outage`) ji vrátí
  a commit nezkouší znovu; e-mail na `FEEDBACK_TO`, stav `/api/health` → `source_fixes`, vypínač `SOURCE_FIXES_AUTO=0`.
  Postup opravy: PR s opravou → review → merge; pak záznam do `source_fixes.yaml` (malý PR, nebo druhý commit v témže PR s SHA prvního), takový PR merguje Petr (i z telefonu).
- **Budovy z Overture Maps** (4.63.0, Petr 2026-12-23: „jen jako doplněk“, všude bez technické mapy; `app/pipeline/overture_buildings.py`):
  mimo Česko, kde země (nebo výřez) nemá technickou mapu, vrátí `technical_map_source` `overture` (v `countries.yaml` zůstává `none`).
  Bere se jen budova bez zdroje OSM; zapisuje se jen `dtm/buildings.json`, cesty, ploty a plochy se kreslí jako dosud. `finalize` před
  skládáním map: společný posun podle DSM − DTM (Microsoft v Sandě ~4 m k jihu), budova bez výšky pryč (ne u `OLD_SURFACE` = Santa
  Catarina 2010–2012 a kde povrch budovy neukazuje, Finsko), na OSM budově nebo přes OSM silnici pryč. GeoParquet po částech přes HTTP
  (`pyarrow` < 22 kvůli NumPy 1), 4 km² 2–14 MB. Volba `dtm=0` vypne. Měření: přehled zdrojů kap. 0.10.
- **Vinice, sady a pole z registru zemědělské půdy** (4.68.0, Petr 2026-12-29, `app/pipeline/farm_cover.py`, `terrain_vectors`
  `at_invekos` / `sk_lpis`): Rakousko a Slovensko doplní 414 / 413 / 412 jen mimo jakýkoli kryt OSM (od 500 m², šířka od 6 m); louky ne.
  Zapisuje i do `natural_cover.geojson`, takže se řady révy nekreslí jako zeleň. LPIS je celostátní ZIP 420 MB v `cache/sk_lpis`;
  nový ročník má jiný odkaz (`LPIS_URL` ručně). Lesní cesty NLC ne (nejasná licence).
- **Díry ve výškách mimo Česko** (4.63.3, 2026-12-23, `app/pipeline/elevation_gaps.py`): díra zdroje se kreslila jako louka bez varování.
  Po přípravě OSM se hlásí ⚠ místa bez dat mimo vodu od 1 % výřezu (povrch po blocích 10 m, terén jen v celých pruzích; co ohlásila už sonda
  výřezu, jen řádek logu). Santa Catarina: spáry mezi listy má jen úroveň 1 m, doplní se z 2 m (`reference_br.fill_from_coarse`, posun
  se dohledá). USA: další mračno 3DEP se přidá podle buněk bez bodů, ne podle hrubého obrysu. Česko beze změny.
- **Vlastní výšky zadavatele** (Omapic mimo Česko, `app/user_sources.py`, vypínač `USER_SOURCES`; formulář Petr 2026-12-23): volba nad mapou,
  modré státy s portálem (`configs/countries/portals.geojson` z `scripts/portal_areas.py`; nový `download` v registru = doplnit oblast).
  Od 4.66.0 stačí jen terén, nebo jen povrch (`options.user_source_kinds`): v nabízené zemi druhou polovinu dodá zdroj země
  (`elevation_source` = `user_upload+<zdroj>`, `mixed_upload_provider`), posun výšek změří `surface_shift` na holé rovné zemi a odečte se
  od povrchu (od 1 m ⚠); mimo nabízené země stačí terén, porost je z OSM. Kresba jde i z jemnějších dat na mřížce 1 m
  (pokus Ballenberg 0,5 m: skoro stejná mapa), od 4.67.0 je ale stínování `hillshade_dtm/dsm.png` z vlastních dat v jejich
  rozlišení, půl světla z 315° a půl ze čtyř směrů (`terrain_shade_png.write_fine_shade_png`, strop `MAX_PX`). Zdroj země se cituje dál, dodal-li aspoň polovinu.
- **Poznámky k povolení vstupu do terénu** (4.54.0, Petr 2026-11-18 a 2026-12-17, `app/pipeline/permit_notes.py`, volba
  `output_permits`, výchozí vypnuto): složka `povoleni/` (`permits/`) v ZIPu se stránkou HTML a v Česku `parcely.csv`. Česko z RÚIAN
  MapServeru (obce, MČ, KÚ, ORP = orgán státní správy lesů, kraj, chráněná území 30–67 s odkazem AOPK a orgánem, parcely s odkazem do
  Nahlížení do KN), **nikdy jména vlastníků**; mimo Česko chráněná území a správní celky z OSM s podílem výřezu odhadnutým z mřížky 10 × 10 bodů `is_in` (jeden dotaz Overpass, 4.54.1) a odkaz na katastr země (`FOREIGN_CADASTRE`); parcely v zahraničí ne (vlastníci jsou placení / s oprávněným zájmem, EEA Natura 2000 byla 17. 12. mimo provoz).
  Stahuje se na pozadí od startu jobu, ZIP čeká nejvýš `WAIT_S`; kresba beze změny.
- **Dětská hřiště z OSM se z DTM zeleně nevystřihují** (`DTM_GREEN_KEEP_KINDS`); parkoviště a pěší zóny ano.
- **Generalizace v lese a MTBO (2.46.3, Petr Retest 6 2026-10-28, kiosek u Lidlu):** budova pod 0,25 mm² mapy (`BUILDING_MIN_AREA_MM2`,
  25 m² v 1:10 000) je bod 521.3 „Budova (minimální velikost)“ (`small_buildings_as_points`); plochy sítě zpevněných ploch
  (OSM i ZABAGED, každá zvlášť) jdou přes `dtm_sidewalks.generalize_area` jako plochy z DTM (`paved_surface.generalize_paved_feats`,
  zálivy do 0,6 mm, výběžky do 0,5 mm, rohy zaoblené ~0,25 mm; budovy aspoň minimální velikosti zacelení nepřekročí). Krátké
  schodiště z DTM (pod 10 m) do 2 m od OSM schodů se nekreslí, OSM schody zůstanou celé (`short_stairs_with_osm_steps`).
- **Skály a balvany v lese a MTBO jen jisté** (Petr 2026-10-27, srovnání Harrachov a Vyšší Brod E1–E3): balvany 204 z DEM
  (`app/pipeline/boulders_dem.py`, `dotboulders.dxf`): vyvýšenina 1,2–3 m nad průměrem protilehlých bodů ve 3 m ve všech čtyřech
  směrech (násep / hrana jen napříč neprojde), rozestup 6 m; při sestavení se zahodí do 2 m od skalní plochy, 6 m od kupky, 25 m od
  čar cest / vody / plotů a 12 m od budov a vodních ploch (`filter_boulder_points`). Přesnost nových bodů proti ručním mapám 0,85–1,0.
  Drobné balvany a skalky pod ~1 m z DMR 5G nevyčteme (přesnost ~0,45); zahozené samostatné skalní linie mají jen 0,46–0,67, proto se dál nekreslí. Sprint beze změny.
- **Sprint podle srovnání s DS26 Barrandov** (Petr 2026-10-26, 2.36.0): plot ležící z ≥ 80 % uvnitř kreslené olivy dál než 1,5 m
  od okraje se nekreslí (`drop_fences_inside_olive`, dělicí ploty zahrad); brány a sloupky (`gate`, `wicket_gate`, `lift_gate`,
  `bollard`) nejsou 531 (`sprint_skips_barrier_point`); čáry cest se uvnitř budov (> 1 m od obrysu) nekreslí a OSM `covered=yes` /
  `tunnel=building_passage` je v budově průchod 522 vyříznutý z budovy (`sprint_building_passages`, `covered_passages.geojson`).
- **Sprint podle srovnání s Českým Krumlovem** (Petr 2026-10-26, 2.40.0, data `local_test\cesky_krumlov`): budovy 521 ze všech zdrojů se
  slučují do bloků, mezery pod 0,4 mm mapy bez cesty se zavřou, dvůr bez cesty se zaleje vždy a kreslené plochy (oliva, 501, louka)
  se o něj oříznou (`sprint_merge_buildings`; ISSprOM 521, Petr 2026-10-28 na podnět mapaře A. Hájka, 2.46.5). Díry v OSM budovách
  vyplňuje také vždy budova; volba jobu `sprint_courtyard_fill` (oliva / budova / ne) je od 2.46.6 zrušená. Ulice: parcely RÚIAN se způsobem využití komunikace (15–17) minus budovy minus zeleň z ortofota, jen kusy se
  zpevněnou OSM čárou ≥ 10 m, jako 501 pod ostatními objekty (`street_parcels.py`, `SPRINT_STREET_PARCELS`; ortofoto a maska zeleně jsou
  společný modul `orthophoto.py` s vláknem ortofota: ExG > 0,02 a sytost > 0,12). Od 3.71.0 (Petr 2026-11-17, Most job 4c20a72105c9:
  parcely 17 zahrnují trávníky mezi paneláky, suchou trávu maska po pixelech nevidí) se zeleň od parcel neodečítá, ale plocha ulice
  roste v pásech (`street_bands.py`, vypínač `STREET_BANDS = False` = dosavadní parcela − zeleň). Od 3.72.0 (Petr 2026-11-17,
  Most: plochy kolem chodníků a ve vnitroblocích) jsou osami jen silnice (OSM s půlkou vozovky podle symbolu `ROAD_HALF_M`,
  ZABAGED Ulice / SilniceDalnice 3 m; chodník ani pěší zóna ne) a od domu se nechodí: vozovka vždy, za ní kolmé paprsky po 2 m
  nejdál `EXTRA_MAX_M` (10 m) za okraj vozovky, buňky 1 m (tráva = podíl zelených pixelů `povrch.png` ≥ 0,25, v ZABAGED
  UdrzovanaZelen / TrvalyTravniPorost ≥ 0,12; tma a zelená koruna s CHM ≥ 2 m = nevím), od osy do 3 m trávy za sebou, přes 6 m
  „nevím“ stop. Přesah se kreslí jen jako pravidelný tvar (záliv, stání, chodník): kusy konstantní šířky (medián, nový kus při
  odchylce > 1 m dvakrát po sobě) dlouhé ≥ 6 m, jinak nic (`_runs`). Od 3.75.0 (Petr 2026-11-17: krátké zálivy jsou spíš louka
  vykousnutá z dlažby) aspoň `RUN_MIN_M` 12 m, navazující kusy s rozdílem šířky do `MERGE_TOL_M` 2 m jsou jeden kus a zářezy užší
  než 3 m se zacelí (`CLOSE_M`); Barrandov tráva 5 227 → 4 997 m², záchyt 81,3 → 79,3 %, Most −3 % plochy. Barrandov proti DS26: kresba na trávě 6 434 → 5 227 m²,
  přesnost 0,899 → 0,911, záchyt dlažby 87,4 → 81,3 %; podklady `/mnt/project-files/ulice-katastr-trava/`. `amenity=bus_station` je parkoviště 501; silnice se ve
  sprintu uvnitř OSM parkoviště nekreslí (`sprint_parking_zone`). Kupky / prohlubně / jámy ve sprintu jen mimo zástavbu (`sprint_knolls_outside_town`,
  artefakty DMR 5G u domů). Srázy ve sprintu jen se skutečným skokem (`SPRINT_STEP_SIDE_RATIO`: strany sondy nejvýš 0,5 × sklon schodu)
  a ZABAGED `StupenSraz` jen do 3 m od ticků z DEM (`dem_step_zone`; Petr: cizí data náš algoritmus jen potvrzují).
- **Napojení silnic v lese a MTBO** (Petr 2026-10-27, job 4486336340e5 bez DTM): osa rozdělené vozovky se nepřemosťuje přes ostrůvek
  kruhového objezdu a končí na prstenci (`roundabout_islands`); užší OSM silnice se u uzlu rozvětvení se širší neořezává jako souběžná
  (`_fork_dists`, `FORK_RUN_MAX_M` 40 m, konec užší na širší a křížení v uzlu `FORK_END_RUN_MAX_M` 20 m); parkoviště z ≥ 80 % pod kresbou silnice se slije
  s ulicí i když je širší než pruh 4,5 m (`PARKING_UNDER_ROAD_SHARE`); silnice kreslená symbolem s výplní (MTBO `503` → 502.2,
  `is_major_road_code`) nekončí na okraji jiné silnice jako černá cesta.
  Osa rozdělené vozovky pokračuje přes obousměrný úsek za sloučením pásů až do křižovatky (do 60 m, `_extend_to_continuation`,
  Lamačova × K Barrandovu 2.43.5); jinak by mezi 502.0 a křižovatkou zůstal užší kus 502.1.
  Rampa odbočující z pruhu rozdělené vozovky (kreslené jednou osou) se po ořezu souběhu dotáhne po OSM čáře do kresby hlavní
  silnice a kolmo k její ose, i když OSM čára osu neprotne (`road_ends._into_band`, K Barrandovu 2.46.3, Petr Retest 6 2026-10-28).
  Krátké rozvětvení ze dvou jednosměrných ramen téže ulice (do 60 m, konce do 1,31 mm mapy od sebe, ve vrcholu do 60°) se kreslí
  jednou čarou po středu ramen (`fork_links`, Lipského u zastávky na Lamačově, Petr 2026-10-27 „jednou linií“, 2.43.6).
  Odbočovací rampa (nepojmenovaná jednosměrka do 80 m, oba konce do 50 m od křížení silnic, které spojuje, a míjí ho ≥ 5 m) se
  nekreslí – trojúhelník vedle křižovatky (`slip_lane_zone`, U Náhonu × K Barrandovu, Petr 2026-10-28: celý úsek jedním způsobem, 2.45.0).
- **MTBO koridor silnice** drží hystereze: k širokým kusům (≥ 9 m, ≥ 50 m) se připojí navazující úseky ≥ 5 m do 60 m (`CORRIDOR_BRIDGE_M`),
  jinak se silnice kreslila střídavě plochou a čárou.
- **Ploty z DTM (`filter_dubious_fences`):** plot s neznámým původem (`ZpusobPorizeniZPS = 99`) + `HraniceJinehoObjektu` se zahodí, když není u soukromé
  plochy. V menších obcích (např. Dobřichovice) má `ZPS_OPL` jen zlomek zahrad a budov (5 400 plotů typu 99, 47 zahrad), proto se jako důkaz berou i čáry
  `HraniceStavby` / `HraniceBudovy` z `ZPS_KR` (`load_construction_borders`, cache `.cons1.json`): plot, který se jich dotkne koncem nebo po nich vede, se
  ponechá. Plot na obrysu budovy (≤ 0,5 m) se nekreslí – budova má přednost (`cut_fences_by_buildings`, budovy = DTM + OSM bez protějšku). Budovy z DTM jsou
  v těchto obcích řídké, tvar budov je převážně z OSM.
- **Podezřelé ploty na hraně olivy:** filtr běží při přípravě DTM (na začátku jobu, ještě bez ZABAGED a OSM), proto `fences.json` ukládá i vynechané
  úseky (`dubious`) a při kreslení (`build_dtm_fence_parts`) se vrátí ty, které z ≥ 80 % délky leží do 0,5 m od okraje kreslené olivy
  (`fences_on_olive_edge`, `_load_dubious_fences`) – hranice soukromého pozemku. Dobřichovice: z 2 905 vynechaných se vrátí 1 505. Starší joby bez `dubious` se chovají jako dřív.
- **Propojení mezer mezi ploty** (`fence_gap_connectors`, sprint a les): dva volné konce téhož druhu plotu do 6 m, které na sebe míří (≤ 35°), se spojí
  čárou, pokud spojka leží do 1,5 m od kreslené olivy (OSM zahrada, oplocení z DTM, ZABAGED `ArealUceloveZastavby` / `OvocnySadZahrada` / `Hrbitov` – tak je oliva
  ve sprintu hlavně kreslená, `configs/zabaged.txt` „settlement“) a neprochází budovou, cestou ani jiným plotem. Bez olivy se nespojuje nic.
- **DTM mimo Prahu:** `dtm_sources` bere balíky z celostátního API DMVS pro všech 14 krajů (Vysočina ověřena 2026-10-26). Některé obce mají
  ZPS_OPL neúplné (Jihlava: 932 ploch budov proti 11 661 `BudovaDefinicniBod` v ZPS_KR); u obce s podílem pod 0,5 se plochy z jejího OPL
  neberou (`incomplete_opl_units`, klíč `incomplete_opl` ve `fences.json`), ploty z KR zůstávají a plochy kreslí OSM.
- **ID objektu z portálu DTM** je `<atr:ID>` v JVF (12–13 číslic); ID mohou být i v sadě **DI** (dopravní infrastruktura), kterou pipeline nepoužívá.
  Portál ukazuje živá data, balíky jsou měsíční export – čerstvý objekt v balíku být nemusí.
- **Zdroj kresby v GUI** (Petr 2026-10-27, 2.43.0): jedna volba „DTM“ (`dtm`: `1` DTM všude – od 3.18.0 výchozí i pro API,
  Petr 2026-11-06; `auto` = sprint z DTM, les + MTBO z OSM + ZABAGED; `0` bez DTM). OSM + ZABAGED se kreslí vždy tam, kde DTM není. Volby jobu `dtm_sprint` / `dtm_forest` (API je přijímá dál),
  `prepare_oom_map(use_dtm=…)`, podrobnosti v `DEV.md`. Lokální otočky s DTM volají `prepare_oom_map` s výchozím `use_dtm=True`.
- **Mixed je jediný režim v GUI** (Petr 2026-10-23): OSM je hlavní, ZABAGED (postupně opouštíme) a DTM (vtahujeme) kresbu doplňují.
  Příprava OSM (sdílená se sprintem) ale v `paths_mixed` zahazuje OSM silnice proti ZABAGED Ulice; les a MTBO je proto při kreslení vracejí
  z `paths_osm` (`mixed_osm_roads_missing`, bez souběžných užších – OSM×OSM dedup platí). ZABAGED Ulice / SilniceDalnice v lese a MTBO
  ustoupí OSM (dedup celé čáry jako Pěšina / Cesta) a zbytek se ořízne o kresbu OSM silnic (`mixed_osm_road_band`). Sprint beze změny.
  Dedup chodníků, spojky a pás kresby 502 berou silnice z `paths_osm`.
  Úzký koridor ze dvou čar, který odpadne jako plocha, kreslí obě původní čáry, jsou-li čitelné (`corridor_axis_features`), jinak osu.
- **Odsun objektů od cest v lese a MTBO** (`app/pipeline/path_clearance.py`) je pozdní krok `prepare_oom_map` nad hotovými objekty:
  osy cest bere z mapy (OSM i ZABAGED, 502–508, 532, MTBO 8xx), šířky ze sady symbolů. Budovy a body se posunou celé, oliva
  se ořízne o pás cesty (0,05 mm), zdi/ploty po bodech (0,2 mm) jen bez přiblížení k jiné cestě; max. 0,9 mm na mapě. Ploty se
  v lese a MTBO spojují, otáčejí čárkami k olivě a uzavřené se plní olivou jako ve sprintu. Lokální otočky dřív běžely s
  `path_source="osm"` – výchozí v produkci je `mixed` (část cest ze ZABAGED), ověřuj i v něm.
  **Srázy** (104, 201; ZABAGED StupenSraz i DEM, Petr 2026-10-26 Barrandov): sráz podél cesty se posune po bodech (až
  `CLIFF_MAX_SHIFT_MM` 1,5 mm; odstup o délku čárek navíc jen když cesta leží na straně čárek = vpravo od směru),
  křížení cesty a část na ploše 501 se vyřízne, drobky pod 0,5 mm pryč (`_clear_cliff`). Otočky s `include_dxf=False`
  srázy z DEM nemají, jen ZABAGED.

## Konfigurace a tajemství

- Lokálně vycházej z `.env.example`; skutečný `.env` necommituj.
- Na pve1 (`/opt/podkladarna`) i na NAS je `.env` vedle `docker-compose.nas-ab.yml`.
- `GHCR_OWNER=pjanecekatlangmaster` musí být lowercase.
- SMTP je nutné pro privátní joby a zpětnou vazbu.
- Důležité proměnné: `SMTP_HOST`, `SMTP_PORT`, `SMTP_ENCRYPTION`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_FROM_NAME`, `PUBLIC_BASE_URL`, `FEEDBACK_TO`, `PRIVATE_JOB_RETENTION_HOURS`.
- Zdravotní stav mailu lze ověřit přes `/api/health`, pole `mail_configured`.
