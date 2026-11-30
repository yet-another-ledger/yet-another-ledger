import { get } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type BookYearPreview = Schemas['BookYearPreview']
export type BookCloseIssue = Schemas['BookCloseIssue']
export type BookCloseBankCoverage = Schemas['BookCloseBankCoverage']
export type BookCloseVersionHistory = Schemas['BookCloseVersionHistory']
export type BookCloseVersionDetail = Schemas['BookCloseVersionDetail']

export function fetchBookYearPreview(year: number) {
  return get<BookYearPreview>(`/api/v1/book-years/${year}/preview`)
}

export function fetchBookCloseVersions(year: number) {
  return get<BookCloseVersionHistory>(`/api/v1/book-years/${year}/versions`)
}

export function fetchBookCloseVersion(year: number, version: number) {
  return get<BookCloseVersionDetail>(`/api/v1/book-years/${year}/versions/${version}`)
}
