"""谱系脉络领域服务：认证谱系时校验关联工坊存在，子节点需关联父节点。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class LineageService(BaseModuleService):
    MODULE = "lineage"
    ENTITY = "谱系节点"
    OPERATION_TERM = "认证谱系"
    ACTION_HOLD = None
    LIST_FIELDS = ["师承关系", "代际层数", "入门年份", "掌门人", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["师承关系", "代际层数", "入门年份"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"认证谱系": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 校验关联工坊是否存在
        workshop_id = values.get("workshop_id")
        if workshop_id is not None:
            w_id = int(workshop_id) if not isinstance(workshop_id, int) else workshop_id
            w = store.find("workshop", w_id)
            if w is None:
                return None, [f"关联工坊ID {workshop_id} 不存在"]
            if w.get("status") == "已撤回":
                return None, [f"关联工坊 {w.get('工坊名称', '')} 已被撤回，无法创建谱系"]
        # 校验父节点
        parent_id = values.get("parent_lineage_id")
        if parent_id is not None:
            p_id = int(parent_id) if not isinstance(parent_id, int) else parent_id
            parent = store.find("lineage", p_id)
            if parent is None:
                return None, [f"父谱系节点ID {parent_id} 不存在"]
            if parent.get("status") != "已确认":
                return None, [f"父谱系节点 {parent.get('师承关系', '')} 尚未确认"]
        return super()._create_entry(values)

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

        # 撤回谱系时检查是否有学徒关联
        if action == "撤回记录":
            ref_apprentices = store.cross_ref("apprentice", "lineage_id", entry_id)
            if ref_apprentices:
                confirmed_apprentices = [a for a in ref_apprentices if a.get("status") == "已确认"]
                if confirmed_apprentices:
                    return None, f"谱系节点 {entry_id} 下有已确认学徒 {confirmed_apprentices[0].get('学员姓名', '')} 等{len(confirmed_apprentices)}人，无法撤回"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["workshop_linked"] = sum(1 for r in rows if r.get("workshop_id"))
        base["root_nodes"] = sum(1 for r in rows if r.get("root_node"))
        return base