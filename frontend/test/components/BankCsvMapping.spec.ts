import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { NCheckbox, NSelect } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import type { components } from '../../src/api/schema'
import BankImportPreview from '../../src/views/bank/BankImportPreview.vue'
import {
  brokenCsvChain, csvConfirmed, csvDryPreview, csvGroup, csvHeaders, csvInspection,
  csvMissingReview, mollieMapping, noSavedCsvMapping, savedCsvMapping,
} from '../fixtures/bankCsv'
import { importId, pending, rowId, sourceId } from '../fixtures/bankImport'

type S = components['schemas']
const sourcesPath = '/api/v1/bank/sources'
const savedPath = `${sourcesPath}/${sourceId}/csv-mapping`
const importPath = `/api/v1/bank/imports/${importId}`
const inspectionPath = `${importPath}/csv`
const suggestPath = `${inspectionPath}/suggest`
const previewPath = `${inspectionPath}/preview`
const confirmPath = `${importPath}/csv-mapping`
const source: S['BankSourceRead'] = {
  id: sourceId, label: 'Synthetic account', iban: 'NL69TEST0000000001', currency: 'EUR',
  replaces_source_id: null, opening: null,
}
const draftSource = { ...source, id: 'fbf238b9-dcbd-4dcc-8afd-72ed5bc0a39a', label: 'Draft account' }
const reviewedSource = { ...source, id: '10e0fea7-3f22-4c42-bf45-1f3c19bdbf18', label: 'Reviewed account' }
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

async function open(
  inspection: S['BankCsvInspectionRead'] = csvInspection,
  locale = 'en',
  snapshot: S['BankImportPreviewRead'] = pending,
  sourceResponse?: Promise<Response>,
) {
  if (sourceResponse) {
    fetchMock.mockImplementationOnce((url) => {
      expect(url).toBe(sourcesPath)
      return sourceResponse
    })
  } else {
    reply(sourcesPath, 'GET', { items: [source, draftSource, reviewedSource] } satisfies S['BankSourceListRead'])
  }
  reply(`${importPath}/preview`, 'GET', snapshot)
  wrapper = mount(BankImportPreview, {
    attachTo: document.body,
    props: { id: importId },
    global: {
      plugins: [createI18n({ legacy: false, locale, messages: { en, zh } })],
      stubs: { RouterLink: RouterLinkStub },
    },
  })
  await flushPromises()
  const group = snapshot.statements.find(statement => statement.csv?.mapping_confirmed)
  const separator = group?.csv?.mapping.delimiter
  reply(separator ? `${inspectionPath}?delimiter=${encodeURIComponent(separator)}` : inspectionPath, 'GET', inspection)
  if (group?.source_id) {
    reply(`${sourcesPath}/${group.source_id}/csv-mapping`, 'GET', { ...noSavedCsvMapping, source_id: group.source_id })
  }
  await wrapper.get('#bank-import-open-csv').trigger('click')
  await flushPromises()
  return wrapper
}

async function click(view: VueWrapper, id: string) {
  await view.get(`#bank-import-csv-${id}`).trigger('click')
  await flushPromises()
}

function setSelect(view: VueWrapper, selectorId: string, value: string | null) {
  getSelect(view, selectorId).vm.$emit('update:value', value)
}

function getSelect(view: VueWrapper, selectorId: string) {
  const select = view.findAllComponents(NSelect).find(control => control.attributes('id') === selectorId ||
    control.props('inputProps')?.id === selectorId)
  expect(select).toBeDefined()
  return select!
}

function setColumn(view: VueWrapper, column: keyof S['BankCsvColumns'], value: string | null) {
  setSelect(view, `bank-import-csv-column-select-${column}`, value)
}

async function setCoverage(view: VueWrapper, start = '2026-04-01', end = '2026-04-30') {
  await view.get('#bank-import-csv-coverage_start.n-date-picker input').setValue(start)
  await view.get('#bank-import-csv-coverage_end.n-date-picker input').setValue(end)
}

async function selectSource(view: VueWrapper, saved: S['BankCsvMappingRead'] = noSavedCsvMapping) {
  reply(savedPath, 'GET', saved)
  setSelect(view, 'bank-import-csv-source-select', sourceId)
  await flushPromises()
}

function saveForSource(view: VueWrapper) {
  view.getComponent(NCheckbox).vm.$emit('update:checked', true)
}

function sent(path: string, method: string) {
  return fetchMock.mock.calls.filter(([url, init]) => url === path && (init?.method ?? 'GET') === method)
}

function bodies(path: string, method: string) {
  return sent(path, method).map(([, init]) => JSON.parse(init?.body as string))
}

function confirmButton(view: VueWrapper) {
  return view.get<HTMLButtonElement>('#bank-import-csv-confirm').element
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

describe('CSV mapping in the statement review', () => {
  it('previews the Mollie interpretation unchanged, then explicitly approves it without posting', async () => {
    const view = await open()
    const column = view.findAllComponents(NSelect).find(select =>
      select.attributes('id') === 'bank-import-csv-column-select-account_identifier',
    )
    expect(column?.props('options').map(item => item.value)).toEqual(csvHeaders.filter(header => header !== 'COUNTERPARTY_IBAN' && header !== 'COUNTERPARTY'))
    expect(column?.props('value')).toBeNull()
    const party = view.findAllComponents(NSelect).find(select =>
      select.attributes('id') === 'bank-import-csv-column-select-party',
    )
    expect(party?.props('value')).toBe('COUNTERPARTY')
    expect(view.get('label[for="bank-import-csv-column-party"]').text()).toBe('Counterparty name')
    expect(view.text()).toContain('The statement account has not been selected.')
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)
    expect(sent(savedPath, 'GET')).toHaveLength(0)

    await selectSource(view)
    await setCoverage(view)
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    const request: S['BankCsvPreviewRequest'] = {
      expected_review_version: 1,
      source_id: sourceId,
      coverage_start: '2026-04-01',
      coverage_end: '2026-04-30',
      mapping: mollieMapping,
    }
    expect(bodies(previewPath, 'POST')).toEqual([request])
    expect(view.text()).toContain('Pending extraction')
    expect(view.text()).toContain('Dry preview')
    expect(view.text()).toContain('Awaiting mapping confirmation')
    expect(view.text()).toContain('Newest first')
    expect(view.text()).toContain('Running balances match')
    expect(view.text()).toContain('Account identifier in statementUnknown')
    const row = view.get(`[data-candidate-id="${rowId}"]`)
    expect(row.get('summary').text()).toContain('Row 2 · -12.500')
    expect(row.get('[data-field="booking_date"]').text()).toContain('2026-04-01')
    expect(row.get('[data-field="value_date"]').text()).toContain('2026-04-01')
    expect(row.get('[data-field="transaction_date"]').text()).toContain('2026-03-31')
    expect(row.get('[data-field="description"]').text()).toContain('Manual card receipt INV-TEST')
    expect(row.get('[data-field="reference"]').text()).toContain('Unknown')
    expect(row.get('.import-csv-original').text()).toContain('REFERENCE(empty)')
    expect(row.get('.import-csv-original').text()).toContain('COUNTERPARTY_IBANNL69TEST0000000001')
    expect(sent(confirmPath, 'PUT')).toHaveLength(0)

    saveForSource(view)
    reply(confirmPath, 'PUT', csvConfirmed())
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')).toEqual([{ ...request, save_for_source: true, expected_mapping_version: 0 }])
    expect(view.text()).toContain('CSV mapping confirmed for this import review.')
    expect(view.text()).toContain('Confirmed for review')
    expect(view.text()).toContain('Version 1')
    expect(view.text()).toContain('This import contributes zero to ledger balances.')
    expect(view.find(`[data-candidate-id="${rowId}"]`).exists()).toBe(true)
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)
  })

  it('puts a mapping with unknown context in review while keeping both row and period uncertainty visible', async () => {
    const view = await open(csvInspection, 'zh')
    reply(previewPath, 'POST', csvMissingReview)
    await click(view, 'dry-preview')
    expect(view.text()).toContain('请选择此对账单对应的已登记账户')
    expect(view.text()).toContain('请根据佐证材料确认覆盖开始日')
    expect(view.text()).toContain('请根据佐证材料确认覆盖结束日')
    await view.get('[data-import-resolve="coverage_start"]').trigger('click')
    expect(document.activeElement).toBe(view.get('#bank-import-csv-coverage_start input').element)
    await view.get('[data-import-resolve="source_id"]').trigger('click')
    expect(document.activeElement).toBe(view.get('#bank-import-csv-source').element)
    expect(view.find('#bank-import-csv-save-for-source').exists()).toBe(false)
    expect(confirmButton(view).disabled).toBe(false)

    reply(previewPath, 'POST', csvMissingReview)
    await click(view, 'dry-preview')
    expect(view.find(`[data-candidate-id="${rowId}"]`).exists()).toBe(true)
    expect(bodies(previewPath, 'POST')).toEqual([
      { expected_review_version: 1, mapping: mollieMapping },
      { expected_review_version: 1, mapping: mollieMapping },
    ])
    const confirmed = {
      preview: {
        ...csvMissingReview, review_version: 2,
        statements: [{ ...csvMissingReview.statements[0]!, csv: { ...csvGroup.csv, mapping_confirmed: true } }],
      },
      saved_mapping: null,
    } satisfies S['BankCsvConfirmationRead']
    reply(confirmPath, 'PUT', confirmed)
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')).toEqual([{ ...bodies(previewPath, 'POST')[0], save_for_source: false }])
    expect(view.text()).toContain('已确认供复核')
    expect(view.text()).toContain('待复核')
    expect(view.text()).toContain('请根据佐证材料确认覆盖结束日')
  })

  it('keeps dry-run source guidance disabled while accounts load or fail, and restores it after retry', async () => {
    const list = Promise.withResolvers<Response>()
    const view = await open(csvInspection, 'zh', pending, list.promise)
    reply(previewPath, 'POST', csvMissingReview)
    await click(view, 'dry-preview')
    const sourceAction = view.get<HTMLButtonElement>('[data-import-resolve="source_id"]')
    const coverageAction = view.get<HTMLButtonElement>('[data-import-resolve="coverage_start"]')
    const accountInput = view.get<HTMLInputElement>('#bank-import-csv-source').element
    expect(sourceAction.element.disabled).toBe(true)
    expect(accountInput.disabled).toBe(true)
    expect(coverageAction.element.disabled).toBe(false)

    list.resolve(new Response('{}', { status: 503 }))
    await flushPromises()
    expect(view.text()).toContain(zh.bankImport.sourcesFailed)
    expect(sourceAction.element.disabled).toBe(true)
    const retryButton = view.findAll<HTMLButtonElement>('button').find(item => item.text() === zh.common.retry)!
    expect(retryButton.element.disabled).toBe(false)
    const retry = Promise.withResolvers<Response>()
    fetchMock.mockImplementationOnce((url) => {
      expect(url).toBe(sourcesPath)
      return retry.promise
    })
    await retryButton.trigger('click')
    expect(sourceAction.element.disabled).toBe(true)
    await coverageAction.trigger('click')
    const coverageInput = view.get('#bank-import-csv-coverage_start input').element
    expect(document.activeElement).toBe(coverageInput)
    retry.resolve(new Response(JSON.stringify({ items: [source] } satisfies S['BankSourceListRead'])))
    await flushPromises()
    expect(document.activeElement).toBe(coverageInput)
    expect(sourceAction.element.disabled).toBe(false)
    expect(accountInput.disabled).toBe(false)
    await sourceAction.trigger('click')
    expect(document.activeElement).toBe(accountInput)
    const cancelButton = view.findAll('button').find(item => item.text() === zh.common.cancel)!
    await cancelButton.trigger('click')
    expect(document.activeElement).toBe(view.get('#bank-import-open-csv').element)
  })

  it('blocks a broken running balance, and requires a new dry run after changing the mapping', async () => {
    const view = await open()
    const invalid = {
      ...csvDryPreview,
      status: 'NEEDS_REVIEW',
      completeness: 'INCOMPLETE',
      statements: [{
        ...csvGroup, diagnostics: [brokenCsvChain],
        candidates: csvGroup.candidates.map(row => ({ ...row, balance_before: null })),
        csv: { ...csvGroup.csv, balance_check: 'MISMATCH' },
      }],
    } satisfies S['BankImportPreviewRead']
    await selectSource(view)
    await setCoverage(view)
    reply(previewPath, 'POST', invalid)
    await click(view, 'dry-preview')
    expect(view.text()).toContain('Running balance mismatch')
    expect(view.get('[data-diagnostic-code="BANK_CSV_BALANCE_CHAIN"]').text()).toContain('Row 2')
    expect(confirmButton(view).disabled).toBe(true)
    await click(view, 'confirm')
    expect(sent(confirmPath, 'PUT')).toHaveLength(0)

    setColumn(view, 'description', 'STATUS')
    await flushPromises()
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)
    await setCoverage(view, '2026-04-30', '2026-04-01')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
    expect(view.text()).toContain('The coverage end date must be on or after the start date.')
    await setCoverage(view)
    reply(previewPath, 'POST', {
      ...csvDryPreview,
      statements: [{ ...csvGroup, candidates: csvGroup.candidates.map(row => ({ ...row, balance_before: null })) }],
    })
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[1].mapping.columns.description).toBe('STATUS')
    expect(view.text()).toContain('Running balances match')
    expect(confirmButton(view).disabled).toBe(false)
  })

  it('lets the owner map an unsuggested file and leaves changes intact when the provider is unavailable', async () => {
    const inspection = { ...csvInspection, suggestion: null, ai_available: true }
    const view = await open(inspection)
    expect(view.text()).toContain('No mapping was detected.')
    expect(view.text()).toContain('the separator, and synthetic formatting examples')
    expect(view.text()).toContain(csvHeaders.join(', '))
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
    setColumn(view, 'amount', 'AMOUNT')
    setColumn(view, 'currency', 'CURRENCY')
    setColumn(view, 'booking_date', 'VALUE_DATE')
    setColumn(view, 'description', 'DESCRIPTION')
    reply(suggestPath, 'POST', { status: 'UNAVAILABLE', mapping: null } satisfies S['BankCsvSuggestionRead'])
    await click(view, 'ask-model')
    expect(view.text()).toContain('AI suggestions are currently unavailable.')
    expect(view.find('#bank-import-csv-use-model').exists()).toBe(false)

    const suggested = {
      status: 'SUGGESTED',
      mapping: { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'STATUS' } },
    } satisfies S['BankCsvSuggestionRead']
    reply(suggestPath, 'POST', suggested)
    await click(view, 'ask-model')
    expect(view.text()).toContain('A suggestion is available.')
    expect(sent(confirmPath, 'PUT')).toHaveLength(0)
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[0].mapping.columns.description).toBe('DESCRIPTION')

    await click(view, 'use-model')
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)
    setColumn(view, 'description', 'PAYMENT_TYPE')
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    expect(bodies(suggestPath, 'POST')).toEqual([
      { expected_review_version: 1, delimiter: ';' }, { expected_review_version: 1, delimiter: ';' },
    ])
    expect(bodies(previewPath, 'POST')[1].mapping.columns.description).toBe('PAYMENT_TYPE')
  })

  it('retries the requested separator after a header read fails without replacing the edited draft', async () => {
    const view = await open()
    await setCoverage(view)
    setColumn(view, 'description', 'STATUS')
    const pipeInspection = `${inspectionPath}?delimiter=%7C`
    const wrongFormat = { detail: { code: 'BANK_CSV_FORMAT', diagnostics: [] } } satisfies S['BankCsvErrorResponse']
    reply(pipeInspection, 'GET', wrongFormat, 400)
    setSelect(view, 'bank-import-csv-delimiter', '|')
    await flushPromises()
    expect(view.text()).toContain('This file is unavailable as CSV.')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
    reply(pipeInspection, 'GET', { ...csvInspection, delimiter: '|', suggestion: null })
    const retry = view.findAll('button').find(control => control.text() === 'Read CSV headers again')
    expect(retry).toBeDefined()
    await retry!.trigger('click')
    await flushPromises()
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[0]).toMatchObject({
      mapping: { delimiter: '|', columns: { description: 'STATUS' } }, coverage_start: '2026-04-01',
    })
  })

  it('reuses an approved mapping for the chosen account and requires an explicit recovery from a stale mapping', async () => {
    const view = await open()
    await selectSource(view, savedCsvMapping)
    await setCoverage(view)
    await click(view, 'use-saved')
    expect(view.text()).toContain('Approved mapping selected')
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    const conflict = {
      detail: { code: 'BANK_CSV_MAPPING_VERSION_CONFLICT', current_mapping_version: 2 },
    } satisfies S['BankCsvConflictResponse']
    reply(confirmPath, 'PUT', conflict, 409)
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')[0]).toMatchObject({ save_for_source: false, expected_mapping_version: 1 })
    expect(view.text()).toContain('The approved mapping changed to version 2.')
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)

    const updatedMapping: S['BankCsvMappingRead'] = {
      ...savedCsvMapping, version: 2,
      mapping: { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'STATUS' } },
    }
    reply(savedPath, 'GET', updatedMapping)
    await click(view, 'refresh-mapping')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_end.n-date-picker input').element.value).toBe('2026-04-30')
    expect(view.text()).toContain('Version 2')
    expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('STATUS')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)

    await click(view, 'keep-latest-mapping')
    reply(previewPath, 'POST', csvDryPreview)
    await click(view, 'dry-preview')
    reply(confirmPath, 'PUT', csvConfirmed(2, updatedMapping))
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')[1]).toMatchObject({
      save_for_source: false, expected_mapping_version: 2, mapping: updatedMapping.mapping,
    })
    expect(view.text()).toContain('Version 2')
  })

  it('shows the latest reviewed context and mapping after another tab fills an untouched form', async () => {
    const view = await open()
    const stale = {
      detail: { code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'READY' },
    } satisfies S['BankCsvConflictResponse']
    reply(previewPath, 'POST', stale, 409)
    await click(view, 'dry-preview')
    const latest = csvConfirmed(3, null).preview
    const statement = latest.statements[0]!
    const latestMapping = { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'STATUS' } }
    statement.csv = { ...csvGroup.csv, mapping_confirmed: true, mapping: latestMapping }
    reply(`${importPath}/preview`, 'GET', latest)
    reply(savedPath, 'GET', noSavedCsvMapping)
    await click(view, 'refresh-review')
    expect(getSelect(view, 'bank-import-csv-source-select').props('value')).toBe(sourceId)
    expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('STATUS')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_start.n-date-picker input').element.value).toBe('2026-04-01')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_end.n-date-picker input').element.value).toBe('2026-04-30')
    expect(view.find('#bank-import-csv-reapply-draft-mapping').exists()).toBe(false)
    reply(previewPath, 'POST', latest)
    await click(view, 'dry-preview')
    reply(confirmPath, 'PUT', { preview: { ...latest, review_version: 4 }, saved_mapping: null })
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')).toEqual([
      { expected_review_version: 3, save_for_source: false, mapping: latestMapping },
    ])
  })

  it('requires a choice for each colliding source, date and mapping while preserving other edits', async () => {
    const baseline = csvConfirmed().preview
    const view = await open({ ...csvInspection, review_version: 2 }, 'en', baseline)
    reply(`${sourcesPath}/${draftSource.id}/csv-mapping`, 'GET', { ...noSavedCsvMapping, source_id: draftSource.id })
    setSelect(view, 'bank-import-csv-source-select', draftSource.id)
    await setCoverage(view, '2026-04-02', '2026-04-28')
    setColumn(view, 'description', 'PAYMENT_TYPE')
    const stale = {
      detail: { code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'READY' },
    } satisfies S['BankCsvConflictResponse']
    reply(previewPath, 'POST', stale, 409)
    await click(view, 'dry-preview')
    const latest = csvConfirmed(3, null).preview
    const statement = latest.statements[0]!
    statement.source_id = reviewedSource.id
    statement.coverage_start = '2026-04-03'
    statement.csv = {
      ...csvGroup.csv, mapping_confirmed: true,
      mapping: { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'STATUS' } },
    }
    reply(`${importPath}/preview`, 'GET', latest)
    reply(`${sourcesPath}/${reviewedSource.id}/csv-mapping`, 'GET', { ...noSavedCsvMapping, source_id: reviewedSource.id })
    await click(view, 'refresh-review')
    expect(getSelect(view, 'bank-import-csv-source-select').props('value')).toBe(reviewedSource.id)
    expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('STATUS')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_start.n-date-picker input').element.value).toBe('2026-04-03')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_end.n-date-picker input').element.value).toBe('2026-04-28')
    expect(view.find('#bank-import-csv-keep-latest-coverage_end').exists()).toBe(false)
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
    await click(view, 'keep-latest-source_id')
    await click(view, 'keep-latest-coverage_start')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
    await click(view, 'reapply-draft-mapping')
    reply(previewPath, 'POST', latest)
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[1]).toEqual({
      expected_review_version: 3, coverage_end: '2026-04-28',
      mapping: { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'PAYMENT_TYPE' } },
    })
  })

  it.each([
    { outcome: 'retains a conflicting draft', serverUsesDraft: false },
    { outcome: 'clears a conflict when the latest server mapping matches the draft', serverUsesDraft: true },
  ])('$outcome after two consecutive review refreshes', async ({ serverUsesDraft }) => {
    const view = await open({ ...csvInspection, review_version: 2 }, 'en', csvConfirmed(2, null).preview)
    const draftMapping = {
      ...mollieMapping, delimiter: '|' as const, columns: { ...mollieMapping.columns, description: 'PAYMENT_TYPE' },
    }
    const reviewedMapping = { ...mollieMapping, columns: { ...mollieMapping.columns, description: 'STATUS' } }
    const draftHeadersPath = `${inspectionPath}?delimiter=%7C`
    setColumn(view, 'description', 'PAYMENT_TYPE')
    reply(draftHeadersPath, 'GET', { ...csvInspection, delimiter: '|', review_version: 2 })
    setSelect(view, 'bank-import-csv-delimiter', '|')
    await flushPromises()
    const stale = {
      detail: { code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'READY' },
    } satisfies S['BankCsvConflictResponse']
    reply(previewPath, 'POST', stale, 409)
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')).toEqual([{ expected_review_version: 2, mapping: draftMapping }])
    expect(document.activeElement).toBe(view.get('#bank-import-csv-editor').element)

    const third = csvConfirmed(3, null).preview
    const reviewed = third.statements[0]!
    reviewed.csv = { ...csvGroup.csv, mapping_confirmed: true, mapping: reviewedMapping }
    reply(`${importPath}/preview`, 'GET', third)
    reply(`${inspectionPath}?delimiter=%3B`, 'GET', { ...csvInspection, review_version: 4 })
    await click(view, 'refresh-review')
    expect(view.text()).toContain('The server reported review version 4.')
    expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('STATUS')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-reapply-draft-mapping').element.disabled).toBe(true)

    const latest = {
      ...third, review_version: 4, statements: [{
        ...reviewed, coverage_end: '2026-05-01',
        csv: { ...reviewed.csv, mapping: serverUsesDraft ? draftMapping : reviewedMapping },
      }],
    } satisfies S['BankImportPreviewRead']
    reply(`${importPath}/preview`, 'GET', latest)
    if (serverUsesDraft) {
      reply(draftHeadersPath, 'GET', { ...csvInspection, delimiter: '|', review_version: 4 })
    }
    await click(view, 'refresh-review')
    expect(view.find('#bank-import-csv-refresh-review').exists()).toBe(false)
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_end.n-date-picker input').element.value).toBe('2026-05-01')
    if (serverUsesDraft) {
      expect(view.find('#bank-import-csv-reapply-draft-mapping').exists()).toBe(false)
    } else {
      expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('STATUS')
      expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)
      reply(draftHeadersPath, 'GET', { ...csvInspection, delimiter: '|', review_version: 4 })
      await click(view, 'reapply-draft-mapping')
    }
    expect(getSelect(view, 'bank-import-csv-column-select-description').props('value')).toBe('PAYMENT_TYPE')
    expect(view.find('#bank-import-csv-confirm').exists()).toBe(false)
    expect(sent(previewPath, 'POST')).toHaveLength(1)
    expect(sent(confirmPath, 'PUT')).toHaveLength(0)

    reply(previewPath, 'POST', { ...csvDryPreview, review_version: 4 })
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[1]).toEqual({ expected_review_version: 4, mapping: draftMapping })
    expect(document.activeElement).toBe(view.get('.csv-editor h3[tabindex="-1"]').element)
    expect(confirmButton(view).disabled).toBe(false)
  })

  it('recovers from review conflicts and server validation while retaining the draft', async () => {
    const view = await open()
    await setCoverage(view)
    setColumn(view, 'description', 'STATUS')
    const stale = {
      detail: { code: 'BANK_IMPORT_VERSION_CONFLICT', current_review_version: 3, status: 'READY' },
    } satisfies S['BankCsvConflictResponse']
    reply(previewPath, 'POST', stale, 409)
    await click(view, 'dry-preview')
    expect(view.text()).toContain('The server reported review version 3.')
    expect(view.get<HTMLButtonElement>('#bank-import-csv-dry-preview').element.disabled).toBe(true)

    const latest = { ...pending, status: 'READY', review_version: 3 } satisfies S['BankImportPreviewRead']
    reply(`${importPath}/preview`, 'GET', latest)
    await click(view, 'refresh-review')
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_start.n-date-picker input').element.value).toBe('2026-04-01')
    reply(previewPath, 'POST', { ...csvDryPreview, review_version: 3 })
    await click(view, 'dry-preview')
    expect(bodies(previewPath, 'POST')[1]).toMatchObject({
      expected_review_version: 3, mapping: { columns: { description: 'STATUS' } },
    })
    const invalid = {
      detail: {
        code: 'BANK_CSV_MAPPING_INVALID',
        diagnostics: [brokenCsvChain],
      },
    } satisfies S['BankCsvErrorResponse']
    reply(confirmPath, 'PUT', invalid, 400)
    await click(view, 'confirm')
    expect(view.text()).toContain('The CSV interpretation has errors.')
    expect(view.get('[data-diagnostic-code="BANK_CSV_BALANCE_CHAIN"]').text()).toContain('Row 2')
    expect(confirmButton(view).disabled).toBe(true)
    expect(view.get<HTMLInputElement>('#bank-import-csv-coverage_start.n-date-picker input').element.value).toBe('2026-04-01')
    setColumn(view, 'description', 'DESCRIPTION')
    reply(previewPath, 'POST', { ...csvDryPreview, review_version: 3 })
    await click(view, 'dry-preview')
    reply(confirmPath, 'PUT', csvConfirmed(4, null))
    await click(view, 'confirm')
    expect(bodies(confirmPath, 'PUT')[1]).toMatchObject({
      expected_review_version: 3, save_for_source: false, mapping: mollieMapping,
    })
    expect(view.text()).toContain('Confirmed for review')
  })
})
