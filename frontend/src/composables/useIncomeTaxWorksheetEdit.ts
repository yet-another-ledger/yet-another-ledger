import { computed, nextTick, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../api/bookYears'
import { ApiError } from '../api/http'
import {
  fetchIncomeTaxWorksheet,
  incomeTaxAllocationError,
  previewIncomeTaxAllocation,
  saveIncomeTaxAllocation,
  type AnnualIncomeTaxWorksheet,
  type IncomeTaxAllocationCommand,
  type IncomeTaxAllocationErrorCode,
  type IncomeTaxAllocationIssue,
  type IncomeTaxWorksheet,
} from '../api/incomeTax'

export const worksheetDecimalPattern = /^-?(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,2})?$/

export function useIncomeTaxWorksheetEdit(
  current: () => IncomeTaxWorksheet,
  callbacks: {
    refreshed: (worksheet: AnnualIncomeTaxWorksheet) => void
    saved: (worksheet: IncomeTaxWorksheet) => void
    focusPreview: () => void
  },
) {
  const { te } = useI18n()
  const originalEdition = current().edition
  const busy = ref<'preview' | 'save' | 'reload' | null>(null)
  const stale = ref(false)
  const refreshed = ref(false)
  const error = ref<IncomeTaxAllocationErrorCode | 'previewFailed' | 'saveFailed' | 'reloadFailed' | 'invalidForm' | null>(null)
  const closedYearConflict = ref<ClosedBookYearConflict | null>(null)
  const issues = ref<IncomeTaxAllocationIssue[]>([])
  const projection = ref<IncomeTaxWorksheet | null>(null)
  const reviewedCommand = ref<IncomeTaxAllocationCommand | null>(null)
  const compatibleEdition = computed(() => {
    const edition = current().edition
    return edition && originalEdition
      && edition.country_code === originalEdition.country_code
      && edition.year === originalEdition.year
      && edition.version === originalEdition.version
  })

  function clearPreview() {
    projection.value = null
    reviewedCommand.value = null
  }

  function draftChanged() {
    clearPreview()
    if (!stale.value) {
      error.value = null
      issues.value = []
    }
  }

  function rejected(cause: unknown, action: 'previewFailed' | 'saveFailed') {
    closedYearConflict.value = readClosedBookYearConflict(cause)
    if (closedYearConflict.value) {
      refreshed.value = false
      clearPreview()
      return
    }
    const detail = incomeTaxAllocationError(cause)
    issues.value = detail?.issues ?? []
    if (cause instanceof ApiError && (cause.status === 409 || detail?.code === 'edition_unavailable')) {
      stale.value = true
      refreshed.value = false
      clearPreview()
    }
    if (detail && te(`incomeTax.error.${detail.code}`)) {
      error.value = detail.code
    } else if (cause instanceof ApiError && cause.status === 422) {
      error.value = 'invalidForm'
    } else {
      error.value = stale.value ? 'version_conflict' : action
    }
  }

  async function preview(submitted: IncomeTaxAllocationCommand | null) {
    if (!submitted || busy.value || stale.value) return
    busy.value = 'preview'
    closedYearConflict.value = null
    draftChanged()
    try {
      projection.value = await previewIncomeTaxAllocation(current().year, submitted)
      reviewedCommand.value = submitted
      await nextTick()
      callbacks.focusPreview()
    } catch (cause) {
      rejected(cause, 'previewFailed')
    } finally {
      busy.value = null
    }
  }

  async function save() {
    const submitted = reviewedCommand.value
    if (!submitted || busy.value || stale.value) return
    busy.value = 'save'
    closedYearConflict.value = null
    error.value = null
    issues.value = []
    try {
      callbacks.saved(await saveIncomeTaxAllocation(current().year, submitted))
    } catch (cause) {
      rejected(cause, 'saveFailed')
      if (cause instanceof ApiError && (cause.status === 400 || cause.status === 422)) clearPreview()
    } finally {
      busy.value = null
    }
  }

  async function reload() {
    if (busy.value) return
    busy.value = 'reload'
    try {
      const latest = await fetchIncomeTaxWorksheet(current().year)
      callbacks.refreshed(latest)
      stale.value = false
      refreshed.value = true
      error.value = null
      issues.value = []
    } catch {
      error.value = 'reloadFailed'
    } finally {
      busy.value = null
    }
  }

  return {
    busy, stale, refreshed, error, closedYearConflict, issues, projection, reviewedCommand,
    compatibleEdition, draftChanged, preview, save, reload,
  }
}
