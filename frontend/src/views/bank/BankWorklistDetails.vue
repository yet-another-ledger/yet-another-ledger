<script setup lang="ts">
import { computed } from 'vue'
import { NTag, useThemeVars } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankReviewRow } from '../../api/bank'
import { formatDate } from '../../utils/date'
import BankReviewEvidenceFields from './BankReviewEvidenceFields.vue'

const props = defineProps<{ row: BankReviewRow }>()
const { t } = useI18n()
const theme = useThemeVars()
const dates = ['value_date', 'transaction_date'] as const
const matchReasons = computed(() => {
  const match = props.row.match
  return [...new Set([...(match?.reasons ?? []), ...(match?.suggested?.reasons ?? [])])]
})
</script>

<template>
  <div class="bank-worklist-details bank-decision-stack">
    <dl class="bank-decision-facts">
      <div v-for="field in dates" :key="field">
        <dt>{{ t(`bankImport.field.${field}`) }}</dt>
        <dd>
          <time v-if="row[field]" :datetime="row[field]">{{ formatDate(row[field]) }}</time>
          <template v-else>{{ t('bankImport.unknown') }}</template>
        </dd>
      </div>
      <div>
        <dt>{{ t('bankLedger.evidenceCount') }}</dt>
        <dd>{{ row.evidence_count ?? 0 }}</dd>
      </div>
      <div v-if="row.match?.suggested?.difference != null">
        <dt>{{ t('bankBusinessLinks.difference') }}</dt>
        <dd>EUR {{ row.match.suggested.difference }}</dd>
      </div>
      <div v-if="row.close_severity">
        <dt>{{ t('bankWorklist.closeSeverity') }}</dt>
        <dd>
          <n-tag size="small" :type="row.close_severity === 'blocker' ? 'warning' : 'info'">
            {{ t(`bankWorklist.severity.${row.close_severity}`) }}
          </n-tag>
        </dd>
      </div>
    </dl>

    <dl v-if="matchReasons.length || row.reasons.length" class="bank-decision-facts bank-worklist-reasons">
      <div v-if="matchReasons.length">
        <dt>{{ t('bankBusinessLinks.matchAssessment') }}</dt>
        <dd>
          <ul>
            <li v-for="reason in matchReasons" :key="reason">{{ t(`bankBusinessLinks.reasons.${reason}`) }}</li>
          </ul>
        </dd>
      </div>
      <div v-if="row.reasons.length">
        <dt>{{ t('bankWorklist.reason') }}</dt>
        <dd>
          <ul>
            <li v-for="reason in row.reasons" :key="reason">{{ t(`bankWorklist.reasons.${reason}`) }}</li>
          </ul>
        </dd>
      </div>
    </dl>

    <div v-if="row.evidence_matches?.length" class="bank-worklist-evidence">
      <BankReviewEvidenceFields
        v-for="match in row.evidence_matches" :key="`${match.import_id}/${match.candidate_id}`"
        :fields="match.fields" :matches="match.fields"
      />
    </div>
  </div>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>
<style scoped>
.bank-worklist-details {
  padding-block: 0.25rem;
  grid-template-columns: minmax(0, 1fr);
}
.bank-worklist-reasons,
.bank-worklist-evidence {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 20rem), 1fr));
  gap: 0.75rem;
  padding-top: 0.75rem;
  border-top: 1px solid v-bind('theme.dividerColor');
}
.bank-worklist-reasons ul {
  margin: 0;
  padding-inline-start: 1.25rem;
}
.bank-worklist-evidence :deep(.bank-evidence-location) {
  color: v-bind('theme.textColor3');
}
</style>
