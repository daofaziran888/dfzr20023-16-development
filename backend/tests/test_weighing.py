"""过磅计价链路测试：覆盖任务叙述中的全部业务不变量。

运行：cd backend && .venv/bin/python -m pytest tests/test_weighing.py -q
（也兼容 python -m unittest tests.test_weighing）
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

# 必须在导入 app 之前指定独立数据库，避免污染开发库与其他测试。
_TMP_DB_DIR = tempfile.mkdtemp(prefix="weighing-test-")
os.environ.setdefault("WORKBENCH_DB", str(Path(_TMP_DB_DIR) / "weighing.sqlite3"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


SUP_A = "泉州旺牧饲料有限公司"
SUP_B = "厦门海大饲料经销部"
SUP_REFUND = "退款供应商甲"
SUP_TRANSIT = "在途供应商乙"


class WeighingScenarioTests(unittest.TestCase):
    client: TestClient

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    # ---- 便捷封装 -----------------------------------------------------------

    def post(self, path: str, payload: dict | None = None) -> dict:
        resp = self.client.post(f"/api{path}", json=payload or {})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def get(self, path: str) -> dict:
        resp = self.client.get(f"/api{path}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def import_rows(self, rows: list[dict], filename: str = "交接文件.csv") -> dict:
        return self.post("/feed_purchase/weighing/import", {"rows": rows, "filename": filename})

    def result_map(self, data: dict) -> dict[str, dict]:
        return {r["line_key"]: r for r in data["results"]}

    # ---- 1. W6  canonical：1150kg → 700 扣款 → 300kg 更正 → 100 差额 --------

    def test_01_w6_full_chain_paid_before_correction(self) -> None:
        # 第一份交接文件：同车两行 0.8t 与 350kg，外加缺单位行。
        imp1 = self.import_rows([
            {"磅单号": "W6", "行号": "1", "供应商": SUP_A, "饲料类型": "膨化配合饲料",
             "车号": "闽C·D8866", "重量": "0.8t", "单位": "t", "单价": "3.0",
             "采购日期": "2026-12-04", "经办人": "仓管阿强"},
            {"磅单号": "W6", "行号": "2", "供应商": SUP_A, "饲料类型": "豆粕",
             "车号": "闽C·D8866", "重量": "350kg", "单位": "kg", "单价": "2.0",
             "采购日期": "2026-12-04", "经办人": "仓管阿强"},
            {"磅单号": "W7", "行号": "1", "供应商": SUP_A, "饲料类型": "麸皮",
             "重量": "600", "单价": "1.5", "采购日期": "2026-12-04", "经办人": "仓管阿强"},
        ], filename="W6_交接文件_第一批.csv")

        self.assertTrue(imp1["ok"], imp1)
        # 0.8t + 350kg = 800 + 350 = 1150kg。
        self.assertEqual(imp1["totals"]["measured_weight_kg"], 1150.0)
        rmap = self.result_map(imp1)
        self.assertEqual(rmap["W6#1"]["outcome"], "accepted")
        self.assertEqual(rmap["W6#1"]["weight_kg"], 800.0)
        self.assertEqual(rmap["W6#1"]["amount"], 2400.0)
        self.assertEqual(rmap["W6#2"]["outcome"], "accepted")
        self.assertEqual(rmap["W6#2"]["weight_kg"], 350.0)
        self.assertEqual(rmap["W6#2"]["amount"], 700.0)
        self.assertEqual(rmap["W6#2"]["payable_no"], "AP-W6-2")
        self.assertEqual(rmap["W6#2"]["voucher_no"], "VCH-W6-2-v1")
        # 缺单位行不能参与计价。
        bad = rmap["W7#1"]
        self.assertEqual(bad["outcome"], "rejected")
        self.assertIsNone(bad["payable_no"])
        self.assertIn("单位", bad["message"])
        self.assertEqual(imp1["batch"]["rejected"], 1)
        self.assertEqual(imp1["batch"]["accepted"], 2)

        # 计价结论同步成本核算台账（过磅凭据可追查）。
        cost = self.get("/cost_calc?size=200")["items"]
        cost_w62 = [r for r in cost if r.get("过磅凭据号") == "VCH-W6-2-v1"]
        self.assertEqual(len(cost_w62), 1)
        self.assertEqual(cost_w62[0]["金额"], 700.0)
        self.assertEqual(cost_w62[0]["来源"], "过磅计价同步")
        cost_w61 = [r for r in cost if r.get("过磅凭据号") == "VCH-W6-1-v1"]
        self.assertEqual(cost_w61[0]["金额"], 2400.0)
        # 饲料采购清单也有镜像记录，质检报告位挂凭据号。
        purchases = self.get("/feed_purchase?size=200")["items"]
        mirror = [r for r in purchases if r.get("过磅凭据号") == "VCH-W6-2-v1"]
        self.assertEqual(len(mirror), 1)
        self.assertEqual(mirror[0]["数量"], 350.0)

        # 重复导入同一 W6 行：逐行返回 duplicate，不增加应付/台账。
        dup = self.import_rows([
            {"磅单号": "W6", "行号": "1", "供应商": SUP_A, "重量": "0.8t", "单价": 3},
            {"磅单号": "W6", "行号": "2", "供应商": SUP_A, "重量": "350kg", "单价": 2},
            {"磅单号": "W7", "行号": "1", "供应商": SUP_A, "重量": "600", "单价": 1.5},
        ], filename="W6_第一批_重复上传.csv")
        dmap = self.result_map(dup)
        self.assertEqual(dmap["W6#1"]["outcome"], "duplicate")
        self.assertEqual(dmap["W6#2"]["outcome"], "duplicate")
        self.assertIn("不新增应付", dmap["W6#2"]["message"])
        payables = self.get("/feed_purchase/weighing/payables")["payables"]
        w6_lines = [p for p in payables if p["slip_no"] == "W6"]
        self.assertEqual({(p["line_no"], p["payable_no"]) for p in w6_lines},
                         {("1", "AP-W6-1"), ("2", "AP-W6-2")})
        cost = self.get("/cost_calc?size=200")["items"]
        self.assertEqual(len([r for r in cost if r.get("过磅凭据号") == "VCH-W6-2-v1"]), 1)

        # 财务打开首批应付单。
        opened = self.post("/feed_purchase/weighing/payables/AP-W6-2/open",
                           {"operator": "财务-周敏"})
        self.assertTrue(opened["ok"])
        self.assertTrue(opened["payable"]["opened"])

        # 发起 700 元付款（原付款号），随后中断。
        pay = self.post("/feed_purchase/weighing/payments", {
            "payable_no": "AP-W6-2", "payment_no": "PAY-W6-001", "amount": 700,
            "operator": "财务-周敏"})
        self.assertTrue(pay["ok"], pay)
        self.assertEqual(pay["payment"]["status"], "在途")
        self.post("/feed_purchase/weighing/payments/PAY-W6-001/interrupt",
                  {"reason": "银行通道中断"})

        # 恢复前未核实原付款号 → 必须被拦下。
        resume_blocked = self.post("/feed_purchase/weighing/payments/PAY-W6-001/resume", {})
        self.assertFalse(resume_blocked["ok"])
        self.assertIn("PAY-W6-001", resume_blocked["message"])
        self.assertIn("银行核实", resume_blocked["message"])

        # 银行侧事实：W6 实际扣 700（模拟银行回单），凭付款号核实后恢复入账。
        ev = self.post("/feed_purchase/weighing/bank/events", {
            "ref_no": "PAY-W6-001", "status": "deducted", "amount": 700,
            "kind": "payment", "bank_reference": "BK-W6-700"})
        self.assertTrue(ev["ok"])
        verified = self.post("/feed_purchase/weighing/payments/PAY-W6-001/verify-bank", {})
        self.assertEqual(verified["verification"]["bank_status"], "deducted")
        self.assertEqual(verified["verification"]["deducted_amount"], 700.0)
        resumed = self.post("/feed_purchase/weighing/payments/PAY-W6-001/resume", {})
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["payment"]["status"], "已扣款")
        self.assertEqual(resumed["payable"]["status"], "已付款")
        self.assertEqual(resumed["payable"]["paid_amount"], 700.0)

        # 第二份文件：W6 第二行 350kg 更正为 300kg（付款已实际发生之后才入账）。
        corr = self.import_rows([
            {"磅单号": "W6", "行号": "2", "供应商": SUP_A, "饲料类型": "豆粕",
             "重量": "300kg", "单位": "kg", "单价": "2.0",
             "采购日期": "2026-12-05", "经办人": "仓管阿强",
             "备注": "第二份文件更正原350kg为300kg"},
        ], filename="W6_交接文件_第二批_更正300kg.csv")
        self.assertTrue(corr["ok"], corr)
        crow = corr["results"][0]
        self.assertEqual(crow["outcome"], "corrected")
        self.assertEqual(crow["previous_weight_kg"], 350.0)
        self.assertEqual(crow["weight_kg"], 300.0)
        self.assertEqual(crow["delta_kg"], -50.0)
        self.assertEqual(crow["delta_amount"], -100.0)
        self.assertEqual(crow["credit_no"], "CR-W6-2")
        self.assertEqual(crow["voucher_no"], "VCH-W6-2-v2")
        self.assertEqual(crow["original_voucher_no"], "VCH-W6-2-v1")
        self.assertEqual(crow["handling"], "paid_locked")

        # 已支付项目不能悄悄改金额；同一 W6#2 始终只有一笔应付。
        payables = self.get("/feed_purchase/weighing/payables?supplier=" + SUP_A)["payables"]
        w62 = [p for p in payables if p["slip_no"] == "W6" and p["line_no"] == "2"]
        self.assertEqual(len(w62), 1)
        self.assertEqual(w62[0]["reported_amount"], 700.0)
        self.assertEqual(w62[0]["paid_amount"], 700.0)
        self.assertEqual(w62[0]["status"], "已付款")
        self.assertEqual(w62[0]["correction"]["from_weight_kg"], 350.0)
        self.assertEqual(w62[0]["correction"]["to_weight_kg"], 300.0)

        # 成本核算用过磅凭据复核 50kg 更正：红冲 -100，净额 600。
        cost = self.get("/cost_calc?size=200")["items"]
        adj = [r for r in cost if r.get("过磅凭据号") == "VCH-W6-2-v2"]
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["金额"], -100.0)
        self.assertEqual(adj[0]["调整类型"], "过磅更正")
        net = sum(r["金额"] for r in cost
                  if r.get("磅单号") == "W6" and r.get("磅单行号") == "2")
        self.assertEqual(net, 600.0)
        review = self.post("/feed_purchase/weighing/vouchers/VCH-W6-2-v2/review",
                           {"reviewer": "成本核算-李会计", "note": "复核50kg更正"})
        self.assertTrue(review["ok"])
        self.assertEqual(review["voucher"]["review_status"], "已复核")

        # 凭据链可追查：v1 原凭据 350/700，v2 更正凭据指向 v1。
        vouchers = self.get("/feed_purchase/weighing/vouchers?slip_no=W6")["vouchers"]
        v2 = next(v for v in vouchers if v["voucher_no"] == "VCH-W6-2-v2")
        self.assertEqual(v2["kind"], "correction")
        self.assertEqual(v2["original_voucher_no"], "VCH-W6-2-v1")
        self.assertEqual(v2["delta_kg"], -50.0)
        self.assertEqual(v2["delta_amount"], -100.0)

        # 供应商付款页：100 元差额待核实，且给出下一步付款判断。
        page = self.get("/feed_purchase/weighing/supplier-page?supplier=" + SUP_A)
        self.assertTrue(page["ok"])
        credit = next(c for c in page["credits"] if c["credit_no"] == "CR-W6-2")
        self.assertEqual(credit["amount"], 100.0)
        self.assertEqual(credit["state"], "待核实")
        self.assertEqual(credit["original_payment_no"], "PAY-W6-001")
        guide_actions = " ".join(g["action"] + g["detail"] for g in page["guidance"])
        self.assertIn("VCH-W6-2", guide_actions)
        self.assertIn("AP-W6-1", guide_actions)  # 下一步继续付 0.8t 那笔 2400

        # 另一供应商的应付 W9。
        other = self.import_rows([
            {"磅单号": "W9", "行号": "1", "供应商": SUP_B, "饲料类型": "鱼粉",
             "重量": "200kg", "单价": "3.0", "采购日期": "2026-12-05"},
        ], filename="W9_其他供应商.csv")
        w9_no = other["results"][0]["payable_no"]
        self.assertEqual(w9_no, "AP-W9-1")

        # 未核实前不能处置差额。
        blocked = self.post("/feed_purchase/weighing/credits/CR-W6-2/refund", {})
        self.assertFalse(blocked["ok"])
        # 核实差额（原凭据 + 银行扣款）。
        verified_credit = self.post(
            "/feed_purchase/weighing/credits/CR-W6-2/verify",
            {"reviewer": "成本核算-李会计/财务-周敏"})
        self.assertTrue(verified_credit["ok"], verified_credit)
        self.assertEqual(verified_credit["credit"]["state"], "可处置")

        # 禁止把 A 供应商的 100 元抵扣给 B 供应商的应付。
        cross = self.post("/feed_purchase/weighing/credits/CR-W6-2/offset",
                          {"target_payable_no": w9_no})
        self.assertFalse(cross["ok"])
        self.assertIn(SUP_A, cross["message"])
        self.assertIn(SUP_B, cross["message"])
        self.assertIn("禁止跨供应商", cross["message"])

        # 同供应商下一张应付 W8（100kg × 5 = 500）。
        nxt = self.import_rows([
            {"磅单号": "W8", "行号": "1", "供应商": SUP_A, "饲料类型": "次粉",
             "重量": "100kg", "单价": "5.0", "采购日期": "2026-12-05"},
        ], filename="W8_同供应商下一张应付.csv")
        w8_no = nxt["results"][0]["payable_no"]
        self.assertEqual(w8_no, "AP-W8-1")

        # 双方确认后抵扣：先建协议，供应商确认、财务确认后生效。
        off = self.post("/feed_purchase/weighing/credits/CR-W6-2/offset",
                        {"target_payable_no": w8_no})
        self.assertTrue(off["ok"], off)
        offset_no = off["offset"]["offset_no"]
        self.assertEqual(off["offset"]["status"], "待双方确认")
        c1 = self.post(f"/feed_purchase/weighing/offsets/{offset_no}/confirm",
                       {"party": "supplier"})
        self.assertTrue(c1["ok"])
        self.assertEqual(c1["offset"]["status"], "待双方确认")
        c2 = self.post(f"/feed_purchase/weighing/offsets/{offset_no}/confirm",
                       {"party": "finance"})
        self.assertTrue(c2["ok"], c2)
        self.assertEqual(c2["offset"]["status"], "已生效")
        self.assertEqual(c2["payable"]["offset_amount"], 100.0)
        self.assertEqual(c2["payable"]["status"], "部分付款")
        self.assertEqual(float(c2["payable"]["reported_amount"]), 500.0)
        self.assertEqual(c2["credit"]["state"], "已抵扣")
        self.assertEqual(c2["credit"]["consumed"], 100.0)

        # 额度用完，不能再退款/抵扣。
        again = self.post("/feed_purchase/weighing/credits/CR-W6-2/refund", {})
        self.assertFalse(again["ok"])

    # ---- 2. 原路退款分支 -------------------------------------------------------

    def test_02_refund_via_original_payment_route(self) -> None:
        imp = self.import_rows([
            {"磅单号": "W10", "行号": "1", "供应商": SUP_REFUND, "饲料类型": "豆粕",
             "重量": "350kg", "单价": "2.0", "采购日期": "2026-12-04"},
        ])
        pno = imp["results"][0]["payable_no"]
        self.post("/feed_purchase/weighing/payments",
                  {"payable_no": pno, "payment_no": "PAY-W10-1", "amount": 700})
        self.post("/feed_purchase/weighing/bank/events",
                  {"ref_no": "PAY-W10-1", "status": "deducted", "amount": 700})
        self.post("/feed_purchase/weighing/payments/PAY-W10-1/verify-bank", {})
        self.post("/feed_purchase/weighing/payments/PAY-W10-1/resume", {})

        corr = self.import_rows([
            {"磅单号": "W10", "行号": "1", "供应商": SUP_REFUND, "重量": "300kg", "单价": 2},
        ])
        credit_no = corr["results"][0]["credit_no"]
        self.assertEqual(credit_no, "CR-W10-1")
        self.post(f"/feed_purchase/weighing/credits/{credit_no}/verify", {})

        refund = self.post(f"/feed_purchase/weighing/credits/{credit_no}/refund",
                           {"operator": "财务-周敏"})
        self.assertTrue(refund["ok"], refund)
        rf_no = refund["refund"]["refund_no"]
        self.assertEqual(refund["refund"]["route"], "原路退回")
        self.assertEqual(refund["refund"]["original_payment_no"], "PAY-W10-1")
        self.assertEqual(refund["credit"]["state"], "退款中")

        # 退款在途时核实为处理中；登记银行退款到账后核实闭环。
        rv1 = self.post(f"/feed_purchase/weighing/refunds/{rf_no}/verify-bank", {})
        self.assertEqual(rv1["verification"]["bank_status"], "processing")
        self.post("/feed_purchase/weighing/bank/events",
                  {"ref_no": rf_no, "status": "refunded", "amount": 100, "kind": "refund"})
        rv2 = self.post(f"/feed_purchase/weighing/refunds/{rf_no}/verify-bank", {})
        self.assertEqual(rv2["refund"]["status"], "已退款")
        page = self.get("/feed_purchase/weighing/supplier-page?supplier=" + SUP_REFUND)
        credit = next(c for c in page["credits"] if c["credit_no"] == credit_no)
        self.assertEqual(credit["state"], "已退款")
        self.assertEqual(page["refunds"][0]["original_payment_no"], "PAY-W10-1")

    # ---- 3. 在途相遇更正：不得记退款事实，先核实原付款号 ------------------------

    def test_03_correction_meets_in_transit_payment(self) -> None:
        imp = self.import_rows([
            {"磅单号": "W11", "行号": "1", "供应商": SUP_TRANSIT, "饲料类型": "豆粕",
             "重量": "350kg", "单价": "2.0", "采购日期": "2026-12-04"},
        ])
        pno = imp["results"][0]["payable_no"]
        pay = self.post("/feed_purchase/weighing/payments",
                        {"payable_no": pno, "payment_no": "PAY-W11-1"})
        self.assertTrue(pay["ok"])
        self.assertEqual(pay["payment"]["amount"], 700.0)

        # 更正先于银行扣款确认到达。
        corr = self.import_rows([
            {"磅单号": "W11", "行号": "1", "供应商": SUP_TRANSIT, "重量": "300kg", "单价": 2},
        ])
        crow = corr["results"][0]
        self.assertEqual(crow["handling"], "in_transit_pending")
        credit_no = crow["credit_no"]

        # 待支付部分只有一笔应付，且按 300kg/600 元口径，不存在 350/300 两笔。
        payables = self.get("/feed_purchase/weighing/payables?supplier=" + SUP_TRANSIT)["payables"]
        w11 = [p for p in payables if p["slip_no"] == "W11"]
        self.assertEqual(len(w11), 1)
        self.assertEqual(w11[0]["current_weight_kg"], 300.0)
        self.assertEqual(w11[0]["reported_amount"], 600.0)

        credit = self.get("/feed_purchase/weighing/credits?supplier=" + SUP_TRANSIT)["credits"][0]
        self.assertEqual(credit["state"], "待银行核实")
        self.assertFalse(credit["cash_confirmed"])

        # 凭更正不能把差额记成退款事实：核实/退款/抵扣均被拒绝。
        self.assertFalse(self.post(
            f"/feed_purchase/weighing/credits/{credit_no}/verify", {})["ok"])
        self.assertFalse(self.post(
            f"/feed_purchase/weighing/credits/{credit_no}/refund", {})["ok"])
        self.assertFalse(self.post(
            f"/feed_purchase/weighing/credits/{credit_no}/offset",
            {"target_payable_no": pno})["ok"])
        # 恢复仍须先核实原付款号。
        self.assertFalse(self.post(
            "/feed_purchase/weighing/payments/PAY-W11-1/resume", {})["ok"])

        # 银行实际扣 700（原付款指令金额），核实恢复后结转出 100 元溢付。
        self.post("/feed_purchase/weighing/bank/events",
                  {"ref_no": "PAY-W11-1", "status": "deducted", "amount": 700})
        self.post("/feed_purchase/weighing/payments/PAY-W11-1/verify-bank", {})
        resumed = self.post("/feed_purchase/weighing/payments/PAY-W11-1/resume", {})
        self.assertEqual(resumed["payment"]["status"], "已扣款")
        self.assertEqual(resumed["payable"]["paid_amount"], 700.0)
        self.assertEqual(resumed["payable"]["reported_amount"], 600.0)

        credit = self.get("/feed_purchase/weighing/credits?supplier=" + SUP_TRANSIT)["credits"][0]
        self.assertEqual(credit["state"], "待核实")
        self.assertTrue(credit["cash_confirmed"])
        self.assertEqual(credit["amount"], 100.0)

        # 此后付款页可以实际办理：核实 → 原路退款发起成功。
        v = self.post(f"/feed_purchase/weighing/credits/{credit_no}/verify", {})
        self.assertTrue(v["ok"], v)
        r = self.post(f"/feed_purchase/weighing/credits/{credit_no}/refund", {})
        self.assertTrue(r["ok"], r)

    # ---- 4. CSV 文本导入与别名解析 --------------------------------------------

    def test_04_csv_content_import(self) -> None:
        csv_text = (
            "磅单号,行号,供应商名称,品名,重量,单位,结算单价,过磅日期,仓管员\n"
            "W20,1,CSV供应商,颗粒料,1.2t,t,4.0,2026-12-05,仓管\n"
            "W20,2,CSV供应商,粉料,400kg,kg,2.5,2026-12-05,仓管\n"
            "W21,1,CSV供应商,缺单位料,500,,1.0,2026-12-05,仓管\n"
        )
        data = self.post("/feed_purchase/weighing/import",
                         {"content": csv_text, "filename": "supplier-table.csv"})
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["totals"]["measured_weight_kg"], 1600.0)  # 1200+400
        rmap = self.result_map(data)
        self.assertEqual(rmap["W20#1"]["weight_kg"], 1200.0)
        self.assertEqual(rmap["W20#1"]["amount"], 4800.0)
        self.assertEqual(rmap["W20#2"]["weight_kg"], 400.0)
        self.assertEqual(rmap["W20#2"]["amount"], 1000.0)
        self.assertEqual(rmap["W21#1"]["outcome"], "rejected")

        # 空文件/无行报错而不是 500。
        empty = self.post("/feed_purchase/weighing/import", {"content": ""})
        self.assertFalse(empty["ok"])

    # ---- 5. W6 演练场景接口与持久化读取 ----------------------------------------

    def test_05_demo_endpoint_loads_canonical_state(self) -> None:
        report = self.post("/feed_purchase/weighing/demo/w6", {"reset": True})
        self.assertTrue(report["ok"], report)
        ids = report["ids"]
        self.assertEqual(ids["w6_credit_no"], "CR-W6-2")
        self.assertEqual(report["credit_amount"], 100.0)
        self.assertEqual(report["credit_state"], "待核实")
        # 下次打开同一供应商付款页：状态可读取且可继续办理。
        page = self.get("/feed_purchase/weighing/supplier-page?supplier=" + report["supplier"])
        self.assertTrue(page["ok"])
        self.assertTrue(any(c["credit_no"] == "CR-W6-2" for c in page["credits"]))
        # 新的服务实例（模拟重启后）仍能读到持久化状态。
        from app.services.weighing import WeighingService
        fresh = WeighingService().supplier_page(report["supplier"])
        self.assertEqual(fresh["totals"]["credit_open"], 100.0)
        # 演练场景自带的跨供应商应付确实存在，且不会出现在 W6 供应商付款页。
        self.assertFalse(any(p["payable_no"] == ids["w9_other_payable"]
                             for p in fresh["payables"]))
        other_page = self.get(
            "/feed_purchase/weighing/supplier-page?supplier=" + report["other_supplier"])
        self.assertTrue(any(p["payable_no"] == ids["w9_other_payable"]
                            for p in other_page["payables"]))

    # ---- 6. 通用资源接口与新路由共存 -------------------------------------------

    def test_06_existing_modules_still_listable(self) -> None:
        resp = self.client.get("/api/feed_purchase?size=200")
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(resp.json()["total"], 5)
        resp2 = self.client.get("/api/cost_calc?size=200")
        self.assertEqual(resp2.status_code, 200)
        self.assertGreaterEqual(resp2.json()["total"], 5)
        # OpenAPI 已登记新入口。
        schema = self.client.get("/openapi.json").json()
        self.assertIn("/api/feed_purchase/weighing/import", schema["paths"])
        self.assertIn("/api/feed_purchase/weighing/supplier-page", schema["paths"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
