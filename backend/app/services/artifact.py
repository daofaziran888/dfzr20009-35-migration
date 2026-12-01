"""作品收录领域服务。

作品收录现在同时承担库管的借出/还件登记：借出必须挂在某一场展项的一个
可排期展期版本上，交接前核对该版本仍是有效展期；同一作品不得出现两笔
覆盖相同日期的借出。作品自身仍按「已确认 + 状态已验证」决定能否参展。
"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.periods import (
    confirmed_period,
    date_text,
    effective_period,
    ensure_schema,
    insert_loan,
    is_ended,
    loan_by_id,
    loans_for,
    overlapping_loans,
    parse_single_date,
    periods_for,
    record_audit,
    schedulable_periods_for_artifact,
)
from app.services.base import BaseModuleService
from app.store import store


class ArtifactService(BaseModuleService):
    MODULE = "artifact"
    ENTITY = "作品"
    OPERATION_TERM = "收录作品"
    ACTION_HOLD = None
    LIST_FIELDS = ["作品名称", "创作年份", "所用技法", "收藏地点", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["作品名称", "创作年份", "所用技法"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "收录作品": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "登记借出": "已确认",
        "登记还件": "已确认",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]
    EXTRA_FIELDS = ["technique_id"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 校验所用技艺是否存在于技艺库中且已确认
        technique_id = values.get("technique_id")
        if technique_id is not None:
            tid = int(technique_id) if not isinstance(technique_id, int) else technique_id
            technique = store.find("technique", tid)
            if technique is None:
                return None, [f"所用技艺ID {technique_id} 在技艺库中不存在"]
            if technique.get("status") != "已确认":
                return None, [f"所用技艺 {technique.get('工序名称', '')} 尚未确认，作品须基于已确认技艺收录"]
            # 自动填充所用技法字段
            values["所用技法"] = technique.get("工序名称", values.get("所用技法", ""))

        entry, missing = super()._create_entry(values)
        if entry:
            entry["artifact_status_verified"] = False
        return entry, missing

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is not None:
                entry["_values"] = dict(values or {})
            try:
                result = self._run_action(entry_id, action)
                if result[0] is not None and action == "收录作品":
                    result[0]["artifact_status_verified"] = True
            finally:
                if entry is not None:
                    entry.pop("_values", None)
        # 撤回作品时联动撤回关联展览和发布
        if action == "撤回记录" and result[0] is not None:
            with store.edit("exhibition"):
                exhibitions = store.cross_ref("exhibition", "artifact_id", entry_id)
                for ex in exhibitions:
                    if ex.get("status") == "已确认":
                        ex["status"] = "已撤回"
                        ex["pending"] = False
                        ex["abnormal"] = True
            with store.edit("publish"):
                publish_records = store.cross_ref("publish", "artifact_id", entry_id)
                for pb in publish_records:
                    if pb.get("status") == "已确认":
                        pb["status"] = "已撤回"
                        pb["pending"] = False
                        pb["abnormal"] = True
        return result

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "登记借出":
            message = self._register_loan(entry)
            if message is not None:
                return None, message
            return entry, f"{self.ENTITY}已登记借出"
        if action == "登记还件":
            message = self._register_return(entry)
            if message is not None:
                return None, message
            return entry, f"{self.ENTITY}已登记还件"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if action == "收录作品":
            entry["artifact_status_verified"] = True
        return entry, f"{self.ENTITY}已{action}"

    # ---- 借出 / 还件 ----------------------------------------------------

    def _values(self, entry: dict[str, Any]) -> dict[str, Any]:
        return entry.get("_values") or {}

    def _resolve_exhibition(self, value: Any) -> dict[str, Any] | None:
        if value is None or str(value).strip() == "":
            return None
        text = str(value).strip()
        from app.services import service_for

        exhibition = service_for("exhibition")
        resolved = exhibition.resolve(text) if exhibition else None
        if resolved is None:
            return None
        return store.find("exhibition", resolved)

    def _period_for_loan(
        self, exhibition: dict[str, Any], requested_version: Any, artifact_id: int
    ) -> tuple[dict[str, Any] | None, str]:
        exhibition_id = int(exhibition["id"])
        with store.connection() as db:
            periods = periods_for(db, exhibition_id)
            effective = effective_period(db, exhibition_id)
        if requested_version not in (None, ""):
            try:
                version = int(requested_version)
            except (TypeError, ValueError):
                return None, f"展期版本 {requested_version} 不是有效版本号"
            rows = [row for row in periods if row.get("version") == version]
            if not rows:
                return None, f"展项 {exhibition_id} 没有展期版本 v{version}"
            period = rows[0]
            if period.get("artifact_id") and int(period["artifact_id"]) != artifact_id:
                return None, (
                    f"展期版本 v{version} 属于作品 {period.get('artifact_id')}，"
                    "与本次借出作品不一致"
                )
            if not period.get("schedulable") or period.get("state") != "confirmed":
                return None, (
                    f"展期版本 v{version} 当前状态为 {period.get('state')}，不是可排期的有效展期，"
                    "不能交接借出"
                )
            if period.get("artifact_id") is None:
                period = dict(period, artifact_id=artifact_id)
            return period, ""

        if effective is None:
            return None, (
                f"展项 {exhibition.get('登记编号') or exhibition_id} 没有可排期的有效展期，"
                "须先提交并确认展期版本"
            )
        if effective.get("artifact_id") and int(effective["artifact_id"]) != artifact_id:
            return None, (
                f"展项 {exhibition.get('登记编号') or exhibition_id} 的有效展期关联的是作品 "
                f"{effective.get('artifact_id')}，与本次借出作品不一致"
            )
        return effective, ""

    def _register_loan(self, entry: dict[str, Any]) -> str | None:
        values = self._values(entry)
        artifact_id = int(entry["id"])
        exhibition_key = (
            values.get("exhibition_id") or values.get("展项编号")
            or values.get("展览编号") or values.get("登记编号")
        )
        if exhibition_key in (None, ""):
            return "登记借出须提供展项编号（exhibition_id / 展项编号 / 展览编号）"
        exhibition = self._resolve_exhibition(exhibition_key)
        if exhibition is None:
            return f"展项 {exhibition_key} 不存在或已归档"
        if exhibition.get("status") == "已撤回":
            return f"展项 {exhibition.get('登记编号') or exhibition_key} 已撤回，不能借出"

        period, error = self._period_for_loan(
            exhibition, values.get("period_version") or values.get("展期版本"), artifact_id
        )
        if period is None:
            return error
        with store.connection() as db:
            ensure_schema(db)
            # 交接前再核对一次：移交的必须是这个展项当前有效的已确认版本，
            # 已撤下排期、撤回或已被接续版本替代的展期都不能交接。
            current = (
                confirmed_period(db, int(exhibition["id"]), int(period.get("version") or 0))
                if period.get("id") else None
            )
            if current is None:
                return (
                    f"展项 {exhibition.get('登记编号') or exhibition_key} 的展期版本 "
                    "已不是可排期的有效展期，不能交接借出"
                )
            if current.get("start_date") and date.today().isoformat() > current["end_date"]:
                return (
                    f"展项 {exhibition.get('登记编号') or exhibition_key} 的展期 "
                    f"{current['start_date']}至{current['end_date']} 已结束，不能登记新的借出"
                )
            for loan in overlapping_loans(
                db,
                artifact_id=artifact_id,
                start_date=current["start_date"],
                end_date=current["end_date"],
            ):
                if loan.get("status") == "已还件":
                    continue
                return (
                    f"作品在 {loan['start_date']} 至 {loan['end_date']} 已登记借出"
                    f"（{loan.get('registration_no') or loan.get('exhibition_id')}），"
                    "同一作品不得出现两笔覆盖相同日期的借出"
                )
            loan_id = insert_loan(
                db,
                artifact_id=artifact_id,
                exhibition_id=int(exhibition["id"]),
                period_id=current.get("id"),
                registration_no=exhibition.get("registration_no") or exhibition.get("登记编号"),
                start_date=current["start_date"],
                end_date=current["end_date"],
                due_date=date_text(parse_single_date(values.get("due_date") or values.get("应还日期")))
                or current["end_date"],
                operator=values.get("operator") or values.get("经办人") or entry.get("负责人"),
                remark=values.get("remark"),
            )
            record_audit(
                db,
                module="artifact",
                entry_id=artifact_id,
                action="登记借出",
                detail={
                    "loan_id": loan_id,
                    "exhibition_id": int(exhibition["id"]),
                    "registration_no": exhibition.get("registration_no"),
                    "period_id": current.get("id"),
                    "period_version": current.get("version"),
                    "start_date": current["start_date"],
                    "end_date": current["end_date"],
                },
            )

        loans = self._attach_loans(entry)
        entry["last_loan"] = loans[-1] if loans else None
        entry["借出状态"] = "借出中"
        return None

    def _register_return(self, entry: dict[str, Any]) -> str | None:
        values = self._values(entry)
        artifact_id = int(entry["id"])
        loan_id = values.get("loan_id") or values.get("借出编号")
        with store.connection() as db:
            ensure_schema(db)
            loan = None
            if loan_id not in (None, "", 0, "0"):
                try:
                    loan = loan_by_id(db, int(loan_id))
                except (TypeError, ValueError):
                    return f"借出编号 {loan_id} 无效"
                if loan is None or int(loan["artifact_id"]) != artifact_id:
                    return f"作品 {artifact_id} 名下没有借出编号 {loan_id}"
            else:
                active = loans_for(db, artifact_id, include_returned=False)
                if not active:
                    return f"作品 {artifact_id} 当前没有借出中的记录，无法登记还件"
                if len(active) > 1:
                    return (
                        f"作品 {artifact_id} 有 {len(active)} 笔借出中的记录，"
                        "请用 loan_id 指定要登记还件的一笔"
                    )
                loan = active[0]
            if loan.get("status") == "已还件":
                return f"借出记录 {loan['id']} 已登记还件，无需重复操作"
            returned_date = parse_single_date(
                values.get("returned_date") or values.get("还件日期")
            )
            returned_text = date_text(returned_date) or date.today().isoformat()
            db.execute(
                "UPDATE artifact_loans SET status='已还件', returned_date=?, returned_at=? "
                "WHERE id=?",
                (returned_text, returned_text, loan["id"]),
            )
            record_audit(
                db,
                module="artifact",
                entry_id=artifact_id,
                action="登记还件",
                detail={
                    "loan_id": loan["id"],
                    "returned_date": returned_text,
                    "exhibition_id": loan.get("exhibition_id"),
                },
            )
        loans = self._attach_loans(entry)
        if not any(item.get("status") == "借出中" for item in loans):
            entry["借出状态"] = "在库"
        entry["last_loan"] = next(
            (item for item in reversed(loans) if item.get("id") == loan["id"]),
            loans[-1] if loans else None,
        )
        return None

    def _attach_loans(self, entry: dict[str, Any]) -> list[dict[str, Any]]:
        with store.connection() as db:
            loans = loans_for(db, int(entry["id"]))
        entry["loans"] = loans
        entry["active_loans"] = [
            loan for loan in loans if loan.get("status") == "借出中"
        ]
        return loans

    # ---- 查询 -----------------------------------------------------------

    def _available_window(
        self, artifact_id: int
    ) -> dict[str, Any] | None:
        with store.connection() as db:
            periods = schedulable_periods_for_artifact(db, artifact_id)
            booked = [
                loan for loan in loans_for(db, artifact_id)
                if loan.get("status") == "借出中"
            ]
        for period in periods:
            clash = any(
                loan["start_date"] <= period["end_date"]
                and period["start_date"] <= loan["end_date"]
                for loan in booked
            )
            if not clash:
                return {
                    "exhibition_id": period.get("exhibition_id"),
                    "registration_no": period.get("registration_no"),
                    "period_id": period.get("id"),
                    "period_version": period.get("version"),
                    "start_date": period.get("start_date"),
                    "end_date": period.get("end_date"),
                    "original_text": period.get("original_text"),
                }
        return None

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        enriched = dict(entry)
        self._attach_loans(enriched)
        enriched["available_period"] = self._available_window(int(entry["id"]))
        enriched["已登记借出"] = bool(enriched["loans"])
        enriched["借出状态"] = (
            "借出中" if enriched["active_loans"] else "在库"
        )
        return enriched

    def loan_options(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        with store.connection() as db:
            periods = schedulable_periods_for_artifact(db, entry_id)
            loans = loans_for(db, entry_id)
        options = []
        for period in periods:
            exhibition = store.find("exhibition", int(period["exhibition_id"]))
            if exhibition is None or exhibition.get("status") != "已确认":
                continue
            options.append({
                "exhibition_id": period["exhibition_id"],
                "registration_no": period.get("registration_no"),
                "exhibition_name": exhibition.get("展览名称"),
                "period_id": period.get("id"),
                "period_version": period.get("version"),
                "start_date": period.get("start_date"),
                "end_date": period.get("end_date"),
                "ended": is_ended(period.get("end_date")),
                "original_text": period.get("original_text"),
            })
        return {
            "artifact_id": entry_id,
            "artifact_name": entry.get("作品名称"),
            "exhibition_status_verified": bool(entry.get("artifact_status_verified")),
            "periods": options,
            "loans": loans,
        }, ""

    def history(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        with store.connection() as db:
            loans = loans_for(db, entry_id)
        exhibitions = []
        for loan in loans:
            exhibition = store.find("exhibition", int(loan.get("exhibition_id") or 0))
            if exhibition is None:
                continue
            exhibitions.append({
                "exhibition_id": exhibition.get("id"),
                "registration_no": exhibition.get("registration_no") or exhibition.get("登记编号"),
                "name": exhibition.get("展览名称"),
                "展期起止原文": exhibition.get("展期起止原文"),
                "published_start": exhibition.get("展期开始"),
                "published_end": exhibition.get("展期结束"),
                "loan_id": loan.get("id"),
                "loan_status": loan.get("status"),
                "returned_date": loan.get("returned_date"),
            })
        return {
            "artifact_id": entry_id,
            "artifact_name": entry.get("作品名称"),
            "artifact_status_verified": bool(entry.get("artifact_status_verified")),
            "loans": loans,
            "exhibitions": exhibitions,
        }, ""

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["verified"] = sum(1 for r in rows if r.get("artifact_status_verified"))
        return base
