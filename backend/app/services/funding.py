"""传承经费领域服务：核销经费时校验拨款有效率，被培训课程引用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class FundingService(BaseModuleService):
    MODULE = "funding"
    ENTITY = "经费记录"
    OPERATION_TERM = "核销经费"
    ACTION_HOLD = None
    LIST_FIELDS = ["拨款来源", "金额", "用途说明", "审核日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["拨款来源", "金额", "用途说明"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"核销经费": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_action(
        self, entry_id: int, action: str, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry_id = self.resolve(entry_id)
        with store.edit(self.MODULE):
            result = self._run_action(entry_id, action)
            if result[0] is None:
                return result
            entry = result[0]
            # 核销经费时标记为已验证
            if action == "核销经费":
                entry["is_verified"] = True
        # 撤回经费时联动撤回关联培训
        if action == "撤回记录":
            with store.edit("training"):
                trainings = store.cross_ref("training", "funding_id", entry_id)
                for tr in trainings:
                    if tr.get("status") == "已确认":
                        tr["status"] = "已撤回"
                        tr["pending"] = False
                        tr["abnormal"] = True
        return result

    def domain_snapshot(self) -> dict[str, Any]:
        base = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        base["verified"] = sum(1 for r in rows if r.get("is_verified"))
        return base