import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import IncomeTaxWorksheet from '../../src/views/reports/IncomeTaxWorksheet.vue'
import {
  basis, basisConflict, empty, entrepreneurDetails, expense, invalid, mileage, missingCountry, mixedBasis,
  newBasis, nonEuroBasis, projection, secondEdition, supported, unavailableYear, unknownBasis, unsupportedCountry,
  validCommand, versionConflict,
} from '../fixtures/incomeTax'

type W = components['schemas']['IncomeTaxWorksheet']
type Failure = components['schemas']['IncomeTaxAllocationError']
type Supplement = components['schemas']['IncomeTaxSupplement-Output']
const reportUrl = '/api/v1/reports/income-tax/2026'
const previewUrl = `${reportUrl}/allocations/preview`
const saveUrl = `${reportUrl}/allocations`
const fetchMock = vi.fn<typeof fetch>()
const placeholder = { render: () => null }
let wrapper: VueWrapper | undefined

function respond(url: string, body: W | Failure, method = 'GET', status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(url)
    expect(init?.method ?? 'GET').toBe(method)
    return new Response(JSON.stringify(body), { status })
  })
}

function posted(url: string) {
  return fetchMock.mock.calls.filter(([target]) => target === url)
    .map(([, options]) => JSON.parse(String(options?.body)))
}

async function open(worksheet: W, path = '/reports/income-tax') {
  respond(`/api/v1/reports/income-tax/${worksheet.year}`, worksheet)
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'report-income-tax', path: '/reports/income-tax', component: IncomeTaxWorksheet },
      { name: 'invoice-edit', path: '/invoices/:id/edit', component: placeholder },
      { name: 'external-sales-detail', path: '/external-sales/:id', component: placeholder },
      { name: 'expense-edit', path: '/expenses/:id/edit', component: placeholder },
      { name: 'mileage-expense-edit', path: '/expenses/mileage/:id/edit', component: placeholder },
      { name: 'fixed-asset-register', path: '/fixed-assets', component: placeholder },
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
  await editor.get('select').setValue('purchases')
  await splitAmounts()[0]!.setValue('20.00')
  await button(view, 'Add split').trigger('click')
  await editor.findAll('select')[1]!.setValue('other_operating_costs')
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
    await view.get('input[type="number"]').setValue(2027)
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

  it('distinguishes unknown, zero and not applicable for future-card fields without enabling edits', async () => {
    const { view } = await open(empty)
    expect(view.text()).toContain('No accounting sources were recognized in this tax year.')
    expect(view.get('[data-field-id="equipment"]').text()).toContain('Unknown')
    expect(view.get('[data-field-id="equipment"]').text()).toContain('Input unavailable')
    expect(view.get('[data-field-id="equipment"]').find('button').exists()).toBe(false)
    expect(view.get('[data-field-id="cash"]').text()).toContain('Confirmed zero')
    expect(view.get('[data-field-id="cash"]').get('code').text()).toBe('0.00')
    expect(view.get('[data-field-id="private_use"]').text()).toContain('Not applicable')
    expect(view.get('[data-field-id="private_use"]').find('code').exists()).toBe(false)
    expect(view.find('.allocation-editor').exists()).toBe(false)
  })

  it('shows fiscal deduction details with unchanged Dutch labels, localized eligibility and one parent subtotal', async () => {
    const { view, i18n } = await open(supported)
    expect(view.findAll('[data-field-id="entrepreneur_deductions"]')).toHaveLength(1)
    for (const [id, label, section] of entrepreneurDetails) {
      const row = view.get(`[data-field-id="${id}"]`)
      expect(row.get('.filing-label').text()).toBe(label)
      expect(row.text()).toContain('Included in Ondernemersaftrek')
      expect(row.text()).toContain('Applicability requires review')
      expect(row.get('a').text()).toBe(`Guidance § 8.1, ${section}`)
      expect(row.find('button').exists()).toBe(false)
      expect(row.find('code').exists()).toBe(false)
    }
    const selfEmployed = view.get('[data-field-id="self_employed_deduction"]')
    expect(selfEmployed.get('.explanation').text()).toContain('meet the hours criterion')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(selfEmployed.get('.filing-label').text()).toBe('Zelfstandigenaftrek')
    expect(selfEmployed.get('.explanation').text()).toContain('符合工时标准')
    expect(selfEmployed.text()).toContain('计入 Ondernemersaftrek')
    expect(fetchMock).toHaveBeenCalledTimes(1)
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
    respond(saveUrl, { ...projection, allocation_version: 1 }, 'PUT')
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([validCommand])
    expect(view.find('.allocation-editor').exists()).toBe(false)
    expect(document.activeElement?.textContent).toBe('Allocation saved.')
    expect(view.get('[aria-labelledby="unmapped-title"]').text()).not.toContain('Synthetic unpaid supplier')
    expect(view.get('[data-field-id="purchases"]').text()).toContain('20.00')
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
    respond(saveUrl, { ...projection, allocation_version: version + 1, basis_version: latestBasis }, 'PUT')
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
    await editor.get('input[type="checkbox"]').setValue(true)
    await editor.get('textarea').setValue('Use the recognized source mapping.')
    const restoreCommand = {
      expected_version: 1, expected_basis: basis, reason: 'Use the recognized source mapping.',
      edits: [{ source_id: expense.id, splits: null }],
    } satisfies components['schemas']['IncomeTaxAllocationCommand']
    respond(previewUrl, { ...supported, allocation_version: 1 }, 'POST')
    await preview(view)
    expect(posted(previewUrl)).toEqual([restoreCommand])
    expect(editor.get('.allocation-preview').text()).toContain('Unmapped')
    respond(saveUrl, { ...supported, allocation_version: 2 }, 'PUT')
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
    await editor.get('input[type="checkbox"]').setValue(true)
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
    respond(saveUrl, { ...restored, allocation_version: 2 }, 'PUT')
    await button(view, 'Save allocation').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([command])
    expect((await edit(view, changedExpense)).find('input[type="checkbox"]').exists()).toBe(false)
  })

  it('previews and saves a signed supplemental movement with evidence on its original basis', async () => {
    const { view, i18n } = await open(supported)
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

    respond(saveUrl, { ...result, allocation_version: 1 }, 'PUT')
    await button(view, 'Save supplement').trigger('click')
    await flushPromises()
    expect(posted(saveUrl)).toEqual([submitted])
    expect(view.find('.supplement-editor').exists()).toBe(false)
    expect(document.activeElement?.textContent).toBe('Supplement saved.')
    expect(view.get('[data-field-id="stock_change"]').text()).toContain('2026 count reconciliation, line 7')
    expect(view.get('[aria-labelledby="accrued-figures-title"]').text()).toContain('81.00')
  })

  it('keeps confirmed zero, not applicable and removal as distinct saved proposals', async () => {
    const { view } = await open(supported)
    const alwaysApplicable = await editSupplement(view, 'Omzet')
    expect(alwaysApplicable.find('option[value="not_applicable"]').exists()).toBe(false)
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
      await editor.get('select').setValue(kind)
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
      respond(saveUrl, { ...result, allocation_version: index + 1 }, 'PUT')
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
    expect(editor.text()).toContain('Remove saved decision')
    expect(editor.get('input').element.value).toBe(decision.amount)
  })
})
