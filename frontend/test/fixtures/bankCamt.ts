import type { components } from '../../src/api/schema'
import { importId, rowId, sourceId, statementId } from './bankImport'

type S = components['schemas']
const xml = (xml_path: string): S['BankEvidenceLocation'] => ({ kind: 'XML', xml_path })
const messagePath = '/Document[1]/BkToCstmrStmt[1]'
const statementPath = `${messagePath}/Stmt[1]`
const entryPath = `${statementPath}/Ntry[1]`
const detailPath = `${entryPath}/NtryDtls[1]/TxDtls[1]`
export const batchAccount = 'NL69TEST0000000001'
export const quietAccount = 'NL42TEST0000000002'
export const quietStatementId = 'b565ad12-9aaa-4f38-b185-5d926ab2f578'
export const quietSourceId = '540dc98f-9c19-4fb7-a6c5-c07050f60bd5'

const original: S['BankImportFileRead'] = {
  id: '36531e69-dd75-4f19-91bb-15182f8052a2',
  filename: 'synthetic-batch-08.xml',
  format: 'CAMT',
  content_type: 'application/xml',
  size_bytes: 1692,
  sha256: '4'.repeat(64),
}

const summary: S['BankImportSummaryRead'] = {
  id: importId,
  file: original,
  source_id: null,
  status: 'READY',
  review_version: 2,
  completeness: 'COMPLETE',
  created_at: '2026-03-01T08:00:00Z',
}

function boundary(path: string, index: number, day: string, amount: string): S['BankCamtBoundaryRead'] {
  const balancePath = `${path}/Bal[${index}]`
  return {
    source_location: xml(balancePath),
    date_location: xml(`${balancePath}/Dt[1]/Dt[1]`),
    raw_date: day,
    observed_date: day,
    amount,
    currency: 'EUR',
  }
}

const candidate: S['BankCandidateRead'] = {
  id: rowId,
  source_location: xml(entryPath),
  booking_date: '2026-01-03',
  value_date: '2026-01-02',
  transaction_date: null,
  date_observations: [
    {
      source_label: 'BookgDt/DtTm',
      raw_value: '2026-01-03T01:20:00+01:00',
      observed_date: '2026-01-03',
      meaning: 'BOOKING',
      source_location: xml(`${entryPath}/BookgDt[1]/DtTm[1]`),
    },
    {
      source_label: 'ValDt/Dt',
      raw_value: '2026-01-02',
      observed_date: '2026-01-02',
      meaning: 'VALUE',
      source_location: xml(`${entryPath}/ValDt[1]/Dt[1]`),
    },
  ],
  amount: '100.00',
  balance_before: null,
  balance_after: null,
  description: 'Synthetic grouped receipt',
  reference: 'DEMO-ENTRY',
}

const batchEntry: S['BankCamtEntryRead'] = {
  currency: 'EUR',
  direction: 'CRDT',
  reported_amount: { amount: '100.00', raw_value: '100.00', currency: 'EUR', source_location: xml(`${entryPath}/Amt`) },
  remittance: ['Synthetic grouped receipt'],
  references: [{ kind: 'NtryRef', value: 'DEMO-ENTRY', location: xml(`${entryPath}/NtryRef[1]`) }],
  transaction_details: [
    {
      source_location: xml(detailPath),
      amount: '60.00',
      currency: 'EUR',
      direction: 'CRDT',
      remittance: ['Synthetic part one'],
      references: [{ kind: 'TxId', value: 'DEMO-DETAIL-1', location: xml(`${detailPath}/Refs[1]/TxId[1]`) }],
      date_observations: [{
        source_label: 'RltdDts/TxDtTm',
        raw_value: '2025-12-31T23:23:00+01:00',
        observed_date: '2025-12-31',
        meaning: 'TRANSACTION',
        source_location: xml(`${detailPath}/RltdDts[1]/TxDtTm[1]`),
      }],
    },
    {
      source_location: xml(`${entryPath}/NtryDtls[1]/TxDtls[2]`),
      amount: '40.00',
      currency: 'EUR',
      direction: 'CRDT',
      remittance: [],
      references: [],
      date_observations: [],
    },
  ],
}

const batchCamt: S['BankCamtStatementRead'] = {
  version: 'camt.053.001.08',
  statement_reference: 'TEST-JANUARY',
  account_iban: batchAccount,
  balance_check: 'MATCHED',
  booked_movement: '100.00',
  opening_boundary: boundary(statementPath, 1, '2026-01-01', '-20.00'),
  closing_boundary: boundary(statementPath, 2, '2026-01-31', '80.00'),
}

const batch: S['BankStatementGroupRead'] = {
  id: statementId,
  source_id: sourceId,
  account_identifier: batchAccount,
  currency: 'EUR',
  coverage_start: '2026-01-01',
  coverage_end: '2026-01-31',
  opening_balance: '-20.00',
  closing_balance: '80.00',
  source_location: xml(statementPath),
  completeness: 'COMPLETE',
  diagnostics: [],
  candidates: [{ ...candidate, camt: batchEntry }],
  extraction_complete: true,
  camt: batchCamt,
}

const quietPath = `${messagePath}/Stmt[2]`
const quiet: S['BankStatementGroupRead'] = {
  ...batch,
  id: quietStatementId,
  source_id: quietSourceId,
  account_identifier: quietAccount,
  coverage_start: '2026-02-01',
  coverage_end: '2026-02-28',
  opening_balance: '-15.00',
  closing_balance: '-15.00',
  source_location: xml(quietPath),
  candidates: [],
  camt: {
    ...batchCamt,
    statement_reference: 'TEST-FEBRUARY',
    account_iban: quietAccount,
    booked_movement: '0',
    opening_boundary: boundary(quietPath, 1, '2026-02-01', '-15.00'),
    closing_boundary: boundary(quietPath, 2, '2026-02-28', '-15.00'),
  },
}

export const camtUpload: S['BankImportUploadRead'] = { item: summary, duplicate: false }
export const batchPreview: S['BankImportPreviewRead'] = { ...summary, diagnostics: [], statements: [batch, quiet] }

const externalPath = `${entryPath}/AddtlInfInd`
const remittancePath = `${detailPath}/RmtInf`
const firstDocumentPath = `${remittancePath}/Strd[1]/RfrdDocInf[1]`
const separatelyReportedDetail: S['BankCamtTransactionDetail'] = {
  ...batchEntry.transaction_details[0]!,
  remittance: [],
  remittance_documents: [{
    number: 'DEMO-INVOICE-01',
    source_location: xml(`${firstDocumentPath}/Nb`),
    type_fields: [{ kind: 'Cd', value: 'CINV', location: xml(`${firstDocumentPath}/Tp/CdOrPrtry/Cd`) }],
  }, {
    number: 'DEMO-INVOICE-02',
    source_location: xml(`${remittancePath}/Strd[1]/RfrdDocInf[2]/Nb`),
    type_fields: [],
  }, {
    number: 'DEMO-INVOICE-01',
    source_location: xml(`${remittancePath}/Strd[2]/RfrdDocInf[1]/Nb`),
    type_fields: [],
  }],
}

export const externalDetailsPreview: S['BankImportPreviewRead'] = {
  ...batchPreview,
  statements: [{
    ...batch,
    candidates: [{
      ...candidate,
      description: null,
      reference: null,
      camt: {
        ...batchEntry,
        remittance: [],
        references: [],
        external_details: {
          source_location: xml(externalPath),
          message_fields: [
            { kind: 'MsgNmId', value: 'camt.054.001.08', location: xml(`${externalPath}/MsgNmId`) },
            { kind: 'MsgId', value: 'DEMO-EXTERNAL-DETAILS', location: xml(`${externalPath}/MsgId`) },
          ],
        },
        transaction_details: [separatelyReportedDetail],
        entry_details: [{
          source_location: xml(`${entryPath}/NtryDtls[1]`),
          batch: {
            source_location: xml(`${entryPath}/NtryDtls[1]/Btch`),
            references: [],
            transaction_count: null,
            raw_transaction_count: null,
            amount: '100.00',
            currency: 'EUR',
            direction: 'CRDT',
          },
          transaction_details: [separatelyReportedDetail],
        }],
      },
    }],
  }, quiet],
}

export const debitPreview: S['BankImportPreviewRead'] = {
  ...batchPreview,
  file: { ...original, filename: 'synthetic-debit-02.xml' },
  statements: [{
    ...batch,
    opening_balance: '-10.00',
    closing_balance: '-16.70',
    candidates: [{
      ...candidate,
      value_date: null,
      amount: '-6.70',
      description: null,
      reference: null,
      date_observations: [candidate.date_observations[0]!],
      camt: {
        currency: 'EUR', direction: 'DBIT', references: [], remittance: [], transaction_details: [],
        reported_amount: { amount: '-6.70', raw_value: '6.70', currency: 'EUR', source_location: xml(`${entryPath}/Amt`) },
      },
    }],
    camt: {
      ...batchCamt,
      version: 'camt.053.001.02',
      statement_reference: null,
      opening_boundary: boundary(statementPath, 1, '2026-01-01', '-10.00'),
      closing_boundary: boundary(statementPath, 2, '2026-01-31', '-16.70'),
      booked_movement: '-6.70',
    },
  }],
}

const blocked: S['BankImportPreviewRead'] = { ...batchPreview, status: 'NEEDS_REVIEW', completeness: 'INCOMPLETE' }
const pageLocation = xml(`${messagePath}/GrpHdr[1]/MsgPgntn[1]`)
const unverifiedBalances: S['BankReviewDiagnostic'] = {
  code: 'BANK_CAMT_UNVERIFIED_BALANCES', severity: 'BLOCKING', message: 'The balance check is incomplete.',
  location: xml(statementPath),
}

export const incompletePreview: S['BankImportPreviewRead'] = {
  ...blocked,
  diagnostics: [{
    code: 'BANK_CAMT_MISSING_PAGES', severity: 'BLOCKING', message: 'Message pages are missing.', location: pageLocation,
  }],
  statements: [{
    ...batch,
    completeness: 'INCOMPLETE',
    extraction_complete: false,
    diagnostics: [unverifiedBalances],
    camt: { ...batchCamt, balance_check: 'UNVERIFIED' },
  }, {
    ...quiet,
    completeness: 'INCOMPLETE',
    extraction_complete: false,
    diagnostics: [{ ...unverifiedBalances, location: xml(quietPath) }],
    camt: { ...quiet.camt!, balance_check: 'UNVERIFIED' },
  }],
}

export const incompleteStatementPreview: S['BankImportPreviewRead'] = {
  ...blocked,
  diagnostics: [],
  statements: [{
    ...batch,
    completeness: 'INCOMPLETE',
    extraction_complete: false,
    closing_balance: null,
    diagnostics: [{
      code: 'BANK_CAMT_MISSING_PAGES', severity: 'BLOCKING', message: 'Statement pages are missing.',
      location: xml(`${statementPath}/StmtPgntn[1]`),
    }, {
      code: 'BANK_CAMT_MISSING_FIELD', severity: 'BLOCKING', message: 'Closing booked balance is missing.',
      location: xml(statementPath), missing_field: { statement_id: statementId, field: 'closing_balance' },
    }, unverifiedBalances],
    camt: { ...batchCamt, closing_boundary: null, balance_check: 'UNVERIFIED' },
  }, quiet],
}

export const foreignCurrencyPreview: S['BankImportPreviewRead'] = {
  ...blocked,
  diagnostics: [],
  statements: [{
    ...batch,
    currency: 'USD',
    source_id: null,
    completeness: 'INCOMPLETE',
    extraction_complete: true,
    diagnostics: [{
      code: 'BANK_CAMT_UNSUPPORTED_CURRENCY', severity: 'BLOCKING', message: 'Only EUR is supported.',
      location: xml(`${statementPath}/Acct/Ccy`),
    }, unverifiedBalances],
    candidates: [{ ...candidate, camt: { ...batchEntry, currency: 'USD' } }],
    camt: {
      ...batchCamt,
      opening_boundary: { ...batchCamt.opening_boundary!, currency: 'USD' },
      closing_boundary: { ...batchCamt.closing_boundary!, currency: 'USD' },
      balance_check: 'UNVERIFIED',
      booked_movement: null,
    },
  }],
}

export function unreadablePreview(code: string): S['BankImportPreviewRead'] {
  return {
    ...blocked,
    statements: [],
    diagnostics: [{ code, severity: 'BLOCKING', message: code, location: xml('/Document[1]') }],
  }
}

const finalPagePath = `${messagePath}/Stmt[3]`
const interim = boundary(statementPath, 2, '2026-01-15', '80.00')
const countPath = `${statementPath}/TxsSummry/TtlCdtNtries/NbOfNtries`

export const pagedPreview: S['BankImportPreviewRead'] = {
  ...batchPreview,
  statements: [{
    ...batch,
    camt: {
      ...batchCamt,
      pages: [statementPath, finalPagePath].map((path, index) => ({
        source_location: xml(path),
        statement_reference: `TEST-PART-${index + 1}`,
        electronic_sequence_number: '01',
        pagination_location: xml(`${path}/StmtPgntn[1]`),
        page_number: index + 1,
        last_page: index === 1,
        coverage_observations: [],
      })),
      closing_boundary: boundary(finalPagePath, 2, '2026-01-31', '80.00'),
      balance_observations: [{
        ...interim, code: 'CLBD', subtype: 'INTM', direction: 'CRDT', raw_amount: '80.00',
        date_observations: [{
          source_label: 'Dt/Dt', raw_value: '2026-01-15', observed_date: '2026-01-15',
          meaning: 'UNKNOWN', source_location: interim.date_location,
        }],
      }],
      entry_counts: [{
        kind: 'CRDT', raw_value: '1', reported_count: 1, observed_count: 1, source_location: xml(countPath),
      }],
    },
    candidates: [{
      ...candidate,
      camt: {
        ...batchEntry,
        direction: 'CRDT',
        transaction_details: batchEntry.transaction_details.slice(0, 1),
        entry_details: ['60.00', '40.00'].map((amount, index) => {
          const blockPath = `${entryPath}/NtryDtls[${index + 1}]`
          const batchPath = `${blockPath}/Btch`
          return {
            source_location: xml(blockPath),
            batch: {
              source_location: xml(batchPath),
              references: [{
                kind: 'PmtInfId', value: `DEMO-BATCH-${index + 1}`, location: xml(`${batchPath}/PmtInfId`),
              }],
              transaction_count: 1,
              raw_transaction_count: '1',
              amount,
              reported_amount: { amount, raw_value: amount, currency: 'EUR', source_location: xml(`${batchPath}/TtlAmt`) },
              currency: 'EUR',
              direction: 'CRDT',
            },
            transaction_details: index ? [] : batchEntry.transaction_details.slice(0, 1),
          }
        }),
      },
    }],
  }, quiet],
}

export const conflictingPagePreview: S['BankImportPreviewRead'] = {
  ...pagedPreview,
  status: 'NEEDS_REVIEW',
  completeness: 'INCOMPLETE',
  statements: pagedPreview.statements.map((group, index) => index ? group : {
    ...group,
    completeness: 'INCOMPLETE',
    diagnostics: [{
      code: 'BANK_CAMT_ENTRY_COUNT_MISMATCH', severity: 'BLOCKING', message: 'Direction count mismatch.',
      location: xml(countPath),
    }, {
      code: 'BANK_CAMT_INTERIM_BALANCE_MISMATCH', severity: 'BLOCKING', message: 'Interim balance mismatch.',
      location: interim.source_location,
    }, {
      code: 'BANK_CAMT_BATCH_COUNT_MISMATCH', severity: 'BLOCKING', message: 'Batch count mismatch.',
      location: xml(`${entryPath}/NtryDtls[1]/Btch/NbOfTxs`),
    }],
    camt: {
      ...group.camt!,
      balance_check: 'UNVERIFIED',
      entry_counts: [{ ...group.camt!.entry_counts![0]!, raw_value: '0', reported_count: 0 }],
    },
  }),
}

const codeSummaryPath = `${statementPath}/TxsSummry/TtlNtriesPerBkTxCd[1]`
const batchCountPath = `${entryPath}/NtryDtls[1]/Btch/NbOfTxs`
const parallelDetail: S['BankCamtTransactionDetail'] = {
  ...batchEntry.transaction_details[0]!,
  amount_observations: [
    { kind: 'DETAIL_AMOUNT', amount: '60.00', currency: 'EUR', raw_value: '60.00', source_location: xml(`${detailPath}/Amt`) },
    { kind: 'INSTRUCTED_AMOUNT', amount: '51.23', currency: 'GBP', raw_value: '+051.23', source_location: xml(`${detailPath}/AmtDtls/InstdAmt/Amt`) },
    { kind: 'TRANSACTION_AMOUNT', amount: '64.52', currency: 'USD', raw_value: '64.52', source_location: xml(`${detailPath}/AmtDtls/TxAmt/Amt`) },
    { kind: 'COUNTER_VALUE_AMOUNT', amount: '61.79', currency: 'EUR', raw_value: '61.79', source_location: xml(`${detailPath}/AmtDtls/CntrValAmt/Amt`) },
    { kind: 'ANNOUNCED_POSTING_AMOUNT', amount: '59.40', currency: 'EUR', raw_value: '59.40', source_location: xml(`${detailPath}/AmtDtls/AnncdPstngAmt/Amt`) },
    { kind: 'PROPRIETARY_AMOUNT', amount: '62.35', currency: 'CHF', raw_value: '62.35', source_location: xml(`${detailPath}/AmtDtls/PrtryAmt[1]/Amt`), proprietary_type: 'AOS' },
  ],
  references: [
    { kind: 'MsgId', value: 'DEMO-ORIGINAL-MESSAGE', location: xml(`${detailPath}/Refs/MsgId`) },
    { kind: 'ClrSysRef', value: 'DEMO-CLEARING-REF', location: xml(`${detailPath}/Refs/ClrSysRef`) },
    { kind: 'TxId', value: 'DEMO-STANDARD-REF', location: xml(`${detailPath}/Refs/TxId`) },
    { kind: 'Prtry', proprietary_type: 'TxId', value: 'DEMO-LOCAL-REF', location: xml(`${detailPath}/Refs/Prtry[1]/Ref`) },
    { kind: 'Prtry', proprietary_type: 'TxId', value: 'DEMO-SECOND-REF', location: xml(`${detailPath}/Refs/Prtry[2]/Ref`) },
  ],
}

export const rawCamtEvidencePreview: S['BankImportPreviewRead'] = {
  ...batchPreview,
  status: 'NEEDS_REVIEW',
  completeness: 'INCOMPLETE',
  statements: [{
    ...batch,
    completeness: 'INCOMPLETE',
    diagnostics: [{
      code: 'BANK_CAMT_UNVERIFIED_ENTRY_COUNT', severity: 'BLOCKING', message: 'Count basis is unclear.',
      location: xml(`${codeSummaryPath}/CdtNtries/NbOfNtries`),
    }, {
      code: 'BANK_CAMT_INVALID_BATCH_COUNT', severity: 'BLOCKING', message: 'Invalid batch count.',
      location: xml(batchCountPath),
    }],
    candidates: [{
      ...candidate,
      camt: {
        ...batchEntry,
        transaction_details: [parallelDetail],
        entry_details: [{
          source_location: xml(`${entryPath}/NtryDtls[1]`),
          batch: {
            source_location: xml(`${entryPath}/NtryDtls[1]/Btch`),
            references: [],
            transaction_count: null,
            raw_transaction_count: '',
            transaction_count_location: xml(batchCountPath),
            amount: '100.00',
            currency: 'EUR',
            direction: 'CRDT',
          },
          transaction_details: [parallelDetail],
        }],
      },
    }],
    camt: {
      ...batchCamt,
      balance_check: 'UNVERIFIED',
      entry_counts: [{
        kind: 'CRDT', raw_value: '1', reported_count: 1, observed_count: null,
        source_location: xml(`${codeSummaryPath}/CdtNtries/NbOfNtries`),
        transaction_code_scope: {
          source_location: xml(codeSummaryPath),
          code_fields: [{ kind: 'Prtry/Cd', value: 'DEMO-BATCH', location: xml(`${codeSummaryPath}/BkTxCd/Prtry/Cd`) }],
          forecast_indicator: { kind: 'FcstInd', value: 'true', location: xml(`${codeSummaryPath}/FcstInd`) },
          summary_date_location: xml(`${codeSummaryPath}/Dt`),
          date_observations: [{
            source_label: 'Dt/DtTm', raw_value: '2026-01-31T15:00:00Z', observed_date: '2026-01-31',
            meaning: 'UNKNOWN', source_location: xml(`${codeSummaryPath}/Dt/DtTm`),
          }],
        },
      }],
    },
  }, {
    ...quiet,
    completeness: 'INCOMPLETE',
    coverage_start: null,
    coverage_end: null,
    diagnostics: [{
      code: 'BANK_CAMT_COVERAGE_ORDER', severity: 'BLOCKING', message: 'Coverage is reversed.',
      location: xml(`${quietPath}/FrToDt`),
    }],
    camt: {
      ...quiet.camt!,
      balance_check: 'UNVERIFIED',
      pages: [{
        source_location: xml(quietPath), statement_reference: 'TEST-FEBRUARY',
        electronic_sequence_number: null, pagination_location: null, page_number: null, last_page: null,
        coverage_observations: [
          { source_label: 'FrToDt/FrDtTm', raw_value: '2026-02-01T23:00:00-02:00', observed_date: '2026-02-01', meaning: 'UNKNOWN', source_location: xml(`${quietPath}/FrToDt/FrDtTm`) },
          { source_label: 'FrToDt/ToDtTm', raw_value: '2026-02-02T00:00:00+02:00', observed_date: '2026-02-02', meaning: 'UNKNOWN', source_location: xml(`${quietPath}/FrToDt/ToDtTm`) },
        ],
      }],
    },
  }],
}
