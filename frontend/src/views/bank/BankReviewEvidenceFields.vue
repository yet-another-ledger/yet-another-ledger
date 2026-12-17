<script setup lang="ts">
import { NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankDateObservation, BankReviewEvidenceField } from '../../api/bank'
import { formatDate } from '../../utils/date'
import { useBankObservationPresentation } from './bankImportPresentation'

defineProps<{
  fields: BankReviewEvidenceField[]
  dates?: BankDateObservation[]
  matches?: BankReviewEvidenceField[]
}>()
const { t } = useI18n()
const { evidenceLocation } = useBankObservationPresentation()

function isMatch(field: BankReviewEvidenceField, matches: BankReviewEvidenceField[]) {
  return matches.some(match => match.kind === field.kind && match.value === field.value &&
    match.source_label === field.source_label && match.reviewed === field.reviewed &&
    match.location.kind === field.location.kind && match.location.row === field.location.row &&
    match.location.page === field.location.page && match.location.xml_path === field.location.xml_path)
}
</script>

<template>
  <dl v-if="fields.length || dates?.length" class="bank-evidence-fields">
    <div v-for="(field, index) in fields" :key="index">
      <dt>
        {{ t(`bankWorklist.evidence.field.${field.kind}`) }}
        <n-tag v-if="matches && isMatch(field, matches)" size="small" type="info">
          {{ t('bankWorklist.evidence.match') }}
        </n-tag>
      </dt>
      <dd>{{ field.value }}</dd>
      <dd class="bank-evidence-location">
        {{ t(field.reviewed ? 'bankDecision.reviewedObservation' : 'bankDecision.originalObservation') }}
        · {{ evidenceLocation(field.location) }}<template v-if="field.source_label"> · {{ field.source_label }}</template>
      </dd>
    </div>
    <div v-for="(date, index) in dates" :key="'date-' + index">
      <dt>{{ t(`bankWorklist.evidence.date.${date.meaning}`) }}</dt>
      <dd>
        <time v-if="date.observed_date" :datetime="date.observed_date">{{ formatDate(date.observed_date) }}</time>
        <template v-else>{{ date.raw_value || t('bankImport.unknown') }}</template>
        <template v-if="date.observed_date && date.raw_value && date.raw_value !== date.observed_date">
          · {{ date.raw_value }}
        </template>
      </dd>
      <dd class="bank-evidence-location">
        {{ evidenceLocation(date.source_location ?? null) }}<template v-if="date.source_label"> · {{ date.source_label }}</template>
      </dd>
    </div>
  </dl>
</template>

<style scoped>
.bank-evidence-fields {
  display: grid;
  gap: 0.5rem;
  margin-block: 0.5rem 0;
  overflow-wrap: anywhere;
  min-width: 0;
}
.bank-evidence-fields dt {
  font-weight: 600;
}
.bank-evidence-fields dd {
  margin: 0;
}
.bank-evidence-location {
  font-size: 0.875em;
}
</style>
