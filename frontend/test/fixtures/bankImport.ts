import type { components } from '../../src/api/schema'

type S = components['schemas']
export const importId = '1e10a40e-df3e-403e-9eca-771e764fc435'
export const sourceId = '2f61cdf6-e505-43c1-a259-bb766c9b2557'
export const statementId = '7971b752-926b-4481-b030-cb375fe52a25'
export const rowId = 'bf8bc655-19db-4d85-811d-bf510ea914ea'
export const emptyInbox: S['BankImportListRead'] = { items: [] }

const summary: S['BankImportSummaryRead'] = {
  id: importId,
  file: {
    id: '36531e69-dd75-4f19-91bb-15182f8052a2',
    filename: 'synthetic-november.csv',
    format: 'CSV',
    content_type: 'text/csv',
    size_bytes: 136,
    sha256: '4a128ca3936cb0e99c77a2861508fe777e9bf6e577c2f0066dae006c2ec423bff',
  },
  source_id: sourceId,
  status: 'PENDING_EXTRACTION',
  review_version: 1,
  completeness: 'PENDING',
  created_at: '2026-12-01T08:00:00Z',
}

export const firstUpload: S['BankImportUploadRead'] = { item: summary, duplicate: false }
export const repeatedUpload: S['BankImportUploadRead'] = { item: summary, duplicate: true }
export const pending: S['BankImportPreviewRead'] = { ...summary, diagnostics: [], statements: [] }

const firstCandidate: S['BankCandidateRead'] = {
  id: rowId,
  source_location: { kind: 'ROW', row: 2 },
  date_observations: [
    { source_label: 'Booking', raw_value: '2026-11-02', observed_date: '2026-11-02', meaning: 'BOOKING' },
    { source_label: 'Value', raw_value: '2026-11-02', observed_date: '2026-11-02', meaning: 'VALUE' },
    { source_label: 'Card date', raw_value: '2026-10-31', observed_date: '2026-10-31', meaning: 'TRANSACTION' },
  ],
  booking_date: '2026-11-02',
  value_date: '2026-11-02',
  transaction_date: '2026-10-31',
  amount: '-4.20',
  balance_before: '-10.00',
  balance_after: '-14.20',
  description: 'Synthetic card payment',
  reference: 'TEST-A',
}
const statement: S['BankStatementGroupRead'] = {
  id: statementId,
  source_id: sourceId,
  account_identifier: 'SYNTHETIC-A',
  currency: 'EUR',
  coverage_start: '2026-11-01',
  coverage_end: '2026-11-30',
  opening_balance: '-10.00',
  closing_balance: '-13.00',
  source_location: null,
  completeness: 'INCOMPLETE',
  diagnostics: [
    { code: 'BANK_BOOKING_DATE_UNKNOWN', severity: 'WARNING', message: 'Booking date is unknown.' },
  ],
  candidates: [
    firstCandidate,
    {
      id: 'cd773b05-2865-442a-acea-b644a6489a7c',
      source_location: { kind: 'ROW', row: 3 },
      date_observations: [
        { source_label: 'Card date', raw_value: '2026-11-10', observed_date: '2026-11-10', meaning: 'TRANSACTION' },
      ],
      booking_date: null,
      value_date: null,
      transaction_date: '2026-11-10',
      amount: '1.20',
      balance_before: '-14.20',
      balance_after: '-13.00',
      description: null,
      reference: null,
    },
  ],
}
export const needsReview: S['BankImportPreviewRead'] = {
  ...summary,
  status: 'NEEDS_REVIEW',
  completeness: 'INCOMPLETE',
  review_version: 2,
  diagnostics: [],
  statements: [statement],
}
export const revision: S['BankImportRevisionRequest'] = {
  expected_review_version: 2,
  reason: 'Checked the original',
  statements: [{ id: statementId, candidates: [{ id: rowId, description: 'Corrected description' }] }],
}
export const revised: S['BankImportPreviewRead'] = {
  ...needsReview,
  review_version: 3,
  statements: [{
    ...statement,
    candidates: [{ ...firstCandidate, description: 'Corrected description' }, statement.candidates[1]!],
  }],
}
export const stale: S['BankImportConflictResponse'] = {
  detail: { code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'NEEDS_REVIEW' },
}
export const discard: S['BankImportVersionRequest'] = { expected_review_version: 3 }
export const discarded: S['BankImportPreviewRead'] = {
  ...revised,
  review_version: 4,
  status: 'DISCARDED',
}
export const noLongerEditable: S['BankImportConflictResponse'] = {
  detail: { code: 'BANK_IMPORT_NOT_EDITABLE', current_review_version: 4, status: 'DISCARDED' },
}
