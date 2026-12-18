import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { NSelect } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import IncomeTaxWorksheet from '../../src/views/reports/IncomeTaxWorksheet.vue'
import { closedBookConflict } from '../fixtures/closedBookConflict'
import {
  basis, basisConflict, empty, expense, invalid, mileage, missingCountry, mixedBasis,
  newBasis, nonEuroBasis, projection, secondEdition, supported, unavailableYear, unknownBasis, unsupportedCountry,
  validCommand, versionConflict,
} from '../fixtures/incomeTax'
import {
  bankAccountId, bankCutoffBook, bankEntryId, bankGapOneId, bankGapThreeId, bankGapTwoId, bankImportId,
  bookBasis, carriedBook, carriedSupplierBook, commonBook, cutoffAccounts, empty2026Book, laterBookBasis,
  otherCurrentDebtAtClose, ownerMovementId, priorCloseId, receivableInvoiceId, receivableRevisionId, supportingSupplier, unsettledBook,
  withBook, writtenDownEquipmentBook,
} from '../fixtures/bookBalance'

type W = components['schemas']['IncomeTaxWorksheet']
type Annual = components['schemas']['AnnualIncomeTaxWorksheet']
type Failure = components['schemas']['IncomeTaxAllocationError']
type Supplement = components['schemas']['IncomeTaxSupplement-Output']
type BookSheet = components['schemas']['BookBalanceSheet']
type BookCommand = components['schemas']['BookSupplementCommand']
type BookFailure = components['schemas']['BookSupplementError']
const reportUrl = '/api/v1/reports/income-tax/2026'
const previewUrl = `${reportUrl}/allocations/preview`
const saveUrl = `${reportUrl}/allocations`
const bookSaveUrl = `${reportUrl}/book-supplements`
const bookPreviewUrl = `${bookSaveUrl}/preview`
const fetchMock = vi.fn<typeof fetch>()
const placeholder = { render: () => null }
let wrapper: VueWrapper | undefined

function respond(url: string, body: W | Annual | Failure | BookSheet | BookFailure, method = 'GET', status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(url)
    expect(init?.method ?? 'GET').toBe(method)
    return new Response(JSON.stringify(
      method === 'GET' && 'availability' in body && !('balance_sheet' in body) ? withBook(body) : body,
    ), { status })
  })
}

function respondSavedAllocation(body: W, sheet = empty2026Book) {
  respond(saveUrl, body, 'PUT')
  respond(reportUrl, withBook(body, sheet))
}

function posted(url: string) {
  return fetchMock.mock.calls.filter(([target]) => target === url)
    .map(([, options]) => JSON.parse(String(options?.body)))
}

async function open(worksheet: W | Annual, path = '/reports/income-tax') {
  respond(`/api/v1/reports/income-tax/${worksheet.year}`, worksheet)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'report-income-tax', path: '/reports/income-tax', component: IncomeTaxWorksheet },
      { name: 'report-income-tax-filing', path: '/reports/income-tax/:year/filing', component: placeholder },
      { name: 'report-book-year-preview', path: '/reports/income-tax/:year/pre-close', component: placeholder },
      { name: 'report-book-year-version', path: '/reports/income-tax/:year/book-versions/:version', component: placeholder },
      { name: 'invoice-edit', path: '/invoices/:id/edit', component: placeholder },
      { name: 'quote-edit', path: '/quotes/:id/edit', component: placeholder },
      { name: 'external-sales-detail', path: '/external-sales/:id', component: placeholder },
      { name: 'expense-edit', path: '/expenses/:id/edit', component: placeholder },
      { name: 'mileage-expense-edit', path: '/expenses/mileage/:id/edit', component: placeholder },
      { name: 'fixed-asset-register', path: '/fixed-assets', component: placeholder },
      { name: 'bank-ledger', path: '/bank-ledger', component: placeholder },
      { name: 'bank-import-preview', path: '/bank-ledger/imports/:id', component: placeholder },
    ],
  })
  await router.push(path)
  const i18n = createI18n({
    legacy: false,
    locale: 'en',
    messages: {
      en: {
        ...en,
        incomeTax: {
          ...en.incomeTax,
          rows: { ...en.incomeTax.rows, be_sales: 'Recognized sales for the test edition.', be_profit: 'Book result for the test edition.' },
        },
      },
      zh: {
        ...zh,
        incomeTax: {
          ...zh.incomeTax,
          rows: { ...zh.incomeTax.rows, be_sales: '测试版本的已确认销售。', be_profit: '测试版本的账面结果。' },
        },
      },
    },
  })
  const view = mount(RouterView, { attachTo: document.body, global: { plugins: [router, i18n] } })
  wrapper = view
  await flushPromises()
  return { view, i18n, router }
}

function button(view: VueWrapper, name: string) {
  const found = view.findAll<HTMLButtonElement>('button').find(item => item.text() === name)
  if (!found) throw new Error(`Missing button ${name}`)
  return found
}

async function edit(view: VueWrapper, source: W['sources'][number] = expense) {
  const reference = source.document_reference || source.document_id
  const edit = view.get<HTMLButtonElement>(`button[aria-label="Edit allocation for ${reference}"]`)
  edit.element.focus()
  await edit.trigger('click')
  expect(document.activeElement?.id).toBe('allocation-editor-heading')
  return view.get('.allocation-editor')
}

async function splitExpense(view: VueWrapper) {
  const editor = await edit(view)
  const splitAmounts = () => editor.findAll<HTMLInputElement>('input[inputmode="decimal"]')
  await chooseEditorOption(editor, 'purchases')
  await splitAmounts()[0]!.setValue('20.00')
  await button(view, 'Add split').trigger('click')
  await chooseEditorOption(editor, 'other_operating_costs', 1)
  await splitAmounts()[1]!.setValue('10.00')
  await editor.get('textarea').setValue(validCommand.reason)
  return { editor, splitAmounts }
}

async function preview(view: VueWrapper) {
  expect(button(view, 'Preview allocation').element.disabled).toBe(false)
  await view.get('.allocation-form').trigger('submit')
  await flushPromises()
}

async function editSupplement(view: VueWrapper, label: string) {
  const edit = view.get<HTMLButtonElement>(`button[aria-label="Edit supplement for ${label}"]`)
  edit.element.focus()
  await edit.trigger('click')
  expect(document.activeElement?.id).toBe('supplement-editor-heading')
  return view.get('.supplement-editor')
}

async function previewSupplement(view: VueWrapper) {
  expect(button(view, 'Preview supplement').element.disabled).toBe(false)
  await view.get('.supplement-form').trigger('submit')
  await flushPromises()
}

function projectedIncomeSupplement(
  rowId: string,
  decision: Supplement | null,
  status: W['rows'][number]['input_status'],
  periodResult: string,
): W {
  const delta = decision?.kind === 'amount' ? decision.amount : null
  return {
    ...supported,
    rows: supported.rows.map(row => row.id === rowId ? {
      ...row, supplement: decision, input_status: status, supplemental_delta: delta, amount: delta,
    } : row),
    profit_loss: {
      ...supported.profit_loss, supplemental_revenue: delta ?? '0.00',
      supplemental_profit_delta: delta ?? '0.00', period_result: periodResult,
    },
  }
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-11-30T11:00:00Z'))
  fetchMock.mockReset().mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

function editorOption(editor: VueWrapper, value: string) {
  return editor.getComponent(NSelect).props('options').find(option => option.value === value)
}

async function chooseEditorOption(editor: VueWrapper, value: string, index = 0) {
  editor.findAllComponents(NSelect)[index]!.vm.$emit('update:value', value)
  await nextTick()
}

describe('annual income tax worksheet', () => {
  it.each([
    [missingCountry, 'Set the registered company country', '请填写企业注册国家'],
    [unsupportedCountry, 'There is no published filing worksheet for BE', 'BE 暂无已发布的申报工作表'],
  ] as const)('retains accrued figures and translates availability on locale change ($availability)', async (data, english, chinese) => {
    const { view, i18n } = await open(data)
    expect(view.get('[aria-labelledby="accounting-basis-title"]').text()).toContain(english)
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).toContain('88.00')
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)
    expect(view.text()).not.toContain('nl-2026-v1')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get('[aria-labelledby="accounting-basis-title"]').text()).toContain(chinese)
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).toContain('88.00')
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('shows an unavailable tax year and opens a published year through the same API', async () => {
    const { view, i18n } = await open(empty)
    respond('/api/v1/reports/income-tax/2027', unavailableYear)
    await view.get('#income-tax-year').setValue('2027')
    await view.get('.year-form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('There is no published filing worksheet for NL in 2027')
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).toContain('0.00')
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.text()).toContain('NL 暂无 2027 年的申报工作表')
    respond(reportUrl, empty)
    await view.get('button[aria-label="加载已发布的 2026 纳税年度"]').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('NL · 2026 · nl-2026-v1')
    expect(view.text()).toContain('本纳税年度没有已确认的账务来源。')
  })

  it('retains the selected tax year through a same-tab document link and browser back in January', async () => {
    vi.setSystemTime(new Date('2027-01-01T00:00:00Z'))
    const { view, router } = await open(unavailableYear)
    expect(router.currentRoute.value.query.year).toBe('2027')
    respond(reportUrl, supported)
    await view.get('button[aria-label="Load published tax year 2026"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.year).toBe('2026')
    await view.get('button[aria-label="View sources for Omzet (2)"]').trigger('click')
    await view.get('a[href="/invoices/00000000-0000-4000-8000-000000000010/edit"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('invoice-edit')

    respond(reportUrl, supported)
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query.year).toBe('2026')
    expect(view.text()).toContain('NL · 2026 · nl-2026-v1')
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/reports/income-tax/2027', reportUrl, reportUrl,
    ])
  })

  it('canonicalizes an invalid year query and preserves the other query parameters', async () => {
    const { view, router } = await open(empty, '/reports/income-tax?year=2026&year=2027&extra=keep')
    expect(router.currentRoute.value.query).toEqual({ year: '2026', extra: 'keep' })
    expect(view.text()).toContain('NL · 2026 · nl-2026-v1')
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('loads a deep-linked tax year and ignores an earlier response after navigation', async () => {
    vi.setSystemTime(new Date('2027-01-01T00:00:00Z'))
    const { view, router } = await open(empty, '/reports/income-tax?year=2026')
    expect(view.text()).toContain('NL · 2026 · nl-2026-v1')

    let resolveEarlier!: (response: Response) => void
    const earlier = new Promise<Response>(resolve => { resolveEarlier = resolve })
    fetchMock.mockReturnValueOnce(earlier)
    await router.push({ query: { year: '2027' } })
    await flushPromises()
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)

    respond(reportUrl, supported)
    await router.push({ query: { year: '2026' } })
    await flushPromises()
    resolveEarlier(new Response(JSON.stringify(unavailableYear)))
    await flushPromises()
    expect(view.text()).toContain('NL · 2026 · nl-2026-v1')
    expect(view.text()).not.toContain('in 2027')
  })

  it('distinguishes unknown, zero and not applicable book entries and links the separate filing worksheet', async () => {
    const { view } = await open(withBook(empty, empty2026Book))
    expect(view.text()).toContain('No accounting sources were recognized in this tax year.')
    expect(view.get('[data-book-row="equipment"] [data-position="opening"]').text()).toContain('Unknown')
    expect(view.get('[data-book-row="cash"] [data-position="closing"]').text()).toContain('Confirmed zero')
    expect(view.get('[data-book-row="cash"] [data-position="closing"]').get('code').text()).toBe('0.00')
    const inventory = view.get('[data-book-row="inventory"] [data-position="closing"]')
    expect(inventory.text()).toContain('Not applicable')
    expect(inventory.find('button[aria-label="Copy 0.00"]').exists()).toBe(false)
    expect(view.get('[data-filing-action="open"]').attributes('href')).toBe('/reports/income-tax/2026/filing')
    expect(view.find('[data-field-id="private_use"]').exists()).toBe(false)
    expect(view.find('.allocation-editor').exists()).toBe(false)
  })

  it('labels a known non-filing currency while keeping its native accounting figures', async () => {
    const { view } = await open(nonEuroBasis)
    const figures = view.get('[aria-labelledby="accrued-figures-title"]')
    expect(figures.text()).toContain('Accrued profit and loss (USD)')
    expect(figures.text()).toContain('Filing amounts are unavailable for this accounting currency.')
    expect(figures.text()).toContain('88.00')
    expect(figures.text()).not.toContain('Period result with supplements')
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)
  })

  it.each([
    [mixedBasis, 'different accounting currencies', '不同的记账币种'],
    [unknownBasis, 'could not be confirmed', '记账币种无法核实'],
  ] as const)('shows the $accounting_basis explanation without giving an unverified total', async (data, english, chinese) => {
    const { view, i18n } = await open(data)
    const figures = view.get('[aria-labelledby="accrued-figures-title"]')
    expect(figures.text()).toContain(english)
    expect(figures.find('code').exists()).toBe(false)
    expect(figures.find('button').exists()).toBe(false)
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(figures.text()).toContain(chinese)
  })

  it('keeps the Dutch label and canonical copy amount across a live locale switch', async () => {
    const { view, i18n } = await open(supported)
    const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue()
    const row = view.get('[data-field-id="sales"]')
    expect(row.get('.filing-label').text()).toBe('Omzet')
    expect(row.text()).toContain('Recognized sales, including posted external sales')
    expect(view.text()).toContain('A filing worksheet is available for this edition.')
    expect(view.text()).toContain('Provisional')
    expect(view.get('.basis-reference code').text()).toBe(basis)
    await row.get('button[aria-label="Copy 240.00"]').trigger('click')
    await flushPromises()
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(row.get('.filing-label').text()).toBe('Omzet')
    expect(row.text()).toContain('已确认的销售，包括已入账的外部销售')
    expect(view.text()).toContain('此申报版本已有所得税工作表。')
    await row.get('button[aria-label="复制 240.00"]').trigger('click')
    await flushPromises()
    expect(copy.mock.calls).toEqual([['240.00'], ['240.00']])
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('renders the second edition from the same catalogue shape and resolves that edition’s keys', async () => {
    const { view, i18n } = await open(secondEdition)
    expect(view.text()).toContain('BE · 2026 · be-2026-test-v1')
    expect(view.text()).toContain('Finalized')
    expect(view.get('[data-field-id="be_sales"] .filing-label').text()).toBe('Chiffre d’affaires témoin')
    expect(view.get('[data-field-id="be_profit"] .filing-label').text()).toBe('Résultat comptable témoin')
    expect(view.get('[data-field-id="be_sales"]').text()).toContain('Recognized sales for the test edition.')
    expect(view.find('[data-field-id="sales"]').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get('[data-field-id="be_sales"]').text()).toContain('测试版本的已确认销售。')
    expect(view.get('[data-field-id="be_profit"]').text()).toContain('测试版本的账面结果。')
    expect(view.find('[data-field-id="be_sales"] button[aria-label="复制 240.00"]').exists()).toBe(true)
  })

  it('opens recognized source details and connects mileage records with their accounting evidence', async () => {
    const legacyMileage = {
      ...mileage, id: 'mileage:legacy', document_id: '00000000-0000-4000-8000-000000000006',
      document_reference: 'Synthetic legacy mileage', related_document_id: null,
    } satisfies W['sources'][number]
    const { view } = await open({
      ...supported,
      sources: [...supported.sources, mileage, legacyMileage],
      unassigned_source_ids: [...supported.unassigned_source_ids, mileage.id, legacyMileage.id],
    })
    const sourceToggle = view.get('button[aria-label="View sources for Omzet (2)"]')
    expect(sourceToggle.attributes('aria-expanded')).toBe('false')
    await sourceToggle.trigger('click')
    expect(sourceToggle.attributes('aria-expanded')).toBe('true')
    const sales = view.get('#income-tax-source-row-sales')
    expect(sales.text()).toContain('INV-SYNTH-120')
    expect(sales.get('time').attributes('datetime')).toBe('2026-12-29')
    expect(sales.get('a[href="/invoices/00000000-0000-4000-8000-000000000010/edit"]').text()).toBe('INV-SYNTH-120')
    expect(sales.get('a[href="/external-sales/00000000-0000-4000-8000-000000000011"]').text()).toBe('EXT-SYNTH-120')
    const review = view.get('[aria-labelledby="unmapped-title"]')
    expect(review.text()).toContain('Synthetic supplier')
    expect(review.get(`a[href="/expenses/mileage/${mileage.related_document_id}/edit"]`).text()).toBe('Synthetic mileage')
    expect(review.get(`a[href="/expenses/${mileage.document_id}/edit"]`).text()).toBe(mileage.document_id)
    expect(review.get(`a[href="/expenses/${legacyMileage.document_id}/edit"]`).text()).toBe('Synthetic legacy mileage')
    expect(review.get(`a[href="/expenses/${expense.document_id}/edit"]`).text()).toBe('Synthetic unpaid supplier')
    await edit(view)
    expect(button(view, 'Preview allocation').element.disabled).toBe(true)
    await button(view, 'Cancel edit').trigger('click')
    expect(document.activeElement?.getAttribute('aria-label')).toBe('Edit allocation for Synthetic unpaid supplier')
  })

  it('previews a complete string-valued split and saves the reviewed command', async () => {
    const { view } = await open(supported)
    const { editor, splitAmounts } = await splitExpense(view)
    await splitAmounts()[1]!.setValue('10,00')
    expect(button(view, 'Preview allocation').element.disabled).toBe(true)
    expect(editor.text()).toContain('Enter a decimal with up to 15 whole digits')
    await splitAmounts()[1]!.setValue('10.00')

    respond(previewUrl, projection, 'POST')
    await preview(view)
    expect(posted(previewUrl)).toEqual([validCommand])
    expect(document.activeElement?.id).toBe('allocation-preview-heading')
    expect(editor.get('.allocation-preview').text()).toContain('Overige bedrijfskosten')
    expect(editor.get('.allocation-preview').text()).toContain('2.00')
    expect(editor.get('.allocation-preview').text()).toContain('88.00')
    expect(view.get('[aria-labelledby="unmapped-title"]').text()).toContain('32.00')

    await editor.get('textarea').setValue(`${validCommand.reason} Reviewed.`)
    expect(view.find('.allocation-preview').exists()).toBe(false)
    await editor.get('textarea').setValue(validCommand.reason)
    respond(previewUrl, projection, 'POST')
    await preview(view)
    respondSavedAllocation({ ...projection, allocation_version: 1 })
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([validCommand])
    expect(view.find('.allocation-editor').exists()).toBe(false)
    expect(document.activeElement?.textContent).toBe('Allocation saved.')
    expect(view.get('[aria-labelledby="unmapped-title"]').text()).not.toContain('Synthetic unpaid supplier')
    expect(view.get('[data-field-id="purchases"]').text()).toContain('20.00')
  })

  it('shows a successful P&L save separately from a failed annual refresh and retries the read only', async () => {
    const { view } = await open(withBook(supported, commonBook))
    await splitExpense(view)
    respond(previewUrl, projection, 'POST')
    await preview(view)
    const result = { ...projection, allocation_version: 1 }
    respond(saveUrl, result, 'PUT')
    respond(reportUrl, versionConflict, 'GET', 500)
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('Allocation saved.')
    expect(view.get('[role="alert"]').text()).toContain('The updated worksheet could not be loaded.')
    expect(view.find('[aria-labelledby="book-balance-heading"]').exists()).toBe(false)
    expect(view.find('.allocation-editor').exists()).toBe(false)

    respond(reportUrl, withBook(result, commonBook))
    await view.get('.year-form').trigger('submit')
    await flushPromises()
    expect(view.get('[data-equity-check="book_profit"] code').text()).toBe('88.00')
    expect(posted(saveUrl)).toEqual([validCommand])
  })

  it('surfaces a server split error, preserves input and lets the user correct it', async () => {
    const { view } = await open(supported)
    const { editor, splitAmounts } = await splitExpense(view)
    await splitAmounts()[1]!.setValue('9.99')
    respond(previewUrl, invalid, 'POST', 400)
    await preview(view)
    expect(editor.get('[role="alert"]').text()).toContain('split amounts must add up to the recognized source amount')
    expect(splitAmounts()[1]!.element.value).toBe('9.99')
    expect(editor.get('textarea').element.value).toBe(validCommand.reason)
    expect(editor.find('.allocation-preview').exists()).toBe(false)
    await splitAmounts()[1]!.setValue('10.00')
    respond(previewUrl, projection, 'POST')
    await preview(view)
    expect(editor.find('[role="alert"]').exists()).toBe(false)
    expect(button(view, 'Save allocation').element.disabled).toBe(false)
  })

  it('retains the allocation splits and reason when the book closes after preview', async () => {
    const { view } = await open(supported)
    const { editor, splitAmounts } = await splitExpense(view)
    await editor.get('textarea').setValue(`  ${validCommand.reason}  `)
    respond(previewUrl, projection, 'POST')
    await preview(view)
    respond(saveUrl, closedBookConflict, 'PUT', 409)
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()

    const alert = editor.get('[data-book-year-conflict]')
    expect(alert.text()).toContain('closed book years 2025 and 2026')
    expect(alert.get('a').attributes('href')).toBe('/reports/income-tax/2027/pre-close')
    expect(editor.find('.allocation-preview').exists()).toBe(false)
    expect(splitAmounts().map(item => item.element.value)).toEqual(['20.00', '10.00'])
    expect(editor.get('textarea').element.value).toBe(`  ${validCommand.reason}  `)
    expect(posted(saveUrl)).toEqual([validCommand])
  })

  it.each([
    [versionConflict, 1, basis, 'Another worksheet edit was saved'] as const,
    [basisConflict, 0, newBasis, 'The accounting basis changed'] as const,
  ])('requires re-preview after a stale save and keeps the draft (%j)', async (conflict, version, latestBasis, message) => {
    const { view } = await open(supported)
    const { editor, splitAmounts } = await splitExpense(view)
    respond(previewUrl, projection, 'POST')
    await preview(view)
    respond(saveUrl, conflict, 'PUT', 409)
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(editor.get('[role="alert"]').text()).toContain(message)
    expect(splitAmounts().map(item => item.element.value)).toEqual(['20.00', '10.00'])
    expect(editor.get('textarea').element.value).toBe(validCommand.reason)
    expect(button(view, 'Preview allocation').element.disabled).toBe(true)
    expect(editor.find('.allocation-preview').exists()).toBe(false)

    respond(reportUrl, { ...supported, allocation_version: version, basis_version: latestBasis })
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editor.text()).toContain('Review the recognized amount and current allocation')
    expect(splitAmounts().map(item => item.element.value)).toEqual(['20.00', '10.00'])
    expect(editor.find('.allocation-preview').exists()).toBe(false)
    const updatedCommand = { ...validCommand, expected_version: version, expected_basis: latestBasis }
    respond(previewUrl, { ...projection, allocation_version: version, basis_version: latestBasis }, 'POST')
    await preview(view)
    expect(posted(previewUrl)).toEqual([validCommand, updatedCommand])
    respondSavedAllocation({ ...projection, allocation_version: version + 1, basis_version: latestBasis })
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([validCommand, updatedCommand])
  })

  it('retains stale draft text for review when the filing edition changes', async () => {
    const { view } = await open(supported)
    const { editor, splitAmounts } = await splitExpense(view)
    respond(previewUrl, basisConflict, 'POST', 409)
    await preview(view)
    respond(reportUrl, secondEdition)
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editor.text()).toContain('This source or filing edition changed.')
    expect(splitAmounts().map(item => item.element.value)).toEqual(['20.00', '10.00'])
    expect(editor.get('textarea').element.value).toBe(validCommand.reason)
    expect(button(view, 'Preview allocation').element.disabled).toBe(true)
  })

  it('sends null to restore an automatic allocation after review', async () => {
    const { view } = await open({ ...projection, allocation_version: 1 })
    await view.get('button[aria-label="View sources for Inkopen (1)"]').trigger('click')
    const editor = await edit(view)
    await editor.get('[role="checkbox"]').trigger('click')
    await editor.get('textarea').setValue('Use the recognized source mapping.')
    const restoreCommand = {
      expected_version: 1, expected_basis: basis, reason: 'Use the recognized source mapping.',
      edits: [{ source_id: expense.id, splits: null }],
    } satisfies components['schemas']['IncomeTaxAllocationCommand']
    respond(previewUrl, { ...supported, allocation_version: 1 }, 'POST')
    await preview(view)
    expect(posted(previewUrl)).toEqual([restoreCommand])
    expect(editor.get('.allocation-preview').text()).toContain('Unmapped')
    respondSavedAllocation({ ...supported, allocation_version: 2 })
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([restoreCommand])
    expect(view.get('[aria-labelledby="unmapped-title"]').text()).toContain('Synthetic unpaid supplier')
  })

  it('can restore an inactive saved allocation from the unmapped queue', async () => {
    const changedExpense = { ...expense, amount: '40.00', can_restore_automatic: true }
    const changed = {
      ...supported, allocation_version: 1, basis_version: newBasis,
      sources: supported.sources.map(source => source.id === expense.id ? changedExpense : source),
      profit_loss: { ...supported.profit_loss, expenses: '162.00', profit: '78.00', period_result: '78.00', unassigned_expenses: '42.00' },
    } satisfies W
    const { view } = await open(changed)
    const editor = await edit(view, changedExpense)
    expect(editor.text()).toContain('Unmapped')
    expect(editor.text()).toContain('40.00')
    expect(editor.text()).toContain('The saved manual allocation no longer matches this source.')
    await editor.get('[role="checkbox"]').trigger('click')
    await editor.get('textarea').setValue('Restore the current automatic mapping.')
    const command = {
      expected_version: 1, expected_basis: newBasis, reason: 'Restore the current automatic mapping.',
      edits: [{ source_id: changedExpense.id, splits: null }],
    } satisfies components['schemas']['IncomeTaxAllocationCommand']
    const restored = {
      ...changed,
      sources: changed.sources.map(source => source.id === expense.id ? { ...source, can_restore_automatic: false } : source),
    }
    respond(previewUrl, restored, 'POST')
    await preview(view)
    expect(posted(previewUrl)).toEqual([command])
    respondSavedAllocation({ ...restored, allocation_version: 2 })
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([command])
    expect((await edit(view, changedExpense)).find('[role="checkbox"]').exists()).toBe(false)
  })

  it('previews and saves a signed supplemental movement with evidence on its original basis', async () => {
    const { view, i18n } = await open(withBook(supported, commonBook))
    expect(view.get('[data-field-id="financial_income"] button').text()).toBe('Edit supplement')
    const editor = await editSupplement(view, 'Voorraadmutatie')
    expect(editor.get('details code').text()).toBe(basis)
    expect(editor.text()).toContain('Use a negative amount for a decrease.')
    const amount = editor.get<HTMLInputElement>('input[inputmode="decimal"]')
    await amount.setValue('-7,00')
    const [reference, reason] = editor.findAll<HTMLTextAreaElement>('textarea')
    await reference!.setValue('  2026 count reconciliation, line 7  ')
    await reason!.setValue('  Year-end stock count  ')
    expect(button(view, 'Preview supplement').element.disabled).toBe(true)
    await amount.setValue('-7.00')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(editor.get('strong').text()).toBe('Voorraadmutatie')
    expect(amount.element.value).toBe('-7.00')
    expect(reference!.element.value).toBe('  2026 count reconciliation, line 7  ')
    i18n.global.locale.value = 'en'
    await nextTick()

    const decision = { kind: 'amount', amount: '-7.00', source_reference: '2026 count reconciliation, line 7' } satisfies Supplement
    const result = projectedIncomeSupplement('stock_change', decision, 'calculated', '81.00')
    const submitted = {
      expected_version: 0, expected_basis: basis, reason: 'Year-end stock count',
      supplement_edits: [{ row_id: 'stock_change', decision }],
    } satisfies components['schemas']['IncomeTaxAllocationCommand']
    respond(previewUrl, result, 'POST')
    await previewSupplement(view)
    expect(posted(previewUrl)).toEqual([submitted])
    expect(document.activeElement?.id).toBe('supplement-preview-heading')
    expect(editor.get('.supplement-preview').text()).toContain('88.00')
    expect(editor.get('.supplement-preview').text()).toContain('81.00')
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).not.toContain('81.00')

    respondSavedAllocation({ ...result, allocation_version: 1 }, {
      ...commonBook, basis_version: laterBookBasis,
      equity_check: { ...commonBook.equity_check, book_profit: '81.00', supplemental_profit_delta: '-7.00', difference: '7.00' },
    })
    await button(view, 'Save supplement').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([submitted])
    expect(view.find('.supplement-editor').exists()).toBe(false)
    expect(document.activeElement?.textContent).toBe('Supplement saved.')
    expect(view.get('[data-field-id="stock_change"]').text()).toContain('2026 count reconciliation, line 7')
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).toContain('81.00')
    expect(view.get('[data-equity-check="book_profit"] code').text()).toBe('81.00')
    expect(view.findAll('.book-identity code').at(-1)?.text()).toBe(laterBookBasis)
  })

  it('keeps confirmed zero, not applicable and removal as distinct saved proposals', async () => {
    const { view } = await open(supported)
    const alwaysApplicable = await editSupplement(view, 'Omzet')
    expect(editorOption(alwaysApplicable, 'not_applicable')).toBeUndefined()
    await button(view, 'Cancel edit').trigger('click')
    const row = () => view.get('[data-field-id="financial_income"]')
    expect(row().text()).toContain('Unknown')
    const zero = { kind: 'amount', amount: '0.00', source_reference: 'FY review found zero interest' } satisfies Supplement
    const notApplicable = { kind: 'not_applicable', source_reference: 'Treasury review found no relevant accounts' } satisfies Supplement
    const cases = [
      [zero, 'amount', 'confirmed_zero', 'Confirmed zero'],
      [notApplicable, 'not_applicable', 'not_applicable', 'Not applicable'],
      [null, 'remove', 'needs_input', 'Unknown'],
    ] as const
    for (const [index, [decision, kind, status, label]] of cases.entries()) {
      const editor = await editSupplement(view, 'Financiële opbrengsten')
      await chooseEditorOption(editor, kind)
      if (decision?.kind === 'amount') await editor.get('input[inputmode="decimal"]').setValue(decision.amount)
      const fields = editor.findAll('textarea')
      if (decision) await fields[0]!.setValue(decision.source_reference)
      await fields.at(-1)!.setValue('Reviewed the filing row.')
      const result = {
        ...projectedIncomeSupplement('financial_income', decision, status, '88.00'), allocation_version: index,
      }
      respond(previewUrl, result, 'POST')
      await previewSupplement(view)
      expect(editor.get('.supplement-preview').text()).toContain(label)
      respondSavedAllocation({ ...result, allocation_version: index + 1 })
      await button(view, 'Save supplement').trigger('click')
      await flushPromises()
      const expected = {
        expected_version: index, expected_basis: basis, reason: 'Reviewed the filing row.',
        supplement_edits: [{ row_id: 'financial_income', decision }],
      }
      expect(posted(previewUrl).at(-1)).toEqual(expected)
      expect(posted(saveUrl).at(-1)).toEqual(expected)
      expect(row().text()).toContain(label)
      expect(row().find('button[aria-label="Copy 0.00"]').exists()).toBe(status === 'confirmed_zero')
    }
  })

  it('keeps supplement evidence and reason through a conflict and requires re-preview on the refreshed basis', async () => {
    const { view } = await open(supported)
    const editor = await editSupplement(view, 'Financiële opbrengsten')
    const decision = { kind: 'amount', amount: '12.00', source_reference: 'December statement line 418' } satisfies Supplement
    const [reference, reason] = editor.findAll<HTMLTextAreaElement>('textarea')
    await editor.get('input').setValue(decision.amount)
    await reference!.setValue(decision.source_reference)
    await reason!.setValue('Recognized bank interest outside invoices.')
    const result = projectedIncomeSupplement('financial_income', decision, 'calculated', '100.00')
    respond(previewUrl, result, 'POST')
    await previewSupplement(view)
    respond(saveUrl, basisConflict, 'PUT', 409)
    await button(view, 'Save supplement').trigger('click')
    await flushPromises()
    expect(editor.get('[role="alert"]').text()).toContain('The accounting basis changed')
    expect(editor.find('.supplement-preview').exists()).toBe(false)
    expect(button(view, 'Preview supplement').element.disabled).toBe(true)

    respond(reportUrl, { ...supported, basis_version: newBasis })
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editor.get('details code').text()).toBe(basis)
    expect(reference!.element.value).toBe(decision.source_reference)
    expect(reason!.element.value).toBe('Recognized bank interest outside invoices.')
    expect(editor.find('.supplement-preview').exists()).toBe(false)
    respond(previewUrl, { ...result, basis_version: newBasis }, 'POST')
    await previewSupplement(view)
    expect(posted(previewUrl).map(item => item.expected_basis)).toEqual([basis, newBasis])
    expect(button(view, 'Save supplement').element.disabled).toBe(false)
  })

  it('shows an inactive supplement for review while leaving it out of the copyable row result', async () => {
    const decision = { kind: 'amount', amount: '12.00', source_reference: 'Recognized statement entry 418' } satisfies Supplement
    const { view } = await open({
      ...supported, allocation_version: 1, basis_version: newBasis,
      rows: supported.rows.map(row => row.id === 'financial_income'
        ? { ...row, supplement: decision, supplement_needs_review: true }
        : row),
    })
    const row = view.get('[data-field-id="financial_income"]')
    expect(row.text()).toContain(decision.source_reference)
    expect(row.text()).toContain('It is excluded from the result until resolved.')
    expect(row.find('button[aria-label="Copy 12.00"]').exists()).toBe(false)
    const editor = await editSupplement(view, 'Financiële opbrengsten')
    expect(editor.text()).toContain(decision.amount)
    expect(editorOption(editor, 'remove')?.label).toBe('Remove saved decision')
    expect(editor.get('input').element.value).toBe(decision.amount)
  })
})

function bookCell(view: VueWrapper, row: string, position = 'closing') {
  return view.get(`[data-book-row="${row}"] [data-position="${position}"]`)
}

async function showBookEvidence(view: VueWrapper, row: string, position?: string) {
  const cell = bookCell(view, row, position)
  const details = cell.get<HTMLDetailsElement>('details')
  details.element.open = true
  await details.trigger('toggle')
  return cell
}

async function editBook(view: VueWrapper, row: string, position?: string) {
  const button = bookCell(view, row, position).get<HTMLButtonElement>('button[aria-label^="Edit book supplement"]')
  button.element.focus()
  await button.trigger('click')
  expect(document.activeElement?.id).toBe('book-supplement-heading')
  return view.get('.book-supplement')
}

const bookCommand = {
  expected_version: 0, expected_basis: bookBasis, reason: 'Reconcile the December supplier.',
  edits: [{
    row_id: 'trade_creditors', position: 'closing',
    decision: { kind: 'amount', amount: '30.00', mode: 'documented_balance',
      source_reference: 'SYNTH-SUPPLIER-30', basis: 'Unpaid at cutoff.' },
  }],
} satisfies BookCommand

async function fillBookSupplier(view: VueWrapper, amountValue = '30.00') {
  const editor = await editBook(view, 'trade_creditors')
  const amount = editor.get<HTMLInputElement>('input[inputmode="decimal"]')
  const fields = editor.findAll<HTMLTextAreaElement>('textarea')
  const [reference, basis, reason] = fields
  await amount.setValue(amountValue)
  await reference!.setValue('  SYNTH-SUPPLIER-30  ')
  await basis!.setValue('  Unpaid at cutoff.  ')
  await reason!.setValue('  Reconcile the December supplier.  ')
  return { editor, amount, reference: reference!, basis: basis!, reason: reason! }
}

const book2027SaveUrl = '/api/v1/reports/income-tax/2027/book-supplements'
const book2027PreviewUrl = `${book2027SaveUrl}/preview`
const bankCommand = {
  expected_version: 0, expected_basis: bookBasis, reason: 'Document the December cutoff.',
  edits: [{
    row_id: 'bank', position: 'closing',
    decision: {
      kind: 'bank_amount', mode: 'additional', basis: 'Verified paper balances at cutoff.',
      source_reference: 'SYNTH-PAPER-BALANCES',
      bank_allocations: [{ source_id: bankGapOneId, amount: '-12.3' }, { source_id: bankGapTwoId, amount: '0.0' }],
    },
  }],
} satisfies BookCommand
const savedBankDecision = {
  kind: 'amount', mode: 'additional', amount: '-12.30',
  basis: bankCommand.edits[0]!.decision.basis, source_reference: bankCommand.edits[0]!.decision.source_reference,
  bank_allocations: [{ source_id: bankGapOneId, amount: '-12.30' }, { source_id: bankGapTwoId, amount: '0.00' }],
} satisfies components['schemas']['BookAmountSupplement-Output']

async function fillBankCutoff(view: VueWrapper) {
  const editor = await editBook(view, 'bank')
  const [reference, basis, reason] = editor.findAll('textarea')
  await reference!.setValue(bankCommand.edits[0]!.decision.source_reference)
  await basis!.setValue(bankCommand.edits[0]!.decision.basis)
  await reason!.setValue(bankCommand.reason)
  return editor
}

describe('annual book balance sheet', () => {
  it('renders both dated sides, the common close and equity check, with real evidence and a same-year return', async () => {
    const { view, i18n, router } = await open(withBook(supported, commonBook), '/reports/income-tax?year=2026')
    const book = view.get('[aria-labelledby="book-balance-heading"]')
    expect(book.text()).toContain('Documented first-year opening')
    expect(book.text()).not.toContain('Some balances or movements remain unknown')
    expect(book.find('th time[datetime="2026-01-01"]').exists()).toBe(true)
    expect(book.find('th time[datetime="2026-12-31"]').exists()).toBe(true)
    expect(book.get('[data-book-row="equipment"] th').text()).toContain('Materiële vaste activa')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(book.get('[data-book-row="equipment"] th').text()).toContain('Materiële vaste activa')
    expect(book.text()).toContain('有凭证支持的首年期初余额')
    i18n.global.locale.value = 'en'
    await nextTick()
    for (const [id, amount] of [
      ['assets', '1798.00'], ['liabilities_and_equity', '1798.00'],
      ['equity', '1768.00'], ['liabilities', '30.00'], ['difference', '0.00'],
    ]) {
      expect(book.get(`[data-book-total="${id}"] [data-position="closing"] code`).text()).toBe(amount)
    }
    expect(book.get('[data-book-total="difference"] [data-position="opening"] code').text()).toBe('0.00')
    expect(book.get('[data-equity-check="equity_result"] code').text()).toBe('88.00')
    expect(book.get('[data-equity-check="book_profit"] code').text()).toBe('88.00')
    expect(book.get('[data-equity-check="difference"] code').text()).toBe('0.00')

    const bank = await showBookEvidence(view, 'bank')
    expect(bank.text()).toContain('1198.00')
    expect(bank.text()).toContain('Native amount')
    expect(bank.text()).toContain('Evidenced supplement')
    expect(bank.text()).toContain('Bank statement coverage')
    expect(bank.find('.book-evidence time[datetime="2026-01-01"]').exists()).toBe(true)
    expect(bank.get(`a[href="/bank-ledger?account=${bankAccountId}"]`).text()).toBe(`Synthetic annual bank · Account ID ${bankAccountId}`)
    expect(bank.get(`a[href="/bank-ledger/imports/${bankImportId}"]`).text()).toBe('Synthetic annual statement')
    const equipment = await showBookEvidence(view, 'equipment')
    expect(equipment.get('a[href="/fixed-assets?asset=synthetic-asset-001&year=2026"]').text()).toBe('Synthetic equipment')
    const supplier = await showBookEvidence(view, 'trade_creditors')
    expect(supplier.text()).toContain('SYNTH-SUPPLIER-30')
    expect(supplier.text()).toContain('Unpaid at cutoff.')
    const contributions = await showBookEvidence(view, 'owner_contributions', 'period')
    expect(contributions.text()).toContain('100.00')
    expect(contributions.find(`a[href="/bank-ledger?movement=${ownerMovementId}"]`).exists()).toBe(true)
    const drawings = await showBookEvidence(view, 'owner_drawings', 'period')
    expect(drawings.text()).toContain('20.00')
    expect(drawings.find(`a[href="/bank-ledger?entry=${bankEntryId}"]`).exists()).toBe(true)

    const receivable = await showBookEvidence(view, 'trade_debtors')
    expect(receivable.text()).toContain('120.00')
    expect(receivable.text()).not.toContain('SYNTH-JAN-PAYMENT')
    const invoiceLinks = receivable.findAll(`a[href="/invoices/${receivableInvoiceId}/edit"]`)
    expect(invoiceLinks.map(link => link.text())).toEqual([
      'SYNTH-DEC-INVOICE', 'SYNTH-DEC-REVISION',
    ])
    expect(receivable.text()).toContain(receivableRevisionId)
    expect(receivable.find(`a[href="/invoices/${receivableRevisionId}/edit"]`).exists()).toBe(false)
    await invoiceLinks.at(-1)!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('invoice-edit')
    respond(reportUrl, withBook(supported, commonBook))
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query.year).toBe('2026')
    expect(bookCell(view, 'trade_debtors').get('code').text()).toBe('120.00')
  })

  it('explains the confirmed opening zero using dated evidence for the account that opened later', async () => {
    const proof: components['schemas']['BookEvidence'] = {
      kind: 'bank_account_not_yet_open', source_id: bankAccountId, bank_source_id: bankAccountId,
      reference: 'Synthetic account that opened later', effective_on: '2026-04-18', amount: null,
      explanation_key: 'incomeTax.balance.evidence.bank_account_not_yet_open',
    }
    const sheet: BookSheet = {
      ...empty2026Book,
      rows: empty2026Book.rows.map(row => row.id === 'bank' ? {
        ...row,
        opening: {
          ...row.opening!, amount: '0.00', native_amount: '0.00', status: 'confirmed_zero', evidence: [proof],
          bank_accounts: [], can_mark_not_applicable: false, explanation_key: 'incomeTax.balance.status.confirmed_zero',
        },
      } : row),
    }
    const { view, i18n, router } = await open(withBook(supported, sheet), '/reports/income-tax?year=2026')
    const opening = await showBookEvidence(view, 'bank', 'opening')
    const evidence = opening.get(`[data-book-evidence="${bankAccountId}"]`)
    expect(opening.get('.book-amount-summary code').text()).toBe('0.00')
    expect(opening.get('.book-amount-summary').text()).toContain('Confirmed zero')
    expect(opening.find('.book-bank-accounts').exists()).toBe(false)
    expect(evidence.text()).toContain('The account had not opened by this cutoff.')
    expect(evidence.text()).toContain('Bank account opened')
    expect(evidence.get('time[datetime="2026-04-18"]').text()).toBe('2026-04-18')
    expect(evidence.text()).not.toContain('Evidence amount')
    expect(evidence.find('.worksheet-amount').exists()).toBe(false)

    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(evidence.text()).toContain('该账户在此截止日尚未开户。')
    expect(evidence.text()).toContain('银行账户开户日期')
    expect(evidence.get('time').text()).toBe('2026-04-18')
    const link = evidence.get(`a[href="/bank-ledger?account=${bankAccountId}"]`)
    expect(link.text()).toBe(`${proof.reference} · 账户 ID ${bankAccountId}`)
    await link.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('bank-ledger')
    expect(router.currentRoute.value.query).toEqual({ account: bankAccountId })
  })

  it('localizes a generated VAT supplement and leaves the same user basis verbatim', async () => {
    const basisText = en.vatBalance.supplementBasis
    const sheet: BookSheet = {
      ...empty2026Book,
      rows: empty2026Book.rows.map(row => {
        if (row.id !== 'vat_payable' && row.id !== 'vat_receivable') return row
        const generated = row.id === 'vat_payable'
        const source = generated ? 'SYNTH-VAT' : 'SYNTH-MANUAL'
        return {
          ...row,
          closing: {
            ...row.closing!, amount: '126.00', status: 'calculated', can_edit: true,
            supplement: {
              kind: 'amount', amount: '126.00', mode: 'documented_balance',
              basis: basisText, source_reference: source,
            },
            vat_reconciliation_basis: generated ? true : undefined,
            evidence: [{
              kind: 'book_supplement', source_id: source, reference: basisText,
              effective_on: '2026-12-31', amount: '126.00',
              explanation_key: 'incomeTax.balance.evidence.book_supplement',
              vat_reconciliation_reference: generated ? true : undefined,
            }],
          },
        }
      }),
    }
    const { view, i18n } = await open(withBook(supported, sheet), '/reports/income-tax?year=2026')
    const generated = await showBookEvidence(view, 'vat_payable')
    const manual = await showBookEvidence(view, 'vat_receivable')
    expect(generated.text()).toContain(basisText)
    expect(manual.text()).toContain(basisText)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(generated.text()).toContain(zh.vatBalance.supplementBasis)
    expect(generated.text()).not.toContain(basisText)
    expect(generated.get('[data-book-evidence="SYNTH-VAT"]').text()).toContain(zh.vatBalance.supplementBasis)
    expect(manual.text()).toContain(basisText)
    expect(manual.text()).not.toContain(zh.vatBalance.supplementBasis)
    i18n.global.locale.value = 'en'
    await nextTick()
    const editor = await editBook(view, 'vat_payable')
    const basisInput = editor.get<HTMLTextAreaElement>('#book-supplement-basis')
    expect(basisInput.element.value).toBe(basisText)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(basisInput.element.value).toBe(basisText)
  })

  it('identifies the last active day and exact bank certificate behind a closed account’s closing zero', async () => {
    const proof: components['schemas']['BookEvidence'] = {
      kind: 'bank_account_closed', source_id: bankAccountId, bank_source_id: bankAccountId,
      reference: 'BANK-CERTIFICATE-MARCH', effective_on: '2026-03-31', amount: '0.00',
      explanation_key: 'incomeTax.balance.evidence.bank_account_closed',
    }
    const sheet: BookSheet = {
      ...empty2026Book,
      rows: empty2026Book.rows.map(row => row.id === 'bank' ? {
        ...row,
        closing: {
          ...row.closing!, amount: '0.00', native_amount: '0.00', status: 'confirmed_zero', evidence: [proof],
          can_mark_not_applicable: false, explanation_key: 'incomeTax.balance.status.confirmed_zero',
        },
      } : row),
    }
    const { view, i18n } = await open(withBook(supported, sheet), '/reports/income-tax?year=2026')
    const closing = await showBookEvidence(view, 'bank')
    const evidence = closing.get(`[data-book-evidence="${bankAccountId}"]`)
    expect(closing.get('.book-amount-summary code').text()).toBe('0.00')
    expect(evidence.text()).toContain('The account had closed by this cutoff.')
    expect(evidence.text()).toContain('Last active day (inclusive)')
    expect(evidence.get('time').attributes('datetime')).toBe('2026-03-31')
    expect(evidence.get(`a[href="/bank-ledger?account=${bankAccountId}"]`).text()).toBe(proof.reference)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(evidence.text()).toContain('该账户在此截止日已注销。')
    expect(evidence.text()).toContain('银行注销凭证引用')
  })

  it('links an unconverted deposit to its quote, prefers a real invoice after conversion and keeps the selected year on back', async () => {
    vi.setSystemTime(new Date('2027-01-01T00:00:00Z'))
    const quoteId = '00000000-0000-4000-8000-000000000040'
    const receiptId = '00000000-0000-4000-8000-000000000041'
    const convertedReceiptId = '00000000-0000-4000-8000-000000000042'
    const deposit = {
      kind: 'payment', source_id: receiptId, reference: 'SYNTH-QUOTE-DEPOSIT', effective_on: '2026-12-20',
      amount: '50.00', explanation_key: 'incomeTax.balance.evidence.payment',
      related_invoice_id: null, related_quote_id: quoteId,
    } satisfies components['schemas']['BookEvidence']
    const book = {
      ...empty2026Book,
      rows: empty2026Book.rows.map(row => {
        if (row.id !== 'other_current_debt' || !row.closing) return row
        return {
          ...row,
          closing: {
            ...row.closing, amount: '75.00', native_amount: '75.00', status: 'calculated',
            explanation_key: 'incomeTax.balance.status.calculated',
            evidence: [deposit, {
              ...deposit, source_id: convertedReceiptId, reference: 'SYNTH-CONVERTED-DEPOSIT', effective_on: '2026-12-21',
              amount: '25.00', related_invoice_id: receivableInvoiceId,
            }],
          },
        }
      }),
    } satisfies BookSheet
    const { view, i18n, router } = await open(withBook(supported, book), '/reports/income-tax?year=2026')
    const liabilities = await showBookEvidence(view, 'other_current_debt')
    const receipt = liabilities.get(`[data-book-evidence="${receiptId}"]`)
    const quoteLink = receipt.get(`a[href="/quotes/${quoteId}/edit"]`)
    expect(quoteLink.text()).toBe('SYNTH-QUOTE-DEPOSIT')
    expect(receipt.get('time[datetime="2026-12-20"]').text()).toBe('2026-12-20')
    expect(receipt.get('dl').text()).toContain('Evidence record ID')
    expect(receipt.findAll('code').map(code => code.text())).toEqual(['50.00', receiptId])
    const converted = liabilities.get(`[data-book-evidence="${convertedReceiptId}"]`)
    expect(converted.get('a').attributes('href')).toBe(`/invoices/${receivableInvoiceId}/edit`)
    expect(converted.get('time').attributes('datetime')).toBe('2026-12-21')
    expect(converted.findAll('code').map(code => code.text())).toEqual(['25.00', convertedReceiptId])
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(receipt.text()).toContain('凭证记录 ID')
    expect(receipt.text()).toContain('生效日期')

    await quoteLink.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('quote-edit')
    expect(router.currentRoute.value.params.id).toBe(quoteId)
    respond(reportUrl, withBook(supported, book))
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query.year).toBe('2026')
    expect(bookCell(view, 'other_current_debt').get('code').text()).toBe('75.00')
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([reportUrl, reportUrl])
  })

  it('explains missing input and history and shows PSP and VAT evidence without claiming a filing edition', async () => {
    const { view, i18n } = await open(withBook(unsupportedCountry, unsettledBook))
    expect(view.find('[aria-labelledby="filing-rows-title"]').exists()).toBe(false)
    const book = view.get('[aria-labelledby="book-balance-heading"]')
    expect(book.text()).toContain('Some balances or movements remain unknown')
    expect(book.text()).toContain('First-year opening still needs documentation')
    expect(book.get('[data-book-total="difference"] [data-position="closing"]').find('code').exists()).toBe(false)
    const historical = await showBookEvidence(view, 'trade_debtors')
    expect(historical.text()).toContain('Historical evidence unavailable')
    expect(historical.text()).toContain('SYNTH-HISTORIC-PAYMENT')
    expect(historical.get('.book-amount-summary').text()).toContain('Unknown')
    expect(historical.get('.book-amount-summary').find('code').exists()).toBe(false)
    expect(historical.text()).toContain('Native amount before review')
    expect(historical.text()).toContain('120.00')
    expect(historical.findAll('a').map(link => link.text())).toEqual(['SYNTH-DEC-INVOICE'])
    const bank = await showBookEvidence(view, 'bank')
    expect(bank.text()).toContain('Missing bank statement coverage')
    expect(bank.find('time[datetime="2026-11-01"]').exists()).toBe(true)
    const psp = await showBookEvidence(view, 'psp_in_transit')
    expect(psp.text()).toContain('118.00')
    expect(psp.text()).toContain('SYNTH-PSP-CUTOFF-118')
    expect(psp.text()).toContain('Payout after cutoff.')
    expect(book.get('[data-book-row="psp_in_transit"] th').text()).toBe('Funds held by payment processors')
    expect((await showBookEvidence(view, 'vat_payable')).text()).toContain('SYNTH-VAT-PAYABLE-42')
    const receivable = await showBookEvidence(view, 'vat_receivable')
    expect(receivable.text()).toContain('Confirmed zero')
    expect(receivable.text()).toContain('SYNTH-VAT-PAID-0')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(book.get('[data-book-row="psp_in_transit"] th').text()).toBe('支付服务商留存资金')
    expect(psp.text()).toContain('118.00')
  })

  it.each([false, true])('uses verifiable or visibly provisional opening provenance (provisional %s)', async provisional => {
    const { view } = await open(withBook(unavailableYear, carriedBook(provisional)), '/reports/income-tax?year=2027')
    const book = view.get('[aria-labelledby="book-balance-heading"]')
    expect(book.text()).toContain(provisional
      ? 'Provisional amounts from the preceding open year'
      : 'Carried forward from a verified prior close')
    expect(book.get('a[href="/reports/income-tax?year=2026"]').text()).toBe('2026')
    expect(book.text().includes(priorCloseId)).toBe(!provisional)
    const opening = bookCell(view, 'trade_debtors', 'opening')
    expect(opening.get('code').text()).toBe('120.00')
    expect(opening.find('button[aria-label^="Edit book supplement"]').exists()).toBe(provisional)
    const closing = await showBookEvidence(view, 'trade_debtors')
    expect(closing.get('.book-amount-summary code').text()).toBe('0.00')
    expect(closing.get(`a[href="/invoices/${receivableInvoiceId}/edit"]`).text()).toBe('SYNTH-JAN-PAYMENT')
    expect(closing.get('time').attributes('datetime')).toBe('2027-01-10')
  })

  it('previews and saves the exact reviewed book command while the amount is still independent of the filing edition', async () => {
    const { view } = await open(withBook(unsupportedCountry, empty2026Book))
    const { amount, editor } = await fillBookSupplier(view, '30,00')
    expect(editorOption(editor, 'not_applicable')).toBeDefined()
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
    expect(editor.text()).toContain('Enter a decimal with up to 15 whole digits')
    await amount.setValue('30.00')
    const projected = supportingSupplier(empty2026Book, '30.00', 'SYNTH-SUPPLIER-30')
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    expect(posted(bookPreviewUrl)).toEqual([bookCommand])
    expect(document.activeElement?.id).toBe('book-supplement-preview-heading')
    expect(editor.get('.book-supplement-preview').text()).toContain('30.00')
    expect(editor.get('.book-supplement-preview').text()).toContain('Closing balance difference')
    expect(bookCell(view, 'trade_creditors').text()).toContain('Unknown')

    const saved = { ...projected, supplement_version: 1, basis_version: laterBookBasis }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(unsupportedCountry, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([bookCommand])
    expect(view.find('.book-supplement').exists()).toBe(false)
    expect(document.activeElement?.textContent).toContain('Book supplement saved.')
    expect(bookCell(view, 'trade_creditors').get('code').text()).toBe('30.00')
    expect((await showBookEvidence(view, 'trade_creditors')).text()).toContain('SYNTH-SUPPLIER-30')
  })

  it('retains book supplement evidence, amount and reason when a previously previewed save affects closed books', async () => {
    const { view } = await open(withBook(supported, empty2026Book))
    const { editor, amount, reference, basis, reason } = await fillBookSupplier(view)
    respond(bookPreviewUrl, supportingSupplier(empty2026Book, '30.00', 'SYNTH-SUPPLIER-30'), 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    respond(bookSaveUrl, closedBookConflict, 'PUT', 409)
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()

    expect(editor.get('[data-book-year-conflict] a').attributes('href')).toBe('/reports/income-tax/2027/pre-close')
    expect(editor.find('.book-supplement-preview').exists()).toBe(false)
    expect([amount.element.value, reference.element.value, basis.element.value, reason.element.value]).toEqual([
      '30.00', '  SYNTH-SUPPLIER-30  ', '  Unpaid at cutoff.  ', '  Reconcile the December supplier.  ',
    ])
    expect(posted(bookSaveUrl)).toEqual([bookCommand])
  })

  it('keeps editable text and the previous evidence after a conflict and requires a new preview before retrying', async () => {
    const original = supportingSupplier(empty2026Book, '20.00', 'SYNTH-PREVIOUS-20')
    const { view } = await open(withBook(supported, original))
    const { editor, amount, reference, basis, reason } = await fillBookSupplier(view)
    const projected = supportingSupplier(empty2026Book, '30.00', 'SYNTH-SUPPLIER-30')
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const conflict: BookFailure = {
      detail: { code: 'basis_conflict', current_version: 1, current_basis: laterBookBasis, issues: [] },
    }
    respond(bookSaveUrl, conflict, 'PUT', 409)
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(editor.get('[role="alert"]').text()).toContain('The book basis changed')
    expect(editor.get('[role="alert"]').text()).toContain('Current book supplement version is 1')
    expect(editor.find('.book-supplement-preview').exists()).toBe(false)
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)

    const latest = supportingSupplier({ ...empty2026Book, supplement_version: 1, basis_version: laterBookBasis }, '25.00', 'SYNTH-NEWER-25')
    respond(reportUrl, withBook(supported, latest))
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editor.text()).toContain('SYNTH-PREVIOUS-20')
    expect(editor.text()).toContain('SYNTH-NEWER-25')
    expect(editor.text()).toContain('Review the current amounts and evidence')
    expect([amount.element.value, reference.element.value, basis.element.value, reason.element.value]).toEqual([
      '30.00', '  SYNTH-SUPPLIER-30  ', '  Unpaid at cutoff.  ', '  Reconcile the December supplier.  ',
    ])
    expect(editor.find('.book-supplement-preview').exists()).toBe(false)

    const newProjected = supportingSupplier(latest, '30.00', 'SYNTH-SUPPLIER-30')
    respond(bookPreviewUrl, newProjected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const retry = { ...bookCommand, expected_version: 1, expected_basis: laterBookBasis }
    expect(posted(bookPreviewUrl)).toEqual([bookCommand, retry])
    const saved = { ...newProjected, supplement_version: 2 }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([bookCommand, retry])
  })

  it('uses raw per-account decimals and shows verified zero separately from missing coverage', async () => {
    const base = bankCutoffBook()
    const { view, i18n } = await open(withBook(supported, base))
    const bank = await showBookEvidence(view, 'bank')
    const verified = bank.get(`[data-bank-account="${bankAccountId}"]`)
    const missing = bank.get(`[data-bank-account="${bankGapOneId}"]`)
    expect(verified.text()).toContain('Verified balance')
    expect(verified.get('code').text()).toBe('0.00')
    expect(missing.text()).toContain('Native balance missing')
    expect(missing.find('code').exists()).toBe(false)
    expect(bank.get('.book-evidence').get(`a[href="/bank-ledger?account=${bankGapOneId}"]`).text())
      .toBe(`Paper account one · Account ID ${bankGapOneId}`)
    expect(bank.get('.book-amount-summary').find('code').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(verified.text()).toContain('已核实余额')
    expect(missing.text()).toContain('缺少原生余额')
    i18n.global.locale.value = 'en'
    await nextTick()

    const editor = await fillBankCutoff(view)
    const first = editor.get(`[data-bank-allocation="${bankGapOneId}"] input`)
    const second = editor.get(`[data-bank-allocation="${bankGapTwoId}"] input`)
    expect(editor.find(`[data-bank-allocation="${bankAccountId}"] input`).exists()).toBe(false)
    expect(editor.get<HTMLInputElement>(`[data-bank-allocation="${bankGapThreeId}"] input`).element.value).toBe('')
    expect(editorOption(editor, 'not_applicable')).toBeUndefined()
    expect(editor.findAllComponents(NSelect)).toHaveLength(1)
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
    await first.setValue('-12.3')
    await second.setValue('0,0')
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
    await second.setValue('0.0')

    const projected = otherCurrentDebtAtClose(bankCutoffBook({
      supplement: savedBankDecision, supplement_origin: 'local', supplement_status: 'applied', supplemental_amount: '0.00',
    }), { supplemental_amount: '12.30' })
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    expect(posted(bookPreviewUrl)).toEqual([bankCommand])
    expect(editor.get('.book-supplement-preview').text()).toContain('SYNTH-PAPER-BALANCES')
    expect(editor.get('.book-supplement-preview .book-amount-summary').text()).toContain('Unknown')
    const debt = editor.get('.book-supplement-preview .book-related-preview')
    expect(debt.get('caption').text()).toBe('Other current liabilities')
    expect(debt.findAll('tbody tr:first-child small').map(status => status.text())).toEqual(['Unknown', 'Unknown'])
    expect(debt.get('tbody tr:nth-child(2) th').text()).toBe('Evidenced supplement')
    expect(debt.findAll('tbody tr:nth-child(2) td').map(amount => amount.text())).toEqual(['—', '12.30'])
    await first.setValue('-13.30')
    expect(editor.find('.book-supplement-preview').exists()).toBe(false)
    await first.setValue('-12.3')
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const saved = { ...projected, supplement_version: 1, basis_version: laterBookBasis }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([bankCommand])
  })

  it('previews both deposits and the confirmed overdraft before saving a signed bank balance', async () => {
    const accounts = [
      { ...cutoffAccounts[0]!, label: 'Business savings', native_amount: '1000.00' },
      cutoffAccounts[1]!,
    ] satisfies components['schemas']['BookBankAccountCoverage'][]
    const base = otherCurrentDebtAtClose(bankCutoffBook({
      bank_accounts: accounts, native_amount: '1000.00',
    }), {
      amount: '0.00', native_amount: '0.00', status: 'confirmed_zero',
      explanation_key: 'incomeTax.balance.status.confirmed_zero',
    })
    const { view, i18n } = await open(withBook(supported, base))
    const editor = await fillBankCutoff(view)
    await editor.get(`[data-bank-allocation="${bankGapOneId}"] input`).setValue('-200.00')
    const allocations = [{ source_id: bankGapOneId, amount: '-200.00' }]
    const projected = otherCurrentDebtAtClose(bankCutoffBook({
      bank_accounts: accounts, amount: '1000.00', native_amount: '1000.00', supplemental_amount: '0.00',
      status: 'calculated', explanation_key: 'incomeTax.balance.status.calculated',
      supplement: { ...savedBankDecision, amount: '-200.00', bank_allocations: allocations },
      supplement_origin: 'local', supplement_status: 'applied',
    }, base), {
      amount: '200.00', native_amount: '0.00', supplemental_amount: '200.00', status: 'calculated',
      explanation_key: 'incomeTax.balance.status.calculated',
    })
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()

    const command = {
      ...bankCommand,
      edits: [{ ...bankCommand.edits[0]!, decision: { ...bankCommand.edits[0]!.decision, bank_allocations: allocations } }],
    } satisfies BookCommand
    expect(posted(bookPreviewUrl)).toEqual([command])
    const preview = editor.get('.book-supplement-preview')
    expect(preview.get('.book-amount-summary code').text()).toBe('1000.00')
    const signedAllocation = preview.get('.book-bank-amounts li')
    expect(signedAllocation.get('code').text()).toBe('-200.00')
    expect(signedAllocation.get('a').attributes('href')).toBe(`/bank-ledger?account=${bankGapOneId}`)
    const debt = preview.get('.book-related-preview')
    expect(debt.get('caption').text()).toBe('Other current liabilities')
    expect(debt.findAll('thead th').map(label => label.text())).toEqual(['Before', 'After'])
    expect(debt.findAll('tbody td code').map(amount => amount.text())).toEqual(['0.00', '200.00'])
    expect(debt.get('tbody small').text()).toBe('Confirmed zero')
    expect(bookCell(view, 'other_current_debt').get('code').text()).toBe('0.00')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(debt.get('caption').text()).toBe('其他流动负债')
    expect(debt.findAll('thead th').map(label => label.text())).toEqual(['补录前', '补录后'])
    i18n.global.locale.value = 'en'
    await nextTick()

    const saved = { ...projected, supplement_version: 1, basis_version: laterBookBasis }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([command])
    expect(bookCell(view, 'bank').get('.book-amount-summary code').text()).toBe('1000.00')
    expect(bookCell(view, 'other_current_debt').get('code').text()).toBe('200.00')
  })

  it.each(['registered', 'archived'] as const)('distinguishes %s same-name accounts in the bank editor and preview in both languages', async coverage => {
    const label = 'Synthetic Canal Operating Accounts'
    const firstIban = 'NL69TEST0000000001'
    const secondIban = 'NL16TEST0100000001'
    const verifiedIban = 'NL42TEST0000000002'
    const hasIbans = coverage === 'registered'
    const accounts: components['schemas']['BookBankAccountCoverage'][] = [
      { ...cutoffAccounts[1]!, label, iban: hasIbans ? firstIban : null },
      { ...cutoffAccounts[2]!, label, ...(hasIbans ? { iban: secondIban } : {}) },
      { ...cutoffAccounts[0]!, label, iban: verifiedIban },
    ]
    const evidence: components['schemas']['BookEvidence'][] = [
      {
        kind: 'bank_coverage', source_id: 'synthetic-group', bank_source_id: bankGapOneId, bank_import_id: bankImportId,
        reference: label, explanation_key: 'incomeTax.balance.evidence.bank_coverage', effective_on: '2026-12-31', amount: null,
      },
      {
        kind: 'bank_coverage', source_id: bankGapTwoId, bank_source_id: bankGapTwoId,
        reference: label, explanation_key: 'incomeTax.balance.evidence.bank_coverage', effective_on: '2026-12-31', amount: null,
      },
      {
        kind: 'bank_account', source_id: bankAccountId, bank_source_id: bankAccountId,
        reference: label, explanation_key: 'incomeTax.balance.evidence.bank_account', effective_on: '2026-12-31', amount: '0.00',
      },
    ]
    const base = bankCutoffBook({ bank_accounts: accounts, evidence })
    const { view, i18n } = await open(withBook(supported, base))
    const editor = await fillBankCutoff(view)
    const inputs = [bankGapOneId, bankGapTwoId].map(id => editor.get<HTMLInputElement>(`[data-bank-allocation="${id}"] input`))
    await inputs[0]!.setValue('54.37')
    await inputs[1]!.setValue('23.41')
    const allocations = [{ source_id: bankGapOneId, amount: '54.37' }, { source_id: bankGapTwoId, amount: '23.41' }]
    const projected = bankCutoffBook({
      bank_accounts: accounts, evidence, supplement_origin: 'local', supplement_status: 'applied',
      supplement: { ...savedBankDecision, amount: '77.78', bank_allocations: allocations },
      status: 'calculated', amount: '77.78', supplemental_amount: '77.78', explanation_key: 'incomeTax.balance.status.calculated',
    })
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const preview = editor.get('.book-supplement-preview')
    expect(document.activeElement?.id).toBe('book-supplement-preview-heading')
    expect(preview.find('.book-related-preview').exists()).toBe(false)

    for (const locale of ['en', 'zh'] as const) {
      i18n.global.locale.value = locale
      await nextTick()
      for (const [index, allocation] of allocations.entries()) {
        const id = allocation.source_id
        const input = inputs[index]!.element
        const accountIdLabel = locale === 'en' ? 'Account ID' : '账户 ID'
        const identifier = hasIbans ? `IBAN ${[firstIban, secondIban][index]}` : `${accountIdLabel} ${id}`
        const accountName = `${label} · ${identifier}`
        const inputName = locale === 'en' ? `${accountName} balance (EUR)` : `${accountName}的余额（EUR）`
        expect(input.labels).toHaveLength(1)
        expect(input.labels?.item(0)?.textContent?.trim()).toBe(inputName)
        expect(input.getAttribute('aria-describedby')).toBe('book-bank-allocation-hint')

        const path = `/bank-ledger?account=${id}`
        const fieldLink = editor.get(`.book-bank-allocation a[href="${path}"]`)
        expect(fieldLink.attributes('aria-label')).toBe(locale === 'en'
          ? `Open bank ledger for ${accountName}` : `打开银行台账（${accountName}）`)
        const amountLink = preview.get(`.book-bank-amounts a[href="${path}"]`)
        expect(amountLink.text()).toBe(accountName)
        expect(amountLink.element.closest('li')?.querySelector('code')?.textContent).toBe(allocation.amount)
        expect(preview.get(`.book-bank-accounts a[href="${path}"]`).text()).toBe(accountName)

        const evidencePath = index === 0 ? `/bank-ledger/imports/${bankImportId}` : path
        expect(preview.get(`.book-evidence a[href="${evidencePath}"]`).text()).toBe(accountName)
      }
      const verified = preview.get(`[data-bank-account="${bankAccountId}"]`)
      expect(verified.get('a').text()).toBe(`${label} · IBAN ${verifiedIban}`)
      expect(verified.get('code').text()).toBe('0.00')
      expect(preview.get('.book-amount-summary code').text()).toBe('77.78')
    }
    const command = {
      ...bankCommand,
      edits: [{
        ...bankCommand.edits[0]!,
        decision: { ...bankCommand.edits[0]!.decision, bank_allocations: allocations },
      }],
    } satisfies BookCommand
    expect(posted(bookPreviewUrl)).toEqual([command])
    const saved = { ...projected, supplement_version: 1, basis_version: laterBookBasis }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    i18n.global.locale.value = 'en'
    await nextTick()
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([command])
  })

  it.each([
    {
      row: 'bank', fixture: bankCutoffBook, emptyNative: null,
      native: { bank_accounts: cutoffAccounts.slice(0, 1) },
    },
    { row: 'equipment', fixture: writtenDownEquipmentBook, emptyNative: '0.00', native: {} },
  ])('shows verified zero after reload and lets the user clear stale $row applicability', async ({
    row, fixture, emptyNative, native,
  }) => {
    const decision = {
      kind: 'not_applicable', basis: 'No applicable records at cutoff.', source_reference: 'SYNTH-ORIGINAL-NOTE',
    } as const
    const original = fixture({
      amount: '0.00', status: 'not_applicable', explanation_key: 'incomeTax.balance.status.not_applicable',
      bank_accounts: [], evidence: [], native_amount: emptyNative, can_mark_not_applicable: true,
      supplement: decision, supplement_origin: 'local', supplement_status: 'applied',
    }, { ...empty2026Book, supplement_version: 1 })
    const { view } = await open(withBook(supported, original))
    const editor = await editBook(view, row)
    expect(editor.getComponent(NSelect).props('value')).toBe('not_applicable')
    const [, basis, reason] = editor.findAll('textarea')
    await basis!.setValue('Rechecked the register.')
    await reason!.setValue('Review the cutoff evidence.')
    respond(bookPreviewUrl, {
      detail: { code: 'basis_conflict', current_version: 1, current_basis: laterBookBasis, issues: [] },
    }, 'POST', 409)
    await editor.get('form').trigger('submit')
    await flushPromises()

    const verifiedZero = {
      amount: '0.00', native_amount: '0.00', status: 'confirmed_zero',
      explanation_key: 'incomeTax.balance.status.confirmed_zero', can_mark_not_applicable: false,
      ...native,
    } as const
    const latest = fixture({
      ...verifiedZero, supplement: decision, supplement_origin: 'local', supplement_status: 'needs_review',
    }, { ...original, basis_version: laterBookBasis })
    respond(reportUrl, withBook(supported, latest))
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(bookCell(view, row).get('.book-amount-summary code').text()).toBe('0.00')
    expect(bookCell(view, row).get('.book-supplement-status').text()).toBe('Review the saved supplement against the current evidence.')
    expect(editor.text()).toContain('SYNTH-ORIGINAL-NOTE')
    expect(editorOption(editor, 'not_applicable')).toBeUndefined()
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)

    await chooseEditorOption(editor, 'remove')
    const cleared = fixture(verifiedZero, latest)
    respond(bookPreviewUrl, cleared, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const command = {
      expected_version: 1, expected_basis: laterBookBasis, reason: 'Review the cutoff evidence.',
      edits: [{ row_id: row, position: 'closing', decision: null }],
    }
    expect(posted(bookPreviewUrl).at(-1)).toEqual(command)
    expect(editor.get('.book-supplement-preview .book-amount-summary code').text()).toBe('0.00')
    const saved = { ...cleared, supplement_version: 2 }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([command])
    expect(bookCell(view, row).get('.book-amount-summary code').text()).toBe('0.00')
    expect(bookCell(view, row).find('.book-supplement-status').exists()).toBe(false)
  })

  it('shows the signed cutoff disagreement and preserves explicit review and removal in both languages', async () => {
    const discrepancy = {
      source_id: bankGapOneId, manual_amount: '-12.30', native_amount: '-13.55', difference: '-1.25',
    } satisfies components['schemas']['BookBankAllocationDiscrepancy']
    const current = bankCutoffBook({
      native_amount: '-13.55', supplemental_amount: '0.00',
      supplement: savedBankDecision, supplement_origin: 'local', supplement_status: 'needs_review',
      bank_discrepancies: [discrepancy],
      bank_accounts: cutoffAccounts.map(account => account.source_id === bankGapOneId
        ? { ...account, status: 'verified', native_amount: discrepancy.native_amount } : account),
    }, { ...empty2026Book, supplement_version: 1, basis_version: laterBookBasis })
    const { view, i18n } = await open(withBook(supported, current))
    const bank = bookCell(view, 'bank')
    const selector = `[data-bank-discrepancy="${bankGapOneId}"]`
    const flagged = bank.get(selector)
    expect(bank.get('.book-amount-summary').text()).toContain('Unknown')
    expect(bank.get('.book-supplement-status').text()).toBe('Review the saved supplement against the current evidence.')
    expect(flagged.get(`a[href="/bank-ledger?account=${bankGapOneId}"]`).text())
      .toBe(`Paper account one · Account ID ${bankGapOneId}`)
    expect(flagged.findAll('dt').map(label => label.text())).toEqual([
      'Saved manual balance', 'Verified balance', 'Difference (verified less manual)',
    ])
    expect(flagged.findAll('code').map(amount => amount.text())).toEqual(['-12.30', '-13.55', '-1.25'])
    expect(bank.find(`[data-bank-discrepancy="${bankAccountId}"]`).exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(flagged.text()).toContain('银行余额不一致')
    expect(flagged.findAll('dt').map(label => label.text())).toEqual([
      '已保存的手工余额', '已核实余额', '差额（核实余额减手工余额）',
    ])
    expect(bank.get('.book-supplement-status').text()).toBe('请根据现有凭证复核已保存的补录。')
    expect(flagged.findAll('code').map(amount => amount.text())).toEqual(['-12.30', '-13.55', '-1.25'])
    i18n.global.locale.value = 'en'
    await nextTick()

    const editor = await editBook(view, 'bank')
    expect(editor.get(selector).text()).toContain('-1.25')
    expect(editor.get('.book-bank-amounts').findAll('code').map(amount => amount.text())).toEqual(['-12.30', '0.00'])
    expect(editor.find(`[data-bank-allocation="${bankGapOneId}"] input`).exists()).toBe(false)
    expect(editor.get<HTMLInputElement>(`[data-bank-allocation="${bankGapTwoId}"] input`).element.value).toBe('0.00')
    await chooseEditorOption(editor, 'remove')
    await editor.get('textarea').setValue('Use the verified statement balance.')
    const currentAccounts = current.rows.find(row => row.id === 'bank')?.closing?.bank_accounts
    const projected = bankCutoffBook({
      native_amount: '-13.55', bank_accounts: currentAccounts, bank_discrepancies: [],
    }, current)
    respond(bookPreviewUrl, projected, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    const removal = {
      expected_version: 1, expected_basis: laterBookBasis, reason: 'Use the verified statement balance.',
      edits: [{ row_id: 'bank', position: 'closing', decision: null }],
    } satisfies BookCommand
    expect(posted(bookPreviewUrl)).toEqual([removal])
    expect(editor.get('.book-supplement-preview').find(selector).exists()).toBe(false)
    const saved = { ...projected, supplement_version: 2 }
    respond(bookSaveUrl, saved, 'PUT')
    respond(reportUrl, withBook(supported, saved))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(bookSaveUrl)).toEqual([removal])
    expect(bookCell(view, 'bank').find(selector).exists()).toBe(false)
  })

  it('preserves a stale account amount after coverage changes and submits the remaining choice only after review', async () => {
    const savedSheet = { ...empty2026Book, supplement_version: 1 }
    const original = bankCutoffBook({
      supplement: savedBankDecision, supplement_origin: 'local', supplement_status: 'applied', supplemental_amount: '-12.30',
    }, savedSheet)
    const { view } = await open(withBook(supported, original))
    const editor = await fillBankCutoff(view)
    const first = editor.get(`[data-bank-allocation="${bankGapOneId}"] input`)
    const second = editor.get<HTMLInputElement>(`[data-bank-allocation="${bankGapTwoId}"] input`)
    expect(second.element.value).toBe('0.00')
    await first.setValue('-12.3')
    await second.setValue('0.0')
    const conflict: BookFailure = {
      detail: { code: 'basis_conflict', current_version: 1, current_basis: laterBookBasis, issues: [] },
    }
    respond(bookPreviewUrl, conflict, 'POST', 409)
    await editor.get('form').trigger('submit')
    await flushPromises()
    const originalCommand = { ...bankCommand, expected_version: 1 }
    expect(posted(bookPreviewUrl)).toEqual([originalCommand])

    const latest = bankCutoffBook({
      native_amount: '-12.30', supplemental_amount: '0.00', supplement: savedBankDecision,
      supplement_origin: 'local', supplement_status: 'partially_superseded',
      bank_accounts: cutoffAccounts.map(account => account.source_id === bankGapOneId
        ? { ...account, status: 'verified', native_amount: '-12.30' } : account),
    }, { ...savedSheet, basis_version: laterBookBasis })
    respond(reportUrl, withBook(supported, latest))
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editor.get('.book-supplement-status').text()).toContain('covers part of this supplement')
    expect(editor.text()).toContain('Evidence before reloading')
    expect(editor.text()).toContain('Original amounts by bank account')
    expect(editor.get(`[data-bank-allocation-unavailable="${bankGapOneId}"]`).text()).toBe('-12.3')
    expect(second.element.value).toBe('0.0')
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
    expect(editor.get(`[data-bank-allocation-unavailable="${bankGapOneId}"]`).element.previousElementSibling?.textContent?.trim())
      .toBe(`Paper account one · Account ID ${bankGapOneId} balance (EUR)`)
    await button(view, `Clear draft amount for Paper account one · Account ID ${bankGapOneId}`).trigger('click')
    expect(button(view, 'Preview book supplement').element.disabled).toBe(false)
    const retry = {
      ...originalCommand, expected_basis: laterBookBasis,
      edits: [{
        ...bankCommand.edits[0]!, decision: {
          ...bankCommand.edits[0]!.decision, bank_allocations: [{ source_id: bankGapTwoId, amount: '0.0' }],
        },
      }],
    } satisfies BookCommand
    respond(bookPreviewUrl, latest, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    expect(posted(bookPreviewUrl)).toEqual([originalCommand, retry])
  })

  it('explains why EUR bank accounts cannot take per-account supplements in a non-EUR book', async () => {
    const nonEuroBank = bankCutoffBook({
      native_amount: null,
      bank_accounts: cutoffAccounts.map(account => ({ ...account, status: 'missing', native_amount: null })),
    }, { ...empty2026Book, currency: 'USD' })
    const { view } = await open(withBook(nonEuroBasis, nonEuroBank))
    const editor = await fillBankCutoff(view)
    expect(editor.text()).toContain('Per-account bank supplements are available for books in EUR.')
    expect(editor.find('input[inputmode="decimal"]').exists()).toBe(false)
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
  })

  it.each([
    ['superseded', 'Native evidence now covers this supplement.'],
    ['needs_review', 'Review the saved supplement against the current evidence.'],
  ] as const)('keeps the saved decision visible when the supplement is %s', async (status, text) => {
    const fullyCovered = status === 'superseded'
    const bankAccounts = fullyCovered ? cutoffAccounts.map<components['schemas']['BookBankAccountCoverage']>(account => {
      if (account.source_id === bankGapOneId) return { ...account, status: 'verified', native_amount: '-12.30' }
      if (account.source_id === bankGapTwoId) return { ...account, status: 'verified', native_amount: '0.00' }
      return account
    }) : cutoffAccounts
    const settled = bankCutoffBook({
      supplement: fullyCovered ? savedBankDecision : { ...savedBankDecision, bank_allocations: [] },
      supplement_origin: 'local', supplement_status: status,
      supplemental_amount: null, native_amount: fullyCovered ? '-12.30' : '0.00', bank_accounts: bankAccounts,
    })
    const { view } = await open(withBook(supported, settled))
    const bank = await showBookEvidence(view, 'bank')
    expect(bank.get('.book-supplement-status').text()).toBe(text)
    expect(bank.find('[data-bank-discrepancy]').exists()).toBe(false)
    expect(bank.text()).toContain('SYNTH-PAPER-BALANCES')
    expect(bank.text()).toContain('Original supplement amount')
    expect(bank.text()).toContain('-12.30')
    if (fullyCovered) {
      expect(bank.get('.book-bank-amounts').findAll('code').map(amount => amount.text())).toEqual(['-12.30', '0.00'])
    }
  })

  it('allows replacing an inherited opening and removing only the local override to restore its provenance', async () => {
    const inherited = carriedSupplierBook('inherited', 0)
    const local = carriedSupplierBook('local', 1)
    const restored = carriedSupplierBook('inherited', 2)
    const { view } = await open(withBook(unavailableYear, inherited), '/reports/income-tax?year=2027')
    let editor = await editBook(view, 'trade_creditors', 'opening')
    expect(editor.text()).toContain('Carried forward from the previous year')
    expect(editor.text()).toContain('SYNTH-INHERITED-SUPPLIER')
    expect(editorOption(editor, 'remove')).toBeUndefined()
    await editor.get('input[inputmode="decimal"]').setValue('40.00')
    const [reference, , reason] = editor.findAll('textarea')
    await reference!.setValue('SYNTH-LOCAL-SUPPLIER')
    await reason!.setValue('Replace the inherited opening.')
    const replacement = {
      expected_version: 0, expected_basis: bookBasis, reason: 'Replace the inherited opening.',
      edits: [{
        row_id: 'trade_creditors', position: 'opening',
        decision: {
          kind: 'amount', amount: '40.00', mode: 'documented_balance',
          source_reference: 'SYNTH-LOCAL-SUPPLIER', basis: 'Unpaid at December cutoff.',
        },
      }],
    } satisfies BookCommand
    respond(book2027PreviewUrl, local, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    expect(posted(book2027PreviewUrl)).toEqual([replacement])
    respond(book2027SaveUrl, local, 'PUT')
    respond('/api/v1/reports/income-tax/2027', withBook(unavailableYear, local))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()

    editor = await editBook(view, 'trade_creditors', 'opening')
    expect(editor.text()).toContain('Saved for this year')
    expect(editorOption(editor, 'remove')?.label).toBe('Remove saved decision')
    await chooseEditorOption(editor, 'remove')
    expect(editor.text()).toContain('restores any amount carried forward')
    await editor.get('textarea').setValue('Restore the prior year opening.')
    const removal = {
      expected_version: 1, expected_basis: bookBasis, reason: 'Restore the prior year opening.',
      edits: [{ row_id: 'trade_creditors', position: 'opening', decision: null }],
    } satisfies BookCommand
    respond(book2027PreviewUrl, restored, 'POST')
    await editor.get('form').trigger('submit')
    await flushPromises()
    expect(editor.get('.book-supplement-preview').text()).toContain('SYNTH-INHERITED-SUPPLIER')
    respond(book2027SaveUrl, restored, 'PUT')
    respond('/api/v1/reports/income-tax/2027', withBook(unavailableYear, restored))
    await button(view, 'Save book supplement').trigger('click')
    await flushPromises()
    expect(posted(book2027SaveUrl)).toEqual([replacement, removal])
    editor = await editBook(view, 'trade_creditors', 'opening')
    expect(editorOption(editor, 'remove')).toBeUndefined()
  })

  it('withdraws a stale remove choice after someone else restores the inherited opening', async () => {
    const { view } = await open(withBook(unavailableYear, carriedSupplierBook('local', 1)), '/reports/income-tax?year=2027')
    const editor = await editBook(view, 'trade_creditors', 'opening')
    await chooseEditorOption(editor, 'remove')
    await editor.get('textarea').setValue('Restore opening.')
    const conflict: BookFailure = {
      detail: { code: 'version_conflict', current_version: 2, current_basis: laterBookBasis, issues: [] },
    }
    respond(book2027PreviewUrl, conflict, 'POST', 409)
    await editor.get('form').trigger('submit')
    await flushPromises()
    respond('/api/v1/reports/income-tax/2027', withBook(unavailableYear, carriedSupplierBook('inherited', 2)))
    await button(view, 'Reload and review').trigger('click')
    await flushPromises()
    expect(editorOption(editor, 'remove')).toBeUndefined()
    expect(editor.text()).toContain('The local decision is no longer available to remove.')
    expect(editor.text()).toContain('SYNTH-LOCAL-SUPPLIER')
    expect(editor.text()).toContain('SYNTH-INHERITED-SUPPLIER')
    expect(editor.get<HTMLTextAreaElement>('textarea').element.value).toBe('Restore opening.')
    expect(button(view, 'Preview book supplement').element.disabled).toBe(true)
  })
})
