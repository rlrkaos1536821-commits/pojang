"""Dialogs for project coefficients and drawing styles."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout,
    QGroupBox, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from paving_data import (
    DEFAULT_COEFFICIENTS, KINDS, PATTERNS, dimension, fixed, material_label, numeric_input, ordinal,
    suspicious_coefficient, validate_coefficients,
)


def footer(dialog, layout):
    buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
    buttons.button(QDialogButtonBox.Save).setText("적용")
    buttons.button(QDialogButtonBox.Cancel).setText("취소")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)


class NumberEdit(QLineEdit):
    def __init__(self, value=""):
        super().__init__()
        self.raw = ""
        self.textEdited.connect(lambda text: setattr(self, "raw", numeric_input(text)))
        self.setText(value)

    def setText(self, value):
        self.raw = numeric_input(value)
        self.display_value()

    def display_value(self):
        value = dimension(self.raw)
        super().setText(fixed(value) if value is not None else self.raw)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        super().setText(self.raw)
        self.selectAll()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.display_value()


class CoefficientDialog(QDialog):
    def __init__(self, values, defaults, parent, materials=KINDS):
        super().__init__(parent)
        self.setWindowTitle("재료 설정 · 새 공사 기본값" if defaults else "재료 설정 · 현재 공사")
        layout = QVBoxLayout(self)
        message = ("새로 등록하는 공사에 적용됩니다." if defaults else
                   "현재 공사의 계수입니다. 공사를 저장하면 이 값으로 중량을 재현합니다.")
        layout.addWidget(QLabel(message))
        form = QFormLayout()
        self.edits = {}
        layout.addWidget(QLabel("중량(t) = 순체적(㎥) × 비중(t/㎥ 상당값)"))
        self.defaults = defaults
        for kind in materials:
            edit = NumberEdit(values.get(kind, ""))
            edit.setPlaceholderText("미설정")
            edit.setAccessibleName(f"{material_label(kind)} 비중")
            self.edits[kind] = edit
            form.addRow(f"{material_label(kind)} 비중", edit)
            base = DEFAULT_COEFFICIENTS.get(kind)
            if base:
                hint = QLabel()
                reset = QPushButton(f"기본값 {base} 적용")
                reset.clicked.connect(lambda _, edit=edit, base=base: edit.setText(base))
                form.addRow(hint, reset)
                def show_check(value, kind=kind, base=base, hint=hint):
                    check = suspicious_coefficient(kind, value)
                    hint.setText(f"입력 확인 · 입력값 {fixed(dimension(value))} / 기본값 {base}" if check else f"기본값 {base}")
                    hint.setObjectName("error" if check else "muted")
                    hint.style().unpolish(hint)
                    hint.style().polish(hint)
                edit.textChanged.connect(show_check)
                show_check(edit.text())
        layout.addLayout(form)
        footer(self, layout)

    def coefficients(self):
        return {kind: edit.raw for kind, edit in self.edits.items() if self.defaults or edit.raw}

    def accept(self):
        try:
            validate_coefficients(self.coefficients())
        except ValueError as error:
            QMessageBox.warning(self, "비중 확인", str(error))
            return
        super().accept()


class ColorButton(QPushButton):
    def __init__(self, value, fallback=None):
        super().__init__()
        self.value = value
        self.fallback = fallback
        self.refresh()
        self.clicked.connect(self.choose)

    def refresh(self):
        if self.value:
            foreground = "#ffffff" if QColor(self.value).lightness() < 125 else "#192b3c"
            self.setStyleSheet(f"background-color: {self.value}; color: {foreground};")
        else:
            self.setStyleSheet("")
        self.setText(self.value or "재료 색상")

    def choose(self):
        color = QColorDialog.getColor(QColor(self.value or self.fallback), self, "색상 선택")
        if color.isValid():
            self.value = color.name()
            self.refresh()

    def reset(self):
        self.value = ""
        self.refresh()


class StyleDialog(QDialog):
    def __init__(self, project, parent):
        super().__init__(parent)
        self.setWindowTitle("도면 스타일")
        self.resize(520, 475)
        layout = QVBoxLayout(self)
        self.mode = QComboBox()
        self.mode.addItem("재료별 표시", "material")
        self.mode.addItem("구간별 표시", "section")
        self.mode.setCurrentIndex(self.mode.findData(project.style_mode))
        layout.addWidget(self.mode)
        material = QGroupBox("재료 설정")
        grid = QGridLayout(material)
        for index, title in enumerate(("재료", "채움색", "테두리색", "채움 패턴")):
            grid.addWidget(QLabel(title), 0, index)
        self.materials = {}
        for i, kind in enumerate(project.material_names(), 1):
            default_fill, default_border, pattern_name = project.material_style(kind)
            fill, border, pattern = ColorButton(default_fill), ColorButton(default_border), QComboBox()
            pattern.addItems(PATTERNS)
            pattern.setCurrentText(pattern_name)
            self.materials[kind] = (fill, border, pattern)
            for col, widget in enumerate((QLabel(material_label(kind)), fill, border, pattern)):
                grid.addWidget(widget, i, col)
        layout.addWidget(material)
        self.by_section = QGroupBox("구간별 채움색")
        group = QVBoxLayout(self.by_section)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        rows = QWidget()
        form = QGridLayout(rows)
        self.sections = []
        for index, section in enumerate(project.sections):
            color = ColorButton(section.color, project.material_style(section.kind)[0])
            title = QLabel(f"{ordinal(index)}  {section.name[:32]}  ·  {material_label(section.kind)}")
            title.setTextFormat(Qt.PlainText)
            clear = QPushButton("재료 색으로")
            clear.clicked.connect(color.reset)
            form.addWidget(title, index, 0)
            form.addWidget(color, index, 1)
            form.addWidget(clear, index, 2)
            self.sections.append(color)
        if not project.sections:
            form.addWidget(QLabel("등록된 구간이 없습니다."), 0, 0)
        form.setRowStretch(len(project.sections) + 1, 1)
        scroll.setWidget(rows)
        group.addWidget(scroll)
        layout.addWidget(self.by_section, 1)
        self.mode.currentIndexChanged.connect(self.apply_mode)
        self.apply_mode()
        footer(self, layout)

    def apply_mode(self):
        self.by_section.setEnabled(self.mode.currentData() == "section")

    def styles(self):
        return {kind: (fill.value, border.value, pattern.currentText())
                for kind, (fill, border, pattern) in self.materials.items()}


class OwnershipDialog(QDialog):
    def __init__(self, project, calculation, parent):
        super().__init__(parent)
        self.setWindowTitle("중복공제 귀속")
        self.resize(645, 420)
        self.regions = {}
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("각 중복 영역을 한 구간에 합산합니다. 두께가 다른 영역은 귀속을 직접 선택하세요."))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        form = QFormLayout(body)
        for region in calculation.regions:
            combo = QComboBox()
            if region.pending:
                combo.addItem("두께 확인 후 귀속 선택", "")
            for row in region.members:
                section = project.sections[row]
                combo.addItem(f"{ordinal(row)}번 · {section.name[:22]} · 두께 {fixed(dimension(section.depth))} m", section.uid)
            if not region.pending:
                combo.setCurrentIndex(combo.findData(project.sections[region.owner].uid))
            numbers = " / ".join(ordinal(row) for row in region.members)
            form.addRow(f"{numbers}번 · {fixed(region.area, 2)} ㎡", combo)
            self.regions[region.key] = (combo, region, project.sections[region.owner].uid)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        footer(self, layout)

    def changes(self):
        return {key: (combo.currentData(), True) for key, (combo, region, original) in self.regions.items()
                if combo.currentData() and (region.pending or combo.currentData() != original)}
