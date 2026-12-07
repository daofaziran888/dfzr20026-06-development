"""维保计划领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

额外门控：维保经办执行「提交维保计划」时，必须存在本计划的已确认结算单，
并用结算单核对包件或应付金额；没有有效结算则保留待确认（返回 ok=False，
计划状态不推进到已确认）。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class PlanService(BaseModuleService):
    MODULE = "plan"
    ENTITY = "维保计划"
    OPERATION_TERM = "提交确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["电梯编号", "维保类型", "计划日期", "维保单位", "维保人员", "预计工时", "状态"]
    REQUIRED_FIELDS = ["电梯编号", "维保类型", "计划日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交确认": "待确认", "提交维保计划": "已确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "提交维保计划":
            return self._submit_with_settlement_check(entry_id)
        return super()._run_action(entry_id, action)

    def _submit_with_settlement_check(
        self, entry_id: int
    ) -> tuple[dict[str, Any] | None, str]:
        # 延迟导入，避免 services 包初始化期的循环导入。
        from app.services.contract_pricing import get_engine

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        check = get_engine().check_plan_settlements(plan_id=entry_id)
        if not check["valid"]:
            # 没有有效结算：保留待确认，不执行状态推进。
            entry["status"] = "待确认"
            entry["pending"] = True
            return (
                None,
                f"维保计划 {entry_id} 缺少本计划的已确认结算单（包件/应付金额核对未通过），"
                "已保留待确认",
            )

        updated, message = super()._run_action(entry_id, "提交维保计划")
        if updated is not None:
            message = f"{message}；已核对结算单 {('、'.join(check['settlement_nos']))}：{check['message']}"
        return updated, message
