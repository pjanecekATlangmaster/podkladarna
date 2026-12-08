"""Smoke test Mapper CLI v Docker image: .omap z pipeline → georef PNG + OCD12.

Spouští se při ``docker build`` (viz Dockerfile). Mapa má stejnou S-JTSK
georeferenci jako joby, takže odhalí i chybějící PROJ data / fonty. Při chybě
vypíše celý stderr Mapperu a skončí nenulově.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

from app.pipeline.oom_preview import (
    MapperConvertError,
    MapperExportError,
    _png_size,
    run_mapper_convert,
    run_mapper_export,
)
from app.pipeline.package_oom import prepare_oom_map

# Střed výřezu je mapové (0, 0). Čtverec ±15 mm dá při 150 DPI přes 50 px na obě strany.
_MARK_HALF_MU = 15000


def mark_empty_map_xml(xml: str) -> str:
    """Prázdná mapa nemá po odebrání tiráže objekt v tiskové ploše.

    Fialový rám 708 se už nekreslí a export Mapperu ho dřív jediný vyplňoval.
    Bez čáry ``--full-map`` skončí „map has no content in the selected print area“
    a Docker image se neodešle. Do hlavní části proto jde čtverec vrstevnice
    (vodorovná čára dala PNG 60×1 a neprošla kontrolou výšky).
    """
    needle = '<objects count="0"/>'
    if needle not in xml:
        return xml
    tag = re.search(r'<symbol type="2" [^>]*code="101\.0"[^>]*>', xml)
    if tag is None:
        raise RuntimeError("mapper_smoke: prázdná mapa a v sadě chybí vrstevnice 101.0")
    symbol = re.search(r'\bid="(\d+)"', tag.group(0))
    if symbol is None:
        raise RuntimeError("mapper_smoke: symbol 101.0 nemá id")
    half = _MARK_HALF_MU
    ring = f"-{half} -{half};{half} -{half};{half} {half};-{half} {half};-{half} -{half};"
    marked = (
        '<objects count="1">\n'
        f'                    <object type="1" symbol="{symbol.group(1)}">\n'
        f'                        <coords count="5">{ring}</coords>\n'
        '                        <pattern rotation="0"><coord x="0" y="0"/></pattern>\n'
        '                    </object>\n'
        '                </objects>'
    )
    return xml.replace(needle, marked, 1)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="mapper_smoke_") as tmp:
        root = Path(tmp)
        work = root / "work"
        work.mkdir()
        omap = prepare_oom_map(
            work,
            root / "smoke-les.omap",
            map_name="smoke",
            scale=10000,
            preset_id="forest_10000",
            bbox_wgs84=(14.40, 50.08, 14.41, 50.085),
            built_refs=None,
        )
        if omap is None or not omap.is_file():
            print("mapper_smoke: prepare_oom_map nevytvořil .omap", file=sys.stderr)
            return 1
        omap.write_text(mark_empty_map_xml(omap.read_text(encoding="utf-8")), encoding="utf-8")
        png = root / "smoke-les.png"
        try:
            run_mapper_export(omap, png, dpi=150, log=print, full_stderr=True)
            ocd = run_mapper_convert(omap, log=print)
        except (MapperExportError, MapperConvertError) as exc:
            print(f"mapper_smoke: FAIL {exc}", file=sys.stderr)
            return 1
        w, h = _png_size(png)
        if w < 50 or h < 50:
            print(f"mapper_smoke: PNG podezřele malý {w}×{h}", file=sys.stderr)
            return 1
        if ocd is None or not ocd.is_file():
            print("mapper_smoke: convert nevytvořil .ocd", file=sys.stderr)
            return 1
        print(f"mapper_smoke: OK export {w}×{h} @150 DPI, {ocd.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
