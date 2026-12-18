<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import type { BookCloseVersionDetail } from '../../api/bookYears'
import BankOwnerMovementFacts from '../../views/bank/BankOwnerMovementFacts.vue'
import {
  bankEntryLink, bankImportLink, bookAccrualSourceAnchor, bookBankEntryAnchor, bookOwnerMovementAnchor,
} from './bookYearNavigation'
import BookYearBankEntryEvidence from './BookYearBankEntryEvidence.vue'
import BookYearDecision from './BookYearDecision.vue'
import BookYearExpenseAttachment from './BookYearExpenseAttachment.vue'
import BookYearTime from './BookYearTime.vue'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import { useVatReconciliationText } from './useVatReconciliationText'

const props = defineProps<{ detail: BookCloseVersionDetail }>()
const { t } = useI18n()
const { vatBasisText, vatReasonText } = useVatReconciliationText()
const captured = computed(() => props.detail.at_close_evidence)
const hasCaptured = computed(() => Object.values(captured.value).some(items => items?.length))
const filingLabels = computed(() => new Map(props.detail.worksheet.rows.map(row => [row.id, row.label])))
const bankLabels = computed(() => new Map(props.detail.coverage.map(account => [account.source_id, account.label])))

function bookLabel(id: string) {
  return filingLabels.value.get(id) ?? t(`incomeTax.balance.rows.${id}`)
}
</script>

<template>
  <section class="evidence" aria-labelledby="at-close-evidence-heading">
    <h2 id="at-close-evidence-heading" tabindex="-1">{{ t('bookYear.evidenceAtClose') }}</h2>
    <p v-if="!hasCaptured">{{ t('bookYear.noEvidenceAtClose') }}</p>

    <details v-if="captured.book_rows.length" :data-captured-evidence="'book-rows'">
      <summary>{{ t('bookYear.bookRowEvidence') }} ({{ captured.book_rows.length }})</summary>
      <ul>
        <li v-for="row in captured.book_rows" :key="`${row.row_id}-${row.position}`">
          <strong>{{ bookLabel(row.row_id) }} · {{ t(`incomeTax.balance.position.${row.position}`) }}</strong>
          <ul>
            <li v-for="(evidence, index) in row.evidence" :key="index" :data-captured-source="evidence.source_id">
              {{ t(evidence.explanation_key) }} ·
              <RouterLink v-if="evidence.bank_import_id" :to="bankImportLink(evidence.bank_import_id)">
                {{ evidence.reference ?? evidence.source_id }}
              </RouterLink>
              <span v-else>{{ vatBasisText(evidence.reference ?? evidence.source_id, evidence.vat_reconciliation_reference) }}</span>
              <span v-if="evidence.effective_on"> · <time :datetime="evidence.effective_on">{{ evidence.effective_on }}</time></span>
              <span v-if="evidence.period_start || evidence.period_end"> · {{ evidence.period_start ?? '—' }} – {{ evidence.period_end ?? '—' }}</span>
              <span v-if="evidence.amount !== null"> · <IncomeTaxAmount :amount="evidence.amount" /></span>
            </li>
          </ul>
        </li>
      </ul>
    </details>

    <details v-if="captured.accrual_sources.length" :data-captured-evidence="'accrual-sources'">
      <summary>{{ t('bookYear.accrualEvidence') }} ({{ captured.accrual_sources.length }})</summary>
      <ul>
        <li
          v-for="source in captured.accrual_sources" :key="source.id"
          :id="bookAccrualSourceAnchor(source.id)" :data-captured-source="source.id" tabindex="-1"
        >
          <strong>{{ source.document_reference ?? source.document_id }}</strong>
          · {{ t(`incomeTax.sourceKind.${source.kind}`) }} · {{ t(`incomeTax.side.${source.side}`) }}
          · <time :datetime="source.recognized_on">{{ source.recognized_on }}</time>
          · {{ source.currency }} <IncomeTaxAmount :amount="source.amount" />
          <small v-if="source.provisional"> · {{ t('incomeTax.sourceEstimate') }}</small>
        </li>
      </ul>
    </details>

    <details v-if="captured.expense_attachments?.length" data-captured-evidence="expense-attachments">
      <summary>{{ t('bookYear.expenseAttachments') }} ({{ captured.expense_attachments.length }})</summary>
      <ul>
        <li v-for="attachment in captured.expense_attachments" :key="attachment.id">
          <BookYearExpenseAttachment :attachment="attachment" :year="detail.book_year.year" :version="detail.metadata.version" />
        </li>
      </ul>
    </details>

    <details v-if="captured.fixed_assets?.length" data-captured-evidence="fixed-assets">
      <summary>{{ t('fixedAssets.registerTitle') }} ({{ captured.fixed_assets.length }})</summary>
      <ul>
        <li v-for="asset in captured.fixed_assets" :key="asset.asset_id" :data-captured-asset="asset.asset_id">
          <RouterLink :to="{ name: 'fixed-asset-register', query: { asset: asset.asset_id, year: detail.book_year.year } }">
            {{ t('fixedAssets.openRegisteredAsset') }} · <code>{{ asset.asset_id }}</code>
          </RouterLink>
          <dl class="revision-fields">
            <dt>{{ t('fixedAssets.sourcePurchase') }}</dt>
            <dd><RouterLink :to="{ name: 'expense-edit', params: { id: asset.acquisition_expense_id } }"><code>{{ asset.acquisition_expense_id }}</code></RouterLink></dd>
            <dt>{{ t('bookYear.assetRegisterVersion') }}</dt>
            <dd>{{ asset.register_version }}</dd>
            <dt>{{ t('bookYear.assetAcquisitionDate') }}</dt>
            <dd><time :datetime="asset.acquisition_on">{{ asset.acquisition_on }}</time></dd>
            <dt>{{ t('bookYear.assetInServiceDate') }}</dt>
            <dd>
              <time v-if="asset.in_service_on" :datetime="asset.in_service_on">{{ asset.in_service_on }}</time>
              <span v-else>{{ t('bookYear.assetPendingInServiceAtClose') }}</span>
            </dd>
            <dt>{{ t('fixedAssets.acquisitionCost') }}</dt>
            <dd>{{ detail.worksheet.currency }} <IncomeTaxAmount :amount="asset.acquisition_cost" /></dd>
            <dt>{{ t('fixedAssets.residualValue') }}</dt>
            <dd>{{ detail.worksheet.currency }} <IncomeTaxAmount :amount="asset.residual_value" /></dd>
            <dt>{{ t('fixedAssets.usefulLifeYears') }}</dt>
            <dd>{{ asset.useful_life_years }}</dd>
            <dt>{{ t('fixedAssets.useType') }}</dt>
            <dd>{{ t(asset.use_type === 'FULL_BUSINESS' ? 'fixedAssets.fullBusiness' : 'fixedAssets.mixedUse') }}</dd>
            <dt>{{ t('bookYear.assetDefaultUse') }}</dt>
            <dd>{{ asset.default_business_percentage }}%</dd>
            <template v-if="asset.annual_use_id">
              <dt>{{ t('bookYear.assetAnnualUseVersion') }}</dt>
              <dd>{{ asset.annual_use_version ?? '—' }} · <code>{{ asset.annual_use_id }}</code></dd>
              <dt>{{ t('bookYear.assetEstimatedUse') }}</dt>
              <dd>{{ asset.estimated_business_percentage === null ? t('bookYear.unknown') : `${asset.estimated_business_percentage}%` }}</dd>
              <dt>{{ t('bookYear.assetActualUse') }}</dt>
              <dd>{{ asset.actual_business_percentage === null ? t('bookYear.unknown') : `${asset.actual_business_percentage}%` }}</dd>
            </template>
          </dl>
        </li>
      </ul>
    </details>

    <details v-if="captured.bank_entries.length" :data-captured-evidence="'bank-entries'">
      <summary>{{ t('bookYear.bankEntryEvidence') }} ({{ captured.bank_entries.length }})</summary>
      <ul>
        <li
          v-for="entry in captured.bank_entries" :key="entry.entry_id"
          :id="bookBankEntryAnchor(entry.entry_id)" :data-captured-source="entry.entry_id" tabindex="-1"
        >
          <BookYearBankEntryEvidence :entry="entry" :account-label="bankLabels.get(entry.source_id) ?? entry.source_id" />
        </li>
      </ul>
    </details>

    <details v-if="captured.owner_movements?.length" :data-captured-evidence="'owner-movements'">
      <summary>{{ t('bankDecision.ownerMovements') }} ({{ captured.owner_movements.length }})</summary>
      <ul>
        <li
          v-for="movement in captured.owner_movements" :key="movement.id"
          :id="bookOwnerMovementAnchor(movement.id)" :data-captured-source="movement.id" tabindex="-1"
        >
          <RouterLink :to="{ name: 'bank-ledger', query: { movement: movement.id } }">
            {{ t('bankDecision.movementId', { id: movement.id }) }}
          </RouterLink>
          · {{ t('bankDecision.version', { version: movement.version }) }}
          <BankOwnerMovementFacts :movement="movement" />
        </li>
      </ul>
    </details>

    <details v-if="captured.book_supplement_revisions.length" :data-captured-evidence="'book-revisions'">
      <summary>{{ t('bookYear.bookSupplementRevisions') }} ({{ captured.book_supplement_revisions.length }})</summary>
      <ul>
        <li v-for="revision in captured.book_supplement_revisions" :key="revision.version">
          <strong>{{ t('bookYear.revisionChange', { before: revision.previous_version, after: revision.version }) }}</strong>
          · <BookYearTime :value="revision.saved_at" />
          · {{ t('bookYear.actor') }} <code>{{ revision.actor_id }}</code>
          <p>{{ vatReasonText(revision.reason, revision.default_vat_reconciliation_reason) }}</p>
          <p>{{ t('incomeTax.basisReference') }} · <code>{{ revision.basis_version }}</code></p>
          <ul>
            <li v-for="change in revision.changes" :key="`${change.row_id}-${change.position}`">
              <strong>{{ bookLabel(change.row_id) }} · {{ t(`incomeTax.balance.position.${change.position}`) }}</strong>
              <dl class="revision-fields">
                <dt>{{ t('bookYear.before') }}</dt>
                <dd><BookYearDecision :decision="change.previous_decision" :vat-reconciliation-basis="change.previous_vat_reconciliation_basis" /></dd>
                <dt>{{ t('bookYear.after') }}</dt>
                <dd><BookYearDecision :decision="change.decision" :vat-reconciliation-basis="change.vat_reconciliation_basis" /></dd>
              </dl>
            </li>
          </ul>
        </li>
      </ul>
    </details>

    <details v-if="captured.allocation_revisions.length" :data-captured-evidence="'allocation-revisions'">
      <summary>{{ t('bookYear.allocationRevisions') }} ({{ captured.allocation_revisions.length }})</summary>
      <ul>
        <li v-for="revision in captured.allocation_revisions" :key="revision.version">
          <strong>{{ t('bookYear.revisionChange', { before: revision.previous_version, after: revision.version }) }}</strong>
          · <BookYearTime :value="revision.saved_at" />
          · {{ t('bookYear.actor') }} <code>{{ revision.actor_id }}</code>
          <p>{{ revision.reason }}</p>
          <p>{{ t('incomeTax.basisReference') }} · <code>{{ revision.basis_version }}</code></p>
          <ul>
            <li v-for="change in revision.changes" :key="change.source.id">
              <strong>{{ change.source.document_reference ?? change.source.document_id }}</strong>
              <dl class="revision-fields">
                <dt>{{ t('bookYear.before') }}</dt>
                <dd>
                  {{ t(`incomeTax.mode.${change.previous_mode}`) }}
                  <ul v-if="change.previous_splits.length">
                    <li v-for="split in change.previous_splits" :key="split.row_id">
                      {{ filingLabels.get(split.row_id) ?? split.row_id }} · <IncomeTaxAmount :amount="split.amount" />
                    </li>
                  </ul>
                </dd>
                <dt>{{ t('bookYear.after') }}</dt>
                <dd>
                  {{ t(`incomeTax.mode.${change.source.allocation_mode}`) }}
                  <ul v-if="change.source.splits.length">
                    <li v-for="split in change.source.splits" :key="split.row_id">
                      {{ filingLabels.get(split.row_id) ?? split.row_id }} · <IncomeTaxAmount :amount="split.amount" />
                    </li>
                  </ul>
                </dd>
              </dl>
            </li>
            <li v-for="change in revision.supplement_changes" :key="change.row_id">
              <strong>{{ filingLabels.get(change.row_id) ?? change.row_id }}</strong>
              <dl class="revision-fields">
                <dt>{{ t('bookYear.before') }}</dt>
                <dd><BookYearDecision :decision="change.previous_decision" /></dd>
                <dt>{{ t('bookYear.after') }}</dt>
                <dd><BookYearDecision :decision="change.decision" /></dd>
              </dl>
            </li>
          </ul>
        </li>
      </ul>
    </details>
  </section>

  <section class="evidence" aria-labelledby="subsequent-evidence-heading">
    <h2 id="subsequent-evidence-heading" tabindex="-1">{{ t('bookYear.subsequentEvidence') }}</h2>
    <p v-if="!detail.subsequent_evidence.length">{{ t('bookYear.noSubsequentEvidence') }}</p>
    <ul v-else>
      <li v-for="item in detail.subsequent_evidence" :key="`${item.kind}-${item.id}`" :data-subsequent-evidence="item.id">
        <BookYearExpenseAttachment
          v-if="item.kind === 'expense_attachment'"
          :attachment="item"
          :year="detail.book_year.year"
          :version="detail.metadata.version"
        />
        <template v-else-if="item.kind === 'vat_classification'">
          <strong>{{ t('bookYear.laterKind.vat_classification') }}</strong>
          <div><BookYearTime :value="item.added_at" /> · {{ t('bookYear.actor') }} <code>{{ item.actor_id }}</code></div>
          <p v-if="item.reason">{{ item.reason }}</p>
          <p v-if="item.reference">{{ t('bankDecision.vat.reference') }} · {{ item.reference }}</p>
          <RouterLink :to="bankEntryLink(item.entry_id, null, detail.book_year.year)">{{ t('bookYear.openEntry') }}</RouterLink>
          <span> · {{ t('bookYear.classificationRevision', { version: item.classification_version }) }}</span>
        </template>
        <template v-else>
          <strong>{{ item.reference }}</strong> · {{ t(`bookYear.laterKind.${item.kind}`) }}
          <div><BookYearTime :value="item.added_at" /> · {{ t('bookYear.actor') }} <code>{{ item.actor_id }}</code></div>
          <p>{{ item.reason }}</p>
          <RouterLink v-if="item.import_id" :to="bankImportLink(item.import_id)">{{ t('bookYear.openImport') }}</RouterLink>
          <span v-if="item.import_revision != null"> · {{ t('bookYear.importRevision', { version: item.import_revision }) }}</span>
          <RouterLink v-if="item.entry_id" :to="bankEntryLink(item.entry_id)">{{ t('bookYear.openEntry') }}</RouterLink>
          <span v-if="item.link_revision != null"> · {{ t('bookYear.linkRevision', { version: item.link_revision }) }}</span>
        </template>
      </li>
    </ul>
  </section>
</template>

<style scoped>
h2 { margin: 0 0 0.6rem; }
details { border-block-start: 1px solid var(--n-border-color, #ddd); }
summary { padding-block: 0.45rem; cursor: pointer; }
ul { padding-inline-start: 1.4rem; }
li { margin-block: 0.4rem; }
li p { margin-block: 0.25rem; overflow-wrap: anywhere; }
.revision-fields { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 0.15rem 0.8rem; }
dd { margin: 0; }
a { color: inherit; margin-inline-end: 0.35rem; }
code { overflow-wrap: anywhere; }
</style>
