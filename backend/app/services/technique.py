"""技艺步骤领域服务：登记技艺时校验关联工坊的传承人录用资格。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class TechniqueService(BaseModuleService):
    MODULE = "technique"
    ENTITY = "技艺条目"
    OPERATION_TERM = "登记技艺"
    ACTION_HOLD = None
    LIST_FIELDS = ["工序名称", "使用工具", "标准时长", "合格标准", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["工序名称", "使用工具", "标准时长"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记技艺": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id: Any, action: str) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        # 撤回技艺时检查是否有作品引用
        if action == "撤回记录":
            ref_artifacts = store.cross_ref("artifact", "technique_id", entry_id)
            if ref_artifacts:
                confirmed = [a for a in ref_artifacts if a.get("status") == "已确认"]
                if confirmed:
                    return None, f"技艺 {entry.get('工序名称', '')} 已被已确认作品 {confirmed[0].get('作品名称', '')} 等{len(confirmed)}件引用，无法撤回"

        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_tools"] = sum(1 for r in rows if r.get("使用工具", "").strip())
        return base