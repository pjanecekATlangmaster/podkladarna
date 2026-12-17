"""Konečný ořez hotových objektů mapy přesně na obdélník výřezu.

Zdroje se ořezávají na výřez už při importu (``geom_clip``), jenže plochy se potom převádějí na křivky
(„Převést na křivky“ z Mapperu) a dál upravují. Táhla Bézierových křivek mají délku podle sousedního
úseku a hrana výřezu bývá stovky metrů, takže se křivka u okraje vyboulila ven z výřezu (sprint
Ottawa 2026-12-17: louka 401 až 130 m za okrajem, protože rozdělení velké louky na díly zahodilo
pomocné body u rohů z ``pin_clip_edges``). Bez fialového rámečku (od 4.47) je to vidět.

Proto se nad hotovými objekty (souřadnice v µm mapy, obdélník výřezu natočený o grivaci) udělá
poslední ořez:

* úsek křivky s oběma body na téže hraně výřezu je rovná čára po hraně (táhla by ji vyboulila ven
  nebo dovnitř a u okraje by zůstala bílá škvíra),
* úsek křivky, jehož táhlo nebo konec leží mimo výřez, se nahradí lomenou čarou (body po ~0,2 mm),
* plochy se ořežou Sutherland–Hodgmanem (obdélník je konvexní; uzavření vede po hraně výřezu),
  čáry Liangem–Barskym a rozpadnou se na části jednoho objektu.

Křivky celé uvnitř výřezu i objekty celé uvnitř zůstanou bit po bitu stejné. Body a texty se neořezávají
(značka na okraji je správně celá); tiráž jde do mapy zvlášť a ořezem neprochází.
"""

from __future__ import annotations

import math
import re

from app.pipeline.oom_import import OomObjectPart

_FLAG_CURVE = 1
_FLAG_CLOSE = 2
_FLAG_HOLE = 16
# Bod je na hraně výřezu, je-li od ní do tolika µm mapy (0,03 mm; souřadnice jsou celé µm).
EDGE_TOL_UM = 30.0
# Bod je ještě uvnitř, přesahuje-li nejvýš o tolik µm (zaokrouhlení průsečíků).
INSIDE_TOL_UM = 2.0
# Délka kroku lomené čáry z křivky (µm mapy) a meze počtu kroků na úsek.
FLATTEN_STEP_UM = 200.0
FLATTEN_MIN_STEPS = 4
FLATTEN_MAX_STEPS = 64

_OBJ_RE = re.compile(
    r'(<object type="1" symbol="-?\d+"[^>]*>\s*<coords count=")(\d+)(">)([^<]*)(</coords>)'
)


class _Frame:
    """Obdélník výřezu v µm mapy: počátek, jednotkové osy a rozměry (natočený o grivaci)."""

    def __init__(self, corners: list[tuple[float, float]]) -> None:
        (x0, y0), (x1, y1), _c2, (x3, y3) = corners[:4]
        self.ox, self.oy = float(x0), float(y0)
        self.w = math.hypot(x1 - x0, y1 - y0)
        self.h = math.hypot(x3 - x0, y3 - y0)
        if self.w <= 0 or self.h <= 0:
            raise ValueError("Prázdný obdélník výřezu")
        self.ux, self.uy = (x1 - x0) / self.w, (y1 - y0) / self.w
        self.vx, self.vy = (x3 - x0) / self.h, (y3 - y0) / self.h

    def local(self, x: float, y: float) -> tuple[float, float]:
        dx, dy = x - self.ox, y - self.oy
        return dx * self.ux + dy * self.uy, dx * self.vx + dy * self.vy

    def to_map(self, s: float, t: float) -> tuple[int, int]:
        return (
            int(round(self.ox + s * self.ux + t * self.vx)),
            int(round(self.oy + s * self.uy + t * self.vy)),
        )

    def outside(self, s: float, t: float) -> bool:
        e = INSIDE_TOL_UM
        return s < -e or t < -e or s > self.w + e or t > self.h + e

    def sides(self, s: float, t: float) -> int:
        e = EDGE_TOL_UM
        out = 0
        if abs(s) <= e:
            out |= 1
        if abs(s - self.w) <= e:
            out |= 2
        if abs(t) <= e:
            out |= 4
        if abs(t - self.h) <= e:
            out |= 8
        return out


# Vrchol: (s, t, původní (x, y) v µm nebo None, příznaky bez CurveStart).
# Hrana: (a, b, (c1, c2) nebo None) – c1, c2 jsou vrcholy táhel.


def _bezier(p0, p1, p2, p3, u: float) -> tuple[float, float]:
    v = 1.0 - u
    a, b, c, d = v * v * v, 3 * v * v * u, 3 * v * u * u, u * u * u
    return (
        a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
        a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
    )


def _flatten(a, c1, c2, b) -> list[tuple]:
    """Vnitřní body lomené čáry místo křivky a → b (bez krajních)."""
    span = math.dist(a[:2], c1[:2]) + math.dist(c1[:2], c2[:2]) + math.dist(c2[:2], b[:2])
    n = max(FLATTEN_MIN_STEPS, min(FLATTEN_MAX_STEPS, math.ceil(span / FLATTEN_STEP_UM)))
    return [(*_bezier(a, c1, c2, b, i / n), None, 0) for i in range(1, n)]


def _edges(part: list[tuple], frame: _Frame) -> tuple[list[tuple], bool]:
    """Hrany části (local souřadnice) po narovnání křivek po hraně a rozložení křivek přes okraj."""
    verts = [(*frame.local(x, y), (x, y), f) for x, y, f in part]
    edges: list[tuple] = []
    changed = False
    i = 0
    n = len(verts)
    while i < n - 1:
        a = verts[i]
        if a[3] & _FLAG_CURVE and i + 3 < n:
            c1, c2, b = verts[i + 1], verts[i + 2], verts[i + 3]
            i += 3
            a = (*a[:3], a[3] & ~_FLAG_CURVE)
            if frame.sides(a[0], a[1]) & frame.sides(b[0], b[1]):
                edges.append((a, b, None))
                changed = True
            elif any(frame.outside(c[0], c[1]) for c in (a, c1, c2, b)):
                pts = [a, *_flatten(a, c1, c2, b), b]
                edges.extend((p, q, None) for p, q in zip(pts, pts[1:]))
                changed = True
            else:
                edges.append((a, b, (c1, c2)))
        else:
            edges.append((a, verts[i + 1], None))
            i += 1
    return edges, changed


def _cross(a, b, side: int, frame: _Frame) -> tuple:
    """Průsečík úsečky a → b s hranou ``side`` (0 s=0, 1 s=w, 2 t=0, 3 t=h)."""
    k, val = (0, 0.0) if side == 0 else (0, frame.w) if side == 1 else (1, 0.0) if side == 2 else (1, frame.h)
    da = a[k] - val
    db = b[k] - val
    r = da / (da - db) if da != db else 0.0
    s = a[0] + (b[0] - a[0]) * r
    t = a[1] + (b[1] - a[1]) * r
    if k == 0:
        s = val
    else:
        t = val
    return (s, t, None, 0)


def _inside_side(p, side: int, frame: _Frame) -> bool:
    e = INSIDE_TOL_UM
    if side == 0:
        return p[0] >= -e
    if side == 1:
        return p[0] <= frame.w + e
    if side == 2:
        return p[1] >= -e
    return p[1] <= frame.h + e


def _clip_ring_edges(edges: list[tuple], frame: _Frame) -> list[tuple]:
    """Sutherland–Hodgman nad hranami; křivka je celá uvnitř (táhla uvnitř), proto se nikdy neřeže."""
    for side in range(4):
        if not edges:
            return []
        out: list[tuple] = []
        for a, b, ctrl in edges:
            ia, ib = _inside_side(a, side, frame), _inside_side(b, side, frame)
            if ia and ib:
                out.append((a, b, ctrl))
            elif ia:
                out.append((a, _cross(a, b, side, frame), None))
            elif ib:
                out.append((_cross(a, b, side, frame), b, None))
        # Mezi koncem jedné hrany a začátkem další (část mimo poloplochu) vede spojka po hraně výřezu.
        joined: list[tuple] = []
        for j, e in enumerate(out):
            joined.append(e)
            nxt = out[(j + 1) % len(out)]
            if e[1][:2] != nxt[0][:2]:
                joined.append((e[1], nxt[0], None))
        edges = joined
    return edges


def _clip_line_edges(edges: list[tuple], frame: _Frame) -> list[list[tuple]]:
    """Čára rozřezaná na souvislé kusy uvnitř výřezu (Liang–Barsky na úsečkách)."""
    from app.pipeline.geom_clip import _clip_segment

    bounds = (0.0, 0.0, frame.w, frame.h)
    pieces: list[list[tuple]] = []
    cur: list[tuple] = []
    for a, b, ctrl in edges:
        if ctrl is not None:
            seg = (a, b)
        else:
            cut = _clip_segment(a[:2], b[:2], bounds)
            if cut is None:
                seg = None
            else:
                p, q = cut
                seg = (
                    a if p == a[:2] else (p[0], p[1], None, 0),
                    b if q == b[:2] else (q[0], q[1], None, 0),
                )
        if seg is None:
            if cur:
                pieces.append(cur)
            cur = []
            continue
        if cur and cur[-1][1][:2] != seg[0][:2]:
            pieces.append(cur)
            cur = []
        cur.append((seg[0], seg[1], ctrl))
    if cur:
        pieces.append(cur)
    return pieces


def _emit(edges: list[tuple], frame: _Frame, *, close_flags: int) -> list[tuple[int, int, int]]:
    """Souřadnice OOM z hran; ``close_flags`` = příznaky posledního bodu (uzavření / konec části)."""

    def xy(v) -> tuple[int, int]:
        return v[2] if v[2] is not None else frame.to_map(v[0], v[1])

    out: list[tuple[int, int, int]] = []
    for a, _b, ctrl in edges:
        x, y = xy(a)
        out.append((x, y, (a[3] & ~(_FLAG_CLOSE | _FLAG_HOLE)) | (_FLAG_CURVE if ctrl else 0)))
        if ctrl:
            out.extend((*xy(c), 0) for c in ctrl)
    last = edges[-1][1]
    if close_flags & _FLAG_CLOSE:
        x, y, f = out[0]
        out.append((x, y, close_flags))
    else:
        x, y = xy(last)
        # Konec části nezačíná křivku (vrchol mohl být začátkem křivky, která leží mimo výřez).
        out.append((x, y, (last[3] & ~(_FLAG_CLOSE | _FLAG_HOLE | _FLAG_CURVE)) | close_flags))
    # Dva po sobě shodné body (zaokrouhlení průsečíků) – druhý pryč, křivky nechat: táhla ani konec
    # křivky se nemažou, i když leží v krajním bodě (degenerovaná křivka), jinak by CurveStart neměl 3 body.
    dedup = [out[0]]
    curve_left = 3 if out[0][2] & _FLAG_CURVE else 0
    for c in out[1:]:
        in_curve = curve_left > 0
        curve_left = curve_left - 1 if in_curve else 0
        if (
            not in_curve
            and c[:2] == dedup[-1][:2]
            and not (dedup[-1][2] & _FLAG_CURVE)
            and not (c[2] & (_FLAG_CLOSE | _FLAG_HOLE | _FLAG_CURVE))
        ):
            continue
        dedup.append(c)
        if not in_curve or curve_left == 0:
            if c[2] & _FLAG_CURVE:
                curve_left = 3
    return dedup


def _split_parts(co: list[tuple[int, int, int]]) -> list[list[tuple[int, int, int]]]:
    parts, cur = [], []
    for c in co:
        cur.append(c)
        if c[2] & (_FLAG_CLOSE | _FLAG_HOLE):
            parts.append(cur)
            cur = []
    if cur:
        parts.append(cur)
    return parts


def _ring_area(edges: list[tuple]) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b, _c in edges)) / 2.0


def clip_coords(co: list[tuple[int, int, int]], frame: _Frame) -> list[tuple[int, int, int]] | None:
    """Ořízne souřadnice jednoho objektu; ``None`` = beze změny, ``[]`` = objekt celý mimo výřez."""
    out: list[tuple[int, int, int]] = []
    any_change = False
    for pi, part in enumerate(_split_parts(co)):
        if len(part) < 2:
            out.extend(part)
            continue
        end_flags = part[-1][2]
        closed = bool(end_flags & _FLAG_CLOSE)
        edges, changed = _edges(part, frame)
        verts = [e[0] for e in edges] + [edges[-1][1]] if edges else []
        if not any(frame.outside(v[0], v[1]) for v in verts):
            if not changed:
                out.extend(part)
                continue
            any_change = True
            out.extend(_emit(edges, frame, close_flags=end_flags & (_FLAG_CLOSE | _FLAG_HOLE)))
            continue
        any_change = True
        if closed:
            clipped = _clip_ring_edges(edges, frame)
            if len(clipped) < 3 or _ring_area(clipped) <= 1.0:
                if pi == 0:
                    return []  # obrys plochy mimo výřez → díry nemají smysl
                continue
            out.extend(_emit(clipped, frame, close_flags=end_flags & (_FLAG_CLOSE | _FLAG_HOLE)))
        else:
            for piece in _clip_line_edges(edges, frame):
                out.extend(_emit(piece, frame, close_flags=_FLAG_HOLE))
    if not any_change:
        return None
    if out and not (out[-1][2] & _FLAG_CLOSE):
        # Otevřená čára: poslední bod objektu nekončí částí (HolePoint jen mezi částmi).
        x, y, f = out[-1]
        out[-1] = (x, y, f & ~_FLAG_HOLE)
    return out


def _parse_coords(body: str) -> list[tuple[int, int, int]]:
    out = []
    for p in body.strip().strip(";").split(";"):
        a = p.split()
        if len(a) >= 2:
            out.append((int(a[0]), int(a[1]), int(a[2]) if len(a) > 2 else 0))
    return out


def clip_object_parts_to_aoi(
    parts: list[OomObjectPart],
    corners: list[tuple[float, float]],
    *,
    stats: dict | None = None,
) -> list[OomObjectPart]:
    """Ořízne plochy a čáry (``type="1"``) hotových částí mapy na obdélník ``corners`` (µm mapy, 4 rohy
    v pořadí obvodu, první dva = hrana „x“ výřezu). Objekt celý mimo výřez se vynechá."""
    frame = _Frame(corners)
    changed = dropped = 0
    result: list[OomObjectPart] = []
    for part in parts:
        pieces: list[str] = []
        last = 0
        count = part.count
        for m in _OBJ_RE.finditer(part.objects_xml):
            co = _parse_coords(m.group(4))
            if len(co) < 2:
                continue
            new_co = clip_coords(co, frame)
            if new_co is None:
                continue
            if not new_co or len(new_co) < 2:
                # Celý objekt pryč: od začátku <object> po jeho </object>.
                start = m.start()
                end = part.objects_xml.find("</object>", m.end())
                if end < 0:
                    continue
                end += len("</object>")
                pieces.append(part.objects_xml[last:start])
                last = end
                dropped += 1
                count -= 1
                continue
            changed += 1
            body = ";".join(f"{x} {y} {f}" if f else f"{x} {y}" for x, y, f in new_co) + ";"
            pieces.append(part.objects_xml[last : m.start()])
            pieces.append(m.group(1) + str(len(new_co)) + m.group(3) + body + m.group(5))
            last = m.end()
        if not pieces:
            result.append(part)
            continue
        pieces.append(part.objects_xml[last:])
        result.append(OomObjectPart(name=part.name, objects_xml="".join(pieces), count=max(0, count)))
    if stats is not None:
        stats["changed"] = changed
        stats["dropped"] = dropped
    return result
