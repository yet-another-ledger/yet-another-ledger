import { ApiError, get, post, put } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type IncomeTaxWorksheet = Schemas['IncomeTaxWorksheet']
export type IncomeTaxRow = Schemas['IncomeTaxRow']
export type IncomeTaxSource = Schemas['IncomeTaxSource']
export type IncomeTaxAllocationCommand = Schemas['IncomeTaxAllocationCommand']
export type IncomeTaxAllocationIssue = Schemas['IncomeTaxAllocationIssue']
export type IncomeTaxAllocationErrorCode = Schemas['IncomeTaxAllocationErrorCode']
export type IncomeTaxSupplementDecision = Schemas['IncomeTaxSupplementEdit']['decision']

function reportPath(year: number) {
  return `/api/v1/reports/income-tax/${year}`
}

export function fetchIncomeTaxWorksheet(year: number) {
  return get<IncomeTaxWorksheet>(reportPath(year))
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
