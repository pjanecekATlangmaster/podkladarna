# Deploy Podkladárna (ostrá A na Proxmoxu, test B na Synology NAS)

**Od 2026-11-07 běží ostrá A (`podkladarna.kibos.link`, port 8672, image `:stable`) na VM v Proxmoxu `pve1`**
(sekce 0). Test B (`pt.kibos.link`, port 8673, image `:latest`) zůstává na Synology NAS (sekce 9).
Sekce 1–8 popisují původní provoz na NAS (reverse proxy DSM, DNS, GHCR); pro B platí dál, pro A jen jako záloha.

---

## 0. Ostrá A na Proxmoxu (pve1)

| Vrstva | Nastavení |
|--------|-----------|
| **Cloudflare** | `podkladarna.kibos.link` oranžově (proxy); Origin Rule přepíše cílový port na **8672**; Configuration Rule SSL = **Flexible** jen pro tento hostname; nastavení zóny z sekce 4 (Rocket Loader atd. vypnuto) platí |
| **Router** | port 8672 z WAN na VM jen ze zdrojových rozsahů Cloudflare, jinak drop |
| **Proxmox pve1** | Proxmox VE 9 na ZFS RAID1, datový RAID jako LVM-thin `hdd`; firewall Datacentra zapnutý, správa (GUI 8006, SSH) jen z LAN a VPN |
| **VM** | Debian 13, Docker z repozitáře docker.com; firewall VM: 22 a 8672–8673 jen ze správy, 8672 z rozsahů Cloudflare (při změně rozsahů aktualizovat) |
| **Disky VM** | systém 40 GB a data 130 GB na `local-zfs` (`/opt/podkladarna`), cache 2 TB na `hdd` (`/opt/podkladarna/data/cache`, `df` 2113 GB, v Proxmoxu Backup vypnutý); strop cache v `/opt/podkladarna/data/.env` (ne v hlavním `.env`, ten do kontejneru předává jen proměnné z compose): `LIDAR_CACHE_MAX_GB=1500`, platí menší z něj a `LIDAR_CACHE_MAX_DISK_SHARE` × disk (výchozí 0,5) |
| **Síť** | adresy, rozsahy a pravidla routeru / firewallu jsou v soukromé provozní poznámce, ne v repozitáři |
| **Aplikace** | `/opt/podkladarna/` – `docker-compose.nas-ab.yml`, `update-nas-ab.sh`, `nas-lib.sh`, `.env` (chmod 600) beze změn proti NAS; spouští se jen služba `podkladarna` |

**GHCR:** balíček image je soukromý. VM potřebuje přihlášení (`docker login ghcr.io` jako root, nebo
`GHCR_USER` + `GHCR_TOKEN` v `.env`, classic PAT jen `read:packages`). Po expiraci tokenu přestane cron stahovat.

**Aktualizace A:** po akci „Promote to stable“ si VM nový image vezme sama (root crontab):

```cron
*/5 * * * * flock -n /tmp/update-ab.lock /opt/podkladarna/update-nas-ab.sh stable --if-idle >> /var/log/podkladarna-update.log 2>&1
```

Skript běžící job nepřeruší (`.deploy-drain`, čeká na `restart_safe: true` a žádný proces jobu v `docker top`; po změně skriptu v repu ho na VM zkopírovat ručně); `synowebapi` na VM není, kontejner se
zastaví přes docker. Ručně: `cd /opt/podkladarna && ./update-nas-ab.sh stable`.

**Ověření po nasazení:**

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8672/       # 200
curl -s http://127.0.0.1:8672/ | grep -o 'Podkladárna v[0-9.]*'       # verze
curl -s http://127.0.0.1:8672/api/health                              # pipeline_ready, mail_configured
docker logs --tail 50 podkladarna
```

**SMTP:** relay Microsoft 365 povoluje odesílatele podle IP – veřejná IP lokality pve1 musí být v konektoru.

**Upload LAZ** jde přes Cloudflare, limit těla požadavku 100 MB (Free/Pro).

**Zálohy:** Proxmox vzdump VM denně (mode Snapshot, cache disk vynechán) a denní kopie
`podkladarna.db` (`sqlite3 … ".backup …"`), `origin_salt` a `.env` mimo lokalitu. `origin_salt` nikdy nemazat
ani negenerovat znovu (HMAC statistiky původu jobů).

**Trvalá velká data na cache disku:** `/opt/podkladarna/data/cache/static/` (v kontejneru `/data/cache/static/`) drží ručně
stažené celostátní podklady, dnes `sk_ugkk/` (DMP 1.0 Slovenska, ZIP 155 GB + rozbalený TIFF; příprava – kód složku zatím
nečte, Slovensko je vypnuté). Automatický úklid cache ani
strop `LIDAR_CACHE_MAX_GB` na ni nesahá a ručně ji **nemazat** (stažení trvá hodiny). Do záloh nepatří: data jdou kdykoli
stáhnout znovu z opendata.skgeodesy.sk (CC BY 4.0, bez přihlášení). Před větší změnou snapshot na pve1:
`qm snapshot <VMID> pred-stable-$(date +%Y%m%d)`.

**Rollback A:** `IMAGE_TAG_A=<sha tag nebo digest>` v `/opt/podkladarna/.env` + `./update-nas-ab.sh stable`
(cron pak drží tento tag, po opravě řádek smazat). Nouzově zpět na NAS: na NAS spustit zastavený kontejner
`podkladarna` (data na NAS jsou ze dne přechodu) a v Cloudflare vrátit Origin Rule / DNS na NAS.

**Test B na NAS** dál podle sekce 9 (cron `update-nas-ab.sh test --if-idle`); cache a zámek slotu už A s B nesdílí.

---

## 1. Tok provozu

```
Internet
  → router (kibos.link DNS → veřejná IP NAS / DDNS)
  → Synology DSM (reverse proxy)
  → localhost:8672
  → kontejner podkladarna:8672
```

| Vrstva | Nastavení |
|--------|-----------|
| **DNS** | `podkladarna.kibos.link` → A/AAAA záznam na IP NAS (nebo CNAME na DDNS) |
| **Router** | Port forward **443** → NAS (HTTPS). Volitelně 80 → NAS pro redirect |
| **Synology** | Reverse Proxy: `podkladarna.kibos.link` → `http://127.0.0.1:8672` |
| **Docker** | Publish `8672:8672`, volume `./data:/data` |

Port **8672** nemusí být otevřený na routeru směrem ven — stačí reverse proxy na NAS (443 → 8672 interně).
Test B: `pt.kibos.link` → reverse proxy → `http://127.0.0.1:8673` (kontejner `podkladarna-test`, viz sekce 9).

---

## 2. GHCR – build a push (GitHub Actions)

1. V `.github/workflows/docker.yml` se image pushne na:
   `ghcr.io/<github_username>/podkladarna:latest`
2. Tag `:stable` (ostrá A) vzniká jen ručně GitHub akcí **Promote to stable**
   (`.github/workflows/promote-stable.yml`), která přetaguje stejný digest `:latest` → `:stable` (nic nebuilduje).
3. Compose soubory berou vlastníka z `GHCR_OWNER` (lowercase) v `.env`, v shellu:
   ```bash
   export GHCR_OWNER=vase_github_jmeno
   ```

Push do `master` (merge) spustí workflow `docker.yml`. Veřejný image na NAS:

```bash
# Image je vždy lowercase:
docker pull ghcr.io/pjanecekatlangmaster/podkladarna:latest   # test B
docker pull ghcr.io/pjanecekatlangmaster/podkladarna:stable   # ostrá A
```

CI drží **Docker layer cache** (`:buildcache` na GHCR + GitHub Actions cache).
Těžká vrstva PDAL/GDAL (~350 MB) se při běžné změně kódu nepřestaví a na NAS
se znovu nestahuje — jen menší vrstvy (app, configs). **Mapper CLI**
(stage `mapper-builder`, pin PR #2523) se cacheuje zvlášť; při nezměněném
pinu SHA se nepřestaví.

### Bez GitHub Actions (lokální build na vývojovém PC)

Když Actions neběží (vyčerpaný kredit), stejné tagy vzniknou z vývojového PC
(Windows + Docker Desktop). Jednorázově `docker login ghcr.io -u <login>` s osobním
tokenem (scope `write:packages`).

```powershell
.\scripts\release.ps1              # z čistého master: pytest, whats_new, build, push :latest + :<sha>
.\scripts\release.ps1 -NoPush      # jen testy a build
.\scripts\promote-stable.ps1       # po ověření na testu B: :latest -> :stable (stejný digest)
.\scripts\promote-stable.ps1 1a2b3c4
```

Bez Docker Desktop stejně z WSL (Ubuntu s Docker Engine, jednorázově
`sudo apt install -y docker.io docker-buildx python3-venv` a `sudo usermod -aG docker $USER`):

```bash
./scripts/release.sh               # stejné kroky jako release.ps1 (PYTHON=<venv>/bin/python pro pytest)
./scripts/promote-stable.sh [tag]
```

Release + nasazení na test B je jeden příkaz: `release.ps1` / `release.sh` po pushi (bez `-NoWait` / `--no-wait`)
čeká, až `https://pt.kibos.link/api/health` hlásí novou `APP_VERSION` (cron na NAS do 5 min, běžící job nechá
doběhnout), a ověří `200`. Ssh na NAS není potřeba. Stav se pozná jen podle verze: release bez nové `APP_VERSION` ohlásí
OK hned, i když nový image ještě nasazený není.
Ostrá A (pve1) se tímto nikdy nenasazuje, jen přes `promote-stable` a její cron.

Ve WSL pracuj s klonem na linuxovém disku (`~/podkladarna`), ne v `/mnt/c/...` – tam `git status`
kvůli filemode / CRLF hlásí změny a skript odmítne běžet; dockerd musí běžet (`sudo service docker start`).

Přihlášení ke GHCR z Windows přes gh: `gh auth refresh -s write:packages`, pak
`gh auth token | wsl docker login ghcr.io -u pjanecekatlangmaster --password-stdin`.

`release.ps1` / `release.sh` bere cache z `:buildcache` v GHCR, takže Mapper se znovu nekompiluje.
Crony na NAS (test B) a pve1 (ostrá A) se nemění, berou image z GHCR jako dřív.
Bez CI musí testy před mergem projít lokálně (nebo v cloudovém vlákně) na head SHA PR
a výsledek musí být v PR doložený; review agent je spustí znovu sám.

### Mapper CLI v image (georef PNG)

Image obsahuje headless OpenOrienteering Mapper (`/opt/mapper/bin/Mapper`)
sestavovaný z `mfbehrens/oo-mapper` `cli` @ `6dc1fd72`. Dockerfile nastaví:

| Env | Význam |
|-----|--------|
| `PODKLADARNA_MAPPER` | `/opt/mapper/bin/Mapper` |
| `PODKLADARNA_MAPPER_EXPORT` | `"{mapper}" --cli export --full-map -i "{omap}" -o "{png}" --dpi {dpi}` |
| `PODKLADARNA_MAPPER_CONVERT` | `"{mapper}" --cli convert -i "{omap}" -o "{ocd}" --output-format OCD12` |
| `QT_QPA_PLATFORM` | `offscreen` |

App doplní `{dpi}` = **300** pro georef ZIP. Po `.omap` volá convert → `.ocd`
(OCD12) do materiálového ZIPu. Web „Otevřít PNG“ zůstává Pillow.
GPL-3.0: viz `LICENSES.md` (zdroj + build recept / nabídka tarballu).

Workflow po buildu nastaví balíček GHCR jako **veřejný** (login na NAS není potřeba).

Jednorázově ručně (pokud by workflow selhal): GitHub → **Packages** → `podkladarna` → **Package settings** → **Change visibility** → Public.

---

## 3. Synology – složka na NAS

Např. `/volume1/docker/podkladarna/`. Pro A/B provoz (sekce 9) jsou potřeba:

```
podkladarna/
  update-nas-ab.sh          # aktualizace A (stable) a/nebo B (test)
  nas-lib.sh                # sdílené funkce (digest, health check, úklid)
  docker-compose.nas-ab.yml # compose bez buildu (jen GHCR image), služby podkladarna (A) a podkladarna-test (B)
  .env                      # GHCR_OWNER=pjanecekatlangmaster, SMTP… (vzor .env.example)
  data/                     # A: jobs, cache, SQLite (vytvoří se samo)
  data-test/                # B: jobs, SQLite (vytvoří se samo)
  shared/slots/             # sdílený zámek těžkého jobu
```

Soubory zkopírujte z repozitáře (`update-nas-ab.sh`, `nas-lib.sh`, `docker-compose.nas-ab.yml`).
První nasazení A/B: sekce 9.

### Aktualizace
Viz sekce 9, „Běžný tok“: B se aktualizuje samo cronem, ostrá A po akci **Promote to stable** příkazem

```bash
cd /volume1/docker/podkladarna
sudo ./update-nas-ab.sh stable
```

Ověření lokálně na NAS (očekáváno `200`) a verze v patičce webu:

```bash
curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8672/
```

Kdyby chodil mail „kontejner byl ukončen nečekaně“, v DSM: **Ovládací panel → Oznámení → Pravidla** a u Container Manageru vypnout „Neočekávaně zastaveno“. Ruční `docker compose down` ten mail pořád spustí.

Aktualizace **nepoužívá** `docker compose down` napřímo na běžící kontejner. Nejdřív ho zastaví přes `synowebapi` (stejně jako Stop v Container Manageru).

---

## 4. Synology Reverse Proxy

**Ovládací panel → Přihlašovací portál → Rozšířené → Reverse proxy**

| Pole | Hodnota |
|------|---------|
| Popis | Podkladarna |
| Zdroj – protokol | HTTPS |
| Zdroj – hostname | `podkladarna.kibos.link` |
| Zdroj – port | 443 |
| Cíl – protokol | HTTP |
| Cíl – hostname | `localhost` nebo `127.0.0.1` |
| Cíl – port | **8672** |

Certifikát: Let’s Encrypt pro `podkladarna.kibos.link` (Synology certifikát).

### Cloudflare (kibos.link)

Oranžový proxy rozbíjí mapu, i když `http://IP_NAS:8672` funguje: **Rocket Loader** přepíše Leaflet a SRI/skript spadne. WAF / Bot Fight umí zahodit i dlaždice.

V Cloudflare u této domény vypněte:

- Speed → Optimization → **Rocket Loader**
- Speed → **Auto Minify** u JavaScriptu
- Scrape Shield → **Email Address Obfuscation**
- Speed → **Polish / Mirage** (logo a PNG dlaždice)

Volitelně Cache Rule: `/static/*` a `/tiles/*` cache on, Skip Bot Fight.

Aplikace Leaflet servíruje sama (`data-cfasync="false"`). Dlaždice jdou nejdřív na OSM (jako lokální náhled), při chybě přes `/tiles/` na NAS.

### Upload velkých LAZ souborů (důležité)

LAZ data mají často **100–500 MB+**. Výchozí nginx limit na Synology je ~**1 MB** → upload přes HTTPS spadne hned (popup, **žádný log jobu**).

**Rychlý test:** nahrajte přes **`http://192.168.x.x:8672`** (bez reverse proxy). Pokud funguje, chybí limit na proxy.

**Trvalá oprava (HTTPS)** – zkopírujte z repa `deploy/synology-nginx-upload.conf` na NAS:

```bash
sudo cp deploy/synology-nginx-upload.conf /etc/nginx/conf.d/proxy_podkladarna.conf
sudo nginx -t && sudo synosystemctl restart nginx
```

Obsah souboru:

```nginx
client_max_body_size 0;
proxy_read_timeout 3600s;
proxy_send_timeout 3600s;
proxy_request_buffering off;
```

Případně restart Web Station / reverse proxy dle verze DSM.

Alternativa v DSM 7: **Ovládací panel → Přihlašovací portál → Rozšířené → Reverse proxy → Upravit → Vlastní záhlaví** nepomůže na velikost těla – nutná úprava nginx výše.

---

## 5. Router / DNS (kibos.link)

- **DDNS** na Synology (pokud nemáte statickou IP)
- DNS u registrátora:
  - `podkladarna.kibos.link` → IP NAS
  - nebo wildcard `*.kibos.link` pokud už používáte pro jiné služby

Router: forward **443** (a volitelně **80**) na **vnitřní IP NAS**, ne na jiný stroj.

---

## 6. Container Manager – limity

| Parametr | Doporučení (24 GB RAM NAS) |
|----------|----------------------------|
| `mem_limit` | 12g (v compose) |
| Restart policy | unless-stopped |
| Volume | `./data` persistent (B: `./data-test`) |

Limity a časové limity (env proměnné s výchozími hodnotami z `app/settings.py`; `docker-compose.nas-ab.yml` nastavuje `JOB_RETENTION_HOURS`, `MAX_ACTIVE_JOBS_PER_IP` a `MAX_JOBS_PER_IP_HOUR` (od 3.104.0 z host `.env`, výchozí 4)):

| Proměnná | Výchozí | Význam |
|----------|---------|--------|
| `JOB_TIMEOUT_MINUTES` | 90 | časový limit jobu |
| `SHARED_SLOT_WAIT_MINUTES` | `JOB_TIMEOUT_MINUTES` + 15 | jak dlouho job nejvýš čeká na sdílený slot (A/B) |
| `MAX_ACTIVE_JOBS_PER_IP` | 2 | souběžné joby z jedné IP |
| `MAX_JOBS_PER_IP_HOUR` | 4 | nové joby z jedné IP za hodinu |
| `MAX_JOBS_PER_IP_DAY` | 15 | nové webové joby z jedné IP za klouzavých 24 h (`0` vypne) |
| `MAX_JOBS_PER_NET_DAY` | 40 | nové webové joby ze sítě /24 (IPv6 /48) za 24 h; volněji kvůli CGNAT mobilních operátorů (`0` vypne) |
| `MAX_PRIVATE_JOBS_PER_EMAIL_DAY` | 8 | soukromé joby na jeden e-mail za klouzavých 24 h (aliasy +značka a tečky Gmailu se sčítají, API, ukázky a objednávky ne, IP z `RATE_LIMIT_EXEMPT_IPS` bez limitu); `0` vypne |
| `BANNED_EMAILS` | – | zablokované e-maily pro soukromé joby (čárkami, aliasy se sčítají; jen v `.env` na serveru, nikdy v repu); přehled `python -m app.origin_stats --emails` / `--email <adresa>` |
| `JOB_RETENTION_HOURS` | 48 | jak dlouho se drží hotové joby |
| `JOB_TRIM_AFTER_MINUTES` | 180 | po tolika minutách od doběhnutí jobu se smažou mezivýsledky (`work/` kromě souhrnů a náhledu, rozbalené kopie v `output/`); ZIP, náhled a log zůstávají do `JOB_RETENTION_HOURS`; 0 = nemazat |

Velikost výběru je absolutně nejvýš 25 km² (`MAX_BBOX_AREA_KM2`). Podle mapy: sprint 4 km², 1:7500 vždy 15 km², les bez MTBO 15 km², MTBO v 1:10 000 a 1:15 000 20 km² (`MTBO_MAX_BBOX_AREA_KM2`).

---

## 7. První test po deployi

1. Nejdřív na testu B: otevřít https://pt.kibos.link (po ostré A stejný postup na https://podkladarna.kibos.link)
2. Nový job – nahrát DMR + DMP (+ ZABAGED) z `testdata/` (`DMR5G.laz`, `DMP1G.laz`, `Zabaged.zip`) nebo vlastní výřez do 25 km²
3. Preset Sprint, spustit
4. Sledovat log, stáhnout ZIP a otevřít v OpenOrienteering Mapperu
5. Teprve potom **Promote to stable** (sekce 9)

---

## 8. Deploy checklist (A/B)

- [ ] GHCR workflow `docker.yml` proběhlo (zelená Actions), `:latest` je nový
- [ ] B (`pt.kibos.link`, port 8673) se aktualizovalo a testovací job prošel
- [ ] GitHub → Actions → **Promote to stable** → Run
- [ ] NAS: `cd /volume1/docker/podkladarna && sudo ./update-nas-ab.sh stable`
- [ ] `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8672/` → `200`, verze v patičce webu sedí
- [ ] Reverse proxy → 8672 (A) a 8673 (B), DNS + router → NAS, HTTPS funguje
- [ ] `/api/health` → `mail_configured: true`

---

## 9. A/B provoz (stabilní + test na jednom NAS)

Dvě instance ze stejného image repozitáře, každá s vlastními jobami a databází:

| | A – stabilní | B – test |
|---|---|---|
| Doména | `podkladarna.kibos.link` | `pt.kibos.link` (bez odkazů z A, `noindex`) |
| Port | 8672 | 8673 |
| Image | `:stable` | `:latest` (každý merge do `master`) |
| Data | `./data` | `./data-test` |
| Banner | žádný | „Testovací verze“ + odkaz na A |

Společné: **cache stažených dat** (`./data/cache`, v B připojená nad `./data-test`) a **zámek těžkého jobu** (`./shared/slots`) – počítá jen jeden job napříč A i B. Čekající job má štítek „čeká na uvolnění serveru“; druhá instance se o cizím jobu nedozví nic než „server je vytížený“.

### První nasazení A/B
1. GitHub → Actions → **Promote to stable** → Run (přetaguje `:latest` na `:stable`; bez toho A nenastartuje).
2. DNS (Cloudflare): `pt.kibos.link` → stejná IP jako `podkladarna.kibos.link`. DSM → Reverse Proxy: `pt.kibos.link` → `http://127.0.0.1:8673` + certifikát; stejné limity uploadu jako u A (sekce 4).
3. Na NAS do `/volume1/docker/podkladarna/`: `docker-compose.nas-ab.yml`, `update-nas-ab.sh`, doplnit `.env` (viz `.env.example`, sekce A/B).
4. Spustit `sudo ./update-nas-ab.sh both`.
5. Ověřit `curl http://127.0.0.1:8672/` a `:8673/` → 200 a banner na `https://pt.kibos.link`.

### Běžný tok
`merge do master` → workflow `docker.yml` publikuje `:latest` → B se aktualizuje (cron níže, nebo ručně `sudo ./update-nas-ab.sh test`) → ověření na `pt.kibos.link` → GitHub akce **Promote to stable** (`:latest` → `:stable`) → na NAS `cd /volume1/docker/podkladarna && sudo ./update-nas-ab.sh stable` → `curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8672/` = `200` a verze v patičce.
Automatická aktualizace B (cron, např. každých 5 min): `flock -n /tmp/update-ab.lock /volume1/docker/podkladarna/update-nas-ab.sh test --if-idle`. Bez nového image se kontejner nerestartuje. S novým image `update-nas-ab.sh` (A i B, i ručně) běžící job nepřeruší: založí `data/.deploy-drain` / `data-test/.deploy-drain` (nové joby se jen řadí do fronty – stav `queued` restart přežije a nová verze je spustí; job čekající na sdílený slot se vrátí do fronty), čeká, až `/api/health` hlásí `"restart_safe": true` (neběží job ani předstažení dat; vidět je i `"draining": true`) a `docker top` v kontejneru neukazuje proces `app.job_worker` / `app.prefetch` (dvakrát po sobě), a teprve pak restartuje. Neodpovídající aplikace (vytížená jobem) volno neznamená – rozhoduje jen `docker top` (od 4.51.2; dřív se neodpověď brala jako volno a cron A 2026-12-14 přerušil job). Limit `--wait-minutes=N` (výchozí `JOB_TIMEOUT_MINUTES` + 30); po něm se nasazení vzdá bez restartu a další běh cronu to zkusí znovu. `--force` restartuje hned (přeruší job). Zapomenutý `.deploy-drain` aplikace po 2 × `JOB_TIMEOUT_MINUTES` + 60 min ignoruje.
Kontejner s novým image `update-nas-ab.sh` nejdřív zastaví přes `synowebapi` (jako Stop v Container Manageru), aby DSM neposílal mail „stopped unexpectedly“; bez `synowebapi` (nebo bez práv) pokračuje jako dřív přes docker. Po úspěšném nasazení smaže zastavené zbytky `<id>_podkladarna*` a image `ghcr.io/<owner>/podkladarna` bez tagu, které žádný kontejner nepoužívá (nic jiného).
Rollback A: do `.env` `IMAGE_TAG_A=<sha tag nebo digest>` a `./update-nas-ab.sh stable`.

### Pozor
- Restart služby přeruší její běžící job. Aktualizujte instanci, která zrovna nepočítá.
- Sdílená cache: když B změní formát odvozené cache (reference, DTM JSON…), musí změnit i klíč / verzi formátu, aby A nečetl nekompatibilní soubor (`REF_CACHE_FORMAT` to už dělá).

## Env soubor (`.env` vedle compose)

```env
GHCR_OWNER=pjanecekatlangmaster

# SMTP – nutné pro privátní joby i zpětnou vazbu (POST /api/feedback)
SMTP_HOST=smtp.example.com          # např. <tenant>.mail.protection.outlook.com, port 25
SMTP_PORT=587
SMTP_ENCRYPTION=starttls
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM=podkladarna@example.com
SMTP_FROM_NAME=OB podklady
# PUBLIC_BASE_URL=https://podkladarna.example
# FEEDBACK_TO=provozovatel@example.com
```

`GHCR_OWNER` musí být **lowercase** – GHCR ukládá image jako `ghcr.io/pjanecekatlangmaster/podkladarna`.

**Problémy zdrojů dat (4.1.0):** každé selhání kontroly zdrojů jde do deníku `data/source_events.jsonl`
(bez osobních údajů). Okamžitý e-mail chodí jen o zdroji, bez kterého job selže, v zemích
`SOURCE_ALERT_COUNTRIES` (výchozí `CZ`); ostatní jen do deníku (souhrnný e-mail je od 4.39.4 ve výchozím stavu vypnutý,
`SOURCE_DIGEST_HOURS=0`; zapne ho např. `SOURCE_DIGEST_HOURS=24`). Deník jde číst přes `GET /api/source_events?days=7` s hlavičkou
`Authorization: Bearer <SOURCE_EVENTS_TOKEN>`; token patří jen do `data/.env` (bez něj endpoint vrací 404).

`docker-compose.nas-ab.yml` předává `SMTP_*` / `PUBLIC_BASE_URL` / `FEEDBACK_TO`
z tohoto `.env` do kontejneru. Od **2.2.12** má compose **product default**
`SMTP_HOST` (M365 relay) a `PUBLIC_BASE_URL=https://podkladarna.kibos.link`
i když host `.env` SMTP řádky nemá. Image navíc při prázdném injectu
doplní stejné defaulty (detekce `/.dockerenv`).

Samotný `.env` u compose **není** automaticky celý injectnutý – bez řádků
v `environment:` (starý compose před #55) kontejner SMTP z host `.env`
nevidí.

Host `.env` se při aktualizaci nepřepisuje a hodnoty SMTP se nevypisují do logu; `update-nas-ab.sh` compose nesyncuje, nový `docker-compose.nas-ab.yml` zkopírujte na NAS ručně.
Po recreate `printenv` v kontejneru ukáže `SMTP_*` z host `.env` (nebo compose defaults).

Po změně `.env` (bez změny compose): `sudo ./update-nas-ab.sh <test|stable|both>` pro dotčenou instanci.

Alternativa od 2.2.10 (`data/.env` na volume): od **2.2.11** doplní i klíče,
které compose injectne jako prázdné (`SMTP_HOST=`). Restart kontejneru stačí.
Health `/api/health` má `mail_configured` (true/false, bez hesel).

## Statistika původu jobů (od 3.14.0)

Kdo zadává joby (jeden člověk, nebo různí), se dá zjistit z interní tabulky `job_origin`
v `data/podkladarna.db` (test B: `data-test/podkladarna.db`). API ani web ji nečtou.

- **Co ukládá:** čas založení, id jobu, příznak API klienta (Stavitel) a privátního jobu,
  preset, typy map, bbox a konečný stav (doplní se při úklidu jobu).
- **IP a e-mail jen jako značky:** IP adresa, její síť (IPv4 /24, IPv6 /48) a u privátních jobů
  e-mail se ukládají jako 12znakový otisk HMAC-SHA256 s tajnou solí `data/origin_salt`
  (vznikne sama při prvním jobu, A a B mají každá svou). Stejný zdroj = stejná značka,
  zpět adresu zjistit nejde. Smazáním `origin_salt` dostanou nové joby jiné značky
  (staré už nejdou porovnat s novými).
- **Retence:** `ORIGIN_RETENTION_DAYS` v `.env` (výchozí 365); starší řádky maže úklid jobů.
  Smazání jobu (48 h) řádek nesmaže. Při startu 3.14.0 se doplní joby, které ještě existují.

Přehled na NAS (repozitář ani skript není potřeba kopírovat, je v image):

```bash
cd /volume1/docker/podkladarna
sudo docker exec podkladarna python -m app.origin_stats                        # dnešek (UTC)
sudo docker exec podkladarna python -m app.origin_stats 2026-11-05             # jeden den
sudo docker exec podkladarna python -m app.origin_stats 2026-11-01 2026-11-05  # období včetně obou dnů
sudo docker exec podkladarna-test python -m app.origin_stats                   # test B
```

Výstup: počet jobů, rozdělení API / privátní / veřejný, počet různých IP, sítí a e-mailů,
pak joby seskupené podle značky IP (`IP <značka> (síť <značka>): N jobů`) a u každého
čas, id, stav, preset, typy map, druh, značka e-mailu, střed území (lat,lon) a název
(jen u jobů, které ještě úklid nesmazal). Víc IP se stejnou značkou sítě = nejspíš stejný
poskytovatel nebo místo.

## 10. Rychlá oprava zdrojů bez nového image (od 4.32.0)

Při výpadku nebo změně zahraničního zdroje výšek (429, přetížení, změněné API) jde opravu dostat na A
bez buildu a Promote. Platí jen pro zdroj, který se opravuje (země se stejným klíčem `elevation`
v `configs/countries.yaml`); Česko a ostatní země jedou dál kódem image. Kód `app/source_overrides.py`.

- **Ladění** `data/source_overrides/tuning.yaml`: jen `workers` (souběžná stahování 1–8), `disabled`
  (zdroj dočasně vypnutý: nový job se odmítne s hláškou „dočasně vypnutý kvůli opravě“) a `note`.
  Neplatný soubor se nepoužije celý.
- **Oprava kódu**: kopie `app/pipeline/elevation_raster.py` z commitu, který už je v `master` (po review
  a mergi). `install` ověří přes GitHub API, že commit je v `master`, otisk souboru, že verze opravy je
  novější než image a že se s image načte. Job ji použije jen pro uvedené zdroje a zapíše do logu
  „Oprava zdroje …: kód z commitu …“. Po Promote image s opravou se sama přestane používat.
- Každý job běží ve vlastním procesu, změna platí od dalšího jobu, restart není potřeba.
  `install` a `remove` při běžícím jobu odmítnou.

Postup na ostré A, ve VM (`ssh root@<VM>`, pak přepni se na roota příkazem `su -`, bez sudo):

```bash
# 1. kontrola: stav oprav a zda neběží job (čeká se "busy": false)
cd /opt/podkladarna
docker exec podkladarna python -m app.source_overrides status
curl -s http://127.0.0.1:8672/api/health
```

```bash
# 2a. ladění (např. Slovinsko CLSS po 429 jen jedno stahování)
mkdir -p data/source_overrides
cat > data/source_overrides/tuning.yaml <<'YAML'
si_clss:
  workers: 1
  note: "429 od 24. 11."
YAML
docker exec podkladarna python -m app.source_overrides check   # má vyjít „v pořádku“
```

```bash
# 2b. oprava kódu z mergnutého commitu (SHA pošle Claude po mergi PR)
docker exec podkladarna python -m app.source_overrides install --source si_clss --commit <sha>
docker exec podkladarna python -m app.source_overrides status   # u zdroje „aktivní“
```

```bash
# 3. ověření: další job té země má v logu řádek „Oprava zdroje si_clss: kód z commitu …“
#    nebo „Ladění zdrojů: si_clss – souběžnost 1“
```

Návrat ke kódu image (rollback):

```bash
docker exec podkladarna python -m app.source_overrides remove --source si_clss   # nebo --all
# ladění vypnout přejmenováním (bezpečnější než rm, jde vrátit zpět):
mv data/source_overrides/tuning.yaml data/source_overrides/tuning.yaml.off
```

Test B na NAS stejně, jen `sudo docker exec podkladarna-test …` a složka `data-test/source_overrides`.
Kontejner potřebuje pro `install` přístup na `api.github.com` (veřejné repo, bez tokenu).

### 10.1 Bez připojení na server: hlídač oprav z master (od 4.34.0)

Petr 2026-11-25: opravy zdrojů se na ostrou A nasazují samy, bez připojování na server. Webový proces
(`app/source_fixes.py`) každých 10 minut přečte z GitHubu `configs/source_fixes.yaml` z větve `master`
(jen čtení, veřejné repo, žádný příchozí přístup ani klíč) a nasadí, co v něm je:

- `tuning:` (stejná pole jako ruční `tuning.yaml`) → `data/source_overrides/tuning_auto.yaml`, ruční `tuning.yaml` má přednost;
- `patches:` (zdroje + celé SHA commitu z master) → stejné kontroly jako ruční `install`, jen když neběží job;
- řádek, který ze souboru zmizí, hlídač vrátí (jen to, co sám nasadil; ruční opravy nechá);
- job, který s opravou selže (mimo potvrzený výpadek zdroje), opravu vrátí a týž commit se už nezkouší;
- o každé změně přijde e-mail na `FEEDBACK_TO`; stav je v `GET /api/health` → `source_fixes` (i přes Omapic).

**Schválení = merge PR**, který mění `configs/source_fixes.yaml`. Ten merguje jen Petr (jde to z telefonu
v aplikaci GitHub); agenti ani review agent takový PR nemergují. Do 10–15 minut po merge (cache GitHubu
až 5 min + interval hlídače) je oprava na A, pokud zrovna neběží job.

Vypnutí: z telefonu smazat řádky v souboru (PR + merge) = návrat ke kódu image. Úplně vypnout hlídač:
`SOURCE_FIXES_AUTO=0` v `data/.env` a `docker restart podkladarna` (při `busy: false`).
Ručně (jako root, `su -`, ve VM v `/opt/podkladarna`):

```bash
docker exec podkladarna python -m app.source_fixes status   # stav, poslední kolo, nasazené opravy
docker exec podkladarna python -m app.source_fixes sync     # jedno kolo hned
```

Hlídač běží i na testu B (`:latest`); opravy kódu tam přeskočí, protože image je už obsahuje, ladění platí stejně.
Restart ani nový kód mimo `elevation_raster.py` touto cestou nejdou – to je dál Promote celého image.
