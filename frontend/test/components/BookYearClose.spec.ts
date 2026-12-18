import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createI18n } from 'vue-i18n'
import { NConfigProvider, NDialogProvider, NMessageProvider, dateEnUS, enUS } from 'naive-ui'
import { h } from 'vue'
import { createWebHistory, createRouter, RouterView } from 'vue-router'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import { useCompanyStore } from '../../src/stores/company'
import { useAuthStore } from '../../src/stores/auth'
import { useSettingsPanel } from '../../src/composables/useSettingsPanel'
import AppLayout from '../../src/components/AppLayout.vue'
import ExpenseList from '../../src/views/expenses/ExpenseList.vue'
import ExpenseEdit from '../../src/views/expenses/ExpenseEdit.vue'
import MileageExpenseEdit from '../../src/views/expenses/MileageExpenseEdit.vue'
import BookYearClose from '../../src/views/reports/BookYearClose.vue'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import IncomeTaxWorksheet from '../../src/views/reports/IncomeTaxWorksheet.vue'
import { bankAccountId, bankEntryId, bankImportId, carriedBook, withBook } from '../fixtures/bookBalance'
import { expense } from '../fixtures/incomeTax'
import { worklistSnapshot } from '../fixtures/bankWorklist'
import { bankReviewScope } from '../../src/router/bankReviewNavigation'
import { blockedPreview, closeIssueGroup, emptyHistory, fixedAssetEvidence, history, manualMovementId, newerVersion, readyPreview, savedVersion, worksheet } from '../fixtures/bookYearClose'

type S = components['schemas']
const report = '/reports/income-tax'
const preview = `${report}/2026/pre-close`
const versions = `${report}/2026/book-versions`
const api = '/api/v1/book-years/2026'
const worksheetApi = '/api/v1/reports/income-tax/2026'
const placeholder = { render: () => null }
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined
let destroyHistory: (() => void) | undefined

function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status })
}

function respond(url: string, body: unknown, status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(url)
    expect(init?.method ?? 'GET').toBe('GET')
    return reply(body, status)
  })
}

function pending(url: string, method = 'GET') {
  let release!: (response: Response) => void
  const response = new Promise<Response>(resolve => { release = resolve })
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(url)
    expect(init?.method ?? 'GET').toBe(method)
    return response
  })
  return (body: unknown, status = 200) => release(reply(body, status))
}

function commandBodies<T>(action: 'close' | 'reopen'): T[] {
  return fetchMock.mock.calls.flatMap(([input, init]) => {
    if (input !== `${api}/${action}` || init?.method !== 'POST') return []
    return [JSON.parse(String(init.body)) as T]
  })
}

function button(view: VueWrapper, name: string) {
  const found = view.findAll('button').find(item => item.text() === name)
  if (!found) throw new Error(`Missing button ${name}`)
  return found
}

function hasButton(view: VueWrapper, name: string) {
  return view.findAll('button').some(item => item.text() === name)
}

async function openCloseGroup(view: VueWrapper, key: string) {
  const toggle = view.get(`#close-${key}-heading button.n-button`)
  if (toggle.attributes('aria-expanded') === 'false') await toggle.trigger('click')
}

async function open(path: string, role = 'owner', appLayout = false) {
  window.history.replaceState(null, '', '/')
  const history = createWebHistory()
  destroyHistory = history.destroy
  const router = createRouter({
    history,
    routes: [
      { name: 'report-income-tax', path: report, component: IncomeTaxWorksheet },
      { name: 'report-income-tax-filing', path: `${report}/:year/filing`, component: placeholder },
      { name: 'report-book-year-preview', path: `${report}/:year/pre-close`, component: BookYearClose },
      { name: 'report-book-year-versions', path: `${report}/:year/book-versions`, component: BookYearClose },
      { name: 'report-book-year-version', path: `${report}/:year/book-versions/:version`, component: BookYearClose },
      {
        name: 'report-book-year-comparison', path: `${report}/:year/book-versions/:version/compare/:previousVersion`,
        component: BookYearClose,
      },
      { name: 'fixed-asset-register', path: '/fixed-assets', component: placeholder },
      {
        name: 'bank-ledger', path: '/bank-ledger', component: BankLedger,
        props: ({ query }) => ({
          linkedAccountId: query.account, linkedEntryId: query.entry, linkedMovementId: query.movement,
          fundingYear: query.funding_year ? Number(query.funding_year) : undefined, ...bankReviewScope(query),
        }),
      },
      { name: 'bank-imports', path: '/bank-ledger/imports', component: placeholder },
      { name: 'bank-import-preview', path: '/bank-ledger/imports/:id', component: placeholder },
      { name: 'expense-list', path: '/expenses', component: ExpenseList },
      { name: 'expense-edit', path: '/expenses/:id/edit', component: ExpenseEdit },
      { name: 'mileage-expense-edit', path: '/expenses/mileage/:id/edit', component: MileageExpenseEdit },
      { name: 'invoice-edit', path: '/invoices/:id/edit', component: placeholder },
      { name: 'external-sales-detail', path: '/external-sales/:id', component: placeholder },
      { name: 'login', path: '/login', component: placeholder },
    ],
  })
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  auth.user = { id: savedVersion.metadata.actor_id, email: 'synthetic@example.test', role }
  if (appLayout) useCompanyStore(pinia).loading = true
  await router.push(path)
  const view = mount({
    render: () => h(NConfigProvider, { locale: enUS, dateLocale: dateEnUS }, () =>
      h(NMessageProvider, () => h(NDialogProvider, () => h(appLayout ? AppLayout : RouterView)))),
  }, { attachTo: document.body, global: { plugins: [router, i18n, pinia], stubs: { transition: false } } })
  wrapper = view
  await flushPromises()
  return { view, router, i18n, auth }
}

beforeEach(() => {
  fetchMock.mockReset().mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  destroyHistory?.()
  destroyHistory = undefined
  vi.unstubAllGlobals()
})

it.each(['legacy', 'scoped', 'malformed'] as const)('returns from funding history with %s context', async mode => {
  respond(`${api}/versions`, history)
  const query = new URLSearchParams({
    return_funding_year: '2027', return_funding_scope: '2025', view: 'deferred', page: '2',
    return_funding_source: manualMovementId, return_close_year: '2027', return_close_group: 'blocker',
  })
  if (mode === 'scoped') {
    query.set('return_funding_account', bankAccountId)
    query.set('return_funding_review_account', 'all')
  } else if (mode === 'malformed') {
    query.set('return_funding_account', 'NL00TEST0123456789')
    query.set('return_funding_review_account', 'Synthetic private memo')
    query.set('account', bankAccountId)
    query.set('entry', bankEntryId)
    query.set('movement', manualMovementId)
  }
  const { view, router } = await open(`${versions}?${query}`)
  const link = view.findAll<HTMLAnchorElement>('nav a').find(node => node.text() === en.privateFunding.return)!
  link.element.focus()
  expect(document.activeElement).toBe(link.element)
  await link.trigger('click')
  await flushPromises()
  expect(router.currentRoute.value.name).toBe('bank-ledger')
  expect(router.currentRoute.value.query).toEqual({
    funding_year: '2027', year: '2025', view: 'deferred', page: '2',
    funding_source: manualMovementId, return_close_year: '2027', return_close_group: 'blocker',
    ...(mode === 'scoped' ? { account: bankAccountId, review_account: 'all' } : {}),
  })
})

describe('annual book pre-close checks', () => {
  it('shows reopened funding figures and links a close blocker to its exact purchase', async () => {
    const source = 'd91950db-a379-4fc6-8a15-22b02a3f3818'
    const applicable = {
      base_currency: 'EUR', bank_contributions: '0.00', manual_contributions: '121.00',
      purchases: { gross: '121.00', covered: '0.00', net: '121.00', unresolved_sources: 1 },
      mileage: { gross: '25.00', covered: '0.00', net: '25.00', unresolved_sources: 0 },
    }
    respond(worksheetApi, {
      ...worksheet,
      balance_sheet: {
        ...worksheet.balance_sheet, legacy_funding_close: 1, legacy_owner_contributions: '121.00',
        private_funding: { ...applicable, year: 2026, basis: 'a'.repeat(64), closed: false, items: [] },
      },
    } satisfies S['AnnualIncomeTaxWorksheet'])
    const { view, router, i18n } = await open(`${report}?year=2026`)
    const totals = view.get('[aria-labelledby="book-funding-heading"]')
    expect(totals.text()).toContain(en.privateFunding.legacyReopened)
    expect(totals.text()).toContain('25.00')
    expect(totals.text()).toContain('—')
    expect(totals.get(`a[href="${versions}/1"]`).text()).toBe('Book version 1')
    expect(totals.get('a[href="/bank-ledger?funding_year=2026"]').classes()).toContain('n-button')
    respond(`${api}/preview`, {
      ...blockedPreview, issue_groups: [closeIssueGroup('funding', [[0]])], issues: [{
        code: 'private_funding_overlap', severity: 'blocker', year: 2026, amount: '121.00',
        source: { kind: 'private_funding', id: source, reference: 'SYNTHETIC PURCHASE' },
        resolution: { kind: 'private_funding', year: 2026, resource_id: source },
      }],
    } satisfies S['BookYearPreview'])
    await view.get(`a[href="${preview}"]`).trigger('click')
    await flushPromises()
    await openCloseGroup(view, 'funding')
    const issue = view.get('[data-close-issue="private_funding_overlap"]')
    expect(issue.text()).toContain(en.bookYear.issue.private_funding_overlap)
    const link = issue.get<HTMLAnchorElement>('a.n-button')
    link.element.focus()
    expect(document.activeElement).toBe(link.element)
    expect(router.resolve(link.attributes('href')!).query).toEqual({
      funding_year: '2026', funding_source: source, return_close_year: '2026', return_close_group: 'funding',
    })
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(issue.text()).toContain(zh.bookYear.issue.private_funding_overlap)
  })

  it('keeps the worksheet year, shows a classified unlinked payout as a notice and uses Amsterdam in both locales', async () => {
    respond(worksheetApi, worksheet)
    const { view, router, i18n } = await open(`${report}?year=2026`)
    const link = view.get(`a[href="${preview}"]`)
    expect(link.text()).toBe('Pre-close checks')
    respond(`${api}/preview`, readyPreview)
    await link.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(preview)
    expect(view.get('h1').text()).toBe('Pre-close checks · 2026')
    expect(view.get(`a.n-button[href="${report}?year=2026"]`).text()).toBe('Annual income tax worksheet')
    expect(view.get('[data-close-status="ready"]').text()).toBe('Ready to close')
    expect(view.get('[aria-labelledby="close-blocker-heading"]').text()).toContain('No outstanding checks.')
    expect(view.find('[data-close-issue="optional_business_link_missing"]').exists()).toBe(false)
    await openCloseGroup(view, 'optional_links')
    const notice = view.get('[data-close-issue="optional_business_link_missing"][data-severity="notice"]')
    expect(notice.text()).toContain('Classified Mollie payout')
    expect(notice.text()).toContain('118.00')
    expect(router.resolve(notice.get('a.n-button').attributes('href')!).query).toEqual({
      entry: bankEntryId, account: bankAccountId, year: '2026', view: 'classified',
      return_close_year: '2026', return_close_group: 'optional_links',
    })

    const cutoff = view.get('[data-close-time]')
    expect(cutoff.text()).toContain('Jan 1, 2027')
    expect(cutoff.text()).toContain('00:00')
    expect(cutoff.get('time').attributes('datetime')).toBe('2027-01-01T00:00:00+01:00')
    expect(cutoff.text()).toContain('Europe/Amsterdam')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('h1').text()).toBe('关账预检 · 2026 年')
    expect(cutoff.text()).toContain('2027年1月1日')
    expect(cutoff.text()).toContain('00:00')
    expect(cutoff.text()).toContain('Europe/Amsterdam')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('displays the exact mismatch, routes to its annual worksheet check and keeps signed coverage distinct', async () => {
    const coverage = readyPreview.coverage[0]!
    const blocked: S['BookYearPreview'] = {
      ...blockedPreview, coverage: [{
        ...coverage,
        opening: { ...coverage.opening, signed_balance: '-17.00', asset_amount: '0.00', overdraft_amount: '17.00' },
        closing: { ...coverage.closing, status: 'unresolved', signed_balance: null, asset_amount: null, overdraft_amount: null },
      }],
    }
    respond(`${api}/preview`, blocked)
    const { view } = await open(preview)
    expect(view.get('[data-close-status="blocked"]').text()).toBe('Closing is blocked')
    await openCloseGroup(view, 'balances')
    const blocker = view.get('[data-close-issue="closing_balance_difference"][data-severity="blocker"]')
    expect(blocker.text()).toContain('1.00')
    expect(blocker.get('a').attributes('href')).toBe(`${report}?year=2026&return_close_year=2026&return_close_group=balances#book-total-difference-closing`)
    const opening = view.get('[data-coverage-position="opening"]')
    expect(opening.get('[data-coverage-amount="signed_balance"]').text()).toBe('-17.00')
    expect(opening.get('[data-coverage-amount="asset_amount"]').text()).toBe('0.00')
    expect(opening.get('[data-coverage-amount="overdraft_amount"]').text()).toBe('17.00')
    expect(view.get('[data-coverage-position="closing"] [data-coverage-amount="signed_balance"]').text()).toBe('—')
    respond(worksheetApi, blockedPreview.worksheet)
    await blocker.get('a').trigger('click')
    await flushPromises()
    expect(document.activeElement?.id).toBe('book-total-difference-closing')
    respond(`${api}/preview`, blocked)
    await view.get(`a[href="${preview}#close-balances-heading"]`).trigger('click')
    await flushPromises()
    expect(document.activeElement?.id).toBe('close-balances-heading')
    expect(view.get('[data-close-group="balances"]').text()).toContain('1.00')
  })

  it('retains the account across pagination and review, then restores the changed group on browser Back', async () => {
    const groupKey = `classification-${bankAccountId}`
    const otherAccount = '10000000-0000-4000-8000-000000000033'
    const otherKey = `classification-${otherAccount}`
    const previousGroup = closeIssueGroup('balances', [[0]])
    const source = {
      kind: 'bank_entry', id: bankEntryId, bank_source_id: bankAccountId, reference: 'Long'.repeat(60),
    } as const
    const resolution = { kind: 'bank_entry', year: 2026, resource_id: bankEntryId, bank_source_id: bankAccountId } as const
    const balanceIssue = blockedPreview.issues[0]!
    const classification = { code: 'classification_unresolved', severity: 'blocker', year: 2026, source, resolution } as const
    const cutoff = { ...classification, code: 'bank_cutoff_unresolved' } as const
    const later = { ...classification, source: { ...source, id: bankImportId } }
    const other = { ...classification, source: { ...source, bank_source_id: otherAccount } }
    const currentPreview: S['BookYearPreview'] = {
      ...blockedPreview, issues: [balanceIssue, classification, cutoff, later, other],
      coverage: [readyPreview.coverage[0]!, { ...readyPreview.coverage[0]!, source_id: otherAccount, label: 'Second account' }],
      issue_groups: [
        closeIssueGroup('classification', [[1, 2], [3]], { account: bankAccountId, deferred: true }),
        closeIssueGroup('classification', [[4]], { account: otherAccount }), previousGroup,
      ],
    }
    respond(`${api}/preview`, currentPreview)
    const { view, router, i18n } = await open(`${preview}#close-balances-heading`)
    const heading = view.get(`#close-${groupKey}-heading`)
    const toggle = heading.get<HTMLButtonElement>('button.n-button')
    toggle.element.focus()
    expect(document.activeElement).toBe(toggle.element)
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    const group = view.get(`[data-close-group="${groupKey}"]`)
    expect(heading.text()).toContain('2 sources')
    expect(group.text()).toContain('2026-01-01 to 2026-12-31')
    expect(group.text()).toContain(en.bankWorklist.views.deferred)
    expect(group.findAll('li')).toHaveLength(2)
    expect(group.get('[data-close-issue="bank_cutoff_unresolved"]').text()).toContain(source.reference)
    expect(view.get(`#close-${otherKey}-heading`).text()).toContain('Second account')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(group.text()).toContain(zh.bankWorklist.views.deferred)

    const bank = '/api/v1/bank'
    const entries = Array.from({ length: 28 }, (_, index) => ({
      id: index === 25 ? bankEntryId : `80000000-0000-4000-8000-${String(index).padStart(12, '0')}`,
      source_id: bankAccountId, booking_date: '2026-07-01', amount: '1.00',
    }))
    const worklist = worklistSnapshot(entries)
    const accountRequests: string[] = []
    const refreshed = {
      ...currentPreview, issues: [balanceIssue, later, other], issue_groups: [
        closeIssueGroup('classification', [[1]], { account: bankAccountId }),
        closeIssueGroup('classification', [[2]], { account: otherAccount }), previousGroup,
      ],
    }
    fetchMock.mockImplementation(async url => {
      const request = new URL(String(url), 'http://example.test')
      if (request.pathname === `${api}/preview`) return reply(refreshed)
      if (request.pathname === `${bank}/entries`) return reply({
        entries: [], balances: [], sources: [
          { id: bankAccountId, label: 'Synthetic savings', currency: 'EUR', opening: null },
          { id: otherAccount, label: 'Second account', currency: 'EUR', opening: null },
        ],
      })
      if (request.pathname === `${bank}/review`) {
        const scope = request.searchParams
        if (scope.get('view') === 'unclassified') accountRequests.push(scope.get('source_id') ?? '')
        const page = Number(scope.get('page') ?? '1')
        return reply({ ...worklist, page, items: worklist.items.slice((page - 1) * 25, page * 25), page_size: 25 })
      }
      if (request.pathname === `${bank}/review/${bankEntryId}`) {
        return reply({ ...worklist.items[25], observations: [] })
      }
      return reply({}, 503)
    })
    await group.findAll('a.n-button').find(link => link.text() === zh.bookYear.groups.open)!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      account: bankAccountId, year: '2026', view: 'unclassified', return_close_group: groupKey,
    })
    expect(document.activeElement?.id).toBe('bank-entries')
    i18n.global.locale.value = 'en'
    await flushPromises()
    await view.get('[aria-label="Page 2"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.page).toBe('2')
    expect(router.currentRoute.value.hash).toBe('#bank-entries')
    expect(view.findAll('[id^="bank-review-"]').filter(item => item.element.tagName === 'BUTTON')).toHaveLength(3)
    await view.get(`#bank-review-${bankEntryId}`).trigger('click')
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    expect(drawer).toBeTruthy()
    Array.from(drawer.querySelectorAll('button'))
      .find(button => button.textContent?.trim() === en.bankDecision.closeEntry)!.click()
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-review-${bankEntryId}`))
    expect(accountRequests.length).toBeGreaterThanOrEqual(2)
    expect(accountRequests.every(account => account === bankAccountId)).toBe(true)

    router.back()
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`close-${groupKey}-heading`))
    expect(view.get(`#close-${groupKey}-heading`).text()).toContain('1 source')
    expect(view.get(`[data-close-group="${groupKey}"]`).findAll('li')).toHaveLength(1)
    expect(router.currentRoute.value.hash).toBe('#close-balances-heading')
    await openCloseGroup(view, otherKey)
    const secondGroup = view.get(`[data-close-group="${otherKey}"]`)
    await secondGroup.findAll('a.n-button').find(link => link.text() === en.bookYear.groups.open)!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      account: otherAccount, year: '2026', view: 'unclassified', return_close_group: otherKey,
    })
    expect(router.currentRoute.value.query.page).toBeUndefined()
    expect(accountRequests.at(-1)).toBe(otherAccount)
  }, 15_000)

  it('keeps top bar controls focusable on a narrow pre-close page', async () => {
    vi.stubGlobal('innerWidth', 320)
    const matchMedia = window.matchMedia.bind(window)
    vi.stubGlobal('matchMedia', (query: string) => {
      const media = matchMedia(query)
      if (query === '(min-width: 992px)') Object.defineProperty(media, 'matches', { value: false })
      return media
    })
    respond(`${api}/preview`, readyPreview)
    const { view, i18n } = await open(preview, 'owner', true)
    const topbar = view.get('.app-topbar')
    const settings = useSettingsPanel()
    const names = [en.nav.openMenu, en.settings.panel.open, en.settings.panel.company,
      en.nav.contentLibrary, en.auth.logout]
    const controls = [
      ...names.map(name => topbar.get<HTMLButtonElement>(`button.n-button[aria-label="${name}"]`)),
      topbar.get<HTMLButtonElement>(`button.n-button[aria-label^="${en.settings.preferences.language} · "]`),
    ]
    for (const { element } of controls) {
      element.focus()
      expect(document.activeElement).toBe(element)
    }

    i18n.global.locale.value = 'zh'
    await flushPromises()
    const preferences = topbar.get(`button[aria-label="${zh.settings.panel.open}"]`)
    expect(topbar.get(`button[aria-label="${zh.auth.logout}"]`).exists()).toBe(true)
    try {
      await preferences.trigger('click')
      expect(settings.isOpen.value).toBe(true)
    } finally {
      settings.close()
    }
  })

  it.each(['switch account', 'clear account', 'coverage source'])('restores page two after pre-close and purchase returns: %s', async mode => {
    const secondAccount = '10000000-0000-4000-8000-000000000033'
    const fromCoverage = mode === 'coverage source'
    const group = fromCoverage ? 'coverage' : `classification-${bankAccountId}`
    const selectedAccount = mode === 'switch account' ? secondAccount : null
    const bank = '/api/v1/bank'
    const entry: S['BankEntryRead'] = {
      id: bankEntryId, source_id: secondAccount, booking_date: '2026-07-01',
      amount: '-118.00', description: 'Synthetic private reimbursement',
    }
    const classification: S['BankEntryClassificationRead'] = {
      entry, current: {
        version: 1, classification: 'PRIVATE_REIMBURSEMENT', action: 'CLASSIFY', reason: null,
        actor_id: null, changed_at: null, manual_movement_id: null, counterpart_entry_id: null,
        recognized_date: null, opening_version: null,
      },
      observations: [], history: [], bank_effect: 'UNKNOWN', manual_candidates: [], transfer_candidates: [],
      manual_link_dates: [], linked_manual_movement: null, transfer_counterpart: null,
    }
    const coverageIssue: S['BookCloseIssue'] = {
      code: 'bank_coverage_gap', severity: 'blocker', year: 2026,
      source: { kind: 'bank_source', id: bankAccountId },
      resolution: { kind: 'bank_source', year: 2026, resource_id: bankAccountId },
    }
    const opening = {
      ...blockedPreview, issues: [fromCoverage ? coverageIssue : blockedPreview.issues[0]!],
      issue_groups: [fromCoverage ? closeIssueGroup('coverage', [[0]])
        : closeIssueGroup('classification', [[0]], { account: bankAccountId })],
    }
    const worklist = worklistSnapshot([entry])
    const row = { ...worklist.items[0]!, classification: 'PRIVATE_REIMBURSEMENT', classification_version: 1 }
    const requests: { source: string | null; year: string | null; view: string | null; page: string | null }[] = []
    fetchMock.mockImplementation(async url => {
      const request = new URL(String(url), 'http://example.test')
      const params = request.searchParams
      if (request.pathname === `${api}/preview`) return reply(opening)
      if (request.pathname === `${bank}/entries`) return reply({
        entries: [], balances: [], sources: [
          { id: bankAccountId, label: 'Synthetic savings', currency: 'EUR', opening: null },
          { id: secondAccount, label: 'Second account', currency: 'EUR', opening: null },
        ],
      })
      if (request.pathname === `${bank}/review`) {
        const scope = {
          source: params.get('source_id'), year: params.get('year'), view: params.get('view'), page: params.get('page'),
        }
        requests.push(scope)
        return reply({ ...worklist, total: 26, page: Number(scope.page),
          items: scope.source === selectedAccount && scope.view === 'classified' && scope.page === '2' ? [row] : [] })
      }
      if (request.pathname === `${bank}/review/${entry.id}`) return reply({ ...row, observations: [] })
      if (request.pathname === `${bank}/entries/${entry.id}/classification`) return reply(classification)
      return reply({ items: [], total: 0 })
    })
    const { view, router } = await open(preview)
    await openCloseGroup(view, group)
    if (fromCoverage) {
      await view.get('[data-close-issue="bank_coverage_gap"] a.n-button').trigger('click')
      await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-account-${bankAccountId}`))
      expect(requests.at(-1)?.source).toBeNull()
      const year = view.get('.n-select[aria-labelledby="bank-review-year-label"]')
      await year.get('.n-base-selection').trigger('click')
      const input = year.get<HTMLInputElement>('input.n-base-selection-input')
      await input.setValue('2026')
      await input.trigger('keydown', { key: 'ArrowDown' })
      await input.trigger('keydown', { key: 'Enter' })
    } else {
      await view.findAll('a.n-button').find(link => link.text() === en.bookYear.groups.open)!.trigger('click')
      await flushPromises()
      expect(requests.at(-1)).toMatchObject({ source: bankAccountId, view: 'unclassified' })
      const select = view.get('.n-select[aria-labelledby="bank-review-account-label"]')
      if (selectedAccount) {
        const trigger = select.get<HTMLElement>('.n-base-selection')
        trigger.element.focus()
        await trigger.trigger('keydown', { key: 'ArrowDown' })
        await trigger.trigger('keydown', { key: 'ArrowDown' })
        await trigger.trigger('keydown', { key: 'Enter' })
      } else {
        await select.get('.n-base-selection').trigger('mouseenter')
        await select.get('[data-clear]').trigger('click')
      }
    }
    await flushPromises()
    await view.findAll('.n-tabs-tab').find(tab => tab.text().startsWith(en.bankWorklist.views.classified))!.trigger('click')
    await flushPromises()
    await view.get('[aria-label="Page 2"]').trigger('click')
    await flushPromises()
    const expected = { source: selectedAccount, year: '2026', view: 'classified', page: '2' }
    expect(requests.at(-1)).toEqual(expected)
    const returnToPreview = view.findAll('a.n-button').find(link => link.text() === en.bankReview.returnToClose)!
    await returnToPreview.trigger('click')
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`close-${group}-heading`))

    const rowId = `bank-review-${entry.id}`
    const requestCount = requests.length
    router.back()
    await vi.waitFor(() => expect(view.find(`#${rowId}`).exists()).toBe(true))
    expect(requests.slice(requestCount)).toEqual([expected])
    await view.get(`#${rowId}`).trigger('click')
    await flushPromises()
    const dialog = () => document.querySelector<HTMLElement>('[role="dialog"]')!
    const purchases = [...dialog().querySelectorAll<HTMLAnchorElement>('a.n-button')]
      .find(link => link.textContent?.trim() === en.bankDecision.openPurchaseExpenses)!
    expect(purchases).toBeDefined()
    purchases.click()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('expense-list')
    const requestCountBeforePurchaseReturn = requests.length
    await view.findAll('a.n-button').find(link => link.text() === en.bankDecision.returnToBankReview)!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toMatchObject({
      account: bankAccountId, entry: entry.id, return_close_group: group, return_close_year: '2026', page: '2',
    })
    expect(requests.slice(requestCountBeforePurchaseReturn)).toEqual([expected])
    expect(dialog().textContent).toContain(entry.description)
    const close = [...dialog().querySelectorAll('button')]
      .find(button => button.textContent?.trim() === en.bankDecision.closeEntry)!
    close.click()
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(rowId))
    await view.findAll('a.n-button').find(link => link.text() === en.bankReview.returnToClose)!.trigger('click')
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`close-${group}-heading`))
  }, 15_000)

  it.each(['original', 'switched', 'cleared'] as const)('restores the %s classification account through a funding source edit', async scope => {
    const secondAccount = '10000000-0000-4000-8000-000000000033'
    const group = `classification-${bankAccountId}`
    const selected = scope === 'original' ? bankAccountId : scope === 'switched' ? secondAccount : null
    const mileage = scope === 'switched'
    const trip = '10000000-0000-4000-8000-000000000034'
    const purchase = '10000000-0000-4000-8000-000000000035'
    const subtotal = { gross: '25.00', covered: '0.00', net: '25.00', unresolved_sources: 1 }
    const funding: S['PrivateFundingPreview'] = {
      year: 2026, basis: 'a'.repeat(64), closed: false, base_currency: 'EUR',
      bank_contributions: '0.00', manual_contributions: '0.00', purchases: subtotal, mileage: subtotal,
      items: [{
        source: {
          expense_id: purchase, trip_id: mileage ? trip : null, asset_id: null, date: '2026-03-15',
          recurring_expense_id: null, reference: 'Synthetic private expense', exchange_rate: '1.000',
          original_gross: '25.00', currency: 'EUR', base_currency: 'EUR', locked_base_gross: '25.00',
          amount: '25.00', version: 'a'.repeat(64),
        },
        covered_amount: '0.00', net_amount: null, overlaps: [],
      }],
    }
    const opening = {
      ...blockedPreview, issues: [blockedPreview.issues[0]!],
      issue_groups: [closeIssueGroup('classification', [[0]], { account: bankAccountId })],
    }
    const requests: (string | null)[][] = []
    fetchMock.mockImplementation(async url => {
      const { pathname, searchParams } = new URL(String(url), window.location.origin)
      if (pathname === `${api}/preview`) return reply(opening)
      if (pathname === `${worksheetApi}/private-funding`) return reply(funding)
      if (pathname === '/api/v1/bank/entries') return reply({
        entries: [], balances: [], sources: [
          { id: bankAccountId, label: 'Synthetic savings', currency: 'EUR', opening: null },
          { id: secondAccount, label: 'Second account', currency: 'EUR', opening: null },
        ],
      })
      if (pathname === '/api/v1/bank/review') {
        requests.push(['source_id', 'year', 'view', 'page'].map(key => searchParams.get(key)))
        return reply({ ...worklistSnapshot([]), total: 26, page: Number(searchParams.get('page')) })
      }
      if (pathname === `/api/v1/expenses/${purchase}`) return reply({
        id: purchase, kind: 'PURCHASE', expense_date: '2026-03-15', supplier_name: 'Synthetic supplier',
        vat_treatment_code: 'NO_VAT', vat_treatment_label: 'No VAT', vat_treatment_effect: 'NONE',
        vat_rate_percent: '0.00', vat_rate_label: '0%', net_amount: '25.00', vat_amount: '0.00',
        gross_amount: '25.00', deductible: false, currency: 'EUR', exchange_rate: '1.000',
        base_net_amount: '25.00', base_vat_amount: '0.00', base_gross_amount: '25.00',
        paid_by: 'PRIVATE', business_percentage: '100.00', depreciation_years: 0, include_in_pl: true,
        pl_cost_basis: 'GROSS', is_draft: false, created_at: '2026-03-15T12:00:00Z', updated_at: '2026-03-15T12:00:00Z',
      } satisfies S['ExpenseRead'])
      if (pathname === `/api/v1/mileage-expenses/${trip}`) return reply({
        id: trip, expense_id: purchase, trip_date: '2026-03-15', transport_type_name: 'Synthetic transport',
        one_way_distance_km: '125.00', total_distance_km: '125.00', rate_effective_from: '2026-01-01',
        rate_per_km: '0.20', amount: '25.00', currency: 'EUR',
        created_at: '2026-03-15T12:00:00Z', updated_at: '2026-03-15T12:00:00Z',
      } satisfies S['MileageExpenseRead'])
      return reply({ items: [], total: 0 })
    })
    const { view, router } = await open(preview)
    const link = (label: string) => {
      const control = view.findAll<HTMLAnchorElement>('a.n-button').find(anchor => anchor.text() === label)
      if (!control) throw new Error(`Missing route button ${label}`)
      return control
    }
    await openCloseGroup(view, group)
    await link(en.bookYear.groups.open).trigger('click')
    await flushPromises()
    const select = view.get('.n-select[aria-labelledby="bank-review-account-label"]')
    if (scope === 'switched') {
      const trigger = select.get<HTMLElement>('.n-base-selection')
      trigger.element.focus()
      await trigger.trigger('keydown', { key: 'ArrowDown' })
      await trigger.trigger('keydown', { key: 'ArrowDown' })
      await trigger.trigger('keydown', { key: 'Enter' })
    } else if (scope === 'cleared') {
      await select.get('.n-base-selection').trigger('mouseenter')
      await select.get('[data-clear]').trigger('click')
    }
    await flushPromises()
    await view.get('[aria-label="Page 2"]').trigger('click')
    await flushPromises()
    const expected = [selected, '2026', 'unclassified', '2']
    expect(requests.at(-1)).toEqual(expected)

    await view.get('[data-bank-movements]').trigger('click')
    await button(view, en.privateFunding.open).trigger('click')
    await flushPromises()
    await link(mileage ? en.privateFunding.openMileage : en.privateFunding.openExpense).trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe(mileage ? 'mileage-expense-edit' : 'expense-edit')
    expect(router.currentRoute.value.params.id).toBe(mileage ? trip : purchase)
    const back = link(en.privateFunding.return)
    back.element.focus()
    expect(document.activeElement).toBe(back.element)
    const before = requests.length
    await back.trigger('click')
    await flushPromises()
    expect(requests.slice(before)).toEqual([expected])
    expect(router.currentRoute.value.query).toMatchObject({
      account: bankAccountId, funding_year: '2026', return_close_group: group,
    })
    expect(document.activeElement?.id).toBe('private-funding-heading')
    await link(en.bankReview.returnToClose).trigger('click')
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`close-${group}-heading`))
  }, 15_000)

  it.each([
    'same page', 'page two', 'filtered successor', 'changed filters',
  ])('restores list focus after a delayed pre-close review (%s)', async mode => {
    respond(`${api}/preview`, readyPreview)
    const { view, router } = await open(preview)
    const bank = '/api/v1/bank'
    const entry = {
      id: bankEntryId, source_id: bankAccountId, booking_date: '2026-07-01',
      amount: '118.00', description: 'Classified Mollie payout',
    }
    const samePage = mode === 'same page'
    const earlier = Array.from({ length: samePage ? 1 : 25 }, (_, index) => ({
      ...entry, id: `f1000000-0000-4000-8000-${String(index).padStart(12, '0')}`, booking_date: '2026-07-02',
    }))
    const successor = { ...entry, id: bankImportId, booking_date: '2026-06-30' }
    const snapshot = worklistSnapshot([...earlier, entry, successor])
    const row = snapshot.items[earlier.length]!
    for (const item of snapshot.items) {
      item.classification = 'PLATFORM_SETTLEMENT'
      item.classification_version = 1
    }
    row.reasons = ['optional_business_link_missing']
    snapshot.counts.classified = snapshot.total
    snapshot.counts.unclassified = 0
    const pageOne = { ...snapshot, items: snapshot.items.slice(0, 25), page_size: 25 }
    const pageTwo = { ...snapshot, items: snapshot.items.slice(25), page: 2, page_size: 25 }
    const target = mode === 'filtered successor' ? successor : entry
    const located = {
      ...pageTwo, anchor_result_id: target.id,
      items: mode === 'filtered successor' ? pageTwo.items.filter(item => item.id !== entry.id) : pageTwo.items,
      total: mode === 'filtered successor' ? pageTwo.total - 1 : pageTwo.total,
    }
    let releaseList!: (response: Response) => void
    const delayedList = new Promise<Response>(resolve => { releaseList = resolve })
    let releaseLocate!: (response: Response) => void
    const delayedLocate = new Promise<Response>(resolve => { releaseLocate = resolve })
    const locate = vi.fn((_filters: S['BankReviewSearch']) => delayedLocate)
    fetchMock.mockImplementation(async (url, init) => {
      const request = new URL(String(url), 'http://example.test')
      if (request.pathname === `${bank}/entries`) {
        return reply({ entries: [], balances: [], sources: [
          { id: bankAccountId, label: 'Synthetic account', currency: 'EUR', opening: null },
        ] })
      }
      if (request.pathname === `${bank}/review`) {
        return request.searchParams.get('view') === 'classified' && request.searchParams.get('year') === '2026'
          ? delayedList : reply(worklistSnapshot([]))
      }
      if (request.pathname === `${bank}/review/search`) {
        return locate(JSON.parse(String(init?.body)))
      }
      if (request.pathname === `${bank}/review/${bankEntryId}`) return reply({ ...row, observations: [] })
      return reply({}, 503)
    })
    await openCloseGroup(view, 'optional_links')
    await view.get('[data-close-issue="optional_business_link_missing"] a').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.return_close_group).toBe('optional_links')
    expect(view.find(`#bank-review-${bankEntryId}`).exists()).toBe(false)
    expect(view.get('[data-name="classified"]').attributes('aria-pressed')).toBe('true')
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    const close = [...drawer.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === en.bankDecision.closeEntry)!
    close.click()
    await vi.waitFor(() => expect(drawer.isConnected).toBe(false))
    releaseList(reply(pageOne))
    if (!samePage) {
      await vi.waitFor(() => expect(locate).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        anchor_entry_id: bankEntryId, year: 2026, view: 'classified', page: 1,
      })))
      expect(view.find(`#bank-review-${bankEntryId}`).exists()).toBe(false)
      if (mode === 'changed filters') {
        const all = view.get<HTMLElement>('[data-name="all"]')
        all.element.focus()
        await all.trigger('click')
        await vi.waitFor(() => expect(router.currentRoute.value.query.view).toBeUndefined())
        releaseLocate(reply(located))
        await flushPromises()
        expect(router.currentRoute.value.query.page).toBeUndefined()
        expect(view.find(`#bank-review-${bankEntryId}`).exists()).toBe(false)
        expect(document.activeElement).toBe(all.element)
        return
      }
      releaseLocate(reply(located))
      await vi.waitFor(() => expect(router.currentRoute.value.query.page).toBe('2'))
      expect(view.get('[aria-label="Page 2"]').attributes('aria-current')).toBe('page')
    }
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-review-${target.id}`))
    expect(router.currentRoute.value.query.year).toBe('2026')
    expect(router.currentRoute.value.query.return_close_group).toBe('optional_links')
    respond(`${api}/preview`, { ...readyPreview, issues: [], issue_groups: [] })
    await view.get(`a[href="${preview}#close-optional_links-heading"]`).trigger('click')
    await flushPromises()
    expect(view.get('[aria-labelledby="close-notice-heading"]').text()).toContain('No optional notices')
    expect(document.activeElement?.id).toBe('close-notice-heading')
    expect(fetchMock.mock.calls.filter(([url]) => url === `${api}/preview`)).toHaveLength(2)
  })

  it.each(['cancel', 'save', 'expired session'])('protects review drafts and writes during history back, then allows %s', async exit => {
    respond(`${api}/preview`, readyPreview)
    respond('/api/v1/bank/entries?include_entries=false', {
      entries: [], balances: [], sources: [
        { id: bankAccountId, label: 'Synthetic account', currency: 'EUR', opening: null },
      ],
    })
    const bank = '/api/v1/bank'
    const entryApi = `${bank}/review/${bankEntryId}?year=2026`
    const listApi = `${bank}/review?source_id=${bankAccountId}&year=2026&view=classified&page=1`
    const entry: S['BankEntryRead'] = {
      id: bankEntryId, source_id: bankAccountId, booking_date: '2026-07-01',
      amount: '118.00', description: 'Classified Mollie payout',
    }
    const classification: S['BankEntryClassificationRead'] = {
      entry,
      current: {
        version: 1, classification: 'PLATFORM_SETTLEMENT', action: 'CLASSIFY', reason: null,
        actor_id: null, changed_at: null, manual_movement_id: null, counterpart_entry_id: null,
        recognized_date: null, opening_version: null,
      },
      observations: [], history: [], bank_effect: 'UNKNOWN', manual_candidates: [], transfer_candidates: [],
      manual_link_dates: [], linked_manual_movement: null, transfer_counterpart: null,
    }
    let review: S['BankReviewHistory'] = { current: null, history: [] }
    function reviewRow(): S['BankReviewRow'] {
      return {
        ...entry, direction: 'inflow', classification: classification.current.classification,
        classification_version: classification.current.version, link_status: 'unlinked', link_version: 0,
        reasons: ['optional_business_link_missing'], close_severity: 'notice',
        review_version: review.current?.version ?? 0, deferred: review.current?.deferred ?? false,
      }
    }
    // The classification and evidence calls happen independently of the list.
    let finishWrite!: (history: S['BankReviewHistory']) => void
    const delayedWrite = new Promise<S['BankReviewHistory']>(resolve => { finishWrite = resolve })
    fetchMock.mockImplementation(async (url, init) => {
      if (url === entryApi) {
        const detail: S['BankReviewDetail'] = {
          ...reviewRow(), observations: [], review,
          review_actions: [review.current?.deferred ? 'resume' : 'defer', 'require_document'],
        }
        return reply(detail)
      }
      if (url === listApi) {
        const row = reviewRow()
        const list: S['BankReviewList'] = {
          items: [row], total: 1, ledger_count: 1, signed_total: entry.amount,
          unknown_booking_dates_excluded: 0, page: 1, page_size: 25,
          counts: { all: 1, classified: 1, unclassified: 0, high_confidence: 0,
            needs_review: 0, deferred: row.deferred ? 1 : 0 },
        }
        return reply(list)
      }
      if (url === `${bank}/entries/${bankEntryId}/classification`) return reply(classification)
      if (url === `${bank}/entries/${bankEntryId}/review` && init?.method === 'PUT') {
        review = await delayedWrite
        return reply(review)
      }
      return reply({}, 503)
    })
    const { view, router, auth } = await open(preview)
    const back = () => new Promise<void>(resolve => {
      const remove = router.afterEach(() => {
        remove()
        resolve()
      })
      router.back()
    })
    await openCloseGroup(view, 'optional_links')
    await view.get('[data-close-issue="optional_business_link_missing"] a').trigger('click')
    await flushPromises()
    const bankPath = router.currentRoute.value.fullPath
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    const action = (label: string) => [...drawer.querySelectorAll('button')]
      .find(node => node.textContent?.trim() === label)!
    action(en.bankReview.action.defer).click()
    await flushPromises()
    const field = drawer.querySelector<HTMLTextAreaElement>('#bank-queue-reason')!
    field.value = 'Synthetic note to retain'
    field.dispatchEvent(new Event('input', { bubbles: true }))
    await back()
    expect(router.currentRoute.value.fullPath).toBe(bankPath)
    expect(field.isConnected && field.value).toBe('Synthetic note to retain')
    if (exit === 'expired session') {
      auth.user = null
      await router.push({ name: 'login' })
      expect(router.currentRoute.value.fullPath).toBe('/login')
      return
    }
    if (exit === 'save') {
      action(en.bankReview.action.defer).click()
      await flushPromises()
      expect(fetchMock).toHaveBeenCalledWith(`${bank}/entries/${bankEntryId}/review`,
        expect.objectContaining({ method: 'PUT' }))
      await back()
      expect(router.currentRoute.value.fullPath).toBe(bankPath)
      expect(field.isConnected).toBe(true)
      const current: S['BankReviewRevision'] = {
        version: 1, previous_version: null, classification_version: 1, action: 'defer', deferred: true,
        actor_id: savedVersion.metadata.actor_id, changed_at: '2026-07-01T10:00:00Z', review_date: null,
        reason: field.value, document_follow_up: false, reversal_entry_id: null,
        reversal_explanation: null, document_related_entry_ids: [],
      }
      finishWrite({ current, history: [current] })
    } else {
      action(en.common.cancel).click()
    }
    await flushPromises()
    expect(drawer.querySelector('#bank-queue-reason')).toBeNull()
    respond(`${api}/preview`, readyPreview)
    await back()
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(preview)
    expect(view.get('h1').text()).toBe('Pre-close checks · 2026')
  })

  it('links account, statement, asset, book input and allocation issues to the typed destination', async () => {
    const fixedAsset = '10000000-0000-4000-8000-000000000022'
    const issues: S['BookCloseIssue'][] = [{
      code: 'bank_coverage_gap', severity: 'blocker', year: 2026,
      source: { kind: 'bank_source', id: bankAccountId }, resolution: { kind: 'bank_source', year: 2026, resource_id: bankAccountId },
    }, {
      code: 'import_needed_for_books', severity: 'blocker', year: 2026,
      source: { kind: 'bank_import', id: bankImportId }, resolution: { kind: 'bank_import', year: 2026, resource_id: bankImportId },
    }, {
      code: 'asset_use_missing', severity: 'blocker', year: 2026,
      source: { kind: 'fixed_asset', id: fixedAsset }, resolution: { kind: 'fixed_asset', year: 2026, resource_id: fixedAsset },
    }, {
      code: 'book_input_needs_review', severity: 'blocker', year: 2026,
      source: { kind: 'book_row', id: 'trade_creditors', row_id: 'trade_creditors' }, resolution: { kind: 'book_amount', year: 2026, row_id: 'trade_creditors', position: 'closing' },
    }, {
      code: 'profit_loss_input_needs_review', severity: 'blocker', year: 2026,
      source: { kind: 'income_tax_row', id: 'purchases' }, resolution: { kind: 'income_tax_row', year: 2026, row_id: 'purchases' },
    }]
    respond(`${api}/preview`, { ...blockedPreview, issues, issue_groups: [
      closeIssueGroup('coverage', [[0], [1]]), closeIssueGroup('assets', [[2]]),
      closeIssueGroup('book_inputs', [[3], [4]]),
    ] })
    const { view } = await open(preview)
    for (const key of ['coverage', 'assets', 'book_inputs']) await openCloseGroup(view, key)
    const target = (issue: string) => view.get(`[data-close-issue="${issue}"] a.n-button`).attributes('href')
    expect(target('bank_coverage_gap')).toBe(`/bank-ledger?account=${bankAccountId}&return_close_year=2026&return_close_group=coverage`)
    expect(target('import_needed_for_books')).toBe(`/bank-ledger/imports/${bankImportId}?return_close_year=2026&return_close_group=coverage`)
    expect(target('asset_use_missing')).toBe(`/fixed-assets?asset=${fixedAsset}&year=2026&return_close_year=2026&return_close_group=assets`)
    expect(target('book_input_needs_review')).toBe(`${report}?year=2026&return_close_year=2026&return_close_group=book_inputs#book-row-trade_creditors-closing`)
    expect(target('profit_loss_input_needs_review')).toBe(`${report}?year=2026&return_close_year=2026&return_close_group=book_inputs#income-tax-row-purchases`)
    const payable = view.get('[data-close-issue="book_input_needs_review"][data-close-position="closing"]')
    expect(payable.text()).toContain('Trade payables')
    expect(payable.text()).toContain('Closing')
    expect(view.get(`[data-coverage-source="${bankAccountId}"] a.n-button[href="/bank-ledger?account=${bankAccountId}"]`).exists()).toBe(true)
  })

  function precedingYearPreview(): S['BookYearPreview'] {
    const balanceSheet = carriedBook(true)
    const predecessor = readyPreview.book_year
    return {
      ...readyPreview, book_year: balanceSheet.book_year, ready: false,
      earliest_close_at: '2028-01-01T00:00:00+01:00', coverage: [],
      worksheet: withBook({ ...worksheet, year: 2027 }, balanceSheet),
      issue_groups: [closeIssueGroup('opening', [[0]], { year: 2027 })],
      issues: [{
        code: 'predecessor_not_closed', severity: 'blocker', year: 2027,
        source: { kind: 'book_year', id: predecessor.id, reference: '2026', position: 'opening' },
        resolution: { kind: 'book_year', year: 2026, resource_id: predecessor.id },
      }],
    }
  }

  it.each([
    { mode: 'browser Back', groupGone: false },
    { mode: 'explicit return', groupGone: false },
    { mode: 'explicit return after resolving the group', groupGone: true },
  ])('restores both preview history entries via $mode', async ({ mode, groupGone }) => {
    const outer = precedingYearPreview()
    const previewPath = `${report}/2027/pre-close`
    const outerApi = '/api/v1/book-years/2027/preview'
    respond(outerApi, outer)
    const { view, router } = await open(previewPath, 'owner', true)
    const outerReturn = () => view.get('.preclose-return a.n-button')
    await openCloseGroup(view, 'opening')

    respond(`${api}/preview`, blockedPreview)
    await view.get('[data-close-issue="predecessor_not_closed"] a').trigger('click')
    await flushPromises()
    expect(outerReturn().attributes('href')).toBe(`${previewPath}#close-opening-heading`)
    await openCloseGroup(view, 'balances')

    respond(worksheetApi, blockedPreview.worksheet)
    await view.get('[data-close-issue="closing_balance_difference"] a').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('report-income-tax')

    respond(`${api}/preview`, groupGone ? readyPreview : blockedPreview)
    if (mode === 'browser Back') router.back()
    else await view.findAll('a.n-button').find(link => link.text() === en.bankReview.returnToClose)!.trigger('click')
    const restoredHeading = groupGone ? 'close-blocker-heading' : 'close-balances-heading'
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(restoredHeading))
    if (!groupGone) expect(view.get('#close-balances-heading button').attributes('aria-expanded')).toBe('true')
    expect(outerReturn().attributes('href')).toBe(`${previewPath}#close-opening-heading`)

    respond(outerApi, outer)
    if (mode === 'browser Back') router.back()
    else await outerReturn().trigger('click')
    await vi.waitFor(() => expect(document.activeElement?.id).toBe('close-opening-heading'))
    expect(view.get('#close-opening-heading button').attributes('aria-expanded')).toBe('true')
    expect(view.get('[data-close-issue="predecessor_not_closed"]').exists()).toBe(true)
    expect(view.find('.preclose-return').exists()).toBe(false)
    expect(fetchMock.mock.calls.filter(([url]) => url === `${api}/preview`)).toHaveLength(2)
    expect(fetchMock.mock.calls.filter(([url]) => url === outerApi)).toHaveLength(2)
  })

  it('explains a preceding open-year blocker and opens that year’s pre-close checks', async () => {
    respond('/api/v1/book-years/2027/preview', precedingYearPreview())
    const { view, router, i18n } = await open(`${report}/2027/pre-close`)
    await openCloseGroup(view, 'opening')
    const blocker = view.get('[data-close-issue="predecessor_not_closed"][data-severity="blocker"]')
    expect(view.get('[data-close-status="blocked"]').exists()).toBe(true)
    expect(blocker.get('strong').text()).toBe('Close the preceding book year before closing this year.')
    expect(blocker.text()).toContain('Book year · 2026')
    const reconciliation = view.get('[aria-labelledby="close-balance-heading"]')
    expect(reconciliation.text()).toContain('Provisional amounts from the preceding open year.')
    const link = blocker.get('a')
    expect(link.attributes('href')).toBe(`${preview}?return_close_year=2027&return_close_group=opening`)

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(blocker.get('strong').text()).toBe('请先对上一账簿年度关账，再对本年度关账。')
    expect(blocker.text()).toContain('账簿年度 · 2026')
    expect(reconciliation.text()).toContain('暂按尚未结账的上一年度余额结转。')
    respond(`${api}/preview`, readyPreview)
    await link.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe(preview)
    expect(view.get('h1').text()).toBe('关账预检 · 2026 年')
    expect(view.get('[data-close-status="ready"]').exists()).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('ignores a stale response after moving to another year while loading', async () => {
    const resolveOld = pending(`${api}/preview`)
    const { view, router } = await open(preview)
    expect(view.text()).toContain('Loading annual books')
    const bookYear = { ...readyPreview.book_year, year: 2027 }
    respond('/api/v1/book-years/2027/preview', {
      ...readyPreview, book_year: bookYear, coverage: [], issues: [], issue_groups: [],
      earliest_close_at: '2028-01-01T00:00:00+01:00', worksheet: withBook({ ...worksheet, year: 2027 }),
    })
    await router.push(`${report}/2027/pre-close`)
    await flushPromises()
    resolveOld(blockedPreview)
    await flushPromises()
    expect(view.get('h1').text()).toBe('Pre-close checks · 2027')
    expect(view.get('[data-close-status="ready"]').exists()).toBe(true)
    expect(view.find('[data-close-issue="closing_balance_difference"]').exists()).toBe(false)
  })
})

describe('formal book close and reasoned reopen', () => {
  const reasonSelector = '#book-year-reopen-reason'
  const commandPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
  const closedPreview: S['BookYearPreview'] = {
    ...readyPreview, ready: false, state: 'closed', latest_version: 1, active_version: 1,
  }
  const closedHistory: S['BookCloseVersionHistory'] = {
    ...history, active_version: 1, latest_version: 1, versions: [savedVersion.metadata],
  }
  const audit: S['BookReopenAudit'] = {
    reason: 'Correct the supplier bill after reviewing the original.',
    actor_id: savedVersion.metadata.actor_id,
    reopened_at: '2027-01-03T19:00:00Z',
  }
  const reopenedHistory: S['BookCloseVersionHistory'] = {
    ...closedHistory, state: 'open', active_version: null,
    versions: [{ ...savedVersion.metadata, reopened: audit }],
  }
  const conflict = (code: S['BookYearTransitionConflictDetail']['code'], fields: Partial<S['BookYearTransitionConflictDetail']> = {}) => ({
    detail: { code, year: 2026, current_version: 0, active_version: null, preview: null, successor_year: null, ...fields },
  })

  it('requires an explicit owner confirmation and blocks duplicate submits while saving', async () => {
    respond(`${api}/preview`, readyPreview)
    const { view } = await open(preview)
    await button(view, 'Close year').trigger('click')
    expect(view.get('form').text()).toContain('Close 2026 books')
    expect(commandBodies('close')).toHaveLength(0)
    const resolve = pending(`${api}/close`, 'POST')
    await button(view, 'Confirm close').trigger('click')
    expect(button(view, 'Confirm close').attributes('disabled')).toBeDefined()
    await view.get('form').trigger('submit')
    const commands = commandBodies<S['BookCloseCommand']>('close')
    expect(commands).toEqual([{
      command_id: expect.stringMatching(commandPattern), expected_version: 0, expected_basis: readyPreview.basis_version,
    }])

    respond(`${api}/preview`, closedPreview)
    resolve(savedVersion.metadata)
    await flushPromises()
    expect(view.text()).toContain('Book version 1 was saved.')
    expect(view.get('[data-close-status="closed"]').exists()).toBe(true)
    expect(view.get(`a[href="${versions}/1"]`).text()).toBe('Book version 1')
    expect(view.get(`a[href="${versions}"]`).text()).toBe('Book version history')
    expect(view.get('a[href="/bank-ledger/imports"]').text()).toBe('Upload bank evidence')
    expect(hasButton(view, 'Reopen year')).toBe(true)
  })

  it('uses the server preview after stale basis and requires a separate confirmation with a new UUID', async () => {
    respond(`${api}/preview`, readyPreview)
    const { view, i18n } = await open(preview)
    const fresh = {
      ...readyPreview, basis_version: 'c'.repeat(64),
      coverage: [{ ...readyPreview.coverage[0]!, label: 'Newly reviewed bank evidence' }],
    } satisfies S['BookYearPreview']
    const resolve = pending(`${api}/close`, 'POST')
    await button(view, 'Close year').trigger('click')
    await button(view, 'Confirm close').trigger('click')
    resolve(conflict('basis_conflict', { preview: fresh }), 409)
    await flushPromises()
    const warning = view.get('[data-close-conflict="basis_conflict"]')
    expect(warning.text()).toContain('Review the updated pre-close checks and confirm again.')
    expect(view.text()).toContain('Newly reviewed bank evidence')
    expect(hasButton(view, 'Confirm close')).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(warning.text()).toContain('请检查更新后的关账预检并重新确认。')
    await button(view, '年度关账').trigger('click')
    expect(commandBodies('close')).toHaveLength(1)
    const resolveAgain = pending(`${api}/close`, 'POST')
    await button(view, '确认关账').trigger('click')
    const [old, latest] = commandBodies<S['BookCloseCommand']>('close')
    expect(latest).toEqual({
      command_id: expect.stringMatching(commandPattern), expected_version: 0, expected_basis: fresh.basis_version,
    })
    expect(latest!.command_id).not.toBe(old!.command_id)
    resolveAgain(conflict('book_close_not_ready', { preview: blockedPreview }), 409)
    await flushPromises()
    await openCloseGroup(view, 'balances')
    expect(view.get('[data-close-issue="closing_balance_difference"]').text()).toContain('1.00')
    expect(view.get('[data-close-status="blocked"]').text()).toBe('存在关账阻碍')
    expect(hasButton(view, '年度关账')).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  it('retries a lost close response with the same UUID and refreshes the actual active version', async () => {
    respond(`${api}/preview`, readyPreview)
    const { view } = await open(preview)
    fetchMock.mockRejectedValueOnce(new TypeError('Simulated network failure'))
    await button(view, 'Close year').trigger('click')
    await button(view, 'Confirm close').trigger('click')
    await flushPromises()
    expect(view.get('[data-close-error="retry"]').text()).toContain('The result could not be confirmed.')
    expect(commandBodies('close')).toHaveLength(1)

    const replay = pending(`${api}/close`, 'POST')
    await button(view, 'Retry').trigger('click')
    respond(`${api}/preview`, { ...closedPreview, latest_version: 2, active_version: 2 })
    replay(savedVersion.metadata)
    await flushPromises()
    const [first, second] = commandBodies<S['BookCloseCommand']>('close')
    expect(second).toEqual(first)
    expect(view.get(`a[href="${versions}/2"]`).exists()).toBe(true)
    expect(view.find(`a[href="${versions}/1"]`).exists()).toBe(false)
  })

  it('leaves the newly selected year alone when a previous close finishes after navigation', async () => {
    respond(`${api}/preview`, readyPreview)
    const { view, router } = await open(preview)
    await button(view, 'Close year').trigger('click')
    const close = pending(`${api}/close`, 'POST')
    await button(view, 'Confirm close').trigger('click')
    const bookYear = { ...readyPreview.book_year, year: 2027 }
    respond('/api/v1/book-years/2027/preview', {
      ...readyPreview, book_year: bookYear, coverage: [], issues: [], issue_groups: [],
      worksheet: withBook({ ...worksheet, year: 2027 }),
    })
    await router.push(`${report}/2027/pre-close`)
    await flushPromises()
    close(savedVersion.metadata)
    await flushPromises()
    expect(view.get('h1').text()).toBe('Pre-close checks · 2027')
    expect(hasButton(view, 'Close year')).toBe(true)
    expect(view.text()).not.toContain('Book version 1 was saved.')
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  it('links to the closed successor, retains the reopen reason and shows the saved audit in both languages', async () => {
    respond(`${api}/versions`, closedHistory)
    const { view, i18n } = await open(versions)
    await button(view, 'Reopen year').trigger('click')
    const reason = view.get<HTMLTextAreaElement>(reasonSelector)
    expect(view.get(`label[for="${reasonSelector.slice(1)}"]`).text()).toContain('Reopen reason')
    expect(button(view, 'Confirm reopen').attributes('disabled')).toBeDefined()
    await reason.setValue('   ')
    expect(button(view, 'Confirm reopen').attributes('disabled')).toBeDefined()
    await reason.setValue(`  ${audit.reason}  `)
    const resolve = pending(`${api}/reopen`, 'POST')
    await button(view, 'Confirm reopen').trigger('click')
    resolve(conflict('reopen_successor_first', { current_version: 1, active_version: 1, successor_year: 2027 }), 409)
    await flushPromises()
    const warning = view.get('[data-close-conflict="reopen_successor_first"]')
    const successor = warning.get('a')
    expect(warning.text()).toContain('Reopen 2027 first.')
    expect(successor.text()).toBe('Open 2027 year history')
    expect(successor.attributes('href')).toBe(`${report}/2027/book-versions`)
    expect(successor.attributes('target')).toBe('_blank')
    expect(reason.element.value).toBe(`  ${audit.reason}  `)
    expect(commandBodies('reopen')).toHaveLength(1)

    const reopen = pending(`${api}/reopen`, 'POST')
    await button(view, 'Confirm reopen').trigger('click')
    respond(`${api}/versions`, reopenedHistory)
    reopen({ book_year: readyPreview.book_year, version: 1, reopened: audit })
    await flushPromises()
    const [first, second] = commandBodies<S['BookReopenCommand']>('reopen')
    expect(second).toEqual({ command_id: expect.stringMatching(commandPattern), expected_version: 1, reason: audit.reason })
    expect(second!.command_id).not.toBe(first!.command_id)
    const savedAudit = view.get('[data-reopen-audit]')
    expect(savedAudit.text()).toContain('Reopened by')
    expect(savedAudit.text()).toContain(audit.reason)
    expect(savedAudit.get('time').attributes('datetime')).toBe(audit.reopened_at)
    expect(view.get('[data-history-version="1"]').text()).not.toContain('Active')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.text()).toContain('已重开账簿版本 1。')
    expect(savedAudit.text()).toContain('重开原因')
    expect(savedAudit.text()).toContain(audit.reason)
  })

  it('retains the reopen UUID across failures and replaces it when the reason is edited', async () => {
    respond(`${api}/versions`, closedHistory)
    const { view } = await open(versions)
    await button(view, 'Reopen year').trigger('click')
    await view.get(reasonSelector).setValue(audit.reason)
    fetchMock.mockRejectedValueOnce(new TypeError('Simulated network failure'))
    await button(view, 'Confirm reopen').trigger('click')
    await flushPromises()
    const retry = pending(`${api}/reopen`, 'POST')
    await button(view, 'Retry').trigger('click')
    retry({}, 503)
    await flushPromises()
    expect(view.get<HTMLTextAreaElement>(reasonSelector).element.value).toBe(audit.reason)
    const [first, second] = commandBodies<S['BookReopenCommand']>('reopen')
    expect(first).toEqual(second)

    const editedReason = 'Amended supplier record'
    await view.get(reasonSelector).setValue(editedReason)
    const closeAgain = pending(`${api}/reopen`, 'POST')
    await button(view, 'Confirm reopen').trigger('click')
    const correctedAudit = { ...audit, reason: editedReason }
    respond(`${api}/versions`, { ...history, versions: [newerVersion.metadata, { ...savedVersion.metadata, reopened: correctedAudit }] })
    closeAgain({ book_year: readyPreview.book_year, version: 1, reopened: correctedAudit })
    await flushPromises()
    const third = commandBodies<S['BookReopenCommand']>('reopen')[2]!
    expect(third.command_id).not.toBe(second!.command_id)
    expect(third.reason).toBe(editedReason)
    expect(view.get('[data-history-version="2"]').text()).toContain('Active')
    expect(view.get('[data-history-version="1"] [data-reopen-audit]').text()).toContain(editedReason)
  })

  it('refreshes a stale reopen version while retaining the reason for explicit confirmation', async () => {
    respond(`${api}/versions`, closedHistory)
    const { view } = await open(versions)
    await button(view, 'Reopen year').trigger('click')
    await view.get(reasonSelector).setValue(audit.reason)
    const resolve = pending(`${api}/reopen`, 'POST')
    await button(view, 'Confirm reopen').trigger('click')
    respond(`${api}/versions`, history)
    resolve(conflict('version_conflict', { current_version: 2, active_version: 2 }), 409)
    await flushPromises()
    expect(view.get('[data-close-conflict="version_conflict"]').text()).toContain('Latest saved version 2')
    expect(commandBodies('reopen')).toHaveLength(1)
    await button(view, 'Reopen year').trigger('click')
    expect(view.get('form').text()).toContain('keeps book version 2 in the history')
    expect(view.get<HTMLTextAreaElement>(reasonSelector).element.value).toBe(audit.reason)
    const confirm = pending(`${api}/reopen`, 'POST')
    await button(view, 'Confirm reopen').trigger('click')
    const [first, second] = commandBodies<S['BookReopenCommand']>('reopen')
    expect(second!.expected_version).toBe(2)
    expect(second!.command_id).not.toBe(first!.command_id)
    respond(`${api}/versions`, { ...history, state: 'open', active_version: null })
    confirm({ book_year: readyPreview.book_year, version: 2, reopened: audit })
    await flushPromises()
  })

  it('keeps the annual books pre-close view read-only for a non-owner', async () => {
    respond(`${api}/preview`, readyPreview)
    const { view } = await open(preview, 'reader')
    expect(view.get('[data-close-status="ready"]').exists()).toBe(true)
    expect(hasButton(view, 'Close year')).toBe(false)
    expect(commandBodies('close')).toHaveLength(0)
  })
})

describe('frozen VAT period details', () => {
  it.each([false, true])('expands focusable details in both languages on the comparison=%s route', async (comparison) => {
    const reference = 'Review synthetic quarter working paper ' + 'R'.repeat(160)
    const userReason = en.vatBalance.defaultReason
    const bankEntry = '10000000-0000-4000-8000-000000000051'
    const period = { tax_year: 2026, quarter: 4 as const }
    const baseQuarter = {
      calculated: '126.40', private_use: '0', private_use_complete: true, private_use_missing_inputs: [],
      calculation_basis: 'q', calculation_difference: null, filing_difference: null, warnings: [],
    }
    const evidence = { reference, explanation: 'Synthetic corroboration' }
    const basis = {
      revision: {
        version: 1, previous_version: null, book_revision: 2, close_version: null, cell_revisions: {},
        actor_id: savedVersion.metadata.actor_id, saved_at: '2027-01-03T13:00:00+01:00',
        reason: 'Confirmed annual VAT reconciliation', default_reason: true,
      },
      financial_basis: 'synthetic-financial-basis', manual_balance: null,
      opening_items: [], adjustments: [], cells: [],
      quarters: [
        { ...baseQuarter, quarter: 1, decision: null },
        { ...baseQuarter, quarter: 2, decision: { quarter: 2, kind: 'estimate', amount: '0.00', evidence } },
        { ...baseQuarter, quarter: 3, decision: { quarter: 3, kind: 'not_applicable', evidence } },
        { ...baseQuarter, quarter: 4, decision: { quarter: 4, kind: 'filed', amount: '126.00', evidence } },
      ],
      cutoff: {
        through: '2026-12-31', basis: 'cutoff', kind: 'reconciled', payable: '26.00', receivable: '0.00',
        items: [{
          period, amount: '126.00', residual: '26.00',
          applied_bank_ids: [bankEntry], applied_adjustment_references: [],
        }],
      },
      settlements: [{
        period, entry_id: bankEntry, amount: '-100.00', revision: 1, source_id: 'bank',
        classification: 'VAT_PAYMENT', booking_on: '2026-12-31', reference, source_currency: 'EUR',
      }],
    } satisfies S['VatBalanceSavedBasis']
    const path = comparison ? '/2/compare/1' : '/1'
    if (comparison) {
      respond(`${api}/versions${path}`, {
        book_year: readyPreview.book_year, previous: savedVersion.metadata, current: newerVersion.metadata,
        filing_rows_comparable: true, source_changes: [], changes: [],
        previous_vat_basis: basis, current_vat_basis: {
          ...basis, revision: { ...basis.revision, reason: userReason, default_reason: false },
        },
      } satisfies S['BookCloseVersionComparison'])
    } else {
      respond(`${api}/versions${path}`, { ...savedVersion, vat_basis: basis })
    }
    const { view, i18n } = await open(`${versions}${path}`)
    const card = view.get('.vat-history')
    const toggle = card.get<HTMLButtonElement>('button[aria-expanded]')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(toggle.element.tabIndex).toBe(0)
    toggle.element.focus()
    expect(document.activeElement).toBe(toggle.element)
    // happy-dom does not synthesize the native button click on Enter.
    await toggle.trigger('keydown', { key: 'Enter', code: 'Enter' })
    toggle.element.click()
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(card.text()).toContain(en.vatBalance.defaultReason)
    for (const kind of Object.values(en.vatBalance.quarterKind)) expect(card.text()).toContain(kind)
    expect(card.text()).toContain(en.vatBalance.signedBookAmount + '126.00')
    expect(card.text()).toContain(en.vatBalance.signedBookAmount + '0.00')
    expect(card.text()).toContain(en.vatBalance.signedResidual + '26.00')
    expect(card.text()).toContain(en.vatBalance.settlementAmount + ' -100.00')
    expect(card.get(`a[href*="entry=${bankEntry}"]`).text()).toContain(reference)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(toggle.text()).toBe(zh.vatBalance.itemDetails)
    expect(card.text()).toContain(zh.vatBalance.defaultReason)
    for (const kind of Object.values(zh.vatBalance.quarterKind)) expect(card.text()).toContain(kind)
    expect(card.text()).toContain(zh.vatBalance.signedResidual + '26.00')
    if (comparison) {
      expect(view.findAll('.vat-history')[1]?.text()).toContain(userReason)
      expect(view.findAll('.vat-history')[1]?.text()).not.toContain(zh.vatBalance.defaultReason)
    }
  })
})

it('localizes captured VAT supplement decisions by origin across before and after values', async () => {
  const basis = en.vatBalance.supplementBasis
  const reason = en.vatBalance.defaultReason
  const decision = {
    kind: 'amount', amount: '126.00', mode: 'documented_balance',
    basis, source_reference: 'SYNTH-VAT',
  } satisfies S['BookSupplement']
  const change = {
    row_id: 'vat_payable', position: 'closing', previous_decision: decision, decision,
  } satisfies S['BookSupplementChange']
  const revision = {
    book_year: savedVersion.book_year, version: 1, previous_version: 0,
    basis_version: savedVersion.metadata.basis_version, actor_id: savedVersion.metadata.actor_id,
    reason, saved_at: savedVersion.metadata.closed_at,
  } satisfies Omit<S['BookSupplementRevision'], 'changes'>
  respond(`${api}/versions/1`, {
    ...savedVersion,
    at_close_evidence: {
      ...savedVersion.at_close_evidence,
      book_supplement_revisions: [
        { ...revision, default_vat_reconciliation_reason: true,
          changes: [{ ...change, vat_reconciliation_basis: true }] },
        { ...revision, version: 2, previous_version: 1,
          changes: [{ ...change, previous_vat_reconciliation_basis: true }] },
      ],
    },
  })
  const { view, i18n } = await open(`${versions}/1`)
  const details = view.get<HTMLDetailsElement>('[data-captured-evidence="book-revisions"]')
  details.element.open = true
  const decisions = details.findAll('.revision-fields dd')
  expect(decisions.map(node => node.text().includes(basis))).toEqual([true, true, true, true])
  i18n.global.locale.value = 'zh'
  await flushPromises()
  expect(decisions.map(node => node.text().includes(zh.vatBalance.supplementBasis)))
    .toEqual([false, true, true, false])
  expect(decisions.map(node => node.text().includes(basis))).toEqual([true, false, false, true])
  expect(details.findAll('li > p:first-of-type').map(node => node.text()))
    .toEqual([zh.vatBalance.defaultReason, reason])
})

describe('saved annual book comparison', () => {
  it.each([false, true])('displays frozen funding source comparison when changed=%s', async (changed) => {
    const totals = {
      base_currency: 'EUR', bank_contributions: '0.00', manual_contributions: '0.00',
      purchases: { gross: '121.00', covered: '0.00', net: '121.00', unresolved_sources: 0 },
      mileage: { gross: '25.00', covered: '0.00', net: '25.00', unresolved_sources: 0 },
    }
    respond(`${api}/versions/2/compare/1`, {
      book_year: readyPreview.book_year, previous: savedVersion.metadata, current: newerVersion.metadata,
      filing_rows_comparable: true, source_changes: [], changes: [],
      previous_owner_funding: totals, current_owner_funding: totals, funding_sources_changed: changed,
    } satisfies S['BookCloseVersionComparison'])
    const { view, i18n } = await open(`${versions}/2/compare/1`)
    const funding = view.get('[aria-labelledby="book-comparison-funding"]')
    const figures = funding.findAll('[aria-label]').map(panel => panel.text())
    expect(figures).toHaveLength(2)
    expect(figures[0]).toContain('121.00')
    expect(figures[0]).toBe(figures[1])
    expect(funding.text().includes(en.privateFunding.sourcesChanged)).toBe(changed)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(funding.get('h2').text()).toBe(zh.privateFunding.summaryTitle)
    expect(funding.text().includes(zh.privateFunding.sourcesChanged)).toBe(changed)
  })

  it('uses signed server amount strings and unknowns in both display languages', async () => {
    respond(`${api}/versions`, history)
    const { view, i18n } = await open(versions)
    const link = view.get(`a[href="${versions}/2/compare/1"]`)
    expect(link.text()).toBe('Compare with version 1')
    respond(`${api}/versions/2/compare/1`, {
      book_year: readyPreview.book_year, previous: savedVersion.metadata,
      current: { ...savedVersion.metadata, id: newerVersion.metadata.id, version: 2 },
      filing_rows_comparable: true, source_changes: [],
      changes: [
        { section: 'totals', row_id: 'book_profit', position: 'period', previous_amount: '88.000', amount: '78.000', delta: '-10.000' },
        { section: 'balance_sheet', row_id: 'trade_creditors', position: 'closing', previous_amount: '30.00', amount: '40.00', delta: '10.00' },
        { section: 'profit_loss', row_id: 'sales', label: 'Omzet', position: 'period', previous_amount: '240.00', amount: '360.00', delta: '120.00' },
        {
          section: 'profit_loss', row_id: 'future-worksheet-row', label: 'Toekomstig veld', position: 'period',
          previous_amount: null, amount: '0.00', delta: null,
        },
      ],
    } satisfies S['BookCloseVersionComparison'])
    await link.trigger('click')
    await flushPromises()
    expect(view.get('h1').text()).toBe('Book version 2 compared with version 1')
    const amounts = view.get('[data-comparison-section="amounts"]')
    expect(amounts.get('h2').text()).toBe('Amount changes')
    expect(view.get(`a[href="${versions}/1"]`).text()).toBe('Book version 1')
    expect(view.get(`a[href="${versions}/2"]`).text()).toBe('Book version 2')
    const profit = view.get('[data-comparison-row="book_profit"]')
    expect(profit.get('th').text()).toBe('Book profit')
    expect(profit.findAll('[data-comparison-amount]').map(cell => cell.text())).toEqual(['88.000', '78.000', '-10.000'])
    const supplier = view.get('[data-comparison-row="trade_creditors"]')
    expect(supplier.get('th').text()).toBe('Trade payables')
    expect(supplier.findAll('[data-comparison-amount]').map(cell => cell.text())).toEqual(['30.00', '40.00', '10.00'])
    const sales = view.get('[data-comparison-row="sales"]')
    expect(sales.get('th').text()).toBe('Omzet')
    expect(sales.get('th').attributes('lang')).toBe('nl')
    expect(sales.findAll('[data-comparison-amount]').map(cell => cell.text())).toEqual(['240.00', '360.00', '120.00'])
    const unknown = view.get('[data-comparison-row="future-worksheet-row"]')
    expect(unknown.get('th').text()).toBe('Toekomstig veld')
    expect(unknown.findAll('[data-comparison-amount]').map(cell => cell.text())).toEqual(['—', '0.00', '—'])
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('h1').text()).toBe('账簿版本 2 与版本 1 的比较')
    expect(amounts.get('h2').text()).toBe('金额变更')
    expect(profit.get('th').text()).toBe('账面利润')
    expect(profit.get('[data-comparison-amount="delta"]').text()).toBe('-10.000')
    expect(supplier.get('th').text()).toBe('应付账款')
    expect(sales.get('th').text()).toBe('Omzet')
    expect(unknown.get('th').text()).toBe('Toekomstig veld')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('shows both recorded filing bases and empty comparisons when only availability changes', async () => {
    respond(`${api}/versions/2/compare/1`, {
      book_year: readyPreview.book_year, previous: savedVersion.metadata,
      current: { ...newerVersion.metadata, edition: null, availability: 'unsupported_country' },
      filing_rows_comparable: false, changes: [], source_changes: [],
    } satisfies S['BookCloseVersionComparison'])
    const { view, i18n } = await open(`${versions}/2/compare/1`)
    const previous = view.get('[data-comparison-version="1"]')
    const current = view.get('[data-comparison-version="2"]')
    expect(previous.get('[data-comparison-country]').text()).toBe('NL')
    expect(previous.get('[data-comparison-edition]').text()).toContain('NL · 2026')
    expect(previous.get('[data-comparison-availability="supported"]').text()).toBe('Available')
    expect(current.get('[data-comparison-country]').text()).toBe('BE')
    expect(current.get('[data-comparison-edition]').text()).toBe('None')
    expect(current.get('[data-comparison-availability="unsupported_country"]').text()).toBe('No edition for this country')
    expect(view.get('[data-comparison-section="amounts"]').text()).toContain('There are no amount changes')
    expect(view.get('[data-comparison-section="sources"]').text()).toContain('There are no accrual source changes')
    expect(view.get('[data-comparison-section="bank"]').text()).toContain('There are no bank entry changes')
    expect(view.find('[data-comparison-row]').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(current.get('[data-comparison-availability]').text()).toBe('该国家暂无申报版次')
    expect(view.get('[data-comparison-section="sources"]').text()).toContain('没有权责发生制来源变更')
  })

  it('shows both saved dates for an amount-neutral correction and opens its exact frozen source', async () => {
    const corrected = { ...expense, id: expense.id.replace('2026-12-29', '2026-12-30'), recognized_on: '2026-12-30' }
    respond(`${api}/versions/2/compare/1`, {
      book_year: readyPreview.book_year, previous: savedVersion.metadata,
      current: { ...savedVersion.metadata, id: newerVersion.metadata.id, version: 2 },
      filing_rows_comparable: true, changes: [],
      source_changes: [{ previous: expense, current: corrected }],
    } satisfies S['BookCloseVersionComparison'])
    const { view, i18n } = await open(`${versions}/2/compare/1`)
    const source = view.get(`[data-comparison-source="${expense.document_id}"]`)
    const previous = source.get('[data-comparison-source-side="previous"]')
    const current = source.get('[data-comparison-source-side="current"]')
    expect(previous.get('time').attributes('datetime')).toBe('2026-12-29')
    expect(current.get('time').attributes('datetime')).toBe('2026-12-30')
    expect(previous.text()).toContain('30.00')
    expect(current.text()).toContain('30.00')
    expect(view.get('[data-comparison-section="amounts"]').text()).toContain('There are no amount changes')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('[data-comparison-section="sources"] h2').text()).toBe('权责发生制来源变更')
    const link = previous.get('a')
    expect(link.text()).toBe('查看关账时的来源')
    expect(link.attributes('href')).toBe(`${versions}/1#accrual-source-${expense.id}`)

    respond(`${api}/versions/1`, savedVersion)
    await link.trigger('click')
    await flushPromises()
    const captured = view.get(`[data-captured-source="${expense.id}"]`)
    expect(captured.get('time').attributes('datetime')).toBe('2026-12-29')
    expect(captured.element.closest('details')?.open).toBe(true)
    expect(document.activeElement).toBe(captured.element)
  })

  it('shows both frozen bank classifications and opens the exact source in each version', async () => {
    const previousEntry = savedVersion.at_close_evidence.bank_entries[0]!
    const currentEntry = {
      ...previousEntry, classification: 'BUSINESS_PAYMENT', classification_version: 4,
      classification_revision: {
        ...previousEntry.classification_revision, version: 4, classification: 'BUSINESS_PAYMENT',
        reason: 'Corrected from the original bank memo', changed_at: '2027-01-03T11:00:00+01:00',
      },
    } satisfies S['BookCloseBankEntryEvidence']
    const currentVersion = {
      ...savedVersion, metadata: { ...savedVersion.metadata, id: newerVersion.metadata.id, version: 2 },
      at_close_evidence: { ...savedVersion.at_close_evidence, bank_entries: [currentEntry] },
    } satisfies S['BookCloseVersionDetail']
    const account_label = savedVersion.coverage[0]!.label
    const comparison = {
      book_year: readyPreview.book_year, previous: savedVersion.metadata, current: currentVersion.metadata,
      filing_rows_comparable: true, changes: [], source_changes: [],
      bank_changes: [{
        entry_id: bankEntryId,
        previous: { ...previousEntry, account_label }, current: { ...currentEntry, account_label },
      }],
    } satisfies S['BookCloseVersionComparison']
    const comparisonUrl = `${versions}/2/compare/1`
    respond(`${api}/versions/2/compare/1`, comparison)
    const { view, i18n, router } = await open(comparisonUrl)
    const row = () => view.get(`[data-comparison-bank-entry="${bankEntryId}"]`)
    const previous = row().get('[data-comparison-bank-side="previous"]')
    const current = row().get('[data-comparison-bank-side="current"]')
    expect(view.get('[data-comparison-section="bank"] h2').text()).toBe('Bank entry changes')
    expect(previous.get('[data-comparison-bank-classification="PLATFORM_SETTLEMENT"]').text()).toContain('Platform settlement')
    expect(current.get('[data-comparison-bank-classification="BUSINESS_PAYMENT"]').text()).toContain('Business payment')
    expect(previous.text()).toContain('118.00')
    expect(current.text()).toContain('118.00')
    expect(current.text()).toContain('Corrected from the original bank memo')
    expect(current.text()).toContain(currentEntry.classification_revision.actor_id)
    expect(current.get('time[datetime="2027-01-03T11:00:00+01:00"]').text()).toContain('Jan 3, 2027')
    expect(view.get('[data-comparison-section="amounts"]').text()).toContain('There are no amount changes')

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('[data-comparison-section="bank"] h2').text()).toBe('银行交易变更')
    expect(previous.text()).toContain('平台结算')
    expect(current.text()).toContain('业务收付款')
    for (const [side, detail, classification] of [
      ['previous', savedVersion, '平台结算'], ['current', currentVersion, '业务收付款'],
    ] as const) {
      const version = detail.metadata.version
      const link = row().get(`[data-comparison-bank-side="${side}"] a`)
      expect(link.text()).toBe('查看关账时的来源')
      expect(link.attributes('href')).toBe(`${versions}/${version}#bank-entry-${bankEntryId}`)
      respond(`${api}/versions/${version}`, detail)
      await link.trigger('click')
      await flushPromises()
      const captured = view.get(`#bank-entry-${bankEntryId}`)
      expect(captured.text()).toContain(classification)
      expect(captured.element.closest('details')?.open).toBe(true)
      expect(document.activeElement).toBe(captured.element)
      if (side === 'previous') {
        respond(`${api}/versions/2/compare/1`, comparison)
        await router.push(comparisonUrl)
        await flushPromises()
      }
    }
  })
  it('compares a year-end account closure and owner date with zero amount changes in both languages', async () => {
    const closedOn = '2026-12-31'
    const previousOn = '2026-02-14'
    const currentOn = '2026-02-13'
    const cutoff = {
      status: 'verified', signed_balance: '0.00', asset_amount: '0.00', overdraft_amount: '0.00',
    } satisfies S['BookCoverageBoundaryFacts']
    const periods = [
      { start: '2026-01-01', end: closedOn, status: 'verified' },
    ] satisfies S['BookCoveragePeriodFacts'][]
    const opening = { ...cutoff, evidence: [] }
    const account = { ...readyPreview.coverage[0]!, opening, closing: opening, periods }
    const closure = { closed_on: closedOn, source_reference: 'SYNTHETIC ACCOUNT CLOSURE' }
    const closedAccount = { ...account, account_closure: closure, opening_revision: 2 }
    const movement = {
      ...savedVersion.at_close_evidence.owner_movements[0]!, movement_date: previousOn, amount: '10.00',
    }
    const datedMovement = { ...movement, version: 2, movement_date: currentOn }
    const previousVersion = {
      ...savedVersion, coverage: [account],
      at_close_evidence: { ...savedVersion.at_close_evidence, owner_movements: [movement] },
    } satisfies S['BookCloseVersionDetail']
    const currentVersion = {
      ...previousVersion, metadata: { ...previousVersion.metadata, id: newerVersion.metadata.id, version: 2 },
      coverage: [closedAccount],
      at_close_evidence: { ...savedVersion.at_close_evidence, owner_movements: [datedMovement] },
    } satisfies S['BookCloseVersionDetail']
    const accountFacts = { ...account, opening: cutoff, closing: cutoff, closed_on: null }
    const comparison = {
      book_year: readyPreview.book_year, previous: previousVersion.metadata, current: currentVersion.metadata,
      filing_rows_comparable: true, changes: [], source_changes: [], bank_changes: [],
      account_changes: [{
        source_id: bankAccountId, previous: accountFacts,
        current: { ...accountFacts, closed_on: closedOn, opening_revision: 2 },
      }],
      owner_movement_changes: [{
        movement_id: manualMovementId, previous: movement, current: datedMovement,
      }],
    } satisfies S['BookCloseVersionComparison']
    const comparisonUrl = `${versions}/2/compare/1`
    const compareApi = `${api}/versions/2/compare/1`
    respond(compareApi, comparison)
    const { view, i18n, router } = await open(comparisonUrl)
    const accountRow = () => view.get(`[data-comparison-account="${bankAccountId}"]`)
    const ownerRow = () => view.get(`[data-comparison-owner-movement="${manualMovementId}"]`)
    const accountHeading = () => view.get('[data-comparison-section="accounts"] h2').text()
    const ownerHeading = () => view.get('[data-comparison-section="owner-movements"] h2').text()
    expect(accountHeading()).toBe('Bank account coverage changes')
    expect(ownerHeading()).toBe('Owner movement changes')
    expect(accountRow().get('[data-comparison-account-closure="none"]').text()).toBe('No closure recorded')
    expect(accountRow().get(`[data-comparison-account-closure="${closedOn}"] time`).text()).toBe(closedOn)
    for (const [side, version, date] of [
      ['previous', 1, previousOn], ['current', 2, currentOn],
    ] as const) {
      const accountSide = accountRow().get(`[data-comparison-account-side="${side}"]`)
      const ownerSide = ownerRow().get(`[data-comparison-owner-side="${side}"]`)
      expect(accountSide.text()).toContain(`Opening balance version ${version}`)
      expect(accountSide.get('[data-comparison-account-cutoff="closing"]').text()).toMatch(/Verified\s*·\s*0\.00/)
      expect(ownerSide.get('time').attributes('datetime')).toBe(date)
      expect(ownerSide.get('[data-comparison-owner-status="ACTIVE"]').text()).toContain(`Version ${version}`)
      expect(ownerSide.text()).toContain('Contribution')
      expect(ownerSide.text()).toContain('10.00')
    }
    expect(view.get('[data-comparison-section="amounts"]').text()).toContain('There are no amount changes')

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(accountHeading()).toBe('银行账户覆盖变更')
    expect(ownerHeading()).toBe('业主往来变更')
    expect(accountRow().get('[data-comparison-account-closure="none"]').text()).toBe('无终止记录')
    expect(accountRow().text()).toContain('最后存续日（含当日）')
    expect(ownerRow().text()).toContain('注资')
    for (const [side, detail, date] of [
      ['previous', previousVersion, previousOn], ['current', currentVersion, currentOn],
    ] as const) {
      const version = detail.metadata.version
      for (const [row, cells, id] of [
        [accountRow, 'account', `bank-account-${bankAccountId}`],
        [ownerRow, 'owner', `owner-movement-${manualMovementId}`],
      ] as const) {
        const link = row().get(`[data-comparison-${cells}-side="${side}"] a`)
        expect(link.text()).toBe('查看关账时的来源')
        expect(link.attributes('href')).toBe(`${versions}/${version}#${id}`)
        respond(`${api}/versions/${version}`, detail)
        await link.trigger('click')
        await flushPromises()
        const captured = view.get(`#${id}`)
        expect(document.activeElement).toBe(captured.element)
        if (cells === 'owner') {
          expect(captured.get('time').attributes('datetime')).toBe(date)
          expect(captured.element.closest('details')?.open).toBe(true)
        } else {
          expect(captured.text().includes(closure.source_reference)).toBe(side === 'current')
        }
        respond(compareApi, comparison)
        await router.push(comparisonUrl)
        await flushPromises()
      }
    }
  })
})

describe('read-only annual book history', () => {
  it('distinguishes a March account closure from verified empty coverage and reads the pinned evidence in both languages', async () => {
    const zero = { signed_balance: '0.00', asset_amount: '0.00', overdraft_amount: '0.00', evidence: [] }
    const proof: S['BookEvidence'] = {
      kind: 'bank_account_closed', source_id: bankAccountId, bank_source_id: bankAccountId,
      reference: 'BANK-CERTIFICATE-AT-CLOSE', effective_on: '2026-03-31', amount: '0.00',
      explanation_key: 'incomeTax.balance.evidence.bank_account_closed',
    }
    const previous: S['BookCloseBankCoverage'] = {
      ...readyPreview.coverage[0]!,
      account_closure: { closed_on: '2026-03-31', source_reference: proof.reference! },
      opening: { ...zero, status: 'verified' },
      closing: { ...zero, status: 'closed', evidence: [proof] },
      periods: [
        { start: '2026-01-01', end: '2026-03-31', status: 'verified', import_id: bankImportId },
        { start: '2026-04-01', end: '2026-12-31', status: 'closed' },
      ],
    }
    const replacement: S['BookCloseBankCoverage'] = {
      ...previous, source_id: '10000000-0000-4000-8000-000000000033', label: 'Replacement in April',
      account_closure: null, opening: { ...zero, status: 'not_yet_open' }, closing: { ...zero, status: 'verified' },
      periods: [{ start: '2026-04-01', end: '2026-12-31', status: 'verified' }],
    }
    const currentReference = 'BANK-CERTIFICATE-CURRENT'
    respond(`${api}/preview`, {
      ...readyPreview, coverage: [{
        ...previous, account_closure: { closed_on: '2026-03-31', source_reference: currentReference },
        closing: { ...previous.closing, evidence: [{ ...proof, reference: currentReference }] },
      }, replacement],
    } satisfies S['BookYearPreview'])
    const { view, i18n, router } = await open(preview)
    const old = () => view.get(`[data-coverage-source="${bankAccountId}"]`)
    const active = () => view.get(`[data-coverage-source="${replacement.source_id}"]`)
    const closing = '[data-coverage-position="closing"]'
    expect(old().get('[data-book-account-closure]').text()).toContain(currentReference)
    expect(old().get(`${closing} [data-coverage-status]`).text()).toBe('Account closed')
    expect(old().get(`${closing} [data-coverage-amount="signed_balance"]`).text()).toBe('0.00')
    expect(old().get('li[data-coverage-status="verified"]').text()).toContain('2026-01-01 – 2026-03-31')
    expect(old().get('li[data-coverage-status="closed"]').text()).toContain('2026-04-01 – 2026-12-31')
    expect(active().get(`${closing} [data-coverage-status]`).text()).toBe('Verified')
    expect(active().get(`${closing} [data-coverage-amount="signed_balance"]`).text()).toBe('0.00')
    expect(active().find('[data-book-account-closure]').exists()).toBe(false)

    respond(`${api}/versions/1`, {
      ...savedVersion, coverage: [previous, replacement],
      at_close_evidence: {
        ...savedVersion.at_close_evidence, book_rows: [{ row_id: 'bank', position: 'closing', evidence: [proof] }],
      },
    } satisfies S['BookCloseVersionDetail'])
    await router.push(`${versions}/1`)
    await flushPromises()
    const pinned = old().get('[data-book-account-closure]')
    expect(pinned.text()).toContain('Last active day (inclusive)')
    expect(pinned.text()).toContain(proof.reference)
    expect(pinned.get('time').attributes('datetime')).toBe('2026-03-31')
    expect(view.text()).not.toContain(currentReference)
    const evidence = view.get(`[data-captured-source="${bankAccountId}"]`)
    expect(evidence.text()).toContain('The account had closed by this cutoff.')
    expect(evidence.text()).toContain(proof.reference)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(pinned.text()).toContain('最后存续日（含当日）')
    expect(pinned.text()).toContain('银行注销凭证引用')
    expect(evidence.text()).toContain('该账户在此截止日已注销。')
    expect(old().get(`${closing} [data-coverage-status]`).text()).toBe('账户已注销')
    expect(active().get(`${closing} [data-coverage-status]`).text()).toBe('已核实')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('opens a retained previous version with its Dutch labels and localized explanations after settings and edition change', async () => {
    respond(`${api}/versions`, history)
    const { view, i18n, router } = await open(versions)
    expect(view.findAll('[data-history-version]').map(entry => entry.attributes('data-history-version'))).toEqual(['2', '1'])
    expect(view.get('[data-history-version="2"]').text()).toContain('Active')
    expect(view.get('[data-history-version="2"]').text()).toContain('BE · 2026 · be-2026-test-v1')
    expect(view.get('[data-history-version="1"]').text()).toContain('nl-2026-v1')
    respond(`${api}/versions/1`, savedVersion)
    await view.get('[data-history-version="1"] a').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe(`${versions}/1`)
    expect(view.get('h1').text()).toBe('Book version 1 · 2026')
    expect(view.get('[data-close-version="1"]').text()).toContain('NL · 2026 · nl-2026-v1')
    const row = view.get('[data-book-row="equipment"]')
    expect(row.text()).toContain('Materiële vaste activa')
    expect(row.get('[lang="nl"]').text()).toBe('Materiële vaste activa')
    expect(row.text()).toContain('Opening and closing book values of tangible fixed assets.')
    expect(view.find('form').exists()).toBe(false)
    expect(view.find('button[aria-label^="Edit "]').exists()).toBe(false)
    expect(view.text()).toContain('Frozen worksheet')

    const atClose = view.get('[aria-labelledby="at-close-evidence-heading"]')
    const later = view.get('[aria-labelledby="subsequent-evidence-heading"]')
    expect(atClose.get('[data-captured-source="SUP-AT-CLOSE"]').text()).toContain('Unpaid supplier at close')
    expect(atClose.get(`[data-captured-source="${bankEntryId}"]`).text()).toContain('Platform settlement')
    expect(atClose.get(`[data-captured-source="${bankEntryId}"]`).text()).toContain('Classification version 3')
    expect(atClose.get(`[data-captured-source="${bankEntryId}"]`).text()).toContain('Reviewed the platform payout at close')
    expect(atClose.get(`[data-captured-source="${bankEntryId}"]`).text()).toContain('Captured processor payout row')
    expect(atClose.get(`[data-captured-source="${bankEntryId}"]`).text()).toContain('-2.00')
    expect(atClose.get(`[data-captured-source="${expense.id}"]`).text()).toContain('Synthetic unpaid supplier')
    expect(atClose.get(`[data-captured-source="${manualMovementId}"]`).text()).toContain('Captured owner contribution')
    expect(atClose.text()).not.toContain('Later corroborating bank statement')
    expect(atClose.text()).not.toContain('Later trace-only settlement link')
    expect(later.text()).toContain('Later corroborating bank statement')
    expect(later.text()).toContain('Extra original for the same coverage')
    expect(later.text()).toContain('Import review version 4')
    expect(later.text()).toContain('Later trace-only settlement link')
    expect(later.text()).toContain('Link version 2')
    expect(later.text()).not.toContain('Unpaid supplier at close')

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.get('h1').text()).toBe('账簿版本 1 · 2026 年')
    expect(row.text()).toContain('Materiële vaste activa')
    expect(row.text()).toContain('有形固定资产的期初和期末账面价值。')
    expect(later.text()).toContain('后续追加的证据')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('links from history to the evidence sections of the selected version and opens bank upload', async () => {
    respond(`${api}/versions`, history)
    const { view, router } = await open(versions)
    expect(view.get('a[href="/bank-ledger/imports"]').text()).toBe('Upload bank evidence')
    const previous = view.get('[data-history-version="1"]')
    const previousPath = `${versions}/1`
    const after = `${previousPath}#subsequent-evidence-heading`
    const captured = `${previousPath}#at-close-evidence-heading`
    expect(previous.get(`a[href="${captured}"]`).text()).toBe('Evidence at close')
    respond(`${api}/versions/1`, savedVersion)
    await previous.get(`a[href="${after}"]`).trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(after)
    expect(document.activeElement?.id).toBe('subsequent-evidence-heading')
    expect(view.get('[aria-labelledby="subsequent-evidence-heading"]').text()).toContain('Later corroborating bank statement')
    await view.get(`a[href="${captured}"]`).trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe(captured)
    expect(document.activeElement?.id).toBe('at-close-evidence-heading')
    expect(view.get('[aria-labelledby="at-close-evidence-heading"]').text()).not.toContain('Later corroborating bank statement')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('shows supplemental VAT evidence with the exact revision and a link to the original bank entry', async () => {
    const bankEntry = '10000000-0000-4000-8000-000000000051'
    const supplemental: S['BookCloseSubsequentVatEvidence'] = {
      id: '10000000-0000-4000-8000-000000000052',
      kind: 'vat_classification', entry_id: bankEntry, classification_version: 3,
      actor_id: savedVersion.metadata.actor_id, added_at: '2027-01-03T13:00:00+01:00',
      reason: 'Reviewed the synthetic original', reference: 'VAT-REFERENCE-'.repeat(24),
    }
    respond(`${api}/versions/1`, {
      ...savedVersion, subsequent_evidence: [...savedVersion.subsequent_evidence, supplemental],
    } satisfies S['BookCloseVersionDetail'])
    const { view, i18n } = await open(`${versions}/1`)
    const later = view.get(`[data-subsequent-evidence="${supplemental.id}"]`)
    expect(later.text()).toContain('VAT classification evidence')
    expect(later.text()).toContain('Classification version 3')
    expect(later.text()).toContain(supplemental.reason)
    expect(later.text()).toContain(supplemental.reference)
    expect(later.get('a').attributes('href')).toBe(`/bank-ledger?entry=${bankEntry}&year=2026`)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(later.text()).toContain('VAT 分类追加证据')
  })

  it('downloads the retained expense original from its own evidence section and book version', async () => {
    const inboxId = '10000000-0000-4000-8000-000000000034'
    const original: S['BookCloseExpenseAttachment'] = {
      id: '10000000-0000-4000-8000-000000000035',
      expense_id: expense.document_id, filename: '收据.png', mime_type: 'image/png', byte_size: 12,
      actor_id: null, added_at: '2026-12-30T15:00:00+01:00',
      source: 'receipt_inbox', receipt_inbox_id: inboxId,
    }
    const supplemental: S['BookCloseSubsequentExpenseAttachment'] = {
      ...original,
      id: '10000000-0000-4000-8000-000000000036', kind: 'expense_attachment',
      actor_id: savedVersion.metadata.actor_id, added_at: '2027-01-03T13:00:00+01:00',
      source: 'expense_upload', receipt_inbox_id: null, filename: 'Later receipt.png',
    }
    respond(`${api}/versions/1`, {
      ...savedVersion,
      at_close_evidence: { ...savedVersion.at_close_evidence, expense_attachments: [original] },
      subsequent_evidence: [...savedVersion.subsequent_evidence, supplemental],
    } satisfies S['BookCloseVersionDetail'])
    const { view, router, i18n } = await open(`${versions}/1`)
    const captured = view.get('[data-captured-evidence="expense-attachments"]')
    const later = view.get(`[data-subsequent-evidence="${supplemental.id}"]`)
    expect(captured.get('summary').text()).toBe('Expense attachments (1)')
    expect(captured.text()).toContain(`Receipt inbox ${inboxId}`)
    expect(captured.text()).toContain('image/png · 12 bytes')
    expect(later.text()).toContain('Uploaded to expense')
    expect(later.text()).toContain(supplemental.actor_id)
    const button = captured.get(`[data-close-attachment="${original.id}"]`)
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:book-receipt')
    const revokeUrl = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      expect(this.download).toBe(original.filename)
    })
    try {
      fetchMock.mockImplementationOnce(async (input, init) => {
        expect(input).toBe(`${api}/versions/1/attachments/${original.id}/content`)
        expect(init?.credentials).toBe('include')
        return new Response('original', { headers: {
          'Content-Type': 'image/png',
          'Content-Disposition': "attachment; filename*=UTF-8''%E6%94%B6%E6%8D%AE.png",
        } })
      })
      await button.trigger('click')
      await flushPromises()
      expect(createUrl).toHaveBeenCalledOnce()
      expect(click).toHaveBeenCalledOnce()
      expect(revokeUrl).toHaveBeenCalledWith('blob:book-receipt')
    } finally {
      createUrl.mockRestore()
      revokeUrl.mockRestore()
      click.mockRestore()
    }
    respond(`${api}/versions/1/attachments/${supplemental.id}/content`, {}, 404)
    await later.get(`[data-close-attachment="${supplemental.id}"]`).trigger('click')
    await flushPromises()
    expect(later.get('[role="alert"]').text()).toBe('Could not download the original expense attachment.')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(button.text()).toBe('下载 收据.png')
    expect(later.get('[role="alert"]').text()).toBe('无法下载费用原件。')

    respond(`${api}/versions/2`, newerVersion)
    await router.push(`${versions}/2`)
    await flushPromises()
    expect(view.find('[data-captured-evidence="expense-attachments"]').exists()).toBe(false)
    expect(view.get('[aria-labelledby="subsequent-evidence-heading"]').text()).toContain('此版本关账后尚未追加证据。')
  })

  it('shows captured fixed-asset inputs and versions with links to the register year and source purchase', async () => {
    respond(`${api}/versions/1`, savedVersion)
    const { view, i18n } = await open(`${versions}/1`)
    const disclosure = view.get('[data-captured-evidence="fixed-assets"]')
    expect(disclosure.get('summary').text()).toBe('Fixed asset register (1)')
    const asset = disclosure.get(`[data-captured-asset="${fixedAssetEvidence.asset_id}"]`)
    expect(asset.get(`a[href="/fixed-assets?asset=${fixedAssetEvidence.asset_id}&year=2026"]`).exists()).toBe(true)
    expect(asset.get(`a[href="/expenses/${fixedAssetEvidence.acquisition_expense_id}/edit"]`).exists()).toBe(true)
    expect(asset.findAll('time').map(time => time.attributes('datetime'))).toEqual(['2026-01-04', '2026-01-10'])
    function values() {
      const amounts = asset.findAll('dd')
      return Object.fromEntries(asset.findAll('dt').map((label, index) => [label.text(), amounts[index]!.text()]))
    }
    expect(values()).toMatchObject({
      'Asset register version': '2', 'Annual use version': `3 · ${fixedAssetEvidence.annual_use_id}`,
      'Acquisition cost': 'EUR 600.00', 'Estimated residual value': 'EUR 0.00', 'Use type': 'Mixed use',
      'Default business use': '80.000%', 'Estimated annual business use': '75.000%', 'Actual annual business use': '62.500%',
    })
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(disclosure.get('summary').text()).toBe('固定资产登记簿 (1)')
    expect(values()).toMatchObject({ 年度预估业务使用比例: '75.000%', 年度实际业务使用比例: '62.500%' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('shows pending in-service as a captured state while retaining the unknown actual use', async () => {
    respond(`${api}/versions/1`, {
      ...savedVersion,
      at_close_evidence: {
        ...savedVersion.at_close_evidence,
        fixed_assets: [{
          ...fixedAssetEvidence,
          acquisition_on: '2026-12-29',
          in_service_on: null,
          actual_business_percentage: null,
        }],
      },
    })
    const { view, i18n } = await open(`${versions}/1`)
    const asset = view.get(`[data-captured-asset="${fixedAssetEvidence.asset_id}"]`)
    function values() {
      const amounts = asset.findAll('dd')
      return Object.fromEntries(asset.findAll('dt').map((label, index) => [label.text(), amounts[index]!.text()]))
    }

    expect(asset.findAll('time').map(time => time.attributes('datetime'))).toEqual(['2026-12-29'])
    expect(values()).toMatchObject({
      'In-service date': 'Pending in-service at close',
      'Acquisition cost': 'EUR 600.00',
      'Estimated annual business use': '75.000%',
      'Actual annual business use': 'Unknown',
    })
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(values()).toMatchObject({
      投入使用日期: '关账时待投入使用',
      购置成本: 'EUR 600.00',
      年度预估业务使用比例: '75.000%',
      年度实际业务使用比例: '未知',
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('handles a direct missing version, a failed retry, an empty history and a successful retry', async () => {
    respond(`${api}/versions/3`, { detail: { code: 'book_close_version_not_found', year: 2026, version: 3 } }, 404)
    const { view } = await open(`${versions}/3`)
    expect(view.get('[role="alert"]').text()).toContain('This book version could not be found.')
    respond(`${api}/versions/3`, {}, 503)
    await view.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(view.get('[role="alert"]').text()).toContain('Could not load the annual books.')
    respond(`${api}/versions/3`, { ...newerVersion, metadata: { ...newerVersion.metadata, version: 3 } })
    await view.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(view.find('[data-close-version="3"]').exists()).toBe(true)
    respond(`${api}/versions`, emptyHistory)
    await view.get(`a[href="${versions}"]`).trigger('click')
    await flushPromises()
    expect(view.text()).toContain('No book versions have been saved for this year.')
  })

  it('ignores a slow detail load after navigating directly to a different version', async () => {
    const resolveNewer = pending(`${api}/versions/2`)
    const { view, router } = await open(`${versions}/2`)
    expect(view.text()).toContain('Loading annual books')
    respond(`${api}/versions/1`, savedVersion)
    await router.push(`${versions}/1`)
    await flushPromises()
    resolveNewer(newerVersion)
    await flushPromises()
    expect(view.get('[data-close-version="1"]').exists()).toBe(true)
    expect(view.find('[data-close-version="2"]').exists()).toBe(false)
    expect(view.get('h1').text()).toBe('Book version 1 · 2026')
  })
})
