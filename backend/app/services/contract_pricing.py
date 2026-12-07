"""维保合同核价 / 结算 / 出库领域引擎。

业务脉络（与需求场景一一对应）：

1. 核价规则按「适用日期 + 配件规格 + 覆盖条件 + 保内上限」计算逐规格的
   包件数量、保内覆盖数量与未覆盖规格的单独应付额。
2. 领件申请先接收；核价产出结算单（试算）。合同承办可在核价时给出一笔
   正式承诺，承诺即占用（或预留）该合同该规格的保内包件余量；库房也可对
   尚未承诺的申请办理当场核价。
3. 班组先确认结算（已确认），仓库随后凭「原结算编号」提交出库。
4. 同一支配件（序列号）已出库后重送，幂等回查原出库，不再占用合同包件。
5. 合同更正可凭原结算编号回查此前承诺过的包件与金额；出库链路可回查是
   哪一次承诺覆盖了实际领件。
6. 维保计划提交时，用本计划的已确认结算单核对包件/应付金额；没有有效
   结算则计划保留待确认。

存储：复用 workbench 的 SQLite 文件（``store.path``），新增本领域自有表，
全部写操作在 ``BEGIN IMMEDIATE`` 事务内完成，保证两笔申请竞争同一只包件时
的分配与冲突可判定。可用环境变量 ``CONTRACT_PRICING_DB`` 覆盖库路径。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable

from app.store import store

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

# 结算单状态
ST_TRIAL = "试算"            # 核价试算，尚未正式承诺
ST_DIFF = "差额待认可"      # 余量变化导致新差额，待经办人认可
ST_COMMITTED = "已承诺"     # 合同承办已正式承诺包件
ST_CONFIRMED = "已确认"     # 班组已确认结算
ST_OUTBOUND = "已出库"      # 仓库已按原号出库

SETTLEMENT_STATUSES = [ST_TRIAL, ST_DIFF, ST_COMMITTED, ST_CONFIRMED, ST_OUTBOUND]

# 申请状态
CLAIM_RECEIVED = "已接收"
CLAIM_PRICED = "已核价"
CLAIM_COMMITTED = "已承诺"
CLAIM_CONFIRMED = "已确认"
CLAIM_OUTBOUND = "已出库"

COVERAGE_PACKAGE = "package"    # 合同包件 / 保内覆盖
COVERAGE_SELF = "self_pay"     # 不覆盖，全部自付

COMMIT_EVENT = "commit"
RELEASE_EVENT = "release"

CNY = "CNY"


class PricingError(Exception):
    """业务校验/冲突错误；router 层映射为 HTTP 响应。"""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: str = "PRICING_ERROR",
        detail: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.detail = detail or {}


class DifferencePending(PricingError):
    """试算余量已变化，需要经办人认可新差额后才能承诺。"""

    def __init__(self, settlement: dict[str, Any], difference: dict[str, Any]):
        super().__init__(
            "保内余量发生变化，核价差额已更新，请经办人认可新的差额后再承诺",
            status_code=409,
            code="DIFFERENCE_PENDING",
            detail={"settlement_no": settlement["settlement_no"],
                    "status": ST_DIFF, "difference": difference},
        )
        self.settlement = settlement
        self.difference = difference


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_text() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def compact_date(value: str) -> str:
    return value.replace("-", "").replace("/", "")[:8]


def parse_date(value: Any, field: str = "适用日期", default: str | None = None) -> str:
    if value is None or str(value).strip() == "":
        if default is not None:
            return default
        return today_text()
    text = str(value).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise PricingError(f"{field}日期格式错误，应为 YYYY-MM-DD：{value}", 400, "BAD_DATE")


def money(value: Any) -> float:
    """统一金额为两位小数 float（响应中以数字返回，便于断言比较）。"""
    try:
        return float(Decimal(str(value if value not in (None, "") else "0")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0.0


def money_str(value: Any) -> str:
    return str(Decimal(str(value if value not in (None, "") else "0")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP))


def as_int(value: Any, default: int = 0, minimum: int | None = None) -> int:
    try:
        result = int(Decimal(str(value if value not in (None, "") else default)))
    except Exception:
        result = default
    if minimum is not None and result < minimum:
        result = minimum
    return result


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("1", "true", "yes", "y", "是", "真", "正式承诺", "承诺")


def pick(data: dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    """按候选键名（中英文别名）取第一个非空值。"""
    for key in keys:
        if key in data and data[key] is not None and str(data[key]).strip() != "":
            return data[key]
    return default


def norm_spec(value: Any) -> str:
    return str(value or "").strip()


# 中英文字段别名映射（响应同时输出两套键，请求接受任意一套）
RULE_ALIASES = {
    "rule_no": ["rule_no", "ruleNo", "规则编号", "核价规则编号", "规则号"],
    "name": ["name", "rule_name", "规则名称", "核价规则名称"],
    "contract_no": ["contract_no", "contractNo", "合同编号", "合同号", "合同"],
    "part_name": ["part_name", "partName", "配件名称", "配件", "名称"],
    "spec": ["spec", "spec_model", "规格型号", "规格", "配件规格", "型号规格"],
    "effective_from": ["effective_from", "effectiveFrom", "valid_from", "生效日期", "适用起始日期", "适用开始日期", "起始日期"],
    "effective_to": ["effective_to", "effectiveTo", "valid_to", "expiry_date", "失效日期", "适用截止日期", "适用结束日期", "截止日期", "到期日"],
    "coverage_type": ["coverage_type", "coverageType", "覆盖类型", "覆盖方式"],
    "coverage_desc": ["coverage", "coverage_condition", "coverage_desc", "覆盖条件", "覆盖范围", "承保条件"],
    "package_size": ["package_size", "packageSize", "每包件数量", "包件规格", "每包件件数"],
    "warranty_cap": ["warranty_cap", "warrantyCap", "保内上限", "保内限额", "保内额度", "质保上限", "上限数量"],
    "unit_price": ["unit_price", "unitPrice", "price", "单价", "核价单价", "自付单价", "配件单价"],
    "package_amount": ["package_amount", "packageAmount", "包件金额", "包件单价", "每包件金额", "包件价值"],
    "enabled": ["enabled", "is_enabled", "是否启用", "启用状态"],
    "remark": ["remark", "note", "备注", "说明"],
}

CLAIM_ALIASES = {
    "claim_no": ["claim_no", "claimNo", "申请编号", "领件申请编号", "领料申请编号", "申请号"],
    "contract_no": RULE_ALIASES["contract_no"],
    "plan_id": ["plan_id", "planId", "plan_pk", "计划id", "维保计划id", "计划ID"],
    "plan_no": ["plan_no", "planNo", "计划编号", "维保计划编号", "计划号"],
    "applicant": ["applicant", "team", "班组", "申请班组", "申请人", "申报班组"],
    "picker": ["picker", "picker_name", "领料员", "领取人", "领料人", "领件人", "取件人"],
    "handler": ["handler", "contract_handler", "合同承办", "合同承办人", "承办人"],
    "price_date": ["price_date", "priceDate", "applicable_date", "apply_date", "date", "适用日期", "核价日期", "申请日期", "领用日期"],
    "choice": ["choice", "coverage_choice", "pay_choice", "走保内或自付", "保内选择", "结算方式"],
    "remark": RULE_ALIASES["remark"],
}

SETTLE_ALIASES = {
    "settlement_no": ["settlement_no", "settlementNo", "结算编号", "核价编号", "结算单号", "原结算编号", "原号"],
    "claim_no": CLAIM_ALIASES["claim_no"],
    "contract_no": CLAIM_ALIASES["contract_no"],
    "plan_id": CLAIM_ALIASES["plan_id"],
    "plan_no": CLAIM_ALIASES["plan_no"],
    "price_date": CLAIM_ALIASES["price_date"],
    "operator": ["operator", "operator_name", "经办人", "操作员", "核价人", "办理人"],
    "operator_role": ["operator_role", "role", "角色", "办理角色", "渠道"],
    "source": ["source", "price_source", "来源", "核价来源", "办理渠道"],
    "committed_by": ["committed_by", "commit_by", "承诺人", "合同承办", "正式承诺人"],
    "committed_at": ["committed_at", "承诺时间"],
    "confirmed_by": ["confirmed_by", "confirm_by", "confirmer", "确认人", "班组确认人", "班组"],
    "confirmed_at": ["confirmed_at", "确认时间"],
    "approved_by": ["approved_by", "approver", "认可人", "经办人认可人"],
    "approved_at": ["approved_at", "认可时间"],
    "note": ["note", "remark", "commit_note", "承诺备注", "备注"],
    "outbound_no": ["outbound_no", "outboundNo", "出库单号", "出库编号", "出库号"],
    "picker": CLAIM_ALIASES["picker"],
    "warehouse_operator": ["warehouse_operator", "keeper", "库管员", "仓管员", "仓库经办人", "出库经办人"],
}

ITEM_ALIASES = {
    "part_name": RULE_ALIASES["part_name"],
    "spec": RULE_ALIASES["spec"],
    "quantity": ["quantity", "qty", "count", "数量", "领用数量", "申请数量", "核定数量"],
    "unit_price": RULE_ALIASES["unit_price"],
    "serial_no": ["serial_no", "serialNo", "serial", "part_serial", "配件序列号", "序列号", "配件支码", "唯一码", "条码"],
    "package_size": RULE_ALIASES["package_size"],
}


def alias(data: dict[str, Any], mapping: dict[str, list[str]]) -> dict[str, Any]:
    """把任意中英文别名载荷规范化为 english snake 键。"""
    out: dict[str, Any] = {}
    for canonical, keys in mapping.items():
        if canonical in data:
            out[canonical] = data[canonical]
            continue
        value = pick(data, keys)
        if value is not None:
            out[canonical] = value
    return out


def extract_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """从载荷中提取逐规格明细；支持 items/lines/明细 或顶层单规格。"""
    raw_items = pick(data, ["items", "lines", "details", "item_list", "配件明细", "领件明细", "明细", "规格明细"])
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for raw in raw_items:
            if isinstance(raw, dict):
                items.append(alias(raw, ITEM_ALIASES))
            else:
                items.append({"spec": raw})
    # 顶层直接给了规格/数量时，视为单行
    if not items and (pick(data, ITEM_ALIASES["spec"]) is not None):
        items.append(alias(data, ITEM_ALIASES))
    normalized = []
    for item in items:
        spec = norm_spec(item.get("spec"))
        qty = as_int(item.get("quantity"), default=1, minimum=1)
        normalized.append({
            "part_name": str(item.get("part_name") or "").strip(),
            "spec": spec,
            "quantity": qty,
            "unit_price": item.get("unit_price"),
            "serial_no": str(item.get("serial_no") or "").strip() or None,
            "package_size": item.get("package_size"),
        })
    return [it for it in normalized if it["spec"]]


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS cp_rules (
    id INTEGER PRIMARY KEY,
    rule_no TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    contract_no TEXT NOT NULL,
    part_name TEXT NOT NULL DEFAULT '',
    spec TEXT NOT NULL,
    effective_from TEXT,
    effective_to TEXT,
    coverage_type TEXT NOT NULL DEFAULT 'package',
    coverage_desc TEXT NOT NULL DEFAULT '',
    package_size INTEGER NOT NULL DEFAULT 1,
    warranty_cap INTEGER NOT NULL DEFAULT 0,
    unit_price TEXT NOT NULL DEFAULT '0.00',
    package_amount TEXT NOT NULL DEFAULT '0.00',
    enabled INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_claims (
    id INTEGER PRIMARY KEY,
    claim_no TEXT UNIQUE NOT NULL,
    contract_no TEXT NOT NULL,
    plan_id INTEGER,
    plan_no TEXT NOT NULL DEFAULT '',
    applicant TEXT NOT NULL DEFAULT '',
    picker TEXT NOT NULL DEFAULT '',
    handler TEXT NOT NULL DEFAULT '',
    price_date TEXT NOT NULL,
    choice TEXT NOT NULL DEFAULT 'auto',
    items_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT '已接收',
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_settlements (
    id INTEGER PRIMARY KEY,
    settlement_no TEXT UNIQUE NOT NULL,
    claim_no TEXT NOT NULL DEFAULT '',
    contract_no TEXT NOT NULL,
    plan_id INTEGER,
    plan_no TEXT NOT NULL DEFAULT '',
    price_date TEXT NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '合同核价',
    operator TEXT NOT NULL DEFAULT '',
    operator_role TEXT NOT NULL DEFAULT '',
    lines_json TEXT NOT NULL DEFAULT '[]',
    quote_json TEXT NOT NULL DEFAULT '[]',
    totals_json TEXT NOT NULL DEFAULT '{}',
    difference_json TEXT NOT NULL DEFAULT '{}',
    diff_approved INTEGER NOT NULL DEFAULT 0,
    diff_approved_by TEXT NOT NULL DEFAULT '',
    diff_approved_at TEXT NOT NULL DEFAULT '',
    commitment_json TEXT NOT NULL DEFAULT '{}',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT NOT NULL DEFAULT '',
    outbound_no TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_allocations (
    id INTEGER PRIMARY KEY,
    settlement_no TEXT NOT NULL,
    claim_no TEXT NOT NULL DEFAULT '',
    contract_no TEXT NOT NULL,
    rule_no TEXT NOT NULL DEFAULT '',
    spec TEXT NOT NULL,
    event TEXT NOT NULL,
    allocated_qty INTEGER NOT NULL DEFAULT 0,
    package_qty INTEGER NOT NULL DEFAULT 0,
    amount TEXT NOT NULL DEFAULT '0.00',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_outbounds (
    id INTEGER PRIMARY KEY,
    outbound_no TEXT UNIQUE NOT NULL,
    settlement_no TEXT NOT NULL,
    claim_no TEXT NOT NULL DEFAULT '',
    contract_no TEXT NOT NULL DEFAULT '',
    plan_id INTEGER,
    picker TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    items_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT '已出库',
    resend INTEGER NOT NULL DEFAULT 0,
    duplicate_of TEXT NOT NULL DEFAULT '',
    request_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_corrections (
    id INTEGER PRIMARY KEY,
    correction_no TEXT UNIQUE NOT NULL,
    contract_no TEXT NOT NULL DEFAULT '',
    original_settlement_no TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    corrected_by TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cp_events (
    id INTEGER PRIMARY KEY,
    ref_type TEXT NOT NULL DEFAULT '',
    ref_no TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cp_rules_match ON cp_rules(contract_no, spec, enabled);
CREATE INDEX IF NOT EXISTS idx_cp_alloc_pool ON cp_allocations(contract_no, spec, rule_no, event);
CREATE INDEX IF NOT EXISTS idx_cp_settle_plan ON cp_settlements(plan_id, plan_no);
CREATE INDEX IF NOT EXISTS idx_cp_outbound_settle ON cp_outbounds(settlement_no);
"""


class ContractPricingEngine:
    """核价结算领域引擎；所有方法可直接被测试调用，也可经 router 暴露。"""

    def __init__(self, db_path: str | os.PathLike[str] | None = None):
        self.db_path = str(db_path or os.environ.get("CONTRACT_PRICING_DB") or store.path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()
        self._seed_demo()

    # -- 连接 -------------------------------------------------------------

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def tx(self):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def _event(self, conn: sqlite3.Connection, ref_type: str, ref_no: str,
               action: str, actor: str = "", detail: dict[str, Any] | None = None) -> None:
        conn.execute(
            "INSERT INTO cp_events(ref_type,ref_no,action,actor,detail_json,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (ref_type, ref_no, action, actor,
             json.dumps(detail or {}, ensure_ascii=False), now_text()),
        )

    # -- 演示基线数据：一只滚轮尚有保内余量 -------------------------------

    def _seed_demo(self) -> None:
        """写入与需求场景一致的演示基线：CON-2023-001 滚轮规则，上限2，
        已有一次承诺+出库占用1只，故保内余量恰为1。幂等。"""
        with self.tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM cp_rules WHERE rule_no=?", ("PR-DEMO-ROLLER",)
            ).fetchone()
            if exists:
                return
            ts = "2025-12-01 10:00:00"
            conn.execute(
                "INSERT INTO cp_rules(id,rule_no,name,contract_no,part_name,spec,"
                "effective_from,effective_to,coverage_type,coverage_desc,package_size,"
                "warranty_cap,unit_price,package_amount,enabled,version,remark,created_at,updated_at) "
                "VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,?,?,?)",
                ("PR-DEMO-ROLLER", "滚轮保内核价规则（万达广场）", "CON-2023-001",
                 "滚轮", "GL-ROLLER-600", "2025-01-01", "2026-12-31",
                 COVERAGE_PACKAGE, "合同服务范围内含滚轮包件，保内上限按只核定",
                 1, 2, "1200.00", "1200.00",
                 "演示基线：上限2只，已承诺并出库1只，剩余保内余量1只", ts, ts),
            )
            conn.execute(
                "INSERT INTO cp_claims(id,claim_no,contract_no,plan_id,plan_no,applicant,"
                "picker,handler,price_date,choice,items_json,status,remark,created_at,updated_at) "
                "VALUES (1,?,?,3,'', '维保一班','领料员赵师傅','合同承办周敏','2025-12-01','auto',"
                "?, '已出库','历史滚轮领件（演示基线）',?,?)",
                ("LQ-DEMO-ROLLER-01", "CON-2023-001",
                 json.dumps([{"part_name": "滚轮", "spec": "GL-ROLLER-600", "quantity": 1,
                              "serial_no": "ROLLER-SN-DEMO-01"}], ensure_ascii=False),
                 ts, ts),
            )
            seed_lines = [{
                "part_name": "滚轮", "spec": "GL-ROLLER-600", "quantity": 1,
                "rule_no": "PR-DEMO-ROLLER", "coverage_type": COVERAGE_PACKAGE,
                "coverage": "合同服务范围内含滚轮包件，保内上限按只核定",
                "package_size": 1, "package_qty": 1, "request_package_qty": 1,
                "cap": 2, "consumed": 0, "remaining": 2,
                "covered_qty": 1, "uncovered_qty": 0,
                "unit_price": 1200.0, "package_amount": 1200.0,
                "covered_amount": 1200.0, "payable_amount": 0.0,
                "serial_no": "ROLLER-SN-DEMO-01",
            }]
            totals = {"quantity": 1, "package_qty": 1, "covered_qty": 1,
                      "uncovered_qty": 0, "covered_amount": 1200.0,
                      "package_amount": 1200.0, "payable_amount": 0.0}
            commitment = {"committed_by": "合同承办周敏", "committed_at": ts,
                          "note": "演示基线正式承诺",
                          "packages": [{"part_name": "滚轮", "spec": "GL-ROLLER-600",
                                        "package_qty": 1, "covered_qty": 1, "amount": 1200.0}]}
            conn.execute(
                "INSERT INTO cp_settlements(id,settlement_no,claim_no,contract_no,plan_id,plan_no,"
                "price_date,status,source,operator,operator_role,lines_json,quote_json,totals_json,"
                "difference_json,diff_approved,diff_approved_by,diff_approved_at,commitment_json,"
                "confirmed_by,confirmed_at,outbound_no,created_at,updated_at) "
                "VALUES (1,?,?,?,3,'','2025-12-01','已出库','合同核价','合同承办周敏','合同承办',"
                "?, ?, ?, '{}',0,'','', ?, '维保一班','2025-12-01 11:00:00','CK-DEMO-ROLLER-01',?,?)",
                ("JS-DEMO-ROLLER-01", "LQ-DEMO-ROLLER-01", "CON-2023-001",
                 json.dumps(seed_lines, ensure_ascii=False),
                 json.dumps(seed_lines, ensure_ascii=False),
                 json.dumps(totals, ensure_ascii=False),
                 json.dumps(commitment, ensure_ascii=False), ts, ts),
            )
            conn.execute(
                "INSERT INTO cp_allocations(settlement_no,claim_no,contract_no,rule_no,spec,event,"
                "allocated_qty,package_qty,amount,actor,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("JS-DEMO-ROLLER-01", "LQ-DEMO-ROLLER-01", "CON-2023-001",
                 "PR-DEMO-ROLLER", "GL-ROLLER-600", COMMIT_EVENT, 1, 1, "1200.00",
                 "合同承办周敏", ts),
            )
            conn.execute(
                "INSERT INTO cp_outbounds(id,outbound_no,settlement_no,claim_no,contract_no,plan_id,"
                "picker,operator,items_json,status,resend,duplicate_of,request_key,created_at) "
                "VALUES (1,'CK-DEMO-ROLLER-01','JS-DEMO-ROLLER-01','LQ-DEMO-ROLLER-01',"
                "'CON-2023-001',3,'领料员赵师傅','库管员孙库',?, '已出库',0,'','',?)",
                (json.dumps([{"part_name": "滚轮", "spec": "GL-ROLLER-600", "quantity": 1,
                              "serial_no": "ROLLER-SN-DEMO-01", "resend": False,
                              "duplicate_of": ""}], ensure_ascii=False), ts),
            )
            self._event(conn, "settlement", "JS-DEMO-ROLLER-01", "承诺", "合同承办周敏",
                        {"packages": commitment["packages"]})
            self._event(conn, "outbound", "CK-DEMO-ROLLER-01", "出库", "库管员孙库",
                        {"settlement_no": "JS-DEMO-ROLLER-01"})

    # -- 规则 -------------------------------------------------------------

    def create_rule(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = alias(payload, RULE_ALIASES)
        contract_no = str(data.get("contract_no") or "").strip()
        spec = norm_spec(data.get("spec"))
        if not contract_no:
            raise PricingError("核价规则缺少合同编号", 422, "MISSING_FIELD",
                               {"missing": ["合同编号"]})
        if not spec:
            raise PricingError("核价规则缺少配件规格", 422, "MISSING_FIELD",
                               {"missing": ["配件规格"]})
        price_date = parse_date(data.get("effective_from"), "适用起始日期", default=today_text())
        eff_to = parse_date(data.get("effective_to"), "适用截止日期") if data.get("effective_to") else None
        coverage_type = str(data.get("coverage_type") or COVERAGE_PACKAGE).strip()
        if coverage_type in ("包件", "保内", "合同包件", "package_cover", "warranty"):
            coverage_type = COVERAGE_PACKAGE
        elif coverage_type in ("自付", "不覆盖", "self", "self_pay", "none"):
            coverage_type = COVERAGE_SELF
        rule_no = str(data.get("rule_no") or "").strip()
        ts = now_text()
        with self.tx() as conn:
            if rule_no:
                if conn.execute("SELECT 1 FROM cp_rules WHERE rule_no=?", (rule_no,)).fetchone():
                    raise PricingError(f"核价规则编号已存在：{rule_no}", 409, "RULE_EXISTS")
            else:
                next_id = conn.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM cp_rules").fetchone()["n"]
                rule_no = f"GZ-{compact_date(today_text())}-{next_id:04d}"
            cur = conn.execute(
                "INSERT INTO cp_rules(rule_no,name,contract_no,part_name,spec,effective_from,"
                "effective_to,coverage_type,coverage_desc,package_size,warranty_cap,unit_price,"
                "package_amount,enabled,version,remark,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,?,?,?)",
                (rule_no, str(data.get("name") or f"{spec}核价规则"), contract_no,
                 str(data.get("part_name") or "").strip(), spec, price_date, eff_to,
                 coverage_type, str(data.get("coverage_desc") or ("合同包件保内覆盖" if coverage_type == COVERAGE_PACKAGE else "不覆盖，按单价自付")),
                 as_int(data.get("package_size"), 1, minimum=1),
                 as_int(data.get("warranty_cap"), 0, minimum=0),
                 money_str(data.get("unit_price", 0)), money_str(data.get("package_amount", data.get("unit_price", 0))),
                 str(data.get("remark") or ""), ts, ts),
            )
            if not data.get("rule_no"):
                rule_no = f"GZ-{compact_date(today_text())}-{cur.lastrowid:04d}"
                conn.execute("UPDATE cp_rules SET rule_no=? WHERE id=?", (rule_no, cur.lastrowid))
            if truthy(data.get("enabled", True)) is False:
                conn.execute("UPDATE cp_rules SET enabled=0 WHERE rule_no=?", (rule_no,))
            self._event(conn, "rule", rule_no, "创建核价规则",
                        str(pick(payload, RULE_ALIASES["remark"], "") or ""))
        return self.get_rule(rule_no)  # type: ignore[return-value]

    def list_rules(self, contract_no: str | None = None, spec: str | None = None,
                   keyword: str | None = None, enabled: bool | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cp_rules WHERE 1=1"
        args: list[Any] = []
        if contract_no:
            sql += " AND contract_no=?"
            args.append(contract_no.strip())
        if spec:
            sql += " AND spec=?"
            args.append(spec.strip())
        if enabled is not None:
            sql += " AND enabled=?"
            args.append(1 if enabled else 0)
        if keyword:
            sql += " AND (name LIKE ? OR spec LIKE ? OR part_name LIKE ? OR rule_no LIKE ?)"
            like = f"%{keyword.strip()}%"
            args.extend([like, like, like, like])
        sql += " ORDER BY id DESC"
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        return [present_rule(r) for r in rows]

    def get_rule_row(self, rule_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cp_rules WHERE rule_no=?", (rule_no,)).fetchone()
        return dict(row) if row else None

    def get_rule(self, rule_no: str) -> dict[str, Any] | None:
        row = self.get_rule_row(rule_no)
        return present_rule(row) if row else None

    def set_rule_enabled(self, rule_no: str, enabled: bool) -> dict[str, Any]:
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE cp_rules SET enabled=?, updated_at=? WHERE rule_no=?",
                (1 if enabled else 0, now_text(), rule_no),
            )
            if cur.rowcount == 0:
                raise PricingError(f"核价规则不存在：{rule_no}", 404, "RULE_NOT_FOUND")
            self._event(conn, "rule", rule_no, "启用规则" if enabled else "停用规则", "",
                        {"enabled": enabled})
        rule = self.get_rule(rule_no)
        assert rule is not None
        return rule

    def _find_rule(self, conn: sqlite3.Connection, contract_no: str, spec: str,
                   price_date: str) -> dict[str, Any] | None:
        rows = conn.execute(
            "SELECT * FROM cp_rules WHERE contract_no=? AND spec=? AND enabled=1 "
            "AND (effective_from IS NULL OR effective_from IS NULL OR effective_from<=?) "
            "AND (effective_to IS NULL OR effective_to='' OR effective_to>=?) "
            "ORDER BY version DESC, id DESC",
            (contract_no, spec, price_date, price_date),
        ).fetchall()
        if rows:
            return dict(rows[0])
        # 规格大小写/空白宽松匹配一次
        rows = conn.execute(
            "SELECT * FROM cp_rules WHERE contract_no=? AND enabled=1 "
            "AND LOWER(TRIM(spec))=LOWER(TRIM(?)) "
            "AND (effective_from IS NULL OR effective_from<=?) "
            "AND (effective_to IS NULL OR effective_to='' OR effective_to>=?) "
            "ORDER BY version DESC, id DESC",
            (contract_no, spec, price_date, price_date),
        ).fetchall()
        return dict(rows[0]) if rows else None

    # -- 余量 -------------------------------------------------------------

    def quota_consumed(self, conn: sqlite3.Connection, contract_no: str, spec: str,
                       rule_no: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN event=? THEN allocated_qty ELSE -allocated_qty END),0) AS used "
            "FROM cp_allocations WHERE contract_no=? AND spec=? AND rule_no=?",
            (COMMIT_EVENT, contract_no, spec, rule_no),
        ).fetchone()
        return as_int(row["used"])

    def quota_status(self, contract_no: str, spec: str, price_date: str | None = None,
                     rule_no: str | None = None) -> dict[str, Any]:
        date = parse_date(price_date, default=today_text())
        with self.tx() as conn:
            rule = None
            if rule_no:
                row = conn.execute("SELECT * FROM cp_rules WHERE rule_no=?", (rule_no,)).fetchone()
                rule = dict(row) if row else None
            if rule is None:
                rule = self._find_rule(conn, contract_no, spec, date)
            if rule is None:
                return {"contract_no": contract_no, "spec": spec, "price_date": date,
                        "rule_no": None, "cap": 0, "consumed": 0, "remaining": 0,
                        "covered": False, "open_trials": self._open_trials(conn, contract_no, spec)}
            consumed = self.quota_consumed(conn, contract_no, spec, rule["rule_no"])
            cap = as_int(rule["warranty_cap"])
            return {
                "contract_no": contract_no, "spec": spec, "price_date": date,
                "rule_no": rule["rule_no"], "rule_name": rule["name"],
                "coverage_type": rule["coverage_type"], "cap": cap,
                "consumed": consumed, "remaining": max(0, cap - consumed),
                "package_size": as_int(rule["package_size"], 1, minimum=1),
                "unit_price": money(rule["unit_price"]),
                "package_amount": money(rule["package_amount"]),
                "open_trials": self._open_trials(conn, contract_no, spec),
            }

    def _open_trials(self, conn: sqlite3.Connection, contract_no: str, spec: str) -> list[dict[str, Any]]:
        """同一池子里尚未承诺、但核价显示要占用保内包件的试算单（竞争方）。"""
        out = []
        rows = conn.execute(
            "SELECT settlement_no, claim_no, status, lines_json, created_at FROM cp_settlements "
            "WHERE contract_no=? AND status IN (?,?) ORDER BY id",
            (contract_no, ST_TRIAL, ST_DIFF),
        ).fetchall()
        for row in rows:
            lines = json.loads(row["lines_json"] or "[]")
            for line in lines:
                if line.get("spec") == spec and as_int(line.get("covered_qty")) > 0:
                    out.append({"settlement_no": row["settlement_no"],
                                "claim_no": row["claim_no"], "status": row["status"],
                                "covered_qty": line.get("covered_qty"),
                                "created_at": row["created_at"]})
        return out

    def conflicting_holder(self, conn: sqlite3.Connection, contract_no: str, spec: str,
                            rule_no: str) -> dict[str, Any] | None:
        """找到实际占用该包件余量的承诺结算（回查哪次承诺覆盖了领件）。"""
        row = conn.execute(
            "SELECT a.settlement_no, a.claim_no, a.actor, a.created_at, "
            "SUM(a.allocated_qty) AS qty FROM cp_allocations a "
            "WHERE a.contract_no=? AND a.spec=? AND a.rule_no=? AND a.event=? "
            "GROUP BY a.settlement_no ORDER BY a.id DESC",
            (contract_no, spec, rule_no, COMMIT_EVENT),
        ).fetchone()
        if not row:
            return None
        st = conn.execute("SELECT status, commitment_json FROM cp_settlements WHERE settlement_no=?",
                          (row["settlement_no"],)).fetchone()
        return {"settlement_no": row["settlement_no"], "claim_no": row["claim_no"],
                "committed_by": row["actor"], "committed_at": row["created_at"],
                "allocated_qty": as_int(row["qty"]),
                "settlement_status": st["status"] if st else None,
                "commitment": json.loads(st["commitment_json"] or "{}") if st else {}}

    # -- 领件申请接收 ------------------------------------------------------

    def receive_claim(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = alias(payload, CLAIM_ALIASES)
        contract_no = str(data.get("contract_no") or "").strip()
        items = extract_items(payload)
        if not contract_no:
            raise PricingError("领件申请缺少合同编号", 422, "MISSING_FIELD", {"missing": ["合同编号"]})
        if not items:
            raise PricingError("领件申请缺少配件规格明细", 422, "MISSING_FIELD", {"missing": ["配件规格"]})
        price_date = parse_date(data.get("price_date"), default=today_text())
        ts = now_text()
        with self.tx() as conn:
            claim_no = str(data.get("claim_no") or "").strip()
            if claim_no:
                if conn.execute("SELECT 1 FROM cp_claims WHERE claim_no=?", (claim_no,)).fetchone():
                    raise PricingError(f"申请编号已接收：{claim_no}", 409, "CLAIM_EXISTS")
            else:
                nid = conn.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM cp_claims").fetchone()["n"]
                claim_no = f"LQ-{compact_date(price_date)}-{nid:04d}"
            cur = conn.execute(
                "INSERT INTO cp_claims(claim_no,contract_no,plan_id,plan_no,applicant,picker,handler,"
                "price_date,choice,items_json,status,remark,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim_no, contract_no,
                 as_int(data.get("plan_id"), default=0) or None,
                 str(data.get("plan_no") or "").strip(),
                 str(data.get("applicant") or "").strip(),
                 str(data.get("picker") or "").strip(),
                 str(data.get("handler") or "").strip(),
                 price_date, str(data.get("choice") or "auto"),
                 json.dumps(items, ensure_ascii=False), CLAIM_RECEIVED,
                 str(data.get("remark") or ""), ts, ts),
            )
            if not data.get("claim_no"):
                claim_no = f"LQ-{compact_date(price_date)}-{cur.lastrowid:04d}"
                conn.execute("UPDATE cp_claims SET claim_no=? WHERE id=?", (claim_no, cur.lastrowid))
            self._event(conn, "claim", claim_no, "接收领件申请",
                        str(data.get("applicant") or data.get("picker") or ""),
                        {"contract_no": contract_no, "items": [
                            {"spec": i["spec"], "quantity": i["quantity"]} for i in items]})
        return self.get_claim(claim_no)  # type: ignore[return-value]

    def list_claims(self, contract_no: str | None = None, status: str | None = None,
                   keyword: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cp_claims WHERE 1=1"
        args: list[Any] = []
        if contract_no:
            sql += " AND contract_no=?"; args.append(contract_no.strip())
        if status:
            sql += " AND status=?"; args.append(status)
        if keyword:
            sql += " AND (claim_no LIKE ? OR picker LIKE ? OR applicant LIKE ?)"
            like = f"%{keyword.strip()}%"; args.extend([like, like, like])
        sql += " ORDER BY id DESC"
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        return [present_claim(r) for r in rows]

    def get_claim_row(self, claim_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cp_claims WHERE claim_no=?", (claim_no,)).fetchone()
        return dict(row) if row else None

    def get_claim(self, claim_no: str) -> dict[str, Any] | None:
        row = self.get_claim_row(claim_no)
        return present_claim(row) if row else None

    # -- 核价计算 ---------------------------------------------------------

    def _quote_line(self, conn: sqlite3.Connection, contract_no: str, price_date: str,
                   item: dict[str, Any]) -> dict[str, Any]:
        spec = item["spec"]
        qty = item["quantity"]
        rule = self._find_rule(conn, contract_no, spec, price_date)
        override_price = item.get("unit_price")
        if rule is None:
            if override_price is None or str(override_price).strip() == "":
                raise PricingError(
                    f"规格「{spec}」在 {price_date} 没有适用的核价规则，且未提供自付单价，"
                    "无法核定应付额", 422, "RULE_NOT_FOUND",
                    {"contract_no": contract_no, "spec": spec, "price_date": price_date})
            price = money(override_price)
            return {
                "part_name": item.get("part_name") or "", "spec": spec, "quantity": qty,
                "rule_no": "", "coverage_type": COVERAGE_SELF,
                "coverage": "无适用覆盖规则，未覆盖规格按申报单价自付",
                "package_size": 1, "package_qty": 0, "request_package_qty": qty,
                "cap": 0, "consumed": 0, "remaining": 0,
                "covered_qty": 0, "uncovered_qty": qty,
                "unit_price": price, "package_amount": 0.0, "covered_amount": 0.0,
                "payable_amount": money(Decimal(str(price)) * qty),
                "serial_no": item.get("serial_no"),
            }

        package_size = as_int(item.get("package_size") or rule["package_size"], 1, minimum=1)
        cap = as_int(rule["warranty_cap"])
        consumed = self.quota_consumed(conn, contract_no, spec, rule["rule_no"])
        remaining = max(0, cap - consumed)
        price = money(override_price) if override_price not in (None, "") else money(rule["unit_price"])
        pkg_amount = money(rule["package_amount"]) or price
        coverage_type = rule["coverage_type"]
        choice = item.get("choice") or "auto"

        if coverage_type == COVERAGE_SELF or choice == "self_pay":
            covered_qty = 0
        elif choice == "warranty":
            covered_qty = min(qty, remaining)
        else:  # auto：优先使用保内余量
            covered_qty = min(qty, remaining)

        uncovered_qty = qty - covered_qty
        package_qty = (covered_qty + package_size - 1) // package_size if covered_qty else 0
        request_package_qty = (qty + package_size - 1) // package_size
        covered_amount = money(Decimal(str(pkg_amount)) * package_qty) if package_qty else \
            money(Decimal(str(price)) * covered_qty)
        payable = money(Decimal(str(price)) * uncovered_qty)
        return {
            "part_name": item.get("part_name") or rule["part_name"],
            "spec": spec, "quantity": qty,
            "rule_no": rule["rule_no"],
            "coverage_type": coverage_type,
            "coverage": rule["coverage_desc"] or ("合同包件保内覆盖" if coverage_type == COVERAGE_PACKAGE else "不覆盖自付"),
            "package_size": package_size,
            "package_qty": package_qty,
            "request_package_qty": request_package_qty,
            "cap": cap, "consumed": consumed, "remaining": remaining,
            "covered_qty": covered_qty, "uncovered_qty": uncovered_qty,
            "unit_price": price, "package_amount": pkg_amount,
            "covered_amount": covered_amount,
            "payable_amount": payable,
            "serial_no": item.get("serial_no"),
        }

    @staticmethod
    def _totals(lines: list[dict[str, Any]]) -> dict[str, Any]:
        def s(key: str) -> float:
            return money(sum(Decimal(str(line.get(key, 0) or 0)) for line in lines))
        return {
            "quantity": as_int(sum(line["quantity"] for line in lines)),
            "package_qty": as_int(sum(line["package_qty"] for line in lines)),
            "request_package_qty": as_int(sum(line["request_package_qty"] for line in lines)),
            "covered_qty": as_int(sum(line["covered_qty"] for line in lines)),
            "uncovered_qty": as_int(sum(line["uncovered_qty"] for line in lines)),
            "covered_amount": s("covered_amount"),
            "package_amount": s("covered_amount"),
            "payable_amount": s("payable_amount"),
        }

    @staticmethod
    def _diff(old_lines: list[dict[str, Any]], new_lines: list[dict[str, Any]],
              old_totals: dict[str, Any], new_totals: dict[str, Any]) -> dict[str, Any]:
        old_by_spec = {f"{l['spec']}#{l.get('serial_no') or ''}": l for l in old_lines}
        line_diffs = []
        for nl in new_lines:
            key = f"{nl['spec']}#{nl.get('serial_no') or ''}"
            ol = old_by_spec.get(key, {})
            if (as_int(ol.get("covered_qty")) != nl["covered_qty"]
                    or money(ol.get("payable_amount", 0)) != nl["payable_amount"]
                    or as_int(ol.get("package_qty")) != nl["package_qty"]):
                line_diffs.append({
                    "spec": nl["spec"], "part_name": nl.get("part_name", ""),
                    "old_package_qty": as_int(ol.get("package_qty")),
                    "new_package_qty": nl["package_qty"],
                    "old_covered_qty": as_int(ol.get("covered_qty")),
                    "new_covered_qty": nl["covered_qty"],
                    "old_payable_amount": money(ol.get("payable_amount", 0)),
                    "new_payable_amount": nl["payable_amount"],
                    "payable_delta": money(Decimal(str(nl["payable_amount"])) - Decimal(str(ol.get("payable_amount", 0)))),
                })
        old_pay = Decimal(str(old_totals.get("payable_amount", 0)))
        new_pay = Decimal(str(new_totals.get("payable_amount", 0)))
        return {
            "changed": bool(line_diffs) or old_pay != new_pay,
            "old_payable_amount": money(old_pay),
            "new_payable_amount": money(new_pay),
            "payable_delta": money(new_pay - old_pay),
            "old_package_qty": old_totals.get("package_qty", 0),
            "new_package_qty": new_totals.get("package_qty", 0),
            "lines": line_diffs,
            "generated_at": now_text(),
        }

    def price(self, payload: dict[str, Any]) -> dict[str, Any]:
        """核价主接口：生成结算单；commit=True 时在同一事务内完成正式承诺。"""
        data = alias(payload, SETTLE_ALIASES)
        commit = truthy(payload.get("commit", payload.get("承诺", False)))
        actor = str(data.get("committed_by") or data.get("operator") or
                    pick(payload, ["operator", "经办人", "办理人"]) or "").strip()
        role = str(data.get("operator_role") or pick(payload, ["role", "角色"]) or
                  ("合同承办" if commit else "合同员")).strip()
        source = str(data.get("source") or pick(payload, ["source", "来源"]) or
                    ("库房当场核价" if role in ("库房", "仓库", "库管员", "仓管员", "库房经办") else "合同核价")).strip()

        claim = None
        claim_no = str(data.get("claim_no") or "").strip()
        if claim_no:
            claim = self.get_claim_row(claim_no)
            if claim is None:
                raise PricingError(f"领件申请不存在：{claim_no}", 404, "CLAIM_NOT_FOUND")
            claim = dict(claim)

        contract_no = str(data.get("contract_no") or (claim["contract_no"] if claim else "") or "").strip()
        if not contract_no:
            raise PricingError("核价缺少合同编号", 422, "MISSING_FIELD", {"missing": ["合同编号"]})

        items = extract_items(payload)
        if not items and claim:
            items = json.loads(claim["items_json"] or "[]")
        if not items:
            raise PricingError("核价缺少逐规格配件明细", 422, "MISSING_FIELD", {"missing": ["配件明细"]})
        # 申请上的选择（保内/自付）可被本次核价覆盖
        choice = str(data.get("choice") or (claim["choice"] if claim else "auto") or "auto")
        for item in items:
            item["choice"] = choice

        price_date = parse_date(data.get("price_date") or (claim["price_date"] if claim else None),
                                default=today_text())
        plan_id = as_int(data.get("plan_id") or (claim["plan_id"] if claim else 0), default=0) or None
        plan_no = str(data.get("plan_no") or (claim["plan_no"] if claim else "") or "").strip()
        operator = str(data.get("operator") or actor or
                       (claim["handler"] if claim else "") or "").strip()

        ts = now_text()
        with self.tx() as conn:
            lines = [self._quote_line(conn, contract_no, price_date, item) for item in items]
            totals = self._totals(lines)

            settle_no = str(data.get("settlement_no") or "").strip()
            if settle_no and conn.execute(
                    "SELECT 1 FROM cp_settlements WHERE settlement_no=?", (settle_no,)).fetchone():
                raise PricingError(f"结算编号已存在：{settle_no}", 409, "SETTLEMENT_EXISTS")
            if not settle_no:
                nid = conn.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM cp_settlements").fetchone()["n"]
                settle_no = f"JS-{compact_date(price_date)}-{nid:04d}"

            # 一律先落「试算」，承诺由 _commit_locked 完成分配并推进状态，
            # 避免插入即为已承诺导致承诺分配被幂等短路。
            status = ST_TRIAL
            cur = conn.execute(
                "INSERT INTO cp_settlements(settlement_no,claim_no,contract_no,plan_id,plan_no,"
                "price_date,status,source,operator,operator_role,lines_json,quote_json,totals_json,"
                "difference_json,diff_approved,diff_approved_by,diff_approved_at,commitment_json,"
                "confirmed_by,confirmed_at,outbound_no,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'','', '{}', '', '', '',?,?)",
                (settle_no, claim_no, contract_no, plan_id, plan_no, price_date, status,
                 source, operator, role, json.dumps(lines, ensure_ascii=False),
                 json.dumps(lines, ensure_ascii=False), json.dumps(totals, ensure_ascii=False),
                 json.dumps({"changed": False}, ensure_ascii=False), ts, ts),
            )
            if not data.get("settlement_no"):
                settle_no = f"JS-{compact_date(price_date)}-{cur.lastrowid:04d}"
                conn.execute("UPDATE cp_settlements SET settlement_no=? WHERE id=?",
                             (settle_no, cur.lastrowid))

            if claim:
                conn.execute("UPDATE cp_claims SET status=?, updated_at=? WHERE claim_no=?",
                             (CLAIM_PRICED, ts, claim_no))
            self._event(conn, "settlement", settle_no, "核价", operator or role,
                        {"source": source, "lines": [{"spec": l["spec"], "package_qty": l["package_qty"],
                                                      "payable_amount": l["payable_amount"]} for l in lines],
                         "commit": commit})

            if commit:
                self._commit_locked(conn, settle_no, actor or operator or "合同承办",
                                    str(data.get("note") or pick(payload, ["note", "remark", "备注"]) or ""),
                                    lines, totals)
                if claim:
                    conn.execute("UPDATE cp_claims SET status=? WHERE claim_no=?",
                                 (CLAIM_COMMITTED, claim_no))
            row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                               (settle_no,)).fetchone()
        return present_settlement(dict(row))

    # -- 承诺 -------------------------------------------------------------

    def _commit_locked(self, conn: sqlite3.Connection, settle_no: str, actor: str, note: str,
                       lines: list[dict[str, Any]] | None = None,
                       totals: dict[str, Any] | None = None) -> dict[str, Any]:
        """在已持有事务的连接上执行承诺分配。"""
        row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?", (settle_no,)).fetchone()
        if row is None:
            raise PricingError(f"结算单不存在：{settle_no}", 404, "SETTLEMENT_NOT_FOUND")
        s = dict(row)
        if s["status"] in (ST_COMMITTED, ST_CONFIRMED, ST_OUTBOUND):
            return s  # 幂等
        if s["status"] == ST_DIFF and not as_int(s["diff_approved"]):
            diff = json.loads(s["difference_json"] or "{}")
            raise DifferencePending(present_settlement(s), diff)

        if lines is None:
            lines = json.loads(s["lines_json"] or "[]")
            totals = json.loads(s["totals_json"] or "{}")
            # 承诺前按当前余量重新核价，捕获试算后的余量变化
            fresh = [self._quote_line(conn, s["contract_no"], s["price_date"],
                                      {**line, "unit_price": line.get("unit_price")})
                     for line in lines]
            fresh_totals = self._totals(fresh)
            diff = self._diff(lines, fresh, totals or {}, fresh_totals)
            if diff["changed"]:
                conn.execute(
                    "UPDATE cp_settlements SET quote_json=?, difference_json=?, status=?, updated_at=? "
                    "WHERE settlement_no=?",
                    (json.dumps(fresh, ensure_ascii=False), json.dumps(diff, ensure_ascii=False),
                     ST_DIFF, now_text(), settle_no),
                )
                self._event(conn, "settlement", settle_no, "余量核对发现差额", actor, diff)
                raise DifferencePending(present_settlement(
                    dict(conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                     (settle_no,)).fetchone())), diff)
            lines, totals = fresh, fresh_totals

        packages = []
        for line in lines:
            covered = as_int(line.get("covered_qty"))
            if covered <= 0:
                continue
            amount = money(line.get("covered_amount") or
                           Decimal(str(line.get("package_amount", 0))) * as_int(line.get("package_qty")))
            conn.execute(
                "INSERT INTO cp_allocations(settlement_no,claim_no,contract_no,rule_no,spec,event,"
                "allocated_qty,package_qty,amount,actor,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (settle_no, s["claim_no"], s["contract_no"], line.get("rule_no", ""),
                 line["spec"], COMMIT_EVENT, covered, as_int(line.get("package_qty")),
                 money_str(amount), actor, now_text()),
            )
            packages.append({"part_name": line.get("part_name", ""), "spec": line["spec"],
                            "package_qty": as_int(line.get("package_qty")),
                            "covered_qty": covered, "amount": amount,
                            "rule_no": line.get("rule_no", "")})

        commitment = {"committed_by": actor, "committed_at": now_text(), "note": note,
                      "packages": packages,
                      "total_package_qty": as_int(totals and totals.get("package_qty") or
                                                  sum(p["package_qty"] for p in packages)),
                      "total_package_amount": money(sum(Decimal(str(p["amount"])) for p in packages))}
        conn.execute(
            "UPDATE cp_settlements SET status=?, lines_json=?, totals_json=?, commitment_json=?, "
            "difference_json='{}', diff_approved=0, updated_at=? WHERE settlement_no=?",
            (ST_COMMITTED, json.dumps(lines, ensure_ascii=False),
             json.dumps(totals or self._totals(lines), ensure_ascii=False),
             json.dumps(commitment, ensure_ascii=False), now_text(), settle_no),
        )
        self._event(conn, "settlement", settle_no, "正式承诺", actor,
                    {"packages": packages, "total_package_amount": commitment["total_package_amount"]})
        return dict(conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                 (settle_no,)).fetchone())

    def commit_settlement(self, settlement_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = alias(payload or {}, SETTLE_ALIASES)
        actor = str(data.get("committed_by") or data.get("operator") or
                    pick(payload or {}, ["committed_by", "承诺人", "合同承办", "经办人"]) or "合同承办").strip()
        note = str(data.get("note") or pick(payload or {}, ["note", "remark", "备注", "承诺备注"]) or "")
        with self.tx() as conn:
            updated = self._commit_locked(conn, settlement_no, actor, note)
            if updated["claim_no"]:
                conn.execute("UPDATE cp_claims SET status=? WHERE claim_no=?",
                             (CLAIM_COMMITTED, updated["claim_no"]))
        return present_settlement(updated)

    # -- 余量复核与差额认可 ------------------------------------------------

    def recheck(self, settlement_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                               (settlement_no,)).fetchone()
            if row is None:
                raise PricingError(f"结算单不存在：{settlement_no}", 404, "SETTLEMENT_NOT_FOUND")
            s = dict(row)
            if s["status"] not in (ST_TRIAL, ST_DIFF):
                raise PricingError("仅试算/差额待认可的结算单可以核对余量；已承诺、已确认或已出库单不可重算",
                                   409, "SETTLEMENT_LOCKED")
            old_lines = json.loads(s["lines_json"] or "[]")
            old_totals = json.loads(s["totals_json"] or "{}")
            fresh = [self._quote_line(conn, s["contract_no"], s["price_date"],
                                      {**line, "unit_price": line.get("unit_price")})
                     for line in old_lines]
            fresh_totals = self._totals(fresh)
            diff = self._diff(old_lines, fresh, old_totals, fresh_totals)
            status = ST_DIFF if diff["changed"] else s["status"]
            conn.execute(
                "UPDATE cp_settlements SET quote_json=?, difference_json=?, status=?, updated_at=? "
                "WHERE settlement_no=?",
                (json.dumps(fresh, ensure_ascii=False), json.dumps(diff, ensure_ascii=False),
                 status, now_text(), settlement_no),
            )
            self._event(conn, "settlement", settlement_no, "核对余量",
                        str((payload or {}).get("operator") or "经办人"), diff)
            updated = dict(conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                        (settlement_no,)).fetchone())
        result = present_settlement(updated)
        result["recheck"] = diff
        return result

    def approve_difference(self, settlement_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = alias(payload or {}, SETTLE_ALIASES)
        approver = str(data.get("approved_by") or data.get("operator") or
                       pick(payload or {}, ["approved_by", "认可人", "经办人", "合同承办"]) or "经办人").strip()
        then_commit = truthy((payload or {}).get("commit", (payload or {}).get("then_commit", False)))
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                               (settlement_no,)).fetchone()
            if row is None:
                raise PricingError(f"结算单不存在：{settlement_no}", 404, "SETTLEMENT_NOT_FOUND")
            s = dict(row)
            quote = json.loads(s["quote_json"] or "[]")
            diff = json.loads(s["difference_json"] or "{}")
            if not quote or not diff.get("changed"):
                raise PricingError("没有待认可的新差额，请先执行余量核对", 409, "NO_DIFFERENCE")
            totals = self._totals(quote)
            ts = now_text()
            conn.execute(
                "UPDATE cp_settlements SET lines_json=?, totals_json=?, status=?, diff_approved=1, "
                "diff_approved_by=?, diff_approved_at=?, difference_json=?, updated_at=? "
                "WHERE settlement_no=?",
                (json.dumps(quote, ensure_ascii=False), json.dumps(totals, ensure_ascii=False),
                 ST_TRIAL, approver, ts,
                 json.dumps({**diff, "approved_by": approver, "approved_at": ts}, ensure_ascii=False),
                 ts, settlement_no),
            )
            self._event(conn, "settlement", settlement_no, "经办人认可新差额", approver, diff)
            updated = dict(conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                         (settlement_no,)).fetchone())
            if then_commit:
                updated = self._commit_locked(
                    conn, settlement_no,
                    str(data.get("committed_by") or approver),
                    str(data.get("note") or "认可差额后正式承诺"), quote, totals)
        return present_settlement(updated)

    # -- 班组确认 ----------------------------------------------------------

    def confirm_settlement(self, settlement_no: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = alias(payload or {}, SETTLE_ALIASES)
        confirmer = str(data.get("confirmed_by") or data.get("operator") or
                        pick(payload or {}, ["confirmed_by", "确认人", "班组", "班组长"]) or "维保班组").strip()
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                               (settlement_no,)).fetchone()
            if row is None:
                raise PricingError(f"结算单不存在：{settlement_no}", 404, "SETTLEMENT_NOT_FOUND")
            s = dict(row)
            if s["status"] in (ST_CONFIRMED, ST_OUTBOUND):
                return present_settlement(s)  # 幂等
            if s["status"] == ST_DIFF:
                raise PricingError("存在待认可的新差额，请经办人认可后再确认", 409, "DIFFERENCE_PENDING")
            lines = json.loads(s["lines_json"] or "[]")
            has_package = any(as_int(l.get("covered_qty")) > 0 for l in lines)
            if s["status"] == ST_TRIAL and has_package:
                holder = self.conflicting_holder(
                    conn, s["contract_no"],
                    next((l["spec"] for l in lines if as_int(l.get("covered_qty")) > 0), ""),
                    next((l.get("rule_no", "") for l in lines if as_int(l.get("covered_qty")) > 0), ""))
                raise PricingError(
                    "含保内包件的试算单须先由合同承办正式承诺，班组才能确认结算",
                    409, "NOT_COMMITTED",
                    {"holder": holder, "hint": "请先调用承诺接口；纯自付规格可直接确认"})
            ts = now_text()
            conn.execute("UPDATE cp_settlements SET status=?, confirmed_by=?, confirmed_at=?, updated_at=? "
                         "WHERE settlement_no=?", (ST_CONFIRMED, confirmer, ts, ts, settlement_no))
            if s["claim_no"]:
                conn.execute("UPDATE cp_claims SET status=? WHERE claim_no=?",
                             (CLAIM_CONFIRMED, s["claim_no"]))
            self._event(conn, "settlement", settlement_no, "班组确认结算", confirmer,
                        {"payable_amount": json.loads(s["totals_json"] or "{}").get("payable_amount")})
            updated = dict(conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                        (settlement_no,)).fetchone())
        return present_settlement(updated)

    # -- 出库 -------------------------------------------------------------

    def _existing_serial_outbound(self, conn: sqlite3.Connection, serial: str,
                                  exclude_no: str = "") -> dict[str, Any] | None:
        rows = conn.execute("SELECT * FROM cp_outbounds ORDER BY id").fetchall()
        for row in rows:
            if exclude_no and row["outbound_no"] == exclude_no:
                continue
            for item in json.loads(row["items_json"] or "[]"):
                if item.get("serial_no") and item["serial_no"] == serial:
                    return dict(row)
        return None

    def create_outbound(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = alias(payload, SETTLE_ALIASES)
        settle_no = str(data.get("settlement_no") or pick(payload, ["settlement_no", "结算编号", "原结算编号", "原号"]) or "").strip()
        if not settle_no:
            raise PricingError("出库必须按原结算编号提交（settlement_no/结算编号）", 422, "MISSING_FIELD",
                               {"missing": ["原结算编号"]})
        operator = str(data.get("warehouse_operator") or data.get("operator") or
                       pick(payload, ["operator", "库管员", "仓管员", "经办人"]) or "库管员").strip()
        picker = str(data.get("picker") or "").strip()
        request_key = str(pick(payload, ["request_key", "idempotency_key", "requestId", "幂等键"]) or "").strip()
        client_outbound_no = str(pick(payload, ["outbound_no", "出库单号", "出库编号"]) or "").strip()
        explicit_resend = truthy(pick(payload, ["resend", "is_resend", "重送"]))
        original_outbound_no = str(pick(payload, ["original_outbound_no", "original_outbound",
                                                  "原出库单号", "原出库编号"]) or "").strip()

        with self.tx() as conn:
            srow = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?", (settle_no,)).fetchone()
            if srow is None:
                raise PricingError(f"原结算单不存在：{settle_no}", 404, "SETTLEMENT_NOT_FOUND")
            s = dict(srow)
            if s["status"] in (ST_TRIAL, ST_DIFF):
                raise PricingError("结算尚未经班组确认，仓库不能出库", 409, "SETTLEMENT_NOT_CONFIRMED",
                                   {"status": s["status"]})
            if s["status"] == ST_COMMITTED:
                raise PricingError("结算已承诺但尚未经班组确认，请班组先确认结算后仓库再出库",
                                   409, "SETTLEMENT_NOT_CONFIRMED", {"status": s["status"]})

            # 客户端幂等键 / 出库单号重放
            if request_key:
                existed = conn.execute("SELECT * FROM cp_outbounds WHERE request_key=?",
                                       (request_key,)).fetchone()
                if existed:
                    return present_outbound(dict(existed), replayed=True)
            if client_outbound_no:
                existed = conn.execute("SELECT * FROM cp_outbounds WHERE outbound_no=?",
                                       (client_outbound_no,)).fetchone()
                if existed:
                    return present_outbound(dict(existed), replayed=True)

            settle_lines = json.loads(s["lines_json"] or "[]")
            req_items = extract_items(payload)
            if not req_items:
                req_items = [{"part_name": l.get("part_name", ""), "spec": l["spec"],
                              "quantity": as_int(l.get("quantity"), 1),
                              "serial_no": l.get("serial_no")} for l in settle_lines]
            line_by_spec = {l["spec"]: l for l in settle_lines}

            out_items = []
            resend_count = 0
            duplicate_of = ""
            for req in req_items:
                sl = line_by_spec.get(req["spec"], {})
                qty = req["quantity"]
                serial = req.get("serial_no") or sl.get("serial_no")
                duplicate = None
                if serial:
                    duplicate = self._existing_serial_outbound(conn, serial)
                if duplicate is None and explicit_resend and original_outbound_no:
                    orow = conn.execute("SELECT * FROM cp_outbounds WHERE outbound_no=?",
                                        (original_outbound_no,)).fetchone()
                    if orow:
                        duplicate = dict(orow)
                is_resend = duplicate is not None or explicit_resend
                if is_resend and duplicate:
                    resend_count += 1
                    duplicate_of = duplicate["outbound_no"]
                out_items.append({
                    "part_name": req.get("part_name") or sl.get("part_name", ""),
                    "spec": req["spec"], "quantity": qty, "serial_no": serial,
                    "settlement_package_qty": as_int(sl.get("package_qty")),
                    "settlement_payable_amount": money(sl.get("payable_amount")),
                    "resend": bool(is_resend and duplicate is not None),
                    "duplicate_of": duplicate["outbound_no"] if duplicate else (original_outbound_no or ""),
                    "already_outbound": bool(duplicate),
                })

            ts = now_text()
            nid = conn.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM cp_outbounds").fetchone()["n"]
            outbound_no = client_outbound_no or f"CK-{compact_date(today_text())}-{nid:04d}"
            cur = conn.execute(
                "INSERT INTO cp_outbounds(outbound_no,settlement_no,claim_no,contract_no,plan_id,"
                "picker,operator,items_json,status,resend,duplicate_of,request_key,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (outbound_no, settle_no, s["claim_no"], s["contract_no"], s["plan_id"],
                 picker or s.get("operator", ""), operator, json.dumps(out_items, ensure_ascii=False),
                 "已出库", 1 if resend_count or explicit_resend else 0, duplicate_of,
                 request_key, ts),
            )
            if not client_outbound_no:
                outbound_no = f"CK-{compact_date(today_text())}-{cur.lastrowid:04d}"
                conn.execute("UPDATE cp_outbounds SET outbound_no=? WHERE id=?",
                             (outbound_no, cur.lastrowid))

            first_outbound = not s["outbound_no"]
            if first_outbound:
                conn.execute("UPDATE cp_settlements SET status=?, outbound_no=?, updated_at=? "
                             "WHERE settlement_no=?", (ST_OUTBOUND, outbound_no, ts, settle_no))
                if s["claim_no"]:
                    conn.execute("UPDATE cp_claims SET status=? WHERE claim_no=?",
                                 (CLAIM_OUTBOUND, s["claim_no"]))
            self._event(conn, "outbound", outbound_no,
                        "重送出库（同一支配件）" if resend_count else "提交出库",
                        operator, {"settlement_no": settle_no, "resend_items": resend_count,
                                   "duplicate_of": duplicate_of})
            orow = dict(conn.execute("SELECT * FROM cp_outbounds WHERE outbound_no=?",
                                     (outbound_no,)).fetchone())

        result = present_outbound(orow)
        result["settlement"] = self.get_settlement(settle_no)
        result["resend_item_count"] = resend_count
        result["package_occupancy_reused"] = bool(resend_count)
        return result

    def list_outbounds(self, settlement_no: str | None = None, keyword: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cp_outbounds WHERE 1=1"
        args: list[Any] = []
        if settlement_no:
            sql += " AND settlement_no=?"; args.append(settlement_no)
        if keyword:
            sql += " AND (outbound_no LIKE ? OR settlement_no LIKE ? OR picker LIKE ?)"
            like = f"%{keyword.strip()}%"; args.extend([like, like, like])
        sql += " ORDER BY id DESC"
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        return [present_outbound(r) for r in rows]

    def get_outbound(self, outbound_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cp_outbounds WHERE outbound_no=?", (outbound_no,)).fetchone()
        return present_outbound(dict(row)) if row else None

    # -- 回查 / 轨迹 ------------------------------------------------------

    def get_settlement_row(self, settlement_no: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                               (settlement_no,)).fetchone()
        return dict(row) if row else None

    def get_settlement(self, settlement_no: str) -> dict[str, Any] | None:
        row = self.get_settlement_row(settlement_no)
        return present_settlement(row) if row else None

    def list_settlements(self, contract_no: str | None = None, status: str | None = None,
                         claim_no: str | None = None, plan_id: int | None = None,
                         plan_no: str | None = None, keyword: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM cp_settlements WHERE 1=1"
        args: list[Any] = []
        if contract_no:
            sql += " AND contract_no=?"; args.append(contract_no.strip())
        if status:
            sql += " AND status=?"; args.append(status)
        if claim_no:
            sql += " AND claim_no=?"; args.append(claim_no.strip())
        if plan_id is not None:
            sql += " AND plan_id=?"; args.append(plan_id)
        if plan_no:
            sql += " AND plan_no=?"; args.append(plan_no.strip())
        if keyword:
            sql += " AND (settlement_no LIKE ? OR claim_no LIKE ?)"
            like = f"%{keyword.strip()}%"; args.extend([like, like])
        sql += " ORDER BY id DESC"
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        return [present_settlement(r) for r in rows]

    def trace(self, settlement_no: str) -> dict[str, Any]:
        s = self.get_settlement_row(settlement_no)
        if s is None:
            raise PricingError(f"结算单不存在：{settlement_no}", 404, "SETTLEMENT_NOT_FOUND")
        with self.connect() as conn:
            allocations = [dict(r) for r in conn.execute(
                "SELECT * FROM cp_allocations WHERE settlement_no=? ORDER BY id", (settlement_no,)).fetchall()]
            outbounds = [dict(r) for r in conn.execute(
                "SELECT * FROM cp_outbounds WHERE settlement_no=? ORDER BY id", (settlement_no,)).fetchall()]
            events = [dict(r) for r in conn.execute(
                "SELECT * FROM cp_events WHERE ref_no=? OR (ref_type='settlement' AND ref_no=?) "
                "ORDER BY id", (settlement_no, settlement_no)).fetchall()]
            claim = None
            if s["claim_no"]:
                crow = conn.execute("SELECT * FROM cp_claims WHERE claim_no=?", (s["claim_no"],)).fetchone()
                claim = dict(crow) if crow else None
        contract = next((r for r in store.rows("contract")
                         if str(r.get("合同编号")) == s["contract_no"]), None)
        coverage_trace = []
        for ob in outbounds:
            for item in json.loads(ob["items_json"] or "[]"):
                coverage_trace.append({
                    "outbound_no": ob["outbound_no"], "outbound_time": ob["created_at"],
                    "picker": ob["picker"], "operator": ob["operator"],
                    "spec": item.get("spec"), "part_name": item.get("part_name"),
                    "quantity": item.get("quantity"), "serial_no": item.get("serial_no"),
                    "resend": bool(item.get("resend")),
                    "duplicate_of": item.get("duplicate_of"),
                    "covered_by_settlement_no": settlement_no,
                    "committed_by": json.loads(s["commitment_json"] or "{}").get("committed_by", ""),
                    "commitment_packages": json.loads(s["commitment_json"] or "{}").get("packages", []),
                    "package_amount": json.loads(s["totals_json"] or "{}").get("package_amount", 0),
                    "payable_amount": item.get("settlement_payable_amount", 0),
                })
        return {
            "settlement": present_settlement(s),
            "claim": present_claim(claim) if claim else None,
            "contract": contract,
            "allocations": [present_allocation(a) for a in allocations],
            "outbounds": [present_outbound(o) for o in outbounds],
            "coverage_trace": coverage_trace,
            "timeline": [{"action": e["action"], "actor": e["actor"], "created_at": e["created_at"],
                           "detail": json.loads(e["detail_json"] or "{}")} for e in events],
            "message": "已回查该结算单的承诺包件、金额与实际出库领件的对应关系",
        }

    def trace_by_serial(self, serial_no: str) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM cp_outbounds ORDER BY id").fetchall()
            hits = []
            for row in rows:
                ob = dict(row)
                for item in json.loads(ob["items_json"] or "[]"):
                    if item.get("serial_no") == serial_no:
                        srow = conn.execute("SELECT * FROM cp_settlements WHERE settlement_no=?",
                                            (ob["settlement_no"],)).fetchone()
                        s = dict(srow) if srow else None
                        hits.append({
                            "serial_no": serial_no,
                            "outbound": present_outbound(ob),
                            "settlement": present_settlement(s) if s else None,
                            "commitment": json.loads(s["commitment_json"] or "{}") if s else {},
                            "covered_by": (json.loads(s["commitment_json"] or "{}").get("committed_by")
                                           if s else None),
                        })
        if not hits:
            raise PricingError(f"未找到序列号对应的出库领件：{serial_no}", 404, "SERIAL_NOT_FOUND")
        return {"serial_no": serial_no, "hits": hits,
                "message": "可据此回查是哪次承诺覆盖了该实际领件"}

    def contract_commitments(self, contract_no: str, settlement_no: str | None = None) -> dict[str, Any]:
        sql = ("SELECT * FROM cp_settlements WHERE contract_no=? AND commitment_json<>'{}'")
        args: list[Any] = [contract_no]
        if settlement_no:
            sql += " AND settlement_no=?"; args.append(settlement_no)
        sql += " ORDER BY id"
        with self.connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        items = []
        for s in rows:
            commit = json.loads(s["commitment_json"] or "{}")
            items.append({
                "settlement_no": s["settlement_no"], "结算编号": s["settlement_no"],
                "claim_no": s["claim_no"], "状态": s["status"],
                "price_date": s["price_date"],
                "committed_by": commit.get("committed_by", ""),
                "committed_at": commit.get("committed_at", ""),
                "packages": commit.get("packages", []),
                "package_qty": commit.get("total_package_qty",
                                          sum(p.get("package_qty", 0) for p in commit.get("packages", []))),
                "package_amount": commit.get("total_package_amount",
                                             money(sum(Decimal(str(p.get("amount", 0)))
                                                       for p in commit.get("packages", [])))),
                "payable_amount": json.loads(s["totals_json"] or "{}").get("payable_amount", 0),
            })
        return {"contract_no": contract_no, "settlement_no": settlement_no,
                "commitments": items, "total_commitment_amount": money(
                    sum(Decimal(str(i["package_amount"])) for i in items))}

    # -- 合同更正 ----------------------------------------------------------

    def create_correction(self, payload: dict[str, Any]) -> dict[str, Any]:
        original_no = str(pick(payload, ["original_settlement_no", "原结算编号", "原结算号", "原号"]) or "").strip()
        if not original_no:
            raise PricingError("合同更正必须凭原结算编号查询", 422, "MISSING_FIELD",
                               {"missing": ["原结算编号"]})
        s = self.get_settlement_row(original_no)
        if s is None:
            raise PricingError(f"原结算编号不存在：{original_no}", 404, "SETTLEMENT_NOT_FOUND")
        contract_no = str(pick(payload, ["contract_no", "合同编号"]) or s["contract_no"]).strip()
        corrected_by = str(pick(payload, ["corrected_by", "operator", "更正人", "合同承办"]) or "合同承办").strip()
        reason = str(pick(payload, ["reason", "remark", "更正原因", "说明"]) or "").strip()
        snapshot = self.contract_commitments(s["contract_no"], original_no)
        snapshot["original_settlement"] = present_settlement(s)
        ts = now_text()
        with self.tx() as conn:
            nid = conn.execute("SELECT COALESCE(MAX(id),0)+1 AS n FROM cp_corrections").fetchone()["n"]
            correction_no = f"HZ-{compact_date(today_text())}-{nid:04d}"
            conn.execute(
                "INSERT INTO cp_corrections(correction_no,contract_no,original_settlement_no,reason,"
                "corrected_by,snapshot_json,created_at) VALUES (?,?,?,?,?,?,?)",
                (correction_no, contract_no, original_no, reason, corrected_by,
                 json.dumps(snapshot, ensure_ascii=False), ts),
            )
            self._event(conn, "correction", correction_no, "合同更正回查", corrected_by,
                        {"original_settlement_no": original_no,
                         "package_amount": snapshot["total_commitment_amount"]})
        return {"correction_no": correction_no, "更正编号": correction_no,
                "contract_no": contract_no, "original_settlement_no": original_no,
                "reason": reason, "corrected_by": corrected_by, "created_at": ts,
                "snapshot": snapshot, "commitments": snapshot["commitments"]}

    # -- 维保计划提交核对 --------------------------------------------------

    def check_plan_settlements(self, plan_id: int | None = None,
                              plan_no: str | None = None) -> dict[str, Any]:
        """用本计划的已确认结算单核对包件或应付金额。"""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM cp_settlements WHERE status IN (?,?)",
                                (ST_CONFIRMED, ST_OUTBOUND)).fetchall()
        matched = []
        for row in rows:
            s = dict(row)
            ok_link = False
            if plan_id is not None and s["plan_id"] == int(plan_id):
                ok_link = True
            if plan_no and (s["plan_no"] == str(plan_no) or s["settlement_no"] == str(plan_no)):
                ok_link = True
            if plan_id is not None and s["plan_no"] == str(plan_id):
                ok_link = True
            if not ok_link:
                continue
            totals = json.loads(s["totals_json"] or "{}")
            lines = json.loads(s["lines_json"] or "[]")
            valid = (as_int(totals.get("package_qty")) > 0 or
                     money(totals.get("payable_amount")) > 0 or
                     any(as_int(l.get("package_qty")) > 0 or money(l.get("payable_amount")) > 0
                         for l in lines))
            matched.append(present_settlement(s) | {"valid_for_plan": valid})
        package_qty = sum(as_int(m["totals"].get("package_qty")) for m in matched if m.get("valid_for_plan"))
        payable = money(sum(Decimal(str(m["totals"].get("payable_amount", 0)))
                            for m in matched if m.get("valid_for_plan")))
        package_amount = money(sum(Decimal(str(m["totals"].get("package_amount", 0)))
                                   for m in matched if m.get("valid_for_plan")))
        valid_settlements = [m for m in matched if m.get("valid_for_plan")]
        return {
            "plan_id": plan_id, "plan_no": plan_no,
            "valid": len(valid_settlements) > 0,
            "settlement_count": len(valid_settlements),
            "settlement_nos": [m["settlement_no"] for m in valid_settlements],
            "settlements": valid_settlements,
            "package_qty": package_qty,
            "package_amount": package_amount,
            "payable_amount": payable,
            "message": (f"已用 {len(valid_settlements)} 张已确认结算单核对：包件 {package_qty} 个、"
                        f"包件金额 {package_amount} 元、应付金额 {payable} 元"
                        if valid_settlements else "本计划没有已确认的有效结算单，包件/应付金额无法核对"),
        }


# ---------------------------------------------------------------------------
# 展示层：同时输出英文 snake 键与中文业务键
# ---------------------------------------------------------------------------

def _bilingual(obj: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    out = dict(obj)
    for en, zh in mapping.items():
        if en in obj:
            out[zh] = obj[en]
    return out


RULE_ZH = {
    "rule_no": "规则编号", "name": "规则名称", "contract_no": "合同编号",
    "part_name": "配件名称", "spec": "规格型号", "effective_from": "适用起始日期",
    "effective_to": "适用截止日期", "coverage_type": "覆盖类型", "coverage_desc": "覆盖条件",
    "package_size": "每包件数量", "warranty_cap": "保内上限", "unit_price": "核价单价",
    "package_amount": "包件金额", "enabled": "是否启用", "version": "规则版本",
    "remark": "备注", "created_at": "创建时间", "updated_at": "更新时间", "id": "id",
}

CLAIM_ZH = {
    "claim_no": "申请编号", "contract_no": "合同编号", "plan_id": "计划id", "plan_no": "计划编号",
    "applicant": "申请班组", "picker": "领料员", "handler": "合同承办", "price_date": "适用日期",
    "choice": "保内选择", "items": "配件明细", "status": "状态", "remark": "备注",
    "created_at": "接收时间", "updated_at": "更新时间", "id": "id",
}

LINE_ZH = {
    "part_name": "配件名称", "spec": "规格型号", "quantity": "数量", "rule_no": "规则编号",
    "coverage_type": "覆盖类型", "coverage": "覆盖条件", "package_size": "每包件数量",
    "package_qty": "包件数量", "request_package_qty": "申请包件数量", "cap": "保内上限",
    "consumed": "保内已用", "remaining": "保内余量", "covered_qty": "保内覆盖数量",
    "uncovered_qty": "未覆盖数量", "unit_price": "核价单价", "package_amount": "包件金额",
    "covered_amount": "包件兑现金额", "payable_amount": "应付金额", "serial_no": "配件序列号",
}

TOTALS_ZH = {
    "quantity": "总数量", "package_qty": "核定包件数量", "request_package_qty": "申请包件数量",
    "covered_qty": "保内覆盖数量", "uncovered_qty": "未覆盖数量", "covered_amount": "包件兑现金额",
    "package_amount": "承诺包件金额", "payable_amount": "应付总额",
}

SETTLE_ZH = {
    "settlement_no": "结算编号", "claim_no": "申请编号", "contract_no": "合同编号",
    "plan_id": "计划id", "plan_no": "计划编号", "price_date": "适用日期", "status": "状态",
    "source": "核价来源", "operator": "经办人", "operator_role": "经办角色",
    "lines": "领件明细", "totals": "合计", "difference": "新差额",
    "diff_approved": "差额已认可", "diff_approved_by": "差额认可人", "diff_approved_at": "差额认可时间",
    "commitment": "承诺信息", "confirmed_by": "班组确认人", "confirmed_at": "班组确认时间",
    "outbound_no": "出库单号", "created_at": "核价时间", "updated_at": "更新时间", "id": "id",
}

OUTBOUND_ZH = {
    "outbound_no": "出库单号", "settlement_no": "原结算编号", "claim_no": "申请编号",
    "contract_no": "合同编号", "plan_id": "计划id", "picker": "领取人", "operator": "库管员",
    "items": "出库明细", "status": "状态", "resend": "重送", "duplicate_of": "原出库单号",
    "request_key": "幂等键", "created_at": "出库时间", "id": "id",
}

ALLOC_ZH = {
    "settlement_no": "结算编号", "claim_no": "申请编号", "contract_no": "合同编号",
    "rule_no": "规则编号", "spec": "规格型号", "event": "事件", "allocated_qty": "占用数量",
    "package_qty": "包件数量", "amount": "金额", "actor": "操作人", "created_at": "时间", "id": "id",
}


def present_rule(row: dict[str, Any]) -> dict[str, Any]:
    out = {**row, "enabled": bool(row.get("enabled", 1))}
    return _bilingual(out, RULE_ZH)


def present_line(line: dict[str, Any]) -> dict[str, Any]:
    return _bilingual(line, LINE_ZH)


def present_claim(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    items = json.loads(row.get("items_json") or "[]")
    out = {k: v for k, v in row.items() if k != "items_json"}
    out["items"] = [present_line(i) for i in items]
    return _bilingual(out, CLAIM_ZH)


def present_settlement(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    lines = [present_line(l) for l in json.loads(row.get("lines_json") or "[]")]
    quote = [present_line(l) for l in json.loads(row.get("quote_json") or "[]")]
    totals = json.loads(row.get("totals_json") or "{}")
    diff = json.loads(row.get("difference_json") or "{}")
    commitment = json.loads(row.get("commitment_json") or "{}")
    out = {
        "id": row["id"],
        "settlement_no": row["settlement_no"],
        "claim_no": row["claim_no"],
        "contract_no": row["contract_no"],
        "plan_id": row["plan_id"],
        "plan_no": row["plan_no"],
        "price_date": row["price_date"],
        "status": row["status"],
        "source": row["source"],
        "operator": row["operator"],
        "operator_role": row["operator_role"],
        "lines": lines,
        "quote": quote,
        "totals": _bilingual(totals, TOTALS_ZH),
        "difference": diff,
        "diff_approved": bool(row["diff_approved"]),
        "diff_approved_by": row["diff_approved_by"],
        "diff_approved_at": row["diff_approved_at"],
        "commitment": commitment,
        "confirmed_by": row["confirmed_by"],
        "confirmed_at": row["confirmed_at"],
        "outbound_no": row["outbound_no"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    # 承诺包件明细也做双语
    if commitment.get("packages"):
        commitment = {**commitment, "packages": [present_line({
            "part_name": p.get("part_name", ""), "spec": p.get("spec", ""),
            "package_qty": p.get("package_qty"), "covered_qty": p.get("covered_qty"),
            "payable_amount": 0, "package_amount": p.get("amount")}) for p in commitment["packages"]]}
        out["commitment"] = commitment
    return _bilingual(out, SETTLE_ZH)


def present_outbound(row: dict[str, Any], replayed: bool = False) -> dict[str, Any]:
    items = [present_line({**i, "quantity": i.get("quantity", 1)}) for i in
             json.loads(row.get("items_json") or "[]")]
    out = {
        "id": row["id"],
        "outbound_no": row["outbound_no"],
        "settlement_no": row["settlement_no"],
        "claim_no": row["claim_no"],
        "contract_no": row["contract_no"],
        "plan_id": row["plan_id"],
        "picker": row["picker"],
        "operator": row["operator"],
        "items": items,
        "status": row["status"],
        "resend": bool(row["resend"]),
        "duplicate_of": row["duplicate_of"],
        "request_key": row["request_key"],
        "created_at": row["created_at"],
        "replayed": replayed,
    }
    return _bilingual(out, OUTBOUND_ZH)


def present_allocation(row: dict[str, Any]) -> dict[str, Any]:
    return _bilingual(dict(row), ALLOC_ZH)


# 进程内默认引擎（router 使用；测试可用 configure_engine 注入临时库）
_engine: ContractPricingEngine | None = None


def get_engine() -> ContractPricingEngine:
    global _engine
    if _engine is None:
        _engine = ContractPricingEngine()
    return _engine


def configure_engine(engine: ContractPricingEngine | None) -> None:
    """测试钩子：注入或重置引擎。"""
    global _engine
    _engine = engine
