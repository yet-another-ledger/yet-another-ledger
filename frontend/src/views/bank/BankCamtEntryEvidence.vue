<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { BankCamtEntry, BankEvidenceLocation } from '../../api/bank'
import BankCamtAmountObservations from './BankCamtAmountObservations.vue'
import BankImportDateObservations from './BankImportDateObservations.vue'

const props = defineProps<{
  entry: BankCamtEntry
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const { t } = useI18n()

const blocks = computed(() => props.entry.entry_details?.length
  ? props.entry.entry_details
  : props.entry.transaction_details.length
    ? [{ source_location: null, batch: null, transaction_details: props.entry.transaction_details }]
    : [],
)
</script>

<template>
  <section :aria-label="t('bankImport.camt.entryEvidence')">
    <dl class="import-facts">
      <div v-if="entry.reported_amount" data-camt-reported-entry-amount>
        <dt>{{ t('bankImport.camt.reportedEntryAmount') }}</dt>
        <dd>{{ entry.reported_amount.amount ?? showValue(entry.reported_amount.raw_value) }} {{ showValue(entry.reported_amount.currency) }}</dd>
        <dd>{{ evidenceLocation(entry.reported_amount.source_location) }}</dd>
      </div>
      <div v-if="entry.reported_amount?.amount != null && entry.reported_amount.amount !== entry.reported_amount.raw_value">
        <dt>{{ t('bankImport.camt.rawEntryAmount') }}</dt>
        <dd>{{ entry.reported_amount.raw_value }}</dd>
      </div>
      <BankCamtAmountObservations
        v-if="entry.amount_observations?.length"
        :observations="entry.amount_observations"
        :evidence-location="evidenceLocation"
      />
      <div>
        <dt>{{ t('bankImport.camt.entryReferences') }}</dt>
        <dd v-if="!entry.references.length">{{ t('bankImport.camt.notReported') }}</dd>
        <dd v-for="(reference, index) in entry.references" :key="index">
          {{ reference.kind }} {{ reference.value }} · {{ evidenceLocation(reference.location) }}
        </dd>
      </div>
      <div>
        <dt>{{ t('bankImport.camt.remittance') }}</dt>
        <dd v-if="!entry.remittance.length">{{ t('bankImport.camt.notReported') }}</dd>
        <dd v-for="(text, index) in entry.remittance" :key="index">{{ text }}</dd>
      </div>
      <div v-if="entry.external_details" data-camt-external-details>
        <dt>{{ t('bankImport.camt.externalDetails') }}</dt>
        <dd>{{ evidenceLocation(entry.external_details.source_location) }}</dd>
        <dd v-for="(field, index) in entry.external_details.message_fields" :key="index">
          {{ field.kind }} {{ field.value }} · {{ evidenceLocation(field.location) }}
        </dd>
      </div>
      <div v-if="entry.direction">
        <dt>{{ t('bankImport.camt.directionLabel') }}</dt>
        <dd>{{ t(`bankImport.camt.direction.${entry.direction}`) }}</dd>
      </div>
    </dl>

    <details
      v-for="(block, blockIndex) in blocks"
      :key="blockIndex"
      class="import-candidate import-detail-list"
      data-camt-entry-details
    >
      <summary>
        <template v-if="block.batch">
          {{ t('bankImport.camt.batchDetails') }}
          <template v-if="block.batch.references[0]">· {{ block.batch.references[0].value }}</template>
        </template>
        <template v-else>
          {{ t('bankImport.camt.transactionDetails', { count: block.transaction_details.length }) }}
        </template>
      </summary>
      <p v-if="block.source_location">{{ evidenceLocation(block.source_location) }}</p>
      <dl v-if="block.batch" class="import-facts">
        <div v-for="(reference, index) in block.batch.references" :key="index">
          <dt>{{ reference.kind }}</dt>
          <dd>{{ reference.value }} · {{ evidenceLocation(reference.location) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.camt.batchCount') }}</dt>
          <dd v-if="block.batch.raw_transaction_count === null">{{ t('bankImport.camt.notReported') }}</dd>
          <dd v-else>{{ block.batch.raw_transaction_count.trim() ? block.batch.raw_transaction_count : t('bankImport.camt.emptyValue') }}</dd>
          <dd v-if="block.batch.transaction_count_location">{{ evidenceLocation(block.batch.transaction_count_location) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.camt.reportedAmount') }}</dt>
          <dd>{{ block.batch.reported_amount?.raw_value || block.batch.amount || t('bankImport.camt.notReported') }} {{ block.batch.currency }}</dd>
          <dd v-if="block.batch.reported_amount">{{ evidenceLocation(block.batch.reported_amount.source_location) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.camt.directionLabel') }}</dt>
          <dd>{{ block.batch.direction ? t(`bankImport.camt.direction.${block.batch.direction}`) : t('bankImport.camt.notReported') }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.originalLocation') }}</dt>
          <dd>{{ evidenceLocation(block.batch.source_location) }}</dd>
        </div>
      </dl>
      <ol v-if="block.transaction_details.length">
        <li v-for="(detail, index) in block.transaction_details" :key="index">
          <dl class="import-facts">
            <BankCamtAmountObservations
              v-if="detail.amount_observations?.length"
              :observations="detail.amount_observations"
              :evidence-location="evidenceLocation"
            />
            <template v-else>
              <div>
                <dt>{{ t('bankImport.camt.reportedAmount') }}</dt>
                <dd>{{ detail.amount ?? t('bankImport.camt.notReported') }}</dd>
              </div>
              <div>
                <dt>{{ t('bankImport.currency') }}</dt>
                <dd>{{ detail.currency ?? t('bankImport.camt.notReported') }}</dd>
              </div>
            </template>
            <div>
              <dt>{{ t('bankImport.camt.directionLabel') }}</dt>
              <dd>{{ detail.direction ? t(`bankImport.camt.direction.${detail.direction}`) : t('bankImport.camt.notReported') }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.originalLocation') }}</dt>
              <dd>{{ evidenceLocation(detail.source_location) }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.camt.references') }}</dt>
              <dd v-if="!detail.references.length">{{ t('bankImport.camt.notReported') }}</dd>
              <dd v-for="(reference, referenceIndex) in detail.references" :key="referenceIndex">
                <template v-if="reference.kind === 'Prtry'">
                  {{ t('bankImport.camt.proprietaryReference') }}<template v-if="reference.proprietary_type"> ({{ reference.proprietary_type }})</template>
                </template>
                <template v-else>{{ reference.kind }}</template>
                {{ reference.value }} · {{ evidenceLocation(reference.location) }}
              </dd>
            </div>
            <div>
              <dt>{{ t('bankImport.camt.remittance') }}</dt>
              <dd v-if="!detail.remittance.length && !detail.remittance_documents?.length">{{ t('bankImport.camt.notReported') }}</dd>
              <dd v-for="(text, textIndex) in detail.remittance" :key="textIndex">{{ text }}</dd>
              <dd v-for="(document, documentIndex) in detail.remittance_documents" :key="documentIndex" data-camt-remittance-document>
                {{ t('bankImport.camt.remittanceDocument') }} {{ document.number }} · {{ evidenceLocation(document.source_location) }}
                <span v-for="(field, typeIndex) in document.type_fields" :key="typeIndex">
                  · {{ field.kind }} {{ field.value }} · {{ evidenceLocation(field.location) }}
                </span>
              </dd>
            </div>
          </dl>
          <BankImportDateObservations
            :observations="detail.date_observations"
            :evidence-location="evidenceLocation"
            :show-value="showValue"
          />
        </li>
      </ol>
      <p v-else>{{ t('bankImport.camt.noTransactionDetails') }}</p>
    </details>
    <p v-if="!blocks.length" class="import-detail-list">{{ t('bankImport.camt.noTransactionDetails') }}</p>
  </section>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.import-detail-list {
  margin-block: 0.75rem;
}
ol {
  padding-inline-start: 1.5rem;
  margin-block: 0;
}
li + li {
  border-top: 1px solid var(--n-border-color);
}
</style>
