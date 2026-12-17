<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { BankBusinessLinkTarget } from '../../api/bank'
import BankRouteButton from '../../components/RouteButton.vue'

const props = defineProps<{ target: BankBusinessLinkTarget; navigable?: boolean }>()
const { t } = useI18n()
const documentRoute = computed(() => {
  if (!props.navigable) return null
  const { kind, id } = props.target
  if (kind === 'INVOICE') return { name: 'invoice-edit', params: { id } }
  if (kind === 'PURCHASE') return { name: 'expense-edit', params: { id } }
  return null
})
const identifier = computed(() => props.target.number || props.target.label || props.target.id)
</script>

<template>
  <span class="bank-business-target">
    {{ t(`bankBusinessLinks.kind.${target.kind}`) }} ·
    <BankRouteButton v-if="documentRoute" size="tiny" :to="documentRoute">{{ identifier }}</BankRouteButton>
    <template v-else>{{ identifier }}</template>
    <template v-if="target.label && target.label !== identifier"> · {{ target.label }}</template>
    · <time :datetime="target.date">{{ target.date }}</time>
    · {{ target.currency }} {{ target.amount }}
  </span>
</template>

<style scoped>
.bank-business-target {
  overflow-wrap: anywhere;
}
</style>
