<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NSelect } from 'naive-ui'
import type { AnnualIncomeTaxWorksheet, IncomeTaxAllocationCommand, IncomeTaxRow, IncomeTaxSupplementDecision, IncomeTaxWorksheet } from '../../api/incomeTax'
import { useIncomeTaxWorksheetEdit, worksheetDecimalPattern } from '../../composables/useIncomeTaxWorksheetEdit'
import BookYearClosedAlert from './BookYearClosedAlert.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{
  worksheet: IncomeTaxWorksheet
  row: IncomeTaxRow
}>()
const emit = defineEmits<{
  refreshed: [worksheet: AnnualIncomeTaxWorksheet]
  saved: [worksheet: IncomeTaxWorksheet]
  cancel: []
}>()
const { t, te } = useI18n()
const heading = ref<HTMLElement | null>(null)
const previewHeading = ref<HTMLElement | null>(null)
const rowId = props.row.id
const originalBasis = props.worksheet.basis_version
const kind = ref<'amount' | 'not_applicable' | 'remove'>(props.row.supplement?.kind ?? 'amount')
const amount = ref(props.row.supplement?.kind === 'amount' ? props.row.supplement.amount : '')
const reference = ref(props.row.supplement?.source_reference ?? '')
const reason = ref('')
const {
  busy, stale, refreshed, error, closedYearConflict, issues, projection, reviewedCommand,
  compatibleEdition, draftChanged, preview, save, reload,
} = useIncomeTaxWorksheetEdit(() => props.worksheet, {
  refreshed: latest => emit('refreshed', latest),
  saved: latest => emit('saved', latest),
  focusPreview: () => previewHeading.value?.focus(),
})
const row = computed(() => props.worksheet.rows.find(item => item.id === rowId))
const proposedRow = computed(() => projection.value?.rows.find(item => item.id === rowId))
const invalidAmount = computed(() => kind.value === 'amount' && amount.value !== ''
  && !worksheetDecimalPattern.test(amount.value))
const command = computed<IncomeTaxAllocationCommand | null>(() => {
  const { allocation_version, basis_version } = props.worksheet
  if (stale.value || !compatibleEdition.value || !row.value?.can_edit_supplement
    || allocation_version === null || basis_version === null || !reason.value.trim()) return null
  if (kind.value === 'not_applicable' && row.value.applicability === 'always') return null
  if (kind.value === 'remove' && !row.value.supplement) return null
  if (kind.value !== 'remove' && !reference.value.trim()) return null
  if (kind.value === 'amount' && !worksheetDecimalPattern.test(amount.value)) return null
  const source_reference = reference.value.trim()
  let decision: IncomeTaxSupplementDecision = null
  if (kind.value === 'amount') decision = { kind: kind.value, amount: amount.value, source_reference }
  if (kind.value === 'not_applicable') decision = { kind: kind.value, source_reference }
  return {
    expected_version: allocation_version, expected_basis: basis_version, reason: reason.value.trim(),
    supplement_edits: [{ row_id: rowId, decision }],
  }
})

onMounted(() => heading.value?.focus())
watch([kind, amount, reference, reason], draftChanged, { flush: 'sync' })
</script>

<template>
  <NCard tag="section" size="small" class="supplement-editor" aria-labelledby="supplement-editor-heading">
    <h2 id="supplement-editor-heading" ref="heading" tabindex="-1">{{ t('incomeTax.supplement.edit') }}</h2>
    <p><strong>{{ row?.label ?? props.row.label }}</strong> · {{ worksheet.year }} · {{ worksheet.currency }}</p>
    <dl v-if="row" class="supplement-values">
      <dt>{{ t('incomeTax.systemAmount') }}</dt>
      <dd><IncomeTaxAmount :amount="row.system_amount" /></dd>
      <dt>{{ t('incomeTax.allocationDelta') }}</dt>
      <dd><IncomeTaxAmount :amount="row.allocation_delta" /></dd>
      <dt>{{ t('incomeTax.supplementalDelta') }}</dt>
      <dd><IncomeTaxAmount :amount="row.supplemental_delta" /></dd>
      <dt>{{ t('incomeTax.resultAmount') }}</dt>
      <dd><IncomeTaxAmount :amount="row.amount" /></dd>
      <dt>{{ t('incomeTax.inputStatus') }}</dt>
      <dd>{{ t(`incomeTax.status.${row.input_status}`) }}</dd>
      <template v-if="row.supplement">
        <dt>{{ t('incomeTax.supplement.savedDecision') }}</dt>
        <dd>
          <IncomeTaxAmount v-if="row.supplement.kind === 'amount'" :amount="row.supplement.amount" />
          <template v-else>{{ t('incomeTax.status.not_applicable') }}</template>
          · {{ row.supplement.source_reference }}
        </dd>
      </template>
    </dl>
    <details v-if="originalBasis" class="basis-reference">
      <summary>{{ t('incomeTax.supplement.originalBasis') }}</summary>
      <code>{{ originalBasis }}</code>
    </details>
    <NAlert v-if="row?.supplement_needs_review" type="warning" role="status">
      {{ t('incomeTax.supplement.needsReview') }}
    </NAlert>

    <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
    <NAlert v-else-if="error" :title="t(`incomeTax.error.${error}`)" type="error" role="alert">
      <ul v-if="issues.length" class="supplement-issues">
        <li v-for="(issue, index) in issues" :key="index">
          {{ t(te(`incomeTax.issue.${issue.code}`) ? `incomeTax.issue.${issue.code}` : 'incomeTax.error.invalid_allocation') }}
        </li>
      </ul>
      <NButton v-if="stale" size="small" :loading="busy === 'reload'" :disabled="!!busy" @click="reload">
        {{ t('incomeTax.reloadAndReview') }}
      </NButton>
    </NAlert>
    <NAlert v-if="refreshed" type="info" role="status">
      {{ t(compatibleEdition && row?.can_edit_supplement ? 'incomeTax.supplement.reloaded' : 'incomeTax.supplement.incompatible') }}
    </NAlert>

    <NForm class="supplement-form" :disabled="!!busy" @submit.prevent="preview(command)">
      <fieldset :disabled="!!busy">
        <legend>{{ t('incomeTax.supplement.proposed') }}</legend>
        <p>{{ t('incomeTax.supplement.evidenceHint') }}</p>
        <NFormItem :label="t('incomeTax.supplement.decision')" :show-feedback="false">
          <NSelect v-model:value="kind" :aria-label="t('incomeTax.supplement.decision')" role="group" :options="[
            { value: 'amount', label: t('incomeTax.supplement.enterAmount') },
            ...((row ?? props.row).applicability !== 'always' ? [{ value: 'not_applicable', label: t('incomeTax.status.not_applicable') }] : []),
            ...(row?.supplement || kind === 'remove' ? [{ value: 'remove', label: t('incomeTax.supplement.remove') }] : []),
          ]" />
        </NFormItem>
        <NFormItem v-if="kind === 'amount'" :label="t('incomeTax.supplement.amount', { currency: worksheet.currency })"
          :label-props="{ for: 'income-tax-supplement-amount' }" required>
          <NInput v-model:value="amount" class="supplement-amount" :maxlength="19" :status="invalidAmount ? 'error' : undefined"
            :input-props="{ id: 'income-tax-supplement-amount', inputmode: 'decimal', autocomplete: 'off',
              'aria-describedby': 'income-tax-supplement-amount-hint', 'aria-invalid': invalidAmount }" />
          <template #feedback>
            <span id="income-tax-supplement-amount-hint">
              {{ t(`incomeTax.supplement.sign.${(row ?? props.row).sign}`) }}
              {{ t('incomeTax.amountHint') }} {{ t('incomeTax.supplement.zeroHint') }}
            </span>
            <span v-if="invalidAmount" role="status"> {{ t('incomeTax.invalidDecimal') }}</span>
          </template>
        </NFormItem>
        <NFormItem v-if="kind !== 'remove'" :label="t('incomeTax.supplement.reference')"
          :label-props="{ for: 'income-tax-supplement-reference' }" :show-feedback="false" required>
          <NInput v-model:value="reference" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'income-tax-supplement-reference' }" />
        </NFormItem>
        <NFormItem :label="t('incomeTax.reason')" :label-props="{ for: 'income-tax-supplement-reason' }" :show-feedback="false" required>
          <NInput v-model:value="reason" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'income-tax-supplement-reason' }" />
        </NFormItem>
      </fieldset>
      <div class="supplement-actions">
        <NButton attr-type="submit" type="primary" :loading="busy === 'preview'" :disabled="!!busy || !command">
          {{ t('incomeTax.supplement.preview') }}
        </NButton>
        <NButton :disabled="!!busy" @click="emit('cancel')">{{ t('incomeTax.cancelEdit') }}</NButton>
      </div>
    </NForm>

    <div v-if="proposedRow && projection?.profit_loss" class="supplement-preview" role="region" aria-labelledby="supplement-preview-heading">
      <h3 id="supplement-preview-heading" ref="previewHeading" tabindex="-1">{{ t('incomeTax.supplement.previewTitle') }}</h3>
      <dl class="supplement-values">
        <dt>{{ t('incomeTax.systemAmount') }}</dt>
        <dd><IncomeTaxAmount :amount="proposedRow.system_amount" /></dd>
        <dt>{{ t('incomeTax.allocationDelta') }}</dt>
        <dd><IncomeTaxAmount :amount="proposedRow.allocation_delta" /></dd>
        <dt>{{ t('incomeTax.supplementalDelta') }}</dt>
        <dd><IncomeTaxAmount :amount="proposedRow.supplemental_delta" /></dd>
        <dt>{{ t('incomeTax.resultAmount') }}</dt>
        <dd><IncomeTaxAmount :amount="proposedRow.amount" copyable /></dd>
        <dt>{{ t('incomeTax.inputStatus') }}</dt>
        <dd>{{ t(`incomeTax.status.${proposedRow.input_status}`) }}</dd>
        <template v-if="proposedRow.supplement">
          <dt>{{ t('incomeTax.supplement.reference') }}</dt>
          <dd>{{ proposedRow.supplement.source_reference }}</dd>
        </template>
        <dt>{{ t('incomeTax.figures.profit') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.profit_loss.profit" /></dd>
        <dt>{{ t('incomeTax.figures.periodResult') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.profit_loss.period_result" /></dd>
      </dl>
      <NButton type="primary" :loading="busy === 'save'" :disabled="!!busy || !reviewedCommand" @click="save">
        {{ t('incomeTax.supplement.save') }}
      </NButton>
    </div>
  </NCard>
</template>

<style scoped>
.supplement-editor h2, .supplement-editor h3 { margin: 0 0 0.5rem; }
.basis-reference, .supplement-form, .supplement-preview { margin-block: 1rem; }
.basis-reference code { overflow-wrap: anywhere; }
.supplement-form fieldset { border: 0; padding: 0; margin: 0 0 1rem; min-width: 0; }
.supplement-form legend { font-weight: 600; padding: 0; }
.supplement-values {
  display: grid;
  grid-template-columns: minmax(7rem, max-content) minmax(0, 1fr);
  gap: 0.25rem 1rem;
}
.supplement-values dd { margin: 0; overflow-wrap: anywhere; }
.supplement-issues { margin: 0; padding-inline-start: 1.2em; }
.supplement-actions { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.supplement-form .n-form-item { margin-block-start: 10px; max-width: 42rem; }
.supplement-form .n-select { max-width: 24rem; }
.supplement-amount { width: min(100%, 12rem); }
</style>
