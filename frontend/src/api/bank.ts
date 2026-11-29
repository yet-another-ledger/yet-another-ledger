import { ApiError, downloadBlob, get, http, patch, post } from './http'
import type { components } from './schema'

type BankSchemas = components['schemas']
export type BankSource = BankSchemas['BankSourceRead']
export type BankLedger = BankSchemas['BankLedgerRead']
export type BankImportSummary = BankSchemas['BankImportSummaryRead']
export type BankImportPreview = BankSchemas['BankImportPreviewRead']
export type BankImportStatus = BankSchemas['BankImportStatus']
export type BankImportRevision = BankSchemas['BankImportRevisionRequest']
export type BankStatementGroup = BankSchemas['BankStatementGroupRead']
export type BankCandidate = BankSchemas['BankCandidateRead']
export type BankCamtEntry = BankSchemas['BankCamtEntryRead']
export type BankCamtStatement = BankSchemas['BankCamtStatementRead']
export type BankDateObservation = BankSchemas['BankDateObservation']
export type BankEvidenceLocation = BankSchemas['BankEvidenceLocation']
export type BankReviewDiagnostic = BankSchemas['BankReviewDiagnostic']
type BankConflict = BankSchemas['BankOpeningConflictDetail'] | BankSchemas['BankSourceConflictDetail']
type BankImportConflict = BankSchemas['BankImportConflictDetail']

const importsPath = '/api/v1/bank/imports'

export function readBankLedger(): Promise<BankLedger> {
  return get<BankLedger>('/api/v1/bank/entries')
}

export async function listBankSources(): Promise<BankSource[]> {
  const response = await get<BankSchemas['BankSourceListRead']>('/api/v1/bank/sources')
  return response.items
}

export async function listBankImports(): Promise<BankImportSummary[]> {
  const response = await get<BankSchemas['BankImportListRead']>(importsPath)
  return response.items
}

export function uploadBankImport(file: File, sourceId: string | null): Promise<BankSchemas['BankImportUploadRead']> {
  const body = new FormData()
  body.append('file', file)
  if (sourceId) body.append('source_id', sourceId)
  return http(importsPath, { method: 'POST', body })
}

function importPath(id: string): string {
  return `${importsPath}/${encodeURIComponent(id)}`
}

export function readBankImport(id: string): Promise<BankImportPreview> {
  return get(`${importPath(id)}/preview`)
}

export function downloadBankImport(item: BankImportSummary): Promise<void> {
  return downloadBlob(`${importPath(item.id)}/original`, item.file.filename)
}

export function reviseBankImport(id: string, body: BankImportRevision): Promise<BankImportPreview> {
  return patch(`${importPath(id)}/review`, body)
}

export function discardBankImport(
  id: string,
  body: BankSchemas['BankImportVersionRequest'],
): Promise<BankImportPreview> {
  return post(`${importPath(id)}/discard`, body)
}

const importStatuses: readonly BankImportStatus[] = [
  'PENDING_EXTRACTION', 'NEEDS_REVIEW', 'READY', 'CONFIRMED', 'DISCARDED',
]

export function readBankImportConflict(error: unknown): BankImportConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const body = error.detail
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = body.detail
  if (!detail || typeof detail !== 'object' || !('code' in detail)) return null
  if (detail.code !== 'BANK_IMPORT_VERSION_CONFLICT' && detail.code !== 'BANK_IMPORT_NOT_EDITABLE') return null
  if (!('current_review_version' in detail) || typeof detail.current_review_version !== 'number' ||
    !Number.isSafeInteger(detail.current_review_version) || detail.current_review_version < 1 ||
    !('status' in detail)) return null
  const status = importStatuses.find(value => value === detail.status)
  return status ? { code: detail.code, current_review_version: detail.current_review_version, status } : null
}

export function registerBankSource(body: BankSchemas['BankSourceCreate']): Promise<BankSource> {
  return post<BankSource>('/api/v1/bank/sources', body)
}

export function confirmBankOpening(id: string, body: BankSchemas['BankOpeningConfirm']): Promise<BankSource> {
  return post<BankSource>(`/api/v1/bank/sources/${encodeURIComponent(id)}/opening/confirm`, body)
}

export function readBankConflict(error: unknown): BankConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const body = error.detail
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = body.detail
  if (!detail || typeof detail !== 'object' || !('code' in detail)) return null
  if (detail.code === 'BANK_SOURCE_REPLACEMENT_CONFLICT') return { code: detail.code }
  if (
    detail.code === 'BANK_OPENING_VERSION_CONFLICT' &&
    'current_version' in detail &&
    typeof detail.current_version === 'number' &&
    Number.isSafeInteger(detail.current_version) &&
    detail.current_version >= 0
  ) {
    return { code: detail.code, current_version: detail.current_version }
  }
  return null
}
