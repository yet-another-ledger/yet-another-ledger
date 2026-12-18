<script setup lang="ts">
import type { LinkedPostingIssues } from './bankImportDiagnostics'
import { useI18n } from 'vue-i18n'
import { NButton, NCard } from 'naive-ui'
import type {
  BankCandidate, BankEvidenceLocation, BankImportPreview, BankReviewDiagnostic, BankStatementGroup,
} from '../../api/bank'
import BankCamtBalanceEvidence from './BankCamtBalanceEvidence.vue'
import BankCamtEntryEvidence from './BankCamtEntryEvidence.vue'
import BankImportDateObservations from './BankImportDateObservations.vue'
import BankImportDiagnostics from './BankImportDiagnostics.vue'
import BankPdfPrintedFields from './BankPdfPrintedFields.vue'
import { candidateFields, statementFields } from './bankImportRevision'

defineProps<{
  preview: BankImportPreview
  sourceName: (id: string | null) => string
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
  showRevision?: boolean
  revisionDisabled?: boolean
  sourceDisabled?: boolean
  postingIssues?: LinkedPostingIssues
  canResolve?: (diagnostic: BankReviewDiagnostic) => boolean
}>()
const emit = defineEmits<{
  edit: [statement: BankStatementGroup, candidate?: BankCandidate]
  original: [page: number]
  resolve: [diagnostic: BankReviewDiagnostic, origin: HTMLElement | null]
}>()
const { t } = useI18n()
const camtCandidateFields = candidateFields.filter(key => key !== 'amount')
</script>

<template>
  <BankImportDiagnostics :diagnostics="preview.diagnostics" :evidence-location="evidenceLocation"
    :posting-issues="postingIssues" :can-resolve="canResolve" :disabled="revisionDisabled" :source-disabled="sourceDisabled"
    @resolve="(diagnostic, origin) => emit('resolve', diagnostic, origin)" />
  <p v-if="!preview.statements.length">
    {{ t(preview.file.format === 'CAMT' && preview.status !== 'PENDING_EXTRACTION' && preview.diagnostics.length
      ? 'bankImport.camt.noStatements' : 'bankImport.noStatements') }}
  </p>
  <n-card
    v-for="(statement, index) in preview.statements"
    :key="statement.id"
    :data-statement-id="statement.id"
    size="small"
  >
    <template #header>
      <h2 :id="`bank-import-statement-${statement.id}`" class="import-statement-title" tabindex="-1">
        {{ (statement.camt && statement.account_identifier) || t('bankImport.statement', { number: index + 1 }) }}
      </h2>
    </template>
    <dl class="import-facts">
      <div v-for="key in statementFields" :key="key">
        <dt>{{ t(`bankImport.field.${key}`) }}</dt>
        <dd>{{ key === 'source_id' ? sourceName(statement[key]) : showValue(statement[key]) }}</dd>
      </div>
      <div v-if="!statement.camt || !statement.account_identifier">
        <dt>{{ t('bankImport.accountIdentifier') }}</dt><dd>{{ showValue(statement.account_identifier) }}</dd>
      </div>
      <div>
        <dt>{{ t('bankImport.currency') }}</dt><dd>{{ showValue(statement.currency) }}</dd>
      </div>
      <div>
        <dt>{{ t('bankImport.completenessLabel') }}</dt>
        <dd>{{ t(`bankImport.completeness.${statement.completeness}`) }}</dd>
      </div>
      <div>
        <dt>{{ t('bankImport.originalLocation') }}</dt>
        <dd>
          <n-button
            v-if="preview.file.format === 'PDF' && statement.source_location?.page != null"
            text
            @click="emit('original', statement.source_location.page)"
          >
            {{ evidenceLocation(statement.source_location) }}
          </n-button>
          <template v-else>{{ evidenceLocation(statement.source_location) }}</template>
        </dd>
      </div>
      <template v-if="statement.csv">
        <div>
          <dt>{{ t('bankImport.csv.interpretation') }}</dt>
          <dd>{{ t(statement.csv.mapping_confirmed ? 'bankImport.csv.confirmed' : 'bankImport.csv.unconfirmed') }}</dd>
        </div>
        <div v-if="statement.csv.mapping_source_id && statement.csv.mapping_version !== null">
          <dt>{{ t('bankImport.csv.approvedMapping') }}</dt>
          <dd>{{ sourceName(statement.csv.mapping_source_id) }} · {{ t('bankImport.csv.mappingVersion', { version: statement.csv.mapping_version }) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.csv.resolvedOrder') }}</dt>
          <dd>{{ statement.csv.resolved_order ? t(`bankImport.csv.order.${statement.csv.resolved_order}`) : showValue(null) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.csv.runningBalances') }}</dt>
          <dd>{{ t(`bankImport.csv.balance.${statement.csv.balance_check ?? 'UNVERIFIED'}`) }}</dd>
        </div>
      </template>
      <template v-if="statement.camt">
        <div>
          <dt>{{ t('bankImport.camt.version') }}</dt><dd>{{ statement.camt.version }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.camt.statementReference') }}</dt>
          <dd>{{ statement.camt.statement_reference ?? t('bankImport.camt.notReported') }}</dd>
        </div>
        <div>
          <dt>{{ t(statement.extraction_complete === false ? 'bankImport.camt.partialMovement' : 'bankImport.camt.bookedMovement') }}</dt>
          <dd>{{ showValue(statement.camt.booked_movement) }}</dd>
        </div>
        <div>
          <dt>{{ t('bankImport.camt.balanceCheckLabel') }}</dt>
          <dd>{{ t(`bankImport.camt.balanceCheck.${statement.camt.balance_check}`) }}</dd>
        </div>
      </template>
    </dl>
    <n-button v-if="showRevision" size="small" :disabled="revisionDisabled" @click="emit('edit', statement)">
      {{ t('bankImport.editStatement') }}
    </n-button>
    <BankImportDiagnostics :diagnostics="statement.diagnostics" :currency="statement.currency" :evidence-location="evidenceLocation"
      :posting-issues="postingIssues" :can-resolve="canResolve" :disabled="revisionDisabled" :source-disabled="sourceDisabled"
      @resolve="(diagnostic, origin) => emit('resolve', diagnostic, origin)" />
    <BankCamtBalanceEvidence
      v-if="statement.camt"
      :statement="statement.camt"
      :evidence-location="evidenceLocation"
    />
    <h3>{{ t(statement.camt ? 'bankImport.camt.bookedEntries' : 'bankImport.candidates') }}</h3>
    <p v-if="!statement.candidates.length">
      {{ statement.camt
        ? t(statement.extraction_complete ? 'bankImport.camt.noBookedEntries' : 'bankImport.camt.noExtractedEntries')
        : t('bankImport.noCandidates') }}
    </p>
    <div v-else class="import-list">
      <details
        v-for="candidate in statement.candidates"
        :key="candidate.id"
        class="import-candidate"
        :data-candidate-id="candidate.id"
      >
        <summary>
          {{ candidate.camt ? showValue(candidate.booking_date) : evidenceLocation(candidate.source_location) }} ·
          {{ showValue(candidate.amount) }}
          <span v-if="candidate.camt?.currency && candidate.amount !== null">{{ candidate.camt.currency }}</span>
          <span v-if="candidate.csv?.currency && candidate.amount !== null">{{ candidate.csv.currency }}</span>
        </summary>
        <dl class="import-facts">
          <div v-for="key in candidate.camt ? camtCandidateFields : candidateFields" :key="key" :data-field="key">
            <dt>{{ t(`bankImport.field.${key}`) }}</dt>
            <dd>{{ showValue(candidate[key]) }}</dd>
          </div>
          <div v-if="candidate.camt || (preview.file.format === 'PDF' && candidate.source_location.page != null)">
            <dt>{{ t('bankImport.originalLocation') }}</dt>
            <dd>
              <n-button
                v-if="preview.file.format === 'PDF' && candidate.source_location.page != null"
                text
                @click="emit('original', candidate.source_location.page)"
              >
                {{ evidenceLocation(candidate.source_location) }}
              </n-button>
              <template v-else>{{ evidenceLocation(candidate.source_location) }}</template>
            </dd>
          </div>
        </dl>
        <BankPdfPrintedFields v-if="candidate.pdf" :printed="candidate.pdf" :show-value="showValue" />
        <BankImportDateObservations
          :observations="candidate.date_observations"
          :evidence-location="evidenceLocation"
          :show-value="showValue"
        />
        <template v-if="candidate.csv">
          <dl class="import-facts">
            <div>
              <dt>{{ t('bankImport.currency') }}</dt><dd>{{ showValue(candidate.csv.currency) }}</dd>
            </div>
            <div>
              <dt>{{ t('bankImport.csv.directionLabel') }}</dt>
              <dd>{{ candidate.csv.direction ? t(`bankImport.csv.direction.${candidate.csv.direction}`) : showValue(null) }}</dd>
            </div>
          </dl>
          <details class="import-csv-original">
            <summary>{{ t('bankImport.csv.originalCells') }}</summary>
            <dl class="import-facts">
              <div v-for="(value, header) in candidate.csv.fields" :key="header">
                <dt>{{ header }}</dt><dd>{{ value === '' ? t('bankImport.csv.emptyCell') : value }}</dd>
              </div>
            </dl>
          </details>
        </template>
        <BankCamtEntryEvidence
          v-if="candidate.camt"
          :entry="candidate.camt"
          :evidence-location="evidenceLocation"
          :show-value="showValue"
        />
        <n-button
          v-if="showRevision"
          size="small"
          :disabled="revisionDisabled"
          @click="emit('edit', statement, candidate)"
        >
          {{ t('bankImport.editCandidate') }}
        </n-button>
      </details>
    </div>
  </n-card>
</template>

<style scoped src="./bankImport.css"></style>
<style scoped>
.import-statement-title {
  font: inherit;
  margin: 0;
  overflow-wrap: anywhere;
}
.import-csv-original {
  margin-block: 0.75rem;
}
</style>
