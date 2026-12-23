"""Odkazy na související projekty (Stavitel, Omapic, později další; Petr 2026-12-22).

Seznam je v ``configs/related_projects.yaml`` a platí pro celou rodinu projektů (ostatní weby si ho kopírují): další projekt se přidá záznamem, bez zásahu do kódu. Jen obyčejné
odkazy, žádný cizí skript, obrázek ani měření. Neúplný záznam (bez https adresy nebo názvu) se přeskočí a chybějící
nebo vadný soubor znamená stránku bez odkazů, ne chybu.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any

import yaml

from app import i18n

logger = logging.getLogger(__name__)

CONFIG = Path(__file__).resolve().parent.parent / "configs" / "related_projects.yaml"
_TEXT_FIELDS = ("name", "hint", "url", "role", "text", "after_map")


@lru_cache(maxsize=1)
def _entries() -> tuple[dict, ...]:
    try:
        data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        logger.exception("Související projekty: %s nejde načíst", CONFIG.name)
        return ()
    items = data.get("projects") if isinstance(data, dict) else None
    return tuple(item for item in items or () if isinstance(item, dict))


def _text(value: Any, lang: str) -> str:
    """Text v jazyce stránky (jinak anglicky, pak česky); prostý řetězec platí pro všechny jazyky."""
    if isinstance(value, dict):
        value = value.get(lang) or value.get(i18n.BASE_LANG) or value.get(i18n.SOURCE_LANG)
    return str(value or "").strip()


def projects(lang: str, *, intl: bool = False) -> list[dict[str, str]]:
    """Zapnuté projekty, na které odkazuje česká Podkladárna nebo (``intl``) Omapic, v jazyce stránky."""
    site = "omapic" if intl else "podkladarna"
    out = []
    for item in _entries():
        if item.get("enabled") is not True or site not in (item.get("sites") or ()):
            continue
        project = {field: _text(item.get(field), lang) for field in _TEXT_FIELDS}
        project["beta"] = item.get("beta") is True
        if project["name"] and project["url"].startswith("https://"):
            out.append(project)
    return out


def _link(project: dict[str, str], hint: bool = False) -> str:
    beta = '<span class="product-beta"> beta</span>' if project["beta"] else ""
    tip = f'<span class="product-hint"> {escape(project["hint"])}</span>' if hint and project["hint"] else ""
    return f'<a href="{escape(project["url"])}" target="_blank" rel="noopener">{escape(project["name"])}{beta}{tip}</a>'


def header_html(lang: str, *, intl: bool = False) -> str:
    """Pruh v hlavičce pod názvem webu, stejný na všech webech rodiny (``family.css``); vysvětlivka po najetí myší nebo z klávesnice."""
    links = " · ".join(_link(p, hint=True) for p in projects(lang, intl=intl))
    if not links:
        return ""
    return (
        '<nav class="product-switch" aria-label="{{t:web.related.nav}}">'
        f"<span>{{{{t:web.footer.family}}}}</span> <span>{links}</span></nav>"
    )


def tools_html(lang: str, *, intl: bool = False) -> str:
    """Řádek „Další nástroje“ v úvodní kartě: název s odkazem a jedna věta."""
    items = "".join(
        f"<li>{_link(p)}{' – ' + escape(p['text']) if p['text'] else ''}</li>" for p in projects(lang, intl=intl)
    )
    if not items:
        return ""
    return f'<div class="related-tools"><strong>{{{{t:web.related.title}}}}</strong><ul>{items}</ul></div>'


def after_map_html(lang: str, *, intl: bool = False) -> str:
    """Věty u hotové mapy (jen projekty s ``after_map``)."""
    return "".join(
        f'<p class="related-next">{escape(p["after_map"])} {_link(p)}.</p>'
        for p in projects(lang, intl=intl)
        if p["after_map"]
    )


def footer_html(lang: str, *, intl: bool = False) -> str:
    """Řádek „Z jedné rodiny“ v patičce: tato služba a související projekty."""
    links = "".join(
        f" · {_link(p)}{' (' + escape(p['role']) + ')' if p['role'] else ''}" for p in projects(lang, intl=intl)
    )
    if not links:
        return ""
    own = "<strong>{{t:web.brand}}</strong> {{t:web.footer.family_map}}"
    return f'<p class="footer-family">{{{{t:web.footer.family}}}} {own}{links}</p>'
