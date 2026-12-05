"""过磅清单导入与过磅计价领域服务。

业务链路：供应商交接文件（CSV/结构化行）→ 逐行度量归一（t/kg → kg）→
按每行实际重量 × 单价生成「过磅入账凭据」→ 按实收量生成应付单并同步成本核算台账
与饲料采购记录 → 付款号/银行核实/恢复 → 更正追溯（350kg→300kg，50kg 差额）→
已付金额锁定、溢付 100 元只能原路退款或经双方确认抵扣同一供应商下一张应付。

所有写操作在 ``store.transaction()`` 的单个 sqlite 事务内完成，领域文档与
cost_calc / feed_purchase 台账同生共死；重复导入按磅单行身份幂等。
"""
from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime
from typing import Any

from app.store import Store, store

DOC_NAME = "feed_weighing"
COST_MODULE = "cost_calc"
PURCHASE_MODULE = "feed_purchase"

D = Decimal


class DomainError(Exception):
    """业务规则错误：路由层统一转成 ``{ok: False, message}``，不做静默成功。"""


# ---------------------------------------------------------------------------
# 度量与单价解析
# ---------------------------------------------------------------------------

_UNIT_FACTOR_KG: dict[str, Decimal] = {
    "kg": D("1"), "kgs": D("1"), "kilogram": D("1"), "kilograms": D("1"),
    "千克": D("1"), "公斤": D("1"),
    "t": D("1000"), "ton": D("1000"), "tons": D("1000"),
    "tonne": D("1000"), "tonnes": D("1000"),
    "吨": D("1000"), "公吨": D("1000"),
    "g": D("0.001"), "gram": D("0.001"), "grams": D("0.001"), "克": D("0.001"),
    "斤": D("0.5"), "市斤": D("0.5"),
}

# 交接文件表头别名 → 规范字段。
FIELD_ALIASES: dict[str, list[str]] = {
    "slip_no": ["磅单号", "磅单编号", "磅单号码", "磅单", "过磅单号", "过磅单编号",
                "过磅单", "称重单号", "slip_no", "weigh_slip", "ticket_no", "weigh_no"],
    "line_no": ["行号", "行序", "明细行号", "磅单行号", "序号", "项次",
                "line_no", "row_no", "line", "item_no"],
    "supplier": ["供应商", "供应商名称", "供货单位", "供货方", "卖方", "厂家",
                 "supplier", "supplier_name", "vendor"],
    "feed_type": ["饲料类型", "饲料品名", "品名", "品种", "货物名称", "物料名称",
                  "feed_type", "material", "product"],
    "weight": ["实际重量", "过磅重量", "称重重量", "到货重量", "实收重量", "净重",
               "重量", "毛重", "weight", "actual_weight", "net_weight"],
    "unit": ["计量单位", "重量单位", "单位", "unit", "uom"],
    "price": ["单价", "结算单价", "单价(元/kg)", "单价（元/kg）", "单价(元/千克)",
              "元/kg", "price", "unit_price", "price_per_kg"],
    "date": ["采购日期", "过磅日期", "称重日期", "到货日期", "交接日期", "日期",
             "weigh_date", "date", "delivery_date"],
    "truck": ["车号", "车牌号", "车牌", "车辆编号", "车辆", "truck", "vehicle", "plate"],
    "operator": ["经办人", "仓管员", "仓管", "保管员", "操作员", "收货人", "交接人",
                 "operator", "keeper", "received_by"],
    "remark": ["备注", "说明", "附注", "remark", "note", "memo"],
}

# 无表头或表头完全无法识别时，按交接模板的固定列序解析。
POSITIONAL_FIELDS = [
    "slip_no", "line_no", "supplier", "feed_type", "truck",
    "weight", "unit", "price", "date", "operator", "remark",
]


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def money(value: Decimal | float | int | str) -> float:
    return float(D(str(value)).quantize(D("0.01"), rounding=ROUND_HALF_UP))


def kg_value(value: Decimal | float | int | str) -> float:
    return float(D(str(value)).quantize(D("0.001"), rounding=ROUND_HALF_UP))


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().strip("　").strip()


def parse_measure(raw: Any, unit_hint: Any = "") -> tuple[Decimal | None, str | None, str | None]:
    """把 ``0.8t`` / ``350kg`` / 数字+单位 解析为 kg。

    返回 ``(kg_decimal, 规范单位, 错误信息)``；缺单位或无法识别时 kg 为 None。
    """
    hint = clean_text(unit_hint)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, None, "重量为空，无法计价"
    if isinstance(raw, bool):
        return None, None, f"重量「{raw}」不是有效数值"
    if isinstance(raw, (int, float)):
        number = D(str(raw))
        unit = hint.lower()
        if not unit:
            return None, None, f"重量 {raw} 缺少计量单位（如 kg、t），该行不能参与计价"
        return _apply_unit(number, unit, str(raw))

    text = str(raw).strip().replace(",", "").replace("，", "").replace(" ", "")
    if not text:
        return None, None, "重量为空，无法计价"
    match = re.match(r"^([+-]?\d+(?:\.\d+)?)(.*)$", text)
    if not match:
        return None, None, f"重量「{raw}」无法识别"
    number = D(match.group(1))
    unit_in_text = match.group(2).strip()
    unit = (unit_in_text or hint).lower()
    if not unit:
        return None, None, (
            f"重量「{raw}」缺少计量单位（如 kg、t），缺单位的行不能参与计价"
        )
    return _apply_unit(number, unit, text)


def _apply_unit(number: Decimal, unit: str, raw_text: str) -> tuple[Decimal | None, str | None, str | None]:
    if number <= 0:
        return None, unit, f"重量「{raw_text}」必须大于 0"
    factor = _UNIT_FACTOR_KG.get(unit)
    if factor is None:
        # 容忍 “kg.” 之类的尾随标点。
        factor = _UNIT_FACTOR_KG.get(unit.strip("。.、"))
    if factor is None:
        return None, unit, f"无法识别的计量单位「{unit}」（支持 kg/千克/公斤/t/吨/g/克/斤）"
    return number * factor, unit, None


def parse_price(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return D(str(raw))
    text = str(raw).replace(",", "")
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    return D(match.group(1)) if match else None


def match_alias(header: str) -> str | None:
    normalized = header.strip().lower().replace(" ", "")
    for field, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if normalized == alias.lower().replace(" ", ""):
                return field
    # 容错：表头包含别名（如 “单价(元/kg)” 已在别名中，这里兜底子串）。
    for field, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if alias.lower() in normalized:
                return field
    return None


def rows_from_csv(content: str) -> list[dict[str, Any]]:
    """解析供应商交接 CSV/TSV 文本为规范字段行。"""
    if content is None:
        return []
    text = content.lstrip("﻿")
    non_empty = [line for line in text.splitlines() if line.strip()]
    if not non_empty:
        return []
    sample = "\n".join(non_empty[:10])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        first = non_empty[0]
        delimiter = next((d for d in (",", "\t", ";", "|") if d in first), ",")
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    records = [record for record in reader if any(cell.strip() for cell in record)]
    if not records:
        return []

    header = [cell.strip() for cell in records[0]]
    col_map: dict[str, int] = {}
    for index, title in enumerate(header):
        field = match_alias(title)
        if field and field not in col_map:
            col_map[field] = index

    rows: list[dict[str, Any]] = []
    if col_map.get("slip_no") is None and len(header) >= 2:
        # 表头未命中：按交接模板固定列序解析（首行仍视为表头跳过）。
        for record in records[1:]:
            row = {
                field: (record[i].strip() if i < len(record) else "")
                for i, field in enumerate(POSITIONAL_FIELDS)
            }
            if any(str(v).strip() for v in row.values()):
                rows.append(row)
        return rows

    for record in records[1:]:
        row: dict[str, Any] = {}
        for field, index in col_map.items():
            row[field] = record[index].strip() if index < len(record) else ""
        if any(str(v).strip() for v in row.values()):
            rows.append(row)
    return rows


def normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    """把一行原始数据（中文表头或规范 key）归一成规范字段。"""
    normalized: dict[str, Any] = {}
    for key, value in raw.items():
        if key in FIELD_ALIASES:
            normalized[key] = value
            continue
        field = match_alias(str(key))
        if field and field not in normalized:
            normalized[field] = value
    return normalized


def empty_doc() -> dict[str, Any]:
    return {
        "seq": 0,
        "suppliers": [],
        "batches": [],
        "line_versions": [],
        "vouchers": [],
        "payables": [],
        "payments": [],
        "bank_events": [],
        "credits": [],
        "refunds": [],
        "offsets": [],
    }


# ---------------------------------------------------------------------------
# 领域服务
# ---------------------------------------------------------------------------

class WeighingService:
    """过磅导入—计价—凭据—应付—付款—差额处置的全部业务规则。"""

    DOC = DOC_NAME

    # ---- 读取 -----------------------------------------------------------------

    def _load(self, db) -> dict[str, Any]:
        return Store.read_doc(db, self.DOC, empty_doc())

    def state(self) -> dict[str, Any]:
        with closing_connect() as db:
            doc = self._load(db)
        return self._public_state(doc)

    def _public_state(self, doc: dict[str, Any]) -> dict[str, Any]:
        current_lines = [v for v in doc["line_versions"] if v.get("is_current")]
        return {
            "ok": True,
            "doc": doc,
            "summary": {
                "supplier_count": len(doc["suppliers"]),
                "batch_count": len(doc["batches"]),
                "current_line_count": len(current_lines),
                "voucher_count": len(doc["vouchers"]),
                "payable_count": len(doc["payables"]),
                "payment_count": len(doc["payments"]),
                "credit_count": len(doc["credits"]),
                "refund_count": len(doc["refunds"]),
                "offset_count": len(doc["offsets"]),
                "current_weight_kg": kg_value(
                    sum(D(str(v.get("weight_kg") or 0)) for v in current_lines)
                ),
                "reported_amount": money(sum(D(str(p.get("reported_amount") or 0)) for p in doc["payables"])),
                "paid_amount": money(sum(D(str(p.get("paid_amount") or 0)) for p in doc["payables"])),
                "open_credit_amount": money(
                    sum(D(str(c.get("amount") or 0)) - D(str(c.get("consumed") or 0))
                        for c in doc["credits"] if c["state"] not in ("已退款", "已抵扣"))
                ),
            },
        }

    def list_suppliers(self) -> list[dict[str, Any]]:
        with closing_connect() as db:
            doc = self._load(db)
        return doc["suppliers"]

    def supplier_page(self, supplier: str) -> dict[str, Any]:
        supplier = clean_text(supplier)
        if not supplier:
            raise DomainError("请提供供应商名称")
        with closing_connect() as db:
            doc = self._load(db)
        payables = [p for p in doc["payables"] if p["supplier"] == supplier]
        payable_nos = {p["payable_no"] for p in payables}
        payments = [p for p in doc["payments"] if p["payable_no"] in payable_nos]
        credits = [c for c in doc["credits"] if c["supplier"] == supplier]
        refunds = [r for r in doc["refunds"] if r["supplier"] == supplier]
        offsets = [o for o in doc["offsets"] if o["supplier"] == supplier]
        guidance = self._guidance(doc, supplier, payables, payments, credits)
        next_payable = self._next_payable(payables)
        return {
            "ok": True,
            "supplier": supplier,
            "payables": sorted(payables, key=lambda p: p["created_at"]),
            "payments": sorted(payments, key=lambda p: p["created_at"]),
            "credits": sorted(credits, key=lambda c: c["created_at"]),
            "refunds": sorted(refunds, key=lambda r: r["created_at"]),
            "offsets": sorted(offsets, key=lambda o: o["created_at"]),
            "next_payable": next_payable,
            "guidance": guidance,
            "totals": {
                "reported": money(sum(D(str(p["reported_amount"])) for p in payables)),
                "paid": money(sum(D(str(p.get("paid_amount") or 0)) for p in payables)),
                "offset": money(sum(D(str(p.get("offset_amount") or 0)) for p in payables)),
                "due": money(sum(self._payable_due(p) for p in payables)),
                "credit_open": money(
                    sum(D(str(c["amount"])) - D(str(c.get("consumed") or 0))
                        for c in credits if c["state"] not in ("已退款", "已抵扣"))
                ),
            },
        }

    @staticmethod
    def _payable_due(p: dict[str, Any]) -> Decimal:
        return max(
            D("0"),
            D(str(p["reported_amount"]))
            - D(str(p.get("paid_amount") or 0))
            - D(str(p.get("offset_amount") or 0)),
        )

    def _next_payable(self, payables: list[dict[str, Any]]) -> dict[str, Any] | None:
        open_ones = [p for p in payables if self._payable_due(p) > D("0.005")]
        if not open_ones:
            return None
        return sorted(open_ones, key=lambda p: (p["created_at"], p["payable_no"]))[0]

    def _guidance(self, doc, supplier, payables, payments, credits) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        for pay in payments:
            if pay["status"] in ("在途", "已中断"):
                verified = pay.get("bank_verification")
                if not verified:
                    items.append({
                        "actor": "财务",
                        "action": f"先凭原付款号 {pay['payment_no']} 向银行核实扣款",
                        "detail": f"付款 {pay['payment_no']}（{pay['amount']} 元，应付 {pay['payable_no']}）"
                                  f"状态为「{pay['status']}」；中断恢复必须先核实原付款号，不能另起付款。",
                        "testid": f"guide-verify-{pay['payment_no']}",
                    })
                elif verified.get("bank_status") != "deducted":
                    items.append({
                        "actor": "财务",
                        "action": f"按 {pay['payment_no']} 的银行核实结果恢复付款",
                        "detail": f"银行状态：{verified.get('bank_status')}；尚未确认实扣，更正差额不得记为退款。",
                        "testid": f"guide-resume-{pay['payment_no']}",
                    })
        for credit in credits:
            if credit["state"] == "待银行核实":
                items.append({
                    "actor": "财务",
                    "action": f"凭原付款号 {credit.get('original_payment_no') or '（见更正记录）'} 核实银行扣款",
                    "detail": f"{credit['slip_no']}#{credit['line_no']} 更正差额 {credit['amount']} 元尚在途，"
                              "凭更正不能把差额记成退款事实；银行实扣结转后再办理退款或抵扣。",
                    "testid": f"guide-credit-bank-{credit['credit_no']}",
                })
            elif credit["state"] == "待核实":
                items.append({
                    "actor": "成本核算 / 财务",
                    "action": f"用过磅入账凭据复核 {credit['slip_no']}#{credit['line_no']} 的 "
                              f"{credit.get('delta_kg')}kg 更正与 {credit['amount']} 元差额",
                    "detail": f"原凭据 {credit.get('original_voucher_no')}、更正凭据 {credit.get('correction_voucher_no')}、"
                              f"原付款号 {credit.get('original_payment_no')} 由成本核算复核凭据、财务向银行核实扣款后，"
                              "再办理原路退款或同供应商抵扣。",
                    "testid": f"guide-credit-check-{credit['credit_no']}",
                })
            elif credit["state"] == "可处置":
                items.append({
                    "actor": "财务 + 供应商",
                    "action": f"处置溢付 {credit['amount']} 元：原路退款，或双方确认后抵扣同供应商下一张应付",
                    "detail": "该额度仅限本供应商；选择抵扣时必须指定本供应商未结清应付并完成双方确认。",
                    "testid": f"guide-credit-dispose-{credit['credit_no']}",
                })
        nxt = self._next_payable(payables)
        if nxt is not None:
            items.append({
                "actor": "财务",
                "action": f"下一笔继续付款：应付单 {nxt['payable_no']}（{nxt['slip_no']}#{nxt['line_no']}，"
                          f"待付 {money(self._payable_due(nxt))} 元）",
                "detail": "已按更正后口径结算的磅单行不得重复付款；优先支付本供应商下一张待付应付。",
                "testid": f"guide-next-pay-{nxt['payable_no']}",
            })
        return items

    # ---- 导入 -----------------------------------------------------------------

    def import_file(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
        content: str | None = None,
        filename: str = "",
        operator: str = "仓管",
        source: str = "文件导入",
    ) -> dict[str, Any]:
        if rows is None:
            if content is None:
                raise DomainError("请提供交接文件内容 content 或结构化行 rows")
            rows = rows_from_csv(content)
        if not isinstance(rows, list) or not rows:
            raise DomainError("交接文件没有可导入的数据行（请使用含表头的 CSV：磅单号,行号,供应商,重量,单位,单价…）")

        with store.transaction() as db:
            doc = self._load(db)
            doc["seq"] += 1
            batch_no = f"IMP-{datetime.now():%Y%m%d%H%M%S}-{doc['seq']:04d}"
            batch = {
                "batch_no": batch_no,
                "filename": filename or "供应商交接文件",
                "source": source,
                "operator": operator or "仓管",
                "imported_at": now_str(),
                "total": len(rows),
                "accepted": 0, "duplicate": 0, "corrected": 0, "rejected": 0,
                "unpriced": 0,
                "results": [],
            }
            cost_rows = Store.read(db, COST_MODULE)
            purchase_rows = Store.read(db, PURCHASE_MODULE)

            results: list[dict[str, Any]] = []
            measured_kg = D("0")
            for index, raw in enumerate(rows, start=1):
                if not isinstance(raw, dict):
                    results.append(self._reject_result(index, None, f"第 {index} 行不是有效数据行"))
                    batch["rejected"] += 1
                    continue
                result = self._import_one_row(
                    db, doc, batch, cost_rows, purchase_rows,
                    raw=raw, index=index, batch_no=batch_no,
                    filename=batch["filename"], operator=operator or "仓管",
                )
                results.append(result)
                if result.get("weight_kg") is not None:
                    measured_kg += D(str(result["weight_kg"]))
                outcome = result["outcome"]
                if outcome in ("accepted", "duplicate", "corrected", "rejected", "unpriced"):
                    batch[outcome] += 1

            batch["results"] = results
            doc["batches"].append(batch)
            Store.write_module(db, COST_MODULE, cost_rows)
            Store.write_module(db, PURCHASE_MODULE, purchase_rows)
            Store.write_doc(db, self.DOC, doc)

        return {
            "message": (
                f"交接文件「{batch['filename']}」导入完成：共 {batch['total']} 行，"
                f"计价入账 {batch['accepted']} 行，更正 {batch['corrected']} 行，"
                f"重复忽略 {batch['duplicate']} 行，缺单价登记 {batch['unpriced']} 行，"
                f"无法计价/拒绝 {batch['rejected']} 行；有效度量合计 {kg_value(measured_kg)} kg。"
            ),
            "batch": {k: v for k, v in batch.items() if k != "results"},
            "results": results,
            "totals": {"measured_weight_kg": kg_value(measured_kg)},
        }

    def _reject_result(self, index: int, fields: dict | None, message: str) -> dict[str, Any]:
        slip = clean_text((fields or {}).get("slip_no")) or "—"
        line = clean_text((fields or {}).get("line_no")) or str(index)
        return {
            "outcome": "rejected",
            "status": "不予计价",
            "line_key": f"{slip}#{line}",
            "file_row": index,
            "slip_no": slip if slip != "—" else None,
            "line_no": line,
            "raw_weight": clean_text((fields or {}).get("weight")) or None,
            "weight_kg": None,
            "unit": None,
            "price_per_kg": None,
            "amount": None,
            "voucher_no": None,
            "payable_no": None,
            "credit_no": None,
            "message": f"第 {index} 行（{slip}#{line}）：{message}",
        }

    def _ensure_supplier(self, doc: dict, supplier: str) -> dict[str, Any]:
        for item in doc["suppliers"]:
            if item["name"] == supplier:
                return item
        code = f"SUP-{len(doc['suppliers']) + 1:03d}"
        item = {"code": code, "name": supplier, "created_at": now_str()}
        doc["suppliers"].append(item)
        return item

    def _next_seq_id(self, doc: dict, prefix: str) -> str:
        doc["seq"] += 1
        return f"{prefix}-{doc['seq']:05d}"

    @staticmethod
    def _unique_no(existing: set[str], base: str) -> str:
        if base not in existing:
            return base
        i = 2
        while f"{base}-{i}" in existing:
            i += 1
        return f"{base}-{i}"

    def _import_one_row(
        self, db, doc, batch, cost_rows, purchase_rows, *,
        raw: dict[str, Any], index: int, batch_no: str, filename: str, operator: str,
    ) -> dict[str, Any]:
        fields = normalize_row(raw)
        slip = clean_text(fields.get("slip_no"))
        line_no = clean_text(fields.get("line_no")) or "1"
        supplier = clean_text(fields.get("supplier"))
        feed_type = clean_text(fields.get("feed_type")) or "未注明饲料"
        truck = clean_text(fields.get("truck"))
        weigh_date = clean_text(fields.get("date")) or today_str()
        row_operator = clean_text(fields.get("operator")) or operator
        remark = clean_text(fields.get("remark"))

        if not slip:
            return self._reject_result(index, fields, "缺少磅单号，无法归属磅单与行次")
        if not supplier:
            return self._reject_result(index, fields, f"磅单 {slip}#{line_no} 缺少供应商，无法确定应付归属")

        kg, unit_used, error = parse_measure(fields.get("weight"), fields.get("unit"))
        raw_weight_text = clean_text(fields.get("weight")) or clean_text(fields.get("unit"))
        if error is not None or kg is None:
            result = self._reject_result(index, {**fields, "slip_no": slip, "line_no": line_no}, error)
            result["raw_weight"] = raw_weight_text
            return result

        price = parse_price(fields.get("price"))
        self._ensure_supplier(doc, supplier)
        identity = f"{supplier}｜{slip}｜{line_no}"
        line_key = f"{slip}#{line_no}"
        current = next(
            (v for v in doc["line_versions"] if v["identity_key"] == identity and v.get("is_current")),
            None,
        )
        existing_payable_nos = {p["payable_no"] for p in doc["payables"]}
        now = now_str()

        # 缺单价：重量仍登记为当前行，但不生成凭据/应付/台账。
        if price is None:
            if current is None:
                version_id = self._next_seq_id(doc, "WL")
                doc["line_versions"].append({
                    "id": version_id, "identity_key": identity, "slip_no": slip,
                    "line_no": str(line_no), "supplier": supplier, "feed_type": feed_type,
                    "truck": truck, "weigh_date": weigh_date, "operator": row_operator,
                    "raw_weight": raw_weight_text, "unit": unit_used,
                    "weight_kg": kg_value(kg), "price_per_kg": None, "amount": None,
                    "version": 1, "is_current": True, "kind": "original",
                    "correction_of_id": None, "delta_kg": None, "delta_amount": None,
                    "batch_no": batch_no, "source_file": filename, "uploaded_at": now,
                    "remark": remark,
                })
            result = {
                "outcome": "unpriced", "status": "重量已登记·缺单价", "line_key": line_key,
                "file_row": index, "slip_no": slip, "line_no": str(line_no), "supplier": supplier,
                "raw_weight": raw_weight_text, "weight_kg": kg_value(kg), "unit": unit_used,
                "price_per_kg": None, "amount": None,
                "voucher_no": None, "payable_no": None,
                "message": f"{line_key} 实重 {kg_value(kg)}kg 已登记，但缺少单价，不能生成计价凭据与应付",
            }
            return result

        amount = money(kg * price)

        # ---- 重复上传：同身份同度量 → 幂等返回，绝不新增应付 --------------------
        if current is not None and D(str(current["weight_kg"])) == kg:
            payable = next((p for p in doc["payables"] if p["payable_no"] == current["payable_no"]), None)
            return {
                "outcome": "duplicate", "status": "重复上传·已忽略", "line_key": line_key,
                "file_row": index, "slip_no": slip, "line_no": str(line_no), "supplier": supplier,
                "raw_weight": raw_weight_text, "weight_kg": kg_value(kg), "unit": unit_used,
                "price_per_kg": float(price), "amount": amount,
                "voucher_no": current["voucher_no"],
                "payable_no": current.get("payable_no"),
                "existing_status": (payable or {}).get("status"),
                "message": (
                    f"同一个磅单行 {line_key} 已按 {current['weight_kg']}kg 入账"
                    f"（凭据 {current['voucher_no']}、应付 {current.get('payable_no')}），"
                    "重复导入不新增应付、不增加应付款"
                ),
            }

        # ---- 首次导入：原始行 → 凭据 + 应付 + 成本/采购台账 -------------------
        if current is None:
            version_id = self._next_seq_id(doc, "WL")
            voucher_no = f"VCH-{slip}-{line_no}-v1"
            payable_no = self._unique_no(existing_payable_nos, f"AP-{slip}-{line_no}")
            version = {
                "id": version_id, "identity_key": identity, "slip_no": slip,
                "line_no": str(line_no), "supplier": supplier, "feed_type": feed_type,
                "truck": truck, "weigh_date": weigh_date, "operator": row_operator,
                "raw_weight": raw_weight_text, "unit": unit_used,
                "weight_kg": kg_value(kg), "price_per_kg": float(price), "amount": amount,
                "version": 1, "is_current": True, "kind": "original",
                "correction_of_id": None, "delta_kg": None, "delta_amount": None,
                "voucher_no": voucher_no, "payable_no": payable_no,
                "batch_no": batch_no, "source_file": filename, "uploaded_at": now, "remark": remark,
            }
            doc["line_versions"].append(version)
            doc["vouchers"].append(self._voucher_record(
                voucher_no=voucher_no, kind="weighing", version=version,
                amount=amount, batch_no=batch_no, operator=row_operator, now=now,
                original_voucher_no=None, delta_kg=None, delta_amount=None,
            ))
            payable = {
                "payable_no": payable_no, "identity_key": identity,
                "supplier": supplier, "slip_no": slip, "line_no": str(line_no),
                "feed_type": feed_type, "truck": truck,
                "price_per_kg": float(price), "currency": "CNY",
                "original_weight_kg": kg_value(kg), "current_weight_kg": kg_value(kg),
                "original_amount": amount, "reported_amount": amount,
                "paid_amount": 0.0, "offset_amount": 0.0,
                "status": "待付款", "opened": False, "opened_at": None, "opened_by": None,
                "voucher_no": voucher_no, "original_voucher_no": voucher_no,
                "correction": None, "payment_nos": [],
                "cost_entry_ids": [], "feed_purchase_id": None,
                "supplementary_of": None,
                "created_at": now, "updated_at": now, "created_batch": batch_no,
            }
            doc["payables"].append(payable)
            cost_id = self._append_cost_entry(
                cost_rows, date=weigh_date, operator=row_operator, slip=slip,
                line_no=str(line_no), supplier=supplier, feed_type=feed_type,
                kg=kg_value(kg), price=float(price), amount=amount, voucher_no=voucher_no,
                wl_id=version_id, payable_no=payable_no, kind="weighing",
            )
            fp_id = self._append_purchase_row(
                purchase_rows, date=weigh_date, operator=row_operator, slip=slip,
                line_no=str(line_no), supplier=supplier, feed_type=feed_type,
                kg=kg_value(kg), price=float(price), voucher_no=voucher_no,
                wl_id=version_id, payable_no=payable_no,
            )
            payable["cost_entry_ids"].append(cost_id)
            payable["feed_purchase_id"] = fp_id
            return {
                "outcome": "accepted", "status": "已计价入账", "line_key": line_key,
                "file_row": index, "slip_no": slip, "line_no": str(line_no), "supplier": supplier,
                "feed_type": feed_type, "raw_weight": raw_weight_text,
                "weight_kg": kg_value(kg), "unit": unit_used,
                "price_per_kg": float(price), "amount": amount,
                "voucher_no": voucher_no, "payable_no": payable_no,
                "cost_entry_id": cost_id, "feed_purchase_id": fp_id,
                "message": (
                    f"{line_key} 按每行实际度量 {kg_value(kg)}kg（{raw_weight_text}）× "
                    f"{float(price)}元/kg 计价 {amount:.2f} 元；已生成过磅入账凭据 {voucher_no}、"
                    f"应付单 {payable_no} 并同步成本核算台账"
                ),
            }

        # ---- 更正：同身份不同重量 → 新版本/更正凭据，可追溯到原行 ---------------
        return self._apply_correction(
            doc=doc, cost_rows=cost_rows, purchase_rows=purchase_rows,
            current=current, new_kg=kg, new_price=price, new_amount=amount,
            raw_weight_text=raw_weight_text, unit_used=unit_used,
            index=index, batch_no=batch_no, filename=filename,
            operator=row_operator, weigh_date=weigh_date, now=now,
            remark=remark,
        )

    def _voucher_record(self, *, voucher_no, kind, version, amount, batch_no,
                        operator, now, original_voucher_no, delta_kg, delta_amount):
        return {
            "voucher_no": voucher_no, "kind": kind,
            "line_version_id": version["id"], "identity_key": version["identity_key"],
            "slip_no": version["slip_no"], "line_no": version["line_no"],
            "supplier": version["supplier"], "feed_type": version["feed_type"],
            "weight_kg": version["weight_kg"], "price_per_kg": version.get("price_per_kg"),
            "amount": amount, "currency": "CNY",
            "original_voucher_no": original_voucher_no,
            "delta_kg": delta_kg, "delta_amount": delta_amount,
            "batch_no": batch_no, "issued_at": now, "issued_by": operator,
            "review_status": "未复核", "reviewed_by": None, "reviewed_at": None, "review_note": None,
        }

    def _append_cost_entry(self, cost_rows, *, date, operator, slip, line_no, supplier,
                           feed_type, kg, price, amount, voucher_no, wl_id, payable_no,
                           kind, delta_note=""):
        cost_id = max((int(r.get("id", 0)) for r in cost_rows), default=0) + 1
        if kind == "correction":
            subject = "饲料采购-过磅更正"
            note = (f"过磅更正凭据 {voucher_no}：{supplier} {feed_type} {slip}#第{line_no}行 "
                    f"重量更正差额 {kg}kg，金额差额 {money(amount)} 元。{delta_note}")
            tags = {"调整类型": "过磅更正", "更正凭据号": voucher_no}
        else:
            subject = "饲料采购-过磅计价"
            note = (f"过磅入账凭据 {voucher_no}：{supplier} {feed_type} {slip}#第{line_no}行 "
                    f"实收 {kg}kg×{price}元/kg，按实收量报应付 {money(amount)} 元")
            tags = {"调整类型": "过磅计价"}
        row = {
            "id": cost_id, "status": "已确认", "pending": False, "abnormal": False,
            "科目名称": subject, "费用类型": "直接成本", "金额": money(amount),
            "发生日期": date, "经办人": operator, "所属批次": slip,
            "备注": note,
            "来源": "过磅计价同步", "过磅凭据号": voucher_no, "磅单号": slip,
            "磅单行号": str(line_no),
            "weighing_line_id": wl_id, "payable_no": payable_no,
            **tags,
        }
        cost_rows.append(row)
        return cost_id

    def _append_purchase_row(self, purchase_rows, *, date, operator, slip, line_no,
                             supplier, feed_type, kg, price, voucher_no, wl_id, payable_no):
        fp_id = max((int(r.get("id", 0)) for r in purchase_rows), default=0) + 1
        purchase_rows.append({
            "id": fp_id, "status": "已确认", "pending": False, "abnormal": False,
            "采购日期": date, "供应商": supplier, "饲料类型": feed_type,
            "数量": kg, "单价": f"{price}元/kg", "质检报告": voucher_no,
            "经办人": operator,
            "来源": "过磅清单导入", "过磅单号": slip, "磅单行号": str(line_no),
            "实测重量kg": kg, "过磅凭据号": voucher_no,
            "weighing_line_id": wl_id, "payable_no": payable_no,
            "备注": f"过磅清单 {slip} 第{line_no}行实际到货 {kg}kg",
        })
        return fp_id

    def _apply_correction(self, *, doc, cost_rows, purchase_rows, current, new_kg,
                          new_price, new_amount, raw_weight_text, unit_used, index,
                          batch_no, filename, operator, weigh_date, now, remark):
        slip = current["slip_no"]
        line_no = current["line_no"]
        line_key = f"{slip}#{line_no}"
        old_kg = D(str(current["weight_kg"]))
        old_amount = D(str(current["amount"]))
        new_amount = D(str(new_amount))
        delta_kg = new_kg - old_kg
        delta_amount = new_amount - old_amount
        new_version_no = int(current["version"]) + 1
        version_id = self._next_seq_id(doc, "WL")
        correction_voucher_no = f"VCH-{slip}-{line_no}-v{new_version_no}"
        old_voucher_no = current["voucher_no"]

        current["is_current"] = False
        current["superseded_by"] = version_id
        new_version = {
            "id": version_id, "identity_key": current["identity_key"],
            "slip_no": slip, "line_no": str(line_no), "supplier": current["supplier"],
            "feed_type": current["feed_type"], "truck": current.get("truck"),
            "weigh_date": weigh_date, "operator": operator,
            "raw_weight": raw_weight_text, "unit": unit_used,
            "weight_kg": kg_value(new_kg), "price_per_kg": float(new_price),
            "amount": money(new_amount),
            "version": new_version_no, "is_current": True, "kind": "correction",
            "correction_of_id": current["id"],
            "delta_kg": kg_value(delta_kg), "delta_amount": money(delta_amount),
            "voucher_no": correction_voucher_no, "payable_no": current["payable_no"],
            "batch_no": batch_no, "source_file": filename, "uploaded_at": now, "remark": remark,
        }
        doc["line_versions"].append(new_version)
        doc["vouchers"].append(self._voucher_record(
            voucher_no=correction_voucher_no, kind="correction", version=new_version,
            amount=money(new_amount), batch_no=batch_no, operator=operator, now=now,
            original_voucher_no=old_voucher_no,
            delta_kg=kg_value(delta_kg), delta_amount=money(delta_amount),
        ))

        payable = next((p for p in doc["payables"] if p["payable_no"] == current["payable_no"]), None)
        if payable is None:  # 理论上不会发生
            raise DomainError(f"更正失败：找不到 {line_key} 对应的应付单")

        confirmed_paid = D(str(payable.get("paid_amount") or 0))
        reported = D(str(payable["reported_amount"]))
        bank_settled = confirmed_paid >= reported - D("0.005")
        latest_payment = self._latest_payment_for(doc, payable["payable_no"])
        pending_payment_no = (
            latest_payment["payment_no"]
            if latest_payment and latest_payment["status"] in ("在途", "已中断")
            else None
        )

        correction_info = {
            "correction_id": version_id,
            "correction_voucher_no": correction_voucher_no,
            "original_voucher_no": old_voucher_no,
            "from_weight_kg": current["weight_kg"], "to_weight_kg": new_version["weight_kg"],
            "delta_kg": new_version["delta_kg"],
            "from_amount": money(old_amount), "to_amount": money(new_amount),
            "delta_amount": money(delta_amount),
            "batch_no": batch_no, "posted_at": now, "operator": operator,
        }

        # 成本台账永远登记更正差额（红冲/补记），供成本核算凭凭据复核。
        self._append_cost_entry(
            cost_rows, date=weigh_date, operator=operator, slip=slip,
            line_no=line_no, supplier=current["supplier"], feed_type=current["feed_type"],
            kg=new_version["delta_kg"], price=float(new_price),
            amount=money(delta_amount), voucher_no=correction_voucher_no,
            wl_id=version_id, payable_no=payable["payable_no"], kind="correction",
            delta_note=f"原 {current['weight_kg']}kg 更正为 {new_version['weight_kg']}kg",
        )

        credit_no = None
        supplementary_no = None
        if bank_settled:
            # 已银行实扣结清：应付金额锁定，绝不悄悄改写；差额转为溢付事项。
            correction_info["handling"] = "paid_locked"
            payable["correction"] = correction_info
            payable["updated_at"] = now
            if delta_amount < 0:
                credit = self._create_credit(
                    doc, slip=slip, line_no=line_no, supplier=current["supplier"],
                    delta_kg=new_version["delta_kg"], amount=money(-delta_amount),
                    correction_voucher_no=correction_voucher_no,
                    original_voucher_no=old_voucher_no,
                    original_payment_no=self._confirmed_payment_no(doc, payable["payable_no"]),
                    state="待核实", cash_confirmed=True, now=now, operator=operator,
                    correction_id=version_id,
                )
                credit_no = credit["credit_no"]
            elif delta_amount > 0:
                supplementary_no = self._create_supplementary_payable(
                    doc, purchase_rows=None, cost_rows=cost_rows,
                    parent=payable, version=new_version, delta_amount=delta_amount,
                    correction_voucher_no=correction_voucher_no, now=now, operator=operator,
                    weigh_date=weigh_date,
                )
        else:
            # 尚未银行确认结清：同一应付单按更正后实重修订（只有一笔应付，不存在 350/300 两笔）。
            correction_info["handling"] = "revised_payable" if not pending_payment_no else "in_transit_pending"
            payable["current_weight_kg"] = new_version["weight_kg"]
            payable["price_per_kg"] = float(new_price)
            payable["reported_amount"] = money(new_amount)
            payable["voucher_no"] = correction_voucher_no
            payable["correction"] = correction_info
            payable["updated_at"] = now
            if payable["status"] == "待付款":
                payable["status"] = "待付款"
            # 同步镜像采购记录（未付款，可按实收量更正），不新增采购行。
            fp_id = payable.get("feed_purchase_id")
            if fp_id is not None:
                fp_row = next((r for r in purchase_rows if r.get("id") == fp_id), None)
                if fp_row is not None:
                    fp_row["数量"] = new_version["weight_kg"]
                    fp_row["单价"] = f"{float(new_price)}元/kg"
                    fp_row["实测重量kg"] = new_version["weight_kg"]
                    fp_row["过磅凭据号"] = correction_voucher_no
                    fp_row["备注"] = (
                        f"过磅清单 {slip} 第{line_no}行：原 {current['weight_kg']}kg "
                        f"已于 {now} 更正为 {new_version['weight_kg']}kg"
                        f"（更正凭据 {correction_voucher_no}）"
                    )
            if delta_amount < 0:
                # 在途付款未核实前，差额只是「待银行核实」事项，不是退款事实。
                credit = self._create_credit(
                    doc, slip=slip, line_no=line_no, supplier=current["supplier"],
                    delta_kg=new_version["delta_kg"], amount=money(-delta_amount),
                    correction_voucher_no=correction_voucher_no,
                    original_voucher_no=old_voucher_no,
                    original_payment_no=pending_payment_no,
                    state="待银行核实", cash_confirmed=False, now=now, operator=operator,
                    correction_id=version_id,
                )
                credit_no = credit["credit_no"]
            elif delta_amount > 0:
                # 应付已直接上调；成本补记已在上方完成。
                pass

        if bank_settled and delta_amount < 0:
            message = (
                f"{line_key} 更正：{current['weight_kg']}kg→{new_version['weight_kg']}kg"
                f"（{new_version['delta_kg']:g}kg），差额 {money(delta_amount)} 元；"
                f"原应付 {payable['payable_no']} 已银行扣款 {payable.get('paid_amount')} 元，"
                "金额锁定不改写；已生成溢付事项 "
                f"{credit_no}（100 元级差额），须凭原凭据与付款号核实后办理原路退款或同供应商抵扣"
            )
        elif credit_no:
            message = (
                f"{line_key} 更正：{current['weight_kg']}kg→{new_version['weight_kg']}kg"
                f"（{new_version['delta_kg']:g}kg），差额 {money(delta_amount)} 元；"
                f"应付单 {payable['payable_no']} 已按更正后 {money(new_amount)} 元保留唯一一笔；"
                f"差额事项 {credit_no} 待原付款号银行核实后才可办理退款/抵扣"
            )
        elif supplementary_no:
            message = (
                f"{line_key} 更正增重 {new_version['delta_kg']:g}kg，差额 {money(delta_amount)} 元；"
                f"原已付应付保持锁定，另生成补价应付 {supplementary_no}"
            )
        else:
            message = (
                f"{line_key} 更正为 {new_version['weight_kg']}kg，应付 {payable['payable_no']} "
                f"已按更正后金额 {money(new_amount)} 元修订，全程仅一笔应付"
            )

        return {
            "outcome": "corrected", "status": "已更正·可追溯", "line_key": line_key,
            "file_row": index, "slip_no": slip, "line_no": str(line_no),
            "supplier": current["supplier"], "feed_type": current["feed_type"],
            "raw_weight": raw_weight_text, "weight_kg": new_version["weight_kg"],
            "previous_weight_kg": current["weight_kg"],
            "delta_kg": new_version["delta_kg"], "unit": unit_used,
            "price_per_kg": float(new_price), "amount": money(new_amount),
            "previous_amount": money(old_amount), "delta_amount": money(delta_amount),
            "voucher_no": correction_voucher_no, "original_voucher_no": old_voucher_no,
            "payable_no": payable["payable_no"], "credit_no": credit_no,
            "supplementary_payable_no": supplementary_no,
            "handling": correction_info["handling"],
            "message": message,
        }

    def _create_credit(self, doc, *, slip, line_no, supplier, delta_kg, amount,
                       correction_voucher_no, original_voucher_no, original_payment_no,
                       state, cash_confirmed, now, operator, correction_id):
        existing = {c["credit_no"] for c in doc["credits"]}
        credit_no = self._unique_no(existing, f"CR-{slip}-{line_no}")
        credit = {
            "credit_no": credit_no,
            "supplier": supplier, "slip_no": slip, "line_no": str(line_no),
            "identity_key": f"{supplier}｜{slip}｜{line_no}",
            "kind": "overpayment",
            "amount": money(amount), "consumed": 0.0,
            "delta_kg": delta_kg,
            "correction_id": correction_id,
            "correction_voucher_no": correction_voucher_no,
            "original_voucher_no": original_voucher_no,
            "original_payment_no": original_payment_no,
            "state": state, "cash_confirmed": cash_confirmed,
            "verification": None, "refund": None, "offset_agreement_no": None,
            "created_at": now, "created_by": operator,
            "history": [{"at": now, "action": "更正生成差额事项", "by": operator,
                         "detail": f"差额 {money(amount)} 元，状态 {state}"}],
        }
        doc["credits"].append(credit)
        return credit

    def _create_supplementary_payable(self, doc, *, purchase_rows, cost_rows, parent,
                                      version, delta_amount, correction_voucher_no,
                                      now, operator, weigh_date):
        doc["seq"] += 1
        pno = f"AP-{parent['slip_no']}-{parent['line_no']}-补{doc['seq']:03d}"
        payable = {
            "payable_no": pno, "identity_key": parent["identity_key"],
            "supplier": parent["supplier"], "slip_no": parent["slip_no"],
            "line_no": parent["line_no"], "feed_type": parent["feed_type"],
            "truck": parent.get("truck"), "price_per_kg": version["price_per_kg"],
            "currency": "CNY",
            "original_weight_kg": version["delta_kg"], "current_weight_kg": version["delta_kg"],
            "original_amount": money(delta_amount), "reported_amount": money(delta_amount),
            "paid_amount": 0.0, "offset_amount": 0.0, "status": "待付款",
            "opened": False, "opened_at": None, "opened_by": None,
            "voucher_no": correction_voucher_no,
            "original_voucher_no": parent["original_voucher_no"],
            "correction": None, "payment_nos": [], "cost_entry_ids": [],
            "feed_purchase_id": None, "supplementary_of": parent["payable_no"],
            "created_at": now, "updated_at": now, "created_batch": version.get("batch_no"),
        }
        doc["payables"].append(payable)
        cost_id = self._append_cost_entry(
            cost_rows, date=weigh_date, operator=operator, slip=parent["slip_no"],
            line_no=parent["line_no"], supplier=parent["supplier"],
            feed_type=parent["feed_type"],
            kg=version["delta_kg"], price=version["price_per_kg"] or 0,
            amount=money(delta_amount), voucher_no=correction_voucher_no,
            wl_id=version["id"], payable_no=pno, kind="weighing",
            delta_note="更正增重补价",
        )
        payable["cost_entry_ids"].append(cost_id)
        return pno

    # ---- 应付单与付款 ---------------------------------------------------------

    def open_payable(self, payable_no: str, operator: str = "财务") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            payable = self._find_payable(doc, payable_no)
            payable["opened"] = True
            payable["opened_at"] = now_str()
            payable["opened_by"] = operator
            payable["updated_at"] = now_str()
            Store.write_doc(db, self.DOC, doc)
            return {"payable": payable, "message": f"应付单 {payable_no} 已在财务付款页打开"}

    def create_payment(self, *, payable_no: str, payment_no: str | None = None,
                       amount: float | None = None, operator: str = "财务",
                       note: str = "") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            payable = self._find_payable(doc, payable_no)
            due = self._payable_due(payable)
            if due <= D("0.005"):
                raise DomainError(f"应付单 {payable_no} 已结清，不能重复发起付款")
            active = [p for p in doc["payments"]
                      if p["payable_no"] == payable_no and p["status"] in ("在途", "已中断")]
            if active:
                raise DomainError(
                    f"应付单 {payable_no} 已有未完成付款 {active[0]['payment_no']}"
                    "（状态：" + active[0]["status"] + "）；中断恢复须先凭原付款号银行核实，不能重复发起"
                )
            pay_amount = D(str(amount)) if amount is not None else due
            if pay_amount <= 0 or pay_amount > due + D("0.005"):
                raise DomainError(f"付款金额 {pay_amount} 超出应付单 {payable_no} 待付 {money(due)} 元")

            if payment_no:
                pno = clean_text(payment_no)
                if any(p["payment_no"] == pno for p in doc["payments"]):
                    raise DomainError(f"付款号 {pno} 已存在，付款号必须唯一")
            else:
                doc["seq"] += 1
                pno = f"PAY-{datetime.now():%Y%m%d}-{doc['seq']:04d}"
            now = now_str()
            payment = {
                "payment_no": pno, "payable_no": payable_no,
                "supplier": payable["supplier"], "slip_no": payable["slip_no"],
                "line_no": payable["line_no"], "amount": money(pay_amount),
                "status": "在途", "channel": "银行转账（模拟银行通道）",
                "created_at": now, "created_by": operator, "note": note,
                "bank_verification": None, "settled_at": None,
                "history": [{"at": now, "action": "发起付款", "by": operator,
                             "detail": f"付款 {money(pay_amount)} 元至 {payable['supplier']}"}],
            }
            doc["payments"].append(payment)
            payable["payment_nos"].append(pno)
            if payable["status"] == "待付款":
                payable["status"] = "付款中"
            payable["updated_at"] = now
            doc["bank_events"].append({
                "event_id": f"BE-{len(doc['bank_events']) + 1:05d}",
                "ref_no": pno, "kind": "payment", "status": "processing",
                "amount": money(pay_amount), "bank_reference": None,
                "at": now, "note": "付款指令已送达银行，等待实际扣款（模拟银行台账）",
            })
            Store.write_doc(db, self.DOC, doc)
            return {"payment": payment,
                    "message": f"付款 {pno} 已发起，金额 {money(pay_amount)} 元，状态「在途」；"
                               "中断恢复或到账核实均凭此原付款号向银行查询"}

    def interrupt_payment(self, payment_no: str, reason: str = "银行通道中断") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            payment = self._find_payment(doc, payment_no)
            if payment["status"] not in ("在途",):
                raise DomainError(f"付款 {payment_no} 当前状态为「{payment['status']}」，不能标记中断")
            payment["status"] = "已中断"
            payment["history"].append({"at": now_str(), "action": "付款中断", "by": "财务",
                                       "detail": reason or "银行通道中断"})
            Store.write_doc(db, self.DOC, doc)
            return {"payment": payment,
                    "message": f"付款 {payment_no} 已标记中断；恢复前必须先凭原付款号 {payment_no} 核实扣款"}

    def record_bank_event(self, ref_no: str, status: str, amount: float | None = None,
                          kind: str = "payment", bank_reference: str | None = None,
                          note: str = "银行回单登记（模拟银行侧事实）") -> dict[str, Any]:
        """登记银行侧事件（真实环境对应银行回调/对账单；本系统用它建立扣款/退款事实）。"""
        ref_no = clean_text(ref_no)
        if not ref_no:
            raise DomainError("请提供银行核实用的付款号/退款号 ref_no")
        allowed = {
            "payment": {"processing", "deducted", "failed"},
            "refund": {"processing", "refunded", "failed"},
        }
        if kind not in allowed:
            raise DomainError(f"未知银行事件类型：{kind}")
        if status not in allowed[kind]:
            raise DomainError(f"银行事件状态 {status} 不合法（{kind} 支持 {sorted(allowed[kind])}）")
        with store.transaction() as db:
            doc = self._load(db)
            event_amount = amount
            if event_amount is None:
                if kind == "payment":
                    pay = next((p for p in doc["payments"] if p["payment_no"] == ref_no), None)
                    event_amount = pay["amount"] if pay else None
                else:
                    refund = next((r for r in doc["refunds"] if r["refund_no"] == ref_no), None)
                    event_amount = refund["amount"] if refund else None
            event = {
                "event_id": f"BE-{len(doc['bank_events']) + 1:05d}",
                "ref_no": ref_no, "kind": kind, "status": status,
                "amount": money(event_amount) if event_amount is not None else None,
                "bank_reference": bank_reference or f"BK-{ref_no}-{status.upper()}",
                "at": now_str(), "note": note,
            }
            doc["bank_events"].append(event)
            Store.write_doc(db, self.DOC, doc)
            return {"event": event, "message": f"银行事件已登记：{ref_no} → {status}"
                                               + (f" {event['amount']} 元" if event["amount"] is not None else "")}

    def verify_payment_bank(self, payment_no: str, operator: str = "财务") -> dict[str, Any]:
        """凭原付款号向银行核实：只读取并留痕，不直接改付款/应付状态。"""
        with store.transaction() as db:
            doc = self._load(db)
            payment = self._find_payment(doc, payment_no)
            event = self._latest_bank_event(doc, payment_no, "payment")
            verification = {
                "payment_no": payment_no,
                "bank_status": event["status"] if event else "unknown",
                "deducted_amount": event.get("amount") if event and event["status"] == "deducted" else None,
                "bank_reference": event.get("bank_reference") if event else None,
                "verified_at": now_str(), "verified_by": operator,
            }
            payment["bank_verification"] = verification
            payment["history"].append({
                "at": verification["verified_at"], "action": "银行核实", "by": operator,
                "detail": f"凭付款号 {payment_no} 查询，银行状态 {verification['bank_status']}"
                          + (f"，实扣 {verification['deducted_amount']} 元"
                             if verification["deducted_amount"] is not None else ""),
            })
            Store.write_doc(db, self.DOC, doc)
            if verification["bank_status"] == "deducted":
                message = (f"银行核实：付款号 {payment_no} 已实际扣款 "
                           f"{verification['deducted_amount']} 元（回单 {verification['bank_reference']}）；"
                           "可执行「恢复付款」按核实结果入账")
            elif verification["bank_status"] == "processing":
                message = f"银行核实：付款号 {payment_no} 仍在处理中，尚未确认扣款；更正差额暂不能记为退款事实"
            else:
                message = f"银行核实：付款号 {payment_no} 银行状态为 {verification['bank_status']}（无扣款事实）"
            return {"ok": True, "verification": verification, "payment": payment, "message": message}

    def resume_payment(self, payment_no: str, operator: str = "财务") -> dict[str, Any]:
        """中断恢复：必须先有凭原付款号的银行核实结果，再按核实结果结转。"""
        with store.transaction() as db:
            doc = self._load(db)
            payment = self._find_payment(doc, payment_no)
            if payment["status"] == "已扣款":
                return {"payment": payment, "message": f"付款 {payment_no} 已核实扣款并入账，无需重复恢复"}
            verification = payment.get("bank_verification")
            if not verification:
                raise DomainError(
                    f"付款中断后恢复必须先从原付款号 {payment_no} 向银行核实扣款，"
                    "请先执行「银行核实」，不能直接恢复或另开付款"
                )
            payable = self._find_payable(doc, payment["payable_no"])
            status = verification.get("bank_status")
            now = now_str()
            if status == "deducted":
                payment["status"] = "已扣款"
                payment["settled_at"] = now
                payment["history"].append({"at": now, "action": "恢复付款并入账", "by": operator,
                                           "detail": f"按银行核实实扣 {verification.get('deducted_amount')} 元结转"})
                payable["paid_amount"] = money(D(str(payable.get("paid_amount") or 0)) + D(str(payment["amount"])))
                self._recompute_payable_status(payable)
                payable["updated_at"] = now
                self._reconcile_overpayment(doc, payable, payment)
                message = (f"已凭原付款号 {payment_no} 核实银行实扣 {payment['amount']} 元，"
                           f"付款恢复完成；应付单 {payable['payable_no']} 已按扣款结转")
            elif status == "failed":
                payment["status"] = "扣款失败"
                payment["history"].append({"at": now, "action": "恢复付款", "by": operator,
                                           "detail": "银行核实扣款失败，付款未成立"})
                self._recompute_payable_status(payable)
                message = f"银行核实 {payment_no} 扣款失败，付款未成立；应付单 {payable['payable_no']} 仍为待付"
            else:
                payment["status"] = "在途"
                payment["history"].append({"at": now, "action": "恢复付款", "by": operator,
                                           "detail": f"银行核实状态 {status}，继续等待扣款"})
                message = f"银行尚未确认 {payment_no} 实际扣款（{status}），付款恢复为在途，可稍后再次核实"
            Store.write_doc(db, self.DOC, doc)
            return {"payment": payment, "payable": payable, "message": message}

    def _recompute_payable_status(self, payable: dict[str, Any]) -> None:
        due = self._payable_due(payable)
        settled = D(str(payable.get("paid_amount") or 0)) + D(str(payable.get("offset_amount") or 0))
        reported = D(str(payable["reported_amount"]))
        if settled + D("0.005") >= reported:
            payable["status"] = "已付款" if D(str(payable.get("paid_amount") or 0)) > 0 else "已抵扣"
        elif settled > D("0.005"):
            payable["status"] = "部分付款"
        elif payable.get("payment_nos"):
            active = True  # 有付款单即进入付款中（是否在途由付款单状态细化）
            payable["status"] = "付款中" if active else "待付款"
        else:
            payable["status"] = "待付款"
        if due <= D("0.005") and settled >= reported - D("0.005"):
            payable["status"] = "已结清" if payable.get("offset_amount", 0) and not payable.get("paid_amount") else payable["status"]

    def _reconcile_overpayment(self, doc, payable: dict, payment: dict) -> None:
        """银行实扣结转后，若实扣大于更正后应付，把待银行核实差额转为可核实溢付。"""
        excess = D(str(payable["paid_amount"])) - D(str(payable["reported_amount"]))
        if excess <= D("0.005"):
            return
        credit = next((c for c in doc["credits"]
                       if c["identity_key"] == payable["identity_key"]
                       and c["state"] == "待银行核实"), None)
        if credit is not None:
            credit["amount"] = money(excess)
            credit["cash_confirmed"] = True
            credit["state"] = "待核实"
            credit["original_payment_no"] = payment["payment_no"]
            credit["history"].append({
                "at": now_str(), "action": "银行扣款核实后结转差额", "by": "系统",
                "detail": f"原付款号 {payment['payment_no']} 实扣 {payment['amount']} 元，"
                          f"更正后应付 {payable['reported_amount']} 元，溢付 {money(excess)} 元",
            })
        else:
            # 付款先于更正的 canonical 路径下，更正时已建待核实事项；此处兜底。
            existing = next((c for c in doc["credits"]
                             if c["identity_key"] == payable["identity_key"]
                             and c["state"] in ("待核实", "可处置")), None)
            if existing is None:
                self._create_credit(
                    doc, slip=payable["slip_no"], line_no=payable["line_no"],
                    supplier=payable["supplier"], delta_kg=None, amount=money(excess),
                    correction_voucher_no=payable.get("correction", {}).get("correction_voucher_no"),
                    original_voucher_no=payable.get("original_voucher_no"),
                    original_payment_no=payment["payment_no"], state="待核实",
                    cash_confirmed=True, now=now_str(), operator="财务", correction_id=None,
                )

    # ---- 凭据复核 -------------------------------------------------------------

    def review_voucher(self, voucher_no: str, reviewer: str = "成本核算",
                       note: str = "", conclusion: str = "复核通过") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            voucher = next((v for v in doc["vouchers"] if v["voucher_no"] == voucher_no), None)
            if voucher is None:
                raise DomainError(f"过磅入账凭据 {voucher_no} 不存在")
            voucher["review_status"] = "已复核"
            voucher["reviewed_by"] = reviewer or "成本核算"
            voucher["reviewed_at"] = now_str()
            voucher["review_note"] = f"{conclusion}；{note}".strip("；")
            Store.write_doc(db, self.DOC, doc)
            return {"voucher": voucher,
                    "message": f"成本核算已凭凭据 {voucher_no} 复核 {voucher['slip_no']}#{voucher['line_no']}"
                               f"（{voucher['kind']}，金额 {voucher['amount']} 元）"}

    # ---- 溢付差额：核实 / 原路退款 / 同供应商抵扣 ------------------------------

    def verify_credit(self, credit_no: str, reviewer: str = "成本核算/财务",
                       note: str = "") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            credit = self._find_credit(doc, credit_no)
            if credit["state"] in ("已退款", "已抵扣"):
                raise DomainError(f"差额事项 {credit_no} 已终结（{credit['state']}）")
            if credit["state"] == "待银行核实" or not credit.get("cash_confirmed"):
                raise DomainError(
                    f"差额 {credit_no} 对应的付款尚未经原付款号银行核实扣款，"
                    "凭更正不能把差额记为退款事实；请先完成银行核实与付款恢复"
                )
            now = now_str()
            credit["state"] = "可处置"
            credit["verification"] = {
                "by": reviewer, "at": now,
                "note": note or f"已对照原凭据 {credit.get('original_voucher_no')}、"
                                f"更正凭据 {credit.get('correction_voucher_no')} 与原付款号 "
                                f"{credit.get('original_payment_no')} 的银行扣款记录，"
                                f"复核 {credit.get('delta_kg')}kg 更正与 {credit['amount']} 元差额",
                "voucher_checked": True,
            }
            credit["history"].append({"at": now, "action": "凭据与差额核实", "by": reviewer,
                                      "detail": credit["verification"]["note"]})
            for voucher in doc["vouchers"]:
                if voucher["voucher_no"] == credit.get("correction_voucher_no"):
                    voucher["review_status"] = "已复核"
                    voucher["reviewed_by"] = reviewer
                    voucher["reviewed_at"] = now
                    voucher["review_note"] = f"差额 {credit['amount']} 元复核无误"
            Store.write_doc(db, self.DOC, doc)
            return {"credit": credit,
                    "message": f"差额 {credit_no}（{credit['amount']} 元）已凭过磅凭据与银行扣款记录核实，"
                               "可办理原路退款或双方确认后抵扣同供应商下一张应付"}

    def create_refund(self, credit_no: str, operator: str = "财务", note: str = "") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            credit = self._find_credit(doc, credit_no)
            if credit["state"] != "可处置":
                raise DomainError(f"差额事项 {credit_no} 当前状态「{credit['state']}」，须先完成核实才能办理退款")
            doc["seq"] += 1
            refund_no = f"RF-{doc['seq']:04d}"
            now = now_str()
            refund = {
                "refund_no": refund_no, "credit_no": credit_no,
                "supplier": credit["supplier"], "slip_no": credit["slip_no"],
                "line_no": credit["line_no"], "amount": credit["amount"],
                "route": "原路退回",
                "original_payment_no": credit.get("original_payment_no"),
                "status": "退款中", "created_at": now, "created_by": operator,
                "bank_verification": None,
                "history": [{"at": now, "action": "发起原路退款", "by": operator,
                             "detail": f"按原付款号 {credit.get('original_payment_no')} 退回 {credit['amount']} 元"
                                       + (f"；{note}" if note else "")}],
            }
            doc["refunds"].append(refund)
            credit["state"] = "退款中"
            credit["refund"] = {
                "refund_no": refund_no, "route": "原路退回",
                "original_payment_no": credit.get("original_payment_no"),
            }
            credit["history"].append({"at": now, "action": "办理原路退款", "by": operator,
                                      "detail": f"退款单 {refund_no}，原路退回至原付款 {credit.get('original_payment_no')}"})
            doc["bank_events"].append({
                "event_id": f"BE-{len(doc['bank_events']) + 1:05d}",
                "ref_no": refund_no, "kind": "refund", "status": "processing",
                "amount": credit["amount"], "bank_reference": None, "at": now,
                "note": "退款指令已送达银行（模拟）",
            })
            Store.write_doc(db, self.DOC, doc)
            return {"refund": refund, "credit": credit,
                    "message": f"退款单 {refund_no} 已发起：{credit['amount']} 元按原付款号 "
                               f"{credit.get('original_payment_no')} 原路退回，可用退款号向银行核实到账"}

    def verify_refund_bank(self, refund_no: str, operator: str = "财务") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            refund = next((r for r in doc["refunds"] if r["refund_no"] == refund_no), None)
            if refund is None:
                raise DomainError(f"退款单 {refund_no} 不存在")
            event = self._latest_bank_event(doc, refund_no, "refund")
            verification = {
                "refund_no": refund_no,
                "bank_status": event["status"] if event else "unknown",
                "refunded_amount": event.get("amount") if event and event["status"] == "refunded" else None,
                "bank_reference": event.get("bank_reference") if event else None,
                "verified_at": now_str(), "verified_by": operator,
            }
            refund["bank_verification"] = verification
            if verification["bank_status"] == "refunded":
                refund["status"] = "已退款"
                credit = self._find_credit(doc, refund["credit_no"])
                credit["state"] = "已退款"
                credit["refund"]["status"] = "已退款"
                credit["history"].append({"at": now_str(), "action": "退款银行到账核实", "by": operator,
                                           "detail": f"退款 {refund_no} 已原路退回 {refund['amount']} 元"})
                message = f"银行核实退款 {refund_no} 已到账 {refund['amount']} 元，差额事项闭环"
            elif verification["bank_status"] == "failed":
                refund["status"] = "退款失败"
                message = f"银行核实退款 {refund_no} 失败，可重试或改走双方确认抵扣"
            else:
                message = f"银行核实退款 {refund_no} 处理中，尚未到账"
            Store.write_doc(db, self.DOC, doc)
            return {"verification": verification, "refund": refund, "message": message}

    def prepare_offset(self, credit_no: str, target_payable_no: str,
                       amount: float | None = None, operator: str = "财务") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            credit = self._find_credit(doc, credit_no)
            if credit["state"] != "可处置":
                raise DomainError(f"差额事项 {credit_no} 当前状态「{credit['state']}」，核实后才能发起抵扣")
            target = self._find_payable(doc, target_payable_no)
            # 核心隔离：溢付额度只能抵扣同一供应商的应付。
            if target["supplier"] != credit["supplier"]:
                raise DomainError(
                    f"这 {credit['amount']} 元溢付归属于供应商「{credit['supplier']}」，"
                    f"只能抵扣该供应商下一张应付；{target_payable_no} 属于「{target['supplier']}」，"
                    "禁止跨供应商使用该 100 元"
                )
            target_due = self._payable_due(target)
            if target_due <= D("0.005"):
                raise DomainError(f"目标应付单 {target_payable_no} 已结清，不能作为抵扣对象")
            credit_remaining = D(str(credit["amount"])) - D(str(credit.get("consumed") or 0))
            offset_amount = D(str(amount)) if amount is not None else min(credit_remaining, target_due)
            if offset_amount <= 0:
                raise DomainError("抵扣金额必须大于 0")
            if offset_amount > credit_remaining + D("0.005"):
                raise DomainError(f"抵扣金额 {offset_amount} 超过溢付可用余额 {money(credit_remaining)} 元")
            if offset_amount > target_due + D("0.005"):
                raise DomainError(f"抵扣金额 {offset_amount} 超过目标应付待付 {money(target_due)} 元")
            doc["seq"] += 1
            offset_no = f"OF-{doc['seq']:04d}"
            now = now_str()
            agreement = {
                "offset_no": offset_no, "credit_no": credit_no,
                "target_payable_no": target_payable_no,
                "supplier": credit["supplier"], "amount": money(offset_amount),
                "status": "待双方确认",
                "confirmations": {"supplier": False, "finance": False},
                "created_at": now, "created_by": operator,
                "history": [{"at": now, "action": "发起抵扣", "by": operator,
                             "detail": f"拟以溢付 {money(offset_amount)} 元抵扣 {target_payable_no}，待供应商与财务双方确认"}],
            }
            doc["offsets"].append(agreement)
            credit["state"] = "抵扣待确认"
            credit["offset_agreement_no"] = offset_no
            credit["history"].append({"at": now, "action": "发起抵扣", "by": operator,
                                       "detail": f"抵扣协议 {offset_no} → {target_payable_no}，等待双方确认"})
            Store.write_doc(db, self.DOC, doc)
            return {"offset": agreement, "credit": credit,
                    "message": f"抵扣协议 {offset_no} 已创建：{money(offset_amount)} 元 → 同供应商应付 "
                               f"{target_payable_no}；需供应商与财务双方确认后生效"}

    def confirm_offset(self, offset_no: str, party: str, operator: str | None = None) -> dict[str, Any]:
        party_map = {"supplier": "supplier", "供应商": "supplier", "供方": "supplier",
                     "finance": "finance", "财务": "finance", "资方": "finance"}
        party_key = party_map.get(clean_text(party))
        if party_key is None:
            raise DomainError("确认方必须是 supplier（供应商）或 finance（财务）")
        with store.transaction() as db:
            doc = self._load(db)
            agreement = next((o for o in doc["offsets"] if o["offset_no"] == offset_no), None)
            if agreement is None:
                raise DomainError(f"抵扣协议 {offset_no} 不存在")
            if agreement["status"] != "待双方确认":
                raise DomainError(f"抵扣协议 {offset_no} 状态为「{agreement['status']}」，不能再确认")
            agreement["confirmations"][party_key] = True
            now = now_str()
            agreement["history"].append({"at": now, "action": f"{party_key} 确认",
                                          "by": operator or ("供应商" if party_key == "supplier" else "财务"),
                                          "detail": f"{'供应商' if party_key == 'supplier' else '财务'}确认抵扣"})
            credit = self._find_credit(doc, agreement["credit_no"])
            target = self._find_payable(doc, agreement["target_payable_no"])
            if agreement["confirmations"]["supplier"] and agreement["confirmations"]["finance"]:
                agreement["status"] = "已生效"
                agreement["applied_at"] = now
                target["offset_amount"] = money(
                    D(str(target.get("offset_amount") or 0)) + D(str(agreement["amount"])))
                self._recompute_payable_status(target)
                target["updated_at"] = now
                credit["consumed"] = money(D(str(credit.get("consumed") or 0)) + D(str(agreement["amount"])))
                credit["offset"] = {
                    "offset_no": offset_no, "target_payable_no": agreement["target_payable_no"],
                    "amount": agreement["amount"], "applied_at": now,
                }
                if D(str(credit["consumed"])) >= D(str(credit["amount"])) - D("0.005"):
                    credit["state"] = "已抵扣"
                else:
                    credit["state"] = "可处置"
                credit["history"].append({"at": now, "action": "双方确认·抵扣生效", "by": "系统",
                                           "detail": f"{agreement['amount']} 元已抵扣 {target['payable_no']}"})
                message = (f"抵扣协议 {offset_no} 经双方确认生效：{agreement['amount']} 元已冲抵同供应商应付 "
                           f"{target['payable_no']}（该应付当前待付 {money(self._payable_due(target))} 元）")
            else:
                waiting = "财务" if party_key == "supplier" else "供应商"
                message = f"{party_key} 已确认抵扣协议 {offset_no}，尚待{waiting}确认"
            Store.write_doc(db, self.DOC, doc)
            return {"offset": agreement, "credit": credit, "payable": target, "message": message}

    def cancel_offset(self, offset_no: str, operator: str = "财务") -> dict[str, Any]:
        with store.transaction() as db:
            doc = self._load(db)
            agreement = next((o for o in doc["offsets"] if o["offset_no"] == offset_no), None)
            if agreement is None:
                raise DomainError(f"抵扣协议 {offset_no} 不存在")
            if agreement["status"] != "待双方确认":
                raise DomainError(f"抵扣协议 {offset_no} 已{agreement['status']}，不能取消")
            agreement["status"] = "已取消"
            agreement["history"].append({"at": now_str(), "action": "取消抵扣", "by": operator})
            credit = self._find_credit(doc, agreement["credit_no"])
            credit["state"] = "可处置"
            credit["offset_agreement_no"] = None
            Store.write_doc(db, self.DOC, doc)
            return {"offset": agreement, "message": f"抵扣协议 {offset_no} 已取消，差额恢复可处置"}

    # ---- 重置 / 演练场景 -------------------------------------------------------

    def reset(self) -> dict[str, Any]:
        with store.transaction() as db:
            doc = empty_doc()
            Store.write_doc(db, self.DOC, doc)
            cost_rows = Store.read(db, COST_MODULE)
            kept_cost = [r for r in cost_rows if r.get("来源") != "过磅计价同步"]
            purchase_rows = Store.read(db, PURCHASE_MODULE)
            kept_purchase = [r for r in purchase_rows if r.get("来源") != "过磅清单导入"]
            Store.write_module(db, COST_MODULE, kept_cost)
            Store.write_module(db, PURCHASE_MODULE, kept_purchase)
        return {"ok": True, "message": "过磅计价领域数据与同步台账已重置"}

    # ---- 查找辅助 -------------------------------------------------------------

    @staticmethod
    def _find_payable(doc, payable_no: str) -> dict[str, Any]:
        payable = next((p for p in doc["payables"] if p["payable_no"] == payable_no), None)
        if payable is None:
            raise DomainError(f"应付单 {payable_no} 不存在")
        return payable

    @staticmethod
    def _find_payment(doc, payment_no: str) -> dict[str, Any]:
        payment = next((p for p in doc["payments"] if p["payment_no"] == payment_no), None)
        if payment is None:
            raise DomainError(f"付款号 {payment_no} 不存在（付款核实必须使用原付款号）")
        return payment

    @staticmethod
    def _find_credit(doc, credit_no: str) -> dict[str, Any]:
        credit = next((c for c in doc["credits"] if c["credit_no"] == credit_no), None)
        if credit is None:
            raise DomainError(f"差额事项 {credit_no} 不存在")
        return credit

    @staticmethod
    def _latest_bank_event(doc, ref_no: str, kind: str | None = None) -> dict[str, Any] | None:
        events = [e for e in doc["bank_events"] if e["ref_no"] == ref_no
                  and (kind is None or e["kind"] == kind)]
        return events[-1] if events else None

    @staticmethod
    def _latest_payment_for(doc, payable_no: str) -> dict[str, Any] | None:
        payments = [p for p in doc["payments"] if p["payable_no"] == payable_no]
        return payments[-1] if payments else None

    @staticmethod
    def _confirmed_payment_no(doc, payable_no: str) -> str | None:
        for payment in reversed(doc["payments"]):
            if payment["payable_no"] == payable_no and payment["status"] == "已扣款":
                return payment["payment_no"]
        return None


def closing_connect():
    """返回 store 连接的 closing 上下文（延迟导入避免循环）。"""
    from contextlib import closing
    return closing(store.connect())


weighing_service = WeighingService()
