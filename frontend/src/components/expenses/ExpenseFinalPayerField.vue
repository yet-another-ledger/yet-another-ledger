<script setup lang="ts">
import { computed, useId } from 'vue'
import { useI18n } from 'vue-i18n'
import { NFormItem, NSelect } from 'naive-ui'
import type { components } from '../../api/schema'

type PaidBy = components['schemas']['PaidBy']
const value = defineModel<PaidBy>('value', { required: true })
const id = useId()
const { t } = useI18n()
const options = computed(() => [
  { label: t('expenses.paidByBusiness'), value: 'BUSINESS' },
  { label: t('expenses.paidByPrivate'), value: 'PRIVATE' },
])
</script>

<template>
  <n-form-item :label="t('expenses.paidBy')" :label-props="{ for: id }">
    <n-select
      :value="value"
      :options="options" filterable :virtual-scroll="false"
      :input-props="{ id, 'aria-describedby': `${id}-payer-help` }"
      @update:value="value = $event"
    />
    <template #feedback>
      <span :id="`${id}-payer-help`">{{ t('expenses.finalPayerHelp') }}</span>
    </template>
  </n-form-item>
</template>
