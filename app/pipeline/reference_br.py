"""Brazílie – Santa Catarina (beta): výšky státního leteckého snímkování 2010–2012 z WCS portálu SIG@SC.

- **Výšky** (Governo de Santa Catarina, „O acesso ao dado é livre“, uvést zdroj; bez účtu): MDT (terén) a MDS (povrch)
  1 m pro celý stát (~95 700 km²) z WCS GeoServeru ``sigsc.sc.gov.br/sigserver``. Souřadnice SIRGAS 2000 / UTM 22S
  (EPSG:31982), výšky nadmořské (Imbituba), nic se nepřevádí. Stahovací stránka portálu (``/download``) chce přihlášení
  Gov.BR, WCS ne (Fees a AccessConstraints NONE).
- Oba modely jsou z leteckých snímků (stereofotogrammetrie), ne z laseru: udávaná výšková přesnost 1 m, pod hustým lesem
  je terén jen interpolovaný mezi lomovými hranami (proto upozornění ``photo_terrain`` a ``green: photo``).
- Služba neuvádí NoData: díry (moře, spáry mezi listy široké desítky metrů) mají hodnotu 0, ojediněle −9999 / −32767
  nebo nesmyslně velké číslo. ``sc_clean`` je převede na NoData.
- Spáry mezi listy (pruhy bez dat vysoké 40–70 m, v terénu a povrchu na jiných místech) jsou vada nejjemnější úrovně
  mozaiky na serveru, ne výpadek: opakovaný dotaz vrací totéž, ale úroveň 2 m má na jejich místě platná data
  (Florianópolis, Joinville 2026-12-23). ``fill_from_coarse`` je z ní doplní; úroveň 2 m je proti 1 m posunutá
  o 0–2 m podle okna, posun se dohledá na společných datech (pak sedí na 0,1 m v terénu, 0,3–0,5 m v povrchu).

Stav služby hlídá ``app.source_status`` (malé okno terénu ve Florianópolis).
"""

from __future__ import annotations

import numpy as np

SC_CRS = "EPSG:31982"
SC_WCS = "https://sigsc.sc.gov.br/sigserver/wcs"
SC_COVERAGES = {"dtm": "SIGSC:MDT-2012", "dsm": "SIGSC:MDS-2012"}
SC_MAX_SIDE_M = 2000.0  # GeoTIFF bez komprese: 2 × 2 km ≈ 16–25 MB, 5–20 s
SC_BUFFER_M = 20.0
SC_MAX_ELEVATION_M = 2000.0  # nejvyšší vrchol státu Morro da Boa Vista 1 827 m


SC_COARSE = 2  # úroveň mozaiky (dělitel rozlišení), ze které se doplní spáry nejjemnější úrovně
SC_GAP_MIN_SHARE = 0.001  # menší podíl buněk bez dat se z hrubší úrovně nedoplňuje (dopočet z okolí stačí)
SC_SHIFT_MAX_M = 3.0


def sc_url(kind: str, box: tuple[float, float, float, float], *, div: int = 1) -> str:
    """GetCoverage okna v EPSG:31982 (hrany na celé metry, pixel 1 m, s ``div`` hrubší úroveň mozaiky)."""
    x0, y0, x1, y1 = box
    return (
        f"{SC_WCS}?SERVICE=WCS&VERSION=1.0.0&REQUEST=GetCoverage&COVERAGE={SC_COVERAGES[kind]}&CRS={SC_CRS}"
        f"&BBOX={x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}&WIDTH={round(x1 - x0) // div}&HEIGHT={round(y1 - y0) // div}&FORMAT=GeoTIFF"
    )


SC_ELEVATION_PROBE = sc_url("dtm", (743000.0, 6945000.0, 743050.0, 6945050.0))


def sc_clean(grid: np.ndarray, nodata: float) -> np.ndarray:
    """Hodnoty mimo (0, ``SC_MAX_ELEVATION_M``) a nekonečna → ``nodata``."""
    ok = np.isfinite(grid) & (grid > 0.0) & (grid < SC_MAX_ELEVATION_M)
    return np.where(ok, grid, nodata).astype("float32")


def _sample(coarse: np.ndarray, shape: tuple[int, int], rows, cols, shift: tuple[float, float], nodata: float):
    """Bilineárně ``coarse`` ve středech buněk (``rows``, ``cols``) jemné mřížky ``shape`` posunutých o ``shift``
    (řádky, sloupce); kde by do hodnoty vstoupila buňka bez dat, ``nodata``."""
    from scipy.ndimage import map_coordinates

    at = [
        (rows + 0.5 + shift[0]) * coarse.shape[0] / shape[0] - 0.5,
        (cols + 0.5 + shift[1]) * coarse.shape[1] / shape[1] - 0.5,
    ]
    ok = coarse != np.float32(nodata)
    weight = map_coordinates(ok.astype("float32"), at, order=1, mode="nearest")
    value = map_coordinates(np.where(ok, coarse, 0.0).astype("float32"), at, order=1, mode="nearest")
    return np.where(weight > 0.999, value, np.float32(nodata))


def fill_from_coarse(fine: np.ndarray, coarse: np.ndarray, nodata: float) -> tuple[np.ndarray, float]:
    """Buňky ``fine`` bez dat doplní z hrubší úrovně téhož okna; vrátí (mřížka, podíl doplněných buněk).

    Hrubší úroveň je proti jemné posunutá o zlomky až jednotky metrů: posun (krok 0,5 m do ``SC_SHIFT_MAX_M``)
    s nejmenším rozptylem rozdílů na společných datech. Platné buňky ``fine`` se nemění."""
    missing = fine == np.float32(nodata)
    if not missing.any() or not (coarse != np.float32(nodata)).any():
        return fine, 0.0
    step = max(1, min(fine.shape) // 200)
    rows, cols = np.mgrid[0:fine.shape[0]:step, 0:fine.shape[1]:step]
    truth = fine[rows, cols]
    best, shift = None, (0.0, 0.0)
    offsets = np.arange(-SC_SHIFT_MAX_M, SC_SHIFT_MAX_M + 0.1, 0.5)
    for dy, dx in sorted(((float(a), float(b)) for a in offsets for b in offsets), key=lambda s: abs(s[0]) + abs(s[1])):
        value = _sample(coarse, fine.shape, rows, cols, (dy, dx), nodata)
        both = (truth != np.float32(nodata)) & (value != np.float32(nodata))
        if both.sum() < 100:
            continue
        spread = float(np.mean(np.abs(value[both] - truth[both])))
        if best is None or spread < best - 1e-6:
            best, shift = spread, (dy, dx)
    r, c = np.nonzero(missing)
    out = fine.copy()
    out[r, c] = _sample(coarse, fine.shape, r, c, shift, nodata)
    return out, float((out[r, c] != np.float32(nodata)).sum()) / fine.size
