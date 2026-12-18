import type { InjectionKey, Ref } from 'vue'
import type { VatBalanceCommand, VatEvidence, VatPeriod } from '../../api/vatBalance'

export type QuarterDraft = {
  quarter: VatPeriod['quarter']
  kind: 'unknown' | 'estimate' | 'filed' | 'not_applicable'
  amount: string
  evidence: VatEvidence
  filedAmount: string
  filedOn: string | null
  paymentReference: string
  differenceEvidence: VatEvidence | null
}

type OpeningDraft = NonNullable<VatBalanceCommand['opening_items']>[number]
type AdjustmentDraft = NonNullable<VatBalanceCommand['adjustments']>[number]
export type OpeningForm = Omit<OpeningDraft, 'period'> & { period: string | null }
export type AdjustmentForm = Omit<AdjustmentDraft, 'period' | 'offset_period' | 'effective_on'> & {
  period: string | null
  offset_period: string | null
  effective_on: string | null
}

export function blankEvidence(): VatEvidence {
  return { reference: '', explanation: '' }
}

export function blankQuarters(): QuarterDraft[] {
  return ([1, 2, 3, 4] as const).map(quarter => ({
    quarter, kind: 'unknown', amount: '', evidence: blankEvidence(), filedAmount: '',
    filedOn: null, paymentReference: '', differenceEvidence: null,
  }))
}

export function periodValue(period: VatPeriod) {
  return `${period.tax_year}-${period.quarter}`
}

export function periodFromValue(value: string | null): VatPeriod | null {
  if (value === null) return null
  const [year, quarter] = value.split('-')
  return { tax_year: Number(year), quarter: Number(quarter) as VatPeriod['quarter'] }
}

export type VatFieldError = 'required' | 'decimal' | 'nonNegative' | 'date' | 'filingDate' | 'text' | 'tooMany' | 'rejected'
export const vatFieldErrors: InjectionKey<Ref<Record<string, VatFieldError>>> = Symbol('vatFieldErrors')

function isAmount(amount: string, nonNegative = false) {
  return /^-?(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,2})?$/.test(amount)
    && (!nonNegative || !amount.startsWith('-'))
}

export function previewInputs(
  quarters: QuarterDraft[], opening: OpeningForm[], adjustments: AdjustmentForm[], manual: VatBalanceCommand['manual_balance'],
) {
  const errors: Record<string, VatFieldError> = {}
  const fields = new Map<string, string>()
  function field(path: string, id: string, error?: VatFieldError) {
    fields.set(path, id)
    if (error) errors[id] = error
  }
  function amount(path: string, id: string, value: string, nonNegative = false, optional = false) {
    const error = value ? (isAmount(value, nonNegative) ? undefined : nonNegative ? 'nonNegative' : 'decimal')
      : optional ? undefined : 'required'
    field(path, id, error)
  }
  function text(path: string, id: string, value: string, optional = false) {
    const trimmed = value.trim()
    field(path, id, !optional && !trimmed ? 'required'
      : trimmed.length > 4000 || value.includes('\0') ? 'text' : undefined)
  }
  function evidence(path: string, id: string, value: VatEvidence) {
    text(path + '.reference', id + '-reference', value.reference)
    text(path + '.explanation', id + '-explanation', value.explanation)
  }

  const quarterInputs: NonNullable<VatBalanceCommand['quarters']> = []
  for (const quarter of quarters) {
    if (quarter.kind === 'unknown') continue
    const path = 'quarters.' + quarterInputs.length
    const id = 'q' + quarter.quarter
    field(path + '.kind', id + '-kind')
    const base = { quarter: quarter.quarter, evidence: quarter.evidence, difference_evidence: quarter.differenceEvidence }
    if (quarter.kind === 'not_applicable') {
      quarterInputs.push({ ...base, kind: quarter.kind })
    } else {
      amount(path + '.amount', id + '-amount', quarter.amount)
      amount(path + '.filed_amount', id + '-filed-amount', quarter.filedAmount, false, true)
      field(path + '.filed_on', id + '-filed-date')
      text(path + '.payment_reference', id + '-payment', quarter.paymentReference, true)
      quarterInputs.push({
        ...base, kind: quarter.kind, amount: quarter.amount, filed_amount: quarter.filedAmount || null,
        filed_on: quarter.filedOn, payment_reference: quarter.paymentReference.trim() || null,
      })
    }
    evidence(path + '.evidence', id + '-evidence', quarter.evidence)
    if (quarter.differenceEvidence) evidence(path + '.difference_evidence', id + '-difference', quarter.differenceEvidence)
  }

  const openingItems: OpeningDraft[] = []
  for (const [index, item] of opening.entries()) {
    const path = 'opening_items.' + index
    const id = 'opening-' + index
    const period = periodFromValue(item.period)
    field(path + '.period', id + '-period', period ? undefined : 'required')
    amount(path + '.amount', id + '-amount', item.amount)
    evidence(path + '.evidence', id + '-evidence', item.evidence)
    field(path + '.consumed_bank_ids', id + '-bank', (item.consumed_bank_ids?.length ?? 0) > 500 ? 'tooMany' : undefined)
    field(path + '.consumed_adjustment_references', id + '-adjustments',
      (item.consumed_adjustment_references?.length ?? 0) > 500 ? 'tooMany' : undefined)
    if (period) openingItems.push({ ...item, period })
  }

  const adjustmentInputs: AdjustmentDraft[] = []
  for (const [index, item] of adjustments.entries()) {
    const path = 'adjustments.' + index
    const id = 'adjustments-' + index
    const period = periodFromValue(item.period)
    field(path + '.period', id + '-period', period ? undefined : 'required')
    field(path + '.offset_period', id + '-offset')
    field(path + '.effective_on', id + '-date', item.effective_on ? undefined : 'date')
    amount(path + '.amount', id + '-amount', item.amount)
    evidence(path + '.evidence', id + '-evidence', item.evidence)
    if (period && item.effective_on) adjustmentInputs.push({
      ...item, period, effective_on: item.effective_on, offset_period: periodFromValue(item.offset_period),
    })
  }
  if (manual) {
    amount('manual_balance.payable', 'manual-payable', manual.payable, true)
    amount('manual_balance.receivable', 'manual-receivable', manual.receivable, true)
    evidence('manual_balance.evidence', 'manual', manual.evidence)
    if (manual.current_evidence) {
      amount('manual_balance.current_payable', 'manual-current-payable', manual.current_payable ?? '', true)
      amount('manual_balance.current_receivable', 'manual-current-receivable', manual.current_receivable ?? '', true)
      evidence('manual_balance.current_evidence', 'manual-current', manual.current_evidence)
    }
  }
  const inputs = { quarters: quarterInputs, opening_items: openingItems, adjustments: adjustmentInputs, manual_balance: manual }
  return { inputs, errors, fields }
}

export function rejectedVatFields(body: unknown, fields: Map<string, string>): Record<string, VatFieldError> {
  const errors: Record<string, VatFieldError> = {}
  if (!body || typeof body !== 'object' || !('detail' in body) || !Array.isArray(body.detail)) return errors
  for (const issue of body.detail) {
    if (!Array.isArray(issue?.loc) || issue.loc[0] !== 'body') continue
    const path = issue.loc.slice(1).filter((part: unknown, index: number) => !(
      index === 2 && issue.loc[1] === 'quarters'
      && (part === 'filed' || part === 'estimate' || part === 'not_applicable')
    ))
    while (path.length) {
      const field = fields.get(path.join('.'))
      if (field) {
        errors[field] = 'rejected'
        break
      }
      path.pop()
    }
  }
  return errors
}
