import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BankImportPreview from '../../src/views/bank/BankImportPreview.vue'
import PdfPreviewDialog from '../../src/components/PdfPreviewDialog.vue'
import { batchPreview, quietSourceId, quietStatementId } from '../fixtures/bankCamt'
import { csvConfirmed } from '../fixtures/bankCsv'
import { importId, rowId, sourceId, statementId } from '../fixtures/bankImport'
import { annualPage, pdfPreview } from '../fixtures/bankPdf'
import { closedBookConflict } from '../fixtures/closedBookConflict'

type S = components['schemas']
const path = `/api/v1/bank/imports/${importId}`
const ledgerPath = '/api/v1/bank/entries'
const confirmationId = '2134ce6d-b93b-45e3-b85f-e6369b7568ca'
const otherRowId = 'b923d5af-a45d-4c87-8a70-5a626ff44e50'
const quarterlyRowId = 'fd601758-1891-4220-a587-0df80636a78b'
const csvImportId = 'dc594877-fb08-4afa-8a89-2d8361d32820'
const pdfImportId = '1c2b9d7e-f390-4666-8759-f49162302ee1'
const entryId = '3556d4ef-9060-4dbe-8d2f-7a56b338ab3b'
const otherEntryId = '88914f90-ae79-4692-9927-ad784efcf748'
const openEffect = { years: [], evidence_only: false }

const accountA: S['BankSourceRead'] = {
  id: sourceId, label: 'Test account A', iban: batchPreview.statements[0]!.account_identifier!,
  currency: 'EUR', opening: null, replaces_source_id: null,
}
const accountB: S['BankSourceRead'] = {
  ...accountA, id: quietSourceId, label: 'Test account B', iban: batchPreview.statements[1]!.account_identifier!,
}
const groupA: S['BankPostingGroup'] = {
  statement_id: statementId, source_id: sourceId, account_identifier: accountA.iban, currency: 'EUR',
  coverage_start: '2026-01-01', coverage_end: '2026-01-31', opening_balance: '-20.00',
  closing_balance: '80.00', booked_movement: '100.00', state: 'VERIFIED',
  entry_count: 1, new_entries: 1, linked_entries: 0, issues: [], overlaps: [],
}
const groupB: S['BankPostingGroup'] = {
  ...groupA, statement_id: quietStatementId, source_id: quietSourceId, account_identifier: accountB.iban,
  coverage_start: '2026-02-01', coverage_end: '2026-02-28', opening_balance: '-15.00', closing_balance: '-15.00',
  booked_movement: '0.00', entry_count: 0, new_entries: 0,
}
const openingDateConflict: S['BankPostingIssue'] = {
  code: 'ACCOUNT_OPENING_DATE_CONFLICT',
  message: 'Server detail for the opening date conflict',
  account_opened_on: '2026-02-13',
  expected_balance: null,
  reported_balance: null,
}
const observed: S['BankPostingObservation'] = {
  import_id: importId, review_version: 2, statement_id: statementId, candidate_id: rowId,
  filename: 'invented.xml', format: 'CAMT', location: { kind: 'XML', xml_path: '/Stmt/Ntry[1]' },
  amount: '100.00', booking_date: '2026-01-03', value_date: '2026-01-02', transaction_date: '2025-12-31',
  balance_before: '-20.00', balance_after: '80.00', description: 'Invented test movement', reference: 'DEMO',
}
const csv: S['BankPostingObservation'] = {
  ...observed, import_id: csvImportId, candidate_id: otherRowId, filename: 'invented.csv',
  format: 'CSV', location: { kind: 'ROW', row: 9 }, reference: 'CSV-DEMO',
}
const pdf: S['BankPostingObservation'] = {
  ...csv, import_id: pdfImportId, filename: 'invented.pdf', format: 'PDF',
  location: { kind: 'PAGE', page: 4, row: 2 }, booking_date: null, value_date: null, reference: null,
}
const row: S['BankPostingOverlap'] = {
  incoming: observed, can_keep_both: true, matches: [{ entry_id: entryId, can_link: true, observations: [csv, pdf] }],
}
const otherRow: S['BankPostingOverlap'] = {
  ...row, incoming: { ...observed, candidate_id: otherRowId, location: { kind: 'XML', xml_path: '/Stmt/Ntry[2]' } },
}

function plan(groups: S['BankPostingGroup'][], state: S['BankPostingPlan']['state'] = 'READY', review_version = 2): S['BankPostingPlan'] {
  return { import_id: importId, review_version, status: 'READY', state, groups, issues: [], confirmation: null }
}

function overlapPlan(overlaps = [row], version = 2) {
  return plan([{ ...groupA, state: 'REVIEW_REQUIRED', overlaps }], 'REVIEW_REQUIRED', version)
}

const fetchMock = vi.fn<typeof fetch>()
let snapshot: S['BankImportPreviewRead']
let checks: S['BankPostingPlan']
let submit: () => Response
let revise: () => Response
let readPlan: () => Response
let checkPlan: () => Response
let wrapper: VueWrapper | undefined

function response(data: object, status = 200) {
  return new Response(JSON.stringify(data), { status })
}

function postedBodies(): S['BankPostingRequest'][] {
  return fetchMock.mock.calls.filter(([url]) => url === `${path}/confirm`)
    .map(([, init]) => JSON.parse(init?.body as string))
}

function checkedBodies(): S['BankPostingReviewRequest'][] {
  return fetchMock.mock.calls.filter(([url, init]) => url === `${path}/confirmation-plan` && init?.method === 'POST')
    .map(([, init]) => JSON.parse(init?.body as string))
}

function finish(
  new_entries = 1, linked_entries = 0, evidence_years: number[] = [], evidenceMatches: S['BankPostingEvidenceMatch'][] = [],
) {
  const result: S['BankPostingResult'] = {
    confirmation_id: confirmationId, import_id: importId, review_version: checks.review_version,
    confirmed_at: '2026-04-01T12:00:00Z', new_entries, linked_entries, evidence_years,
    groups: checks.groups.map(group => ({
      statement_id: group.statement_id, source_id: group.source_id!, coverage_start: group.coverage_start!,
      coverage_end: group.coverage_end!, opening_balance: group.opening_balance!, closing_balance: group.closing_balance!,
      new_entries: group.new_entries, linked_entries: group.linked_entries,
      evidence_matches: evidenceMatches.filter(match => match.observation.statement_id === group.statement_id),
    })),
  }
  checks = { ...checks, status: 'CONFIRMED', state: 'CONFIRMED', confirmation: result }
  snapshot = { ...snapshot, status: 'CONFIRMED' }
  return response(result)
}

function conflict(code: S['BankPostingConflictDetail']['code'], latest: S['BankPostingPlan']) {
  checks = latest
  snapshot = { ...snapshot, review_version: latest.review_version, status: latest.status }
  return response({ detail: { code, current_review_version: latest.review_version, plan: latest } } satisfies S['BankPostingConflictResponse'], 409)
}

async function open(locale = 'en') {
  wrapper = mount(BankImportPreview, {
    props: { id: importId },
    attachTo: document.body,
    global: {
      plugins: [createI18n({ legacy: false, locale, messages: { en, zh } })],
      stubs: { RouterLink: RouterLinkStub, PdfPreviewDialog: true },
    },
  })
  await flushPromises()
  return wrapper
}

function confirm(view: VueWrapper) {
  return view.get<HTMLButtonElement>('#bank-import-confirm-file')
}

async function checkDecisions(view: VueWrapper) {
  const check = view.get<HTMLButtonElement>('#bank-import-check-decisions')
  expect(check.element.disabled).toBe(false)
  await check.trigger('click')
  await flushPromises()
}

function button(view: VueWrapper, label: string) {
  const match = view.findAll('button').find(candidate => candidate.text() === label)
  expect(match).toBeDefined()
  return match!
}

function overlap(view: VueWrapper, id = rowId) {
  return view.get(`[data-overlap-id="${id}"]`)
}

function choice(view: VueWrapper, value: string, id = rowId) {
  return overlap(view, id).get<HTMLInputElement>(`input[value="${value}"]`)
}

function reason(view: VueWrapper, id = rowId) {
  return view.get<HTMLTextAreaElement>(`#posting-reason-${id}`)
}

beforeEach(() => {
  snapshot = structuredClone(batchPreview)
  checks = plan([groupA])
  submit = () => { throw new Error('Unexpected submission') }
  revise = () => { throw new Error('Unexpected revision') }
  readPlan = () => response(checks)
  checkPlan = () => response({
    ...checks, state: 'READY',
    groups: checks.groups.map(group => ({ ...group, state: 'VERIFIED', overlaps: [], issues: [] })),
  })
  fetchMock.mockReset()
  fetchMock.mockImplementation(async (url, init) => {
    expect(init?.credentials).toBe('include')
    switch (url) {
      case '/api/v1/bank/sources':
        return response({ items: [accountA, accountB] } satisfies S['BankSourceListRead'])
      case `${path}/preview`: return response(snapshot)
      case `${path}/confirmation-plan`: return init?.method === 'POST' ? checkPlan() : readPlan()
      case `${path}/confirm`:
        expect(init?.method).toBe('POST')
        return submit()
      case `${path}/review`:
        expect(init?.method).toBe('PATCH')
        return revise()
      case ledgerPath:
        return response({
          sources: [accountA, accountB], entries: [],
          balances: [{
            source_id: sourceId, currency: 'EUR', balance: '80.00', balance_as_of: '2026-01-31',
            verification_state: 'VERIFIED', coverage_start: '2026-01-01', coverage_end: '2026-01-31',
          }],
        } satisfies S['BankLedgerRead'])
      default: throw new Error('Unexpected URL: ' + String(url))
    }
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('Whole-file bank confirmation', () => {
  it('posts a typed plan, refreshes the ledger and reopens the durable result', async () => {
    snapshot.statements = [snapshot.statements[0]!]
    submit = () => finish()
    const view = await open()
    expect(confirm(view).text()).toBe('Confirm whole file')
    expect(confirm(view).element.disabled).toBe(false)
    expect(view.text()).toContain('Balance and coverage verified')
    expect(view.text()).toContain('100.00 EUR')

    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{ expected_review_version: 2, decisions: [], expected_evidence: openEffect }])
    expect(view.get('#bank-posting-result').text()).toBe('Whole file confirmed')
    expect(document.activeElement?.id).toBe('bank-posting-result')
    expect(view.text()).toContain(confirmationId)
    expect(view.text()).toContain('Current verified ledger balance')
    expect(fetchMock.mock.calls.filter(([url]) => url === `${path}/confirmation-plan`)).toHaveLength(2)
    expect(fetchMock.mock.calls.filter(([url]) => url === ledgerPath)).toHaveLength(1)
    expect(view.find('#bank-import-confirm-file').exists()).toBe(false)

    view.unmount()
    const reopened = await open()
    expect(reopened.text()).toContain(confirmationId)
    expect(reopened.text()).toContain('New entries 1 · Linked entries 0')
    expect(postedBodies()).toHaveLength(1)
  })

  it('confirms an explicitly verified empty period with its exact zero movement', async () => {
    snapshot.statements = [snapshot.statements[1]!]
    checks = plan([groupB])
    submit = () => finish(0)
    const view = await open('zh')
    expect(view.text()).toContain('覆盖期间已核对，期间内无入账流水。')
    expect(view.text()).toContain('0.00 EUR')
    expect(confirm(view).element.disabled).toBe(false)

    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{ expected_review_version: 2, decisions: [], expected_evidence: openEffect }])
    expect(view.text()).toContain('整份文件已确认')
    expect(view.text()).toContain('新增 0 笔 · 关联 0 笔')
  })

  it('keeps every account in review when a closed year blocks the confirmation plan', async () => {
    const closed = { ...groupA, new_entries: 0, linked_entries: 1 }
    const openYear = { ...groupB, coverage_start: '2027-01-01', coverage_end: '2027-01-31' }
    checks = {
      ...plan([closed, openYear], 'BLOCKED'),
      closed_year_conflict: closedBookConflict.detail,
      evidence_years: [],
    }
    const view = await open('zh')
    const alert = view.get('[data-book-year-conflict]')
    expect(alert.text()).toContain('此变更涉及已关账的 2025和2026 年')
    expect(alert.getComponent(RouterLinkStub).props('to')).toEqual({
      name: 'report-book-year-preview', params: { year: 2027 },
    })
    expect(alert.get('a').attributes('target')).toBe('_blank')
    expect(view.findAll('.posting-group')).toHaveLength(2)
    expect(view.find('#bank-import-evidence-reason').exists()).toBe(false)
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toEqual([])
  })

  it('retains the evidence reason after a closed-year race and links the durable result after a whole-file retry', async () => {
    const closed = { ...groupA, new_entries: 0, linked_entries: 1 }
    const openYear = { ...groupB, coverage_start: '2027-01-01', coverage_end: '2027-01-31' }
    const eligible = { ...plan([closed, openYear]), evidence_years: [2025, 2026], evidence_only: false }
    checks = eligible
    const view = await open()
    const input = view.get<HTMLTextAreaElement>('#bank-import-evidence-reason')
    const text = ' Both account originals agree with the recorded facts. '
    expect(view.get('#bank-import-evidence-eligibility').text()).toContain('2025 and 2026')
    expect(view.get('#bank-import-evidence-eligibility').text()).toContain('posts the open periods')
    expect(confirm(view).text()).toBe('Confirm whole file and add evidence')
    expect(confirm(view).element.disabled).toBe(true)
    await input.setValue('   ')
    expect(confirm(view).element.disabled).toBe(true)
    await input.setValue(text)
    expect(confirm(view).element.disabled).toBe(false)
    expect(view.findAll('#bank-import-confirm-file')).toHaveLength(1)

    submit = () => response(closedBookConflict, 409)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(view.get('[data-book-year-conflict]').text()).toContain('closed book years 2025 and 2026')
    expect(input.element.value).toBe(text)
    expect(confirm(view).element.disabled).toBe(true)
    expect(view.find('#bank-posting-result').exists()).toBe(false)

    checks = { ...eligible, state: 'BLOCKED', evidence_years: [], closed_year_conflict: closedBookConflict.detail }
    await view.get('#bank-import-refresh-plan').trigger('click')
    await flushPromises()
    expect(confirm(view).element.disabled).toBe(true)
    expect(input.element.value).toBe(text)

    checks = eligible
    await view.get('#bank-import-refresh-plan').trigger('click')
    await flushPromises()
    expect(view.find('[data-book-year-conflict]').exists()).toBe(false)
    expect(input.element.value).toBe(text)
    submit = () => finish(0, 1, [2025, 2026], [{
      observation: observed, entry_id: entryId, evidence_years: [2026], action: 'MATCH', reason: null,
    }])
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual(Array(2).fill({
      expected_review_version: 2, decisions: [], evidence_reason: text.trim(),
      expected_evidence: { years: [2025, 2026], evidence_only: false },
    }))
    expect(view.get('#bank-posting-evidence-result').text()).toBe('Bank evidence added to closed books')
    const evidenceRoute = { name: 'report-book-year-versions', params: { year: 2026 } }
    expect(view.get('a.n-button[data-bank-evidence-year="2026"]').exists()).toBe(true)
    expect(view.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toContainEqual(evidenceRoute)
    expect(view.find('#bank-import-evidence-reason').exists()).toBe(false)

    view.unmount()
    const reopened = await open()
    expect(reopened.text()).toContain(confirmationId)
    expect(reopened.get(`[data-bank-evidence-match="${rowId}"]`).text()).toContain('Automatically matched')
    expect(reopened.get('a.n-button[data-bank-evidence-year="2026"]').exists()).toBe(true)
    expect(reopened.findAllComponents(RouterLinkStub).map(link => link.props('to'))).toContainEqual(evidenceRoute)
    expect(reopened.find('#bank-import-confirm-file').exists()).toBe(false)
    expect(postedBodies()).toHaveLength(2)
  })

  it('checks a manual choice before showing the closed-year effect and reloads the matched evidence row', async () => {
    checks = overlapPlan()
    const verified = {
      ...plan([{ ...groupA, new_entries: 0, linked_entries: 1 }]), evidence_years: [2026], evidence_only: true,
    }
    checkPlan = () => response(verified)
    const view = await open()
    const choices = overlap(view).get('[role="radiogroup"]')
    const evidence = overlap(view).get('.posting-evidence')
    expect(choices.findAll<HTMLInputElement>('input[type="radio"]').map(input => input.element.value))
      .toEqual([entryId, 'KEEP_BOTH'])
    expect(evidence.find('input[type="radio"]').exists()).toBe(false)
    expect(choices.element.compareDocumentPosition(evidence.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    await choice(view, entryId).setValue(true)
    await reason(view).setValue('The bank description changed on export')
    expect(view.find('#bank-import-evidence-eligibility').exists()).toBe(false)
    expect(confirm(view).element.disabled).toBe(true)
    await checkDecisions(view)
    expect(view.get('#bank-import-evidence-eligibility').text()).toContain('only adds evidence for the closed books for 2026')
    expect(confirm(view).element.disabled).toBe(true)
    await reason(view).setValue('The amounts and dates on both originals agree')
    expect(view.find('#bank-import-evidence-eligibility').exists()).toBe(false)
    await checkDecisions(view)
    const decisions = [{
      action: 'LINK_EXISTING', candidate_id: rowId, entry_id: entryId,
      reason: 'The amounts and dates on both originals agree',
    }] as const
    expect(checkedBodies()[1]).toEqual({ expected_review_version: 2, decisions })
    await view.get('#bank-import-evidence-reason').setValue('Independent copy for the 2026 close')
    submit = () => finish(0, 1, [2026], [{
      observation: observed, entry_id: entryId, action: 'LINK_EXISTING',
      reason: decisions[0].reason, evidence_years: [2026],
    }])
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{
      expected_review_version: 2, decisions, expected_evidence: { years: [2026], evidence_only: true },
      evidence_reason: 'Independent copy for the 2026 close',
    }])
    view.unmount()
    const reopened = await open()
    const match = reopened.get(`[data-bank-evidence-match="${rowId}"]`)
    expect(match.text()).toContain('/Stmt/Ntry[1]')
    expect(match.text()).toContain('Manually matched')
    expect(match.text()).toContain(decisions[0].reason)
    expect(match.getComponent(RouterLinkStub).props('to')).toEqual({
      name: 'bank-ledger', query: { entry: entryId, account: sourceId },
    })
  })

  it('keeps an unsafe manual choice from being offered as evidence', async () => {
    checks = overlapPlan()
    checkPlan = () => response({
      ...plan([groupA], 'BLOCKED'), closed_year_conflict: closedBookConflict.detail, evidence_years: [],
    })
    const view = await open()
    await choice(view, 'KEEP_BOTH').setValue(true)
    await reason(view).setValue('I thought these were separate transactions')
    await checkDecisions(view)
    expect(view.find('[data-book-year-conflict]').exists()).toBe(true)
    expect(view.find('#bank-import-evidence-reason').exists()).toBe(false)
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toEqual([])
    expect(reason(view).element.value).toBe('I thought these were separate transactions')
  })

  it('refreshes changed closed years and requires a reason before an open-file submit can be retried', async () => {
    const closedPlan = { ...plan([groupA]), evidence_only: true, evidence_years: [2026] }
    const view = await open()
    submit = () => conflict('BANK_IMPORT_EFFECT_CONFLICT', closedPlan)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('The file’s effect on closed books has changed.')
    expect(view.get('#bank-import-evidence-eligibility').text()).toContain('2026')
    expect(confirm(view).element.disabled).toBe(true)
    await view.get('#bank-import-evidence-reason').setValue('Reviewed the closed account statement')
    submit = () => finish(0, 1, [2026])
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([
      { expected_review_version: 2, decisions: [], expected_evidence: openEffect },
      {
        expected_review_version: 2, decisions: [], expected_evidence: { years: [2026], evidence_only: true },
        evidence_reason: 'Reviewed the closed account statement',
      },
    ])
    expect(view.get('#bank-posting-evidence-result').text()).toContain('Bank evidence added to closed books')
  })

  it.each([
    csvConfirmed().preview,
    { ...pdfPreview([annualPage], 1), status: 'READY' as const, review_version: 2, completeness: 'COMPLETE' as const },
  ])('uses the same whole-file action for $file.format once ready', async filePreview => {
    snapshot = filePreview
    submit = () => finish()
    const view = await open()
    expect(confirm(view).element.disabled).toBe(false)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{ expected_review_version: 2, decisions: [], expected_evidence: openEffect }])
    expect(view.get('#bank-posting-result').text()).toBe('Whole file confirmed')
  })

  it('blocks both groups when B is discrepant, then confirms both once after revising B', async () => {
    const blocked: S['BankPostingGroup'] = {
      ...groupB, state: 'BLOCKED', closing_balance: '-14.00',
      issues: [{ code: 'BALANCE_CHAIN_CONFLICT', message: 'Discrepancy', expected_balance: '-15.00', reported_balance: '-14.00' }],
    }
    snapshot.statements[1]!.closing_balance = blocked.closing_balance
    checks = plan([groupA, blocked], 'BLOCKED')
    const view = await open()
    const groups = view.findAll('.posting-group')
    expect(groups[0]!.text()).toContain('Balance and coverage verified')
    expect(groups[1]!.text()).toContain('Blocked')
    expect(groups[1]!.text()).toContain('The balances disagree with the verified account history.')
    expect(groups[1]!.text()).toContain('Expected balance-15.00 EUR')
    expect(groups[1]!.text()).toContain('Reported balance-14.00 EUR')
    expect(groups[1]!.find('.posting-issues time').exists()).toBe(false)
    expect(groups[1]!.findComponent(RouterLinkStub).exists()).toBe(false)
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toHaveLength(0)

    await groups[1]!.get('button').trigger('click')
    await view.get('#bank-import-field-closing_balance').setValue('-15.00')
    await view.get('#bank-import-reason').setValue('Corrected from the original')
    revise = () => {
      snapshot = { ...snapshot, review_version: 3 }
      snapshot.statements[1]!.closing_balance = '-15.00'
      checks = plan([groupA, groupB], 'READY', 3)
      return response(snapshot)
    }
    submit = () => finish()
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.findAll('.posting-group').every(group => group.text().includes('Balance and coverage verified'))).toBe(true)
    expect(confirm(view).element.disabled).toBe(false)
    await confirm(view).trigger('click')
    await flushPromises()

    expect(postedBodies()).toEqual([{ expected_review_version: 3, decisions: [], expected_evidence: openEffect }])
    expect(view.findAll('.posting-group h4').map(group => group.text())).toEqual([
      'Test account A · ' + accountA.iban, 'Test account B · ' + accountB.iban,
    ])
  })

  it.each([
    {
      locale: 'en', explanation: 'The statement period starts before the confirmed account opening date.',
      dateLabel: 'Bank account opened', accountLink: 'Review account opening', reviseLabel: 'Revise statement details',
      refreshLabel: 'Refresh confirmation checks',
    },
    {
      locale: 'zh', explanation: '对账单期间的起始日早于已确认的开户日期。',
      dateLabel: '银行账户开户日期', accountLink: '复核账户开户信息', reviseLabel: '修订对账单信息',
      refreshLabel: '刷新确认核对结果',
    },
  ])('explains an account opening date conflict from both confirmation responses ($locale)', async ({
    locale, explanation, dateLabel, accountLink, reviseLabel, refreshLabel,
  }) => {
    checks = plan([groupA, groupB])
    const view = await open(locale)
    const blocked: S['BankPostingGroup'] = { ...groupB, state: 'BLOCKED', issues: [openingDateConflict] }
    submit = () => conflict('BANK_IMPORT_POSTING_BLOCKED', plan([groupA, blocked], 'BLOCKED'))
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{ expected_review_version: 2, decisions: [], expected_evidence: openEffect }])
    expect(confirm(view).element.disabled).toBe(true)

    const issue = () => view.findAll('.posting-group')[1]!.get('.posting-issues li')
    expect(issue().text()).toContain(explanation)
    expect(issue().text()).toContain(dateLabel)
    expect(issue().text()).not.toContain(openingDateConflict.message)
    expect(issue().get('time[datetime="2026-02-13"]').text()).toBe('2026-02-13')
    expect(view.findAllComponents(RouterLinkStub).find(link => link.text() === accountLink)?.props('to'))
      .toEqual({ name: 'bank-ledger', query: { account: quietSourceId } })
    expect(button(view, reviseLabel).element.disabled).toBe(false)

    await button(view, refreshLabel).trigger('click')
    await flushPromises()
    expect(fetchMock.mock.calls.filter(([url]) => url === `${path}/confirmation-plan`)).toHaveLength(2)
    expect(issue().get('time').text()).toBe('2026-02-13')
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toHaveLength(1)
  })

  it('keeps the opening conflict actionable when the optional issue date is null', async () => {
    checks = plan([groupA, {
      ...groupB, state: 'BLOCKED', issues: [{ ...openingDateConflict, account_opened_on: null }],
    }], 'BLOCKED')
    const view = await open()
    const issue = view.get('.posting-issues li')
    expect(issue.text()).toContain('The statement period starts before the confirmed account opening date.')
    expect(issue.find('time').exists()).toBe(false)
    expect(issue.text()).not.toContain(openingDateConflict.message)
    expect(view.findAllComponents(RouterLinkStub).find(link => link.text() === 'Review account opening')?.props('to'))
      .toEqual({ name: 'bank-ledger', query: { account: quietSourceId } })
    expect(confirm(view).element.disabled).toBe(true)
  })

  it.each([
    ['en', 'The statement includes coverage or bookings after the account’s last active day.',
      'Last active day (inclusive)', 'Review account closure'],
    ['zh', '对账单的覆盖期间或入账流水晚于账户最后存续日。', '最后存续日（含当日）', '复核账户注销信息'],
  ])('links a closure date conflict to the affected account and keeps the file blocked (%s)', async (
    locale, explanation, dateLabel, linkLabel,
  ) => {
    const conflictIssue: S['BankPostingIssue'] = {
      code: 'ACCOUNT_CLOSURE_DATE_CONFLICT', message: 'Unexpected untranslated server detail',
      account_closed_on: '2026-03-31',
    }
    checks = plan([groupA, {
      ...groupB, coverage_start: '2026-04-01', coverage_end: '2026-04-30', state: 'BLOCKED', issues: [conflictIssue],
    }], 'BLOCKED')
    const view = await open(locale)
    const issue = view.get('[data-posting-issue="ACCOUNT_CLOSURE_DATE_CONFLICT"]')
    expect(issue.text()).toContain(explanation)
    expect(issue.text()).toContain(dateLabel)
    expect(issue.text()).not.toContain(conflictIssue.message)
    expect(issue.get('time[datetime="2026-03-31"]').text()).toBe('2026-03-31')
    const link = issue.getComponent(RouterLinkStub)
    expect(link.text()).toBe(linkLabel)
    expect(link.props('to')).toEqual({ name: 'bank-ledger', query: { account: quietSourceId } })
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toEqual([])
  })

  it('shows XML, CSV and PDF evidence locations and submits two typed choices for equal amounts', async () => {
    checks = overlapPlan([row, otherRow])
    const view = await open()
    expect(overlap(view).text()).toContain('Uploaded evidence')
    expect(overlap(view).text()).toContain('Evidence already in the ledger')
    expect(overlap(view).text()).toContain('/Stmt/Ntry[1]')
    expect(overlap(view).text()).toContain('Row 9')
    expect(overlap(view).text()).toContain('Page 4, row 2')
    expect(overlap(view).text()).toContain('Booking date2026-01-03')
    expect(overlap(view).text()).toContain('Value date2026-01-02')
    expect(overlap(view).text()).toContain('Transaction date2025-12-31')
    expect(overlap(view).text()).toContain('Balance after80.00 EUR')
    await overlap(view).get('button[aria-label*="invented.pdf"]').trigger('click')
    const dialog = view.getComponent(PdfPreviewDialog)
    expect(dialog.props('page')).toBe(4)
    expect(dialog.props('src')).toBe(`/api/v1/bank/imports/${pdfImportId}/original`)

    await choice(view, entryId).setValue(true)
    await reason(view).setValue('  ')
    await choice(view, 'KEEP_BOTH', otherRowId).setValue(true)
    await reason(view, otherRowId).setValue('Separate receipt')
    expect(confirm(view).element.disabled).toBe(true)
    await reason(view).setValue(' The row and receipt agree ')
    await choice(view, entryId, otherRowId).setValue(true)
    expect(view.get('.posting-group [role="alert"]').text()).toContain('linked once per statement group')
    expect(confirm(view).element.disabled).toBe(true)
    await confirm(view).trigger('click')
    expect(postedBodies()).toHaveLength(0)
    await choice(view, 'KEEP_BOTH', otherRowId).setValue(true)

    await checkDecisions(view)
    submit = () => finish(1, 1)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{
      expected_review_version: 2, expected_evidence: openEffect, decisions: [
        { action: 'LINK_EXISTING', candidate_id: rowId, entry_id: entryId, reason: 'The row and receipt agree' },
        { action: 'KEEP_BOTH', candidate_id: otherRowId, reason: 'Separate receipt' },
      ],
    }])
  })

  it('links one candidate per statement group to the same entry on the same account', async () => {
    const date = '2026-11-03'
    const dates = { booking_date: date, value_date: date, transaction_date: date }
    const annualOverlap: S['BankPostingOverlap'] = {
      ...row, incoming: { ...observed, ...dates },
      matches: [{ entry_id: entryId, can_link: true, observations: [{ ...csv, ...dates }] }],
    }
    const annual: S['BankPostingGroup'] = {
      ...groupA, coverage_end: '2026-12-31', state: 'REVIEW_REQUIRED', new_entries: 0, linked_entries: 1,
      overlaps: [annualOverlap],
    }
    const quarterly: S['BankPostingGroup'] = {
      ...annual, statement_id: quietStatementId, coverage_start: '2026-10-01',
      overlaps: [{
        ...annualOverlap, incoming: {
          ...annualOverlap.incoming, statement_id: quietStatementId, candidate_id: quarterlyRowId,
          location: { kind: 'XML', xml_path: '/Stmt[2]/Ntry[1]' },
        },
      }],
    }
    const candidate = snapshot.statements[0]!.candidates[0]!
    snapshot.statements = [annual, quarterly].map((group, index) => {
      const statement = snapshot.statements[index]!
      const incoming = group.overlaps[0]!.incoming
      return {
        ...statement, source_id: group.source_id, account_identifier: group.account_identifier,
        coverage_start: group.coverage_start, coverage_end: group.coverage_end,
        opening_balance: group.opening_balance, closing_balance: group.closing_balance,
        candidates: [{
          ...candidate, ...dates, id: incoming.candidate_id, source_location: incoming.location, date_observations: [],
        }],
      }
    })
    checks = plan([annual, quarterly], 'REVIEW_REQUIRED')
    const view = await open()
    await choice(view, entryId).setValue(true)
    await reason(view).setValue('Annual original')
    expect(confirm(view).element.disabled).toBe(true)
    await choice(view, entryId, quarterlyRowId).setValue(true)
    await reason(view, quarterlyRowId).setValue('Quarterly original')
    expect(view.find('.posting-group [role="alert"]').exists()).toBe(false)
    await checkDecisions(view)
    expect(confirm(view).element.disabled).toBe(false)

    submit = () => finish(0, 2)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toEqual([{
      expected_review_version: 2, expected_evidence: openEffect, decisions: [
        { action: 'LINK_EXISTING', candidate_id: rowId, entry_id: entryId, reason: 'Annual original' },
        { action: 'LINK_EXISTING', candidate_id: quarterlyRowId, entry_id: entryId, reason: 'Quarterly original' },
      ],
    }])
    expect(view.get('#bank-posting-result').text()).toBe('Whole file confirmed')
    expect(view.text()).toContain('New entries 0 · Linked entries 2')
  })

  it('keeps stale reasons, retains only matching choices and submits the refreshed version', async () => {
    checks = overlapPlan([row, otherRow])
    const view = await open()
    await choice(view, entryId).setValue(true)
    await reason(view).setValue('Original receipt')
    await choice(view, 'KEEP_BOTH', otherRowId).setValue(true)
    await reason(view, otherRowId).setValue('Another payment')
    const changed: S['BankPostingOverlap'] = {
      ...otherRow, incoming: { ...otherRow.incoming, review_version: 3 },
      matches: [{ ...otherRow.matches[0]!, entry_id: otherEntryId }],
    }
    const unchanged = { ...row, incoming: { ...observed, review_version: 3 } }
    submit = () => conflict('BANK_IMPORT_VERSION_CONFLICT', overlapPlan([changed, unchanged], 3))
    await checkDecisions(view)
    await confirm(view).trigger('click')
    await flushPromises()

    expect(view.text()).toContain('latest checks for version 3')
    expect(reason(view).element.value).toBe('Original receipt')
    expect(reason(view, otherRowId).element.value).toBe('Another payment')
    expect(choice(view, entryId).element.checked).toBe(true)
    expect(choice(view, 'KEEP_BOTH', otherRowId).element.checked).toBe(false)
    expect(overlap(view, otherRowId).text()).toContain('Your reason is preserved')
    expect(confirm(view).element.disabled).toBe(true)
    await button(view, "I've reviewed the latest checks").trigger('click')
    expect(confirm(view).element.disabled).toBe(true)
    await choice(view, otherEntryId, otherRowId).setValue(true)

    await checkDecisions(view)
    submit = () => finish(0, 2)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()[1]).toEqual({
      expected_review_version: 3, expected_evidence: openEffect, decisions: [
        { action: 'LINK_EXISTING', candidate_id: otherRowId, entry_id: otherEntryId, reason: 'Another payment' },
        { action: 'LINK_EXISTING', candidate_id: rowId, entry_id: entryId, reason: 'Original receipt' },
      ],
    })
  })

  it('keeps draft on HTTP error, retries the same command and recovers an already-committed result', async () => {
    checks = overlapPlan()
    const view = await open()
    await choice(view, 'KEEP_BOTH').setValue(true)
    await reason(view).setValue('Different reference')
    submit = () => {
      readPlan = () => response({ detail: 'Temporarily unavailable' }, 502)
      return response({ detail: 'Unavailable' }, 503)
    }
    await checkDecisions(view)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('Your decisions are preserved.')
    expect(reason(view).element.value).toBe('Different reference')
    expect(confirm(view).element.disabled).toBe(true)

    readPlan = () => response(checks)
    await button(view, 'Refresh confirmation checks').trigger('click')
    await flushPromises()
    await checkDecisions(view)
    expect(confirm(view).element.disabled).toBe(false)
    submit = () => {
      finish()
      return response({ detail: 'Connection lost after saving' }, 502)
    }
    await confirm(view).trigger('click')
    await flushPromises()
    expect(postedBodies()).toHaveLength(2)
    expect(postedBodies()[1]).toEqual(postedBodies()[0])
    expect(view.text()).toContain(confirmationId)
    expect(view.find('#bank-import-confirm-file').exists()).toBe(false)
  })

  it('preserves a note for a missing candidate without assigning its decision to a same-amount row', async () => {
    checks = overlapPlan()
    const view = await open()
    await choice(view, 'KEEP_BOTH').setValue(true)
    await reason(view).setValue('Rationale for the removed candidate')
    submit = () => conflict('BANK_IMPORT_VERSION_CONFLICT', overlapPlan([otherRow], 3))
    await checkDecisions(view)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('Notes for entries absent from the current review')
    expect(view.text()).toContain('Rationale for the removed candidate')
    expect(choice(view, 'KEEP_BOTH', otherRowId).element.checked).toBe(false)
    expect(reason(view, otherRowId).element.value).toBe('')
    await button(view, "I've reviewed the latest checks").trigger('click')
    expect(confirm(view).element.disabled).toBe(true)
    expect(postedBodies()).toHaveLength(1)
  })

  it('shows both conflicting bank observations with no resolution that bypasses identity checks', async () => {
    checks = overlapPlan()
    const view = await open()
    await choice(view, 'KEEP_BOTH').setValue(true)
    await reason(view).setValue('Unsubmitted rationale')
    const competing: S['BankPostingOverlap'] = {
      ...row, can_keep_both: false, matches: [{ entry_id: entryId, can_link: false, observations: [{ ...csv, amount: '101.00' }] }],
    }
    submit = () => conflict('BANK_IMPORT_IDENTITY_CONFLICT', plan([{
      ...groupA, state: 'BLOCKED', overlaps: [competing],
      issues: [{ code: 'BANK_IDENTITY_CONFLICT', message: 'The original disagrees.', candidate_id: rowId }],
    }], 'BLOCKED'))
    await checkDecisions(view)
    await confirm(view).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('Bank references conflict')
    expect(overlap(view).text()).toContain('100.00 EUR')
    expect(overlap(view).text()).toContain('101.00 EUR')
    expect(overlap(view).findAll('input[type="radio"]')).toHaveLength(0)
    expect(reason(view).element.value).toBe('Unsubmitted rationale')
    expect(confirm(view).element.disabled).toBe(true)
    expect(postedBodies()).toHaveLength(1)
  })
})
