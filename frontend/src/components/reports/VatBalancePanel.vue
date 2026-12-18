<script setup lang="ts">
import { computed, nextTick, provide, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { dateEnUS, dateZhCN, enUS, zhCN, NConfigProvider, NAlert, NButton, NCard, NCheckbox, NCollapse, NCollapseItem, NForm, NSpace, NSpin, NTag } from 'naive-ui'
import { ApiError } from '../../api/http'
import { fetchVatBalance, previewVatBalance, type VatBalance, type VatManualDraft } from '../../api/vatBalance'
import { formatDate } from '../../utils/date'
import RouteButton from '../RouteButton.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import VatBalanceAdditionalInputs from './VatBalanceAdditionalInputs.vue'
import VatBalanceQuarterEditor from './VatBalanceQuarterEditor.vue'
import { annualWorksheetLink, bankEntryLink, bookVersionLink } from './bookYearNavigation'
import {
  blankQuarters, previewInputs, rejectedVatFields, vatFieldErrors,
  type AdjustmentForm, type OpeningForm, type VatFieldError,
} from './vatBalanceDraft'

const props = defineProps<{ year: number; inWorksheet?: boolean; bookVersion?: string; disabled?: boolean }>()
const emit = defineEmits<{ editBook: [row: 'vat_payable' | 'vat_receivable'] }>()
const { t, locale } = useI18n()
const chinese = computed(() => locale.value.toLowerCase().startsWith('zh'))
const prefix = useId()
const expanded = ref(false)
const heading = ref<HTMLElement>()
const content = ref<HTMLElement>()
const trigger = ref<InstanceType<typeof NButton>>()
const basis = ref<VatBalance | null>(null)
const result = ref<VatBalance | null>(null)
const pending = ref(false)
const error = ref<'failed' | 'stale' | 'invalid' | null>(null)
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
const canConfirm = computed(() => !!result.value?.replacement_required && !draftChanged.value && !pending.value && !error.value)
let request = 0
let draftRevision = 0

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
  error.value = null
  fieldErrors.value = {}
  result.value = null
  confirmed.value = false
  try {
    const data = await fetchVatBalance(props.year)
    if (token === request) basis.value = data
  } catch {
    if (token === request) error.value = 'failed'
  } finally {
    if (token === request) pending.value = false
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
  error.value = null
  pending.value = false
  fieldErrors.value = {}
  confirmed.value = false
  if (year !== previousYear) {
    quarters.value = blankQuarters()
    opening.value = []
    adjustments.value = []
    manual.value = null
    sections.value = []
  }
  if (expanded.value) void load()
})

function setConfirmation(value: boolean) {
  confirmed.value = value
  if (!value && result.value?.replacement_confirmed) result.value.replacement_confirmed = false
}

watch(draftKey, () => {
  ++draftRevision
  setConfirmation(false)
  if (error.value === 'invalid') error.value = null
  fieldErrors.value = {}
}, { flush: 'sync' })

async function preview() {
  if (!basis.value || pending.value) return
  const { inputs, errors, fields } = previewInputs(quarters.value, opening.value, adjustments.value, manual.value)
  if (Object.keys(errors).length) {
    confirmed.value = false
    await showInvalid(errors)
    return
  }
  const token = ++request
  const sent = draftKey.value
  const sentRevision = draftRevision
  const confirmReplacement = canConfirm.value && confirmed.value
  const comparedBasis = result.value?.cutoff.basis
  pending.value = true
  error.value = null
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
    }
  } catch (reason) {
    if (token === request) {
      result.value = null
      confirmed.value = false
      if (reason instanceof ApiError && reason.status === 422) {
        pending.value = false
        await showInvalid(rejectedVatFields(reason.detail, fields))
      } else {
        error.value = reason instanceof ApiError && reason.status === 409 ? 'stale' : 'failed'
      }
    }
  } finally {
    if (token === request) pending.value = false
  }
}
</script>

<template>
  <NConfigProvider :locale="chinese ? zhCN : enUS" :date-locale="chinese ? dateZhCN : dateEnUS">
  <section class="vat-balance" :aria-labelledby="expanded ? prefix + '-heading' : undefined">
    <NButton ref="trigger" :aria-expanded="expanded" :aria-controls="prefix + '-content'" @click="toggle">
      {{ t(expanded ? 'vatBalance.hide' : 'vatBalance.open') }}
    </NButton>
    <div v-if="expanded" :id="prefix + '-content'" ref="content" class="vat-balance-content">
      <h3 :id="prefix + '-heading'" ref="heading" tabindex="-1">{{ t('vatBalance.open') }}</h3>
      <p>{{ t('vatBalance.purpose') }}</p>
      <NAlert v-if="error" type="error" role="alert" tabindex="-1" data-vat-error>
        {{ t('vatBalance.error.' + error) }}
        <NButton v-if="error !== 'invalid'" size="small" :loading="pending" @click="load">
          {{ t('vatBalance.reload') }}
        </NButton>
      </NAlert>
      <NAlert v-if="draftChanged" type="warning" role="status">{{ t('vatBalance.draftChanged') }}</NAlert>
      <NSpace v-if="pending" align="center" role="status">
        <NSpin size="small" />
        {{ t('vatBalance.loading') }}
      </NSpace>
      <template v-if="basis && displayed">
        <NSpace v-if="displayed.active_close_version" align="center">
          <NTag type="info">{{ t('vatBalance.frozen') }}</NTag>
          <RouteButton :to="bookVersionLink(year, displayed.active_close_version)" wrap>
            {{ t('bookYear.version', { version: displayed.active_close_version }) }}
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
              <p v-for="source in cell.opening.evidence" :key="source.source_id">
                {{ source.reference || t(source.explanation_key) }}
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
                <span v-if="issue.entry_id"> · {{ issue.entry_id }}</span>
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
          <NForm :disabled="pending" @submit.prevent>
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
              <NButton type="primary" attr-type="button" :loading="pending" :disabled="pending || error === 'stale'" @click="preview">
                {{ t('vatBalance.preview') }}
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
