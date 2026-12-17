<script setup lang="ts">
import { computed, nextTick, onMounted, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NSelect } from 'naive-ui'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import { ApiError } from '../../api/http'
import {
  bookSupplementError, fetchIncomeTaxWorksheet, previewBookSupplement, saveBookSupplement,
  type AnnualIncomeTaxWorksheet, type BookBalanceRow, type BookBalanceSheet, type BookPosition,
  type BookSupplementCommand, type BookSupplementDecision, type BookSupplementErrorDetail,
} from '../../api/incomeTax'
import { worksheetDecimalPattern } from '../../composables/useIncomeTaxWorksheetEdit'
import RouteButton from '../RouteButton.vue'
import BookYearClosedAlert from './BookYearClosedAlert.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import IncomeTaxBookAmount from './IncomeTaxBookAmount.vue'
import { bankAccountLink, useBookBankAccountDisplay } from './useBookBankAccountDisplay'

const props = defineProps<{
  sheet: BookBalanceSheet
  row: BookBalanceRow
  position: BookPosition
  label: string
  otherCurrentDebtLabel?: string
}>()
const emit = defineEmits<{
  refreshed: [worksheet: AnnualIncomeTaxWorksheet]
  saved: [sheet: BookBalanceSheet]
  cancel: []
}>()
const { t } = useI18n()
const formatBankAccount = useBookBankAccountDisplay()
const bankAllocationId = useId()
const heading = ref<HTMLElement | null>(null)
const previewHeading = ref<HTMLElement | null>(null)
const originalBookId = props.sheet.book_year.id
const originalYear = props.sheet.book_year.year
const originalAmount = props.row[props.position]
const initialDecision = originalAmount?.supplement
const kind = ref<'' | 'amount' | 'not_applicable' | 'remove'>(initialDecision?.kind ?? 'amount')
const mode = ref<'documented_balance' | 'additional'>(initialDecision?.kind === 'amount'
  ? initialDecision.mode
  : originalAmount?.native_amount == null ? 'documented_balance' : 'additional')
const amount = ref(initialDecision?.kind === 'amount' && !initialDecision.bank_allocations?.length
  ? initialDecision.amount : '')
const originalBankAccounts = originalAmount?.bank_accounts ?? []
const bankAmounts = ref<Record<string, string>>(Object.fromEntries(
  (initialDecision?.kind === 'amount' ? initialDecision.bank_allocations ?? [] : [])
    .filter(allocation => originalBankAccounts.some(account => account.source_id === allocation.source_id && account.status === 'missing'))
    .map(allocation => [allocation.source_id, allocation.amount]),
))
const sourceReference = ref(initialDecision?.source_reference ?? '')
const basis = ref(initialDecision?.basis ?? '')
const reason = ref('')
const busy = ref<'preview' | 'save' | 'reload' | null>(null)
const stale = ref(false)
const refreshed = ref(false)
const error = ref<BookSupplementErrorDetail['code'] | 'previewFailed' | 'saveFailed' | 'reloadFailed' | 'invalidForm' | null>(null)
const errorDetail = ref<BookSupplementErrorDetail | null>(null)
const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
const reviewed = ref<{ command: BookSupplementCommand; sheet: BookBalanceSheet } | null>(null)
const selectedAmount = computed(() => props.sheet.rows.find(row => row.id === props.row.id)?.[props.position])
const proposedAmount = computed(() => reviewed.value?.sheet.rows.find(row => row.id === props.row.id)?.[props.position])
const debtPreview = computed(() => {
  if (props.row.id !== 'bank' || !reviewed.value) return null
  const before = props.sheet.rows.find(row => row.id === 'other_current_debt')?.[props.position]
  const after = reviewed.value.sheet.rows.find(row => row.id === 'other_current_debt')?.[props.position]
  if (!before || !after) return null

  const totalChanged = before.amount !== after.amount || before.status !== after.status
  const nativeChanged = before.native_amount !== after.native_amount
  const supplementChanged = before.supplemental_amount !== after.supplemental_amount
  if (!totalChanged && !nativeChanged && !supplementChanged) return null

  const showBreakdown = !totalChanged || before.amount === null || after.amount === null
  return {
    amounts: [before, after],
    showNative: showBreakdown && nativeChanged,
    showSupplement: showBreakdown && supplementChanged,
  }
})
const canEdit = computed(() => props.sheet.book_year.id === originalBookId && selectedAmount.value?.can_edit)
const canRemove = computed(() => selectedAmount.value?.supplement_origin === 'local')
const bankAccounts = computed(() => selectedAmount.value?.bank_accounts ?? [])
const canMarkNotApplicable = computed(() => selectedAmount.value?.can_mark_not_applicable ?? false)
const decisionOptions = computed(() => [
  ...(kind.value === '' ? [{ value: '', label: t('incomeTax.balance.editor.removalUnavailable'), disabled: true }] : []),
  { value: 'amount', label: t('incomeTax.supplement.enterAmount') },
  ...(canMarkNotApplicable.value ? [{ value: 'not_applicable', label: t('incomeTax.balance.status.not_applicable') }] : []),
  ...(canRemove.value ? [{ value: 'remove', label: t('incomeTax.supplement.remove') }] : []),
])
const amountModes = computed(() => (['documented_balance', 'additional'] as const).map(value => ({
  value, label: t(`incomeTax.balance.editor.mode.${value}`),
})))
const bankAllocationCurrencySupported = computed(() => props.sheet.currency === 'EUR')
const missingBankAccounts = computed(() => bankAllocationCurrencySupported.value
  ? bankAccounts.value.filter(account => account.status === 'missing') : [])
const bankAllocations = computed(() => missingBankAccounts.value.flatMap(({ source_id }) => {
  const entered = bankAmounts.value[source_id]
  return entered ? [{ source_id, amount: entered }] : []
}))
const unavailableBankAmounts = computed(() => Object.keys(bankAmounts.value).filter(sourceId =>
  bankAmounts.value[sourceId] && !missingBankAccounts.value.some(account => account.source_id === sourceId),
))
const usesBankAllocations = computed(() => props.row.id === 'bank'
  && (bankAccounts.value.length > 0 || unavailableBankAmounts.value.length > 0))
const invalidAmount = (value: string | undefined) => !!value && !worksheetDecimalPattern.test(value)
const command = computed<BookSupplementCommand | null>(() => {
  if (stale.value || !canEdit.value || !kind.value || !reason.value.trim()) return null
  if (kind.value === 'remove' && !canRemove.value) return null
  if (kind.value === 'not_applicable' && !canMarkNotApplicable.value) return null
  if (kind.value !== 'remove' && (!sourceReference.value.trim() || !basis.value.trim())) return null
  const evidence = { basis: basis.value.trim(), source_reference: sourceReference.value.trim() }
  let decision: BookSupplementDecision = null
  if (kind.value === 'amount') {
    if (usesBankAllocations.value) {
      if (unavailableBankAmounts.value.length || !bankAllocations.value.length
        || bankAllocations.value.some(allocation => invalidAmount(allocation.amount))) return null
      decision = {
        ...evidence, kind: 'bank_amount', bank_allocations: bankAllocations.value,
        mode: initialDecision?.kind === 'amount' ? initialDecision.mode : 'additional',
      }
    } else {
      if (!worksheetDecimalPattern.test(amount.value)) return null
      decision = { ...evidence, kind: 'amount', amount: amount.value, mode: mode.value }
    }
  }
  if (kind.value === 'not_applicable') decision = { ...evidence, kind: kind.value }
  return {
    expected_version: props.sheet.supplement_version,
    expected_basis: props.sheet.basis_version,
    reason: reason.value.trim(),
    edits: [{ row_id: props.row.id, position: props.position, decision }],
  }
})

function bankAccountLabel(sourceId: string) {
  const account = bankAccounts.value.find(account => account.source_id === sourceId)
    ?? originalBankAccounts.find(account => account.source_id === sourceId)
  return formatBankAccount(sourceId, account)
}

function clearError() {
  error.value = null
  errorDetail.value = null
}

watch([kind, mode, amount, bankAmounts, sourceReference, basis, reason], () => {
  reviewed.value = null
  if (!stale.value) clearError()
}, { deep: true, flush: 'sync' })

watch(canRemove, available => {
  if (!available && kind.value === 'remove') kind.value = ''
})

watch(canMarkNotApplicable, available => {
  if (!available && kind.value === 'not_applicable') kind.value = 'amount'
}, { immediate: true })

function rejected(cause: unknown, action: 'previewFailed' | 'saveFailed') {
  closedYearConflict.value = readClosedBookYearConflict(cause)
  if (closedYearConflict.value) {
    refreshed.value = false
    reviewed.value = null
    return
  }
  errorDetail.value = bookSupplementError(cause)
  if (cause instanceof ApiError && cause.status === 409) {
    stale.value = true
    refreshed.value = false
    reviewed.value = null
    error.value = errorDetail.value?.code ?? 'version_conflict'
    return
  }
  if (cause instanceof ApiError && (cause.status === 400 || cause.status === 422)) {
    reviewed.value = null
    error.value = errorDetail.value?.code ?? 'invalidForm'
    return
  }
  error.value = action
}

async function preview() {
  const submitted = command.value
  if (!submitted || busy.value || stale.value) return
  busy.value = 'preview'
  closedYearConflict.value = null
  clearError()
  reviewed.value = null
  try {
    const projectedSheet = await previewBookSupplement(originalYear, submitted)
    reviewed.value = { command: submitted, sheet: projectedSheet }
    await nextTick()
    previewHeading.value?.focus()
  } catch (cause) {
    rejected(cause, 'previewFailed')
  } finally {
    busy.value = null
  }
}

async function save() {
  const submitted = reviewed.value?.command
  if (!submitted || busy.value || stale.value || !canEdit.value) return
  busy.value = 'save'
  closedYearConflict.value = null
  clearError()
  try {
    emit('saved', await saveBookSupplement(originalYear, submitted))
  } catch (cause) {
    rejected(cause, 'saveFailed')
  } finally {
    busy.value = null
  }
}

async function reload() {
  if (busy.value) return
  busy.value = 'reload'
  try {
    const latest = await fetchIncomeTaxWorksheet(originalYear)
    emit('refreshed', latest)
    stale.value = false
    refreshed.value = true
    clearError()
  } catch {
    error.value = 'reloadFailed'
  } finally {
    busy.value = null
  }
}

onMounted(() => heading.value?.focus())
</script>

<template>
  <NCard tag="section" size="small" class="book-supplement" aria-labelledby="book-supplement-heading">
    <h2 id="book-supplement-heading" ref="heading" tabindex="-1">{{ t('incomeTax.balance.editor.edit') }}</h2>
    <p class="book-supplement-context">
      <strong>{{ t(`incomeTax.balance.position.${position}`) }} · {{ sheet.book_year.year }}</strong>
      <span>{{ label }} · {{ sheet.currency }}</span>
    </p>

    <h3>{{ t('incomeTax.balance.editor.currentAmount') }}</h3>
    <IncomeTaxBookAmount v-if="selectedAmount" :value="selectedAmount" :year="originalYear" detailed />
    <p v-else>{{ t('incomeTax.balance.editor.unavailable') }}</p>

    <details v-if="refreshed && originalAmount?.supplement">
      <summary>{{ t('incomeTax.balance.editor.previousEvidence') }}</summary>
      <IncomeTaxBookAmount :value="originalAmount" :year="originalYear" detailed />
    </details>

    <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
    <NAlert v-else-if="error" type="error" role="alert" :title="t(`incomeTax.balance.editor.error.${error}`)">
      <p v-if="stale && errorDetail?.current_version != null">
        {{ t('incomeTax.balance.editor.currentVersion', { version: errorDetail.current_version }) }}
      </p>
      <details v-if="stale && errorDetail?.current_basis">
        <summary>{{ t('incomeTax.balance.editor.currentBasis') }}</summary>
        <code>{{ errorDetail.current_basis }}</code>
      </details>
      <ul v-if="errorDetail?.issues.length">
        <li v-for="issue in errorDetail.issues" :key="`${issue.code}-${issue.row_id}-${issue.position}`">
          {{ t(`incomeTax.balance.editor.issue.${issue.code}`) }}
        </li>
      </ul>
      <NButton v-if="stale" size="small" :disabled="!!busy" :loading="busy === 'reload'" @click="reload">
        {{ t('incomeTax.reloadAndReview') }}
      </NButton>
    </NAlert>
    <NAlert v-if="refreshed" type="info" role="status">
      {{ t(`incomeTax.balance.editor.${canEdit ? 'reloaded' : 'unavailable'}`) }}
    </NAlert>

    <NForm class="book-supplement-form" :disabled="!!busy" @submit.prevent="preview">
      <fieldset :disabled="!!busy">
        <legend>{{ t('incomeTax.supplement.proposed') }}</legend>
        <NFormItem :label="t('incomeTax.supplement.decision')" :show-feedback="false">
          <NSelect v-model:value="kind" :options="decisionOptions" :aria-label="t('incomeTax.supplement.decision')" role="group" />
        </NFormItem>
        <p v-if="selectedAmount?.supplement_origin === 'inherited'">{{ t('incomeTax.balance.editor.inheritedHint') }}</p>
        <p v-if="kind === 'remove' && position === 'opening'">{{ t('incomeTax.balance.editor.removeOpeningHint') }}</p>
        <template v-if="kind === 'amount'">
          <template v-if="usesBankAllocations">
            <p v-if="!bankAllocationCurrencySupported">{{ t('incomeTax.balance.editor.bankCurrency') }}</p>
            <p v-else-if="!missingBankAccounts.length">{{ t('incomeTax.balance.editor.noBankGaps') }}</p>
            <p v-else>{{ t('incomeTax.balance.editor.bankModeHint') }}</p>
            <p v-if="amount">
              {{ t('incomeTax.balance.editor.previousWholeAmount') }} <code>{{ amount }}</code>
            </p>
            <div v-for="account in missingBankAccounts" :key="account.source_id" class="book-bank-allocation">
              <NFormItem
                :label="t('incomeTax.balance.editor.bankAmount', { account: formatBankAccount(account.source_id, account), currency: sheet.currency })"
                :label-props="{ for: `${bankAllocationId}-${account.source_id}` }" :show-feedback="false"
              >
                <NInput v-model:value="bankAmounts[account.source_id]" class="book-amount-input" :maxlength="19" :data-bank-allocation="account.source_id"
                  :status="invalidAmount(bankAmounts[account.source_id]) ? 'error' : undefined"
                  :input-props="{ id: `${bankAllocationId}-${account.source_id}`,
                    inputmode: 'decimal', autocomplete: 'off', 'aria-describedby': 'book-bank-allocation-hint',
                    'aria-invalid': invalidAmount(bankAmounts[account.source_id]) }"
                />
              </NFormItem>
              <RouteButton size="small" wrap
                :to="bankAccountLink(account.source_id)"
                :aria-label="t('incomeTax.balance.bankAccounts.openLedgerFor', { account: formatBankAccount(account.source_id, account) })"
              >{{ t('incomeTax.balance.bankAccounts.openLedger') }}</RouteButton>
              <span v-if="invalidAmount(bankAmounts[account.source_id])" role="status">{{ t('incomeTax.invalidDecimal') }}</span>
            </div>
            <p v-if="missingBankAccounts.length" id="book-bank-allocation-hint">{{ t('incomeTax.amountHint') }}</p>
            <p v-if="unavailableBankAmounts.length" id="book-bank-allocation-unavailable" role="status">
              {{ t('incomeTax.balance.editor.removeUnavailableAllocation') }}
            </p>
            <p v-for="sourceId in unavailableBankAmounts" :key="sourceId">
              <RouteButton size="small" wrap :to="bankAccountLink(sourceId)">
                {{ t('incomeTax.balance.editor.bankAmount', { account: bankAccountLabel(sourceId), currency: sheet.currency }) }}
              </RouteButton>
              <code :data-bank-allocation-unavailable="sourceId">{{ bankAmounts[sourceId] }}</code>
              <NButton size="tiny" attr-type="button" @click="delete bankAmounts[sourceId]">
                {{ t('incomeTax.balance.editor.clearBankAmount', { account: bankAccountLabel(sourceId) }) }}
              </NButton>
            </p>
          </template>
          <template v-else>
            <NFormItem :label="t('incomeTax.balance.editor.amountMode')">
              <NSelect v-model:value="mode" :options="amountModes" :aria-label="t('incomeTax.balance.editor.amountMode')"
                role="group" aria-describedby="book-amount-mode-hint" />
              <template #feedback><span id="book-amount-mode-hint">{{ t(`incomeTax.balance.editor.modeHint.${mode}`) }}</span></template>
            </NFormItem>
            <NFormItem :label="t('incomeTax.balance.editor.amount', { currency: sheet.currency })"
              :label-props="{ for: 'book-supplement-amount' }" required>
              <NInput v-model:value="amount" class="book-amount-input" :maxlength="19" :status="invalidAmount(amount) ? 'error' : undefined"
                :input-props="{ id: 'book-supplement-amount', inputmode: 'decimal', autocomplete: 'off', required: true,
                  'aria-describedby': 'book-supplement-amount-hint', 'aria-invalid': invalidAmount(amount) }" />
              <template #feedback>
                <span id="book-supplement-amount-hint">{{ t('incomeTax.amountHint') }} {{ t('incomeTax.supplement.zeroHint') }}</span>
                <span v-if="invalidAmount(amount)" role="status"> {{ t('incomeTax.invalidDecimal') }}</span>
              </template>
            </NFormItem>
          </template>
        </template>
        <template v-if="kind === 'amount' || kind === 'not_applicable'">
          <NFormItem :label="t('incomeTax.supplement.reference')" :label-props="{ for: 'book-supplement-reference' }" :show-feedback="false" required>
            <NInput v-model:value="sourceReference" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'book-supplement-reference', required: true }" />
          </NFormItem>
          <NFormItem :label="t('incomeTax.balance.editor.evidenceBasis')" :label-props="{ for: 'book-supplement-basis' }" :show-feedback="false" required>
            <NInput v-model:value="basis" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'book-supplement-basis', required: true }" />
          </NFormItem>
        </template>
        <NFormItem :label="t('incomeTax.reason')" :label-props="{ for: 'book-supplement-reason' }" :show-feedback="false" required>
          <NInput v-model:value="reason" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'book-supplement-reason', required: true }" />
        </NFormItem>
      </fieldset>
      <div class="book-supplement-actions">
        <NButton attr-type="submit" type="primary" :loading="busy === 'preview'" :disabled="!!busy || !command">
          {{ t('incomeTax.balance.editor.preview') }}
        </NButton>
        <NButton :disabled="!!busy" @click="emit('cancel')">{{ t('incomeTax.cancelEdit') }}</NButton>
      </div>
    </NForm>

    <div v-if="reviewed && proposedAmount" class="book-supplement-preview" role="region" aria-labelledby="book-supplement-preview-heading">
      <h3 id="book-supplement-preview-heading" ref="previewHeading" tabindex="-1">{{ t('incomeTax.balance.editor.previewTitle') }}</h3>
      <IncomeTaxBookAmount :value="proposedAmount" :year="originalYear" detailed />
      <table v-if="debtPreview" class="book-related-preview">
        <caption>{{ otherCurrentDebtLabel ?? t('incomeTax.balance.rows.other_current_debt') }}</caption>
        <thead>
          <tr>
            <td></td>
            <th scope="col">{{ t('incomeTax.balance.editor.previewBefore') }}</th>
            <th scope="col">{{ t('incomeTax.balance.editor.previewAfter') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <th scope="row">{{ t('incomeTax.balance.editor.amount', { currency: sheet.currency }) }}</th>
            <td v-for="(value, index) in debtPreview.amounts" :key="index">
              <IncomeTaxAmount :amount="value.status === 'not_applicable' ? null : value.amount" />
              <small v-if="value.status !== 'calculated'">{{ t(`incomeTax.balance.status.${value.status}`) }}</small>
            </td>
          </tr>
          <tr v-if="debtPreview.showNative">
            <th scope="row">{{ t('incomeTax.balance.nativeAmount') }}</th>
            <td v-for="(value, index) in debtPreview.amounts" :key="index"><IncomeTaxAmount :amount="value.native_amount" /></td>
          </tr>
          <tr v-if="debtPreview.showSupplement">
            <th scope="row">{{ t('incomeTax.supplementalDelta') }}</th>
            <td v-for="(value, index) in debtPreview.amounts" :key="index"><IncomeTaxAmount :amount="value.supplemental_amount" /></td>
          </tr>
        </tbody>
      </table>
      <dl>
        <dt>{{ t('incomeTax.balance.editor.openingDifference') }}</dt>
        <dd><IncomeTaxAmount :amount="reviewed.sheet.opening_totals.difference" /></dd>
        <dt>{{ t('incomeTax.balance.editor.closingDifference') }}</dt>
        <dd><IncomeTaxAmount :amount="reviewed.sheet.closing_totals.difference" /></dd>
        <dt>{{ t('incomeTax.balance.editor.equityDifference') }}</dt>
        <dd><IncomeTaxAmount :amount="reviewed.sheet.equity_check.difference" /></dd>
      </dl>
      <NButton type="primary" :loading="busy === 'save'" :disabled="!!busy || !canEdit" @click="save">
        {{ t('incomeTax.balance.editor.save') }}
      </NButton>
    </div>
  </NCard>
</template>

<style scoped>
.book-supplement h2, .book-supplement h3 { margin: 0 0 0.5rem; }
.book-supplement-context { display: grid; gap: 2px; margin: 12px 0 18px; }
.book-supplement-context strong { font-size: 1.4rem; }
.book-supplement details, .book-supplement-form, .book-supplement-preview { margin-block: 1rem; }
.book-supplement details summary { cursor: pointer; }
.book-supplement details code { overflow-wrap: anywhere; }
.book-supplement-form fieldset { border: 0; padding: 0; margin: 0 0 1rem; min-width: 0; }
.book-supplement-form legend { font-weight: 600; padding: 0; }
.book-supplement-form .n-form-item { margin-block-start: 10px; max-width: 42rem; }
.book-supplement-form .n-select { max-width: 24rem; }
.book-bank-allocation {
  display: grid;
  justify-items: start;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: baseline;
  gap: 0.25rem 0.6rem;
  max-width: 42rem;
}
.book-bank-allocation .n-form-item { grid-column: 1 / -1; justify-self: stretch; }
.book-amount-input { width: min(100%, 12rem); }
.book-supplement-form p { margin-block: 0.4rem; }
.book-supplement-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.book-supplement-preview > dl {
  display: grid;
  grid-template-columns: minmax(7rem, max-content) minmax(0, 1fr);
  gap: 0.25rem 1rem;
}
.book-supplement-preview dd { margin: 0; }
.book-related-preview { border-collapse: collapse; table-layout: fixed; width: 100%; margin-block: 0.75rem; }
.book-related-preview caption { font-weight: 600; text-align: start; }
.book-related-preview th, .book-related-preview td { padding: 0.2rem 0.6rem; text-align: start; }
.book-related-preview tr { border-bottom: 1px solid var(--n-border-color, #ddd); }
.book-related-preview small { display: block; }
</style>
