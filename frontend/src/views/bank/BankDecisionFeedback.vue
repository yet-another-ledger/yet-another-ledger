<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { NAlert, NButton } from 'naive-ui'
import type { BankDecisionConflictCode, BankReviewConflictCode } from '../../api/bank'
import type { ClosedBookYearConflict } from '../../api/bookYears'
import BookYearClosedAlert from '../../components/reports/BookYearClosedAlert.vue'

defineProps<{
  loading: boolean
  loadFailed: boolean
  errorKey: string | null
  conflictCode?: BankDecisionConflictCode | BankReviewConflictCode
  closedYearConflict: ClosedBookYearConflict | null
  reviewChanged: boolean
  canReviewLatest: boolean
}>()
defineEmits<{ retry: []; acceptLatest: [] }>()
const { t } = useI18n()
</script>

<template>
  <p v-if="loading" role="status">{{ t('bankDecision.loading') }}</p>
  <n-alert v-if="loadFailed" role="alert" type="error">
    {{ t('bankDecision.loadFailed') }}
    <n-button text @click="$emit('retry')">{{ t('common.retry') }}</n-button>
  </n-alert>
  <n-alert v-if="conflictCode || reviewChanged" role="alert" type="warning">
    {{ t(conflictCode ? `bankDecision.conflict.${conflictCode}` : 'bankDecision.detailsChanged') }}
    {{ t('bankDecision.reviewLatestHint') }}
    <n-button v-if="canReviewLatest" @click="$emit('acceptLatest')">
      {{ t('bankDecision.useLatest') }}
    </n-button>
  </n-alert>
  <BookYearClosedAlert v-if="closedYearConflict" :conflict="closedYearConflict" />
  <n-alert v-if="errorKey" role="alert" type="error">{{ t(errorKey) }}</n-alert>
</template>
