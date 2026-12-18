<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { NAlert, NButton, NCard } from 'naive-ui'
import type { BookBalanceRow, BookBalanceSheet, BookPosition, IncomeTaxRow } from '../../api/incomeTax'
import RouteButton from '../RouteButton.vue'
import BookOwnerFundingTotals from './BookOwnerFundingTotals.vue'
import { bookVersionLink } from './bookYearNavigation'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import IncomeTaxBookAmount from './IncomeTaxBookAmount.vue'
import VatBalancePanel from './VatBalancePanel.vue'

const props = defineProps<{
  sheet: BookBalanceSheet
  filingRows: ReadonlyMap<string, IncomeTaxRow>
  disabled: boolean
  readOnly?: boolean
  filingLabelLanguage?: string
}>()
const emit = defineEmits<{ edit: [row: BookBalanceRow, position: BookPosition]; saved: [] }>()
const { t } = useI18n()
const positionColumns = ['opening', 'closing'] as const
const balanceSections = ['assets', 'liabilities', 'equity'] as const
const totalFields = ['assets', 'liabilities', 'equity', 'liabilities_and_equity', 'difference'] as const
const equityFields = ['opening_equity', 'closing_equity', 'owner_contributions', 'owner_drawings', 'equity_result',
  'native_profit', 'supplemental_profit_delta', 'book_profit', 'difference'] as const
const opening = computed(() => props.sheet.opening_basis)
const equityDisplay = computed(() => equityFields.map(field => ({ field, filing: props.filingRows.get(field) })))
const rowsBySection = computed(() => {
  const rows: Record<
    BookBalanceRow['section'], { row: BookBalanceRow; filing: IncomeTaxRow | undefined }[]
  > = { assets: [], liabilities: [], equity: [], owner_movements: [] }
  for (const row of props.sheet.rows) rows[row.section].push({ row, filing: props.filingRows.get(row.id) })
  return rows
})
const missingInputs = computed(() =>
  props.sheet.opening_totals.difference === null
  || props.sheet.closing_totals.difference === null
  || props.sheet.equity_check.difference === null
)

function rowLabel(row: BookBalanceRow) {
  return props.filingRows.get(row.id)?.label ?? t(row.explanation_key)
}

function editVatBook(id: 'vat_payable' | 'vat_receivable') {
  const row = props.sheet.rows.find(item => item.id === id)
  if (row) emit('edit', row, 'closing')
}

function editLabel(row: BookBalanceRow, position: BookPosition) {
  return t('incomeTax.balance.editor.editFor', {
    field: rowLabel(row),
    position: t(`incomeTax.balance.position.${position}`),
  })
}
</script>

<template>
  <NCard tag="section" size="small" class="book-balance" aria-labelledby="book-balance-heading">
    <h2 id="book-balance-heading" tabindex="-1">{{ t('incomeTax.balance.title', { currency: sheet.currency }) }}</h2>
    <dl class="book-basis">
      <div>
        <dt>{{ t('incomeTax.balance.openingBasis') }}</dt>
        <dd>{{ t(opening.explanation_key) }}</dd>
      </div>
      <div v-if="opening.previous_book_year">
        <dt>{{ t('incomeTax.balance.predecessor') }}</dt>
        <dd>
          <RouterLink :to="{ name: 'report-income-tax', query: { year: String(opening.previous_book_year.year) } }">
            {{ opening.previous_book_year.year }}
          </RouterLink>
          · <code>{{ opening.previous_book_year.id }}</code>
        </dd>
      </div>
      <div v-if="opening.close_version_id">
        <dt>{{ t('incomeTax.balance.priorClose') }}</dt>
        <dd>
          <RouterLink
            v-if="opening.previous_book_year && opening.close_version !== null"
            :to="{ name: 'report-book-year-version', params: { year: opening.previous_book_year.year, version: opening.close_version } }"
          >{{ t('incomeTax.balance.version', { version: opening.close_version }) }}</RouterLink>
          <span v-else>{{ t('incomeTax.balance.version', { version: opening.close_version }) }}</span>
          · <code>{{ opening.close_version_id }}</code>
        </dd>
      </div>
    </dl>
    <details class="book-identity">
      <summary>{{ t('incomeTax.balance.identity') }}</summary>
      <dl class="book-basis">
        <div>
          <dt>{{ t('incomeTax.balance.bookYearId') }}</dt>
          <dd><code>{{ sheet.book_year.id }}</code></dd>
        </div>
        <div>
          <dt>{{ t('incomeTax.balance.supplementVersion') }}</dt>
          <dd>{{ sheet.supplement_version }}</dd>
        </div>
        <div>
          <dt>{{ t('incomeTax.basisReference') }}</dt>
          <dd><code>{{ sheet.basis_version }}</code></dd>
        </div>
      </dl>
    </details>
    <VatBalancePanel v-if="!readOnly" in-worksheet :year="sheet.book_year.year" :disabled="disabled"
      :book-version="sheet.basis_version" @edit-book="editVatBook" @saved="emit('saved')" />
    <NAlert v-if="missingInputs" type="warning" role="status">{{ t('incomeTax.balance.missingInputs') }}</NAlert>

    <section v-if="sheet.private_funding" class="funding-summary" aria-labelledby="book-funding-heading">
      <h3 id="book-funding-heading">{{ t('privateFunding.summaryTitle') }}</h3>
      <NAlert v-if="sheet.legacy_funding_close" type="info">
        {{ t('privateFunding.legacyReopened') }}
        <IncomeTaxAmount :amount="sheet.legacy_owner_contributions ?? null" />
        <RouteButton :to="bookVersionLink(sheet.book_year.year, sheet.legacy_funding_close)" wrap>
          {{ t('bookYear.version', { version: sheet.legacy_funding_close }) }}
        </RouteButton>
      </NAlert>
      <BookOwnerFundingTotals :funding="sheet.private_funding" />
      <RouteButton v-if="!readOnly && !sheet.private_funding.closed"
        :to="{ name: 'bank-ledger', query: { funding_year: String(sheet.book_year.year) } }" wrap>
        {{ t('privateFunding.open') }}
      </RouteButton>
    </section>

    <div class="book-table-wrapper" role="region" :aria-label="t('incomeTax.balance.positions')" tabindex="0">
      <table class="book-table" role="table" :aria-label="t('incomeTax.balance.positions')">
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">{{ t('incomeTax.balance.line') }}</th>
            <th scope="col" role="columnheader">
              {{ t('incomeTax.balance.position.opening') }}
              <time :datetime="sheet.opening_on">{{ sheet.opening_on }}</time>
            </th>
            <th scope="col" role="columnheader">
              {{ t('incomeTax.balance.position.closing') }}
              <time :datetime="sheet.closing_on">{{ sheet.closing_on }}</time>
            </th>
          </tr>
        </thead>
        <tbody v-for="section in balanceSections" :key="section" role="rowgroup">
          <tr class="book-group" role="row">
            <th scope="rowgroup" colspan="3" role="rowheader">{{ t(`incomeTax.balance.section.${section}`) }}</th>
          </tr>
          <tr v-for="{ row, filing } in rowsBySection[section]" :key="row.id" :data-book-row="row.id" role="row">
            <th scope="row" role="rowheader">
              <span :lang="filing ? filingLabelLanguage : undefined">{{ rowLabel(row) }}</span>
              <template v-if="filing">
                <small class="book-row-detail">{{ t(`incomeTax.labelKind.${filing.label_kind}`) }}</small>
                <small class="book-row-detail">{{ t(filing.explanation_key) }}</small>
                <a
                  v-if="filing.citation.url.startsWith('https://')"
                  class="book-row-detail" :href="filing.citation.url" target="_blank" rel="noopener noreferrer"
                >{{ t('incomeTax.guidance', { section: filing.citation.section }) }}</a>
              </template>
            </th>
            <td
              v-for="position in positionColumns" :key="position" :data-position="position"
              :id="`book-row-${row.id}-${position}`" role="cell" tabindex="-1"
            >
              <span class="book-mobile-label" aria-hidden="true">{{ t(`incomeTax.balance.position.${position}`) }}</span>
              <template v-if="row[position]">
                <IncomeTaxBookAmount :value="row[position]" :year="sheet.book_year.year" />
                <NButton
                  v-if="!readOnly && row[position].can_edit" size="small" :disabled="disabled"
                  :aria-label="editLabel(row, position)" @click="emit('edit', row, position)"
                >{{ t('incomeTax.balance.editor.edit') }}</NButton>
              </template>
            </td>
          </tr>
        </tbody>
        <tbody role="rowgroup">
          <tr class="book-group" role="row">
            <th scope="rowgroup" colspan="3" role="rowheader">{{ t('incomeTax.balance.balanceCheck') }}</th>
          </tr>
          <tr v-for="field in totalFields" :key="field" :data-book-total="field" role="row">
            <th scope="row" role="rowheader">{{ t(`incomeTax.balance.total.${field}`) }}</th>
            <td :id="`book-total-${field}-opening`" data-position="opening" role="cell" tabindex="-1">
              <span class="book-mobile-label" aria-hidden="true">{{ t('incomeTax.balance.position.opening') }}</span>
              <IncomeTaxAmount :amount="sheet.opening_totals[field]" copyable />
            </td>
            <td :id="`book-total-${field}-closing`" data-position="closing" role="cell" tabindex="-1">
              <span class="book-mobile-label" aria-hidden="true">{{ t('incomeTax.balance.position.closing') }}</span>
              <IncomeTaxAmount :amount="sheet.closing_totals[field]" copyable />
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <h3 id="book-owner-heading">{{ t('incomeTax.balance.section.owner_movements') }}</h3>
    <div class="book-table-wrapper" role="region" aria-labelledby="book-owner-heading" tabindex="0">
      <table class="book-table" role="table" aria-labelledby="book-owner-heading">
        <thead role="rowgroup">
          <tr role="row">
            <th scope="col" role="columnheader">{{ t('incomeTax.balance.line') }}</th>
            <th scope="col" role="columnheader">{{ t('incomeTax.balance.periodAmount', { year: sheet.book_year.year }) }}</th>
          </tr>
        </thead>
        <tbody role="rowgroup">
          <tr v-for="{ row, filing } in rowsBySection.owner_movements" :key="row.id" :data-book-row="row.id" role="row">
            <th scope="row" role="rowheader">
              <span :lang="filing ? filingLabelLanguage : undefined">{{ rowLabel(row) }}</span>
              <template v-if="filing">
                <small class="book-row-detail">{{ t(filing.explanation_key) }}</small>
                <a
                  v-if="filing.citation.url.startsWith('https://')"
                  class="book-row-detail" :href="filing.citation.url" target="_blank" rel="noopener noreferrer"
                >{{ t('incomeTax.guidance', { section: filing.citation.section }) }}</a>
              </template>
            </th>
            <td :id="`book-row-${row.id}-period`" data-position="period" role="cell" tabindex="-1">
              <span class="book-mobile-label" aria-hidden="true">{{ t('incomeTax.balance.periodAmount', { year: sheet.book_year.year }) }}</span>
              <template v-if="row.period">
                <IncomeTaxBookAmount :value="row.period" :year="sheet.book_year.year" />
                <NButton
                  v-if="!readOnly && row.period.can_edit" size="small" :disabled="disabled"
                  :aria-label="editLabel(row, 'period')" @click="emit('edit', row, 'period')"
                >{{ t('incomeTax.balance.editor.edit') }}</NButton>
              </template>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <section aria-labelledby="book-equity-heading">
      <h3 id="book-equity-heading" tabindex="-1">{{ t('incomeTax.balance.equityCheck') }}</h3>
      <p>{{ t('incomeTax.balance.equityFormula') }}</p>
      <p v-if="sheet.equity_check.provisional" role="status">{{ t('incomeTax.balance.provisionalCheck') }}</p>
      <dl class="book-equity">
        <div v-for="{ field, filing } in equityDisplay" :key="field" :data-equity-check="field">
          <dt :lang="filing ? filingLabelLanguage : undefined">{{ filing?.label ?? t(`incomeTax.balance.check.${field}`) }}</dt>
          <dd><IncomeTaxAmount :amount="sheet.equity_check[field]" copyable /></dd>
          <dd v-if="filing && (field === 'equity_result' || field === 'book_profit')">
            <small class="book-row-detail">{{ t(filing.explanation_key) }}</small>
            <a
              v-if="filing.citation.url.startsWith('https://')"
              class="book-row-detail" :href="filing.citation.url" target="_blank" rel="noopener noreferrer"
            >{{ t('incomeTax.guidance', { section: filing.citation.section }) }}</a>
          </dd>
        </div>
      </dl>
    </section>
  </NCard>
</template>

<style scoped>
.book-balance h2, .book-balance h3 { margin: 0 0 0.5rem; }
.book-balance h2 { font-size: 1.15rem; }
.book-balance h3 { margin-top: 1.25rem; font-size: 1rem; }
.book-basis, .book-equity { display: flex; flex-wrap: wrap; gap: 0.65rem 1.5rem; }
.book-basis dd, .book-equity dd { margin: 0; overflow-wrap: anywhere; }
.book-balance dl dt { opacity: 0.88; }
.book-balance a { color: inherit; }
.book-identity { margin-bottom: 1rem; }
.book-identity summary { cursor: pointer; }
.book-table-wrapper { container: book-table / inline-size; margin-top: 0.75rem; }
.book-table {
  width: 100%;
  table-layout: fixed;
  border-collapse: collapse;
}
.book-table th:first-child { width: 29%; }
.book-table th, .book-table td {
  padding: 0.5rem 0.65rem;
  border-bottom: 1px solid var(--n-border-color, #ddd);
  text-align: start;
  vertical-align: top;
}
.book-table thead th, .book-group th { background: var(--n-th-color, rgba(127, 127, 127, 0.1)); }
.book-table th time, .book-row-detail { display: block; font-weight: normal; }
.book-row-detail { margin-top: 0.2rem; font-size: 0.82em; }
.book-table :deep(.n-button) {
  max-width: 100%;
  min-height: var(--n-height);
  height: auto;
  white-space: normal;
}
.book-equity > div { flex: 0 1 11rem; min-width: 0; }
.book-mobile-label { display: none; }

@container book-table (max-width: 39rem) {
  .book-table, .book-table tbody { display: block; }
  .book-table thead {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
  .book-table tbody tr {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    border-block-end: 1px solid var(--n-border-color);
    padding-block: 0.35rem;
  }
  .book-table tbody th:first-child, .book-table [data-position='period'] { grid-column: 1 / -1; width: auto; }
  .book-table th, .book-table td { min-width: 0; padding: 0.35rem 0.4rem; border: 0; }
  .book-mobile-label { display: block; font-size: 0.8rem; font-weight: 600; }
  .book-group { padding-block: 0; }
}
.funding-summary { display: grid; gap: .7rem; margin-block: 1rem; }
.funding-summary > a { justify-self: start; }
</style>
