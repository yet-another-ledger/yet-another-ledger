<script setup lang="ts">
import { ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { CopyOutline } from '@vicons/ionicons5'
import { NButton } from 'naive-ui'

const props = defineProps<{ amount: string | null; copyable?: boolean }>()
const { t } = useI18n()
const feedback = ref<'copied' | 'copyFailed' | null>(null)

watch(() => props.amount, () => { feedback.value = null })

async function copy() {
  if (props.amount === null) return
  try {
    await navigator.clipboard.writeText(props.amount)
    feedback.value = 'copied'
  } catch {
    feedback.value = 'copyFailed'
  }
}
</script>

<template>
  <span v-if="amount !== null" class="worksheet-amount">
    <code>{{ amount }}</code>
    <NButton
      v-if="copyable"
      text
      size="small"
      :aria-label="t('incomeTax.copyAmount', { amount })"
      :title="t('incomeTax.copyAmount', { amount })"
      @click="copy"
    >
      <template #icon><CopyOutline aria-hidden="true" /></template>
    </NButton>
    <small v-if="feedback" role="status">{{ t(`incomeTax.${feedback}`) }}</small>
  </span>
  <span v-else :aria-label="t('incomeTax.noAmount')">—</span>
</template>

<style scoped>
.worksheet-amount {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.3rem;
}
code {
  white-space: nowrap;
  user-select: all;
  font-variant-numeric: tabular-nums;
}
</style>
