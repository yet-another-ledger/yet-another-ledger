<script setup lang="ts">
import { computed } from 'vue'
import { NButton, NCard, NCheckbox, NCollapse, NCollapseItem, NDatePicker, NInput, NSelect, NSpace } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { VatBalance, VatManualDraft } from '../../api/vatBalance'
import { formatDate } from '../../utils/date'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import VatBalanceField from './VatBalanceField.vue'
import VatBalanceEvidenceFields from './VatBalanceEvidenceFields.vue'
import { blankEvidence, periodValue, type AdjustmentForm, type OpeningForm } from './vatBalanceDraft'

const props = defineProps<{ basis: VatBalance; prefix: string }>()
const opening = defineModel<OpeningForm[]>('opening', { required: true })
const adjustments = defineModel<AdjustmentForm[]>('adjustments', { required: true })
const manual = defineModel<VatManualDraft | null>('manual', { required: true })
const sections = defineModel<string[]>('sections', { required: true })
const { t } = useI18n()
let rowId = 0

const ids = new WeakMap<object, number>()
function key(item: object) {
  const existing = ids.get(item)
  if (existing !== undefined) return existing
  ids.set(item, ++rowId)
  return rowId
}

const periods = computed(() => {
  const options = []
  for (let year = props.basis.year; year >= 2000; year--) {
    for (const quarter of [1, 2, 3, 4]) {
      options.push({ label: t('vatBalance.period', { year, quarter }), value: `${year}-${quarter}`, year })
    }
  }
  return options
})
const earlierPeriods = computed(() => periods.value.filter(item => item.year < props.basis.year))

function consumedBankOptions(item: OpeningForm) {
  const options = new Map((item.consumed_bank_ids ?? []).map(id => [id, id]))
  for (const row of props.basis.settlements) {
    if (row.booking_on && row.booking_on < `${props.basis.year}-01-01`
      && row.period && periodValue(row.period) === item.period) {
      options.set(row.entry_id, [row.booking_on, row.amount, row.reference || row.entry_id].join(' · '))
    }
  }
  return [...options].map(([value, label]) => ({ value, label }))
}

function consumedAdjustmentOptions(item: OpeningForm) {
  const references = adjustments.value.filter(adj => adj.effective_on && adj.effective_on < `${props.basis.year}-01-01`
    && (adj.period === item.period || adj.offset_period === item.period) && adj.evidence.reference.trim())
    .map(adj => adj.evidence.reference)
  return [...new Set([...(item.consumed_adjustment_references ?? []), ...references])]
    .map(reference => ({ label: reference, value: reference }))
}

function toggleManual(enabled: boolean) {
  manual.value = enabled ? { payable: '', receivable: '', evidence: blankEvidence() } : null
}

function toggleCurrent(enabled: boolean) {
  if (!manual.value) return
  manual.value.current_evidence = enabled ? blankEvidence() : null
  manual.value.current_payable = enabled ? '' : null
  manual.value.current_receivable = enabled ? '' : null
}
</script>

<template>
  <NCollapse v-model:expanded-names="sections">
    <NCollapseItem name="opening">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.openingItems') }}</NButton>
            </template>
      <NSpace vertical>
        <p>{{ t('vatBalance.openingHelp') }}</p>
        <NCard v-for="(item, index) in opening" :key="key(item)" size="small">
          <VatBalanceField :label="t('vatBalance.originalPeriod')" :prefix="prefix" :name="'opening-' + index + '-period'" v-slot="{ id, aria }">
            <NSelect :id="id" v-bind="aria" :placeholder="t('vatBalance.select')" v-model:value="item.period" :options="earlierPeriods" :disabled="item.use_prior_close_consumed === true" filterable
              :aria-label="t('vatBalance.originalPeriod')" />
          </VatBalanceField>
          <VatBalanceField :label="t('vatBalance.signedResidual')" :prefix="prefix" :name="'opening-' + index + '-amount'" v-slot="{ id, aria }">
            <NInput v-model:value="item.amount"
              :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
          <VatBalanceEvidenceFields v-model="item.evidence" :prefix="prefix" :name="'opening-' + index + '-evidence'" />
          <p v-if="item.use_prior_close_consumed">{{ t('vatBalance.consumedFromClose') }}</p>
          <template v-else>
            <VatBalanceField :label="t('vatBalance.consumedBank')" :prefix="prefix" :name="'opening-' + index + '-bank'" v-slot="{ id, aria }">
              <NSelect :id="id" v-bind="aria" :placeholder="t('vatBalance.select')" v-model:value="item.consumed_bank_ids" :options="consumedBankOptions(item)"
                :aria-label="t('vatBalance.consumedBank')" multiple filterable />
            </VatBalanceField>
            <VatBalanceField :label="t('vatBalance.consumedAdjustments')" :prefix="prefix" :name="'opening-' + index + '-adjustments'" v-slot="{ id, aria }">
              <NSelect :id="id" v-bind="aria" :placeholder="t('vatBalance.select')" v-model:value="item.consumed_adjustment_references" :options="consumedAdjustmentOptions(item)"
                :aria-label="t('vatBalance.consumedAdjustments')" multiple filterable />
            </VatBalanceField>
          </template>
          <NButton @click="opening.splice(index, 1)">{{ t('vatBalance.removeOpening') }}</NButton>
        </NCard>
        <NButton :disabled="opening.length >= 100" @click="opening.push({
          period: null, amount: '', evidence: blankEvidence(), consumed_bank_ids: [], consumed_adjustment_references: [],
        })">{{ t('vatBalance.addOpening') }}</NButton>
      </NSpace>
    </NCollapseItem>

    <NCollapseItem name="adjustments">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.adjustments') }}</NButton>
            </template>
      <NSpace vertical>
        <template v-if="basis.inherited_adjustments?.length">
          <h4>{{ t('vatBalance.inheritedAdjustments') }}</h4>
          <p v-for="item in basis.inherited_adjustments" :key="item.evidence.reference">
            {{ t('vatBalance.period', { year: item.period.tax_year, quarter: item.period.quarter }) }}
            · {{ formatDate(item.effective_on) }} · <IncomeTaxAmount :amount="item.amount" />
            · {{ item.evidence.reference }} · {{ item.evidence.explanation }}
          </p>
        </template>
        <p>{{ t('vatBalance.adjustmentsHelp') }}</p>
        <NCard v-for="(item, index) in adjustments" :key="key(item)" size="small">
          <VatBalanceField :label="t('vatBalance.originalPeriod')" :prefix="prefix" :name="'adjustments-' + index + '-period'" v-slot="{ id, aria }">
            <NSelect :id="id" v-bind="aria" :placeholder="t('vatBalance.select')" v-model:value="item.period" :options="periods" filterable
              :aria-label="t('vatBalance.originalPeriod')" />
          </VatBalanceField>
          <VatBalanceField :label="t('vatBalance.offsetPeriod')" :prefix="prefix" :name="'adjustments-' + index + '-offset'" v-slot="{ id, aria }">
            <NSelect :id="id" v-bind="aria" :placeholder="t('vatBalance.select')" v-model:value="item.offset_period" :options="periods" filterable clearable
              :aria-label="t('vatBalance.offsetPeriod')" />
          </VatBalanceField>
          <VatBalanceField :label="t('vatBalance.effectiveOn')" :prefix="prefix" :name="'adjustments-' + index + '-date'" v-slot="{ id, aria }">
            <NDatePicker :id="id" v-bind="aria" v-model:formatted-value="item.effective_on"
              type="date" :placeholder="t('vatBalance.datePlaceholder')" format="yyyy-MM-dd" value-format="yyyy-MM-dd" clearable />
          </VatBalanceField>
          <VatBalanceField :label="t('vatBalance.signedAdjustment')" :prefix="prefix" :name="'adjustments-' + index + '-amount'" v-slot="{ id, aria }">
            <NInput v-model:value="item.amount"
              :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
          <VatBalanceEvidenceFields v-model="item.evidence" :prefix="prefix" :name="'adjustments-' + index + '-evidence'" />
          <NButton @click="adjustments.splice(index, 1)">{{ t('vatBalance.removeAdjustment') }}</NButton>
        </NCard>
        <NButton :disabled="adjustments.length >= 100" @click="adjustments.push({
          period: null, offset_period: null, effective_on: null, amount: '', evidence: blankEvidence(),
        })">{{ t('vatBalance.addAdjustment') }}</NButton>
      </NSpace>
    </NCollapseItem>

    <NCollapseItem name="manual">
            <template #header="{ collapsed }">
              <NButton text attr-type="button" class="vat-collapse-trigger" :aria-expanded="!collapsed">{{ t('vatBalance.manual') }}</NButton>
            </template>
      <p>{{ t('vatBalance.manualHelp') }}</p>
      <NCheckbox :checked="manual !== null" @update:checked="toggleManual">{{ t('vatBalance.useManual') }}</NCheckbox>
      <template v-if="manual">
        <VatBalanceField :label="t('vatBalance.manualPayable')" :prefix="prefix" :name="'manual-payable'" v-slot="{ id, aria }">
            <NInput v-model:value="manual.payable" :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
        <VatBalanceField :label="t('vatBalance.manualReceivable')" :prefix="prefix" :name="'manual-receivable'" v-slot="{ id, aria }">
            <NInput v-model:value="manual.receivable"
            :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
        <VatBalanceEvidenceFields v-model="manual.evidence" :prefix="prefix" name="manual" />
        <NCheckbox :checked="!!manual.current_evidence" @update:checked="toggleCurrent">
          {{ t('vatBalance.useManualCurrent') }}
        </NCheckbox>
        <template v-if="manual.current_evidence">
          <VatBalanceField :label="t('vatBalance.manualCurrentPayable')" :prefix="prefix" :name="'manual-current-payable'" v-slot="{ id, aria }">
            <NInput v-model:value="manual.current_payable"
              :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
          <VatBalanceField :label="t('vatBalance.manualCurrentReceivable')" :prefix="prefix" :name="'manual-current-receivable'" v-slot="{ id, aria }">
            <NInput v-model:value="manual.current_receivable"
              :input-props="{ id, ...aria, inputmode: 'decimal' }" />
          </VatBalanceField>
          <VatBalanceEvidenceFields v-model="manual.current_evidence" :prefix="prefix" name="manual-current" />
        </template>
      </template>
    </NCollapseItem>
  </NCollapse>
</template>

<style scoped>
.n-select { min-width: 0; overflow-wrap: anywhere; }
.n-card { overflow-wrap: anywhere; }
.vat-collapse-trigger { white-space: normal; text-align: left; height: auto; }
.vat-collapse-trigger :deep(.n-button__content) { white-space: normal; }
</style>
