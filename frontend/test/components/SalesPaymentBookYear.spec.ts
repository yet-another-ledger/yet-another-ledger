import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type DOMWrapper, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { NDatePicker, NDialogProvider, NInputNumber, NMessageProvider } from 'naive-ui'
import { defineComponent, h, nextTick } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter } from 'vue-router'
import type { components } from '../../src/api/schema'
import DocumentWorkflowPanel from '../../src/components/DocumentWorkflowPanel.vue'
import InvoicePaymentPanel from '../../src/components/InvoicePaymentPanel.vue'
import QuotePaymentPanel from '../../src/components/QuotePaymentPanel.vue'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'

type Schema = components['schemas']
const invoiceId = 'december-invoice'
const invoicePayments = `/api/v1/invoices/${invoiceId}/payments`
const quotePayments = '/api/v1/quotes/accepted-quote/payments'
const creditRefunds = '/api/v1/credit-notes/credit/refunds'
const closed2026 = {
  detail: { code: 'BOOK_YEAR_CLOSED', affected_years: [2026], resolution: { kind: 'reopen_book_year', year: 2026 } },
} satisfies Schema['ClosedBookYearConflictResponse']
const conflictSelector = '[data-book-year-conflict="BOOK_YEAR_CLOSED"]'
const reopenPath = '/reports/income-tax/2026/pre-close'
const fetchMock = vi.fn<typeof fetch>()
let root: VueWrapper | undefined

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status })
}

function payment(id: string, date: string, amount: string, reference: string): Schema['PaymentRead'] {
  return {
    id, invoice_id: invoiceId, origin_type: 'INVOICE', payment_date: date, amount, base_amount: amount, currency: 'EUR',
    reference, created_at: `${date}T12:00:00Z`, updated_at: `${date}T12:00:00Z`,
  }
}

const december = payment('december', '2026-12-29', '20.000', 'December deposit')
const january = payment('january', '2027-01-05', '100.000', 'January receipt')

const before = {
  invoice_id: invoiceId, invoice_number: 'INV-2026-12', total_incl_vat: '120.000', base_total_incl_vat: '120.000',
  paid_total: '20.000', base_paid_total: '20.000', due_amount: '100.000', base_due_amount: '100.000',
  paid_status: 'PARTIALLY_PAID', status: 'SENT', items: [december],
} satisfies Schema['InvoicePaymentsResponse']
const after = {
  ...before, paid_total: '120.000', base_paid_total: '120.000', due_amount: '0.000', base_due_amount: '0.000',
  paid_status: 'PAID', status: 'COMPLETED', items: [december, january],
} satisfies Schema['InvoicePaymentsResponse']

function button(where: VueWrapper | DOMWrapper<Element>, name: string) {
  const match = where.findAll('button').find(control => control.text() === name)
  if (!match) throw new Error(`Missing button ${name}`)
  return match
}

function row(where: VueWrapper, reference: string) {
  const match = where.findAll('.payment-row').find(item => item.text().includes(reference))
  if (!match) throw new Error(`Missing payment ${reference}`)
  return match
}

function assertAlert(where: VueWrapper, years = 'This change affects closed book year 2026.') {
  const alert = where.get(conflictSelector)
  expect(alert.text()).toContain(years)
  expect(alert.get('a').attributes()).toMatchObject({ href: reopenPath, target: '_blank', rel: 'noopener' })
}

function expectPaymentRequest(path: string, method: string, body?: Partial<Schema['PaymentInput']>) {
  const request = fetchMock.mock.calls.findLast(([url, init]) => url === path && init?.method === method)
  expect(request).toBeDefined()
  if (body) expect(JSON.parse(String(request?.[1]?.body))).toMatchObject(body)
}

const host = defineComponent({
  setup: (_, { slots }) => () => h(NMessageProvider, null, {
    default: () => h(NDialogProvider, null, { default: slots.default }),
  }),
})

async function render(component: typeof InvoicePaymentPanel | typeof QuotePaymentPanel | typeof DocumentWorkflowPanel, props: object) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/', component: { template: '<div />' } },
    { path: '/reports/income-tax/:year/pre-close', name: 'report-book-year-preview', component: { template: '<div />' } },
  ] })
  await router.push('/')
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  root = mount(host, {
    attachTo: document.body,
    slots: { default: () => h(component, props) },
    global: { plugins: [createPinia(), router, i18n], stubs: { PdfPreviewDialog: true, DocumentSendDialog: true } },
  })
  await flushPromises()
  return { view: root.getComponent(component), i18n, router }
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  root?.unmount()
  root = undefined
  document.body.innerHTML = ''
  vi.unstubAllGlobals()
})

describe('closed book-year receipt commands', () => {
  it('records a January receipt for a December invoice and retains both paid status and old rows after rejected moves and deletion', async () => {
    fetchMock.mockImplementation(async (url, init) => {
      if (url === '/api/v1/payment-methods') return json({ items: [] })
      if (url === invoicePayments) return init?.method === 'POST' ? json(after, 201) : json(before)
      if (url === '/api/v1/payments/january' && init?.method === 'PUT') return json(closed2026, 409)
      if (url === '/api/v1/payments/december' && ['PUT', 'DELETE'].includes(init?.method ?? '')) return json(closed2026, 409)
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view, i18n, router } = await render(InvoicePaymentPanel, { invoiceId, invoiceStatus: 'SENT' })
    expect(view.text()).toContain('Due: 100.00')
    expect(row(view, 'December deposit').exists()).toBe(true)
    await button(view, 'Record Payment').trigger('click')
    const form = view.get('[data-testid="invoice-payment-record-form"]')
    await form.getComponent(NDatePicker).vm.$emit('update:formattedValue', january.payment_date)
    await form.getComponent(NInputNumber).vm.$emit('update:value', 100)
    await form.get('textarea').setValue('January bank memo')
    await button(view, 'Record').trigger('click')
    await flushPromises()

    expectPaymentRequest(invoicePayments, 'POST', { payment_date: '2027-01-05', amount: 100, note: 'January bank memo' })
    expect(view.emitted('paymentsChanged')).toEqual([[after]])
    expect(view.text()).toContain('Due: 0.00')
    expect(view.findAll('.n-tag').some(tag => tag.text() === 'Paid')).toBe(true)
    expect(row(view, 'December deposit').text()).toContain('20.00')
    expect(row(view, 'January receipt').text()).toContain('100.00')

    for (const [original, date, other] of [[january, '2026-12-31', december], [december, '2027-01-11', january]] as const) {
      await row(view, original.reference!).get('[title="Edit"]').trigger('click')
      const editor = view.get('[data-testid="invoice-payment-edit-form"]')
      const note = editor.get<HTMLTextAreaElement>('textarea')
      await editor.getComponent(NDatePicker).vm.$emit('update:formattedValue', date)
      await note.setValue('Keep this edit available for retry')
      note.element.focus()
      await button(view, 'Save').trigger('click')
      await flushPromises()

      expectPaymentRequest(`/api/v1/payments/${original.id}`, 'PUT', { payment_date: date, note: 'Keep this edit available for retry' })
      assertAlert(view)
      expect(document.activeElement).toBe(note.element)
      expect(editor.getComponent(NDatePicker).props('formattedValue')).toBe(date)
      expect(note.element.value).toBe('Keep this edit available for retry')
      expect(row(view, other.reference!).exists()).toBe(true)
      await button(view, 'Cancel').trigger('click')
      expect(row(view, original.reference!).exists()).toBe(true)
    }

    await row(view, 'December deposit').get('[title="Delete"]').trigger('click')
    await flushPromises()
    const confirm = [...document.body.querySelectorAll<HTMLButtonElement>('.n-dialog button')].find(item => item.textContent?.trim() === 'Delete')
    expect(confirm).toBeDefined()
    confirm!.click()
    await flushPromises()
    expectPaymentRequest('/api/v1/payments/december', 'DELETE')
    assertAlert(view)
    expect(router.currentRoute.value.path).toBe('/')
    i18n.global.locale.value = 'zh'
    await nextTick()
    assertAlert(view, '此变更涉及已关账的 2026 年。')
    expect(view.get(`${conflictSelector} a`).text()).toBe('在新标签页打开 2026 年关账预检')
    expect(row(view, 'December deposit').text()).toContain('20.00')
    expect(row(view, 'January receipt').text()).toContain('100.00')
    expect(view.emitted('paymentsChanged')).toHaveLength(1)
  })

  it('preserves the accepted quote and deposit draft, and retains the standard message for another 409', async () => {
    const existing = { ...december, origin_type: 'QUOTE', quote_id: 'accepted-quote', invoice_id: null } satisfies Schema['PaymentRead']
    const quote = {
      quote_id: 'accepted-quote', quote_number: 'Q-2026', paid_total: '20.000',
      remaining_amount: '100.000', total_incl_vat: '120.000', items: [existing],
    } satisfies Schema['QuotePaymentsResponse']
    let failedPosts = 0
    fetchMock.mockImplementation(async (url, init) => {
      if (url === '/api/v1/payment-methods') return json({ items: [] })
      if (url === quotePayments && !init?.method) return json(quote)
      if (url === quotePayments && init?.method === 'POST') {
        return ++failedPosts === 1 ? json(closed2026, 409) : json({ detail: { code: 'SETTLEMENT_STALE', message: 'Settlement has changed.' } }, 409)
      }
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view } = await render(QuotePaymentPanel, { quoteId: 'accepted-quote', quoteStatus: 'ACCEPTED', canRecordPayment: true })
    await button(view, en.payments.addQuotePayment).trigger('click')
    const date = view.getComponent(NDatePicker)
    await date.vm.$emit('update:formattedValue', '2026-12-30')
    await view.getComponent(NInputNumber).vm.$emit('update:value', 12)
    const note = view.get<HTMLTextAreaElement>('textarea')
    await note.setValue('Quoted deposit note')
    await button(view, 'Record').trigger('click')
    await flushPromises()
    expectPaymentRequest(quotePayments, 'POST', { payment_date: '2026-12-30', amount: 12, note: 'Quoted deposit note' })
    assertAlert(view)
    expect(note.element.value).toBe('Quoted deposit note')
    expect(row(view, existing.reference!).text()).toContain('20.00')
    expect(view.emitted('paymentsChanged')).toBeUndefined()

    await button(view, 'Record').trigger('click')
    await flushPromises()
    expect(view.find(conflictSelector).exists()).toBe(false)
    expect(document.body.textContent).toContain('Settlement has changed.')
    expect(note.element.value).toBe('Quoted deposit note')
  })

  it('keeps credit refund inputs and retained rows for rejected create, edit and delete commands', async () => {
    const earlier = { ...december, origin_type: 'CREDIT_NOTE', credit_note_id: 'credit', direction: 'REFUND' } satisfies Schema['PaymentRead']
    const later = { ...january, origin_type: 'CREDIT_NOTE', credit_note_id: 'credit', direction: 'REFUND' } satisfies Schema['PaymentRead']
    const collection = {
      credit_note_id: 'credit', source_invoice_id: invoiceId, currency: 'EUR',
      issued_entitlement: '150.000', base_issued_entitlement: '150.000', refunded_total: '120.000', base_refunded_total: '120.000',
      remaining_entitlement: '30.000', base_remaining_entitlement: '30.000', chain_refund_due_amount: '30.000',
      base_chain_refund_due_amount: '30.000', items: [earlier, later],
    } satisfies Schema['RefundCollectionRead']
    fetchMock.mockImplementation(async (url, init) => {
      if (url === creditRefunds && !init?.method) return json(collection)
      if (url === creditRefunds && init?.method === 'POST') return json(closed2026, 409)
      if (String(url).endsWith('/artifacts')) return json({ items: [] })
      if (url === '/api/v1/payments/december' && init?.method === 'DELETE') return json(closed2026, 409)
      if (url === '/api/v1/payments/january' && init?.method === 'PUT') return json(closed2026, 409)
      throw new Error(`Unexpected request ${String(url)}`)
    })
    const { view } = await render(DocumentWorkflowPanel, {
      invoice: { id: 'credit', document_kind: 'CREDIT_NOTE', status: 'SENT', source_invoice_id: invoiceId },
      documentChain: { totals: {}, nodes: [], events: [], relations: [], timeline: [], available_actions: [] },
    })
    const editor = view.get('form.workflow-form')
    const note = editor.findAll('.n-form-item').find(item => item.text().includes('Note'))!.get<HTMLInputElement>('input')
    const dialog = () => document.body.querySelector('.workflow-modal')!
    const modalButton = (label: string) => [...dialog().querySelectorAll<HTMLButtonElement>('button')].find(control => control.textContent?.trim() === label)!
    await editor.findAll('input')[0]!.setValue('12.50')
    await editor.getComponent(NDatePicker).vm.$emit('update:formattedValue', '2026-12-30')
    await note.setValue('Retained new refund memo')
    await editor.trigger('submit')
    await flushPromises()
    modalButton('Confirm').click()
    await flushPromises()
    expectPaymentRequest(creditRefunds, 'POST', { payment_date: '2026-12-30', amount: '12.50', note: 'Retained new refund memo' })
    expect(dialog().querySelector(`${conflictSelector} a`)?.getAttribute('href')).toBe(reopenPath)
    expect(note.element.value).toBe('Retained new refund memo')
    modalButton('Cancel').click()
    await flushPromises()

    const refundRows = view.findAll('.n-list-item').filter(item => item.findAll('button').some(control => control.text() === 'Edit'))
    expect(refundRows).toHaveLength(2)
    await button(refundRows[1]!, 'Edit').trigger('click')
    await note.setValue('Keep my edit to the January refund')
    await button(refundRows[0]!, 'Delete').trigger('click')
    await flushPromises()
    modalButton('Confirm').click()
    await flushPromises()

    expectPaymentRequest('/api/v1/payments/december', 'DELETE')
    expect(dialog().querySelector(`${conflictSelector} a`)?.getAttribute('href')).toBe(reopenPath)
    expect(dialog().textContent).toContain('2026-12-29')
    expect(view.text()).toContain('2027-01-05')
    expect(view.emitted('changed')).toBeUndefined()
    modalButton('Cancel').click()
    await flushPromises()
    expect(note.element.value).toBe('Keep my edit to the January refund')
    await editor.trigger('submit')
    await flushPromises()
    modalButton('Confirm').click()
    await flushPromises()
    expectPaymentRequest('/api/v1/payments/january', 'PUT', { payment_date: '2027-01-05', note: 'Keep my edit to the January refund' })
    expect(view.emitted('changed')).toBeUndefined()
  })
})
