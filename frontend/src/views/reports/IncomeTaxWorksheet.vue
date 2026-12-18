<script setup lang="ts">
import { bookCloseReturn } from '../../router/bookCloseNavigation'
import { computed, nextTick, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { NAlert, NButton, NCard, NInputNumber } from 'naive-ui'
import {
  fetchIncomeTaxWorksheet, type AnnualIncomeTaxWorksheet, type BookBalanceRow, type BookPosition,
  type IncomeTaxRow, type IncomeTaxSource,
} from '../../api/incomeTax'
import IncomeTaxAllocationEditor from '../../components/reports/IncomeTaxAllocationEditor.vue'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import IncomeTaxBalanceSheet from '../../components/reports/IncomeTaxBalanceSheet.vue'
import IncomeTaxBookSupplementEditor from '../../components/reports/IncomeTaxBookSupplementEditor.vue'
import IncomeTaxSources from '../../components/reports/IncomeTaxSources.vue'
import IncomeTaxSupplementEditor from '../../components/reports/IncomeTaxSupplementEditor.vue'
import RouteButton from '../../components/RouteButton.vue'
import { filingWorksheetLink, privateFundingReturn } from '../../components/reports/bookYearNavigation'

type WorksheetEdit =
  | { kind: 'allocation'; source: IncomeTaxSource }
  | { kind: 'supplement'; row: IncomeTaxRow }
  | { kind: 'book'; row: BookBalanceRow; position: BookPosition }

const props = defineProps<{ snapshot?: AnnualIncomeTaxWorksheet }>()
const savedMessages: Record<WorksheetEdit['kind'], string> = {
  allocation: 'incomeTax.saved',
  supplement: 'incomeTax.supplement.saved',
  book: 'incomeTax.balance.editor.saved',
}

const { t, te } = useI18n()
const route = useRoute()
const router = useRouter()
const minYear = 2000
const maxYear = 2100
const currentYear = Number(new Intl.DateTimeFormat('en-GB', {
  year: 'numeric',
  timeZone: 'Europe/Amsterdam',
}).format(new Date()))
const year = ref<number | null>(readYear(route.query.year) ?? currentYear)
const yearInput = ref<{ focus: () => void } | null>(null)
const liveWorksheet = ref<AnnualIncomeTaxWorksheet | null>(null)
const worksheet = computed(() => props.snapshot ?? liveWorksheet.value)
const precloseReturn = computed(() => bookCloseReturn(route.query))
const fundingReturn = computed(() => privateFundingReturn(route.query))
const selectedYear = computed(() => readYear(route.query.year))
const busy = ref(false)
const failed = ref(false)
const editing = ref<WorksheetEdit | null>(null)
const saved = ref<WorksheetEdit['kind'] | null>(null)
const savedNotice = ref<HTMLElement | null>(null)
const expandedRowId = ref<string | null>(null)
let editingTrigger: HTMLElement | null = null
let loadGeneration = 0

const validYear = computed(() => isValidYear(year.value))
const accountingBasisUnavailable = computed(() => {
  const basis = worksheet.value?.accounting_basis
  return basis === 'mixed_currency' || basis === 'unknown_currency' || basis === 'unsupported_currency'
})
const sections = computed(() => {
  const groups = new Map<IncomeTaxRow['section'], IncomeTaxRow[]>()
  const bookRows = new Set<string>(worksheet.value?.balance_sheet.rows.map(row => row.id))
  bookRows.add('equity_result').add('book_profit')
  for (const row of worksheet.value?.rows ?? []) {
    if (bookRows.has(row.id) || row.section === 'fiscal') continue
    const group = groups.get(row.section)
    if (group) group.push(row)
    else groups.set(row.section, [row])
  }
  return groups
})
const filingRows = computed(() => new Map(worksheet.value?.rows.map(row => [row.id, row])))
const filingLabelLanguage = computed(() => worksheet.value?.edition?.country_code === 'NL' ? 'nl' : undefined)
const labels = computed(() => new Map(worksheet.value?.rows.map(row => [row.id, row.label])))
const parentLabels = computed(() => {
  const result = new Map<string, string>()
  for (const rows of sections.value.values()) {
    const byId = new Map(rows.map(row => [row.id, row.label]))
    for (const row of rows) {
      const parentLabel = byId.get(row.parent_total)
      if (parentLabel && row.parent_total !== row.id) result.set(row.id, parentLabel)
    }
  }
  return result
})
const sourceById = computed(() => new Map(worksheet.value?.sources.map(source => [source.id, source])))
const unmapped = computed(() => findSources(worksheet.value?.unassigned_source_ids ?? []))

watch([() => route.name, () => route.query.year], ([name, value]) => {
  if (props.snapshot) return
  if (name !== 'report-income-tax') {
    loadGeneration++
    return
  }
  const selectedYear = readYear(value)
  if (selectedYear === null) {
    void router.replace({ query: { ...route.query, year: String(currentYear) }, hash: route.hash })
    return
  }
  year.value = selectedYear
  void load(selectedYear)
}, { immediate: true })

watch([worksheet, () => route.hash], async ([result, hash], _, onCleanup) => {
  if (props.snapshot || !result || route.name !== 'report-income-tax' || !hash) return
  let current = true
  onCleanup(() => { current = false })
  const id = hash.slice(1)
  await nextTick()
  if (!current) return
  const target = document.getElementById(id) ?? document.getElementById('accounting-basis-title')
  if (!target) return
  const disclosure = target.closest('details')
  if (disclosure) disclosure.open = true
  target.focus()
  target.scrollIntoView({ block: 'center' })
}, { flush: 'post' })

function isValidYear(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= minYear && value <= maxYear
}

function readYear(value: unknown) {
  if (typeof value !== 'string' || !/^[0-9]{4}$/.test(value)) return null
  const parsed = Number(value)
  return isValidYear(parsed) ? parsed : null
}

function findSources(ids: string[]) {
  return ids.flatMap(id => {
    const source = sourceById.value.get(id)
    return source ? [source] : []
  })
}

async function load(selectedYear: number, savedKind: WorksheetEdit['kind'] | null = null) {
  const generation = ++loadGeneration
  busy.value = true
  failed.value = false
  saved.value = savedKind
  liveWorksheet.value = null
  editing.value = null
  editingTrigger = null
  if (!savedKind) expandedRowId.value = null
  try {
    const result = await fetchIncomeTaxWorksheet(selectedYear)
    if (generation === loadGeneration) liveWorksheet.value = result
  } catch {
    if (generation === loadGeneration) failed.value = true
  } finally {
    if (generation === loadGeneration) busy.value = false
  }
}

async function refreshVatBook(selectedYear: number) {
  const generation = ++loadGeneration
  try {
    const result = await fetchIncomeTaxWorksheet(selectedYear)
    if (generation === loadGeneration) liveWorksheet.value = result
  } catch {
    if (generation === loadGeneration) failed.value = true
  }
}

function loadYear(selectedYear: number | null) {
  if (!isValidYear(selectedYear) || busy.value || editing.value) return
  if (selectedYear === readYear(route.query.year)) {
    void load(selectedYear)
  } else {
    void router.push({ query: { ...route.query, year: String(selectedYear) } })
  }
}

function startEditing(edit: WorksheetEdit) {
  editingTrigger = document.activeElement instanceof HTMLElement ? document.activeElement : null
  editing.value = edit
  saved.value = null
}

async function cancelEdit() {
  editing.value = null
  await nextTick()
  if (editingTrigger?.isConnected) editingTrigger.focus()
  else yearInput.value?.focus()
}

async function finishEdit(resultYear: number) {
  if (!editing.value || resultYear !== worksheet.value?.year || resultYear !== readYear(route.query.year)) return
  void load(resultYear, editing.value.kind)
  await nextTick()
  savedNotice.value?.focus()
}

function applyRefreshed(result: AnnualIncomeTaxWorksheet) {
  if (editing.value && result.year === worksheet.value?.year && result.year === readYear(route.query.year)) liveWorksheet.value = result
}
</script>

<template>
  <div :class="{ 'worksheet-page': !snapshot }">
    <div class="worksheet">
      <header class="worksheet-header">
        <h2 v-if="snapshot">{{ t('bookYear.frozenWorksheet') }}</h2>
        <template v-else>
          <h1>{{ t('incomeTax.title') }}</h1>
          <nav v-if="selectedYear && !editing" class="annual-navigation" :aria-label="t('bookYear.navigation')">
            <RouteButton v-if="precloseReturn" :to="precloseReturn" wrap>{{ t('bankReview.returnToClose') }}</RouteButton>
            <RouteButton v-if="fundingReturn" :to="fundingReturn" wrap>{{ t('privateFunding.return') }}</RouteButton>
            <RouterLink :to="filingWorksheetLink(selectedYear)" custom v-slot="{ href, navigate }">
              <NButton tag="a" :href="href" data-filing-action="open" @click="navigate">{{ t('incomeTax.filing.title') }}</NButton>
            </RouterLink>
            <RouterLink :to="{ name: 'report-book-year-preview', params: { year: selectedYear } }" custom v-slot="{ href, navigate }">
              <NButton tag="a" :href="href" @click="navigate">{{ t('bookYear.preview') }}</NButton>
            </RouterLink>
          </nav>
        </template>
      </header>

      <NCard v-if="!snapshot" size="small">
        <form class="year-form" @submit.prevent="loadYear(year)">
          <label for="income-tax-year">{{ t('incomeTax.year') }}</label>
          <NInputNumber
            ref="yearInput" v-model:value="year" :min="minYear" :max="maxYear" :show-button="false"
            :input-props="{ id: 'income-tax-year', inputmode: 'numeric', required: true }" :disabled="busy || !!editing"
          />
          <NButton attr-type="submit" :loading="busy" :disabled="!validYear || busy || !!editing">
            {{ t('incomeTax.loadYear') }}
          </NButton>
        </form>
      </NCard>

      <p v-if="saved" ref="savedNotice" tabindex="-1" role="status">{{ t(savedMessages[saved]) }}</p>
      <NAlert v-if="failed" type="error" role="alert">
        {{ t(saved ? 'incomeTax.refreshAfterSaveFailed' : 'incomeTax.loadFailed') }}
      </NAlert>
      <p v-if="busy" role="status">{{ t('incomeTax.loading') }}</p>

      <template v-if="worksheet">
        <NCard tag="section" size="small" aria-labelledby="accounting-basis-title">
          <h2 id="accounting-basis-title" tabindex="-1">{{ t('incomeTax.accountingBasis') }}</h2>
          <dl class="worksheet-basis">
            <div>
              <dt>{{ t('incomeTax.registeredCountry') }}</dt>
              <dd>{{ worksheet.country_code ?? t('incomeTax.countryMissing') }}</dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.year') }}</dt>
              <dd>{{ worksheet.year }}</dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.basis') }}</dt>
              <dd>{{ t(`incomeTax.basisStatus.${worksheet.basis_status}`) }}</dd>
            </div>
            <template v-if="worksheet.edition">
              <div>
                <dt>{{ t('incomeTax.publishedEdition') }}</dt>
                <dd>{{ worksheet.edition.country_code }} · {{ worksheet.edition.year }} · {{ worksheet.edition.version }}</dd>
              </div>
              <div>
                <dt>{{ t('incomeTax.allocationVersion') }}</dt>
                <dd>{{ worksheet.allocation_version }}</dd>
              </div>
            </template>
          </dl>
          <details v-if="worksheet.basis_version" class="basis-reference">
            <summary>{{ t('incomeTax.basisReference') }}</summary>
            <code>{{ worksheet.basis_version }}</code>
          </details>
          <p v-if="worksheet.availability === 'supported' && !accountingBasisUnavailable" role="status">{{ t(worksheet.availability_key) }}</p>
          <NAlert v-if="worksheet.availability !== 'supported'" type="info" role="status">
            {{ t(snapshot && worksheet.availability === 'missing_country' ? 'bookYear.countryMissingAtClose' : worksheet.availability_key,
              { country: worksheet.country_code, year: worksheet.year }) }}
            <div v-if="!snapshot && worksheet.available_years.length" class="published-years">
              <span>{{ t('incomeTax.availableYears') }}</span>
              <NButton
                v-for="availableYear in worksheet.available_years"
                :key="availableYear"
                size="small"
                :disabled="!!editing"
                :aria-label="t('incomeTax.loadPublishedYear', { year: availableYear })"
                @click="loadYear(availableYear)"
              >
                {{ availableYear }}
              </NButton>
            </div>
          </NAlert>
        </NCard>

        <NCard tag="section" size="small" aria-labelledby="accrued-figures-title">
          <h2 id="accrued-figures-title" tabindex="-1">
            {{ worksheet.currency ? t('incomeTax.accruedFigures', { currency: worksheet.currency }) : t('incomeTax.accruedFiguresNoCurrency') }}
          </h2>
          <NAlert v-if="accountingBasisUnavailable" type="warning" role="status">
            {{ t(`incomeTax.accountingCurrency.${worksheet.accounting_basis}`, { currency: worksheet.currency }) }}
          </NAlert>
          <dl v-if="worksheet.profit_loss" class="figure-grid">
            <div>
              <dt>{{ t('incomeTax.figures.revenue') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.revenue" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.expenses') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.expenses" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.profit') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.profit" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.depreciation') }}</dt>
              <dd>
                <IncomeTaxAmount :amount="worksheet.profit_loss.fixed_asset_depreciation" copyable />
                <small v-if="worksheet.profit_loss.fixed_asset_depreciation_provisional">{{ t('incomeTax.sourceEstimate') }}</small>
              </dd>
            </div>
          </dl>
          <dl v-if="worksheet.profit_loss && worksheet.profit_loss.period_result !== null" class="figure-grid">
            <div>
              <dt>{{ t('incomeTax.figures.supplementalRevenue') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.supplemental_revenue" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.supplementalExpenses') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.supplemental_expenses" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.supplementalProfitDelta') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.supplemental_profit_delta" copyable /></dd>
            </div>
            <div>
              <dt>{{ t('incomeTax.figures.periodResult') }}</dt>
              <dd><IncomeTaxAmount :amount="worksheet.profit_loss.period_result" copyable /></dd>
            </div>
          </dl>
        </NCard>

        <IncomeTaxAllocationEditor
          v-if="editing?.kind === 'allocation'"
          :source="editing.source"
          :worksheet="worksheet"
          @refreshed="applyRefreshed"
          @saved="finishEdit($event.year)"
          @cancel="cancelEdit"
        />
        <IncomeTaxSupplementEditor
          v-else-if="editing?.kind === 'supplement'"
          :row="editing.row"
          :worksheet="worksheet"
          @refreshed="applyRefreshed"
          @saved="finishEdit($event.year)"
          @cancel="cancelEdit"
        />
        <IncomeTaxBookSupplementEditor
          v-else-if="editing?.kind === 'book'"
          :sheet="worksheet.balance_sheet"
          :row="editing.row"
          :position="editing.position"
          :label="filingRows.get(editing.row.id)?.label ?? t(`incomeTax.balance.rows.${editing.row.id}`)"
          :other-current-debt-label="filingRows.get('other_current_debt')?.label"
          @refreshed="applyRefreshed"
          @saved="finishEdit($event.book_year.year)"
          @cancel="cancelEdit"
        />

        <IncomeTaxBalanceSheet
          @saved="refreshVatBook(worksheet.balance_sheet.book_year.year)"
          :sheet="worksheet.balance_sheet"
          :filing-rows="filingRows"
          :disabled="!!editing"
          :read-only="!!snapshot"
          :filing-label-language="filingLabelLanguage"
          @edit="(row, position) => startEditing({ kind: 'book', row, position })"
        />

        <template v-if="worksheet.edition && worksheet.availability === 'supported' && !accountingBasisUnavailable && worksheet.profit_loss">
          <NCard tag="section" size="small" aria-labelledby="unmapped-title">
            <h2 id="unmapped-title" tabindex="-1">{{ t('incomeTax.unmapped') }}</h2>
            <dl class="worksheet-basis">
              <div>
                <dt>{{ t('incomeTax.figures.unassignedRevenue') }}</dt>
                <dd><IncomeTaxAmount :amount="worksheet.profit_loss.unassigned_revenue" copyable /></dd>
              </div>
              <div>
                <dt>{{ t('incomeTax.figures.unassignedExpenses') }}</dt>
                <dd><IncomeTaxAmount :amount="worksheet.profit_loss.unassigned_expenses" copyable /></dd>
              </div>
            </dl>
            <p v-if="!worksheet.sources.length">{{ t('incomeTax.noSourcesInYear') }}</p>
            <p v-else-if="!unmapped.length">{{ t('incomeTax.noUnmappedSources') }}</p>
            <IncomeTaxSources
              v-else :sources="unmapped" :labels="labels" :disabled="!!editing" :read-only="!!snapshot"
              @edit="startEditing({ kind: 'allocation', source: $event })"
            />
          </NCard>

          <NCard tag="section" size="small" aria-labelledby="filing-rows-title">
            <h2 id="filing-rows-title" tabindex="-1">{{ t('incomeTax.filingRows') }}</h2>
            <details v-for="[section, rows] in sections" :key="section" class="filing-section" :open="section === 'profit_loss'">
              <summary>{{ t(`incomeTax.section.${section}`) }}</summary>
              <div class="filing-table-wrapper" role="region" :aria-label="t(`incomeTax.section.${section}`)" tabindex="0">
                <table class="filing-table" role="table" :aria-label="t(`incomeTax.section.${section}`)">
                  <thead role="rowgroup">
                    <tr role="row">
                      <th scope="col" role="columnheader">{{ t('incomeTax.field') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.systemAmount') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.allocationDelta') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.supplementalDelta') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.resultAmount') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.inputStatus') }}</th>
                      <th scope="col" role="columnheader">{{ t('incomeTax.sources') }}</th>
                    </tr>
                  </thead>
                  <tbody role="rowgroup">
                    <template v-for="row in rows" :key="row.id">
                      <tr :id="`income-tax-row-${row.id}`" :data-field-id="row.id" role="row" tabindex="-1">
                        <th scope="row" role="rowheader">
                          <div :class="{ 'filing-detail': parentLabels.has(row.id) }">
                            <span class="filing-label" :lang="filingLabelLanguage">{{ row.label }}</span>
                            <small v-if="parentLabels.has(row.id)" class="row-meta">
                              {{ t('incomeTax.includedIn', { field: parentLabels.get(row.id) }) }}
                            </small>
                            <div class="row-meta">
                              {{ t(`incomeTax.labelKind.${row.label_kind}`) }} · {{ t(`incomeTax.sign.${row.sign}`) }}
                            </div>
                            <div class="explanation">{{ t(te(row.explanation_key) ? row.explanation_key : 'incomeTax.explanationUnavailable') }}</div>
                            <span class="row-meta">{{ t(`incomeTax.applicability.${row.applicability}`) }}</span>
                            <a
                              v-if="row.citation.url.startsWith('https://')"
                              class="guidance"
                              :href="row.citation.url"
                              target="_blank"
                              rel="noopener noreferrer"
                            >
                              {{ t('incomeTax.guidance', { section: row.citation.section }) }}
                            </a>
                          </div>
                        </th>
                        <td role="cell"><span class="filing-mobile-label" aria-hidden="true">{{ t('incomeTax.systemAmount') }}</span><IncomeTaxAmount :amount="row.system_amount" /></td>
                        <td role="cell"><span class="filing-mobile-label" aria-hidden="true">{{ t('incomeTax.allocationDelta') }}</span><IncomeTaxAmount :amount="row.allocation_delta" /></td>
                        <td role="cell"><span class="filing-mobile-label" aria-hidden="true">{{ t('incomeTax.supplementalDelta') }}</span><IncomeTaxAmount :amount="row.supplemental_delta" /></td>
                        <td role="cell"><span class="filing-mobile-label" aria-hidden="true">{{ t('incomeTax.resultAmount') }}</span><IncomeTaxAmount :amount="row.amount" copyable /></td>
                        <td role="cell" class="filing-status">
                          <span class="filing-mobile-label" aria-hidden="true">{{ t('incomeTax.inputStatus') }}</span>
                          {{ t(`incomeTax.status.${row.input_status}`) }}
                          <small v-if="row.provisional">{{ t('incomeTax.basisStatus.provisional') }}</small>
                          <small v-if="row.supplement_needs_review">{{ t('incomeTax.supplement.needsReview') }}</small>
                          <small v-if="row.input_status === 'needs_input' && !row.can_edit_supplement && row.input_mode !== 'allocation'">
                            {{ t('incomeTax.inputUnavailable') }}
                          </small>
                        </td>
                        <td role="cell" class="filing-actions">
                          <NButton
                            v-if="row.source_ids.length"
                            size="small"
                            :aria-controls="`income-tax-source-row-${row.id}`"
                            :aria-expanded="expandedRowId === row.id"
                            :aria-label="t('incomeTax.sourcesFor', { field: row.label, count: row.source_ids.length })"
                            @click="expandedRowId = expandedRowId === row.id ? null : row.id"
                          >
                            {{ t('incomeTax.viewSources', { count: row.source_ids.length }) }}
                          </NButton>
                          <small v-if="row.supplement" class="supplement-reference">
                            {{ t('incomeTax.supplement.reference') }} · {{ row.supplement.source_reference }}
                          </small>
                          <NButton
                            v-if="!snapshot && row.can_edit_supplement"
                            class="edit-supplement"
                            size="small"
                            :disabled="!!editing"
                            :aria-label="t('incomeTax.supplement.editFor', { field: row.label })"
                            @click="startEditing({ kind: 'supplement', row })"
                          >
                            {{ t('incomeTax.supplement.edit') }}
                          </NButton>
                          <span v-if="!row.source_ids.length && !row.can_edit_supplement && !row.supplement" aria-hidden="true">—</span>
                        </td>
                      </tr>
                      <tr
                        v-if="row.source_ids.length"
                        v-show="expandedRowId === row.id"
                        :id="`income-tax-source-row-${row.id}`"
                        class="filing-source-row"
                        role="row"
                      >
                        <td colspan="7" role="cell">
                          <IncomeTaxSources
                            v-if="expandedRowId === row.id"
                            :sources="findSources(row.source_ids)"
                            :labels="labels"
                            :disabled="!!editing"
                            :read-only="!!snapshot"
                            @edit="startEditing({ kind: 'allocation', source: $event })"
                          />
                        </td>
                      </tr>
                    </template>
                  </tbody>
                </table>
              </div>
            </details>
          </NCard>
        </template>
      </template>
    </div>
  </div>
</template>

<style scoped>
.worksheet-page {
  max-width: 960px;
  margin-inline: auto;
  padding: 24px 16px;
}
.worksheet {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  overflow-wrap: anywhere;
}
.worksheet h1 { margin: 0; font-size: 24px; font-weight: 600; }
.worksheet h2 { margin: 0 0 0.5rem; font-size: 1.15rem; }
.worksheet > p { margin: 0; }
.worksheet :deep(.worksheet-amount) { max-width: 100%; }
.worksheet :deep(.worksheet-amount code) { min-width: 0; white-space: normal; }
.worksheet-header, .annual-navigation, .year-form, .published-years {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}
.worksheet-header { justify-content: space-between; }
.year-form .n-input-number { width: 7rem; }
.published-years { margin-top: 0.5rem; }
.worksheet-basis, .figure-grid {
  gap: 0.75rem 1rem;
  margin: 0.5rem 0;
}
.worksheet-basis {
  display: flex;
  flex-wrap: wrap;
}
.figure-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 10rem), 1fr));
}
.worksheet-basis dt, .figure-grid dt { font-size: 0.875rem; }
.figure-grid > div {
  padding: 0.5rem 0;
}
.figure-grid dd { font-size: 1.1rem; font-weight: 600; }
.figure-grid small { font-weight: normal; }
.worksheet-basis dd, .figure-grid dd { margin: 0; }
.basis-reference code { word-break: break-all; }
.basis-reference summary, .filing-section > summary { cursor: pointer; }
.filing-section > summary {
  border-top: 1px solid var(--n-border-color, #ddd);
  padding-block: 0.65rem;
  font-weight: 600;
}
.filing-table-wrapper { container: filing-table / inline-size; }
.filing-table {
  border-collapse: collapse;
  table-layout: fixed;
  width: 100%;
  text-align: start;
}
.filing-table thead th { background: var(--n-th-color, rgba(127, 127, 127, 0.1)); }
.filing-table thead th:first-child { width: 34%; }
.filing-table thead th:nth-last-child(2) { width: 12%; }
.filing-table thead th:last-child { width: 15%; }
.filing-table th, .filing-table td {
  border-bottom: 1px solid var(--n-border-color, #ddd);
  padding: 0.55rem 0.4rem;
  text-align: start;
  vertical-align: top;
}
.filing-table th[scope='row'] { font-weight: normal; }
.filing-actions :deep(.n-button) {
  max-width: 100%;
  min-height: var(--n-height);
  height: auto;
  white-space: normal;
}
.filing-label { font-weight: 650; }
.filing-detail { padding-inline-start: 1rem; }
.explanation { margin-block: 0.25rem; }
.supplement-reference { overflow-wrap: anywhere; }
.edit-supplement { display: flex; margin-block-start: 0.35rem; }
.row-meta, small { opacity: 0.82; }
small { display: block; font-size: 0.8em; }
.guidance { color: inherit; display: inline-block; }
.filing-source-row td { padding-inline: 1rem; }
.filing-mobile-label { display: none; }

@container filing-table (max-width: 46rem) {
  .filing-table, .filing-table tbody { display: block; }
  .filing-table thead {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
  .filing-table tbody tr:not(.filing-source-row) {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    border-block-start: 1px solid var(--n-border-color);
    padding-block: 0.5rem;
  }
  .filing-table th, .filing-table td { min-width: 0; border: 0; padding: 0.3rem 0.4rem; }
  .filing-table th, .filing-status, .filing-actions { grid-column: 1 / -1; }
  .filing-source-row, .filing-source-row td { display: block; }
  .filing-detail { padding-inline-start: 0; }
  .filing-mobile-label { display: block; font-size: 0.8rem; font-weight: 600; }
}

@media (max-width: 600px) {
  .worksheet-page { padding: 16px 14px; }
  .worksheet { gap: 12px; }
  .worksheet-header { align-items: flex-start; flex-direction: column; }
  .worksheet > .n-card > :deep(.n-card__content) { padding-inline: 12px; }
  .figure-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
