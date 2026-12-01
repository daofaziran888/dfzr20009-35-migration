"""评级申报领域服务：申报时拉取考核记录，校验学徒考核已通过。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReviewService(BaseModuleService):
    MODULE = "review"
    ENTITY = "申报材料"
    OPERATION_TERM = "提交申报"
    ACTION_HOLD = None
    LIST_FIELDS = ["申报级别", "技艺类别", "推荐单位", "材料提交日", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["申报级别", "技艺类别", "推荐单位"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交申报": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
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

        # 提交申报时校验学徒考核是否通过
        if action == "提交申报":
            apprentice_id = entry.get("apprentice_id")
            if apprentice_id:
                apprentice = store.find("apprentice", apprentice_id)
                if apprentice is None:
                    return None, f"关联学徒ID {apprentice_id} 不存在"
                if apprentice.get("status") != "已确认":
                    return None, f"学徒 {apprentice.get('学员姓名', '')} 状态为 {apprentice.get('status', '')}，须先确认学徒记录"
                # 检查考核记录
                assessments = store.cross_ref("assessment", "apprentice_id", apprentice_id)
                passed = [a for a in assessments if a.get("result") == "pass" and a.get("status") == "已确认"]
                if not passed:
                    return None, f"学徒 {apprentice.get('学员姓名', '')} 没有已通过的考核记录，无法进行评级申报"
                # 自动关联考核记录
                entry["assessment_id"] = passed[0]["id"]

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["with_assessment"] = sum(1 for r in rows if r.get("assessment_id"))
        base["with_apprentice"] = sum(1 for r in rows if r.get("apprentice_id"))
        return base