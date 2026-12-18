import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia } from 'pinia'
import { NSelect } from 'naive-ui'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import { inlineBankDrawer, withBankWorklist } from '../fixtures/bankWorklist'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import { difference, empty, entryId, invoice, payment, removed, secondInvoice, stale, suggestions } from '../fixtures/bankBusinessLinks'
import { closedBookConflict } from '../fixtures/closedBookConflict'

type Bank = components['schemas']
const entries = '/api/v1/bank/entries'
const ledgerPath = `${entries}?include_entries=false`
const classification = `${entries}/${entryId}/classification`
const links = `${entries}/${entryId}/links`
const sourceId = '87000000-0000-4000-8000-000000000009'
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function respond(path: string, data: object, method = 'GET', status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(path)
    expect(init?.method ?? 'GET').toBe(method)
    return new Response(JSON.stringify(data), { status })
  })
}

function requests(path: string) {
  return fetchMock.mock.calls.filter(([url, init]) => url === path && init?.method === 'POST')
    .map(([, init]) => JSON.parse(String(init?.body)))
}

function button(view: VueWrapper, label: string) {
  const button = view.findAll<HTMLButtonElement>('button').find(item => item.text() === label)
  if (!button) throw new Error(`Missing button ${label}`)
  return button
}

async function submit(view: VueWrapper, label: string) {
  const control = button(view, label).element
  expect(control.disabled).toBe(false)
  control.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await flushPromises()
}

function choose(view: VueWrapper, group: 'suggestions' | 'manual', kindAndNumber: string) {
  const row = view.get(`section[aria-labelledby="bank-business-${group}"]`).findAll('[role="checkbox"]')
    .find(label => label.text().replace(/\s*·\s*/g, ' · ').includes(kindAndNumber))
  if (!row) throw new Error(`Missing ${kindAndNumber} in ${group}`)
  return row
}

async function openLedger(bankLinks: Bank['BankBusinessLinksRead'], description: string) {
  const entry = {
    id: entryId, source_id: sourceId, amount: '118.000', booking_date: '2026-01-13',
    value_date: '2026-01-13', transaction_date: '2026-01-12', description, evidence_count: 1,
  } satisfies Bank['BankEntryRead']
  respond(ledgerPath, {
    sources: [{ id: sourceId, label: 'Test payments', iban: 'NL69TEST0000000001', currency: 'EUR', opening: null, replaces_source_id: null }],
    entries: [entry],
    balances: [{ source_id: sourceId, currency: 'EUR', balance: '1118.000', balance_as_of: entry.booking_date,
      verification_state: 'OPENING_CONFIRMED', coverage_start: null, coverage_end: null }],
  } satisfies Bank['BankLedgerRead'])
  respond(classification, {
    entry, current: { version: 1, classification: 'PLATFORM_SETTLEMENT', action: 'CLASSIFY', reason: 'Processor settlement',
      actor_id: null, changed_at: null, manual_movement_id: null, counterpart_entry_id: null, recognized_date: entry.booking_date,
      opening_version: null },
    history: [], bank_effect: 'BOOKED', observations: [], manual_link_dates: [], manual_candidates: [], transfer_candidates: [],
    linked_manual_movement: null, transfer_counterpart: null,
  } satisfies Bank['BankEntryClassificationRead'])
  wrapper = mount(BankLedger, { attachTo: document.body, global: {
    plugins: [createPinia(), createI18n({ legacy: false, locale: 'en', messages: { en, zh } })], stubs: { RouterLink: RouterLinkStub, Drawer: inlineBankDrawer, DrawerContent: { template: '<div><slot /></div>' } },
  } })
  await flushPromises()
  await wrapper.get('[data-bank-accounts]').trigger('click')
  await button(wrapper, 'Review bank entry').trigger('click')
  await flushPromises()
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([ledgerPath, classification])
  respond(`${links}/search`, bankLinks, 'POST')
  await button(wrapper, 'Review business links').trigger('click')
  await flushPromises()
  expect(document.activeElement?.textContent).toBe('Business links')
  return wrapper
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

describe('business links in the bank ledger', () => {
  it('offers only server suggestions, preserves ledger amounts and records confirmation and removal snapshots', async () => {
    const view = await openLedger(suggestions, 'Payout for INV-2026-041 and prefix INV-2026-088X')
    const panel = view.get('section[aria-labelledby="bank-business-links-heading"]')
    expect(panel.findAll('[role="checkbox"]')).toHaveLength(2)
    expect(panel.text()).not.toContain('INV-2026-088')
    expect(panel.text()).toContain('Matched bank description')
    expect(panel.text()).toContain('Matched bank reference')
    const invoiceOption = choose(view, 'suggestions', 'Invoice · INV-2026-041')
    const paymentOption = choose(view, 'suggestions', 'Payment · INV-2026-041')
    expect(invoiceOption.attributes('aria-checked')).toBe('false')
    expect(paymentOption.attributes('aria-checked')).toBe('false')
    await paymentOption.trigger('click')
    expect(button(view, 'Confirm business links').element.disabled).toBe(true)
    await panel.get('textarea').setValue(difference.history[0]!.reason)
    respond(links, difference, 'POST')
    await submit(view, 'Confirm business links')

    expect(requests(links)).toEqual([{
      expected_version: 0, reason: difference.history[0]!.reason, targets: [{ kind: payment.kind, id: payment.id }],
    } satisfies Bank['BankBusinessLinkConfirm']])
    const current = view.get('section[aria-labelledby="bank-business-confirmed"]')
    expect(current.findAll('dd').map(item => item.text())).toEqual(['EUR 118.000', 'EUR 120.000', 'EUR -2.000'])
    expect(current.text()).toContain('Difference (bank − business)')
    expect(view.get(`[data-entry-id="${entryId}"]`).text()).toContain('118.000')
    expect(view.get('section[aria-labelledby="bank-entry-review-heading"]').text()).toContain('Platform settlement')
    expect(view.text()).toContain('EUR 1118.000')

    await button(view, 'Remove business link').trigger('click')
    expect(button(view, 'Confirm removal').element.disabled).toBe(true)
    await panel.get('textarea').setValue(removed.history[1]!.reason)
    respond(`${links}/remove`, removed, 'POST')
    respond(`${links}/search`, removed, 'POST')
    await submit(view, 'Confirm removal')
    expect(requests(`${links}/remove`)).toEqual([{
      expected_version: 1, reason: removed.history[1]!.reason,
    } satisfies Bank['BankBusinessLinkCommand']])
    expect(panel.text()).toContain('No confirmed business link.')
    const history = view.get('section[aria-labelledby="bank-business-history"]')
    const events = history.findAll('ol > li')
    expect(events[0]!.text()).toContain('Business link confirmed · Version 1')
    expect(events[1]!.text()).toContain('Business link removed · Version 2')
    expect(events[1]!.text()).toContain(removed.history[1]!.reason)
    expect(events[1]!.text()).toContain(removed.history[1]!.actor_id)
    expect(events[1]!.get('time').attributes('datetime')).toBe(removed.history[1]!.changed_at)
    await events[1]!.get('summary').trigger('click')
    expect(events[1]!.findAll('dd').map(item => item.text())).toEqual(['EUR 118.000', 'EUR 120.000', 'EUR -2.000'])
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method && init.method !== 'GET').map(([url]) => url))
      .toEqual([`${links}/search`, links, `${links}/remove`, `${links}/search`])
  })

  it('allows a payout without a link and finds and groups manual records without a bank reference', async () => {
    const view = await openLedger(empty, 'Processor payout')
    const panel = view.get('section[aria-labelledby="bank-business-links-heading"]')
    expect(panel.text()).toContain('You can leave this bank entry unlinked.')
    expect(panel.text()).toContain('No business records were suggested from the bank reference or description.')
    expect(view.get('section[aria-labelledby="bank-entry-review-heading"]').text()).toContain('Platform settlement')
    expect(requests(links)).toEqual([])
    const kinds = panel.getComponent(NSelect)
    expect(kinds.props('options').map(option => option.label))
      .toEqual(['Invoice', 'Payment', 'Refund', 'Purchase'])

    kinds.vm.$emit('update:value', 'PAYMENT')
    await flushPromises()
    await panel.get('#bank-business-search').setValue('Sample & Trade')
    respond(`${links}/search`, empty, 'POST')
    await submit(view, 'Search business records')
    expect(panel.text()).toContain('No business records matched this search.')
    expect(requests(`${links}/search`)).toEqual([{}, { kind: 'PAYMENT', text: 'Sample & Trade' }])

    await panel.get('#bank-business-search').setValue(' Sample buyer ')
    respond(`${links}/search`, {
      ...empty, candidates: [{ ...payment, match_sources: [] }],
    } satisfies Bank['BankBusinessLinksRead'], 'POST')
    await submit(view, 'Search business records')
    await choose(view, 'manual', 'Payment · INV-2026-041').trigger('click')
    await panel.get('input[inputmode="decimal"]').setValue('80.00')

    kinds.vm.$emit('update:value', 'INVOICE')
    await flushPromises()
    await panel.get('#bank-business-search').setValue('')
    respond(`${links}/search`, {
      ...empty, candidates: [{ ...secondInvoice, match_sources: [] }],
    } satisfies Bank['BankBusinessLinksRead'], 'POST')
    await submit(view, 'Search business records')
    await choose(view, 'manual', 'Invoice · INV-2026-088').trigger('click')
    await panel.get('textarea').setValue('Processor report grouped these receipts')
    const grouped = {
      targets: [{ target: payment, allocated_amount: '80.00' }, { target: secondInvoice, allocated_amount: null }],
      bank_amount: '118.000', business_amount: '118.000', difference: '0.000',
    } satisfies Bank['BankBusinessLinkRead']
    respond(links, { ...empty, version: 1, confirmed: grouped } satisfies Bank['BankBusinessLinksRead'], 'POST')
    await submit(view, 'Confirm business links')

    expect(requests(links)).toEqual([{
      expected_version: 0, reason: 'Processor report grouped these receipts', targets: [
        { kind: 'PAYMENT', id: payment.id, allocated_amount: '80.00' }, { kind: 'INVOICE', id: secondInvoice.id },
      ],
    } satisfies Bank['BankBusinessLinkConfirm']])
    const snapshot = view.get('section[aria-labelledby="bank-business-confirmed"]')
    expect(snapshot.text()).toContain('Linked portion EUR 80.00')
    expect(snapshot.text()).toContain('EUR 120.000')
    expect(snapshot.getComponent(RouterLinkStub).props('to')).toEqual({ name: 'invoice-edit', params: { id: secondInvoice.id } })
  })

  it('keeps selected records, raw allocation and reason until the latest link version is reviewed', async () => {
    const view = await openLedger(suggestions, 'Platform settlement')
    const panel = view.get('section[aria-labelledby="bank-business-links-heading"]')
    await choose(view, 'suggestions', 'Invoice · INV-2026-041').trigger('click')
    await panel.get('input[inputmode="decimal"]').setValue('117.50')
    await panel.get('textarea').setValue('Evidenced partial allocation')
    respond(links, stale, 'POST', 409)
    respond(`${links}/search`, suggestions, 'POST')
    await submit(view, 'Confirm business links')
    expect(panel.text()).toContain('Your draft is preserved.')
    expect(panel.text()).toContain('Could not load the current business links.')
    expect(panel.text()).not.toContain('Use latest business link version')
    expect(button(view, 'Confirm business links').element.disabled).toBe(true)

    respond(`${links}/search`, removed, 'POST')
    await button(view, 'Retry').trigger('click')
    await flushPromises()
    expect(panel.text()).toContain('Business link removed · Version 2')
    expect(choose(view, 'suggestions', 'Invoice · INV-2026-041').attributes('aria-checked')).toBe('true')
    expect(panel.get<HTMLInputElement>('input[inputmode="decimal"]').element.value).toBe('117.50')
    expect(panel.get<HTMLTextAreaElement>('textarea').element.value).toBe('Evidenced partial allocation')
    expect(button(view, 'Confirm business links').element.disabled).toBe(true)
    await button(view, 'Use latest business link version').trigger('click')
    expect(requests(links)).toHaveLength(1)

    const partial = {
      targets: [{ target: invoice, allocated_amount: '117.50' }],
      bank_amount: '118.000', business_amount: '117.500', difference: '0.500',
    } satisfies Bank['BankBusinessLinkRead']
    respond(links, { ...removed, version: 3, confirmed: partial } satisfies Bank['BankBusinessLinksRead'], 'POST')
    await submit(view, 'Confirm business links')
    expect(requests(links)).toEqual([0, 2].map(version => ({
      expected_version: version, reason: 'Evidenced partial allocation',
      targets: [{ kind: invoice.kind, id: invoice.id, allocated_amount: '117.50' }],
    } satisfies Bank['BankBusinessLinkConfirm'])))
    expect(view.get('section[aria-labelledby="bank-business-confirmed"]').findAll('dd').map(item => item.text()))
      .toEqual(['EUR 118.000', 'EUR 117.500', 'EUR 0.500'])
  })

  it('keeps the business link selection, raw allocation and reason on a closed-year conflict', async () => {
    const view = await openLedger(suggestions, 'Platform settlement')
    const panel = view.get('section[aria-labelledby="bank-business-links-heading"]')
    const selected = choose(view, 'suggestions', 'Invoice · INV-2026-041')
    await selected.trigger('click')
    const amount = panel.get<HTMLInputElement>('input[inputmode="decimal"]')
    const reason = panel.get<HTMLTextAreaElement>('textarea')
    await amount.setValue('117.50')
    await reason.setValue('  Evidenced partial allocation.  ')
    respond(links, closedBookConflict, 'POST', 409)
    await submit(view, 'Confirm business links')

    expect(panel.get('[data-book-year-conflict]').text()).toContain('closed book years 2025 and 2026')
    expect(selected.attributes('aria-checked')).toBe('true')
    expect(amount.element.value).toBe('117.50')
    expect(reason.element.value).toBe('  Evidenced partial allocation.  ')
    expect(requests(links)).toHaveLength(1)
  })

  it('retains a stale removal reason and disallows removal when the latest version already removed the link', async () => {
    const view = await openLedger(difference, 'Platform settlement')
    const panel = view.get('section[aria-labelledby="bank-business-links-heading"]')
    await button(view, 'Remove business link').trigger('click')
    await panel.get('textarea').setValue('Draft reason to review')
    respond(`${links}/remove`, stale, 'POST', 409)
    respond(`${links}/search`, removed, 'POST')
    await submit(view, 'Confirm removal')
    expect(panel.get<HTMLTextAreaElement>('textarea').element.value).toBe('Draft reason to review')
    expect(panel.text()).toContain('Business link removed · Version 2')
    await button(view, 'Use latest business link version').trigger('click')
    expect(button(view, 'Confirm removal').element.disabled).toBe(true)
    expect(requests(`${links}/remove`)).toHaveLength(1)
  })
})
