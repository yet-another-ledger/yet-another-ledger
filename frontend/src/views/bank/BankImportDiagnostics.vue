<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankEvidenceLocation, BankReviewDiagnostic } from '../../api/bank'

defineProps<{
  diagnostics: BankReviewDiagnostic[]
  evidenceLocation: (location: BankEvidenceLocation | null) => string
}>()
const { t, te } = useI18n()

function message(diagnostic: BankReviewDiagnostic): string {
  const key = `bankImport.diagnostic.${diagnostic.code}`
  if (['BANK_CAMT_MISSING_FIELD', 'BANK_CSV_COVERAGE_REQUIRED', 'BANK_CSV_BOUNDARY_REQUIRED'].includes(diagnostic.code)) {
    return diagnostic.missing_field
      ? t(key, { field: t(`bankImport.field.${diagnostic.missing_field.field}`) })
      : diagnostic.message
  }
  return te(key) ? t(key) : diagnostic.message
}
</script>

<template>
  <section v-if="diagnostics.length" :aria-label="t('bankImport.diagnostics')">
    <strong>{{ t('bankImport.diagnostics') }}</strong>
    <ul>
      <li v-for="(diagnostic, index) in diagnostics" :key="index" :data-diagnostic-code="diagnostic.code">
        <strong>{{ t(`bankImport.severity.${diagnostic.severity}`) }}</strong>
        {{ message(diagnostic) }}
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
