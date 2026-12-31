"""
A bundle's outline drawn as a polygon with arcs (Phase 2b): vertices in the page's native pixels, joined in order and back to
the first by segments, each a straight line or an arc over its chord. An arc's bulge is its height above the chord, in page pixels too: positive away
from the polygon, negative into it. Its area is the vertices' shoelace area plus each arc's segment by the OE sheet's
coefficient table (api/services/corner_quadrant.py), at the page's scale.
"""

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from api.services.corner_quadrant import COEF_TABLE, hc_ratio
from api.services.flag_area import polygon_area
from api.services.property_line import Point, edges_cross, signed_area, strip_points

POLYGON_WITH_ARCS = "polygon_with_arcs"
COMPONENT_RECTANGLES = "component_rectangles"
MIN_VERTICES, MAX_VERTICES = 3, 50
# A side shorter than this (feet) is a slip of the pointer, not a side
MIN_SIDE_FT = Decimal("0.01")
# Vertices and bulges are kept to this many places of a page pixel
_PLACES = Decimal("0.0001")
_CENT = Decimal("0.01")
# How many straight steps an arc is taken as when its crossings are looked for (lib/polygonOutline.js draws it so too)
ARC_STEPS = 16


class OutlineError(ValueError):
    """An outline that isn't a simple closed shape with some area."""


def _kept(value: float) -> Decimal:
    """
    A coordinate or bulge as it is kept: to 4 places of a page pixel.
    Takes the number.
    Returns it as an exact decimal; raises OutlineError for one that isn't finite.
    """
    if not math.isfinite(value):
        raise OutlineError("An outline's points must be numbers")
    return Decimal(str(value)).quantize(_PLACES, rounding=ROUND_HALF_UP)


def _arc_points(a: Point, b: Point, bulge: float, outward: float) -> list[Point]:
    """
    An arc as short straight steps, both ends included.
    Takes its ends, its bulge and which side of a to b is out of the polygon (1 or -1, times the left normal).
    Returns the points.
    """
    chord = math.dist(a, b)
    ux, uy = (b[0] - a[0]) / chord, (b[1] - a[1]) / chord
    side = outward if bulge > 0 else -outward
    nx, ny = -uy * side, ux * side
    height = abs(bulge)
    radius = (chord * chord / 4 + height * height) / (2 * height)
    half = math.atan2(chord / 2, radius - height)
    cx, cy = (a[0] + b[0]) / 2 - nx * (radius - height), (a[1] + b[1]) / 2 - ny * (radius - height)
    inner = []
    for step in range(1, ARC_STEPS):
        angle = -half + 2 * half * step / ARC_STEPS
        inner.append((cx + radius * (nx * math.cos(angle) + ux * math.sin(angle)),
                      cy + radius * (ny * math.cos(angle) + uy * math.sin(angle))))
    return [a, *inner, b]


def outline_paths(dimensions: dict[str, Any]) -> list[list[Point]]:
    """
    An outline's sides as they run on the page: a line its two ends, an arc its steps.
    Takes the outline {vertices, segments} (checked).
    Returns a list of points per side, in order.
    """
    points = strip_points(dimensions["vertices"])
    # With a positive shoelace area the inside is on the left of each side, so out is the other way
    outward = -1.0 if signed_area(points) > 0 else 1.0
    return [_arc_points(a, b, float(segment["bulge"]), outward) if segment["kind"] == "arc" else [a, b]
            for a, b, segment in zip(points, points[1:] + points[:1], dimensions["segments"])]


def _box(path: list[Point]) -> tuple[float, float, float, float]:
    """
    The box round some points.
    Takes the points.
    Returns (left, top, right, bottom).
    """
    xs, ys = [x for x, _ in path], [y for _, y in path]
    return min(xs), min(ys), max(xs), max(ys)


def _doubles_back(corner: Point, p: Point, q: Point) -> bool:
    """
    Whether two sides leaving one corner run along each other.
    Takes the corner and the next point of each side.
    Returns True when they leave it in the same direction.
    """
    (px, py), (qx, qy) = (p[0] - corner[0], p[1] - corner[1]), (q[0] - corner[0], q[1] - corner[1])
    size = math.hypot(px, py) * math.hypot(qx, qy)
    return abs(px * qy - py * qx) <= 1e-9 * size and px * qx + py * qy > 0


def _paths_meet(first: list[Point], second: list[Point], shared: bool) -> bool:
    """
    Whether two sides meet, other than at the corner two neighbours share.
    Takes the sides' points and whether the second starts where the first ends.
    Returns True when they touch, cross or run along each other.
    """
    a, b = _box(first), _box(second)
    if a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1]:
        return False
    if shared and _doubles_back(first[-1], first[-2], second[1]):
        return True
    for i, (p, q) in enumerate(zip(first, first[1:])):
        for j, (r, s) in enumerate(zip(second, second[1:])):
            if shared and i == len(first) - 2 and j == 0:
                continue  # the two that share the corner
            if edges_cross(p, q, r, s):
                return True
    return False


def check_outline(vertices: list[dict[str, Any]], segments: list[dict[str, Any]],
                  scale: Any) -> tuple[dict[str, Any], Decimal]:
    """
    Check an outline as drawn and work out its area: 3 to 50 vertices, a segment from each to the next and back to the
    first, no side under 0.01 ft, each arc's height 0.01 to 0.50 of its chord, no side meeting another (arcs included),
    and some area.
    Takes the vertices ([{x, y}] in page pixels), the segments ([{from, to, kind, bulge}]) and the page's px/ft (above 0).
    Returns (the outline as it is kept, {vertices, segments} to 4 places, its area in square feet to the cent, halves
    up); raises OutlineError naming the problem.
    """
    count = len(vertices)
    if not MIN_VERTICES <= count <= MAX_VERTICES:
        raise OutlineError(f"An outline has {MIN_VERTICES} to {MAX_VERTICES} points, not {count}")
    if len(segments) != count:
        raise OutlineError(f"An outline of {count} points has {count} sides, not {len(segments)}")
    scale = Decimal(str(scale))
    points = [(_kept(vertex["x"]), _kept(vertex["y"])) for vertex in vertices]
    caps = Decimal(0)
    kept_segments: list[dict[str, Any]] = []
    for index, segment in enumerate(segments):
        end = (index + 1) % count
        name = f"Side {index + 1}"
        if (segment["from"], segment["to"]) != (index, end):
            raise OutlineError(f"{name} must run from point {index} to point {end}")
        (x1, y1), (x2, y2) = points[index], points[end]
        chord = ((x2 - x1) ** 2 + (y2 - y1) ** 2).sqrt()
        if chord / scale < MIN_SIDE_FT:
            raise OutlineError(f"{name} is shorter than {MIN_SIDE_FT} ft")
        kept: dict[str, Any] = {"from": index, "to": end, "kind": segment["kind"]}
        if segment["kind"] == "arc":
            if segment.get("bulge") is None:
                raise OutlineError(f"{name} is an arc: give its bulge")
            bulge = _kept(segment["bulge"])
            coef = COEF_TABLE.get(hc_ratio(abs(bulge), chord))
            if coef is None:
                raise OutlineError(f"{name}'s bulge must be between 0.01 and 0.50 of its length")
            caps += coef * bulge * chord
            kept["bulge"] = float(bulge)
        elif segment.get("bulge") is not None:
            raise OutlineError(f"{name} is a line: it takes no bulge")
        kept_segments.append(kept)
    outline = {"vertices": [{"x": float(x), "y": float(y)} for x, y in points], "segments": kept_segments}
    straight = polygon_area(outline["vertices"])
    if straight / scale ** 2 < _CENT:
        raise OutlineError("An outline must enclose some area")
    paths = outline_paths(outline)
    for i in range(count):
        for j in range(i + 1, count):
            first, second = (paths[j], paths[i]) if i == 0 and j == count - 1 else (paths[i], paths[j])
            if _paths_meet(first, second, j == i + 1 or (i == 0 and j == count - 1)):
                raise OutlineError(f"Sides {i + 1} and {j + 1} meet: an outline can't cross itself")
    area = ((straight + caps) / scale ** 2).quantize(_CENT, rounding=ROUND_HALF_UP)
    if area <= 0:
        raise OutlineError("An outline must enclose some area")
    return outline, area


def outline_summary(dimensions: dict[str, Any]) -> str:
    """
    An outline in a few words, as the Construction Report's calculations name it.
    Takes the outline {vertices, segments}.
    Returns 'Polygon (8 vertices, 1 arc)'.
    """
    arcs = sum(1 for segment in dimensions["segments"] if segment["kind"] == "arc")
    return f"Polygon ({len(dimensions['vertices'])} vertices, {arcs} arc{'' if arcs == 1 else 's'})"
