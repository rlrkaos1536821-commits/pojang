"""Disjoint overlap regions of the actual footprints, independent of the drawing."""

from dataclasses import dataclass, field
from decimal import Decimal
from math import cos, radians, sin

ZERO = Decimal(0)
RELATIVE_TOLERANCE = Decimal("1e-13")
BASE_LAYER, SURFACE_LAYER = "기층", "표층"


def independent_layers(first, second):
    return {first.strip(), second.strip()} == {BASE_LAYER, SURFACE_LAYER}


def subtract(a, b):
    return a[0] - b[0], a[1] - b[1]


def cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def area(poly):
    if len(poly) < 3:
        return ZERO
    start = poly[0]
    return abs(sum(cross(subtract(a, start), subtract(b, start))
                   for a, b in zip(poly[1:], poly[2:]))) / 2


def footprint(section, length, width):
    theta = radians(section.angle)
    c, s = (Decimal(str(round(value, 15))) for value in (cos(theta), sin(theta)))
    x, y = Decimal(str(section.x or 0)), Decimal(str(section.y or 0))
    return tuple((x + c * u - s * v, y + s * u + c * v)
                 for u, v in ((-length/2, -width/2), (length/2, -width/2),
                              (length/2, width/2), (-length/2, width/2)))


def bounds(poly):
    xs, ys = zip(*poly)
    return min(xs), min(ys), max(xs), max(ys)


def meets(a, b):
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def bisect(poly, a, b):
    """Split a convex polygon by an oriented line. The left side is inside."""
    direction = subtract(b, a)
    signed = [cross(direction, subtract(point, a)) for point in poly]
    if min(signed) >= ZERO:
        return poly, ()
    if max(signed) <= ZERO:
        return (), poly
    inside, outside = [], []
    for i, point in enumerate(poly):
        previous, first, last = poly[i - 1], signed[i - 1], signed[i]
        if (first < ZERO < last) or (last < ZERO < first):
            ratio = first / (first - last)
            crossing = tuple(p + (q - p) * ratio for p, q in zip(previous, point))
            inside.append(crossing)
            outside.append(crossing)
        if last >= ZERO:
            inside.append(point)
        if last <= ZERO:
            outside.append(point)
    return tuple(inside), tuple(outside)


def cut(poly, clip, tolerance):
    inner, outer = poly, []
    for a, b in zip(clip, (*clip[1:], clip[0])):
        inner, side = bisect(inner, a, b)
        if not inner:
            return (), [poly]
        if area(side) > ZERO:
            outer.append(side)
    return (inner, outer) if area(inner) > tolerance else ((), [poly])


def faces(rectangles):
    """Overlay convex rectangles, retaining disjoint pieces and their covering rows."""
    result, previous = [], []
    for row, poly, gross in rectangles:
        box = bounds(poly)
        next_faces = []
        for piece, box_piece, members in result:
            if not meets(box_piece, box):
                next_faces.append((piece, box_piece, members))
                continue
            overlap, remainder = cut(piece, poly, min(gross, area(piece)) * RELATIVE_TOLERANCE)
            next_faces.extend((part, bounds(part), members) for part in remainder)
            if overlap:
                next_faces.append((overlap, bounds(overlap), (*members, row)))
        remaining = [poly]
        for old, old_box, old_gross in previous:
            if meets(box, old_box):
                remaining = [part for item in remaining for part in (
                    cut(item, old, min(gross, old_gross) * RELATIVE_TOLERANCE)[1]
                    if meets(bounds(item), old_box) else [item])]
        next_faces.extend((piece, bounds(piece), (row,)) for piece in remaining)
        result = next_faces
        previous.append((poly, box, gross))
    return result


def ownership_groups(members, layers):
    present = {layers[row] for row in members}
    if BASE_LAYER in present and SURFACE_LAYER in present:
        # Keep unclassified rows with the base layer in a shared face so one
        # row never has the same area deducted twice.
        return (tuple(row for row in members if layers[row] != SURFACE_LAYER),
                tuple(row for row in members if layers[row] == SURFACE_LAYER))
    return (members,)


@dataclass
class RowAmount:
    gross: Decimal | None = None
    deduction: Decimal = ZERO
    net: Decimal | None = None
    volume: Decimal | None = None
    weight: Decimal | None = None
    owners: set[int] = field(default_factory=set)
    pending: bool = False


@dataclass
class Region:
    key: str
    members: tuple[int, ...]
    owner: int
    pending: bool
    area: Decimal = ZERO
    polygons: list = field(default_factory=list)


@dataclass
class Calculation:
    rows: list[RowAmount]
    regions: list[Region]

    @property
    def pending(self):
        return any(item.pending for item in self.regions)

    @property
    def has_deduction(self):
        return bool(self.regions)


def calculate(project, *, remember=False):
    from paving_data import dimension

    rows, dimensions, groups = [], [], {}
    layers = [section.name.strip() for section in project.sections]
    for index, section in enumerate(project.sections):
        length, width, depth = section.dimensions()
        gross = length * width if length is not None and width is not None else None
        rows.append(RowAmount(gross=gross, net=gross))
        dimensions.append(depth)
        if gross is not None:
            groups.setdefault(section.kind, []).append((index, footprint(section, length, width), gross))
    regions = []
    for rectangles in groups.values():
        indexed = {}
        for poly, _, covering_rows in faces(rectangles):
            if len(covering_rows) < 2:
                continue
            for members in ownership_groups(covering_rows, layers):
                if len(members) < 2:
                    continue
                if members not in indexed:
                    ids = {project.sections[row].uid: row for row in members}
                    key = "|".join(sorted(ids))
                    saved, explicit = project.owners.get(key, ("", False))
                    pending = len({dimensions[row] for row in members}) > 1 and not explicit
                    owner = ids.get(saved, members[0])
                    if remember and not pending and saved not in ids:
                        project.owners[key] = (project.sections[owner].uid, False)
                    indexed[members] = Region(key, members, owner, pending)
                item = indexed[members]
                item.area += area(poly)
                item.polygons.append(poly)
        for item in indexed.values():
            for row in item.members:
                rows[row].pending |= item.pending
                if row != item.owner:
                    rows[row].deduction += item.area
                    rows[row].owners.add(item.owner)
            regions.append(item)
    for row, section, depth in zip(rows, project.sections, dimensions):
        if row.gross is not None:
            row.deduction = min(row.deduction, row.gross)
            row.net = row.gross - row.deduction
            if depth is not None:
                row.volume = row.net * depth
                factor = dimension(project.coefficients.get(section.kind, ""))
                if factor is not None:
                    row.weight = row.volume * factor
    return Calculation(rows, regions)
