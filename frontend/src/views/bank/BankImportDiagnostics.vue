<script setup lang="ts">
import { computed } from 'vue'
import { NButton, NSpace, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankEvidenceLocation, BankReviewDiagnostic } from '../../api/bank'
import { diagnosticKey, diagnosticTarget, type LinkedPostingIssues } from './bankImportDiagnostics'

const props = defineProps<{
  diagnostics: BankReviewDiagnostic[]
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  postingIssues?: LinkedPostingIssues
  currency?: string | null
  canResolve?: (diagnostic: BankReviewDiagnostic) => boolean
  disabled?: boolean
  sourceDisabled?: boolean
}>()
const emit = defineEmits<{ resolve: [diagnostic: BankReviewDiagnostic, origin: HTMLElement | null] }>()
const { t, te } = useI18n()
const severityOrder = { BLOCKING: 0, WARNING: 1, INFO: 2 } as const
const severityTags = { BLOCKING: 'error', WARNING: 'warning', INFO: 'info' } as const

const groups = computed(() => {
  const keys = new Map<string, BankReviewDiagnostic[]>()
  for (const diagnostic of props.diagnostics) {
    const target = diagnosticTarget(diagnostic)
    const key = JSON.stringify([
      target?.statement_id, diagnostic.code, target?.field,
    ])
    const items = keys.get(key) ?? []
    items.push(diagnostic)
    keys.set(key, items)
  }
  return [...keys].map(([key, items]) => {
    const [first] = items
    const severity = items.reduce((mostSevere, item) =>
      severityOrder[item.severity] < severityOrder[mostSevere] ? item.severity : mostSevere,
    first!.severity)
    const resolvable = items.filter(item => props.canResolve?.(item))
    const [firstTarget] = resolvable
    const direct = firstTarget && (resolvable.length === 1 ||
      (!!diagnosticTarget(firstTarget) && resolvable.every(item =>
        diagnosticTarget(item)?.candidate_id === diagnosticTarget(firstTarget)?.candidate_id)))
      ? firstTarget : undefined
    const balanceIssues = [...new Set(items.flatMap(linkedIssues))].filter(issue =>
      issue.expected_balance != null || issue.reported_balance != null,
    )
    return { key, first: first!, items, severity, direct, balanceIssues }
  })
})

function linkedIssues(diagnostic: BankReviewDiagnostic) {
  return [...(props.postingIssues?.get(diagnosticKey(diagnostic)) ?? [])]
}

function postingCodes(diagnostic: BankReviewDiagnostic) {
  return new Set(linkedIssues(diagnostic).map(issue => issue.code))
}

function money(value: string) {
  return props.currency ? `${value} ${props.currency}` : value
}

function message(diagnostic: BankReviewDiagnostic): string {
  const key = `bankImport.diagnostic.${diagnostic.code}`
  const field = diagnosticTarget(diagnostic)?.field
  const fieldMessage = [
    'BANK_IMPORT_MISSING_INPUT', 'BANK_CAMT_MISSING_FIELD',
    'BANK_CSV_COVERAGE_REQUIRED', 'BANK_CSV_BOUNDARY_REQUIRED',
  ].includes(diagnostic.code)
  if (fieldMessage && !field) return diagnostic.message
  return te(key) ? t(key, field ? { field: t(`bankImport.field.${field}`) } : {}) : diagnostic.message
}

function action(diagnostic: BankReviewDiagnostic): string {
  const field = diagnosticTarget(diagnostic)?.field
  return field ? t('bankImport.guidance.editField', { field: t(`bankImport.field.${field}`) })
    : t('bankImport.guidance.reviewPage', { page: diagnostic.location?.page })
}

function resolve(diagnostic: BankReviewDiagnostic, event: MouseEvent) {
  emit('resolve', diagnostic, event.currentTarget instanceof HTMLElement ? event.currentTarget : null)
}

function resolveDisabled(diagnostic: BankReviewDiagnostic) {
  return props.disabled || (props.sourceDisabled && diagnosticTarget(diagnostic)?.field === 'source_id')
}
</script>

<template>
  <section v-if="groups.length" :aria-label="t('bankImport.diagnostics')" class="import-diagnostics">
    <strong>{{ t('bankImport.diagnostics') }}</strong>
    <ul class="diagnostic-groups">
      <li v-for="group in groups" :key="group.key" :data-diagnostic-code="group.first.code">
        <n-space align="center" size="small" wrap>
          <n-tag size="small" :type="severityTags[group.severity]">{{ t(`bankImport.severity.${group.severity}`) }}</n-tag>
          <span>{{ message(group.first) }}</span>
          <n-button v-if="group.direct" size="small" :disabled="resolveDisabled(group.direct)"
            :data-import-resolve="diagnosticTarget(group.direct)?.field ?? 'page'"
            @click="resolve(group.direct, $event)">
            {{ action(group.direct) }}
          </n-button>
        </n-space>
        <details>
          <summary>{{ t('bankImport.guidance.evidence', { count: group.items.length }) }}</summary>
          <ul class="diagnostic-occurrences">
            <li v-for="(item, index) in group.items" :key="index">
              <strong>{{ t(`bankImport.severity.${item.severity}`) }}</strong>
              <span v-if="message(item) !== message(group.first)"> · {{ message(item) }}</span>
              · <code>{{ item.code }}</code>
              <code v-for="code in postingCodes(item)" :key="code" class="posting-code">{{ code }}</code>
              · {{ item.location ? evidenceLocation(item.location) : t('bankImport.guidance.noLocation') }}
              <n-button v-if="!group.direct && canResolve?.(item)" size="small" :disabled="resolveDisabled(item)"
                :data-import-resolve="diagnosticTarget(item)?.field ?? 'page'"
                :aria-label="t('bankImport.guidance.atLocation', {
                  action: action(item), location: evidenceLocation(item.location ?? null),
                })"
                @click="resolve(item, $event)">
                {{ action(item) }}
              </n-button>
            </li>
          </ul>
          <dl v-for="(issue, index) in group.balanceIssues" :key="index" class="import-facts">
            <div v-if="issue.expected_balance != null">
              <dt>{{ t('bankImport.posting.expectedBalance') }}</dt>
              <dd>{{ money(issue.expected_balance) }}</dd>
            </div>
            <div v-if="issue.reported_balance != null">
              <dt>{{ t('bankImport.posting.reportedBalance') }}</dt>
              <dd>{{ money(issue.reported_balance) }}</dd>
            </div>
          </dl>
        </details>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.import-diagnostics {
  min-width: 0;
  overflow-wrap: anywhere;
}
.diagnostic-groups, .diagnostic-occurrences {
  display: grid;
  gap: 0.5rem;
  margin-block: 0.25rem 0.75rem;
  padding-inline-start: 1.25rem;
}
.posting-code {
  margin-inline-start: 0.5rem;
}
</style>
