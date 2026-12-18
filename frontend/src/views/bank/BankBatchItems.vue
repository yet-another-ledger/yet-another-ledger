<script setup lang="ts">
import { NSpace, NTag } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import type { BankBatchPreview } from '../../api/bank'
import IncomeTaxAmount from '../../components/reports/IncomeTaxAmount.vue'
import { formatDate } from '../../utils/date'
import BankBusinessLinkSnapshot from './BankBusinessLinkSnapshot.vue'

defineProps<{
  items: BankBatchPreview['items']
  accountLabel: (id: string) => string
  reasonLabel: (code: string) => string
}>()
const { t } = useI18n()
</script>

<template>
  <ul class="bank-batch-items" tabindex="0" :aria-label="t('bankBatch.previewItems')">
    <li v-for="item in items" :key="item.entry_id">
      <div class="bank-batch-movement">
        <span>{{ accountLabel(item.source_id) }} · {{ formatDate(item.booking_date) || t('bankImport.unknown') }}</span>
        <span>EUR <income-tax-amount :amount="item.amount" /></span>
      </div>
      <div v-if="item.description">{{ item.description }}</div>
      <n-space wrap align="center">
        <n-tag size="small">{{ t(`bankDecision.classification.${item.before}`) }}</n-tag>
        <span aria-hidden="true">→</span>
        <n-tag size="small">{{ t(`bankDecision.classification.${item.after}`) }}</n-tag>
      </n-space>
      <template v-if="item.preserved_link">
        <div>{{ t('bankBatch.linkKept', { targets: item.preserved_link.targets.map(({ target }) =>
          target.number || target.label || t(`bankBusinessLinks.kind.${target.kind}`)).join(' · ') }) }}</div>
        <bank-business-link-snapshot :link="item.preserved_link" currency="EUR" :navigable="false" />
      </template>
      <template v-if="item.added_link">
        <div>{{ t('bankBatch.linkAdded') }}</div>
        <bank-business-link-snapshot :link="item.added_link" currency="EUR" :navigable="false" />
      </template>
      <template v-if="item.removed_link">
        <div>{{ t('bankBatch.linkRemoved') }}</div>
        <bank-business-link-snapshot :link="item.removed_link" currency="EUR" :navigable="false" />
      </template>
      <div v-if="item.reasons?.length">{{ item.reasons.map(reasonLabel).join(' · ') }}</div>
      <slot name="item" :item="item" />
    </li>
  </ul>
</template>
