"""Project records, quantity calculations, and SQLite storage."""

import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP, getcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

TITLE = "배관공사 포장물량 산출서"
KINDS = ("아스팔트콘크리트", "콘크리트", "호박돌")
LEGACY_KIND = "기타폐기물"
OTHER_MATERIAL = "기타"
MATERIAL_NAME_LIMIT = 60
MATERIALS = (*KINDS, LEGACY_KIND)
DEFAULT_COEFFICIENTS = dict(zip(KINDS, ("2.30", "2.30", "1.90")))
FIELDS = {"name": ("공사명", 100), "number": ("공사번호", 60), "contractor": ("시공사", 100)}
PATTERNS = ("단색", "사선", "교차선", "점")
DEFAULT_STYLES = dict(zip(MATERIALS, (
    ("#555b62", "#242930", "단색"), ("#e4e6e9", "#535963", "사선"),
    ("#bed1c2", "#365648", "교차선"), ("#e5d8bc", "#5f513b", "점"))))
DIMENSIONS = (("length", "길이"), ("width", "폭"), ("depth", "두께"))
PAVEMENT_TYPES = ("기층", "표층", "기타")
HEADERS = ("번호", "포장구분", "재료", "길이(m)", "폭(m)", "두께(m)",
           "총면적(㎡)", "중복공제(㎡)", "순면적(㎡)", "순체적(㎥)", "비중", "중량(t)", "비고")
PLAN_VISIBILITY_COLUMN = len(HEADERS)
DEDUCTION_COLUMNS = (7, 8)
DUPLICATE_NOTE = "중복공제는 실제 형상 기준입니다. 기층과 표층은 서로 겹쳐도 각각 집계합니다."
SCALE_NOTE = "보고용 개략도 · 길이 방향 압축 · 표기 치수는 실제값"
TRUE_SCALE_NOTE = "실축척 개략도 · 길이와 폭 동일 축척"
UNSET = "미설정"
DIMENSION_ERROR = "0보다 큰 숫자 (정수 9자리, 소수 12자리 이내)를 입력하세요."
SECTION_NAME_LIMIT = 100
SECTION_NOTE_LIMIT = 240
PROJECT_NOTE_LIMIT = 2000
NUMBER_PATTERN = re.compile(r"(?:[0-9]{1,9}(?:\.[0-9]{0,12})?|\.[0-9]{1,12})")
getcontext().prec = 100
ZERO = Decimal(0)


def dimension(raw):
    raw = raw.strip()
    if "," in raw:
        if not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{0,12})?", raw):
            return None
        raw = raw.replace(",", "")
    if NUMBER_PATTERN.fullmatch(raw):
        value = Decimal(raw)
        if value > ZERO:
            return value
    return None


def fixed(value, places=2):
    if value is None:
        return "—"
    return format(value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP), f",.{places}f")


def numeric_input(raw):
    return raw.strip().replace(",", "") if dimension(raw) is not None else raw.strip()


def ordinal(index):
    return f"{index + 1:02d}"


def detail_header(column, has_deduction):
    if not has_deduction:
        return {6: "면적(㎡)", 9: "체적(㎥)"}.get(column, HEADERS[column])
    return HEADERS[column]


def coefficient_text(raw):
    return fixed(dimension(raw)) if raw.strip() else UNSET


def material_label(kind):
    return "아스콘" if kind == KINDS[0] else kind


def material_key(name):
    name = " ".join(name.split())
    return KINDS[0] if name == "아스콘" else name


def valid_material_name(name):
    return bool(name) and len(name) <= MATERIAL_NAME_LIMIT and name.isprintable()


def validate_coefficients(values):
    for kind, raw in values.items():
        if not valid_material_name(kind):
            raise ValueError("재료 이름을 확인하세요.")
        if raw.strip() and dimension(raw) is None:
            raise ValueError(f"{material_label(kind)} 비중을 확인하세요. {DIMENSION_ERROR}")


def suspicious_coefficient(kind, raw):
    base = DEFAULT_COEFFICIENTS.get(kind)
    value = dimension(raw)
    return bool(base and value is not None and (value >= Decimal(base) * 5 or value <= Decimal(base) / 5))


def valid_color(value):
    return bool(re.fullmatch(r"#[0-9a-fA-F]{6}", value))


@dataclass
class Quantity:
    count: int = 0
    area: Decimal = ZERO
    volume: Decimal = ZERO
    weight: Decimal = ZERO
    weighed: int = 0
    gross: Decimal = ZERO
    deduction: Decimal = ZERO

    def add(self, row):
        self.count += 1
        if row.net is not None:
            self.gross += row.gross
            self.deduction += row.deduction
            self.area += row.net
        if row.volume is not None:
            self.volume += row.volume
        if row.weight is not None:
            self.weight += row.weight
            self.weighed += 1

    def weight_text(self):
        return UNSET if self.count and not self.weighed else fixed(self.weight, 2)

    def weight_label(self):
        return "계산 완료 구간 소계" if 0 < self.weighed < self.count else "전체 중량 합계"


@dataclass
class Section:
    name: str = ""
    kind: str = KINDS[0]
    length: str = ""
    width: str = ""
    depth: str = ""
    note: str = ""
    x: float | None = None
    y: float | None = None
    angle: float = 0.0
    color: str = ""
    uid: str = field(default_factory=lambda: uuid4().hex)
    show_l: float = 0
    show_w: float = 0
    show_x: float = 0
    show_y: float = 0
    show_on_plan: bool = True

    def dimensions(self):
        return tuple(dimension(getattr(self, key)) for key, _ in DIMENSIONS)

    def cells(self, index, coefficient, row):
        factor = dimension(coefficient)
        evidence = [f"{ordinal(owner)}번과 중복 · {ordinal(owner)}번에 합산" for owner in sorted(row.owners)]
        if row.pending:
            evidence = ["두께 다름 · 귀속 선택 필요"]
        deduction = fixed(-row.deduction if row.deduction else ZERO)
        return (ordinal(index), self.name, material_label(self.kind), *(fixed(v) for v in self.dimensions()),
                fixed(row.gross, 2), deduction, fixed(row.net, 2), fixed(row.volume, 2),
                coefficient_text(coefficient), UNSET if factor is None else fixed(row.weight, 2),
                "\n".join(item for item in (*evidence, self.note) if item))

    def footprint(self):
        length, width, _ = self.dimensions()
        return float(length or 1), float(width or 1)


@dataclass
class Project:
    name: str = ""
    number: str = ""
    contractor: str = ""
    written: str = field(default_factory=lambda: date.today().isoformat())
    note: str = ""
    sections: list[Section] = field(default_factory=list)
    id: int | None = None
    coefficients: dict[str, str] = field(default_factory=lambda: DEFAULT_COEFFICIENTS.copy())
    styles: dict[str, tuple[str, str, str]] = field(default_factory=lambda: DEFAULT_STYLES.copy())
    style_mode: str = "material"
    view_mode: str = "report"
    compression: int = 35
    owners: dict = field(default_factory=dict)
    report_centers: dict[str, tuple[float, float]] = field(default_factory=dict)
    show_dimensions: bool = True

    def material_names(self):
        return tuple(dict.fromkeys((*KINDS, *self.used_materials(), *self.coefficients)))

    def used_materials(self):
        kinds = {section.kind for section in self.sections}
        return (*[kind for kind in MATERIALS if kind in kinds],
                *sorted(kinds.difference(MATERIALS), key=str.casefold))

    def material_style(self, kind):
        return self.styles.get(kind, DEFAULT_STYLES[LEGACY_KIND])

    def scale_note(self):
        return f"{SCALE_NOTE} ({self.compression}%)" if self.view_mode == "report" else TRUE_SCALE_NOTE

    def initialize_layout(self):
        pending = [s for s in self.sections if s.x is None or s.y is None]
        if not pending:
            return
        placed = [s for s in self.sections if s.x is not None and s.y is not None]
        sizes = [s.footprint() for s in self.sections]
        gap = max(1e-6, sorted(max(size) for size in sizes)[len(sizes) // 2] * .22)
        top = min((s.y for s in placed), default=0)
        right = max((s.x + math.hypot(*s.footprint()) / 2 + gap for s in placed), default=0)
        columns = max(1, math.ceil(math.sqrt(len(pending))))
        for start in range(0, len(pending), columns):
            row = pending[start:start + columns]
            x = right
            height = max(s.footprint()[1] for s in row)
            for section in row:
                length, width = section.footprint()
                section.x, section.y = x + length / 2, top + width / 2
                x += length + gap
            top += height + gap

    def validate(self):
        if not self.name.strip():
            raise ValueError("공사명을 입력하세요.")
        for key, (label, limit) in FIELDS.items():
            if len(getattr(self, key)) > limit:
                raise ValueError(f"{label}은(는) {limit}자 이내로 입력하세요.")
        date.fromisoformat(self.written)
        if len(self.note) > PROJECT_NOTE_LIMIT:
            raise ValueError(f"특기사항은 {PROJECT_NOTE_LIMIT}자 이내로 입력하세요.")
        validate_coefficients(self.coefficients)
        if self.style_mode not in ("material", "section") or not set(MATERIALS).issubset(self.styles):
            raise ValueError("도면 스타일을 확인하세요.")
        if self.view_mode not in ("report", "true") or not 5 <= self.compression <= 100:
            raise ValueError("도면 보기 비율을 확인하세요.")
        if any(len(point) != 2 or not all(math.isfinite(value) for value in point)
               for point in self.report_centers.values()):
            raise ValueError("보고용 도면의 배치 좌표를 확인하세요.")
        for kind, (fill, border, pattern) in self.styles.items():
            if not valid_material_name(kind) or not valid_color(fill) or not valid_color(border) or pattern not in PATTERNS:
                raise ValueError("도면 스타일의 색 또는 패턴을 확인하세요.")
        for index, section in enumerate(self.sections):
            if not valid_material_name(section.kind):
                raise ValueError(f"구간 {ordinal(index)}의 재료를 확인하세요.")
            if len(section.name) > SECTION_NAME_LIMIT or len(section.note) > SECTION_NOTE_LIMIT:
                raise ValueError(f"구간 {ordinal(index)}의 포장구분 또는 비고가 최대 길이를 초과합니다.")
            for (_, label), value in zip(DIMENSIONS, section.dimensions()):
                if value is None:
                    raise ValueError(f"구간 {ordinal(index)}의 {label}을(를) 확인하세요. {DIMENSION_ERROR}")
            if any(v is not None and not math.isfinite(v) for v in
                   (section.x, section.y, section.angle, section.show_l, section.show_w, section.show_x, section.show_y)):
                raise ValueError(f"구간 {ordinal(index)}의 배치를 확인하세요.")
            if section.color and not valid_color(section.color):
                raise ValueError(f"구간 {ordinal(index)}의 색을 확인하세요.")

    def totals(self, calculation=None):
        from paving_quantity import calculate
        if calculation is None:
            calculation = calculate(self)
        categories = {kind: Quantity() for kind in self.used_materials()}
        total = Quantity()
        for section, row in zip(self.sections, calculation.rows):
            categories[section.kind].add(row)
            total.add(row)
        return categories, total


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, number TEXT NOT NULL, location TEXT NOT NULL,
    author TEXT NOT NULL, written TEXT NOT NULL, note TEXT NOT NULL,
    modified TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sections (
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    name TEXT NOT NULL, kind TEXT NOT NULL, length TEXT NOT NULL,
    width TEXT NOT NULL, depth TEXT NOT NULL, note TEXT NOT NULL,
    PRIMARY KEY (project_id, position)
);
PRAGMA user_version = 1;
"""

MIGRATE = (
    "ALTER TABLE projects ADD COLUMN contractor TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE projects ADD COLUMN coefficients TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE projects ADD COLUMN styles TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE projects ADD COLUMN style_mode TEXT NOT NULL DEFAULT 'material'",
    "ALTER TABLE sections ADD COLUMN x REAL",
    "ALTER TABLE sections ADD COLUMN y REAL",
    "ALTER TABLE sections ADD COLUMN angle REAL NOT NULL DEFAULT 0",
    "ALTER TABLE sections ADD COLUMN color TEXT NOT NULL DEFAULT ''",
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "UPDATE sections SET kind = '기타폐기물' WHERE kind = '기타'",
    "PRAGMA user_version = 2",
)

MIGRATE_VIEW = (
    "ALTER TABLE projects ADD COLUMN view_mode TEXT NOT NULL DEFAULT 'report'",
    "ALTER TABLE projects ADD COLUMN compression INTEGER NOT NULL DEFAULT 35",
    "ALTER TABLE projects ADD COLUMN owners TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE sections ADD COLUMN uid TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE sections ADD COLUMN show_l REAL NOT NULL DEFAULT 0",
    "ALTER TABLE sections ADD COLUMN show_w REAL NOT NULL DEFAULT 0",
    "ALTER TABLE sections ADD COLUMN show_x REAL NOT NULL DEFAULT 0",
    "ALTER TABLE sections ADD COLUMN show_y REAL NOT NULL DEFAULT 0",
    "UPDATE sections SET uid = lower(hex(randomblob(16)))",
    "UPDATE sections SET kind = '아스팔트콘크리트' WHERE kind = '아스콘'",
    "UPDATE settings SET key = 'v2_coefficients' WHERE key = 'coefficients'",
    "PRAGMA user_version = 3",
)

MIGRATE_REPORT_CENTERS = (
    "ALTER TABLE projects ADD COLUMN report_centers TEXT NOT NULL DEFAULT '{}'",
    "PRAGMA user_version = 4",
)

MIGRATE_DIMENSIONS = (
    "ALTER TABLE projects ADD COLUMN show_dimensions INTEGER NOT NULL DEFAULT 1",
    "PRAGMA user_version = 5",
)

MIGRATE_SECTION_VISIBILITY = (
    "ALTER TABLE sections ADD COLUMN show_on_plan INTEGER NOT NULL DEFAULT 1",
    "PRAGMA user_version = 6",
)
DB_VERSION = 6


def migrate(db, version=1):
    with db:
        db.execute("BEGIN IMMEDIATE")
        for current, statements in ((1, MIGRATE), (2, MIGRATE_VIEW), (3, MIGRATE_REPORT_CENTERS),
                                    (4, MIGRATE_DIMENSIONS), (5, MIGRATE_SECTION_VISIBILITY)):
            if version <= current:
                for statement in statements:
                    db.execute(statement)


def current_material_keys(values):
    return {("아스팔트콘크리트" if kind == "아스콘" else kind): value for kind, value in values.items()}


def read_project(db, project_id):
    row = db.execute("""SELECT id, name, number, contractor, written, note, coefficients, styles,
                               style_mode, view_mode, compression, owners, report_centers, show_dimensions
                      FROM projects WHERE id = ?""", (project_id,)).fetchone()
    if row is None:
        raise ValueError("공사를 찾을 수 없습니다.")
    values = dict(row)
    values["show_dimensions"] = bool(values["show_dimensions"])
    values["coefficients"] = current_material_keys(json.loads(values["coefficients"]))
    values["owners"] = json.loads(values["owners"])
    values["report_centers"] = {uid: tuple(coords) for uid, coords in json.loads(values["report_centers"]).items()}
    saved_styles = {kind: tuple(style) for kind, style in current_material_keys(json.loads(values["styles"])).items()}
    values["styles"] = {**DEFAULT_STYLES, **saved_styles}
    project = Project(**values)
    project.sections = [Section(*row[:-1], show_on_plan=bool(row[-1])) for row in db.execute(
        """SELECT name, kind, length, width, depth, note, x, y, angle, color,
                  uid, show_l, show_w, show_x, show_y, show_on_plan FROM sections
           WHERE project_id = ? ORDER BY position""", (project_id,))]
    project.initialize_layout()
    return project


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def backup_name(prefix):
    return f"{prefix}_{datetime.now():%Y%m%d_%H%M%S_%f}_{uuid4().hex[:6]}.sqlite3"


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(SCHEMA)
                version = 1
            if 1 <= version < DB_VERSION:
                migrate(db, version)
            elif version != DB_VERSION:
                raise ValueError("이 앱에서 지원하는 데이터베이스 버전이 아닙니다.")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def list(self, search=""):
        search = f"%{search.strip().replace('!', '!!').replace('%', '!%').replace('_', '!_')}%"
        with closing(self.connect()) as db:
            return db.execute("""SELECT p.id, p.name, p.number, p.contractor, p.modified,
                                      (SELECT count(*) FROM sections WHERE project_id = p.id) AS count
                               FROM projects AS p
                               WHERE p.name LIKE ? ESCAPE '!' OR p.number LIKE ? ESCAPE '!'
                               ORDER BY p.modified DESC, p.id DESC""", (search, search)).fetchall()

    def load(self, project_id):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            return read_project(db, project_id)

    def save(self, project):
        from paving_quantity import calculate
        project.validate()
        project.initialize_layout()
        calculate(project, remember=True)
        modified = datetime.now().isoformat(timespec="microseconds", sep=" ")
        record = (project.name.strip(), project.number, project.contractor, project.written,
                  project.note, modified, json.dumps(project.coefficients),
                  json.dumps(project.styles), project.style_mode, project.view_mode,
                  project.compression, json.dumps(project.owners), json.dumps(project.report_centers),
                  project.show_dimensions)
        project_id = project.id
        with closing(self.connect()) as db, db:
            if project_id is None:
                project_id = db.execute("""INSERT INTO projects
                    (name, number, contractor, written, note, modified, coefficients, styles,
                     style_mode, view_mode, compression, owners, report_centers, show_dimensions, location, author)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '')""", record).lastrowid
            else:
                updated = db.execute("""UPDATE projects SET name=?, number=?, contractor=?, written=?,
                    note=?, modified=?, coefficients=?, styles=?, style_mode=?, view_mode=?,
                    compression=?, owners=?, report_centers=?, show_dimensions=? WHERE id=?""",
                    (*record, project_id))
                if not updated.rowcount:
                    raise ValueError("저장할 공사를 찾을 수 없습니다.")
                db.execute("DELETE FROM sections WHERE project_id = ?", (project_id,))
            db.executemany("""INSERT INTO sections
                (project_id, position, name, kind, length, width, depth, note, x, y, angle, color,
                 uid, show_l, show_w, show_x, show_y, show_on_plan)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                    (project_id, index, s.name, s.kind, s.length.strip(), s.width.strip(),
                     s.depth.strip(), s.note, s.x, s.y, s.angle, s.color,
                     s.uid, s.show_l, s.show_w, s.show_x, s.show_y, s.show_on_plan)
                    for index, s in enumerate(project.sections)))
        project.id = project_id
        project.name = record[0]

    def default_coefficients(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'coefficients'").fetchone()
            return {**DEFAULT_COEFFICIENTS, **(json.loads(row[0]) if row else {})}

    def save_defaults(self, coefficients):
        validate_coefficients(coefficients)
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('coefficients', ?)",
                       (json.dumps(coefficients),))

    def detail_widths(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'detail_widths'").fetchone()
        if row is None:
            return {}
        saved = json.loads(row[0])
        return {index: width for index in range(PLAN_VISIBILITY_COLUMN + 1)
                if isinstance(width := saved.get(str(index)), int) and 24 <= width <= 1200}

    def save_detail_widths(self, widths):
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('detail_widths', ?)", (json.dumps(widths),))

    def delete(self, project_id):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    def backup(self, folder, prefix="포장물량_백업"):
        target = Path(folder) / backup_name(prefix)
        with TemporaryDirectory(dir=target.parent) as temp:
            staged = Path(temp) / "backup.sqlite3"
            with closing(self.connect()) as source, closing(sqlite3.connect(staged)) as copy:
                source.backup(copy)
            staged.rename(target)
        return target

    def restore(self, path):
        path = Path(path)
        if path.samefile(self.path):
            raise ValueError("현재 사용 중인 데이터베이스입니다. 백업 파일을 선택하세요.")
        with TemporaryDirectory(dir=self.path.parent) as temp:
            staged = Path(temp) / "restore.sqlite3"
            with closing(readonly(path)) as source, closing(sqlite3.connect(staged)) as copy:
                source.backup(copy)
                copy.row_factory = sqlite3.Row
                version = copy.execute("PRAGMA user_version").fetchone()[0]
                if (not 1 <= version <= DB_VERSION
                        or copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                        or copy.execute("PRAGMA foreign_key_check").fetchone() is not None):
                    raise ValueError("복원할 수 없는 백업 파일입니다.")
                if version < DB_VERSION:
                    migrate(copy, version)
                copy.execute("""SELECT id, name, number, contractor, written, note, modified,
                                       coefficients, styles, style_mode, view_mode, compression, owners,
                                       report_centers, show_dimensions
                                FROM projects LIMIT 0""")
                copy.execute("""SELECT project_id, position, name, kind, length, width, depth,
                                       note, x, y, angle, color, uid, show_l, show_w, show_x, show_y, show_on_plan
                                FROM sections LIMIT 0""")
                defaults = copy.execute("SELECT value FROM settings WHERE key = 'coefficients'").fetchone()
                if defaults:
                    validate_coefficients(json.loads(defaults[0]))
                for row in copy.execute("SELECT id FROM projects"):
                    read_project(copy, row[0]).validate()
                safety = self.backup(self.path.parent, "포장물량_복원직전")
                with closing(self.connect()) as live:
                    copy.backup(live)
        return safety
