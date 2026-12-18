<script setup lang="ts">
import { h } from 'vue'
import { useI18n } from 'vue-i18n'
import { NPagination, type PaginationRenderLabel } from 'naive-ui'
import { ChevronBackOutline, ChevronForwardOutline } from '@vicons/ionicons5'
import { activateOnKey } from '../../utils/activateOnKey'

const props = defineProps<{
  page: number
  pageSize: number
  itemCount: number
  disabled: boolean
  label: string
}>()
const emit = defineEmits<{ 'update:page': [page: number] }>()
const { t } = useI18n()

function paginationAction(label: string, disabled: boolean) {
  return {
    role: 'button', tabindex: disabled ? -1 : 0, 'aria-label': label,
    'aria-disabled': disabled, onKeydown: activateOnKey,
  }
}

const paginationLabel: PaginationRenderLabel = ({ type, node, active }) => {
  const label = type === 'page'
    ? t('bankWorklist.pagination.page', { page: node })
    : t(`bankWorklist.pagination.${type}`)
  return h('span', {
    ...paginationAction(label, props.disabled),
    'aria-current': type === 'page' && active ? 'page' : undefined,
  }, [node])
}
</script>

<template>
  <n-pagination class="bank-pages" role="navigation" :aria-label="label" :label="paginationLabel"
    :page="page" :page-size="pageSize" :item-count="itemCount" :page-slot="5"
    :disabled="disabled" @update:page="emit('update:page', $event)">
    <template #prev="{ page: currentPage }">
      <span v-bind="paginationAction(t('bankWorklist.pagination.previous'), disabled || currentPage <= 1)">
        <chevron-back-outline class="bank-page-arrow" aria-hidden="true" />
      </span>
    </template>
    <template #next="{ page: currentPage, pageCount }">
      <span v-bind="paginationAction(t('bankWorklist.pagination.next'), disabled || currentPage >= pageCount)">
        <chevron-forward-outline class="bank-page-arrow" aria-hidden="true" />
      </span>
    </template>
  </n-pagination>
</template>

<style scoped>
.bank-page-arrow {
  display: block;
  width: 1em;
  height: 1em;
}
.bank-pages {
  flex-wrap: wrap;
  row-gap: 4px;
}
</style>
