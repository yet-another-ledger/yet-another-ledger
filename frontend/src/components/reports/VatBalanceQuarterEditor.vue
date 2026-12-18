<script setup lang="ts">
import { computed } from 'vue'
import { NCard, NCheckbox, NDatePicker, NInput, NSelect, NSpace, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { VatQuarter } from '../../api/vatBalance'
import RouteButton from '../RouteButton.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import VatBalanceField from './VatBalanceField.vue'
import VatBalanceEvidenceFields from './VatBalanceEvidenceFields.vue'
import { blankEvidence, type QuarterDraft } from './vatBalanceDraft'

const draft = defineModel<QuarterDraft>({ required: true })
const props = defineProps<{ quarter: VatQuarter; prefix: string; currency: string }>()
const name = computed(() => 'q' + props.quarter.quarter)
const { t } = useI18n()
const options = computed(() => ['unknown', 'estimate', 'filed', 'not_applicable'].map(value => ({
  value, label: t('vatBalance.quarterKind.' + value),
})))

function toggleDifference(enabled: boolean) {
  draft.value.differenceEvidence = enabled ? blankEvidence() : null
}
</script>

<template>
  <NCard size="small" :title="t('vatBalance.quarter', { quarter: props.quarter.quarter })">
    <NSpace vertical size="small">
      <div>
        {{ t('vatBalance.calculated') }} <IncomeTaxAmount :amount="quarter.calculated" /> {{ currency }}
      </div>
      <div v-if="quarter.quarter === 4">
        {{ t('vatBalance.privateUse') }} <IncomeTaxAmount :amount="quarter.private_use" /> {{ currency }}
        <NTag v-if="!quarter.private_use_complete" size="small" type="warning">{{ t('vatBalance.incomplete') }}</NTag>
      </div>
      <RouteButton v-for="missing in quarter.private_use_missing_inputs" :key="missing.asset_id"
        :to="{ name: 'battery-asset-detail', params: { id: missing.asset_id }, query: { year: String(missing.year) } }"
        size="small" wrap>
        {{ t('reports.vat.batteryMissing', { year: missing.year, code: t('reports.vat.missingCodes.' + missing.code) }) }}
      </RouteButton>
    </NSpace>
    <VatBalanceField :label="t('vatBalance.decision')" :prefix="prefix" :name="name + '-kind'" v-slot="{ id, aria }">
      <NSelect :virtual-scroll="false" :placeholder="t('vatBalance.select')" :id="id" v-bind="aria" v-model:value="draft.kind" :options="options"
        :aria-label="t('vatBalance.quarterDecision', { quarter: quarter.quarter })" />
    </VatBalanceField>
    <template v-if="draft.kind !== 'unknown'">
      <template v-if="draft.kind !== 'not_applicable'">
        <VatBalanceField :label="t('vatBalance.signedBookAmount')" :prefix="prefix" :name="name + '-amount'" v-slot="{ id, aria }">
          <NInput v-model:value="draft.amount" :input-props="{ id, ...aria, inputmode: 'decimal' }" />
        </VatBalanceField>
        <VatBalanceField :label="t('vatBalance.filedAmount')" :prefix="prefix" :name="name + '-filed-amount'" v-slot="{ id, aria }">
          <NInput v-model:value="draft.filedAmount"
            :input-props="{ id, ...aria, inputmode: 'decimal' }" />
        </VatBalanceField>
        <VatBalanceField :label="t('vatBalance.filedDate')" :prefix="prefix" :name="name + '-filed-date'" v-slot="{ id, aria }">
          <NDatePicker :id="id" v-bind="aria" v-model:formatted-value="draft.filedOn"
            type="date" :placeholder="t('vatBalance.datePlaceholder')" format="yyyy-MM-dd" value-format="yyyy-MM-dd" clearable />
        </VatBalanceField>
        <VatBalanceField :label="t('vatBalance.paymentReference')" :prefix="prefix" :name="name + '-payment'" v-slot="{ id, aria }">
          <NInput v-model:value="draft.paymentReference" :input-props="{ id, ...aria }" />
        </VatBalanceField>
      </template>
      <VatBalanceEvidenceFields v-model="draft.evidence" :prefix="prefix" :name="name + '-evidence'" />
      <NCheckbox :checked="draft.differenceEvidence !== null" @update:checked="toggleDifference">
        {{ t('vatBalance.explainDifference') }}
      </NCheckbox>
      <VatBalanceEvidenceFields v-if="draft.differenceEvidence" v-model="draft.differenceEvidence"
        :prefix="prefix" :name="name + '-difference'" />
    </template>
  </NCard>
</template>
