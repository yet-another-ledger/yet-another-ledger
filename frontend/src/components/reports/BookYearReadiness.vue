<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NCard, NTag } from 'naive-ui'
import type { BookCloseIssue, BookYearPreview } from '../../api/bookYears'
import RouteButton from '../RouteButton.vue'
import { annualWorksheetLink, bookCloseIssueLink } from './bookYearNavigation'
import BookYearCoverage from './BookYearCoverage.vue'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{ preview: BookYearPreview }>()
const { t } = useI18n()
const groups = computed(() => (['blocker', 'notice'] as const).map(severity => ({
  severity,
  issues: props.preview.issues.filter(issue => issue.severity === severity).map(issue => ({
    issue, link: bookCloseIssueLink(issue, props.preview.book_year.year), position: issue.source.position ?? issue.resolution.position,
  })),
})))
const balanceSheet = computed(() => props.preview.worksheet.balance_sheet)
const filingLabels = computed(() => new Map(props.preview.worksheet.rows.map(row => [row.id, row.label])))
const readiness = computed(() => {
  if (props.preview.state === 'closed') return 'closed'
  return props.preview.ready ? 'ready' : 'blocked'
})

function sourceLabel(source: BookCloseIssue['source']) {
  if (source.kind === 'book_row' && source.row_id && !source.reference) {
    return t(`incomeTax.balance.rows.${source.row_id}`)
  }
  const filingLabel = source.row_id ? filingLabels.value.get(source.row_id) : undefined
  const fallback = source.kind === 'book_year' || source.kind === 'filing' ? props.preview.book_year.year : source.id
  return `${t(`bookYear.source.${source.kind}`)} · ${source.reference || filingLabel || fallback}`
}
</script>

<template>
  <NCard size="small">
    <NAlert :type="readiness === 'ready' ? 'success' : readiness === 'closed' ? 'info' : 'warning'" role="status" :data-close-status="readiness">
      {{ t(`bookYear.readiness.${readiness}`) }}
    </NAlert>
    <dl class="close-summary overview-details">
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
          <RouteButton size="small" wrap :to="{ name: 'report-book-year-version', params: { year: preview.book_year.year, version: preview.active_version } }">
            {{ t('bookYear.version', { version: preview.active_version }) }}
          </RouteButton>
        </dd>
      </div>
    </dl>
  </NCard>

  <div class="readiness-layout">
    <div class="readiness-grid">
      <NCard
        v-for="{ severity, issues } in groups" :key="severity" size="small" tag="section"
        :class="`close-${severity}-card`" :aria-labelledby="`close-${severity}-heading`"
      >
        <div class="issue-heading">
          <h2 :id="`close-${severity}-heading`" tabindex="-1">{{ t(`bookYear.issueGroup.${severity}`) }}</h2>
          <NTag v-if="issues.length" size="small" :type="severity === 'blocker' ? 'warning' : 'info'">{{ issues.length }}</NTag>
        </div>
        <p v-if="!issues.length">{{ t(`bookYear.noIssues.${severity}`) }}</p>
        <ul v-else class="close-issues">
          <li
            v-for="({ issue, link, position }, index) in issues" :key="index"
            :data-close-issue="issue.code" :data-severity="severity" :data-close-position="position"
          >
            <div class="issue-body">
              <div class="issue-source">
                <span>{{ sourceLabel(issue.source) }}</span>
                <NTag v-if="position" size="small">{{ t(`incomeTax.balance.position.${position}`) }}</NTag>
              </div>
              <strong class="issue-message">{{ t(`bookYear.issue.${issue.code}`) }}</strong>
              <dl v-if="issue.year !== preview.book_year.year || issue.amount != null || issue.period_start || issue.period_end" class="close-summary issue-details">
                <div v-if="issue.year !== preview.book_year.year">
                  <dt>{{ t('incomeTax.year') }}</dt>
                  <dd>{{ issue.year }}</dd>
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
            </div>
            <RouteButton v-if="link" size="small" wrap :to="link">{{ t(`bookYear.resolution.${issue.resolution.kind}`) }}</RouteButton>
          </li>
        </ul>
      </NCard>

      <NCard tag="section" size="small" class="close-reconciliation" aria-labelledby="close-balance-heading">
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
        <RouteButton size="small" wrap :to="annualWorksheetLink(preview.book_year.year, 'book-balance-heading')">{{ t('bookYear.viewBalanceSheet') }}</RouteButton>
      </NCard>
      <BookYearCoverage class="close-coverage" :coverage="preview.coverage" />
    </div>
  </div>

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
.close-summary { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 8px 20px; margin-block: 0.65rem; }
.close-summary dt { font-size: 0.875rem; opacity: 0.85; }
.close-summary dd { margin: 0; overflow-wrap: anywhere; }
.overview-details { margin-block: 12px 0; }
.readiness-layout { container-type: inline-size; }
.readiness-grid { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; gap: 16px; }
.issue-heading, .issue-source { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.issue-heading { align-items: center; margin-block-end: 8px; }
.issue-heading h2 { margin: 0; }
.close-issues { list-style: none; margin: 0; padding: 0; }
.close-issues li { display: grid; justify-items: start; align-items: center; gap: 6px 12px; padding-block: 9px; }
.close-issues li + li { border-block-start: 1px solid var(--n-border-color); }
.issue-body { min-width: 0; }
.issue-source { font-weight: 600; }
.issue-message { display: block; font-size: 0.875rem; font-weight: normal; opacity: 0.9; }
.issue-details { gap: 4px 12px; margin-block: 4px 0; }
summary { cursor: pointer; }

@container (min-width: 34rem) {
  .close-blocker-card .close-issues li { grid-template-columns: minmax(0, 1fr) minmax(0, max-content); }
  .close-blocker-card .route-button { max-width: 13rem; }
}

@container (min-width: 54rem) {
  .readiness-grid {
    grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr);
    grid-template-areas: 'blockers notices' 'blockers checks' 'blockers coverage';
    grid-template-rows: auto auto 1fr;
  }
  .close-blocker-card { grid-area: blockers; }
  .close-notice-card { grid-area: notices; }
  .close-reconciliation { grid-area: checks; }
  .close-coverage { grid-area: coverage; }
}
</style>
