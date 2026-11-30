<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { fetchFilingRevision, type FilingRevisionDetail, type FilingRevisionSummary } from '../../api/incomeTax'
import { filingRevisionLink } from './bookYearNavigation'
import IncomeTaxFilingBasis from './IncomeTaxFilingBasis.vue'
import IncomeTaxFilingDecision from './IncomeTaxFilingDecision.vue'

const props = defineProps<{ revision: FilingRevisionSummary; heading: 'h2' | 'h3' | 'h4' }>()
const { t } = useI18n()
const detail = ref<FilingRevisionDetail | null>(null)
const failed = ref(false)
const year = computed(() => props.revision.basis.book_year.year)
const version = computed(() => props.revision.version)
const labels = computed(() => new Map(detail.value?.projection.rows.map(row => [row.id, row.label])))
const labelLanguage = computed(() => props.revision.basis.edition?.country_code === 'NL' ? 'nl' : undefined)

watch([year, version], async ([taxYear, filingVersion], _, onCleanup) => {
  let latest = true
  onCleanup(() => { latest = false })
  detail.value = null
  failed.value = false
  try {
    const saved = await fetchFilingRevision(taxYear, filingVersion)
    if (latest) detail.value = saved
  } catch {
    if (latest) failed.value = true
  }
}, { immediate: true })
</script>

<template>
  <section data-filing-previous-closed>
    <component :is="heading">{{ t('incomeTax.filing.previousClosed') }}</component>
    <RouterLink :to="filingRevisionLink(year, version)" data-filing-previous-closed-revision>
      {{ t('incomeTax.filing.version', { version }) }}
    </RouterLink>
    <IncomeTaxFilingBasis :basis="revision.basis" />
    <template v-if="detail">
      <p v-if="!detail.after_inputs.length">{{ t('incomeTax.filing.emptyInputs') }}</p>
      <ul v-else class="closed-inputs">
        <li v-for="input in detail.after_inputs" :key="input.row_id" :data-filing-previous-closed-input="input.row_id">
          <strong :lang="labels.has(input.row_id) ? labelLanguage : undefined">{{ labels.get(input.row_id) ?? input.row_id }}</strong>
          <IncomeTaxFilingDecision :decision="input.decision" />
        </li>
      </ul>
    </template>
    <p v-else-if="failed" role="status">{{ t('incomeTax.filing.error.previousClosedInputsFailed') }}</p>
    <p v-else role="status">{{ t('incomeTax.filing.loading') }}</p>
  </section>
</template>

<style scoped>
h2, h3, h4, p { margin-block: 0 0.4rem; }
h2 { font-size: 1.15rem; }
h3, h4 { font-size: 1rem; }
a { color: inherit; }
.closed-inputs { display: grid; gap: 0.6rem; list-style: none; margin: 0; padding: 0; }
.closed-inputs li { overflow-wrap: anywhere; }
</style>
