<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NButton } from 'naive-ui'
import { bankImportOriginalPath, downloadBankOriginal, type BankEvidenceLocation, type BankPostingObservation } from '../../api/bank'
import PdfPreviewDialog from '../../components/PdfPreviewDialog.vue'

const props = defineProps<{
  observation: BankPostingObservation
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

function amount(value: string | null): string {
  return value === null || !props.currency ? props.showValue(value) : `${value} ${props.currency}`
}

async function openOriginal() {
  if (props.observation.format === 'PDF' && props.observation.location.page != null) {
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
      :aria-label="t('bankImport.posting.openOriginalAt', {
        file: observation.filename,
        location: evidenceLocation(observation.location),
      })"
      @click="openOriginal"
    >
      {{ evidenceLocation(observation.location) }}
    </n-button>
    <p v-if="downloadFailed" role="alert">{{ t('bankImport.downloadFailed') }}</p>
    <dl class="posting-observation-facts">
      <div v-for="field in amountFields" :key="field">
        <dt>{{ t(`bankImport.field.${field}`) }}</dt><dd>{{ amount(observation[field]) }}</dd>
      </div>
      <div v-for="field in textFields" :key="field">
        <dt>{{ t(`bankImport.field.${field}`) }}</dt><dd>{{ showValue(observation[field]) }}</dd>
      </div>
    </dl>
    <PdfPreviewDialog
      v-if="showPdf && observation.location.page != null"
      :show="true"
      :page="observation.location.page"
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
