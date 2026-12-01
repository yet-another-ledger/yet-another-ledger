<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NFormItem, NInput, NSelect, NTable, NTag } from 'naive-ui'
import {
  confirmBankOpening,
  readBankConflict,
  readBankLedger,
  registerBankSource,
  type BankLedger,
  type BankSource,
} from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'
import { useTheme } from '../../composables/useTheme'
import BankEntryReview from './BankEntryReview.vue'
import BankOwnerMovements from './BankOwnerMovements.vue'

interface SourceDraft {
  kind: 'source'
  label: string
  iban: string
  replaces_source_id: string | null
}

interface OpeningDraft {
  kind: 'opening'
  sourceId: string
  expected_version: number
  opening_date: string
  account_opened_on: string
  accountOpenedOnEdited: boolean
  account_closed_on: string
  account_closure_reference: string
  accountClosureEdited: boolean
  clearAccountClosure: boolean
  balance: string
  reason: string
}

const props = defineProps<{ linkedAccountId?: string; linkedEntryId?: string; linkedMovementId?: string }>()
const { t } = useI18n()
const { theme } = useTheme()
const ledger = ref<BankLedger | null>(null)
const draft = ref<SourceDraft | OpeningDraft | null>(null)
const loading = ref(false)
const saving = ref(false)
const loadFailed = ref(false)
const formError = ref<string | null>(null)
const conflict = ref<ReturnType<typeof readBankConflict>>(null)
const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
const saveNotice = ref<{ key: 'accountReady' | 'openingSaved'; account: string } | null>(null)
const entryDates = ['booking_date', 'value_date', 'transaction_date'] as const
const reviewingEntryId = ref<string | null>(null)
const entryReviewTrigger = ref<HTMLElement | null>(null)
const ownerRefreshVersion = ref(0)
const entryRefreshVersion = ref(0)

const sources = computed(() => ledger.value?.sources ?? [])
const sourcesById = computed(() => new Map(sources.value.map(source => [source.id, source])))
const accounts = computed(() => {
  const balances = new Map(ledger.value?.balances.map(row => [row.source_id, row]))
  return sources.value.map(source => {
    const balance = balances.get(source.id)
    return { source, balance, coverageGaps: balance?.coverage_gaps ?? [] }
  })
})
const replacementOptions = computed(() => sources.value.map(source => ({
  label: `${source.label} · ${source.iban}`,
  value: source.id,
})))
const editingSource = computed(() =>
  draft.value?.kind === 'opening' ? sourcesById.value.get(draft.value.sourceId) : undefined,
)
const savedClosure = computed(() => editingSource.value?.opening?.account_closure)
const accountOpenedAfterBaseline = computed(() => {
  const input = draft.value
  return input?.kind === 'opening' && !!input.opening_date && input.account_opened_on > input.opening_date
})
const closureNeedsEvidence = computed(() => {
  const input = draft.value
  if (input?.kind !== 'opening' || input.clearAccountClosure) return false
  const hasDate = !!input.account_closed_on
  const hasReference = !!input.account_closure_reference.trim()
  return hasDate !== hasReference || (!!savedClosure.value && !hasDate)
})
const canStart = computed(() => !draft.value && !!ledger.value && !loading.value && !saving.value && !loadFailed.value)
const canSave = computed(() => {
  if (!draft.value || loading.value || saving.value || loadFailed.value) return false
  if (draft.value.kind === 'source') {
    return !!draft.value.label.trim() && !!draft.value.iban.trim()
  }
  return !!editingSource.value &&
    !!draft.value.opening_date &&
    !accountOpenedAfterBaseline.value &&
    !closureNeedsEvidence.value &&
    !!draft.value.balance.trim() &&
    (draft.value.expected_version === 0 || !!draft.value.reason.trim())
})

async function load() {
  if (loading.value) return
  loading.value = true
  loadFailed.value = false
  try {
    const nextLedger = await readBankLedger()
    const input = draft.value
    if (input?.kind === 'opening') {
      const source = nextLedger.sources.find(item => item.id === input.sourceId)
      if (conflict.value?.code === 'BANK_OPENING_VERSION_CONFLICT') {
        const version = source?.opening?.version ?? 0
        if (!source || version < conflict.value.current_version) {
          loadFailed.value = true
          return
        }
        input.expected_version = version
      }
      if (!input.accountOpenedOnEdited) input.account_opened_on = source?.opening?.account_opened_on ?? ''
      if (!input.accountClosureEdited) {
        input.account_closed_on = source?.opening?.account_closure?.closed_on ?? ''
        input.account_closure_reference = source?.opening?.account_closure?.source_reference ?? ''
      }
    }
    ledger.value = nextLedger
  } catch {
    loadFailed.value = true
  } finally {
    loading.value = false
  }
}

function sourceName(id: string) {
  const source = sourcesById.value.get(id)
  return source ? `${source.label} · ${source.iban}` : t('bankLedger.accountUnavailable')
}

function clearFormFeedback() {
  formError.value = null
  conflict.value = null
  closedYearConflict.value = null
}

function focusField(id: string) {
  void nextTick(() => document.getElementById(id)?.focus())
}

function reviewEntry(id: string, event: MouseEvent) {
  if (reviewingEntryId.value) {
    if (reviewingEntryId.value === id) focusField('bank-entry-review-heading')
    return
  }
  entryReviewTrigger.value = event.currentTarget as HTMLElement
  reviewingEntryId.value = id
}

function closeEntryReview() {
  reviewingEntryId.value = null
  void nextTick(() => {
    const origin = entryReviewTrigger.value
    if (origin?.isConnected) origin.focus()
    else document.getElementById('bank-entries')?.focus()
    entryReviewTrigger.value = null
  })
}

function startSource() {
  if (!canStart.value) return
  clearFormFeedback()
  saveNotice.value = null
  draft.value = { kind: 'source', label: '', iban: '', replaces_source_id: null }
  focusField('bank-label')
}

function startOpening(source: BankSource) {
  if (!canStart.value) return
  clearFormFeedback()
  saveNotice.value = null
  draft.value = {
    kind: 'opening',
    sourceId: source.id,
    expected_version: source.opening?.version ?? 0,
    opening_date: source.opening?.opening_date ?? '',
    account_opened_on: source.opening?.account_opened_on ?? '',
    accountOpenedOnEdited: false,
    account_closed_on: source.opening?.account_closure?.closed_on ?? '',
    account_closure_reference: source.opening?.account_closure?.source_reference ?? '',
    accountClosureEdited: false,
    clearAccountClosure: false,
    balance: source.opening?.balance ?? '',
    reason: '',
  }
  focusField('bank-opening-date')
}

function closeForm() {
  const origin = draft.value?.kind === 'opening'
    ? `bank-opening-${draft.value.sourceId}`
    : 'bank-add-account'
  draft.value = null
  clearFormFeedback()
  focusField(origin)
}

async function save() {
  const input = draft.value
  if (!input || !canSave.value) return
  saving.value = true
  clearFormFeedback()
  try {
    if (input.kind === 'source') {
      const source = await registerBankSource({
        label: input.label,
        iban: input.iban,
        replaces_source_id: input.replaces_source_id,
      })
      saveNotice.value = { key: 'accountReady', account: source.label }
    } else {
      const reference = input.account_closure_reference.trim()
      const closureChanged = input.account_closed_on && (
        input.account_closed_on !== savedClosure.value?.closed_on || reference !== savedClosure.value?.source_reference
      )
      const source = await confirmBankOpening(input.sourceId, {
        expected_version: input.expected_version,
        opening_date: input.opening_date,
        balance: input.balance,
        ...(input.accountOpenedOnEdited && (input.account_opened_on || input.expected_version > 0)
          ? { account_opened_on: input.account_opened_on || null }
          : {}),
        ...(input.clearAccountClosure ? { account_closure: null } : closureChanged
          ? { account_closure: { closed_on: input.account_closed_on, source_reference: reference } }
          : {}),
        ...(input.expected_version > 0 ? { reason: input.reason } : {}),
      })
      saveNotice.value = { key: 'openingSaved', account: source.label }
    }
    await load()
    closeForm()
  } catch (error) {
    closedYearConflict.value = readClosedBookYearConflict(error)
    if (closedYearConflict.value) return
    conflict.value = readBankConflict(error)
    if (conflict.value) {
      await load()
    } else {
      formError.value = error instanceof Error ? error.message : String(error)
    }
  } finally {
    saving.value = false
  }
}

onMounted(load)
watch([() => !!ledger.value, () => props.linkedAccountId, () => props.linkedEntryId], ([loaded, account, entry]) => {
  if (!loaded) return
  if (entry) {
    entryReviewTrigger.value = null
    reviewingEntryId.value = entry
  } else if (account) {
    focusField(`bank-account-${account}`)
  }
})
</script>

<template>
  <div class="bank-ledger" :aria-busy="loading">
    <header class="bank-heading">
      <h1>{{ t('nav.bankLedger') }}</h1>
      <div class="bank-actions">
        <RouterLink :to="{ name: 'bank-imports' }">{{ t('bankImport.inbox') }}</RouterLink>
        <n-button id="bank-add-account" type="primary" :disabled="!canStart" @click="startSource">
          {{ t('bankLedger.addAccount') }}
        </n-button>
      </div>
    </header>

    <p v-if="loading" role="status">{{ t('bankLedger.loading') }}</p>
    <n-alert v-if="loadFailed" type="error">
      {{ t('bankLedger.loadFailed') }}
      <n-button text :disabled="saving" @click="load">{{ t('common.retry') }}</n-button>
    </n-alert>
    <n-alert v-if="saveNotice" type="success">
      {{ t(`bankLedger.${saveNotice.key}`, { account: saveNotice.account }) }}
    </n-alert>

    <n-card
      v-if="draft"
      :title="draft.kind === 'source' ? t('bankLedger.addAccount') : t(draft.expected_version
        ? 'bankLedger.reviseOpening' : 'bankLedger.confirmOpening')"
    >
      <form class="bank-form" @submit.prevent="save">
        <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
        <n-alert v-else-if="conflict?.code === 'BANK_SOURCE_REPLACEMENT_CONFLICT'" type="warning">
          {{ t('bankLedger.replacementConflict') }}
        </n-alert>
        <n-alert v-else-if="conflict?.code === 'BANK_OPENING_VERSION_CONFLICT'" type="warning">
          {{ t('bankLedger.openingConflict') }}
        </n-alert>
        <n-alert v-else-if="conflict?.code === 'BANK_OPENING_EVIDENCE_CONFLICT'" type="warning">
          {{ t('bankLedger.openingEvidenceConflict') }}
        </n-alert>
        <n-alert
          v-else-if="conflict?.code === 'BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT'"
          type="warning"
          role="alert"
          data-account-closure-conflict
        >
          {{ t('bankLedger.accountClosure.conflict') }}
          <div v-if="conflict.closure_issue">{{ t(`bankLedger.accountClosure.issue.${conflict.closure_issue}`) }}</div>
        </n-alert>
        <n-alert v-else-if="formError" type="error">{{ formError }}</n-alert>

        <template v-if="draft.kind === 'source'">
          <n-form-item :label="t('bankLedger.accountLabel')" :label-props="{ for: 'bank-label' }" required>
            <n-input v-model:value="draft.label" :disabled="saving" :input-props="{ id: 'bank-label' }" />
          </n-form-item>
          <n-form-item :label="t('bankLedger.iban')" :label-props="{ for: 'bank-iban' }" required>
            <n-input v-model:value="draft.iban" :disabled="saving" :input-props="{ id: 'bank-iban', spellcheck: false }" />
          </n-form-item>
          <n-form-item
            v-if="replacementOptions.length"
            :label="t('bankLedger.replacement')"
            :label-props="{ for: 'bank-replacement' }"
          >
            <n-select
              v-model:value="draft.replaces_source_id"
              :options="replacementOptions"
              :placeholder="t('bankLedger.noReplacement')"
              :input-props="{ id: 'bank-replacement' }"
              :disabled="saving"
              filterable
              clearable
            />
          </n-form-item>
        </template>
        <template v-else>
          <p>{{ sourceName(draft.sourceId) }}</p>
          <p v-if="editingSource?.opening">
            {{ t('bankLedger.currentOpening', {
              amount: `${editingSource.currency} ${editingSource.opening.balance}`,
              date: editingSource.opening.opening_date,
            }) }}
          </p>
          <p v-if="editingSource?.opening?.account_opened_on">
            {{ t('bankLedger.currentAccountOpenedOn', { date: editingSource.opening.account_opened_on }) }}
          </p>
          <n-form-item
            :label="t('bankLedger.openingDate')"
            :label-props="{ for: 'bank-opening-date' }"
            required
          >
            <input
              id="bank-opening-date"
              v-model="draft.opening_date"
              class="bank-date-input"
              type="date"
              aria-describedby="bank-opening-date-hint"
              :style="{ colorScheme: theme ? 'dark' : 'light' }"
              :disabled="saving"
              required
            />
            <template #feedback>
              <span id="bank-opening-date-hint">{{ t('bankLedger.openingDateHint') }}</span>
            </template>
          </n-form-item>
          <n-form-item
            :label="t('bankLedger.accountOpenedOn')"
            :label-props="{ for: 'bank-account-opened-on' }"
            :validation-status="accountOpenedAfterBaseline ? 'error' : undefined"
          >
            <input
              id="bank-account-opened-on"
              v-model="draft.account_opened_on"
              class="bank-date-input"
              type="date"
              aria-describedby="bank-account-opened-on-hint"
              :aria-invalid="accountOpenedAfterBaseline"
              :max="draft.opening_date || undefined"
              :style="{ colorScheme: theme ? 'dark' : 'light' }"
              :disabled="saving"
              @input="draft.accountOpenedOnEdited = true"
            />
            <template #feedback>
              <span id="bank-account-opened-on-hint">
                {{ t(draft.expected_version > 0 ? 'bankLedger.reviseAccountOpenedOnHint' : 'bankLedger.accountOpenedOnHint') }}
                <span v-if="closedYearConflict && (!draft.account_opened_on || draft.accountOpenedOnEdited)">
                  {{ t('bankLedger.closedYearAccountOpenedOnHint') }}
                </span>
                <span v-if="accountOpenedAfterBaseline" role="status">{{ t('bankLedger.accountOpenedOnAfterBaseline') }}</span>
              </span>
            </template>
          </n-form-item>
          <n-form-item
            :label="t('bankLedger.openingBalance')"
            :label-props="{ for: 'bank-opening-balance' }"
            required
          >
            <n-input
              v-model:value="draft.balance"
              :input-props="{ id: 'bank-opening-balance' }"
              :placeholder="t('bankLedger.amountPlaceholder')"
              :disabled="saving"
            />
          </n-form-item>
          <fieldset class="bank-closure-fields" aria-describedby="bank-account-closure-hint">
            <legend>{{ t('bankLedger.accountClosure.title') }}</legend>
            <p id="bank-account-closure-hint">{{ t('bankLedger.accountClosure.hint') }}</p>
            <dl v-if="savedClosure && conflict" class="bank-balance">
              <div>
                <dt>{{ t('bankLedger.accountClosure.savedDate') }}</dt>
                <dd><time :datetime="savedClosure.closed_on">{{ savedClosure.closed_on }}</time></dd>
              </div>
              <div>
                <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
                <dd>{{ savedClosure.source_reference }}</dd>
              </div>
            </dl>
            <n-form-item
              :label="t('bankLedger.accountClosure.date')"
              :label-props="{ for: 'bank-account-closed-on' }"
            >
              <input
                id="bank-account-closed-on"
                v-model="draft.account_closed_on"
                class="bank-date-input"
                type="date"
                :style="{ colorScheme: theme ? 'dark' : 'light' }"
                :disabled="saving || draft.clearAccountClosure"
                @input="draft.accountClosureEdited = true"
              />
            </n-form-item>
            <n-form-item
              :label="t('bankLedger.accountClosure.reference')"
              :label-props="{ for: 'bank-account-closure-reference' }"
            >
              <n-input
                v-model:value="draft.account_closure_reference"
                :input-props="{ id: 'bank-account-closure-reference' }"
                :disabled="saving || draft.clearAccountClosure"
                @update:value="draft.accountClosureEdited = true"
              />
            </n-form-item>
            <label v-if="savedClosure || draft.clearAccountClosure" class="bank-closure-clear">
              <input id="bank-account-closure-clear" v-model="draft.clearAccountClosure" type="checkbox" :disabled="saving" />
              {{ t('bankLedger.accountClosure.clear') }}
            </label>
            <p v-if="closureNeedsEvidence" role="status">{{ t('bankLedger.accountClosure.incomplete') }}</p>
          </fieldset>
          <n-form-item
            v-if="draft.expected_version > 0"
            :label="t('bankLedger.revisionReason')"
            :label-props="{ for: 'bank-opening-reason' }"
            required
          >
            <n-input
              v-model:value="draft.reason"
              type="textarea"
              :input-props="{ id: 'bank-opening-reason' }"
              :disabled="saving"
            />
          </n-form-item>
        </template>
        <div class="bank-actions">
          <n-button :disabled="saving" @click="closeForm">{{ t('common.cancel') }}</n-button>
          <n-button attr-type="submit" type="primary" :loading="saving" :disabled="!canSave">
            {{ t(draft.kind === 'opening' && draft.expected_version === 0 ? 'common.confirm' : 'common.save') }}
          </n-button>
        </div>
      </form>
    </n-card>

    <section v-if="ledger" aria-labelledby="bank-accounts">
      <h2 id="bank-accounts">{{ t('bankLedger.accounts') }}</h2>
      <p v-if="!sources.length">{{ t('bankLedger.noAccounts') }}</p>
      <n-card
        v-for="{ source, balance, coverageGaps } in accounts"
        :key="source.id"
        :id="`bank-account-${source.id}`"
        tabindex="-1"
        size="small"
        class="bank-account"
        :title="source.label"
        :data-source-id="source.id"
      >
        <p>{{ source.iban }} · {{ source.currency }}</p>
        <p v-if="source.replaces_source_id">
          {{ t('bankLedger.replacesAccount', { account: sourceName(source.replaces_source_id) }) }}
        </p>
        <dl v-if="balance" class="bank-balance">
          <div>
            <dt>{{ t('bankLedger.balance') }}</dt>
            <dd>
              {{ balance.balance === null ? t('bankLedger.unknownBalance') : `${balance.currency} ${balance.balance}` }}
            </dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.verifiedDate') }}</dt>
            <dd>
              <time v-if="balance.balance_as_of" :datetime="balance.balance_as_of">{{ balance.balance_as_of }}</time>
              <span v-else>—</span>
            </dd>
          </div>
          <div v-if="source.opening?.account_opened_on">
            <dt>{{ t('bankLedger.accountOpenedOnRead') }}</dt>
            <dd><time :datetime="source.opening.account_opened_on">{{ source.opening.account_opened_on }}</time></dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.verification') }}</dt>
            <dd>
              <n-tag size="small" :type="balance.verification_state === 'MISSING_OPENING' ? 'warning' : 'success'">
                {{ t(`bankLedger.verificationState.${balance.verification_state}`) }}
              </n-tag>
            </dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.coverage') }}</dt>
            <dd v-if="balance.coverage_start && balance.coverage_end">
              {{ balance.coverage_start }} – {{ balance.coverage_end }}
            </dd>
            <dd v-else>{{ t('bankLedger.noCoverage') }}</dd>
          </div>
        </dl>
        <dl v-if="source.opening?.account_closure" class="bank-balance" data-account-closure>
          <div>
            <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
            <dd><time :datetime="source.opening.account_closure.closed_on">{{ source.opening.account_closure.closed_on }}</time></dd>
          </div>
          <div>
            <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
            <dd>{{ source.opening.account_closure.source_reference }}</dd>
          </div>
        </dl>
        <n-alert v-if="coverageGaps.length" type="warning" :title="t('bankLedger.coverageGaps')" class="bank-coverage-gaps">
          <ul>
            <li v-for="gap in coverageGaps" :key="gap.start">
              <time :datetime="gap.start">{{ gap.start }}</time> – <time :datetime="gap.end">{{ gap.end }}</time>
            </li>
          </ul>
        </n-alert>
        <n-button
          :id="`bank-opening-${source.id}`"
          :disabled="!canStart"
          @click="startOpening(source)"
        >
          {{ t(source.opening ? 'bankLedger.reviseOpening' : 'bankLedger.confirmOpening') }}
        </n-button>
      </n-card>
    </section>

    <BankOwnerMovements
      v-if="ledger"
      :refresh-version="ownerRefreshVersion"
      :reviewing-entry-id="reviewingEntryId"
      :linked-movement-id="linkedMovementId"
      @review-entry="reviewEntry"
      @changed="entryRefreshVersion++"
    />

    <section v-if="ledger" class="bank-entries" aria-labelledby="bank-entries">
      <h2 id="bank-entries" tabindex="-1">{{ t('bankLedger.entries') }}</h2>
      <BankEntryReview
        v-if="reviewingEntryId"
        :key="reviewingEntryId"
        :entry-id="reviewingEntryId"
        :refresh-version="entryRefreshVersion"
        :source-name="sourceName"
        @close="closeEntryReview"
        @changed="ownerRefreshVersion++"
      />
      <p v-if="!ledger.entries.length">{{ t('bankLedger.noEntries') }}</p>
      <div v-else class="bank-entry-table" tabindex="0" role="region" aria-labelledby="bank-entries">
        <n-table>
          <thead>
            <tr>
              <th v-for="field in entryDates" :key="field" scope="col">{{ t(`bankImport.field.${field}`) }}</th>
              <th scope="col">{{ t('bankLedger.account') }}</th>
              <th scope="col">{{ t('bankImport.field.description') }}</th>
              <th scope="col">{{ t('bankLedger.entryAmount') }}</th>
              <th scope="col">{{ t('bankLedger.evidenceCount') }}</th>
              <th scope="col">{{ t('bankDecision.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="entry in ledger.entries" :key="entry.id" :data-entry-id="entry.id">
              <td v-for="field in entryDates" :key="field">
                <time v-if="entry[field]" :datetime="entry[field]">{{ entry[field] }}</time>
                <span v-else>{{ t('bankImport.unknown') }}</span>
              </td>
              <td>{{ sourceName(entry.source_id) }}</td>
              <td>{{ entry.description || '—' }}</td>
              <td>{{ entry.amount }}</td>
              <td>{{ entry.evidence_count ?? 0 }}</td>
              <td>
                <n-button
                  size="small"
                  :disabled="!!reviewingEntryId && reviewingEntryId !== entry.id"
                  :aria-expanded="reviewingEntryId === entry.id"
                  :aria-controls="reviewingEntryId === entry.id ? 'bank-entry-review' : undefined"
                  @click="reviewEntry(entry.id, $event)"
                >{{ t('bankDecision.reviewEntry') }}</n-button>
              </td>
            </tr>
          </tbody>
        </n-table>
      </div>
    </section>
  </div>
</template>

<style scoped>
.bank-ledger {
  display: grid;
  gap: 1rem;
}
.bank-heading,
.bank-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.75rem;
}
.bank-heading {
  justify-content: space-between;
}
.bank-heading h1,
.bank-ledger p {
  margin: 0;
}
.bank-form {
  max-width: 36rem;
}
.bank-closure-fields {
  border: 1px solid var(--n-border-color, #ddd);
  border-radius: 0.25rem;
  margin: 0 0 0.75rem;
  min-inline-size: 0;
  overflow-wrap: anywhere;
}
.bank-closure-clear {
  display: flex;
  align-items: baseline;
  gap: 0.35rem;
}
.bank-account,
.bank-form p {
  overflow-wrap: anywhere;
}
.bank-form p,
.bank-form :deep(.n-alert) {
  margin-bottom: 0.75rem;
}
.bank-account + .bank-account {
  margin-top: 0.75rem;
}
.bank-balance {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr));
  gap: 0.75rem;
}
.bank-balance dt {
  font-size: 0.875rem;
}
.bank-balance dd {
  margin: 0;
}
.bank-coverage-gaps {
  margin-block-end: 0.75rem;
}
.bank-coverage-gaps ul {
  margin-block: 0;
  padding-inline-start: 1.25rem;
}
.bank-entry-table {
  overflow-x: auto;
}
.bank-entries {
  display: grid;
  gap: 0.75rem;
}
.bank-entries h2 {
  margin: 0;
}
.bank-entry-table time {
  white-space: nowrap;
}
.bank-date-input {
  min-height: 2.125rem;
  padding-inline: 0.5rem;
  font: inherit;
  color: inherit;
  background: transparent;
  border: 1px solid var(--n-border-color);
  border-radius: 3px;
}
</style>
