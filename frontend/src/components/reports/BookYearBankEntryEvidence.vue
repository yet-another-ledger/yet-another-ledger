<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import type { components } from '../../api/schema'
import BankBusinessLinkSnapshot from '../../views/bank/BankBusinessLinkSnapshot.vue'
import BankPostingObservation from '../../views/bank/BankPostingObservation.vue'
import { useBankObservationPresentation } from '../../views/bank/bankImportPresentation'
import { bankEntryLink, bankImportLink } from './bookYearNavigation'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

defineProps<{ entry: components['schemas']['BookCloseBankEntryEvidence']; accountLabel: string }>()
const { t } = useI18n()
const { evidenceLocation, showValue } = useBankObservationPresentation()
</script>

<template>
  <RouterLink :to="bankEntryLink(entry.entry_id, entry.source_id)">{{ entry.entry_id }}</RouterLink>
  · {{ accountLabel }} · <IncomeTaxAmount :amount="entry.amount" />
  <span v-if="entry.booking_on"> · <time :datetime="entry.booking_on">{{ entry.booking_on }}</time></span>
  <span v-if="entry.accounting_year"> · {{ t('bookYear.accountingYear', { year: entry.accounting_year }) }}</span>
  <span> · {{ entry.classification ? t(`bankDecision.classification.${entry.classification}`) : t('bookYear.unknown') }}</span>
  <span v-if="entry.classification_version !== null"> · {{ t('bookYear.classificationRevision', { version: entry.classification_version }) }}</span>
  <span v-if="entry.link_version !== null"> · {{ t('bookYear.linkRevision', { version: entry.link_version }) }}</span>

  <details v-if="entry.classification_revision" class="bank-snapshot">
    <summary>{{ t('bookYear.capturedClassification') }}</summary>
    <div v-if="entry.classification_revision.action">{{ t(`bankDecision.action.${entry.classification_revision.action}`) }}</div>
    <p v-if="entry.classification_revision.vat">
      {{ t('bankDecision.vat.periodValue', {
        year: entry.classification_revision.vat.tax_year, quarter: entry.classification_revision.vat.quarter,
      }) }}
    </p>
    <p v-if="entry.classification_revision.vat?.reference" class="bank-vat-reference">
      {{ t('bankDecision.vat.reference') }} · {{ entry.classification_revision.vat.reference }}
    </p>
    <p v-if="entry.classification_revision.reason">{{ entry.classification_revision.reason }}</p>
    <div v-if="entry.classification_revision.changed_at"><BookYearTime :value="entry.classification_revision.changed_at" /></div>
    <div v-if="entry.classification_revision.actor_id">{{ t('bookYear.actor') }} · <code>{{ entry.classification_revision.actor_id }}</code></div>
    <div v-if="entry.classification_revision.recognized_date">
      {{ t('bankDecision.recognizedDate') }} · <time :datetime="entry.classification_revision.recognized_date">{{ entry.classification_revision.recognized_date }}</time>
    </div>
  </details>

  <details v-if="entry.link_revision" class="bank-snapshot">
    <summary>{{ t('bookYear.capturedBusinessLink') }}</summary>
    <div>{{ t(`bankBusinessLinks.action.${entry.link_revision.action}`) }}</div>
    <p>{{ entry.link_revision.reason }}</p>
    <div><BookYearTime :value="entry.link_revision.changed_at" /> · {{ t('bookYear.actor') }} <code>{{ entry.link_revision.actor_id }}</code></div>
    <BankBusinessLinkSnapshot :link="entry.link_revision.link" currency="EUR" />
  </details>

  <details v-if="entry.observations?.length" class="bank-snapshot">
    <summary>{{ t('bankDecision.bankEvidence') }} ({{ entry.observations.length }})</summary>
    <ul>
      <li v-for="{ original, reviewed } in entry.observations" :key="`${reviewed.import_id}/${reviewed.candidate_id}`">
        <div>
          <RouterLink :to="bankImportLink(reviewed.import_id)">{{ t('bookYear.openImport') }}</RouterLink>
          · {{ t('bookYear.importRevision', { version: reviewed.review_version }) }}
        </div>
        <BankPostingObservation
          :observation="reviewed" :original="original" currency="EUR"
          :evidence-location="evidenceLocation" :show-value="showValue"
        />
      </li>
    </ul>
  </details>
</template>

<style scoped>
a { color: inherit; }
summary { cursor: pointer; }
.bank-vat-reference { overflow-wrap: anywhere; }
.bank-snapshot, .bank-snapshot p { margin-block: 0.3rem; }
.bank-snapshot ul { padding-inline-start: 1.25rem; }
.bank-snapshot li + li { margin-block-start: 0.5rem; }
</style>
