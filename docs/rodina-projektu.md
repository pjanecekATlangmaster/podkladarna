# Rodina projektů: společný vzhled a seznam

Podkladárna / Omapic je hlavní projekt a má u společných věcí poslední slovo. Stavitel, O-Hra, Mapař (anglicky OMapper) a Roznos je přebírají
a mohou je připomínkovat. Weby jsou jinak samostatné: odkazují na sebe obyčejnými odkazy, data si nepředávají.

## Co je společné

| Soubor (zdroj je v tomto repu) | Obsah |
|---|---|
| `configs/related_projects.yaml` | názvy, adresy a věty česky a anglicky, zapnuto / vypnuto, který web na koho odkazuje (`sites`) |
| `web/static/family.css` | barvy, písmo a pruh s odkazy v hlavičce (`.product-switch`) |

Sjednocuje se identita, ne rozhraní (Petr 2026-12-23): má být poznat, že weby patří k sobě, ale každý vypadá tak, jak to
potřebuje jeho použití.

- **Povinné:** společné barvy a písmo z `family.css`, pruh rodiny v hlavičce, názvy a adresy ze seznamu.
- **Povinné od 2026-12-23 (Petr):** přepínač jazyka je v hlavičce (u aplikace přes celou obrazovku v nabídce otevírané
  z hlavičky), ne v patičce. Patička neodkazuje na náš zdrojový kód; repozitáře zůstávají veřejné. Odkazy na zdroje dat
  a cizí licence v patičce zůstávají. Každý web má vlastní ikonku, i Roznos (ne ikonku Stavitele).
- **Názvy (Petr 2026-12-23):** anglicky podle domény (OCourse, OHang, OGame, OMapper, Omapic), česky Stavitel, Roznos, O-Hra,
  Mapař, Podkladárna. V pruhu v hlavičce má každý název vysvětlivku (`hint` ze seznamu) v
  `<a href="…">OHang<span class="product-hint"> Control placing</span></a>`; vzhled je ve `family.css`.
- **Beta (Petr 2026-12-23):** Stavitel, Roznos a Mapař jsou beta. V seznamu mají `beta: true`, v odkazech na ně stojí za názvem
  `<span class="product-beta"> beta</span>` a stejně se označí i samy ve své hlavičce.
- **Volné:** rozložení, ovládací prvky, velikosti, obrazovky aplikace (mapa, hra, práce v terénu), logo a odstín `--accent`
  (Podkladárna zelená, Stavitel tyrkysová, O-Hra modrá). Texty stránek ani komponenty se nesdílejí. Kde pruh na pracovní
  obrazovce překáží, stačí na úvodní stránce, na telefonu může být v nabídce.
- **Tmavý režim:** `family.css` má jen světlé barvy. Web, který tmavý režim potřebuje, si je v něm přepíše ve vlastním stylu.

## Jak soubory převzít

- Zkopírovat beze změny do svého repa a poznamenat commit, ze kterého kopie je. Repo je veřejné, stačí
  `https://raw.githubusercontent.com/pjanecekATlangmaster/podkladarna/<commit>/<cesta>`.
- `family.css` načíst před vlastním stylem a v něm nastavit jen `--accent`. Kopii neupravovat; co nesedí, patří do připomínky.
- Ze seznamu zobrazit záznamy s `enabled: true`, které mají vlastní web v `sites`, a jen s adresou `https://`.
- Za běhu se nic nestahuje. Zastaralou kopii má test jen ohlásit, ne shodit: změna v Podkladárně nesmí blokovat cizí PR.

## Připomínky a návrhy z ostatních projektů

1. Poslat koordinátorovi projektu Podkladárna zprávu začínající „Rodina:“ – web a stav (posuzuji / PR otevřený / nasazeno /
   nepřevezmu a proč), commit společných souborů, co nevyhovuje a návrh, změny názvu, adresy nebo jazyka webu. Posílá se
   po posouzení, po nasazení a při každé takové změně. Když zpráva nejde poslat, předá ji Petr nebo issue „Rodina: …“ v tomto
   repu. Repo je veřejné: žádné interní adresy, údaje uživatelů ani kód soukromých projektů.
2. Podkladárna návrh posoudí a odpoví: přijato (PR a nový commit), upraveno, nebo zamítnuto s důvodem. Spor rozhoduje Petr.
3. Změna, která ostatním webům mění vzhled nebo maže proměnnou, se nejdřív ohlásí všem projektům, aby se k ní mohly
   vyjádřit před mergem. Nový nebo opravený odkaz v seznamu ohlášení nepotřebuje.
4. Po mergi si web převezme novou kopii vlastním PR, až se mu to hodí.
