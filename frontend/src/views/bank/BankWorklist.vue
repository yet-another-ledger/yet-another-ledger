<script setup lang="ts">
import { computed, h, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  NAlert, NButton, NCard, NCheckbox, NConfigProvider, NDataTable, NDatePicker, NEmpty, NForm, NFormItem, NInput,
  NSelect, NSpace, NTabPane, NTabs, NTag, dateEnUS, dateZhCN, enUS, zhCN,
  type DataTableColumns,
} from 'naive-ui'
import {
  readBankBatchConflict, selectBankBatch, type BankBatchReceipt, type BankBatchSelection, type BankClassification,
  type BankReviewDirection, type BankReviewLinkStatus, type BankReviewRow, type BankReviewSearch,
  type BankReviewView, type BankSource,
} from '../../api/bank'
import { ApiError } from '../../api/http'
import { ChevronDownOutline, ChevronForwardOutline } from '@vicons/ionicons5'
import { useBreakpoint } from '../../composables/useBreakpoint'
import { useBankWorklistStore } from '../../stores/bankWorklist'
import { activateOnKey } from '../../utils/activateOnKey'
import { formatDate, localDateStr } from '../../utils/date'
import BankBatchClassification from './BankBatchClassification.vue'
import BankPagination from './BankPagination.vue'
import BankReviewEvidenceFields from './BankReviewEvidenceFields.vue'

const props = defineProps<{
  sources: BankSource[]
  refreshVersion: number
  reviewId: string | null
  initialAccount?: string
  initialYear?: number
  initialView?: BankReviewView
  initialPage?: number
}>()
const emit = defineEmits<{
  review: [id: string, event: MouseEvent]
  scope: [year: number | null, view: BankReviewView, page: number, account: string | null]
}>()
const { t, locale } = useI18n()
const chinese = computed(() => locale.value === 'zh')
const store = useBankWorklistStore()
const { isDesktop } = useBreakpoint()
const views = ['all', 'unclassified', 'high_confidence', 'no_match', 'needs_review', 'deferred', 'classified'] as const
const classifications = [
  'UNCLASSIFIED', 'BUSINESS_PAYMENT', 'PLATFORM_SETTLEMENT', 'PRIVATE_REIMBURSEMENT', 'REIMBURSEMENT_RETURN',
  'OWNER_CONTRIBUTION', 'OWNER_DRAWING', 'INTERNAL_TRANSFER', 'VAT_PAYMENT', 'VAT_REFUND',
] as const
const directions = ['inflow', 'outflow', 'zero'] as const
const links = ['linked', 'unlinked'] as const
const view = ref<BankReviewView>(props.initialView ?? 'all')
const year = ref(props.initialYear ?? null)
const page = ref(props.initialPage ?? 1)
const account = ref<string | null>(props.initialAccount ?? null)
const direction = ref<BankReviewDirection | null>(null)
const linkStatus = ref<BankReviewLinkStatus | null>(null)
const classification = ref<BankClassification | null>(null)
const vatYear = ref<number | null>(null)
const vatQuarter = ref<number | null>(null)
const amountDraft = ref({ min: '', max: '' })
const appliedAmounts = ref({ min: '', max: '' })
const range = ref<[string, string] | null>(null)
const search = ref('')
const appliedSearch = ref('')
let timer: ReturnType<typeof setTimeout> | undefined

const accountLabels = computed(() => new Map(props.sources.map(source => [source.id, source.label])))
const accountOptions = computed(() => props.sources.map(source => ({ label: source.label, value: source.id })))
const currentYear = Number(localDateStr(new Date()).slice(0, 4))
const yearOptions = Array.from({ length: 101 }, (_, index) => {
  const value = 2100 - index
  return { label: String(value), value }
})
const selectableYears = [
  ...yearOptions.filter(option => option.value === currentYear),
  ...yearOptions.filter(option => option.value !== currentYear),
]
const vatQuarters = computed(() => [1, 2, 3, 4].map(value => ({
  value, label: t('bankDecision.vat.quarterOption', { quarter: value }),
})))
const options = <T extends string>(values: readonly T[], key: string) =>
  values.map(value => ({ value, label: t(`${key}.${value}`) }))
const entries = computed(() => store.result?.items ?? [])
const selectedIds = computed(() => new Set(store.selected))
const selectedVersions = new Map<string, string>()
const allMatching = shallowRef<BankBatchSelection | null>(null)
const matchingIds = computed(() => new Set(allMatching.value?.entry_ids))
function isSelectable(row: BankReviewRow) {
  return selectedIds.value.has(row.id) || Boolean(row.batch_classifiable &&
    (!allMatching.value || matchingIds.value.has(row.id)))
}
const pageEligible = computed(() => entries.value.filter(isSelectable))
const selectedOnPage = computed(() => pageEligible.value.filter(row => selectedIds.value.has(row.id)).length)
const selecting = ref(false)
const selectionError = ref('')
const receipt = shallowRef<BankBatchReceipt | null>(null)
const batchLimit = 500
const selectionGeneration = ref(0)
const batchForm = ref<InstanceType<typeof BankBatchClassification> | null>(null)

function allowBatchNavigation(force = false) {
  return batchForm.value?.allowNavigation(force) ?? true
}

function resetSelection() {
  selectionGeneration.value++
  allMatching.value = null
  selectedVersions.clear()
  selecting.value = false
  selectionError.value = ''
  store.selected = []
}

function updateSelection(rows: BankReviewRow[], checked: boolean) {
  if (store.loading || selecting.value) return
  const updated = new Set(selectedIds.value)
  if (checked) {
    const additions = rows.filter(row => !updated.has(row.id) && row.batch_classifiable &&
      row.batch_version && (!allMatching.value || matchingIds.value.has(row.id)))
    if (updated.size + additions.length > batchLimit) {
      selectionError.value = 'manualLimit'
      return
    }
    for (const row of additions) {
      updated.add(row.id)
      selectedVersions.set(row.id, row.batch_version!)
    }
  } else {
    for (const row of rows) {
      updated.delete(row.id)
      selectedVersions.delete(row.id)
    }
  }
  if (selectionError.value === 'manualLimit') selectionError.value = ''
  selectionGeneration.value++
  store.selected = [...updated]
}

const scopeLabel = computed(() => ({
  account: account.value ? accountLabels.value.get(account.value) : t('bankBatch.allAccounts'),
  year: year.value ?? t('bankBatch.allYears'),
  count: store.result?.total ?? 0,
}))

async function selectMatching() {
  if (store.loading || selecting.value || !store.result?.batch_scope_version) return
  const generation = selectionGeneration.value
  selecting.value = true
  selectionError.value = ''
  try {
    const snapshot = await selectBankBatch({
      kind: 'scope', filters: reviewFilters(),
      scope_version: store.result.batch_scope_version,
    })
    if (generation !== selectionGeneration.value) return
    allMatching.value = snapshot
    selectionGeneration.value++
    selecting.value = false
    selectedVersions.clear()
    store.selected = snapshot.entry_ids
  } catch (failure) {
    if (generation !== selectionGeneration.value) return
    const code = readBankBatchConflict(failure)?.code
    selectionError.value = code === 'BANK_BATCH_TOO_LARGE' ? 'tooLarge'
      : failure instanceof ApiError && failure.status === 409 ? 'stale' : 'selectionFailed'
  } finally {
    if (generation === selectionGeneration.value) selecting.value = false
  }
}

async function takeSelection() {
  if (allMatching.value) {
    return {
      snapshot: allMatching.value,
      exclusions: allMatching.value.entry_ids.filter(id => !selectedIds.value.has(id)),
    }
  }
  const snapshot = await selectBankBatch({
    kind: 'explicit',
    entries: [...selectedVersions].map(([entry_id, version]) => ({ entry_id, version })),
  })
  return { snapshot, exclusions: [] }
}

function refreshSelection() {
  resetSelection()
  void load()
}

async function batchSaved(result: BankBatchReceipt, modalClosed: Promise<boolean>) {
  receipt.value = result
  resetSelection()
  const origin = result.items[0]?.entry_id
  const [list, closed] = await Promise.all([origin ? locateReview(origin) : load(), modalClosed])
  if (!closed) return
  await nextTick()
  if (!list || store.result !== list) return
  const nextId = list.anchor_result_id ?? list.items[0]?.id
  const target = nextId ? document.getElementById(`bank-review-${nextId}`) : null
  const destination = target ?? document.getElementById('bank-entries')
  destination?.focus()
}

function showPage(next: number) {
  page.value = next
  emit('scope', year.value, view.value, next, account.value)
}

function reviewFilters(requestedPage = page.value, anchorEntryId?: string): BankReviewSearch {
  return {
    source_id: account.value, year: year.value, view: view.value,
    direction: direction.value, classification: classification.value, link_status: linkStatus.value,
    vat_tax_year: vatYear.value, vat_quarter: vatQuarter.value,
    page: requestedPage, booking_from: range.value?.[0], booking_to: range.value?.[1],
    amount_min: appliedAmounts.value.min || null, amount_max: appliedAmounts.value.max || null,
    text: appliedSearch.value || null, anchor_entry_id: anchorEntryId,
  }
}

async function load(requestedPage = page.value, syncScope = true, anchorEntryId?: string) {
  if (syncScope) showPage(page.value)
  const response = await store.load(reviewFilters(requestedPage, anchorEntryId))
  if (syncScope && response && page.value !== response.page) showPage(response.page)
  return response
}

type ReviewPosition = Pick<BankReviewRow, 'id' | 'booking_date'>

// Match the API's booking date descending (unknown last), then UUID ascending.
function follows(row: ReviewPosition, origin: ReviewPosition) {
  const date = row.booking_date ?? ''
  const originDate = origin.booking_date ?? ''
  return date < originDate || (date === originDate && row.id > origin.id)
}

async function locateReview(id: string) {
  const result = await load(page.value, false, id)
  if (result) showPage(result.page)
  return result
}

async function nextReview(origin: ReviewPosition) {
  let result = await load(page.value, false)
  // A counterpart on an earlier page can shift the next row onto that page.
  while (result && result.page > 1 && result.items[0] && follows(result.items[0], origin)) {
    result = await load(result.page - 1, false)
  }
  while (result) {
    const next = result.items.find(row => follows(row, origin))
    if (next || result.page * result.page_size >= result.total) {
      showPage(result.page)
      return next?.id ?? null
    }
    const requestedPage = result.page + 1
    result = await load(requestedPage, false)
    if (result && result.page < requestedPage) {
      showPage(result.page)
      return result.items.find(row => follows(row, origin))?.id ?? null
    }
  }
}

defineExpose({ locateReview, nextReview, allowBatchNavigation })

function apply() {
  page.value = 1
  resetSelection()
  void load()
}

function updateSearch(value: string) {
  search.value = value
  resetSelection()
  clearTimeout(timer)
  store.invalidate()
  if (!value.trim()) applySearch()
  else timer = setTimeout(applySearch, 300)
}

function applySearch() {
  clearTimeout(timer)
  appliedSearch.value = search.value.trim()
  apply()
}

function submitFilters() {
  appliedAmounts.value = { min: amountDraft.value.min.trim(), max: amountDraft.value.max.trim() }
  applySearch()
}

function updateAmount(bound: 'min' | 'max', value: string) {
  amountDraft.value[bound] = value
  if (!value.trim() && appliedAmounts.value[bound]) {
    appliedAmounts.value[bound] = ''
    apply()
  }
}

function move(next: number) {
  page.value = next
  void load()
}

const dateText = (date: string | null | undefined) => formatDate(date) || t('bankImport.unknown')
const amountText = (amount: string, inflow: boolean) => `EUR ${inflow ? '+' : ''}${amount}`
const tag = (text: string, warning = false) => h(NTag, { size: 'small', type: warning ? 'warning' : 'default' }, () => text)
const classificationTag = (row: BankReviewRow) =>
  h('div', [
    tag(t(`bankDecision.classification.${row.classification}`), row.classification === 'UNCLASSIFIED'),
    row.vat_period ? h('div', t('bankDecision.vat.periodValue', {
      year: row.vat_period.tax_year, quarter: row.vat_period.quarter,
    })) : null,
  ])
const linkTag = (row: BankReviewRow) => {
  const match = row.match
  if (row.link_status === 'linked' || !match) {
    return h('div', [
      tag(t(`bankWorklist.link.${row.link_status}`)),
      match?.reasons?.includes('historical_overlap')
        ? tag(t('bankBusinessLinks.reasons.historical_overlap'), true) : null,
    ])
  }
  return h('div', [
    tag(t(`bankWorklist.views.${match.status}`)),
    match.suggested ? h('div', match.suggested.number || match.suggested.label
      || t(`bankBusinessLinks.kind.${match.suggested.kind}`)) : null,
  ])
}
const reviewTag = (row: BankReviewRow) => row.deferred
  ? tag(t('bankWorklist.views.deferred'), true)
  : row.document_follow_up ? tag(t('bankWorklist.reasons.document_follow_up'), true) : null
const bookingText = (row: BankReviewRow) => dateText(row.booking_date)
const accountText = (row: BankReviewRow) => accountLabels.value.get(row.source_id) ?? t('bankLedger.accountUnavailable')
const entryAmount = (row: BankReviewRow) => amountText(row.amount, row.direction === 'inflow')
const reviewButton = (row: BankReviewRow) => h(NButton, {
  id: `bank-review-${row.id}`, size: 'small', disabled: store.loading, 'aria-haspopup': 'dialog',
  'aria-expanded': props.reviewId === row.id,
  onClick: (event: MouseEvent) => {
    if (!store.loading) emit('review', row.id, event)
  },
}, () => t('bankDecision.reviewEntry'))

function inlineDetails(row: BankReviewRow) {
  const suggested = row.match?.suggested
  return h('div', [
    h('dl', { class: 'bank-worklist-details' }, [
      h('dt', t('bankImport.field.value_date')), h('dd', dateText(row.value_date)),
      h('dt', t('bankImport.field.transaction_date')), h('dd', dateText(row.transaction_date)),
      h('dt', t('bankLedger.evidenceCount')), h('dd', row.evidence_count ?? 0),
      ...(row.close_severity ? [
        h('dt', t('bankWorklist.closeSeverity')), h('dd', t(`bankWorklist.severity.${row.close_severity}`)),
      ] : []),
      ...(suggested?.difference != null ? [
        h('dt', t('bankBusinessLinks.difference')), h('dd', `EUR ${suggested.difference}`),
      ] : []),
      ...[...(row.match?.reasons ?? []), ...(suggested?.reasons ?? [])].flatMap(reason => [
        h('dt', t('bankWorklist.reason')), h('dd', t(`bankBusinessLinks.reasons.${reason}`)),
      ]),
      ...row.reasons.flatMap(reason => [
        h('dt', t('bankWorklist.reason')), h('dd', t(`bankWorklist.reasons.${reason}`)),
      ]),
    ]),
    ...(row.evidence_matches ?? []).map(match => h(BankReviewEvidenceFields, {
      key: `${match.import_id}/${match.candidate_id}`, fields: match.fields, matches: match.fields,
    })),
  ])
}

function expandButton({ expanded }: { expanded: boolean }) {
  return h(NButton, {
    text: true, 'aria-expanded': expanded, 'aria-label': t('bankWorklist.details'),
  }, { icon: () => h(expanded ? ChevronDownOutline : ChevronForwardOutline) })
}

// Naive UI's built-in selection column doesn't expose checkbox labels.
function selectionCheckbox(
  label: string, checked: boolean, update: (checked: boolean) => void,
  indeterminate = false, disabled = false,
) {
  return h(NCheckbox, {
    checked, indeterminate, disabled: disabled || store.loading || selecting.value,
    'aria-disabled': disabled || store.loading || selecting.value,
    'onUpdate:checked': update,
  }, () => h('span', { class: 'bank-worklist-checkbox-label' }, label))
}

const columns = computed<DataTableColumns<BankReviewRow>>(() => {
  const pageChecked = pageEligible.value.length > 0 && selectedOnPage.value === pageEligible.value.length
  const controls: DataTableColumns<BankReviewRow> = [
    {
      key: 'selection', width: 36, className: 'bank-worklist-selection',
      title: () => selectionCheckbox(t('bankWorklist.selectPage'), pageChecked,
        checked => updateSelection(pageEligible.value, checked),
        selectedOnPage.value > 0 && !pageChecked, !pageEligible.value.length),
      render: (row, index) => selectionCheckbox(t('bankWorklist.selectEntry', {
        row: index + 1, date: bookingText(row), account: accountText(row),
      }), selectedIds.value.has(row.id), checked => updateSelection([row], checked), false,
      !isSelectable(row)),
    },
    { type: 'expand', width: 30, renderExpand: inlineDetails },
  ]
  if (!isDesktop.value) {
    return [...controls, {
      key: 'movement', title: t('bankLedger.entries'),
      render: row => h('div', { class: 'bank-worklist-compact' }, [
        h('strong', { class: 'bank-worklist-amount' }, entryAmount(row)),
        classificationTag(row), linkTag(row), reviewTag(row),
        h('span', `${bookingText(row)} · ${accountText(row)}`),
        h('span', row.description || '—'),
        reviewButton(row),
      ]),
    }]
  }
  return [
    ...controls,
    { key: 'booking_date', width: 115, title: t('bankImport.field.booking_date'), render: bookingText },
    { key: 'source', width: 110, title: t('bankLedger.account'), render: accountText },
    { key: 'description', title: t('bankImport.field.description'), render: row => row.description || '—' },
    { key: 'amount', width: 115, align: 'right', title: t('bankLedger.entryAmount'), render: entryAmount },
    { key: 'classification', width: 145, title: t('bankWorklist.classification'), render: classificationTag },
    { key: 'link_status', width: 105, title: t('bankWorklist.linkStatus'), render: linkTag },
    { key: 'review', width: 145, title: t('bankDecision.actions'), render: row => h('div', { class: 'bank-worklist-compact' }, [reviewButton(row), reviewTag(row)]) },
  ]
})

watch(() => props.refreshVersion, () => load())
watch([() => props.initialYear, () => props.initialView, () => props.initialPage, () => props.initialAccount],
  ([nextYear, nextView, nextPage, nextAccount], [, , , previousAccount]) => {
    const accountChanged = nextAccount !== previousAccount && (nextAccount ?? null) !== account.value
    const scopeChanged = accountChanged || (nextYear ?? null) !== year.value || (nextView ?? 'all') !== view.value
    if (!scopeChanged && (nextPage ?? 1) === page.value) return
    if (scopeChanged) resetSelection()
    if (accountChanged) account.value = nextAccount ?? null
    year.value = nextYear ?? null
    view.value = nextView ?? 'all'
    page.value = nextPage ?? 1
    void load()
  })
onMounted(load)
onBeforeUnmount(() => {
  clearTimeout(timer)
  resetSelection()
  store.reset()
})
</script>

<template>
  <n-config-provider abstract namespace="bank-worklist-popovers"
    :locale="chinese ? zhCN : enUS" :date-locale="chinese ? dateZhCN : dateEnUS">
    <n-card tag="section" class="bank-worklist" aria-labelledby="bank-entries">
      <template #header>
        <h2 id="bank-entries" class="bank-section-title" tabindex="-1">{{ t('bankLedger.entries') }}</h2>
      </template>
      <n-tabs v-model:value="view" type="line" role="group" :aria-label="t('bankWorklist.viewOptions')" @update:value="apply">
        <n-tab-pane v-for="name in views" :key="name" :name="name"
          :tab-props="{ role: 'button', tabindex: 0, 'aria-pressed': view === name, onKeydown: activateOnKey }">
          <template #tab>{{ t(`bankWorklist.views.${name}`) }} ({{ store.result?.counts[name] ?? 0 }})</template>
        </n-tab-pane>
      </n-tabs>

      <n-form :aria-label="t('bankWorklist.filters')" @submit.prevent="submitFilters">
        <n-space wrap align="start" class="bank-worklist-filters">
          <n-form-item :label="t('bankWorklist.search')" :label-props="{ for: 'bank-worklist-search-input' }">
            <n-input :value="search" clearable :maxlength="200"
              :input-props="{ id: 'bank-worklist-search-input', 'aria-label': t('bankWorklist.search') }"
              @update:value="updateSearch" @keydown.enter.prevent="applySearch" />
          </n-form-item>
          <n-form-item :label="t('bankLedger.account')" :label-props="{ id: 'bank-review-account-label' }">
            <n-select v-model:value="account" clearable :options="accountOptions"
              aria-labelledby="bank-review-account-label" @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.year')" :label-props="{ id: 'bank-review-year-label' }">
            <n-select v-model:value="year" clearable filterable :options="selectableYears"
              aria-labelledby="bank-review-year-label" @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.linkStatus')" :label-props="{ id: 'bank-review-link-label' }">
            <n-select v-model:value="linkStatus" clearable :options="options(links, 'bankWorklist.link')"
              aria-labelledby="bank-review-link-label" @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.classification')" :label-props="{ id: 'bank-review-classification-label' }">
            <n-select v-model:value="classification" clearable :options="options(classifications, 'bankDecision.classification')"
              aria-labelledby="bank-review-classification-label" @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.direction')" :label-props="{ id: 'bank-review-direction-label' }">
            <n-select v-model:value="direction" clearable :options="options(directions, 'bankWorklist.directions')"
              aria-labelledby="bank-review-direction-label" @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankDecision.vat.year')" :label-props="{ id: 'bank-review-vat-year-label' }">
            <n-select v-model:value="vatYear" clearable filterable :options="selectableYears"
              :placeholder="t('bankDecision.vat.year')" aria-labelledby="bank-review-vat-year-label"
              @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankDecision.vat.quarter')" :label-props="{ id: 'bank-review-vat-quarter-label' }">
            <n-select v-model:value="vatQuarter" clearable :options="vatQuarters"
              :placeholder="t('bankDecision.vat.quarter')" aria-labelledby="bank-review-vat-quarter-label"
              @update:value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.range')" :label-props="{ id: 'bank-review-range-label' }">
            <n-date-picker v-model:formatted-value="range" type="daterange" format="yyyy-MM-dd"
              value-format="yyyy-MM-dd" clearable role="group" aria-labelledby="bank-review-range-label"
              @update:formatted-value="apply" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.amountMin')" :label-props="{ for: 'bank-review-min' }">
            <n-input :value="amountDraft.min" clearable :input-props="{ id: 'bank-review-min', inputmode: 'decimal' }"
              @update:value="value => updateAmount('min', value)" />
          </n-form-item>
          <n-form-item :label="t('bankWorklist.amountMax')" :label-props="{ for: 'bank-review-max' }">
            <n-input :value="amountDraft.max" clearable :input-props="{ id: 'bank-review-max', inputmode: 'decimal' }"
              @update:value="value => updateAmount('max', value)" />
          </n-form-item>
          <n-button attr-type="submit" class="bank-worklist-apply">{{ t('bankWorklist.apply') }}</n-button>
        </n-space>
      </n-form>

      <n-alert v-if="store.error" type="error" role="alert">
        {{ t(`bankWorklist.${store.error}`) }}
        <n-button text @click="load()">{{ t('common.retry') }}</n-button>
      </n-alert>
      <p v-else-if="store.loading" role="status">{{ t('bankLedger.loading') }}</p>
      <template v-else-if="store.result">
        <n-alert v-if="store.result.unknown_booking_dates_excluded" type="info" role="status">
          {{ t('bankWorklist.unknownExcluded', { count: store.result.unknown_booking_dates_excluded }) }}
        </n-alert>
        <n-space role="status" aria-live="polite" wrap>
          <span>{{ t('bankWorklist.entries', { count: store.result.total }) }}</span>
          <span>{{ t('bankWorklist.total', { total: store.result.signed_total }) }}</span>
        </n-space>
        <n-empty v-if="!entries.length" :description="t(store.result.ledger_count ? 'bankWorklist.noHits' : 'bankLedger.noEntries')" />
      </template>
      <n-alert v-if="receipt" type="success" role="status" class="bank-batch-receipt">
        {{ t(receipt.action === 'correct' ? 'bankBatch.correctionReceipt' : 'bankBatch.receipt', { count: receipt.items.length, remaining: receipt.remaining_unclassified }) }}
        <div>{{ t('bankBatch.receiptId', { id: receipt.id }) }}</div>
      </n-alert>
      <n-alert v-if="selectionError" type="error" role="alert">
        {{ t(`bankBatch.${selectionError}`) }}
        <n-button v-if="selectionError === 'stale'" text @click="refreshSelection">{{ t('bankBatch.refresh') }}</n-button>
        <n-button v-else-if="selectionError === 'selectionFailed'" text @click="selectMatching">{{ t('common.retry') }}</n-button>
      </n-alert>
      <n-space v-if="store.result" wrap align="center" class="bank-batch-actions">
        <span role="status" aria-live="polite">{{ t('bankWorklist.selection', { count: store.selected.length }) }}</span>
        <span v-if="allMatching && allMatching.matching_count > allMatching.entry_ids.length" role="status">
          {{ t('bankBatch.scopeExceptions', { count: allMatching.matching_count - allMatching.entry_ids.length }) }}
        </span>
        <n-button v-if="!allMatching && (store.result.batch_eligible_count ?? 0) > 0"
          class="bank-batch-scope-button" :disabled="store.loading || Boolean(reviewId)" :loading="selecting" @click="selectMatching">
          {{ t('bankBatch.selectMatching', scopeLabel) }}
        </n-button>
        <n-button v-if="store.selected.length || allMatching" :disabled="store.loading || selecting" @click="resetSelection">
          {{ t('bankBatch.clearSelection') }}
        </n-button>
        <bank-batch-classification ref="batchForm" :count="store.selected.length" :account-labels="accountLabels"
          :selection-version="selectionGeneration"
          :disabled="store.loading || selecting || Boolean(reviewId || store.error)" :take-selection="takeSelection"
          :latest-receipt="receipt"
          @saved="batchSaved" @refresh="refreshSelection" />
      </n-space>
      <div v-if="entries.length && !store.error" class="bank-worklist-table" :class="{ 'bank-worklist-desktop': isDesktop }" role="region" aria-labelledby="bank-entries" tabindex="0">
        <n-data-table :columns="columns" :data="entries" :row-key="row => row.id"
          :loading="store.loading" :bordered="false" striped :render-expand-icon="expandButton"
          :row-props="row => ({ class: 'bank-worklist-row', 'data-entry-id': row.id })" />
      </div>
      <bank-pagination v-if="store.result && store.result.total > store.result.page_size" class="bank-worklist-pages"
        :label="t('bankWorklist.pagination.label')" :page="page" :page-size="store.result.page_size"
        :item-count="store.result.total" :disabled="store.loading" @update:page="move" />
    </n-card>
  </n-config-provider>
</template>

<style scoped>
.bank-worklist {
  min-width: 0;
}
.bank-worklist > :deep(.n-card-content) {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 12px;
}
.bank-worklist-table :deep(.bank-worklist-selection) {
  padding-inline: 0;
  text-align: center;
}
.bank-worklist-table :deep(.bank-worklist-checkbox-label) {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
.bank-worklist-table {
  overflow-x: auto;
  min-width: 0;
}
.bank-worklist-desktop :deep(.n-data-table) {
  min-width: 880px;
}
.bank-worklist-table :deep(td),
.bank-worklist-table :deep(dd) {
  overflow-wrap: anywhere;
}
.bank-worklist-table :deep(.bank-worklist-details) {
  max-width: 90vw;
}
.bank-worklist-filters :deep(.n-select),
.bank-worklist-filters :deep(.n-input) {
  width: 11rem;
}
.bank-worklist-table :deep(.n-tag) {
  white-space: normal;
  height: auto;
  max-width: 100%;
}
.bank-worklist-table :deep(.bank-worklist-compact) {
  display: grid;
  gap: 6px;
  justify-items: start;
  min-width: 0;
}
.bank-worklist-table :deep(.bank-worklist-amount) {
  justify-self: end;
}
.bank-worklist-apply {
  margin-block-start: 24px;
}
.bank-batch-receipt {
  overflow-wrap: anywhere;
}
.bank-batch-actions {
  min-width: 0;
  overflow-wrap: anywhere;
}
.bank-batch-actions > :deep(*) {
  min-width: 0;
  max-width: 100%;
}
.bank-batch-scope-button {
  height: auto;
  min-height: var(--n-height);
  max-width: 100%;
}
.bank-batch-scope-button :deep(.n-button__content) {
  white-space: normal;
  text-align: start;
}
@media (max-width: 640px) {
  .bank-batch-actions,
  .bank-worklist-filters {
    display: grid !important;
    grid-template-columns: minmax(0, 1fr);
  }
  .bank-worklist-filters > :deep(*) {
    min-width: 0;
  }
  .bank-worklist-filters :deep(.n-select),
  .bank-worklist-filters :deep(.n-date-picker),
  .bank-worklist-filters :deep(.n-input) {
    width: 100%;
    min-width: 0;
  }
  :global(.bank-worklist-popovers .n-date-panel--daterange) {
    grid-template-areas: "left-calendar" "right-calendar" "footer" "action";
    max-height: 70dvh;
    overflow-y: auto;
  }
  :global(.bank-worklist-popovers .n-date-panel__vertical-divider) {
    display: none;
  }
}
</style>
