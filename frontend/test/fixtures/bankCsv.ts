import type { components } from '../../src/api/schema'
import { needsReview, pending, rowId, sourceId, statementId } from './bankImport'

type S = components['schemas']
export const csvHeaders = [
  'TRANSACTION_DATE', 'VALUE_DATE', 'PAYMENT_TYPE', 'ENTRY_TYPE', 'COUNTERPARTY',
  'COUNTERPARTY_IBAN', 'STATUS', 'DESCRIPTION', 'REFERENCE', 'AMOUNT', 'CURRENCY',
  'BEFORE_BALANCE', 'AFTER_BALANCE',
]
export const mollieMapping = {
  columns: {
    amount: 'AMOUNT',
    currency: 'CURRENCY',
    direction: 'ENTRY_TYPE',
    booking_date: 'VALUE_DATE',
    value_date: 'VALUE_DATE',
    transaction_date: 'TRANSACTION_DATE',
    balance_before: 'BEFORE_BALANCE',
    balance_after: 'AFTER_BALANCE',
    description: 'DESCRIPTION',
    reference: 'REFERENCE',
    account_identifier: null,
    party: 'COUNTERPARTY', remittance: null,
  },
  delimiter: ';',
  decimal_separator: ',',
  grouping_separator: '.',
  date_format: 'DD-MM-YYYY',
  row_order: 'AUTO',
  amount_mode: 'SIGNED',
  credit_values: ['CREDIT', 'CRDT'],
  debit_values: ['DEBIT', 'DBIT'],
} satisfies S['BankCsvMapping']

export const csvInspection = {
  review_version: pending.review_version,
  delimiter: ';',
  headers: csvHeaders,
  suggestion: mollieMapping,
  ai_available: false,
  ai_headers: csvHeaders,
  diagnostics: [],
} satisfies S['BankCsvInspectionRead']

const bankCsvRow: S['BankCandidateRead'] = {
  id: rowId,
  source_location: { kind: 'ROW', row: 2 },
  booking_date: '2026-04-01',
  value_date: '2026-04-01',
  transaction_date: '2026-03-31',
  date_observations: [
    { source_label: 'VALUE_DATE', raw_value: '01-04-2026', observed_date: '2026-04-01', meaning: 'BOOKING' },
    { source_label: 'VALUE_DATE', raw_value: '01-04-2026', observed_date: '2026-04-01', meaning: 'VALUE' },
    { source_label: 'TRANSACTION_DATE', raw_value: '31-03-2026', observed_date: '2026-03-31', meaning: 'TRANSACTION' },
  ],
  amount: '-12.500',
  balance_before: '50.000',
  balance_after: '37.500',
  reference: null,
  description: 'Manual card receipt INV-TEST',
  csv: {
    currency: 'EUR',
    direction: 'DEBIT',
    fields: {
      TRANSACTION_DATE: '31-03-2026', VALUE_DATE: '01-04-2026', PAYMENT_TYPE: 'card',
      ENTRY_TYPE: 'DEBIT', COUNTERPARTY: 'Example cards', COUNTERPARTY_IBAN: 'NL69TEST0000000001',
      STATUS: 'BOOKED', DESCRIPTION: 'Manual card receipt INV-TEST', REFERENCE: '', AMOUNT: '-12,50',
      CURRENCY: 'EUR', BEFORE_BALANCE: '50,00', AFTER_BALANCE: '37,50',
    },
  },
}
export const csvGroup = {
  ...needsReview.statements[0]!,
  source_id: sourceId,
  account_identifier: null,
  currency: 'EUR',
  coverage_start: '2026-04-01',
  coverage_end: '2026-04-30',
  opening_balance: '45.000',
  closing_balance: '37.500',
  completeness: 'COMPLETE',
  extraction_complete: true,
  diagnostics: [],
  source_location: { kind: 'ROW', row: 1 },
  candidates: [bankCsvRow, {
    ...bankCsvRow,
    id: 'e40d10a2-e683-40e1-8a0b-78f5f7bd28bd',
    source_location: { kind: 'ROW', row: 3 },
    amount: '5.000', balance_before: '45.000', balance_after: '50.000',
    csv: {
      currency: 'EUR', direction: 'CREDIT',
      fields: { ...bankCsvRow.csv!.fields, AMOUNT: '5,00', ENTRY_TYPE: 'CREDIT', BEFORE_BALANCE: '45,00', AFTER_BALANCE: '50,00' },
    },
  }],
  csv: {
    mapping: mollieMapping,
    mapping_confirmed: false,
    mapping_source_id: null,
    mapping_version: null,
    resolved_order: 'DESCENDING',
    balance_check: 'MATCHED',
  },
} satisfies S['BankStatementGroupRead']

export const csvDryPreview = {
  ...pending, status: 'READY', completeness: 'COMPLETE', statements: [csvGroup],
} satisfies S['BankImportPreviewRead']

export const noSavedCsvMapping = {
  source_id: sourceId, version: 0, mapping: null, approved_at: null,
} satisfies S['BankCsvMappingRead']

export const savedCsvMapping = {
  ...noSavedCsvMapping,
  version: 1,
  mapping: mollieMapping,
  approved_at: '2026-12-01T13:00:00Z',
} satisfies S['BankCsvMappingRead']

export function csvConfirmed(
  reviewVersion = 2,
  saved: S['BankCsvMappingRead'] | null = savedCsvMapping,
): S['BankCsvConfirmationRead'] {
  return {
    preview: {
      ...csvDryPreview,
      review_version: reviewVersion,
      statements: [{
        ...csvGroup,
        csv: {
          ...csvGroup.csv,
          mapping_confirmed: true,
          mapping_source_id: saved?.source_id ?? null,
          mapping_version: saved?.version ?? null,
        },
      }],
    },
    saved_mapping: saved,
  }
}

export const brokenCsvChain = {
  code: 'BANK_CSV_BALANCE_CHAIN',
  severity: 'BLOCKING',
  message: 'Consecutive reported balances do not reconcile.',
  location: { kind: 'ROW', row: 2 },
} satisfies S['BankReviewDiagnostic']

export const csvMissingReview = {
  ...csvDryPreview,
  status: 'NEEDS_REVIEW',
  completeness: 'INCOMPLETE',
  statements: [{
    ...csvGroup,
    source_id: null,
    coverage_start: null,
    coverage_end: null,
    completeness: 'INCOMPLETE',
    diagnostics: [
      {
        code: 'BANK_CSV_SOURCE_REQUIRED', severity: 'BLOCKING', message: 'Confirm the statement source.',
        missing_field: { statement_id: statementId, field: 'source_id' },
        location: { kind: 'ROW', row: 1 },
      },
      {
        code: 'BANK_CSV_COVERAGE_REQUIRED', severity: 'BLOCKING', message: 'Confirm the coverage start.',
        missing_field: { statement_id: statementId, field: 'coverage_start' },
      },
      {
        code: 'BANK_CSV_COVERAGE_REQUIRED', severity: 'BLOCKING', message: 'Confirm the coverage end.',
        missing_field: { statement_id: statementId, field: 'coverage_end' },
      },
    ],
  }],
} satisfies S['BankImportPreviewRead']
