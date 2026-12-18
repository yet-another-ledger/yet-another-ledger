<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert, NButton, NCheckbox, NForm, NFormItem, NInput, NModal, NSelect, NSpace, NTag,
} from 'naive-ui'
import {
  commitBankBatch, previewBankBatch, readBankBatchConflict,
  type BankBatchCommit, type BankBatchConflict, type BankBatchPlan, type BankBatchPreview,
  type BankBatchReceipt, type BankBatchSelection,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { ApiError } from '../../api/http'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import { formatDate } from '../../utils/date'
import { secureUuid } from '../../utils/uuid'

const props = defineProps<{
  count: number
  selectionVersion: number
  accountLabels: Map<string, string>
  takeSelection: () => Promise<{ snapshot: BankBatchSelection; exclusions: string[] }>
  disabled: boolean
}>()
const emit = defineEmits<{
  saved: [receipt: BankBatchReceipt]
  refresh: []
}>()
const { t, te } = useI18n()
const show = ref(false)
const busy = ref<'preview' | 'commit' | null>(null)
const category = ref<BankBatchPlan['classification'] | null>(null)
const verified = ref(false)
const reason = ref('')
const error = ref('')
const closedYear = shallowRef<ClosedBookYearConflict | null>(null)
const changes = ref<BankBatchConflict['changes']>([])
const discard = ref(false)
const preview = shallowRef<BankBatchPreview | null>(null)
const receipt = shallowRef<BankBatchReceipt | null>(null)
const command = shallowRef<BankBatchCommit | null>(null)
const frozen = shallowRef<{ snapshot: BankBatchSelection; exclusions: string[] } | null>(null)
const retryCommit = ref(false)
let operation = 0
onBeforeUnmount(() => { operation++ })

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
const previewSelectionVersion = ref<number | null>(null)
const dirty = computed(() => Boolean(category.value || verified.value || reason.value))
const mayPreview = computed(() =>
  Boolean(category.value && verified.value && reason.value.trim() && props.count && !busy.value && !retryCommit.value && !discard.value),
)
const mayConfirm = computed(() => Boolean(show.value && props.count && command.value && preview.value?.included &&
  previewSelectionVersion.value === props.selectionVersion && !busy.value && !discard.value))


watch([category, reason, verified], () => {
  preview.value = null
  command.value = null
  discard.value = false
  error.value = ''
  closedYear.value = null
  changes.value = []
}, { flush: 'sync' })

function accountLabel(id: string) {
  return props.accountLabels.get(id) ?? t('bankLedger.accountUnavailable')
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
  } as Record<string, string>)[conflict?.code ?? ''] ??
    (failure instanceof ApiError && failure.status === 404 ? 'stale' : fallback)
}

function open() {
  receipt.value = null
  show.value = true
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
  const showStale = show.value && dirty.value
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
  document.getElementById('bank-batch-reason')?.focus()
}

function afterLeave() {
  if (receipt.value) return
  const trigger = document.getElementById('bank-batch-open') as HTMLButtonElement | null
  const target = trigger?.disabled ? document.getElementById('bank-entries') : trigger
  target?.focus()
}

async function makePreview() {
  if (!mayPreview.value || !category.value) return
  const request = ++operation
  const version = props.selectionVersion
  busy.value = 'preview'
  error.value = ''
  closedYear.value = null
  changes.value = []
  preview.value = null
  command.value = null
  const planFields = { classification: category.value, reason: reason.value.trim() }
  try {
    const selection = frozen.value ?? await props.takeSelection()
    if (request !== operation || version !== props.selectionVersion) return
    frozen.value = selection
    const plan: BankBatchPlan = {
      ...planFields, action: 'classify_only', purpose_verified: true,
      selection_token: frozen.value.snapshot.token, exclusions: frozen.value.exclusions,
    }
    const result = await previewBankBatch(plan)
    if (request !== operation || version !== props.selectionVersion) return
    preview.value = result
    previewSelectionVersion.value = version
    if (result.digest && result.included) {
      command.value = { command_id: secureUuid(), plan, digest: result.digest }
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
    const result = await commitBankBatch(command.value)
    if (request !== operation) return
    receipt.value = result
    close()
    emit('saved', result)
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
  show.value = false
  verified.value = false
  error.value = ''
  closedYear.value = null
  changes.value = []
  discard.value = false
  invalidatePlan()
  emit('refresh')
}
</script>

<template>
  <n-button id="bank-batch-open" :disabled="disabled || !count" aria-haspopup="dialog" @click="open">
    {{ t('bankBatch.open', { count }) }}
  </n-button>
  <n-modal :show="show" preset="card" class="bank-batch-modal" role="dialog"
    aria-labelledby="bank-batch-title" :auto-focus="false" :mask-closable="false"
    :closable="busy !== 'commit'" :close-on-esc="busy !== 'commit'" @update:show="requestClose"
    @after-enter="focusReason"
    @after-leave="afterLeave">
    <template #header>
      <span id="bank-batch-title">{{ t('bankBatch.title') }}</span>
    </template>
    <n-form :disabled="Boolean(busy || retryCommit)" @submit.prevent>
      <n-form-item :label="t('bankWorklist.classification')" :label-props="{ id: 'bank-batch-category-label' }">
        <n-select v-category-label v-model:value="category" :options="categories" :virtual-scroll="false" />
      </n-form-item>
      <n-form-item :label="t('bankBatch.reason')" :label-props="{ for: 'bank-batch-reason' }">
        <n-input v-model:value="reason" :maxlength="4000" :input-props="{ id: 'bank-batch-reason' }"
          @keydown.esc.stop.prevent="requestClose" />
      </n-form-item>
      <n-checkbox v-model:checked="verified">{{ t('bankBatch.purpose') }}</n-checkbox>
    </n-form>

    <n-alert v-if="error" type="error" role="alert" class="bank-batch-block">
      <book-year-closed-alert v-if="closedYear" :conflict="closedYear" />
      <template v-else>{{ t(`bankBatch.${error}`) }}</template>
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
      <ul class="bank-batch-items" tabindex="0" :aria-label="t('bankBatch.previewItems')">
        <li v-for="item in preview.items" :key="item.entry_id">
          <div class="bank-batch-movement">
            <span>{{ accountLabel(item.source_id) }} · {{ formatDate(item.booking_date) || t('bankImport.unknown') }}</span>
            <span>EUR <income-tax-amount :amount="item.amount" /></span>
          </div>
          <div v-if="item.description">{{ item.description }}</div>
          <n-space wrap align="center">
            <n-tag size="small">{{ t(`bankDecision.classification.${item.before}`) }}</n-tag>
            <span aria-hidden="true">→</span>
            <n-tag size="small">{{ t(`bankDecision.classification.${item.after}`) }}</n-tag>
          </n-space>
          <div v-if="item.preserved_link">
            {{ t('bankBatch.linkKept', { targets: item.preserved_link.targets.map(({ target }) =>
              target.number || target.label || t(`bankBusinessLinks.kind.${target.kind}`)).join(' · ') }) }}
            <template v-if="item.preserved_link.difference !== null">
              · {{ t('bankBusinessLinks.difference') }} EUR <income-tax-amount :amount="item.preserved_link.difference" />
            </template>
          </div>
          <div v-if="item.reasons?.length">{{ item.reasons.map(reasonLabel).join(' · ') }}</div>
        </li>
      </ul>
    </section>

    <template #footer>
      <n-space wrap>
        <n-button :disabled="busy === 'commit'" @click="requestClose">{{ t('bankBatch.close') }}</n-button>
        <n-button :disabled="!mayPreview" :loading="busy === 'preview'" @click="makePreview">
          {{ t('bankBatch.preview') }}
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
