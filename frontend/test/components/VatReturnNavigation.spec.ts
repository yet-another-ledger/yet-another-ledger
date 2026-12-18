import { expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { NConfigProvider } from 'naive-ui'
import { createPinia } from 'pinia'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import { get } from '../../src/api/http'
import type { VatBalance } from '../../src/api/vatBalance'
import VatBalancePanel from '../../src/components/reports/VatBalancePanel.vue'
import en from '../../src/locales/en.json'
import VatReturn from '../../src/views/reports/VatReturn.vue'

vi.mock('../../src/api/http', async importOriginal => ({
  ...await importOriginal<typeof import('../../src/api/http')>(),
  get: vi.fn(),
}))

function report(year: number, quarter: number) {
  const box = { base: '0', vat: '0' }
  return {
    year, quarter, from: `${year}-01-01`, to: `${year}-03-31`, is_last_period_of_year: false,
    boxes: Object.fromEntries(['1a', '1b', '1c', '1d', '1e', '2a', '3a', '3b', '3c', '4a', '4b', '5b']
      .map(code => ['box_' + code, box])),
    totals: { output_vat_total: box, net_payable_or_refundable: box },
    warnings: [], infos: [], disclaimer: `Synthetic VAT evidence ${year} Q${quarter}`,
  }
}

it('keeps VAT results and loading aligned with the latest quarter query through delayed replies and back navigation', async () => {
  const requests = new Map<string, { resolve: (value: unknown) => void; reject: (error: Error) => void }>()
  vi.mocked(get).mockImplementation(url => new Promise((resolve, reject) => {
    requests.set(url, { resolve, reject })
  }))
  function request(year: number, quarter: number) {
    const pending = requests.get(`/api/v1/reports/vat-return?year=${year}&quarter=${quarter}`)
    if (!pending) throw new Error('Missing quarterly request')
    return pending
  }

  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/vat', component: VatReturn }] })
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en } })
  await router.push('/vat?year=2025&quarter=1')
  const view = mount({ template: '<RouterView />' }, { global: { plugins: [createPinia(), router, i18n] } })
  try {
    await router.push('/vat?year=2026&quarter=2')
    await flushPromises()
    expect(view.getComponent(VatBalancePanel).props('year')).toBe(2026)
    expect(view.find('.n-spin').exists()).toBe(true)

    request(2025, 1).resolve(report(2025, 1))
    await flushPromises()
    expect(view.find('.n-spin').exists()).toBe(true)
    expect(view.text()).not.toContain('Synthetic VAT evidence 2025 Q1')

    request(2026, 2).resolve(report(2026, 2))
    await flushPromises()
    expect(view.text()).toContain('Synthetic VAT evidence 2026 Q2')
    expect(view.find('.n-spin').exists()).toBe(false)

    await router.push('/vat?year=2027&quarter=3')
    await flushPromises()
    router.back()
    await flushPromises()
    expect(view.getComponent(VatBalancePanel).props('year')).toBe(2026)
    request(2026, 2).resolve(report(2026, 2))
    await flushPromises()
    request(2027, 3).reject(new Error('Outdated transport failure'))
    await flushPromises()
    expect(view.text()).toContain('Synthetic VAT evidence 2026 Q2')
    expect(view.text()).not.toContain('Outdated transport failure')
  } finally {
    view.unmount()
  }
})

function balance(year: number): VatBalance {
  const cell = {
    native_amount: null, supplemental_amount: null, amount: null, status: 'not_applicable' as const,
    explanation_key: 'incomeTax.noAmount', evidence: [], supplement: null,
    can_edit: true, can_mark_not_applicable: true,
  }
  const view = {
    through: `${year}-12-31`, basis: 'synthetic', kind: 'incomplete' as const,
    payable: null, receivable: null, items: [],
  }
  return {
    year, currency: 'EUR', book_basis: 'book', vat_basis: 'vat', active_close_version: null,
    opening_basis: {
      kind: 'documented', explanation_key: '', previous_book_year: null, close_version_id: null,
      close_version: null, provisional: false,
    },
    quarters: [], settlements: [], adjustments: [], manual_balance: null,
    cutoff: view, current: view,
    cells: [{
      row: 'vat_payable', opening: cell, existing: cell, proposed: null, difference: null,
      detail_reference: 'vat_payable', periods: [],
    }],
    issues: [], book_difference: '0', proposed_book_difference: null,
    replacement_required: false, replacement_confirmed: false,
  }
}

const now = new Date()
const currentYear = now.getFullYear()
const worksheetYear = currentYear - 1

it.each([
  { entry: '/vat', fromWorksheet: false },
  { entry: `/vat?year=${worksheetYear}&quarter=1&view=review&page=2&return_close_year=${worksheetYear}#summary`, fromWorksheet: true },
])('restores a manually selected VAT period from $entry after visiting its worksheet row', async ({ entry, fromWorksheet }) => {
  const request = vi.mocked(get)
  request.mockReset()
  request.mockImplementation(async url => {
    const parsed = new URL(url, 'http://example.test')
    if (parsed.pathname.endsWith('/vat-return')) {
      return report(Number(parsed.searchParams.get('year')), Number(parsed.searchParams.get('quarter')))
    }
    return balance(Number(parsed.pathname.split('/').at(-2)))
  })

  const worksheet = { template: '<div id="book-row-vat_payable-closing">Synthetic worksheet row</div>' }
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/vat', name: 'report-vat-return', component: VatReturn },
    { path: '/worksheet', name: 'report-income-tax', component: worksheet },
  ] })
  if (fromWorksheet) await router.push(`/worksheet?year=${worksheetYear}`)
  await router.push(entry)
  const initialQuery = { ...router.currentRoute.value.query }
  const initialHash = router.currentRoute.value.hash
  let releaseYearNavigation: (() => void) | undefined
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en } })
  const view = mount({
    components: { NConfigProvider },
    template: `
      <NConfigProvider>
        <RouterView v-slot="{ Component, route }">
          <component :is="Component" :key="route.path" />
        </RouterView>
      </NConfigProvider>`,
  }, { attachTo: document.body, global: { plugins: [createPinia(), router, i18n] } })

  async function choose(label: string, offset: number) {
    const control = view.get<HTMLElement>(`[aria-label="${label}"] [tabindex="0"]`)
    control.element.focus()
    expect(document.activeElement).toBe(control.element)
    await control.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    for (let step = 0; step < Math.abs(offset); step++) {
      await control.trigger('keydown', { key: offset < 0 ? 'ArrowUp' : 'ArrowDown' })
    }
    await control.trigger('keydown', { key: 'Enter' })
    await flushPromises()
  }

  try {
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(1)
    const initialYear = fromWorksheet ? worksheetYear : currentYear
    const initialQuarter = fromWorksheet ? 1 : Math.ceil((now.getMonth() + 1) / 3)
    const year = currentYear - 2
    const quarter = initialQuarter === 4 ? 3 : 4
    if (fromWorksheet) {
      // Let the quarter change overtake an in-flight year navigation.
      router.beforeEach(to => {
        if (to.name === 'report-vat-return' && to.query.year === String(year) && to.query.quarter === '1') {
          return new Promise<void>(resolve => { releaseYearNavigation = resolve })
        }
      })
    }
    const vat = en.reports.vat
    const quarterLabel = quarter === 4 ? vat.q4 : vat.q3
    await choose(vat.year, initialYear - year)
    if (fromWorksheet) {
      expect(releaseYearNavigation).toBeDefined()
      expect(router.currentRoute.value.query).toEqual(initialQuery)
    }
    await choose(vat.quarter, quarter - initialQuarter)
    releaseYearNavigation?.()
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ ...initialQuery, year: String(year), quarter: String(quarter) })
    expect(router.currentRoute.value.hash).toBe(initialHash)
    expect(request).toHaveBeenCalledTimes(fromWorksheet ? 2 : 3)
    expect(view.text()).toContain(`Synthetic VAT evidence ${year} Q${quarter}`)

    async function openBalance() {
      await view.get('.vat-balance button').trigger('click')
      await flushPromises()
      expect(request).toHaveBeenLastCalledWith(`/api/v1/reports/income-tax/${year}/vat-balance`)
    }

    await openBalance()
    const callsBeforeWorksheet = request.mock.calls.length
    const worksheetLink = view.get('a[href*="#book-row-vat_payable-closing"]')
    expect(worksheetLink.text()).toBe(en.vatBalance.openWorksheetRow)
    await worksheetLink.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ year: String(year) })
    expect(view.text()).toContain('Synthetic worksheet row')
    expect(request).toHaveBeenCalledTimes(callsBeforeWorksheet)

    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ ...initialQuery, year: String(year), quarter: String(quarter) })
    expect(router.currentRoute.value.hash).toBe(initialHash)
    expect(request).toHaveBeenCalledTimes(callsBeforeWorksheet + 1)
    expect(view.get(`[aria-label="${vat.year}"] .n-base-selection`).text()).toBe(String(year))
    expect(view.get(`[aria-label="${vat.quarter}"] .n-base-selection`).text()).toBe(quarterLabel)
    expect(view.text()).toContain(`Synthetic VAT evidence ${year} Q${quarter}`)
    expect(view.getComponent(VatBalancePanel).props('year')).toBe(year)
    await openBalance()
  } finally {
    releaseYearNavigation?.()
    view.unmount()
  }
})
