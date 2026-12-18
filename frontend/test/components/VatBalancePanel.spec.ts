import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { NConfigProvider, NSelect, darkTheme } from 'naive-ui'
import { h, ref } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ApiError } from '../../src/api/http'
import { fetchVatBalance, previewVatBalance, saveVatBalance, type VatBalance } from '../../src/api/vatBalance'
import type { components } from '../../src/api/schema'
import VatBalancePanel from '../../src/components/reports/VatBalancePanel.vue'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'

vi.mock('../../src/api/vatBalance', () => ({ fetchVatBalance: vi.fn(), previewVatBalance: vi.fn(), saveVatBalance: vi.fn() }))
const read = vi.mocked(fetchVatBalance)
const preview = vi.mocked(previewVatBalance)
const save = vi.mocked(saveVatBalance)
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

async function setup(year = 2026) {
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const component = { template: '<div />' }
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', name: 'home', component },
    { path: '/bank', name: 'bank-ledger', component },
    { path: '/worksheet', name: 'report-income-tax', component },
    { path: '/vat', name: 'report-vat-return', component },
    { path: '/reports/income-tax/:year/pre-close', name: 'report-book-year-preview', component },
    { path: '/reports/income-tax/:year/versions/:version', name: 'report-book-year-version', component },
  ] })
  await router.push('/')
  const worksheet = ref({ year, bookVersion: 'worksheet-v1' })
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

  it('focuses the localized filing date error and previews again after a date is entered', async () => {
    const data = basis()
    data.quarters[3]!.decision = {
      kind: 'filed', quarter: 4, amount: '126', filed_amount: '127',
      evidence: { reference: longReference, explanation: 'Checked synthetic annual return' },
      difference_evidence: { reference: 'Filed variance', explanation: 'Confirmed return' },
    }
    read.mockResolvedValue(data)
    preview.mockResolvedValueOnce({
      ...data,
      can_save: false,
      issues: [{ code: 'filing_date_required', blocking: true, views: ['current'],
        period: { tax_year: 2026, quarter: 4 } }],
    }).mockResolvedValueOnce({ ...data, can_save: true })
    const mounted = await setup()
    host = mounted.host
    const { view, i18n } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const field = view.get('[data-invalid-vat-field="q4-filed-date"]')
    const date = field.get<HTMLInputElement>('.n-date-picker input')
    const dateControl = field.get('.n-date-picker [tabindex="0"]')
    expect(document.activeElement).toBe(dateControl.element)
    expect(field.text()).toContain(en.vatBalance.fieldError.filingDate)
    expect(document.getElementById(field.attributes('aria-describedby')!)?.textContent)
      .toBe(en.vatBalance.fieldError.filingDate)
    expect(view.findAll('button').some(node => node.text() === en.vatBalance.save)).toBe(false)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(field.text()).toContain(zh.vatBalance.fieldError.filingDate)
    expect(document.activeElement).toBe(dateControl.element)
    await date.trigger('click')
    await flushPromises()
    expect(document.body.querySelector('.n-date-panel')).toBeTruthy()
    await date.setValue('2027-01-03')
    await date.trigger('keydown', { key: 'Enter', code: 'Enter' })
    await date.trigger('blur')
    await button(view, zh.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.lastCall?.[1].quarters?.at(-1)).toMatchObject({
      filed_on: '2027-01-03', filed_amount: '127',
    })
    expect(view.find('[data-invalid-vat-field="q4-filed-date"]').exists()).toBe(false)
    expect(button(view, zh.vatBalance.save).element.disabled).toBe(false)
  })

  it('shows the affected row and tax period for amounts that cannot be saved', async () => {
    const data = basis()
    preview.mockResolvedValue({
      ...data,
      can_save: false,
      issues: [
        { code: 'amount_out_of_range', blocking: true, views: ['cutoff'], cell: 'vat_payable' },
        { code: 'amount_out_of_range', blocking: true, views: ['current'],
          period: { tax_year: 2026, quarter: 4 } },
      ],
    })
    const mounted = await setup()
    host = mounted.host
    const { view, i18n } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const issues = button(view, i18n.global.t('vatBalance.issues', { count: 2 }))
    await issues.trigger('click')
    expect(issues.attributes('aria-expanded')).toBe('true')
    expect(view.get('ul').text()).toContain(en.vatBalance.issue.amount_out_of_range)
    expect(view.get('ul').text()).toContain(en.incomeTax.balance.rows.vat_payable)
    expect(view.get('ul').text()).toContain(i18n.global.t('vatBalance.period', { year: 2026, quarter: 4 }))
    expect(view.findAll('button').some(node => node.text() === en.vatBalance.save)).toBe(false)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('ul').text()).toContain(zh.vatBalance.issue.amount_out_of_range)
    expect(view.get('ul').text()).toContain(zh.incomeTax.balance.rows.vat_payable)
    expect(save).not.toHaveBeenCalled()
  })

  it('saves a compared pair, keeps the draft on conflict and requires another confirmation', async () => {
    const current = basis()
    current.quarters[3]!.decision = {
      kind: 'estimate', quarter: 4, amount: '126',
      evidence: { reference: longReference, explanation: 'Checked synthetic filing draft' },
    }
    const proposed = { ...current, can_save: true, replacement_required: true,
      cutoff: { ...current.cutoff, basis: 'tested-cutoff', payable: '126', receivable: '80' } }
    read.mockResolvedValue(current)
    preview.mockResolvedValue(proposed)
    save.mockRejectedValueOnce(new ApiError(409, { detail: {
      code: 'vat_balance_stale', rows: ['vat_payable'],
      book_basis: 'new-book-version', vat_basis: 'new-vat-version',
    } }, 'stale'))
    save.mockResolvedValueOnce({
      ...proposed,
      saved_revision: {
        version: 3, previous_version: 2, book_revision: 10, close_version: null,
        saved_at: '2027-01-03T12:00:00Z', actor_id: 'owner', reason: 'Reviewed',
        cell_revisions: {},
      },
    })
    const mounted = await setup()
    host = mounted.host
    const { view } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    async function compareAndConfirm() {
      await button(view, en.vatBalance.preview).trigger('click')
      await flushPromises()
      expect(button(view, en.vatBalance.save).element.disabled).toBe(true)
      const checkbox = view.findAll('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)!
      await checkbox.trigger('keydown', { key: ' ', code: 'Space' })
      await checkbox.trigger('keyup', { key: ' ', code: 'Space' })
      expect(button(view, en.vatBalance.save).element.disabled).toBe(false)
    }
    await compareAndConfirm()
    await button(view, en.vatBalance.save).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(en.vatBalance.error.stale)
    expect(view.get('[data-vat-error] li').text()).toBe(en.incomeTax.balance.rows.vat_payable)
    expect(view.get<HTMLInputElement>('input[id$="-q4-amount"]').element.value).toBe('126')
    expect(view.get<HTMLInputElement>('input[id$="-q4-evidence-reference"]').element.value).toBe(longReference)
    expect(document.activeElement).toBe(view.get('[data-vat-error]').element)
    await button(view, en.vatBalance.reload).trigger('click')
    await flushPromises()
    await compareAndConfirm()
    await button(view, en.vatBalance.save).trigger('click')
    await flushPromises()
    expect(save).toHaveBeenCalledTimes(2)
    expect(save.mock.lastCall).toMatchObject([2026, {
      expected_book_basis: current.book_basis, expected_vat_basis: current.vat_basis,
      expected_cutoff_basis: 'tested-cutoff', confirm_replacement: true,
    }])
    expect(save.mock.calls[0]?.[1].command_id).not.toBe(save.mock.calls[1]?.[1].command_id)
    expect(view.text()).toContain(en.vatBalance.saved.replace('{version}', '3'))
  })

  it.each(['duplicate', 'closed'] as const)('handles the real 409 response for %s conflicts', async (kind) => {
    const closed = kind === 'closed'
    const current = basis()
    current.quarters[3]!.decision = {
      kind: 'estimate', quarter: 4, amount: '126',
      evidence: { reference: 'Original evidence', explanation: 'Checked synthetic filing draft' },
    }
    if (closed) current.active_close_version = 1
    read.mockResolvedValue(current)
    preview.mockResolvedValue({ ...current, can_save: true, replacement_required: true })
    const response: components['schemas']['VatBalanceConflict'] | components['schemas']['ClosedBookYearConflictResponse'] =
      closed ? { detail: {
        code: 'BOOK_YEAR_CLOSED', affected_years: [2027, 2028],
        resolution: { kind: 'reopen_book_year', year: 2028 },
      } } : { detail: {
        code: 'vat_balance_duplicate_evidence', rows: ['vat_receivable'],
        book_basis: current.book_basis, vat_basis: current.vat_basis,
      } }
    const actual = await vi.importActual<typeof import('../../src/api/vatBalance')>('../../src/api/vatBalance')
    save.mockImplementationOnce(actual.saveVatBalance)
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(Response.json(response, { status: 409 }))
    const mounted = await setup()
    host = mounted.host
    const { view, i18n } = mounted
    try {
      await button(view, en.vatBalance.open).trigger('click')
      await flushPromises()
      const evidence = view.get<HTMLInputElement>('input[id$="-q4-evidence-reference"]')
      await evidence.setValue(longReference)
      await button(view, en.vatBalance.preview).trigger('click')
      await flushPromises()
      const action = button(view, closed ? en.vatBalance.saveEvidence : en.vatBalance.save)
      const checkbox = view.findAll<HTMLElement>('.n-checkbox').find(node => node.text() === en.vatBalance.confirmReplacement)!
      expect(action.element.disabled).toBe(true)
      checkbox.element.focus()
      expect(document.activeElement).toBe(checkbox.element)
      await checkbox.trigger('keydown', { key: ' ', code: 'Space' })
      await checkbox.trigger('keyup', { key: ' ', code: 'Space' })
      expect(action.element.disabled).toBe(false)
      action.element.focus()
      await action.trigger('keydown', { key: 'Enter', code: 'Enter' })
      // happy-dom does not synthesize the native button click on Enter.
      await action.trigger('click')
      await flushPromises()
      expect(fetch).toHaveBeenCalledWith('/api/v1/reports/income-tax/2026/vat-balance', expect.objectContaining({ method: 'PUT' }))
      const alert = view.get('[data-vat-error]')
      expect(document.activeElement).toBe(alert.element)
      expect(alert.text()).not.toContain(en.vatBalance.error.stale)
      expect(evidence.element.value).toBe(longReference)
      expect(action.element.disabled).toBe(true)
      if (closed) {
        const link = alert.get<HTMLAnchorElement>('a')
        expect(alert.text()).toContain('2027')
        expect(link.text()).toBe(en.bookYear.closedConflict.review.replace('{year}', '2028'))
        expect(link.attributes('href')).toBe('/reports/income-tax/2028/pre-close')
        link.element.focus()
        expect(document.activeElement).toBe(link.element)
        expect(alert.find('button').exists()).toBe(false)
      } else {
        expect(alert.text()).toContain(en.vatBalance.error.duplicate)
        expect(alert.get('li').text()).toBe(en.incomeTax.balance.rows.vat_receivable)
      }
      i18n.global.locale.value = 'zh'
      await flushPromises()
      if (closed) {
        expect(alert.get('a').text()).toBe(zh.bookYear.closedConflict.review.replace('{year}', '2028'))
      } else {
        expect(alert.text()).toContain(zh.vatBalance.error.duplicate)
        expect(alert.get('li').text()).toBe(zh.incomeTax.balance.rows.vat_receivable)
      }
      expect(evidence.element.value).toBe(longReference)
      expect(save).toHaveBeenCalledTimes(1)
    } finally {
      fetch.mockRestore()
    }
  })

  it('saves on ordinary HTTP and keeps inherited adjustments out of the draft', async () => {
    const current = {
      ...basis(), inherited_adjustments: [{
        period: { tax_year: 2025, quarter: 4 as const }, effective_on: '2026-01-03',
        amount: '-20', evidence: { reference: longReference, explanation: 'Carried working paper' },
      }],
    }
    const proposed = { ...current, can_save: true, cutoff: { ...current.cutoff, basis: 'tested-cutoff' } }
    read.mockResolvedValue(current)
    preview.mockResolvedValue(proposed)
    save.mockResolvedValue(proposed)
    const mounted = await setup()
    host = mounted.host
    const { view } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    await button(view, en.vatBalance.adjustments).trigger('click')
    expect(view.text()).toContain(en.vatBalance.inheritedAdjustments)
    expect(view.text()).toContain(longReference)
    expect(view.find('input[id$="-adjustments-0-amount"]').exists()).toBe(false)
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    expect(preview.mock.lastCall?.[1].adjustments).toEqual([])

    const getRandomValues = crypto.getRandomValues.bind(crypto)
    vi.stubGlobal('crypto', { getRandomValues })
    try {
      await button(view, en.vatBalance.save).trigger('click')
      await flushPromises()
      expect(save.mock.lastCall?.[1]).toMatchObject({
        command_id: expect.stringMatching(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/),
        adjustments: [],
      })
    } finally {
      vi.unstubAllGlobals()
    }
  })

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

  it('localizes next-year frozen book evidence and saves raw opening inputs without consumed identifiers', async () => {
    const data = basis(2027)
    const period = { tax_year: 2026, quarter: 4 } as const
    const reference = en.vatBalance.supplementBasis
    const evidence = { reference, explanation: 'User-entered quarter evidence' }
    data.opening_basis = {
      kind: 'prior_close', explanation_key: 'incomeTax.balance.evidence.prior_close',
      previous_book_year: 2026, close_version_id: 'synthetic-close-id', close_version: 1, provisional: false,
    }
    for (const cell of data.cells) {
      const generated = cell.row === 'vat_payable'
      cell.opening = {
        ...cell.opening, status: 'calculated', amount: '26.00', can_edit: false,
        evidence: [{
          kind: 'book_supplement', source_id: generated ? 'synthetic-system' : 'synthetic-manual',
          reference, amount: '26.00', effective_on: '2026-12-31',
          explanation_key: 'incomeTax.balance.evidence.book_supplement',
          vat_reconciliation_reference: generated ? true : undefined,
        }],
      }
    }
    data.carried_opening_periods = [period]
    data.opening_items = [{
      period, amount: '26.00', evidence,
      consumed_bank_ids: Array.from({ length: 501 }, (_, i) => `bank-${i}`),
      consumed_adjustment_references: Array.from({ length: 501 }, (_, i) => `ref-${i}`),
    }]
    const previewed = { ...data, can_save: true, cutoff: { ...data.cutoff, basis: 'carry-cutoff' } }
    read.mockResolvedValue(data)
    preview.mockResolvedValue(previewed)
    save.mockResolvedValue(previewed)
    const mounted = await setup(2027)
    host = mounted.host
    const { view, i18n } = mounted
    await button(view, en.vatBalance.open).trigger('click')
    await flushPromises()
    expect(read).toHaveBeenCalledWith(2027)
    const openingReferences = () => view.findAll('.vat-balance-grid section > p').map(node => node.text())
    expect(openingReferences()).toEqual([reference, reference])
    await button(view, en.vatBalance.openingItems).trigger('click')
    const input = view.get<HTMLInputElement>('input[id$="-opening-0-evidence-reference"]')
    expect(input.element.value).toBe(reference)
    expect(view.text()).toContain(en.vatBalance.consumedFromClose)
    expect(view.find('[id$="-opening-0-bank"]').exists()).toBe(false)
    expect(view.find('[id$="-opening-0-adjustments"]').exists()).toBe(false)
    await button(view, en.vatBalance.preview).trigger('click')
    await flushPromises()
    const compact = [{ period, amount: '26.00', evidence, use_prior_close_consumed: true }]
    expect(preview.mock.calls[0]?.[1].opening_items).toEqual(compact)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.text()).toContain(zh.vatBalance.consumedFromClose)
    expect(openingReferences()).toEqual([zh.vatBalance.supplementBasis, reference])
    expect(input.element.value).toBe(reference)
    await button(view, zh.vatBalance.save).trigger('click')
    await flushPromises()
    expect(save.mock.calls[0]?.[1].opening_items).toEqual(compact)
    expect(save.mock.calls[0]?.[1].expected_cutoff_basis).toBe('carry-cutoff')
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
