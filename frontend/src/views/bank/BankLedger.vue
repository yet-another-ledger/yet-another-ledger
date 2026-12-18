<script setup lang="ts">
import { computed, inject, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { matchedRouteKey, onBeforeRouteLeave, onBeforeRouteUpdate, routeLocationKey, routerKey } from 'vue-router'
import {
  NAlert, NButton, NCard, NCheckbox, NCollapse, NCollapseItem, NDatePicker, NDivider, NDrawer, NDrawerContent,
  NEmpty, NFormItem, NInput, NModal, NSelect, NSpace, NTag, NText,
} from 'naive-ui'
import {
  confirmBankOpening,
  readBankConflict,
  readBankLedger,
  registerBankSource,
  type BankLedger,
  type BankReviewRow,
  type BankSource,
  type BankReviewView,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { bankReviewAccount, bankReviewLinkedAccount } from '../../router/bankReviewNavigation'
import { bookCloseReturn } from '../../router/bookCloseNavigation'
import { useAuthStore } from '../../stores/auth'
import { useBankWorklistStore } from '../../stores/bankWorklist'
import { localDateTimestamp } from '../../utils/date'
import BankEntryReview from './BankEntryReview.vue'
import BankOwnerMovements from './BankOwnerMovements.vue'
import BankWorklist from './BankWorklist.vue'
import BankRouteButton from '../../components/RouteButton.vue'
import { fundingSourceRouteChanged, fundingSourceTrigger } from './fundingSourceLink'

interface SourceDraft {
  kind: 'source'
  label: string
  iban: string
  replaces_source_id: string | null
}

interface OpeningDraft {
  kind: 'opening'
  sourceId: string
  expected_version: number
  opening_date: string | null
  account_opened_on: string | null
  accountOpenedOnEdited: boolean
  account_closed_on: string | null
  account_closure_reference: string
  accountClosureEdited: boolean
  clearAccountClosure: boolean
  balance: string
  reason: string
}

const props = defineProps<{
  linkedAccountId?: string
  linkedEntryId?: string
  linkedMovementId?: string
  year?: number
  fundingYear?: number
  view?: BankReviewView
  page?: number
}>()
const router = inject(routerKey, undefined)
const route = inject(routeLocationKey, undefined)
const { t } = useI18n()
const auth = useAuthStore()
const worklist = useBankWorklistStore()
const ledger = ref<BankLedger | null>(null)
const draft = ref<SourceDraft | OpeningDraft | null>(null)
const openingDetails = ref<string[]>([])
const openingDatePicker = ref<{ focus: () => void } | null>(null)
const loading = ref(false)
const saving = ref(false)
const loadFailed = ref(false)
const formError = ref<string | null>(null)
const conflict = ref<ReturnType<typeof readBankConflict>>(null)
const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
const saveNotice = ref<{ key: 'accountReady' | 'openingSaved'; account: string } | null>(null)
const sections = ref<string[]>([])
const reviewBlocked = ref(false)
const advancingReview = ref(false)
const reviewAdvanceFailed = ref(false)
const worklistComponent = ref<InstanceType<typeof BankWorklist> | null>(null)
const precloseReturn = computed(() => route && bookCloseReturn(route.query))
const linkedReviewAccount = computed(() => route && bankReviewLinkedAccount(route.query))
const reviewAccount = computed(() => {
  const account = route && bankReviewAccount(route.query)
  return account === 'all' ? undefined : account ?? linkedReviewAccount.value
})
const worklistRefreshVersion = ref(0)
const reviewingEntryId = ref<string | null>(null)
const entryReviewTrigger = ref<HTMLElement | null>(null)
const entryReviewOriginId = ref<string | null>(null)
const restoreFocusPending = ref(false)
type ReviewPosition = Pick<BankReviewRow, 'id' | 'booking_date'>
let advancePosition: ReviewPosition | undefined
let reviewOriginVersion = 0
const ownerRefreshVersion = ref(0)
const entryRefreshVersion = ref(0)

const reviewNavigationBlocked = computed(() => reviewBlocked.value || advancingReview.value)
function allowNavigation() {
  if (!auth.user) {
    worklistComponent.value?.allowBatchNavigation(true)
    return true
  }
  return !reviewNavigationBlocked.value && (worklistComponent.value?.allowBatchNavigation() ?? true)
}

if (inject(matchedRouteKey, undefined)) {
  onBeforeRouteLeave(allowNavigation)
  onBeforeRouteUpdate((to, from) =>
    (to.fullPath !== from.fullPath &&
      ['entry', 'account', 'movement', 'year', 'view', 'funding_year', 'return_close_year', 'return_close_group', 'return_close_ancestors']
        .every(key => to.query[key] === from.query[key])) || allowNavigation())
}

const sources = computed(() => ledger.value?.sources ?? [])
const sourcesById = computed(() => new Map(sources.value.map(source => [source.id, source])))
const accounts = computed(() => {
  const balances = new Map(ledger.value?.balances.map(row => [row.source_id, row]))
  return sources.value.map(source => {
    const balance = balances.get(source.id)
    return { source, balance, coverageGaps: balance?.coverage_gaps ?? [] }
  })
})
const replacementOptions = computed(() => sources.value.map(source => ({
  label: `${source.label} · ${source.iban}`,
  value: source.id,
})))
const editingSource = computed(() =>
  draft.value?.kind === 'opening' ? sourcesById.value.get(draft.value.sourceId) : undefined,
)
const savedClosure = computed(() => editingSource.value?.opening?.account_closure)
const accountOpenedAfterBaseline = computed(() => {
  const input = draft.value
  return input?.kind === 'opening' && !!input.opening_date && !!input.account_opened_on &&
    input.account_opened_on > input.opening_date
})
const draftTitle = computed(() => t(draft.value?.kind === 'source' ? 'bankLedger.addAccount'
  : draft.value?.expected_version ? 'bankLedger.reviseOpening' : 'bankLedger.confirmOpening'))
const openingModalProps = computed(() => ({
  show: true,
  preset: 'card',
  style: { width: 'min(560px, calc(100vw - 28px))' },
  'aria-label': draftTitle.value,
  maskClosable: false,
  autoFocus: false,
  closeOnEsc: !saving.value,
  closable: !saving.value,
  onAfterEnter: () => openingDatePicker.value?.focus(),
  'onUpdate:show': dismissOpening,
}))
const closureNeedsEvidence = computed(() => {
  const input = draft.value
  if (input?.kind !== 'opening' || input.clearAccountClosure) return false
  const hasDate = !!input.account_closed_on
  const hasReference = !!input.account_closure_reference.trim()
  return hasDate !== hasReference || (!!savedClosure.value && !hasDate)
})
const canStart = computed(() => !draft.value && !!ledger.value && !loading.value && !saving.value && !loadFailed.value)
const canSave = computed(() => {
  if (!draft.value || loading.value || saving.value || loadFailed.value) return false
  if (draft.value.kind === 'source') {
    return !!draft.value.label.trim() && !!draft.value.iban.trim()
  }
  return !!editingSource.value &&
    !!draft.value.opening_date &&
    !accountOpenedAfterBaseline.value &&
    !closureNeedsEvidence.value &&
    !!draft.value.balance.trim() &&
    (draft.value.expected_version === 0 || !!draft.value.reason.trim())
})

async function load() {
  if (loading.value) return
  loading.value = true
  loadFailed.value = false
  try {
    const nextLedger = await readBankLedger(false)
    const input = draft.value
    if (input?.kind === 'opening') {
      const source = nextLedger.sources.find(item => item.id === input.sourceId)
      if (conflict.value?.code === 'BANK_OPENING_VERSION_CONFLICT') {
        const version = source?.opening?.version ?? 0
        if (!source || version < conflict.value.current_version) {
          loadFailed.value = true
          return
        }
        input.expected_version = version
      }
      if (!input.accountOpenedOnEdited) input.account_opened_on = source?.opening?.account_opened_on ?? null
      if (!input.accountClosureEdited) {
        input.account_closed_on = source?.opening?.account_closure?.closed_on ?? null
        input.account_closure_reference = source?.opening?.account_closure?.source_reference ?? ''
      }
      if (source?.opening?.account_opened_on || source?.opening?.account_closure) openingDetails.value = ['evidence']
    }
    ledger.value = nextLedger
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

function sourceName(id: string) {
  const source = sourcesById.value.get(id)
  return source ? `${source.label} · ${source.iban}` : t('bankLedger.accountUnavailable')
}

function clearFormFeedback() {
  formError.value = null
  conflict.value = null
  closedYearConflict.value = null
}

function focusField(id: string) {
  void nextTick(() => document.getElementById(id)?.focus())
}

function accountOpenedDateDisabled(date: number) {
  const baseline = localDateTimestamp(draft.value?.kind === 'opening' ? draft.value.opening_date : null)
  return baseline !== null && date > baseline
}

function setReviewOrigin(id: string, trigger: HTMLElement | null = null) {
  reviewOriginVersion++
  restoreFocusPending.value = false
  entryReviewTrigger.value = trigger
  entryReviewOriginId.value = id
}

function reviewEntry(id: string, event: MouseEvent) {
  if (reviewingEntryId.value) return
  setReviewOrigin(id, event.currentTarget as HTMLElement)
  reviewingEntryId.value = id
}

function closeEntryReview() {
  if (reviewBlocked.value || advancingReview.value) return
  reviewAdvanceFailed.value = false
  advancePosition = undefined
  reviewingEntryId.value = null
}

function restoreReviewFocus() {
  restoreFocusPending.value = true
}

watch([restoreFocusPending, () => worklist.loading], async ([pending, loading]) => {
  const origin = entryReviewTrigger.value
  const fromFunding = origin?.hasAttribute('data-funding-source-link')
  if (!pending || (loading && !fromFunding)) return
  restoreFocusPending.value = false
  const id = entryReviewOriginId.value
  entryReviewTrigger.value = null
  entryReviewOriginId.value = null
  if (fromFunding) {
    (origin?.isConnected ? origin : document.getElementById('private-funding-heading'))?.focus()
    return
  }
  let target = origin?.isConnected ? origin : document.getElementById(`bank-review-${id}`)
  if (!target && id) {
    const component = worklistComponent.value
    const version = reviewOriginVersion
    const focused = document.activeElement
    const result = await component?.locateReview(id)
    await nextTick()
    if (!result || component !== worklistComponent.value || version !== reviewOriginVersion ||
      worklist.loading || result !== worklist.result || focused !== document.activeElement) return
    if (result.anchor_result_id) target = document.getElementById(`bank-review-${result.anchor_result_id}`)
  }
  (target ?? document.getElementById('bank-entries'))?.focus()
}, { flush: 'post' })

function openRelated(id: string) {
  if (reviewBlocked.value || advancingReview.value) return
  reviewAdvanceFailed.value = false
  advancePosition = undefined
  reviewingEntryId.value = id
}

async function nextEntryReview() {
  const current = reviewingEntryId.value
  if (!current || advancePosition?.id !== current || reviewNavigationBlocked.value) return
  advancingReview.value = true
  reviewAdvanceFailed.value = false
  ownerRefreshVersion.value++
  try {
    const next = await worklistComponent.value?.nextReview(advancePosition)
    if (next === undefined) {
      reviewAdvanceFailed.value = true
      return
    }
    if (reviewBlocked.value || reviewingEntryId.value !== current) {
      reviewAdvanceFailed.value = true
      return
    }
    advancePosition = undefined
    reviewingEntryId.value = next
    if (next) setReviewOrigin(next)
  } finally {
    advancingReview.value = false
  }
}

function startReviewAdvance(bookingDate: ReviewPosition['booking_date']) {
  if (!reviewingEntryId.value) return
  advancePosition = { id: reviewingEntryId.value, booking_date: bookingDate }
  void nextEntryReview()
}

function onReviewChanged() {
  ownerRefreshVersion.value++
  worklistRefreshVersion.value++
}

function updateListScope(year: number | null, view: BankReviewView, page: number, account: string | null) {
  if (!route || !router) return
  const next = {
    year: year === null ? undefined : String(year),
    view: view === 'all' ? undefined : view,
    page: page === 1 ? undefined : String(page),
    review_account: (account ?? undefined) !== linkedReviewAccount.value
      ? account ?? 'all' : undefined,
  }
  if (Object.entries(next).some(([key, value]) => route.query[key] !== value)) {
    void router.replace({ query: { ...route.query, ...next }, hash: route.hash })
  }
}

function startSource() {
  if (!canStart.value) return
  clearFormFeedback()
  saveNotice.value = null
  sections.value = [...new Set([...sections.value, 'accounts'])]
  draft.value = { kind: 'source', label: '', iban: '', replaces_source_id: null }
  focusField('bank-label')
}

function startOpening(source: BankSource) {
  if (!canStart.value) return
  clearFormFeedback()
  saveNotice.value = null
  draft.value = {
    kind: 'opening',
    sourceId: source.id,
    expected_version: source.opening?.version ?? 0,
    opening_date: source.opening?.opening_date ?? null,
    account_opened_on: source.opening?.account_opened_on ?? null,
    accountOpenedOnEdited: false,
    account_closed_on: source.opening?.account_closure?.closed_on ?? null,
    account_closure_reference: source.opening?.account_closure?.source_reference ?? '',
    accountClosureEdited: false,
    clearAccountClosure: false,
    balance: source.opening?.balance ?? '',
    reason: '',
  }
  openingDetails.value = source.opening?.account_opened_on || source.opening?.account_closure ? ['evidence'] : []
}

function dismissOpening(show: boolean) {
  if (!show && !saving.value) closeForm()
}

function closeForm() {
  const origin = draft.value?.kind === 'opening'
    ? `bank-opening-${draft.value.sourceId}`
    : 'bank-add-account'
  draft.value = null
  clearFormFeedback()
  focusField(origin)
}

async function save() {
  const input = draft.value
  if (!input || !canSave.value) return
  saving.value = true
  clearFormFeedback()
  try {
    if (input.kind === 'source') {
      const source = await registerBankSource({
        label: input.label,
        iban: input.iban,
        replaces_source_id: input.replaces_source_id,
      })
      saveNotice.value = { key: 'accountReady', account: source.label }
    } else {
      if (!input.opening_date) return
      const reference = input.account_closure_reference.trim()
      const closureChanged = input.account_closed_on && (
        input.account_closed_on !== savedClosure.value?.closed_on || reference !== savedClosure.value?.source_reference
      )
      const source = await confirmBankOpening(input.sourceId, {
        expected_version: input.expected_version,
        opening_date: input.opening_date,
        balance: input.balance,
        ...(input.accountOpenedOnEdited && (input.account_opened_on || input.expected_version > 0)
          ? { account_opened_on: input.account_opened_on || null }
          : {}),
        ...(input.clearAccountClosure ? { account_closure: null } : closureChanged && input.account_closed_on
          ? { account_closure: { closed_on: input.account_closed_on, source_reference: reference } }
          : {}),
        ...(input.expected_version > 0 ? { reason: input.reason } : {}),
      })
      saveNotice.value = { key: 'openingSaved', account: source.label }
    }
    await load()
    closeForm()
  } catch (error) {
    closedYearConflict.value = readClosedBookYearConflict(error)
    if (closedYearConflict.value) {
      if (input.kind === 'opening') openingDetails.value = ['evidence']
      return
    }
    conflict.value = readBankConflict(error)
    if (conflict.value) {
      if (conflict.value.code === 'BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT') openingDetails.value = ['evidence']
      await load()
    } else {
      formError.value = error instanceof Error ? error.message : String(error)
    }
  } finally {
    saving.value = false
  }
}

onMounted(load)
watch(openingDatePicker, picker => picker?.focus(), { flush: 'post' })
watch([accountOpenedAfterBaseline, closureNeedsEvidence], ([invalidOpening, incompleteClosure]) => {
  if (invalidOpening || incompleteClosure) openingDetails.value = ['evidence']
})
watch([() => !!ledger.value, () => props.linkedEntryId, () => router?.currentRoute.value],
  ([loaded, entry, current], [wasLoaded, previousEntry, previousRoute]) => {
    if (!loaded || !entry || reviewNavigationBlocked.value) return
    if (wasLoaded && entry === previousEntry && !fundingSourceRouteChanged(current, previousRoute)) return
    setReviewOrigin(entry, fundingSourceTrigger(router, current))
    if (reviewingEntryId.value === entry) focusField('bank-entry-review-heading')
    else reviewingEntryId.value = entry
  })
watch([() => !!ledger.value, () => props.linkedAccountId, () => props.linkedEntryId,
  () => props.linkedMovementId, () => props.fundingYear, () => route?.hash],
([loaded, account, entry, movement, fundingYear, hash]) => {
    if (!loaded) return
    if (!entry && hash === '#bank-entries') focusField('bank-entries')
    else if (!entry && hash === '#bank-accounts') {
      sections.value = [...new Set([...sections.value, 'accounts'])]
      focusField('bank-accounts')
    } else if (!entry && account && !movement && !fundingYear) {
      sections.value = [...new Set([...sections.value, 'accounts'])]
      const source = sourcesById.value.get(account)
      if (hash === '#bank-account-opening' && source && !source.opening && canStart.value) startOpening(source)
      else focusField(`bank-account-${account}`)
    }
    if (movement || fundingYear) sections.value = [...new Set([...sections.value, 'movements'])]
    if (!sources.value.length) sections.value = [...new Set([...sections.value, 'accounts'])]
  })
</script>

<template>
  <div class="bank-ledger bank-page" :aria-busy="loading">
    <header class="bank-page-header">
      <h2>{{ t('nav.bankLedger') }}</h2>
      <n-space align="center" wrap>
        <BankRouteButton v-if="precloseReturn" :to="precloseReturn" :disabled="reviewBlocked || advancingReview">
          {{ t('bankReview.returnToClose') }}
        </BankRouteButton>
        <BankRouteButton :to="{ name: 'bank-imports' }">{{ t('bankImport.inbox') }}</BankRouteButton>
        <n-button id="bank-add-account" type="primary" :disabled="!canStart" @click="startSource">
          {{ t('bankLedger.addAccount') }}
        </n-button>
      </n-space>
    </header>

    <p v-if="loading" role="status">{{ t('bankLedger.loading') }}</p>
    <n-alert v-if="loadFailed && !draft" type="error">
      {{ t('bankLedger.loadFailed') }}
      <n-button text :disabled="saving" @click="load">{{ t('common.retry') }}</n-button>
    </n-alert>
    <n-alert v-if="saveNotice" type="success">
      {{ t(`bankLedger.${saveNotice.key}`, { account: saveNotice.account }) }}
    </n-alert>

    <component
      v-if="draft"
      :is="draft.kind === 'opening' ? NModal : NCard"
      v-bind="draft.kind === 'opening' ? openingModalProps : {}"
      :title="draftTitle"
    >
      <form class="bank-form" :class="{ 'bank-opening-form': draft.kind === 'opening' }" @submit.prevent="save">
        <n-alert v-if="loadFailed" type="error">
          {{ t('bankLedger.loadFailed') }}
          <n-button text :disabled="saving" @click="load">{{ t('common.retry') }}</n-button>
        </n-alert>
        <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
        <n-alert v-else-if="conflict?.code === 'BANK_SOURCE_REPLACEMENT_CONFLICT'" type="warning">
          {{ t('bankLedger.replacementConflict') }}
        </n-alert>
        <n-alert v-else-if="conflict?.code === 'BANK_OPENING_VERSION_CONFLICT'" type="warning">
          {{ t('bankLedger.openingConflict') }}
        </n-alert>
        <n-alert v-else-if="conflict?.code === 'BANK_OPENING_EVIDENCE_CONFLICT'" type="warning">
          {{ t('bankLedger.openingEvidenceConflict') }}
        </n-alert>
        <n-alert
          v-else-if="conflict?.code === 'BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT'"
          type="warning"
          role="alert"
          data-account-closure-conflict
        >
          {{ t('bankLedger.accountClosure.conflict') }}
          <div v-if="conflict.closure_issue">{{ t(`bankLedger.accountClosure.issue.${conflict.closure_issue}`) }}</div>
        </n-alert>
        <n-alert v-else-if="formError" type="error">{{ formError }}</n-alert>

        <template v-if="draft.kind === 'source'">
          <n-form-item :label="t('bankLedger.accountLabel')" :label-props="{ for: 'bank-label' }" required>
            <n-input v-model:value="draft.label" :disabled="saving" :input-props="{ id: 'bank-label' }" />
          </n-form-item>
          <n-form-item :label="t('bankLedger.iban')" :label-props="{ for: 'bank-iban' }" required>
            <n-input v-model:value="draft.iban" :disabled="saving" :input-props="{ id: 'bank-iban', spellcheck: false }" />
          </n-form-item>
          <n-form-item
            v-if="replacementOptions.length"
            :label="t('bankLedger.replacement')"
            :label-props="{ for: 'bank-replacement' }"
          >
            <n-select
              v-model:value="draft.replaces_source_id"
              :options="replacementOptions"
              :placeholder="t('bankLedger.noReplacement')"
              :input-props="{ id: 'bank-replacement' }"
              :disabled="saving"
              filterable
              clearable
            />
          </n-form-item>
        </template>
        <template v-else>
          <n-text depth="2" class="bank-opening-account">{{ sourceName(draft.sourceId) }}</n-text>
          <n-text v-if="editingSource?.opening" depth="3">
            {{ t('bankLedger.currentOpening', {
              amount: `${editingSource.currency} ${editingSource.opening.balance}`,
              date: editingSource.opening.opening_date,
            }) }}
          </n-text>
          <div class="bank-opening-fields">
            <n-form-item
              :label="t('bankLedger.openingDate')" :label-props="{ id: 'bank-opening-date-label' }" required
            >
              <n-date-picker
                id="bank-opening-date" ref="openingDatePicker" v-model:formatted-value="draft.opening_date"
                type="date" format="yyyy-MM-dd" value-format="yyyy-MM-dd" placeholder="YYYY-MM-DD"
                role="group" aria-labelledby="bank-opening-date-label" aria-describedby="bank-opening-date-hint"
                :disabled="saving"
              />
              <template #feedback><span id="bank-opening-date-hint">{{ t('bankLedger.openingDateHint') }}</span></template>
            </n-form-item>
            <n-form-item
              :label="t('bankLedger.openingBalance')" :label-props="{ for: 'bank-opening-balance' }" required
            >
              <n-input
                v-model:value="draft.balance" :input-props="{ id: 'bank-opening-balance', inputmode: 'decimal' }"
                :placeholder="t('bankLedger.amountPlaceholder')" :disabled="saving"
              />
            </n-form-item>
          </div>
          <n-form-item
            v-if="draft.expected_version > 0"
            :label="t('bankLedger.revisionReason')"
            :label-props="{ for: 'bank-opening-reason' }"
            required
          >
            <n-input
              v-model:value="draft.reason"
              type="textarea"
              :input-props="{ id: 'bank-opening-reason' }"
              :disabled="saving"
            />
          </n-form-item>
          <n-collapse v-model:expanded-names="openingDetails" class="bank-opening-evidence">
            <n-collapse-item name="evidence">
              <template #header="{ collapsed }">
                <n-button text data-bank-opening-evidence :aria-expanded="!collapsed">
                  {{ t('bankLedger.openingEvidence') }}
                </n-button>
              </template>
              <template #header-extra>
                <n-text v-if="accountOpenedAfterBaseline || closureNeedsEvidence" type="warning">
                  {{ t('bankLedger.checkOpeningEvidence') }}
                </n-text>
              </template>
              <n-text v-if="editingSource?.opening?.account_opened_on" depth="3" class="bank-saved-account-date">
                {{ t('bankLedger.currentAccountOpenedOn', { date: editingSource.opening.account_opened_on }) }}
              </n-text>
              <n-form-item
                :label="t('bankLedger.accountOpenedOn')" :label-props="{ id: 'bank-account-opened-on-label' }"
                :validation-status="accountOpenedAfterBaseline ? 'error' : undefined"
              >
                <n-date-picker
                  id="bank-account-opened-on" v-model:formatted-value="draft.account_opened_on"
                  type="date" format="yyyy-MM-dd" value-format="yyyy-MM-dd" placeholder="YYYY-MM-DD" clearable
                  role="group" aria-labelledby="bank-account-opened-on-label" aria-describedby="bank-account-opened-on-hint"
                  :aria-invalid="accountOpenedAfterBaseline"
                  :is-date-disabled="accountOpenedDateDisabled" :disabled="saving"
                  @update:formatted-value="draft.accountOpenedOnEdited = true"
                />
                <template #feedback>
                  <span id="bank-account-opened-on-hint">
                    {{ t(draft.expected_version > 0 ? 'bankLedger.reviseAccountOpenedOnHint' : 'bankLedger.accountOpenedOnHint') }}
                    <span v-if="closedYearConflict && (!draft.account_opened_on || draft.accountOpenedOnEdited)">
                      {{ t('bankLedger.closedYearAccountOpenedOnHint') }}
                    </span>
                    <span v-if="accountOpenedAfterBaseline" role="status">{{ t('bankLedger.accountOpenedOnAfterBaseline') }}</span>
                  </span>
                </template>
              </n-form-item>
              <n-divider title-placement="left">{{ t('bankLedger.accountClosure.title') }}</n-divider>
              <n-text depth="3" id="bank-account-closure-hint">{{ t('bankLedger.accountClosure.hint') }}</n-text>
              <dl v-if="savedClosure && conflict" class="bank-balance">
                <div>
                  <dt>{{ t('bankLedger.accountClosure.savedDate') }}</dt>
                  <dd><time :datetime="savedClosure.closed_on">{{ savedClosure.closed_on }}</time></dd>
                </div>
                <div>
                  <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
                  <dd>{{ savedClosure.source_reference }}</dd>
                </div>
              </dl>
              <div class="bank-opening-fields">
                <n-form-item :label="t('bankLedger.accountClosure.date')" :label-props="{ id: 'bank-account-closed-on-label' }">
                  <n-date-picker
                    id="bank-account-closed-on" v-model:formatted-value="draft.account_closed_on"
                    type="date" format="yyyy-MM-dd" value-format="yyyy-MM-dd" placeholder="YYYY-MM-DD" clearable
                    role="group" aria-labelledby="bank-account-closed-on-label" aria-describedby="bank-account-closure-hint"
                    :disabled="saving || draft.clearAccountClosure" @update:formatted-value="draft.accountClosureEdited = true"
                  />
                </n-form-item>
                <n-form-item
                  :label="t('bankLedger.accountClosure.reference')" :label-props="{ for: 'bank-account-closure-reference' }"
                >
                  <n-input
                    v-model:value="draft.account_closure_reference" :input-props="{ id: 'bank-account-closure-reference' }"
                    :disabled="saving || draft.clearAccountClosure" @update:value="draft.accountClosureEdited = true"
                  />
                </n-form-item>
              </div>
              <n-checkbox v-if="savedClosure || draft.clearAccountClosure" id="bank-account-closure-clear"
                v-model:checked="draft.clearAccountClosure" :disabled="saving">
                {{ t('bankLedger.accountClosure.clear') }}
              </n-checkbox>
              <n-text v-if="closureNeedsEvidence" tag="p" type="warning" role="status">
                {{ t('bankLedger.accountClosure.incomplete') }}
              </n-text>
            </n-collapse-item>
          </n-collapse>
        </template>
        <n-space justify="end" wrap>
          <n-button :disabled="saving" @click="closeForm">{{ t('common.cancel') }}</n-button>
          <n-button attr-type="submit" type="primary" :loading="saving" :disabled="!canSave">
            {{ t(draft.kind === 'opening' && draft.expected_version === 0 ? 'common.confirm' : 'common.save') }}
          </n-button>
        </n-space>
      </form>
    </component>

    <n-collapse v-if="ledger" v-model:expanded-names="sections" display-directive="show">
      <n-collapse-item name="accounts">
        <template #header="{ collapsed }">
          <n-button id="bank-accounts" text :aria-expanded="!collapsed" data-bank-accounts>{{ t('bankLedger.accounts') }}</n-button>
        </template>
        <n-card tag="section" :aria-label="t('bankLedger.accounts')">
          <n-empty v-if="!sources.length" :description="t('bankLedger.noAccounts')" />
          <n-card
            v-for="{ source, balance, coverageGaps } in accounts"
            :key="source.id"
            :id="`bank-account-${source.id}`"
            tabindex="-1"
            size="small"
            class="bank-account"
            :title="source.label"
            :data-source-id="source.id"
          >
            <p>{{ source.iban }} · {{ source.currency }}</p>
            <p v-if="source.replaces_source_id">
              {{ t('bankLedger.replacesAccount', { account: sourceName(source.replaces_source_id) }) }}
            </p>
            <dl v-if="balance" class="bank-balance">
              <div>
                <dt>{{ t('bankLedger.balance') }}</dt>
                <dd>
                  {{ balance.balance === null ? t('bankLedger.unknownBalance') : `${balance.currency} ${balance.balance}` }}
                </dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.verifiedDate') }}</dt>
                <dd>
                  <time v-if="balance.balance_as_of" :datetime="balance.balance_as_of">{{ balance.balance_as_of }}</time>
                  <span v-else>—</span>
                </dd>
              </div>
              <div v-if="source.opening?.account_opened_on">
                <dt>{{ t('bankLedger.accountOpenedOnRead') }}</dt>
                <dd><time :datetime="source.opening.account_opened_on">{{ source.opening.account_opened_on }}</time></dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.verification') }}</dt>
                <dd>
                  <n-tag size="small" :type="balance.verification_state === 'MISSING_OPENING' ? 'warning' : 'success'">
                    {{ t(`bankLedger.verificationState.${balance.verification_state}`) }}
                  </n-tag>
                </dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.coverage') }}</dt>
                <dd v-if="balance.coverage_start && balance.coverage_end">
                  {{ balance.coverage_start }} – {{ balance.coverage_end }}
                </dd>
                <dd v-else>{{ t('bankLedger.noCoverage') }}</dd>
              </div>
            </dl>
            <dl v-if="source.opening?.account_closure" class="bank-balance" data-account-closure>
              <div>
                <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
                <dd><time :datetime="source.opening.account_closure.closed_on">{{ source.opening.account_closure.closed_on }}</time></dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
                <dd>{{ source.opening.account_closure.source_reference }}</dd>
              </div>
            </dl>
            <n-alert v-if="coverageGaps.length" type="warning" :title="t('bankLedger.coverageGaps')" class="bank-coverage-gaps">
              <ul>
                <li v-for="gap in coverageGaps" :key="gap.start">
                  <time :datetime="gap.start">{{ gap.start }}</time> – <time :datetime="gap.end">{{ gap.end }}</time>
                </li>
              </ul>
            </n-alert>
            <n-button
              :id="`bank-opening-${source.id}`"
              :disabled="!canStart"
              @click="startOpening(source)"
            >
              {{ t(source.opening ? 'bankLedger.reviseOpening' : 'bankLedger.confirmOpening') }}
            </n-button>
          </n-card>
        </n-card>

      </n-collapse-item>
      <n-collapse-item name="movements">
        <template #header="{ collapsed }">
          <n-button text :aria-expanded="!collapsed" data-bank-movements>{{ t('bankDecision.ownerMovements') }}</n-button>
        </template>
        <BankOwnerMovements
          :refresh-version="ownerRefreshVersion"
          :reviewing-entry-id="reviewingEntryId"
          :linked-movement-id="linkedMovementId"
          :ledger-year="year"
          :funding-year="fundingYear"
          @review-entry="reviewEntry"
          @changed="entryRefreshVersion++; worklistRefreshVersion++"
        />
      </n-collapse-item>
    </n-collapse>

    <BankWorklist v-if="ledger" ref="worklistComponent" :sources="sources" :review-id="reviewingEntryId"
      :refresh-version="worklistRefreshVersion" :initial-year="year" :initial-view="view" :initial-page="page" :initial-account="reviewAccount"
      @review="reviewEntry" @scope="updateListScope" />

    <n-drawer :show="!!reviewingEntryId" placement="right" width="min(640px, 100vw)"
      aria-labelledby="bank-entry-review-heading" :auto-focus="false"
      :mask-closable="false" :close-on-esc="!reviewBlocked && !advancingReview" @update:show="shown => !shown && closeEntryReview()"
      @after-leave="restoreReviewFocus">
      <n-drawer-content>
        <n-alert v-if="reviewAdvanceFailed" type="error" role="alert">
          {{ t('bankReview.nextLoadFailed') }}
          <n-button :disabled="reviewBlocked || advancingReview" @click="nextEntryReview">{{ t('common.retry') }}</n-button>
        </n-alert>
        <BankEntryReview
          v-if="reviewingEntryId"
          :key="reviewingEntryId"
          :entry-id="reviewingEntryId" :year="year" :advancing="advancingReview"
          :evidence-matches="worklist.result?.items.find(row => row.id === reviewingEntryId)?.evidence_matches"
          :refresh-version="entryRefreshVersion"
          :source-name="sourceName"
          @guard="reviewBlocked = $event"
          @close="closeEntryReview"
          @changed="onReviewChanged" @next="startReviewAdvance" @related="openRelated"
        />
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<style scoped src="./bankPage.css"></style>
<style scoped>
.bank-ledger { grid-template-columns: minmax(0, 1fr); }
.bank-ledger p {
  margin: 0;
}
.bank-form {
  max-width: 36rem;
}
.bank-opening-form {
  max-width: none;
}
.bank-opening-account {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.bank-opening-form > .n-text {
  display: block;
  margin-bottom: 12px;
}
.bank-opening-fields {
  display: grid;
  align-items: start;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 13rem), 1fr));
  gap: 0 16px;
}
.bank-opening-form :deep(.n-date-picker) {
  width: 100%;
}
.bank-opening-evidence {
  margin: 12px 0 20px;
}
.bank-opening-evidence :deep(.n-divider) {
  margin-block: 0 12px;
}
#bank-account-closure-hint,
.bank-saved-account-date {
  display: block;
  margin-bottom: 12px;
}
.bank-account,
.bank-form p {
  overflow-wrap: anywhere;
}
.bank-form p,
.bank-form :deep(.n-alert) {
  margin-bottom: 0.75rem;
}
.bank-account + .bank-account {
  margin-top: 0.75rem;
}
.bank-balance {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr));
  gap: 0.75rem;
}
.bank-balance dt {
  font-size: 0.875rem;
}
.bank-balance dd {
  margin: 0;
}
.bank-coverage-gaps {
  margin-block-end: 0.75rem;
}
.bank-coverage-gaps ul {
  margin-block: 0;
  padding-inline-start: 1.25rem;
}
</style>
