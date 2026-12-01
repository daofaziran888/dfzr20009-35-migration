"""培训课程领域服务：开课登记时校验关联经费是否已核销。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class TrainingService(BaseModuleService):
    MODULE = "training"
    ENTITY = "课程"
    OPERATION_TERM = "开课登记"
    ACTION_HOLD = None
    LIST_FIELDS = ["课程名称", "授课师傅", "学时安排", "招收人数", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["课程名称", "授课师傅", "学时安排"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"开课登记": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 开课登记前校验经费是否已核销
        if action == "开课登记":
            funding_id = entry.get("funding_id")
            if funding_id:
                funding = store.find("funding", funding_id)
                if funding is None:
                    return None, f"关联经费ID {funding_id} 不存在"
                if funding.get("status") != "已确认":
                    return None, f"关联经费 {funding.get('拨款来源', '')} 状态为 {funding.get('status', '')}，须先核销经费"
                if not funding.get("is_verified"):
                    return None, f"关联经费 {funding.get('拨款来源', '')} 尚未核销，课程无法开课"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_funding"] = sum(1 for r in rows if r.get("funding_id"))
        return base