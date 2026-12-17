<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { NCard, NTag } from 'naive-ui'
import type { BookCloseBankCoverage } from '../../api/bookYears'
import RouteButton from '../RouteButton.vue'
import { bankImportLink, bookBankAccountAnchor } from './bookYearNavigation'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import { bankAccountLink } from './useBookBankAccountDisplay'

defineProps<{ coverage: BookCloseBankCoverage[] }>()
const { t } = useI18n()
const positions = ['opening', 'closing'] as const
const amounts = ['signed_balance', 'asset_amount', 'overdraft_amount'] as const
</script>

<template>
  <NCard tag="section" size="small" class="bank-coverage" aria-labelledby="book-coverage-heading">
    <h2 id="book-coverage-heading">{{ t('bookYear.coverage.title') }}</h2>
    <p v-if="!coverage.length">{{ t('bookYear.coverage.empty') }}</p>
    <article
      v-for="account in coverage" :key="account.source_id"
      :id="bookBankAccountAnchor(account.source_id)" :data-coverage-source="account.source_id" tabindex="-1"
    >
      <header class="coverage-account-header">
        <div>
          <h3>{{ account.label }}</h3>
          <p class="coverage-account-reference">
            {{ account.iban ?? account.source_id }}
            <template v-if="account.opening_revision != null">
              · {{ t('bankDecision.openingVersion', { version: account.opening_revision }) }}
            </template>
          </p>
        </div>
        <RouteButton
          size="small" wrap :to="bankAccountLink(account.source_id)"
          :aria-label="t('incomeTax.balance.bankAccounts.openLedgerFor', { account: account.label })"
        >{{ t('bookYear.resolution.bank_source') }}</RouteButton>
      </header>
      <dl v-if="account.account_closure" class="coverage-closure" data-book-account-closure>
        <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
        <dd><time :datetime="account.account_closure.closed_on">{{ account.account_closure.closed_on }}</time></dd>
        <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
        <dd>{{ account.account_closure.source_reference }}</dd>
      </dl>
      <div class="coverage-boundaries">
        <div v-for="position in positions" :key="position" class="coverage-boundary" :data-coverage-position="position">
          <div class="coverage-boundary-heading">
            <h4>{{ t(`incomeTax.balance.position.${position}`) }}</h4>
            <NTag
              size="small" :data-coverage-status="account[position].status"
              :type="account[position].status === 'unresolved' ? 'warning' : account[position].status === 'verified' ? 'success' : 'default'"
            >{{ t(`bookYear.coverage.status.${account[position].status}`) }}</NTag>
          </div>
          <dl class="coverage-facts">
            <div v-for="amount in amounts" :key="amount">
              <dt>{{ t(`bookYear.coverage.${amount}`) }}</dt>
              <dd :data-coverage-amount="amount"><IncomeTaxAmount :amount="account[position][amount]" copyable /></dd>
            </div>
          </dl>
          <ul v-if="account[position].evidence.length" class="coverage-sources" :aria-label="t('incomeTax.sources')">
            <li v-for="(evidence, index) in account[position].evidence" :key="index">
              <RouteButton v-if="evidence.bank_import_id" size="small" wrap :to="bankImportLink(evidence.bank_import_id)">
                {{ t('bookYear.openImport') }}
              </RouteButton>
              <span v-if="!evidence.bank_import_id || (evidence.reference && evidence.reference !== account.label)">
                {{ evidence.reference ?? evidence.source_id }}
              </span>
              <span v-if="evidence.period_start && evidence.period_end">
                <time :datetime="evidence.period_start">{{ evidence.period_start }}</time> –
                <time :datetime="evidence.period_end">{{ evidence.period_end }}</time>
              </span>
              <time v-else-if="evidence.effective_on" :datetime="evidence.effective_on">{{ evidence.effective_on }}</time>
            </li>
          </ul>
        </div>
      </div>
      <details v-if="account.periods.length">
        <summary>{{ t('bookYear.coverage.periods') }}</summary>
        <ul>
          <li v-for="(period, index) in account.periods" :key="index" class="coverage-period" :data-coverage-status="period.status">
            <span><time :datetime="period.start">{{ period.start }}</time> – <time :datetime="period.end">{{ period.end }}</time></span>
            <span>{{ t(`bookYear.coverage.status.${period.status}`) }}</span>
            <RouteButton v-if="period.import_id" size="small" wrap :to="bankImportLink(period.import_id)">{{ t('bookYear.openImport') }}</RouteButton>
            <small v-if="period.review_version != null">{{ t('bookYear.importRevision', { version: period.review_version }) }}</small>
            <small v-if="period.statement_id"><code>{{ period.statement_id }}</code></small>
          </li>
        </ul>
      </details>
    </article>
  </NCard>
</template>

<style scoped>
.bank-coverage { overflow-wrap: anywhere; }
h2 { margin: 0 0 0.75rem; }
h3, h4 { margin: 0; font-size: 1rem; }
.coverage-account-header, .coverage-boundary-heading {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 6px 12px;
}
.coverage-account-header { margin-block-end: 10px; }
.coverage-account-reference { margin: 0; font-size: 0.875rem; opacity: 0.85; }
.coverage-closure {
  display: grid;
  grid-template-columns: minmax(0, max-content) minmax(0, 1fr);
  gap: 0.25rem 0.6rem;
  margin-block: 0 0.55rem;
}
.coverage-closure dd { margin: 0; overflow-wrap: anywhere; }
article + article { margin-block-start: 16px; padding-block-start: 16px; border-block-start: 1px solid var(--n-border-color); }
.coverage-boundaries { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 17rem), 1fr)); gap: 12px; }
.coverage-boundary { min-width: 0; padding: 12px; border: 1px solid var(--n-border-color); border-radius: var(--n-border-radius); }
.coverage-facts { display: flex; flex-wrap: wrap; gap: 6px 16px; margin-block: 8px; }
.coverage-facts dt { font-size: 0.875rem; opacity: 0.85; }
.coverage-facts dd { margin: 0; }
.coverage-sources { display: grid; gap: 6px; list-style: none; padding: 0; margin: 0; }
.coverage-sources li, .coverage-period { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; }
details { margin-block-start: 10px; }
summary { cursor: pointer; }
details ul { list-style: none; padding: 0; margin-block: 8px 0; }
.coverage-period + .coverage-period { margin-block-start: 6px; }
</style>
