<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { components } from '../../api/schema'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

type Schemas = components['schemas']
defineProps<{ decision: Schemas['BookSupplement'] | Schemas['IncomeTaxSupplement-Output'] | null }>()
const { t } = useI18n()
</script>

<template>
  <span v-if="!decision">{{ t('bookYear.noDecision') }}</span>
  <template v-else>
    <span v-if="decision.kind === 'not_applicable'">{{ t('incomeTax.status.not_applicable') }}</span>
    <IncomeTaxAmount v-else :amount="decision.amount" />
    <template v-if="'mode' in decision"> · {{ t(`incomeTax.balance.editor.mode.${decision.mode}`) }}</template>
    <span> · {{ decision.source_reference }}</span>
    <span v-if="'basis' in decision"> · {{ decision.basis }}</span>
    <ul v-if="'bank_allocations' in decision && decision.bank_allocations?.length">
      <li v-for="allocation in decision.bank_allocations" :key="allocation.source_id">
        {{ allocation.source_id }} · <IncomeTaxAmount :amount="allocation.amount" />
      </li>
    </ul>
  </template>
</template>
