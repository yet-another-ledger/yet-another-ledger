<script setup lang="ts">
import { computed } from 'vue'
import { NTable } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankDateObservation, BankEvidenceLocation } from '../../api/bank'

const props = defineProps<{
  observations: BankDateObservation[]
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const { t } = useI18n()
const hasLocation = computed(() => props.observations.some(observation => observation.source_location))
</script>

<template>
  <div v-if="observations.length" class="import-observations" tabindex="0"
    role="region" :aria-label="t('bankImport.dateObservations')">
    <n-table size="small">
      <caption>{{ t('bankImport.dateObservations') }}</caption>
      <thead>
        <tr>
          <th scope="col">{{ t('bankImport.sourceLabel') }}</th>
          <th scope="col">{{ t('bankImport.rawValue') }}</th>
          <th scope="col">{{ t('bankImport.observedDate') }}</th>
          <th scope="col">{{ t('bankImport.dateMeaning') }}</th>
          <th v-if="hasLocation" scope="col">{{ t('bankImport.originalLocation') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(observation, index) in observations" :key="index">
          <td>{{ showValue(observation.source_label) }}</td>
          <td>{{ showValue(observation.raw_value) }}</td>
          <td>{{ showValue(observation.observed_date) }}</td>
          <td>{{ t(`bankImport.date.${observation.meaning}`) }}</td>
          <td v-if="hasLocation">{{ evidenceLocation(observation.source_location ?? null) }}</td>
        </tr>
      </tbody>
    </n-table>
  </div>
  <p v-else class="import-observations">{{ t('bankImport.noDateObservations') }}</p>
</template>

<style scoped>
.import-observations {
  min-width: 0;
  max-width: 100%;
  overflow-x: auto;
  margin-block: 0.75rem;
}
caption {
  font-weight: 600;
  margin-bottom: 0.25rem;
  text-align: start;
}
td,
th {
  overflow-wrap: anywhere;
  min-width: 6rem;
}
</style>
