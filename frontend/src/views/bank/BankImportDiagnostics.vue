<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankEvidenceLocation, BankReviewDiagnostic } from '../../api/bank'

defineProps<{
  diagnostics: BankReviewDiagnostic[]
  evidenceLocation: (location: BankEvidenceLocation | null) => string
}>()
const { t } = useI18n()
</script>

<template>
  <section v-if="diagnostics.length" :aria-label="t('bankImport.diagnostics')">
    <strong>{{ t('bankImport.diagnostics') }}</strong>
    <ul>
      <li v-for="(diagnostic, index) in diagnostics" :key="index">
        <strong>{{ t(`bankImport.severity.${diagnostic.severity}`) }}</strong>
        {{ diagnostic.message }}
        <code>{{ diagnostic.code }}</code>
        <span v-if="diagnostic.location"> · {{ evidenceLocation(diagnostic.location) }}</span>
      </li>
    </ul>
  </section>
</template>

<style scoped>
section {
  overflow-wrap: anywhere;
}
ul {
  margin-block: 0.25rem 0.75rem;
}
</style>
