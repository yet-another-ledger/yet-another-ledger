import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { listBankSources, type BankEvidenceLocation, type BankImportStatus, type BankPdfPage, type BankSource } from '../../api/bank'
import { ApiError } from '../../api/http'

export const statusTag = {
  PENDING_EXTRACTION: 'default',
  NEEDS_REVIEW: 'warning',
  READY: 'info',
  CONFIRMED: 'success',
  DISCARDED: 'default',
} as const satisfies Record<BankImportStatus, string>

export function isBankPdfPageOutstanding(status: BankPdfPage['status']): boolean {
  return status === 'PENDING' || status === 'FAILED' || status === 'SUGGESTED'
}

export function useBankImportPresentation() {
  const { t } = useI18n()
  const { evidenceLocation, showValue } = useBankObservationPresentation()
  const sources = ref<BankSource[]>([])
  const sourcesLoading = ref(true)
  const sourcesFailed = ref(false)
  const sourcesById = computed(() => new Map(sources.value.map(source => [source.id, source])))
  const sourceOptions = computed(() => sources.value.map(source => ({
    label: sourceName(source.id),
    value: source.id,
  })))

  async function loadSources() {
    sourcesLoading.value = true
    sourcesFailed.value = false
    try {
      sources.value = await listBankSources()
    } catch {
      sourcesFailed.value = true
    } finally {
      sourcesLoading.value = false
    }
  }

  function sourceName(id: string | null): string {
    if (!id) return t('bankImport.sourceUnassigned')
    const source = sourcesById.value.get(id)
    return source ? `${source.label} · ${source.iban}` : id
  }

  onMounted(loadSources)
  return { sourcesLoading, sourcesFailed, sourceOptions, loadSources, sourceName, evidenceLocation, showValue }
}

export function useBankObservationPresentation() {
  const { t } = useI18n()

  function evidenceLocation(location: BankEvidenceLocation | null): string {
    if (!location) return t('bankImport.noLocation')
    if (location.kind === 'ROW') return t('bankImport.location.row', { row: location.row })
    if (location.kind === 'XML') return t('bankImport.location.xml', { path: location.xml_path })
    return location.row == null
      ? t('bankImport.location.page', { page: location.page })
      : t('bankImport.location.pageRow', { page: location.page, row: location.row })
  }

  function showValue(value: string | null): string {
    return value === null || value === '' ? t('bankImport.unknown') : value
  }

  return { evidenceLocation, showValue }
}

export function bankImportErrorKey(error: unknown): string | undefined {
  if (!(error instanceof ApiError)) return undefined
  const body = error.detail
  const detail = body && typeof body === 'object' && 'detail' in body ? body.detail : null
  if (detail === 'BANK_PDF_PAGE_NOT_FOUND') return 'bankImport.pdf.pageNotFound'
  if (error.status === 404) return 'bankImport.unavailable'
  switch (detail) {
    case 'BANK_IMPORT_EMPTY_FILE': return 'bankImport.emptyFile'
    case 'BANK_IMPORT_FILE_TOO_LARGE': return 'bankImport.fileTooLarge'
    case 'BANK_IMPORT_FORMAT': return 'bankImport.unsupportedFormat'
    case 'BANK_IMPORT_COVERAGE_ORDER': return 'bankImport.coverageOrder'
    case 'BANK_CAMT_SOURCE_MISMATCH': return 'bankImport.camt.sourceMismatch'
    case 'BANK_CSV_SOURCE_MISMATCH': return 'bankImport.csv.sourceMismatch'
    case 'BANK_PDF_SOURCE_MISMATCH': return 'bankImport.pdf.sourceMismatch'
    case 'BANK_PDF_PAGE_NOT_RETRYABLE': return 'bankImport.pdf.pageNotRetryable'
    case 'BANK_PDF_PAGE_NOT_SUGGESTED': return 'bankImport.pdf.pageNotSuggested'
  }
}
