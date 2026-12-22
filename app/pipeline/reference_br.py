"""Brazílie – Santa Catarina (beta): výšky státního leteckého snímkování 2010–2012 z WCS portálu SIG@SC.

- **Výšky** (Governo de Santa Catarina, „O acesso ao dado é livre“, uvést zdroj; bez účtu): MDT (terén) a MDS (povrch)
  1 m pro celý stát (~95 700 km²) z WCS GeoServeru ``sigsc.sc.gov.br/sigserver``. Souřadnice SIRGAS 2000 / UTM 22S
  (EPSG:31982), výšky nadmořské (Imbituba), nic se nepřevádí. Stahovací stránka portálu (``/download``) chce přihlášení
  Gov.BR, WCS ne (Fees a AccessConstraints NONE).
- Oba modely jsou z leteckých snímků (stereofotogrammetrie), ne z laseru: udávaná výšková přesnost 1 m, pod hustým lesem
  je terén jen interpolovaný mezi lomovými hranami (proto upozornění ``photo_terrain`` a ``green: photo``).
- Služba neuvádí NoData: díry (moře, spáry mezi listy široké desítky metrů) mají hodnotu 0, ojediněle −9999 / −32767
  nebo nesmyslně velké číslo. ``sc_clean`` je převede na NoData, spáry pak zacelí běžné doplnění terénu.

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


def sc_url(kind: str, box: tuple[float, float, float, float]) -> str:
    """GetCoverage okna v EPSG:31982 (hrany na celé metry, pixel 1 m)."""
    x0, y0, x1, y1 = box
    return (
        f"{SC_WCS}?SERVICE=WCS&VERSION=1.0.0&REQUEST=GetCoverage&COVERAGE={SC_COVERAGES[kind]}&CRS={SC_CRS}"
        f"&BBOX={x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f}&WIDTH={round(x1 - x0)}&HEIGHT={round(y1 - y0)}&FORMAT=GeoTIFF"
    )


SC_ELEVATION_PROBE = sc_url("dtm", (743000.0, 6945000.0, 743050.0, 6945050.0))


def sc_clean(grid: np.ndarray, nodata: float) -> np.ndarray:
    """Hodnoty mimo (0, ``SC_MAX_ELEVATION_M``) a nekonečna → ``nodata``."""
    ok = np.isfinite(grid) & (grid > 0.0) & (grid < SC_MAX_ELEVATION_M)
    return np.where(ok, grid, nodata).astype("float32")
