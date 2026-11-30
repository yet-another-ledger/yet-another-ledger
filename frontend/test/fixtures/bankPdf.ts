import type { components } from '../../src/api/schema'
import { needsReview, rowId, statementId } from './bankImport'

type Bank = components['schemas']
type Page = Bank['BankPdfPageRead']
export const scanRowId = '784c88e1-8ce8-4488-950a-4203de388cad'
export const annualPdfFilename = 'synthetic-annual-2026.pdf'

export function pdfPage(page: number, status: Page['status'], updates: Partial<Page> = {}): Page {
  return {
    page_number: page, source_location: { kind: 'PAGE', page },
    status, failure: null, observations: [], suggestions: [], attempt: null,
    ...updates,
  }
}

export const printedDateRow: Bank['BankCandidateRead'] = {
  id: rowId,
  source_location: { kind: 'PAGE', page: 1, row: 1 },
  date_observations: [
    {
      source_label: 'Date', raw_value: '31-12-2025', observed_date: '2025-12-31', meaning: 'TRANSACTION',
      source_location: { kind: 'PAGE', page: 1, row: 1 },
    },
  ],
  booking_date: null,
  value_date: null,
  transaction_date: '2025-12-31',
  amount: '-4.20',
  balance_before: null,
  balance_after: '95.80',
  description: 'Synthetic market',
  reference: null,
  pdf: {
    transaction_type: 'Card payment',
    money_in: null,
    money_out: '€ 4,20',
    balance_after: '€ 95,80',
  },
}

export const scannedSuggestion: Bank['BankCandidateRead'] = {
  ...printedDateRow,
  id: scanRowId,
  source_location: { kind: 'PAGE', page: 2, row: 1 },
  date_observations: [],
  transaction_date: '2026-12-31',
  amount: '40.00',
  description: 'Synthetic scanned transfer',
  balance_after: '135.80',
  pdf: { transaction_type: 'Transfer', money_in: '€ 40,00', money_out: null, balance_after: '€ 135,80' },
}

export const annualPage = pdfPage(1, 'TEXT_EXTRACTED', {
  observations: [
    { source_label: 'Period', raw_value: '01-01-2026 to 31-12-2026', source_location: { kind: 'PAGE', page: 1 } },
    { source_label: 'Opening balance', raw_value: '€ 100,00', source_location: { kind: 'PAGE', page: 1 } },
    { source_label: 'Closing balance', raw_value: '€ 135,80', source_location: { kind: 'PAGE', page: 1 } },
  ],
})

export function pdfPreview(
  pages: Page[],
  completed: number,
  candidates: Bank['BankCandidateRead'][] = [printedDateRow],
  summaryOnly = false,
): Bank['BankImportPreviewRead'] {
  return {
    ...needsReview,
    source_id: null,
    file: { ...needsReview.file, format: 'PDF', filename: annualPdfFilename, content_type: 'application/pdf' },
    pdf: { total_pages: pages.length, completed_pages: completed, summary_only: summaryOnly, pages },
    statements: [{
      id: statementId, account_identifier: null, currency: 'EUR', source_id: null,
      coverage_start: '2026-01-01', coverage_end: '2026-12-31',
      opening_balance: '100.00', closing_balance: '135.80',
      source_location: { kind: 'PAGE', page: 1 },
      completeness: 'INCOMPLETE', diagnostics: [], candidates, extraction_complete: pages.length === completed,
    }],
  }
}
