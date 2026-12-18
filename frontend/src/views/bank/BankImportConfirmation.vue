<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NFormItem, NInput, NTag } from 'naive-ui'
import {
  confirmBankImport,
  previewBankPostingPlan,
  readBankLedger,
  readBankPostingConflict,
  readBankPostingPlan,
  type BankCandidate,
  type BankEvidenceLocation,
  type BankImportPreview,
  type BankLedger,
  type BankPostingDecision,
  type BankPostingGroup,
  type BankPostingIssue,
  type BankPostingOverlap,
  type BankPostingPlan,
  type BankPostingRequest,
  type BankPostingResult,
  type BankStatementGroup,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { bankEntryLink } from '../../components/reports/bookYearNavigation'
import BankPostingObservation from './BankPostingObservation.vue'
import BankPostingOverlapReview from './BankPostingOverlapReview.vue'
import BankRouteButton from '../../components/RouteButton.vue'
import { overlapChoices, overlapEvidence, postingDecision, selectedChoice, type PostingDraft } from './bankPostingReview'
import { sharedDiagnostics, type LinkedPostingIssues } from './bankImportDiagnostics'

const props = defineProps<{
  preview: BankImportPreview
  active: boolean
  disabled: boolean
  sourceName: (id: string | null) => string
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const emit = defineEmits<{
  busy: [value: boolean]
  posted: [result: BankPostingResult]
  refreshPreview: []
  edit: [statement: BankStatementGroup, candidate?: BankCandidate]
  guidance: [linked: LinkedPostingIssues]
}>()
const { t, locale } = useI18n()
const plan = ref<BankPostingPlan | null>(null)
const decisionPlan = ref<BankPostingPlan | null>(null)
const result = ref<BankPostingResult | null>(null)
const ledger = ref<BankLedger | null>(null)
const drafts = ref(new Map<string, PostingDraft>())
const loading = ref(false)
const submitting = ref(false)
const checkingDecisions = ref(false)
const planFailed = ref(false)
const checkFailed = ref(false)
const submitFailed = ref(false)
const ledgerLoading = ref(false)
const ledgerFailed = ref(false)
const conflict = ref<ReturnType<typeof readBankPostingConflict>>(null)
const rejectedClosedYear = ref<ClosedBookYearConflict | null>(null)
const evidenceReason = ref('')
const needsAcknowledgement = ref(false)
const conflictMessage = ref<HTMLElement | null>(null)
const resultHeading = ref<HTMLElement | null>(null)

const groupTag = { VERIFIED: 'success', REVIEW_REQUIRED: 'warning', BLOCKED: 'error' } as const
const evaluatedPlan = computed(() => decisionPlan.value ?? plan.value)
const closedYearConflict = computed(() => rejectedClosedYear.value ?? evaluatedPlan.value?.closed_year_conflict)
const evidenceYears = computed(() => evaluatedPlan.value?.state === 'READY' ? evaluatedPlan.value.evidence_years ?? [] : [])
const evidenceYearList = computed(() => new Intl.ListFormat(locale.value).format(evidenceYears.value.map(String)))
const groupGuidance = computed(() => {
  const evaluated = new Map(decisionPlan.value?.groups.map(group => [group.statement_id, group]))
  return (plan.value?.groups ?? []).map(group => {
    const current = evaluated.get(group.statement_id) ?? group
    const { separateIssues, postingIssues } = sharedDiagnostics(
      current.issues, previewMatches.value ? previewGroups.value.get(group.statement_id)?.diagnostics ?? [] : [],
    )
    return { ...current, issues: separateIssues, overlaps: group.overlaps, postingIssues }
  })
})
const previewMatches = computed(() =>
  plan.value?.review_version === props.preview.review_version && plan.value.status === props.preview.status,
)
const reviewDisabled = computed(() =>
  !props.active || props.disabled || loading.value || checkingDecisions.value ||
    submitting.value || planFailed.value || !previewMatches.value,
)
const decisions = computed(() => {
  const valid: BankPostingDecision[] = []
  const duplicateLinkGroups = new Set<string>()
  let complete = true
  for (const group of plan.value?.groups ?? []) {
    const linkedEntries = new Set<string>()
    if (group.state === 'BLOCKED' || (group.state === 'REVIEW_REQUIRED' && !group.overlaps.length)) complete = false
    for (const overlap of group.overlaps) {
      const decision = postingDecision(group, overlap, drafts.value.get(overlap.incoming.candidate_id))
      if (!decision) {
        complete = false
        continue
      }
      if (decision.action === 'LINK_EXISTING') {
        if (linkedEntries.has(decision.entry_id)) duplicateLinkGroups.add(group.statement_id)
        linkedEntries.add(decision.entry_id)
      }
      valid.push(decision)
    }
  }
  return { valid, complete, duplicateLinkGroups }
})
const canReviewDecisions = computed(() =>
  !reviewDisabled.value && !result.value && !needsAcknowledgement.value &&
    decisions.value.complete && decisions.value.duplicateLinkGroups.size === 0,
)
const needsDecisionCheck = computed(() => plan.value?.state === 'REVIEW_REQUIRED' && !!decisions.value.valid.length)
const canConfirm = computed(() =>
  !!evaluatedPlan.value?.groups.length && evaluatedPlan.value.state === 'READY' &&
    canReviewDecisions.value && !closedYearConflict.value && (!evidenceYears.value.length || !!evidenceReason.value.trim()),
)
const unavailableDrafts = computed(() => {
  const currentIds = new Set(plan.value?.groups.flatMap(group => group.overlaps.map(item => item.incoming.candidate_id)))
  return [...drafts.value].filter(([id, draft]) => !currentIds.has(id) && draft.reason.trim())
})
const previewGroups = computed(() => new Map(props.preview.statements.map(group => [group.id, group])))
const fileGuidance = computed(() => sharedDiagnostics(
  evaluatedPlan.value?.issues ?? [], previewMatches.value ? props.preview.diagnostics : [],
))
const ledgerBalances = computed(() => new Map(ledger.value?.balances.map(balance => [balance.source_id, balance])))

watch([fileGuidance, groupGuidance], ([file, groups]) => {
  emit('guidance', new Map([...file.postingIssues, ...groups.flatMap(group => [...group.postingIssues])]))
}, { immediate: true })

function money(value: string | null | undefined, currency: string | null): string {
  return value == null || !currency ? props.showValue(value ?? null) : `${value} ${currency}`
}

function groupName(group: BankPostingGroup, index: number): string {
  const name = group.source_id ? props.sourceName(group.source_id) : null
  if (name && name !== group.source_id) return name
  return group.account_identifier ?? name ?? t('bankImport.statement', { number: index + 1 })
}

function select(group: BankPostingGroup, overlap: BankPostingOverlap, choice: string) {
  if (reviewDisabled.value || !overlapChoices(overlap).includes(choice)) return
  updateDraft(overlap, { choice, evidence: overlapEvidence(group, overlap) })
}

function updateDraft(overlap: BankPostingOverlap, change: Partial<Pick<PostingDraft, 'choice' | 'reason' | 'evidence'>>) {
  if (reviewDisabled.value) return
  decisionPlan.value = null
  checkFailed.value = false
  const { candidate_id, filename, location } = overlap.incoming
  drafts.value.set(candidate_id, {
    choice: '', reason: '', evidence: '', ...drafts.value.get(candidate_id), ...change, filename, location,
  })
}

function candidateForIssue(group: BankPostingGroup, issue: BankPostingIssue): BankCandidate | undefined {
  return previewGroups.value.get(group.statement_id)?.candidates.find(candidate => candidate.id === issue.candidate_id)
}

function editGroup(group: BankPostingGroup, candidate?: BankCandidate) {
  const original = previewGroups.value.get(group.statement_id)
  if (original && !reviewDisabled.value) emit('edit', original, candidate)
}

function applyResult(current: BankPostingResult) {
  const firstResult = !result.value
  result.value = current
  if (firstResult) emit('posted', current)
}

function applyPlan(current: BankPostingPlan) {
  plan.value = current
  decisionPlan.value = null
  checkFailed.value = false
  rejectedClosedYear.value = null
  if (current.confirmation) {
    applyResult(current.confirmation)
    if (!ledger.value) void refreshLedger()
  } else if (!previewMatches.value) {
    emit('refreshPreview')
  }
  if (current.confirmation) {
    needsAcknowledgement.value = false
    conflict.value = null
  } else if (current.state === 'READY' && !needsAcknowledgement.value && conflict.value?.code !== 'BANK_IMPORT_EFFECT_CONFLICT') {
    conflict.value = null
  }
}

async function refreshPlan() {
  if (!props.active || loading.value || props.preview.status === 'DISCARDED') return
  const startingVersion = props.preview.review_version
  loading.value = true
  planFailed.value = false
  try {
    const current = await readBankPostingPlan(props.preview.id)
    if (current.import_id !== props.preview.id || current.review_version < props.preview.review_version) {
      planFailed.value = true
      return
    }
    applyPlan(current)
  } catch {
    planFailed.value = true
  } finally {
    loading.value = false
    if (props.preview.review_version !== startingVersion && !previewMatches.value && !submitting.value) {
      void refreshPlan()
    }
  }
}

async function refreshLedger() {
  if (ledgerLoading.value) return
  ledgerLoading.value = true
  ledgerFailed.value = false
  try {
    ledger.value = await readBankLedger()
  } catch {
    ledgerFailed.value = true
  } finally {
    ledgerLoading.value = false
  }
}

function acknowledge() {
  if (reviewDisabled.value) return
  needsAcknowledgement.value = false
  conflict.value = null
}

function applyConflict(failure: NonNullable<ReturnType<typeof readBankPostingConflict>>) {
  conflict.value = failure
  needsAcknowledgement.value = failure.code === 'BANK_IMPORT_VERSION_CONFLICT'
  if (failure.code === 'BANK_IMPORT_OVERLAP_CONFLICT') {
    // Preserve the reasons while requiring an explicit choice against the rejected plan.
    for (const [id, draft] of drafts.value) drafts.value.set(id, { ...draft, evidence: '' })
  }
  applyPlan(failure.plan)
  if (!result.value) void nextTick(() => conflictMessage.value?.focus())
}

async function checkDecisions() {
  if (!plan.value || !needsDecisionCheck.value || !canReviewDecisions.value) return
  const { import_id, review_version } = plan.value
  checkingDecisions.value = true
  checkFailed.value = false
  try {
    const evaluated = await previewBankPostingPlan(import_id, {
      expected_review_version: review_version, decisions: decisions.value.valid,
    })
    if (evaluated.import_id !== props.preview.id || evaluated.review_version < props.preview.review_version) return
    if (evaluated.confirmation) {
      applyPlan(evaluated)
    } else if (previewMatches.value && evaluated.review_version === review_version) {
      decisionPlan.value = evaluated
      rejectedClosedYear.value = null
      conflict.value = null
    }
  } catch (error) {
    const failure = readBankPostingConflict(error, import_id)
    if (failure && failure.plan.review_version >= props.preview.review_version) applyConflict(failure)
    else checkFailed.value = true
  } finally {
    checkingDecisions.value = false
  }
}

async function submit() {
  if (!canConfirm.value || !evaluatedPlan.value) return
  const id = props.preview.id
  const reason = evidenceReason.value.trim()
  const request: BankPostingRequest = {
    expected_review_version: evaluatedPlan.value.review_version,
    decisions: decisions.value.valid,
    expected_evidence: { years: evidenceYears.value, evidence_only: evaluatedPlan.value.evidence_only ?? false },
    ...(evidenceYears.value.length ? { evidence_reason: reason } : {}),
  }
  submitting.value = true
  emit('busy', true)
  conflict.value = null
  submitFailed.value = false
  try {
    const posted = await confirmBankImport(id, request)
    applyResult(posted)
    void nextTick(() => resultHeading.value?.focus())
    await Promise.all([refreshPlan(), refreshLedger()])
  } catch (error) {
    rejectedClosedYear.value = readClosedBookYearConflict(error)
    if (rejectedClosedYear.value) return
    const failure = readBankPostingConflict(error, id)
    if (failure && failure.plan.review_version >= props.preview.review_version) {
      if (failure.code === 'BANK_IMPORT_EFFECT_CONFLICT') {
        conflict.value = failure
        decisionPlan.value = null
        await refreshPlan()
        void nextTick(() => conflictMessage.value?.focus())
      } else {
        applyConflict(failure)
      }
    } else {
      submitFailed.value = true
      await refreshPlan()
    }
    if (result.value) void nextTick(() => resultHeading.value?.focus())
  } finally {
    submitting.value = false
    emit('busy', false)
  }
}

watch(() => [props.preview.review_version, props.preview.status, props.active], () => {
  if (props.active && !previewMatches.value && !submitting.value) void refreshPlan()
}, { immediate: true })
</script>

<template>
  <n-card size="small" class="posting-card">
    <section class="import-list" aria-labelledby="bank-posting-title" :aria-busy="loading || checkingDecisions || submitting">
      <h2 id="bank-posting-title">{{ t('bankImport.posting.title') }}</h2>
      <p v-if="loading && !result" role="status">{{ t('bankImport.posting.loading') }}</p>
      <n-alert v-if="planFailed && !result" type="error" role="alert">
        {{ t('bankImport.posting.planFailed') }}
      </n-alert>
      <n-alert v-if="checkFailed && !result" type="error" role="alert">
        {{ t('bankImport.posting.checkDecisionsFailed') }}
      </n-alert>
      <n-alert v-if="submitFailed && !result" type="error" role="alert">{{ t('bankImport.posting.submitFailed') }}</n-alert>
      <template v-if="closedYearConflict && !result">
        <BookYearClosedAlert :conflict="closedYearConflict" />
        <p>{{ t('bankImport.posting.evidenceBlocked') }}</p>
      </template>
      <n-alert v-if="conflict && !result" type="warning" role="alert">
        <p ref="conflictMessage" tabindex="-1">
          {{ t(`bankImport.posting.conflict.${conflict.code}`, { version: conflict.current_review_version }) }}
        </p>
        <n-button v-if="needsAcknowledgement" text :disabled="reviewDisabled" @click="acknowledge">
          {{ t('bankImport.posting.reviewCurrent') }}
        </n-button>
      </n-alert>

      <section v-if="result" class="import-list" aria-labelledby="bank-posting-result">
        <h3 id="bank-posting-result" ref="resultHeading" tabindex="-1">{{ t('bankImport.posting.confirmed') }}</h3>
        <p>{{ t('bankImport.posting.resultCounts', { new: result.new_entries, linked: result.linked_entries }) }}</p>
        <section v-if="result.evidence_years?.length" aria-labelledby="bank-posting-evidence-result">
          <h4 id="bank-posting-evidence-result">{{ t('bankImport.posting.evidenceAdded') }}</h4>
          <ul class="posting-issues">
            <li v-for="year in result.evidence_years" :key="year">
              <BankRouteButton size="small" :data-bank-evidence-year="year" :to="{ name: 'report-book-year-versions', params: { year } }">
                {{ t('bookYear.historyHeading', { year }) }}
              </BankRouteButton>
            </li>
          </ul>
        </section>
        <dl class="import-facts">
          <div>
            <dt>{{ t('bankImport.posting.confirmedAt') }}</dt>
            <dd><time :datetime="result.confirmed_at">{{ new Date(result.confirmed_at).toLocaleString(locale) }}</time></dd>
          </div>
          <div>
            <dt>{{ t('bankImport.posting.confirmationId') }}</dt><dd>{{ result.confirmation_id }}</dd>
          </div>
        </dl>
        <section v-for="group in result.groups" :key="group.statement_id" class="posting-group">
          <h4>{{ sourceName(group.source_id) }}</h4>
          <dl class="import-facts">
            <div>
              <dt>{{ t('bankLedger.coverage') }}</dt><dd>{{ group.coverage_start }} – {{ group.coverage_end }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.field.opening_balance') }}</dt><dd>{{ group.opening_balance }} EUR</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.field.closing_balance') }}</dt><dd>{{ group.closing_balance }} EUR</dd>
            </div>
            <template v-if="ledgerBalances.get(group.source_id)">
              <div>
                <dt>{{ t('bankImport.posting.ledgerBalance') }}</dt>
                <dd>{{ money(ledgerBalances.get(group.source_id)?.balance, 'EUR') }}</dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.verifiedDate') }}</dt>
                <dd>{{ showValue(ledgerBalances.get(group.source_id)?.balance_as_of ?? null) }}</dd>
              </div>
            </template>
          </dl>
          <p>{{ t('bankImport.posting.resultCounts', { new: group.new_entries, linked: group.linked_entries }) }}</p>
          <details v-if="group.evidence_matches?.length" class="posting-evidence">
            <summary>{{ t('bankImport.posting.evidenceMatches') }} ({{ group.evidence_matches.length }})</summary>
            <ul class="posting-issues">
              <li v-for="match in group.evidence_matches" :key="match.observation.candidate_id"
                :data-bank-evidence-match="match.observation.candidate_id">
                <BankPostingObservation :observation="match.observation" currency="EUR"
                  :evidence-location="evidenceLocation" :show-value="showValue" />
                <p>{{ t(match.action === 'MATCH' ? 'bankImport.posting.matchedAutomatically' : 'bankImport.posting.matchedManually') }}
                  · {{ new Intl.ListFormat(locale).format(match.evidence_years.map(String)) }}
                  <BankRouteButton size="small" :to="bankEntryLink(match.entry_id, group.source_id)">{{ t('bookYear.openEntry') }}</BankRouteButton>
                </p>
                <p v-if="match.reason" class="posting-note">{{ match.reason }}</p>
              </li>
            </ul>
          </details>
        </section>
        <p v-if="ledgerLoading" role="status">{{ t('bankLedger.loading') }}</p>
        <n-alert v-if="ledgerFailed" type="error" role="alert">
          {{ t('bankLedger.loadFailed') }}
          <n-button text @click="refreshLedger">{{ t('bankImport.posting.refreshLedger') }}</n-button>
        </n-alert>
        <div class="import-actions">
          <BankRouteButton :to="{ name: 'bank-ledger' }">{{ t('bankImport.posting.viewLedger') }}</BankRouteButton>
        </div>
      </section>

      <template v-else>
        <div v-if="plan && evaluatedPlan" class="import-list">
          <p id="bank-posting-state" role="status">
            {{ t(`bankImport.posting.state.${closedYearConflict ? 'BLOCKED' : evaluatedPlan.state}`) }}
          </p>
          <p v-if="plan.groups.some(group => group.overlaps.length)">{{ t('bankImport.posting.dateHelp') }}</p>
          <ul v-if="fileGuidance.separateIssues.length" class="posting-issues">
            <li v-for="(issue, index) in fileGuidance.separateIssues" :key="index">{{ t(`bankImport.posting.issue.${issue.code}`) }}</li>
          </ul>
          <section v-for="(group, index) in groupGuidance" :key="group.statement_id" class="posting-group">
            <div class="import-actions">
              <h3>{{ groupName(group, index) }}</h3>
              <n-tag size="small" :type="groupTag[group.state]">{{ t(`bankImport.posting.groupState.${group.state}`) }}</n-tag>
            </div>
            <dl class="import-facts">
              <div v-for="field in ['coverage_start', 'coverage_end', 'opening_balance', 'closing_balance'] as const" :key="field">
                <dt>{{ t(`bankImport.field.${field}`) }}</dt>
                <dd>{{ field.endsWith('_balance') ? money(group[field], group.currency) : showValue(group[field]) }}</dd>
              </div>
              <div>
                <dt>{{ t('bankImport.camt.bookedMovement') }}</dt><dd>{{ money(group.booked_movement, group.currency) }}</dd>
              </div>
              <div>
                <dt>{{ t('bankImport.posting.entryCount') }}</dt><dd>{{ group.entry_count }}</dd>
              </div>
            </dl>
            <p v-if="group.state === 'VERIFIED' && group.entry_count === 0">{{ t('bankImport.posting.emptyCoverage') }}</p>
            <ul v-if="group.issues.length" class="posting-issues">
              <li v-for="(issue, issueIndex) in group.issues" :key="issueIndex" :data-posting-issue="issue.code">
                {{ t(`bankImport.posting.issue.${issue.code}`) }}
                <dl v-if="issue.code === 'ACCOUNT_OPENING_DATE_CONFLICT' && issue.account_opened_on" class="import-facts">
                  <div>
                    <dt>{{ t('bankLedger.accountOpenedOnRead') }}</dt>
                    <dd><time :datetime="issue.account_opened_on">{{ issue.account_opened_on }}</time></dd>
                  </div>
                </dl>
                <dl v-else-if="issue.code === 'ACCOUNT_CLOSURE_DATE_CONFLICT' && issue.account_closed_on" class="import-facts">
                  <div>
                    <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
                    <dd><time :datetime="issue.account_closed_on">{{ issue.account_closed_on }}</time></dd>
                  </div>
                </dl>
                <dl v-if="issue.expected_balance != null || issue.reported_balance != null" class="import-facts">
                  <div>
                    <dt>{{ t('bankImport.posting.expectedBalance') }}</dt>
                    <dd>{{ money(issue.expected_balance, group.currency) }}</dd>
                  </div>
                  <div>
                    <dt>{{ t('bankImport.posting.reportedBalance') }}</dt>
                    <dd>{{ money(issue.reported_balance, group.currency) }}</dd>
                  </div>
                </dl>
                <BankRouteButton size="small"
                  v-if="(issue.code === 'ACCOUNT_OPENING_DATE_CONFLICT' || issue.code === 'ACCOUNT_CLOSURE_DATE_CONFLICT') && group.source_id"
                  :to="{ name: 'bank-ledger', query: { account: group.source_id } }"
                >
                  {{ t(issue.code === 'ACCOUNT_OPENING_DATE_CONFLICT'
                    ? 'bankImport.posting.reviewAccountOpening' : 'bankImport.posting.reviewAccountClosure') }}
                </BankRouteButton>
                <BankRouteButton v-else-if="issue.code === 'OPENING_REQUIRED' && group.source_id" size="small" wrap
                  :disabled="reviewDisabled"
                  :to="{ name: 'bank-ledger', query: { account: group.source_id }, hash: '#bank-account-opening' }">
                  {{ t('bankLedger.confirmOpening') }}
                </BankRouteButton>
                <BankRouteButton v-else-if="issue.code === 'SOURCE_REQUIRED'" size="small" :to="{ name: 'bank-ledger' }">
                  {{ t('bankImport.posting.viewLedger') }}
                </BankRouteButton>
                <n-button
                  v-if="candidateForIssue(group, issue) && issue.code !== 'OVERLAP_REVIEW_REQUIRED'"
                  class="posting-candidate-action"
                  text
                  :disabled="reviewDisabled"
                  @click="editGroup(group, candidateForIssue(group, issue))"
                >
                  {{ t('bankImport.editCandidate') }} · {{ evidenceLocation(candidateForIssue(group, issue)!.source_location) }}
                </n-button>
              </li>
            </ul>
            <n-button
              v-if="group.state === 'BLOCKED' && group.issues.length && previewGroups.has(group.statement_id) && preview.status !== 'CONFIRMED'"
              size="small"
              :disabled="reviewDisabled"
              @click="editGroup(group)"
            >
              {{ t('bankImport.editStatement') }}
            </n-button>
            <BankPostingOverlapReview
              v-for="overlap in group.overlaps"
              :key="overlap.incoming.candidate_id"
              :overlap="overlap"
              :choice="selectedChoice(group, overlap, drafts.get(overlap.incoming.candidate_id))"
              :reason="drafts.get(overlap.incoming.candidate_id)?.reason ?? ''"
              :changed="!!drafts.get(overlap.incoming.candidate_id)?.choice &&
                !selectedChoice(group, overlap, drafts.get(overlap.incoming.candidate_id))"
              :disabled="reviewDisabled"
              :currency="group.currency"
              :evidence-location="evidenceLocation"
              :show-value="showValue"
              @choice="select(group, overlap, $event)"
              @reason="updateDraft(overlap, { reason: $event })"
            />
            <p v-if="decisions.duplicateLinkGroups.has(group.statement_id)" role="alert">
              {{ t('bankImport.posting.duplicateLinks') }}
            </p>
          </section>
          <details v-if="unavailableDrafts.length">
            <summary>{{ t('bankImport.posting.unavailableDrafts') }}</summary>
            <ul>
              <li v-for="[id, draft] in unavailableDrafts" :key="id">
                {{ draft.filename }} · {{ evidenceLocation(draft.location) }}
                <p class="posting-note">{{ draft.reason }}</p>
              </li>
            </ul>
          </details>
        </div>
        <div v-if="evidenceYears.length || (closedYearConflict && evidenceReason)" class="posting-evidence">
          <p v-if="!closedYearConflict" id="bank-import-evidence-eligibility">
            {{ t(evaluatedPlan?.evidence_only ? 'bankImport.posting.evidenceOnlyEligible' : 'bankImport.posting.evidenceMixedEligible',
              { years: evidenceYearList }) }}
          </p>
          <n-form-item :label="t('bankImport.posting.evidenceReason')" :show-feedback="false"
            :label-props="{ for: 'bank-import-evidence-reason' }" required>
            <n-input
              v-model:value="evidenceReason"
              :input-props="{ id: 'bank-import-evidence-reason', 'aria-required': 'true',
                'aria-describedby': closedYearConflict ? undefined : 'bank-import-evidence-eligibility' }"
              type="textarea"
              :disabled="reviewDisabled"
            />
          </n-form-item>
        </div>
        <div class="import-actions">
          <n-button v-if="needsDecisionCheck && decisionPlan?.state !== 'READY'"
            id="bank-import-check-decisions" :loading="checkingDecisions" :disabled="!canReviewDecisions"
            @click="checkDecisions">
            {{ t('bankImport.posting.checkDecisions') }}
          </n-button>
          <n-button
            id="bank-import-confirm-file"
            type="primary"
            :loading="submitting"
            :disabled="!canConfirm"
            :aria-describedby="plan ? 'bank-posting-state' : undefined"
            @click="submit"
          >
            {{ t(evidenceYears.length && !closedYearConflict ? 'bankImport.posting.confirmEvidence' : 'bankImport.posting.confirm') }}
          </n-button>
          <n-button
            v-if="planFailed || submitFailed || !previewMatches || !!closedYearConflict || plan?.state !== 'READY'"
            id="bank-import-refresh-plan"
            :disabled="loading || checkingDecisions || submitting"
            @click="refreshPlan"
          >
            {{ t('bankImport.posting.refreshPlan') }}
          </n-button>
        </div>
      </template>
    </section>
  </n-card>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.posting-card :is(h2, h3, h4, p) {
  margin: 0;
}
.posting-group {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  justify-items: start;
  gap: 0.75rem;
  padding: 0.75rem;
  border: 1px solid var(--n-border-color);
  border-radius: 4px;
  overflow-wrap: anywhere;
}
.posting-group > :is(.import-facts, fieldset) {
  box-sizing: border-box;
  width: 100%;
  margin: 0;
}
.posting-issues {
  box-sizing: border-box;
  max-width: 100%;
  margin: 0;
  padding-inline-start: 1.25rem;
}
.posting-issues dl {
  margin-block: 0.5rem;
}
.posting-candidate-action {
  max-width: 100%;
  height: auto;
  min-height: var(--n-height);
  text-align: start;
}
.posting-candidate-action :deep(.n-button__content) {
  display: block;
  min-width: 0;
  white-space: normal;
  overflow-wrap: anywhere;
}
.posting-note {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.posting-evidence {
  display: grid;
  gap: 0.5rem;
  max-width: 40rem;
}
</style>
