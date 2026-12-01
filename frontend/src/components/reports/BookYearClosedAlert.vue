<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { NAlert } from 'naive-ui'
import type { ClosedBookYearConflict } from '../../api/bookYears'

const props = defineProps<{ conflict: ClosedBookYearConflict }>()
const { t, locale } = useI18n()
const years = computed(() => new Intl.ListFormat(locale.value).format(props.conflict.affected_years.map(String)))
</script>

<template>
  <NAlert type="warning" role="alert" data-book-year-conflict="BOOK_YEAR_CLOSED">
    <div>{{ t('bookYear.closedConflict.affected', { years }, conflict.affected_years.length) }}</div>
    <RouterLink
      :to="{ name: 'report-book-year-preview', params: { year: conflict.resolution.year } }"
      target="_blank"
      rel="noopener"
    >
      {{ t('bookYear.closedConflict.review', { year: conflict.resolution.year }) }}
    </RouterLink>
  </NAlert>
</template>
