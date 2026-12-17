<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NCheckbox, NForm, NFormItem, NInput, NSelect } from 'naive-ui'
import type { AnnualIncomeTaxWorksheet, IncomeTaxAllocationCommand, IncomeTaxSource, IncomeTaxWorksheet } from '../../api/incomeTax'
import { useIncomeTaxWorksheetEdit, worksheetDecimalPattern } from '../../composables/useIncomeTaxWorksheetEdit'
import BookYearClosedAlert from './BookYearClosedAlert.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{
  worksheet: IncomeTaxWorksheet
  source: IncomeTaxSource
}>()
const emit = defineEmits<{
  refreshed: [worksheet: AnnualIncomeTaxWorksheet]
  saved: [worksheet: IncomeTaxWorksheet]
  cancel: []
}>()
const { t, te } = useI18n()
const heading = ref<HTMLElement | null>(null)
const previewHeading = ref<HTMLElement | null>(null)
const sourceId = props.source.id
const originalLabels = new Map(props.worksheet.rows.map(row => [row.id, row.label]))
const reason = ref('')
const restoreAutomatic = ref(false)
let nextLineId = 0
const splits = ref(props.source.splits.map(split => ({ ...split, key: nextLineId++ })))
if (splits.value.length === 0) addSplit()

const {
  busy, stale, refreshed, error, closedYearConflict, issues, projection, reviewedCommand,
  compatibleEdition, draftChanged, preview, save, reload,
} = useIncomeTaxWorksheetEdit(() => props.worksheet, {
  refreshed: latest => emit('refreshed', latest),
  saved: latest => emit('saved', latest),
  focusPreview: () => previewHeading.value?.focus(),
})

const source = computed(() => props.worksheet.sources.find(item => item.id === sourceId))
const proposedSource = computed(() => projection.value?.sources.find(item => item.id === sourceId))
const eligibleRows = computed(() => source.value?.eligible_row_ids ?? [])
const labels = computed(() => new Map(props.worksheet.rows.map(row => [row.id, row.label])))
const projectedRows = computed(() => {
  const affected = new Set([
    ...(source.value?.splits.map(split => split.row_id) ?? []),
    ...(proposedSource.value?.splits.map(split => split.row_id) ?? []),
  ])
  return projection.value?.rows.filter(row => affected.has(row.id)) ?? []
})
const invalidAmount = computed(() => !restoreAutomatic.value
  && splits.value.some(split => split.amount !== '' && !worksheetDecimalPattern.test(split.amount)))
const command = computed<IncomeTaxAllocationCommand | null>(() => {
  const { allocation_version, basis_version } = props.worksheet
  if (
    stale.value || !compatibleEdition.value || !source.value
    || allocation_version === null || basis_version === null || !reason.value.trim()
  ) return null
  if (restoreAutomatic.value && !source.value.can_restore_automatic) return null
  if (!restoreAutomatic.value && (
    splits.value.length === 0 || splits.value.some(split =>
      !eligibleRows.value.includes(split.row_id) || !worksheetDecimalPattern.test(split.amount),
    )
  )) return null
  return {
    expected_version: allocation_version,
    expected_basis: basis_version,
    reason: reason.value.trim(),
    edits: [{
      source_id: sourceId,
      splits: restoreAutomatic.value ? null : splits.value.map(({ row_id, amount }) => ({ row_id, amount })),
    }],
  }
})

onMounted(() => heading.value?.focus())

watch([reason, restoreAutomatic, splits], draftChanged, { deep: true, flush: 'sync' })

function rowLabel(id: string) {
  return labels.value.get(id) ?? originalLabels.get(id) ?? id
}

function addSplit() {
  splits.value.push({ key: nextLineId++, row_id: '', amount: '' })
}

</script>

<template>
  <NCard tag="section" size="small" class="allocation-editor" aria-labelledby="allocation-editor-heading">
    <h2 id="allocation-editor-heading" ref="heading" tabindex="-1">{{ t('incomeTax.editAllocation') }}</h2>
    <p>{{ props.source.document_reference || props.source.document_id }}</p>
    <dl class="allocation-values">
      <dt>{{ t('incomeTax.recognizedAmount') }}</dt>
      <dd>
        {{ source ? source.currency : props.source.currency }}
        <IncomeTaxAmount :amount="source?.amount ?? props.source.amount" copyable />
      </dd>
      <dt>{{ t('incomeTax.currentAllocation') }}</dt>
      <dd v-if="source">
        {{ t(`incomeTax.mode.${source.allocation_mode}`) }}
        <p v-if="source.can_restore_automatic && source.allocation_mode !== 'manual'">
          {{ t('incomeTax.inactiveAllocation') }}
        </p>
        <ul v-if="source.splits.length">
          <li v-for="split in source.splits" :key="split.row_id">
            {{ rowLabel(split.row_id) }} · <IncomeTaxAmount :amount="split.amount" />
          </li>
        </ul>
      </dd>
      <dd v-else>{{ t('incomeTax.sourceUnavailable') }}</dd>
    </dl>

    <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
    <NAlert v-else-if="error" :title="t(`incomeTax.error.${error}`)" type="error" role="alert">
      <ul v-if="issues.length" class="allocation-issues">
        <li v-for="(issue, index) in issues" :key="index">
          {{ t(te(`incomeTax.issue.${issue.code}`) ? `incomeTax.issue.${issue.code}` : 'incomeTax.error.invalid_allocation') }}
          <template v-if="issue.row_id"> · {{ rowLabel(issue.row_id) }}</template>
        </li>
      </ul>
      <NButton v-if="stale" size="small" :loading="busy === 'reload'" :disabled="!!busy" @click="reload">
        {{ t('incomeTax.reloadAndReview') }}
      </NButton>
    </NAlert>
    <NAlert v-if="refreshed" type="info" role="status">
      {{ t(compatibleEdition && source ? 'incomeTax.reloaded' : 'incomeTax.incompatibleDraft') }}
    </NAlert>

    <NForm class="allocation-form" :disabled="!!busy" @submit.prevent="preview(command)">
      <fieldset :disabled="!!busy">
        <legend>{{ t('incomeTax.proposedAllocation') }}</legend>
        <NCheckbox v-if="source?.can_restore_automatic || restoreAutomatic" v-model:checked="restoreAutomatic"
          class="restore-automatic" :disabled="!!busy">
          {{ t('incomeTax.restoreAutomatic') }}
        </NCheckbox>
        <template v-if="!restoreAutomatic">
          <p class="amount-hint" id="income-tax-decimal-hint">{{ t('incomeTax.amountHint') }}</p>
          <div v-for="(split, index) in splits" :key="split.key" class="allocation-split">
            <NFormItem class="allocation-row" :label="t('incomeTax.filingRow', { number: index + 1 })" :show-feedback="false" required>
              <NSelect :value="split.row_id || null" @update:value="split.row_id = $event ?? ''"
                :aria-label="t('incomeTax.filingRow', { number: index + 1 })" role="group"
                :placeholder="t('incomeTax.chooseRow')" :options="[
                  ...(split.row_id && !eligibleRows.includes(split.row_id) ? [{
                    value: split.row_id, label: `${rowLabel(split.row_id)} · ${t('incomeTax.unavailable')}`, disabled: true,
                  }] : []),
                  ...eligibleRows.map(value => ({ value, label: rowLabel(value) })),
                ]" />
            </NFormItem>
            <NFormItem class="allocation-amount" :label="t('incomeTax.splitAmount', { number: index + 1 })"
              :label-props="{ for: `income-tax-split-${split.key}` }" :show-feedback="false" required>
              <NInput v-model:value="split.amount" :maxlength="19"
                :status="split.amount && !worksheetDecimalPattern.test(split.amount) ? 'error' : undefined"
                :input-props="{ id: `income-tax-split-${split.key}`, inputmode: 'decimal', autocomplete: 'off',
                  'aria-describedby': 'income-tax-decimal-hint',
                  'aria-invalid': split.amount !== '' && !worksheetDecimalPattern.test(split.amount) }" />
            </NFormItem>
            <NButton
              size="small"
              :disabled="!!busy || splits.length === 1"
              :aria-label="t('incomeTax.removeSplitNumber', { number: index + 1 })"
              @click="splits.splice(index, 1)"
            >
              {{ t('incomeTax.removeSplit') }}
            </NButton>
          </div>
          <p v-if="invalidAmount" role="status">{{ t('incomeTax.invalidDecimal') }}</p>
          <NButton size="small" :disabled="!!busy || splits.length >= 50" @click="addSplit">
            {{ t('incomeTax.addSplit') }}
          </NButton>
        </template>
        <NFormItem class="allocation-reason" :label="t('incomeTax.reason')"
          :label-props="{ for: 'income-tax-allocation-reason' }" :show-feedback="false" required>
          <NInput v-model:value="reason" type="textarea" :rows="2" :maxlength="4000" :input-props="{ id: 'income-tax-allocation-reason' }" />
        </NFormItem>
      </fieldset>
      <div class="allocation-actions">
        <NButton attr-type="submit" type="primary" :loading="busy === 'preview'" :disabled="!!busy || !command">
          {{ t('incomeTax.previewAllocation') }}
        </NButton>
        <NButton :disabled="!!busy" @click="emit('cancel')">{{ t('incomeTax.cancelEdit') }}</NButton>
      </div>
    </NForm>

    <div v-if="projection?.profit_loss && proposedSource" class="allocation-preview" role="region" aria-labelledby="allocation-preview-heading">
      <h3 id="allocation-preview-heading" ref="previewHeading" tabindex="-1">{{ t('incomeTax.previewTitle') }}</h3>
      <dl class="allocation-values">
        <dt>{{ t('incomeTax.proposedAllocation') }}</dt>
        <dd>
          {{ t(`incomeTax.mode.${proposedSource.allocation_mode}`) }}
          <ul v-if="proposedSource.splits.length">
            <li v-for="split in proposedSource.splits" :key="split.row_id">
              {{ rowLabel(split.row_id) }} · <IncomeTaxAmount :amount="split.amount" copyable />
            </li>
          </ul>
        </dd>
        <template v-for="row in projectedRows" :key="row.id">
          <dt>{{ row.label }}</dt>
          <dd><IncomeTaxAmount :amount="row.amount" copyable /></dd>
        </template>
        <dt>{{ t('incomeTax.figures.unassignedRevenue') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.profit_loss.unassigned_revenue" /></dd>
        <dt>{{ t('incomeTax.figures.unassignedExpenses') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.profit_loss.unassigned_expenses" /></dd>
        <dt>{{ t('incomeTax.figures.profit') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.profit_loss.profit" /></dd>
      </dl>
      <NButton type="primary" :loading="busy === 'save'" :disabled="!!busy || !reviewedCommand" @click="save">
        {{ t('incomeTax.saveAllocation') }}
      </NButton>
    </div>
  </NCard>
</template>

<style scoped>
.allocation-editor h2, .allocation-editor h3 { margin: 0 0 0.5rem; }
.allocation-form, .allocation-preview { margin-top: 1rem; }
.allocation-form fieldset { border: 0; padding: 0; margin: 0 0 1rem; min-width: 0; }
.allocation-form legend { font-weight: 600; padding: 0; }
.allocation-values {
  display: grid;
  grid-template-columns: minmax(7rem, max-content) minmax(0, 1fr);
  gap: 0.25rem 1rem;
}
.allocation-values dd { margin: 0; overflow-wrap: anywhere; }
.allocation-issues, .allocation-values ul { margin: 0; padding-inline-start: 1.2em; }
.allocation-split, .allocation-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  gap: 0.5rem;
}
.allocation-split { margin-bottom: 0.65rem; }
.allocation-row { flex: 1 1 15rem; min-width: 0; max-width: 24rem; }
.allocation-amount { width: min(100%, 10rem); }
.allocation-reason { margin-top: 0.75rem; max-width: 42rem; }
.restore-automatic { display: block; margin-top: 0.75rem; }
.amount-hint { margin-block: 0.5rem; }
</style>
