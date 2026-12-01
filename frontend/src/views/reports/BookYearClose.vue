<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute } from 'vue-router'
import { NAlert, NButton, NCard, NTag } from 'naive-ui'
import {
  fetchBookCloseVersion, fetchBookCloseVersions, fetchBookYearPreview,
  type BookCloseVersionDetail, type BookCloseVersionHistory, type BookYearPreview,
} from '../../api/bookYears'
import { ApiError } from '../../api/http'
import { annualWorksheetLink, filingWorksheetLink } from '../../components/reports/bookYearNavigation'
import BookYearCoverage from '../../components/reports/BookYearCoverage.vue'
import BookYearEvidence from '../../components/reports/BookYearEvidence.vue'
import BookYearReadiness from '../../components/reports/BookYearReadiness.vue'
import BookYearTime from '../../components/reports/BookYearTime.vue'
import IncomeTaxWorksheet from './IncomeTaxWorksheet.vue'

type Screen = 'preview' | 'versions' | 'version'
type State = { kind: 'loading' | 'error' | 'missing' | 'invalid' }
  | { kind: 'preview'; data: BookYearPreview }
  | { kind: 'versions'; data: BookCloseVersionHistory }
  | { kind: 'version'; data: BookCloseVersionDetail }

const { t } = useI18n()
const route = useRoute()
const state = ref<State>({ kind: 'loading' })
const retry = ref(0)
const year = computed(() => readParam(route.params.year, 2000, 2100))
const version = computed(() => readParam(route.params.version, 1, 2147483647))
const screen = computed<Screen | undefined>(() => {
  switch (route.name) {
    case 'report-book-year-preview': return 'preview'
    case 'report-book-year-versions': return 'versions'
    case 'report-book-year-version': return 'version'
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
  if (screen.value === 'version' && year.value && version.value) {
    return t('bookYear.detailHeading', { year: year.value, version: version.value })
  }
  if (screen.value === 'versions' && year.value) return t('bookYear.historyHeading', { year: year.value })
  if (screen.value === 'preview' && year.value) return t('bookYear.previewHeading', { year: year.value })
  return t('bookYear.history')
})

watch([screen, year, version, retry], async ([page, selectedYear, selectedVersion], _, onCleanup) => {
  if (!page) return
  if (!selectedYear || (page === 'version' && !selectedVersion)) {
    state.value = { kind: 'invalid' }
    return
  }
  let latest = true
  onCleanup(() => { latest = false })
  state.value = { kind: 'loading' }
  try {
    const result = await load(page, selectedYear, selectedVersion)
    if (latest) state.value = result
  } catch (error) {
    if (latest) state.value = {
      kind: page === 'version' && error instanceof ApiError && error.status === 404 ? 'missing' : 'error',
    }
  }
}, { immediate: true })

watch([() => route.hash, state], ([hash, current]) => {
  if (current.kind === 'version' && evidenceSections.some(section => section.anchor === hash)) {
    document.getElementById(hash.slice(1))?.focus()
  }
}, { flush: 'post' })

function readParam(value: unknown, min: number, max: number) {
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed >= min && parsed <= max ? parsed : null
}

async function load(page: Screen, selectedYear: number, selectedVersion: number | null): Promise<State> {
  if (page === 'preview') return { kind: page, data: await fetchBookYearPreview(selectedYear) }
  if (page === 'versions') return { kind: page, data: await fetchBookCloseVersions(selectedYear) }
  return selectedVersion === null ? { kind: 'invalid' } : { kind: page, data: await fetchBookCloseVersion(selectedYear, selectedVersion) }
}
</script>

<template>
  <NCard>
    <div class="book-year">
      <header>
        <h1>{{ heading }}</h1>
        <nav :aria-label="t('bookYear.navigation')">
          <RouterLink :to="year ? annualWorksheetLink(year) : { name: 'report-income-tax' }">
            {{ t('bookYear.backToWorksheet') }}
          </RouterLink>
          <RouterLink v-if="year" :to="filingWorksheetLink(year)">{{ t('incomeTax.filing.title') }}</RouterLink>
          <RouterLink v-if="year && screen !== 'preview'" :to="{ name: 'report-book-year-preview', params: { year } }">
            {{ t('bookYear.preview') }}
          </RouterLink>
          <RouterLink v-if="year && screen !== 'versions'" :to="{ name: 'report-book-year-versions', params: { year } }">
            {{ t('bookYear.history') }}
          </RouterLink>
          <RouterLink v-if="canUploadEvidence" :to="{ name: 'bank-imports' }">
            {{ t('bookYear.uploadBankEvidence') }}
          </RouterLink>
          <template v-if="state.kind === 'version'">
            <RouterLink v-for="section in evidenceSections" :key="section.anchor" :to="{ hash: section.anchor }">
              {{ t(section.label) }}
            </RouterLink>
          </template>
        </nav>
      </header>

      <p v-if="state.kind === 'loading'" role="status">{{ t('bookYear.loading') }}</p>
      <NAlert v-else-if="state.kind === 'error' || state.kind === 'missing' || state.kind === 'invalid'" type="error" role="alert">
        {{ t(`bookYear.error.${state.kind}`) }}
        <NButton v-if="state.kind !== 'invalid'" class="retry" size="small" @click="retry++">{{ t('common.retry') }}</NButton>
      </NAlert>

      <BookYearReadiness v-else-if="state.kind === 'preview'" :preview="state.data" />

      <template v-else-if="state.kind === 'versions'">
        <p v-if="!state.data.versions.length">{{ t('bookYear.emptyHistory') }}</p>
        <ul v-else class="version-list">
          <li v-for="entry in state.data.versions" :key="entry.id" :data-history-version="entry.version">
            <div class="version-link">
              <RouterLink :to="{ name: 'report-book-year-version', params: { year: state.data.book_year.year, version: entry.version } }">
                {{ t('bookYear.version', { version: entry.version }) }}
              </RouterLink>
              <NTag v-if="entry.version === state.data.active_version" size="small" type="success">{{ t('bookYear.active') }}</NTag>
            </div>
            <BookYearTime :value="entry.closed_at" />
            <div>{{ t('incomeTax.registeredCountry') }} · {{ entry.country_code ?? t('incomeTax.countryMissing') }}</div>
            <div v-if="entry.edition">{{ t('incomeTax.publishedEdition') }} · {{ entry.edition.country_code }} · {{ entry.edition.year }} · {{ entry.edition.version }}</div>
            <div class="history-evidence">
              <RouterLink
                v-for="section in evidenceSections" :key="section.anchor"
                :to="{ name: 'report-book-year-version', params: { year: state.data.book_year.year, version: entry.version }, hash: section.anchor }"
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
        </section>
        <BookYearCoverage :coverage="state.data.coverage" />
        <BookYearEvidence :detail="state.data" />
        <IncomeTaxWorksheet :key="state.data.metadata.id" :snapshot="state.data.worksheet" />
      </template>
    </div>
  </NCard>
</template>

<style scoped>
.book-year { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1.25rem; }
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
.retry { margin-inline-start: 0.6rem; }
</style>
