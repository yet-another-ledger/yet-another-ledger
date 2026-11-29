<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { BankCamtStatement, BankEvidenceLocation } from '../../api/bank'

const props = defineProps<{
  statement: BankCamtStatement
  evidenceLocation: (location: BankEvidenceLocation | null) => string
}>()
const { t } = useI18n()
const paginated = computed(() => props.statement.pages?.some(page => page.pagination_location))
const evidencePages = computed(() => props.statement.pages?.filter(page =>
  paginated.value || page.coverage_observations.length,
) ?? [])

function balanceLabel(balance: NonNullable<BankCamtStatement['balance_observations']>[number]): string {
  const path = balance.source_location.xml_path
  if (props.statement.opening_boundary?.source_location.xml_path === path) {
    return t('bankImport.field.opening_balance')
  }
  if (props.statement.closing_boundary?.source_location.xml_path === path) {
    return t('bankImport.field.closing_balance')
  }
  if (balance.code === 'PRCD' && !balance.subtype && !balance.proprietary_subtype) {
    return t('bankImport.camt.previousClosingBookedBalance')
  }
  return [balance.code ?? balance.proprietary_code, balance.subtype ?? balance.proprietary_subtype]
    .filter(Boolean).join(' · ') || t('bankImport.unknown')
}
</script>

<template>
  <details class="import-candidate import-boundaries">
    <summary>{{ t('bankImport.camt.balanceEvidence') }}</summary>
    <template v-if="statement.balance_observations?.length">
      <section
        v-for="(balance, index) in statement.balance_observations"
        :key="index"
        data-camt-balance
      >
        <h3>{{ balanceLabel(balance) }}</h3>
        <dl class="import-facts">
          <div>
            <dt>{{ t('bankImport.field.amount') }}</dt>
            <dd>{{ balance.amount ?? balance.raw_amount ?? t('bankImport.camt.notReported') }} {{ balance.currency }}</dd>
          </div>
          <div v-if="balance.direction">
            <dt>{{ t('bankImport.camt.directionLabel') }}</dt>
            <dd>{{ t(`bankImport.camt.direction.${balance.direction}`) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.originalLocation') }}</dt>
            <dd>{{ evidenceLocation(balance.source_location) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.camt.reportedDate') }}</dt>
            <dd v-if="!balance.date_observations.length">{{ t('bankImport.camt.notReported') }}</dd>
            <dd v-for="(date, dateIndex) in balance.date_observations" :key="dateIndex">
              {{ date.raw_value }} · {{ evidenceLocation(date.source_location ?? null) }}
            </dd>
          </div>
        </dl>
      </section>
    </template>
    <template v-else>
      <section
        v-for="(boundary, field) in { opening_balance: statement.opening_boundary, closing_balance: statement.closing_boundary }"
        :key="field"
      >
        <h3>{{ t(`bankImport.field.${field}`) }}</h3>
        <dl v-if="boundary" class="import-facts">
          <div>
            <dt>{{ t('bankImport.field.amount') }}</dt>
            <dd>{{ boundary.amount ?? t('bankImport.camt.notReported') }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.currency') }}</dt>
            <dd>{{ boundary.currency ?? t('bankImport.camt.notReported') }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.camt.reportedDate') }}</dt>
            <dd>{{ boundary.raw_date ?? t('bankImport.camt.notReported') }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.observedDate') }}</dt>
            <dd>{{ boundary.observed_date ?? t('bankImport.unknown') }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.originalLocation') }}</dt>
            <dd>{{ evidenceLocation(boundary.source_location) }}</dd>
          </div>
          <div v-if="boundary.date_location">
            <dt>{{ t('bankImport.camt.dateLocation') }}</dt>
            <dd>{{ evidenceLocation(boundary.date_location) }}</dd>
          </div>
        </dl>
        <p v-else>{{ t('bankImport.camt.notReported') }}</p>
      </section>
    </template>
  </details>

  <details v-if="evidencePages.length" class="import-candidate import-boundaries">
    <summary>{{ t(paginated ? 'bankImport.camt.pageEvidence' : 'bankImport.camt.coverageEvidence') }}</summary>
    <section v-for="(page, index) in evidencePages" :key="index" data-camt-page>
      <h3 v-if="paginated">
        {{ page.page_number ? t('bankImport.location.page', { page: page.page_number }) : t('bankImport.unknown') }}
        <template v-if="page.last_page">· {{ t('bankImport.camt.lastPage') }}</template>
      </h3>
      <dl class="import-facts">
        <div v-if="paginated">
          <dt>{{ t('bankImport.camt.statementReference') }}</dt>
          <dd>{{ page.statement_reference ?? t('bankImport.camt.notReported') }}</dd>
        </div>
        <div v-if="paginated && page.electronic_sequence_number">
          <dt>{{ t('bankImport.camt.electronicSequence') }}</dt>
          <dd>{{ page.electronic_sequence_number }}</dd>
        </div>
        <div v-if="paginated">
          <dt>{{ t('bankImport.originalLocation') }}</dt>
          <dd>{{ evidenceLocation(page.source_location) }}</dd>
          <dd v-if="page.pagination_location">{{ evidenceLocation(page.pagination_location) }}</dd>
        </div>
        <div v-for="(date, dateIndex) in page.coverage_observations" :key="dateIndex">
          <dt>{{ t(date.source_label.endsWith('FrDtTm') ? 'bankImport.field.coverage_start' : 'bankImport.field.coverage_end') }}</dt>
          <dd>{{ date.raw_value }} · {{ evidenceLocation(date.source_location ?? null) }}</dd>
        </div>
      </dl>
    </section>
  </details>

  <details v-if="statement.entry_counts?.length" class="import-candidate import-boundaries">
    <summary>{{ t('bankImport.camt.entryCountEvidence') }}</summary>
    <dl v-for="(count, index) in statement.entry_counts" :key="index" class="import-facts" data-camt-entry-count>
      <div>
        <dt>{{ count.transaction_code_scope
          ? t('bankImport.camt.countByCode', { kind: t(`bankImport.camt.entryCountKind.${count.kind}`) })
          : t(`bankImport.camt.entryCountKind.${count.kind}`) }}</dt>
        <dd v-if="count.observed_count === null">{{ t('bankImport.camt.countUnverified', { reported: count.raw_value }) }}</dd>
        <dd v-else>{{ t('bankImport.camt.countComparison', { reported: count.raw_value, observed: count.observed_count }) }}</dd>
        <dd>{{ evidenceLocation(count.source_location) }}</dd>
      </div>
      <template v-if="count.transaction_code_scope">
        <div v-for="field in count.transaction_code_scope.code_fields" :key="field.kind">
          <dt>{{ t(`bankImport.camt.bankCodeField.${field.kind}`) }}</dt>
          <dd>{{ field.value }} · {{ evidenceLocation(field.location) }}</dd>
        </div>
        <div v-if="count.transaction_code_scope.forecast_indicator">
          <dt>{{ t('bankImport.camt.forecastIndicator') }}</dt>
          <dd>{{ count.transaction_code_scope.forecast_indicator.value }} · {{ evidenceLocation(count.transaction_code_scope.forecast_indicator.location) }}</dd>
        </div>
        <div v-if="count.transaction_code_scope.summary_date_location">
          <dt>{{ t('bankImport.camt.summaryDate') }}</dt>
          <dd v-if="!count.transaction_code_scope.date_observations.length">{{ evidenceLocation(count.transaction_code_scope.summary_date_location) }}</dd>
          <dd v-for="(date, dateIndex) in count.transaction_code_scope.date_observations" :key="dateIndex">
            {{ date.raw_value }} · {{ evidenceLocation(date.source_location ?? null) }}
          </dd>
        </div>
      </template>
    </dl>
  </details>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.import-boundaries {
  margin-block: 0.75rem;
}
h3 {
  font-size: 0.875rem;
  margin-block: 0.75rem 0;
}
.import-facts {
  margin-top: 0.5rem;
}
</style>
