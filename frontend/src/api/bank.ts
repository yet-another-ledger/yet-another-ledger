import { ApiError, get, post } from './http'
import type { components } from './schema'

type BankSchemas = components['schemas']
export type BankSource = BankSchemas['BankSourceRead']
export type BankLedger = BankSchemas['BankLedgerRead']
type BankConflict = BankSchemas['BankOpeningConflictDetail'] | BankSchemas['BankSourceConflictDetail']

export function readBankLedger(): Promise<BankLedger> {
  return get<BankLedger>('/api/v1/bank/entries')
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
