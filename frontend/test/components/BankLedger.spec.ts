import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { createPinia } from 'pinia'
import { NSelect } from 'naive-ui'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import { withBankWorklist } from '../fixtures/bankWorklist'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import type { components } from '../../src/api/schema'
import { closedBookConflict } from '../fixtures/closedBookConflict'

type Bank = components['schemas']
type Source = Bank['BankSourceRead']

const sourcesPath = '/api/v1/bank/sources'
const entriesPath = '/api/v1/bank/entries?include_entries=false'
const first: Source = {
  id: '11111111-1111-4111-8111-111111111111',
  label: 'First account',
  iban: 'NL69TEST0000000001',
  currency: 'EUR',
  replaces_source_id: null,
  opening: null,
}
const second: Source = {
  ...first,
  id: '22222222-2222-4222-8222-222222222222',
  label: 'Replacement account',
  iban: 'NL42TEST0000000002',
  replaces_source_id: first.id,
}
const confirmPath = `${sourcesPath}/${first.id}/opening/confirm`
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function reply(path: string, method: string, data: object, status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(path)
    expect(init?.method ?? 'GET').toBe(method)
    return new Response(JSON.stringify(data), { status })
  })
}

function savedOpening(source: Source, version: number, balance: string, date = '2026-01-01', accountOpenedOn?: string | null): Source {
  return {
    ...source,
    opening: {
      version, balance, opening_date: date, confirmed_at: '2026-11-29T12:00:00Z',
      ...(accountOpenedOn === undefined ? {} : { account_opened_on: accountOpenedOn }),
    },
  }
}

function ledgerSnapshot(sources: Source[]): Bank['BankLedgerRead'] {
  return {
    entries: [],
    sources,
    balances: sources.map(source => ({
      source_id: source.id,
      currency: source.currency,
      balance: source.opening?.balance ?? null,
      balance_as_of: source.opening?.opening_date ?? null,
      verification_state: source.opening ? 'OPENING_CONFIRMED' : 'MISSING_OPENING',
      coverage_start: null,
      coverage_end: null,
    })),
  }
}

function reads(sources: Source[]) {
  reply(entriesPath, 'GET', ledgerSnapshot(sources))
}

async function setup(locale = 'en', linkedAccountId?: string, hash = '') {
  const router = hash ? createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', name: 'bank-ledger', component: BankLedger }],
  }) : null
  await router?.push({ path: '/', hash })
  wrapper = mount(BankLedger, {
    attachTo: document.body,
    props: { linkedAccountId },
    global: {
      plugins: [
        ...(router ? [router] : []), createPinia(), createI18n({ legacy: false, locale, messages: { en, zh } }),
      ],
      stubs: { RouterLink: RouterLinkStub, BankOwnerMovements: true, teleport: !hash },
    },
  })
  await flushPromises()
  const accounts = wrapper.find('[data-bank-accounts]')
  if (accounts.exists() && accounts.attributes('aria-expanded') === 'false') await accounts.trigger('click')
  return wrapper
}

function postedBodies(path: string) {
  return fetchMock.mock.calls
    .filter(([url, options]) => url === path && options?.method === 'POST')
    .map(([, options]) => JSON.parse(options?.body as string))
}

async function showOpeningEvidence(view: VueWrapper) {
  const toggle = view.get('[data-bank-opening-evidence]')
  if (toggle.attributes('aria-expanded') === 'false') await toggle.trigger('click')
}

async function chooseReplacement(view: VueWrapper, source: Source) {
  const input = view.get('#bank-replacement')
  await input.trigger('click')
  await input.setValue(source.iban)
  await input.trigger('keydown', { key: 'Enter' })
  await flushPromises()
}

beforeEach(() => {
  fetchMock.mockReset()
  fetchMock.mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', withBankWorklist(fetchMock))
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('Bank ledger account setup', () => {
  it('opens the baseline editor for the registered account missing its opening', async () => {
    reads([first, second])
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await setup('en', second.id, '#bank-account-opening')
    const date = document.querySelector('#bank-opening-date')
    expect(date?.querySelector('input')).not.toBeNull()
    expect(focus.mock.instances.some(element => element instanceof HTMLElement && date?.contains(element))).toBe(true)
    focus.mockRestore()
    expect(document.querySelector('.bank-opening-account')?.textContent).toBe(`${second.label} · ${second.iban}`)
    expect(document.body.textContent).toContain(en.bankLedger.openingDateHint)
  })

  it('focuses the specific account linked from book evidence after loading', async () => {
    reads([first, second])
    const view = await setup('en', second.id)
    await flushPromises()
    expect(document.activeElement).toBe(view.get(`[data-source-id="${second.id}"]`).element)
  })

  it('registers the first account and distinguishes missing opening from empty entries', async () => {
    reads([])
    const view = await setup()
    await flushPromises()
    expect(view.text()).toContain('No bank accounts yet')
    expect(view.text()).toContain('No posted bank entries')
    expect(view.getComponent(RouterLinkStub).props('to')).toEqual({ name: 'bank-imports' })
    await view.get('#bank-add-account').trigger('click')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    expect(view.find('#bank-replacement').exists()).toBe(false)

    await view.get('#bank-label').setValue(first.label)
    await view.get('#bank-iban').setValue('nl69 test 0000 0000 01')
    reply(sourcesPath, 'POST', first)
    reads([first])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(sourcesPath)).toEqual([{
      label: first.label,
      iban: 'nl69 test 0000 0000 01',
      replaces_source_id: null,
    }])
    expect(view.text()).toContain(first.iban)
    expect(view.text()).toContain('Use Confirm opening to enter the opening date and balance.')
    expect(view.text()).toContain('Opening balance missing')
    expect(view.text()).toContain('Unknown')
    expect(view.text()).toContain('No posted bank entries')
    expect(view.find('time').exists()).toBe(false)
  })

  it('registers a replacement while keeping the previous account and its dated balance visible', async () => {
    const old = savedOpening(first, 1, '100.00')
    reads([old])
    const view = await setup('zh')
    await flushPromises()
    await view.get('#bank-add-account').trigger('click')
    await view.get('#bank-label').setValue(second.label)
    await view.get('#bank-iban').setValue(second.iban)
    const replacement = view.getComponent(NSelect)
    expect(replacement.props('options')).toEqual([{ label: `${first.label} · ${first.iban}`, value: first.id }])
    await chooseReplacement(view, first)

    reply(sourcesPath, 'POST', second)
    reads([old, second])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(sourcesPath)).toEqual([{
      label: second.label,
      iban: second.iban,
      replaces_source_id: first.id,
    }])
    const previous = view.get(`[data-source-id="${first.id}"]`)
    expect(previous.text()).toContain('EUR 100.00')
    expect(previous.text()).toContain('期初已确认')
    expect(previous.get('time').attributes('datetime')).toBe('2026-01-01')
    const newer = view.get(`[data-source-id="${second.id}"]`)
    expect(newer.text()).toContain(`替换 ${first.label} · ${first.iban}`)
    expect(newer.text()).toContain('缺少期初余额')
    expect(view.text()).toContain('暂无已入账的银行流水')
  })

  it('refreshes registered accounts after a replacement conflict and keeps the draft', async () => {
    reads([first, second])
    const view = await setup()
    await flushPromises()
    await view.get('#bank-add-account').trigger('click')
    await view.get('#bank-label').setValue('Unsaved account name')
    await view.get('#bank-iban').setValue(second.iban)
    const replacement = view.getComponent(NSelect)
    await chooseReplacement(view, second)
    const conflict: Bank['BankSourceConflictResponse'] = {
      detail: { code: 'BANK_SOURCE_REPLACEMENT_CONFLICT' },
    }
    reply(sourcesPath, 'POST', conflict, 409)
    const current = savedOpening(first, 1, '110.00')
    reads([current, second])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('already registered with a different replacement link')
    expect(view.text()).toContain('EUR 110.00')
    expect(view.get<HTMLInputElement>('#bank-label').element.value).toBe('Unsaved account name')
    expect(view.get<HTMLInputElement>('#bank-iban').element.value).toBe(second.iban)
    expect(replacement.props('value')).toBe(second.id)
    expect(postedBodies(sourcesPath)).toHaveLength(1)
  })
})

describe('Bank ledger opening confirmation', () => {
  it('lets a pending account retry with a proven actual opening after a closed-year rejection', async () => {
    reads([first])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    const openingDate = view.get<HTMLInputElement>('#bank-opening-date input')
    expect(view.get('[data-bank-opening-evidence]').attributes('aria-expanded')).toBe('false')
    expect(view.find('#bank-account-opened-on').exists()).toBe(false)
    const balance = view.get<HTMLInputElement>('#bank-opening-balance')
    await openingDate.setValue('2027-01-01')
    await balance.setValue('5.00')

    reply(confirmPath, 'POST', closedBookConflict, 409)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.get('#bank-account-opened-on-hint').text()).toContain(
      'enter the actual opening date and save again',
    )
    expect(openingDate.element.value).toBe('2027-01-01')
    expect(view.get('[data-bank-opening-evidence]').attributes('aria-expanded')).toBe('true')
    const actualDate = view.get<HTMLInputElement>('#bank-account-opened-on input')
    expect(actualDate.element.value).toBe('')
    expect(balance.element.value).toBe('5.00')

    await actualDate.setValue('2027-01-01')
    const confirmed = savedOpening(first, 1, '5.00', '2027-01-01', '2027-01-01')
    reply(confirmPath, 'POST', confirmed)
    reads([confirmed])
    await view.get('form').trigger('submit')
    await flushPromises()

    const initialRequest = { expected_version: 0, opening_date: '2027-01-01', balance: '5.00' }
    expect(postedBodies(confirmPath)).toEqual([
      initialRequest,
      { ...initialRequest, account_opened_on: '2027-01-01' },
    ])
    expect(view.find('[data-book-year-conflict]').exists()).toBe(false)
    expect(view.get(`[data-source-id="${first.id}"]`).text()).toContain('EUR 5.00')
  })

  it('keeps unsaved baseline and account termination details on a closed-year rejection', async () => {
    const saved = savedOpening(first, 1, '0.00', '2025-01-01')
    reads([saved])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await showOpeningEvidence(view)
    const date = view.get<HTMLInputElement>('#bank-opening-date input')
    const balance = view.get<HTMLInputElement>('#bank-opening-balance')
    const closedOn = view.get<HTMLInputElement>('#bank-account-closed-on input')
    const reference = view.get<HTMLInputElement>('#bank-account-closure-reference')
    const reason = view.get<HTMLTextAreaElement>('#bank-opening-reason')
    await date.setValue('2026-01-01')
    await balance.setValue('000.00')
    await closedOn.setValue('2026-03-31')
    await reference.setValue('  BANK-CERTIFICATE  ')
    await reason.setValue('  Use the documented account closure.  ')
    reply(confirmPath, 'POST', closedBookConflict, 409)
    await view.get('form').trigger('submit')
    await flushPromises()

    const alert = view.get('[data-book-year-conflict]')
    expect(alert.text()).toContain('closed book years 2025 and 2026')
    expect(alert.getComponent(RouterLinkStub).props('to')).toEqual({
      name: 'report-book-year-preview', params: { year: 2027 },
    })
    expect([date.element.value, balance.element.value, closedOn.element.value, reference.element.value, reason.element.value])
      .toEqual(['2026-01-01', '000.00', '2026-03-31', '  BANK-CERTIFICATE  ', '  Use the documented account closure.  '])
    expect(view.get(`[data-source-id="${first.id}"] time`).text()).toBe('2025-01-01')
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([entriesPath, confirmPath])
  })

  it('shows missing periods on the account after posting and clears them when coverage is filled', async () => {
    const confirmed = savedOpening(first, 1, '100.00')
    const opening = ledgerSnapshot([confirmed, second])
    const [firstBalance, secondBalance] = opening.balances
    const afterPosting: Bank['BankLedgerRead'] = {
      ...opening,
      entries: [{
        id: '33333333-3333-4333-8333-333333333333', source_id: first.id, amount: '20.00',
        booking_date: '2026-02-02', value_date: null, transaction_date: null,
        description: 'February bank movement', evidence_count: 1,
      }],
      balances: [{
        ...firstBalance!, coverage_gaps: [
          { start: '2026-01-01', end: '2026-01-31' },
          { start: '2026-03-01', end: '2026-03-31' },
        ],
      }, secondBalance!],
    }
    reply(entriesPath, 'GET', afterPosting)
    const view = await setup()
    await flushPromises()
    const account = view.get(`[data-source-id="${first.id}"]`)
    expect(account.text()).toContain('Opening confirmed')
    const gaps = account.get('.bank-coverage-gaps')
    expect(gaps.text()).toContain('Missing statement coverage')
    expect(gaps.findAll('li').map(gap => gap.text())).toEqual(['2026-01-01 – 2026-01-31', '2026-03-01 – 2026-03-31'])
    expect(gaps.findAll('time').map(date => date.attributes('datetime'))).toEqual([
      '2026-01-01', '2026-01-31', '2026-03-01', '2026-03-31',
    ])
    expect(view.get(`[data-source-id="${second.id}"]`).find('.bank-coverage-gaps').exists()).toBe(false)
    expect(view.get('tbody tr').text()).toContain('February bank movement')

    view.unmount()
    reply(entriesPath, 'GET', {
      ...afterPosting,
      balances: [{
        ...firstBalance!, balance: '120.00', balance_as_of: '2026-04-30', verification_state: 'VERIFIED',
        coverage_start: '2026-01-01', coverage_end: '2026-04-30', coverage_gaps: [],
      }, secondBalance!],
    } satisfies Bank['BankLedgerRead'])
    const afterFilling = await setup()
    await flushPromises()
    expect(afterFilling.find('.bank-coverage-gaps').exists()).toBe(false)
    expect(afterFilling.text()).toContain('2026-01-01 – 2026-04-30')
    expect(afterFilling.text()).toContain('EUR 120.00')
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([entriesPath, entriesPath])
  })

  it('uses the same opening for the confirmed balance, revision form and submitted version', async () => {
    const staleSources: Bank['BankSourceListRead'] = { items: [first] }
    const zero = savedOpening(first, 1, '0.00')
    fetchMock.mockImplementation(async (input, init) => {
      expect(init?.method ?? 'GET').toBe('GET')
      // The first opening was confirmed between these two server snapshots.
      if (input === sourcesPath) return new Response(JSON.stringify(staleSources))
      expect(input).toBe(entriesPath)
      return new Response(JSON.stringify(ledgerSnapshot([zero])))
    })

    const view = await setup()
    await flushPromises()
    expect(view.text()).toContain('EUR 0.00')
    expect(view.text()).toContain('Opening confirmed')
    expect(view.get('time').attributes('datetime')).toBe('2026-01-01')
    const action = view.get(`#bank-opening-${first.id}`)
    expect(action.text()).toBe('Revise opening')
    await action.trigger('click')
    expect(view.get<HTMLInputElement>('#bank-opening-date input').element.value).toBe('2026-01-01')
    expect(view.get<HTMLInputElement>('#bank-opening-balance').element.value).toBe('0.00')
    await view.get('#bank-opening-balance').setValue('5.25')
    await view.get('#bank-opening-reason').setValue('Corrected opening')
    const revised = savedOpening(first, 2, '5.25')
    reply(confirmPath, 'POST', revised)
    reads([revised])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(confirmPath)).toEqual([{
      expected_version: 1,
      opening_date: '2026-01-01',
      balance: '5.25',
      reason: 'Corrected opening',
    }])
    expect(view.text()).toContain('EUR 5.25')
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([entriesPath, confirmPath, entriesPath])
  })

  it('shows an explicitly confirmed zero and revises it with a reason and raw signed amount', async () => {
    reads([first])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await view.get('#bank-opening-date input').setValue('2026-01-01')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await view.get('#bank-opening-balance').setValue('0.00')
    const zero = savedOpening(first, 1, '0.00')
    reply(confirmPath, 'POST', zero)
    reads([zero])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(confirmPath)).toEqual([{
      expected_version: 0,
      opening_date: '2026-01-01',
      balance: '0.00',
    }])
    expect(view.text()).toContain('EUR 0.00')
    expect(view.text()).toContain('Opening confirmed')
    expect(view.text()).toContain('No verified coverage')
    expect(view.get('time').attributes('datetime')).toBe('2026-01-01')
    expect(view.text()).toContain('No posted bank entries')
    expect(view.text()).not.toContain('Opening balance missing')

    await view.get(`#bank-opening-${first.id}`).trigger('click')
    expect(view.get<HTMLInputElement>('#bank-opening-balance').element.value).toBe('0.00')
    expect(view.get<HTMLInputElement>('#bank-opening-date input').element.value).toBe('2026-01-01')
    await view.get('#bank-opening-balance').setValue('-012.30')
    await view.get('#bank-opening-reason').setValue('  ')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await view.get('#bank-opening-reason').setValue('Corrected bank record')
    const revised = savedOpening(first, 2, '-12.30')
    reply(confirmPath, 'POST', revised)
    reads([revised])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(confirmPath)[1]).toEqual({
      expected_version: 1,
      opening_date: '2026-01-01',
      balance: '-012.30',
      reason: 'Corrected bank record',
    })
    expect(view.text()).toContain('EUR -12.30')
  })

  it('confirms a separately evidenced account opening date, preserves it on omission, and explicitly clears it', async () => {
    reads([first])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await showOpeningEvidence(view)
    const baseline = view.get<HTMLInputElement>('#bank-opening-date input')
    const opened = view.get<HTMLInputElement>('#bank-account-opened-on input')
    expect(view.text()).toContain('Opening balance date')
    expect(view.text()).toContain('Date the bank account was opened (optional)')
    expect(view.text()).toContain('Leave it blank if the date is unknown.')
    await baseline.setValue('2026-03-01')
    await view.get('#bank-opening-balance').setValue('25.00')
    await opened.setValue('2026-02-20')
    await baseline.setValue('2026-02-19')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    expect(view.text()).toContain('on or before the opening balance date')
    await baseline.setValue('2026-03-01')

    const confirmation = {
      expected_version: 0, opening_date: '2026-03-01', balance: '25.00', account_opened_on: '2026-02-20',
    } satisfies Bank['BankOpeningConfirm']
    const confirmed = savedOpening(first, 1, '25.00', '2026-03-01', '2026-02-20')
    reply(confirmPath, 'POST', confirmed)
    reads([confirmed])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(postedBodies(confirmPath)).toEqual([confirmation])
    expect(view.get('time[datetime="2026-03-01"]').text()).toBe('2026-03-01')
    expect(view.get('time[datetime="2026-02-20"]').text()).toBe('2026-02-20')

    await view.get(`#bank-opening-${first.id}`).trigger('click')
    expect(view.get<HTMLInputElement>('#bank-account-opened-on input').element.value).toBe('2026-02-20')
    expect(view.text()).toContain('keep the saved date, or erase the date to clear it')
    await view.get('#bank-opening-balance').setValue('30.00')
    await view.get('#bank-opening-reason').setValue('Correct the baseline amount.')
    const revision = {
      expected_version: 1, opening_date: '2026-03-01', balance: '30.00', reason: 'Correct the baseline amount.',
    } satisfies Bank['BankOpeningConfirm']
    const revised = savedOpening(first, 2, '30.00', '2026-03-01', '2026-02-20')
    reply(confirmPath, 'POST', revised)
    reads([revised])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(postedBodies(confirmPath)).toEqual([confirmation, revision])

    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await view.get('#bank-account-opened-on input').setValue('')
    await view.get('#bank-opening-reason').setValue('Remove an unsupported date.')
    const clearing = {
      ...revision, expected_version: 2, account_opened_on: null, reason: 'Remove an unsupported date.',
    } satisfies Bank['BankOpeningConfirm']
    const cleared = savedOpening(first, 3, '30.00', '2026-03-01', null)
    reply(confirmPath, 'POST', cleared)
    reads([cleared])
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(postedBodies(confirmPath)).toEqual([confirmation, revision, clearing])
    expect(view.get('time[datetime="2026-03-01"]').text()).toBe('2026-03-01')
    expect(view.find('time[datetime="2026-02-20"]').exists()).toBe(false)
  })

  it('saves separate closure evidence for the old account, omits unchanged evidence and clears it with a reason', async () => {
    const old = savedOpening(first, 1, '0.00', '2026-01-01', '2026-01-01')
    const replacement = savedOpening(second, 1, '0.00', '2026-04-01', '2026-04-01')
    const evidence = { closed_on: '2026-03-31', source_reference: 'SYNTH-CLOSE-31' }
    reads([old, replacement])
    const view = await setup()
    await flushPromises()
    const source = view.get(`[data-source-id="${first.id}"]`)
    const newer = view.get(`[data-source-id="${second.id}"]`)
    const action = source.get(`#bank-opening-${first.id}`)
    expect(action.text()).toBe('Revise opening')
    expect(newer.find('[data-account-closure]').exists()).toBe(false)
    await action.trigger('click')
    await showOpeningEvidence(view)
    const date = view.get<HTMLInputElement>('#bank-account-closed-on input')
    const reference = view.get<HTMLInputElement>('#bank-account-closure-reference')
    const reason = view.get<HTMLTextAreaElement>('#bank-opening-reason')
    const save = view.get<HTMLButtonElement>('button[type="submit"]')
    expect(view.get('#bank-account-closed-on-label').text()).toBe('Last active day (inclusive)')
    expect(view.get('label[for="bank-account-closure-reference"]').text()).toBe('Bank closure evidence reference')
    await reason.setValue('Compare the bank certificate.')
    await date.setValue(evidence.closed_on)
    await reference.setValue('  ')
    expect(save.element.disabled).toBe(true)
    await reference.setValue(`  ${evidence.source_reference}  `)
    expect(save.element.disabled).toBe(false)

    const closed = { ...old, opening: { ...old.opening!, version: 2, account_closure: evidence } }
    reply(confirmPath, 'POST', closed)
    reads([closed, replacement])
    await view.get('form').trigger('submit')
    await flushPromises()
    const details = source.get('[data-account-closure]')
    expect(details.get('time').attributes('datetime')).toBe(evidence.closed_on)
    expect(details.text()).toContain(evidence.source_reference)
    expect(source.text()).toContain('EUR 0.00')
    expect(newer.find('[data-account-closure]').exists()).toBe(false)

    await action.trigger('click')
    expect(view.get<HTMLInputElement>('#bank-account-closed-on input').element.value).toBe(evidence.closed_on)
    expect(view.get<HTMLInputElement>('#bank-account-closure-reference').element.value).toBe(evidence.source_reference)
    await view.get('#bank-opening-reason').setValue('Reconfirm the opening basis.')
    const revised = { ...closed, opening: { ...closed.opening, version: 3 } }
    reply(confirmPath, 'POST', revised)
    reads([revised, replacement])
    await view.get('form').trigger('submit')
    await flushPromises()

    await action.trigger('click')
    const clear = view.get('#bank-account-closure-clear')
    await clear.trigger('click')
    expect(view.get<HTMLInputElement>('#bank-account-closed-on input').element.disabled).toBe(true)
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await view.get('#bank-opening-reason').setValue('The bank withdrew the certificate.')
    const cleared = { ...revised, opening: { ...revised.opening, version: 4, account_closure: null } }
    reply(confirmPath, 'POST', cleared)
    reads([cleared, replacement])
    await view.get('form').trigger('submit')
    await flushPromises()

    const baseline = { opening_date: '2026-01-01', balance: '0.00' }
    expect(postedBodies(confirmPath)).toEqual([
      { ...baseline, expected_version: 1, account_closure: evidence, reason: 'Compare the bank certificate.' },
      { ...baseline, expected_version: 2, reason: 'Reconfirm the opening basis.' },
      { ...baseline, expected_version: 3, account_closure: null, reason: 'The bank withdrew the certificate.' },
    ])
    expect(source.find('[data-account-closure]').exists()).toBe(false)
    expect(source.text()).toContain('EUR 0.00')
  })

  it('preserves closure edits and the reason through stale and evidence conflicts in the same form', async () => {
    const original = savedOpening(first, 1, '0.00')
    reads([original, second])
    const view = await setup('zh')
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await showOpeningEvidence(view)
    const date = view.get<HTMLInputElement>('#bank-account-closed-on input')
    const reference = view.get<HTMLInputElement>('#bank-account-closure-reference')
    const reason = view.get<HTMLTextAreaElement>('#bank-opening-reason')
    const proposed = { closed_on: '2026-03-31', source_reference: 'DRAFT-CLOSURE' }
    await date.setValue(proposed.closed_on)
    await reference.setValue(proposed.source_reference)
    await reason.setValue('Compare the source documents')

    const current = {
      ...original,
      opening: {
        ...original.opening!, version: 2,
        account_closure: { closed_on: '2026-04-30', source_reference: 'SAVED-CLOSURE' },
      },
    }
    reply(confirmPath, 'POST', { detail: { code: 'BANK_OPENING_VERSION_CONFLICT', current_version: 2 } }, 409)
    reads([current, second])
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(false)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(postedBodies(confirmPath)).toHaveLength(1)
    const refreshedForm = view.get('form')
    expect(refreshedForm.text()).toContain('已保存的期初发生变化')
    expect(refreshedForm.text()).toContain('SAVED-CLOSURE')
    expect(refreshedForm.get('time').attributes('datetime')).toBe('2026-04-30')

    reply(confirmPath, 'POST', { detail: {
      code: 'BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT', current_version: 2, closure_issue: 'coverage_gap',
    } } satisfies Bank['BankOpeningConflictResponse'], 409)
    reads([current, second])
    await view.get('form').trigger('submit')
    await flushPromises()
    const conflict = view.get('[data-account-closure-conflict]')
    expect(conflict.text()).toContain('账户注销信息与已确认的银行记录冲突')
    expect(conflict.text()).toContain('已入账的对账单须连续覆盖至账户最后存续日。')
    expect(date.element.value).toBe(proposed.closed_on)
    expect(reference.element.value).toBe(proposed.source_reference)
    expect(reason.element.value).toBe('Compare the source documents')
    expect(postedBodies(confirmPath).map(body => [body.expected_version, body.account_closure])).toEqual([
      [1, proposed], [2, proposed],
    ])
  })

  it('preserves a stale first opening, refreshes persisted values and requires a revision reason before retry', async () => {
    reads([first])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await view.get('#bank-opening-date input').setValue('2026-01-02')
    await showOpeningEvidence(view)
    await view.get('#bank-account-opened-on input').setValue('2025-12-26')
    await view.get('#bank-opening-balance').setValue('10.50')

    const conflict: Bank['BankOpeningConflictResponse'] = {
      detail: { code: 'BANK_OPENING_VERSION_CONFLICT', current_version: 1 },
    }
    reply(confirmPath, 'POST', conflict, 409)
    reads([savedOpening(first, 1, '5.00', '2026-01-01', '2025-12-20')])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('The saved opening changed')
    expect(view.text()).toContain('The saved opening is EUR 5.00 as of 2026-01-01')
    expect(view.get<HTMLInputElement>('#bank-opening-date input').element.value).toBe('2026-01-02')
    expect(view.get<HTMLInputElement>('#bank-account-opened-on input').element.value).toBe('2025-12-26')
    expect(view.get<HTMLInputElement>('#bank-opening-balance').element.value).toBe('10.50')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await view.get('#bank-opening-reason').setValue('Corrected the opening date')
    const corrected = savedOpening(first, 2, '10.50', '2026-01-02', '2025-12-26')
    reply(confirmPath, 'POST', corrected)
    reads([corrected])
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(postedBodies(confirmPath)).toEqual([
      { expected_version: 0, opening_date: '2026-01-02', balance: '10.50', account_opened_on: '2025-12-26' },
      { expected_version: 1, opening_date: '2026-01-02', balance: '10.50', account_opened_on: '2025-12-26',
        reason: 'Corrected the opening date' },
    ])
    expect(view.text()).toContain('EUR 10.50')
    expect(view.get('time').attributes('datetime')).toBe('2026-01-02')
  })

  it('prevents a stale revision retry after a failed refresh and preserves every input until refresh succeeds', async () => {
    reads([savedOpening(first, 1, '5.00')])
    const view = await setup()
    await flushPromises()
    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await view.get('#bank-opening-date input').setValue('2026-01-02')
    await view.get('#bank-opening-balance').setValue('10.50')
    await view.get('#bank-opening-reason').setValue('Found the original statement')
    const conflict: Bank['BankOpeningConflictResponse'] = {
      detail: { code: 'BANK_OPENING_VERSION_CONFLICT', current_version: 2 },
    }
    reply(confirmPath, 'POST', conflict, 409)
    reply(entriesPath, 'GET', { detail: 'Unavailable' }, 503)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('Could not load the latest ledger')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(true)
    await view.get('form').trigger('submit')
    expect(postedBodies(confirmPath)).toHaveLength(1)

    reads([savedOpening(first, 2, '6.00', '2026-01-01', '2025-12-20')])
    const retry = view.findAll('button').find(button => button.text() === 'Retry')
    expect(retry).toBeDefined()
    await retry!.trigger('click')
    await flushPromises()

    expect(view.text()).toContain('The saved opening is EUR 6.00 as of 2026-01-01')
    expect(view.get<HTMLInputElement>('#bank-opening-date input').element.value).toBe('2026-01-02')
    expect(view.get<HTMLInputElement>('#bank-account-opened-on input').element.value).toBe('2025-12-20')
    expect(view.get<HTMLInputElement>('#bank-opening-balance').element.value).toBe('10.50')
    expect(view.get<HTMLTextAreaElement>('#bank-opening-reason').element.value).toBe('Found the original statement')
    expect(view.get<HTMLButtonElement>('button[type="submit"]').element.disabled).toBe(false)
  })

  it('retains an opening revision that conflicts with confirmed evidence and displays the verified ledger', async () => {
    const confirmedSource = savedOpening(first, 1, '100.00')
    const ledger: Bank['BankLedgerRead'] = {
      sources: [confirmedSource],
      balances: [{
        source_id: first.id, currency: 'EUR', balance: '103.75', balance_as_of: '2026-01-31',
        verification_state: 'VERIFIED', coverage_start: '2026-01-01', coverage_end: '2026-01-31',
      }],
      entries: [{
        id: '33333333-3333-4333-8333-333333333333', source_id: first.id, amount: '3.75',
        booking_date: '2026-01-02', value_date: '2026-01-01', transaction_date: '2025-12-31',
        description: 'Synthetic bank movement', evidence_count: 3,
      }],
    }
    reply(entriesPath, 'GET', ledger)
    const view = await setup()
    await flushPromises()
    expect(view.text()).toContain('Statement coverage verified')
    expect(view.text()).toContain('EUR 103.75')
    const entry = view.get('[data-entry-id]')
    expect(entry.text()).toContain('2026-01-02')
    expect(entry.text()).toContain('Synthetic bank movement')
    expect(entry.text()).toContain('EUR +3.75')
    await entry.get('button[aria-label="Other dates and review reasons"]').trigger('click')
    expect(view.get('.bank-worklist-details').text()).toContain('2026-01-01')
    expect(view.get('.bank-worklist-details').text()).toContain('2025-12-31')

    await view.get(`#bank-opening-${first.id}`).trigger('click')
    await view.get('#bank-opening-balance').setValue('50.00')
    await view.get('#bank-opening-reason').setValue('Compare the account history')
    const evidenceConflict: Bank['BankOpeningConflictResponse'] = {
      detail: { code: 'BANK_OPENING_EVIDENCE_CONFLICT', current_version: 1 },
    }
    reply(confirmPath, 'POST', evidenceConflict, 409)
    reply(entriesPath, 'GET', ledger)
    await view.get('form').trigger('submit')
    await flushPromises()

    expect(view.text()).toContain('This opening conflicts with confirmed statement evidence.')
    expect(view.get<HTMLInputElement>('#bank-opening-balance').element.value).toBe('50.00')
    expect(view.get<HTMLTextAreaElement>('#bank-opening-reason').element.value).toBe('Compare the account history')
    expect(view.text()).toContain('EUR 103.75')
  })
})
