<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import type { FilingBasis } from '../../api/incomeTax'

defineProps<{ basis: FilingBasis; compact?: boolean }>()
const { t } = useI18n()
</script>

<template>
  <dl class="filing-basis">
    <div>
      <dt>{{ t('incomeTax.filing.bookBasis') }}</dt>
      <dd v-if="basis.book_version">
        <RouterLink
          :to="{ name: 'report-book-year-version', params: { year: basis.book_year.year, version: basis.book_version.version } }"
          :data-filing-book-version="basis.book_version.version"
        >
          {{ t('bookYear.version', { version: basis.book_version.version }) }}
        </RouterLink>
        <code v-if="!compact">{{ basis.book_version.id }}</code>
      </dd>
      <dd v-else>{{ t('incomeTax.filing.openBook') }}</dd>
    </div>
    <div>
      <dt>{{ t('incomeTax.publishedEdition') }}</dt>
      <dd v-if="basis.edition">{{ basis.edition.country_code }} · {{ basis.edition.year }} · {{ basis.edition.version }}</dd>
      <dd v-else>{{ t('incomeTax.unavailable') }}</dd>
    </div>
    <div v-if="!compact">
      <dt>{{ t('incomeTax.filing.basisReference') }}</dt>
      <dd><code>{{ basis.basis_version }}</code></dd>
    </div>
  </dl>
</template>

<style scoped>
.filing-basis { display: flex; flex-wrap: wrap; gap: 0.6rem 1.2rem; margin: 0.5rem 0; }
dt { font-size: 0.85em; }
dd { margin: 0; overflow-wrap: anywhere; }
a { color: inherit; }
code { display: block; font-size: 0.9em; }
</style>
