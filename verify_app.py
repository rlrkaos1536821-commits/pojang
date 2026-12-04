"""Verify migration, the Windows editing surface, deductions, and the exported PDF."""

import argparse
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
import math
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from PySide6.QtCore import QEvent, QPointF, QPoint, QTimer, Qt
from PySide6.QtGui import QFont, QInputMethodEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLabel

from app import MainWindow, PdfPreview, STYLE
from paving_data import (
    DEFAULT_COEFFICIENTS, KINDS, LEGACY_KIND, MIGRATE, PLAN_VISIBILITY_COLUMN, SCHEMA,
    Project, Section, Store, fixed,
)
from paving_plan import (
    HANDLE_SIDES, Drag, avoid_hidden_overlap, axes, center, display_layout, handle_points, local_fraction,
    local_vector, report_pose,
)
from paving_quantity import calculate
from paving_report import FONT_FAMILY, write_pdf


def section(name, l, w, x, y, angle=0, kind=KINDS[0], depth="0.150", note=""):
    return Section(name, kind, str(l), str(w), depth, note, x, y, angle)


def new_identity(item, **changes):
    return replace(item, uid=uuid4().hex, **changes)


def drag(window, start, end):
    plan = window.plan
    a, b = plan.screen(start).toPoint(), plan.screen(end).toPoint()
    QTest.mousePress(plan, Qt.LeftButton, pos=a)
    QTest.mouseMove(plan, b)
    QTest.mouseRelease(plan, Qt.LeftButton, pos=b)
    QApplication.processEvents()


def use_dialog(action, inspect):
    errors = []

    def apply():
        dialog = QApplication.activeModalWidget()
        try:
            inspect(dialog)
            dialog.accept()
        except Exception as error:
            errors.append(error)
            dialog.reject()

    QTimer.singleShot(0, apply)
    action()
    if errors:
        raise errors[0]


def deduction_cases():
    a = section("본선", 10, 2, 0, 0)
    b = section("접속부", 5, 2, 6.5, 0)
    p = Project(sections=[a, b])
    result = calculate(p, remember=True)
    assert [r.net for r in result.rows] == [20, 8]
    assert [r.deduction for r in result.rows] == [0, 2]
    assert p.totals(result)[1].area == 28
    original_key = result.regions[0].key
    p.sections.reverse()
    assert [r.net for r in calculate(p).rows] == [8, 20]
    p.sections.reverse()
    p.owners[original_key] = (b.uid, True)
    assert [r.net for r in calculate(p).rows] == [18, 10]
    p.sections.append(section("포함 구간", 1, 2, 4.5, 0))
    result = calculate(p)
    assert len(result.regions) == 1 and result.regions[0].area == 2
    assert [r.net for r in result.rows] == [20, 8, 0] and p.totals(result)[1].area == 28
    p.sections = [a, new_identity(b, x=7.5)]
    assert not calculate(p).regions
    p.sections[1].y = 2
    assert not calculate(p).regions
    p.sections[1] = new_identity(b, kind=KINDS[1])
    assert not calculate(p).regions and p.totals()[1].area == 30
    p.sections = [section("동일 기준", 2, 2, 0, 0), section("45도 교차", 2, 2, 0, 0, 45)]
    result = calculate(p)
    assert math.isclose(float(result.regions[0].area), 8 * (math.sqrt(2) - 1), rel_tol=1e-12)
    angle = 31.5
    u, _ = axes(angle)
    p.sections = [section("회전 접합 1", 3, 2, 0, 0, angle),
                  section("회전 접합 2", 3, 2, u.x() * 3, u.y() * 3, angle)]
    assert not calculate(p).regions
    p.sections = [a, new_identity(b, depth=".200")]
    result = calculate(p, remember=True)
    assert result.pending
    p.owners[result.regions[0].key] = (p.sections[1].uid, True)
    result = calculate(p)
    assert not result.pending and [r.net for r in result.rows] == [18, 10]
    assert result.rows[0].volume == Decimal("2.70") and result.rows[1].volume == 2
    assert not calculate(Project(sections=[new_identity(a, depth=".20"), new_identity(b, depth=".200")])).pending
    # The centre cell and the nearby pair-only strips must be assigned exactly once.
    p.sections = [section("A", 5, 1, 0, 0), section("B", 5, 1, 1, 0), section("C", 5, 1, 2, 0)]
    r = calculate(p)
    assert sorted(float(region.area) for region in r.regions) == [1, 1, 3]
    assert p.totals(r)[1].area == 7 and p.totals(r)[1].deduction == 8


def route():
    return Project(
        name="중앙로 도시가스 배관 포장복구", number="GAS-132", contractor="한빛건설",
        written="2026-12-03", note="도면 표기 치수는 현장 실측값입니다. 접합부의 공제 근거는 상세 산출표에 표시했습니다.",
        sections=[section("중앙로 본선", "132.226", "3.000", 0, 0),
                  section("북측 분기", "54.998", "4.000", -22, -28.999, 90),
                  section("남측 분기", "43.259", "5.000", 17, 23.1295, 90)])


def check_independent_layers(window, folder, output):
    store = Store(folder / "layers.sqlite3")
    window.store = store
    base = section("기층", 10, 2, 0, 0, depth="0.15")
    surface = section("표층", 10, 2, 0, 0, depth="0.05")
    project = Project(name="기층과 표층의 겹침 검증", sections=[base, surface])
    old_key = "|".join(sorted((base.uid, surface.uid)))
    project.owners[old_key] = (surface.uid, True)
    window.show_project(project)
    assert not window.plan.calculation.regions
    assert window.table.isColumnHidden(7) and not window.owner_btn.isVisible()
    assert window.save_project()
    project = store.load(project.id)
    assert [row.net for row in calculate(project).rows] == [20, 20]
    assert project.totals()[1].weight == Decimal("9.20")

    path = output / "포장물량산출서_기층_표층_별도산출.pdf"
    write_pdf(path, project)
    preview = PdfPreview(path, lambda: None, None)
    try:
        assert preview.document.pageCount() == 1
        text = " ".join(preview.document.getAllText(0).text().split())
        assert "01 기층 아스콘 10.00 2.00 0.15 20.00 3.00 2.30 6.90" in text
        assert "02 표층 아스콘 10.00 2.00 0.05 20.00 1.00 2.30 2.30" in text
        assert "상세 합계 20.00 9.20" in text and "중복공제" not in text
        print(f"{path.name}: both layers retained and no ownership required")
    finally:
        preview.document.close()
        preview.close()

    # The same area still has independent overlaps within each layer.
    extra_base = section("기층", 2, 1, 0, 0, depth="0.15")
    extra_surface = section("표층", 2, 1, 0, 0, depth="0.04")
    project.sections.extend([extra_base, extra_surface])
    assert {(r.members, r.area, r.pending) for r in calculate(project).regions} == {
        ((0, 2), 2, False), ((1, 3), 2, True),
    }
    other = section("기타", 2, 1, 0, 0, depth="0.15")
    project.sections.append(other)
    result = calculate(project)
    assert {(r.members, r.area) for r in result.regions} == {((0, 2, 4), 2), ((1, 3), 2)}
    assert [row.net for row in result.rows] == [20, 20, 0, 0, 0]
    old = replace(surface, x=5)
    drop = replace(surface, x=0)
    drag = Drag("move", QPointF(), 1, QPointF(),
                originals={surface.uid: old}, targets={base.uid: base},
                poses={base.uid: report_pose(base, .35)},
                proposed={surface.uid: drop}, preview={surface.uid: report_pose(old, .35)})
    avoid_hidden_overlap(drag)
    assert drag.proposed[surface.uid].x == 0


def check_projection(window):
    project = route()
    window.show_project(project)
    QApplication.processEvents()
    assert window.view_mode.currentData() == "report" and window.compression.value() == 35
    before = project.totals()[1]
    for ratio in (35, 65, 20):
        window.compression.setValue(ratio)
        main, north, south = window.plan.poses
        assert math.isclose(main.length, 132.226 * ratio / 100)
        assert math.isclose(north.length, 54.998 * ratio / 100)
        assert math.isclose(south.length, 43.259 * ratio / 100)
        for branch, actual_x, sign in ((north, -22, -1), (south, 17, 1)):
            assert math.isclose(branch.x, actual_x * ratio / 100, abs_tol=1e-8)
            assert math.isclose(branch.y - sign * branch.length / 2, sign * 1.5, abs_tol=1e-8)
        after = project.totals()[1]
        assert (after.area, after.volume, after.weight) == (before.area, before.volume, before.weight)
        assert not window.plan.calculation.regions
    window.view_mode.setCurrentIndex(window.view_mode.findData("true"))
    assert window.plan.poses[0].length == 132.226 and window.plan.poses[1].x == -22

    # Drag an attached branch slightly in report mode. The actual centre moves smoothly.
    window.view_mode.setCurrentIndex(window.view_mode.findData("report"))
    window.compression.setValue(35)
    window.snap_switch.setChecked(False)
    stage = center(window.plan.poses[1])
    real = center(project.sections[1])
    drag(window, stage, stage + QPointF(.5, 0))
    assert 0 < abs(project.sections[1].x - real.x()) < 3
    window.undo_plan()
    assert project.sections[1].x == real.x()


def check_handles(window):
    p = Project(name="회전 구간 핸들 검증",
                sections=[section("회전 구간", 10, 2.4, 0, 0, 23),
                          section("중복 기준", 4, 2, 2, .8, 23)])
    window.show_project(p)
    window.snap_switch.setChecked(False)
    QApplication.processEvents()
    for mode in (False, True):
        window.resize_mode.setCurrentIndex(window.resize_mode.findData(mode))
        for i, (side, sign) in enumerate(HANDLE_SIDES):
            s, pose = p.sections[0], window.plan.poses[0]
            position = center(s)
            shown = center(pose)
            old_span, old_visual = s.footprint()[side], pose.footprint()[side]
            old_deduction = tuple(row.deduction for row in window.plan.calculation.rows)
            old_values = (s.length, s.width, s.x, s.y)
            axis = axes(s.angle)[side]
            actual_anchor = position - axis * (sign * old_span / 2)
            visual_anchor = shown - axis * (sign * old_visual / 2)
            start = handle_points(pose, window.plan.scale)[i]
            drag(window, start, start + axis * (sign * .34))
            updated = window.plan.poses[0]
            new_anchor = center(updated) - axis * (sign * updated.footprint()[side] / 2)
            assert math.isclose(new_anchor.x(), visual_anchor.x(), abs_tol=1e-7)
            assert math.isclose(new_anchor.y(), visual_anchor.y(), abs_tol=1e-7)
            if mode:
                assert (s.length, s.width, s.x, s.y) == old_values
                assert tuple(row.deduction for row in window.plan.calculation.rows) == old_deduction
                assert updated.footprint()[side] > old_visual + .25
            else:
                assert s.footprint()[side] > old_span
                anchor = center(s) - axis * (sign * s.footprint()[side] / 2)
                assert math.isclose(anchor.x(), actual_anchor.x(), abs_tol=1e-8)
                cell = window.model.index(0, 3 + side).data()
                assert cell == fixed(s.dimensions()[side])
            window.undo_plan()
            assert p.sections[0].show_l == 0 and p.sections[0].show_w == 0
            assert (p.sections[0].length, p.sections[0].width) == old_values[:2]
    s = p.sections[0]
    start = handle_points(window.plan.poses[0], window.plan.scale)[0]
    drag(window, start, start + axes(s.angle)[0] * .45)
    assert s.show_l != 0
    window.reset_size.click()
    assert s.show_l == 0 and s.show_x == 0
    window.undo_plan()
    assert p.sections[0].show_l != 0


def legacy_check(window, folder):
    path = folder / "old.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
        with db:
            for command in MIGRATE:
                db.execute(command)
            db.execute("""INSERT INTO projects
                (id,name,number,location,author,written,note,modified,contractor,coefficients)
                VALUES (1,'중앙로 기존공사','LEG-01','이전 위치','이전 작성자','2026-12-03',
                '기존 특기사항','2026-12-03','',?)""", ('{"아스콘":"23","기타폐기물":"1.4"}',))
            db.executemany("""INSERT INTO sections
                (project_id,position,name,kind,length,width,depth,note,x,y,angle)
                VALUES (1,?,?,?,?,?,?,?,?,?,?)""", [
                (0, "아스콘 본선", "아스콘", "10", "2", "0.15", "", 0, 0, 0),
                (1, "아스콘 접속부", "아스콘", "5", "2", "0.20", "", 6.5, 0, 0),
                (2, "분류 확인", LEGACY_KIND, "2", "1", "0.15", "", -5, 3, 0)])
    store = Store(path)
    assert store.default_coefficients() == DEFAULT_COEFFICIENTS
    p = store.load(1)
    window.store = store
    window.show_project(p)
    assert p.sections[0].kind == KINDS[0] and p.sections[2].kind == LEGACY_KIND
    assert all(section.show_on_plan for section in p.sections)
    assert window.model.index(0, 1).data() == "아스콘 본선"
    assert p.coefficients[KINDS[0]] == "23" and p.note == "기존 특기사항"
    assert "입력 확인" in window.errors.text() and "2.30" in window.errors.text()
    try:
        write_pdf(folder / "pending.pdf", p)
        raise AssertionError("Unresolved thickness conflict must not export")
    except ValueError as error:
        assert "귀속" in str(error)

    def coefficient_warning(dialog):
        assert dialog.edits[KINDS[0]].raw == "23"
        assert any("입력값 23.00 / 기본값 2.30" in label.text() for label in dialog.findChildren(QLabel))

    use_dialog(window.edit_coefficients, coefficient_warning)
    assert p.coefficients[KINDS[0]] == "23"
    use_dialog(window.edit_ownership, lambda dialog: next(iter(dialog.regions.values()))[0].setCurrentIndex(2))
    assert not window.plan.calculation.pending
    assert [row.net for row in window.plan.calculation.rows] == [18, 10, 2]
    window.table.setCurrentIndex(window.model.index(1, 1))
    window.move_section(-1)
    assert [row.net for row in window.plan.calculation.rows] == [10, 18, 2]
    assert "01번에 합산" in window.model.index(1, 12).data()
    window.resize_mode.setCurrentIndex(window.resize_mode.findData(True))
    window.plan.fit()
    start = handle_points(window.plan.poses[0], window.plan.scale)[0]
    drag(window, start, start + QPointF(.45, 0))
    assert p.sections[0].show_l > 0
    window.compression.setValue(41)
    assert window.save_project()
    backup = store.backup(folder)
    assert store.restore(backup).is_file()
    reopened = store.load(1)
    assert reopened.sections[0].show_l == p.sections[0].show_l
    subprocess.run([sys.executable, "-c", """
from sys import argv
from paving_data import KINDS, Store
from paving_quantity import calculate
p = Store(argv[1]).load(1)
assert p.coefficients[KINDS[0]] == '23'
assert p.sections[0].length == '5' and p.sections[0].show_l > 0
assert p.compression == 41 and p.view_mode == 'report'
assert [r.net for r in calculate(p).rows] == [10, 18, 2]
""", str(path)], check=True, cwd=Path(__file__).parent)


def check_pavement_editor(window):
    project = route()
    window.show_project(project)
    assert window.model.headerData(1, Qt.Horizontal) == "포장구분"
    assert window.model.headerData(2, Qt.Horizontal) == "재료"
    assert window.model.headerData(12, Qt.Horizontal) == "비고"
    assert window.model.index(0, 2).data() == "아스콘"
    assert "콘크리트" not in window.subtotals.text() and "호박돌" not in window.subtotals.text()
    window.editor_scroll.ensureWidgetVisible(window.table)
    for row, option in enumerate((0, 1, 2)):
        index = window.model.index(row, 1)
        window.table.setCurrentIndex(index)
        window.table.setFocus()
        window.table.edit(index)
        QApplication.processEvents()
        editor = next(combo for combo in window.table.findChildren(QComboBox) if combo.isVisible())
        assert tuple(editor.itemText(i) for i in range(editor.count())) == ("기층", "표층", "기타")
        editor.showPopup()
        QApplication.processEvents()
        view = editor.view()
        view.setCurrentIndex(view.model().index(option, 0))
        QTest.keyClick(view, Qt.Key_Return)
        QApplication.processEvents()
        assert editor.currentText() == editor.itemText(option), editor.currentText()
        if option == 2:
            event = QInputMethodEvent()
            event.setCommitString("보도 경계부")
            QApplication.sendEvent(editor.lineEdit(), event)
        window.fields["name"].setFocus()
        QApplication.processEvents()
    types = [s.name for s in project.sections]
    assert types == ["기층", "표층", "보도 경계부"], types
    assert window.save_project()
    assert [s.name for s in window.store.load(project.id).sections] == ["기층", "표층", "보도 경계부"]


def check_conditional_columns(window):
    project = Project(name="동측 진입로 포장 복구", sections=[
        section("기층", 10, 2, 0, 0, note="기존 포장 연결부"),
        section("기층", 5, 2, 7.5, 0, note="동측 진입로 부분 복구")])
    window.show_project(project)
    index = window.model.index(1, 3)
    for length, has_deduction in (("5", False), ("6", True), ("5", False)):
        window.model.setData(index, length)
        QTest.qWait(55)
        assert window.table.isColumnHidden(7) != has_deduction
        assert window.table.isColumnHidden(8) != has_deduction
        assert window.model.headerData(6, Qt.Horizontal) == ("총면적(㎡)" if has_deduction else "면적(㎡)")
        assert window.model.headerData(9, Qt.Horizontal) == ("순체적(㎥)" if has_deduction else "체적(㎥)")
        for col in range(window.model.columnCount()):
            if not window.table.isColumnHidden(col):
                title = window.model.headerData(col, Qt.Horizontal)
                header = window.table.horizontalHeader()
                assert window.table.columnWidth(col) > header.fontMetrics().horizontalAdvance(title)
    window.model.setData(index, "6")
    window.model.setData(window.model.index(1, 1), "표층")
    assert window.table.isColumnHidden(7) and not window.plan.calculation.regions
    window.model.setData(index, "5")
    assert window.model.index(1, 6).data() == "10.00"
    assert window.model.index(1, 9).data() == "1.50"
    assert window.save_project()
    return project


def check_custom_material_and_widths(window):
    project = Project(name="보도 포장 재료 물량", contractor="한빛건설", sections=[
        section("기층", 10, 2, 0, 0, note="기존 포장 연결부"),
        section("표층", 5, 2, 6.5, 0, note="기타 재료 적용 구간")])
    window.show_project(project)
    window.editor_scroll.ensureWidgetVisible(window.table)
    assert window.model.index(0, 1).data(Qt.TextAlignmentRole) == Qt.AlignCenter
    index = window.model.index(1, 2)
    window.table.setCurrentIndex(index)
    window.table.setFocus()
    window.table.edit(index)
    QApplication.processEvents()
    editor = next(combo for combo in window.table.findChildren(QComboBox) if combo.isVisible())
    editor.showPopup()
    QApplication.processEvents()
    view = editor.view()
    view.setCurrentIndex(view.model().index(editor.findText("기타"), 0))
    QTest.keyClick(view, Qt.Key_Return)
    QApplication.processEvents()
    event = QInputMethodEvent()
    event.setCommitString("투수 블록")
    QApplication.sendEvent(editor.lineEdit(), event)
    window.fields["name"].setFocus()
    QApplication.processEvents()
    assert project.sections[1].kind == "투수 블록"
    assert window.model.index(1, 11).data() == "미설정"
    assert not window.plan.calculation.has_deduction
    use_dialog(window.edit_coefficients, lambda dialog: dialog.edits["투수 블록"].setText("2.05"))
    assert window.model.index(1, 11).data() == "3.08"
    assert "투수 블록" in window.subtotals.text()
    assert window.save_project()
    assert window.store.load(project.id).sections[1].kind == "투수 블록"

    header = window.table.horizontalHeader()
    window.editor_scroll.ensureWidgetVisible(window.table)
    QTest.qWait(80)
    original = window.table.columnWidth(1)
    edge = QPoint(header.sectionViewportPosition(1) + original - 1, header.height() // 2)
    QTest.mousePress(header.viewport(), Qt.LeftButton, pos=edge)
    QTest.mouseMove(header.viewport(), edge + QPoint(47, 0))
    QTest.mouseRelease(header.viewport(), Qt.LeftButton, pos=edge + QPoint(47, 0))
    chosen = window.table.columnWidth(1)
    assert chosen >= original + 40, (original, chosen)
    window.model.setData(window.model.index(0, 3), "10.1")
    QTest.qWait(400)
    assert window.table.columnWidth(1) == chosen and window.store.detail_widths()[1] == chosen
    assert window.save_project()
    reopened = MainWindow(window.store)
    reopened.show()
    reopened.show_project(window.store.load(project.id))
    QTest.qWait(60)
    assert reopened.table.columnWidth(1) == chosen
    assert reopened.model.index(1, 11).data() == "3.08"
    reopened.reset_detail_widths()
    assert not window.store.detail_widths()
    reopened.close()
    window.reset_detail_widths()
    return project


def check_stable_plan_drag(window):
    original_size = window.size()
    window.resize(1020, 680)
    project = Project(name="드래그 화면 고정 검증", view_mode="true", sections=[
        section("본선", 10, 2, 0, 0), section("인입부", 5, 2, 7, 0)])
    window.show_project(project)
    window.snap_switch.setChecked(False)
    window.table.setColumnWidth(12, 450)
    QTest.qWait(80)
    assert not window.table.isColumnHidden(7)
    plan = window.plan
    plan.fit()
    plan.offset += QPointF(0, 46)
    scrollbar = window.editor_scroll.verticalScrollBar()
    scrollbar.setValue(max(0, scrollbar.maximum() - 8))
    QTest.qWait(45)
    start = plan.screen(center(plan.poses[1])).toPoint()
    screen_start = plan.mapToGlobal(start)
    origin = plan.mapToGlobal(QPoint())
    initial_range = scrollbar.maximum()
    initial_scroll = scrollbar.value()
    initial_header_width = window.table.horizontalHeader().length()
    scale = plan.scale
    QTest.mousePress(plan, Qt.LeftButton, pos=start)
    for dx, overlap in ((57, False), (-35, True), (57, False)):
        QTest.mouseMove(plan, start + QPoint(dx, 0))
        QTest.qWait(75)
        assert plan.dragging and plan.calculation.has_deduction
        assert not window.table.isColumnHidden(7)
        assert window.table.horizontalHeader().length() == initial_header_width
        assert scrollbar.maximum() == initial_range and scrollbar.value() == initial_scroll
        assert plan.mapToGlobal(QPoint()) == origin and plan.scale == scale
        assert project.sections[1].x == 7
        assert math.isclose(plan.drag.preview[project.sections[1].uid].x, 7 + dx / scale, abs_tol=.04)
        assert project.sections[1].y == 0
    # Even an external viewport shift must not be interpreted as pointer movement.
    screen_end = screen_start + QPoint(57, 0)
    scrollbar.setValue(initial_scroll - 28)
    local_end = plan.mapFromGlobal(screen_end)
    stationary = QMouseEvent(QEvent.Type.MouseMove, QPointF(local_end), QPointF(screen_end),
                             Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
    QApplication.sendEvent(plan, stationary)
    assert project.sections[1].y == 0
    assert project.sections[1].x == 7
    QTest.mouseRelease(plan, Qt.LeftButton, pos=local_end)
    QTest.qWait(100)
    assert math.isclose(project.sections[1].x, 7 + 57 / scale, abs_tol=.04)
    assert not plan.dragging and window.table.isColumnHidden(7)
    assert window.table.columnWidth(12) == 450
    assert window.save_project()
    window.reset_detail_widths()
    window.resize(original_size)


def check_pdf(output):
    p = route()
    for row, name in zip(p.sections, ("기층", "표층", "보도 경계부")):
        row.name = name
    p.sections[2].y -= 1
    result = calculate(p)
    assert result.regions[0].area == 5
    single = output / "포장물량산출서_보고용_3구간.pdf"
    write_pdf(single, p)
    large = output / "포장물량산출서_중복공제_다중쪽.pdf"
    p.sections += [section(f"본선 연장 {i:02d}", 10, 3, (i % 7) * 13 - 41,
                           37 + (i // 7) * 10, kind=KINDS[i % 2],
                           note="굴착 후 포장 접합부의 실측 치수를 확인했습니다. " * 2)
                   for i in range(1, 30)]
    write_pdf(large, p)
    for path, expected in ((single, 1), (large, None)):
        preview = PdfPreview(path, lambda: None, None)
        preview.show()
        QApplication.processEvents()
        try:
            count = preview.document.pageCount()
            assert count == expected if expected else count >= 3
            texts = [" ".join(preview.document.getAllText(i).text().split()) for i in range(count)]
            assert "보고용 개략도" in texts[0] and "132.23" in texts[0] and "55.00" in texts[0]
            assert "43.26" in texts[0] and "중복공제 귀속" in texts[0] and "5.00" in texts[0]
            details = [page for page in texts if "길이(m)" in page.replace(" ", "")]
            assert details and all("중복공제" in page and "순면적" in page for page in details)
            assert "상세 합계" in details[-1] and sum(page.count("상세 합계") for page in texts) == 1
            assert "01번에 합산" in " ".join(details) and "특기사항" in texts[-1]
            assert all("합계와 소계는" not in page and "중복공제는" not in page for page in texts)
            assert all("포장구분" in page and "비고" in page and "비고·공제" not in page for page in details)
            assert "아스콘" in texts[0] and "아스팔트콘크리트" not in " ".join(texts)
            if expected:
                summary = texts[0].split("재료별 소계 및 합계", 1)[1].split("중복공제 귀속", 1)[0]
                assert "아스콘" in summary and "콘크리트" not in summary and "호박돌" not in summary
                assert all(name in texts[0] for name in ("기층", "표층", "보도 경계부"))
            if count > 1:
                nav = preview.view.pageNavigator()
                nav.jump(count - 1, QPointF())
                assert nav.currentPage() == count - 1
            print(f"{path.name}: {count} page(s)")
        finally:
            preview.document.close()
            preview.close()


def check_simple_pdf(output, project):
    path = output / "포장물량산출서_중복공제없음.pdf"
    write_pdf(path, project)
    preview = PdfPreview(path, lambda: None, None)
    try:
        assert preview.document.pageCount() == 1
        text = "".join(preview.document.getAllText(0).text().split())
        detail, summary = text.split("재료별소계및합계", 1)
        for block in (detail, summary):
            assert "면적(㎡)" in block and "체적(㎥)" in block
            assert all(name not in block for name in ("중복공제", "순면적", "순체적", "총면적"))
        assert "동측진입로부분복구" in detail and "1.50" in detail
    finally:
        preview.document.close()
        preview.close()


def check_custom_pdf(output, project):
    path = output / "포장물량산출서_기타재료_검증.pdf"
    write_pdf(path, project)
    preview = PdfPreview(path, lambda: None, None)
    try:
        assert preview.document.pageCount() == 1
        text = " ".join(preview.document.getAllText(0).text().split())
        detail, summary = text.split("재료별 소계 및 합계", 1)
        assert "투수 블록" in detail and "투수 블록" in summary and "3.08" in summary
    finally:
        preview.document.close()
        preview.close()


def check_dimension_toggle_and_total(window, output):
    project = route()
    window.show_project(project)
    assert project.show_dimensions
    window.dimension_toggle.click()
    assert not project.show_dimensions and window.dimension_toggle.text() == "치수 표시"
    assert window.save_project()
    project = window.store.load(project.id)
    assert not project.show_dimensions
    window.show_project(project)
    path = output / "포장물량산출서_상세합계_치수숨김.pdf"
    write_pdf(path, project)
    preview = PdfPreview(path, lambda: None, None)
    try:
        assert preview.document.pageCount() == 1
        text = " ".join(preview.document.getAllText(0).text().split())
        diagram, details = text.split("상세 산출표", 1)
        assert all(number in diagram.split() for number in ("01", "02", "03"))
        assert "132.23" not in diagram and "55.00" not in diagram
        assert "상세 합계 230.48 287.37" in details, details
        assert details.index("상세 합계") < details.index("재료별 소계 및 합계")
    finally:
        preview.document.close()
        preview.close()
    window.dimension_toggle.click()
    assert window.project.show_dimensions and window.dimension_toggle.text() == "치수 숨기기"
    window.undo_plan()
    assert not window.project.show_dimensions
    assert window.save_project()


def check_grouped_pdf(output):
    asphalt, concrete, stone = KINDS
    combinations = [
        ("표층", concrete), ("기타", asphalt), ("기층", stone), ("기층", concrete),
        ("기층", asphalt), ("표층", asphalt), ("기타", "투수 블록"), ("기층", asphalt),
        ("보도 경계부", concrete),
    ]
    project = Project(name="포장구분·재료별 산출 검증", show_dimensions=False)
    project.coefficients["투수 블록"] = "2.00"
    project.sections = [section(pavement, 10, 2, (i % 3) * 14, (i // 3) * 5, kind=material)
                        for i, (pavement, material) in enumerate(combinations)]
    sample = output / "포장물량산출서_포장구분_재료별.pdf"
    write_pdf(sample, project)
    order = ["기층 · 아스콘", "기층 · 콘크리트", "기층 · 호박돌", "표층 · 아스콘",
             "표층 · 콘크리트", "기타 · 아스콘", "기타 · 투수 블록", "보도 경계부 · 콘크리트"]
    preview = PdfPreview(sample, lambda: None, None)
    try:
        text = " ".join(" ".join(preview.document.getAllText(i).text().split())
                        for i in range(preview.document.pageCount()))
        offsets = [text.index(title) for title in order]
        assert offsets == sorted(offsets)
        first_group = text[offsets[0]:offsets[1]]
        assert first_group.index("05 기층 아스콘") < first_group.index("08 기층 아스콘")
        assert "상세 합계 90.00 60.00" in text and text.count("상세 합계") == 1, text
        print(f"{sample.name}: {preview.document.pageCount()} page(s)")
    finally:
        preview.document.close()
        preview.close()

    project.sections.extend(section("기층", 10, 2, (i % 7) * 14, 25 + (i // 7) * 5)
                            for i in range(40))
    large = output / "포장물량산출서_그룹_페이지나눔.pdf"
    write_pdf(large, project)
    preview = PdfPreview(large, lambda: None, None)
    try:
        pages = [" ".join(preview.document.getAllText(i).text().split())
                 for i in range(preview.document.pageCount())]
        assert len(pages) >= 3
        assert any("기층 · 아스콘 (계속)" in page and "포장구분" in page for page in pages[2:])
        assert sum(page.count("상세 합계") for page in pages) == 1
        print(f"{large.name}: {len(pages)} page(s)")
    finally:
        preview.document.close()
        preview.close()


def check_section_visibility(window, folder, output):
    store = Store(folder / "visibility.sqlite3")
    assert [store.default_coefficients()[kind] for kind in KINDS] == ["2.30", "2.30", "1.90"]
    window.store = store
    project = Project(name="구간별 개략도 숨김 검증", view_mode="true", sections=[
        section("기층", 40, 2, -20, 0), section("기층", 10, 2, 4, 0),
        section("표층", 8, 2, 0, 4, kind=KINDS[1]),
    ])
    project.coefficients[KINDS[0]] = "2.35"  # Previously saved project value.
    window.show_project(project)
    assert window.save_project()
    window.plan.fit()
    scale, offset = window.plan.scale, QPointF(window.plan.offset)
    hidden_point = window.plan.screen(center(window.plan.poses[0]))
    assert window.plan.hit(hidden_point) == project.sections[0].uid
    quantity = calculate(project)
    assert quantity.rows[1].deduction == 2
    before = project.totals(quantity)
    cell = window.model.index(0, PLAN_VISIBILITY_COLUMN)
    window.table.scrollTo(cell)
    window.editor_scroll.ensureWidgetVisible(window.table)
    QApplication.processEvents()
    click = window.table.visualRect(cell).topLeft() + QPoint(9, 15)
    QTest.mouseClick(window.table.viewport(), Qt.LeftButton, pos=click)
    assert not project.sections[0].show_on_plan and cell.data() == "숨김"
    assert window.plan.hit(hidden_point) == ""
    assert (window.plan.scale, window.plan.offset) == (scale, offset)
    assert project.totals() == before
    assert window.model.index(0, 1).data() == "기층" and "01번에 합산" in window.model.index(1, 12).data()
    window.plan.select_all()
    assert window.plan.selected_ids == {s.uid for s in project.sections[1:]}
    window.undo_plan()
    assert project.sections[0].show_on_plan
    window.table.setCurrentIndex(window.model.index(0, PLAN_VISIBILITY_COLUMN))
    QTest.keyClick(window.table, Qt.Key_Space)
    assert not project.sections[0].show_on_plan
    assert window.save_project()
    reopened = Store(store.path).load(project.id)
    assert [s.show_on_plan for s in reopened.sections] == [False, True, True]
    assert reopened.coefficients[KINDS[0]] == "2.35" and reopened.totals() == before

    path = output / "포장물량산출서_개략도_기층숨김.pdf"
    write_pdf(path, reopened)
    preview = PdfPreview(path, lambda: None, None)
    try:
        assert preview.document.pageCount() == 1
        text = " ".join(preview.document.getAllText(0).text().split())
        diagram, detail = text.split("상세 산출표", 1)
        assert all(number in diagram.split() for number in ("02", "03"))
        assert "01" not in diagram.split() and "40.00" not in diagram
        assert "01 기층 아스콘 40.00" in detail and "01번에 합산" in detail
        print(f"{path.name}: hidden row retained in quantities and detailed PDF table")
    finally:
        preview.document.close()
        preview.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, help="검증 PDF 폴더")
    options = parser.parse_args()
    options.output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    deduction_cases()
    with TemporaryDirectory() as temp:
        folder = Path(temp)
        window = MainWindow(Store(folder / "app.sqlite3"))
        window.show()
        check_projection(window)
        check_handles(window)
        check_pavement_editor(window)
        simple = check_conditional_columns(window)
        custom = check_custom_material_and_widths(window)
        check_stable_plan_drag(window)
        legacy_check(window, folder)
        check_dimension_toggle_and_total(window, options.output)
        check_section_visibility(window, folder, options.output)
        check_independent_layers(window, folder, options.output)
        window.close()
        check_pdf(options.output)
        check_simple_pdf(options.output, simple)
        check_custom_pdf(options.output, custom)
        check_grouped_pdf(options.output)
    print("Projection, eight handle drags, deduction, assignment, legacy restart, and PDF checks passed.")
