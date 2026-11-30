<script setup lang="ts">
import { ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { CopyOutline } from '@vicons/ionicons5'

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
    <button
      v-if="copyable"
      type="button"
      :aria-label="t('incomeTax.copyAmount', { amount })"
      :title="t('incomeTax.copyAmount', { amount })"
      @click="copy"
    >
      <CopyOutline aria-hidden="true" />
    </button>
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
button {
  color: inherit;
  background: none;
  border: 0;
  padding: 0.2rem;
  display: inline-flex;
  align-items: center;
  font-size: 0.9em;
  cursor: pointer;
}
button svg {
  width: 1em;
  height: 1em;
}
</style>
