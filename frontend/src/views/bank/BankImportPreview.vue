<script setup lang="ts">
import { diagnosticTarget, type LinkedPostingIssues } from './bankImportDiagnostics'
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NDatePicker, NForm, NFormItem, NInput, NSelect, NTag } from 'naive-ui'
import {
  bankImportOriginalPath,
  discardBankImport,
  downloadBankImport,
  readBankImport,
  readBankImportConflict,
  reviseBankImport,
  retryBankPdfPage,
  type BankCandidate,
  type BankCsvConfirmation,
  type BankImportPreview,
  type BankPostingResult,
  type BankReviewDiagnostic,
  type BankStatementGroup,
} from '../../api/bank'
import PdfPreviewDialog from '../../components/PdfPreviewDialog.vue'
import BankCsvMappingEditor from './BankCsvMappingEditor.vue'
import BankImportConfirmation from './BankImportConfirmation.vue'
import BankImportReviewResults from './BankImportReviewResults.vue'
import BankPdfPages from './BankPdfPages.vue'
import BankRouteButton from '../../components/RouteButton.vue'
import { bankImportErrorKey, isBankPdfPageOutstanding, statusTag, useBankImportPresentation } from './bankImportPresentation'
import {
  candidateFields,
  rebaseRevision,
  revisionRequest,
  startRevision,
  statementFields,
  type RevisionDraft,
  type RevisionField,
} from './bankImportRevision'

const props = defineProps<{ id: string }>()
const { t, locale } = useI18n()
const { sourcesLoading, sourcesFailed, sourceOptions, loadSources, sourceName, evidenceLocation, showValue } =
  useBankImportPresentation()
const sourceUnavailable = computed(() => sourcesLoading.value || sourcesFailed.value)

const preview = ref<BankImportPreview | null>(null)
const loading = ref(false)
const action = ref<'revise' | 'discard' | 'retryPdf' | 'acceptPdf' | null>(null)
const downloading = ref(false)
const discardOpen = ref(false)
const draft = ref<RevisionDraft | null>(null)
const loadError = ref('')
const actionError = ref('')
const downloadError = ref('')
const notice = ref('')
const conflict = ref<ReturnType<typeof readBankImportConflict>>(null)
const csvOpen = ref(false)
const originalPage = ref<number | null>(null)
const retryingPdfPage = ref<number | null>(null)
const acceptance = ref<{ page: number; version: number } | null>(null)
const posting = ref(false)
const postingResult = ref<BankPostingResult | null>(null)
const postingIssues = ref<LinkedPostingIssues>(new Map())
const pdfPages = ref<InstanceType<typeof BankPdfPages> | null>(null)
let revisionOrigin: HTMLElement | null = null
let queuedPdfRefreshes = 0

const importStatus = computed(() => postingResult.value ? 'CONFIRMED' : preview.value?.status)
const editable = computed(() => {
  const status = importStatus.value
  return status === 'PENDING_EXTRACTION' || status === 'NEEDS_REVIEW' || status === 'READY'
})
const editsEnabled = computed(() => editable.value && !loading.value && !action.value && !posting.value &&
  !loadError.value && !conflict.value && !csvOpen.value)
const reviewActionsEnabled = computed(() => editsEnabled.value && !draft.value && !discardOpen.value)
const canRefreshPdf = computed(() => !loading.value && !action.value && !posting.value && !draft.value &&
  !discardOpen.value && !acceptance.value && !conflict.value)
const request = computed(() =>
  draft.value && preview.value ? revisionRequest(draft.value, preview.value.review_version) : null,
)
const statements = computed(() => new Map(preview.value?.statements.map(group => [group.id, group])))
const pdfPageNumbers = computed(() => new Set(preview.value?.pdf?.pages.map(page => page.page_number)))
const selectedRevision = computed(() => {
  const input = draft.value
  if (!input) return null
  const statement = statements.value.get(input.statementId)
  if (!statement) return null
  const candidate = input.kind === 'candidate' ? statement.candidates.find(item => item.id === input.candidateId) : undefined
  if (input.kind === 'candidate' && !candidate) return null
  return { statement, candidate }
})
const draftFields = computed(() => draft.value?.kind === 'statement' ? statementFields : candidateFields)
const sourceEditOptions = computed(() => {
  const id = draft.value?.kind === 'statement' ? draft.value.values.source_id : ''
  if (!id || sourceOptions.value.some(option => option.value === id)) return sourceOptions.value
  return [...sourceOptions.value, { label: sourceName(id), value: id }]
})
const latestLoaded = computed(() =>
  !!conflict.value && !loadError.value && !loading.value &&
  !!preview.value && preview.value.review_version >= conflict.value.current_review_version,
)
const latestRevision = computed(() => {
  const selection = selectedRevision.value
  return latestLoaded.value && selection ? startRevision(selection.statement, selection.candidate) : null
})

function latestValue(key: RevisionField): string | null {
  if (!latestRevision.value || !draft.value) return null
  const value = (latestRevision.value.original as Record<string, string>)[key]
  if (value === (draft.value.original as Record<string, string>)[key]) return null
  return key === 'source_id' ? sourceName(value || null) : showValue(value)
}

async function load() {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  try {
    const current = await readBankImport(props.id)
    if (conflict.value && current.review_version < conflict.value.current_review_version) {
      loadError.value = 'bankImport.previewFailed'
      return
    }
    preview.value = current
  } catch (error) {
    loadError.value = bankImportErrorKey(error) ?? 'bankImport.previewFailed'
  } finally {
    loading.value = false
  }
}

watch([preview, canRefreshPdf], ([current, canRefresh], _, onCleanup) => {
  if (!canRefresh || loadError.value || !editable.value) return
  const pending = current?.pdf?.pages.filter(page => page.status === 'PENDING')
  if (!pending?.length) return
  const activeAttempt = pending.some(page => page.attempt?.finished_at === null)
  if (activeAttempt) queuedPdfRefreshes = 0
  // A queued page may be about to start or may be waiting for an explicit retry after an edit.
  if (!activeAttempt && queuedPdfRefreshes >= 2) return
  const timer = window.setTimeout(() => {
    if (!activeAttempt) queuedPdfRefreshes += 1
    void load()
  }, 3000)
  onCleanup(() => window.clearTimeout(timer))
})

function edit(
  statement: BankStatementGroup, candidate?: BankCandidate, field?: RevisionField, origin?: HTMLElement | null,
) {
  if (!reviewActionsEnabled.value || acceptance.value) return
  actionError.value = ''
  notice.value = ''
  revisionOrigin = origin ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null)
  draft.value = startRevision(statement, candidate)
  void nextTick(() => {
    const control = field && document.getElementById(`bank-import-field-${field}`)
    const input = control && (control.matches('input, textarea') ? control : control.querySelector('input'))
    if (input instanceof HTMLElement && !input.matches(':disabled')) input.focus()
    else document.getElementById('bank-import-editor')?.focus()
  })
}

function canResolve(diagnostic: BankReviewDiagnostic) {
  const target = diagnosticTarget(diagnostic)
  if (target) return editable.value && statements.value.has(target.statement_id)
  return diagnostic.code === 'BANK_PDF_PAGE_UNRESOLVED' && diagnostic.location?.page != null &&
    pdfPageNumbers.value.has(diagnostic.location.page)
}

function resolve(diagnostic: BankReviewDiagnostic, origin: HTMLElement | null) {
  const target = diagnosticTarget(diagnostic)
  if (!target) {
    if (diagnostic.location?.page != null) void pdfPages.value?.focusPage(diagnostic.location.page)
    return
  }
  if (target.field === 'source_id' && sourceUnavailable.value) return
  const statement = statements.value.get(target.statement_id)
  if (!statement) return
  const candidate = statement.candidates.find(row => row.id === target.candidate_id)
  if (target.candidate_id && !candidate) return
  edit(statement, candidate, target.field, origin)
}

function cancel() {
  const statementId = draft.value?.statementId
  const origin = revisionOrigin
  revisionOrigin = null
  draft.value = null
  acceptance.value = null
  discardOpen.value = false
  actionError.value = ''
  if (latestLoaded.value) conflict.value = null
  if (statementId) void nextTick(() => {
    const target = origin?.isConnected && !origin.matches(':disabled') ? origin
      : document.getElementById(`bank-import-statement-${statementId}`) ??
        document.getElementById('bank-import-title')
    target?.focus()
  })
}

function useLatest() {
  const selection = selectedRevision.value
  if (!latestLoaded.value || !editable.value || !selection || !draft.value) return
  draft.value = rebaseRevision(draft.value, startRevision(selection.statement, selection.candidate))
  conflict.value = null
}

async function save() {
  const body = request.value
  if (!editsEnabled.value || !body || !selectedRevision.value) return
  await mutate('revise', () => reviseBankImport(props.id, body), 'bankImport.revisionFailed', 'bankImport.saved')
}

async function discard() {
  if (!editsEnabled.value || !discardOpen.value || !preview.value) return
  const body = { expected_review_version: preview.value.review_version }
  await mutate('discard', () => discardBankImport(props.id, body), 'bankImport.discardFailed', 'bankImport.discarded')
}

async function mutate(
  kind: NonNullable<typeof action.value>,
  submit: () => Promise<BankImportPreview>,
  failure: string,
  success = '',
) {
  action.value = kind
  actionError.value = ''
  notice.value = ''
  try {
    preview.value = await submit()
    cancel()
    notice.value = success
  } catch (error) {
    conflict.value = readBankImportConflict(error)
    if (conflict.value) {
      discardOpen.value = false
      acceptance.value = null
      await load()
    } else {
      actionError.value = bankImportErrorKey(error) ?? failure
      if (actionError.value === 'bankImport.pdf.pageNotSuggested') acceptance.value = null
    }
  } finally {
    action.value = null
  }
}

async function retryPdfPage(page: number) {
  const current = preview.value
  const pageStatus = current?.pdf?.pages.find(item => item.page_number === page)?.status
  if (!reviewActionsEnabled.value || acceptance.value || !current || !pageStatus ||
    !isBankPdfPageOutstanding(pageStatus)) return
  const body = { expected_review_version: current.review_version }
  retryingPdfPage.value = page
  try {
    await mutate('retryPdf', () => retryBankPdfPage(props.id, page, body), 'bankImport.pdf.retryFailed')
  } finally {
    retryingPdfPage.value = null
  }
}

function beginPdfAcceptance(page: number) {
  const current = preview.value
  if (!reviewActionsEnabled.value || acceptance.value || !current ||
    !current.pdf?.pages.some(item => item.page_number === page && item.status === 'SUGGESTED')) return
  actionError.value = ''
  notice.value = ''
  acceptance.value = { page, version: current.review_version }
}

async function acceptPdfPage(reason: string) {
  const review = acceptance.value
  if (!reviewActionsEnabled.value || !review || !reason ||
    preview.value?.review_version !== review.version) return
  const body = { expected_review_version: review.version, reason, accept_pdf_pages: [review.page] }
  await mutate('acceptPdf', () => reviseBankImport(props.id, body), 'bankImport.revisionFailed', 'bankImport.saved')
}

function refreshPdf() {
  if (!canRefreshPdf.value) return
  queuedPdfRefreshes = 0
  void load()
}

function showOriginalPage(page: number) {
  if (preview.value?.file.format !== 'PDF' || !Number.isSafeInteger(page) || page < 1) return
  originalPage.value = page
}

function openCsvEditor() {
  if (!editsEnabled.value || draft.value || discardOpen.value) return
  notice.value = ''
  csvOpen.value = true
}

function closeCsvEditor() {
  csvOpen.value = false
  void nextTick(() => document.getElementById('bank-import-open-csv')?.focus())
}

function mappingConfirmed(result: BankCsvConfirmation) {
  preview.value = result.preview
  closeCsvEditor()
  notice.value = 'bankImport.csv.savedReview'
}

async function download() {
  if (!preview.value || downloading.value) return
  downloadError.value = ''
  downloading.value = true
  try {
    await downloadBankImport(preview.value)
  } catch (error) {
    downloadError.value = bankImportErrorKey(error) ?? 'bankImport.downloadFailed'
  } finally {
    downloading.value = false
  }
}

function filePosted(result: BankPostingResult) {
  postingResult.value = result
  notice.value = ''
  if (preview.value?.status !== 'CONFIRMED') void load()
}

onMounted(load)
</script>

<template>
  <div class="bank-import bank-page">
    <header class="bank-page-header">
      <h2 id="bank-import-title" tabindex="-1">{{ preview?.file.filename ?? t('bankImport.previewTitle') }}</h2>
      <BankRouteButton :to="{ name: 'bank-imports' }">{{ t('bankImport.inbox') }}</BankRouteButton>
    </header>

    <p v-if="loading && preview?.file.format !== 'PDF'" role="status">{{ t('bankImport.loadingPreview') }}</p>
    <n-alert v-if="loadError" type="error">
      {{ t(loadError) }}
      <n-button text @click="load">{{ t('common.retry') }}</n-button>
    </n-alert>
    <n-alert v-if="conflict" type="warning">
      {{ t(`bankImport.conflict.${conflict.code}`, {
        version: conflict.current_review_version,
        status: t(`bankImport.status.${conflict.status}`),
      }) }}
      <template v-if="draft">
        {{ t('bankImport.draftKept') }}
        <span v-if="latestLoaded && !selectedRevision && editable">{{ t('bankImport.targetUnavailable') }}</span>
      </template>
      <n-button v-if="latestLoaded && editable && (selectedRevision || !draft)" text @click="draft ? useLatest() : cancel()">
        {{ t(draft ? 'bankImport.useLatest' : 'common.close') }}
      </n-button>
    </n-alert>
    <n-alert v-if="actionError" type="error">{{ t(actionError) }}</n-alert>
    <n-alert v-if="downloadError" type="error">{{ t(downloadError) }}</n-alert>
    <n-alert v-if="notice" type="success">{{ t(notice) }}</n-alert>

    <template v-if="preview">
      <n-card size="small">
        <div class="import-actions">
          <n-tag size="small" :type="statusTag[importStatus ?? preview.status]">
            {{ t(`bankImport.status.${importStatus ?? preview.status}`) }}
          </n-tag>
          <n-button id="bank-import-original" :loading="downloading" @click="download">
            {{ t('bankImport.downloadOriginal') }}
          </n-button>
          <n-button
            v-if="preview.file.format === 'CSV' && editable && !csvOpen"
            id="bank-import-open-csv"
            :type="preview.statements.length ? 'default' : 'primary'"
            :disabled="!editsEnabled || !!draft || discardOpen"
            @click="openCsvEditor"
          >
            {{ t(preview.statements.some(group => group.csv?.mapping_confirmed)
              ? 'bankImport.csv.editMapping' : 'bankImport.csv.openMapping') }}
          </n-button>
          <n-button
            v-if="editable && !discardOpen && !csvOpen"
            id="bank-import-discard"
            :disabled="!reviewActionsEnabled || !!acceptance"
            @click="discardOpen = true"
          >
            {{ t('bankImport.discard') }}
          </n-button>
        </div>
        <dl class="import-facts">
          <div>
            <dt>{{ t('bankImport.uploadSource') }}</dt><dd>{{ sourceName(preview.source_id) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.format') }}</dt><dd>{{ preview.file.format }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.uploadedAt') }}</dt>
            <dd><time :datetime="preview.created_at">{{ new Date(preview.created_at).toLocaleString(locale) }}</time></dd>
          </div>
          <div>
            <dt>{{ t('bankImport.completenessLabel') }}</dt>
            <dd>{{ t(`bankImport.completeness.${preview.completeness}`) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.reviewVersion') }}</dt><dd>{{ preview.review_version }}</dd>
          </div>
        </dl>
        <p v-if="importStatus !== 'CONFIRMED'">{{ t('bankImport.noBalanceEffect') }}</p>
      </n-card>

      <PdfPreviewDialog
        v-if="originalPage !== null"
        :show="true"
        :page="originalPage"
        :src="bankImportOriginalPath(preview.id)"
        :fallback-filename="preview.file.filename"
        @update:show="originalPage = null"
      />

      <BankPdfPages
        v-if="preview.pdf"
        ref="pdfPages"
        :pdf="preview.pdf"
        :editable="editable"
        :actions-disabled="!reviewActionsEnabled"
        :refresh-disabled="!canRefreshPdf"
        :retrying-page="retryingPdfPage"
        :accepting-page="acceptance?.page ?? null"
        :accepting="action === 'acceptPdf'"
        :evidence-location="evidenceLocation"
        :show-value="showValue"
        @original="showOriginalPage"
        @refresh="refreshPdf"
        @retry="retryPdfPage"
        @begin-acceptance="beginPdfAcceptance"
        @cancel-acceptance="cancel"
        @accept="acceptPdfPage"
      />
      <n-alert v-else-if="preview.file.format === 'PDF'" type="info">
        {{ t('bankImport.pdf.noPageData') }}
        <n-button text :disabled="!canRefreshPdf" @click="refreshPdf">{{ t('bankImport.pdf.refresh') }}</n-button>
      </n-alert>

      <n-card v-if="discardOpen" size="small">
        <p>{{ t('bankImport.discardPrompt') }}</p>
        <div class="import-actions import-discard-actions">
          <n-button :disabled="!!action" @click="cancel">{{ t('common.cancel') }}</n-button>
          <n-button id="bank-import-confirm-discard" type="error" :loading="action === 'discard'" @click="discard">
            {{ t('bankImport.discard') }}
          </n-button>
        </div>
      </n-card>

      <n-alert v-if="sourcesFailed && editable && !csvOpen" type="warning">
        {{ t('bankImport.sourcesFailed') }}
        <n-button text @click="loadSources">{{ t('common.retry') }}</n-button>
      </n-alert>

      <n-card v-if="draft" size="small">
        <n-form class="import-form" @submit.prevent="save">
          <h2 id="bank-import-editor" tabindex="-1">
            {{ t(draft.kind === 'statement' ? 'bankImport.editStatement' : 'bankImport.editCandidate') }}
          </h2>
          <p v-if="selectedRevision?.candidate" class="import-form-feedback">
            {{ evidenceLocation(selectedRevision.candidate.source_location) }}
          </p>
          <p v-else-if="selectedRevision?.statement.camt" class="import-form-feedback">
            {{ selectedRevision.statement.account_identifier || evidenceLocation(selectedRevision.statement.source_location) }}
          </p>
          <p v-if="preview.file.format === 'PDF' && draft.kind === 'statement'" class="import-form-feedback">
            {{ t('bankImport.pdf.statementHelp') }}
          </p>
          <n-form-item
            v-for="key in draftFields"
            :key="key"
            :label="t(`bankImport.field.${key}`)"
            :label-props="{ for: `bank-import-field-${key}`, id: `bank-import-field-${key}-label` }"
          >
            <n-select
              v-if="key === 'source_id' && draft.kind === 'statement'"
              :value="draft.values.source_id || null"
              :input-props="{ id: `bank-import-field-${key}` }"
              :options="sourceEditOptions"
              :loading="sourcesLoading"
              :disabled="!!action || sourceUnavailable"
              :placeholder="t('bankImport.sourceUnassigned')"
              filterable
              clearable
              @update:value="draft.values.source_id = $event ?? ''"
            />
            <n-date-picker
              v-else-if="key.endsWith('_date') || key.startsWith('coverage_')"
              :id="`bank-import-field-${key}`"
              :formatted-value="(draft.values as Record<string, string>)[key] || null"
              type="date"
              format="yyyy-MM-dd"
              value-format="yyyy-MM-dd"
              placeholder="YYYY-MM-DD"
              role="group"
              :aria-labelledby="`bank-import-field-${key}-label`"
              :disabled="!!action"
              clearable
              @update:formatted-value="(draft.values as Record<string, string>)[key] = $event ?? ''"
            />
            <n-input
              v-else
              v-model:value="(draft.values as Record<string, string>)[key]"
              :type="key === 'description' ? 'textarea' : 'text'"
              :input-props="{ id: `bank-import-field-${key}` }"
              :placeholder="t('bankImport.unknown')"
              :disabled="!!action"
            />
            <template v-if="latestValue(key) !== null" #feedback>
              {{ t('bankImport.latestValue', { value: latestValue(key) }) }}
            </template>
            <template v-else-if="key === 'opening_balance' || key === 'coverage_start'" #feedback>
              {{ t(`bankImport.guidance.${key}`) }}
            </template>
          </n-form-item>
          <n-form-item :label="t('bankImport.reason')" :label-props="{ for: 'bank-import-reason' }" required>
            <n-input
              v-model:value="draft.reason"
              type="textarea"
              :input-props="{ id: 'bank-import-reason' }"
              :disabled="!!action"
            />
          </n-form-item>
          <div class="import-actions">
            <n-button :disabled="!!action" @click="cancel">{{ t('common.cancel') }}</n-button>
            <n-button
              id="bank-import-save"
              type="primary"
              attr-type="submit"
              :loading="action === 'revise'"
              :disabled="!editsEnabled || !request || !selectedRevision"
            >
              {{ t('common.save') }}
            </n-button>
          </div>
        </n-form>
      </n-card>

      <BankCsvMappingEditor
        v-if="csvOpen"
        :snapshot="preview"
        :editable="editable"
        :source-options="sourceOptions"
        :sources-loading="sourcesLoading"
        :sources-failed="sourcesFailed"
        :evidence-location="evidenceLocation"
        @retry-sources="loadSources"
        @close="closeCsvEditor"
        @refresh="preview = $event"
        @confirmed="mappingConfirmed"
      >
        <template #preview="{ result, canResolve: canResolveMapping, resolve: resolveMapping, disabled, sourceDisabled }">
          <BankImportReviewResults
            :preview="result"
            :source-name="sourceName"
            :evidence-location="evidenceLocation"
            :show-value="showValue"
            :can-resolve="canResolveMapping"
            :revision-disabled="disabled"
            :source-disabled="sourceDisabled"
            @resolve="resolveMapping"
          />
        </template>
      </BankCsvMappingEditor>

      <BankImportConfirmation
        v-if="preview.status !== 'DISCARDED'"
        v-show="!csvOpen"
        :key="preview.id"
        :preview="preview"
        :active="!csvOpen"
        :disabled="!reviewActionsEnabled || !!acceptance"
        :source-name="sourceName"
        :evidence-location="evidenceLocation"
        :show-value="showValue"
        @busy="posting = $event"
        @posted="filePosted"
        @refresh-preview="load"
        @edit="edit"
        @guidance="postingIssues = $event"
      />

      <BankImportReviewResults
        v-if="!csvOpen"
        :preview="preview"
        :source-name="sourceName"
        :evidence-location="evidenceLocation"
        :show-value="showValue"
        :show-revision="editable"
        :revision-disabled="!reviewActionsEnabled || !!acceptance"
        :posting-issues="postingIssues"
        :can-resolve="canResolve"
        :source-disabled="sourceUnavailable"
        @edit="edit"
        @resolve="resolve"
        @original="showOriginalPage"
      />
    </template>
  </div>
</template>

<style scoped src="./bankPage.css"></style>
<style scoped src="./bankImport.css"></style>
<style scoped>
.bank-import {
  grid-template-columns: minmax(0, 1fr);
}
.bank-import > * {
  min-width: 0;
}
</style>
