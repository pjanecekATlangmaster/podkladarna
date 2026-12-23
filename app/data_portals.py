"""Portály s výškovými daty, která si zadavatel stáhne sám a nahraje (``app.user_sources``, Petr 2026-12-22).

Zdrojem je registr ``configs/data_sources.yaml`` (pole ``download``), aby se odkazy nikde neopakovaly. Uvádí se jen
veřejné stránky pro člověka u zdrojů, které Omapic sám nestahuje; přihlášení ani CAPTCHA portálu se neobchází.
"""

from __future__ import annotations

import json
from functools import lru_cache
from html import escape
from pathlib import Path

import yaml

from app import countries

REGISTRY = Path(__file__).resolve().parent.parent / "configs" / "data_sources.yaml"
AREAS_FILE = REGISTRY.parent / "countries" / "portals.geojson"


@lru_cache(maxsize=1)
def _entries() -> tuple[dict, ...]:
    sources = (yaml.safe_load(REGISTRY.read_text(encoding="utf-8")) or {}).get("sources") or []
    return tuple({"id": s["id"], "provider": s.get("provider") or "", **s["download"]} for s in sources if s.get("download"))


def _text(value: dict, lang: str) -> str:
    return str(value.get(lang) or value.get("en") or "")


def portals(lang: str) -> list[dict]:
    """``[{country, links: [{url, note}]}]`` seřazené podle názvu státu v jazyce stránky."""
    grouped: dict[str, list[dict]] = {}
    for e in _entries():
        grouped.setdefault(_text(e["country"], lang), []).append({"url": e["url"], "note": _text(e["note"], lang)})
    return [{"country": name, "links": grouped[name]} for name in sorted(grouped, key=str.casefold)]


def _links_html(links: list[dict]) -> str:
    return "".join(
        f'<li><a href="{escape(ln["url"], quote=True)}" target="_blank" rel="noopener noreferrer">'
        f'{escape(ln["url"].split("/")[2])}</a> – {escape(ln["note"])}</li>'
        for ln in links
    )


@lru_cache(maxsize=1)
def _areas() -> dict[str, dict]:
    """Obrys území portálu podle id zdroje (``scripts/portal_areas.py``)."""
    data = json.loads(AREAS_FILE.read_text(encoding="utf-8"))
    return {f["properties"]["source"]: f["geometry"] for f in data["features"]}


def map_areas() -> list[dict]:
    """Obrysy pro mapu v GUI: tady si výšky stáhne zadavatel sám. Nabízené země se kreslí přes ně."""
    return [{"geometry": g} for g in _areas().values()]


def for_bbox(bbox, lang: str) -> dict | None:
    """Portál pro výřez ``{country, url, note}`` podle největšího podílu výřezu, nebo ``None``, když žádný neznáme."""
    box = tuple(float(v) for v in bbox)
    best, best_share = None, 0.0
    for e in _entries():
        geometry = _areas().get(e["id"])
        if geometry is None:
            continue
        share = countries.rings_share(box, tuple(tuple(map(tuple, poly[0])) for poly in geometry["coordinates"]))
        if share > best_share:
            best, best_share = e, share
    if best is None:
        return None
    return {"country": _text(best["country"], lang), "url": best["url"], "note": _text(best["note"], lang)}


def list_html(lang: str) -> str:
    """Všechny portály pro stránku návodu (``/own-data``)."""
    return "<ul>" + "".join(
        f'<li><strong>{escape(p["country"])}</strong><ul>{_links_html(p["links"])}</ul></li>' for p in portals(lang)
    ) + "</ul>"
