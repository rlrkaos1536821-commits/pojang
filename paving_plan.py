"""Meter-based plan geometry, vector rendering and mouse editing."""

from dataclasses import dataclass, field, replace
from math import cos, hypot, radians, sin

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QWidget

from paving_data import dimension, fixed, material_label, ordinal
from paving_quantity import calculate, independent_layers

PATTERN_BRUSH = {"사선": Qt.BDiagPattern, "교차선": Qt.DiagCrossPattern, "점": Qt.Dense6Pattern}


def axes(angle):
    angle = radians(angle)
    along = QPointF(round(cos(angle), 15), round(sin(angle), 15))
    return along, QPointF(-along.y(), along.x())


def center(section):
    return QPointF(section.x or 0, section.y or 0)


def polygon(section):
    u, v = axes(section.angle)
    length, width = section.footprint()
    u, v = u * (length / 2), v * (width / 2)
    c = center(section)
    return QPolygonF([c - u - v, c + u - v, c + u + v, c - u + v])


def dot(a, b):
    return a.x() * b.x() + a.y() * b.y()


def distance(a, b):
    return hypot(a.x() - b.x(), a.y() - b.y())


def edges(poly):
    return [(poly[i], poly[(i + 1) % len(poly)]) for i in range(len(poly))]


def anchors(poly):
    return [*poly, *((a + b) / 2 for a, b in edges(poly))]


def nearest(point, start, end):
    axis = end - start
    length = dot(axis, axis)
    return start + axis * max(0., min(1., dot(point - start, axis) / length)) if length else start


@dataclass
class Pose:
    x: float
    y: float
    length: float
    width: float
    angle: float
    parent: int | None = None

    def footprint(self):
        return self.length, self.width


def local_fraction(shape, point):
    delta = point - center(shape)
    u, v = axes(shape.angle)
    length, width = shape.footprint()
    return dot(delta, u) / length, dot(delta, v) / width


def local_vector(shape, fraction):
    u, v = axes(shape.angle)
    length, width = shape.footprint()
    return u * (length * fraction[0]) + v * (width * fraction[1])


def connection(one, two, epsilon):
    """Find the physical point shared by two footprints, preferring a common edge."""
    hits = []
    for poly, target in ((one, two), (two, one)):
        for point in poly:
            for edge in edges(target):
                hit = nearest(point, *edge)
                if distance(point, hit) <= epsilon:
                    hits.append((point + hit) / 2)
    if hits:
        a, b = max(((a, b) for a in hits for b in hits), key=lambda pair: distance(*pair))
        return distance(a, b), (a + b) / 2
    if one.boundingRect().intersects(two.boundingRect()):
        common = one.intersected(two)
        if not common.isEmpty():
            return -1, common.boundingRect().center()
    return None


def report_pose(section, ratio, at=None, *, adjusted=True):
    length, width = section.footprint()
    c = center(section) if at is None else at
    l = length * ratio
    if adjusted:
        l = max(l * .01, l + section.show_l)
        width = max(width * .01, width + section.show_w)
        u, v = axes(section.angle)
        c += u * section.show_x + v * section.show_y
    return Pose(c.x(), c.y(), l, width, section.angle)


def display_layout(project):
    sections = project.sections
    if project.view_mode == "true":
        return [report_pose(s, 1, adjusted=False) for s in sections]
    ratio = project.compression / 100
    if project.report_centers:
        poses = [report_pose(section, ratio) for section in sections]
        return [replace(pose, x=pin[0], y=pin[1]) if pin is not None else pose
                for section, pose in zip(sections, poses)
                for pin in (project.report_centers.get(section.uid),)]
    graph = [[] for _ in sections]
    polygons = [polygon(s) for s in sections]
    boxes = [poly.boundingRect() for poly in polygons]
    for i, first in enumerate(sections):
        if dimension(first.length) is None or dimension(first.width) is None:
            continue
        for j in range(i + 1, len(sections)):
            second = sections[j]
            if dimension(second.length) is None or dimension(second.width) is None:
                continue
            epsilon = max(1e-12, min(*first.footprint(), *second.footprint()) * 1e-7)
            if not boxes[i].adjusted(-epsilon, -epsilon, epsilon, epsilon).intersects(boxes[j]):
                continue
            match = connection(polygons[i], polygons[j], epsilon)
            if match:
                score, point = match
                first_anchor, second_anchor = local_fraction(first, point), local_fraction(second, point)
                graph[i].append((score, j, first_anchor, second_anchor))
                graph[j].append((score, i, second_anchor, first_anchor))
    poses = [None] * len(sections)
    roots = sorted(range(len(sections)), key=lambda i: (-sections[i].footprint()[0], sections[i].uid))
    for root in roots:
        if poses[root] is not None:
            continue
        poses[root] = report_pose(sections[root], ratio)
        pending = [root]
        for i in pending:
            for _, j, anchor, child_anchor in sorted(graph[i], key=lambda item: (-item[0], sections[item[1]].uid)):
                if poses[j] is not None:
                    continue
                target = center(poses[i]) + local_vector(poses[i], anchor)
                adjusted = report_pose(sections[j], ratio)
                at = target - local_vector(adjusted, child_anchor)
                poses[j] = report_pose(sections[j], ratio, at)
                poses[j].parent = i
                pending.append(j)
    return poses


def snap_points(moving, others, threshold):
    """Return the two matching display points and the target identifier."""
    best, precise = None, None
    limit, landmark_limit = threshold, threshold * .48
    area = moving.boundingRect().adjusted(-threshold, -threshold, threshold, threshold)
    points, sides = anchors(moving), edges(moving)
    for index, target in others:
        if not area.intersects(target.boundingRect()):
            continue
        pins, borders = anchors(target), edges(target)
        for a in points:
            for b in pins:
                gap = distance(a, b)
                if gap < landmark_limit:
                    precise, landmark_limit = (a, b, index), gap
            for border in borders:
                b = nearest(a, *border)
                gap = distance(a, b)
                if gap < limit:
                    best, limit = (a, b, index), gap
        for b in pins:
            for side in sides:
                a = nearest(b, *side)
                gap = distance(a, b)
                if gap < limit:
                    best, limit = (a, b, index), gap
    return precise or best


CONTACT_EPSILON = 1e-8


def separating_moves(one, two):
    """Return contact translations on the separating axes of two rectangles."""
    a, b = polygon(one), polygon(two)
    if not a.boundingRect().intersects(b.boundingRect()):
        return ()
    origin = center(one)
    result = []
    for axis in (*axes(one.angle), *axes(two.angle)):
        left = [dot(p - origin, axis) for p in a]
        right = [dot(p - origin, axis) for p in b]
        positive = max(right) - min(left)
        negative = max(left) - min(right)
        if min(positive, negative) <= CONTACT_EPSILON:
            return ()
        result.extend((axis * (positive + CONTACT_EPSILON), axis * (-negative - CONTACT_EPSILON)))
    return result


def avoid_hidden_overlap(drag):
    """Prevent a report-mode drop from creating an unseen physical overlap.

    Keep existing overlaps and visible intentional overlaps. Apply at most one
    translation to the entire dropped selection, without moving fixed sections.
    """
    pairs, escapes = [], []
    for uid, proposed in drag.proposed.items():
        old = drag.originals[uid]
        shown = drag.preview[uid]
        for other_uid, target in drag.targets.items():
            if (other_uid in drag.proposed or proposed.kind != target.kind
                    or independent_layers(proposed.name, target.name)
                    or not all(proposed.dimensions()[:2]) or not all(target.dimensions()[:2])):
                continue
            if separating_moves(shown, drag.poses[other_uid]) or separating_moves(old, target):
                continue
            pairs.append((proposed, target))
            escapes.extend(separating_moves(proposed, target))
    if not escapes:
        return
    def clear(offset):
        return all(not separating_moves(replace(s, x=s.x + offset.x(), y=s.y + offset.y()), target)
                   for s, target in pairs)
    first = next(iter(drag.proposed))
    fallback = center(drag.originals[first]) - center(drag.proposed[first])
    # Clamp back along the drag rather than nudging the real segment sideways.
    retreats = [fallback]
    for escape in escapes:
        projection = dot(fallback, escape)
        if projection > 0:
            fraction = dot(escape, escape) / projection
            if fraction < 1:
                retreats.append(fallback * fraction)
    choice = next((delta for delta in sorted(retreats, key=lambda p: dot(p, p))
                   if clear(delta)), None)
    if choice is not None:
        drag.proposed = {uid: replace(s, x=s.x + choice.x(), y=s.y + choice.y())
                         for uid, s in drag.proposed.items()}


def visible_poses(project, poses):
    return [pose for section, pose in zip(project.sections, poses) if section.show_on_plan]


def region_on_plan(project, region):
    return all(project.sections[index].show_on_plan for index in region.members)


def fit_view(sections, rect):
    if not sections:
        return 16., rect.center()
    bounds = polygon(sections[0]).boundingRect()
    for section in sections[1:]:
        bounds = bounds.united(polygon(section).boundingRect())
    scale = min(max(rect.width() - 54, rect.width() * .6) / max(bounds.width(), 1e-12),
                max(rect.height() - 44, rect.height() * .72) / max(bounds.height(), 1e-12))
    return scale, rect.center() - bounds.center() * scale


def pen(color, width=1):
    return QPen(QColor(color), width)


def fill_shape(painter, poly, style):
    fill, border, pattern = style
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(fill))
    painter.drawPolygon(poly)
    if pattern in PATTERN_BRUSH:
        color = QColor(border)
        if abs(color.lightness() - QColor(fill).lightness()) < 65:
            color = QColor("#ffffff" if QColor(fill).lightness() < 125 else "#252525")
        color.setAlpha(115)
        painter.setBrush(QBrush(color, PATTERN_BRUSH[pattern]))
        painter.drawPolygon(poly)
    painter.setBrush(Qt.NoBrush)
    painter.setPen(pen(border, .95))
    painter.drawPolygon(poly)


def legend(painter, box, project, size=10, background="#ffffff", bottom_reserve=0):
    painter.save()
    painter.fillRect(box, QColor(background))
    font = QFont("맑은 고딕")
    font.setPixelSize(size)
    painter.setFont(font)
    painter.setPen(pen("#263948"))
    painter.drawText(box.adjusted(8, 4, -4, 0), Qt.AlignTop, "재료 범례")
    materials = tuple(dict.fromkeys((*project.used_materials(), *project.material_names())))
    row_height = size + 10
    capacity = max(0, int((box.height() - 23 - bottom_reserve) // row_height))
    by_section = project.style_mode == "section" and capacity > 0
    if by_section:
        capacity -= 1
    show_count = min(len(materials), capacity)
    if show_count < len(materials) and show_count:
        show_count -= 1
    metrics = QFontMetricsF(font, painter.device())
    for i, kind in enumerate(materials[:show_count]):
        y = box.top() + 23 + i * row_height
        swatch = QRectF(box.left() + 8, y, 22, size + 4)
        fill_shape(painter, QPolygonF(swatch), project.material_style(kind))
        painter.setPen(pen("#263948"))
        painter.drawText(QRectF(swatch.right() + 7, y, box.width() - 39, size + 5),
                         Qt.AlignVCenter, metrics.elidedText(material_label(kind), Qt.ElideRight, box.width() - 39))
    used_height = 23 + show_count * row_height
    if show_count < len(materials) and capacity > show_count:
        painter.setPen(pen("#4e6170"))
        painter.drawText(box.adjusted(8, used_height, -4, 0), Qt.AlignTop, f"외 {len(materials) - show_count}종 · 상세표")
        used_height += row_height
    if by_section:
        painter.setPen(pen("#4e6170"))
        painter.drawText(box.adjusted(8, used_height, -4, 0), Qt.AlignTop, "번호별 채움색 적용")
        used_height += row_height
    painter.restore()
    return used_height


HANDLE_SIDES = ((0, 1), (0, -1), (1, 1), (1, -1))


def handle_points(shape, scale):
    c = center(shape)
    axes_ = axes(shape.angle)
    spans = shape.footprint()
    return [c + axes_[side] * (sign * max(spans[side] / 2, 13 / scale))
            for side, sign in HANDLE_SIDES]


def projected_region(project, poses, region, poly, tolerance):
    points = [QPointF(float(x), float(y)) for x, y in poly]
    if project.view_mode == "true":
        return points
    mapped = []
    for index in region.members:
        pose, section = poses[index], project.sections[index]
        transformed = [center(pose) + local_vector(pose, local_fraction(section, point))
                       for point in points]
        if mapped and any(distance(a, b) > tolerance for a, b in zip(mapped, transformed)):
            return []
        mapped = transformed
    return mapped


def draw_plan(painter, rect, project, poses, scale, offset, calculation, selected=(), size=10, excluded=(),
              complete_numbers=False):
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setClipRect(rect)

    def screen(point):
        return point * scale + offset

    excluded = set(excluded)
    visible = {i for i, section in enumerate(project.sections) if section.show_on_plan}
    shapes = {i: QPolygonF([screen(point) for point in polygon(poses[i])])
              for i in sorted(visible - excluded)}
    selected = set(selected) & shapes.keys()
    fills = {}
    for i, poly in shapes.items():
        section = project.sections[i]
        fill, border, pattern = project.material_style(section.kind)
        if project.style_mode == "section" and section.color:
            fill = section.color
        fills[i] = QColor(fill)
        fill_shape(painter, poly, (fill, border, pattern))
        if i in selected:
            painter.setBrush(Qt.NoBrush)
            painter.setPen(pen("#007d86", 2))
            painter.drawPolygon(poly)
    painter.setPen(pen("#687580", .45))
    painter.setBrush(QBrush(QColor(80, 94, 106, 150), Qt.BDiagPattern))
    for region in calculation.regions:
        if not all(index in shapes for index in region.members):
            continue
        for poly in region.polygons:
            mapped = projected_region(project, poses, region, poly, .15 / scale)
            if mapped:
                painter.drawPolygon(QPolygonF([screen(point) for point in mapped]))
    if not visible:
        painter.setPen(pen("#526579"))
        painter.drawText(rect, Qt.AlignCenter, "개략도에 표시할 구간이 없습니다."
                         if project.sections else "구간을 추가하면 평면 개략도가 표시됩니다.")

    normal = QFont("맑은 고딕")
    normal.setPixelSize(size)
    bold = QFont(normal)
    bold.setPixelSize(size + 2)
    bold.setBold(True)
    number_metrics = QFontMetricsF(bold, painter.device())
    view = rect.adjusted(2, 2, -2, -2)
    occupied, labels, omitted = [], [], set()
    shape_bounds = {i: shape.boundingRect() for i, shape in shapes.items()}

    def available(box):
        return view.contains(box) and not any(box.adjusted(-2, -1, 2, 1).intersects(old) for old in occupied)

    def box_at(point, w, h):
        return QRectF(point.x() - w / 2, point.y() - h / 2, w, h)

    for i, poly in shapes.items():
        pose = poses[i]
        c = screen(center(pose))
        bounds = shape_bounds[i]
        if not bounds.adjusted(-22, -22, 22, 22).intersects(rect):
            continue
        text = ordinal(i)
        w = number_metrics.horizontalAdvance(text) + 4
        h = number_metrics.tightBoundingRect(text).height() + 2
        u, v = axes(pose.angle)
        longitudinal = u * (pose.length * scale)
        lateral = v * (pose.width * scale)
        selected_box = None
        for d in (QPointF(), longitudinal * -.26, longitudinal * .26, lateral * -.24, lateral * .24):
            box = box_at(c + d, w, h)
            points = (box.topLeft(), box.topRight(), box.bottomRight(), box.bottomLeft())
            if available(box) and all(poly.containsPoint(point, Qt.OddEvenFill) for point in points):
                selected_box = box
                fg = "#ffffff" if fills[i].lightness() < 138 else "#142635"
                labels.append((box, text, bold, fg, False, None))
                break
        if selected_box is None:
            for gap in (3, 11, 20, 32, 46, 61, 79, 101):
                candidates = [point for delta in (0, -1, 1, -2, 2, -3, 3) for point in (
                    QPointF(c.x() + delta * w, bounds.top() - h / 2 - gap),
                    QPointF(c.x() + delta * w, bounds.bottom() + h / 2 + gap),
                    QPointF(bounds.right() + w / 2 + gap, c.y() + delta * h),
                    QPointF(bounds.left() - w / 2 - gap, c.y() + delta * h))]
                selected_box = next((b for b in (box_at(pt, w, h) for pt in candidates) if available(b)), None)
                if selected_box is not None:
                    break
            if selected_box is None:
                if complete_numbers:
                    columns = max(1, int(view.width() / (w + 5)))
                    rows = max(1, int(view.height() / (h + 4)))
                    slots = (QRectF(view.left() + x * (w + 5), view.top() + y * (h + 4), w, h)
                             for x in range(columns) for y in range(rows))
                    selected_box = min((box for box in slots if available(box)),
                                       key=lambda box: distance(box.center(), c), default=None)
            if selected_box is None:
                omitted.add(i)
                continue
            tip = min((nearest(selected_box.center(), *edge) for edge in edges(poly)),
                      key=lambda point: distance(point, selected_box.center()))
            labels.append((selected_box, text, bold, "#142635", True, tip))
        occupied.append(selected_box)

    dimension_shapes = shapes.items() if project.show_dimensions else ()
    for i, poly in dimension_shapes:
        section, pose = project.sections[i], poses[i]
        u, v = axes(pose.angle)
        length, width, _ = section.dimensions()
        opposite_edges = (((poly[0], poly[1], -v), (poly[3], poly[2], v)),
                          ((poly[1], poly[2], u), (poly[0], poly[3], -u)))
        for value, sides in zip((length, width), opposite_edges):
            if value is None:
                continue
            text = f"{fixed(value)} m"
            w = QFontMetricsF(normal, painter.device()).horizontalAdvance(text) + 3
            h = size + 3
            def clearance(edge):
                a, b, direction = edge
                tip = (a + b) / 2 + direction * 9
                area = box_at(tip, 14, 14)
                return (sum(area.intersects(shape) for j, shape in shape_bounds.items() if j != i),
                        -distance(tip, rect.center()))
            a, b, direction = min(sides, key=clearance)
            a2, b2 = a + direction * 5, b + direction * 5
            if distance(a, b) >= 8:
                painter.setPen(pen("#506170", .55))
                painter.drawLine(a2, b2)
                for start, tip in ((a, a2), (b, b2)):
                    painter.drawLine(start + direction * 2, tip + direction * 2)
            found = None
            offset_size = abs(direction.x()) * w / 2 + abs(direction.y()) * h / 2 + 7
            for extra in (0, 7, 16, 26, 38):
                for along in (.5, .23, .77, 0, 1):
                    pos = a + (b - a) * along
                    box = box_at(pos + direction * (offset_size + extra), w, h)
                    if available(box) and not any(box.intersects(shape) for shape in shape_bounds.values()):
                        found = box, pos + direction * 5 if extra >= 7 else None
                        break
                if found is not None:
                    break
            if found is None:
                for endpoint in (a2, b2):
                    for dx, dy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                        nearby = endpoint + QPointF(dx * (w / 2 + 6), dy * (h / 2 + 7))
                        box = box_at(nearby, w, h)
                        if available(box) and not any(box.intersects(shape) for shape in shape_bounds.values()):
                            found = box, endpoint
                            break
                    if found is not None:
                        break
            if found is None:
                omitted.add(i)
                continue
            box, leader = found
            occupied.append(box)
            labels.append((box, text, normal, "#233846", True, leader))

    for box, _, _, _, _, tip in labels:
        if tip is not None:
            painter.setPen(pen("#506170", .55))
            painter.drawLine(tip, nearest(tip, *min(edges((box.topLeft(), box.topRight(), box.bottomRight(), box.bottomLeft())),
                             key=lambda edge: distance(tip, nearest(tip, *edge)))))
    for box, text, font, color, ground, _ in labels:
        if ground:
            painter.fillRect(box, QColor(248, 251, 252, 230))
        painter.setFont(font)
        painter.setPen(pen(color))
        painter.drawText(box, Qt.AlignCenter, text)
    if len(selected) == 1:
        row = next(iter(selected))
        painter.setPen(pen("#00606a", 1.35))
        for (side, _), point in zip(HANDLE_SIDES, handle_points(poses[row], scale)):
            p = screen(point)
            painter.setBrush(QColor("#ffffff" if side == 0 else "#92d3d1"))
            painter.drawRect(QRectF(p.x() - 4.5, p.y() - 4.5, 9, 9))
    painter.restore()
    return sorted(omitted)


@dataclass
class Drag:
    mode: str
    start: QPointF
    scale: float
    offset: QPointF
    originals: dict = field(default_factory=dict)
    poses: dict = field(default_factory=dict)
    targets: dict = field(default_factory=dict)
    parents: dict = field(default_factory=dict)
    snap_shapes: list = field(default_factory=list)
    side: int = 0
    sign: int = 1
    proposed: dict = field(default_factory=dict)
    preview: dict = field(default_factory=dict)
    rectangle: QRectF | None = None
    clears_selection: bool = False


class PlanCanvas(QWidget):
    selectionChanged = Signal()
    editStarted = Signal()
    edited = Signal(int, bool)
    gestureFinished = Signal()
    editRequested = Signal(str)
    deleteRequested = Signal()
    contextRequested = Signal(str, object, object)
    placementRequested = Signal(object)

    def __init__(self, project):
        super().__init__()
        self.project = project
        self.setMinimumHeight(285)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName("포장구간 평면 편집")
        self.scale = 20.
        self.offset = QPointF(100, 100)
        self.selected_ids = set()
        self.snap = True
        self.display_only = False
        self.mode = "move"
        self.drag = None
        self.placement = []
        self.placement_point = QPointF()
        self.backdrop = None
        self.refresh()

    @property
    def selected(self):
        if len(self.selected_ids) == 1:
            return next((i for i, s in enumerate(self.project.sections) if s.uid in self.selected_ids), -1)
        return -1

    @selected.setter
    def selected(self, row):
        self.select({self.project.sections[row].uid} if 0 <= row < len(self.project.sections) else set())

    def select(self, ids):
        ids = set(ids)
        if ids != self.selected_ids:
            self.selected_ids = ids
            self.selectionChanged.emit()
            self.update()

    def select_all(self):
        if not self.dragging:
            self.select(s.uid for s in self.project.sections if s.show_on_plan)

    def set_project(self, project):
        self.cancel_interaction()
        self.project = project
        self.selected_ids.clear()
        self.refresh()

    def refresh(self, actual=True):
        self.poses = display_layout(self.project)
        if actual:
            self.calculation = calculate(self.project, remember=True)
        self.backdrop = None
        self.update()

    def pin_report_layout(self):
        if self.project.view_mode == "report":
            self.project.report_centers = {s.uid: (pose.x, pose.y)
                                           for s, pose in zip(self.project.sections, self.poses)}

    @property
    def dragging(self):
        return self.drag is not None or bool(self.placement)

    def fit(self):
        if not self.dragging:
            self.scale, self.offset = fit_view(visible_poses(self.project, self.poses), QRectF(self.rect()))
            self.update()

    def world(self, pos):
        return (pos - self.offset) / self.scale

    def screen(self, pos):
        return pos * self.scale + self.offset

    def zoom(self, factor, at=None):
        if self.dragging:
            return
        at = at if at is not None else QRectF(self.rect()).center()
        world = self.world(at)
        self.scale = max(1e-12, min(1e15, self.scale * factor))
        self.offset = at - world * self.scale
        self.update()

    def wheelEvent(self, event):
        self.zoom(1.2 ** (event.angleDelta().y() / 120), event.position())
        event.accept()

    def draw_base(self, painter, excluded=()):
        painter.fillRect(self.rect(), QColor("#f5f8fa"))
        painter.setPen(pen("#dbe4ea", .65))
        for x in range(16, self.width(), 24):
            for y in range(16, self.height(), 24):
                painter.drawPoint(x, y)
        rows = [i for i, s in enumerate(self.project.sections) if s.uid in self.selected_ids]
        draw_plan(painter, QRectF(self.rect()), self.project, self.poses, self.scale, self.offset,
                  self.calculation, rows, size=11, excluded=excluded)

    def paintEvent(self, event):
        painter = QPainter(self)
        drag = self.drag
        if (drag and drag.mode != "pan") or self.placement:
            excluded = tuple(i for i, s in enumerate(self.project.sections)
                             if drag and s.uid in drag.preview)
            key = self.size(), excluded
            if self.backdrop is None or self.backdrop[0] != key:
                pixmap = QPixmap(self.size())
                painter_cache = QPainter(pixmap)
                self.draw_base(painter_cache, excluded)
                painter_cache.end()
                self.backdrop = key, pixmap
            painter.drawPixmap(0, 0, self.backdrop[1])
            preview = list(drag.preview.values()) if drag else [
                replace(pose, x=pose.x + self.placement_point.x(), y=pose.y + self.placement_point.y())
                for pose in self.placement]
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(pen("#007d86", 1.7))
            painter.setBrush(QColor(59, 153, 159, 95))
            for pose in preview:
                painter.drawPolygon(QPolygonF([self.screen(point) for point in polygon(pose)]))
            if drag and drag.rectangle:
                painter.setPen(QPen(QColor("#007d86"), 1, Qt.DashLine))
                painter.drawRect(QRectF(self.screen(drag.rectangle.topLeft()), self.screen(drag.rectangle.bottomRight())))
        else:
            self.draw_base(painter)

    def hit(self, pos):
        point = self.world(pos)
        entries = [(s, pose) for s, pose in zip(self.project.sections, self.poses) if s.show_on_plan]
        entries.sort(key=lambda item: item[0].uid in self.selected_ids)
        shapes = [(s.uid, polygon(pose)) for s, pose in reversed(entries)]
        for uid, poly in shapes:
            if poly.containsPoint(point, Qt.OddEvenFill):
                return uid
        return next((uid for uid, poly in shapes if any(
            distance(point, nearest(point, *edge)) <= 4 / self.scale for edge in edges(poly))), "")

    def start_placement(self, poses):
        self.cancel_interaction()
        self.placement = poses
        self.placement_point = self.world(QRectF(self.rect()).center())
        self.setFocus()
        self.setCursor(Qt.CrossCursor)
        self.update()

    def automatic_position(self, section):
        """Find an empty slot near the visible center for a new, unrotated section."""
        target = self.world(QRectF(self.rect()).center())
        ratio = self.project.compression / 100 if self.project.view_mode == "report" else 1
        length, width = section.footprint()
        gap = max(.25, 12 / self.scale)
        obstacles = [polygon(s).boundingRect().adjusted(-length / 2 - gap, -width / 2 - gap,
                                                        length / 2 + gap, width / 2 + gap)
                     for s in self.project.sections]
        obstacles += [polygon(p).boundingRect().adjusted(-length * ratio / 2 - gap, -width / 2 - gap,
                                                         length * ratio / 2 + gap, width / 2 + gap)
                      for p in self.poses]
        if not obstacles:
            return target
        # Centers just outside an obstacle side always give a nearby candidate,
        # including when the current viewport is full.
        candidates = [target]
        for box in obstacles:
            for x in (box.left() - gap, box.right() + gap):
                candidates.append(QPointF(x, target.y()))
            for y in (box.top() - gap, box.bottom() + gap):
                candidates.append(QPointF(target.x(), y))
        candidates.sort(key=lambda point: distance(point, target))
        return next(point for point in candidates if not any(box.contains(point) for box in obstacles))

    def mousePressEvent(self, event):
        button = event.button()
        self.setFocus(Qt.MouseFocusReason)
        if self.placement:
            if button == Qt.LeftButton:
                point = self.world(event.position())
                self.placement = []
                self.backdrop = None
                self.unsetCursor()
                self.placementRequested.emit(point)
            return
        if self.drag:
            return
        pos = event.position()
        if button == Qt.RightButton:
            uid = self.hit(pos)
            if uid and uid not in self.selected_ids:
                self.select({uid})
            self.contextRequested.emit(uid, self.world(pos), event.globalPosition().toPoint())
            return
        if button not in (Qt.LeftButton, Qt.MiddleButton):
            return
        drag = Drag("pan", event.globalPosition(), self.scale, QPointF(self.offset))
        if button == Qt.LeftButton and self.mode != "pan":
            row = self.selected
            if row >= 0 and self.project.sections[row].show_on_plan:
                pose = self.poses[row]
                for (side, sign), handle in zip(HANDLE_SIDES, handle_points(pose, self.scale)):
                    if distance(self.screen(handle), pos) <= 8:
                        drag.mode = "display" if self.display_only else "size"
                        drag.side, drag.sign = side, sign
                        self.start_drag(drag)
                        return
            uid = self.hit(pos)
            if uid:
                if uid not in self.selected_ids:
                    self.select({uid})
                drag.mode = "move"
            elif self.mode == "range":
                drag.mode = "range"
                drag.clears_selection = True
            else:
                drag.clears_selection = True
        self.start_drag(drag)

    def start_drag(self, drag):
        if drag.mode in ("move", "size", "display"):
            drag.originals = {s.uid: replace(s) for s in self.project.sections
                              if s.show_on_plan and s.uid in self.selected_ids}
            entries = list(zip(self.project.sections, self.poses))
            drag.poses = {s.uid: pose for s, pose in entries}
            drag.targets = {s.uid: replace(s) for s, _ in entries}
            drag.parents = {s.uid: entries[pose.parent][0].uid for s, pose in entries if pose.parent is not None}
            if self.snap and len(drag.originals) == 1:
                drag.snap_shapes = [(s.uid, polygon(pose)) for s, pose in entries
                                    if s.show_on_plan and s.uid not in drag.originals and all(s.dimensions()[:2])]
        self.drag = drag
        self.setCursor(Qt.CrossCursor if drag.mode in ("range", "size", "display") else Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        if self.placement:
            self.placement_point = self.world(event.position())
            self.update()
        elif self.drag:
            self.preview_drag(event.globalPosition())

    def preview_drag(self, global_point):
        drag = self.drag
        pixels = global_point - drag.start
        if drag.mode == "pan":
            self.offset = drag.offset + pixels
        elif drag.mode == "range":
            start = self.world(self.mapFromGlobal(drag.start))
            end = self.world(self.mapFromGlobal(global_point))
            drag.rectangle = QRectF(start, end).normalized()
        elif hypot(pixels.x(), pixels.y()) >= 2 or drag.proposed:
            delta = pixels / drag.scale
            drag.proposed.clear()
            drag.preview.clear()
            if hypot(pixels.x(), pixels.y()) >= 2:
                for uid, old in drag.originals.items():
                    shape = drag.poses[uid]
                    if drag.mode == "move":
                        new, pose = self.move_preview(old, shape, delta, drag, drag.snap_shapes)
                    else:
                        new, pose = self.resize_preview(old, shape, delta, drag, drag.snap_shapes)
                    drag.proposed[uid], drag.preview[uid] = new, pose
        self.update()

    def move_preview(self, old, shape, delta, drag, others):
        desired = center(shape) + delta
        shown = replace(shape, x=desired.x(), y=desired.y())
        real_delta = delta
        if len(drag.originals) == 1 and old.uid in drag.parents:
            parent = drag.targets[drag.parents[old.uid]]
            parent_pose = drag.poses[parent.uid]
            u, v = axes(parent.angle)
            length, width = parent.footprint()
            real_delta = u * (dot(delta, u) * length / parent_pose.length) + v * (dot(delta, v) * width / parent_pose.width)
        actual = center(old) + real_delta
        match = snap_points(polygon(shown), others, 10 / drag.scale)
        if match:
            source, target, uid = match
            target_section = drag.targets[uid]
            actual = (center(target_section) + local_vector(target_section, local_fraction(drag.poses[uid], target))
                      - local_vector(old, local_fraction(shown, source)))
            shown = replace(shown, x=shown.x + (target - source).x(), y=shown.y + (target - source).y())
        return replace(old, x=actual.x(), y=actual.y()), shown

    def resize_preview(self, old, shape, delta, drag, others):
        side, sign = drag.side, drag.sign
        axis = axes(old.angle)[side]
        span, visible = old.footprint()[side], shape.footprint()[side]
        movement = dot(delta, axis) * sign
        outward = axis * sign
        tip = center(shape) + outward * (visible / 2 + movement)
        best, correction = 9 / drag.scale, 0.
        for _, poly in others:
            for candidate in (*anchors(poly), *(nearest(tip, *edge) for edge in edges(poly))):
                step = candidate - tip
                gap = hypot(step.x(), step.y())
                if gap < best and abs(dot(step, QPointF(-outward.y(), outward.x()))) <= 1 / drag.scale:
                    correction, best = dot(step, outward), gap
        movement += correction
        ratio = self.project.compression / 100 if self.project.view_mode == "report" and side == 0 else 1.
        if drag.mode == "display":
            movement = max(max(min(.001, visible), span * ratio * .01) - visible, movement)
            new = replace(old, **{("show_l", "show_w")[side]: visible + movement - span * ratio})
        else:
            minimum = max(min(.001, span), span + (span * ratio * .01 - visible) / ratio)
            length = min(999999999., max(minimum, span + movement / ratio))
            raw = f"{length:.12f}".rstrip("0").rstrip(".")
            shifted = center(old) + outward * ((float(raw) - span) / 2)
            movement = (float(raw) - span) * ratio
            new = replace(old, x=shifted.x(), y=shifted.y(), **{("length", "width")[side]: raw})
        pos = center(shape) + outward * (movement / 2)
        shown = replace(shape, x=pos.x(), y=pos.y(), **{("length", "width")[side]: visible + movement})
        return new, shown

    def mouseReleaseEvent(self, event):
        if not self.drag:
            return
        self.preview_drag(event.globalPosition())
        drag, self.drag = self.drag, None
        self.backdrop = None
        self.unsetCursor()
        if drag.clears_selection and distance(event.globalPosition(), drag.start) < 3:
            self.offset = drag.offset
            self.select(set())
        elif drag.rectangle:
            self.select(s.uid for s, pose in zip(self.project.sections, self.poses)
                        if s.show_on_plan and drag.rectangle.contains(polygon(pose).boundingRect()))
        if drag.proposed:
            if drag.mode == "move" and self.project.view_mode == "report":
                avoid_hidden_overlap(drag)
            changed = [(i, drag.proposed[s.uid]) for i, s in enumerate(self.project.sections) if s.uid in drag.proposed]
            if changed:
                self.editStarted.emit()
                self.pin_report_layout()
                for row, section in changed:
                    original = self.project.sections[row]
                    if self.project.view_mode == "report":
                        pose = drag.preview[section.uid]
                        self.project.report_centers[section.uid] = (pose.x, pose.y)
                    elif section.uid in self.project.report_centers:
                        x, y = self.project.report_centers[section.uid]
                        self.project.report_centers[section.uid] = (
                            x + section.x - original.x, y + section.y - original.y)
                    for key in ("x", "y", "length", "width", "show_l", "show_w", "show_x", "show_y"):
                        setattr(original, key, getattr(section, key))
                self.edited.emit(changed[0][0] if len(changed) == 1 else -1, drag.mode != "display")
        self.gestureFinished.emit()
        self.update()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton and not self.placement:
            uid = self.hit(event.position())
            if uid:
                self.cancel_interaction()
                self.editRequested.emit(uid)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            if self.dragging:
                self.cancel_interaction()
            else:
                self.select(set())
        elif event.key() == Qt.Key_A and event.modifiers() == Qt.ControlModifier:
            self.select_all()
        elif event.key() == Qt.Key_Delete and not self.dragging:
            self.deleteRequested.emit()
        else:
            super().keyPressEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.UngrabMouse and getattr(self, "drag", None):
            self.cancel_interaction()
        return super().event(event)

    def cancel_interaction(self):
        if self.dragging:
            if self.drag and self.drag.mode == "pan":
                self.offset = self.drag.offset
            self.drag = None
            self.placement = []
            self.backdrop = None
            self.unsetCursor()
            self.gestureFinished.emit()
            self.update()
