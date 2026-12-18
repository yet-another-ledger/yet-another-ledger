<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCheckbox, NFormItem, NInput, NSelect, NTag, type InputInst } from 'naive-ui'
import {
  confirmBankBusinessLinks,
  readBankBusinessLinkConflict,
  readBankBusinessLinks,
  searchBankBusinessLinks,
  removeBankBusinessLinks,
  type BankBusinessLinkCandidate,
  type BankBusinessLinkKind,
  type BankBusinessLinks,
  type BankBusinessLinkTarget,
  type BankBatchReceipt,
  type BankReviewDetail,
  type BankReviewedPlan,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import { ApiError } from '../../api/http'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import RouteButton from '../../components/RouteButton.vue'
import { formatDate } from '../../utils/date'
import BankBatchClassification from './BankBatchClassification.vue'
import BankBusinessLinkSnapshot from './BankBusinessLinkSnapshot.vue'
import BankBusinessLinkTargetFacts from './BankBusinessLinkTargetFacts.vue'

const props = defineProps<{
  entryId: string
  advancing?: boolean
  version?: number
  readOnly?: boolean
  paymentNavigationBlocked?: boolean
  reviewedEntry?: BankReviewDetail
  sourceName: (id: string) => string
}>()
const emit = defineEmits<{
  saving: [active: boolean]
  dirty: [active: boolean]
  changed: [version: number]
  refreshReview: []
}>()
const { t } = useI18n()
const kinds = ['INVOICE', 'PAYMENT', 'REFUND', 'PURCHASE'] as const satisfies readonly BankBusinessLinkKind[]
const targetLimit = 50

const heading = ref<HTMLElement | null>(null)
const removalInput = ref<InputInst | null>(null)
const detail = shallowRef<BankBusinessLinks | null>(null)
const observedVersion = ref(0)
const loading = ref(false)
const loadFailed = ref(false)
const saving = ref(false)
const writeError = ref<string | null>(null)
const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
const notice = ref<string | null>(null)
const review = ref<{ version: number; message: string } | null>(null)
const searchKind = ref<BankBusinessLinkKind | null>(null)
const searchOptions = computed(() => [
  ...kinds.map(value => ({ value, label: t(`bankBusinessLinks.kind.${value}`) })),
])
const searchText = ref('')
const searchResults = shallowRef<BankBusinessLinkCandidate[] | null>(null)
const searching = ref(false)
const searchFailed = ref(false)
const selected = ref<Array<{ target: BankBusinessLinkTarget; allocation: string }>>([])
const reason = ref('')
const removing = ref(false)
const removalReason = ref('')

const busy = computed(() => loading.value || searching.value || saving.value || props.advancing)
const minimumVersion = computed(() => Math.max(props.version ?? 0, observedVersion.value))
const controlsDisabled = computed(() => busy.value || loadFailed.value ||
  (detail.value?.version ?? 0) < minimumVersion.value)
const canWrite = computed(() => !props.readOnly && !controlsDisabled.value && !review.value && !!detail.value)
const hasLinkDraft = computed(() => !!selected.value.length || !!reason.value.trim())
const paymentNavigationDisabled = computed(() => controlsDisabled.value || hasLinkDraft.value ||
  removing.value || props.paymentNavigationBlocked)
const canSearch = computed(() => !props.readOnly && !controlsDisabled.value && !!(searchKind.value || searchText.value.trim()))
const canConfirm = computed(() => canWrite.value && !detail.value?.confirmed &&
  selected.value.length > 0 && !!reason.value.trim())
const reviewed = computed(() => {
  const entry = props.reviewedEntry
  const current = detail.value
  if (!entry?.batch_version || !current || current.version !== entry.link_version || current.confirmed ||
    !selected.value.length) return undefined
  return {
    entry_id: props.entryId, entry_version: entry.batch_version, expected_version: current.version,
    reason: reason.value.trim(), targets: selected.value.map(({ target, allocation }) => ({
      kind: target.kind, id: target.id, allocated_amount: allocation.trim() || undefined,
    })),
  } satisfies Pick<BankReviewedPlan, 'entry_id' | 'entry_version' | 'expected_version' | 'targets' | 'reason'>
})
const reviewedAccountLabels = computed(() => {
  const sourceId = props.reviewedEntry?.source_id
  return sourceId ? new Map([[sourceId, props.sourceName(sourceId)]]) : undefined
})
const reviewedVersion = computed(() => JSON.stringify(reviewed.value ?? null))
async function reviewedSaved(receipt: BankBatchReceipt) {
  const version = receipt.items[0]?.after_link_version
  if (version) emit('changed', version)
  clearLinkDraft()
  searchResults.value = null
  notice.value = 'bankBatch.reviewedSaved'
  await reload()
  void nextTick(() => heading.value?.focus())
}
const canRemove = computed(() => canWrite.value && !!detail.value?.confirmed && !!removalReason.value.trim())
const selectedSuggestion = computed(() => detail.value?.match?.suggested)
const candidateGroups = computed(() => {
  const suggested = selectedSuggestion.value
  const alternatives = (detail.value?.candidates ?? []).filter(candidate =>
    !suggested || targetKey(candidate) !== targetKey(suggested))
  return [
    ...(suggested ? [{ key: 'suggestion', title: 'suggestion', empty: 'noSuggestions', candidates: [suggested] }] : []),
    { key: 'suggestions', title: suggested ? 'alternatives' : 'suggested',
      empty: 'noSuggestions', candidates: suggested && !alternatives.length ? null : alternatives },
    { key: 'manual', title: 'searchResults', empty: 'noSearchResults', candidates: searchResults.value },
  ]
})

function observeVersion(version: number) {
  if (version <= Math.max(detail.value?.version ?? 0, observedVersion.value)) return
  observedVersion.value = version
  searchResults.value = null
  emit('changed', version)
}

async function reload() {
  loading.value = true
  loadFailed.value = false
  try {
    const next = await (props.readOnly
      ? readBankBusinessLinks(props.entryId)
      : searchBankBusinessLinks(props.entryId, {}))
    if (next.version < Math.max(detail.value?.version ?? 0, minimumVersion.value, review.value?.version ?? 0)) {
      loadFailed.value = true
      return
    }
    if (detail.value && next.version > detail.value.version && (hasLinkDraft.value || removing.value)) {
      review.value ??= { version: next.version, message: 'bankBusinessLinks.changed' }
    }
    observeVersion(next.version)
    detail.value = next
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

async function searchManual() {
  if (!canSearch.value) return
  searching.value = true
  searchFailed.value = false
  searchResults.value = null
  try {
    const next = await searchBankBusinessLinks(props.entryId, {
      kind: searchKind.value || undefined, text: searchText.value.trim() || undefined,
    })
    if (detail.value && next.version > detail.value.version) {
      if (hasLinkDraft.value || removing.value) {
        review.value = { version: next.version, message: 'bankBusinessLinks.changed' }
      }
      observeVersion(next.version)
      await reload()
    }
    if (next.version >= Math.max(minimumVersion.value, detail.value?.version ?? 0)) {
      searchResults.value = next.candidates
    }
  } catch {
    searchFailed.value = true
  } finally {
    searching.value = false
  }
}

function targetKey(target: BankBusinessLinkTarget) {
  return `${target.kind}/${target.id}`
}

function isSelected(target: BankBusinessLinkTarget) {
  return selected.value.some(item => targetKey(item.target) === targetKey(target))
}

function removeSelected(target: BankBusinessLinkTarget) {
  selected.value = selected.value.filter(item => targetKey(item.target) !== targetKey(target))
}

function toggleTarget(target: BankBusinessLinkTarget) {
  if (isSelected(target)) removeSelected(target)
  else if (selected.value.length < targetLimit) selected.value.push({ target, allocation: '' })
}

function beginRemoval() {
  if (!canWrite.value) return
  removing.value = true
  notice.value = null
  void nextTick(() => removalInput.value?.focus())
}

function clearRemoval() {
  removing.value = false
  removalReason.value = ''
}

function clearLinkDraft() {
  selected.value = []
  reason.value = ''
}

async function save(action: 'confirm' | 'remove') {
  const current = detail.value
  if (!current || (action === 'confirm' ? !canConfirm.value : !canRemove.value)) return
  saving.value = true
  writeError.value = null
  closedYearConflict.value = null
  notice.value = null
  try {
    if (action === 'confirm') {
      detail.value = await confirmBankBusinessLinks(props.entryId, {
        expected_version: current.version,
        reason: reason.value.trim(),
        targets: selected.value.map(({ target, allocation }) => ({
          kind: target.kind,
          id: target.id,
          allocated_amount: allocation.trim() || undefined,
        })),
      })
      clearLinkDraft()
      clearRemoval()
    } else {
      detail.value = await removeBankBusinessLinks(props.entryId, {
        expected_version: current.version, reason: removalReason.value.trim(),
      })
      clearRemoval()
      await reload()
    }
    notice.value = action === 'confirm' ? 'bankBusinessLinks.confirmedNotice' : 'bankBusinessLinks.removedNotice'
    searchResults.value = null
    emit('changed', detail.value.version)
    void nextTick(() => heading.value?.focus())
  } catch (error) {
    closedYearConflict.value = readClosedBookYearConflict(error)
    if (closedYearConflict.value) return
    const conflict = readBankBusinessLinkConflict(error)
    if (conflict) {
      const message = `bankBusinessLinks.conflict.${conflict.code}`
      if (conflict.current_version !== current.version || conflict.code === 'BANK_BUSINESS_LINK_VERSION_CONFLICT' ||
        conflict.code === 'BANK_BUSINESS_LINK_ALREADY_CONFIRMED' || conflict.code === 'BANK_BUSINESS_LINK_NOT_CONFIRMED') {
        review.value = { version: conflict.current_version, message }
        observeVersion(conflict.current_version)
        await reload()
      } else {
        writeError.value = message
      }
    } else if (error instanceof ApiError && error.status === 422) {
      writeError.value = 'bankBusinessLinks.invalidInput'
    } else if (error instanceof ApiError && error.status === 404) {
      writeError.value = 'bankBusinessLinks.recordUnavailable'
    } else {
      writeError.value = 'bankBusinessLinks.writeFailed'
    }
  } finally {
    saving.value = false
  }
}

watch([searchText, searchKind], () => {
  searchResults.value = null
  searchFailed.value = false
})
watch(saving, active => emit('saving', active))
watch(() => hasLinkDraft.value || removing.value, active => emit('dirty', active))
watch([() => props.version, busy], () => {
  if (!busy.value && !loadFailed.value && (detail.value?.version ?? 0) < (props.version ?? 0)) void reload()
})
onMounted(() => {
  heading.value?.focus()
  void reload()
})
</script>

<template>
  <section class="bank-decision-stack bank-business-links" aria-labelledby="bank-business-links-heading">
    <h4 id="bank-business-links-heading" ref="heading" tabindex="-1">
      {{ t(readOnly ? 'bankBusinessLinks.history' : 'bankBusinessLinks.title') }}
    </h4>
    <p v-if="loading" role="status">{{ t('bankBusinessLinks.loading') }}</p>
    <n-alert v-if="loadFailed" type="error" role="alert">
      {{ t('bankBusinessLinks.loadFailed') }}
      <n-button text :disabled="busy" @click="reload">{{ t('common.retry') }}</n-button>
    </n-alert>
    <n-alert v-if="review" type="warning" role="alert">
      <p>{{ t(review.message) }} {{ t('bankBusinessLinks.reviewHint') }}</p>
      <n-button v-if="!controlsDisabled && detail" @click="review = null">{{ t('bankBusinessLinks.useLatest') }}</n-button>
    </n-alert>
    <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
    <n-alert v-if="writeError" type="error" role="alert">{{ t(writeError) }}</n-alert>
    <p v-if="notice" role="status">{{ t(notice) }}</p>

    <template v-if="detail && !readOnly">
      <section v-if="detail.confirmed" class="bank-decision-stack" aria-labelledby="bank-business-confirmed">
        <h5 id="bank-business-confirmed">{{ t('bankBusinessLinks.confirmed') }}</h5>
        <BankBusinessLinkSnapshot :link="detail.confirmed" :currency="detail.currency" />
        <div v-if="!removing" class="bank-decision-actions">
          <n-button :disabled="!canWrite" @click="beginRemoval">{{ t('bankBusinessLinks.remove') }}</n-button>
        </div>
      </section>
      <div v-else class="bank-decision-stack">
        <p>{{ t('bankBusinessLinks.noLink') }}</p>
        <p>{{ t('bankBusinessLinks.draftBankAmount', { currency: detail.currency, amount: detail.bank_amount }) }}</p>
      </div>

      <form v-if="removing" class="bank-decision-stack bank-decision-form" @submit.prevent="save('remove')">
        <n-form-item :label="t('bankBusinessLinks.removalReason')"
          :label-props="{ for: 'bank-business-removal-reason' }" required>
          <n-input ref="removalInput" v-model:value="removalReason" type="textarea"
            :input-props="{ id: 'bank-business-removal-reason', required: true }" :disabled="busy" />
        </n-form-item>
        <div class="bank-decision-actions">
          <n-button :disabled="busy" @click="clearRemoval">{{ t('common.cancel') }}</n-button>
          <n-button attr-type="submit" type="error" :loading="saving" :disabled="!canRemove">
            {{ t('bankBusinessLinks.confirmRemoval') }}
          </n-button>
        </div>
      </form>

      <section v-if="detail.match" class="bank-decision-stack" aria-labelledby="bank-match-summary">
        <h5 id="bank-match-summary">{{ t('bankBusinessLinks.matchAssessment') }}</h5>
        <div class="bank-decision-actions">
          <n-tag :type="detail.match.status === 'high_confidence' ? 'success' : 'default'">
            {{ t(`bankWorklist.views.${detail.match.status}`) }}
          </n-tag>
          <small>{{ t('bankBusinessLinks.ruleVersion', { version: detail.match.rule_version }) }}</small>
        </div>
        <ul v-if="detail.match.reasons?.length">
          <li v-for="matchReason in detail.match.reasons" :key="matchReason">
            {{ t(`bankBusinessLinks.reasons.${matchReason}`) }}
          </li>
        </ul>
        <p v-if="detail.match.competing_entry_ids?.length">
          {{ t('bankBusinessLinks.competingCount', { count: detail.match.competing_entry_ids.length }) }}
        </p>
      </section>

      <template v-if="!detail.confirmed || hasLinkDraft">
        <form class="bank-decision-stack bank-decision-form" @submit.prevent="searchManual">
          <n-form-item :label="t('bankBusinessLinks.recordType')" :label-props="{ for: 'bank-business-kind' }">
            <n-select v-model:value="searchKind" clearable :placeholder="t('bankBusinessLinks.allTypes')" :options="searchOptions" :disabled="controlsDisabled"
              :input-props="{ id: 'bank-business-kind' }" filterable />
          </n-form-item>
          <n-form-item :label="t('bankBusinessLinks.searchLabel')" :label-props="{ for: 'bank-business-search' }">
            <n-input v-model:value="searchText" clearable :maxlength="200" :disabled="controlsDisabled"
              :input-props="{ id: 'bank-business-search' }" />
          </n-form-item>
          <div class="bank-decision-actions">
            <n-button attr-type="submit" :loading="searching" :disabled="!canSearch">{{ t('bankBusinessLinks.search') }}</n-button>
          </div>
          <p v-if="searchFailed" role="alert">{{ t('bankBusinessLinks.searchFailed') }}</p>
        </form>

        <template v-for="group in candidateGroups" :key="group.key">
          <section v-if="group.candidates" class="bank-decision-stack" :aria-labelledby="`bank-business-${group.key}`">
            <h5 :id="`bank-business-${group.key}`">{{ t(`bankBusinessLinks.${group.title}`) }}</h5>
            <p v-if="!group.candidates.length">{{ t(`bankBusinessLinks.${group.empty}`) }}</p>
            <ul v-else class="bank-business-candidates">
              <li v-for="candidate in group.candidates" :key="targetKey(candidate)">
                <n-checkbox class="bank-business-candidate" :checked="isSelected(candidate)"
                    :disabled="controlsDisabled || (selected.length === targetLimit && !isSelected(candidate))"
                    @update:checked="toggleTarget(candidate)"
                >
                  <span>
                    <BankBusinessLinkTargetFacts :target="candidate" />
                    <small v-for="source in candidate.match_sources" :key="source" class="bank-business-match">
                      {{ t(`bankBusinessLinks.match.${source}`) }}
                    </small>
                  </span>
                </n-checkbox>
                <div class="bank-match-facts">
                  <small v-for="matchReason in candidate.reasons" :key="matchReason">
                    {{ t(`bankBusinessLinks.reasons.${matchReason}`) }}
                  </small>
                  <small v-if="candidate.related_settlement_number">
                    {{ t('bankBusinessLinks.relatedInvoice', { number: candidate.related_settlement_number }) }}
                  </small>
                  <small v-if="candidate.bank_date && candidate.bank_date_kind">
                    {{ t('bankBusinessLinks.dateBasis', {
                      date: formatDate(candidate.bank_date),
                      meaning: t(`bankBusinessLinks.bankDateKind.${candidate.bank_date_kind}`),
                      days: candidate.date_gap,
                    }) }}
                  </small>
                  <small v-if="candidate.available_amount != null">
                    {{ t('bankBusinessLinks.available', { amount: candidate.available_amount }) }}
                  </small>
                  <small v-if="candidate.difference != null">
                    {{ t('bankBusinessLinks.signedDifference', { amount: candidate.difference }) }}
                  </small>
                  <template v-if="candidate.payment_invoice_id">
                    <n-button v-if="paymentNavigationDisabled" class="bank-payment-route-disabled" size="small" disabled>
                      {{ t('bankBusinessLinks.openPayments') }}
                    </n-button>
                    <RouteButton v-else size="small" wrap
                      :to="{ name: 'invoice-edit', params: { id: candidate.payment_invoice_id }, hash: '#invoice-payments' }">
                      {{ t('bankBusinessLinks.openPayments') }}
                    </RouteButton>
                  </template>
                </div>
              </li>
            </ul>
          </section>
        </template>

        <form v-if="hasLinkDraft" class="bank-decision-stack bank-decision-form" @submit.prevent="save('confirm')">
          <h5>{{ t('bankBusinessLinks.selected') }}</h5>
          <p v-if="selected.length === targetLimit">{{ t('bankBusinessLinks.selectionLimit', { count: targetLimit }) }}</p>
          <p v-if="detail.confirmed">{{ t('bankBusinessLinks.confirmedDraft') }}</p>
          <ul v-if="selected.length" class="bank-decision-history">
            <li v-for="item in selected" :key="targetKey(item.target)" class="bank-decision-stack">
              <div class="bank-decision-actions">
                <BankBusinessLinkTargetFacts :target="item.target" />
                <n-button
                  text :disabled="controlsDisabled"
                  :aria-label="t('bankBusinessLinks.removeSelection', { record: item.target.number || item.target.label || item.target.id })"
                  @click="removeSelected(item.target)"
                >{{ t('bankBusinessLinks.removeFromDraft') }}</n-button>
              </div>
              <n-form-item v-if="item.target.comparable_amount !== null"
                :label="t('bankBusinessLinks.allocationLabel', { currency: detail.currency })"
                :label-props="{ for: `bank-business-allocation-${targetKey(item.target)}` }">
                <n-input v-model:value="item.allocation" :disabled="controlsDisabled"
                  :input-props="{ id: `bank-business-allocation-${targetKey(item.target)}`, inputmode: 'decimal' }" />
              </n-form-item>
            </li>
          </ul>
          <n-form-item :label="t('bankBusinessLinks.linkReason')" :label-props="{ for: 'bank-business-reason' }" required>
            <n-input v-model:value="reason" type="textarea" :disabled="controlsDisabled"
              :input-props="{ id: 'bank-business-reason', required: true }" />
          </n-form-item>
          <div class="bank-decision-actions">
            <n-button :disabled="busy" @click="clearLinkDraft">{{ t('bankBusinessLinks.cancelDraft') }}</n-button>
            <n-button attr-type="submit" type="primary" :loading="saving && !removing" :disabled="!canConfirm">
              {{ t('bankBusinessLinks.confirm') }}
            </n-button>
            <bank-batch-classification :reviewed="reviewed" :account-labels="reviewedAccountLabels" :disabled="!canWrite"
              :selection-version="reviewedVersion" @saved="reviewedSaved" @refresh="emit('refreshReview')" />
          </div>
        </form>
      </template>

    </template>
    <p v-if="readOnly && detail && !detail.history.length">{{ t('bankBusinessLinks.noHistory') }}</p>
    <template v-if="detail?.history.length">
      <section class="bank-decision-stack" :aria-labelledby="readOnly ? 'bank-business-links-heading' : 'bank-business-history'">
        <h5 v-if="!readOnly" id="bank-business-history">{{ t('bankBusinessLinks.history') }}</h5>
        <ol class="bank-decision-history">
          <li v-for="revision in detail.history" :key="revision.version">
            <p>
              <strong>{{ t(`bankBusinessLinks.action.${revision.action}`) }}</strong>
              · {{ t('bankDecision.version', { version: revision.version }) }}
              · <time :datetime="revision.changed_at">{{ revision.changed_at }}</time>
            </p>
            <p>{{ t('bankDecision.auditReason', { reason: revision.reason }) }}</p>
            <p>{{ t('bankDecision.actor', { id: revision.actor_id }) }}</p>
            <details>
              <summary>{{ t('bankBusinessLinks.auditDetails') }}</summary>
              <BankBusinessLinkSnapshot :link="revision.link" :currency="detail.currency" :navigable="!readOnly" />
            </details>
          </li>
        </ol>
      </section>
    </template>
  </section>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>
<style scoped>
.bank-business-links {
  border-block: 1px solid var(--n-border-color, currentColor);
  padding-block: 1rem;
}

h5 {
  margin: 0;
  font-size: 1rem;
}

.bank-business-candidates {
  display: grid;
  gap: 0.5rem;
  list-style: none;
  margin: 0;
  padding: 0;
}

.bank-business-candidate {
  display: flex;
  align-items: flex-start;
}

.bank-business-match {
  display: block;
}

.bank-match-facts {
  display: grid;
  justify-items: start;
  gap: 0.25rem;
  padding-inline-start: 1.5rem;
  overflow-wrap: anywhere;
}

.bank-payment-route-disabled {
  max-width: 100%;
  height: auto;
  min-height: var(--n-height);
}

.bank-payment-route-disabled :deep(.n-button__content) {
  overflow-wrap: anywhere;
  white-space: normal;
}

details > summary {
  cursor: pointer;
  width: fit-content;
}
</style>
