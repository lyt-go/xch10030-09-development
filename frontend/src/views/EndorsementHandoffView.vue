<template>
  <section class="page handoff-page" data-testid="handoff-view">
    <header class="page-head">
      <div>
        <h2>批单交接流程</h2>
        <p class="page-desc">
          途中加保与撤保统一建立批单交接：保险人员签发可在运输途中核对的「批单交接回执」；
          承运人上传到达扫描，系统按运输段裁决唯一有效承保，可接续段与承保待核段分别办理。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="handoff-scenario" type="button" :disabled="busy" @click="loadScenario">
          载入标准冲突情景
        </button>
        <button class="btn ghost" data-testid="handoff-reset" type="button" :disabled="busy" @click="clearAll">
          清空工作流
        </button>
      </div>
    </header>

    <div v-if="notice" class="notice" :class="notice.type" data-testid="handoff-notice">
      {{ notice.text }}
      <button class="notice-close" type="button" @click="notice = null">×</button>
    </div>

    <div class="stat-row">
      <article class="stat-card"><span class="stat-label">运输段</span><strong class="stat-value">{{ overview?.counts?.segments ?? segments.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">批单</span><strong class="stat-value">{{ overview?.counts?.endorsements ?? endorsements.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">交接回执</span><strong class="stat-value">{{ overview?.counts?.receipts ?? receipts.length }}</strong></article>
      <article class="stat-card"><span class="stat-label">承保待核扫描</span><strong class="stat-value warn">{{ overview?.pending_scans ?? pendingScans.length }}</strong></article>
    </div>

    <!-- 查明报告 -->
    <section class="panel" data-testid="handoff-investigate-panel">
      <div class="panel-head">
        <h3>两段运输承保查明</h3>
        <form class="investigate-form" @submit.prevent="loadInvestigate">
          <input v-model="artifactCode" data-testid="handoff-artifact-input" placeholder="藏品编号，如 ARTI-0001" />
          <button class="btn primary" data-testid="handoff-investigate-btn" type="submit" :disabled="busy">查明当时能否续办</button>
        </form>
      </div>

      <div v-if="report" class="report-body" data-testid="handoff-report">
        <div class="race-banner" :class="report.race_analysis?.carrier_can_continue_at_upload ? 'ok' : 'warn'" data-testid="race-banner">
          <div class="race-title">
            竞赛点：{{ report.race_analysis?.segment_no ?? '—' }} 到达扫描
            {{ report.race_analysis?.scan_no ?? '' }}（{{ report.race_analysis?.occurred_at ?? '' }}）
          </div>
          <div class="race-verdict">
            上传当时承运人{{ report.race_analysis?.carrier_can_continue_at_upload ? '可以' : '暂不能' }}凭批单回执续办
            <span class="badge" :class="report.race_analysis?.carrier_can_continue_at_upload ? 'badge-ok' : 'badge-warn'">
              {{ report.race_analysis?.decision_state_at_upload ?? '—' }}
            </span>
          </div>
          <div class="race-meta">
            提交序号 #{{ report.race_analysis?.commit_seq ?? '—' }}；当时可见回执：
            <b>{{ report.race_analysis?.visible_receipts_at_upload?.length ? report.race_analysis.visible_receipts_at_upload.join('、') : '无' }}</b>；
            原始扫描凭据{{ report.race_analysis?.credential_preserved ? '已保留' : '未保留' }}，最终状态：{{ report.race_analysis?.scan_final_status }}
          </div>
        </div>

        <p class="conclusion" data-testid="handoff-conclusion">{{ report.conclusion }}</p>

        <div class="segment-cards">
          <article v-for="seg in report.segments" :key="seg.segment_no" class="coverage-card" :data-testid="`report-segment-${seg.segment_no}`">
            <header>
              <b>{{ seg.segment_no }}</b>
              <span class="badge" :class="classificationClass(seg.classification)">{{ seg.classification }}</span>
            </header>
            <dl>
              <dt>运输段</dt><dd>第{{ seg.sequence }}段 · {{ seg.route }}</dd>
              <dt>承运车辆</dt><dd>{{ seg.carrier || '—' }}｜{{ seg.vehicle || '—' }}{{ seg.driver ? `｜承运人 ${seg.driver}` : '' }}</dd>
              <dt>段状态</dt><dd>{{ seg.status }}</dd>
              <dt>有效承保</dt>
              <dd>
                <template v-if="seg.coverage">
                  <b class="amount">{{ formatAmount(seg.coverage.coverage_amount) }}</b>
                  <span class="source">
                    （{{ seg.coverage.kind || seg.coverage.source }} ·
                    {{ seg.coverage.receipt_no || seg.coverage.endorsement_no || seg.coverage.policy_no }} ·
                    {{ seg.coverage.insurer }}）
                  </span>
                  <div class="scope">{{ seg.coverage.coverage_scope }}</div>
                </template>
                <span v-else class="muted">暂无唯一有效承保（承保待核）</span>
              </dd>
              <dt>旧段重查</dt>
              <dd v-if="seg.original_receipt_requery">
                {{ seg.original_receipt_requery.note }}：凭据 {{ seg.original_receipt_requery.original_scan_no }}
                <template v-if="seg.original_receipt_requery.receipt_no">／回执 {{ seg.original_receipt_requery.receipt_no }}</template>
                ，重查保额 {{ formatAmount(seg.original_receipt_requery.rechecked_amount) }}
              </dd>
              <dd v-else class="muted">—</dd>
            </dl>
          </article>
        </div>

        <p class="uniqueness" data-testid="uniqueness">
          唯一性约束：{{ report.uniqueness.rule }}。
          裁决结果：{{ report.uniqueness.one_coverage_per_segment ? '各段均有唯一承保' : '存在待核段' }}；
          双批单记账防护：{{ report.uniqueness.double_booking_prevented ? '已生效' : '未生效' }}。
        </p>
      </div>
      <p v-else class="muted panel-empty">输入藏品编号后点击「查明当时能否续办」，或先载入标准冲突情景。</p>
    </section>

    <!-- 办理区：批单请求 + 到达扫描 -->
    <section class="panel grid-two">
      <form class="inner-form" data-testid="create-endorsement-form" @submit.prevent="submitEndorsement">
        <h3>保险人员受理批单请求</h3>
        <div class="form-grid">
          <label><span>藏品编号 *</span><input v-model="endoForm.artifact_code" data-testid="endo-artifact" placeholder="ARTI-0001" /></label>
          <label><span>批单类型 *</span>
            <select v-model="endoForm.kind" data-testid="endo-kind">
              <option value="加保">加保（提高/新增承保）</option>
              <option value="撤保">撤保（终止原保单责任）</option>
              <option value="批改">批改（变更承保范围）</option>
            </select>
          </label>
          <label><span>适用运输段</span>
            <select v-model="endoForm.segment_no" data-testid="endo-segment">
              <option value="">整任务/按藏品</option>
              <option v-for="s in segments" :key="s.segment_no" :value="s.segment_no">{{ s.segment_no }}（第{{ s.sequence }}段 {{ s.vehicle || s.carrier }}）</option>
            </select>
          </label>
          <label><span>承保金额（元）</span><input v-model="endoForm.coverage_amount" data-testid="endo-amount" type="number" placeholder="如 5000000" /></label>
          <label class="wide"><span>承保范围说明</span><input v-model="endoForm.coverage_scope" data-testid="endo-scope" placeholder="如 SEG-0002 中转车辆第二段一切险" /></label>
          <label><span>经办人</span><input v-model="endoForm.requested_by" data-testid="endo-applicant" placeholder="保险经办人" /></label>
          <label class="check"><input v-model="endoForm.issue_now" type="checkbox" data-testid="endo-issue-now" /> <span>受理同时签发交接回执</span></label>
        </div>
        <button class="btn primary" data-testid="submit-endorsement" type="submit" :disabled="busy">受理批单</button>
      </form>

      <form class="inner-form" data-testid="upload-scan-form" @submit.prevent="submitScan">
        <h3>承运人手机上传到达扫描</h3>
        <div class="form-grid">
          <label><span>运输段 *</span>
            <select v-model="scanForm.segment_no" data-testid="scan-segment">
              <option value="" disabled>选择到达段</option>
              <option v-for="s in segments" :key="s.segment_no" :value="s.segment_no">{{ s.segment_no }}（{{ s.driver || s.carrier }}）</option>
            </select>
          </label>
          <label><span>扫描凭据编号</span><input v-model="scanForm.scan_no" data-testid="scan-no" placeholder="留空自动生成 SD-xxxx" /></label>
          <label><span>承运人</span><input v-model="scanForm.driver" data-testid="scan-driver" placeholder="承运人姓名" /></label>
          <label><span>到达时间</span><input v-model="scanForm.occurred_at" data-testid="scan-time" placeholder="2026-12-02 15:00:00" /></label>
          <label class="wide"><span>扫描凭据/照片引用</span><input v-model="scanForm.scan_ref" data-testid="scan-ref" placeholder="扫码凭据号或手机照片引用" /></label>
        </div>
        <button class="btn primary" data-testid="submit-scan" type="submit" :disabled="busy">上传到达扫描凭据</button>
        <p class="form-hint">无法确定适用批单时，原始扫描凭据会原样保留并标记「承保待核」，供后续交接。</p>
      </form>
    </section>

    <!-- 运输段列表 -->
    <section class="panel">
      <div class="panel-head"><h3>运输段与接续分类</h3></div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr><th>段号</th><th>次序</th><th>承运单位/车辆</th><th>承运人</th><th>路由</th><th>段状态</th><th>接续分类</th><th>有效保额</th><th>续办操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="seg in segments" :key="seg.id" :data-testid="`segment-row-${seg.id}`" :data-classification="seg.classification">
              <td>{{ seg.segment_no }}</td>
              <td>第{{ seg.sequence }}段</td>
              <td>{{ seg.carrier }}<br /><span class="muted">{{ seg.vehicle }}</span></td>
              <td>{{ seg.driver || '—' }}</td>
              <td>{{ seg.origin }} → {{ seg.transfer_point || seg.destination }}</td>
              <td>{{ seg.status }}</td>
              <td><span class="badge" :class="classificationClass(seg.classification)">{{ seg.classification || seg.coverage_state }}</span></td>
              <td>{{ formatAmount(seg.effective_coverage?.coverage_amount) }}</td>
              <td class="row-actions">
                <button class="link" :data-testid="`continue-${seg.segment_no}-转运交接`" type="button" @click="continueSeg(seg, '转运交接')">转运交接</button>
                <button class="link" :data-testid="`continue-${seg.segment_no}-到达确认`" type="button" @click="continueSeg(seg, '到达确认')">到达确认</button>
              </td>
            </tr>
            <tr v-if="!segments.length"><td colspan="9" class="empty-state">暂无运输段，可载入标准情景或调用拆分接口</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 批单与回执 -->
    <section class="panel grid-two">
      <div>
        <div class="panel-head"><h3>批单请求</h3></div>
        <div class="table-scroll">
          <table class="data-table">
            <thead><tr><th>批单号</th><th>类型</th><th>藏品/段</th><th>保额</th><th>状态</th><th>回执</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="e in endorsements" :key="e.id" :data-testid="`endorse-row-${e.id}`">
                <td>{{ e.endorsement_no }}</td>
                <td><span class="badge" :class="kindClass(e.kind)">{{ e.kind }}</span></td>
                <td>{{ e.artifact_code }}<br /><span class="muted">{{ e.segment_no || '整任务' }}</span></td>
                <td>{{ formatAmount(e.coverage_amount) }}</td>
                <td>{{ e.status }}</td>
                <td>{{ e.receipt_no || '—' }}</td>
                <td class="row-actions">
                  <button v-if="e.status === '处理中'" class="link" :data-testid="`issue-${e.id}`" type="button" @click="issue(e)">签发交接回执</button>
                  <span v-else class="muted">已签发</span>
                </td>
              </tr>
              <tr v-if="!endorsements.length"><td colspan="7" class="empty-state">暂无批单</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div>
        <div class="panel-head"><h3>批单交接回执（途中可核对）</h3></div>
        <div class="table-scroll">
          <table class="data-table">
            <thead><tr><th>回执编号</th><th>批单</th><th>类型/段</th><th>保额</th><th>签发人/时间</th><th>状态</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="r in receipts" :key="r.id" :data-testid="`receipt-row-${r.id}`">
                <td><b>{{ r.receipt_no }}</b></td>
                <td>{{ r.endorsement_no }}</td>
                <td>{{ r.kind }}<br /><span class="muted">{{ r.segment_no }}</span></td>
                <td>{{ formatAmount(r.coverage_amount) }}</td>
                <td>{{ r.issuer }}<br /><span class="muted">{{ r.issued_at }}</span></td>
                <td><span class="badge" :class="receiptClass(r.status)">{{ r.status }}</span></td>
                <td class="row-actions">
                  <button class="link" :data-testid="`ack-${r.receipt_no}`" type="button" @click="ack(r)">承运人核对</button>
                </td>
              </tr>
              <tr v-if="!receipts.length"><td colspan="7" class="empty-state">暂无回执</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- 扫描凭据 + 途中核验 -->
    <section class="panel grid-two">
      <div>
        <div class="panel-head"><h3>到达扫描凭据留存与交接核对</h3></div>
        <div class="table-scroll">
          <table class="data-table">
            <thead><tr><th>扫描号</th><th>段/承运人</th><th>到达时间</th><th>凭据</th><th>状态</th><th>后续交接核对</th></tr></thead>
            <tbody>
              <tr v-for="s in scans" :key="s.id" :data-testid="`scan-row-${s.id}`" :data-status="s.status">
                <td><b>{{ s.scan_no }}</b></td>
                <td>{{ s.segment_no }}<br /><span class="muted">{{ s.driver || s.carrier }}｜{{ s.device }}</span></td>
                <td>{{ s.occurred_at }}</td>
                <td class="cred-cell">{{ s.scan_ref }}<template v-if="s.file_hash"><br /><span class="muted">{{ s.file_hash }}</span></template></td>
                <td><span class="badge" :class="scanClass(s.status)">{{ s.status }}</span></td>
                <td>
                  <div v-if="s.status === '承保待核'" class="reconcile-row">
                    <input v-model="reconcileCodes[s.scan_no]" :data-testid="`reconcile-input-${s.scan_no}`" placeholder="回执号 HJ-xxxx" />
                    <button class="link" :data-testid="`reconcile-${s.scan_no}`" type="button" @click="reconcile(s)">交接核对</button>
                  </div>
                  <span v-else class="muted">{{ s.reconciliation?.receipt_no || '已匹配' }}</span>
                </td>
              </tr>
              <tr v-if="!scans.length"><td colspan="6" class="empty-state">暂无到达扫描</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="verify-box" data-testid="verify-box">
        <h3>运输途中回执核验</h3>
        <p class="muted">承运人手机可输入回执编号（或批单号/扫描号/段号）即时核对。</p>
        <form class="verify-form" @submit.prevent="doVerify">
          <input v-model="verifyCode" data-testid="verify-input" placeholder="如 HJ-0001" />
          <button class="btn primary" data-testid="verify-btn" type="submit" :disabled="busy">核对</button>
        </form>
        <div v-if="verifyResult" class="verify-result" data-testid="verify-result">
          <template v-if="verifyResult.found">
            <p><b>类型：</b>{{ verifyResult.kind }}　<b>有效：</b>{{ verifyResult.valid ? '是' : '否' }}</p>
            <p v-if="verifyResult.message">{{ verifyResult.message }}</p>
            <template v-if="verifyResult.verification">
              <p><b>回执：</b>{{ verifyResult.verification.receipt_no }}（{{ verifyResult.verification.kind }}）</p>
              <p><b>段：</b>{{ verifyResult.verification.segment_no }}　<b>状态：</b>{{ verifyResult.verification.status }}</p>
              <p><b>承保：</b>{{ formatAmount(verifyResult.verification.coverage?.coverage_amount) }}
                <span class="muted">{{ verifyResult.verification.coverage?.insurer }}</span></p>
              <p class="check-line">{{ verifyResult.verification.check_result }}</p>
            </template>
          </template>
          <p v-else class="error-text">未找到该编号</p>
        </div>
      </div>
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  handoffApi,
  formatAmount,
  type ArrivalScan,
  type Endorsement,
  type InvestigateReport,
  type OverviewResult,
  type Receipt,
  type SegmentView,
} from '@/api/handoff'

const busy = ref(false)
const notice = ref<{ type: 'ok' | 'err'; text: string } | null>(null)
const artifactCode = ref('ARTI-0001')
const report = ref<InvestigateReport | null>(null)
const segments = ref<SegmentView[]>([])
const endorsements = ref<Endorsement[]>([])
const receipts = ref<Receipt[]>([])
const scans = ref<ArrivalScan[]>([])
const overview = ref<OverviewResult | null>(null)
const verifyCode = ref('HJ-0001')
const verifyResult = ref<{ found?: boolean; kind?: string; valid?: boolean; message?: string; verification?: any } | null>(null)
const reconcileCodes = reactive<Record<string, string>>({})

const endoForm = reactive({
  artifact_code: 'ARTI-0001',
  kind: '加保',
  segment_no: '',
  coverage_amount: '',
  coverage_scope: '',
  requested_by: '徐晓凤',
  issue_now: true,
})
const scanForm = reactive({
  segment_no: '',
  scan_no: '',
  driver: '',
  occurred_at: '',
  scan_ref: '',
})

const pendingScans = computed(() => scans.value.filter((s) => s.status === '承保待核'))

function notify(type: 'ok' | 'err', text: string) {
  notice.value = { type, text }
}

async function call<T extends { ok?: boolean; message?: string }>(fn: () => Promise<T>): Promise<T | null> {
  busy.value = true
  try {
    const result = await fn()
    if (result && result.ok === false) {
      notify('err', result.message || '操作未通过业务校验')
    } else if (result && result.message) {
      notify('ok', result.message)
    }
    return result
  } catch (error) {
    notify('err', error instanceof Error ? error.message : '操作失败')
    return null
  } finally {
    busy.value = false
  }
}

async function refreshLists() {
  const [seg, endo, rec, scn, ov] = await Promise.all([
    handoffApi.listSegments(),
    handoffApi.listEndorsements(),
    handoffApi.listReceipts(),
    handoffApi.listScans(),
    handoffApi.overview(),
  ])
  segments.value = seg.items
  endorsements.value = endo.items
  receipts.value = rec.items
  scans.value = scn.items
  overview.value = ov
  for (const s of scans.value) {
    if (s.status === '承保待核' && !(s.scan_no in reconcileCodes)) reconcileCodes[s.scan_no] = ''
  }
}

async function loadInvestigate() {
  const code = artifactCode.value.trim()
  if (!code) {
    notify('err', '请输入藏品编号')
    return
  }
  busy.value = true
  try {
    report.value = await handoffApi.investigate(code)
    notify('ok', `已查明 ${code} 的竞赛时序与两段有效承保明细`)
  } catch (error) {
    notify('err', error instanceof Error ? error.message : '查明失败')
  } finally {
    busy.value = false
  }
}

async function loadScenario() {
  const result = await call(() => handoffApi.loadCanonical())
  if (result) {
    artifactCode.value = 'ARTI-0001'
    await refreshLists()
    report.value = await handoffApi.investigate('ARTI-0001')
  }
}

async function clearAll() {
  if (!window.confirm('确定清空批单交接工作流全部数据？')) return
  const result = await call(() => handoffApi.reset('empty'))
  if (result) {
    report.value = null
    await refreshLists()
  }
}

async function submitEndorsement() {
  if (!endoForm.artifact_code.trim()) {
    notify('err', '请填写藏品编号')
    return
  }
  const body: Record<string, unknown> = {
    artifact_code: endoForm.artifact_code.trim(),
    kind: endoForm.kind,
    segment_no: endoForm.segment_no || undefined,
    coverage_amount: endoForm.coverage_amount ? Number(endoForm.coverage_amount) : undefined,
    coverage_scope: endoForm.coverage_scope || undefined,
    requested_by: endoForm.requested_by || undefined,
  }
  if (endoForm.issue_now) {
    const result = await call(() => handoffApi.issueReceiptDirect({ ...body, issuer: endoForm.requested_by || '保险人员' }))
    if (result) await refreshLists()
  } else {
    const result = await call(() => handoffApi.createEndorsement(body))
    if (result) await refreshLists()
  }
}

async function submitScan() {
  if (!scanForm.segment_no) {
    notify('err', '请选择到达运输段')
    return
  }
  const result = await call(() => handoffApi.uploadScan({
    segment_no: scanForm.segment_no,
    scan_no: scanForm.scan_no || undefined,
    driver: scanForm.driver || undefined,
    occurred_at: scanForm.occurred_at || undefined,
    scan_ref: scanForm.scan_ref || undefined,
    device: '承运人手机',
  }))
  if (result) {
    scanForm.scan_no = ''
    scanForm.scan_ref = ''
    await refreshLists()
    if (artifactCode.value) await loadInvestigateSilent()
  }
}

async function loadInvestigateSilent() {
  const code = artifactCode.value.trim()
  if (code) {
    try {
      report.value = await handoffApi.investigate(code)
    } catch {
      /* 报告刷新失败不阻断主流程 */
    }
  }
}

async function issue(e: Endorsement) {
  const result = await call(() => handoffApi.issueEndorsement(e.id, { issuer: '保险人员' }))
  if (result) await refreshLists()
}

async function ack(r: Receipt) {
  const result = await call(() => handoffApi.ackReceipt(r.receipt_no, { carrier: r.segment_no ? '承运人核对' : '承运人' }))
  if (result) await refreshLists()
}

async function reconcile(s: ArrivalScan) {
  const receiptNo = reconcileCodes[s.scan_no]?.trim()
  if (!receiptNo) {
    notify('err', `请先填写要交接核对的回执编号（${s.scan_no}）`)
    return
  }
  const result = await call(() => handoffApi.reconcileScan(s.scan_no, { receipt_no: receiptNo, resolved_by: '保险人员' }))
  if (result) {
    reconcileCodes[s.scan_no] = ''
    await refreshLists()
    await loadInvestigateSilent()
  }
}

async function continueSeg(seg: SegmentView, action: '转运交接' | '到达确认') {
  const result = await call(() => handoffApi.continueSegment(seg.segment_no, { action, operator: '运输经办人' }))
  if (result) {
    await refreshLists()
    await loadInvestigateSilent()
  }
}

async function doVerify() {
  const code = verifyCode.value.trim()
  if (!code) return
  busy.value = true
  try {
    verifyResult.value = await handoffApi.verifyCode(code)
  } catch (error) {
    verifyResult.value = { found: false }
    notify('err', error instanceof Error ? error.message : '核对失败')
  } finally {
    busy.value = false
  }
}

function classificationClass(value?: string): string {
  if (value === '可接续') return 'badge-ok'
  if (value === '承保待核') return 'badge-warn'
  if (value === '承保缺失') return 'badge-bad'
  return 'badge-muted'
}
function kindClass(kind: string): string {
  if (kind === '加保') return 'badge-ok'
  if (kind === '撤保') return 'badge-bad'
  return 'badge-muted'
}
function receiptClass(status: string): string {
  if (status === '已交接') return 'badge-ok'
  if (status === '已核对') return 'badge-warn'
  return 'badge-muted'
}
function scanClass(status: string): string {
  if (status === '已交接核对') return 'badge-ok'
  if (status === '已核保') return 'badge-ok'
  if (status === '承保待核') return 'badge-warn'
  return 'badge-muted'
}

onMounted(async () => {
  await refreshLists()
  await loadInvestigateSilent()
  if (!segments.value.length) {
    // 后端启动时已播种标准情景；若当前库为空则主动载入，保证页面有完整演示。
    await loadScenario()
  }
})
</script>

<style scoped>
.handoff-page { display: block; }
.panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 14px 0;
}
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.panel-head h3, .inner-form h3, .verify-box h3 { margin: 0; font-size: 16px; color: #173c32; }
.grid-two { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; align-items: start; }
@media (max-width: 1100px) { .grid-two { grid-template-columns: 1fr; } }
.notice {
  display: flex; justify-content: space-between; align-items: center; gap: 12px;
  border-radius: 8px; padding: 10px 14px; margin: 10px 0; font-size: 13px;
  border: 1px solid;
}
.notice.ok { background: #eef7f0; border-color: #bfe3c8; color: #1d6b3a; }
.notice.err { background: #fdf1f0; border-color: #f3c2bd; color: #b42318; }
.notice-close { border: none; background: transparent; font-size: 18px; cursor: pointer; color: inherit; }
.investigate-form { display: flex; gap: 8px; }
.investigate-form input, .verify-form input, .reconcile-row input {
  border: 1px solid #9eafa4; border-radius: 6px; padding: 8px 10px; font: inherit; min-width: 220px;
}
.race-banner { border-radius: 10px; padding: 14px 16px; margin-bottom: 12px; border: 1px solid; }
.race-banner.ok { background: #eef7f0; border-color: #bfe3c8; }
.race-banner.warn { background: #fff7e8; border-color: #ecd29a; }
.race-title { font-weight: 700; font-size: 14px; }
.race-verdict { font-size: 15px; margin: 6px 0; }
.race-meta { font-size: 12px; color: var(--muted); line-height: 1.7; }
.conclusion { background: #f6f9f7; border-left: 4px solid #175849; padding: 12px 14px; border-radius: 6px; font-size: 13.5px; line-height: 1.9; }
.segment-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin: 14px 0; }
.coverage-card { border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; background: #fcfdfc; }
.coverage-card header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.coverage-card dl { margin: 0; display: grid; grid-template-columns: 72px 1fr; gap: 6px 10px; font-size: 12.5px; }
.coverage-card dt { color: var(--muted); }
.coverage-card dd { margin: 0; line-height: 1.6; }
.amount { font-size: 17px; color: #175849; font-family: 'IBM Plex Mono', monospace; }
.source { color: var(--muted); font-size: 12px; }
.scope { color: #334; margin-top: 2px; }
.uniqueness { font-size: 12.5px; color: #344e40; background: #e6ede7; border-radius: 6px; padding: 10px 12px; line-height: 1.7; }
.panel-empty, .muted { color: var(--muted); font-size: 13px; }
.badge { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; white-space: nowrap; }
.badge-ok { background: #dce9cc; color: #163e32; }
.badge-warn { background: #fdecc8; color: #8a5a00; }
.badge-bad { background: #f6d7d3; color: #9b1c12; }
.badge-muted { background: #e7ebe8; color: #50665e; }
.inner-form h3 { margin-bottom: 10px; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.form-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
.form-grid label.wide { grid-column: 1 / -1; }
.form-grid label.check { flex-direction: row; align-items: center; gap: 6px; color: #344e40; }
.form-grid input, .form-grid select { border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; font: inherit; }
.inner-form .btn { margin-top: 12px; }
.form-hint { font-size: 12px; color: var(--muted); margin: 8px 0 0; line-height: 1.6; }
.cred-cell { font-size: 12px; word-break: break-all; max-width: 220px; }
.reconcile-row { display: flex; gap: 6px; align-items: center; }
.reconcile-row input { min-width: 130px; padding: 6px 8px; font-size: 12px; }
.verify-box { border: 1px dashed var(--border); border-radius: 10px; padding: 14px; background: #fafbfc; }
.verify-form { display: flex; gap: 8px; margin: 10px 0; }
.verify-form input { flex: 1; min-width: 0; }
.verify-result { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; line-height: 1.8; }
.check-line { color: #1d6b3a; font-weight: 600; }
@media (max-width: 720px) {
  .form-grid { grid-template-columns: 1fr; }
  .investigate-form { flex-direction: column; }
  .investigate-form input { min-width: 0; }
}
</style>
