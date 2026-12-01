import { ApiError, downloadBlob, get, post } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type BookYearPreview = Schemas['BookYearPreview']
export type BookCloseIssue = Schemas['BookCloseIssue']
export type BookCloseBankCoverage = Schemas['BookCloseBankCoverage']
export type BookCloseVersionHistory = Schemas['BookCloseVersionHistory']
export type BookCloseVersionDetail = Schemas['BookCloseVersionDetail']
export type BookCloseVersionComparison = Schemas['BookCloseVersionComparison']
export type BookCloseExpenseAttachment = Schemas['BookCloseExpenseAttachment']
export type BookCloseCommand = Schemas['BookCloseCommand']
export type BookReopenCommand = Schemas['BookReopenCommand']
export type BookReopenAudit = Schemas['BookReopenAudit']
export type BookYearTransitionConflict = Schemas['BookYearTransitionConflictDetail']
export type ClosedBookYearConflict = Schemas['ClosedBookYearConflictDetail']

const transitionCodes = new Set<BookYearTransitionConflict['code']>([
  'version_conflict', 'basis_conflict', 'book_close_not_ready',
  'book_year_not_closed', 'reopen_successor_first', 'command_id_conflict',
])

export function readBookYearTransitionConflict(error: unknown): BookYearTransitionConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const body = error.detail as Partial<Schemas['BookYearTransitionConflict']> | null
  const detail = body?.detail
  return detail && transitionCodes.has(detail.code) && isYear(detail.year) ? detail : null
}

export function readClosedBookYearConflict(error: unknown): ClosedBookYearConflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null
  const body = error.detail
  if (!body || typeof body !== 'object' || !('detail' in body)) return null
  const detail = body.detail
  if (!detail || typeof detail !== 'object' || !('code' in detail) || detail.code !== 'BOOK_YEAR_CLOSED'
    || !('affected_years' in detail) || !Array.isArray(detail.affected_years)
    || !detail.affected_years.length || !detail.affected_years.every(isYear) || !('resolution' in detail)) return null
  const resolution = detail.resolution
  if (!resolution || typeof resolution !== 'object' || !('kind' in resolution) || resolution.kind !== 'reopen_book_year'
    || !('year' in resolution) || !isYear(resolution.year)) return null
  return { code: detail.code, affected_years: detail.affected_years, resolution: { kind: resolution.kind, year: resolution.year } }
}

function isYear(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value)
}

export function fetchBookYearPreview(year: number) {
  return get<BookYearPreview>(`/api/v1/book-years/${year}/preview`)
}

export function fetchBookCloseVersions(year: number) {
  return get<BookCloseVersionHistory>(`/api/v1/book-years/${year}/versions`)
}

export function fetchBookCloseVersion(year: number, version: number) {
  return get<BookCloseVersionDetail>(`/api/v1/book-years/${year}/versions/${version}`)
}

export function fetchBookCloseComparison(year: number, version: number, previous: number) {
  return get<BookCloseVersionComparison>(`/api/v1/book-years/${year}/versions/${version}/compare/${previous}`)
}

export function closeBookYear(year: number, command: BookCloseCommand) {
  return post<Schemas['BookCloseVersionSummary']>(`/api/v1/book-years/${year}/close`, command)
}

export function reopenBookYear(year: number, command: BookReopenCommand) {
  return post<Schemas['BookReopenResult']>(`/api/v1/book-years/${year}/reopen`, command)
}

export function downloadBookCloseAttachment(
  year: number, version: number, attachment: BookCloseExpenseAttachment,
) {
  const id = encodeURIComponent(attachment.id)
  return downloadBlob(
    `/api/v1/book-years/${year}/versions/${version}/attachments/${id}/content`,
    attachment.filename ?? attachment.id,
  )
}
