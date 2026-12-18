<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert, NButton, NCheckbox, NForm, NFormItem, NInput, NModal, NSelect, NSpace,
} from 'naive-ui'
import {
  commitBankBatch, commitBankReviewedDecision, listBankBatches, previewBankBatch,
  previewBankReviewedDecision, readBankBatch, readBankBatchConflict,
  type BankBatchCategory, type BankBatchHistory, type BankReviewedCommit, type BankReviewedPlan,
  type BankBatchCommit, type BankBatchConflict, type BankBatchPlan, type BankBatchPreview,
  type BankBatchReceipt, type BankBatchSelection,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { ApiError } from '../../api/http'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import { formatDate } from '../../utils/date'
import BankBatchItems from './BankBatchItems.vue'
import BankPagination from './BankPagination.vue'
import { secureUuid } from '../../utils/uuid'

const props = defineProps<{
  count?: number
  selectionVersion: number | string
  accountLabels?: Map<string, string>
  takeSelection?: () => Promise<{ snapshot: BankBatchSelection; exclusions: string[] }>
  disabled: boolean
  reviewed?: Pick<BankReviewedPlan, 'entry_id' | 'entry_version' | 'expected_version' | 'targets' | 'reason'>
  latestReceipt?: BankBatchReceipt | null
}>()
const emit = defineEmits<{
  saved: [receipt: BankBatchReceipt, modalClosed: Promise<boolean>]
  refresh: []
}>()
const { t, te } = useI18n()
const show = ref(false)
type ForwardMode = 'classify_only' | 'confirm_matches' | 'confirm_reviewed'
type Mode = ForwardMode | 'correct' | 'history' | 'receipt'
const mode = ref<Mode>('classify_only')
const busy = ref<'preview' | 'commit' | 'history' | null>(null)
const category = ref<BankBatchCategory | null>(null)
const verified = ref(false)
const reason = ref('')
const retryDrafts: Partial<Record<ForwardMode, { reason: string; category: BankBatchCategory | null }>> = {}
const error = ref('')
const closedYear = shallowRef<ClosedBookYearConflict | null>(null)
const changes = ref<BankBatchConflict['changes']>([])
const discard = ref(false)
const preview = shallowRef<BankBatchPreview | null>(null)
const receipt = shallowRef<BankBatchReceipt | null>(null)
const command = shallowRef<BankBatchCommit | BankReviewedCommit | null>(null)
const history = shallowRef<BankBatchHistory | null>(null)
const historyPage = ref(1)
const correctionOrigin = shallowRef<BankBatchReceipt | null>(null)
const correctionExclusions = ref<string[]>([])
const correctionItems = shallowRef<BankBatchPreview['items']>([])
const correctionProtected = shallowRef<BankBatchPreview['items']>([])
const openedFrom = ref('bank-batch-open')
let resolveModalClosed: ((closed: boolean) => void) | undefined
const frozen = shallowRef<{ snapshot: BankBatchSelection; exclusions: string[] } | null>(null)
const retryCommit = ref(false)
let operation = 0
onBeforeUnmount(() => {
  operation++
  resolveModalClosed?.(false)
})

// Naive UI forwards select attributes to its outer div, outside the tab stop.
const vCategoryLabel = {
  mounted(element: HTMLElement) {
    const trigger = element.querySelector('.n-base-selection-label')
    trigger?.setAttribute('role', 'button')
    trigger?.setAttribute('aria-labelledby', 'bank-batch-category-label')
  },
}

const categories = computed(() => (['BUSINESS_PAYMENT', 'PLATFORM_SETTLEMENT'] as const).map(value => ({
  value, label: t(`bankDecision.classification.${value}`),
})))
const previewSelectionVersion = ref<number | string | null>(null)
const mayChooseCategory = computed(() => mode.value === 'classify_only' || mode.value === 'confirm_reviewed')
const editing = computed(() => mode.value !== 'history' && mode.value !== 'receipt')
const usesSelection = computed(() => mode.value === 'classify_only' || mode.value === 'confirm_matches')
const correctable = computed(() => receipt.value?.action === 'classify_only' || receipt.value?.action === 'confirm_matches')
const dirty = computed(() => editing.value && Boolean(category.value || verified.value ||
  reason.value || correctionExclusions.value.length))
const mayPreview = computed(() => Boolean(!busy.value && !retryCommit.value && !discard.value &&
  reason.value.trim() && (!mayChooseCategory.value || category.value && verified.value) &&
  (!usesSelection.value || props.count) && (mode.value !== 'confirm_reviewed' || props.reviewed) &&
  (mode.value !== 'correct' || correctionOrigin.value)))
const mayConfirm = computed(() => Boolean(show.value && (!usesSelection.value || props.count) &&
  command.value && preview.value?.included && (retryCommit.value || mode.value === 'correct' ||
    previewSelectionVersion.value === props.selectionVersion) &&
  !busy.value && !discard.value))

watch([category, reason, verified, correctionExclusions], () => {
  preview.value = null
  command.value = null
  discard.value = false
  error.value = ''
  closedYear.value = null
  changes.value = []
}, { flush: 'sync' })

function accountLabel(id: string) {
  return props.accountLabels?.get(id) ?? t('bankLedger.accountUnavailable')
}

function reasonLabel(code: string) {
  const keys = [`bankBatch.reasons.${code}`, `bankWorklist.reasons.${code}`,
    `bankBusinessLinks.reasons.${code}`]
  const key = keys.find(teKey => te(teKey))
  return key ? t(key) : t('bankBatch.reasons.decision_changed')
}

function readError(failure: unknown, fallback: 'previewFailed' | 'commitFailed') {
  closedYear.value = readClosedBookYearConflict(failure)
  const conflict = readBankBatchConflict(failure)
  changes.value = Array.isArray(conflict?.changes) ? conflict.changes : []
  error.value = closedYear.value ? 'closed' : ({
    BANK_BATCH_SELECTION_STALE: 'stale',
    BANK_BATCH_SELECTION_INVALID: 'stale',
    BANK_BATCH_PREVIEW_STALE: 'stale',
    BANK_BATCH_COMMAND_REUSED: 'stale',
    BANK_BATCH_TOO_LARGE: 'tooLarge',
    BANK_BATCH_NOT_CORRECTABLE: 'notCorrectable',
  } as Record<string, string>)[conflict?.code ?? ''] ??
    (failure instanceof ApiError && failure.status === 404 ? 'stale' : fallback)
}

function open(next: Exclude<Mode, 'correct'>, triggerId: string) {
  if (resolveModalClosed) return
  mode.value = next
  openedFrom.value = triggerId
  receipt.value = next === 'receipt' ? props.latestReceipt ?? null : null
  if (next !== 'history' && next !== 'receipt') {
    const draft = retryDrafts[next]
    delete retryDrafts[next]
    category.value = draft?.category ?? null
    reason.value = draft?.reason || (next === 'confirm_reviewed' ? props.reviewed?.reason ?? '' : '')
  }
  show.value = true
  if (next === 'history') void loadHistory(1)
}

async function loadHistory(page: number) {
  const source = document.activeElement
  const pages = source?.closest('.bank-batch-history-pages')
  const request = ++operation
  error.value = ''
  busy.value = 'history'
  try {
    const result = await listBankBatches(page)
    if (request !== operation) return
    history.value = result
    historyPage.value = page
  } catch {
    if (request === operation) error.value = 'historyFailed'
  } finally {
    if (request === operation) {
      busy.value = null
      await nextTick()
      if (request === operation && pages?.isConnected &&
        (document.activeElement === source || document.activeElement === document.body)) {
        pages.querySelector<HTMLElement>('[aria-current="page"]')?.focus()
      }
    }
  }
}

async function loadReceipt(id: string) {
  const request = ++operation
  error.value = ''
  busy.value = 'history'
  try {
    const result = await readBankBatch(id)
    if (request !== operation) return
    receipt.value = result
    mode.value = 'receipt'
    await nextTick()
    document.getElementById('bank-batch-title')?.focus()
  } catch {
    if (request === operation) error.value = 'historyFailed'
  } finally {
    if (request === operation) busy.value = null
  }
}

function startCorrection() {
  if (!receipt.value || !correctable.value) return
  correctionOrigin.value = receipt.value
  mode.value = 'correct'
  void nextTick(focusReason)
}

function excludeItem(item: BankBatchPreview['items'][number]) {
  correctionItems.value = [...correctionItems.value, item]
  correctionExclusions.value = [...correctionExclusions.value, item.entry_id]
}

function includeItem(id: string) {
  correctionItems.value = correctionItems.value.filter(item => item.entry_id !== id)
  correctionExclusions.value = correctionExclusions.value.filter(entryId => entryId !== id)
}

function invalidatePlan() {
  operation++
  busy.value = null
  frozen.value = null
  command.value = null
  preview.value = null
  previewSelectionVersion.value = null
  retryCommit.value = false
}

watch(() => props.selectionVersion, () => {
  if (busy.value === 'commit' || retryCommit.value) return
  if (!usesSelection.value && mode.value !== 'confirm_reviewed') return
  const showStale = show.value && editing.value && dirty.value
  invalidatePlan()
  verified.value = false
  if (showStale) {
    error.value = 'stale'
    closedYear.value = null
    changes.value = []
  }
}, { flush: 'sync' })

function close() {
  show.value = false
  invalidatePlan()
  category.value = null
  verified.value = false
  reason.value = ''
  discard.value = false
  error.value = ''
  closedYear.value = null
  changes.value = []
  correctionOrigin.value = null
  correctionExclusions.value = []
  correctionItems.value = []
  correctionProtected.value = []
}

function allowNavigation(force = false) {
  if (!show.value) return true
  if (!force) {
    if (busy.value === 'commit') return false
    if (dirty.value || retryCommit.value) {
      discard.value = true
      return false
    }
  }
  close()
  return true
}

defineExpose({ allowNavigation })

function requestClose() {
  allowNavigation()
}

function focusReason() {
  document.getElementById(editing.value ? 'bank-batch-reason' : 'bank-batch-title')?.focus()
}

async function afterLeave() {
  // Naive UI restores the trigger again when the focus trap unmounts after this hook.
  await nextTick()
  if (resolveModalClosed) {
    resolveModalClosed(!show.value)
    resolveModalClosed = undefined
    return
  }
  if (show.value) return
  const trigger = document.getElementById(openedFrom.value) as HTMLButtonElement | null
  const target = trigger?.disabled ? document.getElementById('bank-entries') : trigger
  target?.focus()
}

async function makePreview() {
  if (!mayPreview.value) return
  const request = ++operation
  const version = props.selectionVersion
  const planReason = reason.value.trim()
  const planCategory = category.value
  busy.value = 'preview'
  error.value = ''
  closedYear.value = null
  changes.value = []
  preview.value = null
  command.value = null
  try {
    let plan: BankBatchPlan | BankReviewedPlan
    if (mode.value === 'confirm_reviewed' && props.reviewed && planCategory) {
      plan = { ...props.reviewed, action: 'confirm_reviewed', classification: planCategory,
        reason: planReason, purpose_verified: true }
    } else if (mode.value === 'correct' && correctionOrigin.value) {
      plan = { action: 'correct', original_batch_id: correctionOrigin.value.id,
        exclusions: correctionExclusions.value, reason: planReason }
    } else if (props.takeSelection) {
      const selection = frozen.value ?? await props.takeSelection()
      if (request !== operation || version !== props.selectionVersion) return
      frozen.value = selection
      const fields = { reason: planReason, selection_token: selection.snapshot.token, exclusions: selection.exclusions }
      if (mode.value === 'confirm_matches') plan = { ...fields, action: 'confirm_matches' }
      else if (planCategory) plan = { ...fields, action: 'classify_only', classification: planCategory, purpose_verified: true }
      else return
    } else return
    const result = await (plan.action === 'confirm_reviewed'
      ? previewBankReviewedDecision(plan) : previewBankBatch(plan))
    if (request !== operation || ((usesSelection.value || mode.value === 'confirm_reviewed') &&
      version !== props.selectionVersion)) return
    preview.value = result
    if (plan.action === 'correct') correctionProtected.value = result.items.filter(item => item.reasons?.length)
    previewSelectionVersion.value = props.selectionVersion
    if (result.digest && result.included) {
      const identity = { command_id: secureUuid(), digest: result.digest }
      command.value = plan.action === 'confirm_reviewed' ? { ...identity, plan } : { ...identity, plan }
    }
  } catch (failure) {
    if (request === operation) readError(failure, 'previewFailed')
  } finally {
    if (request === operation) busy.value = null
  }
}

async function confirm() {
  if (!mayConfirm.value || !command.value) return
  const request = ++operation
  busy.value = 'commit'
  error.value = ''
  closedYear.value = null
  changes.value = []
  try {
    const pending = command.value
    const result = await (pending.plan.action === 'confirm_reviewed'
      ? commitBankReviewedDecision({ ...pending, plan: pending.plan })
      : commitBankBatch({ ...pending, plan: pending.plan }))
    if (request !== operation) return
    receipt.value = result
    const modalClosed = new Promise<boolean>(resolve => { resolveModalClosed = resolve })
    close()
    emit('saved', result, modalClosed)
  } catch (failure) {
    if (request !== operation) return
    readError(failure, 'commitFailed')
    retryCommit.value = !(failure instanceof ApiError) || failure.status >= 500
    if (!retryCommit.value) {
      command.value = null
      preview.value = null
    }
  } finally {
    if (request === operation) busy.value = null
  }
}

function refresh() {
  const action = mode.value
  if (action === 'correct') {
    void makePreview()
    return
  }
  if (action === 'history' || action === 'receipt') return
  retryDrafts[action] = { reason: reason.value, category: category.value }
  close()
  emit('refresh')
}
</script>

<template>
  <n-button v-if="reviewed" id="bank-batch-reviewed" attr-type="button" :disabled="disabled"
    aria-haspopup="dialog" @click="open('confirm_reviewed', 'bank-batch-reviewed')">
    {{ t('bankBatch.action.confirm_reviewed') }}
  </n-button>
  <template v-else-if="takeSelection">
  <n-button id="bank-batch-open" :disabled="disabled || !count" aria-haspopup="dialog"
    @click="open('classify_only', 'bank-batch-open')">
    {{ t('bankBatch.open', { count }) }}
  </n-button>
  <n-button id="bank-batch-match" :disabled="disabled || !count" aria-haspopup="dialog"
    @click="open('confirm_matches', 'bank-batch-match')">
    {{ t('bankBatch.matchOpen', { count }) }}
  </n-button>
  <n-button v-if="latestReceipt" id="bank-batch-receipt" :disabled="disabled" aria-haspopup="dialog"
    @click="open('receipt', 'bank-batch-receipt')">{{ t('bankBatch.receiptDetails') }}</n-button>
  <n-button id="bank-batch-history" :disabled="disabled" aria-haspopup="dialog"
    @click="open('history', 'bank-batch-history')">{{ t('bankBatch.history') }}</n-button>
  </template>
  <n-modal :show="show" preset="card" class="bank-batch-modal" role="dialog" :block-scroll="true"
    aria-labelledby="bank-batch-title" :auto-focus="false" :mask-closable="false"
    :closable="busy !== 'commit'" :close-on-esc="busy !== 'commit'" @update:show="requestClose"
    @after-enter="focusReason"
    @after-leave="afterLeave">
    <template #header>
      <span id="bank-batch-title" tabindex="-1">
        {{ t(mode === 'classify_only' ? 'bankBatch.title' : `bankBatch.action.${mode}`) }}
      </span>
    </template>
    <n-form v-if="editing" :disabled="Boolean(busy || retryCommit)" @submit.prevent>
      <n-form-item v-if="mayChooseCategory" :label="t('bankWorklist.classification')" :label-props="{ id: 'bank-batch-category-label' }">
        <n-select v-category-label v-model:value="category" :options="categories" :virtual-scroll="false" />
      </n-form-item>
      <n-form-item :label="t('bankBatch.reason')" :label-props="{ for: 'bank-batch-reason' }">
        <n-input v-model:value="reason" :maxlength="4000" :input-props="{ id: 'bank-batch-reason' }"
          @keydown.esc.stop.prevent="requestClose" />
      </n-form-item>
      <n-checkbox v-if="mayChooseCategory" v-model:checked="verified">{{ t('bankBatch.purpose') }}</n-checkbox>
    </n-form>

    <template v-if="mode === 'history'">
      <p v-if="busy === 'history'" role="status">{{ t('bankBatch.historyLoading') }}</p>
      <p v-else-if="history && !history.items.length">{{ t('bankBatch.historyEmpty') }}</p>
      <ul v-if="history?.items.length" class="bank-batch-items">
        <li v-for="record in history.items" :key="record.id">
          <n-button text class="bank-batch-history-action" :disabled="Boolean(busy)" @click="loadReceipt(record.id)">
            {{ t(`bankBatch.action.${record.action}`) }} · {{ formatDate(record.changed_at) }}
          </n-button>
          <div>{{ t('bankBatch.receiptId', { id: record.id }) }}</div>
        </li>
      </ul>
      <bank-pagination v-if="history && history.total > 25" class="bank-batch-history-pages"
        :label="t('bankBatch.historyPages')" :page="historyPage" :item-count="history.total"
        :page-size="25" :disabled="Boolean(busy)" @update:page="loadHistory" />
    </template>
    <template v-if="mode === 'receipt' && receipt">
      <p>{{ t(`bankBatch.action.${receipt.action}`) }} · {{ formatDate(receipt.changed_at) }}</p>
      <p>{{ t('bankBatch.receiptId', { id: receipt.id }) }}</p>
      <p v-if="receipt.original_batch_id">{{ t('bankBatch.originalReceipt', { id: receipt.original_batch_id }) }}</p>
      <p>{{ t('bankBatch.reason') }} {{ receipt.reason }}</p>
      <p role="status">{{ t(receipt.action === 'correct' ? 'bankBatch.correctionReceipt' : 'bankBatch.receipt', { count: receipt.items.length, remaining: receipt.remaining_unclassified }) }}</p>
      <bank-batch-items :items="receipt.items" :account-label="accountLabel" :reason-label="reasonLabel" />
    </template>
    <template v-if="mode === 'correct' && correctionOrigin">
      <p>{{ t('bankBatch.originalReceipt', { id: correctionOrigin.id }) }}</p>
      <ul v-if="correctionItems.length" class="bank-batch-items">
        <li v-for="item in correctionItems" :key="item.entry_id">
          <n-checkbox :checked="false" :disabled="Boolean(busy || retryCommit)"
            @update:checked="includeItem(item.entry_id)">
            {{ t('bankBatch.includeCorrection', { entry: item.description || item.entry_id }) }}
          </n-checkbox>
        </li>
      </ul>
      <bank-batch-items v-if="!preview && correctionProtected.length"
        :items="correctionProtected" :account-label="accountLabel" :reason-label="reasonLabel" />
    </template>

    <n-alert v-if="error" type="error" role="alert" class="bank-batch-block">
      <book-year-closed-alert v-if="closedYear" :conflict="closedYear" />
      <template v-else>{{ t(`bankBatch.${error}`) }}</template>
      <n-button v-if="error === 'historyFailed'" text @click="loadHistory(historyPage)">{{ t('common.retry') }}</n-button>
      <ul v-if="changes?.length">
        <li v-for="change in changes" :key="change.entry_id">
          {{ change.entry_id }} · {{ change.reasons.map(reasonLabel).join(' · ') }}
        </li>
      </ul>
      <n-button v-if="error === 'stale' || error === 'closed'" text @click="refresh">
        {{ t('bankBatch.refresh') }}
      </n-button>
    </n-alert>
    <n-alert v-if="discard" type="warning" role="alert" class="bank-batch-block">
      {{ t(retryCommit ? 'bankBatch.discardUncertain' : 'bankBatch.discardMessage') }}
      <n-space wrap>
        <n-button @click="discard = false">{{ t('bankBatch.keepEditing') }}</n-button>
        <n-button @click="close">{{ t('bankBatch.discard') }}</n-button>
      </n-space>
    </n-alert>

    <section v-if="preview" class="bank-batch-block" :aria-label="t('bankBatch.preview')">
      <p role="status">{{ t('bankBatch.previewCounts', { included: preview.included, skipped: preview.skipped }) }}</p>
      <dl class="bank-batch-totals" v-for="total in preview.totals" :key="total.source_id">
        <dt>{{ accountLabel(total.source_id) }}</dt>
        <dd>{{ t('bankBatch.incoming') }} EUR <income-tax-amount :amount="total.incoming" /></dd>
        <dd>{{ t('bankBatch.outgoing') }} EUR <income-tax-amount :amount="total.outgoing" /></dd>
      </dl>
      <bank-batch-items :items="preview.items" :account-label="accountLabel" :reason-label="reasonLabel">
        <template #item="{ item }">
          <n-checkbox v-if="mode === 'correct' && !item.reasons?.length" :checked="true"
            :disabled="Boolean(busy || retryCommit)" @update:checked="excludeItem(item)">
            {{ t('bankBatch.includeCorrection', { entry: item.description || item.entry_id }) }}
          </n-checkbox>
        </template>
      </bank-batch-items>
    </section>

    <template #footer>
      <n-space wrap>
        <n-button :disabled="busy === 'commit'" @click="requestClose">{{ t('bankBatch.close') }}</n-button>
        <n-button v-if="mode === 'receipt' && correctable" type="primary" @click="startCorrection">
          {{ t('bankBatch.action.correct') }}
        </n-button>
        <n-button v-if="editing" :disabled="!mayPreview" :loading="busy === 'preview'" @click="makePreview">
          {{ t(mode === 'classify_only' ? 'bankBatch.preview' : 'bankBatch.previewDecision') }}
        </n-button>
        <n-button v-if="preview?.included" type="primary" :disabled="!mayConfirm" :loading="busy === 'commit'"
          @click="confirm">{{ t(retryCommit ? 'bankBatch.retryCommit' : 'bankBatch.confirm', { count: preview.included }) }}</n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<style>
.bank-batch-modal {
  width: min(680px, calc(100vw - 24px));
  overflow-wrap: anywhere;
}
.bank-batch-modal .bank-batch-block {
  margin-block-start: 12px;
}
.bank-batch-modal .bank-batch-items {
  max-height: min(32vh, 300px);
  overflow-y: auto;
  list-style: none;
  padding-inline: 8px;
  margin-block-end: 0;
}
.bank-batch-modal .bank-batch-items > li {
  padding-block: 8px;
}
.bank-batch-modal .bank-batch-history-action {
  max-width: 100%;
  text-align: start;
}
.bank-batch-modal .bank-batch-history-action .n-button__content {
  min-width: 0;
  white-space: normal;
  overflow-wrap: anywhere;
}
.bank-batch-modal .bank-batch-movement {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 4px 12px;
}
.bank-batch-modal .bank-batch-totals {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
}
.bank-batch-modal .bank-batch-totals dd {
  margin: 0;
}
</style>
