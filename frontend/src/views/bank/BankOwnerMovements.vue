<script setup lang="ts">
import { computed, inject, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { routerKey } from 'vue-router'
import { NAlert, NButton, NCard, NCheckbox, NDatePicker, NEmpty, NFormItem, NInput, NSelect, NSpace, NTable } from 'naive-ui'
import {
  createBankOwnerMovement,
  readBankOwnerMovement,
  readBankOwnerMovements,
  reviseBankOwnerMovement,
  voidBankOwnerMovement,
  type BankOwnerBankCandidate,
  type BankOwnerMovement,
  type BankOwnerMovementDetail,
  type BankOwnerMovementInput,
  type BankOwnerMovementList,
} from '../../api/bank'
import { secureUuid } from '../../utils/uuid'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import BankPrivateFunding from './BankPrivateFunding.vue'
import BankDecisionFeedback from './BankDecisionFeedback.vue'
import BankOwnerMovementFacts from './BankOwnerMovementFacts.vue'
import { useBankDecisionDetail } from './useBankDecisionDetail'
import { fundingSourceRouteChanged, fundingSourceTrigger } from './fundingSourceLink'

type Draft =
  | { kind: 'create'; fields: BankOwnerMovementInput; submissionId: string | null }
  | { kind: 'revise'; fields: BankOwnerMovementInput; reason: string }
  | { kind: 'void'; reason: string }

const props = defineProps<{ refreshVersion: number; reviewingEntryId: string | null; linkedMovementId?: string; ledgerYear?: number; fundingYear?: number }>()
const emit = defineEmits<{ reviewEntry: [id: string, event: MouseEvent]; changed: [] }>()
const { t } = useI18n()
const router = inject(routerKey, undefined)
const yearInput = ref('')
const year = ref<number | null>(null)
const includeVoided = ref(false)
const linkedFundingYear = ref(props.fundingYear)
watch([() => props.fundingYear, () => router?.currentRoute.value.query.funding_source], ([linked]) => {
  linkedFundingYear.value = linked
})
const fundingYear = computed(() => {
  const selected = linkedFundingYear.value ?? year.value ?? props.ledgerYear
  return selected != null && selected >= 2000 && selected <= 2100
    ? selected : new Date().getFullYear()
})
const list = ref<BankOwnerMovementList | null>(null)
const showsAnnualBookContributions = computed(() => {
  const selected = list.value?.year
  return selected != null && selected >= 2000 && selected <= 2100
})
const listLoading = ref(false)
const listFailed = ref(false)
const localFundingRefresh = ref(0)
let listRequest = 0
const selectedId = ref<string | null>(null)
const draft = ref<Draft | null>(null)
const bankCandidates = ref<BankOwnerBankCandidate[] | null>(null)
const confirmedDistinct = ref(false)
const notice = ref<string | null>(null)
const openingButton = ref<HTMLElement | null>(null)
const movementDatePicker = ref<{ focus: () => void } | null>(null)
const directionOptions = computed(() => (['CONTRIBUTION', 'DRAWING'] as const).map(value => ({
  value,
  label: t(`bankDecision.direction.${value}`),
})))

const decision = useBankDecisionDetail<BankOwnerMovementDetail>(currentConflict => {
  const id = currentConflict?.code === 'BANK_OWNER_SUBMISSION_CONFLICT'
    ? currentConflict.current_movement_id : selectedId.value
  if (!id) throw new Error('No owner movement selected')
  return readBankOwnerMovement(id)
}, refreshLedgerDecisions, (previous, next) => !!draft.value && previous.current.version !== next.current.version)
const { detail, loading, loadFailed, saving, busy, errorKey, conflict, closedYearConflict, needsReview, canReviewLatest } = decision

const submissionConflict = computed(() => conflict.value?.code === 'BANK_OWNER_SUBMISSION_CONFLICT')
const canOpen = computed(() => !busy.value && !draft.value)
const canChange = computed(() => detail.value?.current.origin === 'MANUAL' &&
  detail.value.current.status === 'ACTIVE' && !detail.value.current.bank_entry_id)
const canSave = computed(() => {
  const input = draft.value
  if (!input || busy.value || loadFailed.value || needsReview.value) return false
  if (input.kind !== 'create' && (!canChange.value || !input.reason.trim())) return false
  if (input.kind === 'void') return true
  if (bankCandidates.value?.length && !confirmedDistinct.value) return false
  return !!(input.fields.movement_date && input.fields.amount.trim() && input.fields.explanation.trim())
})

async function loadList() {
  const request = ++listRequest
  listLoading.value = true
  listFailed.value = false
  try {
    const response = await readBankOwnerMovements(year.value, includeVoided.value)
    if (request === listRequest) list.value = response
  } catch {
    if (request === listRequest) listFailed.value = true
  } finally {
    if (request === listRequest) listLoading.value = false
  }
}

function refreshLedgerDecisions() {
  localFundingRefresh.value++
  void loadList()
  emit('changed')
}

function applyYear() {
  const next = yearInput.value === '' ? null : Number(yearInput.value)
  if (next !== null && (!Number.isInteger(next) || next < 1 || next > 9999)) return
  if (next !== year.value) list.value = null
  year.value = next
  linkedFundingYear.value = undefined
  void loadList()
}

function changeVoidedVisibility() {
  list.value = null
  void loadList()
}

function focusField(id: string) {
  void nextTick(() => document.getElementById(id)?.focus())
}

function clearBankCandidateReview() {
  bankCandidates.value = null
  confirmedDistinct.value = false
}

function openMovement(movement: BankOwnerMovement, event: MouseEvent) {
  if (!canOpen.value) return
  if (movement.origin === 'BANK') {
    if (movement.bank_entry_id) emit('reviewEntry', movement.bank_entry_id, event)
    return
  }
  openManualMovement(movement.id, event.currentTarget as HTMLElement)
}

function openManualMovement(id: string, origin: HTMLElement | null) {
  openingButton.value = origin
  decision.clearFeedback()
  selectedId.value = id
  detail.value = null
  notice.value = null
  focusField('bank-owner-detail')
  void decision.reload()
}

function startCreate(event: MouseEvent) {
  if (!canOpen.value) return
  openingButton.value = event.currentTarget as HTMLElement
  decision.clearFeedback()
  selectedId.value = null
  detail.value = null
  loadFailed.value = false
  notice.value = null
  draft.value = {
    kind: 'create',
    fields: { movement_date: '', direction: 'CONTRIBUTION', amount: '', explanation: '', evidence: '' },
    submissionId: null,
  }
  void nextTick(() => movementDatePicker.value?.focus())
}

function startRevision() {
  if (!canOpen.value || !canChange.value || !detail.value) return
  decision.clearFeedback()
  notice.value = null
  const { movement_date, direction, amount, explanation, evidence } = detail.value.current
  draft.value = { kind: 'revise', fields: { movement_date, direction, amount, explanation, evidence }, reason: '' }
  void nextTick(() => movementDatePicker.value?.focus())
}

function startVoid() {
  if (!canOpen.value || !canChange.value) return
  decision.clearFeedback()
  notice.value = null
  draft.value = { kind: 'void', reason: '' }
  focusField('bank-owner-reason')
}

function closeDetail() {
  draft.value = null
  clearBankCandidateReview()
  detail.value = null
  selectedId.value = null
  loadFailed.value = false
  notice.value = null
  decision.clearFeedback()
  void nextTick(() => {
    const origin = openingButton.value
    openingButton.value = null
    const fallback = origin?.hasAttribute('data-funding-source-link') ? 'private-funding-heading' : 'bank-owner-add'
    const destination = origin?.isConnected ? origin : document.getElementById(fallback)
    destination?.focus()
  })
}

function cancelDraft() {
  if (draft.value?.kind === 'create') {
    closeDetail()
    return
  }
  draft.value = null
  clearBankCandidateReview()
  decision.clearFeedback()
  focusField('bank-owner-detail')
}

function openSavedMovement() {
  if (!submissionConflict.value || !canReviewLatest.value || !detail.value) return
  selectedId.value = detail.value.current.id
  draft.value = null
  decision.clearFeedback()
  focusField('bank-owner-detail')
}

async function saveMovement() {
  const input = draft.value
  if (!input || !canSave.value) return
  const saved = await decision.save(() => {
    if (input.kind === 'void') {
      const { id, version } = detail.value!.current
      return voidBankOwnerMovement(id, { expected_version: version, reason: input.reason })
    }
    const fields = {
      ...input.fields,
      evidence: input.fields.evidence?.trim() || null,
      ...(confirmedDistinct.value && bankCandidates.value?.length ? {
        distinct_bank_versions: Object.fromEntries(bankCandidates.value.map(candidate =>
          [candidate.entry_id, candidate.classification_version])),
      } : {}),
    }
    if (input.kind === 'create') {
      input.submissionId ??= secureUuid()
      return createBankOwnerMovement({ ...fields, client_submission_id: input.submissionId })
    }
    const { id, version } = detail.value!.current
    return reviseBankOwnerMovement(id, { ...fields, expected_version: version, reason: input.reason })
  }, currentConflict => {
    if (currentConflict.code !== 'BANK_OWNER_BANK_CANDIDATES_CONFLICT' || !currentConflict.bank_candidates) return false
    bankCandidates.value = currentConflict.bank_candidates
    confirmedDistinct.value = false
    focusField(bankCandidates.value.length ? 'bank-owner-bank-candidates' : 'bank-owner-save')
    refreshLedgerDecisions()
    return true
  })
  if (!saved) {
    if (submissionConflict.value && loadFailed.value) void loadList()
    return
  }
  selectedId.value = detail.value!.current.id
  draft.value = null
  clearBankCandidateReview()
  notice.value = input.kind === 'void' ? 'bankDecision.movementVoided' : 'bankDecision.movementSaved'
  focusField('bank-owner-detail')
}

onMounted(() => {
  void loadList()
  if (props.linkedMovementId && canOpen.value) openManualMovement(props.linkedMovementId, null)
})
watch([() => props.linkedMovementId, () => router?.currentRoute.value], ([id, current], [previousId, previousRoute]) => {
  if (!id || !canOpen.value) return
  if (id === previousId && !fundingSourceRouteChanged(current, previousRoute)) return
  const origin = fundingSourceTrigger(router, current)
  if (selectedId.value === id) {
    openingButton.value = origin
    focusField('bank-owner-detail')
  } else openManualMovement(id, origin)
})
watch(() => props.refreshVersion, () => {
  clearBankCandidateReview()
  void loadList()
  if (selectedId.value || submissionConflict.value) decision.refresh()
})
watch(conflict, currentConflict => {
  if (currentConflict) clearBankCandidateReview()
})
</script>

<template>
  <n-card tag="section" class="bank-owner-card" aria-labelledby="bank-owner-heading">
    <template #header>
      <h2 id="bank-owner-heading" class="bank-section-title">{{ t('bankDecision.ownerMovements') }}</h2>
    </template>
    <form @submit.prevent="applyYear">
      <n-space align="center" wrap>
        <n-button id="bank-owner-add" :disabled="!canOpen" @click="startCreate">
          {{ t('bankDecision.recordMovement') }}
        </n-button>
        <n-form-item :label="t('bankDecision.ownerYear')" :label-props="{ for: 'bank-owner-year' }"
          label-placement="left" :show-feedback="false">
          <n-input v-model:value="yearInput" class="bank-decision-year" clearable
            :input-props="{ id: 'bank-owner-year', inputmode: 'numeric', pattern: '[0-9]{1,4}' }"
            :placeholder="t('bankDecision.allYears')" />
        </n-form-item>
        <n-button attr-type="submit" :disabled="listLoading">{{ t('bankDecision.applyYear') }}</n-button>
        <n-checkbox v-model:checked="includeVoided" @update:checked="changeVoidedVisibility">
          {{ t('bankDecision.showVoided') }}
        </n-checkbox>
      </n-space>
    </form>
    <p v-if="listLoading" role="status">{{ t('bankDecision.ownerLoading') }}</p>
    <n-alert v-if="listFailed" role="alert" type="error">
      {{ t('bankDecision.ownerLoadFailed') }}
      <n-button text @click="loadList">{{ t('common.retry') }}</n-button>
    </n-alert>

    <n-card v-if="selectedId || draft" size="small">
      <div class="bank-decision-stack">
        <h3 id="bank-owner-detail" tabindex="-1">
          {{ t(draft?.kind === 'create' ? 'bankDecision.recordMovement' : 'bankDecision.movementDetails') }}
        </h3>
        <BankDecisionFeedback
          :loading="loading"
          :load-failed="loadFailed"
          :error-key="errorKey"
          :conflict-code="submissionConflict ? undefined : conflict?.code"
          :closed-year-conflict="closedYearConflict"
          :review-changed="needsReview && !conflict"
          :can-review-latest="!submissionConflict && canReviewLatest"
          @retry="decision.reload"
          @accept-latest="decision.acceptLatest"
        />
        <n-alert v-if="submissionConflict" role="alert" type="warning">
          {{ t('bankDecision.submissionConflict') }}
          <n-button v-if="canReviewLatest && detail" @click="openSavedMovement">
            {{ t('bankDecision.openSavedMovement') }}
          </n-button>
        </n-alert>
        <n-alert v-if="notice" type="success">{{ t(notice) }}</n-alert>
        <template v-if="detail">
          <h4 v-if="submissionConflict">{{ t('bankDecision.savedMovement') }}</h4>
          <BankOwnerMovementFacts :movement="detail.current" />
          <div v-if="detail.current.bank_entry_id" class="bank-decision-actions">
            <p>{{ t('bankDecision.linkedBankEvidence') }}</p>
            <n-button
              v-if="!draft"
              :disabled="busy || (!!reviewingEntryId && reviewingEntryId !== detail.current.bank_entry_id)"
              @click="$emit('reviewEntry', detail.current.bank_entry_id, $event)"
            >{{ t('bankDecision.viewBankEvidence') }}</n-button>
          </div>
          <p v-if="draft && draft.kind !== 'create' && !canChange">{{ t('bankDecision.movementUnavailable') }}</p>
        </template>
        <form v-if="draft" class="bank-decision-stack bank-decision-form" @submit.prevent="saveMovement">
          <h4 v-if="submissionConflict">{{ t('bankDecision.submissionDraft') }}</h4>
          <template v-if="draft.kind !== 'void'">
            <n-form-item :label="t('bankDecision.movementDate')" :label-props="{ id: 'bank-owner-date-label' }" required>
              <n-date-picker
                id="bank-owner-date"
                ref="movementDatePicker"
                :formatted-value="draft.fields.movement_date || null"
                type="date"
                format="yyyy-MM-dd"
                value-format="yyyy-MM-dd"
                placeholder="YYYY-MM-DD"
                role="group"
                aria-labelledby="bank-owner-date-label"
                :disabled="saving || submissionConflict"
                @update:formatted-value="draft.fields.movement_date = $event ?? ''; clearBankCandidateReview()"
              />
            </n-form-item>
            <n-form-item :label="t('bankDecision.directionLabel')" :label-props="{ for: 'bank-owner-direction' }">
              <n-select
                v-model:value="draft.fields.direction"
                :input-props="{ id: 'bank-owner-direction' }"
                :options="directionOptions"
                :disabled="saving || submissionConflict"
                filterable
                @update:value="clearBankCandidateReview"
              />
            </n-form-item>
            <n-form-item :label="t('bankLedger.entryAmount')" :label-props="{ for: 'bank-owner-amount' }" required>
              <n-input
                v-model:value="draft.fields.amount"
                :input-props="{ id: 'bank-owner-amount', inputmode: 'decimal', required: true }"
                :placeholder="t('bankLedger.amountPlaceholder')"
                :disabled="saving || submissionConflict"
                @update:value="clearBankCandidateReview"
              />
            </n-form-item>
            <n-form-item :label="t('bankDecision.explanation')" :label-props="{ for: 'bank-owner-explanation' }" required>
              <n-input
                v-model:value="draft.fields.explanation" type="textarea"
                :input-props="{ id: 'bank-owner-explanation', required: true }"
                :disabled="saving || submissionConflict"
                @update:value="confirmedDistinct = false"
              />
            </n-form-item>
            <n-form-item :label="t('bankDecision.optionalEvidence')" :label-props="{ for: 'bank-owner-evidence' }">
              <n-input
                :value="draft.fields.evidence ?? ''" type="textarea"
                :input-props="{ id: 'bank-owner-evidence' }"
                :disabled="saving || submissionConflict"
                @update:value="draft.fields.evidence = $event; confirmedDistinct = false"
              />
            </n-form-item>
          </template>
          <p v-else>{{ t('bankDecision.voidHint') }}</p>
          <n-form-item v-if="draft.kind !== 'create'" :label="t('bankDecision.reason')"
            :label-props="{ for: 'bank-owner-reason' }" required>
            <n-input
              v-model:value="draft.reason" type="textarea" :input-props="{ id: 'bank-owner-reason', required: true }"
              :disabled="saving"
              @update:value="confirmedDistinct = false"
            />
          </n-form-item>
          <section
            v-if="bankCandidates?.length"
            class="bank-decision-stack"
            aria-labelledby="bank-owner-bank-candidates"
          >
            <h4 id="bank-owner-bank-candidates" tabindex="-1">{{ t('bankDecision.matchingBankEntries') }}</h4>
            <p>{{ t(draft.kind === 'revise' ? 'bankDecision.keepBankRevision' : 'bankDecision.keepBankMovement') }}</p>
            <ul class="bank-decision-history">
              <li v-for="candidate in bankCandidates" :key="candidate.entry_id" class="bank-decision-stack">
                <dl class="bank-decision-facts">
                  <div>
                    <dt>{{ t('bankDecision.ownerEquityDate') }}</dt>
                    <dd><time :datetime="candidate.movement_date">{{ candidate.movement_date }}</time></dd>
                  </div>
                  <div>
                    <dt>{{ t('bankDecision.directionLabel') }}</dt>
                    <dd>{{ t(`bankDecision.direction.${candidate.direction}`) }}</dd>
                  </div>
                  <div>
                    <dt>{{ t('bankLedger.entryAmount') }}</dt>
                    <dd>{{ candidate.amount }}</dd>
                  </div>
                  <div v-for="date in candidate.matched_dates" :key="date.kind">
                    <dt>{{ t(`bankImport.date.${date.kind}`) }}</dt>
                    <dd><time :datetime="date.date">{{ date.date }}</time></dd>
                  </div>
                </dl>
                <p v-if="candidate.linked_manual_movement_id">{{ t('bankDecision.bankCandidateLinked') }}</p>
                <div>
                  <n-button
                    :disabled="busy || (!!reviewingEntryId && reviewingEntryId !== candidate.entry_id)"
                    @click="$emit('reviewEntry', candidate.entry_id, $event)"
                  >{{ t('bankDecision.reviewMatchingBankEntry') }}</n-button>
                </div>
              </li>
            </ul>
            <n-checkbox v-model:checked="confirmedDistinct" :disabled="busy || loadFailed || needsReview">
              {{ t('bankDecision.confirmDistinctBankEntries') }}
            </n-checkbox>
          </section>
          <p v-else-if="bankCandidates" role="status">{{ t('bankDecision.bankCandidatesCleared') }}</p>
          <div class="bank-decision-actions">
            <n-button :disabled="busy" @click="cancelDraft">{{ t('common.cancel') }}</n-button>
            <n-button
              id="bank-owner-save"
              attr-type="submit" :type="draft.kind === 'void' ? 'error' : 'primary'"
              :loading="saving" :disabled="!canSave"
            >
              {{ t(draft.kind === 'void' ? 'bankDecision.confirmVoid' : 'bankDecision.saveMovement') }}
            </n-button>
          </div>
        </form>
        <div v-else class="bank-decision-actions">
          <template v-if="canChange">
            <n-button :disabled="busy || loadFailed" @click="startRevision">{{ t('bankDecision.reviseMovement') }}</n-button>
            <n-button :disabled="busy || loadFailed" @click="startVoid">{{ t('bankDecision.voidMovement') }}</n-button>
          </template>
          <n-button :disabled="busy" @click="closeDetail">{{ t('bankDecision.closeMovement') }}</n-button>
        </div>
        <template v-if="detail">
          <h4>{{ t('bankDecision.movementHistory') }}</h4>
          <ol class="bank-decision-history">
            <li v-for="revision in detail.history" :key="revision.version">
              <p>
                <strong>{{ t(`bankDecision.action.${revision.action}`) }}</strong>
                · {{ t('bankDecision.version', { version: revision.version }) }}
                · <time :datetime="revision.changed_at">{{ revision.changed_at }}</time>
              </p>
              <p>{{ t('bankDecision.actor', { id: revision.actor_id }) }}</p>
              <p>{{ t('bankDecision.auditReason', { reason: revision.reason }) }}</p>
              <p v-if="revision.bank_entry_id">{{ t('bankDecision.bankEntryId', { id: revision.bank_entry_id }) }}</p>
              <BankOwnerMovementFacts :movement="revision" />
            </li>
          </ol>
        </template>
      </div>
    </n-card>

    <template v-if="list">
      <p id="bank-owner-summary-period">
        {{ list.year === null ? t('bankDecision.allYears') : t('bankDecision.yearLabel', { year: list.year }) }}
      </p>
      <dl class="bank-decision-facts bank-owner-totals" aria-labelledby="bank-owner-summary-period"
        :aria-describedby="showsAnnualBookContributions ? 'bank-owner-contribution-scope' : undefined">
        <div>
          <dt>{{ t(showsAnnualBookContributions ? 'bankDecision.annualBookContributions' : 'bankDecision.movementContributions') }}</dt>
          <dd><IncomeTaxAmount :amount="list.contributions" /> {{ list.contribution_currency ?? 'EUR' }}</dd>
        </div>
        <div>
          <dt>{{ t('bankDecision.drawings') }}</dt>
          <dd>{{ list.drawings }} EUR</dd>
        </div>
      </dl>
      <p v-if="showsAnnualBookContributions" id="bank-owner-contribution-scope">
        {{ t('bankDecision.annualBookContributionScope') }}
      </p>
      <n-empty v-if="!list.items.length" :description="t('bankDecision.noMovements')" />
      <div v-else class="bank-decision-overflow" tabindex="0" role="region" aria-labelledby="bank-owner-heading">
        <n-table>
          <thead>
            <tr>
              <th scope="col">{{ t('bankDecision.movementDate') }}</th>
              <th scope="col">{{ t('bankDecision.directionLabel') }}</th>
              <th scope="col">{{ t('bankLedger.entryAmount') }}</th>
              <th scope="col">{{ t('bankDecision.explanation') }}</th>
              <th scope="col">{{ t('bankDecision.originLabel') }}</th>
              <th v-if="includeVoided" scope="col">{{ t('bankDecision.statusLabel') }}</th>
              <th scope="col">{{ t('bankDecision.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="movement in list.items" :key="movement.id">
              <td><time :datetime="movement.movement_date">{{ movement.movement_date }}</time></td>
              <td>{{ t(`bankDecision.direction.${movement.direction}`) }}</td>
              <td>{{ movement.amount }}</td>
              <td>{{ movement.explanation }}</td>
              <td>{{ t(movement.origin === 'MANUAL' && movement.bank_entry_id
                ? 'bankDecision.linkedOrigin' : `bankDecision.origin.${movement.origin}`) }}</td>
              <td v-if="includeVoided">
                {{ t(movement.status === 'VOID' ? 'bankDecision.voided' : 'bankDecision.active') }}
              </td>
              <td>
                <n-button
                  size="small"
                  :disabled="!canOpen || (movement.origin === 'BANK'
                    && (!!reviewingEntryId && reviewingEntryId !== movement.bank_entry_id))"
                  @click="openMovement(movement, $event)"
                >
                  {{ t(movement.origin === 'MANUAL' ? 'bankDecision.viewMovement' : 'bankDecision.reviewEntry') }}
                </n-button>
              </td>
            </tr>
          </tbody>
        </n-table>
      </div>
    </template>
    <BankPrivateFunding :year="fundingYear" :refresh-version="refreshVersion + localFundingRefresh"
      :deep-link="!!linkedFundingYear" @saved="loadList" />

  </n-card>
</template>

<style src="./bankPage.css" scoped></style>
<style src="./bankLedgerDecisions.css" scoped></style>
<style scoped>
.bank-owner-card { min-width: 0; max-width: 100%; }
.bank-owner-card :deep(> .n-card__content) {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 12px;
  min-width: 0;
}
.bank-owner-card :deep(> .n-card__content) > :is(p, dl) {
  margin: 0;
}
.bank-owner-totals {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 32px;
}
.bank-owner-totals dt,
#bank-owner-contribution-scope {
  overflow-wrap: anywhere;
}
</style>
