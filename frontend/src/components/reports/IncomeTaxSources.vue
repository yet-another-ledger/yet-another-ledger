<script setup lang="ts">
import { RouterLink } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { NButton } from 'naive-ui'
import type { IncomeTaxSource } from '../../api/incomeTax'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

defineProps<{
  sources: IncomeTaxSource[]
  labels: ReadonlyMap<string, string>
  disabled: boolean
  readOnly?: boolean
}>()
defineEmits<{ edit: [source: IncomeTaxSource] }>()
const { t } = useI18n()

function sourceLink(source: IncomeTaxSource) {
  const params = { id: source.document_id }
  switch (source.kind) {
    case 'invoice':
    case 'invoice_credit':
      return { name: 'invoice-edit', params }
    case 'external_sale':
      return { name: 'external-sales-detail', params }
    case 'expense':
      return { name: 'expense-edit', params }
    case 'mileage':
      return source.related_document_id
        ? { name: 'mileage-expense-edit', params: { id: source.related_document_id } }
        : { name: 'expense-edit', params }
    case 'fixed_asset_depreciation':
      return {
        name: 'fixed-asset-register',
        query: { asset: source.document_id, year: source.recognized_on.slice(0, 4) },
      }
  }
}
</script>

<template>
  <ul class="worksheet-sources">
    <li v-for="source in sources" :key="source.id" class="worksheet-source">
      <div class="source-header">
        <div>
          <strong>{{ source.document_reference || t(`incomeTax.sourceKind.${source.kind}`) }}</strong>
          <span v-if="source.category_label" class="source-category">{{ source.category_label }}</span>
        </div>
        <div class="source-actions">
          <span>
            {{ source.currency }} <IncomeTaxAmount :amount="source.amount" copyable />
          </span>
          <NButton
            v-if="!readOnly && (source.eligible_row_ids.length || source.can_restore_automatic)"
            size="small"
            :disabled="disabled"
            :aria-label="t('incomeTax.editFor', { source: source.document_reference || source.document_id })"
            @click="$emit('edit', source)"
          >
            {{ t('incomeTax.editAllocation') }}
          </NButton>
        </div>
      </div>
      <details>
        <summary>{{ t('incomeTax.sourceDetails') }}</summary>
        <dl>
          <dt>{{ t('incomeTax.sourceType') }}</dt>
          <dd>{{ t(`incomeTax.sourceKind.${source.kind}`) }} · {{ t(`incomeTax.side.${source.side}`) }}</dd>
          <dt>{{ t('incomeTax.recognizedOn') }}</dt>
          <dd><time :datetime="source.recognized_on">{{ source.recognized_on }}</time></dd>
          <dt>{{ t('incomeTax.sourceDocument') }}</dt>
          <dd>
            <RouterLink :to="sourceLink(source)">
              {{ source.document_reference || source.document_id }}
            </RouterLink>
          </dd>
          <template v-if="source.related_document_id && source.kind !== 'mileage'">
            <dt>{{ t('incomeTax.relatedDocument') }}</dt>
            <dd>
              <RouterLink
                v-if="['invoice_credit', 'fixed_asset_depreciation'].includes(source.kind)"
                :to="{
                  name: source.kind === 'invoice_credit' ? 'invoice-edit' : 'expense-edit',
                  params: { id: source.related_document_id },
                }"
              >
                {{ source.related_document_id }}
              </RouterLink>
              <span v-else>{{ source.related_document_id }}</span>
            </dd>
          </template>
          <template v-if="source.kind === 'mileage' && source.related_document_id">
            <dt>{{ t('incomeTax.relatedDocument') }}</dt>
            <dd><RouterLink :to="{ name: 'expense-edit', params: { id: source.document_id } }">{{ source.document_id }}</RouterLink></dd>
          </template>
          <template v-if="source.provisional">
            <dt>{{ t('incomeTax.basis') }}</dt>
            <dd>{{ t('incomeTax.sourceEstimate') }}</dd>
          </template>
          <dt>{{ t('incomeTax.automaticMapping') }}</dt>
          <dd>
            {{ source.automatic_row_id
              ? labels.get(source.automatic_row_id) || source.automatic_row_id
              : t('incomeTax.mode.unassigned') }}
          </dd>
          <dt>{{ t('incomeTax.currentAllocation') }}</dt>
          <dd>
            {{ t(`incomeTax.mode.${source.allocation_mode}`) }}
            <ul v-if="source.splits.length">
              <li v-for="split in source.splits" :key="split.row_id">
                {{ labels.get(split.row_id) || split.row_id }} · <IncomeTaxAmount :amount="split.amount" />
              </li>
            </ul>
          </dd>
        </dl>
      </details>
    </li>
  </ul>
</template>

<style scoped>
.worksheet-sources {
  padding: 0;
  margin: 0;
  list-style: none;
}
.worksheet-source {
  padding: 0.75rem 0;
}
.worksheet-source + .worksheet-source {
  border-top: 1px solid var(--n-border-color, #ddd);
}
.source-header, .source-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.5rem 1rem;
}
.source-header {
  justify-content: space-between;
}
.source-category {
  margin-inline-start: 0.65rem;
  opacity: 0.82;
}
summary {
  cursor: pointer;
}
dl {
  display: grid;
  grid-template-columns: minmax(6.5rem, max-content) minmax(0, 1fr);
  gap: 0.25rem 1rem;
  margin-inline-start: 0.75rem;
}
dt {
  opacity: 0.82;
}
a { color: inherit; }
dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
