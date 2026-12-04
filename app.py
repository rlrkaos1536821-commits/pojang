"""Windows desktop editor for pipework pavement quantities."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import argparse
import sqlite3
import sys
from uuid import uuid4

from PySide6.QtCore import (
    QAbstractTableModel, QBuffer, QDate, QEvent, QIODevice, QItemSelection, QItemSelectionModel,
    QLockFile, QModelIndex, QPointF, QRectF, QSignalBlocker,
    QStandardPaths, QTimer, Qt, QUrl,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QKeySequence, QPainter, QShortcut
from PySide6.QtPdf import QPdfDocument
from PySide6.QtPdfWidgets import QPdfView
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDateEdit, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QStyledItemDelegate, QTableView, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from paving_data import (
    DEDUCTION_COLUMNS, DIMENSION_ERROR, DUPLICATE_NOTE, FIELDS, HEADERS, KINDS, PAVEMENT_TYPES, PROJECT_NOTE_LIMIT,
    DEFAULT_COEFFICIENTS, MATERIAL_NAME_LIMIT, OTHER_MATERIAL, PLAN_VISIBILITY_COLUMN, SECTION_NAME_LIMIT, SECTION_NOTE_LIMIT,
    TITLE, Project, Section, Store, detail_header, dimension, fixed, material_key, material_label, numeric_input,
    ordinal, suspicious_coefficient, valid_material_name,
)
from paving_plan import PlanCanvas, center, legend, region_on_plan, report_pose, separating_moves
from paving_quantity import RowAmount
from paving_report import FONT_FAMILY, default_filename, write_pdf
from paving_settings import CoefficientDialog, NumberEdit, OwnershipDialog, StyleDialog

DISPLAY = Qt.ItemDataRole.DisplayRole
EDIT = Qt.ItemDataRole.EditRole
ROW_FIELDS = (None, "name", "kind", "length", "width", "depth", None, None, None, None, None, None, "note")
PLAN_VISIBILITY_WIDTH = 106
DIMS = (3, 4, 5)
HANDLED = (OSError, ValueError, sqlite3.Error)

STYLE = """
QMainWindow, QDialog, QScrollArea, QWidget#editor { background: #f3f6f8; }
QWidget { color: #182b40; }
QWidget#masthead { background: #172b3d; }
QWidget#masthead QLabel { color: white; }
QWidget#masthead QLabel#caption { color: #a9c4cf; }
QFrame#panel { background: white; border: 1px solid #d7e0e6; border-radius: 9px; }
QLabel#heading { font-size: 17px; font-weight: bold; }
QLabel#muted { color: #4d6272; }
QLabel#total { color: #115e65; font-size: 17px; font-weight: bold; }
QLabel#error { color: #9c2631; }
QPushButton { background: white; border: 1px solid #c4d2da; border-radius: 5px;
              padding: 6px 11px; min-height: 21px; }
QPushButton:hover { background: #eaf3f3; border-color: #5d8a90; }
QPushButton:focus { border: 1px solid #11717a; }
QPushButton#primary { background: #16676e; border-color: #16676e; color: white; font-weight: bold; }
QPushButton#primary:hover { background: #10535a; }
QPushButton#planAdd { background: #16676e; border: 1px solid #16676e; border-radius: 18px;
                     color: white; font-size: 25px; font-weight: bold; padding: 0; }
QPushButton#planAdd:hover { background: #10535a; }
QPushButton#danger { color: #9c2631; }
QPushButton:disabled { color: #82919d; border-color: #dce4e8; background: #f2f5f6; }
QLineEdit, QDateEdit, QTextEdit, QComboBox, QSpinBox { background: white; border: 1px solid #c8d5de;
              border-radius: 4px; padding: 5px 7px; selection-background-color: #16676e; }
QLineEdit:focus, QDateEdit:focus, QTextEdit:focus, QComboBox:focus { border: 1px solid #11717a; }
QLineEdit[invalid="true"] { border-color: #b33a42; background: #fff0f0; color: #86232a; }
QTableView { background: white; alternate-background-color: #f6f9fa; border: 1px solid #d7e0e6;
             gridline-color: #dfe7ec; selection-background-color: #d9eeed; selection-color: #172b3d; }
QHeaderView::section { padding: 7px 5px; background: #e7eef2; color: #263d4f;
                       border: 0; border-right: 1px solid #d7e0e6; font-weight: bold; }
QListWidget { background: white; border: 0; }
QStatusBar { background: #e5edf1; color: #354b5d; }
"""


def label(text, style=None):
    result = QLabel(text)
    result.setTextFormat(Qt.PlainText)
    if style:
        result.setObjectName(style)
    return result


def button(text, action, style=None):
    result = QPushButton(text)
    result.clicked.connect(action)
    if style:
        result.setObjectName(style)
    return result


def panel(title=None):
    frame = QFrame()
    frame.setObjectName("panel")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(16, 12, 16, 13)
    layout.setSpacing(8)
    if title:
        layout.addWidget(label(title, "heading"))
    return frame, layout


class SectionModel(QAbstractTableModel):
    def __init__(self, window):
        super().__init__(window)
        self.window = window

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.window.project.sections)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADERS) + 1

    def headerData(self, section, orientation, role=DISPLAY):
        if role == DISPLAY and orientation == Qt.Horizontal:
            if section == PLAN_VISIBILITY_COLUMN:
                return "개략도 표시"
            return detail_header(section, self.window.plan.calculation.has_deduction)
        return None

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid():
            if index.column() == PLAN_VISIBILITY_COLUMN:
                flags |= Qt.ItemIsUserCheckable
            elif ROW_FIELDS[index.column()] is not None:
                flags |= Qt.ItemIsEditable
        return flags

    def data(self, index, role=DISPLAY):
        if not index.isValid():
            return None
        section = self.window.project.sections[index.row()]
        col = index.column()
        if col == PLAN_VISIBILITY_COLUMN:
            if role == Qt.CheckStateRole:
                return Qt.Checked if section.show_on_plan else Qt.Unchecked
            if role == DISPLAY:
                return "표시" if section.show_on_plan else "숨김"
            if role == Qt.ToolTipRole:
                return "체크를 끄면 화면과 PDF 개략도에서 숨깁니다. 산출표와 물량은 유지됩니다."
            return None
        key = ROW_FIELDS[col]
        raw = getattr(section, key) if key else ""
        invalid = col in DIMS and dimension(raw) is None
        factor = self.window.project.coefficients.get(section.kind, "")
        suspicious = col == 10 and suspicious_coefficient(section.kind, factor)
        rows = self.window.plan.calculation.rows
        quantity = rows[index.row()] if index.row() < len(rows) else RowAmount()
        if role == EDIT:
            return raw
        if role == DISPLAY:
            if invalid:
                return raw or "—"
            value = section.cells(index.row(), factor, quantity)[col]
            return f"{value} ⚠" if suspicious else value
        if role == Qt.TextAlignmentRole:
            if 3 <= col <= 11:
                return Qt.AlignRight | Qt.AlignVCenter
            if col in (0, 1, 2):
                return Qt.AlignCenter
        if role == Qt.BackgroundRole and invalid:
            return QColor("#ffe0e0")
        if role == Qt.ForegroundRole and invalid:
            return QColor("#9c2631")
        if role == Qt.BackgroundRole and suspicious:
            return QColor("#fff0cc")
        if role == Qt.ToolTipRole:
            if suspicious:
                return f"입력 확인 · 저장값 {factor} / 재료 기본값 {DEFAULT_COEFFICIENTS[section.kind]}"
            return DIMENSION_ERROR if invalid else section.cells(index.row(), factor, quantity)[col]
        return None

    def change(self, index, value, remember=True):
        section = self.window.project.sections[index.row()]
        key = ROW_FIELDS[index.column()]
        if key == "kind":
            value = material_key(value)
            if not valid_material_name(value):
                return
        if index.column() in DIMS:
            value = numeric_input(value)
        if key is not None and getattr(section, key) != value:
            if remember:
                self.window.remember_plan()
            if index.column() in (3, 4):
                self.window.plan.pin_report_layout()
            setattr(section, key, value)
            self.window.section_changed(index.row())

    def setData(self, index, value, role=EDIT):
        if not index.isValid():
            return False
        if index.column() == PLAN_VISIBILITY_COLUMN:
            if role != Qt.CheckStateRole or self.window.plan.dragging:
                return False
            section = self.window.project.sections[index.row()]
            show = Qt.CheckState(value) == Qt.Checked
            if section.show_on_plan != show:
                self.window.remember_plan()
                section.show_on_plan = show
                self.window.refresh_plan(False)
                self.window.mark_dirty()
                self.dataChanged.emit(index, index, [DISPLAY, Qt.CheckStateRole])
            return True
        if role != EDIT:
            return False
        self.change(index, value)
        self.dataChanged.emit(index, index)
        return True


class CellEditor(QStyledItemDelegate):
    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.column() in DIMS and dimension(index.data(EDIT)) is None:
            rect = option.rect.adjusted(1, option.rect.height() - 3, -1, -1)
            painter.fillRect(rect, QColor("#b33a42"))

    def createEditor(self, parent, option, index):
        model = index.model()
        col = index.column()
        if col in (1, 2):
            editor = QComboBox(parent)
            editor.setEditable(True)
            editor.setInsertPolicy(QComboBox.NoInsert)
            editor.setCompleter(None)
            editor.lineEdit().setAlignment(Qt.AlignCenter)
            if col == 1:
                editor.addItems(PAVEMENT_TYPES)
                editor.lineEdit().setMaxLength(SECTION_NAME_LIMIT)
                editor.lineEdit().textEdited.connect(lambda value: self.live(editor, model, index, value))
            else:
                kinds = model.window.project.material_names()
                editor.addItems(list(dict.fromkeys((*map(material_label, kinds), OTHER_MATERIAL))))
                editor.lineEdit().setMaxLength(MATERIAL_NAME_LIMIT)
            editor.lineEdit().setPlaceholderText("기타는 직접 입력")
            editor.setToolTip("목록에서 선택하거나 기타 항목을 직접 입력하세요.")
            editor.activated.connect(lambda option: self.choose_option(editor, model, index, editor.itemText(option)))
        else:
            editor = QLineEdit(parent)
            editor.setMaxLength(SECTION_NOTE_LIMIT)
            if col in DIMS:
                editor.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            editor.textEdited.connect(lambda value: self.live(editor, model, index, value))
        return editor

    def choose_option(self, editor, model, index, value):
        if value == OTHER_MATERIAL:
            editor.lineEdit().selectAll()
        elif index.column() == 1:
            self.live(editor, model, index, value)
        else:
            self.live(editor, model, index, material_key(value))

    @staticmethod
    def live(editor, model, index, value):
        if index.data(EDIT) != value:
            model.change(index, value, remember=not editor.property("undoRecorded"))
            editor.setProperty("undoRecorded", True)
        if index.column() in DIMS:
            CellEditor.validate_editor(editor, value)

    @staticmethod
    def validate_editor(editor, value):
        invalid = dimension(value) is None
        editor.setToolTip(DIMENSION_ERROR if invalid else "")
        if editor.property("invalid") != invalid:
            editor.setProperty("invalid", invalid)
            editor.style().unpolish(editor)
            editor.style().polish(editor)

    def setEditorData(self, editor, index):
        raw = index.data(EDIT)
        if index.column() in (1, 2):
            value = material_label(raw) if index.column() == 2 else raw
            editor.setCurrentIndex(editor.findText(value))
            editor.setEditText(value)
            editor.lineEdit().selectAll()
        else:
            editor.setText(raw)
            editor.selectAll()
            if index.column() in DIMS:
                self.validate_editor(editor, raw)

    def setModelData(self, editor, model, index):
        if index.column() in (1, 2):
            value = editor.currentText().strip()
        else:
            value = editor.text()
        model.setData(index, value)


class PlanLegend(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.setFixedWidth(136)
        self.setAccessibleName("재료 범례")

    def paintEvent(self, event):
        painter = QPainter(self)
        legend(painter, QRectF(self.rect()), self.window.project, size=12)


class PdfPreview(QDialog):
    def __init__(self, path, save, parent):
        super().__init__(parent)
        self.setWindowTitle("PDF 미리보기")
        self.resize(1080, 790)
        self.document = QPdfDocument(self)
        self.buffer = QBuffer(self)
        self.buffer.setData(Path(path).read_bytes())
        self.buffer.open(QIODevice.ReadOnly)
        self.document.load(self.buffer)
        error = self.document.error()
        if error != QPdfDocument.Error.None_:
            raise OSError(f"PDF 미리보기를 열 수 없습니다. ({error.name})")
        self.view = QPdfView(self)
        self.view.setDocument(self.document)
        self.view.setPageMode(QPdfView.PageMode.SinglePage)
        self.view.setZoomMode(QPdfView.ZoomMode.FitInView)
        navigator = self.view.pageNavigator()
        page = QSpinBox()
        page.setRange(1, self.document.pageCount())
        page.setSuffix(f" / {self.document.pageCount()} 페이지")
        page.valueChanged.connect(lambda value: navigator.jump(value - 1, navigator.currentLocation()))
        navigator.currentPageChanged.connect(lambda value: page.setValue(value + 1))
        toolbar = QHBoxLayout()
        toolbar.addWidget(button("이전", lambda: page.setValue(page.value() - 1)))
        toolbar.addWidget(page)
        toolbar.addWidget(button("다음", lambda: page.setValue(page.value() + 1)))
        toolbar.addSpacing(14)
        toolbar.addWidget(button("축소", lambda: self.zoom(1 / 1.25)))
        toolbar.addWidget(button("확대", lambda: self.zoom(1.25)))
        toolbar.addWidget(button("페이지 맞춤", lambda: self.view.setZoomMode(QPdfView.ZoomMode.FitInView)))
        toolbar.addStretch()
        toolbar.addWidget(button("PDF 저장", save, "primary"))
        toolbar.addWidget(button("닫기", self.accept))
        layout = QVBoxLayout(self)
        layout.addLayout(toolbar)
        layout.addWidget(self.view, 1)

    def zoom(self, factor):
        current = self.view.zoomFactor()
        self.view.setZoomMode(QPdfView.ZoomMode.Custom)
        self.view.setZoomFactor(max(0.2, min(6, current * factor)))


class MainWindow(QMainWindow):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.detail_width_overrides = store.detail_widths()
        self.adjusting_detail_widths = False
        self.project = Project()
        self.dirty = False
        self.loading = False
        self.plan_history = []
        self.plan_layout_pending = False
        self.plan_scroll_pending = False
        self.syncing_selection = False
        self.last_section_input = Section(name="표층", length="1", width="1", depth="0.05")
        self.placing_sections = []
        self.placing_poses = []
        self.setMinimumSize(1000, 680)
        self.resize(1290, 900)
        self.setWindowTitle(TITLE)
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        masthead = QWidget()
        masthead.setObjectName("masthead")
        brand = QHBoxLayout(masthead)
        brand.setContentsMargins(24, 13, 24, 13)
        title = label(TITLE)
        title.setFont(QFont(FONT_FAMILY, 17, QFont.Bold))
        brand.addWidget(title)
        brand.addStretch()
        subtitle = label("도시가스 배관공사")
        subtitle.setObjectName("caption")
        brand.addWidget(subtitle)
        root.addWidget(masthead)
        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)
        self.list_page = self.make_list()
        self.edit_page = self.make_editor()
        self.pages.addWidget(self.list_page)
        self.pages.addWidget(self.edit_page)
        self.setCentralWidget(central)
        self.save_shortcut = QShortcut(QKeySequence.Save, self)
        self.save_shortcut.activated.connect(lambda: self.save_project() if self.is_editing() else None)
        self.refresh_projects()
        self.statusBar().showMessage("준비")

    def make_list(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 19, 24, 16)
        frame, box = panel()
        toolbar = QHBoxLayout()
        toolbar.addWidget(label("공사 목록", "heading"))
        toolbar.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("공사명 또는 공사번호 검색")
        self.search.setAccessibleName("공사명 또는 공사번호 검색")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(270)
        self.search.textChanged.connect(self.refresh_projects)
        toolbar.addWidget(self.search)
        toolbar.addWidget(button("재료 설정", lambda: self.edit_coefficients(defaults=True)))
        toolbar.addWidget(button("+ 새 공사", self.new_project, "primary"))
        box.addLayout(toolbar)
        self.projects = QTableWidget(0, 5)
        self.projects.setHorizontalHeaderLabels(("공사명", "공사번호", "시공사", "구간 수", "최근 수정"))
        self.projects.verticalHeader().hide()
        self.projects.verticalHeader().setDefaultSectionSize(35)
        self.projects.setAlternatingRowColors(True)
        self.projects.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.projects.setSelectionMode(QAbstractItemView.SingleSelection)
        self.projects.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.projects.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.projects.cellDoubleClicked.connect(lambda *_: self.open_selected())
        self.projects.itemSelectionChanged.connect(self.update_list_actions)
        box.addWidget(self.projects, 1)
        actions = QHBoxLayout()
        self.list_count = label("", "muted")
        actions.addWidget(self.list_count)
        actions.addStretch()
        self.open_btn = button("열기", self.open_selected)
        self.copy_btn = button("복제", lambda: self.open_selected(copy=True))
        self.delete_btn = button("삭제", self.delete_selected, "danger")
        for control in (self.open_btn, self.copy_btn, self.delete_btn):
            actions.addWidget(control)
        box.addLayout(actions)
        layout.addWidget(frame, 1)
        storage, box = panel("데이터 저장 위치")
        row = QHBoxLayout()
        path = label(str(self.store.path.parent), "muted")
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        path.setWordWrap(True)
        row.addWidget(path, 1)
        row.addWidget(button("폴더 열기", self.open_folder))
        row.addWidget(button("DB 백업", self.backup))
        row.addWidget(button("백업 복원", self.restore))
        box.addLayout(row)
        layout.addWidget(storage)
        return page

    def make_editor(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(21, 12, 21, 8)
        bar = QHBoxLayout()
        bar.addWidget(button("‹ 공사 목록", self.return_to_list))
        self.editor_title = label("", "heading")
        bar.addWidget(self.editor_title, 1)
        self.editor_state = label("", "muted")
        bar.addWidget(self.editor_state)
        bar.addWidget(button("저장", self.save_project, "primary"))
        bar.addWidget(button("PDF 미리보기", self.preview))
        bar.addWidget(button("PDF 저장", self.save_pdf))
        layout.addLayout(bar)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        scroll.setFrameShape(QFrame.NoFrame)
        self.editor_scroll = scroll
        body = QWidget()
        body.setObjectName("editor")
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 2, 2, 3)
        content.setSpacing(10)
        content.addWidget(self.make_details())
        content.addWidget(self.make_diagrams())
        content.addWidget(self.make_table())
        content.addStretch()
        scroll.setWidget(body)
        layout.addWidget(scroll)
        return page

    def make_details(self):
        frame, box = panel("공사 기본정보")
        grid = QGridLayout()
        grid.setHorizontalSpacing(9)
        grid.setVerticalSpacing(6)
        self.fields = {}
        for key, field_row, col in (("name", 0, 0), ("number", 0, 2), ("contractor", 1, 0)):
            title, max_length = FIELDS[key]
            edit = QLineEdit()
            edit.setMaxLength(max_length)
            edit.setAccessibleName(title)
            edit.textChanged.connect(lambda value, key=key: self.field_changed(key, value))
            grid.addWidget(label(title + (" *" if key == "name" else "")), field_row, col)
            grid.addWidget(edit, field_row, col + 1)
            self.fields[key] = edit
        self.written = QDateEdit(calendarPopup=True)
        self.written.setDisplayFormat("yyyy-MM-dd")
        self.written.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        self.written.setAccessibleName("작성일")
        self.written.dateChanged.connect(lambda value: self.field_changed("written", value.toString(Qt.ISODate)))
        grid.addWidget(label("작성일"), 0, 4)
        grid.addWidget(self.written, 0, 5)
        self.note = QTextEdit()
        self.note.setAcceptRichText(False)
        self.note.setAccessibleName("특기사항")
        self.note.setPlaceholderText(f"특기사항 ({PROJECT_NOTE_LIMIT}자 이내)")
        self.note.setFixedHeight(48)
        self.note.textChanged.connect(lambda: self.field_changed("note", self.note.toPlainText()))
        grid.addWidget(label("특기사항"), 2, 0)
        grid.addWidget(self.note, 2, 1, 1, 5)
        grid.setColumnStretch(1, 4)
        grid.setColumnStretch(3, 2)
        box.addLayout(grid)
        return frame

    def make_diagrams(self):
        frame, box = panel()
        head = QHBoxLayout()
        head.addWidget(label("포장구간 개략도", "heading"))
        head.addStretch()
        self.scale_caption = label(self.project.scale_note(), "muted")
        head.addWidget(self.scale_caption)
        box.addLayout(head)
        views = QHBoxLayout()
        views.addWidget(label("보기 방식"))
        self.view_mode = QComboBox()
        self.view_mode.addItem("보고용", "report")
        self.view_mode.addItem("실축척", "true")
        self.view_mode.currentIndexChanged.connect(self.change_view)
        views.addWidget(self.view_mode)
        views.addWidget(label("길이 표시 비율"))
        self.compression = QSpinBox()
        self.compression.setRange(5, 100)
        self.compression.setValue(35)
        self.compression.setSuffix(" %")
        self.compression.setKeyboardTracking(False)
        self.compression.valueChanged.connect(self.change_view)
        views.addWidget(self.compression)
        views.addSpacing(12)
        views.addWidget(label("크기 조절"))
        self.resize_mode = QComboBox()
        self.resize_mode.addItem("실치수 연동", False)
        self.resize_mode.addItem("도면만 조정", True)
        self.resize_mode.currentIndexChanged.connect(self.change_resize_mode)
        views.addWidget(self.resize_mode)
        self.reset_size = button("표시 크기 초기화", self.reset_display)
        views.addWidget(self.reset_size)
        self.dimension_toggle = button("치수 숨기기", self.toggle_plan_dimensions)
        views.addWidget(self.dimension_toggle)
        views.addStretch()
        box.addLayout(views)
        controls = QHBoxLayout()
        self.plan = PlanCanvas(self.project)
        self.plan.selectionChanged.connect(self.sync_plan_selection)
        self.plan.editStarted.connect(self.remember_plan)
        self.plan.edited.connect(self.plan_edited)
        self.plan.gestureFinished.connect(self.finish_plan_gesture)
        self.plan.editRequested.connect(self.open_quick_edit)
        self.plan.deleteRequested.connect(self.remove_plan_selection)
        self.plan.contextRequested.connect(self.plan_menu)
        self.plan.placementRequested.connect(self.place_sections)
        for text, action in (("확대", lambda: self.plan.zoom(1.25)),
                             ("축소", lambda: self.plan.zoom(.8)), ("전체 보기", self.plan.fit)):
            controls.addWidget(button(text, action))
        self.snap_switch = QCheckBox("스냅")
        self.snap_switch.setChecked(True)
        self.snap_switch.toggled.connect(lambda checked: setattr(self.plan, "snap", checked))
        controls.addWidget(self.snap_switch)
        self.undo_btn = button("실행 취소", self.undo_plan)
        self.undo_btn.setEnabled(False)
        controls.addWidget(self.undo_btn)
        self.plan_undo = QShortcut(QKeySequence.Undo, self.plan)
        self.plan_undo.setContext(Qt.WidgetShortcut)
        self.plan_undo.activated.connect(self.undo_plan)
        controls.addStretch()
        self.turn_left = button("↶ 90°", lambda: self.rotate_plan(-90))
        self.turn_right = button("↷ 90°", lambda: self.rotate_plan(90))
        controls.addWidget(self.turn_left)
        controls.addWidget(self.turn_right)
        self.angle = QDoubleSpinBox()
        self.angle.setRange(-360, 360)
        self.angle.setDecimals(3)
        self.angle.setSuffix(" °")
        self.angle.setAccessibleName("선택 구간 회전각")
        self.angle.editingFinished.connect(self.apply_angle)
        controls.addWidget(label("회전각"))
        controls.addWidget(self.angle)
        controls.addWidget(button("도면 스타일", self.edit_style))
        box.addLayout(controls)
        tools = QHBoxLayout()
        self.range_button = button("범위 선택", lambda checked: self.set_plan_mode("range" if checked else "move"))
        self.pan_button = button("화면 이동", lambda checked: self.set_plan_mode("pan" if checked else "move"))
        for tool in (self.range_button, self.pan_button):
            tool.setCheckable(True)
            tools.addWidget(tool)
        tools.addWidget(button("전체 선택", self.plan.select_all))
        self.plan_add = button("+", self.add_plan_section, "planAdd")
        self.plan_add.setFixedSize(36, 36)
        self.plan_add.setAccessibleName("구간 자동 추가")
        self.plan_add.setToolTip("빈 공간에 표층 구간 추가 · 두께 0.05 m")
        tools.addWidget(self.plan_add)
        self.plan_copy = button("선택 복제", self.copy_plan_selection)
        self.plan_delete = button("선택 삭제", self.remove_plan_selection, "danger")
        for tool in (self.plan_copy, self.plan_delete):
            tool.setEnabled(False)
            tools.addWidget(tool)
        tools.addStretch()
        self.plan_selection_label = label("0개 구간 선택", "muted")
        tools.addWidget(self.plan_selection_label)
        box.addLayout(tools)
        view = QHBoxLayout()
        view.addWidget(self.plan, 1)
        self.plan_legend = PlanLegend(self)
        view.addWidget(self.plan_legend)
        view.addWidget(self.make_quick_panel())
        box.addLayout(view)
        self.overlap_note = label("", "error")
        self.overlap_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.overlap_note.setFixedHeight(self.overlap_note.fontMetrics().height() + 5)
        policy = self.overlap_note.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.overlap_note.setSizePolicy(policy)
        self.overlap_note.hide()
        box.addWidget(self.overlap_note)
        self.owner_btn = button("중복공제 귀속", self.edit_ownership)
        policy = self.owner_btn.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.owner_btn.setSizePolicy(policy)
        owner_actions = QHBoxLayout()
        owner_actions.addWidget(self.owner_btn)
        owner_actions.addStretch()
        box.addLayout(owner_actions)
        self.plan_instruction = label("도형 더블클릭: 편집  ·  가운데 버튼: 화면 이동  ·  Esc: 취소 또는 선택 해제", "muted")
        box.addWidget(self.plan_instruction)
        return frame

    def make_quick_panel(self):
        self.quick_panel, layout = panel()
        self.quick_panel.setFixedWidth(236)
        self.quick_title = label("", "heading")
        layout.addWidget(self.quick_title)
        form = QFormLayout()
        self.quick_fields = {}
        for key, title in (("name", "구간명"), ("kind", "재료"), ("length", "길이(m)"),
                           ("width", "폭(m)"), ("depth", "두께(m)")):
            field = QComboBox() if key == "kind" else QLineEdit() if key == "name" else NumberEdit()
            if key == "kind":
                field.setEditable(True)
                field.setInsertPolicy(QComboBox.NoInsert)
            self.quick_fields[key] = field
            form.addRow(title, field)
        layout.addLayout(form)
        self.quick_apply = button("적용", self.apply_quick_edit, "primary")
        layout.addWidget(self.quick_apply)
        layout.addWidget(button("닫기", self.quick_panel.hide))
        layout.addStretch()
        self.quick_panel.hide()
        return self.quick_panel

    def set_plan_mode(self, mode):
        self.plan.cancel_interaction()
        self.plan.mode = mode
        self.range_button.setChecked(mode == "range")
        self.pan_button.setChecked(mode == "pan")
        self.plan.setFocus()

    def open_quick_edit(self, uid="", location=None):
        uid = uid if isinstance(uid, str) else ""
        self.plan.cancel_interaction()
        self.quick_uid, self.quick_location = uid, location
        row = next((s for s in self.project.sections if s.uid == uid),
                   replace(self.last_section_input, name="표층", depth="0.05"))
        self.quick_title.setText("구간 편집" if uid else "구간 추가")
        self.quick_apply.setText("적용" if uid or location is not None else "위치 선택")
        for key, field in self.quick_fields.items():
            value = getattr(row, key)
            if key == "kind":
                field.clear()
                field.addItems([material_label(k) for k in self.project.material_names()])
                field.setEditText(material_label(value))
            else:
                field.setText(value)
        self.quick_panel.show()
        self.quick_fields["name"].setFocus()

    def apply_quick_edit(self):
        current = next((s for s in self.project.sections if s.uid == self.quick_uid), None)
        if self.quick_uid and current is None:
            self.quick_panel.hide()
            return
        values = {key: (field.currentText() if key == "kind" else field.raw if isinstance(field, NumberEdit)
                        else field.text()).strip()
                  for key, field in self.quick_fields.items()}
        values["kind"] = material_key(values["kind"])
        for key in ("length", "width", "depth"):
            values[key] = numeric_input(values[key])
        if not valid_material_name(values["kind"]) or len(values["name"]) > SECTION_NAME_LIMIT or not all(
                dimension(values[k]) is not None for k in ("length", "width", "depth")):
            QMessageBox.warning(self, TITLE, f"재료와 실제 치수를 확인하세요.\n{DIMENSION_ERROR}")
            return
        self.quick_panel.hide()
        if current:
            modified = replace(current, **values)
            if modified != current:
                self.change_sections(lambda items: items.__setitem__(items.index(current), modified), -1)
            self.plan.select({current.uid})
            self.plan.setFocus()
            return
        template = replace(self.last_section_input, **values)
        self.last_section_input = template
        if self.quick_location is not None:
            self.placing_sections = [template]
            self.place_sections(self.quick_location)
        else:
            ratio = self.project.compression / 100 if self.project.view_mode == "report" else 1
            self.placing_sections = [template]
            self.start_placement([report_pose(template, ratio)])

    def start_placement(self, poses):
        self.plan_instruction.setText("배치할 중심을 클릭하세요. Esc로 취소합니다.")
        self.plan.start_placement(poses)
        self.placing_poses = poses

    def add_plan_section(self):
        self.plan.cancel_interaction()
        self.quick_panel.hide()
        template = Section(name="표층", length="1", width="1", depth="0.05")
        self.placing_sections = [template]
        self.placing_poses = []
        self.place_sections(self.plan.automatic_position(template))
        self.plan.setFocus()

    def place_sections(self, point):
        templates, self.placing_sections = self.placing_sections, []
        poses, self.placing_poses = self.placing_poses, []
        if not templates:
            return
        sections = [replace(s, uid=uuid4().hex, x=(s.x or 0) + point.x(), y=(s.y or 0) + point.y())
                    for s in templates]
        def append_sections(items):
            if self.project.view_mode == "report":
                for i, section in enumerate(sections):
                    position = point + center(poses[i]) if i < len(poses) else point
                    self.project.report_centers[section.uid] = (position.x(), position.y())
            items.extend(sections)

        self.change_sections(append_sections, -1)
        self.plan.select(s.uid for s in sections)
        self.finish_plan_gesture()

    def copy_plan_selection(self):
        if self.plan.dragging:
            return
        items = [(s, pose) for s, pose in zip(self.project.sections, self.plan.poses)
                 if s.show_on_plan and s.uid in self.plan.selected_ids]
        if not items:
            return
        actual = sum((center(s) for s, _ in items), QPointF()) / len(items)
        visual = sum((center(pose) for _, pose in items), QPointF()) / len(items)
        self.placing_sections = [replace(s, x=s.x - actual.x(), y=s.y - actual.y()) for s, _ in items]
        self.start_placement([replace(p, x=p.x - visual.x(), y=p.y - visual.y()) for _, p in items])

    def remove_plan_selection(self):
        ids = self.plan.selected_ids.copy()
        if not ids or self.plan.dragging:
            return
        if len(ids) > 1 and not self.confirm("구간 삭제", f"선택한 {len(ids):,}개 구간을 삭제하시겠습니까?", "삭제"):
            return
        self.change_sections(lambda items: items.__setitem__(slice(None), [s for s in items if s.uid not in ids]), -1)
        self.quick_panel.hide()
        self.plan.setFocus()

    def plan_menu(self, uid, point, screen):
        menu = QMenu(self.plan)
        if uid:
            menu.addAction("구간 편집", lambda: self.open_quick_edit(uid))
            menu.addAction("선택 복제", self.copy_plan_selection)
            menu.addAction("선택 삭제", self.remove_plan_selection)
        else:
            menu.addAction("이 위치에 구간 추가", lambda: self.open_quick_edit(location=point))
        menu.exec(screen)

    def make_table(self):
        frame, box = panel()
        head = QHBoxLayout()
        head.addWidget(label("상세 산출표", "heading"))
        head.addStretch()
        head.addWidget(button("열 너비 초기화", self.reset_detail_widths))
        head.addWidget(button("재료 설정", self.edit_coefficients))
        head.addWidget(button("+ 구간 추가", self.add_section, "primary"))
        self.duplicate_btn = button("구간 복제", self.duplicate_section)
        self.up_btn = button("위로", lambda: self.move_section(-1))
        self.down_btn = button("아래로", lambda: self.move_section(1))
        self.remove_btn = button("구간 삭제", self.delete_section, "danger")
        for control in (self.duplicate_btn, self.up_btn, self.down_btn, self.remove_btn):
            head.addWidget(control)
        box.addLayout(head)
        self.table = QTableView()
        self.model = SectionModel(self)
        self.table.setModel(self.model)
        self.table.setItemDelegate(CellEditor(self.table))
        self.table.setAccessibleName("상세 산출표")
        self.table.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
                                   | QAbstractItemView.AnyKeyPressed)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.moveSection(header.visualIndex(PLAN_VISIBILITY_COLUMN), 3)
        header.resizeSection(PLAN_VISIBILITY_COLUMN, PLAN_VISIBILITY_WIDTH)
        header.setMinimumSectionSize(24)
        header.setMaximumSectionSize(1200)
        header.setToolTip("열 사이 경계를 드래그해 너비를 조정하세요.")
        self.detail_resize = QTimer(self.table)
        self.detail_resize.setSingleShot(True)
        self.detail_resize.timeout.connect(self.fit_detail_widths)
        self.save_width_timer = QTimer(self.table)
        self.save_width_timer.setSingleShot(True)
        self.save_width_timer.timeout.connect(self.persist_detail_widths)
        header.sectionResized.connect(self.remember_detail_width)
        self.update_detail_columns()
        self.table.selectionModel().currentRowChanged.connect(self.table_selected)
        self.table.clicked.connect(lambda index: self.table_selected(index, QModelIndex()))
        box.addWidget(self.table)
        self.errors = label("", "error")
        box.addWidget(self.errors)
        totals = QVBoxLayout()
        self.subtotals = label("", "muted")
        self.subtotals.setWordWrap(True)
        totals.addWidget(self.subtotals)
        self.total = label("", "total")
        self.total.setWordWrap(True)
        totals.addWidget(self.total)
        box.addLayout(totals)
        self.deduction_hint = label(DUPLICATE_NOTE, "muted")
        policy = self.deduction_hint.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.deduction_hint.setSizePolicy(policy)
        self.deduction_hint.hide()
        box.addWidget(self.deduction_hint)
        return frame

    def update_detail_columns(self):
        show = self.plan.calculation.has_deduction
        if self.table.isColumnHidden(DEDUCTION_COLUMNS[0]) == show:
            self.adjusting_detail_widths = True
            try:
                for column in DEDUCTION_COLUMNS:
                    self.table.setColumnHidden(column, not show)
            finally:
                self.adjusting_detail_widths = False
            self.model.headerDataChanged.emit(Qt.Horizontal, 6, 9)
        if not self.detail_resize.isActive():
            self.detail_resize.start(35)

    def fit_detail_widths(self):
        if self.plan.dragging:
            self.plan_layout_pending = True
            return
        self.adjusting_detail_widths = True
        try:
            spent = 0
            header = self.table.horizontalHeader()
            for visual in range(header.count()):
                column = header.logicalIndex(visual)
                if self.table.isColumnHidden(column):
                    continue
                width = self.detail_width_overrides.get(column)
                if width is None:
                    self.table.resizeColumnToContents(column)
                    width = self.table.columnWidth(column)
                    if column in (1, 2):
                        width = max(88, min(width + 15, 185))
                    elif column == PLAN_VISIBILITY_COLUMN:
                        width = max(PLAN_VISIBILITY_WIDTH, width + 8)
                    elif column == 12:
                        width = max(145, min(width + 8, 280), self.table.viewport().width() - spent)
                self.table.setColumnWidth(column, width)
                spent += width
        finally:
            self.adjusting_detail_widths = False

    def remember_detail_width(self, column, old, width):
        if not self.adjusting_detail_widths and not self.table.isColumnHidden(column):
            self.detail_width_overrides[column] = width
            self.save_width_timer.start(350)

    def persist_detail_widths(self):
        self.save_width_timer.stop()
        try:
            self.store.save_detail_widths(self.detail_width_overrides)
        except HANDLED as error:
            self.statusBar().showMessage(f"열 너비를 저장할 수 없습니다. {error}", 6000)

    def reset_detail_widths(self):
        self.detail_width_overrides.clear()
        self.fit_detail_widths()
        self.persist_detail_widths()

    def refresh_projects(self):
        recent = self.selected_project_id()
        try:
            records = self.store.list(self.search.text())
        except HANDLED as error:
            self.show_error("공사 목록을 읽을 수 없습니다.", error)
            return
        self.projects.clearContents()
        self.projects.setRowCount(len(records))
        for index, record in enumerate(records):
            values = (record["name"], record["number"], record["contractor"],
                      f'{record["count"]:,}', record["modified"][:16])
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if col == 0:
                    item.setData(Qt.UserRole, record["id"])
                if col >= 3:
                    item.setTextAlignment(Qt.AlignCenter)
                self.projects.setItem(index, col, item)
            if recent == record["id"]:
                self.projects.selectRow(index)
        self.list_count.setText(f"공사 {len(records)}건 · 최근 수정순")
        self.update_list_actions()

    def selected_project_id(self):
        row = self.projects.currentRow()
        item = self.projects.item(row, 0) if row >= 0 else None
        return item.data(Qt.UserRole) if item is not None and item.isSelected() else None

    def update_list_actions(self):
        enabled = self.selected_project_id() is not None
        for control in (self.open_btn, self.copy_btn, self.delete_btn):
            control.setEnabled(enabled)

    def new_project(self):
        try:
            self.show_project(Project(coefficients=self.store.default_coefficients()))
        except HANDLED as error:
            self.show_error("새 공사를 열 수 없습니다.", error)

    def edit_coefficients(self, *, defaults=False):
        try:
            values = self.store.default_coefficients() if defaults else self.project.coefficients
            materials = KINDS if defaults else self.project.material_names()
            dialog = CoefficientDialog(values, defaults, self, materials)
            if dialog.exec() != QDialog.Accepted:
                return
            coefficients = dialog.coefficients()
            if defaults:
                self.store.save_defaults(coefficients)
            elif coefficients != self.project.coefficients:
                self.remember_plan()
                self.project.coefficients = coefficients
                self.mark_dirty()
                self.refresh_plan()
                self.refresh_totals()
        except HANDLED as error:
            self.show_error("재료 설정을 변경할 수 없습니다.", error)

    def edit_style(self):
        dialog = StyleDialog(self.project, self)
        if dialog.exec() != QDialog.Accepted:
            return
        mode, styles = dialog.mode.currentData(), {**self.project.styles, **dialog.styles()}
        colors = [item.value for item in dialog.sections]
        if (mode, styles, colors) == (self.project.style_mode, self.project.styles,
                                    [s.color for s in self.project.sections]):
            return
        self.remember_plan()
        self.project.style_mode, self.project.styles = mode, styles
        for section, color in zip(self.project.sections, colors):
            section.color = color
        self.mark_dirty()
        self.plan.update()
        self.plan_legend.update()

    def open_selected(self, copy=False):
        project_id = self.selected_project_id()
        if project_id is None:
            return
        try:
            project = self.store.load(project_id)
            if copy:
                project.id = None
                project.name = project.name[:FIELDS["name"][1] - 5] + " (복제)"
            self.show_project(project, dirty=copy)
        except HANDLED as error:
            self.show_error("공사를 열 수 없습니다.", error)

    def delete_selected(self):
        project_id = self.selected_project_id()
        if project_id is None:
            return
        name = self.projects.item(self.projects.currentRow(), 0).text()
        if self.confirm("공사 삭제", f"‘{name}’ 공사와 모든 포장구간을 삭제할까요?", "삭제"):
            try:
                self.store.delete(project_id)
                self.refresh_projects()
                self.statusBar().showMessage("공사를 삭제했습니다.", 6000)
            except HANDLED as error:
                self.show_error("공사를 삭제할 수 없습니다.", error)

    def show_project(self, project, dirty=False):
        self.loading = True
        self.quick_panel.hide()
        self.placing_sections = []
        self.model.beginResetModel()
        self.project = project
        project.initialize_layout()
        self.plan.set_project(project)
        self.model.endResetModel()
        for key, edit in self.fields.items():
            edit.setText(getattr(project, key))
        self.written.setDate(QDate.fromString(project.written, Qt.ISODate))
        self.note.setPlainText(project.note)
        self.plan_history.clear()
        self.undo_btn.setEnabled(False)
        with QSignalBlocker(self.resize_mode):
            self.resize_mode.setCurrentIndex(0)
        self.plan.display_only = False
        self.update_view_controls()
        self.plan_legend.update()
        self.rebuild_diagrams(0)
        self.loading = False
        self.dirty = dirty
        self.update_title()
        self.pages.setCurrentWidget(self.edit_page)
        self.editor_scroll.verticalScrollBar().setValue(0)
        self.edit_page.layout().activate()
        self.plan.fit()
        if project.id is None:
            self.fields["name"].setFocus()

    def field_changed(self, key, value):
        if not self.loading and getattr(self.project, key) != value:
            setattr(self.project, key, value)
            self.mark_dirty()

    def mark_dirty(self):
        self.dirty = True
        self.update_title()

    def update_title(self):
        title = self.project.name.strip() or "새 공사"
        self.editor_title.setText(self.editor_title.fontMetrics().elidedText(title, Qt.ElideRight, 390))
        self.editor_title.setToolTip(title)
        self.editor_state.setText("저장하지 않은 변경사항" if self.dirty else
                                  ("저장됨" if self.project.id is not None else "새 공사"))
        self.setWindowTitle(TITLE + (" •" if self.dirty else ""))

    def is_editing(self):
        return self.pages.currentWidget() is self.edit_page

    def return_to_list(self):
        if self.may_leave():
            self.pages.setCurrentWidget(self.list_page)
            self.refresh_projects()

    def may_leave(self):
        if not self.is_editing() or not self.dirty:
            return True
        dialog = QMessageBox(QMessageBox.Warning, "저장하지 않은 변경사항",
                             "현재 공사의 변경사항을 저장할까요?", parent=self)
        save = dialog.addButton("저장", QMessageBox.AcceptRole)
        discard = dialog.addButton("변경사항 버리기", QMessageBox.DestructiveRole)
        cancel = dialog.addButton("계속 편집", QMessageBox.RejectRole)
        dialog.setDefaultButton(save)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() is save:
            return self.save_project()
        return dialog.clickedButton() is discard

    def closeEvent(self, event):
        if self.may_leave():
            if self.save_width_timer.isActive():
                self.persist_detail_widths()
            event.accept()
        else:
            event.ignore()

    def event(self, event):
        if event.type() == QEvent.Type.WindowDeactivate and hasattr(self, "plan"):
            self.plan.cancel_interaction()
        return super().event(event)

    def validate(self):
        try:
            self.project.validate()
        except ValueError as error:
            if not self.project.name.strip():
                self.fields["name"].setFocus()
                self.editor_scroll.ensureWidgetVisible(self.fields["name"])
            else:
                for row, section in enumerate(self.project.sections):
                    for col, value in zip(DIMS, section.dimensions()):
                        if value is None:
                            self.table.setCurrentIndex(self.model.index(row, col))
                            self.editor_scroll.ensureWidgetVisible(self.table)
                            self.table.setFocus()
                            self.show_error("입력값을 확인하세요.", error)
                            return False
            self.show_error("입력값을 확인하세요.", error)
            return False
        return True

    def save_project(self):
        if not self.validate():
            return False
        try:
            self.store.save(self.project)
        except HANDLED as error:
            self.show_error("공사를 저장할 수 없습니다.", error)
            return False
        self.loading = True
        self.fields["name"].setText(self.project.name)
        self.loading = False
        self.dirty = False
        self.update_title()
        self.statusBar().showMessage("공사를 저장했습니다.", 6000)
        return True

    def rebuild_diagrams(self, preferred_row):
        sections = self.project.sections
        self.plan.selected = preferred_row
        rows = max(3, min(8, len(sections)))
        self.table.setFixedHeight(rows * 30 + self.table.horizontalHeader().sizeHint().height() + 20)
        if 0 <= preferred_row < len(sections):
            self.table.setCurrentIndex(self.model.index(preferred_row, 1))
        self.sync_plan_selection()
        self.refresh_plan()
        self.refresh_totals()

    def refresh_plan(self, actual=True):
        self.plan.refresh(actual)
        if actual and self.project.sections:
            self.model.dataChanged.emit(self.model.index(0, 6), self.model.index(len(self.project.sections) - 1, 12))
        if self.plan.dragging:
            self.plan_layout_pending = True
            return
        self.refresh_plan_layout(actual)

    def refresh_plan_layout(self, update_columns):
        calculation = self.plan.calculation
        if update_columns:
            self.update_detail_columns()
        evidence = []
        for region in calculation.regions:
            if not region_on_plan(self.project, region):
                continue
            numbers = "/".join(ordinal(row) for row in region.members)
            owner = "두께 확인 · 귀속 선택" if region.pending else f"{ordinal(region.owner)}번에 합산"
            diagram_separate = self.project.view_mode == "report" and any(
                not separating_moves(self.plan.poses[a], self.plan.poses[b])
                for i, a in enumerate(region.members) for b in region.members[i+1:])
            location = "실축척에서만 겹침 · " if diagram_separate else ""
            evidence.append(f"{location}{numbers}번 {fixed(region.area, 2)} ㎡ → {owner}")
        prefix = "두께가 다른 영역의 귀속을 선택해야 PDF를 만들 수 있습니다. · " if calculation.pending else ""
        tail = f"  외 {len(evidence) - 3}건" if len(evidence) > 3 else ""
        self.overlap_note.setText(prefix + "  |  ".join(evidence[:3]) + tail)
        self.overlap_note.setToolTip("\n".join(evidence))
        self.overlap_note.setVisible(bool(prefix or evidence))
        self.owner_btn.setVisible(bool(calculation.regions))
        self.deduction_hint.setVisible(bool(calculation.regions))
        self.plan_legend.update()

    def finish_plan_gesture(self):
        if not self.plan.placement:
            self.placing_sections = []
            self.placing_poses = []
            self.plan_instruction.setText(
                "도형 더블클릭: 편집  ·  가운데 버튼: 화면 이동  ·  Esc: 취소 또는 선택 해제")
        if self.plan_layout_pending:
            self.plan_layout_pending = False
            self.refresh_plan_layout(True)
            self.refresh_totals()
        if self.plan_scroll_pending:
            self.plan_scroll_pending = False
            self.table.scrollTo(self.table.currentIndex())

    def update_view_controls(self):
        with QSignalBlocker(self.view_mode), QSignalBlocker(self.compression):
            self.view_mode.setCurrentIndex(self.view_mode.findData(self.project.view_mode))
            self.compression.setValue(self.project.compression)
        self.compression.setEnabled(self.project.view_mode == "report")
        self.scale_caption.setText(self.project.scale_note())
        self.dimension_toggle.setText("치수 숨기기" if self.project.show_dimensions else "치수 표시")

    def toggle_plan_dimensions(self):
        self.remember_plan()
        self.project.show_dimensions = not self.project.show_dimensions
        self.plan.backdrop = None
        self.plan.update()
        self.update_view_controls()
        self.mark_dirty()

    def change_view(self, *_):
        mode, compression = self.view_mode.currentData(), self.compression.value()
        if (mode, compression) == (self.project.view_mode, self.project.compression):
            return
        self.remember_plan()
        if compression != self.project.compression:
            self.project.report_centers.clear()
        self.project.view_mode, self.project.compression = mode, compression
        if mode == "true" and self.plan.display_only:
            with QSignalBlocker(self.resize_mode):
                self.resize_mode.setCurrentIndex(0)
            self.plan.display_only = False
        self.update_view_controls()
        self.refresh_plan(False)
        self.plan.fit()
        self.mark_dirty()

    def change_resize_mode(self, *_):
        self.plan.display_only = bool(self.resize_mode.currentData())
        if self.plan.display_only and self.project.view_mode == "true":
            self.view_mode.setCurrentIndex(self.view_mode.findData("report"))

    def reset_display(self):
        row = self.plan.selected
        if row >= 0:
            section = self.project.sections[row]
            if any((section.show_l, section.show_w, section.show_x, section.show_y)):
                self.remember_plan()
                section.show_l = section.show_w = section.show_x = section.show_y = 0.
                self.refresh_plan(False)
                self.mark_dirty()

    def edit_ownership(self):
        dialog = OwnershipDialog(self.project, self.plan.calculation, self)
        if dialog.exec() == QDialog.Accepted:
            changes = dialog.changes()
            if changes:
                self.remember_plan()
                self.project.owners.update(changes)
                self.refresh_plan()
                self.refresh_totals()
                self.mark_dirty()

    def section_changed(self, row):
        self.mark_dirty()
        self.refresh_plan()
        self.refresh_totals()

    def plan_edited(self, row, actual):
        if actual:
            self.section_changed(row)
            if row >= 0:
                self.model.dataChanged.emit(self.model.index(row, 3), self.model.index(row, 5))
        else:
            self.mark_dirty()
            self.refresh_plan(False)

    def remember_plan(self):
        fields = {"styles": self.project.styles.copy(), "style_mode": self.project.style_mode,
                  "owners": self.project.owners.copy(), "view_mode": self.project.view_mode,
                  "compression": self.project.compression, "coefficients": self.project.coefficients.copy(),
                  "report_centers": self.project.report_centers.copy(),
                  "show_dimensions": self.project.show_dimensions}
        self.plan_history.append(([replace(s) for s in self.project.sections], self.plan.selected_ids.copy(), fields))
        if len(self.plan_history) > 40:
            del self.plan_history[0]
        self.undo_btn.setEnabled(True)

    def undo_plan(self):
        if self.plan.dragging:
            self.plan.cancel_interaction()
            return
        if not self.plan_history:
            return
        sections, selected, fields = self.plan_history.pop()
        self.model.beginResetModel()
        self.project.sections = sections
        for field, value in fields.items():
            setattr(self.project, field, value)
        self.plan.refresh()
        self.model.endResetModel()
        if self.project.view_mode == "true":
            with QSignalBlocker(self.resize_mode):
                self.resize_mode.setCurrentIndex(0)
            self.plan.display_only = False
        self.update_view_controls()
        self.rebuild_diagrams(-1)
        self.plan.select(selected)
        self.plan_legend.update()
        self.undo_btn.setEnabled(bool(self.plan_history))
        self.mark_dirty()

    def rotate_plan(self, amount):
        row = self.plan.selected
        if 0 <= row < len(self.project.sections):
            self.set_angle(self.project.sections[row].angle + amount)

    def apply_angle(self):
        if self.angle.isEnabled():
            self.set_angle(self.angle.value())

    def set_angle(self, value):
        row = self.plan.selected
        if not 0 <= row < len(self.project.sections):
            return
        section = self.project.sections[row]
        value = (value + 180) % 360 - 180
        if abs(section.angle - value) > 1e-8:
            self.remember_plan()
            self.plan.pin_report_layout()
            section.angle = value
            self.section_changed(row)
        with QSignalBlocker(self.angle):
            self.angle.setValue(value)

    def refresh_totals(self):
        if self.plan.dragging:
            self.plan_layout_pending = True
            return
        categories, total = self.project.totals(self.plan.calculation)
        suffix = " t" if total.weight_text() != "미설정" else ""
        temporary = "잠정 · " if self.plan.calculation.pending else ""
        prefix = "순" if self.plan.calculation.has_deduction else ""
        self.total.setText(f"{temporary}{prefix}면적 합계 {fixed(total.area, 2)} ㎡   /   {prefix}체적 합계 "
                           f"{fixed(total.volume, 2)} ㎥   /   {total.weight_label()} "
                           f"{total.weight_text()}{suffix}")
        self.subtotals.setText("   ·   ".join(
            f"{material_label(name)} {fixed(group.area, 2)} ㎡ / {fixed(group.volume, 2)} ㎥ / "
            f"{group.weight_text()}{' t' if group.weight_text() != '미설정' else ''}"
            for name, group in categories.items()))
        invalid = sum(any(value is None for value in s.dimensions()) for s in self.project.sections)
        warnings = [f"{material_label(kind)} 비중 입력 확인 · 저장값 {value} / 기본값 {DEFAULT_COEFFICIENTS[kind]}"
                    for kind, value in self.project.coefficients.items() if suspicious_coefficient(kind, value)]
        if invalid:
            warnings.insert(0, f"치수를 확인할 구간 {invalid}개  ·  {DIMENSION_ERROR}")
        self.errors.setText("\n".join(warnings))
        self.errors.setVisible(bool(warnings))

    def table_selected(self, current, previous):
        if current.isValid() and not self.syncing_selection and not self.plan.dragging:
            self.plan.selected = current.row()

    def sync_plan_selection(self):
        if self.syncing_selection:
            return
        self.syncing_selection = True
        try:
            ids = self.plan.selected_ids
            selection = QItemSelection()
            rows = [i for i, section in enumerate(self.project.sections) if section.uid in ids]
            for row in rows:
                selection.select(self.model.index(row, 0), self.model.index(row, PLAN_VISIBILITY_COLUMN))
            model = self.table.selectionModel()
            model.select(selection, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
            row = rows[0] if len(rows) == 1 else -1
            if row >= 0 and self.table.currentIndex().row() != row:
                index = self.model.index(row, 1)
                model.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
                if self.plan.dragging:
                    self.plan_scroll_pending = True
            count = len(rows)
            self.plan_selection_label.setText(f"{count:,}개 구간 선택")
            for control, name in ((self.plan_copy, "선택 복제"), (self.plan_delete, "선택 삭제")):
                control.setEnabled(bool(count))
                control.setText(f"{name} ({count:,})" if count > 1 else name)
            self.refresh_section_actions(row)
        finally:
            self.syncing_selection = False

    def refresh_section_actions(self, row):
        self.duplicate_btn.setEnabled(row >= 0)
        self.remove_btn.setEnabled(row >= 0)
        self.up_btn.setEnabled(row > 0)
        self.down_btn.setEnabled(0 <= row < len(self.project.sections) - 1)
        for widget in (self.angle, self.turn_left, self.turn_right, self.reset_size):
            widget.setEnabled(row >= 0)
        if row >= 0:
            with QSignalBlocker(self.angle):
                self.angle.setValue(self.project.sections[row].angle)

    def change_sections(self, mutate, row):
        self.remember_plan()
        self.plan.pin_report_layout()
        self.model.beginResetModel()
        mutate(self.project.sections)
        self.project.report_centers = {s.uid: self.project.report_centers[s.uid]
                                       for s in self.project.sections if s.uid in self.project.report_centers}
        self.project.initialize_layout()
        self.plan.refresh()
        self.model.endResetModel()
        self.rebuild_diagrams(row)
        self.mark_dirty()

    def add_section(self):
        row = len(self.project.sections)
        self.change_sections(lambda sections: sections.append(Section(name="표층", depth="0.05")), row)
        cell = self.model.index(row, 1)
        self.table.scrollTo(cell)
        self.editor_scroll.ensureWidgetVisible(self.table)
        self.table.setFocus()
        self.table.edit(cell)

    def duplicate_section(self):
        row = self.table.currentIndex().row()
        if row >= 0:
            self.change_sections(lambda sections: sections.insert(
                row + 1, replace(sections[row], x=None, y=None, uid=uuid4().hex)), row + 1)

    def move_section(self, offset):
        row = self.table.currentIndex().row()
        target = row + offset
        if row >= 0 and 0 <= target < len(self.project.sections):
            self.change_sections(lambda sections: sections.insert(target, sections.pop(row)), target)

    def delete_section(self):
        row = self.table.currentIndex().row()
        if row >= 0:
            self.change_sections(lambda sections: sections.pop(row),
                                 min(row, len(self.project.sections) - 2))

    def show_error(self, message, error):
        QMessageBox.warning(self, TITLE, f"{message}\n\n{error}")

    def confirm(self, title, message, action):
        dialog = QMessageBox(QMessageBox.Warning, title, message, parent=self)
        yes = dialog.addButton(action, QMessageBox.DestructiveRole)
        no = dialog.addButton("취소", QMessageBox.RejectRole)
        dialog.setDefaultButton(no)
        dialog.setEscapeButton(no)
        dialog.exec()
        return dialog.clickedButton() is yes

    def open_folder(self):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.path.parent))):
            self.show_error("폴더를 열 수 없습니다.", self.store.path.parent)

    def backup(self):
        path = QFileDialog.getExistingDirectory(self, "백업을 저장할 폴더", str(self.store.path.parent))
        if path:
            try:
                if self.save_width_timer.isActive():
                    self.persist_detail_widths()
                result = self.store.backup(path)
                QMessageBox.information(self, "DB 백업 완료", str(result))
            except HANDLED as error:
                self.show_error("백업을 만들 수 없습니다.", error)

    def restore(self):
        path, _ = QFileDialog.getOpenFileName(self, "복원할 백업 선택", str(self.store.path.parent),
                                              "SQLite 백업 (*.sqlite3 *.db);;모든 파일 (*)")
        if path and self.confirm("백업 복원", "현재 작업 데이터를 선택한 백업으로 교체할까요?\n"
                                "복원 직전 백업은 현재 데이터 폴더에 저장됩니다.", "복원"):
            try:
                safety = self.store.restore(path)
                self.detail_width_overrides = self.store.detail_widths()
                self.fit_detail_widths()
                self.refresh_projects()
                QMessageBox.information(self, "복원 완료", f"복원 직전 백업\n{safety}")
            except HANDLED as error:
                self.show_error("백업을 복원할 수 없습니다.", error)

    def save_pdf(self):
        if not self.validate():
            return
        suggested = Path(QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation))
        path, _ = QFileDialog.getSaveFileName(self, "PDF 저장", str(suggested / default_filename(self.project)),
                                              "PDF 파일 (*.pdf)")
        if path:
            target = Path(path)
            if target.suffix.lower() != ".pdf":
                target = target.with_name(target.name + ".pdf")
                if target.exists() and not self.confirm("PDF 저장", "같은 이름의 PDF를 교체할까요?", "교체"):
                    return
            try:
                write_pdf(target, self.project)
                self.statusBar().showMessage(f"PDF를 저장했습니다.  {target}", 12000)
            except HANDLED as error:
                self.show_error("PDF를 저장할 수 없습니다.", error)

    def preview(self):
        if not self.validate():
            return
        try:
            with TemporaryDirectory() as folder:
                path = Path(folder) / "preview.pdf"
                write_pdf(path, self.project)
                dialog = PdfPreview(path, self.save_pdf, self)
                try:
                    dialog.exec()
                finally:
                    dialog.document.close()
                    dialog.deleteLater()
        except HANDLED as error:
            self.show_error("PDF 미리보기를 열 수 없습니다.", error)


def main():
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--data-dir", type=Path, help="데이터 폴더 지정")
    options = parser.parse_args()
    app = QApplication(sys.argv)
    app.setApplicationName(TITLE)
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    documents = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation)
    folder = (options.data_dir or (Path(documents) / "포장물량산출")).resolve()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(folder / "app.lock"))
        if not lock.tryLock(0):
            raise OSError("이 데이터 폴더를 사용하는 앱이 열려 있거나 폴더에 쓸 수 없습니다.")
        window = MainWindow(Store(folder / "공사.sqlite3"))
    except HANDLED as error:
        QMessageBox.critical(None, TITLE, f"데이터를 열 수 없습니다.\n{folder}\n\n{error}")
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
