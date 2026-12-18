import type { LocationQuery } from 'vue-router'
import { bookCloseReturnQuery } from './bookCloseNavigation'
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

export function resourceId(value: unknown) {
  if (typeof value === 'string' && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(value)) return value
}

export function bankReviewAccount(query: LocationQuery) {
  return query.review_account === 'all' ? 'all' : resourceId(query.review_account)
}

export function bankReviewLinkedAccount(query: LocationQuery) {
  const origin = bookCloseReturnQuery(query)
  if (origin && (resourceId(query.entry) || origin.return_close_group.startsWith('classification-'))) {
    return resourceId(query.account)
  }
}

export function bankReviewAccountForLink(query: LocationQuery, destination: LocationQuery): string | undefined {
  const override = bankReviewAccount(query)
  if (override) return override
  const account = bankReviewLinkedAccount(query)
  if (account !== bankReviewLinkedAccount(destination)) return account ?? 'all'
}

export function bankReviewListQuery(query: LocationQuery) {
  const { year, view, page } = bankReviewScope(query)
  return {
    account: resourceId(query.account),
    review_account: bankReviewAccount(query),
    year: year?.toString(),
    view,
    page: page?.toString(),
    ...bookCloseReturnQuery(query),
  }
}

export function bankReviewQuery(entry: string, query: LocationQuery) {
  return {
    ...bankReviewListQuery(query), entry, movement: resourceId(query.movement),
    review_account: bankReviewAccountForLink(query, { ...query, entry }),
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
