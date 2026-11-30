<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankPdfCandidate } from '../../api/bank'

defineProps<{
  printed: BankPdfCandidate
  showValue: (value: string | null) => string
}>()
const { t } = useI18n()
const fields = ['transaction_type', 'money_in', 'money_out', 'balance_after'] as const
</script>

<template>
  <dl class="import-facts" :aria-label="t('bankImport.pdf.printedFields')">
    <div v-for="key in fields" :key="key">
      <dt>{{ t(`bankImport.pdf.printed.${key}`) }}</dt>
      <dd>{{ showValue(printed[key]) }}</dd>
    </div>
  </dl>
</template>

<style scoped src="./bankImport.css"></style>
