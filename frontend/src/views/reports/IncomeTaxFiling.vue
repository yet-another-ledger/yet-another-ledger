<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute } from 'vue-router'
import { NAlert, NButton, NCard, NTag } from 'naive-ui'
import { ApiError } from '../../api/http'
import {
  fetchFilingHistory, fetchFilingRevision, fetchFilingWorkspace,
  type FilingHistory, type FilingRevisionDetail, type FilingWorkspace,
} from '../../api/incomeTax'
import { annualWorksheetLink, filingRevisionLink, filingWorksheetLink } from '../../components/reports/bookYearNavigation'
import BookYearTime from '../../components/reports/BookYearTime.vue'
import IncomeTaxFilingAudit from '../../components/reports/IncomeTaxFilingAudit.vue'
import IncomeTaxFilingBasis from '../../components/reports/IncomeTaxFilingBasis.vue'
import IncomeTaxFilingPreviousClosed from '../../components/reports/IncomeTaxFilingPreviousClosed.vue'
import IncomeTaxFilingProjection from '../../components/reports/IncomeTaxFilingProjection.vue'
import IncomeTaxFilingWorkspace from '../../components/reports/IncomeTaxFilingWorkspace.vue'

type Screen = 'workspace' | 'history' | 'revision'
type State = { kind: 'loading' | 'loadFailed' | 'missing' | 'invalid' }
  | { kind: 'workspace'; data: FilingWorkspace }
  | { kind: 'history'; data: FilingHistory }
  | { kind: 'revision'; data: FilingRevisionDetail }

const { t } = useI18n()
const route = useRoute()
const state = ref<State>({ kind: 'loading' })
const previous = ref<FilingRevisionDetail | null>(null)
const retry = ref(0)
const year = computed(() => readParam(route.params.year, 2000, 2100))
const version = computed(() => readParam(route.params.version, 1, 2147483647))
const screen = computed<Screen | undefined>(() => {
  switch (route.name) {
    case 'report-income-tax-filing': return 'workspace'
    case 'report-income-tax-filing-history': return 'history'
    case 'report-income-tax-filing-revision': return 'revision'
  }
})
const heading = computed(() => {
  if (screen.value === 'revision' && version.value) return t('incomeTax.filing.version', { version: version.value })
  if (screen.value === 'history') return t('incomeTax.filing.history')
  return t('incomeTax.filing.title')
})

watch([screen, year, version, retry], async ([page, selectedYear, selectedVersion], _, onCleanup) => {
  if (!page) return
  previous.value = null
  if (!selectedYear || (page === 'revision' && !selectedVersion)) {
    state.value = { kind: 'invalid' }
    return
  }
  let latest = true
  onCleanup(() => { latest = false })
  state.value = { kind: 'loading' }
  try {
    let result: State
    if (page === 'workspace') result = { kind: page, data: await fetchFilingWorkspace(selectedYear) }
    else if (page === 'history') result = { kind: page, data: await fetchFilingHistory(selectedYear) }
    else if (selectedVersion) result = { kind: page, data: await fetchFilingRevision(selectedYear, selectedVersion) }
    else return
    if (!latest) return
    state.value = result
    if (result.kind === 'revision' && result.data.previous_version && result.data.previous_basis
        && editionKey(result.data.basis) !== editionKey(result.data.previous_basis)) {
      // The preceding revision owns its catalogue labels when an edition changes.
      const prior = await fetchFilingRevision(selectedYear, result.data.previous_version).catch(() => null)
      if (latest) previous.value = prior
    }
  } catch (error) {
    if (latest) state.value = { kind: page === 'revision' && error instanceof ApiError && error.status === 404 ? 'missing' : 'loadFailed' }
  }
}, { immediate: true })

function readParam(value: unknown, min: number, max: number) {
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed >= min && parsed <= max ? parsed : null
}

function editionKey(basis: FilingWorkspace['basis']) {
  const { edition } = basis
  return edition ? JSON.stringify([edition.country_code, edition.year, edition.version]) : ''
}

function labelLanguage(basis: FilingWorkspace['basis'] | null) {
  return basis?.edition?.country_code === 'NL' ? 'nl' : undefined
}

function revisionLabels(revision: FilingRevisionDetail) {
  if (previous.value) return previous.value.projection.rows
  if (revision.previous_basis && editionKey(revision.previous_basis) !== editionKey(revision.basis)) return []
  return revision.projection.rows
}
</script>

<template>
  <NCard>
    <div class="filing-page">
      <header>
        <h1>{{ heading }}<span v-if="year" class="report-year"> · {{ year }}</span></h1>
        <nav :aria-label="t('bookYear.navigation')">
          <RouterLink :to="year ? annualWorksheetLink(year) : { name: 'report-income-tax' }">
            {{ t('bookYear.backToWorksheet') }}
          </RouterLink>
          <RouterLink v-if="year && screen !== 'workspace'" :to="filingWorksheetLink(year)">
            {{ t('incomeTax.filing.title') }}
          </RouterLink>
          <RouterLink v-if="year && screen !== 'history'" data-filing-action="history"
            :to="{ name: 'report-income-tax-filing-history', params: { year } }">
            {{ t('incomeTax.filing.history') }}
          </RouterLink>
          <RouterLink v-if="year" :to="{ name: 'report-book-year-versions', params: { year } }" data-filing-book-history>
            {{ t('bookYear.history') }}
          </RouterLink>
        </nav>
      </header>

      <p v-if="state.kind === 'loading'" role="status">{{ t('incomeTax.filing.loading') }}</p>
      <NAlert v-else-if="state.kind === 'loadFailed' || state.kind === 'missing' || state.kind === 'invalid'" type="error" role="alert">
        {{ t(`incomeTax.filing.error.${state.kind}`) }}
        <NButton v-if="state.kind !== 'invalid'" size="small" @click="retry++">{{ t('common.retry') }}</NButton>
      </NAlert>

      <IncomeTaxFilingWorkspace v-else-if="state.kind === 'workspace'" :key="state.data.basis.book_year.id" :initial="state.data" />

      <template v-else-if="state.kind === 'history'">
        <p v-if="!state.data.versions.length" data-filing-empty-history>{{ t('incomeTax.filing.emptyHistory') }}</p>
        <ol v-else class="version-list" data-filing-timeline>
          <li v-for="entry in state.data.versions" :key="entry.version" :data-filing-version="entry.version">
            <div class="version-link">
              <RouterLink :to="filingRevisionLink(state.data.book_year.year, entry.version)">
                {{ t('incomeTax.filing.version', { version: entry.version }) }}
              </RouterLink>
              <NTag size="small">{{ t(`incomeTax.filing.mode.${entry.mode}`) }}</NTag>
            </div>
            <BookYearTime :value="entry.saved_at" />
            <p class="reason">{{ entry.reason }}</p>
            <IncomeTaxFilingBasis :basis="entry.basis" compact />
          </li>
        </ol>
      </template>

      <template v-else-if="state.kind === 'revision'">
        <section :data-filing-version="state.data.version" aria-labelledby="audit-metadata-heading">
          <h2 id="audit-metadata-heading">{{ t('incomeTax.filing.audit') }}</h2>
          <dl class="version-metadata">
            <div>
              <dt>{{ t('incomeTax.filing.savedMode') }}</dt>
              <dd>{{ t(`incomeTax.filing.mode.${state.data.mode}`) }}</dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.filing.savedAt') }}</dt>
              <dd><BookYearTime :value="state.data.saved_at" /></dd>
            </div>
            <div>
              <dt>{{ t('bookYear.actor') }}</dt>
              <dd><code data-filing-actor>{{ state.data.actor_id }}</code></dd>
            </div>
            <div v-if="state.data.previous_version > 0">
              <dt>{{ t(state.data.previous_closed_revision ? 'incomeTax.filing.precedingDraft' : 'incomeTax.filing.predecessor') }}</dt>
              <dd>
                <RouterLink :to="filingRevisionLink(state.data.basis.book_year.year, state.data.previous_version)">
                  {{ t('incomeTax.filing.version', { version: state.data.previous_version }) }}
                </RouterLink>
              </dd>
            </div>
          </dl>
          <dl>
            <dt>{{ t('incomeTax.reason') }}</dt>
            <dd class="reason" data-filing-reason>{{ state.data.reason }}</dd>
          </dl>
          <div class="basis-comparison">
            <IncomeTaxFilingPreviousClosed v-if="state.data.previous_closed_revision" :revision="state.data.previous_closed_revision"
              heading="h3" />
            <div v-if="state.data.previous_basis" data-filing-previous-basis>
              <h3>{{ t(state.data.previous_closed_revision ? 'incomeTax.filing.precedingDraftBasis' : 'incomeTax.filing.previousBasis') }}</h3>
              <IncomeTaxFilingBasis :basis="state.data.previous_basis" />
            </div>
            <div data-filing-saved-basis>
              <h3>{{ t('incomeTax.filing.savedBasis') }}</h3>
              <IncomeTaxFilingBasis :basis="state.data.basis" />
            </div>
          </div>
        </section>
        <section aria-labelledby="audit-changes-heading" data-filing-audit>
          <h2 id="audit-changes-heading">{{ t('incomeTax.filing.changes') }}</h2>
          <IncomeTaxFilingAudit :changes="state.data.changes" :inputs="state.data.after_inputs"
            :rows="state.data.projection.rows" :before-inputs="state.data.before_inputs" :previous-rows="revisionLabels(state.data)"
            :label-language="labelLanguage(state.data.basis)" :previous-label-language="labelLanguage(state.data.previous_basis)" />
        </section>
        <IncomeTaxFilingProjection :projection="state.data.projection" :label-language="labelLanguage(state.data.basis)" />
      </template>
    </div>
  </NCard>
</template>

<style scoped>
.filing-page { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1.15rem; }
h1, h2, h3 { margin: 0 0 0.45rem; }
h1 { font-size: 1.5rem; }
h2 { font-size: 1.15rem; }
h3 { font-size: 1rem; }
.report-year { font-weight: normal; }
nav, .version-metadata { display: flex; flex-wrap: wrap; gap: 0.5rem 1.1rem; }
a { color: inherit; }
.version-list { list-style: none; margin: 0; padding: 0; }
.version-list li { border-block-start: 1px solid var(--n-border-color, #bbb); padding: 0.65rem 0.35rem; }
.version-link { display: flex; align-items: center; gap: 0.5rem; margin-block-end: 0.25rem; }
.version-link a { font-weight: 650; }
.version-metadata dt { font-size: 0.9em; }
dd { margin: 0; overflow-wrap: anywhere; }
.reason { margin-block: 0.25rem; white-space: pre-wrap; overflow-wrap: anywhere; }
.basis-comparison { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr)); gap: 0.6rem 1rem; }
.filing-page :deep(.n-alert button) { margin-inline-start: 0.55rem; }
</style>
