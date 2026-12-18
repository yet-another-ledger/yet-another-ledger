<script setup lang="ts">
import { computed, nextTick, provide, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute } from 'vue-router'
import { dateEnUS, dateZhCN, enUS, zhCN, NConfigProvider, NAlert, NButton, NCard, NCheckbox, NCollapse, NCollapseItem, NForm, NSpace, NSpin, NTag } from 'naive-ui'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import { ApiError } from '../../api/http'
import { fetchVatBalance, previewVatBalance, saveVatBalance, type VatBalance, type VatBalanceConflict, type VatBalanceSaveCommand, type VatManualDraft } from '../../api/vatBalance'
import { formatDate } from '../../utils/date'
import { secureUuid } from '../../utils/uuid'
import RouteButton from '../RouteButton.vue'
import BookYearClosedAlert from './BookYearClosedAlert.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import VatBalanceAdditionalInputs from './VatBalanceAdditionalInputs.vue'
import VatBalanceQuarterEditor from './VatBalanceQuarterEditor.vue'
import { annualWorksheetLink, bankEntryLink, bookVersionLink } from './bookYearNavigation'
import { useVatReconciliationText } from './useVatReconciliationText'
import {
  blankQuarters, periodValue, previewInputs, rejectedVatFields, vatFieldErrors,
  type AdjustmentForm, type OpeningForm, type VatFieldError,
} from './vatBalanceDraft'

const props = defineProps<{ year: number; inWorksheet?: boolean; bookVersion?: string; disabled?: boolean }>()
const emit = defineEmits<{ editBook: [row: 'vat_payable' | 'vat_receivable']; saved: [] }>()
const route = useRoute()
const { t, locale } = useI18n()
const { vatBasisText } = useVatReconciliationText()
const chinese = computed(() => locale.value.toLowerCase().startsWith('zh'))
const prefix = useId()
const expanded = ref(false)
const heading = ref<HTMLElement>()
const content = ref<HTMLElement>()
const trigger = ref<InstanceType<typeof NButton>>()
const basis = ref<VatBalance | null>(null)
const result = ref<VatBalance | null>(null)
const pending = ref(false)
const error = ref<'failed' | 'stale' | 'invalid' | 'saveFailed' | 'closed' | 'duplicate' | null>(null)
const conflictRows = ref<VatBalanceConflict['detail']['rows']>([])
const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
const saved = ref<number | null>(null)
const saveStatus = ref<HTMLElement>()
const quarters = ref(blankQuarters())
const opening = ref<OpeningForm[]>([])
const adjustments = ref<AdjustmentForm[]>([])
const manual = ref<VatManualDraft | null>(null)
const sections = ref<string[]>([])
const fieldErrors = ref<Record<string, VatFieldError>>({})
provide(vatFieldErrors, fieldErrors)
const confirmed = ref(false)
const displayed = computed(() => result.value ?? basis.value)
const submitted = ref('')
const draftKey = computed(() => JSON.stringify([quarters.value, opening.value, adjustments.value, manual.value]))
const draftChanged = computed(() => !!result.value && submitted.value !== draftKey.value)
const canConfirm = computed(() => !!result.value?.replacement_required && !draftChanged.value
  && !pending.value && !error.value && !closedYearConflict.value)
let request = 0
let draftRevision = 0
let loadedDraft = false
let retry: VatBalanceSaveCommand | null = null

function hydrate(data: VatBalance) {
  for (const [index, item] of quarters.value.entries()) {
    const decision = data.quarters[index]?.decision
    if (!decision) continue
    item.kind = decision.kind
    item.evidence = { ...decision.evidence }
    item.differenceEvidence = decision.difference_evidence ? { ...decision.difference_evidence } : null
    if (decision.kind !== 'not_applicable') {
      item.amount = decision.amount
      item.filedAmount = decision.filed_amount ?? ''
      item.filedOn = decision.filed_on ?? null
      item.paymentReference = decision.payment_reference ?? ''
    }
  }
  const carriedPeriods = new Set(data.carried_opening_periods?.map(periodValue))
  opening.value = (data.opening_items ?? []).map(({ period, amount, evidence, ...consumed }) => {
    const value = periodValue(period)
    return carriedPeriods.has(value)
      ? { period: value, amount, evidence, use_prior_close_consumed: true }
      : { period: value, amount, evidence, ...consumed }
  })
  adjustments.value = data.adjustments.map(item => ({
    ...item, period: periodValue(item.period),
    offset_period: item.offset_period ? periodValue(item.offset_period) : null,
  }))
  manual.value = data.manual_balance ? structuredClone(data.manual_balance) : null
}

const canSave = computed(() => !!result.value?.can_save && !draftChanged.value && !props.disabled
  && !pending.value && !closedYearConflict.value && (!error.value || error.value === 'saveFailed')
  && (!result.value.replacement_required || confirmed.value))

function clearError() {
  error.value = null
  conflictRows.value = []
  closedYearConflict.value = null
}

function showConflict(reason: ApiError) {
  closedYearConflict.value = readClosedBookYearConflict(reason)
  if (closedYearConflict.value) return
  const body = reason.detail as Partial<VatBalanceConflict> | null
  const detail = body?.detail
  conflictRows.value = detail?.rows ?? []
  error.value = detail?.code === 'vat_balance_closed' ? 'closed'
    : detail?.code === 'vat_balance_duplicate_evidence' ? 'duplicate' : 'stale'
}

async function showInvalid(errors: Record<string, VatFieldError>) {
  error.value = 'invalid'
  fieldErrors.value = errors
  const first = Object.keys(errors)[0]
  const section = first?.split('-')[0]
  if (section && ['opening', 'adjustments', 'manual'].includes(section) && !sections.value.includes(section)) {
    sections.value = [...sections.value, section]
  }
  await nextTick()
  const field = first && content.value?.querySelector(`[data-invalid-vat-field="${first}"]`)
  const control = field && field.querySelector<HTMLElement>('input:not([tabindex="-1"]), textarea, [tabindex="0"]')
  if (control) control.focus()
  else content.value?.querySelector<HTMLElement>('[data-vat-error]')?.focus()
}

async function load() {
  const token = ++request
  pending.value = true
  clearError()
  retry = null
  fieldErrors.value = {}
  result.value = null
  confirmed.value = false
  try {
    const data = await fetchVatBalance(props.year)
    if (token === request) {
      basis.value = data
      if (!loadedDraft) hydrate(data)
      loadedDraft = true
    }
  } catch {
    if (token === request) error.value = 'failed'
  } finally {
    if (token === request) pending.value = false
  }
}

function closeWithEscape(event: KeyboardEvent) {
  if (expanded.value && (event.target === heading.value || event.target === event.currentTarget)) {
    void toggle()
  }
}

async function toggle() {
  expanded.value = !expanded.value
  if (expanded.value) {
    if (!basis.value && !pending.value) void load()
    await nextTick()
    heading.value?.focus()
  } else {
    await nextTick()
    trigger.value?.$el.focus()
  }
}

watch([() => props.year, () => props.bookVersion], ([year], [previousYear]) => {
  ++request
  basis.value = result.value = null
  submitted.value = ''
  clearError()
  pending.value = false
  fieldErrors.value = {}
  confirmed.value = false
  if (year !== previousYear) {
    loadedDraft = false
    saved.value = null
    quarters.value = blankQuarters()
    opening.value = []
    adjustments.value = []
    manual.value = null
    sections.value = []
  }
  if (expanded.value) void load()
})

watch([() => route?.hash, () => props.inWorksheet], ([hash, inWorksheet]) => {
  if (hash === '#book-vat-balance' && inWorksheet && !expanded.value) void toggle()
}, { immediate: true, flush: 'post' })

function setConfirmation(value: boolean) {
  confirmed.value = value
  if (!value && result.value?.replacement_confirmed) result.value.replacement_confirmed = false
}

watch(draftKey, () => {
  ++draftRevision
  retry = null
  saved.value = null
  setConfirmation(false)
  if (error.value === 'invalid') error.value = null
  fieldErrors.value = {}
}, { flush: 'sync' })

async function preview() {
  if (!basis.value || pending.value) return
  const { inputs, errors, fields } = previewInputs(quarters.value, opening.value, adjustments.value, manual.value)
  if (Object.keys(errors).length) {
    clearError()
    confirmed.value = false
    await showInvalid(errors)
    return
  }
  const token = ++request
  retry = null
  saved.value = null
  const sent = draftKey.value
  const sentRevision = draftRevision
  const confirmReplacement = canConfirm.value && confirmed.value
  const comparedBasis = result.value?.cutoff.basis
  pending.value = true
  clearError()
  fieldErrors.value = {}
  try {
    const data = await previewVatBalance(props.year, {
      ...inputs, expected_book_basis: basis.value.book_basis, expected_vat_basis: basis.value.vat_basis,
      confirm_replacement: confirmReplacement,
    })
    if (token === request) {
      submitted.value = sent
      confirmed.value = confirmReplacement && comparedBasis === data.cutoff.basis && sentRevision === draftRevision
      result.value = { ...data, replacement_confirmed: data.replacement_confirmed && confirmed.value }
      if (sentRevision === draftRevision) {
        const filingErrors: Record<string, VatFieldError> = {}
        for (const issue of data.issues) {
          if (issue.code === 'filing_date_required' && issue.period) {
            filingErrors[`q${issue.period.quarter}-filed-date`] = 'filingDate'
          }
        }
        if (Object.keys(filingErrors).length) {
          pending.value = false
          await showInvalid(filingErrors)
        }
      }
    }
  } catch (reason) {
    if (token === request) {
      result.value = null
      confirmed.value = false
      if (reason instanceof ApiError && reason.status === 422) {
        pending.value = false
        await showInvalid(rejectedVatFields(reason.detail, fields))
      } else if (reason instanceof ApiError && reason.status === 409) {
        showConflict(reason)
      } else {
        error.value = 'failed'
      }
    }
  } finally {
    if (token === request) pending.value = false
  }
}
async function save() {
  if (!basis.value || !result.value || !canSave.value) return
  const { inputs } = previewInputs(quarters.value, opening.value, adjustments.value, manual.value)
  const command = retry ?? {
    ...inputs,
    expected_book_basis: result.value.book_basis,
    expected_vat_basis: result.value.vat_basis,
    expected_cutoff_basis: result.value.cutoff.basis,
    command_id: secureUuid(),
    confirm_replacement: confirmed.value,
  }
  retry = command
  const token = ++request
  pending.value = true
  clearError()
  try {
    const data = await saveVatBalance(props.year, command)
    if (token !== request) return
    basis.value = data
    result.value = null
    retry = null
    confirmed.value = false
    saved.value = data.saved_revision?.version ?? null
    await nextTick()
    saveStatus.value?.focus()
    emit('saved')
  } catch (reason) {
    if (token !== request) return
    if (reason instanceof ApiError && reason.status === 409) {
      showConflict(reason)
      retry = null
      confirmed.value = false
    } else {
      error.value = 'saveFailed'
    }
    await nextTick()
    content.value?.querySelector<HTMLElement>('[data-vat-error]')?.focus()
  } finally {
    if (token === request) pending.value = false
  }
}
</script>

<template>
  <NConfigProvider :locale="chinese ? zhCN : enUS" :date-locale="chinese ? dateZhCN : dateEnUS">
  <section :id="inWorksheet ? 'book-vat-balance' : undefined" class="vat-balance" tabindex="-1" :aria-labelledby="expanded ? prefix + '-heading' : undefined" @keydown.esc="closeWithEscape">
    <NButton ref="trigger" :aria-expanded="expanded" :aria-controls="prefix + '-content'" @click="toggle">
      {{ t(expanded ? 'vatBalance.hide' : 'vatBalance.open') }}
    </NButton>
    <div v-if="expanded" :id="prefix + '-content'" ref="content" class="vat-balance-content">
      <h3 :id="prefix + '-heading'" ref="heading" tabindex="-1">{{ t('vatBalance.open') }}</h3>
      <p>{{ t('vatBalance.purpose') }}</p>
      <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" tabindex="-1" data-vat-error />
      <NAlert v-else-if="error" type="error" role="alert" tabindex="-1" data-vat-error>
        {{ t('vatBalance.error.' + error) }}
        <ul v-if="conflictRows.length">
          <li v-for="row in conflictRows" :key="row">{{ t('incomeTax.balance.rows.' + row) }}</li>
        </ul>
        <RouteButton v-if="error === 'closed' && basis?.active_close_version"
          :to="bookVersionLink(year, basis.active_close_version, '#vat-basis-at-close')" wrap>
          {{ t('vatBalance.viewHistory') }}
        </RouteButton>
        <NButton v-if="error !== 'invalid'" size="small" :loading="pending" @click="load">
          {{ t('vatBalance.reload') }}
        </NButton>
      </NAlert>
      <p v-if="saved" ref="saveStatus" tabindex="-1" role="status">{{ t('vatBalance.saved', { version: saved }) }}</p>
      <NAlert v-if="basis?.requires_reconfirmation" type="warning">{{ t('vatBalance.reconfirm') }}</NAlert>
      <NAlert v-if="result?.active_close_version && result.issues.some(issue => issue.code === 'closed_difference')"
        type="warning">{{ t('vatBalance.error.closed') }}</NAlert>
      <NAlert v-if="draftChanged" type="warning" role="status">{{ t('vatBalance.draftChanged') }}</NAlert>
      <NSpace v-if="pending" align="center" role="status">
        <NSpin size="small" />
        {{ t('vatBalance.loading') }}
      </NSpace>
      <template v-if="basis && displayed">
        <NSpace v-if="displayed.active_close_version" align="center">
          <NTag type="info">{{ t('vatBalance.frozen') }}</NTag>
          <RouteButton :to="bookVersionLink(year, displayed.active_close_version, '#vat-basis-at-close')" wrap>
            {{ t(displayed.saved_revision ? 'vatBalance.viewHistory' : 'bookYear.version', { version: displayed.active_close_version }) }}
          </RouteButton>
        </NSpace>
        <div class="vat-balance-grid">
          <NCard v-for="view in (['cutoff', 'current'] as const)" :key="view" size="small"
            :title="t('vatBalance.' + view)">
            <NSpace vertical size="small">
              <div>{{ formatDate(displayed[view].through) }} · {{ displayed.currency }}</div>
              <NTag size="small">{{ t('vatBalance.viewKind.' + displayed[view].kind) }}</NTag>
            </NSpace>
            <dl class="vat-figures">
              <dt>{{ t('incomeTax.balance.rows.vat_payable') }}</dt>
              <dd><IncomeTaxAmount :amount="displayed[view].payable" /></dd>
              <dt>{{ t('incomeTax.balance.rows.vat_receivable') }}</dt>
              <dd><IncomeTaxAmount :amount="displayed[view].receivable" /></dd>
            </dl>
            <NAlert v-if="displayed[view].kind === 'incomplete'
              && displayed.issues.some(issue => issue.code === 'before_opening_cutoff' && issue.views.includes(view))"
              type="info">
              {{ t('vatBalance.issue.before_opening_cutoff') }}
            </NAlert>
            <NCollapse v-if="displayed[view].items.length && displayed[view].kind !== 'manual'">
              <NCollapseItem name="items">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.itemDetails') }}</NButton>
            </template>
                <NCard v-for="item in displayed[view].items" :key="`${item.period.tax_year}-${item.period.quarter}`"
                  size="small">
                  <strong>{{ t('vatBalance.period', { year: item.period.tax_year, quarter: item.period.quarter }) }}</strong>
                  <dl class="vat-figures">
                    <dt>{{ t('vatBalance.startingAmount') }}</dt><dd><IncomeTaxAmount :amount="item.amount" /></dd>
                    <dt>{{ t('vatBalance.signedResidual') }}</dt><dd><IncomeTaxAmount :amount="item.residual" /></dd>
                  </dl>
                  <template v-if="item.previous_cutoff && item.opening_item">
                    <p>{{ t('vatBalance.carriedAt', { date: item.previous_cutoff }) }} · {{ item.source_close_id }}</p>
                    <p>{{ item.opening_item.evidence.reference }} · {{ item.opening_item.evidence.explanation }}</p>
                    <p v-for="id in item.opening_item.consumed_bank_ids" :key="id">{{ t('vatBalance.consumedBank') }} · {{ id }}</p>
                    <p v-for="reference in item.opening_item.consumed_adjustment_references" :key="reference">
                      {{ t('vatBalance.consumedAdjustments') }} · {{ reference }}
                    </p>
                  </template>
                  <p v-for="id in item.applied_bank_ids" :key="id">
                    <RouteButton :to="bankEntryLink(id)" size="tiny" wrap>{{ t('vatBalance.bankEntry') }} · {{ id }}</RouteButton>
                  </p>
                  <p v-for="reference in item.applied_adjustment_references" :key="reference">{{ reference }}</p>
                </NCard>
              </NCollapseItem>
            </NCollapse>
          </NCard>
        </div>

        <NCard size="small" :title="t('vatBalance.comparison')">
          <p v-if="result" role="status">{{ t('vatBalance.unsaved') }}</p>
          <div class="vat-balance-grid">
            <section v-for="cell in displayed.cells" :key="cell.row">
              <h4>{{ t('incomeTax.balance.rows.' + cell.row) }}</h4>
              <dl class="vat-figures">
                <dt>{{ t('vatBalance.opening') }}</dt>
                <dd v-if="cell.opening.status === 'not_applicable'">{{ t('vatBalance.quarterKind.not_applicable') }}</dd>
                <dd v-else><IncomeTaxAmount :amount="cell.opening.amount" /></dd>
                <dt>{{ t('vatBalance.existing') }}</dt>
                <dd v-if="cell.existing.status === 'not_applicable'">{{ t('vatBalance.quarterKind.not_applicable') }}</dd>
                <dd v-else><IncomeTaxAmount :amount="cell.existing.amount" /></dd>
                <dt>{{ t('vatBalance.proposed') }}</dt><dd><IncomeTaxAmount :amount="cell.proposed" /></dd>
                <dt>{{ t('vatBalance.difference') }}</dt><dd><IncomeTaxAmount :amount="cell.difference" /></dd>
              </dl>
              <p v-if="displayed.saved_revision">{{ t('vatBalance.detailReference') }} · {{ cell.detail_reference }}</p>
              <p v-for="source in cell.opening.evidence" :key="source.source_id">
                {{ vatBasisText(source.reference ?? '', source.vat_reconciliation_reference) || t(source.explanation_key) }}
              </p>
              <RouteButton v-if="!inWorksheet" :to="annualWorksheetLink(year, `book-row-${cell.row}-closing`)" wrap>
                {{ t('vatBalance.openWorksheetRow') }}
              </RouteButton>
              <NButton v-else-if="cell.existing.can_edit && !displayed.active_close_version"
                :disabled="disabled" @click="emit('editBook', cell.row)">{{ t('vatBalance.editWorksheetRow') }}</NButton>
            </section>
          </div>
          <dl class="vat-figures">
            <dt>{{ t('vatBalance.bookDifference') }}</dt>
            <dd><IncomeTaxAmount :amount="displayed.book_difference" /></dd>
            <dt>{{ t('vatBalance.proposedBookDifference') }}</dt>
            <dd><IncomeTaxAmount :amount="displayed.proposed_book_difference" /></dd>
          </dl>
          <NCheckbox v-if="result?.replacement_required" :checked="confirmed" :disabled="!canConfirm"
            :aria-disabled="!canConfirm"
            @update:checked="value => { if (canConfirm) setConfirmation(value) }">
            {{ t('vatBalance.confirmReplacement') }}
          </NCheckbox>
          <NTag v-if="result?.replacement_confirmed && !draftChanged" type="success">
            {{ t('vatBalance.replacementConfirmed') }}
          </NTag>
        </NCard>

        <NCollapse>
          <NCollapseItem name="issues">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.issues', { count: displayed.issues.length }) }}</NButton>
            </template>
            <p v-if="!displayed.issues.length">{{ t('vatBalance.noIssues') }}</p>
            <ul v-else>
              <li v-for="(issue, index) in displayed.issues" :key="index">
                {{ t('vatBalance.issue.' + issue.code) }}
                <span v-if="issue.period"> · {{ t('vatBalance.period', { year: issue.period.tax_year, quarter: issue.period.quarter }) }}</span>
                <span v-if="issue.cell"> · {{ t('incomeTax.balance.rows.' + issue.cell) }}</span>
                <RouteButton v-if="issue.entry_id" :to="bankEntryLink(issue.entry_id)" size="tiny" wrap>
                  {{ t('vatBalance.bankEntry') }}
                </RouteButton>
                <span v-if="issue.adjustment_reference"> · {{ issue.adjustment_reference }}</span>
                · {{ issue.views.map(view => t('vatBalance.' + view)).join(' / ') }}
              </li>
            </ul>
          </NCollapseItem>
          <NCollapseItem name="settlements">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.settlements', { count: displayed.settlements.length }) }}</NButton>
            </template>
            <p v-if="!displayed.settlements.length">{{ t('vatBalance.noSettlements') }}</p>
            <NSpace vertical>
              <NCard v-for="entry in displayed.settlements" :key="entry.entry_id" size="small">
                <NSpace wrap>
                  <strong>{{ t('vatBalance.classification.' + entry.classification) }}</strong>
                  <span>{{ entry.booking_on || t('vatBalance.unknownDate') }}</span>
                  <span v-if="entry.period">{{ t('vatBalance.period', { year: entry.period.tax_year, quarter: entry.period.quarter }) }}</span>
                  <IncomeTaxAmount :amount="entry.amount" />
                </NSpace>
                <p v-if="entry.reference">{{ entry.reference }}</p>
                <RouteButton :to="bankEntryLink(entry.entry_id, entry.source_id)" size="small" wrap>{{ t('vatBalance.bankEntry') }}</RouteButton>
              </NCard>
            </NSpace>
          </NCollapseItem>
        </NCollapse>

        <div>
          <NForm :disabled="pending || disabled" @submit.prevent>
            <p>{{ t('vatBalance.signedHelp') }}</p>
            <div class="vat-balance-grid">
              <div v-for="(quarter, index) in displayed.quarters" :key="quarter.quarter">
                <VatBalanceQuarterEditor v-model="quarters[index]!" :quarter="quarter"
                  :currency="displayed.currency" :prefix="prefix" />
                <dl v-if="quarter.decision && result" class="vat-figures">
                  <dt>{{ t('vatBalance.calculationDifference') }}</dt>
                  <dd><IncomeTaxAmount :amount="quarter.calculation_difference" /></dd>
                  <dt>{{ t('vatBalance.filingDifference') }}</dt>
                  <dd><IncomeTaxAmount :amount="quarter.filing_difference" /></dd>
                </dl>
                <RouteButton v-if="inWorksheet" size="small"
                  :to="{ name: 'report-vat-return', query: { year: String(year), quarter: String(quarter.quarter) } }" wrap>
                  {{ t('vatBalance.openQuarter', { quarter: quarter.quarter }) }}
                </RouteButton>
              </div>
            </div>
            <VatBalanceAdditionalInputs v-model:opening="opening" v-model:adjustments="adjustments" v-model:sections="sections"
              v-model:manual="manual" :basis="basis" :prefix="prefix" />
            <NSpace wrap class="vat-actions">
              <NButton type="primary" attr-type="button" :loading="pending" :disabled="pending || error === 'stale' || disabled" @click="preview">
                {{ t('vatBalance.preview') }}
              </NButton>
              <NButton v-if="result?.can_save" type="success" attr-type="button" :disabled="!canSave" @click="save">
                {{ t(result.active_close_version ? 'vatBalance.saveEvidence' : 'vatBalance.save') }}
              </NButton>
              <NButton attr-type="button" :disabled="pending" @click="load">{{ t('vatBalance.reload') }}</NButton>
            </NSpace>
          </NForm>
        </div>
      </template>
    </div>
  </section>
  </NConfigProvider>
</template>

<style scoped>
.vat-balance { margin-block: 12px; }
.vat-balance-content { display: grid; gap: 12px; margin-block: 12px; overflow-wrap: anywhere; min-width: 0; }
.vat-balance-content > * { min-width: 0; }
.vat-balance-content :deep(.n-tag) {
  max-width: 100%;
  height: auto;
  min-height: var(--n-height);
  white-space: normal;
}
.vat-balance-content :deep(.n-tag__content) { white-space: normal; overflow-wrap: anywhere; }
.vat-balance-content h3, .vat-balance-content h4, .vat-balance-content p { margin-block: 4px; }
.vat-balance-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 240px), 1fr)); gap: 12px; }
.vat-balance-grid > * { min-width: 0; }
.vat-figures { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 12px; }
.vat-figures dd { margin: 0; text-align: right; }
.vat-actions, .vat-balance-content :deep(.n-collapse) { margin-top: 12px; }
.vat-balance-content :deep(.n-collapse-item__header-main) { overflow-wrap: anywhere; }
.vat-collapse-trigger { white-space: normal; text-align: left; height: auto; }
.vat-collapse-trigger :deep(.n-button__content) { white-space: normal; }
</style>
