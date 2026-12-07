# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 维保合同核价与结算出库

在既有合同（范围、到期日）之上新增「核价规则 → 领件申请 → 核价结算 → 正式承诺 → 班组确认 → 仓库按原号出库 → 回查/合同更正」闭环，领域引擎在 `backend/app/services/contract_pricing.py`，路由在 `backend/app/contract_pricing.py`。同一套接口挂载在 `/api/contract-pricing`（另有 `/api/contract-settlement`、`/api/business/contract-pricing`、`/api/business/contract`、`/api/contract`、`/api/settlement` 前缀别名），请求与响应同时接受/输出中英文键名。

核心接口：

- `POST /api/contract-pricing/rules`：新增核价规则，按 `合同编号 + 规格型号 + 适用日期区间 + 覆盖条件 + 保内上限 + 每包件数量 + 单价/包件金额` 计算。
- `POST /api/contract-pricing/claims`：接收领件申请（可多规格明细、关联 `plan_id`、领料员）。
- `POST /api/contract-pricing/price`：核定逐规格包件数量与应付额。`commit=true` 且 `committed_by` 为合同承办时，核价同时给出正式承诺并占用保内余量；`role=库房`/`source=库房当场核价` 表示库房对未承诺申请当场核价（只出试算，不占包件）。
- `POST /api/contract-pricing/settlements/{no}/commit`：合同承办对试算单正式承诺；余量已被占用导致差额时返回 409 `DIFFERENCE_PENDING`。
- `POST /api/contract-pricing/settlements/{no}/recheck` 与 `/approve-difference`：核对余量、生成新差额，由经办人认可后再承诺/确认。
- `POST /api/contract-pricing/settlements/{no}/confirm`：班组确认结算（含保内包件但未承诺的试算单返回 409 `NOT_COMMITTED`；纯自付规格可直接确认）。
- `POST /api/contract-pricing/outbound`：仓库凭 `settlement_no`（原结算编号）提交出库；相同 `request_key`/出库单号幂等重放；按配件 `serial_no` 识别已出库同一支配件的重送，关联原出库单且不再占用合同包件。出库前结算必须已经班组确认（否则 409 `SETTLEMENT_NOT_CONFIRMED`）。
- `GET /api/contract-pricing/trace/{结算编号}`、`GET /api/contract-pricing/trace-by-serial/{序列号}`：回查哪次承诺覆盖了实际领件（包件、金额、承诺人、出库链路）。
- `POST /api/contract-pricing/contract-corrections`：合同更正时凭原结算编号返回此前承诺过的包件与金额快照；`GET /api/contract-pricing/contracts/{合同编号}/commitments` 可按合同查询。
- `GET /api/contract-pricing/quota`：查询合同规格保内上限/已用/余量与竞争试算。
- `POST /api/contract-pricing/plans/{plan_id}/submit`：维保经办提交维保计划时，用本计划的**已确认**结算单核对包件或应付金额；没有有效结算时返回 `ok=false` 并把计划保留为「待确认」。通用动作 `POST /api/plan/{id}/actions`（`{"action":"提交维保计划"}`）执行同一门控。

内置演示基线：合同 `CON-2023-001` 的滚轮规格 `GL-ROLLER-600` 规则 `PR-DEMO-ROLLER` 保内上限 2，已有一次承诺并出库（`JS-DEMO-ROLLER-01` / `CK-DEMO-ROLLER-01`，序列号 `ROLLER-SN-DEMO-01`），因此尚余 1 只保内包件。完整场景回归见 `backend/tests/test_contract_pricing.py`（`make test` 一并执行）。
