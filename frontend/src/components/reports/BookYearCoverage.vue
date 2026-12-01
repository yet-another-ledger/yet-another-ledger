<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import type { BookCloseBankCoverage } from '../../api/bookYears'
import { bankImportLink, bookBankAccountAnchor } from './bookYearNavigation'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import { bankAccountLink } from './useBookBankAccountDisplay'

defineProps<{ coverage: BookCloseBankCoverage[] }>()
const { t } = useI18n()
const positions = ['opening', 'closing'] as const
const amounts = ['signed_balance', 'asset_amount', 'overdraft_amount'] as const
</script>

<template>
  <section class="bank-coverage" aria-labelledby="book-coverage-heading">
    <h2 id="book-coverage-heading">{{ t('bookYear.coverage.title') }}</h2>
    <p v-if="!coverage.length">{{ t('bookYear.coverage.empty') }}</p>
    <article
      v-for="account in coverage" :key="account.source_id"
      :id="bookBankAccountAnchor(account.source_id)" :data-coverage-source="account.source_id" tabindex="-1"
    >
      <h3>
        <RouterLink :to="bankAccountLink(account.source_id)">{{ account.label }} · {{ account.iban ?? account.source_id }}</RouterLink>
      </h3>
      <p v-if="account.opening_revision != null" class="coverage-revision">
        {{ t('bankDecision.openingVersion', { version: account.opening_revision }) }}
      </p>
      <dl v-if="account.account_closure" class="coverage-closure" data-book-account-closure>
        <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
        <dd><time :datetime="account.account_closure.closed_on">{{ account.account_closure.closed_on }}</time></dd>
        <dt>{{ t('bankLedger.accountClosure.reference') }}</dt>
        <dd>{{ account.account_closure.source_reference }}</dd>
      </dl>
      <div class="coverage-table" role="region" :aria-label="account.label" tabindex="0">
        <table>
          <thead>
            <tr>
              <th scope="col">{{ t('bookYear.coverage.cutoff') }}</th>
              <th scope="col">{{ t('bookYear.coverage.statusTitle') }}</th>
              <th v-for="amount in amounts" :key="amount" scope="col">{{ t(`bookYear.coverage.${amount}`) }}</th>
              <th scope="col">{{ t('incomeTax.sources') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="position in positions" :key="position" :data-coverage-position="position">
              <th scope="row">{{ t(`incomeTax.balance.position.${position}`) }}</th>
              <td :data-coverage-status="account[position].status">{{ t(`bookYear.coverage.status.${account[position].status}`) }}</td>
              <td v-for="amount in amounts" :key="amount" :data-coverage-amount="amount">
                <IncomeTaxAmount :amount="account[position][amount]" copyable />
              </td>
              <td>
                <ul v-if="account[position].evidence.length">
                  <li v-for="(evidence, index) in account[position].evidence" :key="index">
                    <RouterLink v-if="evidence.bank_import_id" :to="bankImportLink(evidence.bank_import_id)">
                      {{ evidence.reference ?? evidence.source_id }}
                    </RouterLink>
                    <span v-else>{{ evidence.reference ?? evidence.source_id }}</span>
                    <time v-if="evidence.effective_on" :datetime="evidence.effective_on">{{ evidence.effective_on }}</time>
                  </li>
                </ul>
                <span v-else>—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <details v-if="account.periods.length">
        <summary>{{ t('bookYear.coverage.periods') }}</summary>
        <ul>
          <li v-for="(period, index) in account.periods" :key="index" class="coverage-period" :data-coverage-status="period.status">
            <span><time :datetime="period.start">{{ period.start }}</time> – <time :datetime="period.end">{{ period.end }}</time></span>
            <span>{{ t(`bookYear.coverage.status.${period.status}`) }}</span>
            <RouterLink v-if="period.import_id" :to="bankImportLink(period.import_id)">{{ t('bookYear.openImport') }}</RouterLink>
            <small v-if="period.review_version != null">{{ t('bookYear.importRevision', { version: period.review_version }) }}</small>
            <small v-if="period.statement_id"><code>{{ period.statement_id }}</code></small>
          </li>
        </ul>
      </details>
    </article>
  </section>
</template>

<style scoped>
h2, h3 { margin: 0 0 0.6rem; }
h3 { font-size: 1rem; overflow-wrap: anywhere; }
.coverage-revision { margin-block: 0 0.55rem; }
.coverage-closure {
  display: grid;
  grid-template-columns: minmax(0, max-content) minmax(0, 1fr);
  gap: 0.25rem 0.6rem;
  margin-block: 0 0.55rem;
}
.coverage-closure dd { margin: 0; overflow-wrap: anywhere; }
article + article { margin-block-start: 1.25rem; }
.coverage-table { overflow-x: auto; }
table { width: 100%; min-width: 39rem; text-align: start; border-collapse: collapse; }
th, td { padding: 0.5rem; border-bottom: 1px solid var(--n-border-color, #ddd); text-align: start; vertical-align: top; }
thead { background: var(--n-th-color, rgba(127, 127, 127, 0.1)); }
details { margin-block: 0.55rem; }
summary { cursor: pointer; }
td ul { margin: 0; padding-inline-start: 1.1rem; }
td time { display: block; }
.coverage-period > * { margin-inline-end: 0.6rem; }
a { color: inherit; }
</style>
