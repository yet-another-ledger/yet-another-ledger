import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { NButton, NCheckbox, NConfigProvider, NInput, darkTheme, dateEnUS, enUS } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import { h, ref } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { createPinia } from 'pinia'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BankPrivateFunding from '../../src/views/bank/BankPrivateFunding.vue'
import BankOwnerMovements from '../../src/views/bank/BankOwnerMovements.vue'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import IncomeTaxWorksheet from '../../src/views/reports/IncomeTaxWorksheet.vue'
import { bankReviewScope } from '../../src/router/bankReviewNavigation'
import { useAuthStore } from '../../src/stores/auth'
import { worklistSnapshot } from '../fixtures/bankWorklist'
import { savedVersion } from '../fixtures/bookYearClose'
import type { PrivateFundingPreview } from '../../src/api/privateFunding'
import type { components } from '../../src/api/schema'

const a = 'a'.repeat(64)
const b = 'b'.repeat(64)
const purchase = '00000000-0000-4000-8000-000000000001'
const movement = '00000000-0000-4000-8000-000000000002'
const path = '/api/v1/reports/income-tax/2026/private-funding'
const baseSubtotal = { gross: '0.00', covered: '0.00', net: '0.00', unresolved_sources: 0 }
const preview: PrivateFundingPreview = {
  basis: a, year: 2026, base_currency: 'EUR', closed: false,
  bank_contributions: '0.00', manual_contributions: '121.00',
  purchases: { ...baseSubtotal, gross: '121.00', net: '121.00', unresolved_sources: 1 },
  mileage: baseSubtotal,
  items: [{
    source: {
      expense_id: purchase, trip_id: null, asset_id: null, date: '2026-01-15', locked_base_gross: '121.00',
      recurring_expense_id: null, reference: 'LONG-SYNTHETIC-EVIDENCE-'.repeat(18), exchange_rate: '1.000',
      original_gross: '121.00', currency: 'EUR', base_currency: 'EUR', amount: '121.00', version: a,
    },
    covered_amount: '0.00', net_amount: '121.00',
    overlaps: [{
      target: {
        id: movement, kind: 'MANUAL', year: 2026, date: '2026-01-15', bank_entry_id: null,
        amount: '121.00', reference: 'Private record', version: a,
      },
      code: 'AMOUNT_AND_DATE', state: 'unresolved', allowed_actions: ['already_recorded', 'separate_events'],
      maximum_coverage: '121.00', decision: null,
    }],
  }],
}
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

function json(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status })
}

async function setup(withMovements = false, focusSource?: string) {
  vi.stubGlobal('fetch', fetchMock)
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/bank-ledger', name: 'bank-ledger', component: { template: '<div />' } },
    { path: '/expenses/:id/edit', name: 'expense-edit', component: { template: '<div />' } },
    { path: '/reports/income-tax', name: 'report-income-tax', component: { template: '<div />' } },
    { path: '/reports/income-tax/:year/book-versions', name: 'report-book-year-versions', component: { template: '<div />' } },
  ] })
  await router.push({ name: 'bank-ledger', query: { year: '2026', view: 'deferred', page: '2', funding_source: focusSource } })
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const refreshVersion = ref(0)
  wrapper = mount({
    render: () => h(NConfigProvider, { locale: enUS, dateLocale: dateEnUS, theme: darkTheme }, {
      default: () => withMovements
        ? h(BankOwnerMovements, {
            ledgerYear: 2026, refreshVersion: 0, reviewingEntryId: null,
            fundingYear: focusSource ? 2026 : undefined,
          })
        : h(BankPrivateFunding, { year: 2026, refreshVersion: refreshVersion.value }),
    }),
  }, { attachTo: document.body, global: { plugins: [router, i18n] } })
  return { wrapper, i18n, refreshVersion, router }
}

function button(view: VueWrapper, label: string) {
  return view.findAllComponents(NButton).find(control => control.text() === label)!
}

const otherPurchases = ['00000000-0000-4000-8000-000000000003', '00000000-0000-4000-8000-000000000004']
const purchases = [purchase, ...otherPurchases]

function severalPurchases(resolvedIndex?: number): PrivateFundingPreview {
  const result = structuredClone(preview)
  result.items = purchases.map(expense_id => {
    const item = structuredClone(preview.items[0])
    item.source.expense_id = expense_id
    return item
  })
  result.purchases = { ...baseSubtotal, gross: '363.00', net: '363.00', unresolved_sources: 3 }
  if (resolvedIndex !== undefined) {
    const pair = result.items[resolvedIndex].overlaps[0]
    pair.state = 'resolved'
    result.basis = b
    result.purchases.unresolved_sources = 2
  }
  return result
}

afterEach(() => {
  wrapper?.unmount()
  fetchMock.mockReset()
  vi.unstubAllGlobals()
})

describe('private funding decisions with rendered Naive UI controls', () => {
  it.each(['MANUAL', 'BANK'] as const)('reopens the same %s source and restores its exact link in the routed ledger', async kind => {
    const funding = severalPurchases()
    const source = {
      id: purchase, label: 'Synthetic account', iban: 'NL69TEST0000000001', currency: 'EUR',
      replaces_source_id: null, opening: null,
    }
    const entry = {
      id: movement, source_id: source.id, booking_date: '2026-01-15', value_date: null,
      description: 'Synthetic bank contribution', amount: '121.00', evidence_count: 0,
    }
    for (const item of funding.items) {
      Object.assign(item.overlaps[0].target, { kind, bank_entry_id: kind === 'BANK' ? entry.id : null })
    }
    const manual = {
      id: movement, version: 1, origin: 'MANUAL', status: 'ACTIVE', movement_date: '2026-01-15',
      amount: '121', direction: 'CONTRIBUTION', explanation: 'Synthetic manual evidence',
      evidence: 'Ref-001', bank_entry_id: null, bank_effect: null,
    }
    const worklist = { ...worklistSnapshot([]), page: 2, total: 26, ledger_count: 26 }
    fetchMock.mockImplementation(async url => {
      const request = String(url)
      if (request === path) return json(funding)
      if (request === '/api/v1/users/me') return json({ id: 'synthetic-owner' })
      if (request === '/api/v1/bank/entries?include_entries=false') {
        return json({ entries: [], sources: [source], balances: [] })
      }
      if (request === '/api/v1/bank/owner-movements') {
        return json({ items: [manual], year: null, contributions: '121.00', drawings: '0.00' })
      }
      if (request === `/api/v1/bank/owner-movements/${movement}`) return json({ current: manual, history: [] })
      if (request.startsWith(`/api/v1/bank/review/${entry.id}?`)) {
        return json({ ...worklistSnapshot([entry]).items[0], observations: [] })
      }
      if (request.startsWith('/api/v1/bank/review?')) return json(worklist)
      if (request === `/api/v1/bank/entries/${entry.id}/classification`) return json({
        entry, current: { version: 0, classification: 'UNCLASSIFIED', action: null, reason: null,
          actor_id: null, changed_at: null, manual_movement_id: null, counterpart_entry_id: null,
          recognized_date: null, opening_version: null },
        observations: [], history: [], bank_effect: 'UNKNOWN', manual_candidates: [], transfer_candidates: [],
        manual_link_dates: [], linked_manual_movement: null, transfer_counterpart: null,
      })
      throw new Error(`Unexpected request ${request}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const pinia = createPinia()
    await useAuthStore(pinia).fetchUser()
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/bank-ledger', name: 'bank-ledger', component: BankLedger, props: ({ query }) => ({
        linkedAccountId: query.account, linkedEntryId: query.entry, linkedMovementId: query.movement,
        fundingYear: query.funding_year ? Number(query.funding_year) : undefined, ...bankReviewScope(query),
      }) },
      { path: '/expenses/:id/edit', name: 'expense-edit', component: { template: '<div />' } },
      { path: '/bank-ledger/imports', name: 'bank-imports', component: { template: '<div />' } },
      { path: '/reports/income-tax/:year/pre-close', name: 'report-book-year-preview', component: { template: '<div />' } },
    ] })
    const scope = {
      year: '2026', view: 'deferred', page: '2', account: source.id,
      return_close_year: '2026', return_close_group: `classification-${source.id}`,
    }
    await router.push({ name: 'bank-ledger', query: scope })
    const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
    wrapper = mount({
      render: () => h(NConfigProvider, { locale: enUS, dateLocale: dateEnUS, theme: darkTheme }, () => h(RouterView)),
    }, { attachTo: document.body, global: { plugins: [pinia, router, i18n], stubs: { transition: false } } })
    const view = wrapper
    await flushPromises()
    await view.get('[data-bank-movements]').trigger('click')
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    const link = (expenseId: string) => view.get<HTMLAnchorElement>(`#funding-expense-${expenseId}`)
      .element.closest('.funding-stack')!.querySelector<HTMLAnchorElement>('a[data-funding-source-link]')!
    const heading = kind === 'MANUAL' ? 'bank-owner-detail' : 'bank-entry-review-heading'
    const closeLabel = kind === 'MANUAL' ? en.bankDecision.closeMovement : en.bankDecision.closeEntry
    const detailButton = (label: string) => [...document.querySelectorAll('button')]
      .find(control => control.textContent?.trim() === label)!
    for (const [index, expenseId] of [purchase, purchase, otherPurchases[0]].entries()) {
      const trigger = link(expenseId)
      trigger.click()
      await flushPromises()
      expect(document.activeElement?.id).toBe(heading)
      const { account, ...listScope } = scope
      expect(router.currentRoute.value.query).toEqual({ ...listScope, funding_year: '2026',
        ...(kind === 'MANUAL' ? { review_account: account, movement } : { account, entry: movement }) })
      if (index === 0) {
        const revise = kind === 'MANUAL' ? en.bankDecision.reviseMovement : en.bankDecision.classifyEntry
        detailButton(revise).click()
        await flushPromises()
        const reason = document.querySelector<HTMLTextAreaElement>(
          kind === 'MANUAL' ? '#bank-owner-reason' : '#bank-entry-reason',
        )!
        reason.value = 'Keep the unsaved evidence'
        reason.dispatchEvent(new Event('input', { bubbles: true }))
        const before = router.currentRoute.value
        trigger.click()
        await flushPromises()
        expect(reason.isConnected && reason.value).toBe('Keep the unsaved evidence')
        if (kind === 'BANK') expect(router.currentRoute.value).toBe(before)
        const detail = document.getElementById(heading)!.closest('.bank-decision-stack')!
        const cancel = [...detail.querySelectorAll('button')]
          .find(control => control.textContent?.trim() === en.common.cancel)!
        cancel.click()
        await flushPromises()
      }
      detailButton(closeLabel).click()
      await vi.waitFor(() => {
        expect(document.getElementById(heading)).toBeNull()
        expect(document.activeElement).toBe(trigger)
      })
    }
    router.back()
    await vi.waitFor(() => expect(router.currentRoute.value.query).toEqual(scope))
    const requests = fetchMock.mock.calls.map(([url]) => new URL(String(url), window.location.origin))
      .filter(url => url.pathname === '/api/v1/bank/review')
    expect(requests.length).toBeGreaterThan(0)
    for (const { searchParams } of requests) {
      expect(['source_id', 'year', 'view', 'page'].map(key => searchParams.get(key)))
        .toEqual([source.id, '2026', 'deferred', '2'])
    }
  })

  it.each([
    { source: 0, destination: 1, allSources: false },
    { source: 1, destination: 2, allSources: false },
    { source: 2, destination: 1, allSources: false },
    { source: 1, destination: 1, allSources: true },
  ])('restores focus after processing source $source with all sources shown: $allSources', async ({
    source, destination, allSources,
  }) => {
    fetchMock.mockResolvedValueOnce(json(severalPurchases()))
    const { wrapper: view } = await setup()
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    if (allSources) await view.findComponent(NCheckbox).trigger('click')
    const actions = view.findAllComponents(NButton).filter(control =>
      control.text() === en.privateFunding.action.separate_events)
    await actions[source].trigger('click')
    await view.get('#private-funding-reason').setValue('Reviewed synthetic evidence')
    fetchMock.mockResolvedValueOnce(json(severalPurchases(source)))
    const save = button(view, en.privateFunding.save)
    ;(save.element as HTMLButtonElement).focus()
    await save.trigger('click')
    await flushPromises()
    expect(view.find(`#funding-expense-${purchases[source]}`).exists()).toBe(allSources)
    expect(document.activeElement?.id).toBe(`funding-expense-${purchases[destination]}`)
  })

  it('leaves focus on another control during a delayed decision and queued background refresh', async () => {
    fetchMock.mockResolvedValueOnce(json(severalPurchases()))
    const { wrapper: view, refreshVersion } = await setup()
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    await button(view, en.privateFunding.action.separate_events).trigger('click')
    await view.get('#private-funding-reason').setValue('Reviewed synthetic evidence')
    let finishSave!: (response: Response) => void
    let finishRefresh!: (response: Response) => void
    fetchMock.mockReturnValueOnce(new Promise(resolve => { finishSave = resolve }))
    fetchMock.mockReturnValueOnce(new Promise(resolve => { finishRefresh = resolve }))
    await button(view, en.privateFunding.save).trigger('click')
    const filter = view.get<HTMLElement>('[role="checkbox"]')
    filter.element.focus()
    refreshVersion.value++
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    finishSave(json(severalPurchases(0)))
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(document.activeElement).toBe(filter.element)
    finishRefresh(json(severalPurchases(0)))
    await flushPromises()
    expect(document.activeElement).toBe(filter.element)
    expect(view.find(`#funding-expense-${purchase}`).exists()).toBe(false)
  })

  it.each(['already_recorded', 'separate_events'] as const)(
    'locks the audit input during a delayed %s save and unlocks it after failure',
    async action => {
      fetchMock.mockResolvedValueOnce(json(preview))
      const { wrapper: view } = await setup()
      await button(view, en.privateFunding.open).trigger('click')
      await flushPromises()
      await button(view, en.privateFunding.action[action]).trigger('click')
      const reason = view.get<HTMLTextAreaElement>('#private-funding-reason')
      const amount = view.find<HTMLInputElement>('#private-funding-amount')
      const initialReason = 'Initial synthetic audit reason'
      const correctedReason = 'Corrected synthetic audit reason'
      await reason.setValue(initialReason)
      if (amount.exists()) await amount.setValue('120.00')

      let finishSave!: (response: Response) => void
      fetchMock.mockReturnValueOnce(new Promise(resolve => { finishSave = resolve }))
      await button(view, en.privateFunding.save).trigger('click')
      const [url, options] = fetchMock.mock.calls[1]
      expect(url).toBe(`${path}/decisions`)
      expect(options?.method).toBe('PUT')
      expect(JSON.parse(String(options?.body))).toMatchObject({ action, reason: initialReason })
      expect(reason.element.disabled).toBe(true)
      if (amount.exists()) expect(amount.element.disabled).toBe(true)

      finishSave(json({ detail: 'Synthetic save failure' }, 500))
      await flushPromises()
      expect(view.text()).toContain(en.privateFunding.saveFailed)
      expect(reason.element.value).toBe(initialReason)
      expect(reason.element.disabled).toBe(false)
      if (amount.exists()) {
        expect(amount.element.value).toBe('120.00')
        expect(amount.element.disabled).toBe(false)
      }

      await reason.setValue(correctedReason)
      fetchMock.mockResolvedValueOnce(json({ ...preview, basis: b, items: [], purchases: baseSubtotal }))
      await button(view, en.privateFunding.save).trigger('click')
      await flushPromises()
      expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toMatchObject({
        action, reason: correctedReason,
        ...(action === 'already_recorded' ? { covered_amount: '120.00' } : {}),
      })
      expect(view.text()).toContain(en.privateFunding.saved)
      expect(view.find('#private-funding-reason').exists()).toBe(false)
    },
  )

  it('refreshes an open preview after creation, revision and void while retaining the draft', async () => {
    const movementsPath = '/api/v1/bank/owner-movements'
    const current: components['schemas']['BankOwnerMovementRead'] = {
      id: movement, version: 1, origin: 'MANUAL', status: 'ACTIVE', movement_date: '2026-01-15',
      amount: '121', direction: 'CONTRIBUTION', explanation: 'Synthetic manual evidence',
      evidence: 'Ref-001', bank_entry_id: null, bank_effect: null,
    }
    let activeMovements: (typeof current)[] = []
    const withoutOverlap = structuredClone(preview)
    withoutOverlap.manual_contributions = '0.00'
    withoutOverlap.items[0].overlaps = []
    withoutOverlap.purchases.unresolved_sources = 0
    const revised = { ...current, version: 2, amount: '122' }
    const revisedPreview = structuredClone(preview)
    revisedPreview.basis = b
    revisedPreview.manual_contributions = revised.amount
    revisedPreview.items[0].overlaps[0].target.amount = revised.amount
    let livePreview = withoutOverlap

    fetchMock.mockImplementation(async (url, init) => {
      const method = init?.method ?? 'GET'
      if (url === path && method === 'GET') return json(livePreview)
      if (url === movementsPath && method === 'GET') return json({
        items: activeMovements, year: null, contributions: livePreview.manual_contributions, drawings: '0.00',
      })
      if (url === movementsPath && method === 'POST') return json({ current, history: [] }, 201)
      if (url === `${movementsPath}/${movement}` && method === 'PATCH') {
        return json({ current: revised, history: [] })
      }
      if (url === `${movementsPath}/${movement}/void` && method === 'POST') {
        return json({ current: { ...revised, version: 3, status: 'VOID' }, history: [] })
      }
      throw new Error(`Unexpected request ${method} ${String(url)}`)
    })
    const { wrapper: view } = await setup(true)
    await flushPromises()
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(en.privateFunding.noExceptions)

    await view.get('#bank-owner-add').trigger('click')
    await view.get('#bank-owner-date input').setValue(current.movement_date)
    await view.get('#bank-owner-amount').setValue(current.amount)
    await view.get('#bank-owner-explanation').setValue(current.explanation)
    const saveMovement = async (result: (typeof current)[], next: PrivateFundingPreview) => {
      const control = view.get<HTMLButtonElement>('#bank-owner-save')
      expect(control.element.disabled).toBe(false)
      activeMovements = result
      livePreview = next
      control.element.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await flushPromises()
    }
    await saveMovement([current], preview)
    await button(view, en.privateFunding.action.already_recorded).trigger('click')
    await view.get('#private-funding-amount').setValue('100.00')
    await view.get('#private-funding-reason').setValue('Keep this funding draft')

    await button(view, en.bankDecision.reviseMovement).trigger('click')
    await view.get('#bank-owner-amount').setValue(revised.amount)
    await view.get('#bank-owner-reason').setValue('Corrected amount')
    await saveMovement([revised], revisedPreview)
    expect(view.text()).toContain(en.privateFunding.stale)
    expect(button(view, en.privateFunding.save).props('disabled')).toBe(true)
    expect(view.get<HTMLInputElement>('#private-funding-amount').element.value).toBe('100.00')
    expect(view.get<HTMLTextAreaElement>('#private-funding-reason').element.value).toBe('Keep this funding draft')

    await button(view, en.bankDecision.voidMovement).trigger('click')
    await view.get('#bank-owner-reason').setValue('Synthetic void')
    await saveMovement([], withoutOverlap)
    expect(view.text()).toContain(en.privateFunding.overlapGone)
    expect(view.text()).toContain('Keep this funding draft')
    expect(view.text()).toContain('100.00')
    expect(fetchMock.mock.calls.filter(([url]) => url === path)).toHaveLength(4)
  })

  it.each([1440, 320])('identifies movement and book totals as the year filter changes at %i px', async width => {
    vi.stubGlobal('innerWidth', width)
    const movementsPath = '/api/v1/bank/owner-movements'
    const funding = structuredClone(preview)
    funding.manual_contributions = '0.00'
    funding.items[0].overlaps = []
    funding.purchases.unresolved_sources = 0
    funding.mileage = { ...baseSubtotal, gross: '25.00', net: '25.00' }
    fetchMock.mockImplementation(async url => {
      if (url === path) return json(funding)
      const request = new URL(String(url), window.location.origin)
      const fundingYear = request.pathname.match(/^\/api\/v1\/reports\/income-tax\/(\d+)\/private-funding$/)
      if (fundingYear) return json({
        ...funding, year: Number(fundingYear[1]), items: [], purchases: baseSubtotal, mileage: baseSubtotal,
      })
      if (request.pathname !== movementsPath) throw new Error(String(url))
      const selected = request.searchParams.get('year')
      return json({
        items: [], year: selected === null ? null : Number(selected),
        contributions: selected === '2026' ? '146.00' : '0.00',
        contribution_currency: 'EUR', drawings: '0.00',
      })
    })
    const { wrapper: view, i18n } = await setup(true, width === 320 ? purchase : undefined)
    await flushPromises()
    if (width === 320) {
      expect(document.activeElement?.id).toBe('private-funding-heading')
      expect(view.get('.funding-totals').text()).toContain('25.00')
    }

    const expectTotals = (messages: typeof en.bankDecision, annual: boolean, amount: string) => {
      const totals = view.get('.bank-owner-totals')
      expect(totals.get('dt').text()).toBe(annual ? messages.annualBookContributions : messages.movementContributions)
      expect(totals.get('dd').text()).toBe(`${amount} EUR`)
      expect(view.get('.n-empty').text()).toBe(messages.noMovements)
      if (annual) {
        expect(view.get('#bank-owner-contribution-scope').text()).toBe(messages.annualBookContributionScope)
      } else {
        expect(view.find('#bank-owner-contribution-scope').exists()).toBe(false)
      }
    }
    expect(view.get('#bank-owner-summary-period').text()).toBe(en.bankDecision.allYears)
    expectTotals(en.bankDecision, false, '0.00')
    const year = view.get<HTMLInputElement>('#bank-owner-year')
    const apply = async (label: string) => {
      button(view, label).get<HTMLButtonElement>('button').element.click()
      await flushPromises()
    }

    for (const [selected, annual] of [['1999', false], ['2000', true], ['2100', true], ['2101', false]] as const) {
      await year.setValue(selected)
      await apply(en.bankDecision.applyYear)
      expectTotals(en.bankDecision, annual, '0.00')
    }
    await year.setValue('2026')
    await apply(en.bankDecision.applyYear)
    expectTotals(en.bankDecision, true, '146.00')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expectTotals(zh.bankDecision, true, '146.00')

    year.element.focus()
    await flushPromises()
    await view.get('.bank-decision-year [data-clear]').trigger('click')
    expect(year.element.value).toBe('')
    await apply(zh.bankDecision.applyYear)
    expect(view.get('#bank-owner-summary-period').text()).toBe(zh.bankDecision.allYears)
    expectTotals(zh.bankDecision, false, '0.00')
    expect(fetchMock.mock.calls.map(([url]) => url).filter(url => String(url).startsWith(movementsPath))).toEqual([
      movementsPath, ...['1999', '2000', '2100', '2101', '2026'].map(year => `${movementsPath}?year=${year}`),
      movementsPath,
    ])
  })

  it('focuses a close blocker and refreshes the selected annual total after reviewing it', async () => {
    const resolved = structuredClone(preview)
    resolved.purchases = { ...baseSubtotal, gross: '121.00', covered: '121.00' }
    resolved.mileage = { ...baseSubtotal, gross: '25.00', net: '25.00' }
    resolved.items = []
    let confirmed = false
    fetchMock.mockImplementation(async (resource, options) => {
      const url = String(resource)
      if (url === path) return json(preview)
      if (url === path + '/decisions' && options?.method === 'PUT') {
        confirmed = true
        return json(resolved)
      }
      if (url.startsWith('/api/v1/bank/owner-movements')) {
        return json({
          items: [], year: url.includes('year=2026') ? 2026 : null,
          contributions: confirmed ? '146.00' : null, contribution_currency: 'EUR', drawings: '0.00',
        })
      }
      throw new Error(url)
    })
    const { wrapper: view, i18n } = await setup(true, purchase)
    await flushPromises()
    expect(document.activeElement?.id).toBe(`funding-expense-${purchase}`)
    await view.get('#bank-owner-year').setValue('2026')
    await view.get('#bank-owner-year').element.closest('form')?.dispatchEvent(
      new Event('submit', { bubbles: true, cancelable: true }),
    )
    await flushPromises()
    expect(view.get('.bank-owner-totals dd').text()).toContain('—')
    const action = button(view, en.privateFunding.action.already_recorded)
    expect(action.element.classList.contains('n-button')).toBe(true)
    await action.trigger('click')
    await view.get('#private-funding-reason').setValue('Synthetic overlap verified')
    await button(view, en.privateFunding.save).trigger('click')
    await flushPromises()
    expect(view.get('.bank-owner-totals dd').text()).toContain('146.00')
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('year=2026')).length)
      .toBeGreaterThanOrEqual(2)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('.funding-totals').text()).toContain(zh.privateFunding.covered)
    expect(view.get('.funding-totals').text()).toContain('121.00')
  })

  it.each([true, false])('keeps the ledger scope and focus through a closed worksheet round trip (legacy: %s)', async legacy => {
    const funding = { ...preview, closed: true, legacy_snapshot: legacy, items: [] }
    const worksheet = {
      ...savedVersion.worksheet,
      balance_sheet: {
        ...savedVersion.worksheet.balance_sheet,
        ...(legacy ? {} : { private_funding: funding }),
      },
    }
    const worksheetApi = '/api/v1/reports/income-tax/2026'
    const reviewPath = '/api/v1/bank/review'
    const scope = {
      year: '2025', view: 'deferred', page: '2', funding_year: '2026',
      return_close_year: '2027', return_close_group: 'blocker',
      ...(legacy ? {} : { review_account: purchase }),
    }
    const source = {
      id: purchase, label: 'Synthetic account', iban: 'NL69TEST0000000001', currency: 'EUR',
      replaces_source_id: null, opening: null,
    }
    fetchMock.mockImplementation(async url => {
      const request = String(url)
      if (request === path) return json(funding)
      if (request === worksheetApi) return json(worksheet)
      if (request === '/api/v1/bank/entries?include_entries=false') {
        return json({ entries: [], sources: [source], balances: [] })
      }
      if (request === '/api/v1/bank/owner-movements') {
        return json({ items: [], year: null, contributions: '0.00', drawings: '0.00' })
      }
      if (request.startsWith(reviewPath + '?')) {
        return json({ ...worklistSnapshot([]), page: 2, total: 26, ledger_count: 26 })
      }
      throw new Error(`Unexpected request ${request}`)
    })
    vi.stubGlobal('fetch', fetchMock)
    const pinia = createPinia()
    useAuthStore(pinia).user = { id: purchase, email: 'synthetic@example.test', role: 'owner' }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/bank-ledger', name: 'bank-ledger', component: BankLedger, props: ({ query }) => ({
        fundingYear: Number(query.funding_year), ...bankReviewScope(query),
      }) },
      { path: '/bank-ledger/imports', name: 'bank-imports', component: { template: '<div />' } },
      { path: '/reports/income-tax', name: 'report-income-tax', component: IncomeTaxWorksheet },
      { path: '/reports/income-tax/:year/filing', name: 'report-income-tax-filing', component: { template: '<div />' } },
      { path: '/reports/income-tax/:year/pre-close', name: 'report-book-year-preview', component: { template: '<div />' } },
      { path: '/expenses/:id/edit', name: 'expense-edit', component: { template: '<div />' } },
      { path: '/invoices/:id/edit', name: 'invoice-edit', component: { template: '<div />' } },
      { path: '/fixed-assets', name: 'fixed-asset-register', component: { template: '<div />' } },
      { path: '/bank-ledger/imports/:id', name: 'bank-import-preview', component: { template: '<div />' } },
    ] })
    await router.push({ name: 'bank-ledger', query: { ...scope, reason: 'Synthetic private memo' } })
    const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
    wrapper = mount({
      render: () => h(NConfigProvider, { locale: enUS, dateLocale: dateEnUS, theme: darkTheme }, () => h(RouterView)),
    }, { attachTo: document.body, global: { plugins: [pinia, router, i18n], stubs: { transition: false } } })
    const view = wrapper
    await flushPromises()
    const link = (label: string) => {
      const control = view.findAll<HTMLAnchorElement>('a.n-button').find(anchor => anchor.text() === label)
      if (!control) throw new Error(`Missing route button ${label}`)
      return control
    }
    expect(view.text().includes(en.privateFunding.legacySnapshot)).toBe(legacy)
    const toWorksheet = link(en.privateFunding.openWorksheet)
    toWorksheet.element.focus()
    expect(document.activeElement).toBe(toWorksheet.element)
    await toWorksheet.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({
      year: '2026', return_funding_year: '2026', return_funding_scope: '2025',
      view: 'deferred', page: '2', return_close_year: '2027', return_close_group: 'blocker',
      ...(legacy ? {} : { return_funding_review_account: purchase }),
    })
    const row = 'book-row-owner_contributions-period'
    expect(router.currentRoute.value.hash).toBe(`#${row}`)
    expect(document.activeElement?.id).toBe(row)

    const returnToLedger = link(en.privateFunding.return)
    returnToLedger.element.focus()
    expect(document.activeElement).toBe(returnToLedger.element)
    await returnToLedger.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('bank-ledger')
    expect(router.currentRoute.value.query).toEqual(scope)
    expect(document.activeElement?.id).toBe('private-funding-heading')
    expect(link(en.privateFunding.openWorksheet).exists()).toBe(true)
    const reviewRequests = fetchMock.mock.calls.map(([url]) => String(url)).filter(url => url.startsWith(reviewPath + '?'))
    expect(reviewRequests.length).toBeGreaterThanOrEqual(2)
    for (const url of reviewRequests) {
      const { searchParams } = new URL(url, window.location.origin)
      expect([searchParams.get('source_id'), searchParams.get('year'), searchParams.get('view'), searchParams.get('page')])
        .toEqual([legacy ? null : purchase, '2025', 'deferred', '2'])
    }
    const returnToPreclose = link(en.bankReview.returnToClose)
    expect(returnToPreclose.attributes('href')).toBe('/reports/income-tax/2027/pre-close#close-blocker-heading')
    await returnToPreclose.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('report-book-year-preview')
    expect(router.currentRoute.value.params.year).toBe('2027')
    expect(router.currentRoute.value.hash).toBe('#close-blocker-heading')
  })

  it('shows later bank evidence with frozen contributions and a keyboard-reachable source', async () => {
    fetchMock.mockResolvedValueOnce(json({
      ...preview, closed: true, items: [],
      purchases: { ...baseSubtotal, gross: '121.00', covered: '121.00' },
      later_conflicts: [{
        expense_id: purchase, bank_entry_id: movement, booking_on: '2027-01-03',
        expense_reference: 'Synthetic late reimbursement', code: 'REIMBURSEMENT_LINK',
      }],
    }))
    const { wrapper: view, router } = await setup()
    const visits = vi.fn()
    router.afterEach((to, _from, failure) => {
      if (!failure && to.query.entry === movement) visits()
    })
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(en.privateFunding.laterConflicts)
    expect(view.get('.funding-totals').text()).toContain('121.00')
    expect(view.findAllComponents(NButton).map(item => item.text()))
      .not.toContain(en.privateFunding.action.already_recorded)
    const source = view.get<HTMLAnchorElement>('a[data-funding-source-link]')
    source.element.focus()
    expect(document.activeElement).toBe(source.element)
    expect(source.attributes('href')).toContain(`entry=${movement}`)
    expect(source.text()).toBe(en.bookYear.resolution.bank_entry)
    await source.trigger('click')
    await flushPromises()
    await source.trigger('click')
    await flushPromises()
    expect(visits).toHaveBeenCalledTimes(2)
  })

  it.each(['MANUAL', 'BANK', 'SUPPLEMENT'] as const)('opens the %s overlap target from either year', async kind => {
    const target = {
      ...preview.items[0].overlaps[0].target, kind, bank_entry_id: kind === 'BANK' ? movement : null,
      reference: 'LONG-SYNTHETIC-EVIDENCE-'.repeat(18),
    }
    const overlap = {
      target, expense_id: purchase, expense_reference: 'MAPLE-001',
      source_year: 2025, code: 'SHARED_EVIDENCE',
    } as const
    fetchMock.mockResolvedValueOnce(json({
      ...preview, items: [], purchases: baseSubtotal, frozen_overlaps: [overlap],
    }))
    const { wrapper: view, i18n, router } = await setup(false, movement)
    await router.replace({ query: { ...router.currentRoute.value.query, return_close_year: '2026', return_close_group: 'blocker' } })
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    const conflict = view.get(`[data-funding-conflict="${movement}"]`)
    expect(document.activeElement).toBe(conflict.element)
    expect(view.text()).toContain('Sources needing review: 1')
    expect(view.text()).not.toContain(en.privateFunding.empty)
    const source = conflict.get<HTMLAnchorElement>('[data-funding-source-link]')
    source.element.focus()
    expect(document.activeElement).toBe(source.element)
    expect(source.text()).toBe(en.privateFunding.reviewContribution)
    const targetPart = kind === 'MANUAL' ? `movement=${movement}`
      : kind === 'BANK' ? `entry=${movement}` : '#book-row-owner_contributions-period'
    expect(source.attributes('href')).toContain(targetPart)
    expect(source.attributes('href')).toContain('return_close_year=2026')
    const history = conflict.get('a[href*="book-versions"]')
    expect(history.attributes('href')).toContain('/2025/book-versions')
    expect(history.attributes('href')).toContain('return_funding_year=2026')
    expect(history.attributes('href')).toContain('view=deferred&page=2')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(source.text()).toBe(zh.privateFunding.reviewContribution)
    await history.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.params.year).toBe('2025')
    expect(router.currentRoute.value.query.return_funding_source).toBe(movement)

    fetchMock.mockResolvedValueOnce(json({
      ...preview, closed: true, items: [], purchases: baseSubtotal,
      later_conflicts: [{ ...overlap, bank_entry_id: target.bank_entry_id, booking_on: target.date }],
    }))
    await router.back()
    await flushPromises()
    await button(view, zh.privateFunding.refresh).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(zh.privateFunding.laterConflicts)
    expect(view.get('[data-funding-source-link]').attributes('href')).toContain(targetPart)
  })

  it('keeps entered evidence on stale response and requires a newly confirmed basis', async () => {
    fetchMock.mockResolvedValueOnce(json(preview))
    const { wrapper: view } = await setup()
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    expect(document.activeElement?.id).toBe('private-funding-heading')
    expect(view.text()).toContain('2026-01-15')
    expect(view.get('a[href^="/expenses"]').attributes('href')).toContain('return_funding_year=2026')
    expect(view.get('a[href*="movement="]').attributes('href')).toContain('page=2')

    await button(view, en.privateFunding.action.already_recorded).trigger('click')
    await flushPromises()
    const reason = view.get('#private-funding-reason')
    expect(view.findAllComponents(NInput)).toHaveLength(2)
    expect(document.activeElement).toBe(reason.element)
    await reason.setValue('Checked synthetic evidence')
    await reason.trigger('keydown', { key: 'Enter' })
    expect(fetchMock).toHaveBeenCalledTimes(1)

    fetchMock.mockResolvedValueOnce(json({ detail: { code: 'FUNDING_STALE' } }, 409))
    fetchMock.mockResolvedValueOnce(json({ ...preview, basis: b }))
    await button(view, en.privateFunding.save).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(en.privateFunding.stale)
    expect((view.get('#private-funding-reason').element as HTMLTextAreaElement).value).toBe('Checked synthetic evidence')
    expect(button(view, en.privateFunding.save).props('disabled')).toBe(true)
    await button(view, en.privateFunding.useBasis).trigger('click')
    fetchMock.mockResolvedValueOnce(json({ ...preview, basis: b, items: [], purchases: baseSubtotal }))
    await button(view, en.privateFunding.save).trigger('click')
    await flushPromises()
    const [url, options] = fetchMock.mock.calls[3]
    expect(url).toBe(`${path}/decisions`)
    expect(JSON.parse(String(options?.body))).toStrictEqual({
      expense_id: purchase, target_id: movement, target_kind: 'MANUAL', action: 'already_recorded',
      expected_basis: b, covered_amount: '121.00', reason: 'Checked synthetic evidence',
    })
    expect(view.text()).toContain(en.privateFunding.saved)
    expect(document.activeElement?.id).toBe('private-funding-heading')
  })

  it('announces empty and delayed previews and localizes the resolved list and summer date', async () => {
    let finish!: (response: Response) => void
    fetchMock.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    const { wrapper: view, i18n } = await setup()
    await button(view, en.privateFunding.open).trigger('click')
    expect(view.text()).toContain(en.privateFunding.loading)
    finish(json({ ...preview, items: [], purchases: baseSubtotal }))
    await flushPromises()
    expect(view.text()).toContain(en.privateFunding.empty)

    i18n.global.locale.value = 'zh'
    const summer = structuredClone(preview)
    summer.items[0].source.date = '2026-07-15'
    summer.items[0].overlaps = []
    fetchMock.mockResolvedValueOnce(json(summer))
    await flushPromises()
    await button(view, zh.privateFunding.refresh).trigger('click')
    await flushPromises()
    expect(view.text()).toContain(zh.privateFunding.noExceptions)
    await view.findComponent(NCheckbox).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('2026-07-15')
    expect(view.text()).toContain(zh.privateFunding.openExpense)
  })

  it('associates local and server errors with the coverage amount and retains input', async () => {
    fetchMock.mockResolvedValueOnce(json(preview))
    const { wrapper: view, i18n } = await setup()
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    await button(view, en.privateFunding.action.already_recorded).trigger('click')
    const amount = view.get<HTMLInputElement>('#private-funding-amount')
    const reason = view.get<HTMLTextAreaElement>('#private-funding-reason')
    await reason.setValue('Synthetic coverage')
    const feedback = () => view.get('#private-funding-amount-feedback')

    for (const invalid of ['abc', '0', '1.2345']) {
      await amount.setValue(invalid)
      expect(amount.attributes('aria-invalid')).toBe('true')
      expect(amount.attributes('aria-describedby')).toBe(feedback().attributes('id'))
      expect(feedback().attributes('role')).toBe('status')
      expect(feedback().text()).toBe(en.privateFunding.invalidAmount)
      expect(button(view, en.privateFunding.save).props('disabled')).toBe(true)
    }
    expect(fetchMock).toHaveBeenCalledTimes(1)

    await amount.setValue(' 122.00 ')
    fetchMock.mockResolvedValueOnce(json({ detail: { code: 'FUNDING_CAPACITY' } }, 409))
    await button(view, en.privateFunding.save).trigger('click')
    await flushPromises()
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body)).covered_amount).toBe('122.00')
    expect(feedback().text()).toBe(en.privateFunding.capacity)
    expect(amount.element.value).toBe(' 122.00 ')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(feedback().text()).toBe(zh.privateFunding.capacity)

    await amount.setValue('120.00')
    expect(amount.attributes('aria-invalid')).toBe('false')
    fetchMock.mockResolvedValueOnce(json({
      detail: [{ loc: ['body', 'already_recorded', 'covered_amount'], type: 'decimal_parsing' }],
    }, 422))
    await button(view, zh.privateFunding.save).trigger('click')
    await flushPromises()
    expect(feedback().text()).toBe(zh.privateFunding.invalidAmount)
    expect(amount.element.value).toBe('120.00')
    expect(reason.element.value).toBe('Synthetic coverage')
    expect(view.text()).not.toContain(zh.privateFunding.saveFailed)
    i18n.global.locale.value = 'en'
    await flushPromises()
    expect(feedback().text()).toBe(en.privateFunding.invalidAmount)
  })
})
