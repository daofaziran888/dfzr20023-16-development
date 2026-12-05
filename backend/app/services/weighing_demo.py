"""W6 标准演练场景：把任务叙述中的完整链路用领域服务本身编排一遍。

顺序严格对应业务时序：
1. 第一份交接文件：同车 W6 两行 0.8t / 350kg（合计 1150kg），另有缺单位行被拒；
2. 原文件重复上传 → 全部幂等，不新增应付；
3. 财务打开 W6#2 首批应付单（350kg × 2 元/kg = 700 元）；
4. 凭原付款号 PAY-W6-001 发起 700 元付款，通道中断；
5. 银行侧实际扣 700（回单事实）→ 凭付款号核实 → 恢复入账；
6. 第二份文件把 W6#2 更正为 300kg（-50kg / -100 元），此时付款已结清 →
   应付 700 锁定不改写，生成 100 元溢付事项（待核实）+ 成本红冲 -100；
7. 同供应商下一张应付 W8（100kg × 5 = 500）与另一供应商应付 W9（200kg × 3 = 600）；
8. 场景停在「100 元可核实后原路退款或抵扣 W8」的状态，供界面/测试实际办理。
"""
from __future__ import annotations

from app.services.weighing import WeighingService

SUPPLIER_W6 = "泉州旺牧饲料有限公司"
SUPPLIER_OTHER = "厦门海大饲料经销部"

FILE_1_CSV = """磅单号,行号,供应商,饲料类型,车号,重量,单位,单价,采购日期,经办人,备注
W6,1,泉州旺牧饲料有限公司,膨化配合饲料,闽C·D8866,0.8t,t,3.0,2026-12-04,仓管阿强,同车第一行
W6,2,泉州旺牧饲料有限公司,豆粕,闽C·D8866,350kg,kg,2.0,2026-12-04,仓管阿强,同车第二行
W7,1,泉州旺牧饲料有限公司,麸皮,闽C·D8867,600,,1.5,2026-12-04,仓管阿强,缺计量单位行
"""

FILE_2_CORRECTION_CSV = """磅单号,行号,供应商,饲料类型,车号,重量,单位,单价,采购日期,经办人,备注
W6,2,泉州旺牧饲料有限公司,豆粕,闽C·D8866,300kg,kg,2.0,2026-12-05,仓管阿强,第二份文件更正原350kg为300kg
"""

FILE_NEXT_SAME_SUPPLIER_CSV = """磅单号,行号,供应商,饲料类型,车号,重量,单位,单价,采购日期,经办人
W8,1,泉州旺牧饲料有限公司,次粉,闽C·D8871,100kg,kg,5.0,2026-12-05,仓管阿强
"""

FILE_OTHER_SUPPLIER_CSV = """磅单号,行号,供应商,饲料类型,车号,重量,单位,单价,采购日期,经办人
W9,1,厦门海大饲料经销部,鱼粉,闽D·F2208,200kg,kg,3.0,2026-12-05,仓管阿珍
"""

PAYMENT_NO_W6 = "PAY-W6-001"


def load_w6_demo(service: WeighingService | None = None, *, reset: bool = True) -> dict:
    svc = service or WeighingService()
    if reset:
        svc.reset()

    report: dict = {"steps": []}

    def step(name: str, payload: dict) -> None:
        report["steps"].append({"step": name, **payload})

    imp1 = svc.import_file(
        content=FILE_1_CSV, filename="W6_交接文件_第一批.csv", operator="仓管阿强",
        source="演练场景",
    )
    step("import_file_1", {"message": imp1["message"], "totals": imp1["totals"],
                           "results": [{"line_key": r["line_key"], "outcome": r["outcome"],
                                        "weight_kg": r.get("weight_kg"),
                                        "amount": r.get("amount"),
                                        "payable_no": r.get("payable_no"),
                                        "voucher_no": r.get("voucher_no"),
                                        "message": r["message"]} for r in imp1["results"]]})
    assert imp1["totals"]["measured_weight_kg"] == 1150.0, imp1["totals"]
    w6_line2 = next(r for r in imp1["results"] if r["line_key"] == "W6#2")
    payable_w6_2 = w6_line2["payable_no"]
    assert w6_line2["amount"] == 700.0

    dup = svc.import_file(
        content=FILE_1_CSV, filename="W6_交接文件_第一批_重复上传.csv", operator="仓管阿强",
        source="演练场景-重复",
    )
    step("duplicate_import", {"message": dup["message"],
                              "outcomes": [r["outcome"] for r in dup["results"]]})
    assert all(r["outcome"] in ("duplicate", "rejected") for r in dup["results"])

    opened = svc.open_payable(payable_w6_2, operator="财务-周敏")
    step("open_first_payable", {"payable_no": payable_w6_2, "opened": opened["payable"]["opened"]})

    payment = svc.create_payment(
        payable_no=payable_w6_2, payment_no=PAYMENT_NO_W6, amount=700.0,
        operator="财务-周敏", note="首批应付单 W6#2 货款",
    )
    step("create_payment", {"payment_no": PAYMENT_NO_W6, "amount": 700.0,
                            "status": payment["payment"]["status"]})

    interrupted = svc.interrupt_payment(PAYMENT_NO_W6, reason="银行通道中断，付款恢复待核实")
    step("interrupt_payment", {"status": interrupted["payment"]["status"]})

    # 银行侧事实：W6 已实际扣 700（模拟银行回单/对账事件）。
    bank_event = svc.record_bank_event(
        PAYMENT_NO_W6, status="deducted", amount=700.0, kind="payment",
        bank_reference="BK-W6-20261204-700", note="银行实际扣 W6 货款 700 元",
    )
    step("bank_deduction_fact", bank_event)

    verified = svc.verify_payment_bank(PAYMENT_NO_W6, operator="财务-周敏")
    step("verify_by_payment_no", {"message": verified["message"],
                                  "verification": verified["verification"]})
    resumed = svc.resume_payment(PAYMENT_NO_W6, operator="财务-周敏")
    step("resume_after_verify", {"message": resumed["message"],
                                  "payment_status": resumed["payment"]["status"],
                                  "payable_status": resumed["payable"]["status"],
                                  "paid_amount": resumed["payable"]["paid_amount"]})

    corr = svc.import_file(
        content=FILE_2_CORRECTION_CSV, filename="W6_交接文件_第二批_更正300kg.csv",
        operator="仓管阿强", source="演练场景-更正",
    )
    step("import_correction_300", {"message": corr["message"],
                                   "results": corr["results"]})
    corr_row = next(r for r in corr["results"] if r["line_key"] == "W6#2")
    assert corr_row["outcome"] == "corrected"
    assert corr_row["previous_weight_kg"] == 350.0
    assert corr_row["weight_kg"] == 300.0
    assert corr_row["delta_kg"] == -50.0
    assert corr_row["delta_amount"] == -100.0
    credit_no = corr_row["credit_no"]
    assert credit_no == "CR-W6-2", credit_no

    next_imp = svc.import_file(
        content=FILE_NEXT_SAME_SUPPLIER_CSV, filename="W8_同供应商下一张应付.csv",
        operator="仓管阿强", source="演练场景-后续应付",
    )
    w8 = next(r for r in next_imp["results"] if r["line_key"] == "W8#1")
    other_imp = svc.import_file(
        content=FILE_OTHER_SUPPLIER_CSV, filename="W9_其他供应商应付.csv",
        operator="仓管阿珍", source="演练场景-其他供应商",
    )
    w9 = next(r for r in other_imp["results"] if r["line_key"] == "W9#1")

    page = svc.supplier_page(SUPPLIER_W6)
    credit = next(c for c in page["credits"] if c["credit_no"] == credit_no)
    report.update({
        "ok": True,
        "supplier": SUPPLIER_W6,
        "other_supplier": SUPPLIER_OTHER,
        "ids": {
            "w6_line2_payable": payable_w6_2,
            "w6_payment_no": PAYMENT_NO_W6,
            "w6_credit_no": credit_no,
            "w6_original_voucher": "VCH-W6-2-v1",
            "w6_correction_voucher": "VCH-W6-2-v2",
            "w8_next_payable": w8["payable_no"],
            "w9_other_payable": w9["payable_no"],
        },
        "credit_state": credit["state"],
        "credit_amount": credit["amount"],
        "supplier_page": page,
    })
    return report
