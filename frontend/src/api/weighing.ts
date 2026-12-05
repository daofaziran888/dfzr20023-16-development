/** 过磅清单导入、过磅计价凭据、应付单、银行核实与差额处置的接口封装。 */
import { request } from './client'

export type Outcome = 'accepted' | 'duplicate' | 'corrected' | 'rejected' | 'unpriced'

export interface LineResult {
  outcome: Outcome
  status: string
  line_key: string
  file_row?: number
  slip_no?: string | null
  line_no?: string
  supplier?: string
  feed_type?: string
  raw_weight?: string | null
  weight_kg?: number | null
  previous_weight_kg?: number
  delta_kg?: number
  unit?: string | null
  price_per_kg?: number | null
  amount?: number | null
  previous_amount?: number
  delta_amount?: number
  voucher_no?: string | null
  original_voucher_no?: string | null
  payable_no?: string | null
  credit_no?: string | null
  handling?: string
  message: string
}

export interface BatchSummary {
  batch_no: string
  filename: string
  source: string
  operator: string
  imported_at: string
  total: number
  accepted: number
  duplicate: number
  corrected: number
  rejected: number
  unpriced: number
}

export interface ImportResponse {
  ok: boolean
  message?: string
  batch?: BatchSummary & { results?: LineResult[] }
  results?: LineResult[]
  totals?: { measured_weight_kg: number }
}

export interface LineVersion {
  id: string
  identity_key: string
  slip_no: string
  line_no: string
  supplier: string
  feed_type: string
  truck?: string | null
  weigh_date?: string
  operator?: string
  raw_weight?: string
  unit?: string | null
  weight_kg: number
  price_per_kg?: number | null
  amount?: number | null
  version: number
  is_current: boolean
  kind: 'original' | 'correction'
  correction_of_id?: string | null
  delta_kg?: number | null
  delta_amount?: number | null
  voucher_no?: string
  payable_no?: string
  batch_no?: string
  source_file?: string
  uploaded_at?: string
}

export interface Voucher {
  voucher_no: string
  kind: 'weighing' | 'correction'
  line_version_id: string
  slip_no: string
  line_no: string
  supplier: string
  feed_type: string
  weight_kg: number
  price_per_kg?: number | null
  amount: number
  original_voucher_no?: string | null
  delta_kg?: number | null
  delta_amount?: number | null
  batch_no: string
  issued_at: string
  issued_by: string
  review_status: string
  reviewed_by?: string | null
  reviewed_at?: string | null
  review_note?: string | null
}

export interface Payable {
  payable_no: string
  identity_key: string
  supplier: string
  slip_no: string
  line_no: string
  feed_type: string
  price_per_kg: number
  original_weight_kg: number
  current_weight_kg: number
  original_amount: number
  reported_amount: number
  paid_amount: number
  offset_amount: number
  status: string
  opened: boolean
  opened_at?: string | null
  opened_by?: string | null
  voucher_no: string
  original_voucher_no: string
  correction?: {
    correction_voucher_no: string
    original_voucher_no: string
    from_weight_kg: number
    to_weight_kg: number
    delta_kg: number
    from_amount: number
    to_amount: number
    delta_amount: number
    handling: string
    posted_at: string
  } | null
  payment_nos: string[]
  supplementary_of?: string | null
  created_at: string
  updated_at: string
}

export interface Payment {
  payment_no: string
  payable_no: string
  supplier: string
  slip_no: string
  line_no: string
  amount: number
  status: string
  channel: string
  created_at: string
  created_by: string
  note?: string
  bank_verification?: {
    bank_status: string
    deducted_amount?: number | null
    bank_reference?: string | null
    verified_at: string
    verified_by: string
  } | null
  settled_at?: string | null
  history: { at: string; action: string; by: string; detail: string }[]
}

export type CreditState =
  | '待核实'
  | '待银行核实'
  | '可处置'
  | '退款中'
  | '已退款'
  | '抵扣待确认'
  | '已抵扣'

export interface Credit {
  credit_no: string
  supplier: string
  slip_no: string
  line_no: string
  kind: string
  amount: number
  consumed: number
  delta_kg?: number | null
  correction_voucher_no?: string
  original_voucher_no?: string
  original_payment_no?: string | null
  state: CreditState
  cash_confirmed: boolean
  verification?: { by: string; at: string; note: string; voucher_checked: boolean } | null
  refund?: { refund_no: string; route: string; original_payment_no?: string | null; status?: string } | null
  offset?: { offset_no: string; target_payable_no: string; amount: number; applied_at?: string } | null
  offset_agreement_no?: string | null
  created_at: string
  history: { at: string; action: string; by: string; detail: string }[]
}

export interface Refund {
  refund_no: string
  credit_no: string
  supplier: string
  slip_no: string
  line_no: string
  amount: number
  route: string
  original_payment_no?: string | null
  status: string
  created_at: string
  bank_verification?: Record<string, unknown> | null
}

export interface OffsetAgreement {
  offset_no: string
  credit_no: string
  target_payable_no: string
  supplier: string
  amount: number
  status: string
  confirmations: { supplier: boolean; finance: boolean }
  created_at: string
  applied_at?: string
  history: { at: string; action: string; by: string; detail: string }[]
}

export interface GuidanceItem {
  actor: string
  action: string
  detail: string
  testid: string
}

export interface SupplierPage {
  ok: boolean
  supplier: string
  payables: Payable[]
  payments: Payment[]
  credits: Credit[]
  refunds: Refund[]
  offsets: OffsetAgreement[]
  next_payable: Payable | null
  guidance: GuidanceItem[]
  totals: {
    reported: number
    paid: number
    offset: number
    due: number
    credit_open: number
  }
  message?: string
}

export interface WeighingState {
  ok: boolean
  doc: {
    seq: number
    suppliers: { code: string; name: string; created_at: string }[]
    batches: (BatchSummary & { results?: LineResult[] })[]
    line_versions: LineVersion[]
    vouchers: Voucher[]
    payables: Payable[]
    payments: Payment[]
    bank_events: Record<string, unknown>[]
    credits: Credit[]
    refunds: Refund[]
    offsets: OffsetAgreement[]
  }
  summary: {
    supplier_count: number
    batch_count: number
    current_line_count: number
    voucher_count: number
    payable_count: number
    payment_count: number
    credit_count: number
    refund_count: number
    offset_count: number
    current_weight_kg: number
    reported_amount: number
    paid_amount: number
    open_credit_amount: number
  }
}

export interface DemoReport {
  ok: boolean
  message?: string
  supplier?: string
  other_supplier?: string
  ids?: Record<string, string>
  credit_state?: string
  credit_amount?: number
  supplier_page?: SupplierPage
}

async function postJson<T>(path: string, body: unknown = {}): Promise<T> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  if (!response.ok) throw new Error(`接口返回 ${response.status}，请稍后重试`)
  return (await response.json()) as T
}

async function getJson<T>(path: string): Promise<T> {
  const response = await request(path)
  if (!response.ok) throw new Error(`接口返回 ${response.status}，数据读取失败`)
  return (await response.json()) as T
}

const BASE = '/api/feed_purchase/weighing'

export function importWeighing(payload: {
  rows?: Record<string, unknown>[]
  content?: string
  filename?: string
  operator?: string
}): Promise<ImportResponse> {
  return postJson<ImportResponse>(`${BASE}/import`, payload)
}

export function getWeighingState(): Promise<WeighingState> {
  return getJson<WeighingState>(`${BASE}/state`)
}

export function getSupplierPage(supplier: string): Promise<SupplierPage> {
  return getJson<SupplierPage>(`${BASE}/supplier-page?supplier=${encodeURIComponent(supplier)}`)
}

export function openPayable(payableNo: string, operator = '财务') {
  return postJson<{ ok: boolean; message?: string; payable?: Payable }>(
    `${BASE}/payables/${encodeURIComponent(payableNo)}/open`, { operator })
}

export function createPayment(payload: {
  payable_no: string
  payment_no?: string
  amount?: number
  operator?: string
  note?: string
}) {
  return postJson<{ ok: boolean; message?: string; payment?: Payment }>(`${BASE}/payments`, payload)
}

export function interruptPayment(paymentNo: string, reason = '银行通道中断') {
  return postJson<{ ok: boolean; message?: string }>(
    `${BASE}/payments/${encodeURIComponent(paymentNo)}/interrupt`, { reason })
}

export function verifyPaymentBank(paymentNo: string) {
  return postJson<{ ok: boolean; message?: string; verification?: Payment['bank_verification']; payment?: Payment }>(
    `${BASE}/payments/${encodeURIComponent(paymentNo)}/verify-bank`)
}

export function resumePayment(paymentNo: string) {
  return postJson<{ ok: boolean; message?: string; payment?: Payment; payable?: Payable }>(
    `${BASE}/payments/${encodeURIComponent(paymentNo)}/resume`)
}

export function recordBankEvent(payload: {
  ref_no: string
  status: string
  amount?: number
  kind?: 'payment' | 'refund'
  bank_reference?: string
  note?: string
}) {
  return postJson<{ ok: boolean; message?: string }>(`${BASE}/bank/events`, payload)
}

export function reviewVoucher(voucherNo: string, reviewer = '成本核算', note = '') {
  return postJson<{ ok: boolean; message?: string; voucher?: Voucher }>(
    `${BASE}/vouchers/${encodeURIComponent(voucherNo)}/review`,
    { reviewer, note, conclusion: '复核通过' })
}

export function verifyCredit(creditNo: string) {
  return postJson<{ ok: boolean; message?: string; credit?: Credit }>(
    `${BASE}/credits/${encodeURIComponent(creditNo)}/verify`,
    { reviewer: '成本核算/财务' })
}

export function createRefund(creditNo: string) {
  return postJson<{ ok: boolean; message?: string; refund?: Refund; credit?: Credit }>(
    `${BASE}/credits/${encodeURIComponent(creditNo)}/refund`, {})
}

export function verifyRefundBank(refundNo: string) {
  return postJson<{ ok: boolean; message?: string; refund?: Refund }>(
    `${BASE}/refunds/${encodeURIComponent(refundNo)}/verify-bank`)
}

export function prepareOffset(creditNo: string, targetPayableNo: string, amount?: number) {
  return postJson<{ ok: boolean; message?: string; offset?: OffsetAgreement; credit?: Credit }>(
    `${BASE}/credits/${encodeURIComponent(creditNo)}/offset`,
    { target_payable_no: targetPayableNo, amount })
}

export function confirmOffset(offsetNo: string, party: 'supplier' | 'finance') {
  return postJson<{ ok: boolean; message?: string; offset?: OffsetAgreement; credit?: Credit; payable?: Payable }>(
    `${BASE}/offsets/${encodeURIComponent(offsetNo)}/confirm`, { party })
}

export function cancelOffset(offsetNo: string) {
  return postJson<{ ok: boolean; message?: string }>(
    `${BASE}/offsets/${encodeURIComponent(offsetNo)}/cancel`, {})
}

export function loadWDemo(reset = true): Promise<DemoReport> {
  return postJson<DemoReport>(`${BASE}/demo/w6`, { reset })
}

export function resetWeighing() {
  return postJson<{ ok: boolean; message?: string }>(`${BASE}/demo/reset`, {})
}

export function payableDue(p: Payable): number {
  return Math.max(0, Math.round((p.reported_amount - p.paid_amount - p.offset_amount) * 100) / 100)
}

export const OUTCOME_LABEL: Record<Outcome, string> = {
  accepted: '已计价入账',
  duplicate: '重复·已忽略',
  corrected: '已更正',
  rejected: '不予计价',
  unpriced: '缺单价',
}
