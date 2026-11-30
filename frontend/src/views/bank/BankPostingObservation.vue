<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NButton } from 'naive-ui'
import {
  bankImportOriginalPath, downloadBankOriginal, type BankEvidenceLocation, type BankOriginalObservation,
  type BankPostingObservation,
} from '../../api/bank'
import PdfPreviewDialog from '../../components/PdfPreviewDialog.vue'

const props = defineProps<{
  observation: BankPostingObservation
  original?: BankOriginalObservation | null
  currency: string | null
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const { t } = useI18n()
const downloading = ref(false)
const downloadFailed = ref(false)
const showPdf = ref(false)
const amountFields = ['amount', 'balance_before', 'balance_after'] as const
const textFields = ['booking_date', 'value_date', 'transaction_date', 'description', 'reference'] as const
const comparesOriginal = computed(() => props.original !== undefined)
const originalLocation = computed(() => comparesOriginal.value ? props.original?.location ?? null : props.observation.location)
const facts = computed(() => comparesOriginal.value
  ? [
      { heading: 'bankDecision.originalObservation', values: props.original ?? null },
      { heading: 'bankDecision.reviewedObservation', values: props.observation },
    ]
  : [{ heading: '', values: props.observation }])

function amount(value: string | null): string {
  return value === null || !props.currency ? props.showValue(value) : `${value} ${props.currency}`
}

async function openOriginal() {
  if (props.observation.format === 'PDF' && originalLocation.value?.page != null) {
    showPdf.value = true
    return
  }
  if (downloading.value) return
  downloading.value = true
  downloadFailed.value = false
  try {
    await downloadBankOriginal(props.observation.import_id, props.observation.filename)
  } catch {
    downloadFailed.value = true
  } finally {
    downloading.value = false
  }
}
</script>

<template>
  <div class="posting-observation">
    <p>{{ observation.filename }} · {{ observation.format }}</p>
    <n-button
      text
      class="posting-original"
      :loading="downloading"
      :aria-label="originalLocation ? t('bankImport.posting.openOriginalAt', {
        file: observation.filename, location: evidenceLocation(originalLocation),
      }) : t('bankDecision.openOriginalFile', { file: observation.filename })"
      @click="openOriginal"
    >
      {{ originalLocation ? evidenceLocation(originalLocation) : t('bankDecision.openOriginalFile', { file: observation.filename }) }}
    </n-button>
    <p v-if="downloadFailed" role="alert">{{ t('bankImport.downloadFailed') }}</p>
    <div :class="{ 'posting-comparison': comparesOriginal }">
      <div v-for="{ heading, values } in facts" :key="heading">
        <h5 v-if="heading">{{ t(heading) }}</h5>
        <dl v-if="values" class="posting-observation-facts">
          <div v-if="comparesOriginal">
            <dt>{{ t('bankDecision.observationLocation') }}</dt><dd>{{ evidenceLocation(values.location) }}</dd>
          </div>
          <div v-for="field in amountFields" :key="field">
            <dt>{{ t(`bankImport.field.${field}`) }}</dt><dd>{{ amount(values[field]) }}</dd>
          </div>
          <div v-for="field in textFields" :key="field">
            <dt>{{ t(`bankImport.field.${field}`) }}</dt><dd>{{ showValue(values[field]) }}</dd>
          </div>
        </dl>
        <p v-else>{{ t('bankDecision.originalObservationUnavailable') }}</p>
      </div>
    </div>
    <PdfPreviewDialog
      v-if="showPdf && originalLocation?.page != null"
      :show="true"
      :page="originalLocation.page"
      :src="bankImportOriginalPath(observation.import_id)"
      :fallback-filename="observation.filename"
      @update:show="showPdf = false"
    />
  </div>
</template>

<style scoped>
.posting-observation {
  overflow-wrap: anywhere;
  min-width: 0;
}
.posting-observation p {
  margin: 0;
}
.posting-comparison {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr));
  gap: 0.75rem;
  margin-top: 0.5rem;
}
.posting-comparison h5 {
  margin: 0;
  font-size: inherit;
}
.posting-comparison dl {
  margin-block-start: 0.5rem;
}
.posting-original {
  max-width: 100%;
  text-align: start;
  white-space: normal;
  height: auto;
}
.posting-original :deep(.n-button__content) {
  display: block;
  min-width: 0;
}
.posting-observation-facts {
  margin-bottom: 0;
  display: grid;
  gap: 0.35rem;
}
.posting-observation-facts > div {
  display: grid;
  grid-template-columns: minmax(7rem, 0.7fr) minmax(0, 1fr);
  gap: 0.5rem;
}
.posting-observation-facts dt {
  font-weight: 600;
}
.posting-observation-facts dd {
  margin: 0;
}
</style>
