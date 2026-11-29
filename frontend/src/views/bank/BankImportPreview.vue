<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NFormItem, NInput, NSelect, NTag } from 'naive-ui'
import {
  discardBankImport,
  downloadBankImport,
  readBankImport,
  readBankImportConflict,
  reviseBankImport,
  type BankCandidate,
  type BankImportPreview,
  type BankStatementGroup,
} from '../../api/bank'
import { useTheme } from '../../composables/useTheme'
import BankCamtBalanceEvidence from './BankCamtBalanceEvidence.vue'
import BankCamtEntryEvidence from './BankCamtEntryEvidence.vue'
import BankImportDateObservations from './BankImportDateObservations.vue'
import BankImportDiagnostics from './BankImportDiagnostics.vue'
import { bankImportErrorKey, statusTag, useBankImportPresentation } from './bankImportPresentation'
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
const { theme } = useTheme()
const { sourcesLoading, sourcesFailed, sourceOptions, loadSources, sourceName, evidenceLocation, showValue } =
  useBankImportPresentation()

const preview = ref<BankImportPreview | null>(null)
const loading = ref(false)
const action = ref<'revise' | 'discard' | null>(null)
const downloading = ref(false)
const discardOpen = ref(false)
const draft = ref<RevisionDraft | null>(null)
const loadError = ref('')
const actionError = ref('')
const downloadError = ref('')
const notice = ref('')
const conflict = ref<ReturnType<typeof readBankImportConflict>>(null)
const camtCandidateFields = candidateFields.filter(key => key !== 'amount')

const editable = computed(() => {
  const status = preview.value?.status
  return status === 'PENDING_EXTRACTION' || status === 'NEEDS_REVIEW' || status === 'READY'
})
const editsEnabled = computed(() => editable.value && !loading.value && !action.value && !loadError.value && !conflict.value)
const request = computed(() =>
  draft.value && preview.value ? revisionRequest(draft.value, preview.value.review_version) : null,
)
const selectedRevision = computed(() => {
  const input = draft.value
  const groups = preview.value?.statements
  if (!input || !groups) return null
  const statement = groups.find(item => item.id === input.statementId)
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

function edit(statement: BankStatementGroup, candidate?: BankCandidate) {
  if (!editsEnabled.value || draft.value || discardOpen.value) return
  actionError.value = ''
  notice.value = ''
  draft.value = startRevision(statement, candidate)
  void nextTick(() => document.getElementById('bank-import-editor')?.focus())
}

function cancel() {
  draft.value = null
  discardOpen.value = false
  actionError.value = ''
  if (latestLoaded.value) conflict.value = null
}

function useLatest() {
  const selection = selectedRevision.value
  if (!latestLoaded.value || !editable.value || !selection || !draft.value) return
  draft.value = rebaseRevision(draft.value, startRevision(selection.statement, selection.candidate))
  conflict.value = null
}

async function save() {
  if (!editsEnabled.value || !request.value || !selectedRevision.value) return
  await mutate('revise', request.value)
}

async function discard() {
  if (!editsEnabled.value || !discardOpen.value || !preview.value) return
  await mutate('discard')
}

async function mutate(kind: 'revise' | 'discard', body?: NonNullable<typeof request.value>) {
  if (!preview.value) return
  action.value = kind
  actionError.value = ''
  notice.value = ''
  try {
    preview.value = body
      ? await reviseBankImport(props.id, body)
      : await discardBankImport(props.id, { expected_review_version: preview.value.review_version })
    cancel()
    notice.value = kind === 'revise' ? 'bankImport.saved' : 'bankImport.discarded'
  } catch (error) {
    conflict.value = readBankImportConflict(error)
    if (conflict.value) {
      discardOpen.value = false
      await load()
    } else {
      actionError.value = bankImportErrorKey(error) ??
        (kind === 'revise' ? 'bankImport.revisionFailed' : 'bankImport.discardFailed')
    }
  } finally {
    action.value = null
  }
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

onMounted(load)
</script>

<template>
  <div class="bank-import">
    <header class="import-header">
      <RouterLink :to="{ name: 'bank-imports' }">{{ t('bankImport.inbox') }}</RouterLink>
      <h1>{{ preview?.file.filename ?? t('bankImport.previewTitle') }}</h1>
    </header>

    <p v-if="loading" role="status">{{ t('bankImport.loadingPreview') }}</p>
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
          <n-tag size="small" :type="statusTag[preview.status]">{{ t(`bankImport.status.${preview.status}`) }}</n-tag>
          <n-button id="bank-import-original" :loading="downloading" @click="download">
            {{ t('bankImport.downloadOriginal') }}
          </n-button>
          <n-button
            v-if="editable && !discardOpen"
            id="bank-import-discard"
            :disabled="!editsEnabled || !!draft"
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
        <p v-if="preview.status !== 'CONFIRMED'">{{ t('bankImport.noBalanceEffect') }}</p>
      </n-card>

      <n-card v-if="discardOpen" size="small">
        <p>{{ t('bankImport.discardPrompt') }}</p>
        <div class="import-actions import-discard-actions">
          <n-button :disabled="!!action" @click="cancel">{{ t('common.cancel') }}</n-button>
          <n-button id="bank-import-confirm-discard" type="error" :loading="action === 'discard'" @click="discard">
            {{ t('bankImport.discard') }}
          </n-button>
        </div>
      </n-card>

      <n-card v-if="draft" size="small">
        <form class="import-form" @submit.prevent="save">
          <h2 id="bank-import-editor" tabindex="-1">
            {{ t(draft.kind === 'statement' ? 'bankImport.editStatement' : 'bankImport.editCandidate') }}
          </h2>
          <p v-if="selectedRevision?.candidate" class="import-form-feedback">
            {{ evidenceLocation(selectedRevision.candidate.source_location) }}
          </p>
          <p v-else-if="selectedRevision?.statement.camt" class="import-form-feedback">
            {{ selectedRevision.statement.account_identifier || evidenceLocation(selectedRevision.statement.source_location) }}
          </p>
          <n-alert v-if="sourcesFailed && draft.kind === 'statement'" type="warning" class="import-form-feedback">
            {{ t('bankImport.sourcesFailed') }}
            <n-button text @click="loadSources">{{ t('common.retry') }}</n-button>
          </n-alert>
          <n-form-item
            v-for="key in draftFields"
            :key="key"
            :label="t(`bankImport.field.${key}`)"
            :label-props="{ for: `bank-import-field-${key}` }"
          >
            <n-select
              v-if="key === 'source_id' && draft.kind === 'statement'"
              :value="draft.values.source_id || null"
              :input-props="{ id: `bank-import-field-${key}` }"
              :options="sourceEditOptions"
              :loading="sourcesLoading"
              :disabled="!!action || sourcesLoading || sourcesFailed"
              :placeholder="t('bankImport.sourceUnassigned')"
              filterable
              clearable
              @update:value="draft.values.source_id = $event ?? ''"
            />
            <input
              v-else-if="key.endsWith('_date') || key.startsWith('coverage_')"
              :id="`bank-import-field-${key}`"
              v-model="(draft.values as Record<string, string>)[key]"
              class="import-date-input"
              type="date"
              :style="{ colorScheme: theme ? 'dark' : 'light' }"
              :disabled="!!action"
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
        </form>
      </n-card>

      <BankImportDiagnostics :diagnostics="preview.diagnostics" :evidence-location="evidenceLocation" />
      <p v-if="!preview.statements.length">
        {{ t(preview.file.format === 'CAMT' && preview.status !== 'PENDING_EXTRACTION' && preview.diagnostics.length
          ? 'bankImport.camt.noStatements' : 'bankImport.noStatements') }}
      </p>
      <n-card
        v-for="(statement, index) in preview.statements"
        :key="statement.id"
        :data-statement-id="statement.id"
        size="small"
      >
        <template #header>
          <h2 class="import-statement-title">
            {{ (statement.camt && statement.account_identifier) || t('bankImport.statement', { number: index + 1 }) }}
          </h2>
        </template>
        <dl class="import-facts">
          <div v-for="key in statementFields" :key="key">
            <dt>{{ t(`bankImport.field.${key}`) }}</dt>
            <dd>{{ key === 'source_id' ? sourceName(statement[key]) : showValue(statement[key]) }}</dd>
          </div>
          <div v-if="!statement.camt || !statement.account_identifier">
            <dt>{{ t('bankImport.accountIdentifier') }}</dt><dd>{{ showValue(statement.account_identifier) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.currency') }}</dt><dd>{{ showValue(statement.currency) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.completenessLabel') }}</dt>
            <dd>{{ t(`bankImport.completeness.${statement.completeness}`) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.originalLocation') }}</dt>
            <dd>{{ evidenceLocation(statement.source_location) }}</dd>
          </div>
          <template v-if="statement.camt">
            <div>
              <dt>{{ t('bankImport.camt.version') }}</dt><dd>{{ statement.camt.version }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.camt.statementReference') }}</dt>
              <dd>{{ statement.camt.statement_reference ?? t('bankImport.camt.notReported') }}</dd>
            </div>
            <div>
              <dt>{{ t(statement.extraction_complete === false ? 'bankImport.camt.partialMovement' : 'bankImport.camt.bookedMovement') }}</dt>
              <dd>{{ showValue(statement.camt.booked_movement) }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.camt.balanceCheckLabel') }}</dt>
              <dd>{{ t(`bankImport.camt.balanceCheck.${statement.camt.balance_check}`) }}</dd>
            </div>
          </template>
        </dl>
        <n-button v-if="editable" size="small" :disabled="!editsEnabled || !!draft || discardOpen" @click="edit(statement)">
          {{ t('bankImport.editStatement') }}
        </n-button>
        <BankImportDiagnostics :diagnostics="statement.diagnostics" :evidence-location="evidenceLocation" />
        <BankCamtBalanceEvidence
          v-if="statement.camt"
          :statement="statement.camt"
          :evidence-location="evidenceLocation"
        />
        <h3>{{ t(statement.camt ? 'bankImport.camt.bookedEntries' : 'bankImport.candidates') }}</h3>
        <p v-if="!statement.candidates.length">
          {{ statement.camt
            ? t(statement.extraction_complete ? 'bankImport.camt.noBookedEntries' : 'bankImport.camt.noExtractedEntries')
            : t('bankImport.noCandidates') }}
        </p>
        <div v-else class="import-list">
          <details
            v-for="candidate in statement.candidates"
            :key="candidate.id"
            class="import-candidate"
            :data-candidate-id="candidate.id"
          >
            <summary>
              {{ candidate.camt ? showValue(candidate.booking_date) : evidenceLocation(candidate.source_location) }} ·
              {{ showValue(candidate.amount) }}
              <span v-if="candidate.camt?.currency && candidate.amount !== null">{{ candidate.camt.currency }}</span>
            </summary>
            <dl class="import-facts">
              <div v-for="key in candidate.camt ? camtCandidateFields : candidateFields" :key="key" :data-field="key">
                <dt>{{ t(`bankImport.field.${key}`) }}</dt>
                <dd>{{ showValue(candidate[key]) }}</dd>
              </div>
              <div v-if="candidate.camt">
                <dt>{{ t('bankImport.originalLocation') }}</dt>
                <dd>{{ evidenceLocation(candidate.source_location) }}</dd>
              </div>
            </dl>
            <BankImportDateObservations
              :observations="candidate.date_observations"
              :evidence-location="evidenceLocation"
              :show-value="showValue"
            />
            <BankCamtEntryEvidence
              v-if="candidate.camt"
              :entry="candidate.camt"
              :evidence-location="evidenceLocation"
              :show-value="showValue"
            />
            <n-button
              v-if="editable"
              size="small"
              :disabled="!editsEnabled || !!draft || discardOpen"
              @click="edit(statement, candidate)"
            >
              {{ t('bankImport.editCandidate') }}
            </n-button>
          </details>
        </div>
      </n-card>
    </template>
  </div>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.import-statement-title {
  font: inherit;
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
