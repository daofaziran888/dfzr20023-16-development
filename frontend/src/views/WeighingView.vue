<template>
  <section class="page weighing-page" data-testid="weighing-page">
    <header class="page-head">
      <div>
        <h2>过磅清单导入与过磅计价</h2>
        <p class="page-desc">
          导入供应商交接磅单，按每行实际度量（0.8t、350kg 等统一换算 kg）计价，
          生成过磅入账凭据并按实收量报应付；更正可追溯，付款凭原付款号银行核实，
          100 元差额可原路退款或经双方确认抵扣同一供应商下一张应付。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" data-testid="reload-weighing" type="button" @click="refreshAll">刷新</button>
        <button class="btn primary" data-testid="load-w6-demo" type="button" :disabled="busyKey === 'demo'" @click="loadDemo">
          {{ busyKey === 'demo' ? '装载中…' : '载入 W6 标准场景' }}
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card"><span class="stat-label">当前磅单行（版本）</span><strong class="stat-value">{{ state?.summary.current_line_count ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">过磅入账凭据</span><strong class="stat-value">{{ state?.summary.voucher_count ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">应付单</span><strong class="stat-value">{{ state?.summary.payable_count ?? 0 }}</strong></article>
      <article class="stat-card"><span class="stat-label">待处置溢付（元）</span><strong class="stat-value credit">{{ state?.summary.open_credit_amount ?? 0 }}</strong></article>
    </div>

    <nav class="tabs" aria-label="过磅计价页签">
      <button v-for="t in tabs" :key="t.key" type="button"
              :class="['tab', { active: tab === t.key }]"
              :data-testid="`tab-${t.key}`" @click="tab = t.key">{{ t.label }}</button>
    </nav>

    <p v-if="errorMessage" class="error-text banner" role="alert" data-testid="weighing-error">{{ errorMessage }}</p>
    <p v-if="infoMessage" class="info-text banner" role="status" data-testid="weighing-info">{{ infoMessage }}</p>

    <!-- ============================ 导入 ============================ -->
    <div v-if="tab === 'import'" class="panel">
      <div class="panel-grid">
        <div class="card form-card">
          <h3>交接文件导入</h3>
          <label class="field">
            <span>交接文件（CSV，含表头；也可直接粘贴内容）</span>
            <input type="file" data-testid="weighing-file" accept=".csv,.txt,text/csv" @change="onFileChange" />
            <small v-if="fileName" class="muted">已选择：{{ fileName }}</small>
          </label>
          <label class="field">
            <span>CSV 内容</span>
            <textarea v-model="csvContent" data-testid="weighing-csv" rows="9"
              placeholder="磅单号,行号,供应商,饲料类型,重量,单位,单价…&#10;W6,2,泉州旺牧饲料有限公司,豆粕,350kg,kg,2.0"></textarea>
          </label>
          <div class="form-row">
            <label class="field inline">
              <span>仓管经办人</span>
              <input v-model="operator" data-testid="weighing-operator" />
            </label>
            <button class="btn ghost" type="button" data-testid="fill-template" @click="fillTemplate">填入 W6 示例</button>
            <button class="btn primary" type="button" data-testid="weighing-import" :disabled="importing" @click="submitImport">
              {{ importing ? '导入计价中…' : '导入并逐行计价' }}
            </button>
          </div>
          <details class="flow-help">
            <summary>处理规则与 W6 叙事时序</summary>
            <ol>
              <li>每行按实际度量换算 kg：0.8t=800kg、350kg=350kg，同车两行合计 1150kg；缺单位行拒绝计价。</li>
              <li>同一「磅单号+行号」重复上传只返回重复结果，不新增应付。</li>
              <li>第二份文件 W6#2 由 350kg 更正为 300kg（-50kg/-100 元），生成更正凭据并可追溯原凭据。</li>
              <li>付款中断恢复必须先凭原付款号银行核实；银行实扣 700 后更正才入账时，已付 700 金额锁定。</li>
              <li>100 元溢付：核实后可原路退款，或双方确认抵扣同一供应商下一张应付，不能跨供应商。</li>
            </ol>
          </details>
        </div>

        <div class="card result-card">
          <h3>仓管逐行磅单处理结果</h3>
          <div v-if="lastImport?.message" class="import-summary" data-testid="import-summary">
            <p>{{ lastImport.message }}</p>
            <p v-if="lastImport.totals" class="muted">本批有效度量合计：<strong>{{ lastImport.totals.measured_weight_kg }} kg</strong></p>
          </div>
          <p v-else class="muted">导入后这里逐行返回：计价入账 / 重复忽略 / 更正 / 缺单位拒绝，以及凭据号与应付单号。</p>
          <div class="table-scroll">
            <table class="data-table result-table">
              <thead>
                <tr><th>磅单行</th><th>处理结果</th><th>原始度量</th><th>实重(kg)</th><th>单价</th><th>金额(元)</th><th>凭据 / 应付</th><th>说明</th></tr>
              </thead>
              <tbody>
                <tr v-for="r in displayedResults" :key="`${r.file_row ?? ''}-${r.line_key}-${r.outcome}`"
                    :data-testid="`import-result-${r.line_key}`" :data-outcome="r.outcome">
                  <td class="nowrap">{{ r.line_key }}</td>
                  <td><span :class="['badge', `outcome-${r.outcome}`]">{{ r.status }}</span></td>
                  <td class="nowrap">{{ r.raw_weight ?? '—' }}</td>
                  <td>{{ r.weight_kg ?? '—' }}</td>
                  <td>{{ r.price_per_kg ?? '—' }}</td>
                  <td>{{ r.amount ?? '—' }}</td>
                  <td class="small">
                    <div v-if="r.voucher_no">{{ r.voucher_no }}</div>
                    <div v-if="r.payable_no" class="muted">{{ r.payable_no }}</div>
                    <div v-if="r.credit_no" class="credit-text">差额 {{ r.credit_no }}</div>
                  </td>
                  <td class="msg-cell">{{ r.message }}</td>
                </tr>
                <tr v-if="!displayedResults.length"><td colspan="8" class="empty-state">暂无导入结果</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="card">
        <h3>导入批次（点击查看该批逐行结果）</h3>
        <div class="table-scroll">
          <table class="data-table">
            <thead><tr><th>批次号</th><th>文件</th><th>时间</th><th>仓管</th><th>总行</th><th>入账</th><th>更正</th><th>重复</th><th>拒绝</th><th></th></tr></thead>
            <tbody>
              <tr v-for="b in (state?.doc.batches ?? []).slice().reverse()" :key="b.batch_no"
                  :data-testid="`batch-${b.batch_no}`">
                <td class="nowrap">{{ b.batch_no }}</td>
                <td>{{ b.filename }}</td>
                <td class="nowrap">{{ b.imported_at }}</td>
                <td>{{ b.operator }}</td>
                <td>{{ b.total }}</td>
                <td>{{ b.accepted }}</td>
                <td>{{ b.corrected }}</td>
                <td>{{ b.duplicate }}</td>
                <td>{{ b.rejected }}</td>
                <td><button class="link" type="button" :data-testid="`view-batch-${b.batch_no}`" @click="viewBatch(b)">查看结果</button></td>
              </tr>
              <tr v-if="!state?.doc.batches.length"><td colspan="10" class="empty-state">还没有导入批次</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ============================ 磅单/凭据 ============================ -->
    <div v-if="tab === 'slips'" class="panel">
      <div class="card">
        <div class="section-head">
          <h3>磅单行版本与更正追溯</h3>
          <label class="field inline">
            <span>按磅单号筛选</span>
            <input v-model="slipFilter" data-testid="slip-filter" placeholder="如 W6" />
          </label>
        </div>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>行版本</th><th>磅单#行</th><th>供应商</th><th>版本</th><th>类型</th><th>原始度量</th><th>重量kg</th><th>单价</th><th>金额</th><th>更正自</th><th>当前</th><th>凭据</th></tr>
            </thead>
            <tbody>
              <tr v-for="v in filteredLines" :key="v.id" :data-testid="`line-version-${v.id}`" :class="{ superseded: !v.is_current }">
                <td class="nowrap">{{ v.id }}</td>
                <td class="nowrap">{{ v.slip_no }}#{{ v.line_no }}</td>
                <td>{{ v.supplier }}</td>
                <td>v{{ v.version }}</td>
                <td><span :class="['badge', v.kind === 'correction' ? 'outcome-corrected' : 'outcome-accepted']">{{ v.kind === 'correction' ? '更正' : '原始' }}</span></td>
                <td class="nowrap">{{ v.raw_weight }}</td>
                <td>{{ v.weight_kg }}</td>
                <td>{{ v.price_per_kg ?? '—' }}</td>
                <td>{{ v.amount ?? '—' }}</td>
                <td class="small">{{ v.correction_of_id ?? '—' }}</td>
                <td>{{ v.is_current ? '是' : '已被取代' }}</td>
                <td class="small">{{ v.voucher_no }}</td>
              </tr>
              <tr v-if="!filteredLines.length"><td colspan="12" class="empty-state">暂无磅单行</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <h3>过磅入账凭据（成本核算复核依据）</h3>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>凭据号</th><th>类型</th><th>磅单#行</th><th>供应商</th><th>重量kg</th><th>金额</th><th>原凭据</th><th>差额kg/元</th><th>复核状态</th><th>操作</th></tr>
            </thead>
            <tbody>
              <tr v-for="v in filteredVouchers" :key="v.voucher_no" :data-testid="`voucher-${v.voucher_no}`">
                <td class="nowrap">{{ v.voucher_no }}</td>
                <td>{{ v.kind === 'correction' ? '更正凭据' : '入账凭据' }}</td>
                <td class="nowrap">{{ v.slip_no }}#{{ v.line_no }}</td>
                <td>{{ v.supplier }}</td>
                <td>{{ v.weight_kg }}</td>
                <td>{{ v.amount }}</td>
                <td class="small">{{ v.original_voucher_no ?? '—' }}</td>
                <td class="small">
                  <span v-if="v.delta_kg != null">{{ v.delta_kg }}kg / {{ v.delta_amount }}元</span>
                  <span v-else>—</span>
                </td>
                <td><span :class="['badge', v.review_status === '已复核' ? 'state-done' : 'state-pending']">{{ v.review_status }}</span>
                  <div v-if="v.reviewed_by" class="muted small">{{ v.reviewed_by }} {{ v.reviewed_at }}</div>
                </td>
                <td>
                  <button v-if="v.review_status !== '已复核'" class="link" type="button"
                          :data-testid="`review-voucher-${v.voucher_no}`"
                          :disabled="busyKey === v.voucher_no" @click="reviewVoucher(v)">成本核算复核</button>
                  <span v-else class="muted">已复核</span>
                </td>
              </tr>
              <tr v-if="!filteredVouchers.length"><td colspan="10" class="empty-state">暂无凭据</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ============================ 供应商付款页 ============================ -->
    <div v-if="tab === 'payment'" class="panel" data-testid="supplier-payment-panel">
      <div class="card supplier-bar">
        <label class="field inline">
          <span>选择供应商打开付款页</span>
          <select v-model="supplierName" data-testid="supplier-select" @change="onSupplierChange">
            <option value="">— 请选择供应商 —</option>
            <option v-for="name in supplierOptions" :key="name" :value="name">{{ name }}</option>
          </select>
        </label>
        <button class="btn primary" type="button" data-testid="open-supplier-page" :disabled="!supplierName || loadingPage" @click="openSupplier(supplierName)">
          {{ loadingPage ? '读取中…' : '打开付款页' }}
        </button>
        <span v-if="page" class="muted">数据更新于最近一次操作</span>
      </div>

      <div v-if="!page" class="card empty-hint">
        <p>请选择供应商打开付款页。可先在「导入」页导入交接文件，或点击右上角「载入 W6 标准场景」体验完整链路。</p>
      </div>

      <template v-else>
        <div class="guidance card" data-testid="next-steps">
          <h3>财务处置指引（更正与付款相遇时）</h3>
          <ul v-if="page.guidance.length">
            <li v-for="g in page.guidance" :key="g.testid" :data-testid="g.testid">
              <strong>[{{ g.actor }}]</strong> {{ g.action }}
              <div class="muted small">{{ g.detail }}</div>
            </li>
          </ul>
          <p v-else class="muted">当前没有待办的核实或处置事项。</p>
        </div>

        <div class="stat-row">
          <article class="stat-card"><span class="stat-label">应付合计(元)</span><strong class="stat-value">{{ page.totals.reported }}</strong></article>
          <article class="stat-card"><span class="stat-label">银行已扣(元)</span><strong class="stat-value">{{ page.totals.paid }}</strong></article>
          <article class="stat-card"><span class="stat-label">抵扣(元)</span><strong class="stat-value">{{ page.totals.offset }}</strong></article>
          <article class="stat-card"><span class="stat-label">待付(元)</span><strong class="stat-value">{{ page.totals.due }}</strong></article>
          <article class="stat-card"><span class="stat-label">溢付可处置(元)</span><strong class="stat-value credit">{{ page.totals.credit_open }}</strong></article>
        </div>

        <!-- 差额事项 -->
        <div class="card">
          <h3>更正差额 / 溢付事项（仅限本供应商）</h3>
          <div v-if="!page.credits.length" class="muted">暂无更正差额事项。</div>
          <div v-for="c in page.credits" :key="c.credit_no" class="credit-card"
               :data-testid="`credit-${c.credit_no}`" :data-state="c.state">
            <div class="credit-head">
              <span class="credit-no">{{ c.credit_no }}</span>
              <span class="badge state-badge" :data-state="c.state">{{ c.state }}</span>
              <strong class="credit-amount">{{ c.amount }} 元</strong>
              <span class="muted small">{{ c.slip_no }}#{{ c.line_no }} 更正差额 {{ c.delta_kg ?? '—' }}kg</span>
            </div>
            <div class="credit-links small muted">
              原凭据 {{ c.original_voucher_no ?? '—' }} ｜ 更正凭据 {{ c.correction_voucher_no ?? '—' }} ｜
              原付款号 {{ c.original_payment_no ?? '—' }} ｜ 银行扣款事实：{{ c.cash_confirmed ? '已确认' : '待核实' }}
            </div>
            <div v-if="c.verification" class="verify-note small">
              已核实：{{ c.verification.by }} · {{ c.verification.at }} · {{ c.verification.note }}
            </div>
            <div class="credit-actions">
              <button v-if="c.state === '待核实'" class="btn primary" type="button"
                      :data-testid="`credit-verify-${c.credit_no}`"
                      :disabled="busyKey === c.credit_no" @click="verifyCredit(c)">核实原凭据与差额</button>
              <button v-if="c.state === '待银行核实'" class="btn" type="button" disabled
                      :data-testid="`credit-bank-pending-${c.credit_no}`">
                待原付款号银行核实，暂不能记为退款事实
              </button>
              <template v-if="c.state === '可处置'">
                <button class="btn primary" type="button" :data-testid="`credit-refund-${c.credit_no}`"
                        :disabled="busyKey === c.credit_no" @click="refundCredit(c)">原路退回 {{ c.amount }} 元</button>
                <span class="offset-inline">
                  <select v-model="offsetTargets[c.credit_no]" data-testid="offset-target"
                          :data-credit="c.credit_no">
                    <option value="">选择同供应商下一张应付…</option>
                    <option v-for="p in offsetTargetsFor(c)" :key="p.payable_no" :value="p.payable_no">
                      {{ p.payable_no }}（{{ p.slip_no }}#{{ p.line_no }}，待付 {{ payableDue(p) }} 元）
                    </option>
                  </select>
                  <button class="btn" type="button" :data-testid="`credit-offset-${c.credit_no}`"
                          :disabled="busyKey === c.credit_no" @click="startOffset(c)">双方确认后抵扣</button>
                </span>
              </template>
              <span v-if="c.state === '退款中'" class="badge state-pending">退款单 {{ c.refund?.refund_no }} 处理中</span>
              <span v-if="c.state === '已退款'" class="badge state-done">已原路退款</span>
              <span v-if="c.state === '抵扣待确认'" class="badge state-pending">抵扣协议 {{ c.offset_agreement_no }} 待双方确认</span>
              <span v-if="c.state === '已抵扣'" class="badge state-done">已抵扣 {{ c.offset?.offset_no }} → {{ c.offset?.target_payable_no }}</span>
            </div>

            <!-- 抵扣协议双方确认 -->
            <div v-for="o in offsetsOfCredit(c.credit_no)" :key="o.offset_no" class="offset-box"
                 :data-testid="`offset-${o.offset_no}`">
              <div class="small">
                抵扣协议 <strong>{{ o.offset_no }}</strong>：{{ o.amount }} 元 → {{ o.target_payable_no }}；
                供应商确认：<strong :class="o.confirmations.supplier ? 'yes' : 'no'">{{ o.confirmations.supplier ? '已确认' : '未确认' }}</strong>；
                财务确认：<strong :class="o.confirmations.finance ? 'yes' : 'no'">{{ o.confirmations.finance ? '已确认' : '未确认' }}</strong>；
                状态：{{ o.status }}
              </div>
              <div v-if="o.status === '待双方确认'" class="row-actions">
                <button class="btn" type="button" :data-testid="`offset-confirm-supplier-${o.offset_no}`"
                        :disabled="busyKey === o.offset_no" @click="confirmOffset(o, 'supplier')">供应商确认</button>
                <button class="btn primary" type="button" :data-testid="`offset-confirm-finance-${o.offset_no}`"
                        :disabled="busyKey === o.offset_no" @click="confirmOffset(o, 'finance')">财务确认并生效</button>
                <button class="btn ghost" type="button" :data-testid="`offset-cancel-${o.offset_no}`"
                        @click="cancelOffset(o)">取消协议</button>
              </div>
            </div>
          </div>
          <p v-if="page.credits.length" class="muted small">
            隔离规则：溢付额度归属于本供应商，抵扣目标只能是本供应商未结清应付；其他供应商的应付在后端会被拒绝。
          </p>
        </div>

        <!-- 应付单 -->
        <div class="card">
          <h3>应付单（按实收量计价，更正只保留唯一当前口径）</h3>
          <div class="table-scroll">
            <table class="data-table">
              <thead>
                <tr><th>应付单号</th><th>磅单#行</th><th>饲料</th><th>当前kg</th><th>单价</th><th>应付金额</th><th>已扣</th><th>已抵扣</th><th>待付</th><th>状态</th><th>操作</th></tr>
              </thead>
              <tbody>
                <tr v-for="p in page.payables" :key="p.payable_no" :data-testid="`payable-${p.payable_no}`" :data-status="p.status">
                  <td class="nowrap">{{ p.payable_no }}<div v-if="p.supplementary_of" class="muted small">补价自 {{ p.supplementary_of }}</div></td>
                  <td class="nowrap">{{ p.slip_no }}#{{ p.line_no }}</td>
                  <td>{{ p.feed_type }}</td>
                  <td>{{ p.current_weight_kg }}</td>
                  <td>{{ p.price_per_kg }}</td>
                  <td>{{ p.reported_amount }}</td>
                  <td>{{ p.paid_amount }}</td>
                  <td>{{ p.offset_amount }}</td>
                  <td><strong>{{ payableDue(p) }}</strong></td>
                  <td><span :class="['badge', payableBadge(p.status)]">{{ p.status }}</span>
                    <div v-if="p.opened" class="muted small">财务已打开 {{ p.opened_at }}</div>
                  </td>
                  <td class="row-actions">
                    <button class="link" type="button" :data-testid="`open-payable-${p.payable_no}`"
                            :disabled="p.opened || busyKey === p.payable_no" @click="openPayable(p)">
                      {{ p.opened ? '已打开' : '打开应付单' }}
                    </button>
                    <button class="link" type="button" :data-testid="`pay-full-${p.payable_no}`"
                            :disabled="payableDue(p) <= 0 || hasActivePayment(p) || busyKey === `pay-${p.payable_no}`"
                            @click="payFull(p)">发起全额付款</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- 付款与银行核实 -->
        <div class="card">
          <h3>付款单与原付款号银行核实</h3>
          <div class="table-scroll">
            <table class="data-table">
              <thead>
                <tr><th>付款号</th><th>应付单</th><th>金额</th><th>状态</th><th>银行核实</th><th>操作</th></tr>
              </thead>
              <tbody>
                <tr v-for="pay in page.payments" :key="pay.payment_no"
                    :data-testid="`payment-${pay.payment_no}`" :data-status="pay.status">
                  <td class="nowrap">{{ pay.payment_no }}</td>
                  <td class="nowrap">{{ pay.payable_no }}</td>
                  <td>{{ pay.amount }}</td>
                  <td><span :class="['badge', paymentBadge(pay.status)]">{{ pay.status }}</span></td>
                  <td class="small">
                    <span v-if="pay.bank_verification">{{ pay.bank_verification.bank_status }}<span v-if="pay.bank_verification.deducted_amount != null"> / 实扣 {{ pay.bank_verification.deducted_amount }}</span></span>
                    <span v-else class="muted">未核实</span>
                  </td>
                  <td class="row-actions">
                    <button v-if="pay.status === '在途'" class="link" type="button"
                            :data-testid="`interrupt-${pay.payment_no}`" @click="interruptPayment(pay)">标记中断</button>
                    <button class="link" type="button" :data-testid="`verify-bank-${pay.payment_no}`"
                            :disabled="busyKey === `verify-${pay.payment_no}`" @click="verifyBank(pay)">银行核实</button>
                    <button v-if="pay.status === '已中断' || pay.status === '在途'" class="link" type="button"
                            :data-testid="`resume-${pay.payment_no}`"
                            :disabled="!pay.bank_verification || busyKey === `resume-${pay.payment_no}`"
                            @click="resumePayment(pay)">恢复付款（先核实）</button>
                    <button class="link" type="button" :data-testid="`bank-event-${pay.payment_no}`"
                            :disabled="pay.status === '已扣款'" @click="simulateDeduction(pay)">登记银行扣款回单(模拟)</button>
                  </td>
                </tr>
                <tr v-if="!page.payments.length"><td colspan="6" class="empty-state">暂无付款单</td></tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- 退款 -->
        <div class="card" v-if="page.refunds.length">
          <h3>原路退款单</h3>
          <div class="table-scroll">
            <table class="data-table">
              <thead><tr><th>退款号</th><th>差额事项</th><th>金额</th><th>路径</th><th>原付款号</th><th>状态</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="r in page.refunds" :key="r.refund_no" :data-testid="`refund-${r.refund_no}`">
                  <td class="nowrap">{{ r.refund_no }}</td>
                  <td>{{ r.credit_no }}</td>
                  <td>{{ r.amount }}</td>
                  <td>{{ r.route }}</td>
                  <td class="nowrap">{{ r.original_payment_no ?? '—' }}</td>
                  <td><span :class="['badge', r.status === '已退款' ? 'state-done' : 'state-pending']">{{ r.status }}</span></td>
                  <td class="row-actions">
                    <button v-if="r.status !== '已退款'" class="link" type="button"
                            :data-testid="`refund-bank-event-${r.refund_no}`" @click="simulateRefund(r)">登记退款到账回单(模拟)</button>
                    <button v-if="r.status !== '已退款'" class="link" type="button"
                            :data-testid="`verify-refund-${r.refund_no}`" @click="verifyRefund(r)">银行核实退款</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </template>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  confirmOffset as apiConfirmOffset,
  cancelOffset as apiCancelOffset,
  createPayment as apiCreatePayment,
  createRefund as apiCreateRefund,
  getSupplierPage,
  getWeighingState,
  importWeighing,
  interruptPayment as apiInterrupt,
  loadWDemo,
  openPayable as apiOpenPayable,
  payableDue,
  recordBankEvent,
  reviewVoucher as apiReviewVoucher,
  resumePayment as apiResume,
  verifyCredit as apiVerifyCredit,
  verifyPaymentBank as apiVerifyBank,
  verifyRefundBank as apiVerifyRefund,
  prepareOffset as apiPrepareOffset,
  type BatchSummary,
  type Credit,
  type LineResult,
  type OffsetAgreement,
  type Payment,
  type Payable,
  type Refund,
  type Voucher,
  type WeighingState,
} from '@/api/weighing'

const tabs = [
  { key: 'import', label: '① 过磅清单导入' },
  { key: 'slips', label: '② 磅单与凭据链' },
  { key: 'payment', label: '③ 供应商付款页' },
] as const

const W6_TEMPLATE = `磅单号,行号,供应商,饲料类型,车号,重量,单位,单价,采购日期,经办人
W6,1,泉州旺牧饲料有限公司,膨化配合饲料,闽C·D8866,0.8t,t,3.0,2026-12-04,仓管阿强
W6,2,泉州旺牧饲料有限公司,豆粕,闽C·D8866,350kg,kg,2.0,2026-12-04,仓管阿强
W7,1,泉州旺牧饲料有限公司,麸皮,闽C·D8867,600,,1.5,2026-12-04,仓管阿强
`

const state = ref<WeighingState | null>(null)
const tab = ref<(typeof tabs)[number]['key']>('import')
const errorMessage = ref('')
const infoMessage = ref('')
const busyKey = ref('')

const csvContent = ref('')
const fileName = ref('')
const operator = ref('仓管阿强')
const importing = ref(false)
const lastImport = ref<{ message?: string; totals?: { measured_weight_kg: number } } | null>(null)
const displayedResults = ref<LineResult[]>([])

const slipFilter = ref('')
const supplierName = ref('')
const page = ref<Awaited<ReturnType<typeof getSupplierPage>> | null>(null)
const loadingPage = ref(false)
const offsetTargets = ref<Record<string, string>>({})

const supplierOptions = computed(() => {
  const names = (state.value?.doc.suppliers ?? []).map((s) => s.name)
  if (supplierName.value && !names.includes(supplierName.value)) names.push(supplierName.value)
  return names
})

const filteredLines = computed(() => {
  const lines = state.value?.doc.line_versions ?? []
  const kw = slipFilter.value.trim().toLowerCase()
  if (!kw) return lines.slice().reverse()
  return lines.filter((v) => v.slip_no.toLowerCase().includes(kw) || v.supplier.toLowerCase().includes(kw)).slice().reverse()
})

const filteredVouchers = computed(() => {
  const vouchers = state.value?.doc.vouchers ?? []
  const kw = slipFilter.value.trim().toLowerCase()
  if (!kw) return vouchers.slice().reverse()
  return vouchers.filter((v) => v.voucher_no.toLowerCase().includes(kw) || v.slip_no.toLowerCase().includes(kw)).slice().reverse()
})

function setError(error: unknown) {
  errorMessage.value = error instanceof Error ? error.message : '操作失败'
  infoMessage.value = ''
}

async function refreshState() {
  state.value = await getWeighingState()
}

async function refreshPage() {
  if (!supplierName.value) {
    page.value = null
    return
  }
  loadingPage.value = true
  try {
    page.value = await getSupplierPage(supplierName.value)
  } finally {
    loadingPage.value = false
  }
}

async function refreshAll() {
  errorMessage.value = ''
  try {
    await refreshState()
    await refreshPage()
  } catch (error) {
    setError(error)
  }
}

async function runAction(key: string, fn: () => Promise<{ ok?: boolean; message?: string }>, successPrefix = '操作完成') {
  if (busyKey.value) return
  busyKey.value = key
  errorMessage.value = ''
  try {
    const result = await fn()
    if (result.ok === false) {
      errorMessage.value = result.message || '业务规则校验未通过'
    } else {
      infoMessage.value = result.message || successPrefix
    }
    await refreshState()
    await refreshPage()
  } catch (error) {
    setError(error)
  } finally {
    busyKey.value = ''
  }
}

function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  fileName.value = file.name
  file.text().then((text) => {
    csvContent.value = text
  }).catch(() => setError(new Error('文件读取失败')))
}

function fillTemplate() {
  csvContent.value = W6_TEMPLATE
  fileName.value = 'W6_交接文件_第一批.csv（示例）'
  errorMessage.value = ''
}

async function submitImport() {
  if (!csvContent.value.trim()) {
    errorMessage.value = '请先选择交接文件或粘贴 CSV 内容'
    return
  }
  importing.value = true
  errorMessage.value = ''
  try {
    const result = await importWeighing({
      content: csvContent.value,
      filename: fileName.value || '供应商交接文件.csv',
      operator: operator.value || '仓管',
    })
    if (!result.ok) {
      errorMessage.value = result.message || '导入失败'
      return
    }
    lastImport.value = { message: result.message, totals: result.totals }
    displayedResults.value = result.results ?? []
    infoMessage.value = result.message || '导入完成'
    await refreshState()
  } catch (error) {
    setError(error)
  } finally {
    importing.value = false
  }
}

function viewBatch(batch: BatchSummary & { results?: LineResult[] }) {
  displayedResults.value = batch.results ?? []
  lastImport.value = { message: `批次 ${batch.batch_no}（${batch.filename}）的逐行处理结果`, totals: undefined }
  infoMessage.value = `已切换到批次 ${batch.batch_no} 的逐行结果`
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

async function loadDemo() {
  busyKey.value = 'demo'
  errorMessage.value = ''
  try {
    const report = await loadWDemo(true)
    if (!report.ok) {
      errorMessage.value = report.message || '场景装载失败'
      return
    }
    await refreshState()
    if (report.supplier) {
      supplierName.value = report.supplier
      await refreshPage()
    }
    tab.value = 'payment'
    infoMessage.value = `W6 场景已装载：银行已实际扣 ${report.ids?.w6_payment_no ? '700 元（' + report.ids.w6_payment_no + '）' : ''}，300kg 更正随后入账，100 元差额 ${report.ids?.w6_credit_no} 可在本页核实后退款或抵扣 W8`
  } catch (error) {
    setError(error)
  } finally {
    busyKey.value = ''
  }
}

async function onSupplierChange() {
  await openSupplier(supplierName.value)
}

async function openSupplier(name: string) {
  if (!name) {
    page.value = null
    return
  }
  errorMessage.value = ''
  await refreshPage()
}

function offsetTargetsFor(c: Credit): Payable[] {
  if (!page.value) return []
  return page.value.payables.filter((p) => payableDue(p) > 0 && p.supplier === c.supplier)
}

function offsetsOfCredit(creditNo: string): OffsetAgreement[] {
  return (page.value?.offsets ?? []).filter((o) => o.credit_no === creditNo)
}

function hasActivePayment(p: Payable): boolean {
  return (page.value?.payments ?? []).some(
    (pay) => pay.payable_no === p.payable_no && (pay.status === '在途' || pay.status === '已中断'),
  )
}

function payableBadge(status: string): string {
  if (status === '已付款' || status === '已结清' || status === '已抵扣') return 'state-done'
  if (status === '部分付款' || status === '付款中') return 'state-pending'
  return 'state-todo'
}

function paymentBadge(status: string): string {
  if (status === '已扣款') return 'state-done'
  if (status === '扣款失败') return 'outcome-rejected'
  return 'state-pending'
}

async function openPayable(p: Payable) {
  await runAction(`open-${p.payable_no}`, () => apiOpenPayable(p.payable_no))
}

async function payFull(p: Payable) {
  await runAction(`pay-${p.payable_no}`, () => apiCreatePayment({ payable_no: p.payable_no, operator: '财务' }))
}

async function interruptPayment(pay: Payment) {
  await runAction(`interrupt-${pay.payment_no}`, () => apiInterrupt(pay.payment_no))
}

async function verifyBank(pay: Payment) {
  await runAction(`verify-${pay.payment_no}`, () => apiVerifyBank(pay.payment_no))
}

async function resumePayment(pay: Payment) {
  await runAction(`resume-${pay.payment_no}`, () => apiResume(pay.payment_no))
}

async function simulateDeduction(pay: Payment) {
  await runAction(`event-${pay.payment_no}`, () => recordBankEvent({
    ref_no: pay.payment_no, status: 'deducted', amount: pay.amount, kind: 'payment',
    bank_reference: `BK-${pay.payment_no}-700`, note: '模拟银行实际扣款回单',
  }), '银行扣款回单已登记')
}

async function reviewVoucher(v: Voucher) {
  await runAction(`rv-${v.voucher_no}`, () => apiReviewVoucher(v.voucher_no, '成本核算', '对照过磅入账凭据复核更正'))
}

async function verifyCredit(c: Credit) {
  await runAction(c.credit_no, () => apiVerifyCredit(c.credit_no))
}

async function refundCredit(c: Credit) {
  await runAction(`refund-${c.credit_no}`, () => apiCreateRefund(c.credit_no))
}

async function simulateRefund(r: Refund) {
  await runAction(`refund-event-${r.refund_no}`, () => recordBankEvent({
    ref_no: r.refund_no, status: 'refunded', amount: r.amount, kind: 'refund',
    note: '模拟银行退款到账回单',
  }), '退款到账回单已登记')
}

async function verifyRefund(r: Refund) {
  await runAction(`vr-${r.refund_no}`, () => apiVerifyRefund(r.refund_no))
}

async function startOffset(c: Credit) {
  const target = offsetTargets.value[c.credit_no]
  if (!target) {
    errorMessage.value = '请先选择同一供应商下一张未结清应付作为抵扣目标'
    return
  }
  await runAction(`offset-${c.credit_no}`, () => apiPrepareOffset(c.credit_no, target))
}

async function confirmOffset(o: OffsetAgreement, party: 'supplier' | 'finance') {
  await runAction(`off-${o.offset_no}-${party}`, () => apiConfirmOffset(o.offset_no, party))
}

async function cancelOffset(o: OffsetAgreement) {
  await runAction(`cancel-${o.offset_no}`, () => apiCancelOffset(o.offset_no))
}

onMounted(refreshAll)
</script>

<style scoped>
.weighing-page h2 { margin-bottom: 4px; }
.tabs { display: flex; gap: 8px; margin: 14px 0; flex-wrap: wrap; }
.tab { border: 1px solid var(--border); background: #fff; border-radius: 8px 8px 0 0; padding: 10px 18px; cursor: pointer; font-size: 14px; color: #344e40; }
.tab.active { background: var(--brand); color: #fff; border-color: var(--brand); font-weight: 700; }
.panel { display: flex; flex-direction: column; gap: 14px; }
.card { background: #fff; border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
.card h3 { margin: 0 0 12px; font-size: 16px; }
.panel-grid { display: grid; grid-template-columns: minmax(320px, 5fr) minmax(0, 7fr); gap: 14px; align-items: start; }
@media (max-width: 1100px) { .panel-grid { grid-template-columns: 1fr; } }
.form-card .field { display: block; margin-bottom: 12px; }
.field > span { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
.field input[type='text'], .field input:not([type]), .field textarea, .field select { width: 100%; border: 1px solid #9eafa4; border-radius: 6px; padding: 8px; font: inherit; }
.field.inline { display: flex; align-items: center; gap: 8px; }
.field.inline > span { margin: 0; white-space: nowrap; }
.field.inline input, .field.inline select { width: auto; min-width: 160px; }
.form-row { display: flex; gap: 10px; align-items: flex-end; flex-wrap: wrap; }
.form-row .field.inline { flex: 1; min-width: 180px; }
.muted { color: var(--muted); }
.small { font-size: 12px; }
.nowrap { white-space: nowrap; }
.banner { padding: 10px 14px; border-radius: 8px; margin: 8px 0; }
.error-text.banner { background: #fef3f2; border: 1px solid #fecdca; }
.info-text.banner { background: #ecfdf3; border: 1px solid #abefc6; color: #067647; }
.import-summary { background: #f3f8f5; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 10px; font-size: 13px; }
.result-table .msg-cell { min-width: 260px; color: #334155; font-size: 12px; line-height: 1.5; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; white-space: nowrap; }
.outcome-accepted, .state-done { background: #d4edda; color: #155724; }
.outcome-duplicate { background: #e0e7ff; color: #3730a3; }
.outcome-corrected, .state-pending { background: #fff3cd; color: #856404; }
.outcome-rejected { background: #f8d7da; color: #721c24; }
.outcome-unpriced, .state-todo { background: #f0f2f5; color: #475467; }
.credit-text { color: #b42318; font-weight: 600; }
.stat-value.credit { color: #b42318; }
.section-head { display: flex; justify-content: space-between; align-items: flex-end; gap: 12px; flex-wrap: wrap; }
tr.superseded { color: #94a3b8; background: #fafbfc; }
.supplier-bar { display: flex; gap: 12px; align-items: flex-end; flex-wrap: wrap; }
.supplier-bar .field { margin: 0; }
.empty-hint { color: var(--muted); }
.guidance ul { margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 8px; font-size: 13px; }
.credit-card { border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 12px; background: #fbfdfc; }
.credit-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 6px; }
.credit-no { font-family: 'IBM Plex Mono', monospace; font-weight: 700; }
.credit-amount { font-size: 17px; color: #b42318; }
.credit-links { margin-bottom: 8px; line-height: 1.6; }
.verify-note { background: #f0f7f4; border-radius: 6px; padding: 6px 10px; margin-bottom: 8px; }
.credit-actions { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.offset-inline { display: inline-flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.offset-inline select { border: 1px solid #9eafa4; border-radius: 6px; padding: 7px; font: inherit; max-width: 320px; }
.offset-box { margin-top: 10px; border-top: 1px dashed var(--border); padding-top: 10px; display: flex; flex-direction: column; gap: 8px; }
.yes { color: #15803d; }
.no { color: #b42318; }
.flow-help { margin-top: 12px; font-size: 12px; color: var(--muted); }
.flow-help ol { margin: 8px 0 0; padding-left: 20px; line-height: 1.7; }
</style>
