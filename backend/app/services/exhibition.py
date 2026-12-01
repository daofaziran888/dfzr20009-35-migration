"""展览排期领域服务。

展期不再是一段不可核验的自由文本，而是「可排期的起止日期版本」：

* 登记/提交时解析展期；解析不出唯一区间就只保留原文、标记待修订，
  不生成可签出作品的档期；
* 每次接续提交/修订都留一个版本，旧版本退出排期但永久保留，已结束展览
  仍能回查迁移前实际公开的日期和原作品关联；
* 确认动作幂等：迟到回执、切换中断后用原登记编号重新确认都不会重复建版本；
* 同一作品只允许存在一笔覆盖相同日期的有效借出（借出在作品收录里登记）。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.periods import (
    ParsedPeriod,
    date_text,
    deactivate_periods,
    effective_period,
    ensure_schema,
    find_exhibition_id,
    insert_period,
    latest_period,
    loans_for,
    period_to_confirm,
    next_version,
    now_text,
    overlapping_loans,
    parse_explicit_period,
    parse_period_text,
    period_text,
    periods_for,
    supersede_periods,
)
from app.services.base import BaseModuleService
from app.store import store


class ExhibitionService(BaseModuleService):
    MODULE = "exhibition"
    ENTITY = "展项"
    OPERATION_TERM = "确认展览"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "展览名称", "展期起止", "参展作品", "展出场馆", "登记编号", "负责人",
        "生效版本", "备注说明", "展期开始", "展期结束", "展期核对状态",
        "展期起止原文", "原编号",
    ]
    REQUIRED_FIELDS = ["展览名称", "展期起止", "参展作品"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "确认展览": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "修订展期": "待确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    EXTRA_FIELDS = [
        "artifact_id", "period_id", "period_version", "registration_no",
        "原编号", "原ID", "展期起止原文", "展期原文", "展期核对状态",
        "展期歧义说明", "可排期", "展期开始日期", "展期结束日期",
        "start_date", "end_date",
    ]

    # ---- 基础工具 -------------------------------------------------------

    @staticmethod
    def code_for(exhibition_id: int) -> str:
        return f"EXHI-{int(exhibition_id):04d}"

    @staticmethod
    def resolve(identifier: Any) -> int | None:
        """支持原自增 id 与迁移前的登记编号。"""
        text = str(identifier or "").strip()
        if not text:
            return None
        if text.isdigit() and store.find("exhibition", int(text)) is not None:
            return int(text)
        with store.connection() as db:
            return find_exhibition_id(db, text)

    @staticmethod
    def artifact_name(artifact_id: Any) -> str:
        try:
            artifact = store.find("artifact", int(artifact_id))
        except (TypeError, ValueError):
            return ""
        return str(artifact.get("作品名称", "")) if artifact else ""

    def _period_overlap_warning(
        self, artifact_id: Any, start: str | None, end: str | None
    ) -> str:
        """确认不生成借出，只提示这段日期上已经有借出，避免出现重复交接。"""
        if not (artifact_id and start and end):
            return ""
        with store.connection() as db:
            loans = [
                loan for loan in overlapping_loans(
                    db, artifact_id=int(artifact_id), start_date=start, end_date=end
                )
                if loan.get("status") != "已还件"
            ]
        if not loans:
            return ""
        loan = loans[0]
        return (
            f"已有借出 {loan['start_date']}至{loan['end_date']}"
            f"（{loan.get('registration_no') or loan.get('exhibition_id')}）"
        )

    def _backfill_periods(self, entry: dict[str, Any]) -> None:
        """旧展项第一次进入新流程时，用展期原文补一个版本。"""
        exhibition_id = int(entry["id"])
        with store.connection() as db:
            ensure_schema(db)
            if periods_for(db, exhibition_id):
                return
            raw = str(
                entry.get("展期起止原文") or entry.get("展期起止")
                or entry.get("迁移前展期起止") or ""
            )
            # 迁移只在启动时跑；记录若在旧版本里被改过，就以可核验的起止字段为准。
            parsed = parse_period_text(raw)
            if not parsed.ok:
                explicit = parse_explicit_period(
                    entry.get("展期开始"), entry.get("展期结束")
                )
                if explicit.ok:
                    parsed = explicit
            status = entry.get("status")
            if status == "已确认":
                state, schedulable = "confirmed", parsed.ok
            elif status == "待确认":
                # 切换前已经提交、等待确认的旧展项：保留可确认的待定版本。
                state, schedulable = ("pending", True) if parsed.ok else ("ambiguous", False)
            else:
                state, schedulable = ("draft", True) if parsed.ok else ("ambiguous", False)
            registration_no = str(
                entry.get("registration_no") or entry.get("原编号")
                or entry.get("登记编号") or self.code_for(exhibition_id)
            )
            insert_period(
                db,
                exhibition_id=exhibition_id,
                version=1,
                start_date=date_text(parsed.start) if parsed.ok else None,
                end_date=date_text(parsed.end) if parsed.ok else None,
                original_text=raw,
                state=state,
                schedulable=schedulable,
                artifact_id=entry.get("artifact_id"),
                registration_no=registration_no,
                source="backfill",
                legacy=True,
            )
            entry.setdefault("展期起止原文", raw)
            entry.setdefault("原编号", registration_no)
            entry.setdefault("registration_no", registration_no)
            entry.setdefault("period_version", 1)

    @staticmethod
    def _parse(values: dict[str, Any]) -> tuple[ParsedPeriod, str]:
        raw = str(values.get("展期起止") or "").strip()
        if raw:
            return parse_period_text(raw), raw
        explicit = parse_explicit_period(values.get("展期开始"), values.get("展期结束"))
        return explicit, period_text(explicit.start, explicit.end)

    def _write_row(
        self,
        entry: dict[str, Any],
        *,
        period: dict[str, Any] | None,
        raw: str,
        parsed: ParsedPeriod,
    ) -> None:
        """把展期版本镜像回展览记录，列表和详情都能直接核对。"""
        registration_no = str(
            entry.get("registration_no") or entry.get("原编号")
            or entry.get("登记编号") or self.code_for(int(entry["id"]))
        )
        entry["registration_no"] = registration_no
        entry["登记编号"] = entry.get("登记编号") or registration_no
        entry["原编号"] = entry.get("原编号") or registration_no
        entry["原ID"] = entry.get("原ID") or int(entry["id"])
        entry["展期起止原文"] = raw
        if period is not None:
            entry["period_id"] = period.get("id")
            entry["period_version"] = period.get("version")
            entry["展期版本"] = period.get("version")
            entry["展期开始"] = period.get("start_date")
            entry["展期结束"] = period.get("end_date")
            entry["展期开始日期"] = period.get("start_date")
            entry["展期结束日期"] = period.get("end_date")
            entry["start_date"] = period.get("start_date")
            entry["end_date"] = period.get("end_date")
            entry["可排期"] = bool(period.get("schedulable"))
            entry["schedulable"] = bool(period.get("schedulable"))
            if period.get("start_date") and period.get("end_date"):
                entry["展期起止"] = period_text(
                    date.fromisoformat(period["start_date"]),
                    date.fromisoformat(period["end_date"]),
                )
                entry["展期起止规范"] = entry["展期起止"]
                entry["展期核对状态"] = "已核对"
                entry["period_status"] = "已核对"
            else:
                entry["展期起止"] = raw
                entry["展期核对状态"] = "待修订"
                entry["period_status"] = "待修订"
        if not parsed.ok:
            entry["展期核对状态"] = "待修订"
            entry["period_status"] = "待修订"
            entry["展期歧义说明"] = parsed.reason
            entry["period_issue"] = parsed.reason
            entry["原文字保留"] = True
        else:
            entry["展期歧义说明"] = ""
            entry["period_issue"] = ""

    # ---- 登记 -----------------------------------------------------------

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        raw = str(values.get("展期起止") or "").strip()
        artifact_id = values.get("artifact_id")
        if artifact_id is not None:
            aid = int(artifact_id) if not isinstance(artifact_id, int) else artifact_id
            artifact = store.find("artifact", aid)
            if artifact is None:
                return None, [f"参展作品ID {artifact_id} 不存在"]
            values["参展作品"] = artifact.get("作品名称", values.get("参展作品", ""))

        parsed = self._parse(values)[0]
        entry, missing = super()._create_entry(values)
        if entry is None:
            return entry, missing

        exhibition_id = int(entry["id"])
        registration_no = str(
            values.get("registration_no") or values.get("登记编号") or ""
        ).strip() or self.code_for(exhibition_id)
        entry["registration_no"] = registration_no
        entry["原编号"] = registration_no
        entry["登记编号"] = entry.get("登记编号") or registration_no
        entry["原ID"] = exhibition_id
        entry["artifact_id"] = values.get("artifact_id")

        with store.connection() as db:
            ensure_schema(db)
            state = "draft" if parsed.ok else "ambiguous"
            version = next_version(db, exhibition_id)
            period_id = insert_period(
                db,
                exhibition_id=exhibition_id,
                version=version,
                start_date=date_text(parsed.start) if parsed.ok else None,
                end_date=date_text(parsed.end) if parsed.ok else None,
                original_text=raw,
                state=state,
                schedulable=parsed.ok,
                artifact_id=values.get("artifact_id"),
                registration_no=registration_no,
                source="create",
            )
        period = {
            "id": period_id, "version": version,
            "start_date": date_text(parsed.start) if parsed.ok else None,
            "end_date": date_text(parsed.end) if parsed.ok else None,
            "original_text": raw, "state": state, "schedulable": parsed.ok,
            "registration_no": registration_no,
        }
        self._write_row(entry, period=period, raw=raw, parsed=parsed)
        entry["status"] = "待确认" if parsed.ok else "草稿"
        entry["pending"] = True
        entry["abnormal"] = False
        return entry, []

    # ---- 动作 -----------------------------------------------------------

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("登记借出", "登记还件"):
            return None, "借出与还件须在作品收录中按有效展期登记"
        if self.ACTION_RULES.get(action) is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action in ("提交确认", "确认展览", "修订展期"):
            self._backfill_periods(entry)

        if action == "提交确认":
            return self._submit(entry)
        if action == "确认展览":
            return self._confirm(entry)
        if action == "修订展期":
            return self._revise(entry)
        return self._withdraw(entry, action)

    def _submit(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        exhibition_id = int(entry["id"])
        values = entry.get("_values") or {}
        parsed, raw = self._parse({
            "展期起止": values.get("展期起止") or entry.get("展期起止原文")
            or entry.get("展期起止") or "",
            "展期开始": values.get("展期开始") or entry.get("展期开始"),
            "展期结束": values.get("展期结束") or entry.get("展期结束"),
        })
        artifact_id = values.get("artifact_id", entry.get("artifact_id"))
        registration_no = str(
            values.get("registration_no") or values.get("登记编号")
            or entry.get("registration_no") or entry.get("原编号")
            or self.code_for(exhibition_id)
        )
        with store.connection() as db:
            ensure_schema(db)
            latest = latest_period(db, exhibition_id)
            reuse = latest and latest.get("state") in ("draft", "pending", "ambiguous")
            if not parsed.ok:
                # 旧格式展期在切换期间只能等待确认：保留原文，不给出档期。
                if reuse:
                    db.execute(
                        "UPDATE exhibition_periods SET start_date=NULL, end_date=NULL, "
                        "original_text=?, state='ambiguous', schedulable=0, artifact_id=? "
                        "WHERE id=?",
                        (raw, artifact_id, latest["id"]),
                    )
                    period = dict(latest, **{
                        "start_date": None, "end_date": None,
                        "original_text": raw, "state": "ambiguous", "schedulable": False,
                    })
                else:
                    version = next_version(db, exhibition_id)
                    period_id = insert_period(
                        db,
                        exhibition_id=exhibition_id,
                        version=version,
                        start_date=None,
                        end_date=None,
                        original_text=raw,
                        state="ambiguous",
                        schedulable=False,
                        artifact_id=artifact_id,
                        registration_no=registration_no,
                        source="submit",
                    )
                    period = {
                        "id": period_id, "version": version,
                        "start_date": None, "end_date": None,
                        "original_text": raw, "state": "ambiguous",
                        "schedulable": False, "registration_no": registration_no,
                    }
            elif reuse:
                # 上次提交还没被确认：原地更新这个版本，避免重复占用。
                db.execute(
                    "UPDATE exhibition_periods SET start_date=?, end_date=?, original_text=?, "
                    "artifact_id=?, state='pending', schedulable=1, registration_no=? "
                    "WHERE id=?",
                    (
                        date_text(parsed.start), date_text(parsed.end), raw,
                        artifact_id, registration_no, latest["id"],
                    ),
                )
                period = dict(latest, **{
                    "start_date": date_text(parsed.start),
                    "end_date": date_text(parsed.end),
                    "original_text": raw, "state": "pending",
                    "schedulable": True, "registration_no": registration_no,
                })
            else:
                version = next_version(db, exhibition_id)
                period_id = insert_period(
                    db,
                    exhibition_id=exhibition_id,
                    version=version,
                    start_date=date_text(parsed.start),
                    end_date=date_text(parsed.end),
                    original_text=raw,
                    state="pending",
                    schedulable=True,
                    artifact_id=artifact_id,
                    registration_no=registration_no,
                    source="submit",
                )
                period = {
                    "id": period_id, "version": version,
                    "start_date": date_text(parsed.start),
                    "end_date": date_text(parsed.end),
                    "original_text": raw, "state": "pending",
                    "schedulable": True, "registration_no": registration_no,
                }

        self._write_row(entry, period=period, raw=raw, parsed=parsed)
        entry["artifact_id"] = artifact_id
        if artifact_id:
            entry["参展作品"] = self.artifact_name(artifact_id) or entry.get("参展作品", "")
        entry["status"] = "待确认"
        entry["pending"] = True
        if not parsed.ok:
            return entry, (
                f"展期原文已保留，尚不能生成可排期档期，等待修订确认：{parsed.reason}"
            )
        entry["借出重叠提示"] = self._period_overlap_warning(
            artifact_id, period["start_date"], period["end_date"]
        )
        return entry, f"{self.ENTITY}已提交确认（{registration_no} v{period['version']}）"

    def _confirm(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        exhibition_id = int(entry["id"])
        artifact_id = entry.get("artifact_id")
        if artifact_id:
            artifact = store.find("artifact", artifact_id)
            if artifact is None:
                return None, f"参展作品ID {artifact_id} 已不存在"
            if artifact.get("status") != "已确认":
                return None, (
                    f"参展作品 {artifact.get('作品名称', '')} 状态为 "
                    f"{artifact.get('status', '')}，须先确认作品"
                )
            if not artifact.get("artifact_status_verified"):
                return None, (
                    f"参展作品 {artifact.get('作品名称', '')} 作品状态未验证，须先收录作品"
                )

        with store.connection() as db:
            ensure_schema(db)
            period = period_to_confirm(db, exhibition_id)
            if period is None:
                return None, "展期尚未提交确认或起止日期无法核验，不能确认展览"
            if not (period.get("start_date") and period.get("end_date")):
                return None, (
                    f"展期原文「{period.get('original_text')}」无法核验为唯一档期，"
                    "请先修订展期后再确认"
                )
            if period.get("state") == "withdrawn":
                return None, "该展期版本已撤回，须重新提交确认后再确认展览"
            if period.get("state") != "confirmed":
                db.execute(
                    "UPDATE exhibition_periods SET state='confirmed', schedulable=1 "
                    "WHERE id=?",
                    (period["id"],),
                )
            supersede_periods(db, exhibition_id, period["id"])
            period = dict(period, state="confirmed", schedulable=True)

        self._write_row(
            entry, period=period, raw=period.get("original_text", ""),
            parsed=ParsedPeriod(
                start=date.fromisoformat(period["start_date"]),
                end=date.fromisoformat(period["end_date"]),
                ok=True,
            ),
        )
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["exhibition_status_verified"] = True
        entry["确认回执"] = {
            "action": "确认展览",
            "exhibition_id": exhibition_id,
            "registration_no": entry.get("registration_no"),
            "period_id": period.get("id"),
            "period_version": period.get("version"),
            "confirmed_at": now_text(),
        }
        entry["确认回执编号"] = entry.get("registration_no")
        entry["借出重叠提示"] = self._period_overlap_warning(
            entry.get("artifact_id"), period["start_date"], period["end_date"]
        )
        return entry, (
            f"{self.ENTITY}已确认（{entry.get('registration_no')} v{period.get('version')}，"
            f"{period['start_date']}至{period['end_date']}）"
        )

    def _revise(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        exhibition_id = int(entry["id"])
        values = entry.get("_values") or {}
        # 修订也允许直接用展期原文；先按显式起止读，再退回原文解析。
        parsed = parse_explicit_period(
            values.get("展期开始") or values.get("start_date"),
            values.get("展期结束") or values.get("end_date"),
        )
        raw = str(values.get("展期起止") or "")
        if not parsed.ok and raw:
            parsed = parse_period_text(raw)
        if not parsed.ok:
            return None, f"修订未保存：{parsed.reason}"
        if not raw:
            raw = period_text(parsed.start, parsed.end)

        previous_raw = str(entry.get("展期起止原文") or entry.get("展期起止") or "")
        registration_no = str(
            entry.get("registration_no") or entry.get("原编号")
            or self.code_for(exhibition_id)
        )
        with store.connection() as db:
            ensure_schema(db)
            version = next_version(db, exhibition_id)
            period_id = insert_period(
                db,
                exhibition_id=exhibition_id,
                version=version,
                start_date=date_text(parsed.start),
                end_date=date_text(parsed.end),
                original_text=raw,
                state="pending",
                schedulable=True,
                artifact_id=entry.get("artifact_id"),
                registration_no=registration_no,
                source="revision",
            )
        period = {
            "id": period_id, "version": version,
            "start_date": date_text(parsed.start),
            "end_date": date_text(parsed.end),
            "original_text": raw, "state": "pending", "schedulable": True,
            "registration_no": registration_no,
        }
        self._write_row(entry, period=period, raw=raw, parsed=parsed)
        # 原歧义文字仍单独保留，供核对和下一次修订。
        entry["展期原文"] = previous_raw
        entry["上一展期原文"] = previous_raw
        entry["status"] = "待确认"
        entry["pending"] = True
        return entry, f"展期已修订为 v{version}，原文字仍保留供核对"

    def _withdraw(self, entry: dict[str, Any], action: str) -> tuple[dict[str, Any] | None, str]:
        with store.connection() as db:
            ensure_schema(db)
            deactivate_periods(db, int(entry["id"]), "withdrawn")
        entry["status"] = "已撤回"
        entry["pending"] = False
        entry["abnormal"] = True
        entry["可排期"] = False
        entry["schedulable"] = False
        entry["展期核对状态"] = "已撤回"
        return entry, f"{self.ENTITY}已{action}"

    # ---- 供接口层和作品收录调用 ------------------------------------------

    def effective_period(self, exhibition_id: int) -> dict[str, Any] | None:
        with store.connection() as db:
            return effective_period(db, exhibition_id)

    def versions(self, identifier: Any) -> tuple[dict[str, Any] | None, str]:
        resolved = self.resolve(identifier)
        if resolved is None:
            return None, f"{self.ENTITY} {identifier} 不存在或已归档"
        entry = store.find(self.MODULE, resolved)
        if entry is None:
            return None, f"{self.ENTITY} {identifier} 不存在或已归档"
        self._backfill_periods(entry)
        with store.connection() as db:
            rows = periods_for(db, resolved)
            effective = effective_period(db, resolved)
        return {
            "exhibition_id": resolved,
            "registration_no": entry.get("registration_no") or entry.get("登记编号"),
            "periods": rows,
            "effective_period": effective,
            "schedulable": bool(effective),
        }, ""

    def history(self, identifier: Any) -> tuple[dict[str, Any] | None, str]:
        """回查迁移前实际公开的日期、原文字和原作品关联。"""
        resolved = self.resolve(identifier)
        if resolved is None:
            return None, f"{self.ENTITY} {identifier} 不存在或已归档"
        entry = store.find(self.MODULE, resolved)
        if entry is None:
            return None, f"{self.ENTITY} {identifier} 不存在或已归档"
        self._backfill_periods(entry)
        with store.connection() as db:
            rows = periods_for(db, resolved)
            effective = effective_period(db, resolved)
            loans = loans_for(db, int(entry.get("artifact_id") or 0))
        published = next(
            (row for row in rows
             if row.get("state") in ("confirmed", "superseded") and row.get("start_date")),
            None,
        )
        legacy_raw = str(
            entry.get("迁移前展期起止") or entry.get("展期起止原文")
            or entry.get("展期起止") or ""
        )
        legacy_parsed = parse_period_text(legacy_raw)
        ended = bool(
            effective and effective.get("end_date")
            and effective["end_date"] < date.today().isoformat()
        )
        if not ended and effective is None and entry.get("status") == "已确认":
            ended = bool(legacy_parsed.ok and legacy_parsed.end < date.today())
        return {
            "exhibition_id": resolved,
            "registration_no": entry.get("registration_no") or entry.get("登记编号"),
            "name": entry.get("展览名称"),
            "status": entry.get("status"),
            "ended": ended,
            "published": {
                "period_version": published.get("version") if published else None,
                "start_date": published.get("start_date") if published else None,
                "end_date": published.get("end_date") if published else None,
                "original_text": entry.get("展期起止原文") or entry.get("展期起止"),
            },
            "pre_migration": {
                "展期起止": legacy_raw,
                "展期起止原文": entry.get("展期起止原文") or legacy_raw,
                "start_date": date_text(legacy_parsed.start) if legacy_parsed.ok else None,
                "end_date": date_text(legacy_parsed.end) if legacy_parsed.ok else None,
                "参展作品": entry.get("迁移前参展作品", entry.get("参展作品")),
                "artifact_id": entry.get("迁移前作品ID", entry.get("artifact_id")),
                "登记编号": entry.get("原编号") or entry.get("登记编号"),
                "原ID": entry.get("原ID", resolved),
            },
            "artifact": {
                "id": entry.get("artifact_id"),
                "name": entry.get("参展作品"),
            },
            "versions": rows,
            "effective_period": effective,
            "loans": loans,
        }, ""

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        enriched = dict(entry)
        resolved = int(entry["id"])
        self._backfill_periods(entry)
        with store.connection() as db:
            enriched["versions"] = periods_for(db, resolved)
            enriched["effective_period"] = effective_period(db, resolved)
            enriched["loans"] = loans_for(db, int(entry.get("artifact_id") or 0))
        return enriched

    def run_action(
        self, entry_id: Any, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        # 入口先按原登记编号或原 id 解析，后续步骤仍然从原 id 入手。
        resolved = self.resolve(entry_id)
        if resolved is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        return super().run_action(resolved, action, values)

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_artifact"] = sum(1 for r in rows if r.get("artifact_id"))
        base["schedulable"] = sum(1 for r in rows if r.get("可排期"))
        base["ambiguous"] = sum(1 for r in rows if r.get("展期核对状态") == "待修订")
        return base
