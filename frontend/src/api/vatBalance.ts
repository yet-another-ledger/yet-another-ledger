import { get, post, put } from './http'
import type { components } from './schema'

type Schema = components['schemas']

export type VatBalance = Schema['VatBalancePreview']
export type VatBalanceSavedBasis = Schema['VatBalanceSavedBasis']
export type VatBalanceSaveCommand = Schema['VatBalanceSaveCommand']
export type VatBalanceConflict = Schema['VatBalanceConflict']
export type VatBalanceCommand = Schema['VatBalancePreviewCommand']
export type VatEvidence = Schema['VatEvidence']
export type VatPeriod = Schema['VatPeriod']
export type VatManualDraft = Schema['VatManualBalance-Input']
export type VatQuarter = Schema['VatBalanceQuarter']

function path(year: number) {
  return `/api/v1/reports/income-tax/${year}/vat-balance`
}

export function fetchVatBalance(year: number) {
  return get<VatBalance>(path(year))
}

export function previewVatBalance(year: number, draft: VatBalanceCommand) {
  return post<VatBalance>(`${path(year)}/preview`, draft)
}

export function saveVatBalance(year: number, draft: VatBalanceSaveCommand) {
  return put<VatBalance>(path(year), draft)
}
