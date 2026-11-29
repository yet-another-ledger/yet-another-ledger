import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { NSelect } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BankImportInbox from '../../src/views/bank/BankImportInbox.vue'
import BankImportPreview from '../../src/views/bank/BankImportPreview.vue'
import {
  discard, discarded, emptyInbox, firstUpload, importId, needsReview, noLongerEditable, pending,
  repeatedUpload, revised, revision, rowId, sourceId, stale, statementId,
} from '../fixtures/bankImport'

type Bank = components['schemas']

const importsPath = '/api/v1/bank/imports'
const sourcesPath = '/api/v1/bank/sources'
const previewPath = `${importsPath}/${importId}/preview`
const originalPath = `${importsPath}/${importId}/original`
const reviewPath = `${importsPath}/${importId}/review`
const discardPath = `${importsPath}/${importId}/discard`
const bankSource: Bank['BankSourceRead'] = {
  id: sourceId,
  label: 'Example checking',
  iban: 'NL69TEST0000000001',
  currency: 'EUR',
  replaces_source_id: null,
  opening: null,
}
const sources: Bank['BankSourceListRead'] = { items: [bankSource] }
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function reply(path: string, method: string, data: object, status = 200) {
  fetchMock.mockImplementationOnce(async (url, init) => {
    expect(url).toBe(path)
    expect(init?.method ?? 'GET').toBe(method)
    expect(init?.credentials).toBe('include')
    return new Response(JSON.stringify(data), { status })
  })
}

function setup(view: 'inbox' | 'preview', locale = 'en') {
  const i18n = createI18n({ legacy: false, locale, messages: { en, zh } })
  const global = { plugins: [i18n], stubs: { RouterLink: RouterLinkStub } }
  wrapper = view === 'inbox'
    ? mount(BankImportInbox, { attachTo: document.body, global })
    : mount(BankImportPreview, { props: { id: importId }, attachTo: document.body, global })
  return wrapper
}

async function showPreview(snapshot: Bank['BankImportPreviewRead'], locale = 'en') {
  reply(sourcesPath, 'GET', sources)
  reply(previewPath, 'GET', snapshot)
  const view = setup('preview', locale)
  await flushPromises()
  return view
}

async function chooseFile(view: VueWrapper, name = 'synthetic-november.csv') {
  const input = view.get<HTMLInputElement>('#bank-import-file')
  const file = new File(['Booking,Amount\n2026-11-02,-4.20'], name, { type: 'text/csv' })
  Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
  await input.trigger('change')
  return file
}

function sent(path: string, method: string) {
  return fetchMock.mock.calls.filter(([url, init]) => url === path && init?.method === method)
}

function jsonBodies(path: string, method: string) {
  return sent(path, method).map(([, init]) => JSON.parse(init?.body as string))
}

function button(view: VueWrapper, label: string) {
  const match = view.findAll('button').find(candidate => candidate.text() === label)
  expect(match).toBeDefined()
  return match!
}

async function openCandidate(view: VueWrapper, id: string) {
  const candidate = view.get<HTMLDetailsElement>(`[data-candidate-id="${id}"]`)
  candidate.element.open = true
  await candidate.get('button').trigger('click')
}

async function chooseSource(view: VueWrapper, id: string) {
  const input = view.get(id)
  expect(view.getComponent(NSelect).props('options')).toEqual([
    { label: `${bankSource.label} · ${bankSource.iban}`, value: sourceId },
  ])
  await input.trigger('click')
  await input.setValue(bankSource.iban)
  await input.trigger('keydown', { key: 'Enter' })
  await flushPromises()
}

beforeEach(() => {
  fetchMock.mockReset()
  fetchMock.mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Bank statement inbox', () => {
  it('uploads without a source, then links a duplicate to the existing import and original filename', async () => {
    reply(sourcesPath, 'GET', sources)
    reply(importsPath, 'GET', emptyInbox)
    const view = setup('inbox')
    await flushPromises()
    expect(view.text()).toContain('No statement uploads yet.')
    expect(view.get<HTMLButtonElement>('#bank-import-upload').element.disabled).toBe(true)

    const selectedFile = await chooseFile(view)
    const uploadedWithoutSource: Bank['BankImportUploadRead'] = {
      ...firstUpload, item: { ...firstUpload.item, source_id: null },
    }
    reply(importsPath, 'POST', uploadedWithoutSource)
    const inbox: Bank['BankImportListRead'] = { items: [uploadedWithoutSource.item] }
    reply(importsPath, 'GET', inbox)
    await view.get('form').trigger('submit')
    await flushPromises()

    const request = sent(importsPath, 'POST')[0]![1]!
    const form = request.body as FormData
    expect(form.get('file')).toMatchObject({ name: selectedFile.name, size: selectedFile.size })
    expect(form.has('source_id')).toBe(false)
    expect(request.headers).toEqual({})
    expect(view.text()).toContain('Statement uploaded.')
    expect(view.get('[data-import-id]').text()).toContain('Unassigned')
    expect(view.get<HTMLButtonElement>('#bank-import-upload').element.disabled).toBe(true)

    await chooseFile(view, 'renamed.csv')
    await chooseSource(view, '#bank-import-source')
    reply(importsPath, 'POST', { ...repeatedUpload, item: uploadedWithoutSource.item })
    reply(importsPath, 'GET', inbox)
    await view.get('form').trigger('submit')
    await flushPromises()

    const duplicate = sent(importsPath, 'POST')[1]![1]!.body as FormData
    expect(duplicate.get('file')).toMatchObject({ name: 'renamed.csv' })
    expect(duplicate.get('source_id')).toBe(sourceId)
    expect(view.text()).toContain('These file contents are already in the inbox.')
    expect(view.findAll('[data-import-id]')).toHaveLength(1)
    expect(view.findAllComponents(RouterLinkStub).filter(link => link.text() === 'synthetic-november.csv')
      .map(link => link.props('to'))).toEqual([
      { name: 'bank-import-preview', params: { id: importId } },
      { name: 'bank-import-preview', params: { id: importId } },
    ])
  })

  it('localizes an unsupported file response and leaves the file ready to replace', async () => {
    reply(sourcesPath, 'GET', sources)
    reply(importsPath, 'GET', emptyInbox)
    const view = setup('inbox', 'zh')
    await flushPromises()
    const file = await chooseFile(view, 'synthetic.txt')
    const error: Bank['BankImportUploadError'] = { detail: 'BANK_IMPORT_FORMAT' }
    reply(importsPath, 'POST', error, 415)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('请选择扩展名为 XML、CSV 或 PDF 的对账单文件。')
    expect(view.get<HTMLInputElement>('#bank-import-file').element.files?.[0]).toBe(file)
    expect(view.get<HTMLButtonElement>('#bank-import-upload').element.disabled).toBe(false)
    expect(view.text()).toContain('暂无对账单上传记录。')
  })

  it('displays all five states and completeness in the selected language', async () => {
    const states: Bank['BankImportSummaryRead'][] = [
      pending,
      needsReview,
      { ...needsReview, status: 'READY', completeness: 'COMPLETE' },
      { ...needsReview, status: 'CONFIRMED', completeness: 'COMPLETE' },
      discarded,
    ]
    const items = states.map((item, index) => ({ ...item, id: `${importId.slice(0, -1)}${index}` }))
    reply(sourcesPath, 'GET', sources)
    reply(importsPath, 'GET', { items } satisfies Bank['BankImportListRead'])
    const view = setup('inbox', 'zh')
    await flushPromises()
    expect(view.findAll('[data-import-id]').map(card => card.get('.n-tag').text())).toEqual([
      '等待提取', '待复核', '已就绪', '已确认', '已放弃',
    ])
    expect(view.text()).toContain('不完整')
  })
})

describe('Bank statement preview and revision', () => {
  it('shows pending extraction with an empty preview and zero effect on balances', async () => {
    const view = await showPreview(pending)
    expect(view.text()).toContain('Pending extraction')
    expect(view.text()).toContain('No statement groups extracted yet.')
    expect(view.text()).toContain('This import contributes zero to ledger balances.')
    expect(view.find('#bank-import-save').exists()).toBe(false)
    expect(view.find('#bank-import-original').exists()).toBe(true)
  })

  it('renders source, coverage, raw observations and three date meanings on seeded candidates', async () => {
    const statement = needsReview.statements[0]!
    const [first, second] = statement.candidates
    const preview: Bank['BankImportPreviewRead'] = {
      ...needsReview,
      diagnostics: [{ code: 'SYNTHETIC_PAGE_WARNING', severity: 'INFO', message: 'Check page margin.', location: { kind: 'PAGE', page: 2, row: 7 } }],
      statements: [{
        ...statement,
        closing_balance: '0.00',
        source_location: { kind: 'XML', xml_path: '/Document/Stmt[1]' },
        candidates: [first!, { ...second!, date_observations: [
          ...second!.date_observations,
          { source_label: 'Printed date', raw_value: 'Nov 11', observed_date: null, meaning: 'UNKNOWN' },
        ] }],
      }],
    }
    const view = await showPreview(preview)
    expect(view.text()).toContain(bankSource.label)
    expect(view.text()).toContain('SYNTHETIC-A')
    expect(view.text()).toContain('EUR')
    expect(view.text()).toContain('2026-11-01')
    expect(view.text()).toContain('2026-11-30')
    expect(view.text()).toContain('-10.00')
    expect(view.text()).toContain('0.00')
    expect(view.text()).toContain('XML /Document/Stmt[1]')
    expect(view.text()).toContain('Page 2, row 7')
    expect(view.text()).toContain('BANK_BOOKING_DATE_UNKNOWN')
    expect(view.text()).toContain('Warning')

    const card = view.get(`[data-candidate-id="${rowId}"]`)
    expect(card.get('summary').text()).toContain('Row 2')
    expect(card.findAll('tbody tr').map(row => row.findAll('td').map(cell => cell.text()))).toEqual([
      ['Booking', '2026-11-02', '2026-11-02', 'Booking date'],
      ['Value', '2026-11-02', '2026-11-02', 'Value date'],
      ['Card date', '2026-10-31', '2026-10-31', 'Transaction date'],
    ])
    const unknown = view.get(`[data-candidate-id="${second!.id}"]`)
    expect(unknown.get('[data-field="booking_date"] dd').text()).toBe('Unknown')
    expect(unknown.get('[data-field="value_date"] dd').text()).toBe('Unknown')
    expect(unknown.get('[data-field="transaction_date"] dd').text()).toBe('2026-11-10')
    expect(unknown.findAll('tbody tr')[1]!.findAll('td').map(cell => cell.text())).toEqual([
      'Printed date', 'Nov 11', 'Unknown', 'Unknown',
    ])
  })

  it('sends changed fields only, preserves raw decimal input, and keeps original date evidence', async () => {
    const view = await showPreview(needsReview)
    await openCandidate(view, rowId)
    const amount = view.get<HTMLInputElement>('#bank-import-field-amount')
    expect(amount.element.value).toBe('-4.20')
    expect(view.get<HTMLButtonElement>('#bank-import-save').element.disabled).toBe(true)
    await amount.setValue('-004.200')
    await view.get('#bank-import-field-reference').setValue('')
    await view.get('#bank-import-field-booking_date').setValue('2026-11-03')
    await view.get('#bank-import-reason').setValue('  ')
    expect(view.get<HTMLButtonElement>('#bank-import-save').element.disabled).toBe(true)
    await view.get('#bank-import-reason').setValue('Checked the date and the reference in the original')
    const statement = needsReview.statements[0]!
    reply(reviewPath, 'PATCH', {
      ...revised,
      statements: [{ ...statement, candidates: [
        { ...statement.candidates[0]!, booking_date: '2026-11-03', amount: '-4.200', reference: null },
        statement.candidates[1]!,
      ] }],
    } satisfies Bank['BankImportPreviewRead'])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(jsonBodies(reviewPath, 'PATCH')).toEqual([{
      expected_review_version: 2,
      reason: 'Checked the date and the reference in the original',
      statements: [{ id: statementId, candidates: [{
        id: rowId, amount: '-004.200', reference: null, booking_date: '2026-11-03',
      }] }],
    }])
    const row = view.get(`[data-candidate-id="${rowId}"]`)
    expect(view.text()).toContain('Review saved.')
    expect(view.find('form').exists()).toBe(false)
    expect(row.get('[data-field="booking_date"] dd').text()).toBe('2026-11-03')
    expect(row.get('[data-field="reference"] dd').text()).toBe('Unknown')
    expect(row.get('tbody tr').text()).toContain('2026-11-02')
  })

  it('corrects statement source and coverage using a reason and observes a coverage problem', async () => {
    const statement = needsReview.statements[0]!
    const view = await showPreview({
      ...needsReview,
      statements: [{ ...statement, source_id: null, opening_balance: null }],
    })
    await button(view, 'Revise statement details').trigger('click')
    await chooseSource(view, '#bank-import-field-source_id')
    await view.get('#bank-import-field-coverage_end').setValue('2026-10-30')
    await view.get('#bank-import-field-opening_balance').setValue('+0.000')
    await view.get('#bank-import-reason').setValue('Checked the period in the original')
    const error: Bank['BankImportRevisionError'] = { detail: 'BANK_IMPORT_COVERAGE_ORDER' }
    reply(reviewPath, 'PATCH', error, 400)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('The coverage end date must be on or after the start date.')
    expect(view.get<HTMLInputElement>('#bank-import-field-opening_balance').element.value).toBe('+0.000')

    await view.get('#bank-import-field-coverage_end').setValue('2026-12-01')
    reply(reviewPath, 'PATCH', {
      ...revised,
      statements: [{ ...statement, coverage_end: '2026-12-01', opening_balance: '0.000' }],
    } satisfies Bank['BankImportPreviewRead'])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(jsonBodies(reviewPath, 'PATCH')[1]).toEqual({
      expected_review_version: 2,
      reason: 'Checked the period in the original',
      statements: [{ id: statementId, source_id: sourceId, coverage_end: '2026-12-01', opening_balance: '+0.000' }],
    })
    expect(view.text()).toContain('2026-12-01')
    expect(view.text()).toContain('0.000')
  })

  it('preserves a stale draft until the latest revision is loaded and explicitly applied', async () => {
    const view = await showPreview(needsReview)
    await openCandidate(view, rowId)
    await view.get('#bank-import-field-description').setValue('Corrected description')
    await view.get('#bank-import-reason').setValue('Checked the original')
    reply(reviewPath, 'PATCH', stale, 409)
    reply(previewPath, 'GET', { detail: 'Temporary failure' }, 503)
    await view.get('form').trigger('submit')
    await flushPromises()

    const reason = view.get<HTMLTextAreaElement>('#bank-import-reason')
    const description = view.get<HTMLTextAreaElement>('#bank-import-field-description')
    expect(view.text()).toContain('The server reported version 3 (Needs review).')
    expect(view.text()).toContain('Could not load the latest statement preview.')
    expect(description.element.value).toBe('Corrected description')
    expect(reason.element.value).toBe('Checked the original')
    expect(view.get<HTMLButtonElement>('#bank-import-save').element.disabled).toBe(true)
    await view.get('form').trigger('submit')
    expect(jsonBodies(reviewPath, 'PATCH')).toEqual([revision])

    const statement = revised.statements[0]!
    const latest: Bank['BankImportPreviewRead'] = {
      ...revised, statements: [{ ...statement, candidates: [
        { ...statement.candidates[0]!, reference: 'OTHER-REVIEWER', description: 'Current server description' },
        statement.candidates[1]!,
      ] }],
    }
    reply(previewPath, 'GET', latest)
    await button(view, 'Retry').trigger('click')
    await flushPromises()

    expect(view.text()).toContain('Latest saved value is Current server description.')
    expect(view.text()).toContain('Latest saved value is OTHER-REVIEWER.')
    expect(view.get<HTMLButtonElement>('#bank-import-save').element.disabled).toBe(true)
    expect(description.element.value).toBe('Corrected description')
    await button(view, 'Apply my edits to the latest review').trigger('click')
    expect(view.get<HTMLInputElement>('#bank-import-field-reference').element.value).toBe('OTHER-REVIEWER')
    expect(description.element.value).toBe('Corrected description')
    expect(reason.element.value).toBe('Checked the original')

    reply(reviewPath, 'PATCH', { ...latest, review_version: 4 })
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(jsonBodies(reviewPath, 'PATCH')).toEqual([revision, { ...revision, expected_review_version: 3 }])
  })

  it('keeps a draft readable when the import becomes discarded during another review', async () => {
    const view = await showPreview(revised)
    await openCandidate(view, rowId)
    await view.get('#bank-import-field-description').setValue('Unsaved draft')
    await view.get('#bank-import-reason').setValue('Checked the original')
    reply(reviewPath, 'PATCH', noLongerEditable, 409)
    reply(previewPath, 'GET', discarded)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('The import is read-only.')
    expect(view.text()).toContain('version 4 (Discarded)')
    expect(view.get<HTMLTextAreaElement>('#bank-import-field-description').element.value).toBe('Unsaved draft')
    expect(view.get<HTMLButtonElement>('#bank-import-save').element.disabled).toBe(true)
    expect(view.find('#bank-import-discard').exists()).toBe(false)
    expect(view.find('#bank-import-original').exists()).toBe(true)
  })

  it('keeps a confirmed preview read-only and handles an inaccessible original', async () => {
    const view = await showPreview({ ...revised, status: 'CONFIRMED', completeness: 'COMPLETE' })
    expect(view.text()).toContain('Confirmed')
    expect(view.text()).toContain('Complete')
    expect(view.text()).not.toContain('This import contributes zero to ledger balances.')
    expect(view.text()).not.toContain('Revise candidate')
    expect(view.text()).not.toContain('Revise statement details')
    expect(view.find('#bank-import-discard').exists()).toBe(false)
    reply(originalPath, 'GET', { detail: 'Bank import not found.' }, 404)
    await view.get('#bank-import-original').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('The requested bank import or account is unavailable.')
  })

  it('discards at the expected review version and still downloads the original attachment', async () => {
    const view = await showPreview(revised)
    await view.get('#bank-import-discard').trigger('click')
    expect(view.text()).toContain('The original file and review are kept for reference.')
    expect(sent(discardPath, 'POST')).toHaveLength(0)
    reply(discardPath, 'POST', discarded)
    await view.get('#bank-import-confirm-discard').trigger('click')
    await flushPromises()
    expect(jsonBodies(discardPath, 'POST')).toEqual([discard])
    expect(view.text()).toContain('Import discarded.')
    expect(view.text()).toContain('This import contributes zero to ledger balances.')
    expect(view.find('#bank-import-discard').exists()).toBe(false)

    const bytes = 'Booking,Amount\n2026-11-02,-4.20'
    fetchMock.mockImplementationOnce(async (url, options) => {
      expect(url).toBe(originalPath)
      expect(options?.credentials).toBe('include')
      return new Response(bytes, { headers: {
        'Content-Type': 'application/octet-stream',
        'Content-Disposition': 'attachment; filename="recorded-original.csv"',
      } })
    })
    const objectUrl = 'blob:synthetic-statement'
    const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue(objectUrl)
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.download).toBe('recorded-original.csv')
      expect(this.href).toBe(objectUrl)
    })
    await view.get('#bank-import-original').trigger('click')
    await flushPromises()

    expect(click).toHaveBeenCalledOnce()
    expect(await (create.mock.calls[0]![0] as Blob).text()).toBe(bytes)
    expect(revoke).toHaveBeenCalledWith(objectUrl)
    expect(view.find('iframe').exists()).toBe(false)
  })
})
