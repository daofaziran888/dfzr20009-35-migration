"""授徒记录领域服务：学徒须关联谱系和技艺，考核通过后联动更新学徒状态。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ApprenticeService(BaseModuleService):
    MODULE = "apprentice"
    ENTITY = "授徒档案"
    OPERATION_TERM = "登记学徒"
    ACTION_HOLD = None
    LIST_FIELDS = ["学员姓名", "入门时间", "所学技艺", "指导师傅", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["学员姓名", "入门时间", "所学技艺"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记学徒": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        # 校验关联谱系必须存在且已确认
        lineage_id = values.get("lineage_id")
        if lineage_id is not None:
            lid = int(lineage_id) if not isinstance(lineage_id, int) else lineage_id
            lineage = store.find("lineage", lid)
            if lineage is None:
                return None, [f"关联谱系ID {lineage_id} 不存在"]
            if lineage.get("status") != "已确认":
                return None, [f"关联谱系 {lineage.get('师承关系', '')} 尚未确认，学徒须在已确认谱系下登记"]

        # 校验关联技艺必须存在且已确认
        technique_id = values.get("technique_id")
        if technique_id is not None:
            tid = int(technique_id) if not isinstance(technique_id, int) else technique_id
            technique = store.find("technique", tid)
            if technique is None:
                return None, [f"关联技艺ID {technique_id} 不存在"]
            if technique.get("status") != "已确认":
                return None, [f"关联技艺 {technique.get('工序名称', '')} 尚未确认，学徒须学习已确认技艺"]

        return super()._create_entry(values)

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            if result[0] is None:
                return result
        # 撤回学徒时联动撤回关联考核和评级
        if action == "撤回记录":
            with store.edit("assessment"):
                assessments = store.cross_ref("assessment", "apprentice_id", entry_id)
                for assess in assessments:
                    if assess.get("status") == "已确认":
                        assess["status"] = "已撤回"
                        assess["pending"] = False
                        assess["abnormal"] = True
            with store.edit("review"):
                reviews = store.cross_ref("review", "apprentice_id", entry_id)
                for rev in reviews:
                    if rev.get("status") == "已确认":
                        rev["status"] = "已撤回"
                        rev["pending"] = False
                        rev["abnormal"] = True
        return result

    def get_assessment_records(self, entry_id: int) -> list[dict[str, Any]]:
        """获取学徒的所有考核记录，供评级申报使用。"""
        return store.cross_ref("assessment", "apprentice_id", entry_id)

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["has_lineage"] = sum(1 for r in rows if r.get("lineage_id"))
        base["has_technique"] = sum(1 for r in rows if r.get("technique_id"))
        return base