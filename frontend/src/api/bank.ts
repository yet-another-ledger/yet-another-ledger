import { ApiError, downloadBlob, get, http, patch, post, put } from './http'
import type { components, operations } from './schema'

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
export type BankCsvMapping = BankSchemas['BankCsvMapping']
export type BankCsvDelimiter = BankSchemas['BankCsvDelimiter']
export type BankCsvInspection = BankSchemas['BankCsvInspectionRead']
export type BankCsvSavedMapping = BankSchemas['BankCsvMappingRead']
export type BankCsvSuggestion = BankSchemas['BankCsvSuggestionRead']
export type BankCsvPreviewRequest = BankSchemas['BankCsvPreviewRequest']
export type BankCsvConfirmation = BankSchemas['BankCsvConfirmationRead']
export type BankCsvConfirmationRequest = BankSchemas['BankCsvConfirmationRequest']
export type BankDateObservation = BankSchemas['BankDateObservation']
export type BankEvidenceLocation = BankSchemas['BankEvidenceLocation']
export type BankReviewDiagnostic = BankSchemas['BankReviewDiagnostic']
export type BankMissingReviewField = BankSchemas['BankMissingReviewField']
export type BankPdfCandidate = BankSchemas['BankPdfCandidateRead']
export type BankPdfPreview = BankSchemas['BankPdfPreviewRead']
export type BankPdfPage = BankSchemas['BankPdfPageRead']
export type BankPostingPlan = BankSchemas['BankPostingPlan']
export type BankPostingGroup = BankSchemas['BankPostingGroup']
export type BankPostingIssue = BankSchemas['BankPostingIssue']
export type BankPostingOverlap = BankSchemas['BankPostingOverlap']
export type BankPostingObservation = BankSchemas['BankPostingObservation']
export type BankOriginalObservation = BankSchemas['BankOriginalObservation']
export type BankPostingDecision = BankSchemas['BankPostingDecision']
export type BankPostingRequest = BankSchemas['BankPostingRequest']
export type BankPostingResult = BankSchemas['BankPostingResult']
export type BankReviewRow = BankSchemas['BankReviewRow']
export type BankReviewDetail = BankSchemas['BankReviewDetail']
export type BankReviewHistory = BankSchemas['BankReviewHistory']
export type BankReviewConflictCode = BankSchemas['BankReviewConflictDetail']['code']
export type BankReviewCommand = operations['change_bank_entry_review_api_v1_bank_entries__entry_id__review_put']['requestBody']['content']['application/json']
export type BankReviewEvidenceMatch = BankSchemas['BankReviewEvidenceMatch']
export type BankReviewEvidenceField = BankSchemas['BankReviewEvidenceField']
export type BankReviewList = BankSchemas['BankReviewList']
export type BankReviewSearch = BankSchemas['BankReviewSearch']
export type BankReviewView = BankSchemas['BankReviewView']
export type BankReviewDirection = BankSchemas['BankReviewDirection']
export type BankReviewLinkStatus = BankSchemas['BankReviewLinkStatus']
type BankReviewQuery = NonNullable<operations['list_bank_review_api_v1_bank_review_get']['parameters']['query']>
export type BankEntry = BankSchemas['BankEntryRead']
export type BankClassification = BankSchemas['BankClassification']
export type BankEntryClassification = BankSchemas['BankEntryClassificationRead']
export type BankOwnerBankCandidate = BankSchemas['BankOwnerBankCandidateRead']
export type BankOwnerMovement = BankSchemas['BankOwnerMovementRead']
export type BankOwnerMovementCreate = BankSchemas['BankOwnerMovementCreate']
export type BankOwnerMovementInput = Omit<BankOwnerMovementCreate, 'client_submission_id' | 'distinct_bank_versions'>
export type BankOwnerMovementDetail = BankSchemas['BankOwnerMovementDetail']
export type BankOwnerMovementList = BankSchemas['BankOwnerMovementList']
export type BankDecisionConflictCode = BankSchemas['BankDecisionConflictCode']
export type BankBusinessLinks = BankSchemas['BankBusinessLinksRead']
export type BankBusinessLink = BankSchemas['BankBusinessLinkRead']
export type BankBusinessLinkKind = BankSchemas['BankBusinessLinkKind']
export type BankBusinessLinkTarget = BankSchemas['BankBusinessLinkTarget']
export type BankBusinessLinkCandidate = BankSchemas['BankBusinessLinkCandidate']
type BankBusinessLinkConflict = BankSchemas['BankBusinessLinkConflictDetail']
type BankPostingConflict = BankSchemas['BankPostingConflictDetail']
type BankConflict = BankSchemas['BankOpeningConflictDetail'] | BankSchemas['BankSourceConflictDetail']
type BankImportConflict = BankSchemas['BankImportConflictDetail']

const importsPath = '/api/v1/bank/imports'
const entriesPath = '/api/v1/bank/entries'
const ownerMovementsPath = '/api/v1/bank/owner-movements'

export function readBankLedger(includeEntries = true): Promise<BankLedger> {
  return get<BankLedger>(includeEntries ? entriesPath : `${entriesPath}?include_entries=false`)
}

export function readBankOwnerMovements(year: number | null, includeVoided = false): Promise<BankOwnerMovementList> {
  const query = new URLSearchParams()
  if (year !== null) query.set('year', String(year))
  if (includeVoided) query.set('include_voided', 'true')
  return get(query.size ? `${ownerMovementsPath}?${query}` : ownerMovementsPath)
}

export function createBankOwnerMovement(body: BankOwnerMovementCreate): Promise<BankOwnerMovementDetail> {
  return post(ownerMovementsPath, body)
}

function ownerMovementPath(id: string): string {
  return `${ownerMovementsPath}/${encodeURIComponent(id)}`
}

export function readBankOwnerMovement(id: string): Promise<BankOwnerMovementDetail> {
  return get(ownerMovementPath(id))
}

export function reviseBankOwnerMovement(id: string, body: BankSchemas['BankOwnerMovementRevise']): Promise<BankOwnerMovementDetail> {
  return patch(ownerMovementPath(id), body)
}

export function voidBankOwnerMovement(id: string, body: BankSchemas['BankDecisionVersionRequest']): Promise<BankOwnerMovementDetail> {
  return post(`${ownerMovementPath(id)}/void`, body)
}

function bankEntryPath(id: string): string {
  return `${entriesPath}/${encodeURIComponent(id)}`
}

export function readBankBusinessLinks(id: string): Promise<BankBusinessLinks> {
  return get(`${bankEntryPath(id)}/links`)
}

export function searchBankBusinessLinks(id: string, filters: BankSchemas['BankReviewLinkSearch']): Promise<BankBusinessLinks> {
  return post(`${bankEntryPath(id)}/links/search`, filters)
}

export function readBankWorklist(filters: BankReviewSearch): Promise<BankReviewList> {
  const { text, amount_min, amount_max, booking_from, booking_to, anchor_entry_id, ...publicFilters } = filters
  const path = '/api/v1/bank/review'
  if (text || amount_min != null || amount_max != null || booking_from || booking_to || anchor_entry_id) {
    return post(`${path}/search`, filters)
  }
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(publicFilters satisfies BankReviewQuery)) {
    if (value != null) query.set(key, String(value))
  }
  return get(query.size ? `${path}?${query}` : path)
}

export function readBankReviewDetail(id: string, year?: number): Promise<BankReviewDetail> {
  const path = `/api/v1/bank/review/${encodeURIComponent(id)}`
  return get(year === undefined ? path : `${path}?year=${year}`)
}

export function changeBankEntryReview(id: string, body: BankReviewCommand): Promise<BankReviewHistory> {
  return put(`${bankEntryPath(id)}/review`, body)
}

export function readBankReviewConflict(error: unknown): BankSchemas['BankReviewConflictDetail'] | undefined {
  if (!(error instanceof ApiError) || error.status !== 409) return
  const detail = responseDetail(error.detail) as Partial<BankSchemas['BankReviewConflictDetail']> | null
  if ((detail?.code === 'BANK_REVIEW_STALE' || detail?.code === 'BANK_REVIEW_ACTION_CONFLICT') &&
    typeof detail.current_version === 'number' && Number.isSafeInteger(detail.current_version) &&
    detail.current_version >= 0 && typeof detail.entry_id === 'string') {
    return { code: detail.code, current_version: detail.current_version, entry_id: detail.entry_id }
  }
}

export function confirmBankBusinessLinks(id: string, body: BankSchemas['BankBusinessLinkConfirm']): Promise<BankBusinessLinks> {
  return post(`${bankEntryPath(id)}/links`, body)
}

export function removeBankBusinessLinks(id: string, body: BankSchemas['BankBusinessLinkCommand']): Promise<BankBusinessLinks> {
  return post(`${bankEntryPath(id)}/links/remove`, body)
}

export function readBankBusinessLinkConflict(error: unknown): BankBusinessLinkConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = responseDetail(error.detail) as Partial<BankBusinessLinkConflict> | null
  if (!detail || typeof detail.current_version !== 'number' ||
    !Number.isSafeInteger(detail.current_version) || detail.current_version < 0) return null
  switch (detail.code) {
    case 'BANK_BUSINESS_LINK_VERSION_CONFLICT':
    case 'BANK_BUSINESS_LINK_ALREADY_CONFIRMED':
    case 'BANK_BUSINESS_LINK_NOT_CONFIRMED':
    case 'BANK_BUSINESS_LINK_DIRECTION_MISMATCH':
    case 'BANK_BUSINESS_LINK_INVALID_ALLOCATION':
    case 'BANK_BUSINESS_LINK_OVERLAPPING_TARGETS':
    case 'BANK_BUSINESS_LINK_CAPACITY_EXCEEDED':
    case 'BANK_BUSINESS_LINK_VAT_CONFLICT':
      return { code: detail.code, current_version: detail.current_version }
    default:
      return null
  }
}

export function readBankEntryClassification(id: string): Promise<BankEntryClassification> {
  return get(`${bankEntryPath(id)}/classification`)
}

export function classifyBankEntry(id: string, body: BankSchemas['BankEntryClassify']): Promise<BankEntryClassification> {
  return put(`${bankEntryPath(id)}/classification`, body)
}

export function linkBankOwnerHistory(id: string, body: BankSchemas['BankOwnerHistoryLink']): Promise<BankEntryClassification> {
  return post(`${bankEntryPath(id)}/owner-history/link`, body)
}

export function unlinkBankOwnerHistory(id: string, body: BankSchemas['BankOwnerHistoryUnlink']): Promise<BankEntryClassification> {
  return post(`${bankEntryPath(id)}/owner-history/unlink`, body)
}

export function readBankDecisionConflict(error: unknown): BankSchemas['BankDecisionConflictDetail'] | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = responseDetail(error.detail) as Partial<BankSchemas['BankDecisionConflictDetail']> | null
  if (!detail || typeof detail.current_version !== 'number' ||
    !Number.isSafeInteger(detail.current_version) || detail.current_version < 0) return null
  switch (detail.code) {
    case 'BANK_OWNER_SUBMISSION_CONFLICT':
      if (typeof detail.current_movement_id !== 'string' || !detail.current_movement_id) return null
      return { ...detail, code: detail.code, current_version: detail.current_version }
    case 'BANK_OWNER_BANK_CANDIDATES_CONFLICT':
      if (!Array.isArray(detail.bank_candidates)) return null
      return { ...detail, code: detail.code, current_version: detail.current_version }
    case 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT':
    case 'BANK_OWNER_MOVEMENT_VERSION_CONFLICT':
    case 'BANK_OWNER_MOVEMENT_INACTIVE':
    case 'BANK_MANUAL_CANDIDATES_CONFLICT':
    case 'BANK_MANUAL_HISTORY_MISMATCH':
    case 'BANK_MANUAL_HISTORY_LINK_CONFLICT':
    case 'BANK_TRANSFER_MISMATCH':
    case 'BANK_TRANSFER_LINK_CONFLICT':
    case 'BANK_CLASSIFICATION_MISMATCH':
    case 'BANK_BOOKING_DATE_REQUIRED':
    case 'BANK_REIMBURSEMENT_VERSION_CONFLICT':
    case 'BANK_REIMBURSEMENT_MISMATCH':
    case 'BANK_VAT_BUSINESS_LINK_CONFLICT':
    case 'BANK_REIMBURSEMENT_RETURN_EXCESS':
    case 'BANK_REIMBURSEMENT_HAS_RETURNS':
      return { ...detail, code: detail.code, current_version: detail.current_version }
    default:
      return null
  }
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

export function inspectBankCsv(id: string, delimiter?: BankCsvDelimiter): Promise<BankCsvInspection> {
  const query = delimiter === undefined ? '' : `?${new URLSearchParams({ delimiter })}`
  return get(`${importPath(id)}/csv${query}`)
}

export function readBankCsvMapping(sourceId: string): Promise<BankCsvSavedMapping> {
  return get(`/api/v1/bank/sources/${encodeURIComponent(sourceId)}/csv-mapping`)
}

export function suggestBankCsvMapping(id: string, body: BankSchemas['BankCsvSuggestionRequest']): Promise<BankCsvSuggestion> {
  return post(`${importPath(id)}/csv/suggest`, body)
}

export function previewBankCsvMapping(id: string, body: BankCsvPreviewRequest): Promise<BankImportPreview> {
  return post(`${importPath(id)}/csv/preview`, body)
}

export function confirmBankCsvMapping(id: string, body: BankCsvConfirmationRequest): Promise<BankCsvConfirmation> {
  return put(`${importPath(id)}/csv-mapping`, body)
}

export function readBankCsvError(error: unknown): BankSchemas['BankCsvErrorDetail'] | null {
  if (!(error instanceof ApiError) || error.status !== 400) return null
  const detail = responseDetail(error.detail)
  if (!detail || !('code' in detail)) return null
  if (detail.code !== 'BANK_CSV_FORMAT' && detail.code !== 'BANK_IMPORT_COVERAGE_ORDER' &&
    detail.code !== 'BANK_CSV_MAPPING_INVALID') return null
  return { code: detail.code, diagnostics: 'diagnostics' in detail && Array.isArray(detail.diagnostics)
    ? detail.diagnostics : [] }
}

export function readBankCsvMappingConflict(error: unknown): number | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = responseDetail(error.detail)
  if (!detail || !('code' in detail) || detail.code !== 'BANK_CSV_MAPPING_VERSION_CONFLICT' ||
    !('current_mapping_version' in detail) || typeof detail.current_mapping_version !== 'number') return null
  const version = detail.current_mapping_version
  return Number.isSafeInteger(version) && version >= 0 ? version : null
}

function responseDetail(body: unknown): object | null {
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = body.detail
  return detail && typeof detail === 'object' ? detail : null
}

export function readBankImport(id: string): Promise<BankImportPreview> {
  return get(`${importPath(id)}/preview`)
}

export function downloadBankImport(item: BankImportSummary): Promise<void> {
  return downloadBankOriginal(item.id, item.file.filename)
}

export function downloadBankOriginal(id: string, filename: string): Promise<void> {
  return downloadBlob(bankImportOriginalPath(id), filename)
}

export function bankImportOriginalPath(id: string): string {
  return `${importPath(id)}/original`
}

export function readBankPostingPlan(id: string): Promise<BankPostingPlan> {
  return get(`${importPath(id)}/confirmation-plan`)
}

export function previewBankPostingPlan(
  id: string, body: BankSchemas['BankPostingReviewRequest'],
): Promise<BankPostingPlan> {
  return post(`${importPath(id)}/confirmation-plan`, body)
}

export function confirmBankImport(id: string, body: BankPostingRequest): Promise<BankPostingResult> {
  return post(`${importPath(id)}/confirm`, body)
}

export function readBankPostingConflict(error: unknown, importId: string): BankPostingConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = responseDetail(error.detail) as Partial<BankPostingConflict> | null
  const plan = detail?.plan
  if (
    !detail || !plan || plan.import_id !== importId ||
    !Number.isSafeInteger(detail.current_review_version) ||
    detail.current_review_version !== plan.review_version ||
    !Array.isArray(plan.groups) || !Array.isArray(plan.issues)
  ) return null

  switch (detail.code) {
    case 'BANK_IMPORT_VERSION_CONFLICT':
    case 'BANK_IMPORT_IDENTITY_CONFLICT':
    case 'BANK_IMPORT_POSTING_BLOCKED':
    case 'BANK_IMPORT_OVERLAP_CONFLICT':
    case 'BANK_IMPORT_ALREADY_CONFIRMED':
    case 'BANK_IMPORT_EFFECT_CONFLICT':
      return { code: detail.code, current_review_version: plan.review_version, plan }
    default:
      return null
  }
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

export function retryBankPdfPage(
  id: string,
  page: number,
  body: BankSchemas['BankImportVersionRequest'],
): Promise<BankImportPreview> {
  return post(`${importPath(id)}/pdf/pages/${page}/retry`, body)
}

const importStatuses: readonly BankImportStatus[] = [
  'PENDING_EXTRACTION', 'NEEDS_REVIEW', 'READY', 'CONFIRMED', 'DISCARDED',
]

export function readBankImportConflict(error: unknown): BankImportConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const detail = responseDetail(error.detail)
  if (!detail || !('code' in detail)) return null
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
  const detail = responseDetail(error.detail)
  if (!detail || !('code' in detail)) return null
  if (detail.code === 'BANK_SOURCE_REPLACEMENT_CONFLICT') return { code: detail.code }
  if (
    !('current_version' in detail) || typeof detail.current_version !== 'number' ||
    !Number.isSafeInteger(detail.current_version) || detail.current_version < 0
  ) return null
  const current_version = detail.current_version
  switch (detail.code) {
    case 'BANK_OPENING_VERSION_CONFLICT':
    case 'BANK_OPENING_EVIDENCE_CONFLICT':
      return { code: detail.code, current_version }
    case 'BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT': {
      const issue = 'closure_issue' in detail ? detail.closure_issue : null
      const closure_issue = issue === 'date_before_opening' || issue === 'coverage_gap' ||
        issue === 'nonzero_terminal_balance' || issue === 'statement_after_closure' ? issue : null
      return { code: detail.code, current_version, closure_issue }
    }
    default:
      return null
  }
}

export type BankBatchSelectionRequest = BankSchemas['BankBatchSelectionRequest']
export type BankBatchSelection = BankSchemas['BankBatchSelection']
export type BankBatchCategory = BankSchemas['BankBatchPlan']['classification']
export type BankBatchPlan = BankBatchCommit['plan']
export type BankReviewedPlan = BankSchemas['BankReviewedPlan']
export type BankReviewedCommit = BankSchemas['BankReviewedCommit']
export type BankBatchHistory = BankSchemas['BankBatchHistory']
export type BankBatchPreview = BankSchemas['BankBatchPreview']
export type BankBatchCommit = BankSchemas['BankBatchCommit']
export type BankBatchReceipt = BankSchemas['BankBatchReceipt']
export type BankBatchConflict = BankSchemas['BankBatchConflictDetail'] | BankSchemas['BankBatchClosedYearConflictDetail']

export function selectBankBatch(selection: BankBatchSelectionRequest['selection']): Promise<BankBatchSelection> {
  return post('/api/v1/bank/review/selection', { selection })
}

export function previewBankBatch(plan: BankBatchPlan): Promise<BankBatchPreview> {
  return post('/api/v1/bank/batches/preview', plan)
}

export function commitBankBatch(command: BankBatchCommit): Promise<BankBatchReceipt> {
  return post('/api/v1/bank/batches', command)
}

export function previewBankReviewedDecision(plan: BankReviewedPlan): Promise<BankBatchPreview> {
  return post('/api/v1/bank/batches/reviewed/preview', plan)
}

export function commitBankReviewedDecision(command: BankReviewedCommit): Promise<BankBatchReceipt> {
  return post('/api/v1/bank/batches/reviewed', command)
}

export function listBankBatches(page: number): Promise<BankBatchHistory> {
  return get(`/api/v1/bank/batches?page=${page}`)
}

export function readBankBatch(id: string): Promise<BankBatchReceipt> {
  return get(`/api/v1/bank/batches/${id}`)
}

export function readBankBatchConflict(error: unknown): Partial<BankBatchConflict> | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  return responseDetail(error.detail) as Partial<BankBatchConflict> | null
}
