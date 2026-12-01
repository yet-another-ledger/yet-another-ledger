<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BookReopenAudit } from '../../api/bookYears'
import BookYearTime from './BookYearTime.vue'

defineProps<{ audit: BookReopenAudit }>()
const { t } = useI18n()
</script>

<template>
  <dl class="reopen-audit" data-reopen-audit>
    <div>
      <dt>{{ t('bookYear.transition.reopenedAt') }}</dt>
      <dd><BookYearTime :value="audit.reopened_at" /></dd>
    </div>
    <div>
      <dt>{{ t('bookYear.transition.reopenedBy') }}</dt>
      <dd><code>{{ audit.actor_id }}</code></dd>
    </div>
    <div>
      <dt>{{ t('bookYear.transition.reason') }}</dt>
      <dd class="reopen-reason">{{ audit.reason }}</dd>
    </div>
  </dl>
</template>

<style scoped>
.reopen-audit { display: flex; flex-wrap: wrap; gap: 0.5rem 1.2rem; margin-block: 0.65rem; }
.reopen-audit div { min-width: 0; }
.reopen-audit dt { opacity: 0.85; }
.reopen-audit dd { margin: 0; overflow-wrap: anywhere; }
.reopen-reason { white-space: pre-wrap; }
</style>
