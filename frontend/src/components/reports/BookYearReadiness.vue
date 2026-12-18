<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NCollapse, NCollapseItem, NTag } from 'naive-ui'
import type { BookCloseIssue, BookYearPreview } from '../../api/bookYears'
import { bookCloseGroupAnchor } from '../../router/bookCloseNavigation'
import { formatDate } from '../../utils/date'
import RouteButton from '../RouteButton.vue'
import { annualWorksheetLink, bookCloseGroupLink, groupedBookCloseIssueLink } from './bookYearNavigation'
import BookYearCoverage from './BookYearCoverage.vue'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{ preview: BookYearPreview; restoreHash?: string }>()
const { t } = useI18n()
const route = useRoute()
const groups = computed(() => (props.preview.issue_groups ?? []).map(group => ({
  ...group,
  link: bookCloseGroupLink(group, route.query),
  account: props.preview.coverage.find(account => account.source_id === group.scope.bank_source_id)?.label,
  sources: group.sources.map(source => ({
    ...source,
    issues: source.issue_indices.flatMap(index => {
      const issue = props.preview.issues[index]
      if (!issue) return []
      return [{
        issue, link: groupedBookCloseIssueLink(issue, props.preview.book_year.year, group.key, route.query),
        position: issue.source.position ?? issue.resolution.position,
      }]
    }),
  })),
})))
const sections = computed(() => (['blocker', 'notice'] as const).map(severity => ({
  severity,
  groups: groups.value.filter(group => group.kind !== 'eligibility'
    && (group.kind === 'optional_links') === (severity === 'notice')),
})))
const eligibility = computed(() => groups.value.find(group => group.kind === 'eligibility'))
const expanded = ref<string[]>([])

watch([() => props.restoreHash, groups], async ([hash, current], _, onCleanup) => {
  if (!hash?.startsWith('#close-') || !hash.endsWith('-heading')) return
  const group = current.find(group => `#${bookCloseGroupAnchor(group.key)}` === hash)
  if (group && group.kind !== 'eligibility' && !expanded.value.includes(group.key)) {
    expanded.value = [...expanded.value, group.key]
  }
  let active = true
  onCleanup(() => { active = false })
  await nextTick()
  if (!active) return
  const fallback = hash.includes('optional_links') ? 'close-notice-heading' : 'close-blocker-heading'
  const heading = document.getElementById(hash.slice(1)) ?? document.getElementById(fallback)
  heading?.focus()
  heading?.scrollIntoView({ block: 'center' })
}, { immediate: true, flush: 'post' })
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
    <div v-if="eligibility" :id="bookCloseGroupAnchor(eligibility.key)" tabindex="-1">
      <template v-for="source in eligibility.sources" :key="source.issue_indices[0]">
        <p v-for="{ issue, link } in source.issues" :key="issue.code" :data-close-issue="issue.code" :data-severity="issue.severity">
          {{ t(`bookYear.issue.${issue.code}`) }}
          <RouteButton v-if="link" size="small" wrap :to="link">{{ t(`bookYear.resolution.${issue.resolution.kind}`) }}</RouteButton>
        </p>
      </template>
    </div>
  </NCard>

  <div class="readiness-layout">
    <div class="readiness-grid">
      <div class="close-groups">
        <NCard
          v-for="{ severity, groups: sectionGroups } in sections" :key="severity" size="small" tag="section"
          :aria-labelledby="`close-${severity}-heading`"
        >
          <h2 :id="`close-${severity}-heading`" tabindex="-1">{{ t(`bookYear.issueGroup.${severity}`) }}</h2>
          <p v-if="!sectionGroups.length" role="status">{{ t(`bookYear.noIssues.${severity}`) }}</p>
          <NCollapse v-else v-model:expanded-names="expanded">
            <NCollapseItem v-for="group in sectionGroups" :key="group.key" :name="group.key">
              <template #header="{ collapsed }">
                <h3 :id="bookCloseGroupAnchor(group.key)" tabindex="-1" class="issue-heading">
                  <NButton text class="group-toggle" :aria-expanded="!collapsed">
                    {{ t(`bookYear.groups.${group.kind}`) }}<template v-if="group.account"> · {{ group.account }}</template>
                  </NButton>
                  <span role="status">
                    <NTag size="small">{{ t('bookYear.groups.count', { count: group.count }, group.count) }}</NTag>
                  </span>
                </h3>
              </template>
              <div :data-close-group="group.key">
                <div class="group-scope">
                  <span>{{ t('bookYear.groups.scope', { start: formatDate(group.scope.starts_on), end: formatDate(group.scope.ends_on) }) }}</span>
                  <NTag v-if="group.blocker_count" size="small" type="warning">{{ t('bookYear.groups.blockers', { count: group.blocker_count }) }}</NTag>
                  <NTag v-if="group.notice_count" size="small" type="info">{{ t('bookYear.groups.notices', { count: group.notice_count }) }}</NTag>
                  <RouteButton v-if="group.link" size="small" wrap :to="group.link">{{ t('bookYear.groups.open') }}</RouteButton>
                </div>
                <ul class="close-issues">
                  <li v-for="source in group.sources" :key="source.issue_indices[0]">
                    <div v-if="source.deferred" class="issue-source">
                      <NTag size="small" type="warning">{{ t('bankWorklist.views.deferred') }}</NTag>
                    </div>
                    <div
                      v-for="({ issue, link, position }, index) in source.issues" :key="source.issue_indices[index]"
                      class="issue-row"
                      :data-close-issue="issue.code" :data-severity="issue.severity" :data-close-position="position"
                    >
                      <div class="issue-body">
                        <div class="issue-source">
                          <span>{{ sourceLabel(issue.source) }}</span>
                          <NTag v-if="position" size="small">{{ t(`incomeTax.balance.position.${position}`) }}</NTag>
                          <NTag size="small" :type="issue.severity === 'blocker' ? 'warning' : 'info'">
                            {{ t(`bookYear.groups.${issue.severity}`) }}
                          </NTag>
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
                    </div>
                  </li>
                </ul>
              </div>
            </NCollapseItem>
          </NCollapse>
        </NCard>
      </div>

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
.close-groups { display: grid; min-width: 0; gap: 16px; }
.issue-heading, .issue-source, .group-scope { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.issue-heading { margin: 0; align-items: center; min-width: 0; }
.group-toggle { max-width: 100%; height: auto; text-align: start; }
.group-toggle :deep(.n-button__content) { white-space: normal; overflow-wrap: anywhere; }
.group-scope { margin-block-end: 8px; }
.close-issues { list-style: none; margin: 0; padding: 0; }
.close-issues li { padding-block: 9px; }
.close-issues li + li { border-block-start: 1px solid var(--n-border-color); }
.issue-row { display: grid; justify-items: start; align-items: center; gap: 6px 12px; }
.issue-row + .issue-row { margin-block-start: 8px; }
.issue-body { min-width: 0; }
.issue-source { font-weight: 600; }
.issue-message { display: block; font-size: 0.875rem; font-weight: normal; opacity: 0.9; }
.issue-details { gap: 4px 12px; margin-block: 4px 0; }
summary { cursor: pointer; }

@container (min-width: 34rem) {
  .issue-row { grid-template-columns: minmax(0, 1fr) minmax(0, max-content); }
  .issue-row .route-button { max-width: 13rem; }
}

@container (min-width: 54rem) {
  .readiness-grid {
    grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr);
    grid-template-areas: 'groups checks' 'groups coverage';
    grid-template-rows: auto 1fr;
  }
  .close-groups { grid-area: groups; }
  .close-reconciliation { grid-area: checks; }
  .close-coverage { grid-area: coverage; }
}
</style>
