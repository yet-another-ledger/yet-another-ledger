<script setup lang="ts">
import { computed, inject, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { routeLocationKey } from 'vue-router'
import { NAlert, NButton, NCard, NCheckbox, NForm, NFormItem, NInput, NSelect, NSpin, NTag } from 'naive-ui'
import {
  classifyBankEntry,
  linkBankOwnerHistory,
  readBankEntryClassification,
  readBankReviewDetail,
  unlinkBankOwnerHistory,
  type BankClassification,
  type BankEntry,
  type BankEntryClassification,
  type BankOwnerMovement,
  type BankReviewDetail,
  type BankReviewEvidenceMatch,
  type BankReviewHistory,
} from '../../api/bank'
import RouteButton from '../../components/RouteButton.vue'
import { bankReviewQuery } from '../../router/bankReviewNavigation'
import BankBusinessLinks from './BankBusinessLinks.vue'
import BankDecisionFeedback from './BankDecisionFeedback.vue'
import BankOwnerMovementFacts from './BankOwnerMovementFacts.vue'
import BankPostingObservation from './BankPostingObservation.vue'
import BankReviewEvidenceFields from './BankReviewEvidenceFields.vue'
import BankReviewQueue from './BankReviewQueue.vue'
import { useBankObservationPresentation } from './bankImportPresentation'
import { useBankDecisionDetail } from './useBankDecisionDetail'

type Draft =
  | {
    kind: 'classify'
    reason: string
    classification: BankClassification | ''
    counterpartId: string
    reimbursementKey: string
    vatYear: number | null
    vatQuarter: number | null
    vatReference: string
    distinctManualVersions: Record<string, number> | null
  }
  | { kind: 'link'; reason: string; movementId: string }
  | { kind: 'unlink' | 'unpair'; reason: string; targetId: string }

const props = defineProps<{
  entryId: string
  refreshVersion: number
  year?: number
  advancing?: boolean
  sourceName: (id: string) => string
  evidenceMatches?: BankReviewEvidenceMatch[]
}>()
const emit = defineEmits<{
  close: []; changed: []; guard: [blocked: boolean]
  next: [bookingDate: BankEntryClassification['entry']['booking_date']]; related: [id: string]
}>()
const { t } = useI18n()
const route = inject(routeLocationKey, undefined)
const purchaseExpenses = computed(() => ({
  name: 'expense-list',
  query: { tab: 'purchase', return: 'bank-review', ...bankReviewQuery(props.entryId, route?.query ?? {}) },
}))
const { evidenceLocation, showValue } = useBankObservationPresentation()
const draft = ref<Draft | null>(null)
const notice = ref(false)
const heading = ref<HTMLElement | null>(null)
const businessLinksOpen = ref(false)
const businessLinksSaving = ref(false)
const businessLinksDirty = ref(false)
const queueDirty = ref(false)
let advanceAfterSave = false
const dates = ['booking_date', 'value_date', 'transaction_date'] as const
const manualLinkDateFields = { BOOKING: 'booking_date', VALUE: 'value_date', TRANSACTION: 'transaction_date' } as const
const classifications = [
  'BUSINESS_PAYMENT', 'PLATFORM_SETTLEMENT', 'PRIVATE_REIMBURSEMENT', 'REIMBURSEMENT_RETURN', 'OWNER_CONTRIBUTION',
  'OWNER_DRAWING', 'INTERNAL_TRANSFER', 'VAT_PAYMENT', 'VAT_REFUND', 'UNCLASSIFIED',
] as const satisfies readonly BankClassification[]
const vatYears = Array.from({ length: 101 }, (_, index) => {
  const value = 2100 - index
  return { label: String(value), value }
})
const vatQuarters = computed(() => [1, 2, 3, 4].map(value => ({
  value, label: t('bankDecision.vat.quarterOption', { quarter: value }),
})))
const submitLabels = {
  classify: 'bankDecision.saveClassification',
  link: 'bankDecision.confirmLink',
  unlink: 'bankDecision.confirmUnlink',
  unpair: 'bankDecision.confirmUnpair',
} as const

const decision = useBankDecisionDetail<BankEntryClassification>(
  () => readBankEntryClassification(props.entryId),
  () => { if (!advanceAfterSave) emit('changed') },
  (previous, next) => {
    const input = draft.value
    return !!input && (previous.current.version !== next.current.version ||
      draftTargetVersion(input, previous) !== draftTargetVersion(input, next))
  },
  (next, conflictRead) => {
    const annual = evidence.value
    if (annual ? next.current.version > annual.classification_version : conflictRead) refreshAfterReviewChange()
    else if (conflictRead) emit('changed')
  },
  () => evidence.value?.classification_version ?? 0,
)
const { detail, loading, loadFailed, saving, busy, errorKey, conflict, closedYearConflict, needsReview, canReviewLatest } = decision
const evidence = ref<BankReviewDetail | null>(null)
const evidenceLoading = ref(false)
const evidenceFailed = ref(false)
const evidenceRetry = ref(0)
let observedLinkVersion = 0
let observedReviewVersion = 0
const observations = computed(() => evidence.value?.observations ?? detail.value?.observations.map(item => ({
  ...item, fields: [], dates: [],
})) ?? [])
watch([() => props.entryId, () => props.refreshVersion, () => props.year, evidenceRetry],
  async ([entryId, , year], _, onCleanup) => {
    let active = true
    onCleanup(() => { active = false })
    if (evidence.value?.id !== entryId) evidence.value = null
    evidenceLoading.value = true
    evidenceFailed.value = false
    try {
      const result = await readBankReviewDetail(entryId, year)
      if (!active) return
      const previous = evidence.value
      const classificationVersion = Math.max(previous?.classification_version ?? 0, detail.value?.current.version ?? 0)
      const linkVersion = Math.max(previous?.link_version ?? 0, observedLinkVersion)
      const reviewVersion = Math.max(previous?.review_version ?? 0, observedReviewVersion)
      if (result.classification_version < classificationVersion || result.link_version < linkVersion ||
        (result.review_version ?? 0) < reviewVersion) {
        evidenceFailed.value = true
        return
      }
      evidence.value = result
      if (detail.value && result.classification_version > detail.value.current.version) decision.refresh()
      // Classification already refreshes the list when it clears exactly one deferral.
      const currentReview = result.review?.current
      const previousReviewVersion = previous?.review_version ?? 0
      const clearedDeferral = currentReview?.action === 'classified' &&
        currentReview.version === previousReviewVersion + 1 &&
        currentReview.classification_version === result.classification_version &&
        previous?.classification_version !== result.classification_version &&
        detail.value?.current.version === result.classification_version
      if (previous && (result.classification_version > classificationVersion ||
        result.link_version > linkVersion ||
        (!clearedDeferral && (result.review_version ?? 0) > previousReviewVersion))) {
        emit('changed')
      }
    } catch {
      if (active) evidenceFailed.value = true
    } finally {
      if (active) evidenceLoading.value = false
    }
  }, { immediate: true })

function matchedFields(observation: BankEntryClassification['observations'][number]) {
  return props.evidenceMatches?.find(match => match.import_id === observation.reviewed.import_id &&
    match.candidate_id === observation.reviewed.candidate_id)?.fields
}
const hasDraftOrWrite = computed(() => saving.value || !!draft.value || businessLinksSaving.value ||
  businessLinksDirty.value || queueDirty.value)
const closeBlocked = computed(() => hasDraftOrWrite.value || props.advancing)
watch(hasDraftOrWrite, blocked => emit('guard', blocked), { flush: 'sync' })
const canStart = computed(() => !busy.value && !loadFailed.value && !!detail.value &&
  !queueDirty.value && !businessLinksDirty.value && !businessLinksSaving.value && !props.advancing)

function refreshAfterReviewChange() {
  evidenceRetry.value++
  emit('changed')
}

function refreshBusinessLinks(version: number) {
  if (version <= Math.max(evidence.value?.link_version ?? 0, observedLinkVersion)) return
  observedLinkVersion = version
  refreshAfterReviewChange()
}

function refreshReviewEvidence(version?: number) {
  observedReviewVersion = Math.max(observedReviewVersion, version ?? 0)
  evidenceRetry.value++
}

function reviewSaved(review: BankReviewHistory) {
  if (evidence.value) {
    evidence.value = {
      ...evidence.value, review, review_version: review.current?.version,
      deferred: review.current?.deferred, document_follow_up: review.current?.document_follow_up,
    }
  }
  observedReviewVersion = Math.max(observedReviewVersion, review.current?.version ?? 0)
  refreshAfterReviewChange()
}
const hasPossibleDuplicate = computed(() => {
  const input = draft.value
  return input?.kind === 'classify' && !!input.classification && isOwnerClassification(input.classification) &&
    !!detail.value?.manual_candidates.length
})
const confirmedDistinct = computed({
  get() {
    const input = draft.value
    const candidates = detail.value?.manual_candidates
    if (input?.kind !== 'classify' || !input.distinctManualVersions || !candidates) return false
    const versions = input.distinctManualVersions
    return candidates.length === Object.keys(versions).length &&
      candidates.every(({ id, version }) => versions[id] === version)
  },
  set(confirmed: boolean) {
    const input = draft.value
    const current = detail.value
    if (input?.kind !== 'classify' || !current) return
    input.distinctManualVersions = confirmed && hasPossibleDuplicate.value
      ? Object.fromEntries(current.manual_candidates.map(({ id, version }) => [id, version]))
      : null
  },
})
const manualCandidate = computed(() => {
  const input = draft.value
  return input?.kind === 'link'
    ? detail.value?.manual_candidates.find(movement => movement.id === input.movementId)
    : undefined
})
const reviewedManualMovement = computed(() => manualCandidate.value ?? detail.value?.linked_manual_movement)
const matchedManualDates = computed(() => (detail.value?.manual_link_dates ?? [])
  .filter(item => item.date === reviewedManualMovement.value?.movement_date)
  .map(item => t(`bankImport.field.${manualLinkDateFields[item.kind]}`)))
const transferCandidate = computed(() => {
  const input = draft.value
  return input?.kind === 'classify'
    ? detail.value?.transfer_candidates.find(candidate => candidate.entry.id === input.counterpartId)
    : undefined
})
function reimbursementKey(entryId: string, version: number) {
  return `${entryId}:${version}`
}

const reimbursementOptions = computed(() => (detail.value?.reimbursement_candidates ?? []).map(
  candidate => ({
    candidate,
    value: reimbursementKey(candidate.entry.id, candidate.version),
    label: reimbursementLabel(candidate.entry),
  }),
))
const reimbursementCandidate = computed(() => {
  const input = draft.value
  return input?.kind === 'classify'
    ? reimbursementOptions.value.find(option => option.value === input.reimbursementKey)?.candidate
    : undefined
})
const currentReimbursementKey = computed(() => {
  const original = detail.value?.current.reimbursement
  return original ? reimbursementKey(original.entry_id, original.version) : ''
})
const reviewedReimbursement = computed(() => detail.value?.reimbursement_candidates?.find(
  candidate => candidate.entry.id === detail.value?.current.reimbursement?.entry_id,
))

const draftTargetChanged = computed(() => {
  const input = draft.value
  const current = detail.value
  if (!input || !current) return false
  switch (input.kind) {
    case 'unlink': return input.targetId !== current.linked_manual_movement?.id
    case 'unpair': return input.targetId !== current.transfer_counterpart?.entry.id
    case 'link': return !!input.movementId && !manualCandidate.value
    case 'classify':
      return !!current.linked_manual_movement || !!current.transfer_counterpart ||
        (input.classification === 'INTERNAL_TRANSFER' && !!input.counterpartId && !transferCandidate.value) ||
        (input.classification === 'REIMBURSEMENT_RETURN' && !!input.reimbursementKey && !reimbursementCandidate.value)
  }
})
const canSave = computed(() => {
  const input = draft.value
  const current = detail.value
  if (!input || !current || !canStart.value || needsReview.value || !input.reason.trim() || draftTargetChanged.value) return false
  switch (input.kind) {
    case 'unlink':
    case 'unpair': return true
    case 'link': return !!manualCandidate.value
    case 'classify':
      return !!input.classification &&
        (!isVatClassification(input.classification) || (input.vatYear !== null && input.vatQuarter !== null)) && (
        input.classification !== current.current.classification ||
        (input.classification === 'REIMBURSEMENT_RETURN' && input.reimbursementKey !== currentReimbursementKey.value) ||
        isVatClassification(input.classification)
      ) &&
        (!hasPossibleDuplicate.value || confirmedDistinct.value) &&
        !classificationUnavailable(input.classification) &&
        (input.classification !== 'INTERNAL_TRANSFER' || !!transferCandidate.value)
  }
})

function draftTargetVersion(input: Draft, snapshot: BankEntryClassification) {
  switch (input.kind) {
    case 'classify':
      if (input.classification === 'REIMBURSEMENT_RETURN') {
        return snapshot.reimbursement_candidates?.find(candidate =>
          reimbursementKey(candidate.entry.id, candidate.version) === input.reimbursementKey)?.version
      }
      return snapshot.transfer_candidates.find(candidate => candidate.entry.id === input.counterpartId)?.version
    case 'link':
      return snapshot.manual_candidates.find(candidate => candidate.id === input.movementId)?.version
    case 'unlink':
      return snapshot.linked_manual_movement?.version
    case 'unpair':
      return snapshot.transfer_counterpart?.version
  }
}

function isOwnerClassification(classification: BankClassification) {
  return classification === 'OWNER_CONTRIBUTION' || classification === 'OWNER_DRAWING'
}

function isVatClassification(classification: BankClassification | '') {
  return classification === 'VAT_PAYMENT' || classification === 'VAT_REFUND'
}

function classificationUnavailable(classification: BankClassification) {
  const row = evidence.value
  const recordedVat = !!detail.value?.current.vat && classification === detail.value.current.classification
  if (row?.review_closed_year && detail.value?.current.vat && !recordedVat) return true
  if (isVatClassification(classification)) {
    return !row?.booking_date || (!!row.review_closed_year && !recordedVat) || row.link_status === 'linked' ||
      row.direction !== (classification === 'VAT_PAYMENT' ? 'outflow' : 'inflow')
  }
  if (classification === 'PRIVATE_REIMBURSEMENT' || classification === 'REIMBURSEMENT_RETURN') {
    return detail.value?.reimbursement_category !== classification
  }
  if (isOwnerClassification(classification)) return !detail.value?.entry.booking_date
  return classification === 'INTERNAL_TRANSFER' && !detail.value?.transfer_candidates.length
}

function entryLabel(entry: BankEntry) {
  return [props.sourceName(entry.source_id), showValue(entry.booking_date), `${entry.amount} EUR`, entry.description]
    .filter(Boolean).join(' · ')
}

function reimbursementLabel(entry: BankEntry) {
  return `${t('bankReview.entryId', { id: entry.id })} · ${entryLabel(entry)}`
}

function reimbursementOptionProps() {
  return { class: 'bank-reimbursement-option' }
}

function clearReimbursement() {
  if (saving.value || draft.value?.kind !== 'classify') return
  draft.value.reimbursementKey = ''
  focusField('bank-reimbursement-reference')
}

function movementLabel(movement: BankOwnerMovement) {
  return [movement.movement_date, t(`bankDecision.direction.${movement.direction}`),
    `${movement.amount} EUR`, movement.explanation].join(' · ')
}

function focusField(id: string) {
  void nextTick(() => document.getElementById(id)?.focus())
}

function start(kind: Draft['kind'], reason = '') {
  const current = detail.value
  if (!canStart.value || !current || needsReview.value) return
  decision.clearFeedback()
  notice.value = false
  switch (kind) {
    case 'classify':
      draft.value = {
        kind, classification: current.current.vat ? current.current.classification : '',
        counterpartId: '', reimbursementKey: currentReimbursementKey.value,
        reason: '', distinctManualVersions: null,
        vatYear: current.current.vat?.tax_year ?? null,
        vatQuarter: current.current.vat?.quarter ?? null,
        vatReference: current.current.vat?.reference ?? '',
      }
      focusField('bank-entry-classification')
      break
    case 'link':
      if (!current.manual_candidates.length) return
      draft.value = { kind, movementId: '', reason }
      focusField('bank-entry-manual')
      break
    case 'unlink':
      if (!current.linked_manual_movement) return
      draft.value = { kind, targetId: current.linked_manual_movement.id, reason: '' }
      focusField('bank-entry-reason')
      break
    case 'unpair':
      if (!current.transfer_counterpart) return
      draft.value = { kind, targetId: current.transfer_counterpart.entry.id, reason: '' }
      focusField('bank-entry-reason')
  }
}

function cancelDraft() {
  draft.value = null
  decision.clearFeedback()
  void nextTick(() => heading.value?.focus())
}

function acceptLatest() {
  if (conflict.value?.code === 'BANK_MANUAL_CANDIDATES_CONFLICT' && canReviewLatest.value) {
    focusField('bank-entry-classification')
  }
  decision.acceptLatest()
}

async function save(advance = false) {
  const input = draft.value
  const current = detail.value
  if (!input || !current || !canSave.value) return
  const expected = { expected_version: current.current.version, reason: input.reason }
  advanceAfterSave = advance
  const saved = await decision.save(async () => {
    switch (input.kind) {
      case 'classify': {
        const counterpart = transferCandidate.value
        const reimbursement = reimbursementCandidate.value
        const classification = input.classification as BankClassification
        return classifyBankEntry(props.entryId, {
          ...expected,
          classification,
          ...(isVatClassification(classification) && input.vatYear !== null && input.vatQuarter !== null
            ? { vat: { tax_year: input.vatYear, quarter: input.vatQuarter, reference: input.vatReference.trim() || null } }
            : {}),
          ...(hasPossibleDuplicate.value && input.distinctManualVersions
            ? { distinct_manual_versions: input.distinctManualVersions }
            : {}),
          ...(classification === 'REIMBURSEMENT_RETURN' && reimbursement
            ? { reimbursement: { entry_id: reimbursement.entry.id, version: reimbursement.version } }
            : {}),
          ...(classification === 'INTERNAL_TRANSFER' && counterpart
            ? { counterpart_entry_id: counterpart.entry.id, expected_counterpart_version: counterpart.version }
            : {}),
        })
      }
      case 'link': {
        const candidate = manualCandidate.value!
        return linkBankOwnerHistory(props.entryId, {
          ...expected, manual_movement_id: candidate.id, expected_movement_version: candidate.version,
        })
      }
      case 'unlink':
        return unlinkBankOwnerHistory(props.entryId, {
          ...expected, expected_movement_version: current.linked_manual_movement!.version,
        })
      case 'unpair':
        return classifyBankEntry(props.entryId, {
          ...expected, classification: 'UNCLASSIFIED',
          expected_counterpart_version: current.transfer_counterpart!.version,
        })
    }
  })
  advanceAfterSave = false
  if (!saved) return
  draft.value = null
  evidenceRetry.value++
  if (advance) emit('next', current.entry.booking_date)
  notice.value = true
  void nextTick(() => heading.value?.focus())
}

watch(() => props.refreshVersion, decision.refresh)
watch([detail, conflict], () => {
  if (!confirmedDistinct.value || conflict.value?.code === 'BANK_MANUAL_CANDIDATES_CONFLICT') {
    confirmedDistinct.value = false
  }
})

onMounted(() => {
  heading.value?.focus()
  void decision.reload()
})
</script>

<template>
  <n-card size="small">
    <section id="bank-entry-review" class="bank-decision-stack" aria-labelledby="bank-entry-review-heading">
      <header class="bank-decision-actions bank-decision-review-header">
        <h3 id="bank-entry-review-heading" ref="heading" tabindex="-1">{{ t('bankDecision.reviewEntry') }}</h3>
        <n-button :disabled="closeBlocked" @click="$emit('close')">
          {{ t('bankDecision.closeEntry') }}
        </n-button>
      </header>
      <BankDecisionFeedback
        :loading="loading"
        :load-failed="loadFailed"
        :error-key="errorKey"
        :conflict-code="conflict?.code"
        :closed-year-conflict="closedYearConflict"
        :review-changed="needsReview && !conflict"
        :can-review-latest="canReviewLatest"
        @retry="decision.reload"
        @accept-latest="acceptLatest"
      />
      <n-alert v-if="notice" type="success">{{ t('bankDecision.classificationSaved') }}</n-alert>

      <template v-if="detail">
        <dl class="bank-decision-facts">
          <div>
            <dt>{{ t('bankReview.entryIdentifier') }}</dt>
            <dd>{{ detail.entry.id }}</dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.account') }}</dt>
            <dd>{{ sourceName(detail.entry.source_id) }}</dd>
          </div>
          <div v-for="field in dates" :key="field">
            <dt>{{ t(`bankImport.field.${field}`) }}</dt>
            <dd>
              <time v-if="detail.entry[field]" :datetime="detail.entry[field]">{{ detail.entry[field] }}</time>
              <span v-else>{{ t('bankImport.unknown') }}</span>
            </dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.entryAmount') }}</dt>
            <dd>{{ detail.entry.amount }}</dd>
          </div>
          <div>
            <dt>{{ t('bankDecision.reviewedDescription') }}</dt>
            <dd>{{ showValue(evidence ? evidence.description ?? null : detail.entry.description ?? null) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankDecision.currentClassification') }}</dt>
            <dd>
              <n-tag class="bank-entry-classification"
                :type="detail.current.classification === 'UNCLASSIFIED' ? 'warning' : 'success'">
                {{ t(`bankDecision.classification.${detail.current.classification}`) }}
              </n-tag>
            </dd>
          </div>
          <div v-if="detail.current.vat">
            <dt>{{ t('bankDecision.vat.period') }}</dt>
            <dd>{{ t('bankDecision.vat.periodValue', { year: detail.current.vat.tax_year, quarter: detail.current.vat.quarter }) }}</dd>
          </div>
          <div v-if="detail.current.vat?.reference">
            <dt>{{ t('bankDecision.vat.reference') }}</dt>
            <dd>{{ detail.current.vat.reference }}</dd>
          </div>
          <div v-if="detail.current.recognized_date">
            <dt>{{ t('bankDecision.recognizedDate') }}</dt>
            <dd><time :datetime="detail.current.recognized_date">{{ detail.current.recognized_date }}</time></dd>
          </div>
          <div v-if="reviewedManualMovement">
            <dt>{{ t('bankDecision.ownerEquityDate') }}</dt>
            <dd><time :datetime="reviewedManualMovement.movement_date">{{ reviewedManualMovement.movement_date }}</time></dd>
          </div>
          <div v-if="matchedManualDates.length">
            <dt>{{ t('bankDecision.matchingBankDates') }}</dt>
            <dd>{{ matchedManualDates.join(' · ') }}</dd>
          </div>
          <div>
            <dt>{{ t('bankDecision.bankEffect') }}</dt>
            <dd>{{ t(`bankDecision.effect.${detail.bank_effect}`) }}</dd>
          </div>
        </dl>
        <n-alert v-if="evidence?.reasons.includes('tax_indicator') && !detail.current.vat" type="warning">
          {{ t('bankDecision.vat.uncertain') }}
        </n-alert>
        <p v-if="reviewedManualMovement">{{ t('bankDecision.manualLinkDateEffect') }}</p>

        <section v-if="detail.linked_manual_movement" class="bank-decision-stack" aria-labelledby="bank-entry-linked">
          <h4 id="bank-entry-linked">{{ t('bankDecision.linkedMovement') }}</h4>
          <p>{{ t('bankDecision.countedOnce') }}</p>
          <BankOwnerMovementFacts :movement="detail.linked_manual_movement" />
        </section>
        <section v-if="detail.transfer_counterpart" class="bank-decision-stack" aria-labelledby="bank-entry-paired">
          <h4 id="bank-entry-paired">{{ t('bankDecision.pairedEntry') }}</h4>
          <p>{{ entryLabel(detail.transfer_counterpart.entry) }}</p>
          <p>{{ t('bankDecision.transferEffect') }}</p>
        </section>

        <section v-if="detail.current.classification === 'PRIVATE_REIMBURSEMENT' ||
          detail.current.classification === 'REIMBURSEMENT_RETURN'" class="bank-decision-stack">
          <p v-if="reviewedReimbursement">
            <strong>{{ t('bankDecision.classification.PRIVATE_REIMBURSEMENT') }}</strong>
            · {{ reimbursementLabel(reviewedReimbursement.entry) }}
          </p>
          <p>{{ t('bankDecision.reimbursementPayerHint') }}</p>
          <div class="bank-decision-actions">
            <RouteButton v-if="!closeBlocked" :to="purchaseExpenses" wrap>
              {{ t('bankDecision.openPurchaseExpenses') }}
            </RouteButton>
            <n-button v-if="detail.current.reimbursement" :disabled="closeBlocked"
              @click="$emit('related', detail.current.reimbursement.entry_id)">
              {{ t('bankDecision.openOriginalReimbursement') }}
            </n-button>
          </div>
          <template v-if="detail.reimbursement_returns?.length">
            <h4>{{ t('bankDecision.recordedReturns') }}</h4>
            <ul class="bank-decision-history">
              <li v-for="returned in detail.reimbursement_returns" :key="returned.entry.id">
                <div class="bank-decision-actions">
                  <p>{{ entryLabel(returned.entry) }}</p>
                  <n-button :disabled="closeBlocked" @click="$emit('related', returned.entry.id)">
                    {{ t('bankDecision.openReimbursementReturn') }}
                  </n-button>
                </div>
              </li>
            </ul>
          </template>
        </section>

        <div v-if="!draft" class="bank-decision-actions">
          <n-button v-if="detail.linked_manual_movement" :disabled="!canStart" @click="start('unlink')">
            {{ t('bankDecision.unlinkEvidence') }}
          </n-button>
          <n-button v-else-if="detail.transfer_counterpart" :disabled="!canStart" @click="start('unpair')">
            {{ t('bankDecision.unpairEntry') }}
          </n-button>
          <template v-else>
            <n-button :disabled="!canStart" @click="start('classify')">{{ t('bankDecision.classifyEntry') }}</n-button>
            <n-button v-if="detail.manual_candidates.length && !detail.current.vat" :disabled="!canStart" @click="start('link')">
              {{ t('bankDecision.linkEvidence') }}
            </n-button>
          </template>
        </div>
        <n-form v-else class="bank-decision-stack bank-decision-form" @submit.prevent="save()">
          <p v-if="draftTargetChanged" role="status">{{ t('bankDecision.targetChanged') }}</p>
          <template v-if="draft.kind === 'classify'">
            <n-form-item :label="t('bankDecision.classificationLabel')"
              :label-props="{ for: 'bank-entry-classification' }" required>
              <n-select
                :value="draft.classification || null" :input-props="{ id: 'bank-entry-classification' }"
                :placeholder="t('bankDecision.chooseClassification')" :disabled="saving" filterable
                :options="classifications.map(value => ({ value, label: t(`bankDecision.classification.${value}`),
                  disabled: (value === detail?.current.classification && value !== 'REIMBURSEMENT_RETURN' && !isVatClassification(value)) || classificationUnavailable(value) }))"
                @update:value="draft.classification = $event; confirmedDistinct = false"
              />
            </n-form-item>
            <template v-if="isVatClassification(draft.classification)">
              <p>{{ t(evidence?.review_closed_year ? 'bankDecision.vat.closedHint' : 'bankDecision.vat.hint') }}</p>
              <n-form-item :label="t('bankDecision.vat.year')" :label-props="{ id: 'bank-entry-vat-year-label' }" required>
                <n-select v-model:value="draft.vatYear" :options="vatYears" filterable
                  :placeholder="t('bankDecision.vat.year')" aria-labelledby="bank-entry-vat-year-label"
                  :disabled="saving || !!evidence?.review_closed_year" />
              </n-form-item>
              <n-form-item :label="t('bankDecision.vat.quarter')" :label-props="{ id: 'bank-entry-vat-quarter-label' }" required>
                <n-select v-model:value="draft.vatQuarter" :options="vatQuarters"
                  :placeholder="t('bankDecision.vat.quarter')" aria-labelledby="bank-entry-vat-quarter-label"
                  :disabled="saving || !!evidence?.review_closed_year" />
              </n-form-item>
              <n-form-item :label="t('bankDecision.vat.reference')" :label-props="{ for: 'bank-entry-vat-reference' }">
                <n-input v-model:value="draft.vatReference" :maxlength="400"
                  :input-props="{ id: 'bank-entry-vat-reference' }" :disabled="saving" @keydown.enter.prevent />
              </n-form-item>
            </template>
            <n-alert v-if="evidence?.link_status === 'linked' && evidence.reasons.includes('tax_indicator')" type="info">
              {{ t('bankDecision.conflict.BANK_VAT_BUSINESS_LINK_CONFLICT') }}
            </n-alert>
            <p v-if="!detail.entry.booking_date">{{ t('bankDecision.bookingNeeded') }}</p>
            <p v-if="!detail.transfer_candidates.length">{{ t('bankDecision.noCounterparts') }}</p>
            <template v-if="hasPossibleDuplicate">
              <p>{{ t('bankDecision.ownerCandidateHint') }}</p>
              <ul class="bank-decision-history">
                <li v-for="movement in detail.manual_candidates" :key="movement.id">{{ movementLabel(movement) }}</li>
              </ul>
              <div class="bank-decision-actions">
                <n-button :disabled="!canStart || needsReview || draftTargetChanged" @click="start('link', draft.reason)">
                  {{ t('bankDecision.linkEvidence') }}
                </n-button>
                <n-checkbox v-model:checked="confirmedDistinct" :disabled="busy || loadFailed || needsReview">
                  {{ t('bankDecision.confirmSeparateMovement') }}
                </n-checkbox>
              </div>
            </template>
            <template v-if="draft.classification === 'REIMBURSEMENT_RETURN'">
              <p>{{ t('bankDecision.reimbursementReturnHint') }}</p>
              <n-form-item :label="t('bankDecision.originalReimbursement')"
                :label-props="{ for: 'bank-reimbursement-reference' }">
                <n-select
                  :value="draft.reimbursementKey || null" :input-props="{ id: 'bank-reimbursement-reference' }"
                  :placeholder="t('bankDecision.chooseReimbursement')" :disabled="saving"
                  :options="reimbursementOptions" :node-props="reimbursementOptionProps" filterable :virtual-scroll="false"
                  @update:value="draft.reimbursementKey = $event ?? ''"
                />
              </n-form-item>
              <p v-if="reimbursementCandidate">{{ reimbursementLabel(reimbursementCandidate.entry) }}</p>
              <div v-if="draft.reimbursementKey" class="bank-decision-actions">
                <n-button size="small" :disabled="saving" @click="clearReimbursement"
                  @keydown.enter.prevent="clearReimbursement">
                  {{ t('bankDecision.clearReimbursement') }}
                </n-button>
              </div>
            </template>
            <template v-if="draft.classification === 'INTERNAL_TRANSFER'">
              <p>{{ t('bankDecision.transferHint') }}</p>
              <n-form-item :label="t('bankDecision.counterpartLabel')" :label-props="{ for: 'bank-entry-counterpart' }" required>
                <n-select
                  :value="draft.counterpartId || null" :input-props="{ id: 'bank-entry-counterpart' }"
                  :placeholder="t('bankDecision.chooseCounterpart')" :disabled="saving" filterable
                  :options="detail.transfer_candidates.map(({ entry }) => ({ value: entry.id, label: entryLabel(entry) }))"
                  @update:value="draft.counterpartId = $event"
                />
              </n-form-item>
              <p v-if="transferCandidate">{{ entryLabel(transferCandidate.entry) }}</p>
            </template>
          </template>
          <template v-else-if="draft.kind === 'link'">
            <p>{{ t('bankDecision.linkHint') }}</p>
            <p v-if="detail.current.classification !== 'UNCLASSIFIED'">{{ t('bankDecision.linkCorrectsClassification') }}</p>
            <n-form-item :label="t('bankDecision.manualCandidate')" :label-props="{ for: 'bank-entry-manual' }" required>
              <n-select
                :value="draft.movementId || null" :input-props="{ id: 'bank-entry-manual' }"
                :placeholder="t('bankDecision.chooseMovement')" :disabled="saving" filterable
                :options="detail.manual_candidates.map(item => ({ value: item.id, label: movementLabel(item) }))"
                @update:value="draft.movementId = $event"
              />
            </n-form-item>
            <BankOwnerMovementFacts v-if="manualCandidate" :movement="manualCandidate" />
          </template>
          <p v-else>{{ t(draft.kind === 'unlink' ? 'bankDecision.unlinkHint' : 'bankDecision.unpairHint') }}</p>
          <n-form-item :label="t('bankDecision.reason')" :label-props="{ for: 'bank-entry-reason' }" required>
            <n-input
              v-model:value="draft.reason" type="textarea"
              :input-props="{ id: 'bank-entry-reason', required: true }" :disabled="saving"
            />
          </n-form-item>
          <div class="bank-decision-actions">
            <n-button :disabled="busy" @click="cancelDraft">{{ t('common.cancel') }}</n-button>
            <n-button attr-type="submit" :type="draft.kind === 'classify' ? 'default' : 'primary'"
              :loading="saving" :disabled="!canSave">{{ t(submitLabels[draft.kind]) }}</n-button>
            <n-button v-if="draft.kind === 'classify'" type="primary" :loading="saving"
              :disabled="!canSave" @click="save(true)">{{ t('bankReview.confirmNext') }}</n-button>
          </div>
        </n-form>

        <BankBusinessLinks
          v-if="businessLinksOpen" :entry-id="entryId" :advancing="advancing"
          :version="evidence?.link_version" :read-only="!!detail.current.vat"
          :payment-navigation-blocked="closeBlocked || busy" :source-name="sourceName"
          :reviewed-entry="evidence?.classification === 'UNCLASSIFIED' && !evidence.deferred &&
            !evidence.review_closed_year && evidence.amount !== '0.00' && !evidenceLoading && !evidenceFailed &&
            !draft && !queueDirty && !busy ? evidence : undefined"
          @refresh-review="refreshAfterReviewChange"
          @saving="businessLinksSaving = $event" @dirty="businessLinksDirty = $event" @changed="refreshBusinessLinks"
        />
        <div v-else class="bank-decision-actions">
          <n-button :disabled="closeBlocked" @click="businessLinksOpen = true">
            {{ t(detail.current.vat ? 'bankBusinessLinks.openHistory' : 'bankBusinessLinks.open') }}
          </n-button>
        </div>

        <BankReviewQueue v-if="evidence" :entry="evidence" :entry-label="entryLabel"
          :blocked="!!draft || busy || loadFailed || businessLinksDirty || businessLinksSaving || advancing === true"
          :loading="evidenceLoading" :load-failed="evidenceFailed"
          @guard="queueDirty = $event" @related="$emit('related', $event)"
          @saved="reviewSaved" @refresh="refreshReviewEvidence" />

        <section class="bank-decision-stack" aria-labelledby="bank-entry-observations">
          <h4 id="bank-entry-observations">{{ t('bankDecision.bankEvidence') }}</h4>
          <n-spin v-if="evidenceLoading" size="small" role="status" :aria-label="t('bankWorklist.evidence.loading')" />
          <n-alert v-if="evidenceFailed" type="error">
            {{ t('bankWorklist.evidence.loadFailed') }}
            <n-button text @click="evidenceRetry++">{{ t('bankWorklist.evidence.retry') }}</n-button>
          </n-alert>
          <p v-if="!observations.length && !evidenceLoading">{{ t('bankDecision.noObservations') }}</p>
          <ul v-if="observations.length" class="bank-decision-history">
            <li v-for="observation in observations"
                :key="`${observation.reviewed.import_id}/${observation.reviewed.candidate_id}`">
              <BankPostingObservation
                :observation="observation.reviewed" :original="observation.original" currency="EUR"
                :evidence-location="evidenceLocation" :show-value="showValue"
              />
              <BankReviewEvidenceFields
                :fields="observation.fields ?? []" :dates="observation.dates" :matches="matchedFields(observation)"
              />
            </li>
          </ul>
        </section>
        <section class="bank-decision-stack" aria-labelledby="bank-entry-history">
          <h4 id="bank-entry-history">{{ t('bankDecision.classificationHistory') }}</h4>
          <p v-if="!detail.history.length">{{ t('bankDecision.noHistory') }}</p>
          <ol v-else class="bank-decision-history">
            <li v-for="revision in detail.history" :key="revision.version">
              <p>
                <strong v-if="revision.action">{{ t(`bankDecision.action.${revision.action}`) }} · </strong>
                {{ t(`bankDecision.classification.${revision.classification}`) }}
                · {{ t('bankDecision.version', { version: revision.version }) }}
                <template v-if="revision.changed_at">
                  · <time :datetime="revision.changed_at">{{ revision.changed_at }}</time>
                </template>
              </p>
              <p v-if="revision.actor_id">{{ t('bankDecision.actor', { id: revision.actor_id }) }}</p>
              <p v-if="revision.reason">{{ t('bankDecision.auditReason', { reason: revision.reason }) }}</p>
              <p v-if="revision.manual_movement_id">{{ t('bankDecision.movementId', { id: revision.manual_movement_id }) }}</p>
              <p v-if="revision.counterpart_entry_id">{{ t('bankDecision.bankEntryId', { id: revision.counterpart_entry_id }) }}</p>
              <p v-if="revision.reimbursement">{{ t('bankDecision.reimbursementRevision', {
                id: revision.reimbursement.entry_id, version: revision.reimbursement.version,
              }) }}</p>
              <p v-if="revision.vat">{{ t('bankDecision.vat.periodValue', {
                year: revision.vat.tax_year, quarter: revision.vat.quarter,
              }) }}</p>
              <p v-if="revision.vat?.reference">{{ t('bankDecision.vat.reference') }} · {{ revision.vat.reference }}</p>
              <p v-if="revision.recognized_date">{{ t('bankDecision.historyDate', { date: revision.recognized_date }) }}</p>
              <p v-if="revision.opening_version !== null">
                {{ t('bankDecision.openingVersion', { version: revision.opening_version }) }}
              </p>
            </li>
          </ol>
        </section>
      </template>
    </section>
  </n-card>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>

<style scoped>
.bank-entry-classification {
  max-width: 100%;
  white-space: normal;
  height: auto;
  min-height: var(--n-height);
  padding-block: 3px;
  line-height: 1.3;
}

/* Naive UI teleports the options outside the drawer. */
:global(.n-base-select-menu .n-base-select-option.bank-reimbursement-option .n-base-select-option__content) {
  white-space: normal;
  overflow-wrap: anywhere;
}
</style>
