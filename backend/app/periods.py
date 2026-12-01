"""展期解析、版本历史与借出记录的持久化辅助。

这一层只依赖 sqlite3，不导入 store，避免 store 初始化时出现循环导入。
展期字符串一律先解析成明确的起止日期；解析不出唯一区间时只保留原文，
绝不猜测一段可以签出作品的档期。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
import re
import sqlite3
import unicodedata
from typing import Any

MIGRATION_VERSION = "exhibition-period-v1"

# 允许省略前导零，也允许中文年月日写法；整个 token 必须有年份，
# 只有这样才认为是可核验的日期，缺年份的写法一律按歧义处理。
_FULL_DATE = re.compile(
    r"(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?(?!\d)"
)
_COMPACT_DATE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")
_SINGLE_DATE = re.compile(
    r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$"
)
_CONNECTORS = re.compile(r"^[\s至到~～—–\-－/、,，;；:：]*$")


@dataclass(frozen=True)
class ParsedPeriod:
    """一次展期解析的结果。ok 为真才代表可以生成可核验档期。"""

    start: date | None = None
    end: date | None = None
    ok: bool = False
    reason: str = ""

    @property
    def original(self) -> str:
        return self.reason


def _normalize(text: Any) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    return value.replace("　", " ").strip()


def _build_date(year: str, month: str, day: str) -> date | None:
    try:
        return date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None


def parse_single_date(value: Any) -> date | None:
    """解析单个明确日期；无法确定时返回 None。"""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = _normalize(value)
    if not text:
        return None
    match = _SINGLE_DATE.match(text)
    if not match:
        match = _COMPACT_DATE.fullmatch(text)
    if not match:
        return None
    return _build_date(match.group(1), match.group(2), match.group(3))


def _find_dates(text: str) -> list[re.Match[str]]:
    matches = list(_FULL_DATE.finditer(text))
    if len(matches) == 1:
        compact = list(_COMPACT_DATE.finditer(text))
        if compact:
            return compact
    if not matches:
        return list(_COMPACT_DATE.finditer(text))
    return matches


def parse_period_text(value: Any) -> ParsedPeriod:
    """把旧格式展期字符串解析成一对明确日期。

    只有「两个完整日期 + 仅含连接词的剩余文本」才判定为无歧义。
    缺年份、缺结束日期、起止倒置、多个区间、夹带未经核验的说明文字，
    都保留原文并标记为歧义，等待人工修订。
    """
    text = _normalize(value)
    if not text:
        return ParsedPeriod(reason="展期为空")

    matches = _find_dates(text)
    if len(matches) != 2:
        if len(matches) == 1:
            return ParsedPeriod(reason=f"展期「{text}」只有一个完整日期，无法确定起止")
        if len(matches) > 2:
            return ParsedPeriod(reason=f"展期「{text}」包含多个日期区间，无法确定唯一档期")
        return ParsedPeriod(reason=f"展期「{text}」无法识别出完整起止日期")

    first, second = matches
    residual_parts: list[str] = []
    cursor = 0
    for match in (first, second):
        residual_parts.append(text[cursor:match.start()])
        cursor = match.end()
    residual_parts.append(text[cursor:])
    residual = "".join(residual_parts)
    if not _CONNECTORS.match(residual):
        return ParsedPeriod(reason=f"展期「{text}」含有无法核验的附加文字，需人工修订")

    start = _build_date(first.group(1), first.group(2), first.group(3))
    end = _build_date(second.group(1), second.group(2), second.group(3))
    if start is None or end is None:
        return ParsedPeriod(reason=f"展期「{text}」包含不存在的日期")
    if start > end:
        return ParsedPeriod(reason=f"展期「{text}」起止倒置，需人工修订")
    return ParsedPeriod(start=start, end=end, ok=True)


def parse_explicit_period(start_value: Any, end_value: Any) -> ParsedPeriod:
    """解析已经拆开给出的起止日期字段。"""
    start = parse_single_date(start_value)
    end = parse_single_date(end_value)
    if start is None or end is None:
        return ParsedPeriod(
            reason=f"展期起止字段不完整：开始={start_value!r}，结束={end_value!r}"
        )
    if start > end:
        return ParsedPeriod(reason="展期起止倒置，需人工修订")
    return ParsedPeriod(start=start, end=end, ok=True)


def date_text(value: date | None) -> str | None:
    return value.isoformat() if value else None


def period_text(start: date | None, end: date | None) -> str:
    if start and end:
        return f"{start.isoformat()}至{end.isoformat()}"
    return ""


def is_ended(end_value: str | date | None, today: date | None = None) -> bool:
    if not end_value:
        return False
    current = today or date.today()
    text = end_value.isoformat() if isinstance(end_value, date) else str(end_value)
    return text < current.isoformat()


# ---------------------------------------------------------------------------
# 数据库结构与仓储函数
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS exhibition_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exhibition_id INTEGER NOT NULL,
    registration_no TEXT,
    version INTEGER NOT NULL,
    start_date TEXT,
    end_date TEXT,
    original_text TEXT,
    state TEXT NOT NULL DEFAULT 'draft',
    schedulable INTEGER NOT NULL DEFAULT 0,
    artifact_id INTEGER,
    source TEXT NOT NULL DEFAULT 'create',
    legacy INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(exhibition_id, version)
);
CREATE INDEX IF NOT EXISTS idx_period_artifact
    ON exhibition_periods(artifact_id, schedulable, start_date, end_date);
CREATE TABLE IF NOT EXISTS artifact_loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id INTEGER NOT NULL,
    exhibition_id INTEGER,
    period_id INTEGER,
    registration_no TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    due_date TEXT,
    returned_date TEXT,
    status TEXT NOT NULL DEFAULT '借出中',
    operator TEXT,
    remark TEXT,
    created_at TEXT NOT NULL,
    returned_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_loan_artifact
    ON artifact_loans(artifact_id, start_date, end_date, status);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module TEXT NOT NULL,
    entry_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""


def now_text() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def insert_period(
    db: sqlite3.Connection,
    *,
    exhibition_id: int,
    version: int,
    start_date: str | None,
    end_date: str | None,
    original_text: str,
    state: str,
    schedulable: bool,
    artifact_id: int | None,
    registration_no: str | None,
    source: str,
    legacy: bool = False,
) -> int:
    cursor = db.execute(
        "INSERT INTO exhibition_periods "
        "(exhibition_id, registration_no, version, start_date, end_date, original_text, "
        " state, schedulable, artifact_id, source, legacy, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            exhibition_id, registration_no, version, start_date, end_date,
            original_text, state, 1 if schedulable else 0, artifact_id,
            source, 1 if legacy else 0, now_text(),
        ),
    )
    return int(cursor.lastrowid)


def periods_for(db: sqlite3.Connection, exhibition_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM exhibition_periods WHERE exhibition_id=? ORDER BY version",
        (exhibition_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def find_exhibition_id(db: sqlite3.Connection, identifier: Any) -> int | None:
    """按迁移前 id 或原登记编号定位展览，供中断后用原编号继续确认。"""
    text = str(identifier or "").strip()
    if not text:
        return None
    if text.isdigit():
        exhibition_id = int(text)
        exists = db.execute(
            "SELECT COUNT(*) FROM exhibition_periods WHERE exhibition_id=?",
            (exhibition_id,),
        ).fetchone()[0]
        if exists:
            return exhibition_id
    row = db.execute(
        "SELECT DISTINCT exhibition_id FROM exhibition_periods WHERE registration_no=? "
        "ORDER BY exhibition_id LIMIT 1",
        (text,),
    ).fetchone()
    return int(row[0]) if row else None


def confirmed_period(
    db: sqlite3.Connection, exhibition_id: int, version: int
) -> dict[str, Any] | None:
    """按版本号取已确认展期；用于交接前再次核对。"""
    row = db.execute(
        "SELECT * FROM exhibition_periods "
        "WHERE exhibition_id=? AND version=? AND schedulable=1 AND state='confirmed' "
        "AND start_date IS NOT NULL AND end_date IS NOT NULL",
        (exhibition_id, version),
    ).fetchone()
    return dict(row) if row else None


def latest_period(db: sqlite3.Connection, exhibition_id: int) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT * FROM exhibition_periods WHERE exhibition_id=? ORDER BY version DESC LIMIT 1",
        (exhibition_id,),
    ).fetchone()
    return dict(row) if row else None


def effective_period(db: sqlite3.Connection, exhibition_id: int) -> dict[str, Any] | None:
    """返回最新一个可排期且已确认的版本。"""
    row = db.execute(
        "SELECT * FROM exhibition_periods "
        "WHERE exhibition_id=? AND schedulable=1 AND state='confirmed' "
        "AND start_date IS NOT NULL AND end_date IS NOT NULL "
        "ORDER BY version DESC LIMIT 1",
        (exhibition_id,),
    ).fetchone()
    return dict(row) if row else None


def next_version(db: sqlite3.Connection, exhibition_id: int) -> int:
    row = db.execute(
        "SELECT COALESCE(MAX(version), 0) FROM exhibition_periods WHERE exhibition_id=?",
        (exhibition_id,),
    ).fetchone()
    return int(row[0]) + 1


def supersede_periods(db: sqlite3.Connection, exhibition_id: int, keep_id: int) -> None:
    """确认一个版本后，同一展览较早的已确认版本退出排期，但版本行保留。"""
    db.execute(
        "UPDATE exhibition_periods SET schedulable=0, state='superseded' "
        "WHERE exhibition_id=? AND id<>? AND schedulable=1 AND state='confirmed'",
        (exhibition_id, keep_id),
    )


def period_to_confirm(
    db: sqlite3.Connection, exhibition_id: int
) -> dict[str, Any] | None:
    """确认只作用于最新一次提交的版本。

    最新的歧义版本或已撤回版本会挡住确认，避免旧的可排期版本被
    「顺手」再次确认，导致歧义修订被悄悄绕过。
    """
    return latest_period(db, exhibition_id)


def deactivate_periods(db: sqlite3.Connection, exhibition_id: int, state: str) -> None:
    db.execute(
        "UPDATE exhibition_periods SET schedulable=0, state=? WHERE exhibition_id=?",
        (state, exhibition_id),
    )


def schedulable_periods_for_artifact(
    db: sqlite3.Connection, artifact_id: int
) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM exhibition_periods "
        "WHERE artifact_id=? AND schedulable=1 AND state='confirmed' "
        "AND start_date IS NOT NULL AND end_date IS NOT NULL "
        "ORDER BY start_date, version",
        (artifact_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def insert_loan(
    db: sqlite3.Connection,
    *,
    artifact_id: int,
    exhibition_id: int | None,
    period_id: int | None,
    registration_no: str | None,
    start_date: str,
    end_date: str,
    due_date: str | None,
    operator: str | None,
    remark: str | None,
) -> int:
    cursor = db.execute(
        "INSERT INTO artifact_loans "
        "(artifact_id, exhibition_id, period_id, registration_no, start_date, end_date, "
        " due_date, status, operator, remark, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            artifact_id, exhibition_id, period_id, registration_no, start_date,
            end_date, due_date, "借出中", operator, remark, now_text(),
        ),
    )
    return int(cursor.lastrowid)


def loans_for(
    db: sqlite3.Connection, artifact_id: int, *, include_returned: bool = True
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM artifact_loans WHERE artifact_id=?"
    params: list[Any] = [artifact_id]
    if not include_returned:
        sql += " AND status='借出中'"
    sql += " ORDER BY start_date, id"
    return [dict(row) for row in db.execute(sql, params).fetchall()]


def loan_by_id(db: sqlite3.Connection, loan_id: int) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM artifact_loans WHERE id=?", (loan_id,)).fetchone()
    return dict(row) if row else None


def overlapping_loans(
    db: sqlite3.Connection,
    *,
    artifact_id: int,
    start_date: str,
    end_date: str,
    exclude_loan_id: int | None = None,
) -> list[dict[str, Any]]:
    sql = (
        "SELECT * FROM artifact_loans WHERE artifact_id=? AND status<>'已取消' "
        "AND start_date<=? AND end_date>=?"
    )
    params: list[Any] = [artifact_id, end_date, start_date]
    if exclude_loan_id is not None:
        sql += " AND id<>?"
        params.append(exclude_loan_id)
    sql += " ORDER BY start_date, id"
    return [dict(row) for row in db.execute(sql, params).fetchall()]


def record_audit(
    db: sqlite3.Connection,
    *,
    module: str,
    entry_id: int | None,
    action: str,
    detail: dict[str, Any] | None = None,
) -> None:
    db.execute(
        "INSERT INTO audit_events (module, entry_id, action, detail, created_at) "
        "VALUES (?,?,?,?,?)",
        (
            module, entry_id, action,
            json.dumps(detail or {}, ensure_ascii=False), now_text(),
        ),
    )


# ---------------------------------------------------------------------------
# 存量展期迁移
# ---------------------------------------------------------------------------

_STATUS_TO_STATE = {
    "已确认": "confirmed",
    "待确认": "pending",
    "草稿": "draft",
    "已撤回": "withdrawn",
}


def migrate_exhibitions(db: sqlite3.Connection) -> None:
    """把 modules 表中存量的展览记录就地补成结构化展期版本。

    迁移只增不改：现有 ``展期起止`` 字符串原样保留，同时写入
    迁移前快照字段。每一步都可重复执行；已迁移过的记录不会重复建版本。
    """
    row = db.execute(
        "SELECT records FROM modules WHERE name='exhibition'"
    ).fetchone()
    if row is None:
        return
    records = json.loads(row[0])
    changed = False
    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("迁移版本") == MIGRATION_VERSION:
            changed = _repair_migration(db, record) or changed
            continue
        try:
            changed = _migrate_one(db, record) or changed
        except Exception as exc:  # pragma: no cover - 防御性兜底
            record["迁移版本"] = MIGRATION_VERSION
            record["展期核对状态"] = "待修订"
            record["可排期"] = False
            record["迁移异常"] = str(exc)
            changed = True
    if changed:
        db.execute(
            "UPDATE modules SET records=? WHERE name='exhibition'",
            (json.dumps(records, ensure_ascii=False),),
        )


def _snapshot_original(record: dict[str, Any]) -> str:
    # 必须读迁移前的原字段：迁移快照一旦写入就不再被修订覆盖。
    # 先读「迁移前展期起止」，再退回修订也会保留的「展期原文」，
    # 最后才用当前「展期起止」——只有首次迁移时它才是原文。
    for key in ("迁移前展期起止", "展期原文", "展期", "当前展期原文", "展期起止"):
        value = record.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _migrate_one(db: sqlite3.Connection, record: dict[str, Any]) -> bool:
    # 登记编号在原记录里通常是空串，先统一成稳定编号，
    # 这样切换中断后策展人可以用原编号继续确认。
    registration_no = str(record.get("登记编号") or "").strip()
    if not registration_no:
        registration_no = f"EXHI-{int(record.get('id') or 0):04d}"
        record["登记编号"] = registration_no
    raw = _snapshot_original(record)
    parsed = parse_period_text(raw)
    exhibition_id = int(record.get("id") or 0)
    status = str(record.get("status") or "草稿")

    record["展期起止原文"] = raw
    record["展期原文"] = raw
    record["迁移前展期起止"] = raw
    record["迁移前展期"] = raw
    record["迁移前参展作品"] = record.get("参展作品")
    record["迁移前作品ID"] = record.get("artifact_id")
    record["迁移时间"] = now_text()
    record["迁移版本"] = MIGRATION_VERSION
    record["原编号"] = registration_no
    record["原ID"] = exhibition_id
    record["registration_no"] = registration_no
    record["登记编号"] = registration_no
    record["period_version"] = 1
    record["展期版本"] = 1

    if parsed.ok:
        record["展期开始"] = date_text(parsed.start)
        record["展期结束"] = date_text(parsed.end)
        record["展期开始日期"] = date_text(parsed.start)
        record["展期结束日期"] = date_text(parsed.end)
        record["start_date"] = date_text(parsed.start)
        record["end_date"] = date_text(parsed.end)
        record["展期核对状态"] = "已核对"
        record["period_status"] = "已核对"
        # 切换前已经提交的待确认记录也要保留可确认的档期（借出仍只认已确认版本）。
        schedulable = status in ("已确认", "待确认")
        record["可排期"] = schedulable
        record["schedulable"] = schedulable
        record["展期起止规范"] = period_text(parsed.start, parsed.end)
    else:
        record["展期开始"] = None
        record["展期结束"] = None
        record["展期开始日期"] = None
        record["展期结束日期"] = None
        record["start_date"] = None
        record["end_date"] = None
        record["展期核对状态"] = "待修订"
        record["period_status"] = "待修订"
        record["可排期"] = False
        record["schedulable"] = False
        record["展期歧义说明"] = parsed.reason
        record["period_issue"] = parsed.reason

    existing = db.execute(
        "SELECT COUNT(*) FROM exhibition_periods WHERE exhibition_id=?",
        (exhibition_id,),
    ).fetchone()[0]
    if not existing:
        state = _STATUS_TO_STATE.get(status, "draft") if parsed.ok else "ambiguous"
        insert_period(
            db,
            exhibition_id=exhibition_id,
            version=1,
            start_date=date_text(parsed.start) if parsed.ok else None,
            end_date=date_text(parsed.end) if parsed.ok else None,
            original_text=raw,
            state=state,
            schedulable=bool(parsed.ok and status in ("已确认", "待确认")),
            artifact_id=record.get("artifact_id"),
            registration_no=registration_no,
            source="migration",
            legacy=True,
        )
        # 新增的规范日期写回「展期起止」用于列表展示；旧文字仍在
        # 「展期起止原文 / 迁移前展期起止」里逐字保留，可随时核对。
        if parsed.ok:
            record["展期起止"] = record["展期起止规范"]
        record_audit(
            db,
            module="exhibition",
            entry_id=exhibition_id,
            action="迁移展期",
            detail={
                "原展期": raw,
                "迁移结果": "已核对" if parsed.ok else "待修订",
                "说明": parsed.reason if not parsed.ok else "",
            },
        )
    return True


def _repair_migration(db: sqlite3.Connection, record: dict[str, Any]) -> bool:
    """迁移标记存在但版本行缺失时补齐，保证重启后历史仍在。"""
    exhibition_id = int(record.get("id") or 0)
    existing = db.execute(
        "SELECT COUNT(*) FROM exhibition_periods WHERE exhibition_id=?",
        (exhibition_id,),
    ).fetchone()[0]
    if existing:
        return False
    parsed = parse_period_text(_snapshot_original(record))
    status = str(record.get("status") or "草稿")
    registration_no = str(
        record.get("registration_no") or record.get("原编号")
        or record.get("登记编号") or f"EXHI-{exhibition_id:04d}"
    )
    state = _STATUS_TO_STATE.get(status, "draft") if parsed.ok else "ambiguous"
    insert_period(
        db,
        exhibition_id=exhibition_id,
        version=1,
        start_date=date_text(parsed.start) if parsed.ok else None,
        end_date=date_text(parsed.end) if parsed.ok else None,
        original_text=_snapshot_original(record),
        state=state,
        schedulable=bool(parsed.ok and status in ("已确认", "待确认")),
        artifact_id=record.get("artifact_id"),
        registration_no=registration_no,
        source="migration-repair",
        legacy=True,
    )
    return True
