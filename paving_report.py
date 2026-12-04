"""Shared vector diagrams and paginated A4 landscape PDF reports."""

from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
import re

from PySide6.QtCore import QMarginsF, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QPageLayout, QPageSize, QPainter, QPdfWriter,
    QPen, QTextLayout, QTextOption,
)

from paving_data import (
    DEDUCTION_COLUMNS, DEFAULT_COEFFICIENTS, HEADERS, KINDS, OTHER_MATERIAL, PAVEMENT_TYPES, TITLE, ZERO,
    coefficient_text, detail_header, fixed,
    material_label, ordinal, suspicious_coefficient,
)
from paving_plan import display_layout, draw_plan, fit_view, legend, region_on_plan, visible_poses
from paving_quantity import calculate

INK = QColor("#182b40")
MUTED = QColor("#526579")
LINE = QColor("#b4c2ce")
WHITE = QColor("white")
BLACK = QColor("#171717")
COLOR_EVIDENCE = QColor("#795021")
FONT_FAMILY = "맑은 고딕"
LEFT = 30
BODY_TOP = 68
HEADING_HEIGHT = 21
DETAIL_MIN_WIDTHS = (29, 66, 55, 49, 45, 47, 52, 61, 53, 55, 42, 48, 110)
DETAIL_MAX_WIDTHS = (41, 152, 106, 91, 91, 91, 96, 105, 96, 96, 80, 96, 264)
DETAIL_HEADER_HEIGHT = 16
DETAIL_GROUP_LINE = 15
DETAIL_GROUP_GAP = 6
PAVEMENT_ORDER = {name: index for index, name in enumerate(PAVEMENT_TYPES)}
MATERIAL_ORDER = {kind: index for index, kind in enumerate((*KINDS[:2], OTHER_MATERIAL))}


def detail_group(section):
    return section.name.strip(), section.kind


def detail_group_order(group):
    pavement, material = group
    return (PAVEMENT_ORDER.get(pavement, 3 if pavement else 4), pavement.casefold(), pavement,
            MATERIAL_ORDER.get(material, 3), material_label(material).casefold(), material)


def font(size, bold=False):
    result = QFont(FONT_FAMILY)
    result.setPixelSize(size)
    result.setBold(bold)
    return result


def measure(painter, size, bold=False):
    return QFontMetricsF(font(size, bold), painter.device())


def label(painter, rect, value, size=10, bold=False, color=BLACK,
          align=Qt.AlignLeft, shrink=False):
    if shrink:
        while size > 6 and measure(painter, size, bold).horizontalAdvance(value) > rect.width():
            size -= 1
    painter.setFont(font(size, bold))
    painter.setPen(color)
    painter.drawText(rect, int(align | Qt.AlignVCenter | Qt.TextSingleLine), value)


def rule(painter, x1, y1, x2, y2, color=LINE, weight=0.65):
    painter.setPen(QPen(color, weight))
    painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))


def wrapped(painter, value, width, size=10):
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    output = []
    for paragraph in (value or "—").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        layout = QTextLayout(paragraph, font(size), painter.device())
        layout.setTextOption(option)
        layout.beginLayout()
        # Qt uses UTF-16 offsets, including for names with supplementary characters.
        encoded = paragraph.encode("utf-16-le")
        while (line := layout.createLine()).isValid():
            line.setLineWidth(width)
            start = line.textStart() * 2
            end = start + line.textLength() * 2
            output.append(encoded[start:end].decode("utf-16-le").strip())
        layout.endLayout()
        if not paragraph:
            output.append("")
    return output


def default_filename(project):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", project.name.strip()).rstrip(". ")
    return f"포장물량산출서_{name or '공사'}_{project.written.replace('-', '')}.pdf"


class Report:
    def __init__(self, writer, painter, project, calculation):
        self.writer, self.painter, self.project = writer, painter, project
        self.calculation = calculation
        self.width, self.height = writer.width(), writer.height()
        self.body_width = self.width - 2 * LEFT
        self.bottom = self.height - 34
        self.has_deduction = calculation.has_deduction
        self.detail_indexes = tuple(index for index in range(len(HEADERS))
                                    if self.has_deduction or index not in DEDUCTION_COLUMNS)
        self.detail_headers = [detail_header(index, self.has_deduction) for index in self.detail_indexes]
        self.detail_values = [
            section.cells(index, project.coefficients.get(section.kind, ""), calculation.rows[index])
            for index, section in enumerate(project.sections)]
        _, totals = project.totals(calculation)
        length = sum((section.dimensions()[0] for section in project.sections), ZERO)
        self.detail_total = {1: "상세 합계", 3: fixed(length), 11: totals.weight_text()}
        if 0 < totals.weighed < totals.count:
            self.detail_total[12] = totals.weight_label()
        self.columns = self.fit_detail_widths()
        self.y = BODY_TOP
        self.page = 0

    def fit_detail_widths(self):
        normal = measure(self.painter, 9)
        bold = measure(self.painter, 9, True)
        minima, preferred = [], []
        for col, title in zip(self.detail_indexes, self.detail_headers):
            minimum = max(DETAIL_MIN_WIDTHS[col], bold.horizontalAdvance(title) + 10)
            widest = max((normal.horizontalAdvance(line) for row in self.detail_values
                          for line in row[col].splitlines()), default=0)
            widest = max(widest, bold.horizontalAdvance(self.detail_total.get(col, "")))
            minima.append(minimum)
            preferred.append(max(minimum, min(DETAIL_MAX_WIDTHS[col], widest + 12)))
        minimum_total, preferred_total = sum(minima), sum(preferred)
        if minimum_total < self.body_width < preferred_total:
            available = (self.body_width - minimum_total) / (preferred_total - minimum_total)
            return [minimum + (ideal - minimum) * available for minimum, ideal in zip(minima, preferred)]
        return [width * self.body_width / preferred_total for width in preferred]

    def new_page(self):
        if self.page and not self.writer.newPage():
            raise OSError("PDF에 새 페이지를 추가할 수 없습니다.")
        self.page += 1
        p, project = self.painter, self.project
        p.fillRect(QRectF(0, 0, self.width, self.height), WHITE)
        label(p, QRectF(LEFT, 21, self.body_width, 28),
              TITLE, 22 if self.page == 1 else 15, True)
        rule(p, LEFT, 54, self.width - LEFT, 54, BLACK, 1)
        if self.page > 1:
            shown = measure(p, 9).elidedText(project.name, Qt.ElideRight, self.body_width - 55)
            label(p, QRectF(LEFT, 55, self.body_width, 12), shown, 9)
            self.y = BODY_TOP + 5
        else:
            self.y = BODY_TOP
        rule(p, LEFT, self.height - 30, self.width - LEFT, self.height - 30)
        label(p, QRectF(LEFT, self.height - 25, self.body_width, 13),
              f"{self.page} 페이지", 9, False, BLACK, Qt.AlignRight)

    def ensure(self, height):
        if self.y + height > self.bottom:
            self.new_page()

    def heading(self, title, note=""):
        label(self.painter, QRectF(LEFT, self.y, self.body_width, HEADING_HEIGHT), title, 14, True)
        if note:
            label(self.painter, QRectF(LEFT, self.y, self.body_width, HEADING_HEIGHT),
                  note, 9, False, BLACK, Qt.AlignRight)
        self.y += HEADING_HEIGHT

    def project_details(self):
        p, project = self.painter, self.project
        for left, right in ((("공사명", project.name), ("공사번호", project.number)),
                            (("시공사", project.contractor), ("작성일", project.written))):
            widths = (self.body_width * .72, self.body_width * .28)
            x, height = LEFT, 0
            for (title, value), width in zip((left, right), widths):
                if title:
                    lines = wrapped(p, " ".join(value.split()), width - 80, 11)
                    for index, line in enumerate(lines):
                        label(p, QRectF(x + 62, self.y + index * 13, width - 72, 13), line, 11)
                    label(p, QRectF(x, self.y, 60, 13), title, 10, True)
                    height = max(height, len(lines) * 13)
                x += width
            self.y += height + 2

    def diagrams(self, height):
        self.heading("포장구간 평면 개략도", self.project.scale_note())
        painter = self.painter
        plan = QRectF(LEFT, self.y, self.body_width - 136, height)
        key = QRectF(plan.right() + 7, self.y, 129, height)
        painter.fillRect(plan, QColor("#f9fbfc"))
        painter.setPen(QPen(LINE, .65))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(plan)
        poses = display_layout(self.project)
        scale, offset = fit_view(visible_poses(self.project, poses), plan)
        omitted = draw_plan(painter, plan, self.project, poses, scale, offset, self.calculation,
                            size=10, complete_numbers=True)
        entry_top = legend(painter, key, self.project, bottom_reserve=18) + 3
        room = max(0, int((key.height() - entry_top - 44) / 12))
        if self.project.show_dimensions and omitted and room:
            label(painter, QRectF(key.left() + 8, key.top() + entry_top, key.width() - 12, 12),
                  "밀집 구간 길이 × 폭(m)", 8, True)
            for i, index in enumerate(omitted[:room]):
                length, width, _ = self.project.sections[index].dimensions()
                label(painter, QRectF(key.left() + 8, key.top() + entry_top + 12 + i * 12,
                                      key.width() - 12, 12),
                      f"{ordinal(index)}  {fixed(length)} × {fixed(width)}", 8, shrink=True)
            if len(omitted) > room:
                label(painter, QRectF(key.left() + 8, key.top() + entry_top + (room + 1) * 12,
                                      key.width() - 12, 11),
                      "나머지 치수는 상세 산출표 참조", 8, shrink=True)
        if any(region_on_plan(self.project, region) for region in self.calculation.regions):
            evidence = ("겹침 위치: 실축척 사선 표시" if self.project.view_mode == "true"
                        else "공제 구간 번호는 상세표 참조")
            label(painter, QRectF(key.left() + 8, key.bottom() - 15, key.width() - 12, 13),
                  evidence, 9, True, COLOR_EVIDENCE, shrink=True)
        self.y += height + 4

    def table_row(self, cells, height, *, mode="body", columns=None):
        p = self.painter
        x = LEFT
        if mode != "body":
            p.fillRect(QRectF(LEFT, self.y, self.body_width, height),
                       QColor("#eaeaea") if mode == "header" else QColor("#f3f3f3"))
        rule(p, LEFT, self.y, LEFT + self.body_width, self.y)
        indexes = self.detail_indexes if columns is None else range(len(columns))
        for index, column, values in zip(indexes, columns or self.columns, cells):
            center_columns = (0, 1, 2) if columns is None else (0, 2)
            align = Qt.AlignHCenter if mode == "header" or index in center_columns else Qt.AlignLeft
            if mode != "header" and 3 <= index <= 11:
                align = Qt.AlignRight
            for line_no, value in enumerate(values):
                label(p, QRectF(x + 4, self.y + 2 + line_no * 11, column - 8, 11),
                      value, 9, mode != "body", BLACK, align, shrink=True)
            rule(p, x, self.y, x, self.y + height)
            x += column
        rule(p, x, self.y, x, self.y + height)
        self.y += height
        rule(p, LEFT, self.y, LEFT + self.body_width, self.y)

    def detail_group_header(self, title_lines, continued=False):
        for index, line in enumerate(title_lines):
            shown = line + (" (계속)" if continued and index == len(title_lines) - 1 else "")
            label(self.painter, QRectF(LEFT, self.y, self.body_width, DETAIL_GROUP_LINE),
                  shown, 10, True, INK)
            self.y += DETAIL_GROUP_LINE
        self.table_row([[h] for h in self.detail_headers], DETAIL_HEADER_HEIGHT, mode="header")

    def detail_groups(self):
        ordered = sorted(enumerate(self.project.sections), key=lambda item: detail_group_order(detail_group(item[1])))
        groups = []
        for (pavement, material), entries in groupby(ordered, key=lambda item: detail_group(item[1])):
            title = wrapped(self.painter, f"{pavement or '포장구분 미지정'} · {material_label(material)}",
                            self.body_width - 70, 10)
            header_height = len(title) * DETAIL_GROUP_LINE + DETAIL_HEADER_HEIGHT
            rows = self.detail_rows((self.detail_values[i] for i, _ in entries), header_height)
            groups.append((title, header_height, rows))
        if not groups:
            cells = [[""], ["등록된 구간 없음"], *([[""]] * (len(self.detail_indexes) - 2))]
            groups.append(([], DETAIL_HEADER_HEIGHT, [(cells, 15)]))
        return groups

    def detail_rows(self, values, header_height):
        rows = []
        max_lines = max(1, int((self.bottom - BODY_TOP - 5 - HEADING_HEIGHT - header_height - 4) // 11))
        normal = measure(self.painter, 9)
        for cells in values:
            lines = [wrapped(self.painter, cells[col], width - 10, 9)
                     if col in (1, 2, 12) or normal.horizontalAdvance(cells[col]) > width - 8
                     else [cells[col]] for col, width in zip(self.detail_indexes, self.columns)]
            for start in range(0, max(map(len, lines)), max_lines):
                chunk = [values[start:start + max_lines] for values in lines]
                if start:
                    chunk[0], chunk[1] = [cells[0]], ["계속"]
                rows.append((chunk, max(map(len, chunk)) * 11 + 4))
        return rows

    def detail_total_row(self):
        bold = measure(self.painter, 9, True)
        cells = []
        for col, width in zip(self.detail_indexes, self.columns):
            value = self.detail_total.get(col, "")
            cells.append(wrapped(self.painter, value, width - 10, 9)
                         if bold.horizontalAdvance(value) > width - 8 else [value])
        return cells, max(map(len, cells)) * 11 + 6

    def table(self, groups, total, reserve_after=0):
        total_cells, total_height = total
        for group_index, (title, header_height, rows) in enumerate(groups):
            final_group = group_index == len(groups) - 1
            fit = self.bottom - BODY_TOP - 5 - HEADING_HEIGHT - header_height
            last_reserve = min(total_height + reserve_after, max(0, fit - rows[-1][1])) if final_group else 0
            gap = DETAIL_GROUP_GAP if group_index else 0
            preflight = gap + header_height + rows[0][1] + (last_reserve if len(rows) == 1 else 0)
            if not group_index:
                self.ensure(HEADING_HEIGHT + preflight)
                self.heading("상세 산출표")
            elif self.y + preflight > self.bottom:
                self.new_page()
                self.heading("상세 산출표 (계속)")
            else:
                self.y += gap
            self.detail_group_header(title)
            for index, (cells, height) in enumerate(rows):
                reserve = last_reserve if index == len(rows) - 1 else 0
                if self.y + height + reserve > self.bottom:
                    self.new_page()
                    self.heading("상세 산출표 (계속)")
                    self.detail_group_header(title, continued=index > 0)
                self.table_row(cells, height)
        if self.y + total_height > self.bottom:
            self.new_page()
            self.heading("상세 산출표 (계속)")
            self.detail_group_header([])
        self.table_row(total_cells, total_height, mode="total")

    def summary_values(self):
        categories, total = self.project.totals(self.calculation)
        fractions = (.18, .06, .09, .10, .11, .10, .12, .24)
        titles = ("재료", "구간 수", "비중", "총면적(㎡)", "중복공제(㎡)",
                  "순면적(㎡)", "순체적(㎥)", "중량(t)")
        if not self.has_deduction:
            fractions = (.25, .09, .11, .14, .15, .26)
            titles = ("재료", "구간 수", "비중", "면적(㎡)", "체적(㎥)", "중량(t)")
        columns = [self.body_width * value for value in fractions]
        rows = []
        entries = [*categories.items(), ("전체 합계", total)]
        for name, group in entries:
            factor = coefficient_text(self.project.coefficients.get(name, "")) if name in categories else "—"
            weight = group.weight_text()
            if name not in categories:
                weight = f"{group.weight_label()}  {weight}"
            deduction = fixed(-group.deduction) if group.deduction else "0.00"
            extra = (fixed(group.gross, 2), deduction) if self.has_deduction else ()
            values = (material_label(name), f"{group.count:,}", factor, *extra,
                      fixed(group.area, 2), fixed(group.volume, 2), weight)
            cells = [wrapped(self.painter, value, width - 10, 9)
                     if measure(self.painter, 9, True).horizontalAdvance(value) > width - 8 else [value]
                     for value, width in zip(values, columns)]
            rows.append((cells, max(map(len, cells)) * 11 + 3))
        return titles, columns, rows

    def summary(self, summary, preamble):
        titles, columns, rows = summary
        self.ensure(HEADING_HEIGHT + 16 + rows[0][1])
        self.heading("재료별 소계 및 합계")
        self.table_row([[value] for value in titles], 16, mode="header", columns=columns)
        for cells, height in rows:
            if self.y + height > self.bottom:
                self.new_page()
                self.heading("재료별 소계 및 합계 (계속)")
                self.table_row([[value] for value in titles], 16, mode="header", columns=columns)
            self.table_row(cells, height, mode="total", columns=columns)
        for line in preamble:
            self.ensure(12)
            color = COLOR_EVIDENCE if line.startswith(("중복공제", "비중 입력 확인")) else BLACK
            label(self.painter, QRectF(LEFT, self.y + 1, self.body_width, 11), line, 9, color=color)
            self.y += 12

    def notes(self, notes, *, bottom_align=False):
        self.ensure(38)
        if bottom_align:
            self.y = max(self.y, self.bottom - HEADING_HEIGHT - len(notes) * 13)
        self.heading("특기사항")
        for line in notes:
            if self.y + 13 > self.bottom:
                self.new_page()
                self.heading("특기사항 (계속)")
            label(self.painter, QRectF(LEFT, self.y, self.body_width, 13), line, 9)
            self.y += 13

    def render(self):
        self.new_page()
        self.project_details()
        preamble = []
        regions = [region for region in self.calculation.regions if region_on_plan(self.project, region)]
        if regions:
            pairs = "  |  ".join(f"{'/'.join(ordinal(row) for row in r.members[:5])}번"
                                 f"{' 등' if len(r.members) > 5 else ''} {fixed(r.area, 2)} ㎡"
                                 f" → {ordinal(r.owner)}번" for r in regions[:5])
            extra = f" 외 {len(regions) - 5}건 · 상세표 참조" if len(regions) > 5 else ""
            preamble += wrapped(self.painter, f"중복공제 귀속 · {pairs}{extra}",
                                self.body_width, 9)
        check = [f"{material_label(kind)} {value} (기본값 {DEFAULT_COEFFICIENTS[kind]})"
                 for kind, value in self.project.coefficients.items() if suspicious_coefficient(kind, value)]
        if check:
            preamble += wrapped(self.painter, "비중 입력 확인 · " + " / ".join(check), self.body_width, 9)
        groups = self.detail_groups()
        detail_total = self.detail_total_row()
        summary = self.summary_values()
        notes = wrapped(self.painter, self.project.note, self.body_width, 9)
        table_height = (HEADING_HEIGHT + sum(header + sum(height for _, height in rows)
                                            for _, header, rows in groups)
                        + (len(groups) - 1) * DETAIL_GROUP_GAP + detail_total[1])
        summary_height = HEADING_HEIGHT + 16 + sum(height for _, height in summary[2]) + 12 * len(preamble)
        notes_height = max(38, HEADING_HEIGHT + 13 * len(notes))
        plan_header = HEADING_HEIGHT + 4
        free = self.bottom - self.y - plan_header - table_height - summary_height - notes_height
        if free >= 125:
            self.diagrams(min(247, free))
            self.table(groups, detail_total)
            self.summary(summary, preamble)
            self.notes(notes, bottom_align=True)
        else:
            self.diagrams(min(314, self.bottom - self.y - plan_header - min(summary_height, 210)))
            self.summary(summary, preamble)
            self.new_page()
            self.table(groups, detail_total, reserve_after=min(72, notes_height))
            self.notes(notes, bottom_align=True)


def write_pdf(path, project):
    project.validate()
    project.initialize_layout()
    calculation = calculate(project)
    if calculation.pending:
        raise ValueError("두께가 다른 중복 영역의 귀속을 선택한 후 PDF를 만들 수 있습니다.")
    path = Path(path)
    with TemporaryDirectory(dir=path.parent) as folder:
        temporary = Path(folder) / "report.pdf"
        writer = QPdfWriter(str(temporary))
        writer.setResolution(72)
        writer.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Landscape,
                                          QMarginsF(0, 0, 0, 0), QPageLayout.Point))
        writer.setTitle(TITLE)
        writer.setCreator(TITLE)
        painter = QPainter()
        if not painter.begin(writer):
            raise OSError("PDF 파일을 만들 수 없습니다.")
        try:
            Report(writer, painter, project, calculation).render()
        finally:
            finished = painter.end()
        del writer
        if not finished or temporary.stat().st_size == 0:
            raise OSError("PDF 쓰기를 완료할 수 없습니다.")
        temporary.replace(path)
