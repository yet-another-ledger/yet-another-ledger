<script setup lang="ts">
import { computed, h, nextTick, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import {
  dateEnUS, dateZhCN, enUS, NAlert, NButton, NCard, NConfigProvider, NDatePicker,
  NForm, NFormItem, NInput, NSelect, NTag, zhCN, type SelectOption,
} from 'naive-ui'
import {
  changeBankEntryReview, readBankReviewConflict, type BankEntry, type BankReviewCommand,
  type BankReviewConflictCode, type BankReviewDetail, type BankReviewHistory,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import { ApiError } from '../../api/http'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { formatDate } from '../../utils/date'
import BankDecisionFeedback from './BankDecisionFeedback.vue'
import { useBankObservationPresentation } from './bankImportPresentation'

const props = defineProps<{
  entry: BankReviewDetail
  entryLabel: (entry: BankEntry) => string
  blocked: boolean
  loading: boolean
  loadFailed: boolean
}>()
const emit = defineEmits<{
  saved: [history: BankReviewHistory]
  refresh: [version?: number]
  guard: [blocked: boolean]
  related: [id: string]
}>()
const { t, locale } = useI18n()
const { evidenceLocation } = useBankObservationPresentation()
const chinese = computed(() => locale.value.toLowerCase().startsWith('zh'))
type Action = BankReviewCommand['action']
type Draft = { action: Action; reason: string; date: string | null; original: string | null; related: string[] }
const draft = ref<Draft | null>(null)
const saving = ref(false)
const saved = ref(false)
const stale = ref(false)
const conflict = ref<BankReviewConflictCode>()
const closed = ref<ClosedBookYearConflict | null>(null)
const errorKey = ref<string | null>(null)
const heading = ref<HTMLElement | null>(null)
const state = computed(() => props.entry.review?.current)
const versionAtStart = ref(0)
const related = computed(() => props.entry.related_entries ?? [])
const riskIds = computed(() => new Set(props.entry.risk_groups?.flatMap(group => group.related_entry_ids ?? [])))
const candidateRows = computed(() => related.value.filter(row => riskIds.value.has(row.id)))
const options = computed(() => related.value.map(row => ({
  value: row.id,
  label: [
    props.entryLabel(row), row.reference && t('bankReview.reference', { value: row.reference }),
    row.location && evidenceLocation(row.location), t('bankReview.entryId', { id: row.id }),
  ].filter(Boolean).join(' · '),
})))
const labels = computed(() => new Map(options.value.map(option => [option.value, option.label])))
const reversalOptions = computed(() => options.value
  .filter(option => props.entry.reversal_candidate_ids?.includes(option.value)))
const documentOptions = computed(() => options.value.filter(({ value }) => riskIds.value.has(value) ||
  state.value?.reversal_entry_id === value || state.value?.document_related_entry_ids.includes(value)))
const reasons = computed(() => props.entry.reasons.filter(reason =>
  !props.entry.risk_groups?.some(group => group.reason === reason)))
const currentEvidence = computed(() => !props.loading && !props.loadFailed)
const actions = computed<Action[]>(() => props.entry.review_actions ?? [])
const validAction = computed(() => !!draft.value && actions.value.includes(draft.value.action))
const canSave = computed(() =>
  !!draft.value?.reason.trim() && validAction.value && !props.blocked && !props.loading &&
  !props.loadFailed && !saving.value && !stale.value &&
  (draft.value.action !== 'record_reversal' || reversalOptions.value.some(option => option.value === draft.value?.original)),
)
watch(() => props.entry.review_version, version => {
  if (draft.value && !saving.value && version !== versionAtStart.value) stale.value = true
})
watch([draft, saving], () => emit('guard', !!draft.value || saving.value), { flush: 'sync' })

function renderOptionLabel(option: SelectOption) {
  return h('span', { style: { whiteSpace: 'normal', overflowWrap: 'anywhere' } }, String(option.label))
}

function openRelated(id: string) {
  if (!props.blocked && !draft.value && !props.loading) emit('related', id)
}

function clearFeedback() {
  errorKey.value = null
  conflict.value = undefined
  closed.value = null
  stale.value = false
}

function start(action: Action) {
  clearFeedback()
  saved.value = false
  versionAtStart.value = props.entry.review_version ?? 0
  draft.value = { action, reason: '', date: null, original: state.value?.reversal_entry_id ?? null, related: [] }
  void nextTick(() => document.getElementById('bank-queue-reason')?.focus())
}

function cancel() {
  draft.value = null
  clearFeedback()
  void nextTick(() => heading.value?.focus())
}

function acceptLatest() {
  if (props.loading || props.loadFailed) return
  versionAtStart.value = props.entry.review_version ?? 0
  clearFeedback()
}

async function save() {
  const input = draft.value
  if (!input || !canSave.value) return
  saving.value = true
  clearFeedback()
  const common = { reason: input.reason, expected_version: versionAtStart.value }
  try {
    let command: BankReviewCommand
    switch (input.action) {
      case 'defer': command = { ...common, action: input.action, review_date: input.date }; break
      case 'record_reversal': command = { ...common, action: input.action, original_entry_id: input.original! }; break
      case 'require_document': command = { ...common, action: input.action, related_entry_ids: input.related }; break
      default: command = { ...common, action: input.action }
    }
    const result = await changeBankEntryReview(props.entry.id, command)
    draft.value = null
    saved.value = true
    emit('saved', result)
    void nextTick(() => heading.value?.focus())
  } catch (error) {
    const latest = readBankReviewConflict(error)
    conflict.value = latest?.code
    closed.value = readClosedBookYearConflict(error)
    if (latest) {
      stale.value = true
      emit('refresh', latest.current_version)
    } else if (!closed.value) {
      errorKey.value = error instanceof ApiError && error.status === 422
        ? 'bankDecision.invalidInput' : 'bankDecision.saveFailed'
    }
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <n-config-provider abstract :locale="chinese ? zhCN : enUS" :date-locale="chinese ? dateZhCN : dateEnUS">
    <section class="bank-decision-stack" aria-labelledby="bank-queue-heading">
      <h4 id="bank-queue-heading" ref="heading" tabindex="-1">{{ t('bankReview.title') }}</h4>
      <div v-if="currentEvidence" class="bank-decision-actions">
        <n-tag v-if="state?.deferred" type="warning">{{ t('bankWorklist.views.deferred') }}</n-tag>
        <n-tag v-if="state?.document_follow_up" type="warning">{{ t('bankWorklist.reasons.document_follow_up') }}</n-tag>
        <n-tag v-if="entry.close_severity" :type="entry.close_severity === 'blocker' ? 'error' : 'info'">
          {{ t(`bankWorklist.severity.${entry.close_severity}`) }}
        </n-tag>
      </div>
      <p v-if="state?.review_date">{{ t('bankReview.reviewOn', { date: formatDate(state.review_date) }) }}</p>
      <p v-if="currentEvidence && state?.deferred">{{ t('bankReview.closeImpact') }}</p>
      <p v-if="currentEvidence && state?.document_follow_up">{{ t('bankReview.documentImpact') }}</p>
      <p v-if="state?.reversal_explanation">
        {{ t('bankReview.reversalReason', { reason: state.reversal_explanation }) }}
      </p>
      <template v-if="state?.reversal_entry_id">
        <p>{{ t('bankReview.originalDebit') }}</p>
        <n-button text class="bank-related-action" :disabled="blocked || !!draft || loading"
          @click="openRelated(state.reversal_entry_id)">{{ labels.get(state.reversal_entry_id) ?? state.reversal_entry_id }}</n-button>
      </template>
      <template v-if="state?.document_follow_up && state.document_related_entry_ids.length">
        <p>{{ t('bankReview.documentEntries') }}</p>
        <ul class="bank-decision-history">
          <li v-for="id in state.document_related_entry_ids" :key="id">
            <n-button text class="bank-related-action" :disabled="blocked || !!draft || loading"
              @click="openRelated(id)">{{ labels.get(id) ?? id }}</n-button>
          </li>
        </ul>
      </template>
      <BookYearClosedAlert v-if="entry.review_closed_year && !closed" :conflict="entry.review_closed_year" />
      <n-alert v-if="saved" type="success" role="status">{{ t('bankReview.saved') }}</n-alert>
      <BankDecisionFeedback v-if="draft" :loading="false" :load-failed="loadFailed"
        :error-key="errorKey" :conflict-code="conflict" :closed-year-conflict="closed"
        :review-changed="stale && !conflict" :can-review-latest="stale && !loading && !loadFailed"
        @retry="$emit('refresh')" @accept-latest="acceptLatest" />
      <div v-if="!draft" class="bank-decision-actions">
        <n-button v-for="action in actions" :key="action" :disabled="blocked || loading || loadFailed" @click="start(action)">
          {{ t(`bankReview.action.${action}`) }}
        </n-button>
      </div>
      <n-form v-else class="bank-decision-stack bank-decision-form" @submit.prevent="save">
        <n-form-item :label="t('bankDecision.reason')" :label-props="{ for: 'bank-queue-reason' }" required>
          <n-input v-model:value="draft.reason" type="textarea" :disabled="saving"
            :input-props="{ id: 'bank-queue-reason', required: true }" />
        </n-form-item>
        <n-form-item v-if="draft.action === 'defer'" :label="t('bankReview.reviewDate')"
          :label-props="{ id: 'bank-queue-date-label' }">
          <n-date-picker v-model:formatted-value="draft.date" type="date" format="yyyy-MM-dd"
            value-format="yyyy-MM-dd" clearable :disabled="saving"
            role="group" :aria-label="t('bankReview.reviewDate')" />
        </n-form-item>
        <n-form-item v-if="draft.action === 'record_reversal'" :label="t('bankReview.originalDebit')"
          :label-props="{ for: 'bank-queue-debit' }" required>
          <n-select v-model:value="draft.original" filterable :options="reversalOptions" :disabled="saving"
            :render-label="renderOptionLabel" :virtual-scroll="false"
            :input-props="{ id: 'bank-queue-debit' }" />
        </n-form-item>
        <n-form-item v-if="draft.action === 'require_document' && documentOptions.length" :label="t('bankReview.documentEntries')"
          :label-props="{ for: 'bank-queue-doc-related' }">
          <n-select v-model:value="draft.related" multiple filterable :disabled="saving"
            :options="documentOptions" :render-label="renderOptionLabel" :virtual-scroll="false"
            :input-props="{ id: 'bank-queue-doc-related' }" />
        </n-form-item>
        <p v-if="!validAction" role="status">{{ t('bankDecision.targetChanged') }}</p>
        <div class="bank-decision-actions">
          <n-button :disabled="saving" @click="cancel">{{ t('common.cancel') }}</n-button>
          <n-button type="primary" attr-type="submit" :loading="saving" :disabled="!canSave">
            {{ t(`bankReview.action.${draft.action}`) }}
          </n-button>
        </div>
      </n-form>
      <ul v-if="currentEvidence && reasons.length" class="bank-decision-history">
        <li v-for="reason in reasons" :key="reason">{{ t(`bankWorklist.reasons.${reason}`) }}</li>
      </ul>
      <n-card v-for="group in entry.risk_groups" :key="group.reason" size="small">
        <div class="bank-decision-stack">
          <h4>{{ t(`bankWorklist.reasons.${group.reason}`) }}</h4>
          <p v-if="group.signed_total != null">{{ t('bankWorklist.total', { total: group.signed_total }) }}</p>
          <ul v-if="group.related_entry_ids?.length" class="bank-decision-history">
            <li v-for="id in group.related_entry_ids" :key="id">{{ labels.get(id) }}</li>
          </ul>
        </div>
      </n-card>
      <n-card v-if="candidateRows.length" size="small">
        <section class="bank-decision-stack" aria-labelledby="bank-queue-related">
          <h4 id="bank-queue-related">{{ t('bankReview.automaticCandidates') }}</h4>
          <ul class="bank-decision-history">
            <li v-for="row in candidateRows" :key="row.id">
              <n-button text class="bank-related-action" :disabled="blocked || !!draft || loading"
                @click="openRelated(row.id)">{{ labels.get(row.id) }}</n-button>
            </li>
          </ul>
        </section>
      </n-card>
      <section v-if="entry.review?.history?.length" class="bank-decision-stack" aria-labelledby="bank-queue-history">
        <h4 id="bank-queue-history">{{ t('bankReview.history') }}</h4>
        <ol class="bank-decision-history">
          <li v-for="revision in entry.review.history" :key="revision.version">
            <p>{{ t(`bankReview.past.${revision.action}`) }} · {{ t('bankDecision.version', { version: revision.version }) }}
              · <time :datetime="revision.changed_at">{{ revision.changed_at }}</time></p>
            <p>{{ t('bankDecision.actor', { id: revision.actor_id }) }}</p>
            <p>{{ t('bankDecision.auditReason', { reason: revision.reason }) }}</p>
            <p v-if="revision.reversal_entry_id">
              {{ t('bankReview.originalDebit') }}
              <n-button text class="bank-related-action" :disabled="blocked || !!draft || loading"
                @click="openRelated(revision.reversal_entry_id)">
                {{ labels.get(revision.reversal_entry_id) ?? revision.reversal_entry_id }}
              </n-button>
            </p>
            <template v-if="revision.document_related_entry_ids.length">
              <p>{{ t('bankReview.documentEntries') }}</p>
              <ul>
                <li v-for="id in revision.document_related_entry_ids" :key="id">
                  <n-button text class="bank-related-action" :disabled="blocked || !!draft || loading"
                    @click="openRelated(id)">{{ labels.get(id) ?? id }}</n-button>
                </li>
              </ul>
            </template>
          </li>
        </ol>
      </section>
    </section>
  </n-config-provider>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>

<style scoped>
.bank-decision-history {
  overflow-wrap: anywhere;
}
.bank-related-action {
  white-space: normal;
  max-width: 100%;
  height: auto;
  text-align: start;
  overflow-wrap: anywhere;
}
.bank-related-action :deep(.n-button__content) {
  display: block;
}
</style>
