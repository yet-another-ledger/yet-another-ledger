<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import { NAlert, NButton, NCard, NCheckbox, NEmpty, NForm, NFormItem, NInput, NSpace, NTag } from 'naive-ui'
import {
  decidePrivateFunding, readPrivateFunding,
  type FundingAction, type FundingCommand, type FundingItem, type FundingOverlap, type PrivateFundingPreview,
} from '../../api/privateFunding'
import { ApiError } from '../../api/http'
import RouteButton from '../../components/RouteButton.vue'
import BookOwnerFundingTotals from '../../components/reports/BookOwnerFundingTotals.vue'
import { annualWorksheetLink, privateFundingReturnQuery } from '../../components/reports/bookYearNavigation'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import { bankReviewAccountForLink, bankReviewListQuery, resourceId } from '../../router/bankReviewNavigation'
import { formatDate, formatDateTime } from '../../utils/date'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { readClosedBookYearConflict } from '../../api/bookYears'

const props = defineProps<{ year: number; refreshVersion: number; deepLink?: boolean }>()
const emit = defineEmits<{ saved: [] }>()
const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const show = ref(false)
const preview = ref<PrivateFundingPreview | null>(null)
const loading = ref(false)
const loadFailed = ref(false)
const saving = ref(false)
const errorKey = ref<string | null>(null)
const amountErrorKey = ref<'invalidAmount' | 'capacity' | null>(null)
const closedConflict = ref<ReturnType<typeof readClosedBookYearConflict>>(null)
const success = ref(false)
const exceptionsOnly = ref(true)
const draft = ref<{
  expenseId: string; target: FundingOverlap['target']; action: FundingAction;
  amount: string; reason: string; basis: string;
} | null>(null)
const heading = ref<HTMLElement | null>(null)
let requestId = 0
let refreshAfterSave = false

const activeOverlap = computed(() => {
  const edit = draft.value
  return preview.value?.items.find(item => item.source.expense_id === edit?.expenseId)
    ?.overlaps.find(pair => pair.target.kind === edit?.target.kind && pair.target.id === edit.target.id)
})
const requiresReview = computed(() => !!draft.value && draft.value.basis !== preview.value?.basis)
const visible = computed(() => preview.value?.items.filter(item =>
  !exceptionsOnly.value || item.net_amount === null ||
  item.overlaps.some(pair => pair.state !== 'resolved') || item.source.expense_id === draft.value?.expenseId
) ?? [])
const focusedSource = computed(() => typeof route?.query.funding_source === 'string'
  ? route.query.funding_source : null)
watch(focusedSource, () => { exceptionsOnly.value = true })
watch([focusedSource, loading, preview], async ([id, busy], previous) => {
  if (!id || busy || (!previous[1] && previous[0] === id)) return
  await nextTick()
  if (focusedSource.value === id) {
    (document.querySelector<HTMLElement>(`[data-funding-conflict="${CSS.escape(id)}"]`) ??
      document.getElementById(`funding-expense-${id}`) ?? heading.value)?.focus()
  }
}, { flush: 'post' })
const unresolved = computed(() => (preview.value?.purchases.unresolved_sources ?? 0)
  + (preview.value?.mileage.unresolved_sources ?? 0)
  + new Set(preview.value?.frozen_overlaps?.map(overlap => overlap.target.id)).size)
const enteredAmount = computed(() => draft.value?.amount.trim() ?? '')
const validAmount = computed(() => /^(?:\d{1,15}(?:\.\d{0,3})?|\.\d{1,3})$/.test(enteredAmount.value)
  && /[1-9]/.test(enteredAmount.value))
const amountFeedback = computed(() => enteredAmount.value && !validAmount.value
  ? 'invalidAmount' : amountErrorKey.value)
const canSave = computed(() => !!draft.value?.reason.trim() &&
  (draft.value.action === 'separate_events' || (validAmount.value && !amountErrorKey.value)) &&
  !requiresReview.value && !loading.value && !loadFailed.value && !saving.value &&
  !!activeOverlap.value?.allowed_actions.includes(draft.value.action))

async function load() {
  const request = ++requestId
  loading.value = true
  loadFailed.value = false
  try {
    const data = await readPrivateFunding(props.year)
    if (request === requestId) preview.value = data
  } catch {
    if (request === requestId) loadFailed.value = true
  } finally {
    if (request === requestId) loading.value = false
  }
}

function open() {
  show.value = true
  void load()
  void nextTick(() => heading.value?.focus())
}

function begin(item: FundingItem, pair: FundingOverlap, action: FundingAction) {
  if (!preview.value || draft.value || saving.value || loading.value || loadFailed.value) return
  draft.value = {
    expenseId: item.source.expense_id, target: pair.target, action, basis: preview.value.basis,
    amount: pair.decision?.covered_amount ?? pair.maximum_coverage ?? '',
    reason: '',
  }
  errorKey.value = null
  amountErrorKey.value = null
  success.value = false
  void nextTick(() => document.getElementById('private-funding-reason')?.focus())
}

function end(restoreFocus = true) {
  if (saving.value) return
  const expenseId = draft.value?.expenseId
  const previous = visible.value.map(item => item.source.expense_id)
  const index = previous.indexOf(expenseId ?? '')
  draft.value = null
  errorKey.value = null
  amountErrorKey.value = null
  closedConflict.value = null
  if (!restoreFocus) return
  const focused = document.activeElement
  void nextTick(() => {
    if (document.activeElement !== focused && document.activeElement !== document.body) return
    const remaining = new Set(visible.value.map(item => item.source.expense_id))
    const next = index < 0 ? undefined : [
      previous[index], ...previous.slice(index + 1), ...previous.slice(0, index).reverse(),
    ].find(id => remaining.has(id))
    const target = next ?? remaining.values().next().value
    const source = target ? document.getElementById(`funding-expense-${target}`) : null
    const destination = source ?? heading.value
    destination?.focus()
  })
}

async function save() {
  const fields = draft.value
  if (!fields || !canSave.value) return
  const common = {
    expense_id: fields.expenseId, target_id: fields.target.id, target_kind: fields.target.kind,
    expected_basis: fields.basis, reason: fields.reason.trim(),
  }
  const command: FundingCommand = fields.action === 'already_recorded'
    ? { ...common, action: fields.action, covered_amount: fields.amount.trim() }
    : { ...common, action: fields.action }
  const request = ++requestId
  saving.value = true
  errorKey.value = null
  closedConflict.value = null
  try {
    const result = await decidePrivateFunding(props.year, command)
    if (request === requestId) {
      const focused = document.activeElement
      const form = document.getElementById('private-funding-reason')?.closest('form')
      saving.value = false
      // Capture the source order before applying the refreshed preview.
      end(focused === document.body || !!form?.contains(focused))
      preview.value = result
      success.value = true
      emit('saved')
    }
  } catch (error) {
    if (request !== requestId) return
    closedConflict.value = readClosedBookYearConflict(error)
    const detail = error instanceof ApiError
      ? (error.detail as { detail?: { code?: string } | { loc?: string[] }[] } | undefined)?.detail
      : undefined
    if (error instanceof ApiError && error.status === 422 && Array.isArray(detail) &&
        detail.some(issue => issue.loc?.at(-1) === 'covered_amount')) {
      amountErrorKey.value = 'invalidAmount'
    } else if (!Array.isArray(detail) && detail?.code === 'FUNDING_CAPACITY') {
      amountErrorKey.value = 'capacity'
    } else {
      errorKey.value = error instanceof ApiError && (error.status === 409 || error.status === 404)
        ? 'stale' : 'saveFailed'
      if (errorKey.value === 'stale') refreshAfterSave = true
    }
  } finally {
    saving.value = false
    if (refreshAfterSave) {
      refreshAfterSave = false
      void load()
    }
  }
}

function useNewBasis() {
  if (!draft.value || !preview.value || loading.value ||
      !activeOverlap.value?.allowed_actions.includes(draft.value.action)) return
  draft.value.basis = preview.value.basis
  errorKey.value = null
  amountErrorKey.value = null
  closedConflict.value = null
}

function purchaseLink(item: FundingItem) {
  const { expense_id, trip_id } = item.source
  return {
    name: trip_id ? 'mileage-expense-edit' : 'expense-edit',
    params: { id: trip_id || expense_id },
    query: returnQuery.value,
  }
}

const returnQuery = computed(() => privateFundingReturnQuery(props.year, route?.query ?? {}))

function contributionWorksheetLink(year: number) {
  return annualWorksheetLink(year, 'book-row-owner_contributions-period', returnQuery.value)
}

function sourceLink(target: FundingOverlap['target']) {
  if (target.kind === 'SUPPLEMENT' && target.year !== null) {
    return contributionWorksheetLink(target.year)
  }
  return bankFundingSourceLink(target.bank_entry_id, target.kind === 'MANUAL' ? target.id : undefined)
}

function fundingHistoryLink(year: number) {
  return {
    name: 'report-book-year-versions', params: { year },
    query: returnQuery.value,
  }
}

function bankFundingSourceLink(entry: string | null, movement?: string) {
  const query = route?.query ?? {}
  const scope = bankReviewListQuery(query)
  const account = movement ? undefined : scope.account
  const destination = {
    name: 'bank-ledger',
    query: {
      ...scope, funding_year: String(props.year), movement,
      funding_source: resourceId(query.funding_source),
      entry: movement ? undefined : entry, account,
      review_account: bankReviewAccountForLink(query, { ...query, entry, account: account ?? null }),
    },
  }
  // Re-run route guards and destination focus for repeated activations without adding a history entry.
  const repeat = router.resolve(destination).fullPath === route.fullPath
  return { ...destination, force: repeat, replace: repeat }
}

function focusSourceLink(event: MouseEvent) {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  // Pointer activation does not focus anchors in every browser.
  const link = event.currentTarget as HTMLElement
  link.focus()
}

watch(() => props.deepLink, value => { if (value && !show.value) open() }, { immediate: true })
watch(() => props.year, () => {
  requestId++
  preview.value = null
  draft.value = null
  success.value = false
  errorKey.value = null
  amountErrorKey.value = null
  closedConflict.value = null
  if (show.value) void load()
})
watch(() => props.refreshVersion, () => {
  if (!show.value) return
  if (saving.value) refreshAfterSave = true
  else void load()
})
onBeforeUnmount(() => {
  refreshAfterSave = false
  requestId++
})
</script>

<template>
  <n-card tag="section" size="small" class="funding-card" aria-labelledby="private-funding-heading">
    <template #header>
      <h3 id="private-funding-heading" ref="heading" class="bank-section-title" tabindex="-1">
        {{ t('privateFunding.heading', { year }) }}
      </h3>
    </template>
    <n-button v-if="!show" @click="open">{{ t('privateFunding.open') }}</n-button>
    <div v-else class="funding-stack" :aria-busy="loading || saving">
      <n-space wrap>
        <n-button :disabled="loading || saving" @click="load">{{ t('privateFunding.refresh') }}</n-button>
        <n-button :disabled="!!draft || saving" @click="show = false">{{ t('privateFunding.hide') }}</n-button>
      </n-space>
      <p v-if="loading" role="status">{{ t('privateFunding.loading') }}</p>
      <n-alert v-if="loadFailed" type="error" role="alert">
        {{ t('privateFunding.loadFailed') }}
        <n-button text @click="load">{{ t('common.retry') }}</n-button>
      </n-alert>
      <n-alert v-if="success" type="success" role="status">{{ t('privateFunding.saved') }}</n-alert>
      <template v-if="preview">
        <n-alert v-if="preview.closed" type="warning">{{ t('privateFunding.closed') }}</n-alert>
        <n-alert v-if="preview.legacy_snapshot" type="info">{{ t('privateFunding.legacySnapshot') }}</n-alert>
        <RouteButton v-if="preview.closed"
          :to="contributionWorksheetLink(year)" wrap>
          {{ t('privateFunding.openWorksheet') }}
        </RouteButton>
        <n-alert v-if="preview.later_conflicts?.length" type="warning" role="status">
          {{ t('privateFunding.laterConflicts') }}
          <ul class="funding-stack">
            <li v-for="conflict in preview.later_conflicts"
              :key="`${conflict.expense_id}:${conflict.target?.kind}:${conflict.target?.id ?? conflict.bank_entry_id}`">
              <span>{{ conflict.expense_reference ?? conflict.expense_id }} · {{ t(`privateFunding.code.${conflict.code}`) }}</span>
              <span v-if="conflict.booking_on"> · {{ formatDate(conflict.booking_on) }}</span>
              <p v-if="conflict.target">
                {{ t(`privateFunding.kind.${conflict.target.kind}`) }} · {{ conflict.target.year }}
                · <IncomeTaxAmount :amount="conflict.target.amount" />
                <template v-if="conflict.target.reference"> · {{ conflict.target.reference }}</template>
              </p>
              <RouteButton v-if="conflict.target || conflict.bank_entry_id" size="small" wrap data-funding-source-link
                :to="conflict.target ? sourceLink(conflict.target) : bankFundingSourceLink(conflict.bank_entry_id)"
                @click="focusSourceLink">
                {{ t(conflict.target ? 'privateFunding.reviewContribution' : 'bookYear.resolution.bank_entry') }}
              </RouteButton>
            </li>
          </ul>
        </n-alert>
        <n-alert v-if="preview.frozen_overlaps?.length" type="warning" role="status">
          {{ t('privateFunding.frozenOverlaps') }}
          <ul class="funding-stack">
            <li v-for="overlap in preview.frozen_overlaps"
              :key="`${overlap.expense_id}:${overlap.target.kind}:${overlap.target.id}`"
              :data-funding-conflict="overlap.target.id" tabindex="-1">
              <p>
                {{ t(`privateFunding.kind.${overlap.target.kind}`) }} · <IncomeTaxAmount :amount="overlap.target.amount" />
                <template v-if="overlap.target.reference"> · {{ overlap.target.reference }}</template>
              </p>
              <p>{{ overlap.expense_reference ?? overlap.expense_id }} · {{ t(`privateFunding.code.${overlap.code}`) }}</p>
              <n-space wrap>
                <RouteButton size="small" wrap data-funding-source-link :to="sourceLink(overlap.target)"
                  @click="focusSourceLink">
                  {{ t('privateFunding.reviewContribution') }}
                </RouteButton>
                <RouteButton size="small" wrap :to="fundingHistoryLink(overlap.source_year)">
                  {{ t('privateFunding.reviewFrozenYear', { year: overlap.source_year }) }}
                </RouteButton>
              </n-space>
            </li>
          </ul>
        </n-alert>
        <template v-if="!preview.legacy_snapshot">
          <BookOwnerFundingTotals :funding="preview" />
          <p role="status">{{ t('privateFunding.unresolvedCount', { count: unresolved }) }}</p>
          <n-checkbox v-if="preview.items.length" v-model:checked="exceptionsOnly">{{ t('privateFunding.exceptionsOnly') }}</n-checkbox>
          <n-empty v-if="!visible.length && !preview.frozen_overlaps?.length"
            :description="t(preview.items.length ? 'privateFunding.noExceptions' : 'privateFunding.empty')" />
          <n-card v-for="item in visible" :key="item.source.expense_id" size="small" class="funding-card">
            <div class="funding-stack">
              <h4 :id="`funding-expense-${item.source.expense_id}`" tabindex="-1">
                {{ t(item.source.trip_id ? 'privateFunding.mileage' : 'privateFunding.purchases') }}
                · {{ formatDate(item.source.date) }}
              </h4>
              <p v-if="item.source.reference">{{ item.source.reference }}</p>
              <n-space wrap>
                <RouteButton :to="purchaseLink(item)" wrap>{{ t(item.source.trip_id ? 'privateFunding.openMileage' : 'privateFunding.openExpense') }}</RouteButton>
                <n-tag v-if="item.source.asset_id">{{ t('privateFunding.asset') }}</n-tag>
                <n-tag v-if="item.source.recurring_expense_id">{{ t('privateFunding.recurring') }}</n-tag>
              </n-space>
              <dl class="funding-facts">
                <dt>{{ t('privateFunding.original') }} · {{ item.source.currency }}</dt>
                <dd><IncomeTaxAmount :amount="item.source.original_gross" /></dd>
                <dt>{{ t('privateFunding.rate') }}</dt><dd><IncomeTaxAmount :amount="item.source.exchange_rate" /></dd>
                <dt>{{ t('privateFunding.locked') }}<template v-if="item.source.base_currency"> · {{ item.source.base_currency }}</template></dt>
                <dd><IncomeTaxAmount :amount="item.source.locked_base_gross" /></dd>
                <dt>{{ t('privateFunding.covered') }}</dt><dd><IncomeTaxAmount :amount="item.covered_amount" /></dd>
                <dt>{{ t('privateFunding.net') }}</dt><dd><IncomeTaxAmount :amount="item.net_amount" /></dd>
              </dl>
              <n-alert v-if="item.net_amount === null" type="warning">{{ t('privateFunding.currencyMissing') }}</n-alert>
              <div v-for="pair in item.overlaps" :key="`${pair.target.kind}:${pair.target.id}`" class="funding-overlap funding-stack">
                <n-space wrap>
                  <n-tag :type="pair.state === 'resolved' ? 'success' : 'warning'">{{ t(`privateFunding.state.${pair.state}`) }}</n-tag>
                  <RouteButton :to="sourceLink(pair.target)" wrap
                    :data-funding-source-link="pair.target.kind !== 'SUPPLEMENT' ? '' : undefined"
                    @click="focusSourceLink">{{ t(`privateFunding.kind.${pair.target.kind}`) }}</RouteButton>
                  <span>{{ pair.target.date ? formatDate(pair.target.date) : pair.target.year }}</span>
                  <IncomeTaxAmount :amount="pair.target.amount" />
                </n-space>
                <p v-if="pair.target.reference">{{ pair.target.reference }}</p>
                <p>{{ t(`privateFunding.code.${pair.code}`) }}</p>
                <p v-if="pair.maximum_coverage !== null">
                  {{ t('privateFunding.maximum') }} · <IncomeTaxAmount :amount="pair.maximum_coverage" />
                </p>
                <p v-if="pair.decision">
                  {{ t(`privateFunding.action.${pair.decision.action}`) }}
                  · {{ formatDateTime(pair.decision.changed_at) }} · {{ pair.decision.reason }}
                  <IncomeTaxAmount v-if="pair.decision.covered_amount" :amount="pair.decision.covered_amount" />
                </p>
                <n-space v-if="pair.allowed_actions.length" wrap>
                  <n-button v-for="action in pair.allowed_actions" :key="action"
                    :disabled="!!draft || loading || loadFailed"
                    @click="begin(item, pair, action)">{{ t(`privateFunding.action.${action}`) }}</n-button>
                </n-space>
                <n-form v-if="draft?.expenseId === item.source.expense_id &&
                  draft.target.kind === pair.target.kind && draft.target.id === pair.target.id"
                  :disabled="saving" @submit.prevent @keydown.esc.stop="end()">
                  <n-form-item v-if="draft.action === 'already_recorded'" :label="t('privateFunding.coverageAmount')"
                    :label-props="{ for: 'private-funding-amount' }"
                    :validation-status="amountFeedback ? 'error' : undefined" required>
                    <n-input v-model:value="draft.amount" @update:value="amountErrorKey = null"
                      :input-props="{ id: 'private-funding-amount', inputmode: 'decimal', required: true,
                        'aria-invalid': !!amountFeedback,
                        'aria-describedby': amountFeedback ? 'private-funding-amount-feedback' : undefined }" />
                    <template #feedback>
                      <span v-if="amountFeedback" id="private-funding-amount-feedback" role="status">
                        {{ t(`privateFunding.${amountFeedback}`) }}
                      </span>
                    </template>
                  </n-form-item>
                  <n-form-item :label="t('privateFunding.reason')" :label-props="{ for: 'private-funding-reason' }">
                    <n-input v-model:value="draft.reason" type="textarea" :maxlength="1000"
                      :input-props="{ id: 'private-funding-reason' }" />
                  </n-form-item>
                  <n-alert v-if="requiresReview" type="warning">{{ t('privateFunding.stale') }}</n-alert>
                  <n-space wrap>
                    <n-button v-if="requiresReview && pair.allowed_actions.includes(draft.action)" :disabled="loading" @click="useNewBasis">{{ t('privateFunding.useBasis') }}</n-button>
                    <n-button type="primary" :disabled="!canSave" :loading="saving" @click="save">{{ t('privateFunding.save') }}</n-button>
                    <n-button :disabled="saving" @click="end()">{{ t('common.cancel') }}</n-button>
                  </n-space>
                </n-form>
              </div>
            </div>
          </n-card>
        </template>
      </template>
      <BookYearClosedAlert v-if="closedConflict" :conflict="closedConflict" />
      <n-alert v-else-if="errorKey && !(errorKey === 'stale' && requiresReview && activeOverlap)" type="error" role="alert">
        {{ t(`privateFunding.${errorKey}`) }}
      </n-alert>
      <n-alert v-if="draft && !activeOverlap && !loading" type="warning">
        {{ t('privateFunding.overlapGone') }}
        <dl class="funding-facts funding-retained-draft">
          <template v-if="draft.action === 'already_recorded'">
            <dt>{{ t('privateFunding.coverageAmount') }}</dt><dd>{{ draft.amount }}</dd>
          </template>
          <dt>{{ t('privateFunding.reason') }}</dt><dd>{{ draft.reason }}</dd>
        </dl>
        <n-button text @click="end()">{{ t('common.cancel') }}</n-button>
      </n-alert>
    </div>
  </n-card>
</template>

<style scoped>
.funding-card { overflow-wrap: anywhere; min-width: 0; margin-top: 12px; }
.funding-stack { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.funding-stack :is(p, h4) { margin: 0; }
.funding-facts { margin: 0; display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 12px; }
.funding-facts dd { margin: 0; text-align: end; }
.funding-retained-draft { grid-template-columns: minmax(0, 1fr) minmax(0, 2fr); }
.funding-retained-draft dd { text-align: start; white-space: pre-wrap; }
.funding-overlap { padding-block-start: 12px; border-block-start: 1px solid var(--n-border-color); }
@media (max-width: 640px) {
  .funding-card :deep(> :is(.n-card-header, .n-card__content)) { padding-inline: 12px; }
  .funding-stack :deep(.n-button) { max-width: 100%; min-height: var(--n-height); height: auto; }
  .funding-stack :deep(.n-button__content) { white-space: normal; overflow-wrap: anywhere; }
}
</style>
