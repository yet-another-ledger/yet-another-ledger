<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NCheckbox, NDatePicker, NDynamicTags, NFormItem, NSelect, NTag } from 'naive-ui'
import {
  confirmBankCsvMapping,
  inspectBankCsv,
  previewBankCsvMapping,
  readBankCsvError,
  readBankCsvMapping,
  readBankCsvMappingConflict,
  readBankImport,
  readBankImportConflict,
  suggestBankCsvMapping,
  type BankCsvConfirmation,
  type BankCsvDelimiter,
  type BankCsvInspection,
  type BankCsvMapping,
  type BankCsvPreviewRequest,
  type BankCsvSavedMapping,
  type BankCsvSuggestion,
  type BankEvidenceLocation,
  type BankImportPreview,
  type BankReviewDiagnostic,
} from '../../api/bank'
import BankImportDiagnostics from './BankImportDiagnostics.vue'
import { bankImportErrorKey, statusTag } from './bankImportPresentation'

const props = defineProps<{
  snapshot: BankImportPreview
  editable: boolean
  sourceOptions: { label: string; value: string }[]
  sourcesLoading: boolean
  sourcesFailed: boolean
  evidenceLocation: (location: BankEvidenceLocation | null) => string
}>()
const emit = defineEmits<{
  close: []
  'retry-sources': []
  refresh: [snapshot: BankImportPreview]
  confirmed: [result: BankCsvConfirmation]
}>()
defineSlots<{
  preview: (props: {
    result: BankImportPreview
    canResolve: (diagnostic: BankReviewDiagnostic) => boolean
    resolve: (diagnostic: BankReviewDiagnostic) => void
    disabled: boolean
    sourceDisabled: boolean
  }) => unknown
}>()
const { t } = useI18n()

type Columns = BankCsvMapping['columns']
type MappingDraft = Required<BankCsvMapping> & { columns: Required<Columns> }
type ReviewDraft = {
  source_id: string | null
  coverage_start: string
  coverage_end: string
  mapping: MappingDraft
}
type ReviewField = keyof ReviewDraft

const dateColumns = ['booking_date', 'value_date', 'transaction_date'] as const
const optionalColumns = [
  'direction', ...dateColumns, 'balance_before', 'balance_after',
  'description', 'reference', 'party', 'remittance', 'account_identifier',
] as const
const columnKeys = ['amount', 'currency', ...optionalColumns] as const
const coverageFields = ['coverage_start', 'coverage_end'] as const
const reviewFields = ['source_id', ...coverageFields, 'mapping'] as const
const reviewableDiagnostics = new Set([
  'BANK_CSV_SOURCE_REQUIRED', 'BANK_CSV_COVERAGE_REQUIRED',
  'BANK_CSV_BOOKING_DATE_REQUIRED', 'BANK_CSV_BOUNDARY_REQUIRED',
  'BANK_IMPORT_MISSING_INPUT',
])

function canResolve(diagnostic: BankReviewDiagnostic) {
  const field = diagnostic.missing_field?.field
  return field === 'source_id' || field === 'coverage_start' || field === 'coverage_end'
}

function resolve(diagnostic: BankReviewDiagnostic) {
  if (formDisabled.value || !canResolve(diagnostic)) return
  const field = diagnostic.missing_field?.field
  if (field === 'source_id' && sourceUnavailable.value) return
  const id = field === 'source_id' ? 'bank-import-csv-source' : `bank-import-csv-${field}`
  const control = document.getElementById(id)
  const input = control instanceof HTMLInputElement ? control : control?.querySelector('input')
  input?.focus()
}

function mappingDraft(mapping?: BankCsvMapping | null): MappingDraft {
  return {
    columns: {
      amount: '', currency: '', direction: null,
      booking_date: null, value_date: null, transaction_date: null,
      balance_before: null, balance_after: null, description: null, reference: null,
      account_identifier: null,
      party: null, remittance: null,
      ...mapping?.columns,
    },
    delimiter: mapping?.delimiter ?? ',',
    decimal_separator: mapping?.decimal_separator ?? '.',
    grouping_separator: mapping?.grouping_separator ?? null,
    date_format: mapping?.date_format ?? 'YYYY-MM-DD',
    row_order: mapping?.row_order ?? 'AUTO',
    amount_mode: mapping?.amount_mode ?? 'SIGNED',
    credit_values: [...(mapping?.credit_values ?? ['CREDIT', 'CRDT'])],
    debit_values: [...(mapping?.debit_values ?? ['DEBIT', 'DBIT'])],
  }
}

function confirmedGroup(snapshot: BankImportPreview) {
  return snapshot.statements.find(group => group.csv?.mapping_confirmed)
}

function reviewDraft(snapshot: BankImportPreview, fallback?: MappingDraft): ReviewDraft {
  const group = confirmedGroup(snapshot)
  return {
    source_id: group?.source_id ?? null,
    coverage_start: group?.coverage_start ?? '',
    coverage_end: group?.coverage_end ?? '',
    mapping: mappingDraft(group?.csv?.mapping ?? fallback),
  }
}

function sameValue(left: ReviewDraft[ReviewField], right: ReviewDraft[ReviewField]) {
  return JSON.stringify(left) === JSON.stringify(right)
}

const previous = confirmedGroup(props.snapshot)
const baseline = ref(reviewDraft(props.snapshot))
const initialMapping = ref(mappingDraft())
const mapping = ref(mappingDraft(baseline.value.mapping))
const sourceId = ref(baseline.value.source_id)
const coverage = ref({
  coverage_start: baseline.value.coverage_start,
  coverage_end: baseline.value.coverage_end,
})
const inspection = ref<BankCsvInspection | null>(null)
const savedMapping = ref<BankCsvSavedMapping | null>(null)
const reusedMapping = ref<BankCsvSavedMapping | null>(null)
const suggestion = ref<BankCsvSuggestion | null>(null)
const saveForSource = ref(false)
const loadingMapping = ref(false)
const mappingLoadFailed = ref(false)
const action = ref<'inspect' | 'suggest' | 'preview' | 'confirm' | 'refresh' | null>(null)
const errorAction = ref<NonNullable<typeof action.value> | null>(null)
const actionError = ref('')
const errorDiagnostics = ref<BankReviewDiagnostic[]>([])
const reviewConflict = ref<number | null>(null)
const mappingConflict = ref<number | null>(null)
const conflictingDraft = ref<Partial<ReviewDraft>>({})
const unresolvedFields = computed(() => reviewFields.filter(key => key in conflictingDraft.value))
const inspectedDelimiter = ref<BankCsvDelimiter>()
const confirmRequiresPreview = ref(false)
const dryRun = ref<{ key: string; result: BankImportPreview } | null>(null)
const editorTitle = ref<HTMLElement | null>(null)
const previewTitle = ref<HTMLElement | null>(null)
const confirmationError = ref<HTMLElement | null>(null)

const delimiterOptions = computed(() => [
  { value: ',', label: t('bankImport.csv.delimiter.comma') },
  { value: ';', label: t('bankImport.csv.delimiter.semicolon') },
  { value: '\t', label: t('bankImport.csv.delimiter.tab') },
  { value: '|', label: t('bankImport.csv.delimiter.pipe') },
])
const decimalOptions = ['.', ','].map(value => ({ value, label: value }))
const groupingOptions = computed(() => [
  ...decimalOptions, { value: ' ', label: t('bankImport.csv.delimiter.space') },
])
const dateOptions = ['YYYY-MM-DD', 'DD-MM-YYYY', 'DD/MM/YYYY', 'MM/DD/YYYY', 'YYYY/MM/DD']
  .map(value => ({ value, label: value }))
const rowOptions = computed(() => ['AUTO', 'ASCENDING', 'DESCENDING'].map(value => ({
  value, label: t(`bankImport.csv.order.${value}`),
})))
const amountOptions = computed(() => ['SIGNED', 'DIRECTION'].map(value => ({
  value, label: t(`bankImport.csv.amount.${value}`),
})))

const formDisabled = computed(() =>
  !props.editable || !!action.value || reviewConflict.value !== null || unresolvedFields.value.length > 0,
)
const sourceUnavailable = computed(() => props.sourcesLoading || props.sourcesFailed || loadingMapping.value)
const sourceOptions = computed(() => {
  const id = sourceId.value
  return id && !props.sourceOptions.some(option => option.value === id)
    ? [...props.sourceOptions, { label: id, value: id }]
    : props.sourceOptions
})

const columnsComplete = computed(() => {
  const draft = mapping.value
  const columns = draft.columns
  return !!columns.amount && !!columns.currency && dateColumns.some(key => !!columns[key]) &&
    (draft.amount_mode !== 'DIRECTION' || !!columns.direction)
})
const validation = computed(() => {
  const draft = mapping.value
  const nonDates = columnKeys.filter(key => !dateColumns.some(date => date === key))
    .map(key => draft.columns[key]).filter(value => !!value)
  const mappedDates = dateColumns.map(key => draft.columns[key]).filter(value => !!value)
  if (new Set(nonDates).size !== nonDates.length || mappedDates.some(date => nonDates.includes(date))) {
    return 'bankImport.csv.duplicateColumns'
  }
  if (draft.grouping_separator === draft.decimal_separator) return 'bankImport.csv.sameSeparators'
  const credit = new Set(draft.credit_values.map(value => value.toLowerCase()))
  if (!credit.size || !draft.debit_values.length || draft.debit_values.some(value => credit.has(value.toLowerCase()))) {
    return 'bankImport.csv.invalidDirections'
  }
  if (coverage.value.coverage_start && coverage.value.coverage_end &&
    coverage.value.coverage_start > coverage.value.coverage_end) return 'bankImport.coverageOrder'
  return ''
})
const request = computed<BankCsvPreviewRequest | null>(() =>
  !columnsComplete.value || validation.value ? null : {
    expected_review_version: props.snapshot.review_version,
    mapping: mapping.value,
    ...(sourceId.value === baseline.value.source_id ? {} : { source_id: sourceId.value }),
    ...(coverage.value.coverage_start === baseline.value.coverage_start ? {} : {
      coverage_start: coverage.value.coverage_start || null,
    }),
    ...(coverage.value.coverage_end === baseline.value.coverage_end ? {} : {
      coverage_end: coverage.value.coverage_end || null,
    }),
  },
)
const requestKey = computed(() => JSON.stringify(request.value))
const dryPreview = computed(() => dryRun.value?.key === requestKey.value ? dryRun.value.result : null)
const activeReuse = computed(() => {
  const approved = reusedMapping.value
  return approved?.source_id === sourceId.value && JSON.stringify(mappingDraft(approved.mapping)) === JSON.stringify(mapping.value)
    ? approved
    : null
})
const previewBlocked = computed(() => {
  if (!dryPreview.value) return true
  const diagnostics = [...dryPreview.value.diagnostics, ...dryPreview.value.statements.flatMap(group => group.diagnostics)]
  return diagnostics.some(item => item.severity === 'BLOCKING' && !reviewableDiagnostics.has(item.code))
})
const canPreview = computed(() => !!request.value && !formDisabled.value && mappingConflict.value === null &&
  inspection.value?.delimiter === mapping.value.delimiter)
const canConfirm = computed(() => canPreview.value && !previewBlocked.value && mappingConflict.value === null &&
  !confirmRequiresPreview.value && (!saveForSource.value || !!savedMapping.value))

function isCounterpartyHeader(header: string) {
  const label = header.toLowerCase().replace(/[^a-z]/g, '')
  return /counterparty|tegenrekening|payer|payee|beneficiary/.test(label)
}

function columnOptions(key: keyof Columns) {
  const options = (inspection.value?.headers ?? [])
    .filter(header => key !== 'account_identifier' || !isCounterpartyHeader(header))
    .map(header => ({ value: header, label: header }))
  const selected = mapping.value.columns[key]
  if (selected && !options.some(option => option.value === selected)) {
    options.unshift({ value: selected, label: t('bankImport.csv.missingHeader', { header: selected }) })
  }
  return options
}

function columnLabel(key: keyof Columns) {
  return ['direction', 'currency', 'account_identifier', 'amount', 'party', 'remittance'].includes(key)
    ? t(`bankImport.csv.column.${key}`)
    : t(`bankImport.field.${key}`)
}

function setColumn(key: keyof Columns, value: string | null) {
  switch (key) {
    case 'amount':
    case 'currency':
      mapping.value.columns[key] = value ?? ''
      break
    default:
      mapping.value.columns[key] = value
  }
}

function handleError(error: unknown, fallback: string) {
  const review = readBankImportConflict(error)
  if (review) {
    reviewConflict.value = review.current_review_version
    dryRun.value = null
    void nextTick(() => editorTitle.value?.focus())
    return
  }
  const version = readBankCsvMappingConflict(error)
  if (version !== null) {
    mappingConflict.value = version
    dryRun.value = null
    void nextTick(() => editorTitle.value?.focus())
    return
  }
  const result = readBankCsvError(error)
  errorDiagnostics.value = result?.diagnostics ?? []
  if (result) {
    if (action.value === 'confirm') confirmRequiresPreview.value = true
    actionError.value = result.code === 'BANK_IMPORT_COVERAGE_ORDER'
      ? 'bankImport.coverageOrder'
      : `bankImport.csv.error.${result.code}`
  } else {
    actionError.value = bankImportErrorKey(error) ?? fallback
  }
}

async function run(kind: NonNullable<typeof action.value>, fallback: string, operation: () => Promise<void>) {
  if (action.value) return
  action.value = kind
  actionError.value = ''
  errorAction.value = null
  errorDiagnostics.value = []
  try {
    await operation()
  } catch (error) {
    handleError(error, fallback)
    if (actionError.value) {
      errorAction.value = kind
      if (kind === 'confirm') void nextTick(() => confirmationError.value?.focus())
    }
  } finally {
    action.value = null
  }
}

async function inspect(delimiter?: BankCsvDelimiter) {
  inspectedDelimiter.value = delimiter
  suggestion.value = null
  await run('inspect', 'bankImport.csv.inspectionFailed', async () => {
    const found = await inspectBankCsv(props.snapshot.id, delimiter)
    if (found.review_version !== props.snapshot.review_version) {
      reviewConflict.value = found.review_version
      dryRun.value = null
    }
    inspection.value = found
    if (delimiter === undefined) {
      initialMapping.value = { ...mappingDraft(found.suggestion), delimiter: found.delimiter }
      baseline.value.mapping = mappingDraft(initialMapping.value)
      mapping.value = mappingDraft(initialMapping.value)
    }
  })
}

function changeDelimiter(delimiter: BankCsvDelimiter) {
  mapping.value.delimiter = delimiter
  void inspect(delimiter)
}

function useMapping(approved: BankCsvMapping, saved?: BankCsvSavedMapping) {
  mapping.value = mappingDraft(approved)
  reusedMapping.value = saved ?? null
  dryRun.value = null
  if (inspection.value?.delimiter !== mapping.value.delimiter) void inspect(mapping.value.delimiter)
}

async function loadMapping() {
  if (!sourceId.value || loadingMapping.value) return
  loadingMapping.value = true
  mappingLoadFailed.value = false
  try {
    const latest = await readBankCsvMapping(sourceId.value)
    if (mappingConflict.value !== null && latest.version < mappingConflict.value) {
      mappingLoadFailed.value = true
      return
    }
    savedMapping.value = latest
    if (mappingConflict.value !== null) {
      if (latest.mapping) {
        const draft = mappingDraft(mapping.value)
        const server = mappingDraft(latest.mapping)
        if (!sameValue(draft, server)) conflictingDraft.value.mapping = draft
        useMapping(server, latest)
      } else {
        reusedMapping.value = null
      }
      mappingConflict.value = null
    }
  } catch {
    mappingLoadFailed.value = true
  } finally {
    loadingMapping.value = false
  }
}

function selectSource(id: string | null) {
  sourceId.value = id
  savedMapping.value = null
  reusedMapping.value = null
  saveForSource.value = false
  mappingConflict.value = null
  mappingLoadFailed.value = false
  void loadMapping()
}

function useSavedMapping() {
  const saved = savedMapping.value
  if (saved?.mapping) useMapping(saved.mapping, saved)
}

async function refreshReview() {
  await run('refresh', 'bankImport.previewFailed', async () => {
    const latest = await readBankImport(props.snapshot.id)
    if (reviewConflict.value !== null && latest.review_version < reviewConflict.value) {
      actionError.value = 'bankImport.previewFailed'
      return
    }
    const draft = {
      ...coverage.value,
      source_id: sourceId.value,
      mapping: mappingDraft(mapping.value),
    }
    const server = reviewDraft(latest, initialMapping.value)
    const next = { ...server }
    const conflicts: Partial<ReviewDraft> = {}
    function rebase<K extends ReviewField>(field: K) {
      const unresolved = conflictingDraft.value[field]
      if (unresolved !== undefined) {
        if (!sameValue(unresolved, server[field])) conflicts[field] = unresolved
        return
      }
      if (sameValue(draft[field], baseline.value[field])) return
      if (sameValue(server[field], baseline.value[field])) {
        next[field] = draft[field]
      } else if (!sameValue(draft[field], server[field])) {
        conflicts[field] = draft[field]
      }
    }
    reviewFields.forEach(rebase)
    baseline.value = server
    conflictingDraft.value = conflicts
    mapping.value = mappingDraft(next.mapping)
    coverage.value = { coverage_start: next.coverage_start, coverage_end: next.coverage_end }
    if (next.source_id !== sourceId.value) {
      selectSource(next.source_id)
    } else {
      reusedMapping.value = null
      saveForSource.value = false
    }
    reviewConflict.value = null
    emit('refresh', latest)
  })
  if (reviewConflict.value === null && inspection.value?.delimiter !== mapping.value.delimiter) {
    await inspect(mapping.value.delimiter)
  }
}

function resolveConflict(field: ReviewField, keepDraft: boolean) {
  if (keepDraft) {
    if (field === 'source_id') selectSource(conflictingDraft.value.source_id ?? null)
    else if (field === 'mapping') {
      const draft = conflictingDraft.value.mapping
      if (draft) useMapping(draft)
    } else coverage.value[field] = conflictingDraft.value[field] ?? ''
  }
  delete conflictingDraft.value[field]
}

function askModel() {
  suggestion.value = null
  return run('suggest', 'bankImport.csv.suggestionFailed', async () => {
    suggestion.value = await suggestBankCsvMapping(props.snapshot.id, {
      expected_review_version: props.snapshot.review_version,
      delimiter: mapping.value.delimiter,
    })
  })
}

async function preview() {
  const body = request.value
  if (!canPreview.value || !body) return
  dryRun.value = null
  const key = requestKey.value
  await run('preview', 'bankImport.csv.previewFailed', async () => {
    dryRun.value = { key, result: await previewBankCsvMapping(props.snapshot.id, body) }
    confirmRequiresPreview.value = false
    void nextTick(() => previewTitle.value?.focus())
  })
}

async function confirm() {
  if (!canConfirm.value || !request.value) return
  const version = saveForSource.value ? savedMapping.value?.version : activeReuse.value?.version
  const body = {
    ...request.value,
    save_for_source: saveForSource.value,
    ...(version === undefined ? {} : { expected_mapping_version: version }),
  }
  await run('confirm', 'bankImport.csv.confirmFailed', async () => {
    emit('confirmed', await confirmBankCsvMapping(props.snapshot.id, body))
  })
}

onMounted(() => {
  editorTitle.value?.focus()
  void inspect(previous ? mapping.value.delimiter : undefined)
  if (sourceId.value) void loadMapping()
})
</script>

<template>
  <section class="csv-editor import-list" aria-labelledby="bank-import-csv-editor">
    <n-card size="small">
      <template #header>
        <h2 id="bank-import-csv-editor" ref="editorTitle" tabindex="-1">{{ t('bankImport.csv.editor') }}</h2>
      </template>
      <form class="csv-form" @submit.prevent="preview">
        <n-alert v-if="reviewConflict !== null" type="warning">
          {{ t('bankImport.csv.staleReview', { version: reviewConflict }) }}
          <n-button id="bank-import-csv-refresh-review" text :disabled="!!action || loadingMapping" @click="refreshReview">
            {{ t('bankImport.csv.refreshReview') }}
          </n-button>
        </n-alert>
        <n-alert v-if="editable && unresolvedFields.length" type="warning">
          <p>{{ t('bankImport.csv.resolveConflicts') }}</p>
          <div v-for="field in unresolvedFields" :key="field" class="import-actions">
            <strong>{{ t(field === 'mapping' ? 'bankImport.csv.interpretation' : `bankImport.field.${field}`) }}</strong>
            <n-button
              :id="`bank-import-csv-keep-latest-${field}`"
              size="small"
              :disabled="!!action || loadingMapping || reviewConflict !== null"
              @click="resolveConflict(field, false)"
            >
              {{ t('bankImport.csv.keepLatest') }}
            </n-button>
            <n-button
              :id="`bank-import-csv-reapply-draft-${field}`"
              size="small"
              :disabled="!!action || loadingMapping || reviewConflict !== null"
              @click="resolveConflict(field, true)"
            >
              {{ t('bankImport.csv.reapplyDraft') }}
            </n-button>
          </div>
        </n-alert>
        <n-alert v-if="!editable" type="warning">{{ t('bankImport.csv.readOnly') }}</n-alert>
        <template v-if="errorAction !== 'confirm'">
          <n-alert v-if="actionError" type="error">{{ t(actionError) }}</n-alert>
          <BankImportDiagnostics :diagnostics="errorDiagnostics" :evidence-location="evidenceLocation" />
        </template>

        <section class="csv-section" aria-labelledby="bank-import-csv-context">
          <h3 id="bank-import-csv-context">{{ t('bankImport.csv.context') }}</h3>
          <p>{{ t('bankImport.csv.contextHelp') }}</p>
          <n-alert v-if="!dryPreview && (!sourceId || !coverage.coverage_start || !coverage.coverage_end)" type="warning">
            <p v-if="!sourceId">{{ t('bankImport.csv.sourceMissing') }}</p>
            <p v-if="!coverage.coverage_start || !coverage.coverage_end">{{ t('bankImport.csv.coverageMissing') }}</p>
          </n-alert>
          <n-alert v-if="sourcesFailed" type="warning">
            {{ t('bankImport.sourcesFailed') }}
            <n-button text :disabled="formDisabled" @click="emit('retry-sources')">{{ t('common.retry') }}</n-button>
          </n-alert>
          <n-form-item :label="t('bankImport.field.source_id')" :label-props="{ for: 'bank-import-csv-source' }">
            <n-select
              id="bank-import-csv-source-select"
              :value="sourceId"
              :options="sourceOptions"
              :input-props="{ id: 'bank-import-csv-source' }"
              :disabled="formDisabled || sourceUnavailable"
              :loading="sourcesLoading"
              :placeholder="t('bankImport.sourceUnassigned')"
              filterable
              clearable
              @update:value="selectSource"
            />
          </n-form-item>
          <p v-if="loadingMapping" role="status">{{ t('bankImport.csv.loadingMapping') }}</p>
          <n-alert v-if="mappingConflict !== null || mappingLoadFailed" type="warning">
            {{ mappingConflict !== null
              ? t('bankImport.csv.staleMapping', { version: mappingConflict })
              : t('bankImport.csv.mappingLoadFailed') }}
            <n-button
              id="bank-import-csv-refresh-mapping"
              text
              :disabled="formDisabled || loadingMapping"
              @click="loadMapping"
            >
              {{ t(mappingConflict === null ? 'common.retry' : 'bankImport.csv.reloadMapping') }}
            </n-button>
          </n-alert>
          <div v-if="savedMapping?.mapping && mappingConflict === null" class="import-actions">
            <p>{{ t('bankImport.csv.approvedMapping') }} · {{ t('bankImport.csv.mappingVersion', { version: savedMapping.version }) }}</p>
            <n-button id="bank-import-csv-use-saved" :disabled="formDisabled" @click="useSavedMapping">
              {{ t('bankImport.csv.useSaved') }}
            </n-button>
            <n-tag v-if="activeReuse" type="success" size="small">{{ t('bankImport.csv.usingSaved') }}</n-tag>
          </div>
          <div class="csv-grid">
            <n-form-item
              v-for="field in coverageFields"
              :key="field"
              :label="t(`bankImport.field.${field}`)"
              :label-props="{ id: `bank-import-csv-${field}-label` }"
            >
              <n-date-picker
                :id="`bank-import-csv-${field}`"
                :formatted-value="coverage[field] || null"
                type="date"
                format="yyyy-MM-dd"
                value-format="yyyy-MM-dd"
                placeholder="YYYY-MM-DD"
                role="group"
                :aria-labelledby="`bank-import-csv-${field}-label`"
                class="csv-coverage-picker"
                :disabled="formDisabled"
                clearable
                @update:formatted-value="coverage[field] = $event ?? ''"
              />
            </n-form-item>
          </div>
        </section>

        <section class="csv-section" aria-labelledby="bank-import-csv-columns">
          <h3 id="bank-import-csv-columns">{{ t('bankImport.csv.columns') }}</h3>
          <p>{{ t('bankImport.csv.datesHelp') }}</p>
          <p>{{ t('bankImport.csv.accountHelp') }}</p>
          <n-form-item :label="t('bankImport.csv.delimiterLabel')" :label-props="{ for: 'bank-import-csv-delimiter' }">
            <n-select
              :value="mapping.delimiter"
              :options="delimiterOptions"
              :input-props="{ id: 'bank-import-csv-delimiter' }"
              :disabled="formDisabled"
              :loading="action === 'inspect'"
              @update:value="changeDelimiter"
            />
          </n-form-item>
          <n-button
            v-if="inspection?.delimiter !== mapping.delimiter && action !== 'inspect'"
            :disabled="formDisabled"
            @click="inspect(inspectedDelimiter)"
          >
            {{ t('bankImport.csv.retryHeaders') }}
          </n-button>
          <BankImportDiagnostics :diagnostics="inspection?.diagnostics ?? []" :evidence-location="evidenceLocation" />
          <template v-if="inspection?.delimiter === mapping.delimiter">
            <p v-if="inspection.ai_available">
              {{ t('bankImport.csv.modelScope', { headers: inspection.ai_headers.join(', ') }) }}
            </p>
            <p v-else>{{ t('bankImport.csv.suggestion.UNAVAILABLE') }}</p>
            <div class="import-actions">
              <n-button
                v-if="inspection.suggestion"
                id="bank-import-csv-use-suggestion"
                :disabled="formDisabled"
                @click="useMapping(inspection.suggestion)"
              >
                {{ t('bankImport.csv.useSuggestion') }}
              </n-button>
              <p v-else>{{ t('bankImport.csv.noSuggestion') }}</p>
              <n-button
                v-if="inspection.ai_available"
                id="bank-import-csv-ask-model"
                :loading="action === 'suggest'"
                :disabled="formDisabled || reviewConflict !== null"
                @click="askModel"
              >
                {{ t('bankImport.csv.askModel') }}
              </n-button>
              <n-button
                v-if="suggestion?.mapping"
                id="bank-import-csv-use-model"
                :disabled="formDisabled"
                @click="useMapping(suggestion.mapping)"
              >
                {{ t('bankImport.csv.useModelSuggestion') }}
              </n-button>
            </div>
            <p v-if="suggestion" role="status">{{ t(`bankImport.csv.suggestion.${suggestion.status}`) }}</p>
          </template>
          <div class="csv-grid">
            <n-form-item
              v-for="key in columnKeys"
              :key="key"
              :label="columnLabel(key)"
              :label-props="{ for: `bank-import-csv-column-${key}` }"
              :required="key === 'amount' || key === 'currency' || (key === 'direction' && mapping.amount_mode === 'DIRECTION')"
            >
              <n-select
                :id="`bank-import-csv-column-select-${key}`"
                :value="mapping.columns[key] || null"
                :options="columnOptions(key)"
                :input-props="{ id: `bank-import-csv-column-${key}` }"
                :disabled="formDisabled"
                :placeholder="t('bankImport.csv.unmapped')"
                filterable
                clearable
                @update:value="setColumn(key, $event)"
              />
            </n-form-item>
          </div>
        </section>

        <section class="csv-section" aria-labelledby="bank-import-csv-formats">
          <h3 id="bank-import-csv-formats">{{ t('bankImport.csv.formats') }}</h3>
          <div class="csv-grid">
            <n-form-item :label="t('bankImport.csv.dateFormat')" :label-props="{ for: 'bank-import-csv-date-format' }">
              <n-select v-model:value="mapping.date_format" :input-props="{ id: 'bank-import-csv-date-format' }" :options="dateOptions" :disabled="formDisabled" />
            </n-form-item>
            <n-form-item :label="t('bankImport.csv.orderLabel')" :label-props="{ for: 'bank-import-csv-order' }">
              <n-select v-model:value="mapping.row_order" :input-props="{ id: 'bank-import-csv-order' }" :options="rowOptions" :disabled="formDisabled" />
            </n-form-item>
            <n-form-item :label="t('bankImport.csv.decimal')" :label-props="{ for: 'bank-import-csv-decimal' }">
              <n-select v-model:value="mapping.decimal_separator" :input-props="{ id: 'bank-import-csv-decimal' }" :options="decimalOptions" :disabled="formDisabled" />
            </n-form-item>
            <n-form-item :label="t('bankImport.csv.grouping')" :label-props="{ for: 'bank-import-csv-grouping' }">
              <n-select v-model:value="mapping.grouping_separator" :input-props="{ id: 'bank-import-csv-grouping' }" :options="groupingOptions" :placeholder="t('bankImport.csv.noGrouping')" :disabled="formDisabled" clearable />
            </n-form-item>
            <n-form-item :label="t('bankImport.csv.amountLabel')" :label-props="{ for: 'bank-import-csv-amount-mode' }">
              <n-select v-model:value="mapping.amount_mode" :input-props="{ id: 'bank-import-csv-amount-mode' }" :options="amountOptions" :disabled="formDisabled" />
            </n-form-item>
          </div>
          <div v-if="mapping.columns.direction || mapping.amount_mode === 'DIRECTION'" class="csv-grid">
            <n-form-item :label="t('bankImport.csv.creditValues')">
              <n-dynamic-tags v-model:value="mapping.credit_values" :max="20" :disabled="formDisabled" />
            </n-form-item>
            <n-form-item :label="t('bankImport.csv.debitValues')">
              <n-dynamic-tags v-model:value="mapping.debit_values" :max="20" :disabled="formDisabled" />
            </n-form-item>
          </div>
        </section>
        <p v-if="!columnsComplete">{{ t('bankImport.csv.columnsRequired') }}</p>
        <n-alert v-if="validation" type="warning">{{ t(validation) }}</n-alert>
        <div class="import-actions">
          <n-button :disabled="!!action" @click="emit('close')">{{ t('common.cancel') }}</n-button>
          <n-button
            id="bank-import-csv-dry-preview"
            type="primary"
            attr-type="submit"
            :disabled="!canPreview"
            :loading="action === 'preview'"
          >
            {{ t('bankImport.csv.dryPreview') }}
          </n-button>
        </div>
      </form>
    </n-card>

    <template v-if="dryPreview">
      <div class="import-actions">
        <h3 ref="previewTitle" tabindex="-1">{{ t('bankImport.csv.dryTitle') }}</h3>
        <n-tag size="small" :type="statusTag[dryPreview.status]">{{ t(`bankImport.status.${dryPreview.status}`) }}</n-tag>
      </div>
      <slot name="preview" :result="dryPreview" :can-resolve="canResolve" :resolve="resolve" :disabled="formDisabled"
        :source-disabled="sourceUnavailable" />
      <n-card class="csv-confirm" size="small">
        <p>{{ t(previewBlocked ? 'bankImport.csv.fixErrors' : 'bankImport.csv.confirmHelp') }}</p>
        <n-checkbox
          v-if="sourceId"
          id="bank-import-csv-save-for-source"
          v-model:checked="saveForSource"
          :disabled="formDisabled || loadingMapping || !savedMapping || mappingConflict !== null"
        >
          {{ t('bankImport.csv.saveForSource') }}
        </n-checkbox>
        <div v-if="actionError && errorAction === 'confirm'" ref="confirmationError" tabindex="-1">
          <n-alert type="error">{{ t(actionError) }}</n-alert>
          <BankImportDiagnostics :diagnostics="errorDiagnostics" :evidence-location="evidenceLocation" />
        </div>
        <n-button
          id="bank-import-csv-confirm"
          type="primary"
          :disabled="!canConfirm"
          :loading="action === 'confirm'"
          @click="confirm"
        >
          {{ t('bankImport.csv.confirm') }}
        </n-button>
      </n-card>
    </template>
  </section>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.csv-editor h2,
.csv-editor h3 {
  margin: 0;
}
.csv-form,
.csv-section,
.csv-confirm :deep(.n-card__content) {
  display: grid;
  gap: 0.75rem;
  min-width: 0;
}
.csv-section + .csv-section {
  border-top: 1px solid var(--n-border-color);
  padding-top: 0.75rem;
}
.csv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(14rem, 100%), 1fr));
  gap: 0 1rem;
}
.csv-coverage-picker {
  width: 100%;
}
.csv-confirm :deep(.n-card__content) {
  justify-items: start;
}
</style>
