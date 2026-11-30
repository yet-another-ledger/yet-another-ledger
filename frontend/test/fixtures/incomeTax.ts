import type { components } from '../../src/api/schema'

type Schemas = components['schemas']
type W = Schemas['IncomeTaxWorksheet']
type Row = Schemas['IncomeTaxRow']
type Source = Schemas['IncomeTaxSource']
type Command = Schemas['IncomeTaxAllocationCommand']
type ErrorBody = Schemas['IncomeTaxAllocationError']

export const basis = 'a'.repeat(64)
export const newBasis = 'b'.repeat(64)
const citation = {
  url: 'https://www.belastingdienst.nl/wps/wcm/connect/fisin/fisin2026/winst_en_verliesrekening_en_balans',
  section: '7.5, 7.6.2',
}
const emptyProfit = {
  revenue: '0.00', expenses: '0.00', profit: '0.00',
  unassigned_revenue: '0.00', unassigned_expenses: '0.00',
  fixed_asset_depreciation: '0.00', fixed_asset_depreciation_provisional: false,
  supplemental_revenue: '0.00', supplemental_expenses: '0.00', supplemental_profit_delta: '0.00',
  period_result: '0.00',
} satisfies NonNullable<W['profit_loss']>
const annualProfit = {
  ...emptyProfit, revenue: '240.00', expenses: '152.00', profit: '88.00',
  unassigned_expenses: '32.00', fixed_asset_depreciation: '120.00', period_result: '88.00',
} satisfies NonNullable<W['profit_loss']>
const generalProfit = {
  ...annualProfit, unassigned_expenses: '0.00', supplemental_revenue: null,
  supplemental_expenses: null, supplemental_profit_delta: null, period_result: null,
} satisfies NonNullable<W['profit_loss']>

const purchases = {
  id: 'purchases', section: 'profit_loss', label: 'Inkopen',
  label_kind: 'worksheet_detail', explanation_key: 'incomeTax.rows.purchases',
  applicability: 'when_relevant', citation, sign: 'deduct', input_mode: 'allocation', parent_total: 'book_profit',
  system_amount: '0.00', allocation_delta: '0.00', supplemental_delta: null, amount: null,
  input_status: 'needs_input', provisional: false, source_ids: [],
  can_edit_supplement: true, supplement: null, supplement_needs_review: false,
} satisfies Row
const sales = {
  ...purchases, id: 'sales', label: 'Omzet', explanation_key: 'incomeTax.rows.sales',
  applicability: 'always', sign: 'add', citation: { ...citation, section: '7.1' },
  system_amount: '0.00', amount: '0.00', input_status: 'calculated', provisional: true,
} satisfies Row
const otherCosts = {
  ...purchases, id: 'other_operating_costs', label: 'Overige bedrijfskosten',
  explanation_key: 'incomeTax.rows.other_operating_costs',
} satisfies Row
const stockChange = {
  ...purchases, id: 'stock_change', label: 'Voorraadmutatie', explanation_key: 'incomeTax.rows.stock_change',
  input_mode: 'evidence_or_applicability', sign: 'add', system_amount: null, allocation_delta: null,
} satisfies Row
const financialIncome = {
  ...purchases, id: 'financial_income', label: 'Financiële opbrengsten', explanation_key: 'incomeTax.rows.financial_income',
  sign: 'add',
} satisfies Row
const equipment = {
  ...purchases, id: 'equipment', section: 'assets', label: 'Materiële vaste activa', label_kind: 'official',
  explanation_key: 'incomeTax.rows.equipment', sign: 'balance', input_mode: 'derived_or_evidence',
  parent_total: 'assets_total', system_amount: null, allocation_delta: null, can_edit_supplement: false,
} satisfies Row
const cash = {
  ...equipment, id: 'cash', label: 'Kasgeld', explanation_key: 'incomeTax.rows.cash', label_kind: 'worksheet_detail',
  input_mode: 'evidence_or_applicability', input_status: 'confirmed_zero', amount: '0.00',
} satisfies Row
const privateUse = {
  ...equipment, id: 'private_use', section: 'fiscal', label: 'Correctie privégebruik', label_kind: 'worksheet_detail',
  explanation_key: 'incomeTax.rows.private_use', sign: 'add', input_mode: 'evidence_or_applicability',
  parent_total: 'fiscal_profit_total', input_status: 'not_applicable',
} satisfies Row
const entrepreneurDeductions = {
  ...privateUse, id: 'entrepreneur_deductions', label: 'Ondernemersaftrek',
  label_kind: 'official', explanation_key: 'incomeTax.rows.entrepreneur_deductions',
  applicability: 'requires_assessment', sign: 'deduct', input_mode: 'evidence_or_applicability', input_status: 'needs_input',
  citation: {
    url: 'https://www.belastingdienst.nl/wps/wcm/connect/fisin/fisin2026/ondernemersaftrek_en_investeringsaftrek',
    section: '8.1, 8.3–8.9',
  },
} satisfies Row
export const entrepreneurDetails = [
  ['research_development_deduction', 'Aftrek voor speur- en ontwikkelingswerk', '8.3'],
  ['self_employed_deduction', 'Zelfstandigenaftrek', '8.4'],
  ['starter_deduction', 'Startersaftrek', '8.5'],
  ['disability_starter_deduction', 'Startersaftrek bij arbeidsongeschiktheid', '8.6'],
  ['partner_assistance_deduction', 'Meewerkaftrek', '8.7'],
  ['cessation_deduction', 'Stakingsaftrek', '8.8'],
] as const
const fiscal = [
  entrepreneurDeductions,
  ...entrepreneurDetails.map(([id, label, section]): Row => ({
    ...entrepreneurDeductions, id, label, explanation_key: `incomeTax.rows.${id}`,
    citation: { ...entrepreneurDeductions.citation, section: `8.1, ${section}` }, parent_total: entrepreneurDeductions.id,
  })),
]
export const empty = {
  country_code: 'NL', year: 2026, availability: 'supported',
  availability_key: 'incomeTax.availability.supported', available_years: [2026],
  edition: { country_code: 'NL', year: 2026, version: 'nl-2026-v1' },
  currency: 'EUR', accounting_basis: 'empty', basis_status: 'provisional', basis_version: basis, allocation_version: 0,
  profit_loss: emptyProfit, rows: [sales, stockChange, financialIncome, purchases, otherCosts, equipment, cash, privateUse, ...fiscal],
  sources: [], unassigned_source_ids: [],
} satisfies W

const invoice = {
  id: 'invoice:00000000-0000-4000-8000-000000000010:2026-12-29', kind: 'invoice',
  document_id: '00000000-0000-4000-8000-000000000010', document_reference: 'INV-SYNTH-120',
  related_document_id: null, category_id: null, category_label: null,
  recognized_on: '2026-12-29', side: 'income', amount: '120.00', provisional: false,
  automatic_row_id: 'sales', eligible_row_ids: ['sales'],
  currency: 'EUR', allocation_mode: 'automatic', can_restore_automatic: false, splits: [{ row_id: 'sales', amount: '120.00' }],
} satisfies Source
const externalSale = {
  ...invoice, id: 'external_sale:00000000-0000-4000-8000-000000000011:2026-06-04', kind: 'external_sale',
  document_id: '00000000-0000-4000-8000-000000000011', document_reference: 'EXT-SYNTH-120',
  recognized_on: '2026-06-04',
} satisfies Source
export const expense = {
  id: 'expense:00000000-0000-4000-8000-000000000001:2026-12-29', kind: 'expense',
  document_id: '00000000-0000-4000-8000-000000000001', document_reference: 'Synthetic unpaid supplier',
  related_document_id: null, category_id: '00000000-0000-4000-8000-000000000002', category_label: 'Synthetic supplier',
  recognized_on: '2026-12-29', side: 'expense', amount: '30.00', provisional: false,
  automatic_row_id: null, eligible_row_ids: ['purchases', 'other_operating_costs'],
  currency: 'EUR', allocation_mode: 'unassigned', can_restore_automatic: false, splits: [],
} satisfies Source
const fee = {
  ...expense, id: 'expense:00000000-0000-4000-8000-000000000003:2026-06-30',
  document_id: '00000000-0000-4000-8000-000000000003', document_reference: 'Synthetic processor fee',
  recognized_on: '2026-06-30', amount: '2.00',
} satisfies Source

export const supported = {
  ...empty, accounting_basis: 'supported', rows: [
    { ...sales, amount: '240.00', system_amount: '240.00', source_ids: [invoice.id, externalSale.id] },
    stockChange, financialIncome, purchases, otherCosts, equipment, ...fiscal,
  ],
  profit_loss: annualProfit, sources: [invoice, externalSale, expense, fee], unassigned_source_ids: [expense.id, fee.id],
} satisfies W
const unavailable = {
  ...empty, accounting_basis: 'supported', edition: null, rows: [], basis_version: null, allocation_version: null,
  profit_loss: generalProfit,
} satisfies W
export const missingCountry = {
  ...unavailable, country_code: null, available_years: [], availability: 'missing_country',
  availability_key: 'incomeTax.availability.missing_country',
} satisfies W
export const unsupportedCountry = {
  ...unavailable, country_code: 'BE', available_years: [], availability: 'unsupported_country',
  availability_key: 'incomeTax.availability.unsupported_country',
} satisfies W
export const unavailableYear = {
  ...unavailable, year: 2027, accounting_basis: 'empty', availability: 'unavailable_year',
  profit_loss: { ...generalProfit, revenue: '0.00', expenses: '0.00', profit: '0.00', fixed_asset_depreciation: '0.00' },
  availability_key: 'incomeTax.availability.unavailable_year',
} satisfies W
export const nonEuroBasis = {
  ...supported, accounting_basis: 'unsupported_currency', currency: 'USD',
  basis_version: null, allocation_version: null, rows: [], sources: [], unassigned_source_ids: [],
  profit_loss: generalProfit,
} satisfies W
export const mixedBasis = {
  ...nonEuroBasis, accounting_basis: 'mixed_currency', currency: null, profit_loss: null,
} satisfies W
export const unknownBasis = {
  ...mixedBasis, accounting_basis: 'unknown_currency',
} satisfies W

const beSales = {
  ...sales, id: 'be_sales', label: 'Chiffre d’affaires témoin', explanation_key: 'incomeTax.rows.be_sales',
  label_kind: 'official', parent_total: 'be_profit', amount: '240.00', system_amount: '240.00', provisional: false,
  citation: { url: 'https://example.test/be-2026', section: 'test-sales' }, source_ids: [invoice.id],
} satisfies Row
const beProfit = {
  ...beSales, id: 'be_profit', label: 'Résultat comptable témoin', explanation_key: 'incomeTax.rows.be_profit',
  section: 'equity_reconciliation', sign: 'signed', input_mode: 'derived',
  parent_total: 'equity_reconciliation', amount: '88.00', system_amount: '88.00', source_ids: [], can_edit_supplement: false,
} satisfies Row
export const secondEdition = {
  ...empty, accounting_basis: 'supported', country_code: 'BE', edition: { country_code: 'BE', year: 2026, version: 'be-2026-test-v1' },
  rows: [beSales, beProfit], profit_loss: annualProfit, basis_status: 'finalized',
  sources: [{ ...invoice, automatic_row_id: 'be_sales', eligible_row_ids: ['be_sales'], splits: [{ row_id: 'be_sales', amount: '120.00' }] }],
} satisfies W

export const mileage = {
  ...expense, id: 'mileage:00000000-0000-4000-8000-000000000004:2026-05-30', kind: 'mileage',
  document_id: '00000000-0000-4000-8000-000000000004', document_reference: 'Synthetic mileage',
  related_document_id: '00000000-0000-4000-8000-000000000005',
  recognized_on: '2026-05-30', amount: '8.00',
} satisfies Source

export const validCommand = {
  expected_version: 0, expected_basis: basis, reason: 'Supplier invoice splits the cost.',
  edits: [{ source_id: expense.id, splits: [
    { row_id: 'purchases', amount: '20.00' },
    { row_id: 'other_operating_costs', amount: '10.00' },
  ] }],
} satisfies Command

export const projection = {
  ...supported,
  sources: supported.sources.map(source => source.id === expense.id
    ? { ...expense, allocation_mode: 'manual', can_restore_automatic: true, splits: validCommand.edits[0]!.splits }
    : source),
  profit_loss: { ...supported.profit_loss, unassigned_expenses: '2.00' },
  rows: [
    ...supported.rows.filter(row => row.id !== 'purchases' && row.id !== 'other_operating_costs'),
    {
      ...purchases, amount: '20.00', allocation_delta: '20.00',
      input_status: 'calculated', provisional: true, source_ids: [expense.id],
    },
    {
      ...otherCosts, amount: '10.00', allocation_delta: '10.00',
      input_status: 'calculated', provisional: true, source_ids: [expense.id],
    },
  ],
  unassigned_source_ids: [fee.id],
} satisfies W

export const invalid = {
  detail: {
    code: 'invalid_allocation', current_version: 0, current_basis: basis,
    issues: [{ code: 'unbalanced_split', source_id: expense.id, row_id: null }],
  },
} satisfies ErrorBody
export const versionConflict = {
  detail: { code: 'version_conflict', current_version: 1, current_basis: basis, issues: [] },
} satisfies ErrorBody
export const basisConflict = {
  detail: { code: 'basis_conflict', current_version: 0, current_basis: newBasis, issues: [] },
} satisfies ErrorBody
