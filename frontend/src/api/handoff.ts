/** 批单交接流程接口封装：运输段、批单、交接回执、到达扫描与查明报告。 */
import { request } from './client'

const PREFIX = '/api/endorsement-handoff'

export interface CoverageDetail {
  source?: string
  source_type?: string
  policy_id?: number
  policy_no?: string
  endorsement_id?: number
  endorsement_no?: string
  receipt_no?: string
  kind?: string
  insurer?: string
  coverage_amount?: number | null
  amount_delta?: number | null
  coverage_scope?: string
  effective_at?: string
  issued_at?: string
  issuer?: string
}

export interface ScanRef {
  scan_no: string
  status: string
  occurred_at?: string
  carrier?: string
  device?: string
  reconciliation?: {
    receipt_no: string
    endorsement_no: string
    resolved_by: string
    resolved_at: string
    note?: string
  } | null
}

export interface ReceiptRef {
  receipt_no: string
  endorsement_no: string
  kind: string
  status: string
  coverage_amount?: number | null
  issued_at?: string
}

export interface SegmentView {
  id: number
  segment_no: string
  sequence: number
  transport_record_id?: number | null
  transport_task?: string
  artifact_code: string
  artifact_name?: string
  carrier?: string
  vehicle?: string
  vehicle_plate?: string
  driver?: string
  driver_phone?: string
  origin?: string
  transfer_point?: string
  destination?: string
  depart_at?: string
  arrive_at?: string
  status: string
  coverage_state?: string
  classification?: string
  coverage_snapshot?: {
    scan_no?: string
    receipt_no?: string
    basis?: string
    frozen_at?: string
    coverage?: CoverageDetail
  } | null
  effective_coverage?: CoverageDetail | null
  scans?: ScanRef[]
  receipts?: ReceiptRef[]
  remark?: string
}

export interface Endorsement {
  id: number
  endorsement_no: string
  kind: string
  artifact_code: string
  artifact_name?: string
  policy_id?: number | null
  policy_no?: string
  insurance_company?: string
  segment_id?: number | null
  segment_no?: string
  segment_sequence?: number | null
  coverage_amount?: number | null
  amount_delta?: number | null
  coverage_scope?: string
  effective_at?: string
  requested_at?: string
  requested_by?: string
  issuer?: string
  issued_at?: string
  status: string
  receipt_id?: number | null
  receipt_no?: string | null
  remark?: string
}

export interface Receipt {
  id: number
  receipt_no: string
  endorsement_id: number
  endorsement_no: string
  kind: string
  artifact_code: string
  artifact_name?: string
  segment_id?: number | null
  segment_no?: string
  insurance_company?: string
  policy_no?: string
  coverage_amount?: number | null
  coverage_scope?: string
  issuer?: string
  issued_at?: string
  effective_at?: string
  status: string
  verified_at?: string
  verified_by?: string
  handed_at?: string
  remark?: string
}

export interface ArrivalScan {
  id: number
  scan_no: string
  segment_id: number
  segment_no: string
  artifact_code: string
  scan_ref: string
  image_ref?: string
  file_hash?: string
  media?: string
  carrier?: string
  driver?: string
  device?: string
  location?: string
  occurred_at?: string
  uploaded_at?: string
  status: string
  credential_preserved: boolean
  resolution?: Record<string, unknown> | null
  reconciliation?: ScanRef['reconciliation']
  remark?: string
}

export interface RaceAnalysis {
  scan_no: string
  segment_no: string
  uploaded_at?: string
  occurred_at?: string
  commit_seq: number
  carrier?: string
  device?: string
  credential_preserved: boolean
  scan_final_status: string
  carrier_can_continue_at_upload: boolean
  decision_state_at_upload: string
  visible_receipts_at_upload: string[]
  conflicts_at_upload: Array<{ endorsement_no: string; kind: string; reason: string }>
  after_handoff?: ScanRef['reconciliation']
}

export interface SegmentReport {
  segment_no: string
  sequence: number
  vehicle?: string
  vehicle_plate?: string
  carrier?: string
  driver?: string
  route: string
  status: string
  classification: string
  frozen_from_original_receipt: boolean
  coverage: CoverageDetail | null
  original_receipt_requery: {
    basis?: string
    original_scan_no?: string
    receipt_no?: string
    rechecked_amount?: number | null
    note?: string
  } | null
}

export interface InvestigateReport {
  ok: boolean
  artifact_code: string
  artifact_name?: string
  transport_task?: string
  conclusion: string
  race_analysis: RaceAnalysis | null
  all_scan_races: RaceAnalysis[]
  segments: SegmentReport[]
  uniqueness: { rule: string; one_coverage_per_segment: boolean; double_booking_prevented: boolean }
  event_timeline: Array<Record<string, unknown>>
}

export interface OverviewResult {
  ok: boolean
  counts: Record<string, number>
  pending_segments: number
  pending_scans: number
  issued_receipts: number
}

export interface ApiResult<T = unknown> {
  ok: boolean
  message?: string
  [key: string]: unknown
}

async function handoffRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await request(`${PREFIX}${path}`, init)
  const data = (await response.json()) as T & { detail?: string }
  if (!response.ok) {
    throw new Error(data.detail || `接口返回 ${response.status}`)
  }
  return data
}

function post<T>(path: string, body?: Record<string, unknown>): Promise<T> {
  return handoffRequest<T>(path, { method: 'POST', body: JSON.stringify(body ?? {}) })
}

export const handoffApi = {
  overview: () => handoffRequest<OverviewResult>('/overview'),
  investigate: (artifactCode?: string) =>
    handoffRequest<InvestigateReport>(`/investigate${artifactCode ? `?artifact_code=${encodeURIComponent(artifactCode)}` : ''}`),
  listSegments: () => handoffRequest<{ ok: boolean; items: SegmentView[]; total: number }>('/segments'),
  listEndorsements: () => handoffRequest<{ ok: boolean; items: Endorsement[]; total: number }>('/endorsements'),
  listReceipts: () => handoffRequest<{ ok: boolean; items: Receipt[]; total: number }>('/receipts'),
  listScans: () => handoffRequest<{ ok: boolean; items: ArrivalScan[]; total: number }>('/scans'),
  loadCanonical: () => post<{ ok: boolean; message: string; investigate?: InvestigateReport }>('/scenario/canonical'),
  reset: (seed: 'canonical' | 'empty' = 'canonical') => post<ApiResult>('/reset', { seed }),
  createSplit: (body: Record<string, unknown>) => post<{ ok: boolean; message: string; segments: SegmentView[] }>('/split', body),
  createEndorsement: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; endorsement: Endorsement }>('/endorsements', body),
  issueEndorsement: (ref: string | number, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; message: string; receipt: Receipt; endorsement: Endorsement }>(`/endorsements/${ref}/issue`, body),
  issueReceiptDirect: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; receipt: Receipt; endorsement: Endorsement }>('/receipts/issue', body),
  ackReceipt: (receiptNo: string, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; message: string; receipt: Receipt }>(`/receipts/${encodeURIComponent(receiptNo)}/ack`, body),
  uploadScan: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; scan: ArrivalScan; segment: SegmentView; decision: Record<string, unknown> }>('/scans', body),
  reconcileScan: (scanNo: string, body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; scan: ArrivalScan; coverage: CoverageDetail }>(`/scans/${encodeURIComponent(scanNo)}/reconcile`, body),
  continueSegment: (ref: string, body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; classification?: string; coverage?: CoverageDetail }>(
      `/segments/${encodeURIComponent(ref)}/continue`, body),
  verifyCode: (code: string) =>
    handoffRequest<{ found: boolean; kind: string; valid: boolean; message?: string; verification?: Record<string, unknown> }>(
      `/verify/${encodeURIComponent(code)}`),
}

export function formatAmount(amount: number | string | null | undefined): string {
  if (amount === null || amount === undefined || amount === '') return '—'
  const num = Number(amount)
  if (Number.isNaN(num)) return String(amount)
  return `${num.toLocaleString('zh-CN')} 元`
}
