"""工坊名录领域服务：登记工坊后自动初始化谱系根节点。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class WorkshopService(BaseModuleService):
    MODULE = "workshop"
    ENTITY = "工坊"
    OPERATION_TERM = "登记工坊"
    ACTION_HOLD = None
    LIST_FIELDS = ["工坊名称", "所属流派", "创办年份", "传承人", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["工坊名称", "所属流派", "创办年份"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记工坊": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            entry, missing = self._create_entry(values)
            if entry is None:
                return None, missing
        # 跨模块：创建工坊后生成谱系根节点，使用独立事务
        with store.edit("lineage"):
            lineage_rows = store.rows("lineage")
            lineage_id = max((int(row.get("id", 0)) for row in lineage_rows), default=0) + 1
            lineage_root = {
                "id": lineage_id,
                "师承关系": f"{values.get('传承人', values.get('工坊名称', ''))}→第一代",
                "代际层数": "1",
                "入门年份": values.get("创办年份", ""),
                "掌门人": values.get("传承人", ""),
                "登记编号": f"LINE-{lineage_id:04d}",
                "负责人": values.get("负责人", ""),
                "生效版本": "v1.0",
                "备注说明": f"由工坊{values.get('工坊名称', '')}自动生成谱系根节点",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "workshop_id": entry["id"],
                "root_node": True,
            }
            lineage_rows.append(lineage_root)
        return entry, []

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            if result[0] is None:
                return result
        # 撤回工坊时联动撤回关联谱系节点
        if action == "撤回记录":
            with store.edit("lineage"):
                lineage_nodes = store.cross_ref("lineage", "workshop_id", entry_id)
                for node in lineage_nodes:
                    node["status"] = "已撤回"
                    node["pending"] = False
                    node["abnormal"] = True
        return result