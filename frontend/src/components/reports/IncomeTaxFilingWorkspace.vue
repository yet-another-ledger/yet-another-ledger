<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'
import { NAlert, NButton, NCard, NForm, NFormItem, NInput, NSelect } from 'naive-ui'
import { ApiError } from '../../api/http'
import {
  fetchFilingRevision, fetchFilingWorkspace, filingError, previewFiling, saveFiling,
  type FilingDecision, type FilingEdit, type FilingErrorDetail, type FilingPreview, type FilingPreviewCommand,
  type FilingRevisionDetail, type FilingRow, type FilingWorkspace,
} from '../../api/incomeTax'
import { worksheetDecimalPattern } from '../../composables/useIncomeTaxWorksheetEdit'
import { filingRevisionLink } from './bookYearNavigation'
import IncomeTaxAmount from './IncomeTaxAmount.vue'
import IncomeTaxFilingAudit from './IncomeTaxFilingAudit.vue'
import IncomeTaxFilingBasis from './IncomeTaxFilingBasis.vue'
import IncomeTaxFilingDecision from './IncomeTaxFilingDecision.vue'
import IncomeTaxFilingPreviousClosed from './IncomeTaxFilingPreviousClosed.vue'
import IncomeTaxFilingProjection from './IncomeTaxFilingProjection.vue'

type DraftValue = {
  kind: FilingDecision['kind'] | 'unknown'
  amount: string
  applicability_basis: string
  source_reference: string
  applicability_source_reference: string
  note: string
}
type FormField = Exclude<keyof DraftValue, 'kind'>
type LocalError = 'previewFailed' | 'saveFailed' | 'reloadFailed' | 'referenceFailed' | 'invalidForm'

const props = defineProps<{ initial: FilingWorkspace }>()
const { t } = useI18n()
const workspace = ref(props.initial)
const reference = ref<FilingRevisionDetail | null>(null)
const editing = ref(false)
const forms = ref<Record<string, DraftValue>>({})
const retained = ref<Record<string, { label: string; language?: string; value: DraftValue }>>({})
const reason = ref('')
const busy = ref<'preview' | 'save' | 'reload' | null>(null)
const stale = ref(false)
const refreshed = ref(false)
const savedVersion = ref<number | null>(null)
const needsRefresh = ref(false)
const failure = ref<FilingErrorDetail | null>(null)
const error = ref<LocalError | FilingErrorDetail['code'] | null>(null)
const review = ref<{ command: FilingPreviewCommand; result: FilingPreview } | null>(null)
const editHeading = ref<HTMLElement | null>(null)
const reviewHeading = ref<HTMLElement | null>(null)
const editTrigger = ref<{ $el: HTMLElement } | null>(null)
const errorNotice = ref<HTMLElement | null>(null)
const savedNotice = ref<HTMLElement | null>(null)
const year = computed(() => workspace.value.basis.book_year.year)
const labelLanguage = computed(() => workspace.value.basis.edition?.country_code === 'NL' ? 'nl' : undefined)
const referenceLanguage = computed(() => reference.value?.basis.edition?.country_code === 'NL' ? 'nl' : undefined)
const carryInputs = computed(() => {
  const prior = reference.value
  const inputs = prior && sameEdition(prior.basis, workspace.value.basis) ? prior.after_inputs : []
  return new Map(inputs.map(input => [input.row_id, input.decision]))
})
const rows = computed(() => workspace.value.projection.rows.filter(row => row.can_edit))
const labels = computed(() => new Map(workspace.value.projection.rows.map(row => [row.id, row.label])))
const canReattest = computed(() => workspace.value.state === 'revision_required' || workspace.value.state === 'pending_basis_review')
const canReviewCarriedDraft = computed(() => workspace.value.state === 'draft' && workspace.value.applied_version === null
  && rows.value.some(row => carryInputs.value.has(row.id)))
const availability = computed(() => {
  const { worksheet } = workspace.value
  if (worksheet.availability !== 'supported') return worksheet.availability_key
  if (['mixed_currency', 'unsupported_currency', 'unknown_currency'].includes(worksheet.accounting_basis)) {
    return `incomeTax.accountingCurrency.${worksheet.accounting_basis}`
  }
  return null
})
const draftEdits = computed(() => rows.value.flatMap(row => {
  if (!(row.id in forms.value)) return []
  const draft = decisionFor(formFor(row))
  const baseline = decisionFor(fromDecision(currentDecision(row)))
  return JSON.stringify(draft) === JSON.stringify(baseline) ? [] : [{ row_id: row.id, decision: draft }]
}))
const validEdits = computed(() => draftEdits.value.every(({ decision }) => {
  if (!decision) return true
  return !!decision.applicability_basis && !!decision.source_reference
    && (decision.kind !== 'amount' || worksheetDecimalPattern.test(decision.amount))
}))
const canPreview = computed(() => !busy.value && !stale.value && workspace.value.state !== 'unavailable'
  && validEdits.value && (draftEdits.value.length > 0 || canReattest.value || canReviewCarriedDraft.value))
const fields: FormField[] = ['amount', 'applicability_basis', 'source_reference', 'applicability_source_reference', 'note']

function fromDecision(decision: FilingDecision | null): DraftValue {
  return {
    kind: decision?.kind ?? 'unknown',
    amount: decision?.kind === 'amount' ? decision.amount : '',
    applicability_basis: decision?.applicability_basis ?? '',
    source_reference: decision?.source_reference ?? '',
    applicability_source_reference: decision?.kind === 'amount' ? decision.applicability_source_reference ?? '' : '',
    note: decision?.note ?? '',
  }
}

function decisionFor(draft: DraftValue): FilingEdit['decision'] {
  if (draft.kind === 'unknown') return null
  const evidence = {
    applicability_basis: draft.applicability_basis.trim(),
    source_reference: draft.source_reference.trim(),
    note: draft.note.trim() || null,
  }
  if (draft.kind === 'amount') {
    return {
      kind: 'amount',
      amount: draft.amount.trim(),
      ...evidence,
      applicability_source_reference: draft.applicability_source_reference.trim() || null,
    }
  }
  return { kind: draft.kind, ...evidence }
}

function formFor(row: FilingRow) {
  return forms.value[row.id] ?? fromDecision(currentDecision(row))
}

function currentDecision(row: FilingRow) {
  return row.decision ?? carryInputs.value.get(row.id) ?? null
}

function sameEdition(left: FilingWorkspace['basis'], right: FilingWorkspace['basis']) {
  const edition = left.edition
  const next = right.edition
  return edition && next && edition.country_code === next.country_code && edition.year === next.year && edition.version === next.version
}

async function loadReference(current: FilingWorkspace) {
  const previous = current.reference_revision
  if (!previous || current.state === 'unavailable') return null
  return fetchFilingRevision(current.basis.book_year.year, previous.version)
}

function decisionOptions(row: FilingRow) {
  return (['unknown', 'amount', 'applicable', 'not_applicable'] as const).map(value => ({
    value,
    label: t(`incomeTax.filing.decisionKind.${value}`),
    disabled: value === 'not_applicable' && row.applicability === 'always',
  }))
}

function fieldLabel(key: FormField, kind: DraftValue['kind']) {
  if (key === 'source_reference' && kind === 'amount') return t('incomeTax.filing.amountSource')
  return t(`incomeTax.filing.formField.${key}`)
}

function update<K extends keyof DraftValue>(row: FilingRow, field: K, value: DraftValue[K]) {
  forms.value[row.id] = { ...formFor(row), [field]: value }
  review.value = null
  if (!stale.value) clearError()
}

function clearError() {
  error.value = null
  failure.value = null
}

async function startEdit() {
  if (busy.value) return
  savedVersion.value = null
  busy.value = 'reload'
  clearError()
  try {
    reference.value = await loadReference(workspace.value)
    editing.value = true
    await nextTick()
    editHeading.value?.focus()
  } catch {
    error.value = 'referenceFailed'
  } finally {
    busy.value = null
  }
}

async function cancelEdit() {
  editing.value = false
  forms.value = {}
  retained.value = {}
  reason.value = ''
  review.value = null
  refreshed.value = false
  if (!stale.value) clearError()
  await nextTick()
  editTrigger.value?.$el.focus()
}

async function rejected(cause: unknown, fallback: 'previewFailed' | 'saveFailed') {
  failure.value = filingError(cause)
  const code = failure.value?.code
  if (cause instanceof ApiError && (cause.status === 409 || code === 'edition_unavailable' || code === 'accounting_basis_unavailable')) {
    stale.value = true
    refreshed.value = false
    review.value = null
  }
  if (cause instanceof ApiError && (cause.status === 400 || cause.status === 422)) review.value = null
  error.value = code ?? (cause instanceof ApiError && cause.status === 422 ? 'invalidForm' : fallback)
  await nextTick()
  errorNotice.value?.focus()
}

async function preview() {
  if (!canPreview.value) return
  const command: FilingPreviewCommand = {
    mode: workspace.value.basis.work_state === 'open' ? 'draft' : 'revise',
    expected_version: workspace.value.current_version,
    expected_basis: workspace.value.basis.basis_version,
    edits: draftEdits.value,
  }
  review.value = null
  busy.value = 'preview'
  clearError()
  try {
    review.value = { command, result: await previewFiling(year.value, command) }
    await nextTick()
    reviewHeading.value?.focus()
  } catch (cause) {
    await rejected(cause, 'previewFailed')
  } finally {
    busy.value = null
  }
}

async function save() {
  const currentReview = review.value
  const text = reason.value.trim()
  if (!currentReview || !text || busy.value || stale.value) return
  busy.value = 'save'
  clearError()
  try {
    const saved = await saveFiling(year.value, {
      ...currentReview.command, preview_token: currentReview.result.preview_token, reason: text,
    })
    await cancelEdit()
    savedVersion.value = saved.version
    needsRefresh.value = true
    await loadCurrent()
    await nextTick()
    savedNotice.value?.focus()
  } catch (cause) {
    await rejected(cause, 'saveFailed')
  } finally {
    busy.value = null
  }
}

async function reload() {
  if (busy.value) return
  busy.value = 'reload'
  await loadCurrent()
  busy.value = null
}

async function loadCurrent() {
  try {
    const current = await fetchFilingWorkspace(year.value)
    const updatedReference = editing.value ? await loadReference(current) : null
    const compatible = current.state !== 'unavailable' && workspace.value.basis.book_year.id === current.basis.book_year.id
      && sameEdition(workspace.value.basis, current.basis)
    const editable = new Set(current.projection.rows.filter(row => row.can_edit).map(row => row.id))
    for (const [id, value] of Object.entries(forms.value)) {
      if (compatible && editable.has(id)) continue
      retained.value[id] = { label: labels.value.get(id) ?? id, language: labelLanguage.value, value }
      delete forms.value[id]
    }
    workspace.value = current
    reference.value = updatedReference
    stale.value = false
    needsRefresh.value = false
    refreshed.value = editing.value
    clearError()
    review.value = null
  } catch {
    error.value = 'reloadFailed'
  }
}
</script>

<template>
  <section class="workspace" :data-filing-state="workspace.state">
    <section aria-labelledby="filing-current-basis-heading">
      <h2 id="filing-current-basis-heading">{{ t('incomeTax.filing.currentBasis') }}</h2>
      <IncomeTaxFilingBasis :basis="workspace.basis" />
      <NAlert v-if="availability" type="info" role="status" data-filing-availability>
        {{ t(availability, { country: workspace.worksheet.country_code, year, currency: workspace.worksheet.currency }) }}
        <div v-if="workspace.worksheet.available_years.length && workspace.worksheet.availability === 'unavailable_year'">
          {{ t('incomeTax.availableYears') }}
          <RouterLink v-for="publishedYear in workspace.worksheet.available_years" :key="publishedYear"
            :to="{ name: 'report-income-tax-filing', params: { year: publishedYear } }">
            {{ publishedYear }}
          </RouterLink>
        </div>
      </NAlert>
      <p v-else role="status">{{ t(`incomeTax.filing.state.${workspace.state}`) }}</p>
      <p v-if="workspace.applied_version !== null">
        <RouterLink :to="filingRevisionLink(year, workspace.applied_version)">
          {{ t('incomeTax.filing.version', { version: workspace.applied_version }) }}
        </RouterLink>
      </p>
    </section>

    <section v-if="workspace.reference_revision" class="reference" aria-labelledby="filing-reference-heading" data-filing-reference>
      <h2 id="filing-reference-heading">
        {{ t(workspace.previous_closed_revision ? 'incomeTax.filing.latestDraft' : 'incomeTax.filing.reference') }}
      </h2>
      <p>{{ t('incomeTax.filing.referenceHint') }}</p>
      <RouterLink :to="filingRevisionLink(year, workspace.reference_revision.version)">
        {{ t('incomeTax.filing.version', { version: workspace.reference_revision.version }) }}
      </RouterLink>
      <IncomeTaxFilingBasis :basis="workspace.reference_revision.basis" compact />
    </section>
    <IncomeTaxFilingPreviousClosed v-if="workspace.previous_closed_revision" :revision="workspace.previous_closed_revision"
      heading="h2" class="reference" />

    <div v-if="savedVersion !== null" ref="savedNotice" role="status" tabindex="-1" data-filing-saved>
      {{ t('incomeTax.filing.saved') }}
      <RouterLink :to="filingRevisionLink(year, savedVersion)">{{ t('incomeTax.filing.version', { version: savedVersion }) }}</RouterLink>
    </div>

    <div v-if="error" ref="errorNotice" tabindex="-1" data-filing-error>
      <NAlert type="error" role="alert">
        {{ t(`incomeTax.filing.error.${error}`) }}
        <p v-if="stale && failure" data-filing-current-version>
          {{ t('incomeTax.filing.currentVersion', { version: failure.current_version }) }}
        </p>
        <IncomeTaxFilingBasis v-if="stale && failure?.current_basis" :basis="failure.current_basis" compact />
        <ul v-if="failure?.issues.length">
          <li v-for="(issue, index) in failure.issues" :key="index">
            <span v-if="issue.row_id" :lang="labelLanguage">{{ labels.get(issue.row_id) ?? issue.row_id }} · </span>
            {{ t(`incomeTax.filing.issue.${issue.code}`) }}
          </li>
        </ul>
        <NButton v-if="stale || needsRefresh" size="small" :loading="busy === 'reload'" :disabled="!!busy"
          data-filing-action="reload" @click="reload">
          {{ t('incomeTax.filing.reload') }}
        </NButton>
      </NAlert>
    </div>

    <div v-if="!editing && !stale && !needsRefresh && workspace.state !== 'unavailable'">
      <NButton ref="editTrigger" type="primary" data-filing-action="edit" :disabled="!!busy" @click="startEdit">
        {{ t(workspace.basis.work_state === 'open' ? 'incomeTax.filing.editDraft' : 'incomeTax.filing.revise') }}
      </NButton>
    </div>

    <NCard v-if="editing" tag="section" size="small" class="editor" aria-labelledby="filing-editor-heading">
      <h2 id="filing-editor-heading" ref="editHeading" tabindex="-1">
        {{ t(workspace.basis.work_state === 'open' ? 'incomeTax.filing.editDraft' : 'incomeTax.filing.revise') }}
      </h2>
      <p v-if="canReattest">{{ t('incomeTax.filing.reattestHint') }}</p>
      <p v-if="carryInputs.size" data-filing-carried-inputs>{{ t('incomeTax.filing.carriedInputs') }}</p>
      <p v-if="refreshed" role="status" data-filing-reloaded>
        {{ t('incomeTax.filing.reloaded', { version: workspace.current_version }) }}
      </p>
      <section v-if="Object.keys(retained).length" aria-labelledby="retained-filing-heading" data-filing-retained>
        <h3 id="retained-filing-heading">{{ t('incomeTax.filing.retainedTitle') }}</h3>
        <p>{{ t('incomeTax.filing.retainedHint') }}</p>
        <dl v-for="[id, item] in Object.entries(retained)" :key="id" class="retained-row">
          <dt :lang="item.language">{{ item.label }}</dt>
          <dd>{{ t(`incomeTax.filing.decisionKind.${item.value.kind}`) }}</dd>
          <template v-for="field in fields" :key="field">
            <dt v-if="item.value[field]">{{ fieldLabel(field, item.value.kind) }}</dt>
            <dd v-if="item.value[field]">{{ item.value[field] }}</dd>
          </template>
        </dl>
      </section>

      <NForm class="editor-form" :disabled="!!busy || stale" @submit.prevent="preview">
        <fieldset v-for="row in rows" :key="row.id" :data-filing-edit-row="row.id" :disabled="!!busy || stale">
          <legend :lang="labelLanguage">{{ row.label }}</legend>
          <div v-if="refreshed && forms[row.id]" class="current-input">
            <strong>{{ t('incomeTax.filing.currentDecision') }}</strong>
            <IncomeTaxFilingDecision :decision="currentDecision(row)" />
          </div>
          <div class="fields">
            <NFormItem :label="t('incomeTax.filing.decision')" :show-feedback="false">
              <NSelect :value="formFor(row).kind" data-filing-field="decision" :options="decisionOptions(row)"
                :aria-label="t('incomeTax.filing.decision')" role="group"
                @update:value="update(row, 'kind', $event as DraftValue['kind'])" />
            </NFormItem>
            <template v-if="formFor(row).kind !== 'unknown'">
              <NFormItem v-if="formFor(row).kind === 'amount'" :label="t('incomeTax.filing.amount')"
                :label-props="{ for: `filing-amount-${row.id}` }" required>
                <NInput :value="formFor(row).amount" :maxlength="19" data-filing-field="amount"
                  :input-props="{ id: `filing-amount-${row.id}`, inputmode: 'decimal', required: true,
                    'aria-describedby': `filing-amount-hint-${row.id}` }"
                  @update:value="update(row, 'amount', $event)" />
                <template #feedback>
                  <span :id="`filing-amount-hint-${row.id}`">
                    {{ t(row.sign === 'signed' ? 'incomeTax.amountHint' : 'incomeTax.filing.unsignedAmountHint') }}
                    {{ t('incomeTax.supplement.zeroHint') }}
                  </span>
                </template>
              </NFormItem>
              <NFormItem v-for="field in (['applicability_basis', 'source_reference'] as const)" :key="field"
                :label="fieldLabel(field, formFor(row).kind)" :label-props="{ for: `filing-${field}-${row.id}` }" :show-feedback="false" required>
                <NInput :value="formFor(row)[field]" :maxlength="4000" :data-filing-field="field"
                  :input-props="{ id: `filing-${field}-${row.id}`, required: true }"
                  @update:value="update(row, field, $event)" />
              </NFormItem>
              <NFormItem v-if="formFor(row).kind === 'amount'" :label="t('incomeTax.filing.optionalApplicabilitySource')"
                :label-props="{ for: `filing-applicability-source-${row.id}` }" :show-feedback="false">
                <NInput :value="formFor(row).applicability_source_reference" :maxlength="4000" data-filing-field="applicability_source_reference"
                  :input-props="{ id: `filing-applicability-source-${row.id}` }"
                  @update:value="update(row, 'applicability_source_reference', $event)" />
              </NFormItem>
              <NFormItem :label="t('incomeTax.filing.optionalNote')" :label-props="{ for: `filing-note-${row.id}` }" :show-feedback="false">
                <NInput :value="formFor(row).note" type="textarea" :rows="2" :maxlength="4000" data-filing-field="note"
                  :input-props="{ id: `filing-note-${row.id}` }" @update:value="update(row, 'note', $event)" />
              </NFormItem>
            </template>
          </div>
        </fieldset>
        <div class="actions">
          <NButton v-if="workspace.state !== 'unavailable'" attr-type="submit" type="primary" data-filing-action="preview"
            :loading="busy === 'preview'" :disabled="!canPreview">
            {{ t('incomeTax.filing.preview') }}
          </NButton>
          <NButton :disabled="!!busy" @click="cancelEdit">{{ t('incomeTax.cancelEdit') }}</NButton>
        </div>
      </NForm>

      <section v-if="review" aria-labelledby="filing-preview-heading" class="review" data-filing-preview>
        <h3 id="filing-preview-heading" ref="reviewHeading" tabindex="-1">{{ t('incomeTax.filing.previewTitle') }}</h3>
        <div class="basis-comparison">
          <IncomeTaxFilingPreviousClosed v-if="review.result.previous_closed_revision"
            :revision="review.result.previous_closed_revision" heading="h4" />
          <div v-if="review.result.previous_basis" data-filing-previous-basis>
            <h4>{{ t(review.result.previous_closed_revision ? 'incomeTax.filing.precedingDraftBasis' : 'incomeTax.filing.previousBasis') }}</h4>
            <RouterLink v-if="review.result.previous_closed_revision" :to="filingRevisionLink(year, review.result.expected_version)">
              {{ t('incomeTax.filing.version', { version: review.result.expected_version }) }}
            </RouterLink>
            <IncomeTaxFilingBasis :basis="review.result.previous_basis" />
          </div>
          <div data-filing-proposed-basis>
            <h4>{{ t('incomeTax.filing.proposedBasis') }}</h4>
            <IncomeTaxFilingBasis :basis="review.result.basis" />
          </div>
        </div>
        <IncomeTaxFilingAudit :changes="review.result.changes" :inputs="review.result.candidate_inputs"
          :rows="review.result.projection.rows" :label-language="labelLanguage"
          :previous-rows="reference?.projection.rows" :previous-label-language="referenceLanguage" />
        <p>
          {{ t('incomeTax.filing.indicativeProfit') }}
          <IncomeTaxAmount :amount="review.result.projection.totals.indicative_fiscal_profit" copyable />
        </p>
        <NForm class="actions save-form" :disabled="!!busy || stale" @submit.prevent="save">
          <NFormItem :label="t('incomeTax.reason')" :label-props="{ for: 'filing-save-reason' }" :show-feedback="false" required>
            <NInput v-model:value="reason" type="textarea" :rows="2" :maxlength="4000" data-filing-field="reason"
              :input-props="{ id: 'filing-save-reason', required: true }" />
          </NFormItem>
          <NButton attr-type="submit" type="primary" data-filing-action="save" :loading="busy === 'save'"
            :disabled="!!busy || stale || !reason.trim()">
            {{ t(workspace.basis.work_state === 'open' ? 'incomeTax.filing.saveDraft' : 'incomeTax.filing.saveRevision') }}
          </NButton>
        </NForm>
      </section>
    </NCard>

    <IncomeTaxFilingProjection v-if="workspace.state !== 'unavailable' || workspace.projection.rows.length"
      :projection="workspace.projection" :label-language="labelLanguage" />
  </section>
</template>

<style scoped>
.workspace, .editor :deep(> .n-card__content), .editor-form { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1rem; }
h2, h3, h4, p { margin-block: 0 0.4rem; }
h2 { font-size: 1.15rem; }
h3 { font-size: 1.05rem; }
a { color: inherit; }
.reference, .review { border: 1px solid var(--n-border-color, #bbb); border-radius: 0.4rem; padding: 0.75rem; }
fieldset { min-width: 0; border: 1px solid var(--n-border-color, #bbb); border-radius: 0.35rem; padding: 0.55rem 0.65rem; }
legend { font-weight: 650; }
.fields, .basis-comparison { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr)); gap: 0.45rem 0.8rem; }
.actions { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 0.5rem; }
.save-form .n-form-item { width: min(28rem, 100%); }
.current-input, .retained-row { margin-block: 0 0.45rem; }
.retained-row dd { margin-inline-start: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.retained-row dt { font-weight: 650; }
</style>
