<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import type { BookCloseVersionComparison } from '../../api/bookYears'
import {
  bookAccrualSourceAnchor, bookBankAccountAnchor, bookBankEntryAnchor, bookOwnerMovementAnchor, bookVersionLink,
} from './bookYearNavigation'
import VatBalanceHistory from './VatBalanceHistory.vue'
import BookYearTime from './BookYearTime.vue'
import BookOwnerFundingTotals from './BookOwnerFundingTotals.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'

const props = defineProps<{ comparison: BookCloseVersionComparison }>()
const { t, te } = useI18n()
const sides = ['previous', 'current'] as const
const cutoffs = ['opening', 'closing'] as const
const snapshots = computed(() => {
  const { previous, current } = props.comparison
  return previous.version === current.version ? [current] : [previous, current]
})
const sourceChanges = computed(() => props.comparison.source_changes.map(change => ({
  ...change,
  source: change.current ?? change.previous,
})))
const bankChanges = computed(() => (props.comparison.bank_changes ?? []).map(change => ({
  entryId: change.entry_id,
  entries: sides.map(side => ({ side, entry: change[side], decision: change[side]?.classification_revision })),
})))
const accountChanges = computed(() => (props.comparison.account_changes ?? []).map(change => ({
  ...change,
  accounts: sides.map(side => ({ side, account: change[side] })),
})))
const ownerMovementChanges = computed(() => (props.comparison.owner_movement_changes ?? []).map(change => ({
  ...change,
  movements: sides.map(side => ({ side, movement: change[side] })),
})))

function rowLabel(change: BookCloseVersionComparison['changes'][number]) {
  const { label, position, row_id: row, section } = change
  if (section === 'profit_loss') return label ?? row
  let key: string
  if (section === 'native_profit_loss') {
    if (row === 'profit') return t('incomeTax.balance.check.native_profit')
    key = `incomeTax.figures.${row === 'fixed_asset_depreciation' ? 'depreciation' : row}`
  } else if (section === 'balance_sheet') {
    key = `incomeTax.balance.rows.${row}`
  } else {
    key = `incomeTax.balance.${position === 'period' ? 'check' : 'total'}.${row}`
  }
  return te(key) ? t(key) : row
}
</script>

<template>
  <div>
    <div class="snapshots">
      <div v-for="entry in snapshots" :key="entry.version" :data-comparison-version="entry.version">
        <h2>
          <RouterLink :to="bookVersionLink(comparison.book_year.year, entry.version)">
            {{ t('bookYear.version', { version: entry.version }) }}
          </RouterLink>
        </h2>
        <dl>
          <dt>{{ t('incomeTax.registeredCountry') }}</dt>
          <dd data-comparison-country>{{ entry.country_code ?? t('incomeTax.countryMissing') }}</dd>
          <dt>{{ t('incomeTax.publishedEdition') }}</dt>
          <dd data-comparison-edition>
            {{ entry.edition ? `${entry.edition.country_code} · ${entry.edition.year} · ${entry.edition.version}` : t('bookYear.comparison.noEdition') }}
          </dd>
          <dt>{{ t('bookYear.comparison.availabilityTitle') }}</dt>
          <dd :data-comparison-availability="entry.availability">
            {{ t(`bookYear.comparison.availability.${entry.availability}`) }}
          </dd>
        </dl>
      </div>
    </div>
    <section v-if="comparison.previous_owner_funding || comparison.current_owner_funding"
      aria-labelledby="book-comparison-funding">
      <h2 id="book-comparison-funding">{{ t('privateFunding.summaryTitle') }}</h2>
      <p v-if="comparison.funding_sources_changed">{{ t('privateFunding.sourcesChanged') }}</p>
      <template v-for="side in sides" :key="side">
        <h3>{{ t('bookYear.version', { version: comparison[side].version }) }}</h3>
        <BookOwnerFundingTotals v-if="comparison[`${side}_owner_funding`]"
          :funding="comparison[`${side}_owner_funding`]!" />
        <p v-else>{{ t('privateFunding.legacySnapshot') }}</p>
      </template>
    </section>

    <section v-if="comparison.previous_vat_basis || comparison.current_vat_basis"
      aria-labelledby="book-comparison-vat">
      <h2 id="book-comparison-vat">{{ t('vatBalance.history') }}</h2>
      <p v-if="comparison.vat_basis_changed">{{ t('vatBalance.basisChanged') }}</p>
      <p v-if="comparison.vat_evidence_changed">{{ t('vatBalance.evidenceChanged') }}</p>
      <template v-for="side in sides" :key="side">
        <h3>{{ t('bookYear.version', { version: comparison[side].version }) }}</h3>
        <VatBalanceHistory v-if="comparison[`${side}_vat_basis`]" :basis="comparison[`${side}_vat_basis`]!" />
        <p v-else>{{ t('vatBalance.issue.legacy_close') }}</p>
      </template>
    </section>

    <section data-comparison-section="amounts" aria-labelledby="book-comparison-amounts">
      <h2 id="book-comparison-amounts">{{ t('bookYear.comparison.amountChanges') }}</h2>
      <p v-if="!comparison.filing_rows_comparable">{{ t('bookYear.comparison.filingRowsSkipped') }}</p>
      <p v-if="!comparison.changes.length">{{ t('bookYear.comparison.empty') }}</p>
      <div v-else class="table-scroll">
        <table aria-labelledby="book-comparison-amounts">
          <thead>
            <tr>
              <th scope="col">{{ t('incomeTax.balance.line') }}</th>
              <th scope="col">{{ t('bookYear.comparison.sectionTitle') }}</th>
              <th scope="col">{{ t('bookYear.comparison.position') }}</th>
              <th v-for="side in sides" :key="side" scope="col">
                {{ t('bookYear.version', { version: comparison[side].version }) }}
              </th>
              <th scope="col">{{ t('bookYear.comparison.difference') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="change in comparison.changes" :key="`${change.section}:${change.row_id}:${change.position}`"
              :data-comparison-row="change.row_id"
            >
              <th scope="row" :lang="change.label && comparison.current.edition?.country_code === 'NL' ? 'nl' : undefined">{{ rowLabel(change) }}</th>
              <td>{{ t(`bookYear.comparison.section.${change.section}`) }}</td>
              <td>{{ change.position ? t(`incomeTax.balance.position.${change.position}`) : '—' }}</td>
              <td data-comparison-amount="previous"><IncomeTaxAmount :amount="change.previous_amount" copyable /></td>
              <td data-comparison-amount="current"><IncomeTaxAmount :amount="change.amount" copyable /></td>
              <td data-comparison-amount="delta"><IncomeTaxAmount :amount="change.delta" copyable /></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    <section data-comparison-section="sources" aria-labelledby="book-comparison-sources">
      <h2 id="book-comparison-sources">{{ t('bookYear.comparison.sourceChanges') }}</h2>
      <p v-if="!comparison.source_changes.length">{{ t('bookYear.comparison.noSourceChanges') }}</p>
      <div v-else class="table-scroll">
        <table aria-labelledby="book-comparison-sources">
          <thead>
            <tr>
              <th scope="col">{{ t('incomeTax.sourceDocument') }}</th>
              <th v-for="side in sides" :key="side" scope="col">
                {{ t('bookYear.version', { version: comparison[side].version }) }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="change in sourceChanges" :key="change.source?.id"
              :data-comparison-source="change.source?.document_id"
            >
              <th scope="row">
                {{ change.source?.document_reference ?? change.source?.document_id }}
                <small v-if="change.source">{{ t(`incomeTax.sourceKind.${change.source.kind}`) }}</small>
              </th>
              <td v-for="side in sides" :key="side" :data-comparison-source-side="side">
                <template v-if="change[side]">
                  <dl>
                    <dt>{{ t('incomeTax.recognizedOn') }}</dt>
                    <dd><time :datetime="change[side].recognized_on">{{ change[side].recognized_on }}</time></dd>
                    <dt>{{ t('incomeTax.recognizedAmount') }}</dt>
                    <dd>{{ change[side].currency }} <IncomeTaxAmount :amount="change[side].amount" /></dd>
                    <template v-if="(change.previous?.related_document_id ?? null) !== (change.current?.related_document_id ?? null)">
                      <dt>{{ t('incomeTax.relatedDocument') }}</dt>
                      <dd>{{ change[side].related_document_id ?? '—' }}</dd>
                    </template>
                  </dl>
                  <RouterLink
                    :to="bookVersionLink(comparison.book_year.year, comparison[side].version, '#' + bookAccrualSourceAnchor(change[side].id))"
                  >{{ t('bookYear.comparison.openSource') }}</RouterLink>
                </template>
                <span v-else>{{ t('bookYear.comparison.sourceAbsent') }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    <section data-comparison-section="bank" aria-labelledby="book-comparison-bank">
      <h2 id="book-comparison-bank">{{ t('bookYear.comparison.bankChanges') }}</h2>
      <p v-if="!bankChanges.length">{{ t('bookYear.comparison.noBankChanges') }}</p>
      <div v-else class="table-scroll">
        <table aria-labelledby="book-comparison-bank">
          <thead>
            <tr>
              <th scope="col">{{ t('bookYear.source.bank_entry') }}</th>
              <th v-for="side in sides" :key="side" scope="col">
                {{ t('bookYear.version', { version: comparison[side].version }) }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="change in bankChanges" :key="change.entryId" :data-comparison-bank-entry="change.entryId">
              <th scope="row"><code>{{ change.entryId }}</code></th>
              <td v-for="{ side, entry, decision } in change.entries" :key="side" :data-comparison-bank-side="side">
                <template v-if="entry">
                  <dl>
                    <dt>{{ t('bankLedger.account') }}</dt>
                    <dd :title="entry.source_id">{{ entry.account_label ?? entry.source_id }}</dd>
                    <dt>{{ t('bankLedger.entryAmount') }}</dt>
                    <dd><IncomeTaxAmount :amount="entry.amount" /></dd>
                    <dt>{{ t('bankImport.date.BOOKING') }}</dt>
                    <dd>
                      <time v-if="entry.booking_on" :datetime="entry.booking_on">{{ entry.booking_on }}</time>
                      <span v-else>{{ t('bookYear.unknown') }}</span>
                    </dd>
                    <dt>{{ t('bookYear.comparison.accountingYear') }}</dt>
                    <dd>{{ entry.accounting_year ?? t('bookYear.unknown') }}</dd>
                    <dt>{{ t('bankDecision.classificationLabel') }}</dt>
                    <dd :data-comparison-bank-classification="entry.classification">
                      {{ entry.classification ? t(`bankDecision.classification.${entry.classification}`) : t('bookYear.unknown') }}
                      <small v-if="entry.classification_version !== null">
                        {{ t('bookYear.classificationRevision', { version: entry.classification_version }) }}
                      </small>
                    </dd>
                    <template v-if="decision?.vat">
                      <dt>{{ t('bankDecision.vat.period') }}</dt>
                      <dd>{{ t('bankDecision.vat.periodValue', { year: decision.vat.tax_year, quarter: decision.vat.quarter }) }}</dd>
                    </template>
                    <template v-if="decision?.vat?.reference">
                      <dt>{{ t('bankDecision.vat.reference') }}</dt>
                      <dd>{{ decision.vat.reference }}</dd>
                    </template>
                    <template v-if="decision?.recognized_date">
                      <dt>{{ t('bankDecision.recognizedDate') }}</dt>
                      <dd><time :datetime="decision.recognized_date">{{ decision.recognized_date }}</time></dd>
                    </template>
                    <template v-if="decision?.manual_movement_id">
                      <dt>{{ t('bankDecision.linkedMovement') }}</dt>
                      <dd><code>{{ decision.manual_movement_id }}</code></dd>
                    </template>
                    <template v-if="decision?.counterpart_entry_id">
                      <dt>{{ t('bankDecision.counterpartLabel') }}</dt>
                      <dd><code>{{ decision.counterpart_entry_id }}</code></dd>
                    </template>
                    <template v-if="decision?.reason">
                      <dt>{{ t('bankDecision.reason') }}</dt>
                      <dd>{{ decision.reason }}</dd>
                    </template>
                    <template v-if="decision?.actor_id">
                      <dt>{{ t('bookYear.actor') }}</dt>
                      <dd><code>{{ decision.actor_id }}</code></dd>
                    </template>
                    <template v-if="decision?.changed_at">
                      <dt>{{ t('bookYear.comparison.classifiedAt') }}</dt>
                      <dd><BookYearTime :value="decision.changed_at" /></dd>
                    </template>
                  </dl>
                  <RouterLink
                    :to="bookVersionLink(comparison.book_year.year, comparison[side].version, '#' + bookBankEntryAnchor(change.entryId))"
                  >{{ t('bookYear.comparison.openSource') }}</RouterLink>
                </template>
                <span v-else>{{ t('bookYear.comparison.sourceAbsent') }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    <section data-comparison-section="accounts" aria-labelledby="book-comparison-accounts">
      <h2 id="book-comparison-accounts">{{ t('bookYear.comparison.accountChanges') }}</h2>
      <p v-if="!accountChanges.length">{{ t('bookYear.comparison.noAccountChanges') }}</p>
      <div v-else class="table-scroll">
        <table aria-labelledby="book-comparison-accounts">
          <thead>
            <tr>
              <th scope="col">{{ t('bankLedger.account') }}</th>
              <th v-for="side in sides" :key="side" scope="col">
                {{ t('bookYear.version', { version: comparison[side].version }) }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="change in accountChanges" :key="change.source_id" :data-comparison-account="change.source_id">
              <th scope="row"><code>{{ change.source_id }}</code></th>
              <td v-for="{ side, account } in change.accounts" :key="side" :data-comparison-account-side="side">
                <template v-if="account">
                  <strong>{{ account.label }}</strong>
                  <small v-if="account.opening_revision !== null">
                    {{ t('bankDecision.openingVersion', { version: account.opening_revision }) }}
                  </small>
                  <dl>
                    <template v-for="position in cutoffs" :key="position">
                      <dt>{{ t(`incomeTax.balance.position.${position}`) }}</dt>
                      <dd :data-comparison-account-cutoff="position">
                        {{ t(`bookYear.coverage.status.${account[position].status}`) }}
                        · <IncomeTaxAmount :amount="account[position].signed_balance" />
                      </dd>
                    </template>
                    <dt>{{ t('bankLedger.accountClosure.date') }}</dt>
                    <dd :data-comparison-account-closure="account.closed_on ?? 'none'">
                      <time v-if="account.closed_on" :datetime="account.closed_on">{{ account.closed_on }}</time>
                      <span v-else>{{ t('bookYear.comparison.noAccountClosure') }}</span>
                    </dd>
                    <template v-if="account.periods.length">
                      <dt>{{ t('bookYear.coverage.periods') }}</dt>
                      <dd>
                        <ul class="fact-periods">
                          <li v-for="period in account.periods" :key="`${period.start}:${period.end}:${period.status}`">
                            <time :datetime="period.start">{{ period.start }}</time> –
                            <time :datetime="period.end">{{ period.end }}</time>
                            · {{ t(`bookYear.coverage.status.${period.status}`) }}
                          </li>
                        </ul>
                      </dd>
                    </template>
                  </dl>
                  <RouterLink
                    :to="bookVersionLink(comparison.book_year.year, comparison[side].version, '#' + bookBankAccountAnchor(change.source_id))"
                  >{{ t('bookYear.comparison.openSource') }}</RouterLink>
                </template>
                <span v-else>{{ t('bookYear.comparison.sourceAbsent') }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    <section data-comparison-section="owner-movements" aria-labelledby="book-comparison-owner">
      <h2 id="book-comparison-owner">{{ t('bookYear.comparison.ownerMovementChanges') }}</h2>
      <p v-if="!ownerMovementChanges.length">{{ t('bookYear.comparison.noOwnerMovementChanges') }}</p>
      <div v-else class="table-scroll">
        <table aria-labelledby="book-comparison-owner">
          <thead>
            <tr>
              <th scope="col">{{ t('bankDecision.ownerMovements') }}</th>
              <th v-for="side in sides" :key="side" scope="col">
                {{ t('bookYear.version', { version: comparison[side].version }) }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="change in ownerMovementChanges" :key="change.movement_id" :data-comparison-owner-movement="change.movement_id">
              <th scope="row"><code>{{ change.movement_id }}</code></th>
              <td v-for="{ side, movement } in change.movements" :key="side" :data-comparison-owner-side="side">
                <template v-if="movement">
                  <dl>
                    <dt>{{ t('bankDecision.movementDate') }}</dt>
                    <dd><time :datetime="movement.movement_date">{{ movement.movement_date }}</time></dd>
                    <dt>{{ t('bankDecision.directionLabel') }}</dt>
                    <dd>{{ t(`bankDecision.direction.${movement.direction}`) }}</dd>
                    <dt>{{ t('bankLedger.entryAmount') }}</dt>
                    <dd><IncomeTaxAmount :amount="movement.amount" /></dd>
                    <dt>{{ t('bankDecision.statusLabel') }}</dt>
                    <dd :data-comparison-owner-status="movement.status">
                      {{ t(movement.status === 'ACTIVE' ? 'bankDecision.active' : 'bankDecision.voided') }}
                      <small>{{ t('bankDecision.version', { version: movement.version }) }}</small>
                    </dd>
                    <dt>{{ t('bankDecision.originLabel') }}</dt>
                    <dd>{{ t(movement.origin === 'MANUAL' && movement.bank_entry_id
                      ? 'bankDecision.linkedOrigin' : `bankDecision.origin.${movement.origin}`) }}</dd>
                    <template v-if="movement.bank_entry_id">
                      <dt>{{ t('bookYear.source.bank_entry') }}</dt>
                      <dd><code>{{ movement.bank_entry_id }}</code></dd>
                    </template>
                    <template v-if="movement.bank_effect">
                      <dt>{{ t('bankDecision.bankEffect') }}</dt>
                      <dd>{{ t(`bankDecision.effect.${movement.bank_effect}`) }}</dd>
                    </template>
                  </dl>
                  <RouterLink
                    :to="bookVersionLink(comparison.book_year.year, comparison[side].version, '#' + bookOwnerMovementAnchor(change.movement_id))"
                  >{{ t('bookYear.comparison.openSource') }}</RouterLink>
                </template>
                <span v-else>{{ t('bookYear.comparison.sourceAbsent') }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<style scoped>
.snapshots { display: flex; flex-wrap: wrap; gap: 1.2rem 2rem; }
section { margin-block-start: 1.5rem; }
h2 { font-size: 1rem; margin: 0 0 0.5rem; }
dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 0.15rem 0.8rem; margin: 0; }
dd { margin: 0; overflow-wrap: anywhere; }
.fact-periods { margin: 0; padding-inline-start: 1.1rem; }
small { display: block; font-weight: normal; }
code { overflow-wrap: anywhere; }
a { color: inherit; }
.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 0.55rem; border-block-end: 1px solid var(--n-border-color, #ddd); text-align: start; vertical-align: top; }
[data-comparison-amount] { white-space: nowrap; }
</style>
