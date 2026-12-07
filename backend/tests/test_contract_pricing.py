"""合同核价 / 结算 / 出库场景契约测试。

完整复现需求中的关键场景：一只滚轮尚有保内余量，A、B 同规格同合同一起申请；
A 先核价并由合同承办正式承诺，B 的领料员已到库由库房当场核价；班组确认后
仓库按原号出库；同一支配件重送不重复占用包件；凭原结算编号回查承诺与金额；
试算差额需经办人认可；维保计划提交受已确认结算单门控。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ContractPricingScenarioTests(unittest.TestCase):
    client = None
    engine = None
    plan_id = None
    plan_pending_id = None
    # 跨测试方法共享的业务编号（unittest 每个方法新建实例，故挂在类上）
    rule_no = None
    sa = None
    sa_no = None
    sb = None
    sb_no = None
    oa = None
    oa_no = None
    ob = None
    ob_no = None

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="cp_test_")
        cls.db_path = str(Path(cls._tmp) / "contract_pricing.sqlite3")
        cls.wb_path = str(Path(cls._tmp) / "workbench.sqlite3")
        cls._env_patch = patch.dict(os.environ, {
            "CONTRACT_PRICING_DB": cls.db_path,
            "WORKBENCH_DB": cls.wb_path,
        })
        cls._env_patch.start()

        from fastapi.testclient import TestClient
        from app.main import app
        from app.services.contract_pricing import (
            ContractPricingEngine,
            configure_engine,
            get_engine,
        )

        cls.engine = ContractPricingEngine(cls.db_path)
        configure_engine(cls.engine)
        cls.addClassCleanup(configure_engine, None)
        cls.addClassCleanup(cls._env_patch.stop)

        cls.client = TestClient(app)
        cls.get_engine = get_engine

        # 本场景关联的维保计划（通过通用资源接口登记）
        resp = cls.client.post("/api/plan", json={"values": {
            "电梯编号": "TJ-CP-ROLLER-01", "维保类型": "半月保",
            "计划日期": "2026-12-20", "维保单位": "三菱电梯维保中心",
            "维保人员": "张伟"}})
        assert resp.json()["ok"], resp.text
        cls.plan_id = resp.json()["entry"]["id"]

        resp = cls.client.post("/api/plan", json={"values": {
            "电梯编号": "TJ-CP-PENDING-01", "维保类型": "季度保",
            "计划日期": "2026-12-25", "维保单位": "通达电梯维保有限公司"}})
        assert resp.json()["ok"], resp.text
        cls.plan_pending_id = resp.json()["entry"]["id"]

    # -- 工具 -------------------------------------------------------------

    def _post(self, path: str, body: dict, prefix: str = "/api/contract-pricing"):
        return self.client.post(prefix + path, json=body)

    def _get(self, path: str, params: dict | None = None,
             prefix: str = "/api/contract-pricing"):
        return self.client.get(prefix + path, params=params or {})

    # -- 01 规则与初始余量 ------------------------------------------------

    def test_01_demo_seed_and_create_rule(self):
        resp = self._get("/rules", {"contract_no": "CON-2023-001"})
        self.assertEqual(resp.status_code, 200)
        nos = [r["rule_no"] for r in resp.json()["items"]]
        self.assertIn("PR-DEMO-ROLLER", nos)

        resp = self._post("/rules", {
            "合同编号": "CP-CON-A", "配件名称": "滚轮", "规格型号": "CP-ROLLER-X1",
            "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
            "覆盖条件": "合同包件保内，每只滚轮年度上限1只",
            "保内上限": 1, "每包件数量": 1,
            "核价单价": 1200, "包件金额": 1200,
            "规则名称": "A/B 共用滚轮核价规则",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["ok"], data)
        type(self).rule_no = data["rule"]["rule_no"]
        self.assertEqual(data["rule"]["保内上限"], 1)

        resp = self._get("/quota", {"contract_no": "CP-CON-A",
                                    "spec": "CP-ROLLER-X1", "price_date": "2026-12-07"})
        q = resp.json()["quota"]
        self.assertEqual(q["cap"], 1)
        self.assertEqual(q["consumed"], 0)
        self.assertEqual(q["remaining"], 1)

    # -- 02 两笔申请都已接收、尚未承诺 ------------------------------------

    def test_02_receive_ab_applications(self):
        for tag, picker, serial in (("A", "领料员A", "CP-SN-A"), ("B", "领料员B", "CP-SN-B")):
            resp = self._post("/claims", {
                "申请编号": f"CP-CLAIM-{tag}",
                "合同编号": "CP-CON-A", "plan_id": self.plan_id,
                "申请班组": f"维保班组{tag}", "领料员": picker,
                "合同承办": "合同承办王敏", "适用日期": "2026-12-07",
                "配件明细": [{"配件名称": "滚轮", "规格型号": "CP-ROLLER-X1",
                              "数量": 1, "序列号": serial}],
            })
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertTrue(body["ok"], body)
            self.assertEqual(body["claim"]["状态"], "已接收")

    # -- 03 A 先核价，合同承办核价时正式承诺 ------------------------------

    def test_03_a_price_and_commit(self):
        resp = self._post("/price", {
            "claim_no": "CP-CLAIM-A",
            "commit": True, "committed_by": "合同承办王敏",
            "operator_role": "合同承办", "source": "合同核价",
            "note": "A 先申请，正式承诺最后一只保内滚轮",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        type(self).sa = body["settlement"]
        type(self).sa_no = self.sa["settlement_no"]
        self.assertEqual(self.sa["状态"], "已承诺")
        line = self.sa["lines"][0]
        self.assertEqual(line["规格型号"], "CP-ROLLER-X1")
        self.assertEqual(line["包件数量"], 1)
        self.assertEqual(line["保内覆盖数量"], 1)
        self.assertEqual(line["未覆盖数量"], 0)
        self.assertEqual(line["应付金额"], 0.0)
        self.assertEqual(self.sa["totals"]["核定包件数量"], 1)
        self.assertEqual(self.sa["totals"]["应付总额"], 0.0)
        self.assertEqual(self.sa["commitment"]["committed_by"], "合同承办王敏")
        self.assertEqual(self.sa["commitment"]["packages"][0]["package_qty"], 1)

        # 余量被 A 的承诺占用
        resp = self._get("/quota", {"contract_no": "CP-CON-A", "spec": "CP-ROLLER-X1"})
        q = resp.json()["quota"]
        self.assertEqual(q["consumed"], 1)
        self.assertEqual(q["remaining"], 0)
        # 引擎可回查占用方就是 A 的结算单
        with self.engine.connect() as conn:
            holder = self.engine.conflicting_holder(
                conn, "CP-CON-A", "CP-ROLLER-X1", self.rule_no)
        self.assertIsNotNone(holder)
        self.assertEqual(holder["settlement_no"], self.sa_no)
        self.assertEqual(holder["committed_by"], "合同承办王敏")

    # -- 04 B 到库，库房对未承诺申请当场核价 -> 保内余量只给一笔 ----------

    def test_04_b_warehouse_onspot_pricing_self_pay(self):
        # 用同义前缀 /api/contract-settlement/price 调用，验证别名路由
        resp = self.client.post("/api/contract-settlement/price", json={
            "claim_no": "CP-CLAIM-B",
            "operator": "库房李库", "operator_role": "库房",
            "source": "库房当场核价",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        type(self).sb = body["settlement"]
        type(self).sb_no = self.sb["settlement_no"]
        self.assertEqual(self.sb["状态"], "试算")  # 库房核价不等于合同承诺
        line = self.sb["lines"][0]
        self.assertEqual(line["包件数量"], 0)
        self.assertEqual(line["保内覆盖数量"], 0)
        self.assertEqual(line["未覆盖数量"], 1)
        self.assertEqual(line["保内余量"], 0)
        self.assertEqual(line["应付金额"], 1200.0)
        self.assertEqual(self.sb["totals"]["应付总额"], 1200.0)

    # -- 05 出库顺序门控 + 班组确认 ---------------------------------------

    def test_05_outbound_requires_confirm_then_confirm_ab(self):
        # 未确认先出库 -> 409
        resp = self._post("/outbound", {
            "settlement_no": self.sb_no, "operator": "库管员孙", "picker": "领料员B",
            "items": [{"spec": "CP-ROLLER-X1", "quantity": 1, "serial_no": "CP-SN-B"}],
        })
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "SETTLEMENT_NOT_CONFIRMED")

        # 含包件的试算单未经承诺不能确认（用另一规格验证守卫）
        r = self._post("/rules", {"合同编号": "CP-CON-G", "规格型号": "CP-GUARD-1",
                                  "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
                                  "保内上限": 1, "核价单价": 99, "包件金额": 99})
        self.assertTrue(r.json()["ok"])
        q = self._post("/price", {"contract_no": "CP-CON-G", "spec": "CP-GUARD-1",
                                  "quantity": 1, "price_date": "2026-12-07"})
        self.assertTrue(q.json()["ok"])
        guard_no = q.json()["settlement_no"]
        resp = self._post(f"/settlements/{guard_no}/confirm", {"confirmed_by": "班组"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "NOT_COMMITTED")
        # 承诺后可确认
        resp = self._post(f"/settlements/{guard_no}/commit", {"committed_by": "合同承办王敏"})
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = self._post(f"/settlements/{guard_no}/confirm", {"confirmed_by": "班组"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["settlement"]["状态"], "已确认")

        # 班组确认 A（已承诺包件）与 B（纯自付试算）
        resp = self._post(f"/settlements/{self.sa_no}/confirm", {"confirmed_by": "维保一班"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["settlement"]["状态"], "已确认")
        resp = self._post(f"/settlements/{self.sb_no}/confirm", {"confirmed_by": "维保二班"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["settlement"]["状态"], "已确认")

    # -- 06 维保计划提交门控 ----------------------------------------------

    def test_06_plan_submission_gating(self):
        # 没有有效结算的计划：专用接口保留待确认
        resp = self._post(f"/plans/{self.plan_pending_id}/submit", {})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "NO_VALID_SETTLEMENT")
        self.assertEqual(body["plan"]["status"], "待确认")

        # 通用资源动作接口同样门控
        resp = self.client.post(f"/api/plan/{self.plan_pending_id}/actions",
                                 json={"action": "提交维保计划"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])
        self.assertIn("结算", resp.json()["message"])
        resp = self.client.get(f"/api/plan/{self.plan_pending_id}")
        self.assertEqual(resp.json()["status"], "待确认")

        # 本计划已有 A、B 两张已确认结算单（一张包件、一张应付）-> 可提交
        resp = self._post(f"/plans/{self.plan_id}/submit", {})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["plan"]["status"], "已确认")
        check = body["check"]
        self.assertTrue(check["valid"])
        self.assertIn(self.sa_no, check["settlement_nos"])
        self.assertIn(self.sb_no, check["settlement_nos"])
        self.assertEqual(check["package_qty"], 1)
        self.assertEqual(check["payable_amount"], 1200.0)

        # 核对接口
        resp = self._get(f"/plans/{self.plan_id}/settlement-check")
        self.assertTrue(resp.json()["ok"])

    def test_06b_generic_action_success_path(self):
        # 新建计划 + 关联一张已确认结算，走通用 /api/plan/{id}/actions 成功
        resp = self.client.post("/api/plan", json={"values": {
            "电梯编号": "TJ-CP-PLAN2", "维保类型": "年度保", "计划日期": "2027-01-10"}})
        plan2 = resp.json()["entry"]["id"]
        self._post("/rules", {"合同编号": "CP-CON-P2", "规格型号": "CP-P2-SPEC",
                               "适用起始日期": "2026-01-01", "适用截止日期": "2027-12-31",
                               "保内上限": 1, "核价单价": 300, "包件金额": 300})
        p = self._post("/price", {"contract_no": "CP-CON-P2", "spec": "CP-P2-SPEC",
                                  "quantity": 1, "price_date": "2026-12-07",
                                  "plan_id": plan2, "commit": True,
                                  "committed_by": "合同承办王敏"})
        no = p.json()["settlement_no"]
        self._post(f"/settlements/{no}/confirm", {"confirmed_by": "班组"})
        resp = self.client.post(f"/api/plan/{plan2}/actions",
                               json={"action": "提交维保计划"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertEqual(resp.json()["entry"]["status"], "已确认")

    # -- 07 仓库按原号出库 + 幂等 ------------------------------------------

    def test_07_outbound_ab_by_original_no(self):
        resp = self._post("/outbound", {
            "settlement_no": self.sa_no, "request_key": "OUT-A-KEY-1",
            "operator": "库管员孙库", "picker": "领料员A",
            "items": [{"spec": "CP-ROLLER-X1", "quantity": 1, "serial_no": "CP-SN-A"}],
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        type(self).oa = body["outbound"]
        type(self).oa_no = self.oa["outbound_no"]
        self.assertEqual(self.oa["settlement"]["status"], "已出库")
        self.assertEqual(self.oa["items"][0]["serial_no"], "CP-SN-A")

        resp = self._post("/outbound", {
            "settlement_no": self.sb_no, "operator": "库管员孙库", "picker": "领料员B",
            "items": [{"spec": "CP-ROLLER-X1", "quantity": 1, "serial_no": "CP-SN-B"}],
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        type(self).ob = resp.json()["outbound"]
        type(self).ob_no = self.ob["outbound_no"]
        self.assertEqual(self.ob["settlement"]["status"], "已出库")
        # B 按核过的应付额继续，出库单保留应付金额
        self.assertEqual(self.ob["items"][0]["settlement_payable_amount"], 1200.0)

        # 相同幂等键重放，返回原出库单且不新增
        resp = self._post("/outbound", {
            "settlement_no": self.sa_no, "request_key": "OUT-A-KEY-1",
            "operator": "库管员孙库", "picker": "领料员A",
            "items": [{"spec": "CP-ROLLER-X1", "quantity": 1, "serial_no": "CP-SN-A"}],
        })
        self.assertEqual(resp.json()["outbound"]["outbound_no"], self.oa_no)
        self.assertTrue(resp.json()["outbound"]["replayed"])
        outs = self._get("/outbounds", {"settlement_no": self.sa_no}).json()["items"]
        self.assertEqual(len(outs), 1)

    # -- 08 同一支已出库配件重送不重复占包件 -------------------------------

    def test_08_resend_same_part_dedup(self):
        before = self.engine.quota_status("CP-CON-A", "CP-ROLLER-X1")
        self.assertEqual(before["consumed"], 1)
        resp = self._post("/outbound", {
            "settlement_no": self.sa_no, "resend": True,
            "original_outbound_no": self.oa_no,
            "operator": "库管员孙库", "picker": "领料员A",
            "items": [{"spec": "CP-ROLLER-X1", "quantity": 1, "serial_no": "CP-SN-A"}],
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        ob = body["outbound"]
        self.assertEqual(ob["resend_item_count"], 1)
        self.assertTrue(ob["package_occupancy_reused"])
        item = ob["items"][0]
        self.assertTrue(item["resend"])
        self.assertEqual(item["duplicate_of"], self.oa_no)

        after = self.engine.quota_status("CP-CON-A", "CP-ROLLER-X1")
        self.assertEqual(after["consumed"], 1)  # 没有再占一次合同包件
        self.assertEqual(after["remaining"], 0)

        outs = self._get("/outbounds", {"settlement_no": self.sa_no}).json()["items"]
        self.assertEqual(len(outs), 2)  # 原出库 + 重送记录

    # -- 09 回查哪次承诺覆盖实际领件 + 合同更正凭原结算编号 ----------------

    def test_09_trace_and_correction(self):
        resp = self._get(f"/trace/{self.sa_no}")
        self.assertEqual(resp.status_code, 200, resp.text)
        trace = resp.json()["trace"]
        serial_hits = [c for c in trace["coverage_trace"] if c["serial_no"] == "CP-SN-A"
                        and not c["resend"]]
        self.assertEqual(len(serial_hits), 1)
        hit = serial_hits[0]
        self.assertEqual(hit["covered_by_settlement_no"], self.sa_no)
        self.assertEqual(hit["committed_by"], "合同承办王敏")
        self.assertEqual(hit["commitment_packages"][0]["spec"], "CP-ROLLER-X1")
        self.assertEqual(hit["commitment_packages"][0]["amount"], 1200.0)

        resp = self.client.get("/api/contract-pricing/trace-by-serial/CP-SN-A")
        self.assertEqual(resp.status_code, 200, resp.text)
        by_serial = resp.json()
        self.assertEqual(by_serial["hits"][0]["covered_by"], "合同承办王敏")
        self.assertEqual(by_serial["hits"][0]["settlement"]["settlement_no"], self.sa_no)

        # 合同更正：凭原结算编号查到此前承诺过的包件和金额
        resp = self._post("/contract-corrections", {
            "合同编号": "CP-CON-A", "原结算编号": self.sa_no,
            "更正人": "合同承办王敏", "更正原因": "合同服务范围更正后留痕",
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        corr = resp.json()
        self.assertEqual(corr["original_settlement_no"], self.sa_no)
        commitments = corr["commitments"]
        self.assertTrue(any(c["settlement_no"] == self.sa_no for c in commitments))
        one = next(c for c in commitments if c["settlement_no"] == self.sa_no)
        self.assertEqual(one["package_qty"], 1)
        self.assertEqual(one["package_amount"], 1200.0)

        resp = self._get("/contracts/CP-CON-A/commitments")
        nos = [c["settlement_no"] for c in resp.json()["commitments"]]
        self.assertIn(self.sa_no, nos)
        self.assertNotIn(self.sb_no, nos)  # B 无包件承诺，纯应付

    # -- 10 试算差额：复核 -> 冲突 -> 认可 -> 确认 -> 出库 -----------------

    def test_10_trial_difference_approval_flow(self):
        self._post("/rules", {"合同编号": "CP-CON-D", "规格型号": "CP-D-ROLLER",
                              "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
                              "覆盖条件": "保内包件", "保内上限": 1,
                              "核价单价": 500, "包件金额": 500})
        d1 = self._post("/price", {"contract_no": "CP-CON-D", "spec": "CP-D-ROLLER",
                                   "quantity": 1, "price_date": "2026-12-07",
                                   "items": [{"spec": "CP-D-ROLLER", "quantity": 1,
                                              "serial_no": "CP-D1"}]})
        d2 = self._post("/price", {"contract_no": "CP-CON-D", "spec": "CP-D-ROLLER",
                                   "quantity": 1, "price_date": "2026-12-07",
                                   "items": [{"spec": "CP-D-ROLLER", "quantity": 1,
                                              "serial_no": "CP-D2"}]})
        n1, n2 = d1.json()["settlement_no"], d2.json()["settlement_no"]
        # 两笔试算时都看到余量 1（试算不预留）
        self.assertEqual(d2.json()["settlement"]["lines"][0]["remaining"], 1)

        resp = self._post(f"/settlements/{n1}/commit", {"committed_by": "合同承办王敏"})
        self.assertEqual(resp.status_code, 200, resp.text)

        # D2 复核余量：原试算保内 0 应付 -> 现余量 0 -> 新应付 500，差额 +500
        resp = self._post(f"/settlements/{n2}/recheck", {})
        self.assertEqual(resp.status_code, 200, resp.text)
        rc = resp.json()
        self.assertTrue(rc["difference"]["changed"])
        self.assertEqual(rc["difference"]["payable_delta"], 500.0)
        self.assertEqual(rc["difference"]["new_payable_amount"], 500.0)
        self.assertEqual(rc["settlement"]["状态"], "差额待认可")

        # 未认可新差额直接承诺 -> 409 DIFFERENCE_PENDING
        resp = self._post(f"/settlements/{n2}/commit", {"committed_by": "合同承办王敏"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "DIFFERENCE_PENDING")

        # 经办人认可新差额
        resp = self._post(f"/settlements/{n2}/approve-difference",
                          {"approved_by": "经办人老赵"})
        self.assertEqual(resp.status_code, 200, resp.text)
        ap = resp.json()["settlement"]
        self.assertEqual(ap["状态"], "试算")
        self.assertTrue(ap["diff_approved"])
        self.assertEqual(ap["totals"]["应付总额"], 500.0)

        resp = self._post(f"/settlements/{n2}/confirm", {"confirmed_by": "班组"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["settlement"]["状态"], "已确认")
        resp = self._post("/outbound", {"settlement_no": n2, "operator": "库管员",
                                        "picker": "领料员D2",
                                        "items": [{"spec": "CP-D-ROLLER", "quantity": 1,
                                                   "serial_no": "CP-D2"}]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["outbound"]["settlement"]["状态"], "已出库")

    # -- 11 逐规格核定：多规格一行申请，未覆盖规格保留单独应付 -------------

    def test_11_multi_spec_per_spec_package_and_payable(self):
        self._post("/rules", {"合同编号": "CP-CON-M", "规格型号": "CP-M-COVERED",
                              "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
                              "保内上限": 2, "每包件数量": 1,
                              "核价单价": 100, "包件金额": 100})
        resp = self._post("/price", {
            "contract_no": "CP-CON-M", "price_date": "2026-12-07",
            "items": [
                {"配件名称": "滚轮", "规格型号": "CP-M-COVERED", "数量": 1},
                {"配件名称": "密封件", "规格型号": "CP-M-UNCOVERED", "数量": 2, "单价": 30},
            ],
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        s = resp.json()["settlement"]
        by_spec = {l["spec"]: l for l in s["lines"]}
        self.assertEqual(by_spec["CP-M-COVERED"]["包件数量"], 1)
        self.assertEqual(by_spec["CP-M-COVERED"]["应付金额"], 0.0)
        self.assertEqual(by_spec["CP-M-UNCOVERED"]["包件数量"], 0)
        self.assertEqual(by_spec["CP-M-UNCOVERED"]["保内覆盖数量"], 0)
        self.assertEqual(by_spec["CP-M-UNCOVERED"]["应付金额"], 60.0)
        self.assertEqual(s["totals"]["核定包件数量"], 1)
        self.assertEqual(s["totals"]["应付总额"], 60.0)

        # 适用日期不在规则窗口 -> 无规则且无单价 -> 422
        resp = self._post("/price", {"contract_no": "CP-CON-M", "spec": "CP-M-COVERED",
                                     "quantity": 1, "price_date": "2030-01-01"})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["code"], "RULE_NOT_FOUND")

    # -- 12 前缀兼容与通用合同资源不受影响 ---------------------------------

    def test_12_prefix_aliases_and_generic_contract_api(self):
        # /api/contract 前缀下的核价/余量接口与通用 /api/contract 资源共存
        resp = self.client.get("/api/contract/quota",
                               params={"contract_no": "CP-CON-A", "spec": "CP-ROLLER-X1"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["quota"]["remaining"], 0)

        resp = self.client.post("/api/business/contract-pricing/rules", json={
            "合同编号": "CP-CON-ALIAS", "规格型号": "CP-ALIAS-SPEC",
            "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
            "保内上限": 1, "核价单价": 10})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"])

        # 通用合同列表/登记仍然可用（动态 /api/{module} 未被新路由破坏）
        resp = self.client.get("/api/contract")
        self.assertEqual(resp.status_code, 200)
        self.assertGreater(resp.json()["total"], 0)
        resp = self.client.post("/api/contract", json={"values": {
            "合同编号": "CP-CON-GENERIC", "使用单位": "测试单位", "维保单位": "测试维保"}})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])

    # -- 13 通用资源接口 /api/{module} 与中文动作适配 ----------------------

    def test_13_generic_resource_adapter(self):
        # 通用规则列表（/api/pricing_rule）
        resp = self.client.get("/api/pricing_rule", params={"keyword": "CP-ROLLER-X1"})
        self.assertEqual(resp.status_code, 200, resp.text)
        items = resp.json()["items"]
        self.assertTrue(any(r["spec"] == "CP-ROLLER-X1" for r in items))
        rule_id = next(r["id"] for r in items if r["spec"] == "CP-ROLLER-X1")
        resp = self.client.get(f"/api/pricing_rule/{rule_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["spec"], "CP-ROLLER-X1")

        # 经通用登记接口创建规则
        resp = self.client.post("/api/pricing_rule", json={"values": {
            "合同编号": "CP-CON-GEN", "规格型号": "CP-GEN-SPEC",
            "适用起始日期": "2026-01-01", "适用截止日期": "2026-12-31",
            "保内上限": 1, "核价单价": 222, "包件金额": 222}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"], resp.text)

        # 经通用领件申请接口登记
        resp = self.client.post("/api/part_claim", json={"values": {
            "合同编号": "CP-CON-GEN", "申请编号": "CP-GEN-CLAIM",
            "领料员": "通用接口领料人", "适用日期": "2026-12-07",
            "配件明细": [{"规格型号": "CP-GEN-SPEC", "数量": 1, "序列号": "CP-GEN-SN"}]}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"], resp.text)

        # 经自定义核价生成试算结算，再用通用动作接口走 承诺->确认->出库
        resp = self._post("/price", {"claim_no": "CP-GEN-CLAIM"})
        self.assertEqual(resp.status_code, 200, resp.text)
        gen_no = resp.json()["settlement_no"]
        gen_id = resp.json()["settlement"]["id"]

        resp = self.client.post(f"/api/settlement/{gen_id}/actions",
                                json={"action": "承诺", "remark": "通用动作"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertEqual(resp.json()["entry"]["status"], "已承诺")

        resp = self.client.post(f"/api/settlement/{gen_id}/actions",
                                json={"action": "班组确认"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"], resp.text)
        self.assertEqual(resp.json()["entry"]["status"], "已确认")

        resp = self.client.post(f"/api/settlement/{gen_id}/actions",
                                json={"action": "出库"})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["entry"]["status"], "已出库")

        # 通用出库记录列表可见
        resp = self.client.get("/api/outbound", params={"settlement_no": gen_no})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertGreaterEqual(resp.json()["total"], 1)

        # 未知动作返回 ok=False（HTTP 200，与仓库既有动作契约一致）
        resp = self.client.post(f"/api/settlement/{gen_id}/actions",
                                json={"action": "乱做动作"})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
