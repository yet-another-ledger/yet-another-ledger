<script setup lang="ts">
import { useId } from 'vue'
import { useI18n } from 'vue-i18n'
import { NButton, NCard, NCollapse, NCollapseItem } from 'naive-ui'
import type { VatBalanceSavedBasis } from '../../api/vatBalance'
import RouteButton from '../RouteButton.vue'
import { formatDate } from '../../utils/date'
import { bankEntryLink } from './bookYearNavigation'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import { useVatReconciliationText } from './useVatReconciliationText'

defineProps<{ basis: VatBalanceSavedBasis }>()
const { t } = useI18n()
const { vatReasonText } = useVatReconciliationText()
const detailsId = useId()
</script>

<template>
  <NCard size="small" :title="t('vatBalance.revision', { version: basis.revision.version })" class="vat-history">
    <p>{{ vatReasonText(basis.revision.reason, basis.revision.default_reason) }} · <BookYearTime :value="basis.revision.saved_at" /></p>
    <dl v-for="cell in basis.cells" :key="cell.row" class="vat-history-cell">
      <dt>{{ t('incomeTax.balance.rows.' + cell.row) }}</dt>
      <dd><IncomeTaxAmount :amount="cell.proposed" /></dd>
      <dt>{{ t('vatBalance.detailReference') }}</dt>
      <dd>{{ cell.detail_reference }}</dd>
      <template v-if="basis.revision.cell_revisions[cell.row]">
        <dt>{{ t('incomeTax.balance.supplementVersion') }}</dt>
        <dd>{{ basis.revision.cell_revisions[cell.row]?.version }}</dd>
      </template>
      <template v-for="period in cell.periods" :key="`${period.tax_year}-${period.quarter}`">
        <dt>{{ t('vatBalance.originalPeriod') }}</dt>
        <dd>{{ t('vatBalance.period', { year: period.tax_year, quarter: period.quarter }) }}</dd>
      </template>
    </dl>
    <NCollapse>
      <NCollapseItem>
        <template #header="{ collapsed }">
          <NButton text attr-type="button" :aria-expanded="!collapsed" :aria-controls="detailsId">{{ t('vatBalance.itemDetails') }}</NButton>
        </template>
        <div :id="detailsId">
          <div v-for="quarter in basis.quarters" :key="quarter.quarter">
            <strong>{{ t('vatBalance.quarter', { quarter: quarter.quarter }) }}</strong>
            <p>{{ t('vatBalance.calculated') }} · <IncomeTaxAmount :amount="quarter.calculated" /></p>
            <dl class="vat-history-cell">
              <dt>{{ t('vatBalance.decision') }}</dt>
              <dd>{{ t('vatBalance.quarterKind.' + (quarter.decision?.kind ?? 'unknown')) }}</dd>
              <template v-if="quarter.decision && quarter.decision.kind !== 'not_applicable'">
                <dt>{{ t('vatBalance.signedBookAmount') }}</dt>
                <dd><IncomeTaxAmount :amount="quarter.decision.amount" /></dd>
                <template v-if="quarter.decision.filed_amount != null">
                  <dt>{{ t('vatBalance.filedAmount') }}</dt>
                  <dd><IncomeTaxAmount :amount="quarter.decision.filed_amount" /></dd>
                </template>
                <template v-if="quarter.decision.filed_on">
                  <dt>{{ t('vatBalance.filedDate') }}</dt>
                  <dd>{{ formatDate(quarter.decision.filed_on) }}</dd>
                </template>
                <template v-if="quarter.decision.payment_reference">
                  <dt>{{ t('vatBalance.paymentReference') }}</dt>
                  <dd>{{ quarter.decision.payment_reference }}</dd>
                </template>
              </template>
            </dl>
            <p v-if="quarter.decision">{{ quarter.decision.evidence.reference }} · {{ quarter.decision.evidence.explanation }}</p>
            <p v-if="quarter.decision?.difference_evidence">{{ quarter.decision.difference_evidence.reference }} · {{ quarter.decision.difference_evidence.explanation }}</p>
            <p v-if="quarter.filing_difference !== null">{{ t('vatBalance.filingDifference') }} · <IncomeTaxAmount :amount="quarter.filing_difference" /></p>
          </div>
          <p v-if="basis.manual_balance">{{ basis.manual_balance.evidence.reference }} · {{ basis.manual_balance.evidence.explanation }}</p>
          <template v-if="basis.manual_balance?.current_evidence">
            <h4>{{ t('vatBalance.current') }}</h4>
            <p>{{ basis.manual_balance.current_evidence.reference }} · {{ basis.manual_balance.current_evidence.explanation }}</p>
            <dl class="vat-history-cell">
              <dt>{{ t('incomeTax.balance.rows.vat_payable') }}</dt>
              <dd><IncomeTaxAmount :amount="basis.manual_balance.current_payable ?? null" /></dd>
              <dt>{{ t('incomeTax.balance.rows.vat_receivable') }}</dt>
              <dd><IncomeTaxAmount :amount="basis.manual_balance.current_receivable ?? null" /></dd>
            </dl>
          </template>
          <section v-for="item in basis.cutoff.items" :key="`${item.period.tax_year}-${item.period.quarter}`">
            <h4>{{ t('vatBalance.period', { year: item.period.tax_year, quarter: item.period.quarter }) }}</h4>
            <p v-if="item.previous_cutoff">
              {{ t('vatBalance.carriedAt', { date: formatDate(item.previous_cutoff) }) }}
              · {{ item.source_close_id }}
            </p>
            <dl class="vat-history-cell">
              <dt>{{ t('vatBalance.startingAmount') }}</dt>
              <dd><IncomeTaxAmount :amount="item.amount" /></dd>
              <dt>{{ t('vatBalance.signedResidual') }}</dt>
              <dd><IncomeTaxAmount :amount="item.residual" /></dd>
            </dl>
            <p v-for="reference in item.applied_adjustment_references" :key="reference">{{ reference }}</p>
          </section>
          <div v-for="item in basis.opening_items" :key="`${item.period.tax_year}-${item.period.quarter}`">
            <p>{{ t('vatBalance.period', { year: item.period.tax_year, quarter: item.period.quarter }) }}
              · <IncomeTaxAmount :amount="item.amount" />
              · {{ item.evidence.reference }} · {{ item.evidence.explanation }}</p>
            <p v-for="id in item.consumed_bank_ids" :key="id">
              <RouteButton :to="bankEntryLink(id)" size="tiny" wrap>
                {{ t('vatBalance.consumedBank') }} · {{ id }}
              </RouteButton>
            </p>
            <p v-for="reference in item.consumed_adjustment_references" :key="reference">
              {{ t('vatBalance.consumedAdjustments') }} · {{ reference }}
            </p>
          </div>
          <p v-for="item in [...basis.adjustments, ...(basis.inherited_adjustments ?? []), ...(basis.filing_adjustments ?? [])]" :key="item.evidence.reference">
            {{ formatDate(item.effective_on) }} · <IncomeTaxAmount :amount="item.amount" />
            · {{ item.evidence.reference }} · {{ item.evidence.explanation }}
          </p>
          <h4 v-if="basis.settlements.length">{{ t('vatBalance.settlements', { count: basis.settlements.length }) }}</h4>
          <div v-for="item in basis.settlements" :key="item.entry_id">
            <p>
              {{ t('vatBalance.classification.' + item.classification) }}
              <template v-if="item.period"> · {{ t('vatBalance.period', { year: item.period.tax_year, quarter: item.period.quarter }) }}</template>
              · {{ item.booking_on ? formatDate(item.booking_on) : t('vatBalance.unknownDate') }}
              · {{ t('vatBalance.settlementAmount') }} <IncomeTaxAmount :amount="item.amount" />
            </p>
            <RouteButton :to="bankEntryLink(item.entry_id, item.source_id)" size="tiny" wrap>
              {{ t('vatBalance.bankEntry') }} · {{ item.reference || item.entry_id }}
            </RouteButton>
          </div>
        </div>
      </NCollapseItem>
    </NCollapse>
  </NCard>
</template>

<style scoped>
.vat-history { overflow-wrap: anywhere; min-width: 0; }
.vat-history-cell { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 4px 12px; }
.vat-history-cell dd { margin: 0; text-align: right; }
</style>
