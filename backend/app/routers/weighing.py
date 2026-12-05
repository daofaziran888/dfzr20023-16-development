"""过磅计价与付款 API：导入交接文件、逐行磅单结果、凭据/应付/付款/差额处置。

路由同时挂几个语义等价的入口路径，便于不同调用方按习惯接入；业务判断全部在
``app.services.weighing`` 与 ``app.services.weighing_demo`` 中。

统一回执：业务成功返回 ``{"ok": true, ...}``；业务规则失败返回 HTTP 200 与
``{"ok": false, "message": ...}``（与 resource 路由的 ActionResult 约定一致）。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.services.weighing import DomainError, weighing_service
from app.services.weighing_demo import load_w6_demo

router = APIRouter(prefix="/api", tags=["过磅计价与付款"])


class ImportPayload(BaseModel):
    rows: list[dict[str, Any]] | None = None
    content: str | None = None
    filename: str | None = ""
    operator: str | None = "仓管"
    source: str | None = "文件导入"


class OpenPayablePayload(BaseModel):
    operator: str | None = "财务"


class CreatePaymentPayload(BaseModel):
    payable_no: str
    payment_no: str | None = None
    amount: float | None = None
    operator: str | None = "财务"
    note: str | None = ""


class InterruptPayload(BaseModel):
    reason: str | None = "银行通道中断"


class BankEventPayload(BaseModel):
    ref_no: str
    status: str
    amount: float | None = None
    kind: str | None = "payment"
    bank_reference: str | None = None
    note: str | None = "银行回单登记（模拟银行侧事实）"


class ReviewPayload(BaseModel):
    reviewer: str | None = "成本核算"
    note: str | None = ""
    conclusion: str | None = "复核通过"


class VerifyCreditPayload(BaseModel):
    reviewer: str | None = "成本核算/财务"
    note: str | None = ""


class RefundPayload(BaseModel):
    operator: str | None = "财务"
    note: str | None = ""


class OffsetPayload(BaseModel):
    target_payable_no: str
    amount: float | None = None
    operator: str | None = "财务"


class ConfirmOffsetPayload(BaseModel):
    party: str
    operator: str | None = None


class DemoPayload(BaseModel):
    reset: bool | None = True


def _ok(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """给服务层回执补上统一的 ok 标记（服务层若已带 ok 则保留）。"""
    data = dict(payload or {})
    data.setdefault("ok", True)
    return data


def _business_error(exc: DomainError) -> dict[str, Any]:
    return {"ok": False, "message": str(exc)}


# ---- 导入 -----------------------------------------------------------------

async def _parse_import_request(request: Request) -> dict[str, Any]:
    """兼容三种交接文件提交方式：JSON {rows|content}、multipart 文件上传、原始 CSV 文本。"""
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        content: str | None = None
        filename = str(form.get("filename") or "")
        if upload is not None and hasattr(upload, "read"):
            raw = await upload.read()
            content = raw.decode("utf-8-sig", errors="replace")
            filename = filename or getattr(upload, "filename", "") or ""
        elif form.get("content"):
            content = str(form.get("content"))
        rows_value = form.get("rows")
        rows = json.loads(str(rows_value)) if rows_value else None
        return {
            "rows": rows,
            "content": content,
            "filename": filename,
            "operator": str(form.get("operator") or "仓管"),
            "source": str(form.get("source") or "文件上传"),
        }
    raw = (await request.body()).decode("utf-8-sig", errors="replace")
    return {
        "content": raw,
        "filename": request.query_params.get("filename", "交接文件.csv"),
        "operator": request.query_params.get("operator", "仓管"),
        "source": "原始CSV上传",
    }


@router.post("/feed_purchase/weighing/import")
@router.post("/feed_purchase/import_weighing")
@router.post("/weighing/import")
async def import_weighing(request: Request) -> dict[str, Any]:
    try:
        payload = await _parse_import_request(request)
        data = ImportPayload(
            rows=payload.get("rows"),
            content=payload.get("content"),
            filename=payload.get("filename") or "",
            operator=payload.get("operator") or "仓管",
            source=payload.get("source") or "文件导入",
        )
        result = weighing_service.import_file(
            rows=data.rows,
            content=data.content,
            filename=data.filename or "",
            operator=data.operator or "仓管",
            source=data.source or "文件导入",
        )
    except DomainError as exc:
        return _business_error(exc)
    except Exception as exc:  # 上传内容/表单解析问题同样以逐行契约回执，而不是 500
        return _business_error(DomainError(f"导入请求解析失败：{exc}"))
    return _ok(result)


@router.get("/feed_purchase/weighing/state")
def weighing_state() -> dict[str, Any]:
    return weighing_service.state()


@router.get("/feed_purchase/weighing/suppliers")
def list_suppliers() -> dict[str, Any]:
    return {"ok": True, "suppliers": weighing_service.list_suppliers()}


@router.get("/feed_purchase/weighing/supplier-page")
def supplier_payment_page(supplier: str) -> dict[str, Any]:
    try:
        return weighing_service.supplier_page(supplier)
    except DomainError as exc:
        return _business_error(exc)


@router.get("/feed_purchase/weighing/batches")
def list_batches() -> dict[str, Any]:
    state = weighing_service.state()
    return {"ok": True, "batches": state["doc"]["batches"]}


@router.get("/feed_purchase/weighing/vouchers")
def list_vouchers(slip_no: str | None = None) -> dict[str, Any]:
    state = weighing_service.state()
    vouchers = state["doc"]["vouchers"]
    if slip_no:
        vouchers = [v for v in vouchers if v["slip_no"] == slip_no]
    return {"ok": True, "vouchers": vouchers}


@router.get("/feed_purchase/weighing/payables")
def list_payables(supplier: str | None = None) -> dict[str, Any]:
    state = weighing_service.state()
    payables = state["doc"]["payables"]
    if supplier:
        payables = [p for p in payables if p["supplier"] == supplier]
    return {"ok": True, "payables": payables}


@router.get("/feed_purchase/weighing/payments")
def list_payments() -> dict[str, Any]:
    state = weighing_service.state()
    return {"ok": True, "payments": state["doc"]["payments"]}


@router.get("/feed_purchase/weighing/credits")
def list_credits(supplier: str | None = None) -> dict[str, Any]:
    state = weighing_service.state()
    credits = state["doc"]["credits"]
    if supplier:
        credits = [c for c in credits if c["supplier"] == supplier]
    return {"ok": True, "credits": credits}


@router.get("/feed_purchase/weighing/lines")
def list_lines(slip_no: str | None = None, supplier: str | None = None) -> dict[str, Any]:
    state = weighing_service.state()
    lines = state["doc"]["line_versions"]
    if slip_no:
        lines = [v for v in lines if v["slip_no"] == slip_no]
    if supplier:
        lines = [v for v in lines if v["supplier"] == supplier]
    return {"ok": True, "lines": lines}


# ---- 应付单 ----------------------------------------------------------------

@router.post("/feed_purchase/weighing/payables/{payable_no}/open")
def open_payable(payable_no: str, payload: OpenPayablePayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.open_payable(payable_no, payload.operator or "财务"))
    except DomainError as exc:
        return _business_error(exc)


# ---- 付款与银行核实 ---------------------------------------------------------

@router.post("/feed_purchase/weighing/payments")
def create_payment(payload: CreatePaymentPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.create_payment(
            payable_no=payload.payable_no,
            payment_no=payload.payment_no,
            amount=payload.amount,
            operator=payload.operator or "财务",
            note=payload.note or "",
        ))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/payments/{payment_no}/interrupt")
def interrupt_payment(payment_no: str, payload: InterruptPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.interrupt_payment(payment_no, payload.reason or ""))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/payments/{payment_no}/verify-bank")
def verify_payment_bank(payment_no: str) -> dict[str, Any]:
    try:
        return _ok(weighing_service.verify_payment_bank(payment_no))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/payments/{payment_no}/resume")
def resume_payment(payment_no: str) -> dict[str, Any]:
    try:
        return _ok(weighing_service.resume_payment(payment_no))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/bank/events")
def record_bank_event(payload: BankEventPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.record_bank_event(
            ref_no=payload.ref_no, status=payload.status, amount=payload.amount,
            kind=payload.kind or "payment", bank_reference=payload.bank_reference,
            note=payload.note or "",
        ))
    except DomainError as exc:
        return _business_error(exc)


# ---- 凭据复核 ---------------------------------------------------------------

@router.post("/feed_purchase/weighing/vouchers/{voucher_no}/review")
def review_voucher(voucher_no: str, payload: ReviewPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.review_voucher(
            voucher_no, reviewer=payload.reviewer or "成本核算",
            note=payload.note or "", conclusion=payload.conclusion or "复核通过",
        ))
    except DomainError as exc:
        return _business_error(exc)


# ---- 溢付差额处置 -----------------------------------------------------------

@router.post("/feed_purchase/weighing/credits/{credit_no}/verify")
def verify_credit(credit_no: str, payload: VerifyCreditPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.verify_credit(
            credit_no, reviewer=payload.reviewer or "成本核算/财务", note=payload.note or ""))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/credits/{credit_no}/refund")
def create_refund(credit_no: str, payload: RefundPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.create_refund(
            credit_no, operator=payload.operator or "财务", note=payload.note or ""))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/refunds/{refund_no}/verify-bank")
def verify_refund_bank(refund_no: str) -> dict[str, Any]:
    try:
        return _ok(weighing_service.verify_refund_bank(refund_no))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/credits/{credit_no}/offset")
def prepare_offset(credit_no: str, payload: OffsetPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.prepare_offset(
            credit_no, target_payable_no=payload.target_payable_no,
            amount=payload.amount, operator=payload.operator or "财务",
        ))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/offsets/{offset_no}/confirm")
def confirm_offset(offset_no: str, payload: ConfirmOffsetPayload) -> dict[str, Any]:
    try:
        return _ok(weighing_service.confirm_offset(
            offset_no, party=payload.party, operator=payload.operator))
    except DomainError as exc:
        return _business_error(exc)


@router.post("/feed_purchase/weighing/offsets/{offset_no}/cancel")
def cancel_offset(offset_no: str) -> dict[str, Any]:
    try:
        return _ok(weighing_service.cancel_offset(offset_no))
    except DomainError as exc:
        return _business_error(exc)


# ---- W6 演练场景 -------------------------------------------------------------

@router.post("/feed_purchase/weighing/demo/w6")
def load_demo_w6(payload: DemoPayload | None = None) -> dict[str, Any]:
    reset = True if payload is None else bool(payload.reset)
    try:
        report = load_w6_demo(weighing_service, reset=reset)
    except (DomainError, AssertionError) as exc:
        return {"ok": False, "message": f"W6 演练场景装载失败：{exc}"}
    return report


@router.post("/feed_purchase/weighing/demo/reset")
def reset_demo() -> dict[str, Any]:
    return weighing_service.reset()
