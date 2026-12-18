import type { LocationQuery, LocationQueryRaw, RouteLocationRaw } from 'vue-router'
import type { BookCloseIssue } from '../../api/bookYears'
import { bankReviewAccountForLink, bankReviewListQuery, resourceId } from '../../router/bankReviewNavigation'
import { bookCloseDrilldownQuery } from '../../router/bookCloseNavigation'
import { bankAccountLink } from './useBookBankAccountDisplay'

export function annualWorksheetLink(year: number, anchor?: string, query?: LocationQueryRaw): RouteLocationRaw {
  return { name: 'report-income-tax', query: { ...query, year: String(year) }, hash: anchor ? `#${anchor}` : '' }
}

export function filingWorksheetLink(year: number): RouteLocationRaw {
  return { name: 'report-income-tax-filing', params: { year } }
}

export function filingRevisionLink(year: number, version: number): RouteLocationRaw {
  return { name: 'report-income-tax-filing-revision', params: { year, version } }
}

export function bookVersionLink(year: number, version: number, hash?: string): RouteLocationRaw {
  return { name: 'report-book-year-version', params: { year, version }, hash }
}

export const bookAccrualSourceAnchorPrefix = 'accrual-source-'

export function bookAccrualSourceAnchor(id: string): string {
  return bookAccrualSourceAnchorPrefix + id
}

export const bookBankEntryAnchorPrefix = 'bank-entry-'

export function bookBankEntryAnchor(id: string): string {
  return bookBankEntryAnchorPrefix + id
}

export const bookBankAccountAnchorPrefix = 'bank-account-'

export function bookBankAccountAnchor(id: string): string {
  return bookBankAccountAnchorPrefix + id
}

export const bookOwnerMovementAnchorPrefix = 'owner-movement-'

export function bookOwnerMovementAnchor(id: string): string {
  return bookOwnerMovementAnchorPrefix + id
}

export function bookComparisonLink(year: number, version: number, previousVersion: number): RouteLocationRaw {
  return { name: 'report-book-year-comparison', params: { year, version, previousVersion } }
}

export function bankImportLink(id: string): RouteLocationRaw {
  return { name: 'bank-import-preview', params: { id } }
}

export function bankEntryLink(id: string, account?: string | null, year?: number): RouteLocationRaw {
  return { name: 'bank-ledger', query: { entry: id, account: account ?? undefined, year: year?.toString() } }
}

export function bookCloseIssueLink(issue: BookCloseIssue, returnYear = issue.year): RouteLocationRaw | undefined {
  const { code, resolution } = issue
  const { kind, year, row_id: row, resource_id: resource, position, bank_source_id: account } = resolution
  switch (kind) {
    case 'bank_source': {
      const sourceId = resource || account
      return sourceId ? bankAccountLink(sourceId) : { name: 'bank-ledger' }
    }
    case 'bank_import':
      return resource ? bankImportLink(resource) : { name: 'bank-imports' }
    case 'bank_entry':
      return resource ? {
        name: 'bank-ledger',
        query: {
          entry: resource, account: account ?? undefined, year: year.toString(),
          view: code === 'classification_unresolved' ? 'unclassified'
            : code === 'optional_business_link_missing' ? 'classified' : 'needs_review',
          return_close_year: returnYear.toString(), return_close_group: issue.severity,
        },
      } : { name: 'bank-ledger' }
    case 'fixed_asset':
      return { name: 'fixed-asset-register', query: { asset: resource, year: String(year) } }
    case 'book_amount':
      return annualWorksheetLink(year, row && position ? `book-row-${row}-${position}` : 'book-balance-heading')
    case 'vat_balance':
      return annualWorksheetLink(year, 'book-vat-balance')
    case 'private_funding':
      return {
        name: 'bank-ledger',
        query: {
          funding_year: year.toString(), funding_source: resource,
          return_close_year: returnYear.toString(), return_close_group: issue.severity,
        },
      }
    case 'income_tax_row':
      return annualWorksheetLink(year, row ? `income-tax-row-${row}` : 'unmapped-title')
    case 'filing':
      return filingWorksheetLink(year)
    case 'worksheet':
      if (row && position) return annualWorksheetLink(year, `book-row-${row}-${position}`)
      if (code === 'equity_difference') return annualWorksheetLink(year, 'book-equity-heading')
      if (code === 'opening_balance_difference' || code === 'closing_balance_difference') {
        return annualWorksheetLink(year, `book-total-difference-${code === 'opening_balance_difference' ? 'opening' : 'closing'}`)
      }
      if (code === 'accounting_basis_unavailable') return annualWorksheetLink(year, 'accrued-figures-title')
      if (code === 'profit_loss_input_needs_review') return annualWorksheetLink(year, 'unmapped-title')
      return annualWorksheetLink(year, 'book-balance-heading')
    case 'book_year':
      if (code === 'already_closed') return { name: 'report-book-year-versions', params: { year } }
      if (code === 'opening_undocumented') return annualWorksheetLink(year, 'book-balance-heading')
      if (code === 'predecessor_not_closed') return { name: 'report-book-year-preview', params: { year } }
  }
}

export function privateFundingReturnQuery(year: number, query: LocationQuery) {
  const { year: scope, account, review_account: _reviewAccount, ...list } = bankReviewListQuery(query)
  return {
    ...list,
    return_funding_year: String(year), return_funding_scope: scope,
    return_funding_source: resourceId(query.funding_source),
    return_funding_account: account,
    return_funding_review_account: bankReviewAccountForLink(query, { ...query, entry: null }),
  }
}

export function privateFundingReturn(query: LocationQuery): RouteLocationRaw | undefined {
  const year = query.return_funding_year
  if (typeof year !== 'string' || !/^\d{4}$/.test(year)) return
  const numericYear = Number(year)
  if (numericYear < 2000 || numericYear > 2100) return
  return {
    name: 'bank-ledger',
    query: {
      ...bankReviewListQuery({
        ...query, year: query.return_funding_scope,
        account: query.return_funding_account, review_account: query.return_funding_review_account,
      }),
      funding_year: year,
      funding_source: resourceId(query.return_funding_source),
    },
  }
}

type BookCloseGroup = NonNullable<import('../../api/bookYears').BookYearPreview['issue_groups']>[number]

function withBookCloseReturn(to: RouteLocationRaw, year: number, group: string, query: LocationQuery): RouteLocationRaw {
  if (typeof to === 'string') return to
  return { ...to, query: { ...to.query, ...bookCloseDrilldownQuery(year, group, query) } }
}

export function groupedBookCloseIssueLink(issue: BookCloseIssue, year: number, group: string, query: LocationQuery) {
  const to = bookCloseIssueLink(issue, year)
  return to && withBookCloseReturn(to, year, group, query)
}

export function bookCloseGroupLink(group: BookCloseGroup, query: LocationQuery): RouteLocationRaw | undefined {
  const { kind, scope, key } = group
  const year = scope.year
  const annualQuery = { year: String(year) }
  let to: RouteLocationRaw
  switch (kind) {
    case 'classification':
      to = {
        name: 'bank-ledger',
        query: { ...annualQuery, account: scope.bank_source_id ?? undefined, view: 'unclassified' },
        hash: '#bank-entries',
      }
      break
    case 'book_inputs': to = annualWorksheetLink(year, 'book-balance-heading'); break
    case 'balances': to = annualWorksheetLink(year, 'book-equity-heading'); break
    case 'coverage': to = { name: 'bank-ledger', query: annualQuery, hash: '#bank-accounts' }; break
    case 'opening': to = annualWorksheetLink(year, 'book-balance-heading'); break
    case 'assets': to = { name: 'fixed-asset-register', query: annualQuery }; break
    case 'funding': to = { name: 'bank-ledger', query: { funding_year: String(year) } }; break
    case 'vat': to = annualWorksheetLink(year, 'book-vat-balance'); break
    case 'filing': to = filingWorksheetLink(year); break
    default: return
  }
  return withBookCloseReturn(to, year, key, query)
}
