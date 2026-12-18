<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { NAlert, NButton, NCard, NCheckbox, NFormItem, NInput, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankEvidenceLocation, BankPdfPage, BankPdfPreview } from '../../api/bank'
import { useSettingsPanel } from '../../composables/useSettingsPanel'
import BankImportDateObservations from './BankImportDateObservations.vue'
import BankPdfPrintedFields from './BankPdfPrintedFields.vue'
import { isBankPdfPageOutstanding } from './bankImportPresentation'
import { candidateFields } from './bankImportRevision'

const props = defineProps<{
  pdf: BankPdfPreview
  editable: boolean
  actionsDisabled: boolean
  refreshDisabled: boolean
  retryingPage: number | null
  acceptingPage: number | null
  accepting: boolean
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const emit = defineEmits<{
  original: [page: number]
  refresh: []
  retry: [page: number]
  beginAcceptance: [page: number]
  cancelAcceptance: []
  accept: [reason: string]
}>()
const { t, locale } = useI18n()
const { open: openSettings } = useSettingsPanel()
const outstandingOnly = ref(false)
const reason = ref('')
const pageList = ref<HTMLElement | null>(null)
const visiblePages = computed(() => outstandingOnly.value
  ? props.pdf.pages.filter(page => isBankPdfPageOutstanding(page.status))
  : props.pdf.pages,
)
const pageTags = {
  TEXT_EXTRACTED: 'success',
  SUMMARY_ONLY: 'info',
  EMPTY: 'info',
  PENDING: 'default',
  FAILED: 'error',
  SUGGESTED: 'warning',
  REVIEWED: 'success',
} as const satisfies Record<BankPdfPage['status'], string>

watch(() => props.acceptingPage, page => {
  reason.value = ''
  if (page !== null) document.getElementById(`bank-pdf-reason-${page}`)?.focus()
}, { flush: 'post' })

async function focusPage(page: number) {
  outstandingOnly.value = false
  await nextTick()
  const section = pageList.value?.querySelector<HTMLDetailsElement>(`[data-pdf-page="${page}"]`)
  if (!section) return
  section.open = true
  const target = section.querySelector<HTMLElement>('[data-pdf-resolution]:not(:disabled)') ??
    section.querySelector('summary')
  target?.focus()
}

defineExpose({ focusPage })
</script>

<template>
  <n-card size="small" :aria-label="t('bankImport.pdf.title')">
    <template #header>
      <h2 class="pdf-pages-title">{{ t('bankImport.pdf.title') }}</h2>
    </template>
    <div ref="pageList" class="import-list">
      <div class="import-actions">
        <span role="status">{{ t('bankImport.pdf.progress', { completed: pdf.completed_pages, total: pdf.total_pages }) }}</span>
        <progress
          v-if="pdf.total_pages > 0"
          :value="pdf.completed_pages"
          :max="pdf.total_pages"
          :aria-label="t('bankImport.pdf.title')"
        />
        <n-button size="small" :disabled="refreshDisabled" @click="emit('refresh')">
          {{ t('bankImport.pdf.refresh') }}
        </n-button>
      </div>
      <n-alert v-if="pdf.summary_only" type="info">{{ t('bankImport.pdf.summaryOnly') }}</n-alert>
      <p>{{ t('bankImport.pdf.dateHelp') }}</p>
      <n-checkbox v-if="pdf.pages.length" v-model:checked="outstandingOnly">
        {{ t('bankImport.pdf.outstandingOnly') }}
      </n-checkbox>
      <p v-if="outstandingOnly && !visiblePages.length">{{ t('bankImport.pdf.noOutstanding') }}</p>
      <details
        v-for="page in visiblePages"
        :key="page.page_number"
        class="import-candidate"
        :data-pdf-page="page.page_number"
      >
        <summary>
          {{ evidenceLocation(page.source_location) }}
          <n-tag size="small" :type="pageTags[page.status]">{{ t(`bankImport.pdf.status.${page.status}`) }}</n-tag>
        </summary>
        <div class="import-list pdf-page-body">
          <div class="import-actions">
            <n-button
              v-if="page.source_location.page != null"
              size="small"
              @click="emit('original', page.source_location.page)"
            >
              {{ t('bankImport.pdf.originalPage', { page: page.source_location.page }) }}
            </n-button>
            <n-button
              v-if="editable && isBankPdfPageOutstanding(page.status)"
              size="small"
              :disabled="actionsDisabled || acceptingPage !== null"
              :loading="retryingPage === page.page_number"
              :data-pdf-resolution="page.status === 'FAILED' ? '' : undefined"
              @click="emit('retry', page.page_number)"
            >
              {{ t('bankImport.pdf.retryPage') }}
            </n-button>
            <n-button
              v-if="editable && (page.failure === 'FALLBACK_DISABLED' || page.failure === 'PROVIDER_UNAVAILABLE')"
              size="small"
              text
              @click="openSettings('ai')"
            >
              {{ t('workflow.upload.openAiSettings') }}
            </n-button>
          </div>
          <p v-if="page.failure">{{ t(`bankImport.pdf.failure.${page.failure}`) }}</p>
          <p v-if="page.attempt" class="pdf-page-attempt">
            {{ t(`bankImport.pdf.attempt.${page.attempt.trigger}`, { version: page.attempt.review_version }) }}
            · <time :datetime="page.attempt.started_at">{{ new Date(page.attempt.started_at).toLocaleString(locale) }}</time>
            <template v-if="page.attempt.finished_at">
              –
              <time :datetime="page.attempt.finished_at">{{ new Date(page.attempt.finished_at).toLocaleString(locale) }}</time>
            </template>
          </p>
          <section v-if="page.observations.length" :aria-label="t('bankImport.pdf.observations')">
            <h3>{{ t('bankImport.pdf.observations') }}</h3>
            <dl class="import-facts">
              <div v-for="(observation, index) in page.observations" :key="index">
                <dt>{{ observation.source_label }}</dt>
                <dd>{{ observation.raw_value }} · {{ evidenceLocation(observation.source_location) }}</dd>
              </div>
            </dl>
          </section>
          <section
            v-if="page.status === 'SUGGESTED'"
            :aria-label="t(page.suggestions.length ? 'bankImport.pdf.suggestions' : 'bankImport.pdf.pageCoverage')"
          >
            <template v-if="page.suggestions.length">
              <h3>{{ t('bankImport.pdf.suggestions') }}</h3>
              <p>{{ t('bankImport.pdf.reviewSuggestions') }}</p>
            </template>
            <template v-else>
              <h3>{{ t('bankImport.pdf.pageCoverage') }}</h3>
              <p>{{ t('bankImport.pdf.reviewCoverageHelp') }}</p>
            </template>
            <div class="import-list pdf-page-body">
              <details
                v-for="candidate in page.suggestions"
                :key="candidate.id"
                class="import-candidate"
                :data-pdf-suggestion="candidate.id"
              >
                <summary>
                  {{ evidenceLocation(candidate.source_location) }} · {{ showValue(candidate.amount) }}
                </summary>
                <dl class="import-facts">
                  <div v-for="key in candidateFields" :key="key">
                    <dt>{{ t(`bankImport.field.${key}`) }}</dt>
                    <dd>{{ showValue(candidate[key]) }}</dd>
                  </div>
                </dl>
                <BankPdfPrintedFields v-if="candidate.pdf" :printed="candidate.pdf" :show-value="showValue" />
                <BankImportDateObservations
                  :observations="candidate.date_observations"
                  :evidence-location="evidenceLocation"
                  :show-value="showValue"
                />
              </details>
              <form
                v-if="acceptingPage === page.page_number"
                @submit.prevent="emit('accept', reason.trim())"
              >
                <n-form-item
                  required
                  :label="t('bankImport.reason')"
                  :label-props="{ for: `bank-pdf-reason-${page.page_number}` }"
                >
                  <n-input
                    v-model:value="reason"
                    type="textarea"
                    :input-props="{ id: `bank-pdf-reason-${page.page_number}` }"
                    :disabled="accepting"
                  />
                </n-form-item>
                <div class="import-actions">
                  <n-button size="small" :disabled="accepting" @click="emit('cancelAcceptance')">
                    {{ t('common.cancel') }}
                  </n-button>
                  <n-button
                    attr-type="submit"
                    size="small"
                    type="primary"
                    :disabled="actionsDisabled || !reason.trim()"
                    :loading="accepting"
                  >
                    {{ t(page.suggestions.length ? 'bankImport.pdf.acceptPage' : 'bankImport.pdf.confirmCoverage') }}
                  </n-button>
                </div>
              </form>
              <div v-else-if="editable">
                <n-button
                  size="small"
                  :disabled="actionsDisabled || acceptingPage !== null"
                  data-pdf-resolution
                  @click="emit('beginAcceptance', page.page_number)"
                >
                  {{ t(page.suggestions.length ? 'bankImport.pdf.reviewPage' : 'bankImport.pdf.reviewCoverage') }}
                </n-button>
              </div>
            </div>
          </section>
        </div>
      </details>
    </div>
  </n-card>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.pdf-pages-title {
  font: inherit;
  margin: 0;
}
.pdf-page-body {
  margin-block-start: 0.75rem;
}
.pdf-page-body h3 {
  margin-block: 0 0.25rem;
  font-size: inherit;
}
</style>
