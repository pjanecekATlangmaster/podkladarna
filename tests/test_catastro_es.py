"""Španělsko: budovy Catastro INSPIRE jako obdoba DTM (čtení GML, dlaždice dotazu, stav budovy, zapojení země)."""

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


@pytest.mark.parametrize("code, key", [("ES-AN", "es_catastro"), ("ES-CT", "es_catastro"), ("ES-VC", "es_catastro"),
                                       ("ES-CL", "es_catastro"), ("ES-NC", "none"), ("ES-PV", "none"), ("CZ", "cz_dtm")])
def test_countries_technical_map(code, key):
    from app import countries
    from app.pipeline import technical_maps

    assert countries.load_countries()[code].technical_map == key
    if key == "es_catastro":
        assert technical_maps.foreign(key).prepare_fn() is catastro_es.prepare
