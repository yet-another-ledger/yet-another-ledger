import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type DOMWrapper, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import type { components } from '../../src/api/schema'
import { useSettingsPanel } from '../../src/composables/useSettingsPanel'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BankImportInbox from '../../src/views/bank/BankImportInbox.vue'
import BankImportPreview from '../../src/views/bank/BankImportPreview.vue'
import { emptyInbox, importId, rowId, sourceId } from '../fixtures/bankImport'
import { annualPage, annualPdfFilename, pdfPage, pdfPreview, printedDateRow, scannedSuggestion } from '../fixtures/bankPdf'

type Bank = components['schemas']

const imports = '/api/v1/bank/imports'
const sources = '/api/v1/bank/sources'
const preview = `${imports}/${importId}/preview`
const original = `${imports}/${importId}/original`
const review = `${imports}/${importId}/review`
const retry = `${imports}/${importId}/pdf/pages/2/retry`
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function globalOptions(locale: string) {
  return {
    plugins: [createI18n({ legacy: false, locale, messages: { en, zh } })],
    stubs: { RouterLink: RouterLinkStub, teleport: true },
  }
}

function reply(url: string, body: object, method = 'GET', status = 200, expected?: object) {
  fetchMock.mockImplementationOnce(async (path, init) => {
    expect(path).toBe(url)
    expect(init?.method ?? 'GET').toBe(method)
    expect(init?.credentials).toBe('include')
    if (expected) expect(JSON.parse(init?.body as string)).toEqual(expected)
    return new Response(JSON.stringify(body), { status })
  })
}

async function show(snapshot: Bank['BankImportPreviewRead'], locale = 'en', accounts: Bank['BankSourceRead'][] = []) {
  reply(sources, { items: accounts } satisfies Bank['BankSourceListRead'])
  reply(preview, snapshot)
  wrapper = mount(BankImportPreview, { props: { id: importId }, global: globalOptions(locale), attachTo: document.body })
  await flushPromises()
  return wrapper
}

function button(view: VueWrapper | DOMWrapper<Element>, label: string) {
  const match = view.findAll('button').find(candidate => candidate.text() === label)
  expect(match).toBeDefined()
  return match!
}

beforeEach(() => {
  fetchMock.mockReset()
  fetchMock.mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  useSettingsPanel().close()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Bank PDF statement', () => {
  it('uploads a PDF from the normal inbox and links to its review', async () => {
    reply(sources, { items: [] } satisfies Bank['BankSourceListRead'])
    reply(imports, emptyInbox)
    const view = mount(BankImportInbox, { global: globalOptions('en') })
    wrapper = view
    await flushPromises()

    const input = view.get<HTMLInputElement>('#bank-import-file')
    const file = new File(['%PDF-synthetic'], annualPdfFilename, { type: 'application/pdf' })
    Object.defineProperty(input.element, 'files', { value: [file] })
    expect(input.attributes('accept')).toContain('.pdf')
    await input.trigger('change')

    const { statements, diagnostics, pdf, ...item } = pdfPreview([annualPage], 1)
    fetchMock.mockImplementationOnce(async (url, init) => {
      expect(url).toBe(imports)
      expect(init?.method).toBe('POST')
      expect(init?.credentials).toBe('include')
      expect((init?.body as FormData).get('file')).toMatchObject({ name: file.name, type: file.type })
      expect((init?.body as FormData).has('source_id')).toBe(false)
      return new Response(JSON.stringify({ item, duplicate: false } satisfies Bank['BankImportUploadRead']))
    })
    reply(imports, { items: [item] } satisfies Bank['BankImportListRead'])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.findAllComponents(RouterLinkStub).some(link => link.text() === file.name &&
      link.props('to').name === 'bank-import-preview' && link.props('to').params.id === importId)).toBe(true)
  })

  it('reads an octet-stream original into the PDF viewer and navigates to the requested document page', async () => {
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:synthetic-document')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const view = await show(pdfPreview([annualPage, pdfPage(2, 'TEXT_EXTRACTED')], 2))
    expect(view.text()).toContain('2 of 2 pages complete')
    expect(view.get<HTMLProgressElement>('progress').element.value).toBe(2)
    const page = view.get<HTMLDetailsElement>('[data-pdf-page="2"]')
    page.element.open = true
    fetchMock.mockImplementationOnce(async (url, init) => {
      expect(url).toBe(original)
      expect(init?.credentials).toBe('include')
      return new Response('%PDF-synthetic', { headers: { 'Content-Type': 'application/octet-stream' } })
    })
    await button(page, 'Open original page 2').trigger('click')
    await flushPromises()
    expect(createUrl.mock.calls[0]?.[0]).toMatchObject({ type: 'application/pdf' })
    expect(view.get('iframe').attributes('src')).toBe('blob:synthetic-document#page=2')
    await button(view, 'Close').trigger('click')
    await flushPromises()
    expect(revokeUrl).toHaveBeenCalledWith('blob:synthetic-document')

    const row = view.get<HTMLDetailsElement>(`[data-candidate-id="${rowId}"]`)
    row.element.open = true
    const dateEvidence = row.get<HTMLElement>('.import-observations[role="region"]')
    dateEvidence.element.focus()
    expect(document.activeElement).toBe(dateEvidence.element)
    expect(dateEvidence.get('table caption').text()).toBe(en.bankImport.dateObservations)
    expect(row.get('[data-field="booking_date"] dd').text()).toBe('Unknown')
    expect(row.get('[data-field="transaction_date"] dd').text()).toBe('2025-12-31')
    expect(row.text()).toContain('€ 4,20')
    expect(row.text()).toContain('€ 95,80')
  })

  it('keeps the reported year and the unresolved final page visible in a long file', async () => {
    const pages = [
      annualPage,
      ...Array.from({ length: 40 }, (_, index) => pdfPage(index + 2, 'TEXT_EXTRACTED')),
      pdfPage(42, 'FAILED', { failure: 'FALLBACK_DISABLED' }),
    ]
    const snapshot = pdfPreview(pages, 41)
    snapshot.statements[0]!.diagnostics = [{
      code: 'BANK_PDF_PAGE_UNRESOLVED', severity: 'BLOCKING',
      message: 'Page needs review', location: pages[41]!.source_location,
    }]
    const view = await show(snapshot, 'zh')
    expect(view.text()).toContain('已完成 41 / 42 页')
    expect(view.text()).toContain('01-01-2026 to 31-12-2026')
    expect(view.text()).toContain('不完整')
    expect(view.findAll('[data-pdf-page]')).toHaveLength(42)
    await view.get('[data-import-resolve="page"]').trigger('click')
    const target = view.get<HTMLDetailsElement>('[data-pdf-page="42"]')
    expect(target.element.open).toBe(true)
    expect(document.activeElement).toBe(target.get('[data-pdf-resolution]').element)
    await view.get('[role="checkbox"]').trigger('click')
    expect(view.findAll('[data-pdf-page]').map(page => page.attributes('data-pdf-page'))).toEqual(['42'])
    const page = view.get('[data-pdf-page="42"]')
    expect(page.text()).toContain('银行 PDF 的 AI 回退已关闭')
    expect(page.text()).toContain('打开原件第 42 页')
    await button(page, '打开设置 → AI').trigger('click')
    expect(useSettingsPanel().activeCategory.value).toBe('ai')
    expect(useSettingsPanel().isOpen.value).toBe(true)
  })

  it('saves a documentary booking date with the printed transaction date intact', async () => {
    const initial = pdfPreview([annualPage, pdfPage(2, 'PENDING')], 1)
    const view = await show(initial)
    const row = () => view.get(`[data-candidate-id="${rowId}"]`)
    await button(row(), 'Revise candidate').trigger('click')
    await view.get('#bank-import-field-booking_date.n-date-picker input').setValue('2026-01-02')
    await view.get('#bank-import-reason').setValue('Checked booking confirmation for this card payment')
    const edited = { ...printedDateRow, booking_date: '2026-01-02' }
    reply(review, {
      ...pdfPreview(initial.pdf!.pages, 1, [edited]), review_version: 3,
    }, 'PATCH', 200, {
      expected_review_version: 2,
      reason: 'Checked booking confirmation for this card payment',
      statements: [{ id: initial.statements[0]!.id, candidates: [{ id: rowId, booking_date: '2026-01-02' }] }],
    } satisfies Bank['BankImportRevisionRequest'])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(row().get('[data-field="booking_date"] dd').text()).toBe('2026-01-02')
    expect(row().get('[data-field="transaction_date"] dd').text()).toBe('2025-12-31')
    expect(row().text()).toContain('31-12-2025')
    expect(view.text()).toContain('1 of 2 pages complete')
  })

  it('preserves the draft when the selected source disagrees with the printed account', async () => {
    const snapshot = pdfPreview([annualPage], 1)
    const statement = snapshot.statements[0]!
    statement.account_identifier = 'NL69TEST0000000001'
    const bankSource: Bank['BankSourceRead'] = {
      id: sourceId, label: 'Other test account', iban: 'NL89TEST0000000002',
      currency: 'EUR', replaces_source_id: null, opening: null,
    }
    const view = await show(snapshot, 'zh', [bankSource])
    await button(view, zh.bankImport.editStatement).trigger('click')
    const input = view.get('#bank-import-field-source_id')
    await input.trigger('click')
    await input.setValue(bankSource.iban)
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await view.get('#bank-import-reason').setValue('Verify account')
    reply(review, { detail: 'BANK_PDF_SOURCE_MISMATCH' }, 'PATCH', 400, {
      expected_review_version: 2, reason: 'Verify account', statements: [{ id: statement.id, source_id: sourceId }],
    } satisfies Bank['BankImportRevisionRequest'])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('所选账户与 PDF 中印刷的 IBAN 不一致。')
    expect(view.get<HTMLTextAreaElement>('#bank-import-reason').element.value).toBe('Verify account')
  })

  it('uses new page results after a stale retry and applies fresh suggestions only on explicit review', async () => {
    const timeout = pdfPage(2, 'FAILED', {
      failure: 'TIMEOUT',
      attempt: { trigger: 'AUTOMATIC', review_version: 2, started_at: '2026-12-01T08:00:00Z', finished_at: '2026-12-01T08:01:00Z' },
    })
    const view = await show(pdfPreview([annualPage, timeout], 1))
    const secondPage = () => view.get('[data-pdf-page="2"]')
    expect(secondPage().text()).toContain('The AI provider timed out.')
    const edited = { ...printedDateRow, description: 'Manually reviewed counterparty' }
    reply(retry, { detail: {
      code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'NEEDS_REVIEW',
    } } satisfies Bank['BankImportConflictResponse'], 'POST', 409, { expected_review_version: 2 })
    reply(preview, { ...pdfPreview([annualPage, timeout], 1, [edited]), review_version: 3 })
    await button(secondPage(), 'Retry page extraction').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('Manually reviewed counterparty')
    expect(view.text()).toContain('version 3')
    expect(button(secondPage(), 'Retry page extraction').attributes('disabled')).toBeDefined()
    await button(view, 'Close').trigger('click')
    expect(button(secondPage(), 'Retry page extraction').attributes('disabled')).toBeUndefined()

    const suggestions = pdfPage(2, 'SUGGESTED', { suggestions: [scannedSuggestion] })
    reply(retry, { ...pdfPreview([annualPage, suggestions], 1, [edited]), review_version: 4 },
      'POST', 200, { expected_review_version: 3 })
    await button(secondPage(), 'Retry page extraction').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('1 of 2 pages complete')
    expect(secondPage().text()).toContain('Synthetic scanned transfer')
    expect(view.findAll('[data-candidate-id]')).toHaveLength(1)
    expect(fetchMock.mock.calls.some(([url]) => url === review)).toBe(false)

    await button(secondPage(), 'Review and use suggestions').trigger('click')
    expect(button(secondPage(), 'Use these suggestions').attributes('disabled')).toBeDefined()
    await view.get('#bank-pdf-reason-2').setValue('Checked every row against page 2')
    reply(review, {
      ...pdfPreview([annualPage, pdfPage(2, 'REVIEWED')], 2, [edited, scannedSuggestion]), review_version: 5,
    }, 'PATCH', 200, {
      expected_review_version: 4, reason: 'Checked every row against page 2', accept_pdf_pages: [2],
    } satisfies Bank['BankImportRevisionRequest'])
    await secondPage().get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('2 of 2 pages complete')
    expect(view.text()).toContain('Manually reviewed counterparty')
    expect(view.findAll('[data-candidate-id]')).toHaveLength(2)
  })

  it('refreshes queued and active extraction until the server reports a complete last page', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const active = pdfPage(2, 'PENDING', {
      attempt: { trigger: 'AUTOMATIC', review_version: 2, started_at: '2026-12-01T08:00:00Z', finished_at: null },
    })
    const view = await show(pdfPreview([annualPage, pdfPage(2, 'PENDING')], 1))
    expect(view.text()).toContain('1 of 2 pages complete')
    expect(view.get('[data-pdf-page="2"]').text()).toContain('Pending extraction')
    reply(preview, pdfPreview([annualPage, active], 1))
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(view.text()).toContain('Automatic attempt at review version 2')
    expect(view.text()).toContain('1 of 2 pages complete')

    reply(preview, { ...pdfPreview([annualPage, pdfPage(2, 'EMPTY')], 2), review_version: 3 })
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    expect(view.text()).toContain('2 of 2 pages complete')
    expect(view.get('[data-pdf-page="2"]').text()).toContain('No transactions reported')
  })

  it('confirms matching page coverage without adding transaction candidates', async () => {
    const pages = [pdfPage(1, 'SUGGESTED', { suggestions: [] })]
    const view = await show(pdfPreview(pages, 0))
    const page = view.get('[data-pdf-page="1"]')
    expect(page.text()).toContain('The provider matched the transaction rows already in the statement group.')
    expect(page.findAll('[data-pdf-suggestion]')).toHaveLength(0)
    await button(page, 'Review page coverage').trigger('click')
    expect(button(page, 'Confirm page coverage').attributes('disabled')).toBeDefined()
    await view.get('#bank-pdf-reason-1').setValue('Matched the existing rows and printed count to the original')
    reply(review, {
      ...pdfPreview([pdfPage(1, 'REVIEWED')], 1), review_version: 3,
    }, 'PATCH', 200, {
      expected_review_version: 2,
      reason: 'Matched the existing rows and printed count to the original',
      accept_pdf_pages: [1],
    } satisfies Bank['BankImportRevisionRequest'])
    await page.get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('1 of 1 pages complete')
    expect(view.findAll('[data-candidate-id]')).toHaveLength(1)
  })

  it('shows annual summary evidence with zero transaction candidates', async () => {
    const view = await show(pdfPreview([{ ...annualPage, status: 'SUMMARY_ONLY' }], 1, [], true))
    expect(view.text()).toContain('The PDF reports summary totals only.')
    expect(view.text()).toContain('€ 100,00')
    expect(view.text()).toContain('€ 135,80')
    expect(view.findAll('[data-candidate-id]')).toHaveLength(0)
    expect(view.findAll('[data-pdf-suggestion]')).toHaveLength(0)
    await button(view, 'Revise statement details').trigger('click')
    expect(view.text()).toContain('verify the period using its stated start and end and the balances at both boundaries')
  })
})
