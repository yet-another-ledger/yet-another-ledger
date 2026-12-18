import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia } from 'pinia'
import { NSelect } from 'naive-ui'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import { inlineBankDrawer, withBankWorklist } from '../fixtures/bankWorklist'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import type { components } from '../../src/api/schema'
import { closedBookConflict } from '../fixtures/closedBookConflict'

type Bank = components['schemas']
type LedgerEntry = Bank['BankEntryRead']
type Review = Bank['BankEntryClassificationRead']
type Decision = Bank['BankClassificationRevisionRead']
type Movement = Bank['BankOwnerMovementRead']
type MovementRevision = Bank['BankOwnerMovementRevisionRead']
type BankCandidate = Bank['BankOwnerBankCandidateRead']

const entriesPath = '/api/v1/bank/entries'
const ledgerPath = `${entriesPath}?include_entries=false`
const ownerPath = '/api/v1/bank/owner-movements'
const account: Bank['BankSourceRead'] = {
  id: '42000000-0000-4000-8000-000000000001',
  label: 'Business current account',
  iban: 'NL69TEST0000000001',
  currency: 'EUR',
  replaces_source_id: null,
  opening: { version: 1, balance: '1000.00', opening_date: '2026-02-01', confirmed_at: '2026-02-04T11:00:00Z' },
}
const savings: Bank['BankSourceRead'] = {
  ...account,
  id: '42000000-0000-4000-8000-000000000002',
  label: 'Business savings',
  iban: 'NL42TEST0000000002',
}
const bankEntry: LedgerEntry = {
  id: '42000000-0000-4000-8000-000000000003', source_id: account.id,
  amount: '120.00', booking_date: '2026-01-03', value_date: '2026-01-04',
  transaction_date: '2026-01-02', description: 'Initial owner funding', evidence_count: 2,
}
const transferDebit: LedgerEntry = {
  ...bankEntry, amount: '-24.00', description: 'Funds to savings',
  booking_date: '2026-03-03', value_date: '2026-03-04', transaction_date: '2026-03-02',
}
const transferCredit: LedgerEntry = {
  ...transferDebit, id: '42000000-0000-4000-8000-000000000004', source_id: savings.id,
  amount: '24.00', description: 'Funds from current account',
}
const actor = '42000000-0000-4000-8000-000000000005'
const manual: Movement = {
  id: '42000000-0000-4000-8000-000000000006',
  version: 1, origin: 'MANUAL', status: 'ACTIVE', movement_date: '2026-01-03',
  direction: 'CONTRIBUTION', amount: '120.00', explanation: 'Funded the business before opening',
  evidence: 'Private statement line 3', bank_entry_id: null, bank_effect: null,
}
const createdManual: MovementRevision = {
  ...manual, action: 'CREATE', reason: manual.explanation, actor_id: actor,
  changed_at: '2026-02-04T11:01:00Z',
}
const firstObservation: Bank['BankPostingObservation'] = {
  import_id: '42000000-0000-4000-8000-000000000007', review_version: 2,
  statement_id: '42000000-0000-4000-8000-000000000008',
  candidate_id: '42000000-0000-4000-8000-000000000009',
  filename: 'owner-evidence.csv', format: 'CSV', location: { kind: 'ROW', row: 4 },
  amount: '120.00', booking_date: bankEntry.booking_date, value_date: '2026-01-04',
  transaction_date: '2026-01-02', balance_before: '800.00', balance_after: '920.00',
  description: 'Owner funding from private bank', reference: 'Funding 2026',
}
const secondObservation = {
  ...firstObservation,
  import_id: '42000000-0000-4000-8000-000000000010',
  candidate_id: '42000000-0000-4000-8000-000000000011',
  filename: 'supporting-statement.pdf', format: 'PDF', location: { kind: 'PAGE', page: 2, row: 3 },
  booking_date: null, value_date: null, reference: null,
} satisfies Bank['BankPostingObservation']
const observations: Review['observations'] = [
  { original: firstObservation, reviewed: firstObservation },
  { original: secondObservation, reviewed: secondObservation },
]
const manualLinkDates = [
  { kind: 'BOOKING', date: '2026-01-03' },
  { kind: 'VALUE', date: '2026-01-04' },
  { kind: 'TRANSACTION', date: '2026-01-02' },
] satisfies Review['manual_link_dates']
const unclassified: Decision = {
  version: 0, classification: 'UNCLASSIFIED', action: null, reason: null, actor_id: null,
  changed_at: null, manual_movement_id: null, counterpart_entry_id: null, recognized_date: null,
  opening_version: null,
}
const bankCandidate: BankCandidate = {
  entry_id: bankEntry.id, classification_version: 3, movement_date: manual.movement_date,
  matched_dates: [{ kind: 'TRANSACTION', date: bankEntry.transaction_date! }],
  direction: manual.direction, amount: manual.amount, linked_manual_movement_id: null,
}
const bankMovement: Movement = {
  ...manual, id: bankEntry.id, version: 3, origin: 'BANK', explanation: 'Owner funding from the bank',
  evidence: null, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING',
}
const classifiedOwner: Decision = {
  ...unclassified, version: 3, classification: 'OWNER_CONTRIBUTION', action: 'CLASSIFY',
  reason: bankMovement.explanation, recognized_date: bankCandidate.movement_date,
}
const classificationPath = `${entriesPath}/${bankEntry.id}/classification`
const ownerDetailPath = `${ownerPath}/${manual.id}`
const linkPath = `${entriesPath}/${bankEntry.id}/owner-history/link`
const unlinkPath = `${entriesPath}/${bankEntry.id}/owner-history/unlink`
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function respond(path: string, method: string, data: object, status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(path)
    expect(init?.method ?? 'GET').toBe(method)
    return new Response(JSON.stringify(data), { status })
  })
}

function stale(path: string, method: string, code: Bank['BankDecisionConflictCode'], version: number) {
  respond(path, method, { detail: { code, current_version: version } } satisfies Bank['BankDecisionConflictResponse'], 409)
}

function candidateConflict(path: string, method: string, candidates: BankCandidate[], version = 0) {
  respond(path, method, {
    detail: {
      code: 'BANK_OWNER_BANK_CANDIDATES_CONFLICT', current_version: version,
      current_movement_version: version || null, current_counterpart_version: null, current_movement_id: null,
      bank_candidates: candidates,
    },
  } satisfies Bank['BankDecisionConflictResponse'], 409)
}

function requests(path: string, method: string) {
  return fetchMock.mock.calls
    .filter(([url, init]) => url === path && (init?.method ?? 'GET') === method)
    .map(([, init]) => init?.body ? JSON.parse(String(init.body)) : undefined)
}

function ownerList(options: Partial<Bank['BankOwnerMovementList']> = {}): Bank['BankOwnerMovementList'] {
  return { year: null, items: [], contributions: '0.00', drawings: '0.00', ...options }
}

function review(options: Partial<Review> = {}): Review {
  return {
    entry: bankEntry, current: unclassified, history: [], bank_effect: 'PRE_OPENING', observations,
    manual_link_dates: manualLinkDates,
    manual_candidates: [], transfer_candidates: [], linked_manual_movement: null,
    transfer_counterpart: null, ...options,
  }
}

function initialLedger(entries: LedgerEntry[], list: Bank['BankOwnerMovementList'] = ownerList(), source = account, includeMovements = true) {
  respond(ledgerPath, 'GET', {
    sources: [source, savings], entries,
    balances: [{
      source_id: source.id, currency: source.currency, balance: '1000.00', balance_as_of: source.opening?.opening_date ?? null,
      verification_state: 'OPENING_CONFIRMED', coverage_start: null, coverage_end: null,
    }],
  } satisfies Bank['BankLedgerRead'])
  if (includeMovements) respond(ownerPath, 'GET', list)
}

async function setup(locale = 'en', props: { linkedEntryId?: string; linkedMovementId?: string } = {}) {
  wrapper = mount(BankLedger, {
    attachTo: document.body,
    props,
    global: {
      plugins: [createPinia(), createI18n({ legacy: false, locale, messages: { en, zh } })],
      stubs: { RouterLink: RouterLinkStub, Drawer: inlineBankDrawer, DrawerContent: { template: '<div><slot /></div>' } },
    },
  })
  await flushPromises()
  if (!props.linkedEntryId && !props.linkedMovementId) {
    await wrapper.get('[data-bank-accounts]').trigger('click')
    await wrapper.get('[data-bank-movements]').trigger('click')
    await flushPromises()
  }
  return wrapper
}

function button(view: VueWrapper, label: string) {
  const found = view.findAll<HTMLButtonElement>('button').find(item => item.text() === label)
  if (!found) throw new Error(`Missing button ${label}`)
  return found
}

async function submit(view: VueWrapper, label: string) {
  const submitButton = button(view, label)
  expect(submitButton.element.disabled).toBe(false)
  const form = submitButton.element.closest('form')
  expect(form).not.toBeNull()
  form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await flushPromises()
}

async function openBankReview(view: VueWrapper, snapshot: Review) {
  respond(classificationPath, 'GET', snapshot)
  await button(view, 'Review bank entry').trigger('click')
  await flushPromises()
}

function bankSelect(view: VueWrapper, id: string) {
  const select = view.findAllComponents(NSelect).find(item => item.props('inputProps')?.id === id)
  if (!select) throw new Error(`Missing select ${id}`)
  return select
}

async function chooseBankOption(view: VueWrapper, id: string, value: string) {
  bankSelect(view, id).vm.$emit('update:value', value)
  await flushPromises()
}

function ownerPanel(view: VueWrapper) {
  return view.get('section[aria-labelledby="bank-owner-heading"]')
}

function bankPanel(view: VueWrapper) {
  return view.get('section[aria-labelledby="bank-entry-review-heading"]')
}

function matchingBankEntries(view: VueWrapper) {
  return view.get('section[aria-labelledby="bank-owner-bank-candidates"]')
}

const submissionId = '726fad63-8ab6-4853-874a-70f92454b69c'
const independentSubmissionId = '726fad63-8ab6-4853-874a-70f92454b69d'

async function fillNewMovement(view: VueWrapper, movement: Movement) {
  await button(view, 'Record owner movement').trigger('click')
  await view.get('#bank-owner-date.n-date-picker input').setValue(movement.movement_date)
  await chooseBankOption(view, 'bank-owner-direction', movement.direction)
  await view.get('#bank-owner-amount').setValue(movement.amount)
  await view.get('#bank-owner-explanation').setValue(movement.explanation)
  await view.get('#bank-owner-evidence').setValue(movement.evidence ?? '')
}

beforeEach(() => {
  fetchMock.mockReset()
  fetchMock.mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', withBankWorklist(fetchMock))
  vi.stubGlobal('crypto', {
    randomUUID: vi.fn().mockReturnValueOnce(submissionId).mockReturnValue(independentSubmissionId),
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('bank ledger owner decisions', () => {
  it('preserves the new owner movement date, raw amount and explanation on a closed-year conflict', async () => {
    initialLedger([], ownerList())
    const view = await setup()
    await flushPromises()
    await button(view, 'Record owner movement').trigger('click')
    const date = view.get<HTMLInputElement>('#bank-owner-date.n-date-picker input')
    const amount = view.get<HTMLInputElement>('#bank-owner-amount')
    const explanation = view.get<HTMLTextAreaElement>('#bank-owner-explanation')
    await date.setValue('2026-01-03')
    await amount.setValue('120.00')
    await explanation.setValue('  Initial owner funding.  ')
    respond(ownerPath, 'POST', closedBookConflict, 409)
    await submit(view, 'Save owner movement')

    expect(ownerPanel(view).get('[data-book-year-conflict]').text()).toContain('closed book years 2025 and 2026')
    expect([date.element.value, amount.element.value, explanation.element.value]).toEqual([
      '2026-01-03', '120.00', '  Initial owner funding.  ',
    ])
    expect(requests(ownerPath, 'POST')).toHaveLength(1)
  })

  it('opens the actual bank entry or manual movement from a book evidence link', async () => {
    initialLedger([bankEntry], ownerList(), account, false)
    respond(classificationPath, 'GET', review())
    const view = await setup('en', { linkedEntryId: bankEntry.id })
    await flushPromises()
    expect(bankPanel(view).text()).toContain(firstObservation.filename)
    expect(document.activeElement?.id).toBe('bank-entry-review-heading')

    view.unmount()
    initialLedger([bankEntry], ownerList({ items: [manual] }))
    respond(ownerDetailPath, 'GET', { current: manual, history: [createdManual] } satisfies Bank['BankOwnerMovementDetail'])
    const movementView = await setup('en', { linkedMovementId: manual.id })
    await flushPromises()
    expect(ownerPanel(movementView).text()).toContain(manual.evidence)
    expect(document.activeElement?.id).toBe('bank-owner-detail')
  })

  it('shows an empty annual result and saves a dated manual drawing with raw EUR input and evidence', async () => {
    initialLedger([])
    const view = await setup()
    await flushPromises()
    expect(ownerPanel(view).text()).toContain('No bank or manual owner movements for this period.')
    expect(ownerPanel(view).text()).toContain('0.00 EUR')
    await view.get('#bank-owner-year').setValue('2026')
    respond(`${ownerPath}?year=2026`, 'GET', ownerList({ year: 2026 }))
    await submit(view, 'Apply year')
    expect(ownerPanel(view).get('#bank-owner-summary-period').text()).toBe('Owner movements for 2026')

    await button(view, 'Record owner movement').trigger('click')
    expect(view.get('#bank-owner-date').element.contains(document.activeElement)).toBe(true)
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    await view.get('#bank-owner-date.n-date-picker input').setValue('2026-01-03')
    await chooseBankOption(view, 'bank-owner-direction', 'DRAWING')
    await view.get('#bank-owner-amount').setValue('15.25')
    await view.get('#bank-owner-explanation').setValue('Cash taken for personal use')
    await view.get('#bank-owner-evidence').setValue('Cash receipts book page 7')
    const saved: Movement = {
      ...manual, direction: 'DRAWING', amount: '15.25',
      explanation: 'Cash taken for personal use', evidence: 'Cash receipts book page 7',
    }
    const created: MovementRevision = {
      ...saved, action: 'CREATE', reason: saved.explanation, actor_id: actor,
      changed_at: '2026-02-04T11:01:00Z',
    }
    respond(ownerPath, 'POST', { current: saved, history: [created] } satisfies Bank['BankOwnerMovementDetail'], 201)
    respond(`${ownerPath}?year=2026`, 'GET', ownerList({ year: 2026, items: [saved], drawings: '15.25' }))
    await submit(view, 'Save owner movement')

    expect(requests(ownerPath, 'POST')).toEqual([{
      movement_date: '2026-01-03', direction: 'DRAWING', amount: '15.25',
      explanation: 'Cash taken for personal use', evidence: 'Cash receipts book page 7',
      client_submission_id: submissionId,
    } satisfies Bank['BankOwnerMovementCreate']])
    expect(ownerPanel(view).get('tbody tr').text()).toContain('2026-01-03Drawing15.25')
    expect(ownerPanel(view).text()).toContain('Owner drawings15.25 EUR')
    expect(ownerPanel(view).text()).toContain('Cash receipts book page 7')
    expect(ownerPanel(view).text()).toContain('Recorded · Version 1')
    expect(ownerPanel(view).text()).toContain(actor)
  })

  it('reuses the draft submission UUID after a lost response and assigns a new one to an independent identical movement', async () => {
    initialLedger([])
    const view = await setup()
    await flushPromises()
    await fillNewMovement(view, manual)
    const created = {
      current: manual,
      history: [{
        ...manual, action: 'CREATE', reason: manual.explanation, actor_id: actor,
        changed_at: '2026-02-04T11:01:00Z',
      }],
    } satisfies Bank['BankOwnerMovementDetail']

    fetchMock.mockRejectedValueOnce(new TypeError('Connection dropped after committing'))
    await submit(view, 'Save owner movement')
    expect(ownerPanel(view).get('[role="alert"]').text()).toContain('Your draft is still available')
    expect(view.get<HTMLInputElement>('#bank-owner-amount').element.value).toBe(manual.amount)
    expect(ownerPanel(view).text()).not.toContain('Owner movement saved.')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(0)
    expect(button(view, 'Save owner movement').element.disabled).toBe(false)

    respond(ownerPath, 'POST', created, 201)
    respond(ownerPath, 'GET', ownerList({ items: [manual], contributions: '120.00' }))
    await submit(view, 'Save owner movement')
    expect(ownerPanel(view).text()).not.toContain('Could not save the change')
    expect(ownerPanel(view).text()).toContain('Owner movement saved.')
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)
    expect(ownerPanel(view).findAll('ol li')).toHaveLength(1)
    expect(view.find('#bank-owner-amount').exists()).toBe(false)

    await button(view, 'Close owner movement details').trigger('click')
    await fillNewMovement(view, manual)
    const other = { ...manual, id: '42000000-0000-4000-8000-000000000012' }
    respond(ownerPath, 'POST', {
      current: other, history: [{ ...created.history[0], id: other.id }],
    } satisfies Bank['BankOwnerMovementDetail'], 201)
    respond(ownerPath, 'GET', ownerList({ items: [manual, other], contributions: '240.00' }))
    await submit(view, 'Save owner movement')

    const body = {
      client_submission_id: submissionId, movement_date: manual.movement_date, direction: manual.direction,
      amount: manual.amount, explanation: manual.explanation, evidence: manual.evidence,
    } satisfies Bank['BankOwnerMovementCreate']
    expect(requests(ownerPath, 'POST')).toEqual([body, body, { ...body, client_submission_id: independentSubmissionId }])
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions240.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(2)
  })

  it('opens the already saved movement after an edited retry conflicts and allows a versioned revision', async () => {
    initialLedger([])
    const view = await setup()
    await flushPromises()
    await fillNewMovement(view, manual)
    fetchMock.mockRejectedValueOnce(new TypeError('Response lost'))
    await submit(view, 'Save owner movement')
    await view.get('#bank-owner-amount').setValue('121.00')

    respond(ownerPath, 'POST', {
      detail: {
        code: 'BANK_OWNER_SUBMISSION_CONFLICT', current_version: 1, current_movement_version: 1,
        current_counterpart_version: null, current_movement_id: manual.id,
      },
    } satisfies Bank['BankDecisionConflictResponse'], 409)
    respond(ownerDetailPath, 'GET', { detail: 'Read unavailable' }, 503)
    respond(ownerPath, 'GET', ownerList({ items: [manual], contributions: '120.00' }))
    await submit(view, 'Save owner movement')
    expect(ownerPanel(view).text()).toContain('An earlier attempt already recorded this movement')
    expect(ownerPanel(view).text()).toContain('Could not load the latest details')
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    expect(ownerPanel(view).findAll('button').map(item => item.text())).not.toContain('Open saved owner movement')
    expect(view.get<HTMLInputElement>('#bank-owner-amount').element.value).toBe('121.00')
    expect(ownerPanel(view).text()).not.toContain('Owner movement saved.')

    const created = {
      ...manual, action: 'CREATE', reason: manual.explanation, actor_id: actor,
      changed_at: '2026-02-04T11:01:00Z',
    } satisfies MovementRevision
    respond(ownerDetailPath, 'GET', { current: manual, history: [created] } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [manual], contributions: '120.00' }))
    await button(view, 'Retry').trigger('click')
    await flushPromises()
    expect(ownerPanel(view).text()).toContain('Saved owner movement')
    expect(ownerPanel(view).text()).toContain('Your unsaved draft')
    expect(ownerPanel(view).text()).toContain('Amount (EUR)120.00')
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    await button(view, 'Open saved owner movement').trigger('click')
    expect(ownerPanel(view).text()).not.toContain('An earlier attempt already recorded this movement')
    expect(ownerPanel(view).text()).toContain('Owner movement details')
    expect(ownerPanel(view).text()).toContain('Recorded · Version 1')
    expect(view.find('#bank-owner-amount').exists()).toBe(false)
    await button(view, 'Revise owner movement').trigger('click')
    expect(view.get<HTMLInputElement>('#bank-owner-amount').element.value).toBe('120.00')
    await view.get('#bank-owner-amount').setValue('121.00')
    await view.get('#bank-owner-reason').setValue('Corrected amount against receipt')
    const revised = {
      ...created, version: 2, action: 'REVISE', amount: '121.00', reason: 'Corrected amount against receipt',
    } satisfies MovementRevision
    respond(ownerDetailPath, 'PATCH', {
      current: revised, history: [created, revised],
    } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [revised], contributions: '121.00' }))
    await submit(view, 'Save owner movement')
    expect(requests(ownerPath, 'POST').map(body => [body.client_submission_id, body.amount])).toEqual([
      [submissionId, '120.00'], [submissionId, '121.00'],
    ])
    expect(requests(ownerDetailPath, 'PATCH')).toEqual([{
      movement_date: manual.movement_date, direction: manual.direction, amount: '121.00',
      explanation: manual.explanation, evidence: manual.evidence,
      expected_version: 1, reason: revised.reason,
    } satisfies Bank['BankOwnerMovementRevise']])
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions121.00 EUR')
    expect(ownerPanel(view).text()).toContain('Revised · Version 2')
  })

  it('reviews a saved bank entry and its linked manual evidence from a new draft without requesting a manual detail', async () => {
    const linkedManual = { ...manual, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' } satisfies Movement
    const draft = { ...manual, movement_date: bankEntry.transaction_date! }
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await fillNewMovement(view, draft)

    candidateConflict(ownerPath, 'POST', [{ ...bankCandidate, linked_manual_movement_id: linkedManual.id }])
    respond(ownerPath, 'GET', ownerList({ items: [linkedManual], contributions: linkedManual.amount }))
    await submit(view, 'Save owner movement')
    const candidates = matchingBankEntries(view)
    expect(document.activeElement?.id).toBe('bank-owner-bank-candidates')
    expect(candidates.text()).toContain(`Owner equity date${bankCandidate.movement_date}`)
    expect(candidates.text()).toContain(`Transaction date${draft.movement_date}`)
    expect(candidates.text()).toContain('DirectionContribution')
    expect(candidates.text()).toContain(`Amount (EUR)${draft.amount}`)
    expect(candidates.text()).toContain('Linked to a manual owner movement.')
    expect(view.get<HTMLInputElement>('#bank-owner-date.n-date-picker input').element.value).toBe(draft.movement_date)
    expect(bankSelect(view, 'bank-owner-direction').props('value')).toBe(draft.direction)
    expect(view.get<HTMLInputElement>('#bank-owner-amount').element.value).toBe(draft.amount)
    expect(view.get<HTMLTextAreaElement>('#bank-owner-explanation').element.value).toBe(draft.explanation)
    expect(view.get<HTMLTextAreaElement>('#bank-owner-evidence').element.value).toBe(draft.evidence)
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([ledgerPath, ownerPath, ownerPath, ownerPath])

    const linkedDecision = { ...classifiedOwner, action: 'LINK_MANUAL', manual_movement_id: manual.id } satisfies Decision
    respond(classificationPath, 'GET', review({
      current: linkedDecision, history: [linkedDecision], linked_manual_movement: linkedManual,
    }))
    await button(candidates, 'Review matching bank entry').trigger('click')
    await flushPromises()
    expect(bankPanel(view).text()).toContain('Current classificationOwner contribution')
    expect(bankPanel(view).text()).toContain(linkedManual.explanation)
    expect(bankPanel(view).text()).toContain(firstObservation.filename)
    await button(bankPanel(view), 'Close bank entry review').trigger('click')
    expect(document.activeElement).toBe(button(candidates, 'Review matching bank entry').element)
    await button(ownerPanel(view), 'Cancel').trigger('click')

    expect(view.find('#bank-owner-date.n-date-picker input').exists()).toBe(false)
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(requests(ownerPath, 'POST')).toHaveLength(1)
    expect(requests(classificationPath, 'GET')).toHaveLength(1)
  })

  it('reconfirms changed bank candidates and repeats the exact confirmed create after a lost response', async () => {
    const draft = { ...manual, movement_date: bankEntry.transaction_date! }
    const created = { ...createdManual, movement_date: draft.movement_date }
    const entryId = '42000000-0000-4000-8000-000000000013'
    const revisedCandidate = { ...bankCandidate, classification_version: 4 }
    const newCandidate = { ...bankCandidate, entry_id: entryId, classification_version: 2 }
    const previousList = ownerList({ items: [bankMovement], contributions: '120.00' })
    const latestList = ownerList({ items: [bankMovement, { ...bankMovement, id: entryId }], contributions: '240.00' })
    initialLedger([bankEntry], previousList)
    const view = await setup()
    await flushPromises()
    await fillNewMovement(view, draft)

    candidateConflict(ownerPath, 'POST', [bankCandidate])
    respond(ownerPath, 'GET', previousList)
    await submit(view, 'Save owner movement')
    const candidates = matchingBankEntries(view)
    const confirmation = candidates.get('[role="checkbox"]')
    expect(confirmation.text()).toBe(
      'I confirm these bank entries are separate from this owner movement',
    )
    await confirmation.trigger('click')
    candidateConflict(ownerPath, 'POST', [revisedCandidate, newCandidate])
    respond(ownerPath, 'GET', latestList)
    await submit(view, 'Save owner movement')

    expect(candidates.findAll('li')).toHaveLength(2)
    expect(confirmation.attributes('aria-checked')).toBe('false')
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    expect(view.get<HTMLTextAreaElement>('#bank-owner-explanation').element.value).toBe(draft.explanation)
    await confirmation.trigger('click')
    fetchMock.mockRejectedValueOnce(new TypeError('Connection dropped after committing the confirmed create'))
    await submit(view, 'Save owner movement')
    expect(confirmation.attributes('aria-checked')).toBe('true')
    expect(ownerPanel(view).get('[role="alert"]').text()).toContain('Your draft is still available')

    respond(ownerPath, 'POST', { current: draft, history: [created] } satisfies Bank['BankOwnerMovementDetail'], 201)
    respond(ownerPath, 'GET', { ...latestList, items: [...latestList.items, draft], contributions: '360.00' })
    await submit(view, 'Save owner movement')
    const body = {
      movement_date: draft.movement_date, direction: draft.direction, amount: draft.amount,
      explanation: draft.explanation, evidence: draft.evidence, client_submission_id: submissionId,
    } satisfies Bank['BankOwnerMovementCreate']
    const reviewed = { ...body, distinct_bank_versions: { [bankEntry.id]: 4, [entryId]: 2 } }
    expect(requests(ownerPath, 'POST')).toEqual([
      body, { ...body, distinct_bank_versions: { [bankEntry.id]: 3 } }, reviewed, reviewed,
    ])
    expect(crypto.randomUUID).toHaveBeenCalledTimes(1)
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions360.00 EUR')
    expect(ownerPanel(view).text()).toContain('Owner movement saved.')
    expect(ownerPanel(view).findAll('ol > li')).toHaveLength(1)
  })

  it.each(['the server found no matches', 'the draft amount changed'])(
    'saves a pending revision without old confirmations after %s', async change => {
      const previous = { ...manual, amount: '119.00' }
      const created = { ...createdManual, amount: previous.amount }
      const total = ownerList({ items: [previous, bankMovement], contributions: '239.00' })
      initialLedger([bankEntry], total)
      const view = await setup()
      await flushPromises()
      respond(ownerDetailPath, 'GET', { current: previous, history: [created] } satisfies Bank['BankOwnerMovementDetail'])
      await button(view, 'View owner movement').trigger('click')
      await flushPromises()
      await button(view, 'Revise owner movement').trigger('click')
      await view.get('#bank-owner-date.n-date-picker input').setValue(bankEntry.transaction_date!)
      await view.get('#bank-owner-amount').setValue(manual.amount)
      await view.get('#bank-owner-reason').setValue('Corrected after reviewing source')
      candidateConflict(ownerDetailPath, 'PATCH', [bankCandidate], previous.version)
      respond(ownerPath, 'GET', total)
      await submit(view, 'Save owner movement')

      const candidates = matchingBankEntries(view)
      expect(candidates.text()).toContain('cancel this revision and void the duplicate manual record')
      const confirmation = candidates.get('[role="checkbox"]')
      await confirmation.trigger('click')
      const reason = 'Observed the exact amount on the original statement'
      await view.get('#bank-owner-reason').setValue(reason)
      expect(confirmation.attributes('aria-checked')).toBe('false')
      expect(button(view, 'Save owner movement').element.disabled).toBe(true)
      await confirmation.trigger('click')

      const matchesDisappeared = change === 'the server found no matches'
      const amount = matchesDisappeared ? manual.amount : '121.00'
      if (matchesDisappeared) {
        candidateConflict(ownerDetailPath, 'PATCH', [], previous.version)
        respond(ownerPath, 'GET', ownerList({ items: [previous], contributions: previous.amount }))
        await submit(view, 'Save owner movement')
        expect(ownerPanel(view).text()).toContain('The bank entries previously reviewed no longer match.')
      } else {
        await view.get('#bank-owner-amount').setValue(amount)
      }
      expect(view.find('#bank-owner-bank-candidates').exists()).toBe(false)
      expect(view.get<HTMLInputElement>('#bank-owner-date.n-date-picker input').element.value).toBe(bankEntry.transaction_date)
      expect(bankSelect(view, 'bank-owner-direction').props('value')).toBe(previous.direction)
      expect(view.get<HTMLTextAreaElement>('#bank-owner-explanation').element.value).toBe(previous.explanation)
      expect(view.get<HTMLTextAreaElement>('#bank-owner-reason').element.value).toBe(reason)
      const revised = {
        ...created, amount, version: 2, action: 'REVISE', movement_date: bankEntry.transaction_date!, reason,
      } satisfies MovementRevision
      respond(ownerDetailPath, 'PATCH', { current: revised, history: [created, revised] } satisfies Bank['BankOwnerMovementDetail'])
      respond(ownerPath, 'GET', ownerList({ items: [revised] }))
      await submit(view, 'Save owner movement')

      const body = {
        expected_version: previous.version, movement_date: bankEntry.transaction_date!, direction: previous.direction,
        amount: manual.amount, explanation: previous.explanation, evidence: previous.evidence,
        reason: 'Corrected after reviewing source',
      } satisfies Bank['BankOwnerMovementRevise']
      expect(requests(ownerDetailPath, 'PATCH')).toEqual([
        body,
        ...(matchesDisappeared ? [{ ...body, reason, distinct_bank_versions: { [bankEntry.id]: 3 } }] : []),
        { ...body, amount, reason },
      ])
      expect(requests(ownerDetailPath, 'GET')).toHaveLength(1)
      expect(ownerPanel(view).text()).toContain('Revised · Version 2')
    },
  )

  it('refreshes a new match inside an open classification draft and recovers a committed link on both panels', async () => {
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review())
    await button(view, 'Classify entry').trigger('click')
    await chooseBankOption(view, 'bank-entry-classification', 'OWNER_CONTRIBUTION')
    const reason = 'Same deposit on the source and manual record'
    await view.get('#bank-entry-reason').setValue(reason)
    expect(button(view, 'Save classification').element.disabled).toBe(false)

    const match = { ...manual, movement_date: bankEntry.transaction_date! }
    const created = { ...createdManual, movement_date: match.movement_date }
    const total = ownerList({ items: [match], contributions: '120.00' })
    await fillNewMovement(view, match)
    respond(ownerPath, 'POST', { current: match, history: [created] } satisfies Bank['BankOwnerMovementDetail'], 201)
    respond(ownerPath, 'GET', total)
    respond(classificationPath, 'GET', review({ manual_candidates: [match] }))
    await submit(view, 'Save owner movement')

    expect(bankSelect(view, 'bank-entry-classification').props('value')).toBe('OWNER_CONTRIBUTION')
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(bankPanel(view).text()).toContain('Matching manual movements are available')
    expect(bankPanel(view).text()).toContain(match.explanation)
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    await button(view, 'Link manual evidence').trigger('click')
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(button(view, 'Confirm evidence link').element.disabled).toBe(true)
    await chooseBankOption(view, 'bank-entry-manual', match.id)
    expect(bankPanel(view).text()).toContain('Matching bank date evidenceTransaction date')

    await button(view, 'Revise owner movement').trigger('click')
    await view.get('#bank-owner-explanation').setValue('Keep the unsaved note during readback')
    const linked = { ...match, version: 2, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' } satisfies Movement
    const linkedRevision = { ...created, ...linked, action: 'LINK', reason } satisfies MovementRevision
    const decision = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL',
      reason, manual_movement_id: match.id,
    } satisfies Decision
    fetchMock.mockRejectedValueOnce(new TypeError('Response lost after committing the link'))
    await submit(view, 'Confirm evidence link')
    stale(linkPath, 'POST', 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT', 1)
    respond(classificationPath, 'GET', review({ current: decision, history: [decision], linked_manual_movement: linked }))
    respond(ownerPath, 'GET', { ...total, items: [linked] } satisfies Bank['BankOwnerMovementList'])
    respond(ownerDetailPath, 'GET', { current: linked, history: [created, linkedRevision] } satisfies Bank['BankOwnerMovementDetail'])
    await submit(view, 'Confirm evidence link')

    expect(bankPanel(view).text()).toContain('Manual evidence linked')
    expect(bankPanel(view).findAll('ol > li')).toHaveLength(1)
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(button(bankPanel(view), 'Confirm evidence link').element.disabled).toBe(true)
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).get('tbody tr').text()).toContain('Manual with bank evidence')
    expect(ownerPanel(view).text()).toContain('The saved details changed while you were editing.')
    expect(ownerPanel(view).text()).toContain('Linked to a bank entry.')
    expect(view.get<HTMLTextAreaElement>('#bank-owner-explanation').element.value).toBe('Keep the unsaved note during readback')
    expect(button(ownerPanel(view), 'Save owner movement').element.disabled).toBe(true)
    expect(requests(linkPath, 'POST')).toEqual(Array(2).fill({
      expected_version: 0, expected_movement_version: 1, manual_movement_id: match.id, reason,
    }))
    expect(requests(classificationPath, 'GET')).toHaveLength(3)
    expect(requests(ownerPath, 'GET')).toHaveLength(3)
  })

  it('refreshes a revised matching candidate and removes it from the pending link after a lost void response', async () => {
    const previous = { ...manual, amount: '119.00' }
    const created = { ...createdManual, amount: previous.amount }
    initialLedger([bankEntry], ownerList({ items: [previous], contributions: previous.amount }))
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review())
    expect(bankPanel(view).text()).not.toContain('Link manual evidence')
    respond(ownerDetailPath, 'GET', { current: previous, history: [created] } satisfies Bank['BankOwnerMovementDetail'])
    await button(view, 'View owner movement').trigger('click')
    await flushPromises()
    await button(view, 'Revise owner movement').trigger('click')
    await view.get('#bank-owner-amount').setValue(manual.amount)
    await view.get('#bank-owner-reason').setValue('Amount verified against the bank entry')
    const revised = {
      ...created, version: 2, amount: manual.amount, action: 'REVISE', reason: 'Amount verified against the bank entry',
    } satisfies MovementRevision
    respond(ownerDetailPath, 'PATCH', { current: revised, history: [created, revised] } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [revised], contributions: revised.amount }))
    respond(classificationPath, 'GET', review({ manual_candidates: [revised] }))
    await submit(view, 'Save owner movement')
    await button(bankPanel(view), 'Link manual evidence').trigger('click')
    await chooseBankOption(view, 'bank-entry-manual', manual.id)
    await view.get('#bank-entry-reason').setValue('Match observed in the statement')

    await button(ownerPanel(view), 'Void owner movement').trigger('click')
    const reason = 'Voided a duplicate ledger note'
    await view.get('#bank-owner-reason').setValue(reason)
    const voidPath = `${ownerDetailPath}/void`
    fetchMock.mockRejectedValueOnce(new TypeError('Response lost after committing the void'))
    await submit(view, 'Confirm void')
    const voided = { ...revised, version: 3, status: 'VOID', action: 'VOID', reason } satisfies MovementRevision
    stale(voidPath, 'POST', 'BANK_OWNER_MOVEMENT_VERSION_CONFLICT', 3)
    respond(ownerDetailPath, 'GET', { current: voided, history: [created, revised, voided] } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList())
    respond(classificationPath, 'GET', review())
    await submit(view, 'Confirm void')

    expect(ownerPanel(view).text()).toContain('Bank and manual contributions0.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(0)
    expect(ownerPanel(view).findAll('ol > li').filter(item => item.text().startsWith('Voided'))).toHaveLength(1)
    expect(view.get<HTMLTextAreaElement>('#bank-owner-reason').element.value).toBe(reason)
    expect(bankPanel(view).text()).toContain('The selected record is no longer available')
    expect(bankSelect(view, 'bank-entry-manual').props('options')).toHaveLength(0)
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe('Match observed in the statement')
    await button(bankPanel(view), 'Use latest versions').trigger('click')
    expect(button(bankPanel(view), 'Confirm evidence link').element.disabled).toBe(true)
    expect(requests(voidPath, 'POST')).toEqual(Array(2).fill({ expected_version: 2, reason }))
    expect(requests(classificationPath, 'GET')).toHaveLength(3)
    expect(requests(ownerPath, 'GET')).toHaveLength(3)
  })

  it('requires confirmation of a separate identical movement and refreshes the annual total on stale classification readback', async () => {
    const annualPath = `${ownerPath}?year=2026`
    const manualTotal = ownerList({ year: 2026, items: [manual], contributions: '120.00' })
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await view.get('#bank-owner-year').setValue('2026')
    respond(annualPath, 'GET', manualTotal)
    await submit(view, 'Apply year')
    await openBankReview(view, review({ manual_candidates: [manual] }))
    await button(view, 'Classify entry').trigger('click')
    await chooseBankOption(view, 'bank-entry-classification', 'OWNER_CONTRIBUTION')
    const reason = 'A separate deposit verified against the original records'
    await view.get('#bank-entry-reason').setValue(reason)
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    await bankPanel(view).get('[role="checkbox"]').trigger('click')

    fetchMock.mockRejectedValueOnce(new TypeError('Response lost after committing the classification'))
    await submit(view, 'Save classification')
    expect(ownerPanel(view).text()).toContain('Annual book contributions120.00 EUR')
    const current = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'CLASSIFY', reason,
    } satisfies Decision
    const bankMovement = {
      ...manual, id: bankEntry.id, origin: 'BANK', bank_entry_id: bankEntry.id, explanation: reason,
    } satisfies Movement
    stale(classificationPath, 'PUT', 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT', 1)
    respond(classificationPath, 'GET', review({ current, history: [current], manual_candidates: [manual] }))
    respond(annualPath, 'GET', { ...manualTotal, items: [manual, bankMovement], contributions: '240.00' })
    await submit(view, 'Save classification')

    expect(ownerPanel(view).text()).toContain('Annual book contributions240.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(2)
    expect(bankPanel(view).text()).toContain('Current classificationOwner contribution')
    expect(bankPanel(view).findAll('ol > li')).toHaveLength(1)
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    expect(requests(annualPath, 'GET')).toHaveLength(2)
    expect(requests(classificationPath, 'PUT')).toEqual(Array(2).fill({
      expected_version: 0, classification: 'OWNER_CONTRIBUTION', reason, distinct_manual_versions: { [manual.id]: 1 },
    }))
  })

  it('recovers a match created in another tab and links it with the preserved classification reason', async () => {
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review())
    const panel = bankPanel(view)
    await button(panel, 'Classify entry').trigger('click')
    const select = bankSelect(view, 'bank-entry-classification')
    await chooseBankOption(view, 'bank-entry-classification', 'OWNER_CONTRIBUTION')
    const reason = 'Bank entry documents the same owner deposit'
    await panel.get('#bank-entry-reason').setValue(reason)
    expect(panel.find('[role="checkbox"]').exists()).toBe(false)

    const ownerTotal = ownerList({ items: [manual], contributions: '120.00' })
    stale(classificationPath, 'PUT', 'BANK_MANUAL_CANDIDATES_CONFLICT', 0)
    respond(classificationPath, 'GET', review({ manual_candidates: [manual] }))
    respond(ownerPath, 'GET', ownerTotal)
    await submit(panel, 'Save classification')

    expect(panel.get('[role="alert"]').text()).toContain('The matching manual owner movements have changed.')
    expect(panel.text()).toContain(manual.explanation)
    expect(select.props('value')).toBe('OWNER_CONTRIBUTION')
    expect(panel.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(panel.get('[role="checkbox"]').attributes('aria-checked')).toBe('false')
    expect(button(panel, 'Save classification').element.disabled).toBe(true)
    expect(requests(classificationPath, 'PUT')).toEqual([{
      expected_version: 0, classification: 'OWNER_CONTRIBUTION', reason,
    } satisfies Bank['BankEntryClassify']])

    await button(panel, 'Use latest versions').trigger('click')
    expect(document.activeElement?.id).toBe('bank-entry-classification')
    await button(panel, 'Link manual evidence').trigger('click')
    expect(panel.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    await chooseBankOption(view, 'bank-entry-manual', manual.id)
    const linked = { ...manual, version: 2, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' } satisfies Movement
    const current = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL', reason,
      manual_movement_id: manual.id,
    } satisfies Decision
    respond(linkPath, 'POST', review({ current, history: [current], linked_manual_movement: linked }))
    respond(ownerPath, 'GET', { ...ownerTotal, items: [linked] })
    await submit(panel, 'Confirm evidence link')

    expect(requests(linkPath, 'POST')).toEqual([{
      expected_version: 0, manual_movement_id: manual.id, expected_movement_version: 1, reason,
    } satisfies Bank['BankOwnerHistoryLink']])
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)
    expect(panel.text()).toContain('count as one owner movement')
  })

  const additionalMatch = {
    ...manual, id: '42000000-0000-4000-8000-000000000012', version: 3, explanation: 'Another transfer from savings',
  } satisfies Movement
  const revisedMatch = { ...manual, version: 2, explanation: 'Reviewed the transfer details' } satisfies Movement

  it.each([
    { change: 'a match was added', candidates: [manual, additionalMatch], versions: { [manual.id]: 1, [additionalMatch.id]: 3 } },
    { change: 'a match was revised', candidates: [revisedMatch], versions: { [manual.id]: 2 } },
    { change: 'all matches disappeared', candidates: [], versions: undefined },
    { change: 'the same matches were read back after the conflict', candidates: [manual], versions: { [manual.id]: 1 } },
  ])('uses only the current distinct confirmation after a conflict when $change', async ({ candidates, versions }) => {
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({ manual_candidates: [manual] }))
    const panel = bankPanel(view)
    await button(panel, 'Classify entry').trigger('click')
    await chooseBankOption(view, 'bank-entry-classification', 'OWNER_CONTRIBUTION')
    const reason = 'A separate deposit confirmed in the original bank evidence'
    await panel.get('#bank-entry-reason').setValue(reason)
    await panel.get('[role="checkbox"]').trigger('click')

    const ownerTotal = ownerList({ items: candidates })
    stale(classificationPath, 'PUT', 'BANK_MANUAL_CANDIDATES_CONFLICT', 0)
    respond(classificationPath, 'GET', review({ manual_candidates: candidates }))
    respond(ownerPath, 'GET', ownerTotal)
    await submit(panel, 'Save classification')

    expect(panel.get('[role="alert"]').text()).toContain('The matching manual owner movements have changed.')
    expect(bankSelect(view, 'bank-entry-classification').props('value')).toBe('OWNER_CONTRIBUTION')
    expect(panel.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe(reason)
    expect(button(panel, 'Save classification').element.disabled).toBe(true)
    await button(panel, 'Use latest versions').trigger('click')
    const checkbox = panel.find('[role="checkbox"]')
    if (versions) {
      for (const candidate of candidates) expect(panel.text()).toContain(candidate.explanation)
      expect(checkbox.attributes('aria-checked')).toBe('false')
      expect(button(panel, 'Save classification').element.disabled).toBe(true)
      await checkbox.trigger('click')
    } else {
      expect(checkbox.exists()).toBe(false)
    }

    const current = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'CLASSIFY', reason,
    } satisfies Decision
    respond(classificationPath, 'PUT', review({ current, history: [current], manual_candidates: candidates }))
    respond(ownerPath, 'GET', ownerTotal)
    await submit(panel, 'Save classification')

    expect(requests(classificationPath, 'PUT')).toEqual([
      { expected_version: 0, classification: 'OWNER_CONTRIBUTION', reason, distinct_manual_versions: { [manual.id]: 1 } },
      { expected_version: 0, classification: 'OWNER_CONTRIBUTION', reason, ...(versions && { distinct_manual_versions: versions }) },
    ] satisfies Bank['BankEntryClassify'][])
    expect(panel.text()).toContain('Current classificationOwner contribution')
  })

  it('corrects a saved business payment from the ordinary review and preserves its earlier classification history', async () => {
    const original = {
      ...unclassified, version: 1, classification: 'BUSINESS_PAYMENT', action: 'CLASSIFY',
      reason: 'Originally reviewed against the bank description',
    } satisfies Decision
    const ownerTotal = ownerList({ items: [revisedMatch], contributions: '120.00' })
    initialLedger([bankEntry], ownerTotal)
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({ current: original, history: [original], manual_candidates: [revisedMatch] }))
    const panel = bankPanel(view)
    expect(panel.text()).toContain('Current classificationBusiness payment')
    await button(panel, 'Link manual evidence').trigger('click')
    expect(panel.text()).toContain('keeps the earlier classification and reason in its history')
    await chooseBankOption(view, 'bank-entry-manual', revisedMatch.id)
    const reason = 'The manual deposit and bank entry document the same contribution'
    await panel.get('#bank-entry-reason').setValue(reason)

    const linked = { ...revisedMatch, version: 3, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' } satisfies Movement
    const current = {
      ...original, version: 2, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL', reason,
      manual_movement_id: linked.id,
    } satisfies Decision
    respond(linkPath, 'POST', review({ current, history: [original, current], linked_manual_movement: linked }))
    respond(ownerPath, 'GET', { ...ownerTotal, items: [linked] })
    await submit(panel, 'Confirm evidence link')

    expect(requests(classificationPath, 'PUT')).toHaveLength(0)
    expect(requests(linkPath, 'POST')).toEqual([{
      expected_version: 1, manual_movement_id: linked.id, expected_movement_version: 2, reason,
    } satisfies Bank['BankOwnerHistoryLink']])
    expect(panel.text()).toContain('Current classificationOwner contribution')
    expect(panel.findAll('ol > li').map(item => item.text())).toEqual([
      expect.stringContaining('Business payment · Version 1'),
      expect.stringContaining('Owner contribution · Version 2'),
    ])
    expect(panel.text()).toContain(original.reason)
    expect(panel.text()).toContain(reason)
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)
  })

  it('queues a fresh candidate read behind an older bank read after recovering a committed manual revision', async () => {
    const previous = { ...manual, amount: '119.00' }
    const created = { ...createdManual, amount: previous.amount }
    initialLedger([bankEntry], ownerList({ items: [previous], contributions: previous.amount }))
    const view = await setup()
    await flushPromises()
    respond(ownerDetailPath, 'GET', { current: previous, history: [created] } satisfies Bank['BankOwnerMovementDetail'])
    await button(view, 'View owner movement').trigger('click')
    await flushPromises()
    await button(view, 'Revise owner movement').trigger('click')
    await view.get('#bank-owner-amount').setValue(manual.amount)
    const reason = 'Verified the movement against the bank amount'
    await view.get('#bank-owner-reason').setValue(reason)

    let finishOldRead!: (response: Response) => void
    const pending = new Promise<Response>((resolve) => { finishOldRead = resolve })
    fetchMock.mockImplementationOnce((input, init) => {
      expect(input).toBe(classificationPath)
      expect(init?.method ?? 'GET').toBe('GET')
      return pending
    })
    await button(view, 'Review bank entry').trigger('click')
    expect(bankPanel(view).text()).toContain('Loading saved details')

    fetchMock.mockRejectedValueOnce(new TypeError('Response lost after committing the revision'))
    await submit(view, 'Save owner movement')
    const revised = { ...created, version: 2, amount: manual.amount, action: 'REVISE', reason } satisfies MovementRevision
    stale(ownerDetailPath, 'PATCH', 'BANK_OWNER_MOVEMENT_VERSION_CONFLICT', 2)
    respond(ownerDetailPath, 'GET', { current: revised, history: [created, revised] } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [revised], contributions: revised.amount }))
    await submit(view, 'Save owner movement')

    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('ol > li')).toHaveLength(2)
    expect(view.get<HTMLTextAreaElement>('#bank-owner-reason').element.value).toBe(reason)
    expect(requests(classificationPath, 'GET')).toHaveLength(1)
    respond(classificationPath, 'GET', review({ manual_candidates: [revised] }))
    finishOldRead(new Response(JSON.stringify(review())))
    await flushPromises()

    expect(button(bankPanel(view), 'Link manual evidence').element.disabled).toBe(false)
    expect(requests(classificationPath, 'GET')).toHaveLength(2)
    expect(requests(ownerPath, 'GET')).toHaveLength(2)
    expect(requests(ownerDetailPath, 'PATCH').map(body => body.expected_version)).toEqual([1, 1])
  })

  it('links and unlinks the pre-opening €120 movement with both versions and original evidence retained', async () => {
    const ownerTotal = ownerList({ items: [manual], contributions: '120.00' })
    initialLedger([bankEntry], ownerTotal)
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({ manual_candidates: [manual] }))

    expect(bankPanel(view).text()).toContain('Unclassified')
    expect(bankPanel(view).text()).toContain('€0 additional bank effect')
    expect(bankPanel(view).text()).toContain('No classification changes recorded')
    expect(bankPanel(view).get('button[aria-label*="owner-evidence.csv"]').text()).toContain('Row 4')
    expect(bankPanel(view).get('button[aria-label*="supporting-statement.pdf"]').text()).toContain('2')
    await button(view, 'Link manual evidence').trigger('click')
    expect(button(view, 'Confirm evidence link').element.disabled).toBe(true)
    await chooseBankOption(view, 'bank-entry-manual', manual.id)
    expect(bankPanel(view).text()).toContain('Private statement line 3')
    expect(button(view, 'Confirm evidence link').element.disabled).toBe(true)
    await view.get('#bank-entry-reason').setValue('Matched the original records')

    const linked: Movement = { ...manual, version: 2, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' }
    const linkDecision: Decision = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL',
      reason: 'Matched the original records', actor_id: actor, changed_at: '2026-02-04T11:20:00Z',
      manual_movement_id: manual.id, recognized_date: manual.movement_date, opening_version: 1,
    }
    respond(linkPath, 'POST', review({
      current: linkDecision, history: [linkDecision], linked_manual_movement: linked,
    }))
    respond(ownerPath, 'GET', { ...ownerTotal, items: [linked] } satisfies Bank['BankOwnerMovementList'])
    await submit(view, 'Confirm evidence link')

    expect(requests(linkPath, 'POST')).toEqual([{
      expected_version: 0, expected_movement_version: 1, manual_movement_id: manual.id,
      reason: 'Matched the original records',
    } satisfies Bank['BankOwnerHistoryLink']])
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)
    expect(ownerPanel(view).get('tbody tr').text()).toContain('Manual with bank evidence')
    expect(bankPanel(view).text()).toContain('count as one owner movement')
    expect(bankPanel(view).text()).toContain('Manual evidence linked')
    expect(bankPanel(view).text()).toContain('Opening balance version 1')
    expect(view.get('[data-source-id="' + account.id + '"]').text()).toContain('EUR 1000.00')

    await button(view, 'Unlink manual evidence').trigger('click')
    expect(button(view, 'Confirm unlink').element.disabled).toBe(true)
    expect(bankPanel(view).text()).toContain('returns the bank entry to Unclassified')
    await view.get('#bank-entry-reason').setValue('The same-value row was the competing record')
    const unlinkDecision: Decision = {
      ...unclassified, version: 2, action: 'UNLINK_MANUAL', actor_id: actor, opening_version: 1,
      changed_at: '2026-02-04T11:30:00Z', reason: 'The same-value row was the competing record',
    }
    const restored = { ...manual, version: 3 }
    respond(unlinkPath, 'POST', review({
      current: unlinkDecision, history: [linkDecision, unlinkDecision], manual_candidates: [restored],
    }))
    respond(ownerPath, 'GET', { ...ownerTotal, items: [restored] } satisfies Bank['BankOwnerMovementList'])
    await submit(view, 'Confirm unlink')

    expect(requests(unlinkPath, 'POST')).toEqual([{
      expected_version: 1, expected_movement_version: 2, reason: 'The same-value row was the competing record',
    } satisfies Bank['BankOwnerHistoryUnlink']])
    expect(bankPanel(view).text()).toContain('Current classificationUnclassified')
    expect(bankPanel(view).text()).toContain('Manual evidence linked')
    expect(bankPanel(view).text()).toContain('Manual evidence unlinked')
    expect(bankPanel(view).text()).toContain('The same-value row was the competing record')
    expect(bankPanel(view).text()).toContain(actor)
    expect(bankPanel(view).text()).toContain('owner-evidence.csv')
    expect(bankPanel(view).text()).toContain('supporting-statement.pdf')
    expect(bankPanel(view).text()).not.toContain('Linked manual owner movement')
    expect(button(view, 'Link manual evidence').element.disabled).toBe(false)
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)
    expect(view.get('[data-source-id="' + account.id + '"]').text()).toContain('EUR 1000.00')
  })

  it('explains the transaction-date match across year and opening boundaries before and after linking', async () => {
    const yearEndMovement: Movement = { ...manual, movement_date: '2025-12-31' }
    const entry: LedgerEntry = {
      ...bankEntry, booking_date: '2026-01-02', value_date: '2026-01-01', transaction_date: '2025-12-31',
    }
    const openingSource: Bank['BankSourceRead'] = {
      ...account, opening: { ...account.opening!, opening_date: '2026-01-01' },
    }
    const annual = ownerList({ year: 2025, items: [yearEndMovement], contributions: '120.00' })
    initialLedger([entry], ownerList({ items: [yearEndMovement], contributions: '120.00' }), openingSource)
    const view = await setup()
    await flushPromises()
    await view.get('#bank-owner-year').setValue('2025')
    respond(`${ownerPath}?year=2025`, 'GET', annual)
    await submit(view, 'Apply year')

    const evidence = { ...firstObservation, booking_date: entry.booking_date,
      value_date: '2026-01-01', transaction_date: '2025-12-31' }
    const candidate = review({
      entry, bank_effect: 'BOOKED', observations: [{ original: evidence, reviewed: evidence }],
      manual_candidates: [yearEndMovement], manual_link_dates: [
        { kind: 'BOOKING', date: '2026-01-02' },
        { kind: 'VALUE', date: '2026-01-01' },
        { kind: 'TRANSACTION', date: '2025-12-31' },
      ],
    })
    await openBankReview(view, candidate)
    await button(view, 'Link manual evidence').trigger('click')
    expect(bankPanel(view).text()).not.toContain('Owner equity date')
    await chooseBankOption(view, 'bank-entry-manual', yearEndMovement.id)
    expect(bankPanel(view).text()).toContain('Owner equity date2025-12-31')
    expect(bankPanel(view).text()).toContain('Booking date2026-01-02')
    expect(bankPanel(view).text()).toContain('Value date2026-01-01')
    expect(bankPanel(view).text()).toContain('Matching bank date evidenceTransaction date')
    expect(bankPanel(view).text()).toContain('The manual date sets the owner movement’s reporting year.')
    expect(bankPanel(view).text()).toContain('Included in bank movements.')
    expect(button(view, 'Confirm evidence link').element.disabled).toBe(true)
    const reason = 'Reviewed the same deposit across transaction and booking dates.'
    await view.get('#bank-entry-reason').setValue(reason)

    const linked: Movement = { ...yearEndMovement, version: 2, bank_entry_id: entry.id, bank_effect: 'BOOKED' }
    const linkDecision: Decision = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL',
      reason, actor_id: actor, changed_at: '2026-02-16T09:15:00Z', manual_movement_id: linked.id,
      recognized_date: entry.booking_date, opening_version: 1,
    }
    respond(linkPath, 'POST', {
      ...candidate, current: linkDecision, history: [linkDecision], linked_manual_movement: linked, manual_candidates: [],
    } satisfies Review)
    respond(`${ownerPath}?year=2025`, 'GET', { ...annual, items: [linked] })
    await submit(view, 'Confirm evidence link')
    expect(requests(linkPath, 'POST')).toEqual([{
      expected_version: 0, expected_movement_version: 1, manual_movement_id: linked.id, reason,
    } satisfies Bank['BankOwnerHistoryLink']])
    expect(bankPanel(view).text()).toContain('Bank entry review saved.')
    expect(bankPanel(view).text()).toContain('Owner equity date2025-12-31')
    expect(bankPanel(view).text()).toContain('Recognized bank date2026-01-02')
    expect(bankPanel(view).text()).toContain('Matching bank date evidenceTransaction date')
    expect(bankPanel(view).text()).toContain('Opening balance version 1')
    expect(bankPanel(view).text()).toContain(reason)
    expect(ownerPanel(view).text()).toContain('Annual book contributions120.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(1)

    await view.get('#bank-owner-year').setValue('2026')
    respond(`${ownerPath}?year=2026`, 'GET', ownerList({ year: 2026 }))
    await submit(view, 'Apply year')
    expect(ownerPanel(view).text()).toContain('Annual book contributions0.00 EUR')
    expect(ownerPanel(view).findAll('tbody tr')).toHaveLength(0)
  })

  it('separates original bank values and location from the confirmed review, including a missing original row', async () => {
    const reviewed = {
      ...firstObservation, description: 'Reviewer supplied description', reference: 'REVIEW_NOTE_ONLY',
    } satisfies Bank['BankPostingObservation']
    const original = {
      ...firstObservation, location: { kind: 'ROW', row: 2 }, description: 'CSV bank original description', reference: null,
    } satisfies Bank['BankOriginalObservation']
    const withMissingOriginal = { ...reviewed, import_id: secondObservation.import_id, filename: 'later-evidence.csv' }
    initialLedger([bankEntry])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({
      entry: { ...bankEntry, description: reviewed.description },
      observations: [{ reviewed, original }, { reviewed: withMissingOriginal, original: null }],
    }))
    const evidence = bankPanel(view).get('section[aria-labelledby="bank-entry-observations"]')
    const comparisons = evidence.findAll('ul > li')
    const originalPane = comparisons[0].get('h5').element.parentElement!
    const reviewedPane = comparisons[0].findAll('h5')[1].element.parentElement!
    expect(originalPane.textContent).toContain('Original bank values')
    expect(originalPane.textContent).toContain('Source locationRow 2')
    expect(originalPane.textContent).toContain('CSV bank original description')
    expect(originalPane.textContent).toContain('ReferenceUnknown')
    expect(originalPane.textContent).not.toContain(reviewed.description)
    expect(originalPane.textContent).not.toContain(reviewed.reference)
    expect(reviewedPane.textContent).toContain('Confirmed review values')
    expect(reviewedPane.textContent).toContain('Source locationRow 4')
    expect(reviewedPane.textContent).toContain(reviewed.description)
    expect(reviewedPane.textContent).toContain(reviewed.reference)
    expect(comparisons[1].get('h5').element.parentElement?.textContent)
      .toContain('The original row or entry could not be identified.')
    expect(comparisons[1].get('button').attributes('aria-label')).toBe('Open original later-evidence.csv')

    const originalButton = comparisons[0].get('button[aria-label="Open original owner-evidence.csv at Row 2"]')
    const path = `/api/v1/bank/imports/${reviewed.import_id}/original`
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    try {
      respond(path, 'GET', { detail: 'Unavailable' }, 503)
      await originalButton.trigger('click')
      await flushPromises()
      expect(comparisons[0].get('[role="alert"]').text()).toContain(en.bankImport.downloadFailed)
      fetchMock.mockImplementationOnce(async (input, init) => {
        expect(input).toBe(path)
        expect(init?.credentials).toBe('include')
        return new Response('CSV bank original description')
      })
      await originalButton.trigger('click')
      await flushPromises()
      expect(comparisons[0].find('[role="alert"]').exists()).toBe(false)
      expect(download).toHaveBeenCalledOnce()
    } finally {
      download.mockRestore()
    }
    expect(requests(path, 'GET')).toHaveLength(2)
  })

  it('keeps a classification draft on a stale version and requires review after a successful refresh', async () => {
    const entryWithoutBooking = { ...bankEntry, amount: '-120.00', booking_date: null }
    initialLedger([entryWithoutBooking])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({ entry: entryWithoutBooking, reimbursement_category: 'PRIVATE_REIMBURSEMENT', bank_effect: 'UNKNOWN', manual_link_dates: [] }))
    expect(bankPanel(view).findAll('button').map(item => item.text())).not.toContain('Link manual evidence')
    await button(view, 'Classify entry').trigger('click')
    const select = bankSelect(view, 'bank-entry-classification')
    expect(select.props('options').find(option => option.value === 'OWNER_DRAWING')?.disabled).toBe(true)
    expect(select.props('options').find(option => option.value === 'BUSINESS_PAYMENT')?.disabled).toBe(false)
    await chooseBankOption(view, 'bank-entry-classification', 'PRIVATE_REIMBURSEMENT')
    await view.get('#bank-entry-reason').setValue('Settles the amount advanced from a private card')
    respond(classificationPath, 'PUT', {
      detail: {
        code: 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT', current_version: 1,
        current_movement_version: null, current_counterpart_version: null,
      },
    } satisfies Bank['BankDecisionConflictResponse'], 409)
    respond(classificationPath, 'GET', { detail: 'Unavailable' }, 503)
    await submit(view, 'Save classification')

    expect(bankPanel(view).text()).toContain('The saved bank classification changed')
    expect(bankPanel(view).text()).toContain('Could not load the latest details')
    expect(select.props('value')).toBe('PRIVATE_REIMBURSEMENT')
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value)
      .toBe('Settles the amount advanced from a private card')
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    expect(requests(classificationPath, 'PUT')).toHaveLength(1)

    const current: Decision = {
      ...unclassified, version: 1, classification: 'PLATFORM_SETTLEMENT', action: 'CLASSIFY',
      reason: 'Imported as platform movement', actor_id: actor, changed_at: '2026-02-04T11:20:00Z',
    }
    respond(classificationPath, 'GET', review({
      entry: entryWithoutBooking, reimbursement_category: 'PRIVATE_REIMBURSEMENT', bank_effect: 'UNKNOWN', manual_link_dates: [], current, history: [current],
    }))
    respond(ownerPath, 'GET', ownerList())
    await button(view, 'Retry').trigger('click')
    await flushPromises()
    expect(bankPanel(view).text()).toContain('Current classificationPlatform settlement')
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    await button(view, 'Use latest versions').trigger('click')

    const accepted: Decision = {
      ...current, version: 2, classification: 'PRIVATE_REIMBURSEMENT',
      reason: 'Settles the amount advanced from a private card',
    }
    respond(classificationPath, 'PUT', review({
      entry: entryWithoutBooking, reimbursement_category: 'PRIVATE_REIMBURSEMENT', bank_effect: 'UNKNOWN', manual_link_dates: [], current: accepted, history: [current, accepted],
    }))
    respond(ownerPath, 'GET', ownerList())
    await submit(view, 'Save classification')
    expect(requests(classificationPath, 'PUT')).toEqual([
      { expected_version: 0, classification: 'PRIVATE_REIMBURSEMENT', reason: accepted.reason },
      { expected_version: 1, classification: 'PRIVATE_REIMBURSEMENT', reason: accepted.reason },
    ])
    expect(bankPanel(view).text()).toContain('Current classificationPrivate advance reimbursement')
    expect(ownerPanel(view).text()).toContain('No bank or manual owner movements for this period.')
  })

  it('does not retarget a pending unlink that was concurrently relinked to a different owner movement', async () => {
    const linked: Movement = { ...manual, version: 2, bank_entry_id: bankEntry.id, bank_effect: 'PRE_OPENING' }
    const linkedDecision: Decision = {
      ...unclassified, version: 1, classification: 'OWNER_CONTRIBUTION', action: 'LINK_MANUAL',
      manual_movement_id: linked.id, reason: 'Original matching record',
    }
    initialLedger([bankEntry], ownerList({ items: [linked], contributions: '120.00' }))
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({ current: linkedDecision, linked_manual_movement: linked }))
    await button(view, 'Unlink manual evidence').trigger('click')
    await view.get('#bank-entry-reason').setValue('Review the first linked record')
    const differentMovement: Movement = {
      ...linked, id: '42000000-0000-4000-8000-000000000099', explanation: 'A different movement',
    }
    respond(unlinkPath, 'POST', {
      detail: { code: 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT', current_version: 3 },
    } satisfies Bank['BankDecisionConflictResponse'], 409)
    respond(classificationPath, 'GET', review({
      current: { ...linkedDecision, version: 3, manual_movement_id: differentMovement.id },
      linked_manual_movement: differentMovement,
    }))
    respond(ownerPath, 'GET', ownerList({ items: [differentMovement], contributions: '120.00' }))
    await submit(view, 'Confirm unlink')
    expect(bankPanel(view).text()).toContain('A different movement')
    expect(bankPanel(view).text()).toContain('The selected record is no longer available')
    expect(view.get<HTMLTextAreaElement>('#bank-entry-reason').element.value).toBe('Review the first linked record')
    await button(view, 'Use latest versions').trigger('click')
    expect(button(view, 'Confirm unlink').element.disabled).toBe(true)
    expect(requests(unlinkPath, 'POST')).toHaveLength(1)
  })

  it('pairs and unpairs two opposite entries using the chosen counterpart and its current version', async () => {
    initialLedger([transferDebit, transferCredit])
    const view = await setup()
    await flushPromises()
    await openBankReview(view, review({
      entry: transferDebit, bank_effect: 'BOOKED', transfer_candidates: [{ entry: transferCredit, version: 4 }],
    }))
    await button(view, 'Classify entry').trigger('click')
    await chooseBankOption(view, 'bank-entry-classification', 'INTERNAL_TRANSFER')
    await view.get('#bank-entry-reason').setValue('Moved funds to business savings')
    expect(button(view, 'Save classification').element.disabled).toBe(true)
    expect(bankSelect(view, 'bank-entry-counterpart').props('options').map(option => option.label).join(' ')).toContain('Business savings')
    expect(bankSelect(view, 'bank-entry-counterpart').props('options').map(option => option.label).join(' ')).toContain('24.00 EUR')
    await chooseBankOption(view, 'bank-entry-counterpart', transferCredit.id)
    const paired: Decision = {
      ...unclassified, version: 1, classification: 'INTERNAL_TRANSFER', action: 'CLASSIFY',
      reason: 'Moved funds to business savings', recognized_date: transferCredit.booking_date,
      counterpart_entry_id: transferCredit.id, actor_id: actor, changed_at: '2026-02-04T11:20:00Z',
    }
    respond(classificationPath, 'PUT', review({
      entry: transferDebit, bank_effect: 'BOOKED', current: paired, history: [paired],
      transfer_counterpart: { entry: transferCredit, version: 5 },
    }))
    respond(ownerPath, 'GET', ownerList())
    await submit(view, 'Save classification')
    expect(bankPanel(view).text()).toContain('Paired bank entry')
    expect(bankPanel(view).text()).toContain('zero consolidated effect')
    expect(bankPanel(view).text()).toContain('Funds from current account')

    await button(view, 'Unpair transfer').trigger('click')
    expect(button(view, 'Confirm unpair').element.disabled).toBe(true)
    await view.get('#bank-entry-reason').setValue('Use the correct credit entry')
    const unpaired: Decision = {
      ...paired, version: 2, classification: 'UNCLASSIFIED', counterpart_entry_id: null,
      reason: 'Use the correct credit entry',
    }
    respond(classificationPath, 'PUT', review({
      entry: transferDebit, bank_effect: 'BOOKED', current: unpaired, history: [paired, unpaired],
    }))
    respond(ownerPath, 'GET', ownerList())
    await submit(view, 'Confirm unpair')

    expect(requests(classificationPath, 'PUT')).toEqual([
      {
        expected_version: 0, expected_counterpart_version: 4, counterpart_entry_id: transferCredit.id,
        classification: 'INTERNAL_TRANSFER', reason: paired.reason,
      },
      {
        expected_version: 1, expected_counterpart_version: 5, classification: 'UNCLASSIFIED', reason: unpaired.reason,
      },
    ])
    expect(bankPanel(view).text()).toContain('Current classificationUnclassified')
    expect(bankPanel(view).text()).toContain('Use the correct credit entry')
    expect(bankPanel(view).text()).not.toContain('Paired bank entry')
  })

  it('preserves a stale manual revision and retains the reasoned void in the audit trail', async () => {
    const created: MovementRevision = {
      ...manual, action: 'CREATE', reason: manual.explanation, actor_id: actor,
      changed_at: '2026-02-04T11:01:00Z',
    }
    initialLedger([], ownerList({ items: [manual], contributions: '120.00' }))
    const view = await setup()
    await flushPromises()
    respond(ownerDetailPath, 'GET', { current: manual, history: [created] } satisfies Bank['BankOwnerMovementDetail'])
    await button(view, 'View owner movement').trigger('click')
    await flushPromises()
    await button(view, 'Revise owner movement').trigger('click')
    await view.get('#bank-owner-date.n-date-picker input').setValue('2026-01-02')
    await view.get('#bank-owner-amount').setValue('125.00')
    await view.get('#bank-owner-reason').setValue('Corrected against exact payment')
    respond(ownerDetailPath, 'PATCH', {
      detail: { code: 'BANK_OWNER_MOVEMENT_VERSION_CONFLICT', current_version: 2 },
    } satisfies Bank['BankDecisionConflictResponse'], 409)
    const newer: MovementRevision = {
      ...created, version: 2, action: 'REVISE', explanation: 'Staff corrected the narrative',
      reason: 'Found supporting documentation',
    }
    respond(ownerDetailPath, 'GET', { current: newer, history: [created, newer] } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [newer], contributions: newer.amount }))
    await submit(view, 'Save owner movement')

    expect(ownerPanel(view).text()).toContain('Staff corrected the narrative')
    expect(view.get<HTMLInputElement>('#bank-owner-date.n-date-picker input').element.value).toBe('2026-01-02')
    expect(view.get<HTMLInputElement>('#bank-owner-amount').element.value).toBe('125.00')
    expect(view.get<HTMLTextAreaElement>('#bank-owner-reason').element.value).toBe('Corrected against exact payment')
    expect(button(view, 'Save owner movement').element.disabled).toBe(true)
    await button(view, 'Use latest versions').trigger('click')

    const revised: MovementRevision = {
      ...created, version: 3, action: 'REVISE', movement_date: '2026-01-02', amount: '125.00',
      reason: 'Corrected against exact payment',
    }
    respond(ownerDetailPath, 'PATCH', {
      current: revised, history: [created, newer, revised],
    } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList({ items: [revised], contributions: '125.00' }))
    await submit(view, 'Save owner movement')
    expect(requests(ownerDetailPath, 'PATCH').map(body => body.expected_version)).toEqual([1, 2])
    expect(ownerPanel(view).text()).toContain('Bank and manual contributions125.00 EUR')

    await button(view, 'Void owner movement').trigger('click')
    expect(button(view, 'Confirm void').element.disabled).toBe(true)
    await view.get('#bank-owner-reason').setValue('Record belongs to another year under review')
    const voided: MovementRevision = {
      ...revised, version: 4, action: 'VOID', status: 'VOID', reason: 'Record belongs to another year under review',
    }
    respond(`${ownerDetailPath}/void`, 'POST', {
      current: voided, history: [created, newer, revised, voided],
    } satisfies Bank['BankOwnerMovementDetail'])
    respond(ownerPath, 'GET', ownerList())
    await submit(view, 'Confirm void')

    expect(requests(`${ownerDetailPath}/void`, 'POST')).toEqual([
      { expected_version: 3, reason: voided.reason } satisfies Bank['BankDecisionVersionRequest'],
    ])
    expect(ownerPanel(view).text()).toContain('No bank or manual owner movements for this period.')
    expect(ownerPanel(view).text()).toContain('Voided · Version 4')
    expect(ownerPanel(view).text()).toContain(voided.reason)

    await button(view, 'Close owner movement details').trigger('click')
    view.unmount()
    initialLedger([])
    const reloaded = await setup()
    await flushPromises()
    expect(ownerPanel(reloaded).findAll('tbody tr')).toHaveLength(0)
    expect(ownerPanel(reloaded).text()).toContain('Bank and manual contributions0.00 EUR')
    const checkbox = ownerPanel(reloaded).get('[role="checkbox"]')
    expect(checkbox.text()).toBe('Show voided owner movements')
    expect(checkbox.attributes('aria-checked')).toBe('false')
    await reloaded.get('#bank-owner-year').setValue('2026')
    respond(`${ownerPath}?year=2026`, 'GET', ownerList({ year: 2026 }))
    await submit(reloaded, 'Apply year')
    respond(`${ownerPath}?year=2026&include_voided=true`, 'GET', ownerList({ year: 2026, items: [voided] }))
    await checkbox.trigger('click')
    await flushPromises()
    expect(ownerPanel(reloaded).get('tbody tr').text()).toContain('Voided')
    expect(ownerPanel(reloaded).text()).toContain('Annual book contributions0.00 EUR')
    expect(ownerPanel(reloaded).text()).toContain('Owner drawings0.00 EUR')
    respond(ownerDetailPath, 'GET', {
      current: voided, history: [created, newer, revised, voided],
    } satisfies Bank['BankOwnerMovementDetail'])
    await button(reloaded, 'View owner movement').trigger('click')
    await flushPromises()
    expect(ownerPanel(reloaded).text()).toContain('StatusVoided')
    expect(ownerPanel(reloaded).text()).toContain('Recorded · Version 1')
    const voidRevision = ownerPanel(reloaded).findAll('ol > li').at(-1)!
    expect(voidRevision.text()).toContain('Voided · Version 4')
    expect(voidRevision.text()).toContain('Amount (EUR)125.00')
    expect(voidRevision.text()).toContain(voided.reason)
    expect(voidRevision.text()).toContain(actor)
    expect(voidRevision.get('time').attributes('datetime')).toBe(voided.changed_at)
    expect(ownerPanel(reloaded).findAll('button').map(item => item.text())).not.toContain('Revise owner movement')
  })
})

it('shows both long classifications and follows the return and original reimbursement in either direction', async () => {
  const original = { ...transferDebit, amount: '-130.00', description: 'Reimbursement' }
  const returned = {
    ...bankEntry, id: transferCredit.id, amount: '9.00', booking_date: '2026-03-04', description: 'Return of excess',
  }
  const originalReview = review({
    entry: original, current: { ...unclassified, version: 1, classification: 'PRIVATE_REIMBURSEMENT' },
    reimbursement_returns: [{ entry: returned, version: 1 }],
  })
  initialLedger([original])
  const view = await setup()
  await openBankReview(view, originalReview)
  const classification = () => bankPanel(view).get('.bank-entry-classification').text()
  expect(classification()).toBe('Private advance reimbursement')
  expect(bankPanel(view).text()).toContain('Recorded reimbursement returns')
  const openReturn = button(view, 'Open return')
  expect(openReturn.find('.n-button__border').exists()).toBe(true)
  respond(`${entriesPath}/${returned.id}/classification`, 'GET', review({
    entry: returned, current: {
      ...unclassified, version: 1, classification: 'REIMBURSEMENT_RETURN',
      reimbursement: { entry_id: original.id, version: 1 },
    },
    reimbursement_candidates: [{ entry: original, version: 1 }],
  }))
  await openReturn.trigger('click')
  await flushPromises()
  expect(classification()).toBe('Return of excess reimbursement')
  respond(classificationPath, 'GET', originalReview)
  await button(view, 'Open original reimbursement').trigger('click')
  await flushPromises()
  expect(classification()).toBe('Private advance reimbursement')
})

it('retains the return draft after an original revision conflict and sends the explicitly reselected version', async () => {
  const returned = { ...bankEntry, amount: '9.00', description: 'Excess returned' }
  const original = {
    ...transferDebit, id: transferCredit.id, amount: '-130.00', booking_date: '2026-01-02',
    description: 'Synthetic reimbursement ' + 'R'.repeat(260),
  }
  const duplicate = { ...original, id: actor }
  const snapshot = (version: number) => review({
    entry: returned, reimbursement_category: 'REIMBURSEMENT_RETURN',
    reimbursement_candidates: [{ entry: duplicate, version }, { entry: original, version }],
  })
  initialLedger([returned])
  const view = await setup()
  await openBankReview(view, snapshot(1))
  await button(view, 'Classify entry').trigger('click')
  const select = bankSelect(view, 'bank-entry-classification')
  expect(select.props('options').find(option => option.value === 'PRIVATE_REIMBURSEMENT')?.disabled).toBe(true)
  await chooseBankOption(view, 'bank-entry-classification', 'REIMBURSEMENT_RETURN')
  expect(bankPanel(view).text()).toContain('For a supplier refund')
  const input = view.get<HTMLInputElement>('#bank-reimbursement-reference')
  input.element.focus()
  await input.trigger('keydown', { key: 'ArrowDown', code: 'ArrowDown' })
  await flushPromises()
  const options = [...document.body.querySelectorAll<HTMLElement>('.n-base-select-option')]
    .filter(item => item.textContent?.includes(original.description))
  expect(options).toHaveLength(2)
  expect(options.map(item => item.textContent)).toEqual([
    expect.stringContaining(duplicate.id), expect.stringContaining(original.id),
  ])
  expect(options[1]!.classList.contains('bank-reimbursement-option')).toBe(true)
  options[1]!.click()
  await flushPromises()
  expect(bankPanel(view).text()).toContain(`Bank entry ID: ${original.id}`)
  expect(bankPanel(view).text()).not.toContain(duplicate.id)
  await view.get('#bank-entry-reason').setValue('Company was over-reimbursed by nine euros')
  stale(classificationPath, 'PUT', 'BANK_REIMBURSEMENT_VERSION_CONFLICT', 0)
  respond(classificationPath, 'GET', snapshot(2))
  respond(ownerPath, 'GET', ownerList())
  await submit(view, 'Save classification')
  expect(bankPanel(view).text()).toContain('The original reimbursement changed')
  await button(view, 'Use latest versions').trigger('click')
  expect(button(view, 'Save classification').element.disabled).toBe(true)
  expect(view.get<HTMLInputElement>('#bank-entry-reason').element.value)
    .toBe('Company was over-reimbursed by nine euros')
  await chooseBankOption(view, 'bank-reimbursement-reference', `${original.id}:2`)
  const saved = {
    ...unclassified, version: 1, classification: 'REIMBURSEMENT_RETURN',
    reimbursement: { entry_id: original.id, version: 2 },
  } satisfies Decision
  respond(classificationPath, 'PUT', { ...snapshot(2), current: saved, history: [saved] })
  respond(ownerPath, 'GET', ownerList())
  await submit(view, 'Save classification')
  expect(requests(classificationPath, 'PUT').map(request => request.reimbursement)).toEqual([
    { entry_id: original.id, version: 1 }, { entry_id: original.id, version: 2 },
  ])
  expect(bankPanel(view).text()).toContain(`Original reimbursement ${original.id}, version 2`)
})


it.each([true, false])('clears a saved reimbursement reference with Enter (candidate present: %s)', async candidatePresent => {
  const returned = { ...bankEntry, amount: '9.00' }
  const original = { ...transferDebit, id: transferCredit.id, amount: '-130.00' }
  const current = {
    ...unclassified, version: 1, classification: 'REIMBURSEMENT_RETURN',
    reimbursement: { entry_id: original.id, version: 2 },
  } satisfies Decision
  const snapshot = review({
    entry: returned, reimbursement_category: 'REIMBURSEMENT_RETURN', current,
    reimbursement_candidates: candidatePresent ? [{ entry: original, version: 2 }] : [],
  })
  initialLedger([returned])
  const view = await setup('zh')
  respond(classificationPath, 'GET', snapshot)
  await button(view, zh.bankDecision.reviewEntry).trigger('click')
  await flushPromises()
  await button(view, zh.bankDecision.classifyEntry).trigger('click')
  await chooseBankOption(view, 'bank-entry-classification', 'REIMBURSEMENT_RETURN')
  const reason = '保留这笔多报销退回的说明'
  await view.get('#bank-entry-reason').setValue(reason)
  const clear = button(view, zh.bankDecision.clearReimbursement)
  clear.element.focus()
  expect(document.activeElement).toBe(clear.element)
  await clear.trigger('keydown', { key: 'Enter', code: 'Enter' })
  await flushPromises()
  expect(document.activeElement).toBe(view.get('#bank-reimbursement-reference').element)
  expect(view.get<HTMLInputElement>('#bank-entry-reason').element.value).toBe(reason)
  expect(requests(classificationPath, 'PUT')).toHaveLength(0)
  respond(classificationPath, 'PUT', {
    ...snapshot, current: { ...current, version: 2, reimbursement: null, reason },
  })
  respond(ownerPath, 'GET', ownerList())
  await submit(view, zh.bankDecision.saveClassification)
  expect(requests(classificationPath, 'PUT')).toEqual([
    { expected_version: 1, classification: 'REIMBURSEMENT_RETURN', reason },
  ])
})
