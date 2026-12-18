<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, type RouteLocationRaw } from 'vue-router'
import type { BookAmount, BookEvidence } from '../../api/incomeTax'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import { bankAccountLink, useBookBankAccountDisplay } from './useBookBankAccountDisplay'
import { useVatReconciliationText } from './useVatReconciliationText'

const props = defineProps<{ value: BookAmount; year: number; detailed?: boolean }>()
const { t } = useI18n()
const { vatBasisText } = useVatReconciliationText()
const formatBankAccount = useBookBankAccountDisplay()
const open = ref(false)
const bankAccountsById = computed(() => new Map(props.value.bank_accounts?.map(account => [account.source_id, account])))
const evidenceDetails = computed(() => props.value.evidence.map(evidence => ({
  evidence,
  link: sourceLink(evidence),
  reference: evidenceReference(evidence),
  relatedId: evidence.related_invoice_id ?? evidence.related_quote_id,
})))

function coverageGap(evidence: BookEvidence) {
  return evidence.kind === 'bank_coverage' && !evidence.bank_import_id && evidence.amount === null
}

function bankEvidenceAccountId(evidence: BookEvidence) {
  switch (evidence.kind) {
    case 'bank_account':
    case 'bank_account_not_yet_open':
    case 'bank_account_closed':
      return evidence.bank_source_id ?? evidence.source_id
    case 'bank_coverage':
      return evidence.bank_source_id ?? (coverageGap(evidence) ? evidence.source_id : undefined)
  }
}

function evidenceReference(evidence: BookEvidence) {
  if (evidence.kind === 'bank_account_closed') return evidence.reference || evidence.source_id
  const accountId = bankEvidenceAccountId(evidence)
  return accountId
    ? formatBankAccount(accountId, bankAccountsById.value.get(accountId), evidence.reference)
    : vatBasisText(evidence.reference || evidence.source_id, evidence.vat_reconciliation_reference)
}

function sourceLink(evidence: BookEvidence): RouteLocationRaw | undefined {
  switch (evidence.kind) {
    case 'bank_account':
    case 'bank_account_not_yet_open':
    case 'bank_account_closed':
    case 'bank_coverage': {
      if (evidence.bank_import_id) return { name: 'bank-import-preview', params: { id: evidence.bank_import_id } }
      const accountId = bankEvidenceAccountId(evidence)
      if (accountId) return bankAccountLink(accountId)
      break
    }
    case 'fixed_asset':
      return { name: 'fixed-asset-register', query: { asset: evidence.source_id, year: String(props.year) } }
    case 'invoice_issuance':
    case 'invoice_credit':
      return { name: 'invoice-edit', params: { id: evidence.related_invoice_id ?? evidence.source_id } }
    case 'payment':
    case 'application':
    case 'refund':
      if (evidence.related_invoice_id) return { name: 'invoice-edit', params: { id: evidence.related_invoice_id } }
      if (evidence.kind === 'payment' && evidence.related_quote_id) {
        return { name: 'quote-edit', params: { id: evidence.related_quote_id } }
      }
      break
    case 'owner_movement':
      return {
        name: 'bank-ledger',
        query: evidence.bank_entry_id ? { entry: evidence.bank_entry_id } : { movement: evidence.source_id },
      }
  }
}
</script>

<template>
  <div class="book-amount-summary">
    <IncomeTaxAmount :amount="value.status === 'not_applicable' ? null : value.amount" copyable />
    <span>{{ t(value.explanation_key) }}</span>
  </div>
  <small v-if="value.supplement_status && value.supplement_status !== 'applied'" class="book-supplement-status">
    {{ t(`incomeTax.balance.supplementStatus.${value.supplement_status}`) }}
  </small>
  <ul
    v-if="value.bank_discrepancies?.length" class="book-bank-discrepancies"
    :aria-label="t('incomeTax.balance.bankDiscrepancies.title')"
  >
    <li v-for="discrepancy in value.bank_discrepancies" :key="discrepancy.source_id" :data-bank-discrepancy="discrepancy.source_id">
      <strong>{{ t('incomeTax.balance.bankDiscrepancies.title') }}</strong>
      <RouterLink :to="bankAccountLink(discrepancy.source_id)">
        {{ formatBankAccount(discrepancy.source_id, bankAccountsById.get(discrepancy.source_id)) }}
      </RouterLink>
      <dl class="book-amount-details">
        <dt>{{ t('incomeTax.balance.bankDiscrepancies.manual') }}</dt>
        <dd><IncomeTaxAmount :amount="discrepancy.manual_amount" /></dd>
        <dt>{{ t('incomeTax.balance.bankAccounts.verified') }}</dt>
        <dd><IncomeTaxAmount :amount="discrepancy.native_amount" /></dd>
        <dt>{{ t('incomeTax.balance.bankDiscrepancies.difference') }}</dt>
        <dd><IncomeTaxAmount :amount="discrepancy.difference" /></dd>
      </dl>
    </li>
  </ul>
  <details :open="detailed || undefined" @toggle="open = ($event.currentTarget as HTMLDetailsElement).open">
    <summary>{{ t('incomeTax.balance.amountDetails') }}</summary>
    <template v-if="open || detailed">
      <dl class="book-amount-details">
        <dt>{{ t(value.status === 'unknown' && value.native_amount !== null
          ? 'incomeTax.balance.unresolvedNativeAmount'
          : 'incomeTax.balance.nativeAmount') }}</dt>
        <dd><IncomeTaxAmount :amount="value.native_amount" /></dd>
        <dt>{{ t('incomeTax.supplementalDelta') }}</dt>
        <dd><IncomeTaxAmount :amount="value.supplemental_amount" /></dd>
        <template v-if="value.supplement">
          <template v-if="value.supplement_origin">
            <dt>{{ t('incomeTax.balance.supplementOrigin.title') }}</dt>
            <dd>{{ t(`incomeTax.balance.supplementOrigin.${value.supplement_origin}`) }}</dd>
          </template>
          <template v-if="value.supplement.kind === 'amount'">
            <dt>{{ t('incomeTax.balance.editor.amountMode') }}</dt>
            <dd>{{ t(`incomeTax.balance.editor.mode.${value.supplement.mode}`) }}</dd>
            <dt>{{ t('incomeTax.balance.savedSupplementAmount') }}</dt>
            <dd><IncomeTaxAmount :amount="value.supplement.amount" /></dd>
            <template v-if="value.supplement.bank_allocations?.length">
              <dt>{{ t('incomeTax.balance.savedBankAmounts') }}</dt>
              <dd>
                <ul class="book-bank-amounts">
                  <li v-for="allocation in value.supplement.bank_allocations" :key="allocation.source_id">
                    <RouterLink :to="bankAccountLink(allocation.source_id)">
                      {{ formatBankAccount(allocation.source_id, bankAccountsById.get(allocation.source_id)) }}
                    </RouterLink>
                    <IncomeTaxAmount :amount="allocation.amount" />
                  </li>
                </ul>
              </dd>
            </template>
          </template>
          <dt>{{ t('incomeTax.balance.editor.evidenceBasis') }}</dt>
          <dd>{{ vatBasisText(value.supplement.basis, value.vat_reconciliation_basis) }}</dd>
          <dt>{{ t('incomeTax.supplement.reference') }}</dt>
          <dd>{{ value.supplement.source_reference }}</dd>
        </template>
      </dl>
      <ul v-if="value.bank_accounts?.length" class="book-bank-accounts" :aria-label="t('incomeTax.balance.bankAccounts.title')">
        <li v-for="account in value.bank_accounts" :key="account.source_id" :data-bank-account="account.source_id">
          <RouterLink :to="bankAccountLink(account.source_id)">{{ formatBankAccount(account.source_id, account) }}</RouterLink>
          <span>{{ t(`incomeTax.balance.bankAccounts.${account.status}`) }}</span>
          <IncomeTaxAmount v-if="account.status === 'verified'" :amount="account.native_amount" />
        </li>
      </ul>
      <ul v-if="value.evidence.length" class="book-evidence" :aria-label="t('incomeTax.sources')">
        <li v-for="({ evidence, link, reference, relatedId }, index) in evidenceDetails" :key="index" :data-book-evidence="evidence.source_id">
          <dl class="book-amount-details">
            <dt>{{ t('incomeTax.sourceType') }}</dt>
            <dd>{{ t(coverageGap(evidence) ? 'incomeTax.balance.evidence.bank_coverage_gap' : evidence.explanation_key) }}</dd>
            <template v-if="evidence.effective_on">
              <dt>{{ t(evidence.kind === 'bank_account_not_yet_open'
                ? 'bankLedger.accountOpenedOnRead'
                : evidence.kind === 'bank_account_closed'
                  ? 'bankLedger.accountClosure.date'
                  : 'incomeTax.balance.effectiveOn') }}</dt>
              <dd><time :datetime="evidence.effective_on">{{ evidence.effective_on }}</time></dd>
            </template>
            <template v-if="evidence.period_start || evidence.period_end">
              <dt>{{ t('incomeTax.balance.evidencePeriod') }}</dt>
              <dd>
                <time v-if="evidence.period_start" :datetime="evidence.period_start">{{ evidence.period_start }}</time><span v-else>—</span>
                –
                <time v-if="evidence.period_end" :datetime="evidence.period_end">{{ evidence.period_end }}</time><span v-else>—</span>
              </dd>
            </template>
            <template v-if="evidence.kind !== 'bank_account_not_yet_open'">
              <dt>{{ t('incomeTax.balance.evidenceAmount') }}</dt>
              <dd><IncomeTaxAmount :amount="evidence.amount" /></dd>
            </template>
            <dt>{{ t(evidence.kind === 'bank_account_closed'
              ? 'bankLedger.accountClosure.reference'
              : 'incomeTax.supplement.reference') }}</dt>
            <dd>
              <RouterLink v-if="link" :to="link">{{ reference }}</RouterLink>
              <span v-else>{{ reference }}</span>
            </dd>
            <template v-if="relatedId && relatedId !== evidence.source_id">
              <dt>{{ t('incomeTax.balance.evidenceRecord') }}</dt>
              <dd><code>{{ evidence.source_id }}</code></dd>
            </template>
          </dl>
        </li>
      </ul>
    </template>
  </details>
</template>

<style scoped>
.book-amount-summary {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  column-gap: 0.65rem;
}
.book-amount-summary > span + span { font-size: 0.875em; }
details { margin-block: 0.25rem; }
summary { cursor: pointer; }
.book-amount-details {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 3fr);
  gap: 0.2rem 0.6rem;
  margin-block: 0.5rem;
  font-size: 0.9em;
}
.book-amount-details dd { margin: 0; overflow-wrap: anywhere; }
.book-bank-accounts, .book-bank-amounts { margin: 0; padding: 0; list-style: none; }
.book-bank-accounts { font-size: 0.9em; }
.book-bank-accounts li, .book-bank-amounts li { display: flex; flex-wrap: wrap; gap: 0.3rem 0.6rem; }
.book-bank-discrepancies { margin: 0.5rem 0; padding: 0; list-style: none; }
.book-bank-discrepancies li {
  border-inline-start: 0.2rem solid var(--n-warning-color, #b06d16);
  padding-inline-start: 0.5rem;
}
.book-bank-discrepancies li + li { margin-block-start: 0.5rem; }
.book-bank-discrepancies strong { display: block; }
.book-evidence { margin: 0.5rem 0; padding: 0; list-style: none; }
.book-evidence li { border-block-start: 1px solid var(--n-border-color, #ddd); }
a { color: inherit; overflow-wrap: anywhere; }

@container book-table (max-width: 39rem) {
  .book-amount-details { grid-template-columns: minmax(0, 1fr); }
  .book-amount-details dd { margin-block-end: 0.35rem; }
}
</style>
