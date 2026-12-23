"""Odkazy na související projekty z configs/related_projects.yaml (Petr 2026-12-22)."""

import re

import pytest
import yaml
from fastapi.testclient import TestClient

from app import related_projects

SITES = "podkladarna.kibos.link=cs:free:CZ,example.eu=en:paid:*"


@pytest.fixture()
def use_config(tmp_path, monkeypatch):
    def _use(text: str):
        path = tmp_path / "related.yaml"
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(related_projects, "CONFIG", path)
        related_projects._entries.cache_clear()

    yield _use
    related_projects._entries.cache_clear()


def test_enabled_entries_are_complete():
    """Zapnutý záznam bez adresy, názvu nebo textu by z webu tiše zmizel nebo vyšel napůl."""
    items = yaml.safe_load(related_projects.CONFIG.read_text(encoding="utf-8"))["projects"]
    assert len({p["id"] for p in items}) == len(items)
    for item in items:
        assert item["sites"] and set(item["sites"]) <= {"podkladarna", "omapic", "stavitel", "ohra", "omapper", "roznos"}, item["id"]
        if not item["enabled"]:
            continue
        assert all(url.startswith("https://") for url in item["url"].values()) and item["url"], item["id"]
        for field in ("hint", "role", "text"):
            assert item[field]["cs"] and item[field]["en"], (item["id"], field)


@pytest.mark.parametrize(
    "host, query, shown, hidden",
    [
        ("podkladarna.kibos.link", "", ["https://mapar.kibos.link/", '>Mapař<span class="product-beta"> beta</span></a>', '>Stavitel<span class="product-beta"> beta</span></a>', '>Roznos<span class="product-beta"> beta</span></a>', ">O-Hra</a>", "https://stavitel.kibos.link/", "https://ohra.kibos.link/", "https://roznos.kibos.link/", "https://omapic.ulvi.app/?lang=cs", "Další nástroje:"], []),
        ("example.eu", "", ["https://ocourse.ulvi.app/", "https://omapper.ulvi.app/", "https://ogame.ulvi.app/", "https://ohang.ulvi.app/", '>OHang<span class="product-beta"> beta</span><span class="product-hint"> Control placing</span></a>', '>OCourse<span class="product-beta"> beta</span></a>', ">OGame</a>", "More tools:"], ["omapic.ulvi.app/?lang", ">Stavitel", ">O-Hra", "stavitel.kibos.link", "mapar.kibos.link", "ohra.kibos.link", "roznos.kibos.link", "Podkladárna</a>"]),
        ("example.eu", "?lang=cs", ["https://stavitel.kibos.link/", "https://mapar.kibos.link/", "https://ohra.kibos.link/", "https://roznos.kibos.link/", "Další nástroje:"], ["omapic.ulvi.app/?lang", "Podkladárna</a>"]),
    ],
)
def test_links_per_domain(monkeypatch, tmp_path, host, query, shown, hidden):
    from app.main import app

    monkeypatch.setenv("SITES", SITES)
    monkeypatch.setenv("LANGS", "cs,en")
    html = TestClient(app).get("/" + query, headers={"host": host}).text
    for css in ("product-switch", "related-tools", "related-next", "footer-family"):
        assert f'class="{css}"' in html, css
    for text in shown:
        assert text in html, text
    # Adresa O-Hry s pomlčkou neexistuje.
    for text in [*hidden, "o-hra.kibos.link", "PODKLADARNA_RELATED", "{{"]:
        assert text not in html, text


def test_new_project_needs_only_config(use_config):
    use_config(
        """projects:
  - {id: a, enabled: true, sites: [podkladarna], name: "<Nový>", url: {cs: "https://a.example/?x=1&y=2"}, role: {cs: role}, text: {cs: věta}}
  - {id: b, enabled: true, sites: [podkladarna], name: Skript, url: {cs: "javascript:alert(1)"}}
  - {id: c, enabled: false, sites: [podkladarna], name: Vypnutý, url: {cs: "https://c.example/"}}
"""
    )
    html = related_projects.tools_html("en")
    assert '<a href="https://a.example/?x=1&amp;y=2" target="_blank" rel="noopener">&lt;Nový&gt;</a> – věta' in html
    assert "Skript" not in html and "Vypnutý" not in html
    assert related_projects.after_map_html("cs") == "" and related_projects.tools_html("cs", intl=True) == ""


@pytest.mark.parametrize("text", ["", "projects: [", "projects:", "- a"])
def test_broken_config_means_no_links(use_config, text):
    use_config(text)
    assert related_projects.projects("cs") == [] and related_projects.header_html("cs") == "" and related_projects.footer_html("cs") == ""


def test_family_css_loads_before_page_style():
    """Společné barvy jsou jen ve family.css: každá stránka ho musí načíst před style.css, jinak přijde o barvy."""
    from app import paid_flow
    from app.main import WEB_DIR, _versioned_css

    css = (WEB_DIR / "static" / "family.css").read_text(encoding="utf-8")
    own = (WEB_DIR / "static" / "style.css").read_text(encoding="utf-8")
    declared = set(re.findall(r"^\s*(--[\w-]+):", css + own, re.M))
    assert set(re.findall(r"var\((--[\w-]+)\)", css + own)) <= declared
    pages = [_versioned_css(p.read_text(encoding="utf-8")) for p in WEB_DIR.rglob("*.html")]
    for html in [*pages, paid_flow._page("cs", "t", "").body.decode()]:
        assert 0 < html.find("/static/family.css") < html.find("/static/style.css")
