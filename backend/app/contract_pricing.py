"""合同核价结算工作流 HTTP 接口。

路由以相对路径定义，在 ``app.main`` 中挂载到多个前缀以兼容不同调用习惯：

- ``/api/contract-pricing``  规范前缀
- ``/api/contract-settlement`` 同义前缀
- ``/api/business/contract-pricing`` 业务工作流前缀（与 dispatch_business 一致）
- ``/api/contract`` 合同领域前缀（``/api/contract/price`` 等）

所有请求体同时接受英文 snake 键与中文业务键；响应同时输出两套键名。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse

from app.services.contract_pricing import (
    PricingError,
    ST_CONFIRMED,
    ST_OUTBOUND,
    ST_TRIAL,
    get_engine,
)

router = APIRouter(tags=["合同核价结算"])


def _error(exc: PricingError) -> JSONResponse:
    payload: dict[str, Any] = {"ok": False, "code": exc.code, "message": exc.message}
    if exc.detail:
        payload["detail"] = exc.detail
    return JSONResponse(status_code=exc.status_code, content=payload)


def _params(request: Request) -> dict[str, str]:
    return {k: v.strip() for k, v in request.query_params.items() if v and v.strip()}


# ---------------------------------------------------------------------------
# 核价规则
# ---------------------------------------------------------------------------

@router.get("/rules", summary="查询核价规则（按合同/规格/关键词）")
def list_rules(request: Request) -> dict[str, Any]:
    p = _params(request)
    engine = get_engine()
    enabled = None
    if "enabled" in p:
        enabled = p["enabled"] in ("1", "true", "yes", "是", "启用")
    rows = engine.list_rules(
        contract_no=p.get("contract_no") or p.get("合同编号"),
        spec=p.get("spec") or p.get("规格型号") or p.get("规格"),
        keyword=p.get("keyword") or p.get("q") or p.get("关键词"),
        enabled=enabled,
    )
    return {"ok": True, "total": len(rows), "items": rows, "规则": rows}


@router.post("/rules", summary="新增核价规则（适用日期/规格/覆盖条件/保内上限）")
def create_rule(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        rule = get_engine().create_rule(payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": "核价规则已新增", "rule": rule, "规则": rule,
            "entry": rule}


@router.get("/rules/{rule_no}", summary="核价规则详情")
def get_rule(rule_no: str) -> dict[str, Any]:
    rule = get_engine().get_rule(rule_no)
    if rule is None:
        return _error(PricingError(f"核价规则不存在：{rule_no}", 404, "RULE_NOT_FOUND"))  # type: ignore[return-value]
    return {"ok": True, "rule": rule, "规则": rule}


# ---------------------------------------------------------------------------
# 领件申请接收
# ---------------------------------------------------------------------------

@router.post("/claims", summary="接收领件申请（A/B 两笔均可先接收）")
def receive_claim(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        claim = get_engine().receive_claim(payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": "领件申请已接收", "claim": claim, "申请": claim,
            "entry": claim}


@router.get("/claims", summary="领件申请列表")
def list_claims(request: Request) -> dict[str, Any]:
    p = _params(request)
    rows = get_engine().list_claims(
        contract_no=p.get("contract_no") or p.get("合同编号"),
        status=p.get("status") or p.get("状态"),
        keyword=p.get("keyword") or p.get("q"),
    )
    return {"ok": True, "total": len(rows), "items": rows, "申请": rows}


@router.get("/claims/{claim_no}", summary="领件申请详情")
def get_claim(claim_no: str) -> dict[str, Any]:
    claim = get_engine().get_claim(claim_no)
    if claim is None:
        return _error(PricingError(f"领件申请不存在：{claim_no}", 404, "CLAIM_NOT_FOUND"))  # type: ignore[return-value]
    return {"ok": True, "claim": claim, "申请": claim}


# ---------------------------------------------------------------------------
# 核价 / 结算单
# ---------------------------------------------------------------------------

@router.post("/price", summary="核定领件应付额：按规则逐规格核价（可同时正式承诺）")
def price(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """核价主接口。

    关键载荷（均支持中文键）：
    - contract_no/合同编号、price_date/适用日期
    - claim_no/申请编号（对已接收申请核价）
    - items/明细：[{spec/规格型号, quantity/数量, unit_price/单价, serial_no/序列号}]
    - commit/承诺=true 且 committed_by/承诺人=合同承办 时，核价即给出正式承诺并占用包件
    - source/来源 或 operator_role/角色 区分「合同核价」与「库房当场核价」
    """
    try:
        settlement = get_engine().price(payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    committed = settlement["status"] != ST_TRIAL
    return {
        "ok": True,
        "message": ("核价完成并已正式承诺包件" if committed else "核价完成，结算单为试算状态"),
        "settlement": settlement, "结算单": settlement, "entry": settlement,
        "settlement_no": settlement["settlement_no"],
        "结算编号": settlement["结算编号"],
        "status": settlement["status"], "状态": settlement["状态"],
        "totals": settlement["totals"], "合计": settlement["合计"],
    }


# 语义别名：创建结算单
@router.post("/settlements", summary="创建核价结算单（/price 别名）")
def create_settlement(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return price(payload)


@router.post("/pricing/quote", summary="核价试算（/price 别名，不承诺）")
def pricing_quote(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    payload = {**payload, "commit": False, "承诺": False}
    return price(payload)


@router.get("/settlements", summary="结算单列表")
def list_settlements(request: Request) -> dict[str, Any]:
    p = _params(request)
    plan_id = p.get("plan_id") or p.get("计划id")
    rows = get_engine().list_settlements(
        contract_no=p.get("contract_no") or p.get("合同编号"),
        status=p.get("status") or p.get("状态"),
        claim_no=p.get("claim_no") or p.get("申请编号"),
        plan_id=int(plan_id) if plan_id and plan_id.isdigit() else None,
        plan_no=p.get("plan_no") or p.get("计划编号"),
        keyword=p.get("keyword") or p.get("q"),
    )
    return {"ok": True, "total": len(rows), "items": rows, "结算单": rows}


@router.get("/settlements/{settlement_no}", summary="结算单详情（含承诺/确认/出库）")
def get_settlement(settlement_no: str) -> dict[str, Any]:
    settlement = get_engine().get_settlement(settlement_no)
    if settlement is None:
        return _error(PricingError(f"结算单不存在：{settlement_no}", 404, "SETTLEMENT_NOT_FOUND"))  # type: ignore[return-value]
    return {"ok": True, "settlement": settlement, "结算单": settlement}


@router.post("/settlements/{settlement_no}/commit", summary="合同承办对试算结算单给出正式承诺")
def commit_settlement(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        settlement = get_engine().commit_settlement(settlement_no, payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": f"结算单 {settlement_no} 已正式承诺包件",
            "settlement": settlement, "结算单": settlement, "entry": settlement}


@router.post("/settlements/{settlement_no}/recheck", summary="核对保内余量并重新试算差额")
def recheck_settlement(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        result = get_engine().recheck(settlement_no, payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    diff = result.get("recheck", {})
    return {"ok": True,
            "message": "余量已核对，发现新差额" if diff.get("changed") else "余量无变化，核价仍有效",
            "settlement": result, "结算单": result, "difference": diff, "新差额": diff}


@router.post("/settlements/{settlement_no}/approve-difference",
             summary="经办人认可新的差额（可随即承诺）")
def approve_difference(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        settlement = get_engine().approve_difference(settlement_no, payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": "经办人已认可新的差额",
            "settlement": settlement, "结算单": settlement, "entry": settlement}


# 别名路径
@router.post("/settlements/{settlement_no}/approve-diff", include_in_schema=False)
def approve_diff_alias(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return approve_difference(settlement_no, payload)


@router.post("/settlements/{settlement_no}/acknowledge-difference", include_in_schema=False)
def acknowledge_diff_alias(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return approve_difference(settlement_no, payload)


@router.post("/settlements/{settlement_no}/confirm", summary="班组确认结算（出库前置）")
def confirm_settlement(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        settlement = get_engine().confirm_settlement(settlement_no, payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": f"结算单 {settlement_no} 已经班组确认",
            "settlement": settlement, "结算单": settlement, "entry": settlement}


@router.post("/settlements/{settlement_no}/confirm-settlement", include_in_schema=False)
def confirm_settlement_alias(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return confirm_settlement(settlement_no, payload)


# ---------------------------------------------------------------------------
# 出库（仓库按原结算编号提交）
# ---------------------------------------------------------------------------

@router.post("/outbound", summary="仓库凭原结算编号提交出库（同一配件重送自动去重）")
def create_outbound(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        outbound = get_engine().create_outbound(payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    if outbound.get("replayed"):
        message = "相同出库请求已受理，返回原出库记录（幂等）"
    elif outbound.get("resend_item_count"):
        message = "检测到已出库同一支配件重送，已关联原出库，未再次占用合同包件"
    else:
        message = "出库已提交，仓库按原结算编号兑现包件/应付金额"
    return {"ok": True, "message": message,
            "outbound": outbound, "出库": outbound, "entry": outbound}


@router.post("/outbounds", include_in_schema=False)
def create_outbound_alias(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return create_outbound(payload)


@router.get("/outbounds", summary="出库记录列表")
def list_outbounds(request: Request) -> dict[str, Any]:
    p = _params(request)
    rows = get_engine().list_outbounds(
        settlement_no=p.get("settlement_no") or p.get("原结算编号"),
        keyword=p.get("keyword") or p.get("q"),
    )
    return {"ok": True, "total": len(rows), "items": rows, "出库记录": rows}


@router.get("/outbounds/{outbound_no}", summary="出库记录详情")
def get_outbound(outbound_no: str) -> dict[str, Any]:
    outbound = get_engine().get_outbound(outbound_no)
    if outbound is None:
        return _error(PricingError(f"出库单不存在：{outbound_no}", 404, "OUTBOUND_NOT_FOUND"))  # type: ignore[return-value]
    return {"ok": True, "outbound": outbound, "出库": outbound}


# ---------------------------------------------------------------------------
# 回查 / 轨迹 / 余量
# ---------------------------------------------------------------------------

@router.get("/trace/{settlement_no}", summary="凭原结算编号回查承诺包件、金额与实际领件对应关系")
def trace_settlement(settlement_no: str) -> dict[str, Any]:
    try:
        trace = get_engine().trace(settlement_no)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "trace": trace, "回查": trace}


@router.get("/settlements/{settlement_no}/trace", include_in_schema=False)
def trace_settlement_alias(settlement_no: str) -> dict[str, Any]:
    return trace_settlement(settlement_no)


@router.get("/trace-by-serial/{serial_no}", summary="按配件序列号回查哪次承诺覆盖实际领件")
def trace_by_serial(serial_no: str) -> dict[str, Any]:
    try:
        result = get_engine().trace_by_serial(serial_no)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, **result}


@router.get("/quota", summary="查询合同规格保内余量与竞争试算")
def quota(request: Request,
          contract_no: str = Query(default=""),
          spec: str = Query(default=""),
          price_date: str | None = Query(default=None),
          rule_no: str | None = Query(default=None)) -> dict[str, Any]:
    p = _params(request)
    contract_no = contract_no or p.get("contract_no") or p.get("合同编号") or ""
    spec = spec or p.get("spec") or p.get("规格型号") or p.get("规格") or ""
    if not contract_no or not spec:
        return _error(PricingError("必须提供 contract_no/合同编号 与 spec/规格型号", 422,
                                   "MISSING_FIELD"))  # type: ignore[return-value]
    status = get_engine().quota_status(contract_no, spec, price_date or p.get("适用日期"), rule_no)
    return {"ok": True, "quota": status, "余量": status}


@router.get("/contracts/{contract_no}/commitments",
            summary="按合同（可凭原结算编号）查询此前承诺过的包件和金额")
def contract_commitments(contract_no: str, settlement_no: str | None = Query(default=None)) -> dict[str, Any]:
    result = get_engine().contract_commitments(contract_no, settlement_no)
    return {"ok": True, **result}


# ---------------------------------------------------------------------------
# 合同更正
# ---------------------------------------------------------------------------

@router.post("/contract-corrections", summary="合同更正：凭原结算编号回查承诺包件与金额")
def create_correction(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    try:
        result = get_engine().create_correction(payload)
    except PricingError as exc:
        return _error(exc)  # type: ignore[return-value]
    return {"ok": True, "message": "合同更正已登记，并凭原结算编号回查历史承诺", **result}


@router.post("/corrections", include_in_schema=False)
def create_correction_alias(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return create_correction(payload)


# ---------------------------------------------------------------------------
# 维保计划提交核对（门控）
# ---------------------------------------------------------------------------

def _plan_service():
    from app.services import service_for
    return service_for("plan")


@router.get("/plans/{plan_id}/settlement-check", summary="核对维保计划的已确认结算单")
def plan_settlement_check(plan_id: int) -> dict[str, Any]:
    check = get_engine().check_plan_settlements(plan_id=plan_id)
    return {"ok": check["valid"], "check": check, "核对": check}


@router.post("/plans/{plan_id}/submit",
             summary="维保经办提交维保计划：用本计划已确认结算单核对，无有效结算保留待确认")
def submit_plan(plan_id: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    from app.store import store

    check = get_engine().check_plan_settlements(plan_id=plan_id)
    plan_service = _plan_service()
    plan = store.find("plan", plan_id)
    if plan is None:
        return _error(PricingError(f"维保计划不存在：{plan_id}", 404, "PLAN_NOT_FOUND"))  # type: ignore[return-value]

    if not check["valid"]:
        # 没有有效结算：保留（置为）待确认，不允许提交为已确认
        with store.edit("plan"):
            row = store.find("plan", plan_id)
            if row is not None:
                row["status"] = "待确认"
                row["pending"] = True
                row["abnormal"] = bool(row.get("abnormal", False))
        return {
            "ok": False,
            "code": "NO_VALID_SETTLEMENT",
            "message": f"维保计划 {plan_id} 没有本计划的有效已确认结算单，已保留待确认",
            "plan": store.find("plan", plan_id),
            "check": check,
        }

    entry, message = plan_service.run_action(plan_id, "提交维保计划")
    return {
        "ok": entry is not None,
        "message": f"维保计划已提交确认；{check['message']}",
        "plan": entry,
        "entry": entry,
        "check": check,
    }


# ---------------------------------------------------------------------------
# 单复数 / 动宾路径别名：兼容不同参考实现的路径命名
# ---------------------------------------------------------------------------

@router.post("/pricing", include_in_schema=False)
def pricing_alias(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return price(payload)


@router.post("/settlement/price", include_in_schema=False)
def settlement_price_alias(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return price(payload)


@router.get("/rule/{rule_no}", include_in_schema=False)
def get_rule_singular(rule_no: str) -> dict[str, Any]:
    return get_rule(rule_no)


@router.get("/claim/{claim_no}", include_in_schema=False)
def get_claim_singular(claim_no: str) -> dict[str, Any]:
    return get_claim(claim_no)


@router.get("/settlement/{settlement_no}", include_in_schema=False)
def get_settlement_singular(settlement_no: str) -> dict[str, Any]:
    return get_settlement(settlement_no)


@router.post("/settlement/{settlement_no}/commit", include_in_schema=False)
def commit_singular(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return commit_settlement(settlement_no, payload)


@router.post("/settlement/{settlement_no}/confirm", include_in_schema=False)
def confirm_singular(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return confirm_settlement(settlement_no, payload)


@router.post("/settlement/{settlement_no}/recheck", include_in_schema=False)
def recheck_singular(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return recheck_settlement(settlement_no, payload)


@router.post("/settlement/{settlement_no}/approve-difference", include_in_schema=False)
def approve_diff_singular(settlement_no: str, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return approve_difference(settlement_no, payload)


@router.get("/outbound/{outbound_no}", include_in_schema=False)
def get_outbound_singular(outbound_no: str) -> dict[str, Any]:
    return get_outbound(outbound_no)


@router.post("/plans/{plan_id}/submit-maintenance", include_in_schema=False)
def submit_plan_alias(plan_id: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return submit_plan(plan_id, payload)
