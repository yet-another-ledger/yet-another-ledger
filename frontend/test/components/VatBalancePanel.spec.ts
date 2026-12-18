import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { NConfigProvider, NSelect, darkTheme } from 'naive-ui'
import { h, ref } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ApiError } from '../../src/api/http'
import { fetchVatBalance, previewVatBalance, type VatBalance } from '../../src/api/vatBalance'
import VatBalancePanel from '../../src/components/reports/VatBalancePanel.vue'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'

vi.mock('../../src/api/vatBalance', () => ({ fetchVatBalance: vi.fn(), previewVatBalance: vi.fn() }))
const read = vi.mocked(fetchVatBalance)
const preview = vi.mocked(previewVatBalance)
const longReference = 'Standing settlement evidence ' + 'R'.repeat(160)

function basis(year = 2026): VatBalance {
  const opening = {
    native_amount: null, supplemental_amount: null, amount: null, status: 'not_applicable' as const,
    explanation_key: 'incomeTax.noAmount', evidence: [], supplement: null,
    can_edit: true, can_mark_not_applicable: true,
  }
  const empty = { through: `${year}-12-31`, basis: 'cue', payable: null, receivable: null, kind: 'incomplete' as const, items: [] }
  return {
    year, currency: 'EUR', book_basis: 'book-version', vat_basis: 'vat-version', active_close_version: null,
    opening_basis: {
      kind: 'documented', explanation_key: '', previous_book_year: null, close_version_id: null,
      close_version: null, provisional: false,
    },
    quarters: ([1, 2, 3, 4] as const).map(quarter => ({
      quarter, calculated: quarter === 4 ? '126.40' : '0', private_use: '0',
      private_use_complete: true, private_use_missing_inputs: [], calculation_basis: `q${quarter}`,
      calculation_difference: null, filing_difference: null, decision: null, warnings: [],
    })),
    settlements: [{
      entry_id: 'entry-1', revision: 1, source_id: 'test-bank', source_currency: 'EUR',
      classification: 'VAT_PAYMENT', booking_on: '2027-01-03', period: { tax_year: year, quarter: 4 },
      amount: '-100.00', reference: longReference,
    }],
    adjustments: [], manual_balance: null, cutoff: empty, current: { ...empty, through: '2027-01-05' },
    cells: (['vat_payable', 'vat_receivable'] as const).map(row => ({
      row, existing: { ...opening, amount: '126.40', status: 'calculated' }, opening, proposed: null, difference: null,
      detail_reference: row, periods: [],
    })),
    issues: [], book_difference: '0', proposed_book_difference: null,
    replacement_required: false, replacement_confirmed: false,
  }
}

function button(view: VueWrapper, text: string) {
  const item = view.findAll<HTMLButtonElement>('button').find(node => node.text() === text)
  if (!item) throw new Error(`Missing button ${text}`)
  return item
}

async function setup() {
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const component = { template: '<div />' }
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', name: 'home', component },
    { path: '/bank', name: 'bank-ledger', component },
    { path: '/worksheet', name: 'report-income-tax', component },
    { path: '/vat', name: 'report-vat-return', component },
  ] })
  await router.push('/')
  const worksheet = ref({ year: 2026, bookVersion: 'worksheet-v1' })
  const host = mount({
    render: () => h(NConfigProvider, { theme: darkTheme }, {
      default: () => h(VatBalancePanel, { ...worksheet.value, inWorksheet: true }),
    }),
  }, { attachTo: document.body, global: { plugins: [router, i18n] } })
  return { host, view: host.getComponent(VatBalancePanel), i18n, worksheet }
}

describe('annual VAT panel with Naive UI', () => {
  let host: VueWrapper | undefined
  beforeEach(() => {
    vi.resetAllMocks()
    read.mockResolvedValue(basis())
  })
  afterEach(() => { host?.unmount() })

  it('explains a future opening cutoff only in the current balance card', async () => {
    const data = basis(2028)
    data.cutoff = { ...data.cutoff, payable: '126', receivable: '0', kind: 'reconciled' }
    data.current = { ...data.current, through: '2027-02-02' }
    data.issues = [{ code: 'before_opening_cutoff', blocking: true, views: ['current'] }]
    read.mockResolvedValue(data)
    const mounted = await setup()
    host = mounted.host
    const { view, i18n, worksheet } = mounted
    worksheet.value = { year: 2028, bookVersion: 'future-worksheet' }
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()

    const [cutoff, current] = view.findAll('.vat-balance-grid > .n-card')
    expect(cutoff!.get('code').text()).toBe('126')
    expect(cutoff!.find('.n-alert').exists()).toBe(false)
    expect(current!.findAll(`[aria-label="${en.incomeTax.noAmount}"]`)).toHaveLength(2)
    expect(current!.get('.n-alert[role="alert"]').text()).toBe(en.vatBalance.issue.before_opening_cutoff)
    expect(current!.text()).not.toContain(en.vatBalance.itemDetails)

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(current!.get('.n-alert[role="alert"]').text()).toBe(zh.vatBalance.issue.before_opening_cutoff)
  })

  it.each(['collapsed', 'expanded'])('invalidates the %s panel when the worksheet refreshes', async (state) => {
    const mounted = await setup()
    host = mounted.host
    const { view, worksheet } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await view.get('[aria-label="Q4 book basis"] .n-base-selection').trigger('click')
    await flushPromises()
    const estimate = [...document.querySelectorAll<HTMLElement>('.n-base-select-option')]
      .find(node => node.textContent?.includes(en.vatBalance.quarterKind.estimate))
    expect(estimate).toBeTruthy()
    estimate?.click()
    await flushPromises()
    await view.get('input[id$="-q4-amount"]').setValue('126')
    await view.get('input[id$="-q4-evidence-reference"]').setValue(longReference)
    await view.get('textarea[id$="-q4-evidence-explanation"]').setValue('Synthetic estimate checked.')

    const original = { ...basis(), replacement_required: true }
    const confirmed = { ...original, replacement_confirmed: true }
    preview.mockResolvedValueOnce(original).mockResolvedValueOnce(confirmed)
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const checkbox = view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)!
    await checkbox.trigger('keydown', { key: ' ', code: 'Space' })
    await checkbox.trigger('keyup', { key: ' ', code: 'Space' })
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(en.vatBalance.replacementConfirmed)
    let finishOldPreview!: (value: VatBalance) => void
    preview.mockReturnValueOnce(new Promise(resolve => { finishOldPreview = resolve }))
    await button(view, en.vatBalance.preview).trigger('click')
    expect(preview.mock.lastCall?.[1].confirm_replacement).toBe(true)
    if (state === 'collapsed') await button(view, en.vatBalance.hide).trigger('click')

    const latest = { ...basis(), book_basis: 'book-version-2', vat_basis: 'vat-version-2' }
    latest.cells[0]!.existing.amount = '321.40'
    read.mockRejectedValueOnce(new Error('Synthetic fetch failure')).mockResolvedValueOnce(latest)
    worksheet.value.bookVersion = 'worksheet-v2'
    await flushPromises()
    if (state === 'collapsed') {
      expect(read).toHaveBeenCalledTimes(1)
      await button(view, en.vatBalance.open).trigger('click')
      await flushPromises()
    }
    expect(read).toHaveBeenCalledTimes(2)
    expect(view.text()).toContain(en.vatBalance.error.failed)
    expect(view.text()).not.toContain('126.40')
    expect(view.text()).not.toContain(en.vatBalance.confirmReplacement)
    finishOldPreview(confirmed)
    await flushPromises()
    expect(view.text()).toContain(en.vatBalance.error.failed)
    expect(view.text()).not.toContain(en.vatBalance.replacementConfirmed)

    await button(view, en.vatBalance.reload).trigger('click')
    await flushPromises()
    expect(read.mock.calls).toEqual([[2026], [2026], [2026]])
    expect(view.text()).toContain('321.40')
    expect(view.text()).not.toContain(en.vatBalance.unsaved)
    expect(view.text()).not.toContain(en.vatBalance.confirmReplacement)
    expect(view.get<HTMLInputElement>('input[id$="-q4-amount"]').element.value).toBe('126')
    expect(view.get<HTMLInputElement>('input[id$="-q4-evidence-reference"]').element.value).toBe(longReference)
    preview.mockResolvedValueOnce({ ...latest, replacement_required: true })
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.lastCall).toMatchObject([2026, {
      expected_book_basis: 'book-version-2', expected_vat_basis: 'vat-version-2',
      confirm_replacement: false, quarters: [{ quarter: 4, amount: '126' }],
    }])
    expect(view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)
      ?.attributes('aria-checked')).toBe('false')
  })

  it.each(['collapsed', 'expanded'])('resets the %s panel when the worksheet switches years', async (state) => {
    const mounted = await setup()
    host = mounted.host
    const { view, worksheet } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.adjustments).trigger('click')
    await button(view, en.vatBalance.addAdjustment).trigger('click')
    await view.get('input[id$="-adjustments-0-amount"]').setValue('-10')
    let finishOldRead!: (value: VatBalance) => void
    const nextYear = basis(2027)
    nextYear.cells[0]!.existing.amount = '321.40'
    read.mockReturnValueOnce(new Promise(resolve => { finishOldRead = resolve })).mockResolvedValueOnce(nextYear)
    await button(view, en.vatBalance.reload).trigger('click')
    if (state === 'collapsed') await button(view, en.vatBalance.hide).trigger('click')
    worksheet.value = { year: 2027, bookVersion: 'worksheet-2027-v1' }
    await flushPromises()
    if (state === 'collapsed') {
      expect(read.mock.calls).toEqual([[2026], [2026]])
      finishOldRead(basis())
      await flushPromises()
      await button(view, en.vatBalance.open).trigger('click')
    } else {
      expect(view.text()).toContain('321.40')
      finishOldRead(basis())
    }
    await flushPromises()
    expect(read.mock.calls).toEqual([[2026], [2026], [2027]])
    expect(view.text()).toContain('321.40')
    expect(view.find('input[id$="-adjustments-0-amount"]').exists()).toBe(false)
    await button(view, en.vatBalance.adjustments).trigger('click')
    expect(view.find('input[id$="-adjustments-0-amount"]').exists()).toBe(false)
  })

  it('renders keyboard-reachable collapse buttons, localizes the panel and reveals long bank evidence', async () => {
    const mounted = await setup()
    host = mounted.host
    const { view, i18n } = mounted
    const open = button(view, en.vatBalance.open)
    open.element.focus()
    expect(document.activeElement).toBe(open.element)
    await open.trigger('click')
    await flushPromises()
    expect(document.activeElement?.textContent).toBe(en.vatBalance.open)
    expect(view.text()).toContain(en.vatBalance.cutoff)
    expect(view.text()).toContain(en.vatBalance.current)
    const expand = button(view, 'Classified settlements (1)')
    expand.element.focus()
    expect(document.activeElement).toBe(expand.element)
    expect(expand.attributes('aria-expanded')).toBe('false')
    await expand.trigger('click')
    await flushPromises()
    expect(expand.attributes('aria-expanded')).toBe('true')
    expect(view.text()).toContain(longReference)
    expect(view.get('a[href*="entry=entry-1"]').text()).toBe(en.vatBalance.bankEntry)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.text()).toContain(zh.vatBalance.cutoff)
    expect(view.text()).toContain(zh.vatBalance.classification.VAT_PAYMENT)
    expect(view.text()).toContain(longReference)
    await button(view, zh.vatBalance.hide).trigger('click')
    expect(document.activeElement?.textContent).toBe(zh.vatBalance.open)
  })

  it.each(['2027-01-01', '2027-07-01'])('keeps a local filing date %s and drafts after stale preview', async (day) => {
    const mounted = await setup()
    host = mounted.host
    const { view } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    const select = view.get('[aria-label="Q4 book basis"]')
    await select.get('.n-base-selection').trigger('click')
    await flushPromises()
    const option = [...document.querySelectorAll<HTMLElement>('.n-base-select-option')]
      .find(node => node.textContent?.includes(en.vatBalance.quarterKind.estimate))
    expect(option).toBeTruthy()
    option?.click()
    await flushPromises()
    await view.get('input[id$="-q4-amount"]').setValue('126')
    await view.get('input[id$="-q4-evidence-reference"]').setValue(longReference)
    await view.get('textarea[id$="-q4-evidence-explanation"]').setValue('Synthetic estimate checked.')
    const date = view.get<HTMLInputElement>('.n-date-picker[id$="-q4-filed-date"] input')
    date.element.focus()
    await date.trigger('click')
    await flushPromises()
    expect(document.body.querySelector('.n-date-panel')).toBeTruthy()
    await date.setValue(day)
    await date.trigger('keydown', { key: 'Enter', code: 'Enter' })
    await date.trigger('blur')
    await flushPromises()
    expect(preview).not.toHaveBeenCalled()

    preview.mockRejectedValueOnce(new ApiError(409, {}, 'stale'))
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.calls[0]?.[1].quarters?.[0]).toMatchObject({
      kind: 'estimate', quarter: 4, amount: '126', filed_on: day,
    })
    expect(view.text()).toContain(en.vatBalance.error.stale)
    expect(view.get<HTMLInputElement>('input[id$="-q4-evidence-reference"]').element.value).toBe(longReference)
    const result = basis()
    result.cutoff = { ...result.cutoff, payable: '126', receivable: '0', kind: 'reconciled' }
    result.current = { ...result.current, payable: '26', receivable: '0', kind: 'reconciled' }
    result.replacement_required = true
    let finish!: (value: VatBalance) => void
    preview.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await button(view, en.vatBalance.reload).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.preview).trigger('click')
    expect(button(view, en.vatBalance.preview).element.disabled).toBe(true)
    finish(result)
    await flushPromises()
    expect(view.text()).toContain(en.vatBalance.unsaved)
    const checkbox = view.get<HTMLElement>('.n-checkbox[role="checkbox"]')
    expect(checkbox.attributes('tabindex')).toBe('0')
    // Locate the actual confirmation control after the quarter evidence checkbox.
    const confirm = view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)!
    await confirm.trigger('keydown', { key: ' ', code: 'Space' })
    await confirm.trigger('keyup', { key: ' ', code: 'Space' })
    expect(confirm.attributes('aria-checked')).toBe('true')
    preview.mockResolvedValueOnce({ ...result, replacement_confirmed: true })
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.lastCall?.[1].confirm_replacement).toBe(true)
    expect(view.text()).toContain(en.vatBalance.replacementConfirmed)

    await confirm.trigger('keydown', { key: ' ', code: 'Space' })
    await confirm.trigger('keyup', { key: ' ', code: 'Space' })
    expect(view.text()).not.toContain(en.vatBalance.replacementConfirmed)
    await confirm.trigger('keydown', { key: ' ', code: 'Space' })
    await confirm.trigger('keyup', { key: ' ', code: 'Space' })
    expect(view.text()).not.toContain(en.vatBalance.replacementConfirmed)
    preview.mockResolvedValueOnce({ ...result, replacement_confirmed: true })
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const amount = view.get('input[id$="-q4-amount"]')
    await amount.setValue('226')
    await amount.setValue('126')
    expect(confirm.attributes('aria-checked')).toBe('false')
    expect(view.text()).not.toContain(en.vatBalance.replacementConfirmed)
    await amount.setValue('226')
    const staleConfirm = view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)!
    expect(staleConfirm.attributes('aria-disabled')).toBe('true')
    await staleConfirm.trigger('keydown', { key: ' ', code: 'Space' })
    await staleConfirm.trigger('keyup', { key: ' ', code: 'Space' })
    expect(staleConfirm.attributes('aria-checked')).toBe('false')
    const updated = { ...result, cutoff: { ...result.cutoff, basis: 'updated', payable: '226' } }
    preview.mockResolvedValueOnce(updated)
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.lastCall?.[1]).toMatchObject({ confirm_replacement: false, quarters: [{ amount: '226' }] })
    expect(view.text()).not.toContain(en.vatBalance.replacementConfirmed)
    expect(staleConfirm.attributes('aria-disabled')).not.toBe('true')
  })

  it('opens the collapsed adjustment and focuses its first missing field with localized feedback', async () => {
    const mounted = await setup()
    host = mounted.host
    const { view, i18n } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    const section = button(view, en.vatBalance.adjustments)
    await section.trigger('click')
    await button(view, en.vatBalance.addAdjustment).trigger('click')
    // Seed the period through the real select's model event because happy-dom
    // does not lay out its virtualized options list.
    const period = view.findAllComponents(NSelect)
      .find(select => select.attributes('id')?.endsWith('-adjustments-0-period'))
    expect(period).toBeTruthy()
    period?.vm.$emit('update:value', '2026-4')
    await view.get('input[id$="-adjustments-0-amount"]').setValue('-10')
    await section.trigger('click')
    expect(section.attributes('aria-expanded')).toBe('false')
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(section.attributes('aria-expanded')).toBe('true')
    const date = view.get('[data-invalid-vat-field="adjustments-0-date"]')
    expect(date.text()).toContain(en.vatBalance.fieldError.date)
    expect(document.activeElement).toBe(date.get('[tabindex="0"]').element)
    expect(document.getElementById(date.attributes('aria-describedby')!)?.textContent)
      .toBe(en.vatBalance.fieldError.date)
    expect(view.get<HTMLInputElement>('input[id$="-adjustments-0-amount"]').element.value).toBe('-10')
    expect(preview).not.toHaveBeenCalled()
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(date.text()).toContain(zh.vatBalance.fieldError.date)
  })

  it('links field feedback to the real opening and manual amount inputs', async () => {
    const mounted = await setup()
    host = mounted.host
    const { view } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.openingItems).trigger('click')
    await button(view, en.vatBalance.addOpening).trigger('click')
    await button(view, en.vatBalance.manual).trigger('click')
    const manual = view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.useManual)!
    await manual.trigger('keydown', { key: ' ', code: 'Space' })
    await manual.trigger('keyup', { key: ' ', code: 'Space' })
    const opening = view.get<HTMLInputElement>('input[id$="-opening-0-amount"]')
    const payable = view.get<HTMLInputElement>('input[id$="-manual-payable"]')
    await opening.setValue('10.123')
    await payable.setValue('-5')
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const openingFeedback = opening.attributes('aria-describedby')
    const payableFeedback = payable.attributes('aria-describedby')
    expect(document.getElementById(openingFeedback!)?.textContent).toBe(en.vatBalance.fieldError.decimal)
    expect(document.getElementById(payableFeedback!)?.textContent).toBe(en.vatBalance.fieldError.nonNegative)
    expect(preview).not.toHaveBeenCalled()
  })

  it('maps server validation to the submitted quarter without echoing the request or server detail', async () => {
    const mounted = await setup()
    host = mounted.host
    const { view } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await view.get('[aria-label="Q4 book basis"] .n-base-selection').trigger('click')
    await flushPromises()
    const estimate = [...document.querySelectorAll<HTMLElement>('.n-base-select-option')]
      .find(node => node.textContent?.includes(en.vatBalance.quarterKind.estimate))
    expect(estimate).toBeTruthy()
    estimate?.click()
    await flushPromises()
    const amount = view.get<HTMLInputElement>('input[id$="-q4-amount"]')
    await amount.setValue('bad value')
    await button(view, en.vatBalance.preview).trigger('click')
    expect(document.activeElement).toBe(amount.element)
    expect(view.text()).toContain(en.vatBalance.fieldError.decimal)
    await amount.setValue('126')
    await view.get('input[id$="-q4-evidence-reference"]').setValue(longReference)
    await view.get('textarea[id$="-q4-evidence-explanation"]').setValue('Synthetic estimate checked.')
    preview.mockRejectedValueOnce(new ApiError(422, {
      detail: [{ loc: ['body', 'quarters', 0, 'estimate', 'amount'], msg: 'RAW_SECRET', input: 'RAW_SECRET' }],
    }, 'RAW_SECRET'))
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(view.get('[data-invalid-vat-field="q4-amount"]').text()).toContain(en.vatBalance.fieldError.rejected)
    expect(document.activeElement).toBe(amount.element)
    expect(amount.element.value).toBe('126')
    expect(view.text()).not.toContain('RAW_SECRET')
  })
})
