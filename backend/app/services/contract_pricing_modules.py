"""把合同核价结算台账适配到统一资源接口（/api/{module} 与 /api/{module}/{id}/actions）。

自定义工作流接口在 ``app.contract_pricing``；本适配层让核价规则、领件申请、
结算单、出库记录也能通过仓库既有的通用资源约定（中文动作名）操作，
所有读写仍落在同一个领域引擎与事务台账上。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.contract_pricing import (
    PricingError,
    get_engine,
)


class LedgerModuleService(BaseModuleService):
    """通用资源骨架到合同核价台账的适配器。"""

    kind = "settlement"
    ENTITY = "合同核价记录"
    LIST_FIELDS = [
        "id", "rule_no", "claim_no", "settlement_no", "outbound_no",
        "contract_no", "spec", "status",
        "规则编号", "申请编号", "结算编号", "出库单号", "合同编号", "规格型号", "状态",
    ]

    # 通用动作名 -> 引擎操作
    RULE_ACTIONS = {
        "启用": "enable", "启用规则": "enable", "enable": "enable",
        "停用": "disable", "停用规则": "disable", "disable": "disable",
    }
    CLAIM_ACTIONS = {
        "核价": "price", "申请核价": "price", "提交核价": "price", "price": "price",
    }
    SETTLEMENT_ACTIONS = {
        "承诺": "commit", "正式承诺": "commit", "合同承诺": "commit", "commit": "commit",
        "确认结算": "confirm", "班组确认": "confirm", "确认": "confirm", "confirm": "confirm",
        "核对余量": "recheck", "重新核价": "recheck", "复核余量": "recheck", "recheck": "recheck",
        "认可差额": "approve_diff", "认可新差额": "approve_diff",
        "经办人认可差额": "approve_diff", "approve-difference": "approve_diff",
        "出库": "outbound", "提交出库": "outbound", "warehouse-outbound": "outbound",
    }

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        eng = get_engine()
        filters = filters or {}
        contract_no = filters.get("contract_no") or filters.get("合同编号")
        spec = filters.get("spec") or filters.get("规格型号") or filters.get("规格")
        if self.kind == "rule":
            rows = eng.list_rules(contract_no=contract_no, spec=spec, keyword=keyword)
        elif self.kind == "claim":
            rows = eng.list_claims(contract_no=contract_no, status=status, keyword=keyword)
        elif self.kind == "settlement":
            rows = eng.list_settlements(contract_no=contract_no, status=status, keyword=keyword)
        else:
            rows = eng.list_outbounds(settlement_no=filters.get("settlement_no") or filters.get("结算编号"),
                                      keyword=keyword)
        if status and self.kind in ("rule", "outbound"):
            rows = [r for r in rows if r.get("status") == status or r.get("状态") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        try:
            entry_id = int(entry_id)
        except (TypeError, ValueError):
            return None
        eng = get_engine()
        if self.kind == "rule":
            rows = eng.list_rules()
        elif self.kind == "claim":
            rows = eng.list_claims()
        elif self.kind == "settlement":
            rows = eng.list_settlements()
        else:
            rows = eng.list_outbounds()
        return next((r for r in rows if r.get("id") == entry_id), None)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        eng = get_engine()
        try:
            if self.kind == "rule":
                return eng.create_rule(values), []
            if self.kind == "claim":
                return eng.receive_claim(values), []
            if self.kind == "settlement":
                return eng.price(values), []
            return eng.create_outbound(values), []
        except PricingError as exc:
            return None, [exc.message]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        eng = get_engine()
        try:
            if self.kind == "rule":
                op = self.RULE_ACTIONS.get(action.strip())
                if op is None:
                    return None, f"动作「{action}」不属于核价规则可执行范围"
                updated = eng.set_rule_enabled(entry["rule_no"], op == "enable")
                return updated, f"核价规则{entry['rule_no']}已{'启用' if op == 'enable' else '停用'}"

            if self.kind == "claim":
                op = self.CLAIM_ACTIONS.get(action.strip())
                if op is None:
                    return None, f"动作「{action}」不属于领件申请可执行范围"
                settlement = eng.price({"claim_no": entry["claim_no"]})
                claim = eng.get_claim(entry["claim_no"])
                return claim or entry, f"申请{entry['claim_no']}已核价，结算单 {settlement['settlement_no']}"

            if self.kind == "settlement":
                op = self.SETTLEMENT_ACTIONS.get(action.strip())
                if op is None:
                    return None, f"动作「{action}」不属于结算单可执行范围"
                no = entry["settlement_no"]
                if op == "commit":
                    updated = eng.commit_settlement(no, {})
                    msg = f"结算单{no}已正式承诺包件"
                elif op == "confirm":
                    updated = eng.confirm_settlement(no, {})
                    msg = f"结算单{no}已经班组确认"
                elif op == "recheck":
                    updated = eng.recheck(no, {})
                    msg = f"结算单{no}余量已核对"
                elif op == "approve_diff":
                    updated = eng.approve_difference(no, {})
                    msg = f"结算单{no}新差额已经经办人认可"
                else:  # outbound：按结算单原号与明细办理出库
                    outbound = eng.create_outbound({"settlement_no": no})
                    updated = eng.get_settlement(no) or entry
                    msg = f"结算单{no}已按原号提交出库 {outbound['outbound_no']}"
                return updated, msg

            # outbound 模块不支持动作流转
            return None, f"出库记录{entry.get('outbound_no')}为终态记录，不支持动作「{action}」"
        except PricingError as exc:
            return None, exc.message


class PricingRuleModuleService(LedgerModuleService):
    MODULE = "pricing_rule"
    ENTITY = "核价规则"
    kind = "rule"


class PartClaimModuleService(LedgerModuleService):
    MODULE = "part_claim"
    ENTITY = "领件申请"
    kind = "claim"


class SettlementModuleService(LedgerModuleService):
    MODULE = "settlement"
    ENTITY = "合同核价结算单"
    kind = "settlement"


class ContractOutboundModuleService(LedgerModuleService):
    MODULE = "contract_outbound"
    ENTITY = "合同出库记录"
    kind = "outbound"
