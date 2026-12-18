<script setup lang="ts">
import { computed, nextTick, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { onBeforeRouteLeave, onBeforeRouteUpdate, RouterLink, useRoute, useRouter } from 'vue-router'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NTag } from 'naive-ui'
import {
  closeBookYear, fetchBookCloseComparison, fetchBookCloseVersion, fetchBookCloseVersions, fetchBookYearPreview,
  readBookYearTransitionConflict, reopenBookYear, type BookCloseCommand, type BookCloseVersionComparison,
  type BookCloseVersionDetail, type BookCloseVersionHistory, type BookReopenCommand, type BookYearPreview,
  type BookYearTransitionConflict,
} from '../../api/bookYears'
import { ApiError } from '../../api/http'
import {
  annualWorksheetLink, bookAccrualSourceAnchorPrefix, bookBankAccountAnchorPrefix, bookBankEntryAnchorPrefix,
  bookComparisonLink, bookOwnerMovementAnchorPrefix, bookVersionLink, filingWorksheetLink,
  privateFundingReturn,
} from '../../components/reports/bookYearNavigation'
import BookCloseComparison from '../../components/reports/BookCloseComparison.vue'
import BookYearCoverage from '../../components/reports/BookYearCoverage.vue'
import VatBalanceHistory from '../../components/reports/VatBalanceHistory.vue'
import BookYearEvidence from '../../components/reports/BookYearEvidence.vue'
import BookYearReadiness from '../../components/reports/BookYearReadiness.vue'
import BookYearReopenAudit from '../../components/reports/BookYearReopenAudit.vue'
import BookYearTime from '../../components/reports/BookYearTime.vue'
import RouteButton from '../../components/RouteButton.vue'
import { bookCloseHistoryHash, rememberBookCloseOrigin } from '../../router/bookCloseNavigation'
import { useAuthStore } from '../../stores/auth'
import { secureUuid } from '../../utils/uuid'
import IncomeTaxWorksheet from './IncomeTaxWorksheet.vue'

type Screen = 'preview' | 'versions' | 'version' | 'comparison'
type State = { kind: 'loading' | 'error' | 'missing' | 'invalid' }
  | { kind: 'preview'; data: BookYearPreview }
  | { kind: 'versions'; data: BookCloseVersionHistory }
  | { kind: 'version'; data: BookCloseVersionDetail }
  | { kind: 'comparison'; data: BookCloseVersionComparison }
type TransitionTarget = { kind: 'close'; version: number; basis: string }
  | { kind: 'reopen'; version: number }
type Transition = { kind: 'close'; body: BookCloseCommand } | { kind: 'reopen'; body: BookReopenCommand }
type Feedback = { kind: 'closed' | 'reopened'; version: number }
  | { kind: 'conflict'; detail: BookYearTransitionConflict }
  | { kind: 'retry' | 'rejected' | 'sessionEnded' | 'ownerRequired' }

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const fundingReturn = computed(() => privateFundingReturn(route.query))
const auth = useAuthStore()
const state = ref<State>({ kind: 'loading' })
const retry = ref(0)
const year = computed(() => readParam(route.params.year, 2000, 2100))
const version = computed(() => readParam(route.params.version, 1, 2147483647))
const previous = computed(() => readParam(route.params.previousVersion, 1, 2147483647))
const screen = computed<Screen | undefined>(() => {
  switch (route.name) {
    case 'report-book-year-preview': return 'preview'
    case 'report-book-year-versions': return 'versions'
    case 'report-book-year-version': return 'version'
    case 'report-book-year-comparison': return 'comparison'
  }
})
const returnHash = ref<string>()
watch(() => route.fullPath, () => {
  returnHash.value = screen.value === 'preview' && year.value ? bookCloseHistoryHash(router, year.value) : undefined
}, { immediate: true })
const restoreHash = computed(() => returnHash.value || route.hash)
onBeforeRouteLeave((to, from) => {
  if (screen.value === 'preview' && year.value) rememberBookCloseOrigin(router, from.fullPath, year.value, to.query)
})
onBeforeRouteUpdate((to, from) => {
  if (to.path !== from.path && screen.value === 'preview' && year.value) {
    rememberBookCloseOrigin(router, from.fullPath, year.value, to.query)
  }
})
const evidenceSections = [
  { anchor: '#at-close-evidence-heading', label: 'bookYear.evidenceAtClose' },
  { anchor: '#subsequent-evidence-heading', label: 'bookYear.subsequentEvidence' },
] as const
const canUploadEvidence = computed(() => {
  const current = state.value
  return (current.kind === 'preview' && current.data.state === 'closed') ||
    (current.kind === 'versions' && current.data.active_version !== null)
})
const heading = computed(() => {
  if (screen.value === 'comparison' && version.value && previous.value) {
    return t('bookYear.comparison.heading', { current: version.value, previous: previous.value })
  }
  if (screen.value === 'version' && year.value && version.value) {
    return t('bookYear.detailHeading', { year: year.value, version: version.value })
  }
  if (screen.value === 'versions' && year.value) return t('bookYear.historyHeading', { year: year.value })
  if (screen.value === 'preview' && year.value) return t('bookYear.previewHeading', { year: year.value })
  return t('bookYear.history')
})

const confirming = ref(false)
const confirmationHeading = ref<HTMLElement>()
const reasonField = ref<{ focus: () => void }>()
const reason = ref('')
const validReason = computed(() => {
  const text = reason.value.trim()
  return text.length > 0 && !text.includes('\0') && Array.from(text).length <= 4000
})
const submitted = shallowRef<Transition | null>(null)
const saving = shallowRef<Transition | null>(null)
const feedback = ref<Feedback | null>(null)
const target = computed<TransitionTarget | null>(() => {
  if (auth.user?.role !== 'owner' || feedback.value?.kind === 'sessionEnded'
      || feedback.value?.kind === 'ownerRequired') return null
  const current = state.value
  if (current.kind === 'preview' && current.data.state === 'open' && current.data.ready) {
    return { kind: 'close', version: current.data.latest_version, basis: current.data.basis_version }
  }
  if ((current.kind === 'preview' || current.kind === 'versions') && current.data.state === 'closed'
      && current.data.active_version !== null) {
    return { kind: 'reopen', version: current.data.active_version }
  }
  return null
})

watch([() => route.path, () => auth.user?.id], () => {
  cancelConfirmation()
  saving.value = null
  feedback.value = null
  reason.value = ''
}, { flush: 'sync' })
onScopeDispose(() => { saving.value = null })

watch(
  [screen, year, version, previous, retry, () => auth.user?.id],
  async ([page, selectedYear, selectedVersion, selectedPrevious], _, onCleanup) => {
    if (!page) return
    const savedView = page === 'version' || page === 'comparison'
    if (!selectedYear || (savedView && !selectedVersion) || (page === 'comparison' && !selectedPrevious)) {
      state.value = { kind: 'invalid' }
      return
    }
    let latest = true
    onCleanup(() => { latest = false })
    state.value = { kind: 'loading' }
    try {
      const result = await load(page, selectedYear, selectedVersion, selectedPrevious)
      if (latest) state.value = result
    } catch (error) {
      if (latest) state.value = {
        kind: savedView && error instanceof ApiError && error.status === 404 ? 'missing' : 'error',
      }
    }
  },
  { immediate: true },
)

watch([() => route.hash, state], ([hash, current]) => {
  if (current.kind !== 'version') return
  const isEvidenceSource = hash.startsWith('#' + bookAccrualSourceAnchorPrefix)
    || hash.startsWith('#' + bookBankEntryAnchorPrefix)
    || hash.startsWith('#' + bookOwnerMovementAnchorPrefix)
    || hash.startsWith('#' + bookBankAccountAnchorPrefix)
  if (!isEvidenceSource && hash !== '#vat-basis-at-close'
    && !evidenceSections.some(section => section.anchor === hash)) return
  const evidence = document.getElementById(hash.slice(1))
  const details = isEvidenceSource ? evidence?.closest('details') : null
  if (details) details.open = true
  evidence?.focus()
}, { flush: 'post' })

function readParam(value: unknown, min: number, max: number) {
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed >= min && parsed <= max ? parsed : null
}

async function load(
  page: Screen, selectedYear: number, selectedVersion: number | null, selectedPrevious: number | null,
): Promise<State> {
  if (page === 'preview') return { kind: page, data: await fetchBookYearPreview(selectedYear) }
  if (page === 'versions') return { kind: page, data: await fetchBookCloseVersions(selectedYear) }
  if (selectedVersion === null) return { kind: 'invalid' }
  if (page === 'version') return { kind: page, data: await fetchBookCloseVersion(selectedYear, selectedVersion) }
  if (selectedPrevious === null) return { kind: 'invalid' }
  return { kind: page, data: await fetchBookCloseComparison(selectedYear, selectedVersion, selectedPrevious) }
}

async function openConfirmation() {
  if (!target.value || saving.value) return
  submitted.value = null
  confirming.value = true
  await nextTick()
  const field = reasonField.value ?? confirmationHeading.value
  field?.focus()
}

function cancelConfirmation() {
  confirming.value = false
  submitted.value = null
  if (feedback.value?.kind === 'retry') feedback.value = null
}

function editReason(value: string) {
  reason.value = value
  submitted.value = null
  if (feedback.value?.kind === 'retry') feedback.value = null
}

async function confirmTransition() {
  const action = target.value
  const selectedYear = year.value
  if (!confirming.value || !selectedYear || !action || saving.value
      || (action.kind === 'reopen' && !validReason.value)) return

  const command: Transition = submitted.value ?? (action.kind === 'close'
    ? { kind: 'close', body: { command_id: secureUuid(), expected_version: action.version, expected_basis: action.basis } }
    : { kind: 'reopen', body: { command_id: secureUuid(), expected_version: action.version, reason: reason.value.trim() } })
  submitted.value = command
  saving.value = command
  feedback.value = null
  try {
    const result = command.kind === 'close'
      ? await closeBookYear(selectedYear, command.body)
      : await reopenBookYear(selectedYear, command.body)
    if (saving.value !== command) return
    cancelConfirmation()
    if (command.kind === 'reopen') reason.value = ''
    feedback.value = { kind: command.kind === 'close' ? 'closed' : 'reopened', version: result.version }
    // A replay returns the original accepted command. Read the actual current status.
    retry.value++
  } catch (error) {
    if (saving.value !== command) return
    const conflict = readBookYearTransitionConflict(error)
    if (conflict?.year === selectedYear) {
      submitted.value = null
      feedback.value = { kind: 'conflict', detail: conflict }
      if (conflict.code === 'reopen_successor_first') return
      cancelConfirmation()
      if (state.value.kind === 'preview' && conflict.preview?.book_year.year === selectedYear) {
        state.value = { kind: 'preview', data: conflict.preview }
      } else {
        retry.value++
      }
    } else if (!(error instanceof ApiError) || error.status >= 500) {
      feedback.value = { kind: 'retry' }
    } else {
      cancelConfirmation()
      feedback.value = {
        kind: error.status === 401 ? 'sessionEnded' : error.status === 403 ? 'ownerRequired' : 'rejected',
      }
      if (error.status === 409) retry.value++
    }
  } finally {
    if (saving.value === command) saving.value = null
  }
}
</script>

<template>
  <component :is="screen === 'preview' ? 'div' : NCard" :class="{ 'book-year-page': screen === 'preview' }">
    <div class="book-year">
      <header class="book-year-header">
        <h1>{{ heading }}</h1>
        <nav :aria-label="t('bookYear.navigation')">
          <RouteButton v-if="fundingReturn" wrap :to="fundingReturn">
            {{ t('privateFunding.return') }}
          </RouteButton>
          <RouteButton wrap :to="year ? annualWorksheetLink(year) : { name: 'report-income-tax' }">
            {{ t('bookYear.backToWorksheet') }}
          </RouteButton>
          <RouteButton v-if="year" wrap :to="filingWorksheetLink(year)">{{ t('incomeTax.filing.title') }}</RouteButton>
          <RouteButton v-if="year && screen !== 'preview'" wrap :to="{ name: 'report-book-year-preview', params: { year } }">
            {{ t('bookYear.preview') }}
          </RouteButton>
          <RouteButton v-if="year && screen !== 'versions'" wrap :to="{ name: 'report-book-year-versions', params: { year } }">
            {{ t('bookYear.history') }}
          </RouteButton>
          <RouteButton v-if="canUploadEvidence" wrap :to="{ name: 'bank-imports' }">
            {{ t('bookYear.uploadBankEvidence') }}
          </RouteButton>
          <template v-if="state.kind === 'version'">
            <RouteButton v-for="section in evidenceSections" :key="section.anchor" wrap :to="{ hash: section.anchor }">
              {{ t(section.label) }}
            </RouteButton>
          </template>
        </nav>
      </header>

      <NAlert v-if="feedback?.kind === 'conflict'" type="warning" role="alert" :data-close-conflict="feedback.detail.code">
        <div>{{ t(`bookYear.transition.conflict.${feedback.detail.code}`, { year: feedback.detail.successor_year }) }}</div>
        <div v-if="feedback.detail.current_version > 0">
          {{ t('bookYear.transition.latestVersion', { version: feedback.detail.current_version }) }}
        </div>
        <RouteButton
          v-if="feedback.detail.successor_year !== null"
          size="small" wrap
          :to="{ name: 'report-book-year-versions', params: { year: feedback.detail.successor_year } }"
          target="_blank"
          rel="noopener"
        >
          {{ t('bookYear.transition.openSuccessor', { year: feedback.detail.successor_year }) }}
        </RouteButton>
      </NAlert>
      <NAlert v-else-if="feedback?.kind === 'closed' || feedback?.kind === 'reopened'" type="success" role="status">
        {{ t(`bookYear.transition.${feedback.kind}`, { version: feedback.version }) }}
      </NAlert>
      <NAlert v-else-if="feedback" type="error" role="alert" :data-close-error="feedback.kind">
        {{ t(`bookYear.transition.${feedback.kind}`) }}
      </NAlert>

      <div v-if="target">
        <NButton v-if="!confirming" type="primary" @click="openConfirmation">
          {{ t(`bookYear.transition.${target.kind}`) }}
        </NButton>
        <NForm v-else class="transition-form" :disabled="saving !== null" aria-labelledby="book-year-confirmation-heading" @submit.prevent="confirmTransition">
          <h2 id="book-year-confirmation-heading" ref="confirmationHeading" tabindex="-1">
            {{ t(`bookYear.transition.heading.${target.kind}`, { year }) }}
          </h2>
          <p>{{ t(`bookYear.transition.explanation.${target.kind}`, { version: target.version }) }}</p>
          <NFormItem v-if="target.kind === 'reopen'" class="reason-field"
            :label="t('bookYear.transition.reason')" :label-props="{ for: 'book-year-reopen-reason' }" required>
            <NInput
              ref="reasonField"
              type="textarea"
              :value="reason"
              :rows="3"
              :input-props="{ id: 'book-year-reopen-reason', required: true, 'aria-describedby': 'book-year-reopen-reason-help' }"
              @update:value="editReason"
            />
            <template #feedback><span id="book-year-reopen-reason-help">{{ t('bookYear.transition.reasonHelp') }}</span></template>
          </NFormItem>
          <div class="transition-buttons">
            <NButton
              type="primary"
              attr-type="submit"
              :loading="saving !== null"
              :disabled="saving !== null || (target.kind === 'reopen' && !validReason)"
            >
              {{ feedback?.kind === 'retry' ? t('common.retry') : t(`bookYear.transition.confirm.${target.kind}`) }}
            </NButton>
            <NButton :disabled="saving !== null" @click="cancelConfirmation">{{ t('common.cancel') }}</NButton>
          </div>
        </NForm>
      </div>

      <p v-if="state.kind === 'loading'" role="status">{{ t('bookYear.loading') }}</p>
      <NAlert v-else-if="state.kind === 'error' || state.kind === 'missing' || state.kind === 'invalid'" type="error" role="alert">
        {{ t(`bookYear.error.${state.kind}`) }}
        <NButton v-if="state.kind !== 'invalid'" class="retry" size="small" @click="retry++">{{ t('common.retry') }}</NButton>
      </NAlert>

      <BookYearReadiness v-else-if="state.kind === 'preview'" :preview="state.data" :restore-hash="restoreHash" />

      <template v-else-if="state.kind === 'versions'">
        <dl class="version-metadata">
          <div>
            <dt>{{ t('bookYear.stateTitle') }}</dt>
            <dd>{{ t(`bookYear.state.${state.data.state}`) }}</dd>
          </div>
        </dl>
        <p v-if="!state.data.versions.length">{{ t('bookYear.emptyHistory') }}</p>
        <ul v-else class="version-list">
          <li v-for="(entry, index) in state.data.versions" :key="entry.id" :data-history-version="entry.version">
            <div class="version-link">
              <RouterLink :to="bookVersionLink(state.data.book_year.year, entry.version)">
                {{ t('bookYear.version', { version: entry.version }) }}
              </RouterLink>
              <NTag v-if="entry.version === state.data.active_version" size="small" type="success">{{ t('bookYear.active') }}</NTag>
              <NTag v-else-if="entry.reopened" size="small">{{ t('bookYear.transition.reopenedTag') }}</NTag>
            </div>
            <BookYearTime :value="entry.closed_at" />
            <div>{{ t('incomeTax.registeredCountry') }} · {{ entry.country_code ?? t('incomeTax.countryMissing') }}</div>
            <div v-if="entry.edition">{{ t('incomeTax.publishedEdition') }} · {{ entry.edition.country_code }} · {{ entry.edition.year }} · {{ entry.edition.version }}</div>
            <BookYearReopenAudit v-if="entry.reopened" :audit="entry.reopened" />
            <div class="history-evidence">
              <RouterLink
                v-if="state.data.versions[index + 1]"
                :to="bookComparisonLink(state.data.book_year.year, entry.version, state.data.versions[index + 1]!.version)"
              >
                {{ t('bookYear.comparison.link', { version: state.data.versions[index + 1]!.version }) }}
              </RouterLink>
              <RouterLink
                v-for="section in evidenceSections" :key="section.anchor"
                :to="bookVersionLink(state.data.book_year.year, entry.version, section.anchor)"
              >
                {{ t(section.label) }}
              </RouterLink>
            </div>
          </li>
        </ul>
      </template>

      <template v-else-if="state.kind === 'version'">
        <section :data-close-version="state.data.metadata.version" aria-labelledby="captured-metadata-heading">
          <h2 id="captured-metadata-heading">{{ t('bookYear.capturedMetadata') }}</h2>
          <dl class="version-metadata">
            <div>
              <dt>{{ t('bookYear.closedAt') }}</dt>
              <dd><BookYearTime :value="state.data.metadata.closed_at" /></dd>
            </div>
            <div>
              <dt>{{ t('bookYear.actor') }}</dt>
              <dd><code>{{ state.data.metadata.actor_id }}</code></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.registeredCountry') }}</dt>
              <dd>{{ state.data.metadata.country_code ?? t('incomeTax.countryMissing') }}</dd>
            </div>
            <div v-if="state.data.metadata.edition">
              <dt>{{ t('incomeTax.publishedEdition') }}</dt>
              <dd>{{ state.data.metadata.edition.country_code }} · {{ state.data.metadata.edition.year }} · {{ state.data.metadata.edition.version }}</dd>
            </div>
            <div>
              <dt>{{ t('bookYear.versionId') }}</dt>
              <dd><code>{{ state.data.metadata.id }}</code></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.basisReference') }}</dt>
              <dd><code>{{ state.data.metadata.basis_version }}</code></dd>
            </div>
          </dl>
          <BookYearReopenAudit v-if="state.data.metadata.reopened" :audit="state.data.metadata.reopened" />
          <RouterLink
            v-if="state.data.metadata.version > 1"
            :to="bookComparisonLink(state.data.book_year.year, state.data.metadata.version, state.data.metadata.version - 1)"
          >
            {{ t('bookYear.comparison.link', { version: state.data.metadata.version - 1 }) }}
          </RouterLink>
        </section>
        <BookYearCoverage :coverage="state.data.coverage" />
        <BookYearEvidence :detail="state.data" />
        <section v-if="state.data.vat_basis" aria-labelledby="vat-basis-at-close">
          <h2 id="vat-basis-at-close" tabindex="-1">{{ t('vatBalance.history') }}</h2>
          <VatBalanceHistory :basis="state.data.vat_basis" />
          <template v-if="state.data.subsequent_vat_basis_revisions?.length">
            <h3>{{ t('bookYear.subsequentEvidence') }}</h3>
            <VatBalanceHistory v-for="basis in state.data.subsequent_vat_basis_revisions"
              :key="basis.revision.version" :basis="basis" />
          </template>
        </section>
        <IncomeTaxWorksheet :key="state.data.metadata.id" :snapshot="state.data.worksheet" />
      </template>
      <BookCloseComparison v-else-if="state.kind === 'comparison'" :comparison="state.data" />
    </div>
  </component>
</template>

<style scoped>
.book-year { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1.25rem; }
.book-year-page { max-width: 1200px; margin-inline: auto; padding: 24px; overflow-wrap: anywhere; }
.book-year-page .book-year { gap: 16px; }
.book-year-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
.book-year-header h1 { margin: 0; font-size: 24px; font-weight: 600; }
.book-year-header nav { gap: 8px; }
h1, .book-year :deep(h2) { margin: 0 0 0.5rem; }
h1 { font-size: 1.5rem; }
.book-year :deep(h2) { font-size: 1.15rem; }
nav, .version-metadata, .history-evidence { display: flex; flex-wrap: wrap; gap: 0.5rem 1.2rem; }
a { color: inherit; }
.version-list { list-style: none; margin: 0; padding: 0; }
.version-list li { border-block-start: 1px solid var(--n-border-color, #ddd); padding: 0.65rem 0.35rem; }
.version-link { display: flex; align-items: center; gap: 0.5rem; margin-block-end: 0.25rem; }
.version-link a { font-weight: 650; }
.version-metadata dt { opacity: 0.85; }
.version-metadata dd { margin: 0; overflow-wrap: anywhere; }
.transition-form {
  border: 1px solid var(--n-border-color, #ddd);
  border-radius: 0.4rem;
  padding: 1rem;
}
.transition-form p { margin: 0 0 0.85rem; }
.reason-field { max-width: 46rem; margin-block-end: 0.85rem; }
.transition-buttons { display: flex; flex-wrap: wrap; gap: 0.6rem; }
.retry { margin-inline-start: 0.6rem; }
@media (max-width: 640px) {
  .book-year-page { padding: 16px 14px; }
  .book-year-header { flex-direction: column; align-items: flex-start; }
}
</style>
