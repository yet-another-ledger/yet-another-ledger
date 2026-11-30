<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { NAlert, NButton } from 'naive-ui'
import type { BookBalanceRow, BookBalanceSheet, BookPosition, IncomeTaxRow } from '../../api/incomeTax'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import IncomeTaxBookAmount from './IncomeTaxBookAmount.vue'

const props = defineProps<{
  sheet: BookBalanceSheet
  filingRows: ReadonlyMap<string, IncomeTaxRow>
  disabled: boolean
  readOnly?: boolean
  filingLabelLanguage?: string
}>()
const emit = defineEmits<{ edit: [row: BookBalanceRow, position: BookPosition] }>()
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

function editLabel(row: BookBalanceRow, position: BookPosition) {
  return t('incomeTax.balance.editor.editFor', {
    field: rowLabel(row),
    position: t(`incomeTax.balance.position.${position}`),
  })
}
</script>

<template>
  <section class="book-balance" aria-labelledby="book-balance-heading">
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
    <NAlert v-if="missingInputs" type="warning" role="status">{{ t('incomeTax.balance.missingInputs') }}</NAlert>

    <div class="book-table-wrapper" role="region" :aria-label="t('incomeTax.balance.positions')" tabindex="0">
      <table class="book-table" :aria-label="t('incomeTax.balance.positions')">
        <thead>
          <tr>
            <th scope="col">{{ t('incomeTax.balance.line') }}</th>
            <th scope="col">
              {{ t('incomeTax.balance.position.opening') }}
              <time :datetime="sheet.opening_on">{{ sheet.opening_on }}</time>
            </th>
            <th scope="col">
              {{ t('incomeTax.balance.position.closing') }}
              <time :datetime="sheet.closing_on">{{ sheet.closing_on }}</time>
            </th>
          </tr>
        </thead>
        <tbody v-for="section in balanceSections" :key="section">
          <tr class="book-group">
            <th scope="rowgroup" colspan="3">{{ t(`incomeTax.balance.section.${section}`) }}</th>
          </tr>
          <tr v-for="{ row, filing } in rowsBySection[section]" :key="row.id" :data-book-row="row.id">
            <th scope="row">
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
              :id="`book-row-${row.id}-${position}`" tabindex="-1"
            >
              <template v-if="row[position]">
                <IncomeTaxBookAmount :value="row[position]" :year="sheet.book_year.year" />
                <NButton
                  v-if="!readOnly && row[position].can_edit" size="tiny" :disabled="disabled"
                  :aria-label="editLabel(row, position)" @click="emit('edit', row, position)"
                >{{ t('incomeTax.balance.editor.edit') }}</NButton>
              </template>
            </td>
          </tr>
        </tbody>
        <tbody>
          <tr class="book-group">
            <th scope="rowgroup" colspan="3">{{ t('incomeTax.balance.balanceCheck') }}</th>
          </tr>
          <tr v-for="field in totalFields" :key="field" :data-book-total="field">
            <th scope="row">{{ t(`incomeTax.balance.total.${field}`) }}</th>
            <td :id="`book-total-${field}-opening`" data-position="opening" tabindex="-1">
              <IncomeTaxAmount :amount="sheet.opening_totals[field]" copyable />
            </td>
            <td :id="`book-total-${field}-closing`" data-position="closing" tabindex="-1">
              <IncomeTaxAmount :amount="sheet.closing_totals[field]" copyable />
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <h3 id="book-owner-heading">{{ t('incomeTax.balance.section.owner_movements') }}</h3>
    <div class="book-table-wrapper" role="region" aria-labelledby="book-owner-heading" tabindex="0">
      <table class="book-table" aria-labelledby="book-owner-heading">
        <thead>
          <tr>
            <th scope="col">{{ t('incomeTax.balance.line') }}</th>
            <th scope="col">{{ t('incomeTax.balance.periodAmount', { year: sheet.book_year.year }) }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="{ row, filing } in rowsBySection.owner_movements" :key="row.id" :data-book-row="row.id">
            <th scope="row">
              <span :lang="filing ? filingLabelLanguage : undefined">{{ rowLabel(row) }}</span>
              <template v-if="filing">
                <small class="book-row-detail">{{ t(filing.explanation_key) }}</small>
                <a
                  v-if="filing.citation.url.startsWith('https://')"
                  class="book-row-detail" :href="filing.citation.url" target="_blank" rel="noopener noreferrer"
                >{{ t('incomeTax.guidance', { section: filing.citation.section }) }}</a>
              </template>
            </th>
            <td :id="`book-row-${row.id}-period`" data-position="period" tabindex="-1">
              <template v-if="row.period">
                <IncomeTaxBookAmount :value="row.period" :year="sheet.book_year.year" />
                <NButton
                  v-if="!readOnly && row.period.can_edit" size="tiny" :disabled="disabled"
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
  </section>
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
.book-table-wrapper { overflow-x: auto; margin-top: 0.75rem; }
.book-table {
  width: 100%;
  min-width: 38rem;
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
.book-equity > div { flex: 0 0 11rem; }
</style>
