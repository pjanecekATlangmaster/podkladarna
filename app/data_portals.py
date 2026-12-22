"""Portály s výškovými daty, která si zadavatel stáhne sám a nahraje (``app.user_sources``, Petr 2026-12-22).

Zdrojem je registr ``configs/data_sources.yaml`` (pole ``download``), aby se odkazy nikde neopakovaly. Uvádí se jen
veřejné stránky pro člověka u zdrojů, které Omapic sám nestahuje; přihlášení ani CAPTCHA portálu se neobchází.
"""

from __future__ import annotations

from functools import lru_cache
from html import escape
from pathlib import Path

import yaml

REGISTRY = Path(__file__).resolve().parent.parent / "configs" / "data_sources.yaml"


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


def select_html(lang: str) -> str:
    """Výběr státu a skryté odkazy na portály; stát ukáže ``app.js`` podle ``data-portal``."""
    items = portals(lang)
    options = "".join(f'<option value="{i}">{escape(p["country"])}</option>' for i, p in enumerate(items))
    lists = "".join(f'<ul class="data-portal" data-portal="{i}" hidden>{_links_html(p["links"])}</ul>' for i, p in enumerate(items))
    return (
        '<label>{{h:web.page.user_sources.portal}}\n'
        '            <select id="user-sources-portal"><option value="">{{h:web.page.user_sources.portal_none}}</option>'
        f"{options}</select>\n          </label>\n          {lists}"
    )


def list_html(lang: str) -> str:
    """Všechny portály pro stránku návodu (``/own-data``)."""
    return "<ul>" + "".join(
        f'<li><strong>{escape(p["country"])}</strong><ul>{_links_html(p["links"])}</ul></li>' for p in portals(lang)
    ) + "</ul>"
