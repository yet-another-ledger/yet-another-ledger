<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankCamtEntry, BankEvidenceLocation } from '../../api/bank'

defineProps<{
  observations: NonNullable<BankCamtEntry['amount_observations']>
  evidenceLocation: (location: BankEvidenceLocation | null) => string
}>()
const { t } = useI18n()
</script>

<template>
  <div v-for="(amount, index) in observations" :key="index" data-camt-detail-amount>
    <dt>
      {{ t(`bankImport.camt.detailAmountKind.${amount.kind}`) }}
      <template v-if="amount.proprietary_type">· {{ amount.proprietary_type }}</template>
    </dt>
    <dd>{{ amount.raw_value.trim() || t('bankImport.camt.notReported') }} {{ amount.currency ?? t('bankImport.unknown') }}</dd>
    <dd>{{ evidenceLocation(amount.source_location) }}</dd>
  </div>
</template>
