<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { FilingChange, FilingInput, FilingRow } from '../../api/incomeTax'
import IncomeTaxFilingDecision from './IncomeTaxFilingDecision.vue'

const props = defineProps<{
  changes: FilingChange[]
  rows: FilingRow[]
  previousRows?: FilingRow[]
  inputs: FilingInput[]
  beforeInputs?: FilingInput[]
  labelLanguage?: string
  previousLabelLanguage?: string
}>()
const { t } = useI18n()
const labels = computed(() => new Map(props.rows.map(row => [row.id, row.label])))
const previousLabels = computed(() => new Map((props.previousRows ?? props.rows).map(row => [row.id, row.label])))
</script>

<template>
  <p v-if="!changes.length" data-filing-no-changes>{{ t('incomeTax.filing.noInputChanges') }}</p>
  <ul v-else class="audit-list">
    <li v-for="change in changes" :key="change.row_id" :data-filing-change="change.row_id">
      <h4 :lang="labels.has(change.row_id) ? labelLanguage : previousLabelLanguage">
        {{ labels.get(change.row_id) ?? previousLabels.get(change.row_id) ?? change.row_id }}
      </h4>
      <div class="comparison">
        <div data-filing-before>
          <strong>{{ t('incomeTax.filing.before') }}</strong>
          <p v-if="previousLabels.has(change.row_id) && labels.has(change.row_id) && previousLabels.get(change.row_id) !== labels.get(change.row_id)"
            :lang="previousLabelLanguage">{{ previousLabels.get(change.row_id) }}</p>
          <IncomeTaxFilingDecision :decision="change.before" />
        </div>
        <div data-filing-after>
          <strong>{{ t('incomeTax.filing.after') }}</strong>
          <IncomeTaxFilingDecision :decision="change.after" />
        </div>
      </div>
    </li>
  </ul>

  <details v-if="beforeInputs" class="snapshots">
    <summary>{{ t('incomeTax.filing.beforeInputs') }}</summary>
    <p v-if="!beforeInputs.length">{{ t('incomeTax.filing.emptyInputs') }}</p>
    <ul v-else class="audit-list">
      <li v-for="input in beforeInputs" :key="input.row_id">
        <h4 :lang="previousLabelLanguage">{{ previousLabels.get(input.row_id) ?? input.row_id }}</h4>
        <IncomeTaxFilingDecision :decision="input.decision" />
      </li>
    </ul>
  </details>
  <details :open="!changes.length" class="snapshots">
    <summary>{{ t('incomeTax.filing.afterInputs') }}</summary>
    <p v-if="!inputs.length">{{ t('incomeTax.filing.emptyInputs') }}</p>
    <ul v-else class="audit-list">
      <li v-for="input in inputs" :key="input.row_id" :data-filing-input="input.row_id">
        <h4 :lang="labelLanguage">{{ labels.get(input.row_id) ?? input.row_id }}</h4>
        <IncomeTaxFilingDecision :decision="input.decision" />
      </li>
    </ul>
  </details>
</template>

<style scoped>
.audit-list { list-style: none; margin: 0; padding: 0; }
.audit-list li { border-block-start: 1px solid var(--n-border-color, #bbb); padding: 0.65rem 0; }
h4 { margin: 0 0 0.3rem; }
.comparison { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); gap: 0.45rem 1rem; }
.comparison strong { display: block; margin-block-end: 0.2rem; }
.snapshots { margin-block: 0.5rem; }
summary { cursor: pointer; }
</style>
