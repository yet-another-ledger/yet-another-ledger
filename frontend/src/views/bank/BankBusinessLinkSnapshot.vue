<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankBusinessLink } from '../../api/bank'
import BankBusinessLinkTargetFacts from './BankBusinessLinkTargetFacts.vue'

withDefaults(defineProps<{ link: BankBusinessLink; currency: string; navigable?: boolean }>(), { navigable: true })
const { t } = useI18n()
</script>

<template>
  <div class="bank-decision-stack">
    <dl class="bank-decision-facts">
      <div>
        <dt>{{ t('bankBusinessLinks.bankAmount') }}</dt>
        <dd>{{ currency }} {{ link.bank_amount }}</dd>
      </div>
      <div>
        <dt>{{ t('bankBusinessLinks.businessAmount') }}</dt>
        <dd>{{ link.business_amount === null ? t('bankBusinessLinks.unavailableAmount') : `${currency} ${link.business_amount}` }}</dd>
      </div>
      <div>
        <dt>{{ t('bankBusinessLinks.difference') }}</dt>
        <dd>{{ link.difference === null ? t('bankBusinessLinks.unavailableAmount') : `${currency} ${link.difference}` }}</dd>
      </div>
    </dl>
    <ul class="bank-decision-history">
      <li v-for="{ target, allocated_amount } in link.targets" :key="`${target.kind}/${target.id}`">
        <BankBusinessLinkTargetFacts :target="target" :navigable="navigable" />
        <p v-if="allocated_amount !== null">
          {{ t('bankBusinessLinks.allocatedAmount', { currency, amount: allocated_amount }) }}
        </p>
      </li>
    </ul>
  </div>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>
