<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { FilingDecision } from '../../api/incomeTax'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

defineProps<{ decision: FilingDecision | null }>()
const { t } = useI18n()
</script>

<template>
  <p v-if="!decision" class="unknown">{{ t('incomeTax.filing.status.unknown') }}</p>
  <dl v-else class="filing-decision" :data-filing-decision="decision.kind">
    <div v-if="decision.kind === 'amount'">
      <dt>{{ t('incomeTax.filing.amount') }}</dt>
      <dd><IncomeTaxAmount :amount="decision.amount" copyable /></dd>
    </div>
    <div v-else>
      <dt>{{ t('incomeTax.filing.decision') }}</dt>
      <dd>{{ t(`incomeTax.filing.decisionKind.${decision.kind}`) }}</dd>
    </div>
    <div>
      <dt>{{ t('incomeTax.filing.applicabilityBasis') }}</dt>
      <dd>{{ decision.applicability_basis }}</dd>
    </div>
    <div>
      <dt>{{ t(decision.kind === 'amount' ? 'incomeTax.filing.amountSource' : 'incomeTax.filing.source') }}</dt>
      <dd>{{ decision.source_reference }}</dd>
    </div>
    <div v-if="decision.kind === 'amount' && decision.applicability_source_reference">
      <dt>{{ t('incomeTax.filing.applicabilitySource') }}</dt>
      <dd>{{ decision.applicability_source_reference }}</dd>
    </div>
    <div v-if="decision.note">
      <dt>{{ t('incomeTax.filing.note') }}</dt>
      <dd>{{ decision.note }}</dd>
    </div>
  </dl>
</template>

<style scoped>
.filing-decision, .unknown { margin: 0; }
.filing-decision { display: grid; gap: 0.2rem; }
dt { font-size: 0.85em; }
dd { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
