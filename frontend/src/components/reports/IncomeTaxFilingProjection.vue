<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { FilingProjection } from '../../api/incomeTax'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import IncomeTaxFilingDecision from './IncomeTaxFilingDecision.vue'

const props = defineProps<{ projection: FilingProjection; labelLanguage?: string }>()
const { t, te } = useI18n()
const labels = computed(() => new Map(props.projection.rows.map(row => [row.id, row.label])))
</script>

<template>
  <section class="filing-projection" aria-labelledby="fiscal-totals-heading">
    <h2 id="fiscal-totals-heading">{{ t('incomeTax.filing.figures') }}</h2>
    <dl class="figures">
      <div>
        <dt>{{ t('incomeTax.figures.profit') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.totals.book_profit" copyable data-filing-total="book_profit" /></dd>
      </div>
      <div>
        <dt>{{ t('incomeTax.filing.knownAdjustments') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.totals.known_adjustments" copyable data-filing-total="known_adjustments" /></dd>
      </div>
      <div>
        <dt>{{ t('incomeTax.filing.indicativeProfit') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.totals.indicative_fiscal_profit" copyable data-filing-total="indicative_fiscal_profit" /></dd>
      </div>
      <div>
        <dt>{{ t('incomeTax.filing.completeProfit') }}</dt>
        <dd><IncomeTaxAmount :amount="projection.totals.complete_fiscal_profit" copyable data-filing-total="complete_fiscal_profit" /></dd>
      </div>
    </dl>
    <ul v-if="projection.checks.length" class="checks" :aria-label="t('incomeTax.filing.checks')">
      <li v-for="check in projection.checks" :key="check.code" :data-filing-check="check.code">
        <strong>{{ t(`incomeTax.filing.check.${check.code}`) }}</strong>
        <span>{{ t(`incomeTax.filing.checkState.${check.status}`) }}</span>
        <IncomeTaxAmount v-if="check.difference !== null" :amount="check.difference" copyable />
        <ul v-if="check.row_ids.length">
          <li v-for="id in check.row_ids" :key="id">
            <a v-if="labels.has(id)" :href="`#filing-row-${id}`" :lang="labelLanguage">{{ labels.get(id) }}</a>
            <span v-else>{{ t(`incomeTax.balance.check.${id}`, id) }}</span>
          </li>
        </ul>
      </li>
    </ul>
  </section>

  <section aria-labelledby="fiscal-rows-heading">
    <h2 id="fiscal-rows-heading">{{ t('incomeTax.section.fiscal') }}</h2>
    <p v-if="!projection.rows.length">{{ t('incomeTax.filing.emptyRows') }}</p>
    <div v-else class="table-region" role="region" :aria-label="t('incomeTax.section.fiscal')" tabindex="0">
      <table>
        <thead>
          <tr>
            <th scope="col">{{ t('incomeTax.field') }}</th>
            <th scope="col">{{ t('incomeTax.inputStatus') }}</th>
            <th scope="col">{{ t('incomeTax.filing.amount') }}</th>
            <th scope="col">{{ t('incomeTax.filing.signedEffect') }}</th>
            <th scope="col">{{ t('incomeTax.sources') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in projection.rows"
            :id="`filing-row-${row.id}`"
            :key="row.id"
            :data-filing-row="row.id"
            :data-filing-row-status="row.status"
            tabindex="-1"
          >
            <th scope="row">
              <strong class="filing-label" :lang="labelLanguage">{{ row.label }}</strong>
              <small v-if="row.id !== row.parent_total && labels.has(row.parent_total)">
                {{ t('incomeTax.includedIn', { field: labels.get(row.parent_total) }) }}
              </small>
              <div class="explanation">{{ t(te(row.explanation_key) ? row.explanation_key : 'incomeTax.explanationUnavailable') }}</div>
              <small>{{ t(`incomeTax.labelKind.${row.label_kind}`) }} · {{ t(`incomeTax.sign.${row.sign}`) }}</small>
              <small>{{ t(`incomeTax.applicability.${row.applicability}`) }}</small>
              <a v-if="row.citation.url.startsWith('https://')" :href="row.citation.url" target="_blank" rel="noopener noreferrer">
                {{ t('incomeTax.guidance', { section: row.citation.section }) }}
              </a>
            </th>
            <td>
              {{ t(`incomeTax.filing.status.${row.status}`) }}
              <small v-if="row.decision?.kind === 'applicable'">{{ t('incomeTax.filing.eligibilityRecorded') }}</small>
            </td>
            <td>
              <IncomeTaxAmount :amount="row.amount" copyable />
              <div v-if="!row.can_edit && row.amount === null && row.status === 'unknown'">
                <small>{{ t('incomeTax.filing.knownSubtotal') }}</small>
                <IncomeTaxAmount :amount="row.known_amount" copyable />
              </div>
            </td>
            <td><IncomeTaxAmount :amount="row.signed_effect" copyable /></td>
            <td>
              <details v-if="row.decision">
                <summary>{{ t('incomeTax.sourceDetails') }}</summary>
                <IncomeTaxFilingDecision :decision="row.decision" />
              </details>
              <ul v-else-if="row.source_references.length">
                <li v-for="source in row.source_references" :key="source">{{ source }}</li>
              </ul>
              <span v-else>{{ t('incomeTax.filing.noSource') }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.figures { display: flex; flex-wrap: wrap; gap: 0.45rem 1.3rem; margin: 0; }
.figures dt { font-size: 0.9em; }
.figures dd { margin: 0; }
.checks { display: flex; flex-wrap: wrap; gap: 0.6rem 1.2rem; }
.checks > li { display: grid; align-content: start; gap: 0.15rem; }
ul { padding-inline-start: 1.1rem; }
.table-region { overflow: auto; }
table { width: 100%; border-collapse: collapse; }
td, th { text-align: start; vertical-align: top; border-block-end: 1px solid var(--n-border-color, #bbb); padding: 0.65rem 0.5rem; }
th:first-child { width: 36%; min-width: 13rem; }
td:last-child { min-width: 8rem; overflow-wrap: anywhere; }
tbody th { font-weight: normal; }
small, .explanation { display: block; margin-block: 0.2rem; }
td details + small { margin-block-start: 0.35rem; }
a { color: inherit; }
summary { cursor: pointer; }
</style>
