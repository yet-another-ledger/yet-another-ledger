import type { components } from '../../src/api/schema'

type S = components['schemas']
type Amount = S['BookAmount']
type Evidence = S['BookEvidence']
type Row = S['BookBalanceRow']
type Sheet = S['BookBalanceSheet']
type Worksheet = S['IncomeTaxWorksheet']

export const bookBasis = 'c'.repeat(64)
export const laterBookBasis = 'd'.repeat(64)
export const bankAccountId = '00000000-0000-4000-8000-000000000020'
export const bankImportId = '00000000-0000-4000-8000-000000000021'
export const bankEntryId = '00000000-0000-4000-8000-000000000022'
export const bankGapOneId = '00000000-0000-4000-8000-000000000028'
export const bankGapTwoId = '00000000-0000-4000-8000-000000000029'
export const bankGapThreeId = '00000000-0000-4000-8000-000000000030'
export const ownerMovementId = '00000000-0000-4000-8000-000000000023'
export const priorCloseId = '00000000-0000-4000-8000-000000000024'
export const receivableInvoiceId = '00000000-0000-4000-8000-000000000010'
export const receivableRevisionId = '00000000-0000-4000-8000-000000000027'

const sections: [Row['section'], Row['id'][]][] = [
  ['assets', [
    'intangibles', 'equipment', 'financial_assets', 'inventory', 'work_in_progress', 'trade_debtors',
    'vat_receivable', 'other_receivables', 'securities', 'bank', 'cash', 'psp_in_transit',
  ]],
  ['liabilities', ['provisions', 'long_term_debt', 'trade_creditors', 'vat_payable', 'other_current_debt']],
  ['equity', ['capital', 'reserves']],
  ['owner_movements', ['owner_contributions', 'owner_drawings']],
]
const unknown: Amount = {
  native_amount: null, supplemental_amount: null, amount: null, status: 'unknown', can_edit: true,
  can_mark_not_applicable: true,
  explanation_key: 'incomeTax.balance.status.unknown', evidence: [], supplement: null,
  supplement_origin: null, supplement_status: null, bank_accounts: [],
}

function evidence(
  kind: Evidence['kind'], source_id: string, reference: string,
  amount: string | null, effective_on: string, details: Partial<Evidence> = {},
): Evidence {
  return { kind, source_id, reference, amount, effective_on, explanation_key: `incomeTax.balance.evidence.${kind}`, ...details }
}

function native(amount: string, ...sources: Evidence[]): Amount {
  const status = amount === '0.00' ? 'confirmed_zero' : 'calculated'
  return {
    ...unknown, native_amount: amount, amount, status,
    can_mark_not_applicable: status === 'confirmed_zero' && sources.length === 0,
    explanation_key: `incomeTax.balance.status.${status}`, evidence: sources,
  }
}

function supplemented(amount: string, source_reference: string, basis: string, date: string): Amount {
  const status = amount === '0.00' ? 'confirmed_zero' : 'calculated'
  return {
    ...unknown, supplemental_amount: amount, amount, status, explanation_key: `incomeTax.balance.status.${status}`,
    supplement: { kind: 'amount', amount, mode: 'documented_balance', source_reference, basis },
    supplement_origin: 'local', supplement_status: 'applied',
    evidence: [evidence('book_supplement', source_reference, source_reference, amount, date)],
  }
}

const emptyTotals: Sheet['opening_totals'] = {
  assets: null, equity: null, liabilities: null, liabilities_and_equity: null, difference: null,
}
const firstOpening: Sheet['opening_basis'] = {
  kind: 'undocumented', explanation_key: 'incomeTax.balance.opening.undocumented',
  previous_book_year: null, close_version_id: null, close_version: null, provisional: false,
}

export function emptyBookBalance(year: number): Sheet {
  return {
    book_year: {
      id: year === 2026 ? '00000000-0000-4000-8000-000000000025' : '00000000-0000-4000-8000-000000000026',
      company_id: '00000000-0000-4000-8000-000000000001', year,
    },
    currency: 'EUR', opening_on: `${year}-01-01`, closing_on: `${year}-12-31`,
    opening_basis: firstOpening, basis_version: bookBasis, supplement_version: 0,
    rows: sections.flatMap(([section, ids]) => ids.map(id => ({
      id, section, explanation_key: `incomeTax.balance.rows.${id}`,
      opening: section === 'owner_movements' ? null : unknown,
      closing: section === 'owner_movements' ? null : unknown,
      period: section === 'owner_movements' ? native('0.00') : null,
    }))),
    opening_totals: emptyTotals, closing_totals: emptyTotals,
    equity_check: {
      opening_equity: null, closing_equity: null, owner_contributions: '0.00', owner_drawings: '0.00',
      equity_result: null, native_profit: '0.00', supplemental_profit_delta: '0.00', book_profit: '0.00',
      difference: null, provisional: true,
    },
  }
}

function replaceRows(sheet: Sheet, updates: Partial<Record<Row['id'], Partial<Row>>>): Sheet {
  return { ...sheet, rows: sheet.rows.map(row => ({ ...row, ...updates[row.id] })) }
}

export const empty2026Book = replaceRows(emptyBookBalance(2026), {
  cash: { closing: supplemented('0.00', 'SYNTH-CASH-COUNT', 'Counted at year end.', '2026-12-31') },
  inventory: {
    closing: {
      ...unknown, status: 'not_applicable', explanation_key: 'incomeTax.balance.status.not_applicable', amount: '0.00',
      supplement: { kind: 'not_applicable', source_reference: 'SYNTH-INVENTORY-NOTE', basis: 'No inventory operations.' },
      supplement_origin: 'local', supplement_status: 'applied',
    },
  },
  trade_debtors: {
    closing: {
      ...unknown, native_amount: '120.00', can_mark_not_applicable: false,
      evidence: [
        evidence('invoice_issuance', receivableInvoiceId, 'SYNTH-DEC-INVOICE', '120.00', '2026-12-20'),
        evidence('history_unavailable', 'payment:revised-record', 'SYNTH-HISTORIC-PAYMENT', null, '2026-12-22'),
      ],
    },
  },
})

const zeroBook = emptyBookBalance(2026)
zeroBook.rows = zeroBook.rows.map(row => row.section === 'owner_movements' ? row : {
  ...row,
  opening: supplemented('0.00', `SYNTH-${row.id}-OPEN`, 'Reviewed at opening.', '2026-01-01'),
  closing: supplemented('0.00', `SYNTH-${row.id}-CLOSE`, 'Reviewed at cutoff.', '2026-12-31'),
})

export const commonBook = replaceRows({
  ...zeroBook,
  supplement_version: 1,
  opening_basis: { ...firstOpening, kind: 'documented', explanation_key: 'incomeTax.balance.opening.documented' },
  opening_totals: {
    assets: '1600.00', equity: '1600.00', liabilities: '0.00', liabilities_and_equity: '1600.00', difference: '0.00',
  },
  closing_totals: {
    assets: '1798.00', equity: '1768.00', liabilities: '30.00', liabilities_and_equity: '1798.00', difference: '0.00',
  },
  equity_check: {
    opening_equity: '1600.00', closing_equity: '1768.00', owner_contributions: '100.00', owner_drawings: '20.00',
    equity_result: '88.00', native_profit: '88.00', supplemental_profit_delta: '0.00', book_profit: '88.00',
    difference: '0.00', provisional: true,
  },
}, {
  bank: {
    opening: native('1000.00', evidence('bank_account', bankAccountId, 'Synthetic annual bank', '1000.00', '2026-01-01')),
    closing: native('1198.00',
      evidence('bank_account', bankAccountId, 'Synthetic annual bank', '1198.00', '2026-12-31'),
      evidence('bank_coverage', 'statement-group-2026', 'Synthetic annual statement', '1198.00', '2026-12-31', {
        bank_import_id: bankImportId, period_start: '2026-01-01', period_end: '2026-12-31',
      }),
    ),
  },
  equipment: {
    opening: native('600.00'),
    closing: native('480.00', evidence('fixed_asset', 'synthetic-asset-001', 'Synthetic equipment', '480.00', '2026-12-31')),
  },
  trade_debtors: {
    opening: native('0.00'),
    closing: native('120.00',
      evidence('invoice_issuance', receivableInvoiceId, 'SYNTH-DEC-INVOICE', '120.00', '2026-12-29'),
      evidence('invoice_issuance', receivableRevisionId, 'SYNTH-DEC-REVISION', null, '2026-12-29', {
        related_invoice_id: receivableInvoiceId,
      }),
    ),
  },
  capital: {
    opening: supplemented('1600.00', 'SYNTH-OPEN-CAPITAL', 'Opening records.', '2026-01-01'),
    closing: supplemented('1768.00', 'SYNTH-CLOSE-CAPITAL', 'Closing records.', '2026-12-31'),
  },
  trade_creditors: {
    closing: supplemented('30.00', 'SYNTH-SUPPLIER-30', 'Unpaid at cutoff.', '2026-12-31'),
  },
  owner_contributions: {
    period: native('100.00', evidence('owner_movement', ownerMovementId, 'SYNTH-OWNER-DEPOSIT', '100.00', '2026-06-01')),
  },
  owner_drawings: {
    period: native('20.00', evidence('owner_movement', bankEntryId, 'SYNTH-OWNER-DRAWING', '20.00', '2026-08-01', {
      bank_entry_id: bankEntryId,
    })),
  },
})

export const unsettledBook = replaceRows({ ...empty2026Book, supplement_version: 1 }, {
  bank: {
    closing: {
      ...unknown, can_mark_not_applicable: false,
      evidence: [evidence('bank_coverage', bankAccountId, 'Synthetic annual bank', null, '2026-12-31', {
        period_start: '2026-11-01', period_end: '2026-12-31',
      })],
    },
  },
  psp_in_transit: {
    closing: supplemented('118.00', 'SYNTH-PSP-CUTOFF-118', 'Payout after cutoff.', '2026-12-31'),
  },
  vat_payable: {
    closing: supplemented('42.00', 'SYNTH-VAT-PAYABLE-42', 'Unpaid VAT at cutoff.', '2026-12-31'),
  },
  vat_receivable: {
    closing: supplemented('0.00', 'SYNTH-VAT-PAID-0', 'Paid before cutoff.', '2026-12-31'),
  },
})

export function carriedBook(provisional: boolean): Sheet {
  const book = emptyBookBalance(2027)
  const kind = provisional ? 'provisional_carry' : 'prior_close'
  return replaceRows({
    ...book, opening_basis: {
      kind, explanation_key: `incomeTax.balance.opening.${kind}`, previous_book_year: commonBook.book_year,
      close_version_id: provisional ? null : priorCloseId, close_version: provisional ? null : 2, provisional,
    },
  }, {
    trade_debtors: {
      opening: {
        ...native('120.00', evidence(kind, priorCloseId, '2026 receivable', '120.00', '2026-12-31')),
        can_edit: provisional,
      },
      closing: native('0.00', evidence('payment', 'synth-payment', 'SYNTH-JAN-PAYMENT', '120.00', '2027-01-10', {
        related_invoice_id: receivableInvoiceId,
      })),
    },
  })
}

export function withBook(worksheet: Worksheet, balance_sheet = emptyBookBalance(worksheet.year)): S['AnnualIncomeTaxWorksheet'] {
  return { ...worksheet, balance_sheet }
}

export function supportingSupplier(sheet: Sheet, amount: string, reference: string) {
  return replaceRows(sheet, {
    trade_creditors: { closing: supplemented(amount, reference, 'Unpaid at cutoff.', '2026-12-31') },
  })
}

export const cutoffAccounts = [
  { source_id: bankAccountId, label: 'Covered zero account', status: 'verified', native_amount: '0.00' },
  { source_id: bankGapOneId, label: 'Paper account one', status: 'missing', native_amount: null },
  { source_id: bankGapTwoId, label: 'Paper account two', status: 'missing', native_amount: null },
  { source_id: bankGapThreeId, label: 'No paper account', status: 'missing', native_amount: null },
] satisfies S['BookBankAccountCoverage'][]

export function bankCutoffBook(amount: Partial<Amount> = {}, sheet: Sheet = empty2026Book) {
  return replaceRows(sheet, {
    bank: {
      closing: {
        ...unknown, native_amount: '0.00', bank_accounts: cutoffAccounts, can_mark_not_applicable: false,
        evidence: [
          evidence('bank_account', bankAccountId, 'Covered zero account', '0.00', '2026-12-31', { bank_source_id: bankAccountId }),
          evidence('bank_coverage', 'gap-not-an-account-id', 'Paper account one', null, '2026-12-31', { bank_source_id: bankGapOneId }),
        ],
        ...amount,
      },
    },
  })
}

export function otherCurrentDebtAtClose(sheet: Sheet, amount: Partial<Amount>) {
  return replaceRows(sheet, { other_current_debt: { closing: { ...unknown, ...amount } } })
}

export function writtenDownEquipmentBook(amount: Partial<Amount> = {}, sheet: Sheet = empty2026Book) {
  return replaceRows(sheet, {
    equipment: {
      closing: {
        ...native('0.00', evidence('fixed_asset', 'synthetic-asset-001', 'Fully depreciated equipment', '0.00', '2026-12-31')),
        ...amount,
      },
    },
  })
}

export function carriedSupplierBook(origin: 'local' | 'inherited', version: number) {
  const amount = origin === 'local' ? '40.00' : '30.00'
  return replaceRows({ ...carriedBook(true), supplement_version: version }, {
    trade_creditors: {
      opening: {
        ...supplemented(amount, `SYNTH-${origin.toUpperCase()}-SUPPLIER`, 'Unpaid at December cutoff.', '2026-12-31'),
        supplement_origin: origin,
      },
    },
  })
}
