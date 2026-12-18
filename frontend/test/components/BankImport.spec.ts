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
import {
  batchAccount, batchPreview, camtUpload, conflictingPagePreview, debitPreview, externalDetailsPreview,
  foreignCurrencyPreview, incompletePreview,
  incompleteStatementPreview, pagedPreview, quietAccount, quietSourceId, quietStatementId, rawCamtEvidencePreview, unreadablePreview,
} from '../fixtures/bankCamt'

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

async function showPreview(snapshot: Bank['BankImportPreviewRead'], locale = 'en', registeredSources = sources) {
  reply(sourcesPath, 'GET', registeredSources)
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

  it('links an extracted CAMT upload to the same review page with its server status', async () => {
    reply(sourcesPath, 'GET', sources)
    reply(importsPath, 'GET', emptyInbox)
    const view = setup('inbox')
    await flushPromises()
    const input = view.get<HTMLInputElement>('#bank-import-file')
    const file = new File(['<Document />'], camtUpload.item.file.filename, { type: 'application/xml' })
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')

    reply(importsPath, 'POST', camtUpload)
    reply(importsPath, 'GET', { items: [camtUpload.item] } satisfies Bank['BankImportListRead'])
    await view.get('form').trigger('submit')
    await flushPromises()

    const form = sent(importsPath, 'POST')[0]![1]!.body as FormData
    expect(form.get('file')).toMatchObject({ name: file.name, type: 'application/xml' })
    expect(view.get('[data-import-id]').text()).toContain('Ready')
    expect(view.findAllComponents(RouterLinkStub).some(link => link.props('to').name === 'bank-import-preview')).toBe(true)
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
    await view.get('#bank-import-field-booking_date.n-date-picker input').setValue('2026-11-03')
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
    await view.get('#bank-import-field-coverage_end.n-date-picker input').setValue('2026-10-30')
    await view.get('#bank-import-field-opening_balance').setValue('+0.000')
    await view.get('#bank-import-reason').setValue('Checked the period in the original')
    const error: Bank['BankImportRevisionError'] = { detail: 'BANK_IMPORT_COVERAGE_ORDER' }
    reply(reviewPath, 'PATCH', error, 400)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain('The coverage end date must be on or after the start date.')
    expect(view.get<HTMLInputElement>('#bank-import-field-opening_balance').element.value).toBe('+0.000')

    await view.get('#bank-import-field-coverage_end.n-date-picker input').setValue('2026-12-01')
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

describe('CAMT statement evidence', () => {
  it.each([
    ['en', 'Previous closing booked balance (PRCD)', 'Balances unverified',
      'The original previous closing and current opening booked balances conflict'],
    ['zh', '上期已过账期末余额（PRCD）', '余额未核验',
      '银行原报的上期已过账期末余额与本期期初余额在金额、币种或日期上存在冲突。'],
  ])('shows the localized previous-close conflict and original amount in %s', async (
    locale, label, check, diagnostic,
  ) => {
    const [group, reserve] = batchPreview.statements
    const camt = group!.camt!
    const location = { kind: 'XML', xml_path: '/Document[1]/BkToCstmrStmt[1]/Stmt[1]/Bal[3]' } as const
    const issue = { ...location, xml_path: `${location.xml_path}/Amt` }
    const view = await showPreview({
      ...batchPreview,
      status: 'NEEDS_REVIEW',
      completeness: 'INCOMPLETE',
      statements: [{
        ...group!,
        completeness: 'INCOMPLETE',
        diagnostics: [{
          code: 'BANK_CAMT_PREVIOUS_CLOSE_MISMATCH', severity: 'BLOCKING',
          message: 'Original balance conflict.', location: issue,
        }],
        camt: {
          ...camt,
          balance_check: 'UNVERIFIED',
          balance_observations: [{
            code: 'PRCD', subtype: null, amount: '-77.00', raw_amount: '77.00', direction: 'DBIT',
            currency: 'EUR', source_location: location, raw_date: '2025-12-29',
            observed_date: '2025-12-29', date_location: null, date_observations: [{
              source_label: 'Dt/Dt', raw_value: '2025-12-29', observed_date: '2025-12-29',
              meaning: 'UNKNOWN', source_location: { ...location, xml_path: `${location.xml_path}/Dt/Dt` },
            }],
          }],
        },
      }, reserve!],
    }, locale)
    const statement = view.get(`[data-statement-id="${statementId}"]`)
    expect(statement.text()).toContain(check)
    const warning = statement.get('[data-diagnostic-code="BANK_CAMT_PREVIOUS_CLOSE_MISMATCH"]')
    expect(warning.text()).toContain(diagnostic)
    expect(warning.text()).toContain(issue.xml_path)
    const balance = statement.get('[data-camt-balance]')
    balance.element.closest('details')!.querySelector('summary')!.click()
    expect(balance.get('h3').text()).toBe(label)
    expect(balance.text()).toContain('-77.00 EUR')
    expect(balance.text()).toContain('2025-12-29')
  })

  it('displays each account and period and opens a single booked entry with two subordinate details', async () => {
    const view = await showPreview(batchPreview, 'en', {
      items: [bankSource, { ...bankSource, id: quietSourceId, iban: quietAccount, label: 'Example reserve' }],
    })
    const account = view.get(`[data-statement-id="${statementId}"]`)
    const quiet = view.get(`[data-statement-id="${quietStatementId}"]`)
    expect(view.findAll('[data-statement-id]')).toHaveLength(2)
    expect(account.get('h2').text()).toBe(batchAccount)
    expect(account.text()).toContain('Coverage start2026-01-01')
    expect(account.text()).toContain('Coverage end2026-01-31')
    expect(account.text()).toContain('Statement opening balance-20.00')
    expect(account.text()).toContain('Closing balance80.00')
    expect(account.text()).toContain('CAMT versioncamt.053.001.08')
    expect(account.text()).toContain('Net booked movement100.00')
    expect(account.text()).toContain('Balances match')
    expect(view.text()).toContain('This import contributes zero to ledger balances.')

    const balances = account.findAll<HTMLDetailsElement>('details').find(detail =>
      detail.get('summary').text() === 'Original balance evidence',
    )!
    expect(balances.element.open).toBe(false)
    balances.get('summary').element.click()
    expect(balances.element.open).toBe(true)
    expect(balances.text()).toContain('Date as reported2026-01-01')
    expect(balances.text()).toContain('/Stmt[1]/Bal[1]/Dt[1]/Dt[1]')

    expect(account.findAll('[data-candidate-id]')).toHaveLength(1)
    const entry = account.get<HTMLDetailsElement>(`[data-candidate-id="${rowId}"]`)
    expect(entry.get('summary').text()).toBe('2026-01-03 · 100.00 EUR')
    expect(entry.find('[data-field="amount"]').exists()).toBe(false)
    entry.get('summary').element.click()
    expect(entry.element.open).toBe(true)
    expect(entry.get('[data-field="value_date"] dd').text()).toBe('2026-01-02')
    expect(entry.get('[data-field="transaction_date"] dd').text()).toBe('Unknown')
    expect(entry.get('tbody tr').text()).toContain('2026-01-03T01:20:00+01:00')
    expect(entry.get('tbody tr').text()).toContain('/BookgDt[1]/DtTm[1]')
    expect(entry.text()).toContain('NtryRef DEMO-ENTRY')
    const transactions = entry.get<HTMLDetailsElement>('details')
    expect(transactions.element.open).toBe(false)
    expect(transactions.get('summary').text()).toBe('Underlying transaction evidence (2)')
    transactions.get('summary').element.click()
    expect(transactions.element.open).toBe(true)
    const [first, second] = transactions.findAll('ol > li')
    expect(first!.text()).toContain('Reported amount60.00')
    expect(first!.text()).toContain('DirectionCredit')
    expect(first!.text()).toContain('DEMO-DETAIL-1')
    expect(first!.text()).toContain('/TxDtls[1]/Refs[1]/TxId[1]')
    expect(first!.get('tbody tr').text()).toContain('2025-12-31')
    expect(first!.get('tbody tr').text()).toContain('Transaction date')
    expect(second!.text()).toContain('Reported amount40.00')
    expect(second!.text()).toContain('/TxDtls[2]')
    expect(second!.text()).toContain('ReferencesNot reported')
    expect(second!.text()).toContain('No original date observations recorded.')

    expect(quiet.get('h2').text()).toBe(quietAccount)
    expect(quiet.text()).toContain(`Registered accountExample reserve · ${quietAccount}`)
    expect(quiet.text()).toContain('Coverage start2026-02-01')
    expect(quiet.text()).toContain('Closing balance-15.00')
    expect(quiet.text()).toContain('Net booked movement0')
    expect(quiet.text()).toContain('Balances match')
    expect(quiet.text()).toContain('No booked entries in the reported period.')
    expect(quiet.find('[data-candidate-id]').exists()).toBe(false)
    expect(quiet.find('[data-diagnostic-code]').exists()).toBe(false)
  })

  it.each([
    ['en', 'Transaction details reported separately', 'Remittance document number', 'Remittance information', 'Not reported', 'Unknown', 'Balances match'],
    ['zh', '交易明细由另一报文提供', '附言单据编号', '汇款附言', '原件未提供', '未知', '余额相符'],
  ])('shows separate-report provenance and ordered remittance document numbers in %s', async (
    locale, externalLabel, numberLabel, remittanceLabel, notReported, unknown, matched,
  ) => {
    const view = await showPreview(externalDetailsPreview, locale)
    const statement = view.get(`[data-statement-id="${statementId}"]`)
    expect(statement.text()).toContain(matched)
    expect(statement.findAll('[data-candidate-id]')).toHaveLength(1)
    const entry = statement.get<HTMLDetailsElement>(`[data-candidate-id="${rowId}"]`)
    expect(entry.get('summary').text()).toBe('2026-01-03 · 100.00 EUR')
    entry.get('summary').element.click()
    for (const field of ['reference', 'description', 'transaction_date']) {
      expect(entry.get(`[data-field="${field}"] dd`).text()).toBe(unknown)
    }
    const external = entry.get('[data-camt-external-details]')
    expect(external.get('dt').text()).toBe(externalLabel)
    expect(external.findAll('dd').map(item => item.text())).toEqual([
      expect.stringContaining('/Ntry[1]/AddtlInfInd'),
      expect.stringMatching(/MsgNmId camt\.054\.001\.08 .*\/AddtlInfInd\/MsgNmId/),
      expect.stringMatching(/MsgId DEMO-EXTERNAL-DETAILS .*\/AddtlInfInd\/MsgId/),
    ])
    expect(external.find('a').exists()).toBe(false)

    const details = entry.get<HTMLDetailsElement>('[data-camt-entry-details]')
    details.get('summary').element.click()
    expect(details.element.open).toBe(true)
    expect(details.text()).toContain('TxId DEMO-DETAIL-1')
    expect(details.text()).toContain('60.00')
    const documents = details.findAll('[data-camt-remittance-document]')
    expect(documents).toHaveLength(3)
    expect(documents[0]!.text()).toContain(`${numberLabel} DEMO-INVOICE-01`)
    expect(documents[0]!.text()).toContain('/Strd[1]/RfrdDocInf[1]/Nb')
    expect(documents[0]!.text()).toContain('Cd CINV')
    expect(documents[0]!.text()).toContain('/Strd[1]/RfrdDocInf[1]/Tp/CdOrPrtry/Cd')
    expect(documents[1]!.text()).toContain(`${numberLabel} DEMO-INVOICE-02`)
    expect(documents[1]!.text()).toContain('/Strd[1]/RfrdDocInf[2]/Nb')
    expect(documents[2]!.text()).toContain(`${numberLabel} DEMO-INVOICE-01`)
    expect(documents[2]!.text()).toContain('/Strd[2]/RfrdDocInf[1]/Nb')
    const remittance = documents[0]!.element.parentElement!
    expect(remittance.querySelector('dt')!.textContent).toBe(remittanceLabel)
    expect(remittance.textContent).not.toContain(notReported)
  })

  it('opens the original page, interim, count and batch evidence, including a summary-only batch', async () => {
    const view = await showPreview(pagedPreview)
    const statement = view.get(`[data-statement-id="${statementId}"]`)
    expect(view.findAll('[data-statement-id]')).toHaveLength(2)
    const [first, last] = statement.findAll('[data-camt-page]')
    expect(first!.text()).toContain('TEST-PART-1')
    expect(last!.text()).toContain('Page 2 · Last page')
    expect(last!.text()).toContain('/Stmt[3]/StmtPgntn[1]')
    const balances = statement.get('[data-camt-balance]')
    expect(balances.text()).toContain('CLBD · INTM')
    expect(balances.text()).toContain('80.00 EUR')
    expect(balances.text()).toContain('2026-01-15')
    const counts = statement.get('[data-camt-entry-count]')
    expect(counts.text()).toContain('Credit entries1 reported · 1 found')
    expect(counts.text()).toContain('/TtlCdtNtries/NbOfNtries')

    const parent = statement.get<HTMLDetailsElement>('[data-candidate-id]')
    expect(parent.get('summary').text()).toBe('2026-01-03 · 100.00 EUR')
    parent.get('summary').element.click()
    const blocks = parent.findAll<HTMLDetailsElement>('[data-camt-entry-details]')
    expect(blocks).toHaveLength(2)
    const [explicit, summary] = blocks
    explicit!.get('summary').element.click()
    summary!.get('summary').element.click()
    expect(explicit!.element.open).toBe(true)
    expect(explicit!.text()).toContain('DEMO-DETAIL-1')
    expect(explicit!.findAll('ol > li')).toHaveLength(1)
    expect(summary!.element.open).toBe(true)
    expect(summary!.text()).toContain('DEMO-BATCH-2')
    expect(summary!.text()).toContain('Reported transaction count1')
    expect(summary!.text()).toContain('40.00 EUR')
    expect(summary!.text()).toContain('DirectionCredit')
    expect(summary!.text()).toContain('/NtryDtls[2]/Btch/TtlAmt')
    expect(summary!.text()).toContain('No underlying transaction details reported.')
    expect(summary!.find('ol').exists()).toBe(false)
  })

  it('localizes interim and direction-count diagnostics and shows each original location', async () => {
    const view = await showPreview(conflictingPagePreview, 'zh')
    const statement = view.get(`[data-statement-id="${statementId}"]`)
    const count = statement.get('[data-diagnostic-code="BANK_CAMT_ENTRY_COUNT_MISMATCH"]')
    expect(count.text()).toContain('报告的笔数无效')
    expect(count.text()).toContain('/TtlCdtNtries/NbOfNtries')
    expect(statement.get('[data-camt-entry-count]').text()).toContain('贷方流水报告 0 笔 · 找到 1 笔')
    const interim = statement.get('[data-diagnostic-code="BANK_CAMT_INTERIM_BALANCE_MISMATCH"]')
    expect(interim.text()).toContain('中间余额与本页流水或相邻页余额不符')
    expect(interim.text()).toContain('/Stmt[1]/Bal[2]')
    const batchCount = statement.get('[data-diagnostic-code="BANK_CAMT_BATCH_COUNT_MISMATCH"]')
    expect(batchCount.text()).toContain('批次报告的交易笔数少于原件中的交易明细数。')
    expect(batchCount.text()).toContain('/NtryDtls[1]/Btch/NbOfTxs')
  })

  it.each([
    ['en', 'Coverage in the original statement', 'Credit entries by bank transaction code', 'Count unverified',
      'Forecast indicator', 'Date of the summary', 'Reported transaction count(empty)',
      'The batch reports an invalid transaction count.', 'Bank-defined reference',
      ['Detail amount', 'Instructed amount', 'Transaction amount', 'Countervalue amount', 'Announced posting amount', 'Bank-defined amount']],
    ['zh', '对账单原始覆盖期间', '按银行交易代码统计的贷方流水', '笔数未核验',
      '预测标记', '汇总日期', '报告的交易笔数（空）',
      '批次报告的交易笔数无效。', '银行自定义引用',
      ['明细金额', '指示金额', '交易金额', '折算金额', '预告入账金额', '银行自定义金额']],
  ] as const)('opens localized raw coverage, qualified counts and parallel detail amounts in %s', async (
    locale, coverageLabel, countLabel, unverifiedLabel, forecastLabel, dateLabel, emptyCount,
    invalidCount, proprietaryLabel, labels,
  ) => {
    const view = await showPreview(rawCamtEvidencePreview, locale)
    const quiet = view.get(`[data-statement-id="${quietStatementId}"]`)
    const rawCoverage = quiet.findAll<HTMLDetailsElement>('details').find(item =>
      item.get('summary').text() === coverageLabel,
    )!
    rawCoverage.get('summary').element.click()
    expect(rawCoverage.element.open).toBe(true)
    expect(rawCoverage.text()).toContain('2026-02-01T23:00:00-02:00')
    expect(rawCoverage.text()).toContain('/Stmt[2]/FrToDt/FrDtTm')
    expect(rawCoverage.text()).toContain('2026-02-02T00:00:00+02:00')
    expect(rawCoverage.text()).toContain('/Stmt[2]/FrToDt/ToDtTm')
    expect(quiet.get('[data-diagnostic-code="BANK_CAMT_COVERAGE_ORDER"]').text()).toContain('/Stmt[2]/FrToDt')

    const account = view.get(`[data-statement-id="${statementId}"]`)
    const count = account.get('[data-camt-entry-count]')
    const countDetails = count.element.closest('details')!
    countDetails.querySelector('summary')!.click()
    expect(countDetails.open).toBe(true)
    expect(count.text()).toContain(countLabel)
    expect(count.text()).toContain(unverifiedLabel)
    expect(count.text()).toContain('DEMO-BATCH')
    expect(count.text()).toContain('/TtlNtriesPerBkTxCd[1]/CdtNtries/NbOfNtries')
    expect(count.text()).toContain(`${forecastLabel}true`)
    expect(count.text()).toContain('/TtlNtriesPerBkTxCd[1]/FcstInd')
    expect(count.text()).toContain(`${dateLabel}2026-01-31T15:00:00Z`)
    expect(count.text()).toContain('/TtlNtriesPerBkTxCd[1]/Dt/DtTm')

    const parent = account.get<HTMLDetailsElement>('[data-candidate-id]')
    expect(parent.get('summary').text()).toBe('2026-01-03 · 100.00 EUR')
    parent.get('summary').element.click()
    const transactions = parent.get<HTMLDetailsElement>('[data-camt-entry-details]')
    transactions.get('summary').element.click()
    expect(transactions.element.open).toBe(true)
    const batchCount = account.get('[data-diagnostic-code="BANK_CAMT_INVALID_BATCH_COUNT"]')
    expect(batchCount.text()).toContain(invalidCount)
    expect(batchCount.text()).toContain('/NtryDtls[1]/Btch/NbOfTxs')
    expect(transactions.text()).toContain(emptyCount)
    expect(transactions.text()).toContain('/NtryDtls[1]/Btch/NbOfTxs')
    const observations = transactions.findAll('[data-camt-detail-amount]')
    const expected = [
      ['60.00 EUR', '/Amt'],
      ['+051.23 GBP', '/AmtDtls/InstdAmt/Amt'],
      ['64.52 USD', '/AmtDtls/TxAmt/Amt'],
      ['61.79 EUR', '/AmtDtls/CntrValAmt/Amt'],
      ['59.40 EUR', '/AmtDtls/AnncdPstngAmt/Amt'],
      ['62.35 CHF', '/AmtDtls/PrtryAmt[1]/Amt'],
    ]
    expect(observations).toHaveLength(expected.length)
    for (const [index, [value, path]] of expected.entries()) {
      const observation = observations[index]!
      expect(observation.get('dt').text()).toContain(labels[index])
      expect(observation.get('dd').text()).toBe(value)
      expect(observation.text()).toContain(`/TxDtls[1]${path}`)
    }
    expect(observations[5]!.get('dt').text()).toContain('AOS')
    expect(transactions.text()).toContain('MsgId DEMO-ORIGINAL-MESSAGE')
    expect(transactions.text()).toContain('/TxDtls[1]/Refs/MsgId')
    expect(transactions.text()).toContain('ClrSysRef DEMO-CLEARING-REF')
    expect(transactions.text()).toContain('/TxDtls[1]/Refs/ClrSysRef')
    expect(transactions.text()).toContain('TxId DEMO-STANDARD-REF')
    for (const [index, value] of ['DEMO-LOCAL-REF', 'DEMO-SECOND-REF'].entries()) {
      const reference = transactions.findAll('dd').find(item => item.text().includes(value))!
      expect(reference.text()).toMatch(new RegExp(`${proprietaryLabel} \\(TxId\\)\\s+${value}`))
      expect(reference.text()).toContain(`/TxDtls[1]/Refs/Prtry[${index + 1}]/Ref`)
    }
  })

  it('keeps signed .02 amounts and treats missing optional evidence as unreported', async () => {
    const view = await showPreview(debitPreview)
    const statement = view.get(`[data-statement-id="${statementId}"]`)
    expect(statement.text()).toContain('CAMT versioncamt.053.001.02')
    expect(statement.text()).toContain('Net booked movement-6.70')
    expect(statement.text()).toContain('Statement opening balance-10.00')
    expect(statement.text()).toContain('Closing balance-16.70')
    expect(statement.text()).toContain('Statement referenceNot reported')
    expect(statement.text()).toContain('Balances match')
    expect(statement.find('[data-diagnostic-code]').exists()).toBe(false)

    const entry = statement.get(`[data-candidate-id="${rowId}"]`)
    expect(entry.get('summary').text()).toBe('2026-01-03 · -6.70 EUR')
    expect(entry.get('[data-camt-reported-entry-amount]').text()).toContain('Original booked amount-6.70 EUR')
    expect(entry.text()).toContain('Amount as reported6.70')
    expect(entry.text()).toContain('No underlying transaction details reported.')
    expect(entry.get('[data-field="value_date"] dd').text()).toBe('Unknown')
  })

  it.each([
    ['en', 'Original booked amount'],
    ['zh', '原始入账金额'],
  ])('keeps the original booked amount beside the updated review amount in %s', async (locale, label) => {
    const view = await showPreview(batchPreview, locale)
    await openCandidate(view, rowId)
    await view.get('#bank-import-field-amount').setValue('99.00')
    await view.get('#bank-import-reason').setValue('Checked the booked amount')
    const [statement, reserve] = batchPreview.statements
    const originalRow = statement!.candidates[0]!
    reply(reviewPath, 'PATCH', {
      ...batchPreview,
      review_version: 3,
      statements: [{ ...statement, candidates: [{ ...originalRow, amount: '99.00' }] }, reserve],
    })
    await view.get('form').trigger('submit')
    await flushPromises()

    const entry = view.get(`[data-candidate-id="${rowId}"]`)
    expect(entry.get('summary').text()).toBe('2026-01-03 · 99.00 EUR')
    const original = entry.get('[data-camt-reported-entry-amount]')
    expect(original.get('dt').text()).toBe(label)
    expect(original.get('dd').text()).toBe('100.00 EUR')
    expect(original.text()).toContain('/Ntry[1]/Amt')
  })

  it('shows missing pages for the file and unverified balances for the individual account in Chinese', async () => {
    const view = await showPreview(incompletePreview, 'zh')
    expect(view.text()).toContain('待复核')
    const missingPages = view.get('[data-diagnostic-code="BANK_CAMT_MISSING_PAGES"]')
    expect(missingPages.text()).toContain('该 CAMT 文件可能缺少一页或多页对账单或报文。')
    expect(missingPages.text()).toContain('/GrpHdr[1]/MsgPgntn[1]')
    const incomplete = view.get(`[data-statement-id="${statementId}"]`)
    expect(incomplete.text()).toContain('余额未核验')
    expect(incomplete.text()).toContain('已提取流水的净变动100.00')
    expect(incomplete.find('[data-diagnostic-code="BANK_CAMT_MISSING_PAGES"]').exists()).toBe(false)
    expect(incomplete.get('[data-diagnostic-code="BANK_CAMT_UNVERIFIED_BALANCES"]').text()).toContain('目前的凭证不足以核验期初和期末余额。')
    const quiet = view.get(`[data-statement-id="${quietStatementId}"]`)
    expect(quiet.text()).toContain('余额未核验')
    expect(quiet.text()).toContain('此分组没有可供复核的已记账流水。')
  })

  it('keeps a group diagnostic separate and identifies a missing balance field', async () => {
    const view = await showPreview(incompleteStatementPreview, 'zh')
    const group = view.get(`[data-statement-id="${statementId}"]`)
    expect(group.get('[data-diagnostic-code="BANK_CAMT_MISSING_PAGES"]').text()).toContain('/StmtPgntn[1]')
    expect(group.get('[data-diagnostic-code="BANK_CAMT_MISSING_FIELD"]').text()).toContain('请复核缺失或无效的字段「期末余额」。')
    expect(group.text()).toContain('期末余额原件未提供')
    const complete = view.get(`[data-statement-id="${quietStatementId}"]`)
    expect(complete.text()).toContain('余额相符')
    expect(complete.find('[data-diagnostic-code]').exists()).toBe(false)
  })

  it('surfaces an unsupported account currency at its own original location', async () => {
    const view = await showPreview(foreignCurrencyPreview)
    const group = view.get(`[data-statement-id="${statementId}"]`)
    expect(group.text()).toContain('CurrencyUSD')
    expect(group.text()).toContain('Balances unverified')
    const diagnostic = group.get('[data-diagnostic-code="BANK_CAMT_UNSUPPORTED_CURRENCY"]')
    expect(diagnostic.text()).toContain('The statement reports an unsupported currency.')
    expect(diagnostic.text()).toContain('/Acct/Ccy')
    expect(group.text()).toContain('Net booked movementUnknown')
    expect(group.get('[data-candidate-id] summary').text()).toBe('2026-01-03 · 100.00 USD')
  })

  it.each([
    ['BANK_CAMT_UNSUPPORTED_VERSION', 'This CAMT version is unsupported.'],
    ['BANK_CAMT_INVALID_XML', 'The CAMT XML could not be read.'],
  ])('shows %s on the retained file without presenting a statement group', async (code, message) => {
    const view = await showPreview(unreadablePreview(code))
    expect(view.get(`[data-diagnostic-code="${code}"]`).text()).toContain(message)
    expect(view.text()).toContain('No statement groups are available for review.')
    expect(view.find('[data-statement-id]').exists()).toBe(false)
    expect(view.find('#bank-import-original').exists()).toBe(true)
  })

  it('keeps the review draft when the selected account disagrees with the original IBAN', async () => {
    const [batch, quiet] = batchPreview.statements
    const view = await showPreview({
      ...batchPreview,
      status: 'NEEDS_REVIEW',
      completeness: 'INCOMPLETE',
      statements: [batch!, {
        ...quiet!,
        source_id: null,
        completeness: 'INCOMPLETE',
        diagnostics: [{ code: 'BANK_CAMT_SOURCE_REQUIRED', severity: 'BLOCKING', message: 'Choose a bank source.' }],
      }],
    })
    const group = view.get(`[data-statement-id="${quietStatementId}"]`)
    expect(group.text()).toContain('Registered accountUnassigned')
    await button(group, 'Revise statement details').trigger('click')
    await chooseSource(view, '#bank-import-field-source_id')
    const reason = view.get<HTMLTextAreaElement>('#bank-import-reason')
    await reason.setValue('Review based on the statement')

    const error: Bank['BankImportRevisionError'] = { detail: 'BANK_CAMT_SOURCE_MISMATCH' }
    reply(reviewPath, 'PATCH', error, 400)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(jsonBodies(reviewPath, 'PATCH')).toEqual([{
      expected_review_version: 2,
      reason: 'Review based on the statement',
      statements: [{ id: quietStatementId, source_id: sourceId }],
    }])
    expect(view.text()).toContain('Choose a registered account with the IBAN shown in this statement.')
    expect(reason.element.value).toBe('Review based on the statement')
    expect(group.get('h2').text()).toBe(quietAccount)
  })

  it('shows the server’s updated balance result and keeps the original balance evidence after a revision', async () => {
    const view = await showPreview(debitPreview)
    const statement = debitPreview.statements[0]!
    const account = view.get(`[data-statement-id="${statement.id}"]`)
    await button(account, 'Revise statement details').trigger('click')
    await view.get('#bank-import-field-closing_balance').setValue('-17.00')
    await view.get('#bank-import-reason').setValue('Reviewed closing balance evidence')
    const saved: Bank['BankImportPreviewRead'] = {
      ...debitPreview,
      status: 'NEEDS_REVIEW',
      completeness: 'INCOMPLETE',
      review_version: 3,
      statements: [{
        ...statement,
        closing_balance: '-17.00',
        completeness: 'INCOMPLETE',
        camt: { ...statement.camt!, balance_check: 'MISMATCH' },
        diagnostics: [{ code: 'BANK_CAMT_BALANCE_MISMATCH', severity: 'BLOCKING', message: 'Balances mismatch.' }],
      }],
    }
    reply(reviewPath, 'PATCH', saved)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(jsonBodies(reviewPath, 'PATCH')).toEqual([{
      expected_review_version: 2,
      reason: 'Reviewed closing balance evidence',
      statements: [{ id: statementId, closing_balance: '-17.00' }],
    }])
    expect(account.text()).toContain('Closing balance-17.00')
    expect(account.text()).toContain('Balances do not match')
    expect(account.get('[data-diagnostic-code="BANK_CAMT_BALANCE_MISMATCH"]').text()).toContain('Opening balance plus net booked movement does not match the closing balance.')
    expect(account.get('.import-boundaries').text()).toContain('Signed amount-16.70')
  })
})
