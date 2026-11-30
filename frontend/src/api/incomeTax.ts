import { ApiError, get, post, put } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type IncomeTaxWorksheet = Schemas['IncomeTaxWorksheet']
export type AnnualIncomeTaxWorksheet = Schemas['AnnualIncomeTaxWorksheet']
export type IncomeTaxRow = Schemas['IncomeTaxRow']
export type IncomeTaxSource = Schemas['IncomeTaxSource']
export type IncomeTaxAllocationCommand = Schemas['IncomeTaxAllocationCommand']
export type IncomeTaxAllocationIssue = Schemas['IncomeTaxAllocationIssue']
export type IncomeTaxAllocationErrorCode = Schemas['IncomeTaxAllocationErrorCode']
export type IncomeTaxSupplementDecision = Schemas['IncomeTaxSupplementEdit']['decision']
export type BookAmount = Schemas['BookAmount']
export type BookBalanceRow = Schemas['BookBalanceRow']
export type BookBalanceSheet = Schemas['BookBalanceSheet']
export type BookEvidence = Schemas['BookEvidence']
export type BookPosition = Schemas['BookPosition']
export type BookRowId = Schemas['BookRowId']
export type BookSupplementCommand = Schemas['BookSupplementCommand']
export type BookSupplementDecision = Schemas['BookSupplementEdit']['decision']
export type BookSupplementErrorDetail = Schemas['BookSupplementErrorDetail']
export type FilingBasis = Schemas['FilingBasis']
export type FilingChange = Schemas['FilingChange']
export type FilingDecision = Schemas['FilingDecision-Output']
export type FilingEdit = Schemas['FilingEdit']
export type FilingErrorDetail = Schemas['FilingErrorDetail']
export type FilingHistory = Schemas['FilingHistory']
export type FilingInput = Schemas['FilingInput']
export type FilingPreview = Schemas['FilingPreview']
export type FilingPreviewCommand = Schemas['FilingPreviewCommand']
export type FilingProjection = Schemas['FilingProjection']
export type FilingRevisionDetail = Schemas['FilingRevisionDetail']
export type FilingRevisionSummary = Schemas['FilingRevisionSummary']
export type FilingRow = Schemas['FilingRow']
export type FilingSaveCommand = Schemas['FilingSaveCommand']
export type FilingWorkspace = Schemas['FilingWorkspace']

function reportPath(year: number) {
  return `/api/v1/reports/income-tax/${year}`
}

export function fetchIncomeTaxWorksheet(year: number) {
  return get<AnnualIncomeTaxWorksheet>(reportPath(year))
}

export function fetchFilingWorkspace(year: number) {
  return get<FilingWorkspace>(`${reportPath(year)}/filing`)
}

export function previewFiling(year: number, command: FilingPreviewCommand) {
  return post<FilingPreview>(`${reportPath(year)}/filing/preview`, command)
}

export function saveFiling(year: number, command: FilingSaveCommand) {
  return put<FilingRevisionDetail>(`${reportPath(year)}/filing`, command)
}

export function fetchFilingHistory(year: number) {
  return get<FilingHistory>(`${reportPath(year)}/filing/revisions`)
}

export function fetchFilingRevision(year: number, version: number) {
  return get<FilingRevisionDetail>(`${reportPath(year)}/filing/revisions/${version}`)
}

export function filingError(error: unknown) {
  if (!(error instanceof ApiError)) return null
  const body = error.detail as Partial<Schemas['FilingError']> | null
  const detail = body?.detail
  return detail && typeof detail.code === 'string' && Array.isArray(detail.issues) ? detail : null
}

export function previewBookSupplement(year: number, command: BookSupplementCommand) {
  return post<BookBalanceSheet>(`${reportPath(year)}/book-supplements/preview`, command)
}

export function saveBookSupplement(year: number, command: BookSupplementCommand) {
  return put<BookBalanceSheet>(`${reportPath(year)}/book-supplements`, command)
}

export function previewIncomeTaxAllocation(year: number, command: IncomeTaxAllocationCommand) {
  return post<IncomeTaxWorksheet>(`${reportPath(year)}/allocations/preview`, command)
}

export function saveIncomeTaxAllocation(year: number, command: IncomeTaxAllocationCommand) {
  return put<IncomeTaxWorksheet>(`${reportPath(year)}/allocations`, command)
}

export function incomeTaxAllocationError(error: unknown) {
  if (!(error instanceof ApiError)) return null
  const body = error.detail as Partial<Schemas['IncomeTaxAllocationError']> | null
  const detail = body?.detail
  return detail && typeof detail.code === 'string' && Array.isArray(detail.issues) ? detail : null
}

export function bookSupplementError(error: unknown) {
  if (!(error instanceof ApiError)) return null
  const body = error.detail as Partial<Schemas['BookSupplementError']> | null
  const detail = body?.detail
  return detail && typeof detail.code === 'string' && Array.isArray(detail.issues) ? detail : null
}
