"""Exercise large projects through the Windows plan editor and export."""

from argparse import ArgumentParser
from dataclasses import asdict
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from app import MainWindow, STYLE
from paving_data import Project, Store, dimension, fixed
from paving_plan import axes, center, handle_points, polygon
from paving_quantity import calculate
from paving_report import FONT_FAMILY, write_pdf
from verify_app import deduction_cases, route, section, use_dialog


def state(project):
    return {s.uid: asdict(s) for s in project.sections}


def info(project):
    result = calculate(project)
    total = project.totals(result)[1]
    return {"rows": list(state(project).values()), "coefficients": project.coefficients,
            "report_centers": {uid: list(position) for uid, position in project.report_centers.items()},
            "owners": json.loads(json.dumps(project.owners)),
            "totals": [fixed(v) for v in (total.gross, total.deduction, total.area, total.volume, total.weight)]}


def fixture():
    p = route()
    p.name, p.note = "124구간 포장 검증", "합계와 공제 귀속은 저장 후 다시 열어 확인했습니다."
    p.sections.extend([section("겹침 가", 10, 2, 180, 0),
                       section("겹침 나", 5, 2, 186.5, 0),
                       section("겹침 다", 1, 2, 184.5, 0),
                       section("스냅 기준", 8, 3, 250, 0),
                       section("스냅 대상", 3, 2, 258, 0)])
    for i in range(116):
        p.sections.append(section("", "4.225", "1.845", 30 + (i % 12) * 11,
                                  38 + (i // 12) * 12, (i * 13) % 90))
    for i, s in enumerate(p.sections):
        s.name = f"검증-{i + 1:03d}"
    return p


def focus_at(w, point, scale=22):
    w.editor_scroll.ensureWidgetVisible(w.plan)
    w.plan.scale = scale
    w.plan.offset = QPointF(w.plan.width() / 2, w.plan.height() / 2) - point * scale
    w.plan.update()
    QApplication.processEvents()


def motion(plan, a, pixels, *, release=True):
    start = plan.screen(a).toPoint()
    QTest.mousePress(plan, Qt.LeftButton, pos=start)
    QTest.mouseMove(plan, start + pixels)
    if release:
        QTest.mouseRelease(plan, Qt.LeftButton, pos=start + pixels)
    return start


def commit_point(plan, point):
    QTest.mouseClick(plan, Qt.LeftButton, pos=plan.screen(point).toPoint())
    QApplication.processEvents()


def check_report_drop(window):
    p = Project(name="보고용 접합 위치 재현", sections=[
        section("본선", 30, 2, 0, 0), section("상대 도형", 8, 2, 25, 0)])
    window.show_project(p)
    plan = window.plan
    window.snap_switch.setChecked(True)
    initial = center(plan.poses[1])
    focus_at(window, center(plan.poses[0]), 20)
    start = motion(plan, center(plan.poses[0]), QPoint(200, 0), release=False)
    preview = center(plan.drag.preview[p.sections[0].uid])
    QTest.mouseRelease(plan, Qt.LeftButton, pos=start + QPoint(200, 0))
    QTest.qWait(85)
    assert center(plan.poses[0]) == preview
    assert center(plan.poses[1]) == initial and p.sections[1].x == 25
    assert not plan.calculation.has_deduction and plan.scale == 20
    assert abs(p.sections[0].x - 6) < 1e-6 and p.sections[0].y == 0
    assert window.save_project()
    reloaded = window.store.load(p.id)
    window.show_project(reloaded)
    assert center(plan.poses[0]) == preview and center(plan.poses[1]) == initial
    # A second placement previews a visual edge snap, with the same stationary target.
    focus_at(window, center(plan.poses[0]), 22)
    delta = polygon(plan.poses[1]).boundingRect().left() - polygon(plan.poses[0]).boundingRect().right()
    start = motion(plan, center(plan.poses[0]), QPoint(round(delta * plan.scale) + 2, 0), release=False)
    preview = center(plan.drag.preview[p.sections[0].uid])
    QTest.mouseRelease(plan, Qt.LeftButton, pos=start + QPoint(round(delta * plan.scale) + 2, 0))
    assert center(plan.poses[0]) == preview and center(plan.poses[1]) == initial
    assert isclose(polygon(plan.poses[0]).boundingRect().right(),
                   polygon(plan.poses[1]).boundingRect().left(), abs_tol=1e-8)
    assert not plan.calculation.has_deduction
    window.undo_plan()
    assert info(window.project) == info(p)
    assert window.save_project()
    # A visually intentional overlap still counts, and legacy hidden overlaps stay explicit.
    motion(plan, center(plan.poses[0]), QPoint(350, 0))
    assert plan.calculation.has_deduction
    hidden = Project(name="기존 중복 분리 확인", sections=[
        section("기존 본선", 30, 2, 10, 0), section("상대 도형", 8, 2, 25, 0)])
    hidden.report_centers = {s.uid: (s.x, s.y) for s in hidden.sections}
    window.save_project()
    window.show_project(hidden)
    assert plan.calculation.has_deduction and "실축척에서만 겹침" in window.overlap_note.text()
    print("Report drop: hidden new overlap prevented, intentional overlap counted, snap and restart stable")


def check_plan_plus_and_deselect(window):
    p = Project(name="즉시 구간 추가", sections=[section("기층", 12, 3, 0, 0)])
    window.show_project(p)
    plan = window.plan
    baseline = state(p)
    scale, offset = plan.scale, QPointF(plan.offset)
    for count in range(2, 7):
        window.plan_add.click()
        a = p.sections[-1]
        assert a.name == "표층" and a.depth == "0.05" and len(p.sections) == count
        assert plan.selected_ids == {a.uid} and not plan.placement
        assert plan.scale == scale and plan.offset == offset and not plan.calculation.has_deduction
        assert state(p)[p.sections[0].uid] == baseline[p.sections[0].uid]
    window.set_plan_mode("range")
    plan.select_all()
    blank = QPoint(2, 2)
    QTest.mouseClick(plan, Qt.LeftButton, pos=blank)
    assert not plan.selected_ids and len(p.sections) == 6 and plan.offset == offset
    window.set_plan_mode("move")
    assert window.save_project()
    assert all(row.depth == "0.05" and row.name == "표층" for row in window.store.load(p.id).sections[1:])
    print("Round plus adds immediately in open space; blank click clears selection; defaults survive restart")


def sequence(w):
    p, plan = w.project, w.plan
    baseline = info(p)
    zoom = plan.scale
    w.table.setColumnWidth(12, 430)
    w.table.horizontalScrollBar().setValue(w.table.horizontalScrollBar().maximum())
    w.table.selectRow(62)
    w.table.scrollTo(w.model.index(123, 1))
    w.resize(1110, 730)
    QTest.qWait(75)
    assert info(p) == baseline and plan.scale == zoom
    print("124 rows: table width, selection, scrolling and window resize preserve geometry and zoom")

    for mode in ("true", "report"):
        w.view_mode.setCurrentIndex(w.view_mode.findData(mode))
        w.snap_switch.setChecked(False)
        for row in (0, 61, 123):
            uid = p.sections[row].uid
            plan.select({uid})
            focus_at(w, center(plan.poses[row]), 28 if row else 5)
            prior = state(p)
            start = motion(plan, center(plan.poses[row]), QPoint(25, -12), release=False)
            assert plan.drag and set(plan.drag.preview) == {uid} and state(p) == prior
            if row == 0:
                QTest.keyClick(plan, Qt.Key_Escape)
            elif row == 61:
                QApplication.sendEvent(w, QEvent(QEvent.Type.WindowDeactivate))
            else:
                QTest.mouseRelease(plan, Qt.LeftButton, pos=QPoint(plan.width() + 5, start.y()))
                assert state(p)[uid] != prior[uid]
                assert all(value == prior[k] for k, value in state(p).items() if k != uid)
                w.undo_plan()
            assert not plan.dragging and state(p) == prior
            w.rotate_plan(90)
            assert state(p)[uid]["angle"] != prior[uid]["angle"]
            assert all(value == prior[k] for k, value in state(p).items() if k != uid)
            w.undo_plan()
            for side, direction in ((0, 1), (1, -1)):
                plan.select({uid})
                pose = plan.poses[row]
                scale = 36 if row else 5
                handle = handle_points(pose, scale)[0 if side == 0 else 3]
                focus_at(w, handle, scale)
                old = p.sections[row]
                axis = axes(old.angle)[side] * direction
                anchor = center(old) - axis * old.footprint()[side] / 2
                motion(plan, handle, QPoint(round(axis.x() * 15), round(axis.y() * 15)))
                new = p.sections[row]
                assert new.footprint()[side] > old.footprint()[side] or state(p)[uid] != prior[uid]
                after = center(new) - axis * new.footprint()[side] / 2
                assert isclose(anchor.x(), after.x(), abs_tol=1e-7) and isclose(anchor.y(), after.y(), abs_tol=1e-7)
                assert all(value == prior[k] for k, value in state(p).items() if k != uid)
                w.undo_plan()
        # Snap the short target's left edge to the reference's right edge.
        w.snap_switch.setChecked(True)
        plan.select({p.sections[7].uid})
        focus_at(w, center(plan.poses[7]), 28)
        before = state(p)
        delta = polygon(plan.poses[6]).boundingRect().right() - polygon(plan.poses[7]).boundingRect().left()
        motion(plan, center(plan.poses[7]), QPoint(round(delta * plan.scale) + 1, 0))
        assert isclose(p.sections[7].x, 255.5, abs_tol=1e-7)
        assert all(v == before[k] for k, v in state(p).items() if k != p.sections[7].uid)
        w.undo_plan()
        w.snap_switch.setChecked(False)

        # Start grouping from the last row, with distant rows outside the view.
        focus_at(w, center(plan.poses[-1]), 30)
        plan.setFocus()
        QTest.keyClick(plan, Qt.Key_A, Qt.ControlModifier)
        assert len(plan.selected_ids) == 124
        if mode == "report":
            joint = center(plan.poses[1]) - center(plan.poses[0])
        start = center(plan.poses[-1])
        previous = info(p)
        motion(plan, start, QPoint(30, 15), release=False)
        assert info(p) == previous
        end = plan.screen(start).toPoint() + QPoint(30, 15)
        QTest.mouseRelease(plan, Qt.LeftButton, pos=end)
        moved = info(p)
        for old, new in zip(previous["rows"], moved["rows"]):
            assert isclose(new["x"] - old["x"], 1, abs_tol=1e-9)
            assert isclose(new["y"] - old["y"], .5, abs_tol=1e-9)
            assert {k: v for k, v in new.items() if k not in ("x", "y")} == {
                k: v for k, v in old.items() if k not in ("x", "y")}
        assert previous["totals"] == moved["totals"] and previous["owners"] == moved["owners"]
        if mode == "report":
            assert (center(plan.poses[1]) - center(plan.poses[0]) - joint).manhattanLength() < 1e-8
        w.undo_plan()
        assert info(p) == previous

        # Add with typed decimal/grouping values, edit by double-click, duplicate,
        # select both isolated shapes with a box, move and delete as one operation.
        p0 = state(p)
        focus_at(w, QPointF(280, 20), 16)
        w.open_quick_edit()
        for key, value in (("length", "4.225"), ("width", "2.000"), ("depth", "0.151")):
            w.quick_fields[key].setText(value)
        w.apply_quick_edit()
        assert len(p.sections) == 124 and plan.placement
        commit_point(plan, QPointF(276, 21))
        uid = p.sections[-1].uid
        assert len(p.sections) == 125 and plan.selected_ids == {uid}
        assert all(state(p)[k] == v for k, v in p0.items())
        QTest.mouseDClick(plan, Qt.LeftButton, pos=plan.screen(center(plan.poses[-1])).toPoint())
        assert w.quick_panel.isVisible() and w.quick_uid == uid
        w.quick_fields["name"].setText("임시 편집")
        w.apply_quick_edit()
        assert p.sections[-1].name == "임시 편집" and p.sections[-1].length == "4.225"
        w.copy_plan_selection()
        commit_point(plan, QPointF(285, 21))
        clone = p.sections[-1].uid
        assert len(p.sections) == 126 and clone != uid
        w.set_plan_mode("range")
        start = plan.screen(QPointF(271, 17)).toPoint()
        end = plan.screen(QPointF(291, 25)).toPoint()
        QTest.mousePress(plan, Qt.LeftButton, pos=start)
        QTest.mouseMove(plan, end)
        QTest.mouseRelease(plan, Qt.LeftButton, pos=end)
        assert plan.selected_ids == {uid, clone}, plan.selected_ids
        assert len(w.table.selectionModel().selectedRows()) == 2
        delta = p.sections[-1].x - p.sections[-2].x
        w.copy_plan_selection()
        commit_point(plan, QPointF(287, 28))
        assert len(p.sections) == 128 and len(plan.selected_ids) == 2
        assert isclose(p.sections[-1].x - p.sections[-2].x, delta, abs_tol=1e-8)
        w.undo_plan()
        assert plan.selected_ids == {uid, clone}
        unchanged = state(p)
        motion(plan, center(plan.poses[-1]), QPoint(16, 15))
        assert all(value == state(p)[k] for k, value in unchanged.items() if k not in (uid, clone))
        assert p.sections[-1].x != unchanged[clone]["x"]
        def accept_delete(dialog):
            assert "2개" in dialog.text()
            next(button for button in dialog.buttons() if button.text() == "삭제").click()
        use_dialog(w.remove_plan_selection, accept_delete)
        assert len(p.sections) == 124
        w.undo_plan()
        assert len(p.sections) == 126 and plan.selected_ids == {uid, clone}
        w.undo_plan()
        w.undo_plan()
        w.undo_plan()
        w.undo_plan()
        assert state(p) == p0 and len(p.sections) == 124
        w.set_plan_mode("move")
        # Cancel a pending addition without leaving a row behind.
        w.open_quick_edit()
        w.apply_quick_edit()
        QTest.keyClick(plan, Qt.Key_Escape)
        assert not plan.placement and len(p.sections) == 124
        print(mode, "single motion, outside release, Esc/deactivation, two handles, snap, group move and plan CRUD passed")

    # A partial translation changes only the two selected IDs and clears the triple overlap.
    plan.select({p.sections[4].uid, p.sections[5].uid})
    focus_at(w, center(plan.poses[4]), 26)
    old = info(p)
    motion(plan, center(plan.poses[4]), QPoint(0, 113))
    assert info(p)["totals"][1] == "2.00"
    moving = {p.sections[4].uid, p.sections[5].uid}
    assert all(state(p)[row["uid"]] == row for row in old["rows"] if row["uid"] not in moving)
    w.undo_plan()
    assert info(p) == old
    w.resize_mode.setCurrentIndex(w.resize_mode.findData(True))
    plan.select({p.sections[4].uid})
    handle = handle_points(plan.poses[4], 40)[0]
    focus_at(w, handle, 40)
    old = info(p)
    motion(plan, handle, QPoint(13, 0))
    now = info(p)
    assert now["totals"] == old["totals"] and now["owners"] == old["owners"]
    assert p.sections[4].length == old["rows"][4]["length"] and p.sections[4].show_l != old["rows"][4]["show_l"]
    # Keep the override for the restart check. Reorder by ID and undo without renumbering ownership.
    uid = p.sections[4].uid
    w.table.setCurrentIndex(w.model.index(4, 1))
    w.move_section(-1)
    assert p.sections[3].uid == uid and w.model.index(3, 0).data() == "04"
    assert info(p)["totals"] == old["totals"] and info(p)["owners"] == old["owners"]
    w.undo_plan()
    assert state(p)[uid] == {row["uid"]: row for row in now["rows"]}[uid]
    assert w.model.index(0, 3).data() == "132.23" and p.sections[0].length == "132.226"
    w.model.setData(w.model.index(8, 3), "1,234.567")
    assert w.model.index(8, 3).data() == "1,234.57" and dimension("1,234.56") == dimension("1234.56")
    w.undo_plan()
    assert w.save_project()
    print("Partial move, report-only size, stable ownership after reordering, and exact raw decimals passed")


def main():
    parser = ArgumentParser()
    parser.add_argument("pdf", type=Path)
    args = parser.parse_args()
    app = QApplication([])
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    deduction_cases()
    with TemporaryDirectory() as folder:
        store = Store(Path(folder) / "구간.sqlite3")
        window = MainWindow(store)
        window.show()
        check_report_drop(window)
        check_plan_plus_and_deselect(window)
        window.show_project(fixture())
        sequence(window)
        saved = info(window.project)
        print("Saved totals (gross, deduction, net, volume, weight):", *saved["totals"])
        oracle = Path(folder) / "expected.json"
        oracle.write_text(json.dumps(saved), encoding="utf-8")
        project_id = window.project.id
        window.close()
        subprocess.run([sys.executable, "-c", """
from pathlib import Path
from sys import argv
import json
from PySide6.QtWidgets import QApplication
from app import MainWindow
from paving_data import Store
from paving_report import write_pdf
from verify_workspace import info
a=QApplication([])
w=MainWindow(Store(argv[1]))
w.show()
w.show_project(w.store.load(int(argv[2])))
a.processEvents()
assert w.model.rowCount() == 124
assert info(w.project) == json.loads(Path(argv[3]).read_text(encoding='utf-8'))
write_pdf(Path(argv[4]), w.project)
w.close()
print('Separate Qt process reopened all 124 rows and generated the PDF.')
""", str(store.path), str(project_id), str(oracle), str(args.pdf.resolve())], check=True)


if __name__ == "__main__":
    main()
