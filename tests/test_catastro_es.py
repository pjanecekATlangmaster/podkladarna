"""Španělsko: budovy Catastro INSPIRE jako obdoba DTM (čtení GML, dlaždice dotazu, stav budovy, zapojení země)."""

import io
import urllib.error
import urllib.parse

import pytest

from app.pipeline import catastro_es


def _building(gid, ring, condition="functional", hole=None):
    pos = " ".join(f"{x} {y}" for x, y in ring)
    interior = ""
    if hole:
        hpos = " ".join(f"{x} {y}" for x, y in hole)
        interior = f"<gml:interior><gml:LinearRing><gml:posList srsDimension=\"2\">{hpos}</gml:posList></gml:LinearRing></gml:interior>"
    cond = f"<bu-core2d:conditionOfConstruction>{condition}</bu-core2d:conditionOfConstruction>" if condition is not None else ""
    return f"""<gml:featureMember><bu-ext2d:Building gml:id="ES.SDGC.BU.{gid}">
{cond}
<bu-ext2d:geometry><bu-core2d:BuildingGeometry><bu-core2d:geometry>
<gml:Surface gml:id="Surface_ES.SDGC.BU.{gid}" srsName="urn:ogc:def:crs:EPSG::25830"><gml:patches><gml:PolygonPatch>
<gml:exterior><gml:LinearRing><gml:posList srsDimension="2" count="5">{pos}</gml:posList></gml:LinearRing></gml:exterior>{interior}
</gml:PolygonPatch></gml:patches></gml:Surface>
</bu-core2d:geometry><bu-core2d:referenceGeometry>true</bu-core2d:referenceGeometry></bu-core2d:BuildingGeometry></bu-ext2d:geometry>
<bu-ext2d:currentUse>1_residential</bu-ext2d:currentUse>
</bu-ext2d:Building></gml:featureMember>"""


def _collection(*members):
    return f"""<?xml version="1.0" encoding="ISO-8859-1"?>
<!--Edificios de la D.G. del Catastro.-->
<gml:FeatureCollection gml:id="ES.SDGC.BU" xmlns:gml="http://www.opengis.net/gml/3.2"
 xmlns:bu-core2d="http://inspire.jrc.ec.europa.eu/schemas/bu-core2d/2.0"
 xmlns:bu-ext2d="http://inspire.jrc.ec.europa.eu/schemas/bu-ext2d/2.0">{"".join(members)}</gml:FeatureCollection>""".encode("latin-1")


SQ = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 0)]
HOLE = [(3, 3), (6, 3), (6, 6), (3, 6), (3, 3)]


def test_parse_buildings_rings_and_condition():
    raw = _collection(_building("1", SQ, hole=HOLE), _building("2", SQ, condition="ruin"), _building("3", SQ, condition=None))
    feats = catastro_es.parse_buildings(raw)
    assert [f["properties"]["condition"] for f in feats] == ["functional", "ruin", ""]
    rings = feats[0]["geometry"]["coordinates"][0]
    assert len(rings) == 2 and rings[0][0] == [0.0, 0.0] and rings[1][1] == [6.0, 3.0]


@pytest.mark.parametrize("condition, kept", [("functional", True), ("", True), ("ruin", False), ("declined", False), ("projected", False)])
def test_classify_keeps_buildings_in_service(condition, kept):
    feats = catastro_es.parse_buildings(_collection(_building("1", SQ, condition=condition)))
    assert bool(catastro_es.classify(feats)["buildings"]) == kept


def test_parse_exception_report():
    raw = (b'<ExceptionReport xmlns="http://www.opengis.net/ows/1.1" version="2.0.0"><Exception exceptionCode="OperationProcessingFailed">'
           b'<ExceptionText><![CDATA[Area of extension out of limits]]></ExceptionText></Exception></ExceptionReport>')
    with pytest.raises(RuntimeError, match="out of limits"):
        catastro_es.parse_buildings(raw)


def test_fetch_tiles_and_dedups_shared_buildings():
    calls = []

    def fake(url):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        calls.append(q)
        assert q["TYPENAMES"] == ["bu:Building"] and q["SRSNAME"] == ["EPSG::25830"]
        x0 = float(q["BBOX"][0].split(",")[0])
        # budova „S“ přes hranici dlaždic přijde ze dvou dotazů, vlastní budova dlaždice jen z jednoho
        return _collection(_building("S", SQ), _building(f"T{x0}", [(x0 + a, b) for a, b in SQ]))

    feats, nbytes = catastro_es.fetch_buildings((216000.0, 4141600.0, 217200.0, 4142100.0), fetch=fake)
    assert len(calls) == 2  # 1 200 × 500 m → 2 sloupce × 1 řada dlaždic do 600 m
    assert len(feats) == 2 + 1 and nbytes > 0


def test_failed_tile_skipped_all_failed_raises():
    def flaky(url):
        x0 = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["BBOX"][0].split(",")[0]
        if x0 == "216000":
            raise OSError("HTTP 500")
        return _collection(_building(x0, SQ))

    logs = []
    feats, _n = catastro_es.fetch_buildings((216000.0, 4141600.0, 217200.0, 4142100.0), fetch=flaky, log=logs.append)
    assert len(feats) == 1 and "1 z 2 dlaždic" in logs[0]
    with pytest.raises(RuntimeError, match="žádná dlaždice"):
        catastro_es.fetch_buildings((0.0, 0.0, 1200.0, 500.0), fetch=lambda _u: (_ for _ in ()).throw(OSError("down")))


def test_tiles_cover_bounds():
    boxes = catastro_es.tiles((0.0, 0.0, 1300.0, 500.0))
    assert len(boxes) == 3 and boxes[0][2] == pytest.approx(1300 / 3) and boxes[-1][2] == 1300.0
    assert all(b[2] - b[0] <= catastro_es.TILE_M and b[3] - b[1] <= catastro_es.TILE_M for b in boxes)


@pytest.mark.parametrize("side_m, fetched", [(2100.0, True), (2400.0, True), (2500.0, False)])  # limit 6 km² z plochy
def test_area_limit(side_m, fetched):
    logs, calls = [], []

    def fake(url):
        calls.append(url)
        return _collection()

    catastro_es.fetch_buildings((0.0, 0.0, side_m, side_m), fetch=fake, log=logs.append)
    assert bool(calls) == fetched and (fetched or "budovy jen z OSM" in logs[0])


# --- Baskicko: forální katastry ---


def _foral_building(gid, ring, *, tag="bu-core2d:Building", cond_text="", href=None, title=None):
    pos = " ".join(f"{x} {y}" for x, y in ring)
    attrs = (f' xlink:href="{href}"' if href else "") + (f' xlink:title="{title}"' if title else "")
    return (f'<wfs:member><{tag} gml:id="{gid}"><bu-core2d:conditionOfConstruction{attrs}>{cond_text}'
            f'</bu-core2d:conditionOfConstruction><gml:Polygon gml:id="p{gid}"><gml:exterior><gml:LinearRing>'
            f'<gml:posList>{pos}</gml:posList></gml:LinearRing></gml:exterior></gml:Polygon></{tag}></wfs:member>')


def _foral_collection(*members, returned=None):
    n = len(members) if returned is None else returned
    return (f'<?xml version="1.0" encoding="UTF-8"?><wfs:FeatureCollection numberReturned="{n}" '
            'xmlns:wfs="http://www.opengis.net/wfs/2.0" xmlns:gml="http://www.opengis.net/gml/3.2" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:INSPIRE_BU="INSPIRE_BU" '
            'xmlns:bu-core2d="http://inspire.ec.europa.eu/schemas/bu-core2d/4.0">'
            f'{"".join(members)}</wfs:FeatureCollection>').encode()


CODELIST = "http://inspire.ec.europa.eu/codelist/ConditionOfConstructionValue/"


@pytest.mark.parametrize("kwargs, kept", [
    ({"href": CODELIST + "functional"}, True),       # Gipuzkoa
    ({"href": CODELIST + "ruin"}, False),
    ({"title": "functional"}, True),                  # Bizkaia
    ({"title": "declined"}, False),
    ({"tag": "INSPIRE_BU:BU.Building", "cond_text": "functional"}, True),  # Araba
    ({"tag": "INSPIRE_BU:BU.Building", "cond_text": "ruin"}, False),
])
def test_foral_condition_and_tags(kwargs, kept):
    feats = catastro_es.parse_buildings(_foral_collection(_foral_building("a", SQ, **kwargs)))
    assert len(feats) == 1 and bool(catastro_es.classify(feats)["buildings"]) == kept


@pytest.mark.parametrize("bbox, names", [
    ((-2.94, 43.25, -2.92, 43.27), ["Bizkaia"]),          # Bilbao
    ((-1.99, 43.31, -1.97, 43.33), ["Gipuzkoa"]),         # Donostia
    ((-2.69, 42.84, -2.66, 42.86), ["Araba"]),            # Vitoria-Gasteiz
    ((-5.99, 37.38, -5.97, 37.40), []),                   # Sevilla
])
def test_foral_services_by_bbox(bbox, names):
    assert [svc[0] for svc in catastro_es.foral_services(bbox)] == names


def test_fetch_foral_pages_and_dedups():
    svc = catastro_es.FORAL_WFS[0]  # Bizkaia: stránky po 1000
    calls = []

    def fake(url):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        calls.append(q)
        assert q["typeNames"] == [svc[2]] and q["count"] == ["1000"]
        start = int(q["startIndex"][0])
        if start == 0:  # plná stránka → další dotaz
            return _foral_collection(_foral_building("S", SQ, title="functional"), returned=1000)
        return _foral_collection(_foral_building(f"T{start}", SQ, title="functional"))

    feats, nbytes = catastro_es.fetch_foral((0.0, 0.0, 900.0, 900.0), [svc], fetch=fake)
    assert [q["startIndex"] for q in calls] == [["0"], ["1000"]]
    assert [f["properties"]["id"] for f in feats] == ["S", "T1000"] and nbytes > 0
    # služba, která startIndex ignoruje (vždy plná stránka), job nezacyklí
    full = _foral_collection(_foral_building("S", SQ, title="functional"), returned=1000)
    with pytest.raises(RuntimeError, match="žádná dlaždice"):
        catastro_es.fetch_foral((0.0, 0.0, 900.0, 900.0), [svc], fetch=lambda _u: full)


def test_fetch_foral_area_limit_and_failures():
    svc = catastro_es.FORAL_WFS[1]  # Gipuzkoa: bez stránkování
    logs = []
    assert catastro_es.fetch_foral((0.0, 0.0, 7000.0, 7000.0), [svc], fetch=lambda u: b"", log=logs.append) == ([], 0)
    assert "budovy jen z OSM" in logs[0]
    with pytest.raises(RuntimeError, match="žádná dlaždice"):
        catastro_es.fetch_foral((0.0, 0.0, 1500.0, 900.0), [svc], fetch=lambda _u: (_ for _ in ()).throw(OSError("down")))


@pytest.mark.parametrize("code, key", [("ES-AN", "es_catastro"), ("ES-CT", "es_catastro"), ("ES-VC", "es_catastro"),
                                       ("ES-CL", "es_catastro"), ("ES-NC", "none"), ("ES-PV", "es_catastro"), ("CZ", "cz_dtm")])
def test_countries_technical_map(code, key):
    from app import countries
    from app.pipeline import technical_maps

    assert countries.load_countries()[code].technical_map == key
    if key == "es_catastro":
        assert technical_maps.foreign(key).prepare_fn() is catastro_es.prepare


# --- ATOM po obcích ---

def _feed(*entries):
    body = "".join(
        f"""<entry><title> {title}</title><link rel="enclosure" href="{url}" type="application/atom+xml"/><id>{url}</id>
<updated>2026-08-21T00:00:00Z</updated><georss:polygon>{s} {w} {s} {e} {n} {e} {n} {w} {s} {w}</georss:polygon></entry>"""
        for title, url, (w, s, e, n) in entries
    )
    return f"""<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:georss="http://www.georss.org/georss">{body}</feed>""".encode()


MAIN = "https://www.catastro.hacienda.gob.es/INSPIRE/buildings/ES.SDGC.BU.atom.xml"
P41 = "http://www.catastro.hacienda.gob.es/INSPIRE/buildings/41/ES.SDGC.bu.atom_41.xml"
SANLUCAR = "https://www.catastro.hacienda.gob.es/INSPIRE/Buildings/41/41087-SANLUCAR LA MAYOR/A.ES.SDGC.BU.41087.zip"
OLIVARES = "https://www.catastro.hacienda.gob.es/INSPIRE/Buildings/41/41068-OLIVARES/A.ES.SDGC.BU.41068.zip"
BBOX = (-6.2069, 37.3787, -6.1949, 37.3903)  # výřez jobu ad988575f4bf


def _feeds(url):
    if url == MAIN:
        return _feed(("Territorial office 41 Sevilla", P41, (-6.6, 36.8, -4.6, 38.2)),
                     ("Territorial office 02 Albacete", "https://x/02.xml", (-2.9, 38.0, -0.9, 39.4)))
    if url.replace("http://", "https://") == P41.replace("http://", "https://"):
        return _feed(("41087-SANLUCAR LA MAYOR buildings", SANLUCAR, (-6.30, 37.33, -6.17, 37.43)),
                     ("41068-OLIVARES buildings", OLIVARES, (-6.20, 37.39, -6.13, 37.46)),
                     ("41091-SEVILLA buildings", "https://x/A.ES.SDGC.BU.41900.zip", (-6.05, 37.30, -5.80, 37.45)))
    raise AssertionError(url)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    from app import settings

    monkeypatch.setattr(settings, "DOWNLOADS_DIR", str(tmp_path))
    return tmp_path


def test_municipalities_from_feeds(cache):
    munis = catastro_es.municipalities(BBOX, fetch=_feeds)
    assert [m["url"] for m in munis] == [SANLUCAR, OLIVARES]  # Sevilla a Albacete výřez neprotínají
    calls = []
    catastro_es.municipalities(BBOX, fetch=lambda u: calls.append(u) or _feeds(u))
    assert calls == []  # feedy z cache


def _zip_bytes(buildings_xml: bytes) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("A.ES.SDGC.BU.41087.building.gml", buildings_xml)
        zf.writestr("A.ES.SDGC.BU.41087.buildingpart.gml", b"<x/>")
    return buf.getvalue()


def _env_building(gid, x, y, condition="functional", epsg=25829):
    ring = [(x, y), (x + 10, y), (x + 10, y + 10), (x, y + 10), (x, y)]
    member = _building(gid, ring, condition=condition)
    env = (f'<gml:boundedBy><gml:Envelope srsName="urn:ogc:def:crs:EPSG::{epsg}"><gml:lowerCorner>{x} {y}</gml:lowerCorner>'
           f"<gml:upperCorner>{x + 10} {y + 10}</gml:upperCorner></gml:Envelope></gml:boundedBy>")
    return member.replace(f'gml:id="ES.SDGC.BU.{gid}">', f'gml:id="ES.SDGC.BU.{gid}">{env}', 1)


def _fake_download(payloads, calls):
    def download(url, dest):
        calls.append(url)
        data = payloads[url]
        dest.write_bytes(data)
        return len(data)

    return download


def test_ensure_zip_cache_and_new_export(cache):
    data = _zip_bytes(_collection(_env_building("1", 747500, 4141000)))
    calls, heads = [], []
    remote = {"etag": '"a"', "last_modified": "Fri, 21 Aug 2026", "size": len(data)}
    head = lambda u: heads.append(u) or dict(remote)  # noqa: E731
    dl = _fake_download({SANLUCAR: data}, calls)
    path, n = catastro_es.ensure_zip(SANLUCAR, head=head, download=dl, now=1000.0)
    assert path.read_bytes() == data and n == len(data) and path.parent.name == "41087"
    assert catastro_es.ensure_zip(SANLUCAR, head=head, download=dl, now=2000.0)[1] == 0 and len(calls) == 1  # do 30 dní bez dotazu
    later = 1000.0 + 31 * 86400
    assert catastro_es.ensure_zip(SANLUCAR, head=head, download=dl, now=later)[1] == 0 and len(calls) == 1  # stejný ETag
    remote["etag"] = '"b"'
    assert catastro_es.ensure_zip(SANLUCAR, head=head, download=dl, now=later + 31 * 86400)[1] == len(data) and len(calls) == 2


def test_ensure_zip_rejects_html_page(cache):
    dl = _fake_download({SANLUCAR: b"<!DOCTYPE html><html>Sede</html>"}, [])
    with pytest.raises(RuntimeError, match="není ZIP"):
        catastro_es.ensure_zip(SANLUCAR, head=lambda u: {}, download=dl)
    assert not (cache / "es_catastro" / "41087" / "buildings.zip").exists()


def test_read_zip_filters_by_envelope_and_zone(tmp_path):
    zp = tmp_path / "b.zip"
    zp.write_bytes(_zip_bytes(_collection(_env_building("in", 747500, 4141000), _env_building("out", 760000, 4141000))))
    seen = []
    feats, epsg = catastro_es.read_zip_buildings(zp, lambda e: seen.append(e) or (747000, 4140000, 748500, 4142000))
    assert epsg == 25829 and seen == [25829] and [f["properties"]["id"] for f in feats] == ["ES.SDGC.BU.in"]


def test_fetch_atom_dedups_and_reprojects(cache):
    from pyproj import Transformer

    from app.pipeline.crs_5514 import CRS_LABEL
    from app.pipeline.fetch_openzu import crop_bounds_5514

    # bod uprostřed výřezu v zóně 25829
    x, y = Transformer.from_crs("EPSG:4326", "EPSG:25829", always_xy=True).transform(-6.2009, 37.3845)
    shared = _env_building("shared", x, y)
    payloads = {
        SANLUCAR: _zip_bytes(_collection(shared, _env_building("s1", x + 50, y), _env_building("ruin", x + 80, y, condition="ruin"),
                                         _env_building("corner", 746700, 4140100))),  # roh obálky v UTM, mimo výřez v 5514
        OLIVARES: _zip_bytes(_collection(shared, _env_building("o1", x - 50, y))),
    }
    bounds = crop_bounds_5514(*BBOX, buffer_m=0)
    feats, nbytes, n = catastro_es.fetch_buildings_atom(BBOX, bounds, fetch=_feeds, head=lambda u: {},
                                                       download=_fake_download(payloads, []))
    assert n == 2 and nbytes > 0 and len(feats) == 4  # sdílená budova jednou
    assert len(catastro_es.classify(feats)["buildings"]) == 3  # ruina ne
    for f in feats:  # v EPSG:5514 a jen budovy protínající výřez
        bx, by = f["geometry"]["coordinates"][0][0][0]
        assert bounds[0] - 100 <= bx <= bounds[2] + 100 and bounds[1] - 100 <= by <= bounds[3] + 100
    assert CRS_LABEL


def _boom(*_a, **_k):
    raise OSError("ATOM down")


def test_prepare_falls_back_to_wfs(cache, tmp_path, monkeypatch):
    monkeypatch.setattr(catastro_es, "_reachable", lambda url: False)
    monkeypatch.setattr(catastro_es, "_wfs_ready", lambda: True)
    monkeypatch.setattr(catastro_es, "fetch_buildings_atom", _boom)
    building = {"type": "Feature", "properties": {"condition": "functional"},
                "geometry": {"type": "MultiPolygon", "coordinates": [[[[216900, 4142200], [216920, 4142200], [216920, 4142220], [216900, 4142200]]]]}}
    monkeypatch.setattr(catastro_es, "fetch_buildings", lambda box, log=None: ([building], 10))
    logs = []
    assert catastro_es.prepare(tmp_path / "job", BBOX, log=logs.append) is not None
    assert any("zkouším WFS" in line for line in logs) and any("Catastro (WFS): 1 budov" in line for line in logs)


@pytest.mark.parametrize("wfs_up", [False, True])  # True = server odpovídá, ale výřez je pro WFS moc velký
def test_outage_uses_overture(cache, tmp_path, monkeypatch, wfs_up):
    from app.pipeline import country_profile, overture_buildings

    monkeypatch.setattr(catastro_es, "_reachable", lambda url: False)
    monkeypatch.setattr(catastro_es, "_wfs_ready", lambda: wfs_up)
    monkeypatch.setattr(catastro_es, "_get", lambda url: pytest.fail("při výpadku se nestahuje"))
    monkeypatch.setattr(catastro_es, "fetch_buildings", lambda box, log=None: ([], 0))
    monkeypatch.setattr(overture_buildings, "prepare", lambda work, bbox, log=None: work / "candidates")
    logs = []
    assert catastro_es.prepare(tmp_path / "job", BBOX, log=logs.append) == tmp_path / "job" / "candidates"
    assert any(line.startswith("Catastro nedostupné (") for line in logs)
    options = {"country": "ES-AN", "bbox_wgs84": list(BBOX)}
    backup = {**options, country_profile.OVERTURE_BACKUP_OPTION: True}
    assert [any("Overture" in ln for ln in country_profile.attribution_lines(o)) for o in (options, backup)] == [False, True]


def test_outage_uses_cached_zips(cache, monkeypatch):
    """Server neodpovídá, ale feedy i ZIPy obcí jsou v cache: budovy z Catastra bez stahování."""
    offline = {"fetch": catastro_es._offline, "head": catastro_es._offline, "download": catastro_es._offline}
    monkeypatch.setattr(catastro_es, "_reachable", lambda url: False)
    seen = {}
    monkeypatch.setattr(catastro_es, "fetch_buildings_atom", lambda *a, log=None, **kw: seen.update(kw) or ([], 0, 1))
    catastro_es._fetch_dg(*BBOX, (0, 0, 1, 1))
    assert seen == offline
    old = catastro_es.time.time() - 60 * 86400
    catastro_es._cached_feed(MAIN, fetch=_feeds, now=old)
    assert b"<feed" in catastro_es._cached_feed(MAIN, fetch=catastro_es._offline, now=old + 90 * 86400)


@pytest.mark.parametrize("error, up", [(None, True), (urllib.error.HTTPError("u", 503, "x", {}, None), True),
                                       (urllib.error.URLError("timed out"), False)])
def test_reachable(monkeypatch, error, up):
    def urlopen(req, timeout):
        assert timeout == catastro_es.REACH_TIMEOUT_S
        if error:
            raise error
        return io.BytesIO()

    monkeypatch.setattr(catastro_es.urllib.request, "urlopen", urlopen)
    assert catastro_es._reachable(MAIN) is up


@pytest.mark.parametrize("page, ready", [(b"<wfs:WFS_Capabilities/>", True), (b"<html>No se puede procesar su petici\xf3n</html>", False)])
def test_wfs_ready_rejects_error_page(monkeypatch, page, ready):
    monkeypatch.setattr(catastro_es.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(page))
    assert catastro_es._wfs_ready() is ready


def test_wfs_gives_up_when_nothing_works():
    calls = []

    def dead(url):
        calls.append(url)
        raise OSError("timed out")

    with pytest.raises(RuntimeError):
        catastro_es.fetch_buildings((0, 0, 2000, 2000), workers=1, fetch=dead)
    assert len(calls) == catastro_es.MAX_FAILED_FIRST
