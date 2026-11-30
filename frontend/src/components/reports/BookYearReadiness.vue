<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { NAlert } from 'naive-ui'
import type { BookCloseIssue, BookYearPreview } from '../../api/bookYears'
import { annualWorksheetLink, bookCloseIssueLink } from './bookYearNavigation'
import BookYearCoverage from './BookYearCoverage.vue'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{ preview: BookYearPreview }>()
const { t } = useI18n()
const groups = computed(() => (['blocker', 'notice'] as const).map(severity => ({
  severity,
  issues: props.preview.issues.filter(issue => issue.severity === severity).map(issue => ({
    issue, link: bookCloseIssueLink(issue),
  })),
})))
const balanceSheet = computed(() => props.preview.worksheet.balance_sheet)
const filingLabels = computed(() => new Map(props.preview.worksheet.rows.map(row => [row.id, row.label])))
const readiness = computed(() => {
  if (props.preview.state === 'closed') return 'closed'
  return props.preview.ready ? 'ready' : 'blocked'
})

function sourceReference(source: BookCloseIssue['source']) {
  if (source.reference) return source.reference
  if (source.row_id) {
    const filingLabel = filingLabels.value.get(source.row_id)
    if (filingLabel) return filingLabel
    if (source.kind === 'book_row') return t(`incomeTax.balance.rows.${source.row_id}`)
  }
  return source.id
}
</script>

<template>
  <NAlert :type="readiness === 'ready' ? 'success' : readiness === 'closed' ? 'info' : 'warning'" role="status" :data-close-status="readiness">
    {{ t(`bookYear.readiness.${readiness}`) }}
  </NAlert>
  <dl class="close-summary">
    <div data-close-time>
      <dt>{{ t('bookYear.earliestClose') }}</dt>
      <dd><BookYearTime :value="preview.earliest_close_at" :timezone="preview.close_timezone" /></dd>
    </div>
    <div>
      <dt>{{ t('bookYear.stateTitle') }}</dt>
      <dd>{{ t(`bookYear.state.${preview.state}`) }}</dd>
    </div>
    <div v-if="preview.active_version !== null">
      <dt>{{ t('bookYear.activeVersion') }}</dt>
      <dd>
        <RouterLink :to="{ name: 'report-book-year-version', params: { year: preview.book_year.year, version: preview.active_version } }">
          {{ t('bookYear.version', { version: preview.active_version }) }}
        </RouterLink>
      </dd>
    </div>
  </dl>

  <section v-for="{ severity, issues } in groups" :key="severity" :aria-labelledby="`close-${severity}-heading`">
    <h2 :id="`close-${severity}-heading`">{{ t(`bookYear.issueGroup.${severity}`) }}</h2>
    <p v-if="!issues.length">{{ t(`bookYear.noIssues.${severity}`) }}</p>
    <ul v-else class="close-issues">
      <li v-for="({ issue, link }, index) in issues" :key="index" :data-close-issue="issue.code" :data-severity="severity">
        <strong>{{ t(`bookYear.issue.${issue.code}`) }}</strong>
        <dl class="close-summary issue-details">
          <div>
            <dt>{{ t('incomeTax.year') }}</dt>
            <dd>{{ issue.year }}</dd>
          </div>
          <div>
            <dt>{{ t('bookYear.affectedSource') }}</dt>
            <dd>
              {{ t(`bookYear.source.${issue.source.kind}`) }} · {{ sourceReference(issue.source) }}
            </dd>
          </div>
          <div v-if="issue.amount != null">
            <dt>{{ t('bookYear.affectedAmount') }}</dt>
            <dd>{{ preview.worksheet.currency }} <IncomeTaxAmount :amount="issue.amount" copyable /></dd>
          </div>
          <div v-if="issue.period_start || issue.period_end">
            <dt>{{ t('incomeTax.balance.evidencePeriod') }}</dt>
            <dd>{{ issue.period_start ?? '—' }} – {{ issue.period_end ?? '—' }}</dd>
          </div>
        </dl>
        <RouterLink v-if="link" :to="link">{{ t(`bookYear.resolution.${issue.resolution.kind}`) }}</RouterLink>
      </li>
    </ul>
  </section>

  <section aria-labelledby="close-balance-heading">
    <h2 id="close-balance-heading">{{ t('bookYear.reconciliation') }}</h2>
    <p>{{ t(balanceSheet.opening_basis.explanation_key) }}</p>
    <dl class="close-summary">
      <div>
        <dt>{{ t('bookYear.openingDifference') }}</dt>
        <dd><IncomeTaxAmount :amount="balanceSheet.opening_totals.difference" copyable /></dd>
      </div>
      <div>
        <dt>{{ t('bookYear.closingDifference') }}</dt>
        <dd><IncomeTaxAmount :amount="balanceSheet.closing_totals.difference" copyable /></dd>
      </div>
      <div>
        <dt>{{ t('incomeTax.balance.check.difference') }}</dt>
        <dd><IncomeTaxAmount :amount="balanceSheet.equity_check.difference" copyable /></dd>
      </div>
    </dl>
    <RouterLink :to="annualWorksheetLink(preview.book_year.year, 'book-balance-heading')">{{ t('bookYear.viewBalanceSheet') }}</RouterLink>
  </section>

  <BookYearCoverage :coverage="preview.coverage" />
  <details>
    <summary>{{ t('incomeTax.balance.identity') }}</summary>
    <dl class="close-summary">
      <div>
        <dt>{{ t('incomeTax.balance.bookYearId') }}</dt>
        <dd><code>{{ preview.book_year.id }}</code></dd>
      </div>
      <div>
        <dt>{{ t('incomeTax.basisReference') }}</dt>
        <dd><code>{{ preview.basis_version }}</code></dd>
      </div>
    </dl>
  </details>
</template>

<style scoped>
h2 { margin: 0 0 0.6rem; }
section p { margin-block: 0.5rem; }
.close-summary { display: flex; flex-wrap: wrap; gap: 0.6rem 1.65rem; margin-block: 0.35rem; }
.close-summary dt { opacity: 0.85; }
.close-summary dd { margin: 0; overflow-wrap: anywhere; }
.close-issues { list-style: none; margin: 0; padding: 0; }
.close-issues li { border-block-start: 1px solid var(--n-border-color, #ddd); padding: 0.65rem 0.35rem; }
.issue-details { margin-block: 0.35rem; gap: 0.4rem 1rem; }
a { color: inherit; }
summary { cursor: pointer; }
</style>
