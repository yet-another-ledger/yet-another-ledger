import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { NConfigProvider, NDatePicker, NDialogProvider, NInputNumber, NMessageProvider, NModal } from 'naive-ui'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { components } from '../../src/api/schema'
import MileageSettings from '../../src/components/settings/MileageSettings.vue'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import FixedAssetRegister from '../../src/views/FixedAssetRegister.vue'
import BatteryAssets from '../../src/views/battery/BatteryAssets.vue'
import ExpenseEdit from '../../src/views/expenses/ExpenseEdit.vue'
import MileageExpenseEdit from '../../src/views/expenses/MileageExpenseEdit.vue'
import ReceiptInbox from '../../src/views/expenses/ReceiptInbox.vue'
import { closedBookConflict } from '../fixtures/closedBookConflict'

type Schema = components['schemas']
const fetchMock = vi.fn<typeof fetch>()
const conflictSelector = '[data-book-year-conflict="BOOK_YEAR_CLOSED"]'
const reopenPath = '/reports/income-tax/2027/pre-close'
const blank = { template: '<div />' }
const timestamp = '2026-12-01T10:00:00Z'
const transportType = {
  id: 'car', name: 'Private car', active: true, created_at: timestamp, updated_at: timestamp,
} satisfies Schema['MileageTransportTypeRead']
const purchase = {
  id: 'purchase', kind: 'PURCHASE', expense_date: '2027-01-03', category_id: 'category',
  category_name: 'Tools', supplier_name: 'Supplier before edit', vat_treatment_id: 'treatment',
  vat_treatment_code: 'NL_DOMESTIC_PURCH', vat_treatment_label: 'Domestic purchase', vat_treatment_effect: 'APPLY_RATE',
  vat_rate_id: 'vat', vat_rate_percent: '21', vat_rate_label: 'Standard',
  net_amount: '100.000', vat_amount: '21.000', gross_amount: '121.000',
  deductible: true, currency: 'EUR', exchange_rate: '1.000',
  base_net_amount: '100.000', base_vat_amount: '21.000', base_gross_amount: '121.000',
  paid_by: 'BUSINESS', business_percentage: '100', depreciation_years: 1,
  include_in_pl: true, pl_cost_basis: 'AUTO', is_draft: false, created_at: timestamp, updated_at: timestamp,
} satisfies Schema['ExpenseRead']
let host: VueWrapper | undefined

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status })
}

function button(view: VueWrapper, name: string) {
  const found = view.findAll('button').find(control => control.text() === name)
  if (!found) throw new Error(`Missing button ${name}`)
  return found
}

function assertConflict(view: VueWrapper) {
  const alert = view.get(conflictSelector)
  expect(alert.text()).toContain('This change affects closed book years 2025 and 2026.')
  expect(alert.get('a').attributes()).toMatchObject({ href: reopenPath, target: '_blank', rel: 'noopener' })
  expect(view.text()).not.toContain('[object Object]')
  return alert
}

function writes(path: string, method: 'PUT' | 'POST') {
  return fetchMock.mock.calls.filter(([url, init]) => url === path && init?.method === method)
    .map(([, init]) => JSON.parse(String(init?.body)))
}

function purchaseDictionaries(url: unknown) {
  if (url === '/api/v1/expense-categories') return json({ items: [{ id: 'category', name: 'Tools' }] })
  if (url === '/api/v1/vat-treatments') return json({ items: [
    { id: 'treatment', code: 'NL_DOMESTIC_PURCH', label: 'Domestic purchase', active: true, side: 'PURCHASE', effect: 'APPLY_RATE' },
  ] })
  if (url === '/api/v1/vat-rates') return json({ items: [{ id: 'vat', percent: '21', label: 'Standard' }] })
}

const providers = defineComponent({
  setup: (_, { slots }) => () => h(NConfigProvider, null, {
    default: () => h(NMessageProvider, null, {
      default: () => h(NDialogProvider, null, { default: slots.default }),
    }),
  }),
})

async function render(viewComponent: typeof ExpenseEdit | typeof MileageExpenseEdit | typeof FixedAssetRegister
  | typeof BatteryAssets | typeof MileageSettings | typeof ReceiptInbox, path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/expenses', component: blank },
    { path: '/expenses/:id/edit', component: ExpenseEdit },
    { path: '/expenses/mileage/:id/edit', component: MileageExpenseEdit },
    { path: '/receipt-inbox/:id', component: ReceiptInbox },
    { path: '/fixed-assets', component: FixedAssetRegister },
    { path: '/battery-assets/:id', component: BatteryAssets },
    { path: '/settings', component: MileageSettings },
    { path: '/reports/income-tax/:year/pre-close', name: 'report-book-year-preview', component: blank },
  ] })
  await router.push(path)
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  host = mount(providers, {
    attachTo: document.body,
    slots: { default: () => h(viewComponent) },
    global: { plugins: [createPinia(), router, i18n] },
  })
  await flushPromises()
  return { view: host.getComponent(viewComponent), router, i18n }
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  host?.unmount()
  host = undefined
  document.body.innerHTML = ''
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('closed book-year expense and asset writes', () => {
  it('keeps a backdated purchase edit and saves it when the user chooses the original open date', async () => {
    const path = '/api/v1/expenses/purchase'
    fetchMock.mockImplementation(async (url, init) => {
      if (url === path && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as Schema['ExpenseInput']
        return body.expense_date < '2027' ? json(closedBookConflict, 409) : json({ ...purchase, ...body })
      }
      if (url === path) return json(purchase)
      if (url === `${path}/attachments`) return json({ items: [] })
      if (url === `${path}/cost-preview`) return json({})
      const dictionary = purchaseDictionaries(url)
      if (dictionary) return dictionary
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, router } = await render(ExpenseEdit, '/expenses/purchase/edit?tab=purchase')
    const supplier = view.get<HTMLInputElement>(`input[placeholder="${en.expenses.supplierPlaceholder}"]`)
    const date = view.getComponent(NDatePicker)
    await supplier.setValue('Edited supplier')
    await date.vm.$emit('update:formattedValue', '2026-12-30')
    await view.get('form').trigger('submit')
    await flushPromises()
    assertConflict(view)
    expect(router.currentRoute.value.fullPath).toBe('/expenses/purchase/edit?tab=purchase')
    expect(supplier.element.value).toBe('Edited supplier')
    expect(date.props('formattedValue')).toBe('2026-12-30')

    await date.vm.$emit('update:formattedValue', '2027-01-03')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(view.text()).toContain(en.expenses.saveSuccess)
    expect(writes(path, 'PUT')).toMatchObject([
      { expense_date: '2026-12-30', supplier_name: 'Edited supplier' },
      { expense_date: '2027-01-03', supplier_name: 'Edited supplier' },
    ])
  })

  it('keeps the original download and unsaved form when removing a closed-year receipt is rejected', async () => {
    const path = '/api/v1/expenses/purchase'
    const deletePath = '/api/v1/attachments/original'
    const file = {
      id: 'original', expense_id: 'purchase', filename: 'original.png', mime_type: 'image/png',
      byte_size: 128, created_at: timestamp,
    } satisfies Schema['ExpenseAttachmentRead']
    let closed = true
    fetchMock.mockImplementation(async (url, init) => {
      if (url === path) return json({ ...purchase, expense_date: '2026-12-30' })
      if (url === `${path}/attachments`) return json({ items: [file] })
      if (url === deletePath && init?.method === 'DELETE') {
        return closed ? json(closedBookConflict, 409) : new Response(null, { status: 204 })
      }
      if (url === `${path}/cost-preview`) return json({})
      const dictionary = purchaseDictionaries(url)
      if (dictionary) return dictionary
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, i18n } = await render(ExpenseEdit, '/expenses/purchase/edit?tab=purchase')
    const supplier = view.get<HTMLInputElement>(`input[placeholder="${en.expenses.supplierPlaceholder}"]`)
    await supplier.setValue('Unsaved supplier edit')
    const remove = async () => {
      await button(view.get('.attach-item'), en.receipt.delete).trigger('click')
      await nextTick()
      const confirmation = document.querySelector<HTMLButtonElement>('.n-popconfirm__action button:last-child')
      if (!confirmation) throw new Error('Missing receipt delete confirmation')
      confirmation.click()
      await flushPromises()
    }
    await remove()
    assertConflict(view)
    expect(view.get('.attach-item a[download]').attributes()).toMatchObject({
      href: `${deletePath}/content`, download: file.filename,
    })
    expect(supplier.element.value).toBe('Unsaved supplier edit')
    expect(fetchMock.mock.calls.filter(([url]) => url === `${path}/attachments`)).toHaveLength(1)

    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get(conflictSelector).text()).toContain('2025')
    expect(view.get(conflictSelector).text()).not.toContain('This change affects')
    i18n.global.locale.value = 'en'
    await nextTick()
    closed = false
    await remove()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(view.find('.attach-item').exists()).toBe(false)
    expect(supplier.element.value).toBe('Unsaved supplier edit')
    expect(fetchMock.mock.calls.filter(([url, init]) => url === deletePath && init?.method === 'DELETE'))
      .toHaveLength(2)
  })

  it.each(['2027-01-03', '2027-07-03'])('keeps the reviewed receipt group on rejection and retries with local date %s', async dateAfterClose => {
    const path = '/api/v1/receipt-inbox/receipt'
    const confirmationPath = `${path}/confirm?expected_file_revision=4`
    const pending = {
      id: 'receipt', status: 'PENDING', files: [], file_revision: 4, ai_state: 'READY', ai_error_code: null,
      expense_id: null, created_at: timestamp, updated_at: timestamp, confirmed_at: null,
      ai_suggestion: {
        expense_date: '2026-12-30', supplier_name: 'Shop', net_amount: '100', vat_amount: '21',
        vat_rate_percent: '21', suggested_category_id: 'category',
        suggested_vat_treatment: { id: 'treatment', code: 'NL_DOMESTIC_PURCH', reason: 'Domestic receipt' },
      },
    } satisfies Schema['ReceiptInboxRead']
    fetchMock.mockImplementation(async (url, init) => {
      if (url === path) return json(pending)
      if (url === confirmationPath) {
        const body = JSON.parse(String(init?.body)) as Schema['ExpenseInput']
        if (body.expense_date < '2027') return json(closedBookConflict, 409)
        const inbox = { ...pending, status: 'CONFIRMED', expense_id: 'purchase', confirmed_at: timestamp }
        return json({ inbox, expense: { id: 'purchase' } })
      }
      const dictionary = purchaseDictionaries(url)
      if (dictionary) return dictionary
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, router } = await render(ReceiptInbox, '/receipt-inbox/receipt')
    const date = view.get<HTMLInputElement>('[aria-labelledby="receipt-expense-date-label"] input')
    const note = view.get<HTMLTextAreaElement>('textarea')
    await note.setValue('Reviewed purchase')
    await view.get('form').trigger('submit')
    await flushPromises()
    assertConflict(view)
    expect(view.text()).toContain(en.receiptInbox.pending)
    expect(view.text()).not.toContain(en.receiptInbox.conflict)
    expect(date.element.value).toBe('2026-12-30')
    expect(note.element.value).toBe('Reviewed purchase')
    expect(fetchMock.mock.calls.filter(([url]) => url === path)).toHaveLength(1)

    date.element.focus()
    expect(document.activeElement).toBe(date.element)
    await date.setValue(dateAfterClose)
    const enter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })
    date.element.dispatchEvent(enter)
    expect(enter.defaultPrevented).toBe(true)
    expect(writes(confirmationPath, 'POST')).toHaveLength(1)
    await date.trigger('blur')
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(router.currentRoute.value.fullPath).toBe('/expenses/purchase/edit?tab=purchase')
    expect(writes(confirmationPath, 'POST')).toMatchObject([
      { expense_date: '2026-12-30', note: 'Reviewed purchase' },
      { expense_date: dateAfterClose, note: 'Reviewed purchase' },
    ])
  })

  it('retains the backdated mileage form and its calculation before a successful open-year retry', async () => {
    vi.useFakeTimers()
    const path = '/api/v1/mileage-expenses/trip'
    const calculation = {
      one_way_distance_km: '50.000', total_distance_km: '50.000', rate_rule_id: 'rate',
      rate_effective_from: '2025-01-01', rate_per_km: '0.230', amount: '11.50', currency: 'EUR',
    } satisfies Schema['MileageCalculationRead']
    const trip = {
      ...calculation, id: 'trip', trip_date: '2027-02-01', transport_type_id: 'car', transport_type_name: 'Private car',
      created_at: timestamp, updated_at: timestamp,
    } satisfies Schema['MileageExpenseRead']
    fetchMock.mockImplementation(async (url, init) => {
      if (url === '/api/v1/mileage-transport-types') return json({ items: [transportType] })
      if (url === '/api/v1/mileage-expenses/calculate') return json(calculation)
      if (url === path && init?.method === 'PUT') {
        const body = JSON.parse(String(init.body)) as Schema['MileageExpenseWrite']
        return body.trip_date < '2027' ? json(closedBookConflict, 409) : json(trip)
      }
      if (url === path) return json(trip)
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, router } = await render(MileageExpenseEdit, '/expenses/mileage/trip/edit?tab=mileage')
    const date = view.getComponent(NDatePicker)
    const note = view.get<HTMLTextAreaElement>('textarea')
    await note.setValue('Client meeting details')
    await date.vm.$emit('update:formattedValue', '2026-12-31')
    await vi.advanceTimersByTimeAsync(250)
    expect(view.text()).toContain('11.50 EUR')
    expect(button(view, en.common.save).element.disabled).toBe(false)
    await view.get('form').trigger('submit')
    await flushPromises()
    assertConflict(view)
    expect(note.element.value).toBe('Client meeting details')
    expect(date.props('formattedValue')).toBe('2026-12-31')
    expect(view.text()).toContain('11.50 EUR')
    expect(button(view, en.common.save).element.disabled).toBe(false)

    await date.vm.$emit('update:formattedValue', '2027-02-01')
    await vi.advanceTimersByTimeAsync(250)
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(router.currentRoute.value.fullPath).toBe('/expenses?tab=mileage')
    expect(writes(path, 'PUT')).toMatchObject([
      { trip_date: '2026-12-31', note: 'Client meeting details' },
      { trip_date: '2027-02-01', note: 'Client meeting details' },
    ])
  })

  it('retains actual annual use, reason and preview through a closed-year rejection and confirmation retry', async () => {
    const path = '/api/v1/fixed-assets/mixed/annual-use/2026'
    const asset = {
      id: 'mixed', acquisition_expense_id: 'purchase', name: 'Mixed-use asset', acquisition_date: '2026-01-01',
      in_service_date: '2026-01-01', acquisition_cost: '1000.000', residual_value: '0', useful_life_years: 5,
      business_percentage: '50', use_type: 'MIXED_USE', version: 1, pending_in_service: false, yearly_deltas: [],
    } satisfies Schema['FixedAssetRead']
    const estimate = {
      asset_id: 'mixed', year: 2026, estimated_business_percentage: '50', actual_business_percentage: null,
      effective_business_percentage: '50', provisional: true, version: 1, confirmed_at: null,
      full_depreciation: '200', private_use_reduction: '100', net_pnl_effect: '100',
    } satisfies Schema['FixedAssetAnnualUseRead']
    const confirmed = {
      ...estimate, effective_business_percentage: '65', actual_business_percentage: '65', provisional: false,
      version: 2, confirmed_at: timestamp,
    }
    const preview = {
      asset_id: 'mixed', year: 2026, before_business_percentage: '50', after_business_percentage: '65',
      period_deltas: [{ period: '2026', before_business_depreciation: '100', after_business_depreciation: '130', pnl_delta: '30' }],
      affected_periods: ['2026'], preview_token: 'a'.repeat(64),
    } satisfies Schema['FixedAssetAnnualConfirmPreview']
    let bookClosed = true
    let annual: Schema['FixedAssetAnnualUseRead'] = estimate
    fetchMock.mockImplementation(async url => {
      if (url === '/api/v1/fixed-assets?year=2026') return json([asset])
      if (url === path) return json(annual)
      if (url === `${path}/confirm/preview`) return json(preview)
      if (url === `${path}/confirm`) {
        if (bookClosed) return json(closedBookConflict, 409)
        annual = confirmed
        return json(annual)
      }
      if (String(url).endsWith('/revisions')) return json([])
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, i18n } = await render(FixedAssetRegister, '/fixed-assets?asset=mixed&year=2026')
    const percentage = view.findAllComponents(NInputNumber).at(-1)!
    const reason = view.get<HTMLInputElement>(`input[placeholder="${en.fixedAssets.confirmationReason}"]`)
    await percentage.vm.$emit('update:value', 65)
    await reason.setValue('Annual usage log')
    await button(view, en.fixedAssets.previewConfirmation).trigger('click')
    await flushPromises()
    await button(view, en.fixedAssets.confirmActual).trigger('click')
    await flushPromises()
    assertConflict(view)
    expect(view.text()).toContain('50% → 65%')
    expect(reason.element.value).toBe('Annual usage log')
    expect(percentage.props('value')).toBe(65)
    expect(view.text()).toContain('50% · provisional')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get(conflictSelector).text()).toContain('此变更涉及已关账的')
    expect(view.get(conflictSelector).get('a').attributes('href')).toBe(reopenPath)

    bookClosed = false
    await button(view, zh.fixedAssets.confirmActual).trigger('click')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(view.text()).toContain(`65% · ${zh.fixedAssets.confirmedStatus}`)
    expect(writes(`${path}/confirm`, 'POST')).toEqual(Array(2).fill({
      actual_business_percentage: 65, reason: 'Annual usage log', preview_token: preview.preview_token,
    }))
  })

  it('retains a battery Q4 calculation on a closed year and clears it for an ordinary battery version conflict', async () => {
    const path = '/api/v1/battery-assets/battery/annual-use/2026'
    const battery = {
      id: 'battery', acquisition_expense_id: 'purchase', acquisition_expense_date: '2026-01-01', in_service_date: '2026-01-01',
      applicable_years: [2026, 2027, 2028, 2029, 2030], net_basis: '10000', purchase_vat: '2100',
      purchase_vat_rate_percent: '21', currency: 'EUR', version: 1, historical_acknowledged_periods: [],
    }
    const annual = {
      id: 'annual', asset_id: 'battery', year: 2026, version: 1, private_use_percentage: '20', basis_note: 'Usage log',
      confirmed: false, confirmed_at: null, calculation_base: null, calculation_vat: null, asset_version_used: null, evidence: [],
    } satisfies Schema['BatteryAnnualUseRead']
    const calculation = { annual_use_id: 'annual', year: 2026, version: 1, calculation_base: '400.00', calculation_vat: '84.00' }
    let conflict = closedBookConflict as object
    fetchMock.mockImplementation(async url => {
      if (url === '/api/v1/battery-assets?limit=100&offset=0') return json({ items: [battery], total: 1 })
      if (url === '/api/v1/battery-assets/battery') return json(battery)
      if (url === '/api/v1/vat-rates' || String(url).includes('/revisions?limit=100')) return json({ items: [], total: 0 })
      if (url === path) return json(annual)
      if (url === `${path}/calculate`) return json(calculation)
      if (url === `${path}/confirm`) return json(conflict, 409)
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view } = await render(BatteryAssets, '/battery-assets/battery?year=2026')
    await button(view, en.battery.calculate).trigger('click')
    await flushPromises()
    await button(view, en.battery.confirm).trigger('click')
    await flushPromises()
    assertConflict(view)
    expect(view.get('textarea').element.value).toBe('Usage log')
    expect(view.text()).toContain('Q4 box 1d: base 400.00, VAT 84.00')
    expect(button(view, en.battery.confirm).element.disabled).toBe(false)

    conflict = { detail: { code: 'BATTERY_VERSION_CONFLICT', detail: 'The asset version changed.', current_version: 2 } }
    await button(view, en.battery.confirm).trigger('click')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(view.text()).toContain('The asset version changed.')
    expect(button(view, en.battery.confirm).element.disabled).toBe(true)
    expect(writes(`${path}/confirm`, 'POST')).toEqual(Array(2).fill({ expected_version: 1, expected_asset_version: 1 }))
  })
})

it('saves a prospective rate and distinguishes a blocked recalculation from a stale preview and an accepted apply', async () => {
  const path = '/api/v1/mileage-expenses/rate-recalculation'
  const ratePath = '/api/v1/mileage-rates'
  const row = {
    trip_id: 'trip', trip_date: '2027-01-15', new_rate_rule_id: 'rate', old_amount: '11.50', new_amount: '12.00', delta: '0.50',
  } satisfies Schema['MileageRecalculationPreviewItem']
  const openPreview = {
    preview_token: 'open-preview-token', affected_count: 1, old_total: '11.50', new_total: '12.00',
    delta: '0.50', items: [row], total: 1, limit: 20, offset: 0,
  } satisfies Schema['MileageRecalculationPreviewRead']
  const mixedPreview = {
    ...openPreview, preview_token: 'mixed-preview-token', affected_count: 2, total: 2,
    old_total: '23.00', new_total: '24.00', delta: '1.00',
    items: [{ ...row, trip_id: 'old-trip', trip_date: '2026-12-30' }, row],
  }
  let preview = mixedPreview
  let applyResult = () => json(closedBookConflict, 409)
  const rates: Schema['MileageRateRead'][] = []
  fetchMock.mockImplementation(async (url, init) => {
    if (url === '/api/v1/expense-categories') return json({ items: [{ id: 'category', name: 'Mileage', active: true }] })
    if (url === '/api/v1/mileage-transport-types') return json({ items: [transportType] })
    if (url === ratePath && init?.method === 'POST') {
      const rate = { id: 'rate', effective_from: '2027-01-01', rate_per_km: '0.240', created_at: timestamp, updated_at: timestamp }
      rates.push(rate)
      return json(rate, 201)
    }
    if (url === ratePath) return json({ items: rates })
    if (url === '/api/v1/settings/mileage-defaults') return json({ expense_category_id: 'category', default_transport_type_id: 'car' })
    if (String(url).startsWith(`${path}/preview?`)) return json(preview)
    if (url === `${path}/apply`) return applyResult()
    throw new Error(`Unexpected request ${String(url)}`)
  })
  const { view } = await render(MileageSettings, '/settings')
  await button(view, en.mileage.settings.addRate).trigger('click')
  await flushPromises()
  const rateModal = view.findAllComponents(NModal).find(modal => modal.props('show'))!
  await rateModal.getComponent(NDatePicker).vm.$emit('update:formattedValue', '2027-01-01')
  await rateModal.getComponent(NInputNumber).vm.$emit('update:value', 0.24)
  const saveRate = [...document.body.querySelectorAll<HTMLButtonElement>('.n-modal button')]
    .find(control => control.textContent?.trim() === en.common.save)
  expect(saveRate).toBeDefined()
  saveRate!.click()
  await flushPromises()
  expect(writes(ratePath, 'POST')).toEqual([{ transport_type_id: null, effective_from: '2027-01-01', rate_per_km: 0.24 }])
  expect(view.text()).toContain('2027-01-01')
  expect(view.find(conflictSelector).exists()).toBe(false)

  const apply = async () => {
    await button(view, en.mileage.settings.apply).trigger('click')
    await flushPromises()
    const confirm = [...document.body.querySelectorAll<HTMLButtonElement>('.n-dialog button')]
      .findLast(control => control.textContent?.trim() === en.mileage.settings.apply)
    expect(confirm).toBeDefined()
    confirm!.click()
    await flushPromises()
  }
  await button(view, en.mileage.settings.preview).trigger('click')
  await flushPromises()
  await apply()
  assertConflict(view)
  expect(view.text()).toContain('2026-12-30')
  expect(view.text()).toContain('2027-01-15')
  expect(view.text()).not.toContain(en.mileage.settings.previewStale)
  expect(button(view, en.mileage.settings.apply).element.disabled).toBe(false)

  applyResult = () => json({ detail: 'Mileage recalculation preview is stale.' }, 409)
  await apply()
  expect(view.find(conflictSelector).exists()).toBe(false)
  expect(view.text()).toContain(en.mileage.settings.previewStale)
  expect(view.text()).not.toContain('2027-01-15')
  preview = openPreview
  await button(view, en.mileage.settings.preview).trigger('click')
  await flushPromises()
  applyResult = () => {
    preview = { ...openPreview, affected_count: 0, items: [], total: 0, old_total: '0', new_total: '0', delta: '0' }
    return json({ affected_count: 1, old_total: '11.50', new_total: '12.00', delta: '0.50' })
  }
  await apply()
  expect(writes(`${path}/apply`, 'POST')).toEqual([
    { preview_token: 'mixed-preview-token' },
    { preview_token: 'mixed-preview-token' },
    { preview_token: 'open-preview-token' },
  ])
  expect(view.find(conflictSelector).exists()).toBe(false)
  expect(view.text()).toContain('0 records affected.')
  expect(button(view, en.mileage.settings.apply).element.disabled).toBe(true)
})
