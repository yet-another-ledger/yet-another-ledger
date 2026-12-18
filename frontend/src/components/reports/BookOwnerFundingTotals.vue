<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { components } from '../../api/schema'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

defineProps<{ funding: components['schemas']['BookOwnerFundingTotals'] }>()
const { t } = useI18n()
const groups = ['purchases', 'mileage'] as const
</script>

<template>
  <div class="funding-totals" :aria-label="t('privateFunding.summaryTitle')">
    <dl>
      <dt>{{ t('privateFunding.kind.BANK') }}</dt>
      <dd><IncomeTaxAmount :amount="funding.bank_contributions" /> EUR</dd>
      <dt>{{ t('privateFunding.kind.MANUAL') }}</dt>
      <dd><IncomeTaxAmount :amount="funding.manual_contributions" /> EUR</dd>
    </dl>
    <dl v-for="group in groups" :key="group">
      <dt>{{ t(`privateFunding.${group}`) }}</dt>
      <dd><IncomeTaxAmount :amount="funding[group].unresolved_sources ? null : funding[group].net" /> {{ funding.base_currency }}</dd>
      <dt>{{ t('privateFunding.gross') }}</dt>
      <dd><IncomeTaxAmount :amount="funding[group].gross" /></dd>
      <dt>{{ t('privateFunding.covered') }}</dt>
      <dd><IncomeTaxAmount :amount="funding[group].covered" /></dd>
    </dl>
  </div>
</template>

<style scoped>
.funding-totals { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 16rem), 1fr)); gap: .75rem 1rem; }
dl { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-content: start; gap: .35rem .7rem; margin: 0; }
dt { overflow-wrap: anywhere; }
dd { margin: 0; text-align: end; }
</style>
