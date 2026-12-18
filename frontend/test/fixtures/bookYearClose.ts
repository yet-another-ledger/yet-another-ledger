import type { components } from '../../src/api/schema'
import { bankAccountId, bankEntryId, bankImportId, bookBasis, commonBook, priorCloseId, withBook } from './bookBalance'
import { expense, secondEdition, supported } from './incomeTax'

type S = components['schemas']
const actor = '10000000-0000-4000-8000-000000000001'
const laterId = '10000000-0000-4000-8000-000000000002'
const versionTwoId = '10000000-0000-4000-8000-000000000003'
const candidateId = '10000000-0000-4000-8000-000000000004'
const statementId = '10000000-0000-4000-8000-000000000005'
const laterLinkId = '10000000-0000-4000-8000-000000000006'
export const manualMovementId = '10000000-0000-4000-8000-000000000007'
export const fixedAssetEvidence = {
  asset_id: '10000000-0000-4000-8000-000000000008',
  acquisition_expense_id: '10000000-0000-4000-8000-000000000009',
  register_version: 2, acquisition_on: '2026-01-04', in_service_on: '2026-01-10',
  acquisition_cost: '600.00', residual_value: '0.00', useful_life_years: 5,
  use_type: 'MIXED_USE', default_business_percentage: '80.000',
  annual_use_id: '10000000-0000-4000-8000-000000000010', annual_use_version: 3,
  estimated_business_percentage: '75.000', actual_business_percentage: '62.500',
} satisfies S['BookCloseFixedAssetEvidence']

export const worksheet = withBook(supported, commonBook)
export const closeYear = worksheet.balance_sheet.book_year
const edition = supported.edition

const payout = {
  code: 'optional_business_link_missing', severity: 'notice', year: 2026, amount: '118.00',
  source: { kind: 'bank_entry', id: bankEntryId, reference: 'Classified Mollie payout', bank_source_id: bankAccountId },
  resolution: { kind: 'bank_entry', year: 2026, resource_id: bankEntryId, bank_source_id: bankAccountId },
} satisfies S['BookCloseIssue']

export function closeIssueGroup(
  kind: S['BookCloseGroupKind'], issueIndices: number[][],
  options: { year?: number; account?: string; notice?: boolean; deferred?: boolean } = {},
): S['BookCloseIssueGroup'] {
  const { year = 2026, account, notice, deferred } = options
  return {
    key: account ? `${kind}-${account}` : kind, kind,
    scope: { year, starts_on: `${year}-01-01`, ends_on: `${year}-12-31`, bank_source_id: account },
    count: issueIndices.length, blocker_count: notice ? 0 : issueIndices.length,
    notice_count: notice ? issueIndices.length : 0,
    sources: issueIndices.map(issue_indices => ({ issue_indices, deferred })),
  }
}

export const readyPreview = {
  book_year: closeYear, state: 'open', active_version: null, latest_version: 0, basis_version: bookBasis,
  earliest_close_at: '2027-01-01T00:00:00+01:00', close_timezone: 'Europe/Amsterdam',
  ready: true, issues: [payout], worksheet,
  issue_groups: [closeIssueGroup('optional_links', [[0]], { notice: true })],
  coverage: [{
    source_id: bankAccountId, label: 'Synthetic savings', iban: 'NL91ABNA0417164300', opening_revision: 1,
    opening: { status: 'verified', signed_balance: '1000.00', asset_amount: '1000.00', overdraft_amount: '0.00', evidence: [] },
    closing: { status: 'verified', signed_balance: '1198.00', asset_amount: '1198.00', overdraft_amount: '0.00', evidence: [] },
    periods: [{ start: '2026-01-01', end: '2026-12-31', status: 'verified', import_id: bankImportId, review_version: 2 }],
  }],
} satisfies S['BookYearPreview']

export const blockedPreview = {
  ...readyPreview, ready: false,
  worksheet: withBook(supported, { ...commonBook, closing_totals: { ...commonBook.closing_totals, difference: '1.00' } }),
  issues: [{
    code: 'closing_balance_difference', severity: 'blocker', year: 2026, amount: '1.00',
    source: { kind: 'book_year', id: closeYear.id, position: 'closing' },
    resolution: { kind: 'worksheet', year: 2026, position: 'closing' },
  }, payout],
  issue_groups: [closeIssueGroup('balances', [[0]]), closeIssueGroup('optional_links', [[1]], { notice: true })],
} satisfies S['BookYearPreview']

export const savedVersion = {
  book_year: closeYear,
  metadata: {
    id: priorCloseId, version: 1, closed_at: '2027-01-01T00:00:00+01:00', actor_id: actor, basis_version: bookBasis,
    country_code: 'NL', availability: 'supported', availability_key: 'incomeTax.availability.supported', edition,
  },
  worksheet: { ...worksheet, basis_status: 'finalized' },
  coverage: readyPreview.coverage,
  at_close_evidence: {
    book_rows: [{ row_id: 'trade_creditors', position: 'closing', evidence: [{
      kind: 'book_supplement', source_id: 'SUP-AT-CLOSE', reference: 'Unpaid supplier at close',
      explanation_key: 'incomeTax.balance.evidence.book_supplement', amount: '30.00', effective_on: '2026-12-31',
    }] }],
    accrual_sources: [expense],
    bank_entries: [{
      entry_id: bankEntryId, source_id: bankAccountId, amount: '118.00', booking_on: '2026-06-30',
      accounting_year: 2026, classification: 'PLATFORM_SETTLEMENT', classification_version: 3, link_version: 1,
      classification_revision: {
        version: 3, classification: 'PLATFORM_SETTLEMENT', action: 'CLASSIFY',
        reason: 'Reviewed the platform payout at close', actor_id: actor, changed_at: '2026-12-31T23:00:00+01:00',
        manual_movement_id: null, counterpart_entry_id: null, recognized_date: '2026-06-30', opening_version: null,
      },
      link_revision: {
        version: 1, action: 'REMOVE', reason: 'Removed an earlier optional link', actor_id: actor,
        changed_at: '2026-12-31T23:30:00+01:00', link: { targets: [], bank_amount: '118.00', business_amount: '120.00', difference: '-2.00' },
      },
      observations: [{ original: null, reviewed: {
        import_id: bankImportId, review_version: 2, statement_id: statementId, candidate_id: candidateId,
        filename: 'captured-statement.csv', format: 'CSV', location: { kind: 'ROW', row: 3 },
        amount: '118.00', booking_date: '2026-06-30', value_date: null, transaction_date: null,
        balance_before: null, balance_after: null, description: 'Captured processor payout row', reference: 'CAP-1',
      } }],
    }],
    book_supplement_revisions: [], allocation_revisions: [],
    owner_movements: [{
      id: manualMovementId, version: 1, origin: 'MANUAL', status: 'ACTIVE', movement_date: '2026-01-03',
      direction: 'CONTRIBUTION', amount: '100.00', explanation: 'Captured owner contribution',
      evidence: 'SYNTH-OWNER-CONTRIBUTION', bank_entry_id: null, bank_effect: null,
    }],
    fixed_assets: [fixedAssetEvidence],
  },
  subsequent_evidence: [{
    id: laterId, kind: 'original', actor_id: actor, added_at: '2027-01-02T00:00:00+01:00',
    reference: 'Later corroborating bank statement', reason: 'Extra original for the same coverage',
    import_id: bankImportId, import_revision: 4,
  }, {
    id: laterLinkId, kind: 'trace_link', actor_id: actor, added_at: '2027-01-03T00:00:00+01:00',
    reference: 'Later trace-only settlement link', reason: 'Matched the established payout', entry_id: bankEntryId, link_revision: 2,
  }],
} satisfies S['BookCloseVersionDetail']

export const newerVersion = {
  ...savedVersion,
  metadata: {
    ...savedVersion.metadata, id: versionTwoId, version: 2, closed_at: '2027-02-01T00:00:00+01:00',
    country_code: 'BE', availability: 'supported', availability_key: 'incomeTax.availability.supported', edition: secondEdition.edition,
  },
  worksheet: withBook(secondEdition, commonBook),
  subsequent_evidence: [],
} satisfies S['BookCloseVersionDetail']

export const emptyHistory = {
  book_year: closeYear, state: 'open', active_version: null, latest_version: 0, versions: [],
} satisfies S['BookCloseVersionHistory']

export const history = {
  book_year: closeYear, state: 'closed', active_version: 2, latest_version: 2,
  versions: [newerVersion.metadata, savedVersion.metadata],
} satisfies S['BookCloseVersionHistory']
