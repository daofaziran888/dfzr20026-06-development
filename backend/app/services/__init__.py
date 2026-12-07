"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.elevator import ElevatorService
from app.services.plan import PlanService
from app.services.repair import RepairService
from app.services.part import PartService
from app.services.annual import AnnualService
from app.services.rescue import RescueService
from app.services.contract import ContractService
from app.services.dispatch import DispatchService
from app.services.endpoint import EndpointService
from app.services.route import RouteService
from app.services.lease import LeaseService
from app.services.retry import RetryService
from app.services.callback import CallbackService
from app.services.quota import QuotaService
from app.services.supervise import SuperviseService
from app.services.satisfy import SatisfyService
from app.services.blacklist import BlacklistService
from app.services.stats import StatsService
from app.services.audit import AuditService
from app.services.runtime import RuntimeService
from app.services.contract_pricing_modules import (
    PricingRuleModuleService,
    PartClaimModuleService,
    SettlementModuleService,
    ContractOutboundModuleService,
)

_pricing_rule_service = PricingRuleModuleService()
_part_claim_service = PartClaimModuleService()
_settlement_service = SettlementModuleService()
_contract_outbound_service = ContractOutboundModuleService()

SERVICES: dict[str, BaseModuleService] = {
    "elevator": ElevatorService(),
    "plan": PlanService(),
    "repair": RepairService(),
    "part": PartService(),
    "annual": AnnualService(),
    "rescue": RescueService(),
    "contract": ContractService(),
    "dispatch": DispatchService(),
    "endpoint": EndpointService(),
    "route": RouteService(),
    "lease": LeaseService(),
    "retry": RetryService(),
    "callback": CallbackService(),
    "quota": QuotaService(),
    "supervise": SuperviseService(),
    "satisfy": SatisfyService(),
    "blacklist": BlacklistService(),
    "stats": StatsService(),
    "audit": AuditService(),
    "runtime": RuntimeService(),
    # 合同核价结算台账的通用资源适配（同一引擎，支持 /api/{module} 与中文动作）
    "pricing_rule": _pricing_rule_service,
    "pricing-rule": _pricing_rule_service,
    "pricing_rules": _pricing_rule_service,
    "part_claim": _part_claim_service,
    "claim": _part_claim_service,
    "claims": _part_claim_service,
    "settlement": _settlement_service,
    "settlements": _settlement_service,
    "contract_outbound": _contract_outbound_service,
    "outbound": _contract_outbound_service,
    "outbounds": _contract_outbound_service,
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
