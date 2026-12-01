import { ApiError, downloadBlob, get } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type BookYearPreview = Schemas['BookYearPreview']
export type BookCloseIssue = Schemas['BookCloseIssue']
export type BookCloseBankCoverage = Schemas['BookCloseBankCoverage']
export type BookCloseVersionHistory = Schemas['BookCloseVersionHistory']
export type BookCloseVersionDetail = Schemas['BookCloseVersionDetail']
export type BookCloseExpenseAttachment = Schemas['BookCloseExpenseAttachment']
export type ClosedBookYearConflict = Schemas['ClosedBookYearConflictDetail']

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

export function downloadBookCloseAttachment(
  year: number, version: number, attachment: BookCloseExpenseAttachment,
) {
  const id = encodeURIComponent(attachment.id)
  return downloadBlob(
    `/api/v1/book-years/${year}/versions/${version}/attachments/${id}/content`,
    attachment.filename ?? attachment.id,
  )
}
