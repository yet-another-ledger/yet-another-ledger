import type { LocationQuery } from 'vue-router'
import type { BankReviewView } from '../api/bank'

const bankReviewViews: readonly BankReviewView[] = [
  'all', 'unclassified', 'high_confidence', 'no_match', 'needs_review', 'deferred', 'classified',
]

function wholeNumber(value: unknown, min: number, max: number): number | undefined {
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return
  const parsed = Number(value)
  if (parsed >= min && parsed <= max) return parsed
}

export function bankReviewScope(query: LocationQuery) {
  return {
    year: wholeNumber(query.year, 2000, 2100),
    view: bankReviewViews.find(view => view === query.view),
    page: wholeNumber(query.page, 1, Number.MAX_SAFE_INTEGER),
  }
}

function resourceId(value: unknown) {
  if (typeof value === 'string' && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value)) return value
}

export function bankReviewQuery(entry: string, query: LocationQuery) {
  const { year, view, page } = bankReviewScope(query)
  const closeGroup = query.return_close_group
  const closeYear = wholeNumber(query.return_close_year, 2000, 2100)
  const hasCloseReturn = closeYear !== undefined && (closeGroup === 'blocker' || closeGroup === 'notice')
  return {
    entry,
    account: resourceId(query.account),
    movement: resourceId(query.movement),
    year: year?.toString(),
    view,
    page: page?.toString(),
    return_close_year: hasCloseReturn ? closeYear.toString() : undefined,
    return_close_group: hasCloseReturn ? closeGroup : undefined,
  }
}

export function expenseBankReturn(query: LocationQuery) {
  const entry = query.return === 'bank-review' ? resourceId(query.entry) : undefined
  if (entry) return { name: 'bank-ledger', query: bankReviewQuery(entry, query) }
}

export function purchaseTabQuery(query: LocationQuery) {
  const destination = expenseBankReturn(query)
  return destination
    ? { tab: 'purchase', return: 'bank-review', ...destination.query }
    : { tab: 'purchase' }
}
