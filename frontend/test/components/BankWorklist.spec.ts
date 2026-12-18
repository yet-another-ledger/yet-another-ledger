import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { NConfigProvider, NDatePicker, NDialogProvider, NMessageProvider, NSelect, NSpace, NTag, darkTheme, enUS, dateEnUS } from 'naive-ui'
import { createPinia } from 'pinia'
import { h } from 'vue'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView, type Router } from 'vue-router'
import type {
  BankBatchPreview, BankBatchReceipt, BankBusinessLinkCandidate, BankEntry, BankEntryClassification, BankReviewCommand, BankReviewDetail,
  BankReviewEvidenceField,
  BankReviewHistory, BankReviewSearch, BankSource,
} from '../../src/api/bank'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import { useAuthStore } from '../../src/stores/auth'
import { useBankWorklistStore } from '../../src/stores/bankWorklist'
import { bankReviewScope } from '../../src/router/bankReviewNavigation'
import ExpenseEdit from '../../src/views/expenses/ExpenseEdit.vue'
import ExpenseList from '../../src/views/expenses/ExpenseList.vue'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import BankEntryReview from '../../src/views/bank/BankEntryReview.vue'
import { difference, empty, invoice, payment, removed, suggestions } from '../fixtures/bankBusinessLinks'
import { worklistSnapshot } from '../fixtures/bankWorklist'

const source: BankSource = {
  id: 'bc000000-0000-4000-8000-000000000001',
  label: 'Synthetic account', iban: 'NL69TEST0000000001', currency: 'EUR',
  replaces_source_id: null, opening: null,
}
const winter: BankEntry = {
  id: 'bc000000-0000-4000-8000-000000000002', source_id: source.id,
  booking_date: '2026-01-19', value_date: '2026-01-20', amount: '24.01', evidence_count: 2,
  description: '<img src=x>' + 'LONG-SYNTHETIC-REFERENCE-'.repeat(20),
}
const summer: BankEntry = {
  ...winter, id: 'bc000000-0000-4000-8000-000000000003', booking_date: '2026-07-19',
  description: 'Second page',
}
const reviewPath = '/api/v1/bank/review'
const reviewMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>()
const detailMock = vi.fn()
let view: VueWrapper | undefined

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status })
}

function detail(entry: BankEntry): BankEntryClassification {
  return {
    entry, current: { version: 0, classification: 'UNCLASSIFIED', action: null, reason: null,
      actor_id: null, changed_at: null, manual_movement_id: null, counterpart_entry_id: null,
      recognized_date: null, opening_version: null },
    observations: [], history: [], bank_effect: 'UNKNOWN', manual_candidates: [], transfer_candidates: [],
    manual_link_dates: [], linked_manual_movement: null, transfer_counterpart: null,
  }
}

async function setup(
  readEvidence?: (id: string) => Promise<Response>,
  classification = detail(winter),
  mutate?: (input: string, init?: RequestInit) => Promise<Response>,
  year?: number,
  router?: Router,
  batch?: (input: string, init?: RequestInit) => Promise<Response>,
  routed = false,
) {
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  vi.stubGlobal('fetch', async (input: string, init?: RequestInit) => {
    if (batch && (input === `${reviewPath}/selection` || input.startsWith('/api/v1/bank/batches') ||
      input.endsWith('/links/search'))) {
      return batch(input, init)
    }
    if (routed && input === '/api/v1/users/me') return json({ id: 'synthetic-owner' })
    if (mutate && (init?.method === 'PUT' || input.endsWith('/links'))) return mutate(input, init)
    if (input === '/api/v1/bank/entries?include_entries=false') return json({ sources: [source], entries: [], balances: [] })
    if (input.startsWith(`${reviewPath}/`) && input !== `${reviewPath}/search`) {
      const id = input.split('?')[0]?.split('/').at(-1)
      if (id && readEvidence) return readEvidence(id)
      const entry = [winter, summer].find(item => item.id === id)
      return entry ? json({ ...worklistSnapshot([entry]).items[0], observations: [] })
        : new Response(null, { status: 404 })
    }
    if (input.startsWith(reviewPath)) return reviewMock(input, init)
    if (input.endsWith('/classification')) {
      detailMock()
      if (input.includes(winter.id)) return json(classification)
      if (input.includes(summer.id)) return json(detail(summer))
    }
    throw new Error(`Unexpected request ${input}`)
  })
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  if (routed) await auth.fetchUser()
  view = mount({
    render: () => h(NConfigProvider, { theme: darkTheme, locale: enUS, dateLocale: dateEnUS },
      () => routed ? h(RouterView) : h(BankLedger, { year })),
  }, {
    attachTo: document.body,
    global: { plugins: [pinia, i18n, ...(router ? [router] : [])], stubs: { RouterLink: RouterLinkStub, transition: false } },
  })
  await flushPromises()
  return { wrapper: view, i18n, auth, worklist: useBankWorklistStore(pinia) }
}

afterEach(() => {
  view?.unmount()
  view = undefined
  reviewMock.mockReset()
  detailMock.mockReset()
  vi.unstubAllGlobals()
})

describe('bank worklist controls', () => {
  it('groups matching criteria separately from review reasons and retains both evidence sources', async () => {
    const snapshot = worklistSnapshot([winter, summer])
    const row = snapshot.items[0]!
    row.match = {
      status: 'high_confidence', reasons: ['exact_amount'],
      suggested: { ...payment, match_sources: ['DESCRIPTION'], difference: '0.000',
        reasons: ['linked_invoice_reference', 'exact_amount', 'within_seven_days'] },
    }
    row.reasons = ['classification_unresolved', 'possible_counter_entry']
    row.close_severity = 'blocker'
    row.evidence_matches = [
      { import_id: 'xml', candidate_id: '1', fields: [
        { kind: 'remittance', value: payment.number, location: { kind: 'XML', xml_path: '/Stmt[1]/Ntry[2]' } },
      ] },
      { import_id: 'csv', candidate_id: '2', fields: [
        { kind: 'description', value: payment.number, location: { kind: 'ROW', row: 4 } },
      ] },
    ]
    reviewMock.mockResolvedValueOnce(json(snapshot))
    const { wrapper, i18n } = await setup()
    const expand = wrapper.findAll('button[aria-label="Other dates and review reasons"]')
    await expand[0]!.trigger('click')
    const details = wrapper.get('.bank-worklist-details')
    expect(details.get('time').attributes('datetime')).toBe(winter.value_date)
    expect(details.text()).toContain('EUR 0.000')
    expect(details.text()).toContain(en.bankWorklist.severity.blocker)
    const groups = details.findAll('.bank-worklist-reasons > div')
    expect(groups.map(group => group.get('dt').text())).toEqual([
      en.bankBusinessLinks.matchAssessment, en.bankWorklist.reason,
    ])
    expect(groups[0]!.findAll('li')).toHaveLength(3)
    expect(groups[1]!.findAll('li').map(item => item.text())).toEqual([
      en.bankWorklist.reasons.classification_unresolved, en.bankWorklist.reasons.possible_counter_entry,
    ])
    const evidence = details.findAll('.bank-evidence-fields')
    expect(evidence).toHaveLength(2)
    expect(evidence[0]!.text()).toContain('/Stmt[1]/Ntry[2]')
    expect(evidence[1]!.text()).toContain('Row 4')
    await expand[0]!.trigger('click')
    await expand[1]!.trigger('click')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    const plain = wrapper.get('.bank-worklist-details')
    expect(plain.text()).toContain(zh.bankImport.unknown)
    expect(plain.find('.bank-worklist-reasons').exists()).toBe(false)
    expect(plain.find('.bank-worklist-evidence').exists()).toBe(false)
  })

  it('spaces individual batch actions and distinguishes suggestions from classification', async () => {
    const snapshot = worklistSnapshot([winter, summer])
    snapshot.items[0]!.match = { rule_version: 'v1', status: 'high_confidence', suggested: suggestions.candidates[0] }
    snapshot.items[1]!.match = { rule_version: 'v1', status: 'no_match' }
    reviewMock.mockResolvedValueOnce(json(snapshot))
    const { wrapper } = await setup()
    const actions = wrapper.findAllComponents(NSpace).find(space => space.classes().includes('bank-batch-actions'))!
    // The batch component renders several sibling buttons as a single Vue fragment.
    expect(actions.props('wrapItem')).toBe(false)
    expect(actions.props('wrap')).toBe(true)
    const tags = wrapper.findAllComponents(NTag).map(tag => [tag.text(), tag.props('type'), tag.props('size')])
    expect(tags).toContainEqual([en.bankDecision.classification.UNCLASSIFIED, 'warning', 'small'])
    expect(tags).toContainEqual([en.bankWorklist.views.high_confidence, 'success', 'small'])
    expect(tags).toContainEqual([en.bankWorklist.views.no_match, 'default', 'small'])
  })

  it('reviews a tax-authority receipt with an explicit period and keeps its reference out of filters', async () => {
    const year = 2025
    const reference = 'SYNTHETIC-REFERENCE-'.repeat(18)
    const snapshot = worklistSnapshot([winter])
    const row = { ...snapshot.items[0]!, reasons: ['tax_indicator'] as const, observations: [] }
    let current = detail(winter)
    let requestBody: BankEntryClassification['current']['vat']
    const readHistory = vi.fn(() => json({ ...removed, entry_id: winter.id }))
    reviewMock.mockImplementation(async () => json(snapshot))
    const { wrapper, i18n } = await setup(
      async () => json(row),
      current,
      async (input, init) => {
        if (input === `/api/v1/bank/entries/${winter.id}/links`) {
          expect(init?.method ?? 'GET').toBe('GET')
          return readHistory()
        }
        expect(input).toBe(`/api/v1/bank/entries/${winter.id}/classification`)
        const body = JSON.parse(String(init?.body))
        requestBody = body.vat
        const revision = {
          ...current.current, version: 1, classification: 'VAT_REFUND' as const,
          vat: body.vat, reason: body.reason,
        }
        current = { ...current, current: revision, history: [revision] }
        return json(current)
      },
    )
    const review = wrapper.get(`#bank-review-${winter.id}`)
    await review.trigger('click')
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    const action = (label: string) => [...drawer.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === label)!
    expect(drawer.textContent).toContain(en.bankDecision.vat.uncertain)
    action(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const selects = () => wrapper.findAllComponents(NSelect)
    const classification = selects().find(node => node.props('inputProps')?.id === 'bank-entry-classification')!
    expect(document.activeElement?.id).toBe('bank-entry-classification')
    const options = classification.props('options')
    expect(options.find(option => option.value === 'VAT_PAYMENT')?.disabled).toBe(true)
    expect(options.find(option => option.value === 'VAT_REFUND')?.disabled).toBe(false)
    classification.vm.$emit('update:value', 'VAT_REFUND')
    await flushPromises()
    const input = (id: string, value: string) => {
      const field = drawer.querySelector<HTMLInputElement | HTMLTextAreaElement>(`#${id}`)!
      field.value = value
      field.dispatchEvent(new Event('input', { bubbles: true }))
    }
    input('bank-entry-vat-reference', reference)
    input('bank-entry-reason', 'Synthetic refund reviewed')
    await flushPromises()
    expect(action(en.bankDecision.saveClassification).disabled).toBe(true)
    selects().find(node => node.attributes('aria-labelledby') === 'bank-entry-vat-year-label')!
      .vm.$emit('update:value', year)
    selects().find(node => node.attributes('aria-labelledby') === 'bank-entry-vat-quarter-label')!
      .vm.$emit('update:value', 4)
    await flushPromises()
    expect(action(en.bankDecision.saveClassification).disabled).toBe(false)
    action(en.bankDecision.saveClassification).click()
    await flushPromises()
    expect(requestBody).toEqual({ tax_year: year, quarter: 4, reference })
    expect(drawer.textContent).toContain('2025 Q4')
    expect(drawer.textContent).toContain(reference)
    expect(drawer.textContent).toContain('2026-01-19')
    expect(drawer.textContent).not.toContain(en.bankBusinessLinks.open)
    const historyAction = action(en.bankBusinessLinks.openHistory)
    expect(historyAction.tabIndex).toBe(0)
    historyAction.focus()
    expect(document.activeElement).toBe(historyAction)
    // happy-dom does not perform native button activation from Enter.
    if (historyAction.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))) {
      historyAction.click()
    }
    await flushPromises()
    expect(readHistory).toHaveBeenCalledOnce()
    const panel = drawer.querySelector<HTMLElement>('.bank-business-links')!
    expect(document.activeElement?.id).toBe('bank-business-links-heading')
    expect(panel.textContent).toContain(removed.history[1]!.reason)
    const snapshotSummary = panel.querySelector<HTMLElement>('summary')!
    snapshotSummary.focus()
    expect(document.activeElement).toBe(snapshotSummary)
    expect(panel.textContent).toContain(payment.number)
    expect(panel.querySelector('button, input, textarea, a')).toBeNull()

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(drawer.textContent).toContain('2025 年第 4 季度')
    expect(drawer.textContent).toContain(zh.bankDecision.classification.VAT_REFUND)
    expect(panel.textContent).toContain(zh.bankBusinessLinks.history)
    expect(panel.textContent).toContain(zh.bankBusinessLinks.action.REMOVE)
    selects().find(node => node.attributes('aria-labelledby') === 'bank-review-vat-year-label')!
      .vm.$emit('update:value', year)
    selects().find(node => node.attributes('aria-labelledby') === 'bank-review-vat-quarter-label')!
      .vm.$emit('update:value', 4)
    await flushPromises()
    const search = new URL(reviewMock.mock.lastCall![0], 'https://synthetic.invalid')
    expect(search.searchParams.get('vat_tax_year')).toBe('2025')
    expect(search.searchParams.get('vat_quarter')).toBe('4')
    expect(search.href).not.toContain(reference)
  })

  it('renders matched evidence, exact XML location and local dates in the teleported drawer', async () => {
    const importId = 'bc000000-0000-4000-8000-000000000007'
    const candidateId = 'bc000000-0000-4000-8000-000000000008'
    const location = { kind: 'XML', xml_path: '/Stmt[1]/Ntry[2]/NtryDtls[1]/TxDtls[2]' } as const
    const field = {
      kind: 'debtor', value: 'Harbor Studios ' + 'LONG-NAME-'.repeat(40),
      location: { ...location, xml_path: location.xml_path + '/RltdPties/Dbtr/Pty/Nm' },
    } satisfies BankReviewEvidenceField
    const result = worklistSnapshot([winter])
    const [row] = result.items
    expect(row).toBeDefined()
    row!.evidence_matches = [{ import_id: importId, candidate_id: candidateId, fields: [field] }]
    row!.reasons = ['bank_evidence_batch']
    const review = {
      ...row!, observations: [{
        original: null,
        reviewed: {
          import_id: importId, candidate_id: candidateId, statement_id: candidateId, review_version: 1,
          filename: 'synthetic-batch.xml', format: 'CAMT', amount: '24.01', location,
          booking_date: '2026-01-19', value_date: null, transaction_date: null,
          balance_before: null, balance_after: null, description: null, reference: null,
        },
        fields: [field],
        dates: [
          { meaning: 'BOOKING', source_label: 'BookgDt/Dt', raw_value: '2026-01-19',
            observed_date: '2026-01-19', source_location: location },
          { meaning: 'TRANSACTION', source_label: 'TxDtTm', raw_value: '2026-07-19T23:59:00+02:00',
            observed_date: '2026-07-19', source_location: location },
        ],
      }],
    } satisfies BankReviewDetail
    reviewMock.mockResolvedValueOnce(json(worklistSnapshot([winter]))).mockResolvedValue(json(result))
    let finish!: (response: Response) => void
    const readEvidence = vi.fn<(id: string) => Promise<Response>>()
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce(json(review))
    const { wrapper, i18n } = await setup(readEvidence)
    const search = wrapper.get<HTMLInputElement>('#bank-worklist-search-input')
    await search.setValue('Harbor Studios')
    await search.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(reviewMock.mock.lastCall?.[0]).toBe(`${reviewPath}/search`)
    expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)).text).toBe('Harbor Studios')
    const expand = wrapper.get('button[aria-label="Other dates and review reasons"]')
    await expand.trigger('click')
    expect(wrapper.text()).toContain(field.value)
    expect(wrapper.text()).toContain(field.location.xml_path)
    expect(readEvidence).not.toHaveBeenCalled()

    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    expect(readEvidence).toHaveBeenCalledWith(winter.id)
    const firstDrawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    expect(firstDrawer.querySelector('[aria-label="Loading bank evidence"]')).toBeTruthy()
    const close = [...firstDrawer.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === 'Close bank entry review')!
    close.click()
    await vi.waitFor(() => expect(wrapper.findComponent(BankEntryReview).exists()).toBe(false))
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    finish(json({ ...review, observations: [] }))
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    expect(drawer.textContent).toContain(field.value)
    expect(drawer.textContent).toContain('Matched field')
    expect(drawer.textContent).toContain('Batch or separately reported transaction details require review')
    expect(drawer.textContent).toContain(field.location.xml_path)
    for (const date of ['2026-01-19', '2026-07-19']) {
      expect(drawer.querySelector(`time[datetime="${date}"]`)?.textContent).toBe(date)
    }
    const original = drawer.querySelector<HTMLButtonElement>('button[aria-label*="synthetic-batch.xml"]')!
    original.focus()
    expect(document.activeElement).toBe(original)
    expect(original.classList.contains('n-button')).toBe(true)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(drawer.textContent).toContain('命中字段')
    expect(drawer.textContent).toContain('原始交易日期')
  })

  it('keeps cleaned classification evidence usable during a supplemental load failure and retry', async () => {
    const location = { kind: 'XML', xml_path: '/Stmt[1]/Ntry[1]' } as const
    const facts = {
      amount: '24.01', location, booking_date: '2026-01-19', value_date: null,
      transaction_date: null, balance_before: null, balance_after: null,
    }
    // Both endpoints return the server's display projection of the retained values.
    const observation = {
      original: { ...facts, description: 'Original &copy bank', reference: 'originalref' },
      reviewed: {
        ...facts, description: 'Reviewed bank', reference: 'Reviewedref',
        import_id: source.id, candidate_id: winter.id, statement_id: source.id,
        review_version: 1, filename: 'synthetic.xml', format: 'CAMT',
      },
    } satisfies BankEntryClassification['observations'][number]
    const entry = { ...winter, description: 'Reviewed bank' }
    const classification = { ...detail(entry), observations: [observation] }
    const snapshot = worklistSnapshot([entry])
    const supplement = {
      ...snapshot.items[0]!, observations: [{
        ...observation, fields: [{ kind: 'remittance', value: 'Supplemental note', location }],
        dates: [],
      }],
    } satisfies BankReviewDetail
    let fail!: (response: Response) => void
    const readEvidence = vi.fn<(id: string) => Promise<Response>>()
      .mockImplementationOnce(() => new Promise(resolve => { fail = resolve }))
      .mockResolvedValueOnce(json(supplement))
    reviewMock.mockResolvedValue(json(snapshot))
    const { wrapper } = await setup(readEvidence, classification)

    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    const checkFallback = () => {
      const evidence = drawer.querySelector('section[aria-labelledby="bank-entry-observations"]')!
      expect(evidence.textContent).toContain('Original &copy bank')
      expect(evidence.textContent).toContain('originalref')
      expect(evidence.textContent).toContain('Reviewedref')
      expect(drawer.textContent).toContain('Reviewed bank')
      expect(drawer.textContent).not.toMatch(/<\/?(?:script|em|b)>|\u202e|hidden/)
    }
    expect(drawer.querySelector('[aria-label="Loading bank evidence"]')).toBeTruthy()
    checkFallback()
    fail(json({ detail: 'Synthetic temporary failure' }, 503))
    await flushPromises()
    checkFallback()
    expect(drawer.textContent).toContain('Could not load additional bank evidence.')
    const retry = [...drawer.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === 'Retry bank evidence')!
    retry.focus()
    expect(document.activeElement).toBe(retry)
    expect(retry.classList.contains('n-button')).toBe(true)
    retry.click()
    await flushPromises()
    expect(readEvidence.mock.calls).toEqual([[winter.id], [winter.id]])
    expect(drawer.textContent).toContain('Supplemental note')
    expect(drawer.textContent).not.toContain('Could not load additional bank evidence.')
    checkFallback()
  })

  it('names the real selection controls and toggles only the current page with the header', async () => {
    const third = { ...summer, id: 'bc000000-0000-4000-8000-000000000004' }
    reviewMock.mockImplementation(async url => {
      const page = Number(new URL(url, 'http://example.test').searchParams.get('page'))
      return json({ ...worklistSnapshot(page === 1 ? [winter, summer] : [third]), page, page_size: 2, total: 3 })
    })
    const { wrapper, i18n } = await setup()
    const header = () => wrapper.get<HTMLElement>('th [role="checkbox"]')
    const row = (id: string) => wrapper.get<HTMLElement>(`[data-entry-id="${id}"] [role="checkbox"]`)
    const label = (checkbox: ReturnType<typeof header>) =>
      document.getElementById(checkbox.attributes('aria-labelledby'))?.textContent
    const toggle = async (checkbox: ReturnType<typeof header>) => {
      checkbox.element.focus()
      expect(document.activeElement).toBe(checkbox.element)
      await checkbox.trigger('keydown', { key: ' ', code: 'Space' })
      await checkbox.trigger('keyup', { key: ' ', code: 'Space' })
    }

    expect(label(header())).toBe('Select entries on this page')
    expect(label(row(winter.id))).toBe('Select entry 1, 2026-01-19, Synthetic account')
    expect(label(row(summer.id))).toBe('Select entry 2, 2026-07-19, Synthetic account')
    for (const checkbox of [header(), row(winter.id), row(summer.id)]) {
      expect(checkbox.element.style.getPropertyValue('--n-label-padding')).toBe('0')
    }
    await toggle(row(winter.id))
    expect(header().attributes('aria-checked')).toBe('mixed')
    await toggle(header())
    expect(header().attributes('aria-checked')).toBe('true')
    expect(row(summer.id).attributes('aria-checked')).toBe('true')
    expect(wrapper.text()).toContain('2 selected')
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(header().attributes('aria-checked')).toBe('false')
    await toggle(header())
    expect(wrapper.text()).toContain('3 selected')

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(label(header())).toBe('选择本页流水')
    expect(label(row(third.id))).toBe('选择第 1 笔流水，2026-07-19，Synthetic account')
    await toggle(header())
    expect(row(third.id).attributes('aria-checked')).toBe('false')
    expect(wrapper.text()).toContain('已选 2 笔')
    await wrapper.get('[aria-label="上一页"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(header().attributes('aria-checked')).toBe('true')
    expect(detailMock).not.toHaveBeenCalled()
  })

  it('previews eligible scope choices and retries the same command through a real modal', async () => {
    const third = { ...summer, id: source.id.slice(0, -1) + '9', description: 'Later page eligible' }
    let saved = false
    const list = (page: number) => {
      const result = worklistSnapshot(saved ? [summer] : page === 1 ? [winter, summer] : [third])
      const risk = result.items.find(item => item.id === summer.id)
      if (risk) {
        risk.batch_classifiable = false
        risk.reasons = ['tax_indicator']
      }
      return { ...result, page, total: saved ? 1 : 3, page_size: 2, batch_eligible_count: saved ? 0 : 2,
        anchor_result_id: saved ? summer.id : undefined }
    }
    const item = (entry: BankEntry) => ({
      entry_id: entry.id, source_id: source.id, amount: entry.amount,
      description: entry.description, booking_date: entry.booking_date,
      before: 'UNCLASSIFIED', after: 'BUSINESS_PAYMENT',
      before_classification_version: 0, after_classification_version: 1,
      link_version: 0, review_version: 0, preserved_link: null, reasons: [],
    })
    reviewMock.mockImplementation(async (url, init) => {
      const page = init?.body ? JSON.parse(String(init.body)).page
        : Number(new URL(url, 'http://example.test').searchParams.get('page'))
      return json(list(page || 1))
    })
    let putCount = 0
    const batch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('selection')) return json({
        token: 'bounded-token', entry_ids: [winter.id, third.id],
        matching_count: 3, expires_at: '2026-07-19T13:00:00Z',
      })
      if (url.endsWith('preview')) return json({
        items: [item(winter), { ...item(summer), after: 'UNCLASSIFIED', reasons: ['tax_indicator'] }],
        totals: [{ source_id: source.id, incoming: '24.01', outgoing: '0.00' }],
        included: 1, skipped: 1, digest: 'c'.repeat(64),
      })
      if (++putCount === 1) return json({ detail: 'Synthetic interruption' }, 503)
      saved = true
      return json({ id: 'TEST-RECEIPT-1', items: [item(winter)], remaining_unclassified: 1 })
    })
    const { wrapper, i18n } = await setup(undefined, undefined, undefined, 2026, undefined, batch)
    const buttons = (root: ParentNode, text: string) => [...root.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent?.trim() === text)!
    const dialog = () => document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')!
    const header = wrapper.get('th [role="checkbox"]')
    await header.trigger('click')
    expect(wrapper.text()).toContain('1 selected')
    expect(wrapper.get(`[data-entry-id="${summer.id}"] [role="checkbox"]`).attributes('aria-disabled')).toBe('true')
    buttons(wrapper.element, 'Select all 3 matching · all accounts · 2026').click()
    await flushPromises()
    expect(wrapper.text()).toContain('2 selected')
    expect(wrapper.text()).toContain('Preview will explain 1 ineligible entries.')
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const exclusion = wrapper.get(`[data-entry-id="${third.id}"] [role="checkbox"]`)
    await exclusion.trigger('keydown', { key: ' ', code: 'Space' })
    await exclusion.trigger('keyup', { key: ' ', code: 'Space' })
    expect(wrapper.text()).toContain('1 selected')
    expect(detailMock).not.toHaveBeenCalled()

    await wrapper.get('#bank-batch-open').trigger('click')
    await flushPromises()
    expect(dialog().classList.contains('n-card')).toBe(true)
    const reason = dialog().querySelector<HTMLInputElement>('#bank-batch-reason')!
    await vi.waitFor(() => expect(document.activeElement).toBe(reason))
    expect(buttons(dialog(), 'Preview classifications').disabled).toBe(true)
    const trigger = dialog().querySelector<HTMLElement>('.n-base-selection-label[tabindex="0"]')!
    trigger.focus()
    expect(document.activeElement).toBe(trigger)
    const categoryLabel = () => document.getElementById(trigger.getAttribute('aria-labelledby')!)?.textContent
    expect(categoryLabel()).toBe(en.bankWorklist.classification)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(categoryLabel()).toBe(zh.bankWorklist.classification)
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(trigger.textContent).toContain(zh.bankDecision.classification.BUSINESS_PAYMENT)
    i18n.global.locale.value = 'en'
    await flushPromises()
    reason.value = 'Verified synthetic batch'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    const purpose = dialog().querySelector<HTMLElement>('[role="checkbox"]')!
    purpose.focus()
    purpose.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true }))
    purpose.dispatchEvent(new KeyboardEvent('keyup', { key: ' ', code: 'Space', bubbles: true }))
    await flushPromises()
    buttons(dialog(), 'Preview classifications').click()
    await flushPromises()
    expect(JSON.parse(String(batch.mock.calls[1]?.[1]?.body)).exclusions).toEqual([third.id])
    expect(dialog().textContent).toContain('1 included · 1 skipped')
    expect(dialog().textContent).toContain(winter.description)
    expect(dialog().textContent).toContain('2026-01-19')
    expect(dialog().textContent).toContain('2026-07-19')
    expect(dialog().textContent).toContain(en.bankWorklist.reasons.tax_indicator)
    buttons(dialog(), 'Confirm 1').click()
    await flushPromises()
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(dialog().textContent).toContain('纳入 1 条 · 跳过 1 条')
    const retry = buttons(dialog(), '重试确认（1 条）')
    retry.click()
    retry.click()
    await flushPromises()
    expect(putCount).toBe(2)
    expect(batch.mock.calls[2]?.[1]?.body).toBe(batch.mock.calls[3]?.[1]?.body)
    expect(wrapper.text()).toContain('批次回执 TEST-RECEIPT-1')
    expect(wrapper.text()).toContain('所有账户中还有 1 条非零流水未分类')
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-review-${summer.id}`))
  })

  it.each([summer.id, null])('corrects an older batch by keyboard and restores focus for remaining entry %s', async remainingId => {
    const baseItem = {
      entry_id: winter.id, source_id: source.id, amount: '120.00',
      description: winter.description, booking_date: winter.booking_date,
      before: 'UNCLASSIFIED', after: 'BUSINESS_PAYMENT',
      before_classification_version: 0, after_classification_version: 1,
      link_version: 0, after_link_version: 1, review_version: 0,
      preserved_link: null, added_link: difference.confirmed, reasons: [],
    } satisfies BankBatchPreview['items'][number]
    const receipt = {
      id: 'TEST-MATCH-BATCH', action: 'confirm_matches', reason: 'Reviewed two matches',
      actor_id: source.id, changed_at: '2026-07-19T13:00:00Z', remaining_unclassified: 0,
      items: [baseItem, { ...baseItem, entry_id: summer.id, description: summer.description }],
    } satisfies BankBatchReceipt
    const reversed = {
      ...baseItem, before: 'BUSINESS_PAYMENT', after: 'UNCLASSIFIED', added_link: null,
      removed_link: difference.confirmed, after_link_version: 2,
    } satisfies BankBatchPreview['items'][number]
    const protectedItem = {
      ...reversed, entry_id: summer.id, booking_date: summer.booking_date, description: summer.description,
      after: 'BUSINESS_PAYMENT', reasons: ['closed_year'], removed_link: null,
    } satisfies BankBatchPreview['items'][number]

    const olderReceipt = { ...receipt, id: 'TEST-OLDER-RECEIPT-'.repeat(12) }
    let corrected = false
    let finishPage: (value: Response) => void = () => {}
    const secondPage = new Promise<Response>(resolve => { finishPage = resolve })
    reviewMock.mockImplementation(async () =>
      json(worklistSnapshot(corrected ? remainingId ? [summer] : [] : [winter, summer])))
    const batch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('selection')) return json({
        token: 'bounded-token', entry_ids: [winter.id, summer.id],
        matching_count: 2, expires_at: '2026-07-19T13:00:00Z',
      })
      if (url.endsWith('?page=1')) return json({ items: [receipt], total: 26 })
      if (url.endsWith('?page=2')) return secondPage
      if (url.endsWith(olderReceipt.id)) return json(olderReceipt)
      const body = JSON.parse(String(init?.body))
      const mode = body.plan?.action ?? body.action
      if (url.endsWith('preview')) {
        const items = mode === 'confirm_matches' ? receipt.items
          : body.exclusions.length ? [protectedItem] : [reversed, protectedItem]
        return json({
          items, totals: [], included: mode === 'confirm_matches' ? 2 : body.exclusions.length ? 0 : 1,
          skipped: mode === 'confirm_matches' ? 0 : 1, digest: body.exclusions?.length ? null : 'd'.repeat(64),
        })
      }
      if (mode === 'confirm_matches') return json(receipt)
      corrected = true
      return json({ ...receipt, id: 'TEST-CORRECTION', action: 'correct', original_batch_id: olderReceipt.id,
        remaining_unclassified: 1, items: [reversed] })
    })
    const { wrapper, i18n } = await setup(undefined, undefined, undefined, undefined, undefined, batch)
    const dialog = () => document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')!
    const action = (label: string) => [...dialog().querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent?.trim() === label)!
    const typeReason = (value: string) => {
      const field = dialog().querySelector<HTMLInputElement>('#bank-batch-reason')!
      field.value = value
      field.dispatchEvent(new Event('input', { bubbles: true }))
    }
    await wrapper.get('th [role="checkbox"]').trigger('click')
    await wrapper.get('#bank-batch-match').trigger('click')
    await flushPromises()
    expect(dialog().querySelector('[role="checkbox"]')).toBeNull()
    typeReason(receipt.reason)
    await flushPromises()
    action(en.bankBatch.previewDecision).click()
    await flushPromises()
    expect(JSON.parse(String(batch.mock.calls[1]?.[1]?.body))).toEqual({
      action: 'confirm_matches', selection_token: 'bounded-token', exclusions: [], reason: receipt.reason,
    })
    expect(dialog().textContent).toContain('120.000')
    expect(dialog().textContent).toContain(winter.description)
    action('Confirm 2').click()
    await flushPromises()
    expect(wrapper.text()).toContain(receipt.id)
    await vi.waitFor(() => expect(dialog()).toBeNull())
    const historyTrigger = wrapper.get<HTMLButtonElement>('#bank-batch-history').element
    historyTrigger.focus()
    historyTrigger.click()
    await flushPromises()
    action(en.bankBatch.close).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    expect(document.activeElement).toBe(historyTrigger)
    historyTrigger.click()
    await flushPromises()
    const pages = () => dialog().querySelector<HTMLElement>('.bank-batch-history-pages')!
    const pageButton = (label: string) => pages().querySelector<HTMLElement>(`[aria-label="${label}"]`)!
    const press = (element: HTMLElement, key: string) => {
      element.focus()
      element.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }))
    }
    expect(pages().getAttribute('aria-label')).toBe(en.bankBatch.historyPages)
    const previous = pageButton(en.bankWorklist.pagination.previous)
    expect(previous.tabIndex).toBe(-1)
    expect(previous.getAttribute('aria-disabled')).toBe('true')
    press(previous, 'Enter')
    await flushPromises()
    expect(batch.mock.calls.filter(([url]) => url.endsWith('?page=1'))).toHaveLength(2)
    const next = pageButton(en.bankWorklist.pagination.next)
    expect(next.tabIndex).toBe(0)
    press(next, ' ')
    await flushPromises()
    expect(next.getAttribute('aria-disabled')).toBe('true')
    expect(next.tabIndex).toBe(-1)
    press(next, 'Enter')
    await flushPromises()
    expect(batch.mock.calls.filter(([url]) => url.endsWith('?page=2'))).toHaveLength(1)
    finishPage(json({ items: [olderReceipt], total: 26 }))
    await flushPromises()
    const currentPage = pages().querySelector('[aria-current="page"]')
    expect(currentPage?.textContent).toBe('2')
    expect(document.activeElement).toBe(currentPage)
    expect(next.tabIndex).toBe(-1)
    expect(dialog().textContent).toContain(olderReceipt.id)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(pages().getAttribute('aria-label')).toBe(zh.bankBatch.historyPages)
    expect(pageButton(zh.bankWorklist.pagination.page.replace('{page}', '2'))).toBe(currentPage)
    i18n.global.locale.value = 'en'
    await flushPromises()
    const olderAction = action('Confirm matches and classify · 2026-07-19')
    olderAction.focus()
    expect(olderAction.tabIndex).toBe(0)
    // happy-dom does not synthesize the native button click from Enter.
    const enter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })
    if (olderAction.dispatchEvent(enter)) olderAction.click()
    await flushPromises()
    expect(document.activeElement?.id).toBe('bank-batch-title')
    expect(batch.mock.calls.some(([url]) => url.endsWith(olderReceipt.id))).toBe(true)
    action(en.bankBatch.action.correct).click()
    await flushPromises()
    typeReason('Reviewer corrected this batch')
    await flushPromises()
    action(en.bankBatch.previewDecision).click()
    await flushPromises()
    expect(dialog().textContent).toContain(en.bankBatch.linkRemoved)
    expect(dialog().textContent).toContain(en.bankBatch.reasons.closed_year)
    const inclusion = dialog().querySelector<HTMLElement>('[role="checkbox"]')!
    inclusion.focus()
    inclusion.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true }))
    inclusion.dispatchEvent(new KeyboardEvent('keyup', { key: ' ', code: 'Space', bubbles: true }))
    await flushPromises()
    expect(dialog().textContent).toContain(en.bankBatch.reasons.closed_year)
    expect(action('Confirm 1')).toBeUndefined()
    action(en.bankBatch.previewDecision).click()
    await flushPromises()
    const exclusionPlan = JSON.parse(String(batch.mock.calls.at(-1)?.[1]?.body))
    expect(exclusionPlan.original_batch_id).toBe(olderReceipt.id)
    expect(exclusionPlan.exclusions).toEqual([winter.id])
    dialog().querySelector<HTMLElement>('[role="checkbox"]')!.click()
    await flushPromises()
    action(en.bankBatch.previewDecision).click()
    await flushPromises()
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(dialog().textContent).toContain(zh.bankBatch.reasons.closed_year)
    action(zh.bankBatch.confirm.replace('{count}', '1')).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    expect(wrapper.text()).toContain('已更正 1 笔流水决定')
    expect(document.activeElement?.id).toBe(remainingId ? `bank-review-${remainingId}` : 'bank-entries')
  })

  it.each([source.id, 'unknown-source'])('labels single reviewed preview for source %s and guards its modal draft', async sourceId => {
    const entry = { ...winter, source_id: sourceId, amount: '118.000' }
    const row = worklistSnapshot([entry]).items[0]!
    const result = {
      items: [{
        entry_id: entry.id, source_id: sourceId, amount: entry.amount,
        description: entry.description, booking_date: entry.booking_date,
        before: 'UNCLASSIFIED', after: 'BUSINESS_PAYMENT', added_link: difference.confirmed,
        before_classification_version: 0, after_classification_version: 1,
        link_version: 0, after_link_version: 1, review_version: 0, preserved_link: null,
      }],
      included: 1, skipped: 0, totals: [{ source_id: sourceId, incoming: '118.000', outgoing: '0.000' }], digest: 'c'.repeat(64),
    } satisfies BankBatchPreview
    let linked = false
    const batch = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/links/search')) return json(linked ? difference : { ...empty,
        entry_id: entry.id, candidates: [{ ...payment, match_sources: ['REFERENCE'] }] })
      if (url.endsWith('/reviewed/preview')) return json(result)
      const { plan } = JSON.parse(String(init?.body))
      linked = true
      return json({
        id: 'reviewed', action: 'confirm_reviewed', reason: plan.reason, actor_id: source.id,
        changed_at: '2026-01-19T11:00:00Z', items: result.items, remaining_unclassified: 0,
      })
    })
    reviewMock.mockImplementation(async () => json(worklistSnapshot([entry])))
    const { wrapper, i18n } = await setup(async () => json({
      ...row, ...(linked ? { classification: 'BUSINESS_PAYMENT', classification_version: 1, link_version: 1 } : {}),
      observations: [], review_actions: [],
    }), detail(entry), undefined, undefined, undefined, batch)
    const button = (root: ParentNode, label: string) => [...root.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent?.trim() === label)!
    await wrapper.get(`#bank-review-${entry.id}`).trigger('click')
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('.n-drawer')!
    button(drawer, en.bankBusinessLinks.open).click()
    await flushPromises()
    const target = drawer.querySelector<HTMLElement>('#bank-business-suggestions li [role="checkbox"], section[aria-labelledby="bank-business-suggestions"] [role="checkbox"]')!
    target.click()
    await flushPromises()
    const enter = drawer.querySelector<HTMLButtonElement>('#bank-batch-reviewed')!
    expect(enter.type).toBe('button')
    enter.focus()
    expect(document.activeElement).toBe(enter)
    enter.click()
    await flushPromises()
    const dialog = document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')!
    const reason = dialog.querySelector<HTMLInputElement>('#bank-batch-reason')!
    reason.value = 'Explicitly checked the €2 difference'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    reason.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(dialog.textContent).toContain(en.bankBatch.discardMessage)
    button(dialog, en.bankBatch.keepEditing).click()
    const category = dialog.querySelector<HTMLElement>('.n-base-selection-label')!
    category.focus()
    for (let i = 0; i < 2; i++) {
      category.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
      await flushPromises()
    }
    const checkbox = dialog.querySelector<HTMLElement>('[role="checkbox"]')!
    checkbox.focus()
    checkbox.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true }))
    checkbox.dispatchEvent(new KeyboardEvent('keyup', { key: ' ', code: 'Space', bubbles: true }))
    await flushPromises()
    button(dialog, en.bankBatch.previewDecision).click()
    await flushPromises()
    const knownAccount = `${source.label} · ${source.iban}`
    for (const locale of ['en', 'zh'] as const) {
      i18n.global.locale.value = locale
      await flushPromises()
      const messages = locale === 'en' ? en : zh
      const account = sourceId === source.id ? knownAccount : messages.bankLedger.accountUnavailable
      const totals = dialog.querySelector('.bank-batch-totals')!
      expect(totals.querySelector('dt')?.textContent).toBe(account)
      expect(totals.textContent).toContain(`${messages.bankBatch.incoming} EUR 118.000`)
      expect(totals.textContent).toContain(`${messages.bankBatch.outgoing} EUR 0.000`)
      const item = dialog.querySelector('.bank-batch-movement')!
      expect(item.textContent).toContain(account)
      expect(item.textContent).toContain('EUR 118.000')
      expect(dialog.textContent).toContain('EUR -2.000')
    }
    button(dialog, zh.bankBatch.confirm.replace('{count}', '1')).click()
    await vi.waitFor(() => expect(drawer.textContent).toContain(zh.bankBatch.reviewedSaved))
    const preview = batch.mock.calls.find(([url]) => url.endsWith('/reviewed/preview'))!
    expect(JSON.parse(String(preview[1]?.body))).toMatchObject({
      action: 'confirm_reviewed', entry_id: entry.id, entry_version: row.batch_version,
      classification: 'BUSINESS_PAYMENT', purpose_verified: true, targets: [{ kind: 'PAYMENT', id: payment.id }],
    })
    expect(batch.mock.calls.filter(([url]) => url.endsWith('/reviewed'))).toHaveLength(1)
  })

  it('guards a dirty batch dialog when Escape is pressed', async () => {
    reviewMock.mockImplementation(async () => json(worklistSnapshot([winter])))
    const { wrapper } = await setup()
    await wrapper.get('th [role="checkbox"]').trigger('click')
    const open = wrapper.get<HTMLButtonElement>('#bank-batch-open')
    open.element.focus()
    await open.trigger('click')
    await flushPromises()
    const dialog = () => document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')!
    const reason = dialog().querySelector<HTMLInputElement>('#bank-batch-reason')!
    reason.value = 'Draft reason'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    reason.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(dialog().textContent).toContain('Discard the unfinished batch?')
    expect(reason.value).toBe('Draft reason')
    const discard = [...dialog().querySelectorAll('button')]
      .find(button => button.textContent?.trim() === 'Discard batch form')!
    discard.click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    expect(document.activeElement).toBe(open.element)
  })

  it('guards routed batch drafts and invalidates a delayed preview on discard', async () => {
    const history = createMemoryHistory()
    const router = createRouter({ history, routes: [
      { path: '/other', component: { render: () => h('p', 'Other page') } },
      { path: '/bank', component: BankLedger, props: route => ({ year: Number(route.query.year) }) },
    ] })
    await router.push('/bank?year=2025')
    await router.push('/bank?year=2026')
    reviewMock.mockImplementation(async () => json(worklistSnapshot([winter])))
    let resolvePreview!: (response: Response) => void
    let resolveCommit!: (response: Response) => void
    const previewResponse = json({ digest: 'c'.repeat(64), included: 1, skipped: 0, items: [], totals: [] })
    const previews = vi.fn()
      .mockImplementationOnce(() => new Promise<Response>(resolve => { resolvePreview = resolve }))
      .mockResolvedValueOnce(previewResponse.clone())
    const commit = vi.fn()
      .mockImplementationOnce(() => new Promise<Response>(resolve => { resolveCommit = resolve }))
    const { wrapper, auth } = await setup(undefined, undefined, undefined, undefined, router, async (url, init) => {
      if (url.endsWith('selection')) return json({ token: 'frozen', entry_ids: [winter.id] })
      if (url.endsWith('preview')) return previews()
      return commit(init?.body)
    }, true)
    const dialog = () => document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')
    const action = (label: string) => [...dialog()!.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === label)!
    async function draft() {
      await wrapper.get('th [role="checkbox"]').trigger('click')
      await wrapper.get('#bank-batch-open').trigger('click')
      await flushPromises()
      const reason = dialog()!.querySelector<HTMLInputElement>('#bank-batch-reason')!
      await vi.waitFor(() => expect(document.activeElement).toBe(reason))
      const trigger = dialog()!.querySelector<HTMLElement>('.n-base-selection-label[tabindex="0"]')!
      trigger.focus()
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
      await flushPromises()
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
      reason.value = 'Routed batch draft'
      reason.dispatchEvent(new Event('input', { bubbles: true }))
      const purpose = dialog()!.querySelector<HTMLElement>('[role="checkbox"]')!
      purpose.focus()
      purpose.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', code: 'Space', bubbles: true }))
      purpose.dispatchEvent(new KeyboardEvent('keyup', { key: ' ', code: 'Space', bubbles: true }))
      await flushPromises()
    }

    await draft()
    expect(action('Preview classifications').disabled).toBe(false)
    action('Preview classifications').click()
    await flushPromises()
    expect(previews).toHaveBeenCalledTimes(1)
    router.back()
    await vi.waitFor(() => expect(dialog()?.textContent).toContain(en.bankBatch.discardMessage))
    expect(router.currentRoute.value.query.year).toBe('2026')
    action(en.bankBatch.discard).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    router.back()
    await vi.waitFor(() => expect(router.currentRoute.value.query.year).toBe('2025'))
    expect(wrapper.text()).toContain('0 selected')
    await draft()
    resolvePreview(previewResponse)
    await flushPromises()
    expect(action('Confirm 1')).toBeUndefined()
    action('Preview classifications').click()
    await flushPromises()
    action('Confirm 1').click()
    await flushPromises()
    expect(commit).toHaveBeenCalledTimes(1)
    await router.push('/other')
    expect(router.currentRoute.value.path).toBe('/bank')
    resolveCommit(json({ detail: 'Synthetic interruption' }, 503))
    await flushPromises()
    await router.push('/other')
    expect(router.currentRoute.value.path).toBe('/bank')
    expect(dialog()?.textContent).toContain(en.bankBatch.discardUncertain)
    action(en.bankBatch.keepEditing).click()
    await flushPromises()
    expect(action(en.bankBatch.retryCommit.replace('{count}', '1')).disabled).toBe(false)
    auth.user = null
    await router.push('/other')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/other')
    expect(dialog()).toBeNull()
  })

  it('keeps conflict drafts with their forward action through history and correction', async () => {
    const receipt = {
      id: 'TEST-OLDER-RECEIPT', action: 'confirm_matches', reason: 'Reason recorded in the older receipt',
      actor_id: source.id, changed_at: '2026-07-19T13:00:00Z', remaining_unclassified: 2, items: [],
    } satisfies BankBatchReceipt
    reviewMock.mockImplementation(async () => json(worklistSnapshot([winter, summer])))
    const preview = vi.fn<(plan: unknown) => Promise<Response>>()
      .mockImplementationOnce(async () => json({ detail: {
        code: 'BANK_BATCH_PREVIEW_STALE',
        changes: [{ entry_id: summer.id, reasons: ['scope_changed'] }],
        resolution: 'refresh_preview',
      } }, 409))
      .mockImplementationOnce(async () => json({ detail: { code: 'BANK_BATCH_SELECTION_STALE' } }, 409))
      .mockImplementation(async () => json({
        items: [], totals: [], included: 1, skipped: 0, digest: 'c'.repeat(64),
      }))
    const { wrapper, i18n } = await setup(undefined, undefined, undefined, 2026, undefined, async (url, init) => {
      if (url.endsWith('?page=1')) return json({ items: [receipt], total: 1 })
      if (url.endsWith(receipt.id)) return json(receipt)
      const body = JSON.parse(String(init?.body))
      if (url.endsWith('selection')) {
        const ids = body.selection.entries.map((entry: { entry_id: string }) => entry.entry_id)
        return json({ token: ids.join(','), entry_ids: ids, matching_count: ids.length })
      }
      if (url.endsWith('preview')) return preview(body)
      return json({ detail: {
        code: 'BOOK_YEAR_CLOSED', affected_years: [2026],
        resolution: { kind: 'reopen_book_year', year: 2026 },
        changes: [{ entry_id: summer.id, reasons: ['closed_year'] }],
      } }, 409)
    })
    const dialog = () => document.querySelector<HTMLElement>('[aria-labelledby="bank-batch-title"]')
    const action = (label: string) => [...dialog()!.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === label)!
    const purpose = () => dialog()!.querySelector<HTMLElement>('[role="checkbox"]')!
    const reason = () => dialog()!.querySelector<HTMLInputElement>('#bank-batch-reason')!
    const typeReason = (value: string) => {
      reason().value = value
      reason().dispatchEvent(new Event('input', { bubbles: true }))
    }
    const category = () => dialog()!.querySelector<HTMLElement>('.n-base-selection-label[tabindex="0"]')!
    const checkbox = (entry: BankEntry) => wrapper.get(`[data-entry-id="${entry.id}"] [role="checkbox"]`)
    await checkbox(winter).trigger('click')
    await wrapper.get('#bank-batch-open').trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(document.activeElement).toBe(reason()))
    category().focus()
    category().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()
    category().dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()
    expect(category().textContent).toContain(en.bankDecision.classification.BUSINESS_PAYMENT)
    typeReason('Verified synthetic batch')
    purpose().click()
    await flushPromises()
    action(en.bankBatch.preview).click()
    await flushPromises()
    expect(dialog()?.textContent).toContain(`${summer.id} · Entry entered or left the selected scope`)
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(dialog()?.textContent).toContain(`${summer.id} · 流水进入或移出了所选范围`)
    action(zh.bankBatch.refresh).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    expect(wrapper.text()).toContain('已选 0 笔')

    await checkbox(winter).trigger('click')
    await wrapper.get('#bank-batch-match').trigger('click')
    await flushPromises()
    expect(reason().value).toBe('')
    expect(action(zh.bankBatch.previewDecision).disabled).toBe(true)
    typeReason('Verified synthetic match')
    await flushPromises()
    action(zh.bankBatch.previewDecision).click()
    await flushPromises()
    action(zh.bankBatch.refresh).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())

    const openHistory = async () => {
      await wrapper.get('#bank-batch-history').trigger('click')
      await flushPromises()
    }
    await openHistory()
    action(zh.bankBatch.close).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())
    await openHistory()
    dialog()!.querySelector<HTMLButtonElement>('li button')!.click()
    await flushPromises()
    expect(dialog()?.textContent).toContain(receipt.reason)
    action(zh.bankBatch.action.correct).click()
    await flushPromises()
    expect(reason().value).toBe('')
    expect(action(zh.bankBatch.previewDecision).disabled).toBe(true)
    typeReason('New reason for the older batch')
    await flushPromises()
    action(zh.bankBatch.previewDecision).click()
    await flushPromises()
    expect(preview).toHaveBeenNthCalledWith(3, {
      action: 'correct', original_batch_id: receipt.id, exclusions: [], reason: 'New reason for the older batch',
    })
    action(zh.bankBatch.close).click()
    await flushPromises()
    action(zh.bankBatch.discard).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())

    await checkbox(summer).trigger('click')
    await wrapper.get('#bank-batch-match').trigger('click')
    await flushPromises()
    expect(reason().value).toBe('Verified synthetic match')
    expect(action(zh.bankBatch.confirm.replace('{count}', '1'))).toBeUndefined()
    action(zh.bankBatch.previewDecision).click()
    await flushPromises()
    expect(preview).toHaveBeenNthCalledWith(4, {
      action: 'confirm_matches', selection_token: summer.id, exclusions: [], reason: 'Verified synthetic match',
    })
    action(zh.bankBatch.close).click()
    await flushPromises()
    action(zh.bankBatch.discard).click()
    await vi.waitFor(() => expect(dialog()).toBeNull())

    await wrapper.get('#bank-batch-open').trigger('click')
    await flushPromises()
    expect(category().textContent).toContain(zh.bankDecision.classification.BUSINESS_PAYMENT)
    expect(reason().value).toBe('Verified synthetic batch')
    expect(purpose().getAttribute('aria-checked')).toBe('false')
    expect(action(zh.bankBatch.preview).disabled).toBe(true)
    expect(preview).toHaveBeenCalledTimes(4)
    purpose().click()
    await flushPromises()
    action(zh.bankBatch.preview).click()
    await flushPromises()
    expect(preview).toHaveBeenNthCalledWith(5, expect.objectContaining({
      selection_token: summer.id, purpose_verified: true, reason: 'Verified synthetic batch',
    }))
    action(zh.bankBatch.confirm.replace('{count}', '1')).click()
    await flushPromises()
    expect(dialog()?.querySelector('[data-book-year-conflict="BOOK_YEAR_CLOSED"]')?.textContent)
      .toContain(zh.bookYear.closedConflict.review.replace('{year}', '2026'))
    expect(dialog()?.textContent).toContain(`${summer.id} · ${zh.bankBatch.reasons.closed_year}`)
  })

  it('protects 500 cross-page choices and recovers after unchecking', async () => {
    const rows = Array.from({ length: 501 }, (_, index) => ({
      ...winter, id: `bc000000-0000-4000-8000-${(index + 2000).toString().padStart(12, '0')}`,
    }))
    reviewMock.mockImplementation(async url => {
      const page = Math.max(250, Number(new URL(url, 'http://example.test').searchParams.get('page')))
      return json({ ...worklistSnapshot(rows.slice((page - 1) * 2, page * 2)),
        page, total: rows.length, page_size: 2 })
    })
    const { wrapper, worklist } = await setup()
    // Earlier pages already supplied 498 choices. Render only the two boundary pages.
    worklist.selected = rows.slice(0, 498).map(row => row.id)
    await flushPromises()
    await wrapper.get('th [role="checkbox"]').trigger('click')
    expect(wrapper.text()).toContain('500 selected')
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const last = () => wrapper.get(`[data-entry-id="${rows[500]!.id}"] [role="checkbox"]`)
    await last().trigger('click')
    expect(wrapper.text()).toContain(en.bankBatch.manualLimit)
    expect(wrapper.text()).toContain('500 selected')
    expect(last().attributes('aria-checked')).toBe('false')
    await wrapper.get('[aria-label="Previous page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await wrapper.get(`[data-entry-id="${rows[499]!.id}"] [role="checkbox"]`).trigger('click')
    expect(wrapper.text()).toContain('499 selected')
    expect(wrapper.text()).not.toContain(en.bankBatch.manualLimit)
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await last().trigger('click')
    expect(wrapper.text()).toContain('500 selected')
    expect(last().attributes('aria-checked')).toBe('true')
  })

  it('ignores a delayed scope selection after filters change', async () => {
    let finish!: (response: Response) => void
    const batch = vi.fn<() => Promise<Response>>()
      .mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve }))
      .mockResolvedValueOnce(json({ detail: { code: 'BANK_BATCH_TOO_LARGE' } }, 409))
    reviewMock.mockImplementation(async () => json(worklistSnapshot([winter])))
    const { wrapper } = await setup(undefined, undefined, undefined, undefined, undefined, batch)
    const select = wrapper.findAll('button').find(button => button.text().includes('Select all 1 matching'))!
    await select.trigger('click')
    const search = wrapper.get<HTMLInputElement>('#bank-worklist-search-input')
    await search.setValue('Changed scope')
    await search.trigger('keydown', { key: 'Enter' })
    finish(json({ token: 'stale', entry_ids: [winter.id], matching_count: 1 }))
    await flushPromises()
    expect(wrapper.text()).toContain('0 selected')
    expect(wrapper.get('#bank-batch-open').attributes('disabled')).toBeDefined()
    await select.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('A selection is limited to 500 bank entries.')
  })

  it('dismisses the review from the backdrop and restores focus without losing a classification draft', async () => {
    reviewMock.mockImplementation(async () => json(worklistSnapshot([winter])))
    const { wrapper } = await setup()
    const trigger = wrapper.get<HTMLButtonElement>(`#bank-review-${winter.id}`)
    trigger.element.focus()
    await trigger.trigger('click')
    await flushPromises()
    const panel = document.getElementById('bank-entry-review')!
    const mask = panel.closest('.n-drawer-container')!.querySelector<HTMLElement>('.n-drawer-mask')!
    const action = (label: string) => [...panel.querySelectorAll('button')]
      .find(button => button.textContent?.trim() === label)!
    panel.click()
    await flushPromises()
    expect(panel.isConnected).toBe(true)
    action(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const reason = panel.querySelector<HTMLTextAreaElement>('#bank-entry-reason')!
    reason.value = 'Keep this review'
    reason.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    mask.click()
    await flushPromises()
    expect(document.getElementById('bank-entry-reason')).toBe(reason)
    expect(reason.value).toBe('Keep this review')
    action(en.common.cancel).click()
    await flushPromises()
    mask.click()
    await vi.waitFor(() => {
      expect(document.getElementById('bank-entry-review')).toBeNull()
      expect(document.activeElement).toBe(trigger.element)
    })
  })

  it('uses the rendered selection, pagination and teleported drawer with safe dismissal', async () => {
    reviewMock.mockImplementation(async url => {
      const page = Number(new URL(url, 'http://example.test').searchParams.get('page'))
      return json({ ...worklistSnapshot(page === 1 ? [winter] : [summer]), page, page_size: 1, total: 2 })
    })
    const { wrapper, i18n } = await setup()
    const first = wrapper.get(`[data-entry-id="${winter.id}"]`)
    const checkbox = first.get<HTMLElement>('[role="checkbox"]')
    expect(first.text()).toContain(winter.description)
    expect(first.find('img').exists()).toBe(false)
    checkbox.element.focus()
    await checkbox.trigger('keydown', { key: ' ', code: 'Space' })
    await checkbox.trigger('keyup', { key: ' ', code: 'Space' })
    expect(checkbox.attributes('aria-checked')).toBe('true')
    expect(wrapper.text()).toContain('1 selected')
    expect(detailMock).not.toHaveBeenCalled()

    const pageTwo = wrapper.get<HTMLElement>('[aria-label="Page 2"]')
    pageTwo.element.focus()
    expect(pageTwo.element.tabIndex).toBe(0)
    expect(document.activeElement).toBe(pageTwo.element)
    await pageTwo.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(wrapper.text()).toContain('Second page')
    expect(wrapper.text()).toContain('1 selected')
    const previous = wrapper.get<HTMLElement>('[aria-label="Previous page"]')
    previous.element.focus()
    expect(document.activeElement).toBe(previous.element)
    await previous.trigger('keydown', { key: ' ' })
    await flushPromises()
    const button = wrapper.get<HTMLButtonElement>(`#bank-review-${winter.id}`)
    button.element.focus()
    await button.trigger('click')
    await flushPromises()
    const drawer = document.querySelector<HTMLElement>('[role="dialog"]')!
    expect(drawer).toBeTruthy()
    expect(wrapper.element.contains(drawer)).toBe(false)
    expect(detailMock).toHaveBeenCalledTimes(1)
    const close = () => [...drawer.querySelectorAll('button')].find(item => item.textContent?.trim() === 'Close bank entry review')!
    const classify = [...drawer.querySelectorAll('button')].find(item => item.textContent?.trim() === 'Classify entry')!
    classify.click()
    await flushPromises()
    expect(close().disabled).toBe(true)
    expect(drawer.querySelector('#bank-entry-classification')).toBeTruthy()
    const cancel = [...drawer.querySelectorAll('button')].find(item => item.textContent?.trim() === 'Cancel')!
    cancel.click()
    await flushPromises()
    close().click()
    await vi.waitFor(() => expect(document.activeElement).toBe(button.element))

    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(wrapper.text()).toContain('已选 1 笔')
    expect(wrapper.text()).toContain('未分类')
    const classified = wrapper.get<HTMLElement>('[data-name="classified"]')
    expect(classified.text()).toBe('已分类 (0)')
    expect(classified.element.tabIndex).toBe(0)
    classified.element.focus()
    expect(document.activeElement).toBe(classified.element)
    await classified.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(classified.attributes('aria-pressed')).toBe('true')
    expect(reviewMock.mock.lastCall?.[0]).toContain('view=classified')
    expect(wrapper.get('[aria-label="下一页"]').attributes('tabindex')).toBe('0')
    expect(wrapper.get('[aria-label="上一页"]').attributes('tabindex')).toBe('-1')
    expect(wrapper.get('[aria-label="第 1 页"]').attributes('aria-current')).toBe('page')
  })

  it('disables stale table actions while paging or changing the view', async () => {
    const firstPage = { ...worklistSnapshot([winter]), page_size: 1, total: 2 }
    const secondPage = { ...worklistSnapshot([summer]), page: 2, page_size: 1, total: 2 }
    reviewMock.mockResolvedValueOnce(json(firstPage))
    const { wrapper } = await setup()
    const header = () => wrapper.get<HTMLElement>('th [role="checkbox"]')
    const row = () => wrapper.get<HTMLElement>('[data-entry-id] [role="checkbox"]')
    const pressSpace = async (control: ReturnType<typeof header>) => {
      await control.trigger('keydown', { key: ' ', code: 'Space' })
      await control.trigger('keyup', { key: ' ', code: 'Space' })
    }

    await pressSpace(row())
    expect(row().attributes('aria-checked')).toBe('true')

    let finishPage!: (response: Response) => void
    reviewMock.mockImplementationOnce(() => new Promise(resolve => { finishPage = resolve }))
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    expect(header().attributes('aria-disabled')).toBe('true')
    await pressSpace(header())
    expect(row().attributes('aria-checked')).toBe('true')
    finishPage(json(secondPage))
    await flushPromises()
    expect(wrapper.text()).toContain('1 selected')
    expect(header().attributes('aria-disabled')).toBe('false')
    expect(row().attributes('aria-checked')).toBe('false')
    await pressSpace(row())
    expect(wrapper.text()).toContain('2 selected')

    let finishFilter!: (response: Response) => void
    reviewMock.mockImplementationOnce(() => new Promise(resolve => { finishFilter = resolve }))
    const classified = wrapper.get<HTMLElement>('[data-name="classified"]')
    classified.element.focus()
    await classified.trigger('keydown', { key: 'Enter' })
    expect(classified.attributes('aria-pressed')).toBe('true')
    expect(reviewMock.mock.lastCall?.[0]).toContain('view=classified')
    for (const control of [header(), row()]) {
      expect(control.attributes('aria-disabled')).toBe('true')
      expect(control.element.tabIndex).toBe(-1)
      await pressSpace(control)
      await control.trigger('click')
      expect(control.attributes('aria-checked')).toBe('false')
    }
    const review = wrapper.get<HTMLButtonElement>(`#bank-review-${summer.id}`)
    expect(review.element.disabled).toBe(true)
    review.element.focus()
    expect(document.activeElement).toBe(classified.element)
    await review.trigger('keydown', { key: 'Enter' })
    review.element.click()
    expect(document.querySelector('[role="dialog"]')).toBeNull()
    finishFilter(json({ ...worklistSnapshot([]), ledger_count: 2 }))
    await flushPromises()
    expect(wrapper.text()).toContain('No entries match the filters')
    expect(wrapper.text()).toContain('0 selected')
  })

  it('uses applied amounts for paging and refresh, then resets selection when applying or clearing', async () => {
    reviewMock.mockImplementation(async (url, init) => {
      const request = init?.body
        ? JSON.parse(String(init.body)) as BankReviewSearch
        : Object.fromEntries(new URL(url, 'http://example.test').searchParams)
      const page = Number(request.page)
      return json({ ...worklistSnapshot(page === 1 ? [winter] : [summer]), page, page_size: 1, total: 2 })
    })
    const { wrapper } = await setup()
    const min = wrapper.get<HTMLInputElement>('#bank-review-min')
    const max = wrapper.get<HTMLInputElement>('#bank-review-max')
    const check = () => wrapper.get('[data-entry-id] [role="checkbox"]').trigger('click')
    await check()
    await min.setValue('30')
    await max.setValue('80')
    expect(reviewMock).toHaveBeenCalledTimes(1)
    const next = wrapper.get<HTMLElement>('[aria-label="Next page"]')
    next.element.focus()
    expect(document.activeElement).toBe(next.element)
    await next.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(reviewMock.mock.lastCall?.[0]).toMatch(/\?[^]*page=2/)
    expect(wrapper.text()).toContain('1 selected')

    await wrapper.get('form[aria-label="Entry filters"]').trigger('submit')
    await flushPromises()
    expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)))
      .toMatchObject({ page: 1, amount_min: '30', amount_max: '80' })
    expect(wrapper.text()).toContain('0 selected')

    await check()
    await min.setValue('60')
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const pageRequest = reviewMock.mock.lastCall
    expect(JSON.parse(String(pageRequest?.[1]?.body)))
      .toMatchObject({ page: 2, amount_min: '30', amount_max: '80' })
    expect(wrapper.text()).toContain('1 selected')

    // BankLedger refreshes the worklist after a decision. Open the real
    // drawer so its event is wired through the same review path.
    await wrapper.get('[aria-label="Previous page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const beforeRefresh = reviewMock.mock.lastCall
    const requestCount = reviewMock.mock.calls.length
    let finishRefresh!: (response: Response) => void
    reviewMock.mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve }))
    wrapper.getComponent(BankEntryReview).vm.$emit('changed')
    await flushPromises()
    expect(reviewMock).toHaveBeenCalledTimes(requestCount + 1)
    expect(reviewMock.mock.lastCall).toEqual(beforeRefresh)
    expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)))
      .toMatchObject({ page: 1, amount_min: '30', amount_max: '80' })
    const selected = wrapper.get('[data-entry-id] [role="checkbox"]')
    expect(selected.attributes('aria-disabled')).toBe('true')
    await selected.trigger('keydown', { key: ' ', code: 'Space' })
    await selected.trigger('keyup', { key: ' ', code: 'Space' })
    expect(selected.attributes('aria-checked')).toBe('true')
    finishRefresh(json({ ...worklistSnapshot([winter]), page: 1, page_size: 1, total: 2 }))
    await flushPromises()
    expect(wrapper.text()).toContain('1 selected')

    const close = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
      .find(button => button.textContent?.trim() === 'Close bank entry review')!
    close.click()
    await flushPromises()
    await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const minControl = wrapper.findAll('.n-input').find(input => input.element.contains(min.element))!
    min.element.focus()
    await flushPromises()
    await minControl.get('[data-clear]').trigger('click')
    await flushPromises()
    expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)))
      .toMatchObject({ page: 1, amount_min: null, amount_max: '80' })
    expect(wrapper.text()).toContain('0 selected')
  })

  it('debounces private text, handles Enter and clear, and discards older page responses', async () => {
    reviewMock.mockResolvedValueOnce(json(worklistSnapshot([winter])))
    const { wrapper } = await setup()
    const search = wrapper.get<HTMLInputElement>('#bank-worklist-search-input')
    let finish!: (response: Response) => void
    reviewMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    await search.setValue('earlier private reference')
    await new Promise(resolve => setTimeout(resolve, 315))
    expect(reviewMock.mock.calls[1]?.[0]).toBe(`${reviewPath}/search`)

    reviewMock.mockResolvedValueOnce(json(worklistSnapshot([summer])))
    await search.setValue('newer private reference')
    await search.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(JSON.parse(String(reviewMock.mock.calls[2]?.[1]?.body))).toMatchObject({ text: 'newer private reference' })
    expect(reviewMock.mock.calls[2]?.[1]?.method).toBe('POST')
    finish(json(worklistSnapshot([winter])))
    await flushPromises()
    expect(wrapper.text()).toContain('Second page')
    expect(wrapper.text()).not.toContain(winter.description)

    reviewMock.mockResolvedValueOnce(json(worklistSnapshot([])))
    await search.setValue('')
    await flushPromises()
    expect(reviewMock.mock.lastCall?.[0]).toMatch(/^\/api\/v1\/bank\/review\?/)
    expect(wrapper.text()).toContain('No posted bank entries')
  })

  it('distinguishes a failed read from filtered results and retries the same private search', async () => {
    reviewMock.mockResolvedValueOnce(json(worklistSnapshot([winter])))
    const { wrapper } = await setup()
    reviewMock.mockResolvedValueOnce(json({ detail: 'Synthetic unavailable' }, 503))
    const search = wrapper.get<HTMLInputElement>('#bank-worklist-search-input')
    await search.setValue('unmatched synthetic reference')
    await search.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('Could not load bank entries')

    const filtered = { ...worklistSnapshot([]), ledger_count: 1 }
    reviewMock.mockResolvedValueOnce(json(filtered))
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('No entries match the filters')
    expect(reviewMock.mock.calls[2]).toEqual(reviewMock.mock.calls[1])
  })

  it.each(['2026-01-19', '2026-07-19'])('keeps the selected local booking day %s', async date => {
    reviewMock.mockResolvedValue(json(worklistSnapshot([winter])))
    const { wrapper } = await setup()
    const picker = wrapper.findAllComponents(NDatePicker).find(item => item.props('type') === 'daterange')!
    const dateInputs = picker.findAll<HTMLInputElement>('input')
    expect(dateInputs).toHaveLength(2)
    picker.vm.$emit('update:formattedValue', [date, date])
    await flushPromises()
    expect(reviewMock.mock.lastCall?.[0]).toBe(`${reviewPath}/search`)
    expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)) as BankReviewSearch)
      .toMatchObject({ booking_from: date, booking_to: date })
    expect(dateInputs.map(input => input.element.value)).toEqual([date, date])
  })
})

describe('review queue inside the real Naive UI drawer', () => {
  function drawer() {
    return document.querySelector<HTMLElement>('[role="dialog"]')!
  }

  function button(label: string, scope: ParentNode = drawer()) {
    return [...scope.querySelectorAll<HTMLButtonElement>('button')]
      .find(node => node.textContent?.trim() === label)!
  }

  function reason(text: string) {
    const field = drawer().querySelector<HTMLTextAreaElement>('#bank-queue-reason')!
    field.value = text
    field.dispatchEvent(new Event('input', { bubbles: true }))
    return field
  }

  it('renders suggested targets and separate payment navigation and keeps names and IBANs in POST bodies', async () => {
    const name = 'Synthetic Maple Workshop'
    const iban = 'NL69TEST0000000001'
    const longNumber = 'INV-' + 'LONG-SYNTHETIC-REFERENCE-'.repeat(16)
    const candidate: BankBusinessLinkCandidate = {
      ...payment, number: longNumber, match_sources: ['REMITTANCE'],
      reasons: ['linked_invoice_reference', 'exact_amount', 'within_seven_days'],
      bank_date: '2026-07-19', bank_date_kind: 'TRANSACTION', date_gap: 7,
      difference: '0.00', available_amount: '120.00', related_settlement_number: invoice.number,
      related_settlement_id: invoice.id,
    }
    const invoiceOnly: BankBusinessLinkCandidate = {
      ...invoice, match_sources: ['DESCRIPTION'], reasons: ['individual_target'],
      payment_invoice_id: invoice.id, difference: '-2.00',
    }
    const snapshot = worklistSnapshot([winter, summer])
    snapshot.counts.high_confidence = 1
    snapshot.counts.no_match = 1
    snapshot.items[0]!.match = { rule_version: 'v1', status: 'high_confidence', suggested: candidate }
    snapshot.items[1]!.match = { rule_version: 'v1', status: 'no_match' }
    reviewMock.mockImplementation(async (url, request) => {
      const body = request?.body ? JSON.parse(String(request.body)) : null
      const filter = body?.view ?? new URL(url, location.href).searchParams.get('view')
      const items = snapshot.items.filter(row => !filter || filter === 'all' || row.match?.status === filter)
      return json({ ...snapshot, items, total: items.length })
    })
    const historyState = createMemoryHistory()
    const router = createRouter({
      history: historyState,
      routes: [
        { path: '/bank/ledger', name: 'bank-ledger', component: BankLedger },
        { path: '/invoices/:id', name: 'invoice-edit', component: { template: '<div />' } },
      ],
    })
    await router.push({ name: 'bank-ledger' })
    const routeHistory: string[] = []
    router.afterEach(route => routeHistory.push(route.fullPath))
    const { wrapper, i18n } = await setup(undefined, detail(winter), undefined, undefined, router)
    const baseFetch = globalThis.fetch
    const manual = vi.fn(async (_url: string, request?: RequestInit) => json({
      ...empty, entry_id: winter.id, match: snapshot.items[0]!.match,
      candidates: request?.body === '{}' ? [candidate, invoiceOnly] : [],
    }))
    vi.stubGlobal('fetch', (input: string, init?: RequestInit) => input.endsWith('/links/search')
      ? manual(input, init) : baseFetch(input, init))

    const noMatchTab = wrapper.get('[data-name="no_match"]')
    await noMatchTab.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(noMatchTab.attributes('aria-pressed')).toBe('true')
    expect(wrapper.find(`#bank-review-${winter.id}`).exists()).toBe(false)
    await wrapper.get('[data-name="high_confidence"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const listSearch = wrapper.get<HTMLInputElement>('#bank-worklist-search-input')
    for (const term of [name, iban]) {
      await listSearch.setValue(term)
      await listSearch.trigger('keydown', { key: 'Enter' })
      await flushPromises()
      expect(reviewMock.mock.lastCall?.[0]).toBe(`${reviewPath}/search`)
      expect(JSON.parse(String(reviewMock.mock.lastCall?.[1]?.body)).text).toBe(term)
    }
    expect(wrapper.get(`[data-entry-id="${winter.id}"]`).text()).toContain(longNumber)
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    button(en.bankBusinessLinks.open).click()
    await flushPromises()
    expect(wrapper.element.contains(drawer())).toBe(false)
    const panel = drawer().querySelector('[aria-labelledby="bank-business-links-heading"]')!
    expect(panel.textContent).toContain(en.bankBusinessLinks.reasons.linked_invoice_reference)
    expect(panel.textContent).toContain('Transaction date 2026-07-19 · 7 days apart')
    expect(panel.textContent).toContain('Difference (bank − business) EUR -2.00')
    expect(panel.textContent).toContain(longNumber)
    const paymentAction = [...panel.querySelectorAll('a, router-link-stub')]
      .find(link => link.textContent?.trim() === en.bankBusinessLinks.openPayments)
    expect(paymentAction).toBeTruthy()
    const navigation = wrapper.findAllComponents(RouterLinkStub)
      .find(link => link.text().trim() === en.bankBusinessLinks.openPayments)
    expect(navigation?.props('to')).toEqual({
      name: 'invoice-edit', params: { id: invoice.id }, hash: '#invoice-payments',
    })

    const manualSearch = panel.querySelector<HTMLInputElement>('#bank-business-search')!
    for (const term of [name, iban]) {
      manualSearch.value = term
      manualSearch.dispatchEvent(new Event('input', { bubbles: true }))
      await flushPromises()
      const action = button(en.bankBusinessLinks.search, panel)
      action.focus()
      expect(document.activeElement).toBe(action)
      action.click()
      await flushPromises()
      expect(manual.mock.lastCall?.[0]).toBe(`/api/v1/bank/entries/${winter.id}/links/search`)
      expect(JSON.parse(String(manual.mock.lastCall?.[1]?.body)).text).toBe(term)
    }
    const stores = [window.localStorage, window.sessionStorage].flatMap(storage =>
      Array.from({ length: storage.length }, (_, index) => {
        const key = storage.key(index) ?? ''
        return `${key} ${storage.getItem(key)}`
      }))
    for (const term of [name, iban]) {
      expect([location.href, JSON.stringify(history.state), historyState.location,
        JSON.stringify(historyState.state), ...stores, ...routeHistory].join(' ')).not.toContain(term)
    }
    expect(routeHistory).toContain('/bank/ledger?view=high_confidence')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(panel.textContent).toContain(zh.bankBusinessLinks.reasons.linked_invoice_reference)
    expect(panel.textContent).toContain(zh.bankBusinessLinks.openPayments)
  })

  it('returns from a purchase save or cancel to the same bank review on page two', async () => {
    const scope = {
      year: '2026', view: 'classified', page: '2', return_close_year: '2026', return_close_group: 'notice',
    }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/bank-ledger', name: 'bank-ledger', component: BankLedger,
          props: ({ query }) => ({ ...bankReviewScope(query), linkedEntryId: query.entry }) },
        { path: '/bank-ledger/imports', name: 'bank-imports', component: { template: '<div />' } },
        { path: '/reports/:year/pre-close', name: 'report-book-year-preview', component: { template: '<div />' } },
        { path: '/expenses', name: 'expense-list', component: ExpenseList },
        { path: '/expenses/:id/edit', name: 'expense-edit', component: ExpenseEdit },
      ],
    })
    await router.push({ name: 'bank-ledger', query: { ...scope, text: 'synthetic secret', reason: 'synthetic reason' } })
    const entry = { ...summer, amount: '-130.00' }
    const worklist = { ...worklistSnapshot([entry]), total: 26, page: 2, page_size: 25 }
    const base = detail(entry)
    const expense = {
      id: 'purchase', expense_date: '2026-07-19', kind: 'PURCHASE', supplier_name: 'Synthetic tools',
      net_amount: '100.000', vat_amount: '21.000', gross_amount: '121.000',
      category_id: 'category', vat_treatment_id: 'treatment', vat_rate_id: 'vat',
      paid_by: 'BUSINESS', include_in_pl: true, business_percentage: '100',
    }
    const fetchForNavigation = vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/api/v1/bank/entries?include_entries=false') return json({ sources: [source], entries: [], balances: [] })
      if (url.startsWith(`${reviewPath}?`)) return json(worklist)
      if (url.startsWith(`${reviewPath}/`)) return json({ ...worklist.items[0], observations: [] })
      if (url.includes(entry.id) && url.endsWith('/classification')) return json({
        ...base, reimbursement_category: 'PRIVATE_REIMBURSEMENT',
        current: { ...base.current, classification: 'PRIVATE_REIMBURSEMENT', version: 1 },
      })
      if (url.startsWith('/api/v1/expenses?')) return json({ items: [expense], total: 1 })
      if (url === '/api/v1/expenses/purchase') {
        return json(init?.method === 'PUT' ? { ...expense, ...JSON.parse(String(init.body)) } : expense)
      }
      if (url === '/api/v1/expenses/purchase/cost-preview') return json({})
      if (url === '/api/v1/expense-categories') return json({ items: [{ id: 'category', name: 'Tools' }] })
      if (url === '/api/v1/vat-treatments') return json({ items: [
        { id: 'treatment', label: 'Domestic', active: true, side: 'PURCHASE', effect: 'APPLY_RATE' },
      ] })
      if (url === '/api/v1/vat-rates') return json({ items: [{ id: 'vat', percent: '21', label: 'Standard' }] })
      return json({ items: [], total: 0 })
    })
    vi.stubGlobal('fetch', fetchForNavigation)
    view = mount({
      render: () => h(NConfigProvider, { theme: darkTheme, locale: enUS, dateLocale: dateEnUS },
        () => h(NMessageProvider, () => h(NDialogProvider, () => h(RouterView)))),
    }, {
      attachTo: document.body,
      global: { plugins: [createPinia(), router, createI18n({ legacy: false, locale: 'en', messages: { en, zh } })],
        stubs: { transition: false } },
    })
    await flushPromises()
    expect(router.currentRoute.value.query.entry).toBeUndefined()
    await view.get(`#bank-review-${entry.id}`).trigger('click')
    await flushPromises()
    const returnContext = { ...scope, entry: entry.id }
    const expenseContext = { ...returnContext, tab: 'purchase', return: 'bank-review' }
    const link = (label: string, area: ParentNode) => {
      const match = [...area.querySelectorAll<HTMLAnchorElement>('a')].find(item => item.textContent?.trim() === label)
      expect(match).toBeDefined()
      return match!
    }
    async function openPurchase() {
      link(en.bankDecision.openPurchaseExpenses, drawer()).click()
      await flushPromises()
      expect(router.currentRoute.value.query).toEqual(expenseContext)
      await view!.get(`button[aria-label="${en.expenses.editAction}"]`).trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.name).toBe('expense-edit')
      expect(router.currentRoute.value.query).toEqual(expenseContext)
    }
    async function assertReturned() {
      await flushPromises()
      expect(router.currentRoute.value.query).toEqual(returnContext)
      expect(drawer().textContent).toContain(entry.id)
      expect(drawer().textContent).toContain(entry.description)
      expect(fetchForNavigation.mock.calls.some(([url]) => url.includes('page=2') && url.includes('view=classified'))).toBe(true)
      expect(link(en.bankReview.returnToClose, view!.element).hash).toBe('#close-notice-heading')
    }

    await openPurchase()
    button(en.expenses.cancel, view.element).click()
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('expense-list')
    expect(router.currentRoute.value.query).toEqual(expenseContext)
    link(en.bankDecision.returnToBankReview, view.element).click()
    await assertReturned()

    await openPurchase()
    await view.get('form').trigger('submit')
    await flushPromises()
    expect(view.text()).toContain(en.expenses.saveSuccess)
    expect(router.currentRoute.value.query).toEqual(expenseContext)
    link(en.bankDecision.returnToBankReview, view.element).click()
    await assertReturned()
  })

  it('blocks payment navigation while editing or waiting, then opens the focused payment link and restores ledger scope on Back', async () => {
    const snapshot = worklistSnapshot([winter])
    const ledgerScope = { year: '2026', view: 'high_confidence', page: '2' }
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/bank-ledger', name: 'bank-ledger', component: BankLedger,
          props: ({ query }) => ({ year: Number(query.year), view: query.view, page: Number(query.page) }) },
        { path: '/bank-ledger/imports', name: 'bank-imports', component: { template: '<div />' } },
        { path: '/invoices/:id/edit', name: 'invoice-edit', component: () => import('../../src/views/invoices/InvoiceEdit.vue') },
      ],
    })
    await router.push({ name: 'bank-ledger', query: ledgerScope })
    const invoicePath = `/api/v1/invoices/${invoice.id}`
    let markInvoiceRequested!: () => void
    const invoiceRequested = new Promise<void>(resolve => { markInvoiceRequested = resolve })
    let finishInvoice!: (response: Response) => void
    const invoiceResponse = new Promise<Response>(resolve => { finishInvoice = resolve })
    const invoiceCandidate: BankBusinessLinkCandidate = {
      ...invoice, match_sources: ['DESCRIPTION'], payment_invoice_id: invoice.id,
    }
    let finishSearch!: (response: Response) => void
    const searchResponse = new Promise<Response>(resolve => { finishSearch = resolve })
    let finishSave!: (response: Response) => void
    const saveResponse = new Promise<Response>(resolve => { finishSave = resolve })
    const linksPath = `/api/v1/bank/entries/${winter.id}/links`
    const worklistRead = vi.fn(async (_url: string) => json({ ...snapshot, page: 2, total: 26, page_size: 25 }))
    const unexpected: string[] = []
    const fetchForNavigation = vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      if (url.startsWith(`${reviewPath}?`) && method === 'GET') return worklistRead(url)
      if (url === linksPath && method === 'POST') return saveResponse
      if (url === `${linksPath}/search` && method === 'POST') {
        if (JSON.parse(String(init?.body)).text) return searchResponse
        return json({ ...empty, entry_id: winter.id, candidates: [invoiceCandidate] })
      }
      if (method === 'GET') {
        if (url === '/api/v1/bank/entries?include_entries=false') return json({ sources: [source], entries: [], balances: [] })
        if (url.startsWith(`${reviewPath}/`)) return json({ ...snapshot.items[0], observations: [] })
        if (url.endsWith('/classification')) return json(detail(winter))
        if (url === invoicePath) {
          markInvoiceRequested()
          return invoiceResponse
        }
        if (url === `${invoicePath}/payments`) return json({
          items: [], total_paid: '0.00', due_amount: '120.00', paid_status: 'UNPAID', invoice_status: 'SENT',
        })
        if (url === `${invoicePath}/document-chain`) return json({ nodes: [], relations: [], events: [], totals: {}, available_actions: [] })
        if (['/api/v1/document-templates', '/api/v1/content-blocks', '/api/v1/note-templates'].includes(url)) return json([])
        if (url.startsWith('/api/v1/customers?')) return json({ items: [{ id: 'synthetic-buyer', name: 'Synthetic buyer' }] })
        if ([
          '/api/v1/vat-rates', '/api/v1/vat-treatments?side=SALES', '/api/v1/invoice-product-options?limit=30',
          '/api/v1/payment-methods', `${invoicePath}/revisions?offset=0&limit=100`,
          `${invoicePath}/emails`, `${invoicePath}/artifacts`,
        ].includes(url)) return json({ items: [], total: 0 })
      }
      unexpected.push(`${method} ${url}`)
      return json({}, 404)
    })
    vi.stubGlobal('fetch', fetchForNavigation)
    view = mount({
      render: () => h(NConfigProvider, { theme: darkTheme, locale: enUS, dateLocale: dateEnUS },
        () => h(NMessageProvider, () => h(NDialogProvider, () => h(RouterView)))),
    }, {
      attachTo: document.body,
      global: { plugins: [createPinia(), router, createI18n({ legacy: false, locale: 'en', messages: { en, zh } })],
        stubs: { transition: false } },
    })
    await flushPromises()
    await view.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    button(en.bankBusinessLinks.open).click()
    await flushPromises()

    const panel = drawer().querySelector('[aria-labelledby="bank-business-links-heading"]')!
    const candidate = panel.querySelector<HTMLElement>('[role="checkbox"]')!
    function setInput(id: string, value: string) {
      const field = drawer().querySelector<HTMLInputElement | HTMLTextAreaElement>(`#${id}`)!
      field.value = value
      field.dispatchEvent(new Event('input', { bubbles: true }))
      return field
    }
    async function expectBlockedPaymentNavigation() {
      const control = [...panel.querySelectorAll<HTMLElement>('a, button')]
        .find(item => item.textContent?.trim() === en.bankBusinessLinks.openPayments)!
      expect(control).toBeInstanceOf(HTMLButtonElement)
      expect((control as HTMLButtonElement).disabled).toBe(true)
      expect(control.closest('[href]')).toBeNull()
      const address = location.href
      control.click()
      await flushPromises()
      expect(location.href).toBe(address)
      expect(router.currentRoute.value.name).toBe('bank-ledger')
      expect(fetchForNavigation).not.toHaveBeenCalledWith(invoicePath, expect.anything())
    }

    button(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const classificationReason = setInput('bank-entry-reason', 'Synthetic classification draft')
    await flushPromises()
    await expectBlockedPaymentNavigation()
    expect(classificationReason.value).toBe('Synthetic classification draft')
    button(en.common.cancel).click()
    await flushPromises()

    setInput('bank-business-search', 'Synthetic search')
    await flushPromises()
    button(en.bankBusinessLinks.search).click()
    await flushPromises()
    await expectBlockedPaymentNavigation()
    finishSearch(json({ ...empty, entry_id: winter.id }))
    await flushPromises()

    candidate.click()
    await flushPromises()
    await expectBlockedPaymentNavigation()
    expect(candidate.getAttribute('aria-checked')).toBe('true')

    const reason = setInput('bank-business-reason', 'Synthetic association reason')
    await flushPromises()
    candidate.click()
    await flushPromises()
    await expectBlockedPaymentNavigation()
    expect(candidate.getAttribute('aria-checked')).toBe('false')
    expect(reason.value).toBe('Synthetic association reason')

    candidate.click()
    await flushPromises()
    button(en.bankBusinessLinks.confirm).click()
    await flushPromises()
    expect(fetchForNavigation).toHaveBeenCalledWith(linksPath, expect.objectContaining({ method: 'POST' }))
    await expectBlockedPaymentNavigation()
    finishSave(json({}, 422))
    await flushPromises()
    expect(candidate.getAttribute('aria-checked')).toBe('true')
    expect(reason.value).toBe('Synthetic association reason')
    button(en.bankBusinessLinks.cancelDraft).click()
    await flushPromises()

    const link = [...drawer().querySelectorAll<HTMLAnchorElement>('a[href]')]
      .find(anchor => anchor.textContent?.trim() === en.bankBusinessLinks.openPayments)!
    expect(link.getAttribute('href')).toBe(`/invoices/${invoice.id}/edit#invoice-payments`)
    expect(link.tabIndex).toBe(0)
    link.focus()
    expect(document.activeElement).toBe(link)
    // happy-dom does not synthesize the native anchor click from Enter.
    const enter = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })
    if (link.dispatchEvent(enter)) link.click()
    // The lazy route may need a cold transform before it starts the invoice request.
    await invoiceRequested
    expect(router.currentRoute.value.hash).toBe('#invoice-payments')
    expect(view.find('#invoice-payments').exists()).toBe(false)
    finishInvoice(json({
      id: invoice.id, invoice_number: invoice.number, document_kind: 'STANDARD', status: 'SENT',
      paid_status: 'UNPAID', customer_id: 'synthetic-buyer', currency: 'EUR', invoice_date: '2026-01-02',
      tax_mode: 'LINE', discount_type: 'NONE', discount_value: '0', due_amount: '120.00',
      total_incl_vat: '120.00', lines: [],
    }))
    await flushPromises()
    const payments = view.get('#invoice-payments')
    expect(document.activeElement).toBe(payments.element)
    expect(payments.findAll('button').map(control => control.text())).toContain(en.payments.addPayment)
    expect(fetchForNavigation).toHaveBeenCalledWith(`${invoicePath}/payments`, expect.anything())

    router.back()
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual(ledgerScope)
    expect(view.get('[data-name="high_confidence"]').attributes('aria-pressed')).toBe('true')
    expect(view.get('.bank-worklist-pages [aria-current="page"]').text()).toBe('2')
    expect(worklistRead).toHaveBeenCalledTimes(2)
    for (const [url] of worklistRead.mock.calls) {
      expect(Object.fromEntries(new URL(url, location.href).searchParams)).toMatchObject(ledgerScope)
    }
    expect(unexpected).toEqual([])
  })

  it.each([false, true])('synchronizes annual evidence on a classification conflict (advance=%s)', async advance => {
    const annualPath = `${reviewPath}/${winter.id}?year=2026`
    const classificationPath = `/api/v1/bank/entries/${winter.id}/classification`
    const initial = detail(winter)
    if (advance) initial.current = { ...initial.current, classification: 'BUSINESS_PAYMENT', version: 1 }
    const latest = {
      ...initial, current: { ...initial.current, version: initial.current.version + 1,
        classification: advance ? 'UNCLASSIFIED' : 'BUSINESS_PAYMENT' },
    } satisfies BankEntryClassification
    const snapshot = worklistSnapshot([winter, summer])
    const deferredState = {
      version: 1, previous_version: null, classification_version: 0, action: 'defer', deferred: true,
      actor_id: winter.id, changed_at: '2026-01-19T14:00:00Z', review_date: null,
      reason: 'Waiting for evidence', document_follow_up: false, reversal_entry_id: null,
      reversal_explanation: null, document_related_entry_ids: [],
    } satisfies NonNullable<BankReviewHistory['current']>
    const row = (classified: boolean, version: number, reviewed: boolean): BankReviewDetail => ({
      ...snapshot.items[0]!, classification: classified ? 'BUSINESS_PAYMENT' : 'UNCLASSIFIED',
      classification_version: version, close_severity: classified ? 'notice' : 'blocker',
      reasons: classified ? ['optional_business_link_missing'] : ['classification_unresolved'],
      review: { current: reviewed ? deferredState : null, history: reviewed ? [deferredState] : [] },
      review_version: reviewed ? 1 : 0, review_actions: reviewed ? ['resume'] : ['defer'], observations: [],
    })
    const before = row(advance, initial.current.version, !advance)
    const after = row(!advance, latest.current.version, false)
    if (!advance) {
      const current = { ...deferredState, version: 2, previous_version: 1, action: 'classified' as const,
        classification_version: 1, deferred: false }
      after.review = { current, history: [deferredState, current] }
      after.review_version = 2
    }
    const annual = vi.fn()
      .mockResolvedValueOnce(json(before))
      .mockResolvedValueOnce(json(before))
      .mockResolvedValueOnce(json(after))
    const classify = vi.fn()
      .mockResolvedValueOnce(json(initial))
      .mockResolvedValueOnce(json({}, 503))
      .mockResolvedValueOnce(json(latest))
    const write = vi.fn(async () => json({ detail: {
      code: 'BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT', current_version: latest.current.version,
      current_classification: latest.current.classification, entry_id: winter.id,
    } }, 409))
    reviewMock.mockImplementation(async () => json(snapshot))
    const { wrapper } = await setup(undefined, initial, undefined, 2026)
    const fetchWorklist = globalThis.fetch
    vi.stubGlobal('fetch', (input: string, init?: RequestInit) => {
      if (input === annualPath) return annual()
      if (input === classificationPath) return init?.method === 'PUT' ? write() : classify()
      return fetchWorklist(input, init)
    })
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const queue = drawer().querySelector('[aria-labelledby="bank-queue-heading"]')!
    expect(queue.textContent).toContain(en.bankWorklist.severity[before.close_severity!])
    button(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const select = wrapper.findAllComponents(NSelect)
      .find(node => (node.props('inputProps') as { id?: string } | undefined)?.id === 'bank-entry-classification')!
    select.vm.$emit('update:value', 'PLATFORM_SETTLEMENT')
    const field = drawer().querySelector<HTMLTextAreaElement>('#bank-entry-reason')!
    field.value = 'Synthetic accounting decision'
    field.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    const submit = button(advance ? en.bankReview.confirmNext : en.bankDecision.saveClassification)
    submit.click()
    await flushPromises()
    expect(write).toHaveBeenCalledTimes(1)
    expect(annual).toHaveBeenCalledTimes(1)
    button(en.common.retry).click()
    await flushPromises()
    expect(annual).toHaveBeenCalledTimes(2)
    expect(reviewMock).toHaveBeenCalledTimes(2)
    expect(queue.textContent).not.toContain(en.bankWorklist.severity[after.close_severity!])
    button(en.bankWorklist.evidence.retry).click()
    await flushPromises()
    expect(annual).toHaveBeenCalledTimes(3)
    expect(queue.textContent).toContain(en.bankWorklist.severity[after.close_severity!])
    expect(queue.textContent).not.toContain(en.bankWorklist.severity[before.close_severity!])
    expect(button(en.bankReview.action.resume, queue)).toBeUndefined()
    expect(field.value).toBe('Synthetic accounting decision')
    expect(select.props('value')).toBe('PLATFORM_SETTLEMENT')
    expect(submit.disabled).toBe(true)
    expect(wrapper.getComponent(BankEntryReview).props('entryId')).toBe(winter.id)
    button(en.bankDecision.useLatest).click()
    await flushPromises()
    expect(submit.disabled).toBe(false)
  })

  it('synchronizes link conflicts and newer search results while preserving the link draft', async () => {
    const annualPath = `${reviewPath}/${winter.id}?year=2026`
    const linksPath = `/api/v1/bank/entries/${winter.id}/links`
    const classification = detail(winter)
    classification.current = { ...classification.current, classification: 'BUSINESS_PAYMENT', version: 1 }
    const snapshot = worklistSnapshot([winter, summer])
    const unlinked = {
      ...snapshot.items[0]!, classification: 'BUSINESS_PAYMENT', classification_version: 1,
      reasons: ['optional_business_link_missing'], close_severity: 'notice', observations: [],
    } satisfies BankReviewDetail
    const annual = vi.fn()
      .mockResolvedValueOnce(json(unlinked))
      .mockResolvedValueOnce(json({ ...unlinked, link_version: 1, link_status: 'linked', reasons: [], close_severity: null }))
      .mockResolvedValueOnce(json({ ...unlinked, link_version: 2 }))
    const links = vi.fn()
      .mockResolvedValueOnce(json(suggestions))
      .mockResolvedValueOnce(json({}, 503))
      .mockResolvedValueOnce(json(difference))
      .mockResolvedValueOnce(json(removed))
    const write = vi.fn(async () => json({ detail: {
      code: 'BANK_BUSINESS_LINK_VERSION_CONFLICT', current_version: 1,
    } }, 409))
    reviewMock.mockImplementation(async () => json(snapshot))
    const { wrapper } = await setup(undefined, classification, undefined, 2026)
    const fetchWorklist = globalThis.fetch
    vi.stubGlobal('fetch', (input: string, init?: RequestInit) => {
      if (input === annualPath) return annual()
      if (input === linksPath) return write()
      if (input === `${linksPath}/search`) return init?.body === '{}' ? links() : Promise.resolve(json(removed))
      return fetchWorklist(input, init)
    })
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const queue = drawer().querySelector('[aria-labelledby="bank-queue-heading"]')!
    const missing = en.bankWorklist.reasons.optional_business_link_missing
    expect(queue.textContent).toContain(missing)
    button(en.bankBusinessLinks.open).click()
    await flushPromises()
    const panel = drawer().querySelector('[aria-labelledby="bank-business-links-heading"]')!
    panel.querySelectorAll<HTMLElement>('[role="checkbox"]')[1]!.click()
    await flushPromises()
    const fill = (selector: string, text: string) => {
      const field = panel.querySelector<HTMLInputElement | HTMLTextAreaElement>(selector)!
      field.value = text
      field.dispatchEvent(new Event('input', { bubbles: true }))
      return field
    }
    const reasonField = fill('#bank-business-reason', 'Synthetic link decision')
    const allocation = fill('[id^="bank-business-allocation-"]', '17.25')
    await flushPromises()
    button(en.bankBusinessLinks.confirm, panel).click()
    await flushPromises()
    expect(queue.textContent).not.toContain(missing)
    expect(button(en.bankBusinessLinks.useLatest, panel)).toBeUndefined()
    button(en.common.retry, panel).click()
    await flushPromises()
    button(en.bankBusinessLinks.useLatest, panel).click()
    await flushPromises()
    const search = fill('#bank-business-search', 'INV-2026-041')
    await flushPromises()
    button(en.bankBusinessLinks.search, panel).click()
    await flushPromises()
    expect(queue.textContent).toContain(missing)
    expect(queue.querySelector('.n-tag')?.textContent?.trim()).toBe(en.bankWorklist.severity.notice)
    expect(search.value).toBe('INV-2026-041')
    expect(reasonField.value).toBe('Synthetic link decision')
    expect(allocation.value).toBe('17.25')
    expect(button(en.bankBusinessLinks.confirm, panel).disabled).toBe(true)
    expect(button(en.bankDecision.closeEntry).disabled).toBe(true)
    button(en.bankBusinessLinks.useLatest, panel).click()
    await flushPromises()
    expect(button(en.bankBusinessLinks.confirm, panel).disabled).toBe(false)
    expect(annual).toHaveBeenCalledTimes(3)
    expect(reviewMock).toHaveBeenCalledTimes(3)
    expect(write).toHaveBeenCalledTimes(1)
  })

  it('uses the annual retry after a queue conflict to refresh classification and an open link panel', async () => {
    const snapshot = worklistSnapshot([winter])
    const before = {
      ...snapshot.items[0]!, close_severity: 'blocker', review_actions: ['defer'], observations: [],
    } satisfies BankReviewDetail
    const initial = detail(winter)
    const updated = {
      ...initial, current: { ...initial.current, classification: 'BUSINESS_PAYMENT', version: 1 },
    } satisfies BankEntryClassification
    const revision = {
      version: 2, previous_version: 1, classification_version: 1, action: 'classified', deferred: false,
      actor_id: winter.id, changed_at: '2026-01-19T14:00:00Z', review_date: null,
      reason: 'Reviewed separately', document_follow_up: false, reversal_entry_id: null,
      reversal_explanation: null, document_related_entry_ids: [],
    } satisfies NonNullable<BankReviewHistory['current']>
    const annual = vi.fn()
      .mockResolvedValueOnce(json(before))
      .mockResolvedValueOnce(json(before))
      .mockResolvedValueOnce(json({
        ...before, classification: 'BUSINESS_PAYMENT', classification_version: 1,
        review_version: 2, review: { current: revision, history: [revision] },
        link_status: 'linked', link_version: 1, close_severity: null,
      } satisfies BankReviewDetail))
    const classification = vi.fn().mockResolvedValueOnce(json(initial)).mockResolvedValueOnce(json(updated))
    const links = vi.fn().mockResolvedValueOnce(json(suggestions)).mockResolvedValueOnce(json(difference))
    const write = vi.fn(async () => json({ detail: {
      code: 'BANK_REVIEW_STALE', current_version: 2, entry_id: winter.id,
    } }, 409))
    reviewMock.mockImplementation(async () => json(snapshot))
    const { wrapper } = await setup(undefined, initial, undefined, 2026)
    const fetchWorklist = globalThis.fetch
    const entryPath = `/api/v1/bank/entries/${winter.id}`
    vi.stubGlobal('fetch', (input: string, init?: RequestInit) => {
      if (input === `${reviewPath}/${winter.id}?year=2026`) return annual()
      if (input === `${entryPath}/classification`) return classification()
      if (input === `${entryPath}/links/search`) return links()
      if (input === `${entryPath}/review`) return write()
      return fetchWorklist(input, init)
    })
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    button(en.bankBusinessLinks.open).click()
    await flushPromises()
    const queue = drawer().querySelector('[aria-labelledby="bank-queue-heading"]')!
    const panel = drawer().querySelector('[aria-labelledby="bank-business-links-heading"]')!
    button(en.bankReview.action.defer, queue).click()
    await flushPromises()
    const field = reason('Keep my synthetic queue reason')
    await flushPromises()
    button(en.bankReview.action.defer, queue).click()
    await flushPromises()
    expect(button(en.bankDecision.useLatest, queue)).toBeUndefined()
    expect(button(en.bankReview.action.defer, queue).disabled).toBe(true)
    button(en.common.retry, queue).click()
    await flushPromises()
    expect(queue.querySelector('.n-tag')).toBeNull()
    expect(panel.textContent).toContain(en.bankBusinessLinks.confirmed)
    expect(drawer().textContent).toContain(en.bankDecision.classification.BUSINESS_PAYMENT)
    expect(field.value).toBe('Keep my synthetic queue reason')
    expect(button(en.bankReview.action.defer, queue).disabled).toBe(true)
    button(en.bankDecision.useLatest, queue).click()
    await flushPromises()
    expect(button(en.bankReview.action.defer, queue).disabled).toBe(false)
    expect(annual).toHaveBeenCalledTimes(3)
    expect(classification).toHaveBeenCalledTimes(2)
    expect(links).toHaveBeenCalledTimes(2)
    expect(reviewMock).toHaveBeenCalledTimes(2)
  })

  it('updates annual close notices after confirming and removing business links, ignoring a late detail read', async () => {
    const annualPath = `${reviewPath}/${winter.id}?year=2026`
    const linksPath = `/api/v1/bank/entries/${winter.id}/links`
    const classification = detail(winter)
    classification.current = { ...classification.current, classification: 'BUSINESS_PAYMENT', version: 1 }
    const snapshot = worklistSnapshot([winter])
    const missing = 'optional_business_link_missing'
    const unlinked = {
      ...snapshot.items[0]!, classification: 'BUSINESS_PAYMENT', classification_version: 1,
      reasons: [missing], close_severity: 'notice', observations: [],
    } satisfies BankReviewDetail
    const linked = {
      ...unlinked, link_status: 'linked', link_version: 1, reasons: [], close_severity: null,
    } satisfies BankReviewDetail
    const receipt: BankBusinessLinkCandidate = {
      ...payment, match_sources: ['REFERENCE'], reasons: ['linked_invoice_reference', 'amount_difference'],
      available_amount: '120.00', difference: '-2.00',
    }
    const document: BankBusinessLinkCandidate = {
      ...invoice, match_sources: ['DESCRIPTION'], payment_invoice_id: invoice.id,
    }
    let activeLinks = { ...suggestions, entry_id: winter.id }
    let finishOldRead!: (response: Response) => void
    const reads = vi.fn()
      .mockResolvedValueOnce(json(unlinked))
      .mockResolvedValueOnce(json(linked))
      .mockImplementationOnce(() => new Promise<Response>(resolve => { finishOldRead = resolve }))
      .mockResolvedValueOnce(json({ ...linked, link_version: 3 }))
      .mockResolvedValueOnce(json({ ...unlinked, link_version: 4 }))
    reviewMock.mockImplementation(async () => json(snapshot))
    const { wrapper } = await setup(undefined, classification, undefined, 2026)
    const fetchWorklist = globalThis.fetch
    const fetchLinksAndReview = vi.fn(async (input: string, init?: RequestInit) => {
      if (input === annualPath) return reads()
      if (input === linksPath && init?.method === 'POST') {
        activeLinks = { ...difference, entry_id: winter.id, version: activeLinks.version + 1 }
        return json(activeLinks)
      }
      if (input === `${linksPath}/remove` && init?.method === 'POST') {
        activeLinks = { ...removed, entry_id: winter.id, version: activeLinks.version + 1 }
        return json(activeLinks)
      }
      if (input === `${linksPath}/search`) return json({
        ...activeLinks, ...(activeLinks.confirmed ? {} : {
          match: { rule_version: 'v1', status: 'needs_review', reasons: [], competing_entry_ids: [] },
          candidates: [document, { ...receipt, available_amount: activeLinks.version ? '75.00' : '120.00' }],
        }),
      })
      return fetchWorklist(input, init)
    })
    vi.stubGlobal('fetch', fetchLinksAndReview)
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const queue = drawer().querySelector('[aria-labelledby="bank-queue-heading"]')!
    const close = button(en.bankDecision.closeEntry)
    const expectNotice = () => {
      expect(queue.textContent).toContain(en.bankWorklist.reasons[missing])
      expect(queue.querySelector('.n-tag')?.textContent?.trim()).toBe(en.bankWorklist.severity.notice)
    }
    expectNotice()
    button(en.bankBusinessLinks.open).click()
    await flushPromises()
    const panel = drawer().querySelector('[aria-labelledby="bank-business-links-heading"]')!
    expect(panel.textContent).toContain('Available to link EUR 120.00')

    async function submit(label: string, reasonId: string) {
      const field = drawer().querySelector<HTMLTextAreaElement>(`#${reasonId}`)!
      field.value = 'Verified synthetic settlement'
      field.dispatchEvent(new Event('input', { bubbles: true }))
      await flushPromises()
      expect(close.disabled).toBe(true)
      expect(button(label).disabled).toBe(false)
      button(label).click()
      await flushPromises()
      expect(close.disabled).toBe(false)
    }

    async function confirmLink() {
      const candidates = drawer().querySelector('[aria-labelledby="bank-business-suggestions"]')!
      candidates.querySelectorAll<HTMLElement>('[role="checkbox"]')[1]!.click()
      await flushPromises()
      await submit(en.bankBusinessLinks.confirm, 'bank-business-reason')
    }

    async function removeLink() {
      button(en.bankBusinessLinks.remove).click()
      await flushPromises()
      await submit(en.bankBusinessLinks.confirmRemoval, 'bank-business-removal-reason')
    }

    const expectNoNotice = () => {
      expect(queue.textContent).not.toContain(en.bankWorklist.reasons[missing])
      expect(queue.querySelector('.n-tag')).toBeNull()
    }
    await confirmLink()
    expect(reads).toHaveBeenCalledTimes(2)
    expectNoNotice()
    await removeLink()
    expect(reads).toHaveBeenCalledTimes(3)
    expect(panel.textContent).toContain(en.bankBusinessLinks.reasons.linked_invoice_reference)
    expect(panel.textContent).toContain('Difference (bank − business) EUR -2.00')
    expect(panel.textContent).toContain('Available to link EUR 75.00')
    expect(panel.textContent).toContain(en.bankBusinessLinks.openPayments)
    await confirmLink()
    expect(reads).toHaveBeenCalledTimes(4)
    finishOldRead(json({ ...unlinked, link_version: 2 }))
    await flushPromises()
    expectNoNotice()
    await removeLink()
    expect(reads).toHaveBeenCalledTimes(5)
    expectNotice()
    expect(wrapper.getComponent(BankEntryReview).props('entryId')).toBe(winter.id)
    expect(reviewMock).toHaveBeenCalledTimes(5)
  })

  it.each(['2026-01-19', '2026-07-19'])('defers on local calendar day %s and keeps stale drafts', async date => {
    let history: BankReviewHistory = { current: null, history: [] }
    let complete!: (response: Response) => void
    const reviewed = worklistSnapshot([winter, summer])
    const [row] = reviewed.items
    row!.close_severity = 'blocker'
    const readEvidence = vi.fn(async () => json({
      ...row!, review_version: history.current?.version ?? 0, review: history,
      review_actions: history.current?.deferred ? ['resume'] : ['defer'], observations: [],
    } satisfies BankReviewDetail))
    const write = vi.fn((_url: string, _init?: RequestInit) =>
      new Promise<Response>(resolve => { complete = resolve }))
    reviewMock.mockImplementation(async url => {
      const current = new URL(url, 'http://example.test')
      const deferred = history.current?.deferred ? [winter] : []
      const result = current.searchParams.get('view') === 'deferred'
        ? worklistSnapshot(deferred) : reviewed
      return json({ ...result, counts: { ...reviewed.counts, deferred: deferred.length } })
    })
    const { wrapper, i18n } = await setup(readEvidence, detail(winter), write)
    const trigger = wrapper.get<HTMLButtonElement>(`#bank-review-${winter.id}`)
    trigger.element.focus()
    await trigger.trigger('click')
    await flushPromises()
    expect(drawer().textContent).toContain('Blocks close')
    button('Defer').click()
    await flushPromises()
    const field = reason('Synthetic unresolved payment')
    expect(document.activeElement).toBe(field)
    expect(button('Close bank entry review').disabled).toBe(true)
    field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    expect(drawer().querySelector('#bank-queue-reason')).toBe(field)
    const input = drawer().querySelector<HTMLInputElement>('[aria-label="Review date (optional)"] input')!
    expect(input.closest('.n-date-picker')).toBeTruthy()
    input.value = date
    input.dispatchEvent(new Event('input', { bubbles: true }))
    input.dispatchEvent(new Event('blur', { bubbles: true }))
    await flushPromises()
    const submit = button('Defer')
    submit.click()
    submit.click()
    expect(write).toHaveBeenCalledTimes(1)
    expect(JSON.parse(String(write.mock.lastCall?.[1]?.body)) as BankReviewCommand).toEqual({
      action: 'defer', expected_version: 0, reason: 'Synthetic unresolved payment', review_date: date,
    })
    const revision = {
      version: 1, previous_version: null, action: 'defer', deferred: true, reason: 'Earlier observer',
      review_date: null, actor_id: winter.id, changed_at: '2026-01-17T14:00:00Z',
      classification_version: 0, document_follow_up: false, reversal_entry_id: null,
      reversal_explanation: null, document_related_entry_ids: [],
    } as const
    history = { current: { ...revision, document_related_entry_ids: [] },
      history: [{ ...revision, document_related_entry_ids: [] }] }
    complete(json({ detail: { code: 'BANK_REVIEW_STALE', current_version: 1, entry_id: winter.id } }, 409))
    await flushPromises()
    expect(drawer().textContent).toContain('This review changed while you were editing.')
    expect(field.value).toBe('Synthetic unresolved payment')
    expect(button('Defer').disabled).toBe(true)
    button(en.bankDecision.useLatest).click()
    button('Cancel').click()
    await flushPromises()
    button('Resume review').click()
    await flushPromises()
    reason('Bank evidence received')
    await flushPromises()
    button('Resume review').click()
    expect(JSON.parse(String(write.mock.lastCall?.[1]?.body))).toEqual({
      action: 'resume', expected_version: 1, reason: 'Bank evidence received',
    })
    const restored = { ...history.current!, version: 2, previous_version: 1,
      action: 'resume' as const, deferred: false, reason: 'Bank evidence received' }
    history = { current: restored, history: [...history.history!, restored] }
    complete(json(history))
    await flushPromises()
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(drawer().textContent).toContain('已更新复核')
    const close = button(zh.bankDecision.closeEntry)
    close.click()
    await vi.waitFor(() => expect(document.activeElement).toBe(trigger.element))
    const deferredTab = wrapper.get('[data-name="deferred"]')
    await deferredTab.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(deferredTab.text()).toContain('暂缓 (0)')
  })

  it('refreshes saved review evidence after an advance fails and protects a new draft and write on retry', async () => {
    let finish!: (response: Response) => void
    let finishReview!: (response: Response) => void
    let classified = false
    const currentEntry = { ...winter, booking_date: '2026-07-20' }
    const saved = detail(currentEntry)
    saved.current = { ...saved.current, classification: 'BUSINESS_PAYMENT', version: 1 }
    const write = vi.fn((url: string, _init?: RequestInit) =>
      new Promise<Response>(resolve => {
        if (url.endsWith('/review')) finishReview = resolve
        else finish = resolve
      }))
    const deferred = {
      version: 1, previous_version: null, classification_version: 0, action: 'defer', deferred: true,
      actor_id: winter.id, changed_at: '2026-01-19T14:00:00Z', review_date: null,
      reason: 'Waiting for evidence', document_follow_up: false, reversal_entry_id: null,
      reversal_explanation: null, document_related_entry_ids: [],
    } as const
    const resolved = {
      ...deferred, version: 2, previous_version: 1, action: 'classified', classification_version: 1,
      deferred: false, reason: 'Verified synthetic business receipt',
    } as const
    const readEvidence = vi.fn(async (id: string) => {
      const current = classified ? resolved : deferred
      return json({
        ...worklistSnapshot([id === winter.id ? winter : summer]).items[0], observations: [],
        ...(id === winter.id ? {
          classification: classified ? 'BUSINESS_PAYMENT' : 'UNCLASSIFIED',
          classification_version: current.classification_version,
          review: { current, history: [current] }, review_version: current.version,
          review_actions: classified ? ['defer'] : ['resume'],
        } : {}),
      })
    })
    reviewMock.mockImplementation(async () => json(worklistSnapshot([currentEntry, summer])))
    const { wrapper } = await setup(readEvidence, detail(currentEntry), write)
    await wrapper.get('[data-name="unclassified"]').trigger('click')
    await flushPromises()
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    expect(button(en.bankReview.action.resume)).toBeTruthy()
    button(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const select = wrapper.findAllComponents(NSelect)
      .find(node => (node.props('inputProps') as { id?: string } | undefined)?.id === 'bank-entry-classification')!
    select.vm.$emit('update:value', 'BUSINESS_PAYMENT')
    const field = drawer().querySelector<HTMLTextAreaElement>('#bank-entry-reason')!
    field.value = 'Verified synthetic business receipt'
    field.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    button(en.bankReview.confirmNext).click()
    button(en.bankReview.confirmNext).click()
    expect(write).toHaveBeenCalledTimes(1)
    expect(write.mock.lastCall?.[0]).toBe(`/api/v1/bank/entries/${winter.id}/classification`)
    expect(JSON.parse(String(write.mock.lastCall?.[1]?.body))).toEqual({
      expected_version: 0, classification: 'BUSINESS_PAYMENT', reason: field.value,
    })
    expect(drawer().textContent).not.toContain('Second page')
    reviewMock.mockImplementation(async () => json({}, 503))
    classified = true
    finish(json(saved))
    await flushPromises()
    expect(button(en.bankReview.action.resume)).toBeUndefined()
    expect(drawer().textContent).toContain(en.bankReview.nextLoadFailed)
    expect(readEvidence.mock.calls.filter(([id]) => id === winter.id)).toHaveLength(2)
    const retry = button(en.common.retry)
    const loads = reviewMock.mock.calls.length
    reviewMock.mockImplementation(async () => json(worklistSnapshot([summer])))
    button(en.bankReview.action.defer).click()
    await flushPromises()
    const draft = reason('New evidence still needed')
    await flushPromises()
    expect(retry.disabled).toBe(true)
    retry.click()
    await flushPromises()
    expect(reviewMock.mock.calls).toHaveLength(loads)
    expect(draft.isConnected && draft.value).toBe('New evidence still needed')
    button(en.bankReview.action.defer).click()
    await flushPromises()
    expect(write).toHaveBeenCalledTimes(2)
    expect(retry.disabled).toBe(true)
    retry.click()
    await flushPromises()
    expect(reviewMock.mock.calls).toHaveLength(loads)
    finishReview(json({}, 503))
    await flushPromises()
    expect(retry.disabled).toBe(true)
    button(en.common.cancel).click()
    await flushPromises()
    expect(retry.disabled).toBe(false)
    retry.click()
    await flushPromises()
    expect(drawer().textContent).toContain('Second page')
    expect(document.activeElement?.id).toBe('bank-entry-review-heading')
    expect(wrapper.get('[data-name="unclassified"]').attributes('aria-pressed')).toBe('true')
    button(en.bankDecision.closeEntry).click()
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-review-${summer.id}`))
  })

  it.each([4, 1])('advances past both transfer entries with %s rows per page', async pageSize => {
    const transfer = { ...winter, booking_date: '2026-07-20' }
    const counterpart = {
      ...transfer, id: 'bc000000-0000-4000-8000-000000000008',
      source_id: 'bc000000-0000-4000-8000-000000000009',
      booking_date: '2026-07-21', amount: '-24.01', description: 'Synthetic transfer counterpart',
    }
    const later = { ...summer, id: counterpart.source_id, booking_date: '2026-07-18' }
    const initial = detail(transfer)
    initial.transfer_candidates = [{ entry: counterpart, version: 0 }]
    let paired = false
    let failEarlierPage = pageSize === 1
    const write = vi.fn(async (_url: string, _init?: RequestInit) => {
      paired = true
      return json({
        ...initial,
        current: {
          ...initial.current, classification: 'INTERNAL_TRANSFER', version: 1, counterpart_entry_id: counterpart.id,
        },
        transfer_candidates: [], transfer_counterpart: { entry: counterpart, version: 1 },
      })
    })
    reviewMock.mockImplementation(async url => {
      const request = new URL(url, 'http://example.test')
      const page = Number(request.searchParams.get('page') ?? 1)
      const rows = paired ? [summer, later] : [counterpart, transfer, summer, later]
      if (paired && page === 1 && failEarlierPage) {
        failEarlierPage = false
        return json({}, 503)
      }
      const snapshot = worklistSnapshot(rows)
      return json({ ...snapshot, page, page_size: pageSize,
        items: snapshot.items.slice((page - 1) * pageSize, page * pageSize) })
    })
    const { wrapper } = await setup(undefined, initial, write)
    await wrapper.get('[data-name="unclassified"]').trigger('click')
    await flushPromises()
    if (pageSize === 1) {
      await wrapper.get('[aria-label="Next page"]').trigger('keydown', { key: 'Enter' })
      await flushPromises()
    }
    await wrapper.get(`#bank-review-${transfer.id}`).trigger('click')
    await flushPromises()
    button(en.bankDecision.classifyEntry).click()
    await flushPromises()
    const select = (id: string) => wrapper.findAllComponents(NSelect)
      .find(node => (node.props('inputProps') as { id?: string } | undefined)?.id === id)!
    select('bank-entry-classification').vm.$emit('update:value', 'INTERNAL_TRANSFER')
    await flushPromises()
    select('bank-entry-counterpart').vm.$emit('update:value', counterpart.id)
    const field = drawer().querySelector<HTMLTextAreaElement>('#bank-entry-reason')!
    field.value = 'Verified synthetic counterpart'
    field.dispatchEvent(new Event('input', { bubbles: true }))
    await flushPromises()
    button(en.bankReview.confirmNext).click()
    await flushPromises()
    expect(write).toHaveBeenCalledTimes(1)
    expect(write.mock.lastCall?.[0]).toBe(`/api/v1/bank/entries/${transfer.id}/classification`)
    expect(JSON.parse(String(write.mock.lastCall?.[1]?.body))).toEqual({
      classification: 'INTERNAL_TRANSFER', reason: field.value, expected_version: 0,
      counterpart_entry_id: counterpart.id, expected_counterpart_version: 0,
    })
    if (pageSize === 1) {
      expect(drawer().textContent).toContain(en.bankReview.nextLoadFailed)
      button(en.common.retry).click()
      await flushPromises()
      expect(write).toHaveBeenCalledTimes(1)
    }
    expect(drawer().textContent).toContain(summer.description)
    expect(document.activeElement?.id).toBe('bank-entry-review-heading')
    button(en.bankDecision.closeEntry).click()
    await vi.waitFor(() => expect(document.activeElement?.id).toBe(`bank-review-${summer.id}`))
  })

  it.each(['possible_counter_entry', 'confirmed_reversal'] as const)(
    'shows %s evidence, opens the related entry in the same drawer and restores list focus',
    async reason => {
      const result = worklistSnapshot([winter, summer])
      reviewMock.mockImplementation(async () => json(result))
      const related = { ...summer, description: 'SYNTHETIC-LONG-REFERENCE-'.repeat(50) }
      const readEvidence = async (id: string) => json({
        ...result.items.find(item => item.id === id), observations: [],
        ...(id === winter.id ? {
          risk_groups: [{ reason, related_entry_ids: [summer.id], signed_total: '0.00' }],
          related_entries: [related], review_actions: ['defer'],
        } : {}),
      })
      const { i18n, wrapper } = await setup(readEvidence)
      const origin = wrapper.get<HTMLButtonElement>(`#bank-review-${winter.id}`)
      await origin.trigger('click')
      await flushPromises()
      const label = drawer().querySelector<HTMLButtonElement>('.bank-related-action')!
      expect(label.textContent).toContain(related.description)
      expect(drawer().textContent).toContain('Net amount EUR 0.00')
      expect(drawer().textContent).toContain(en.bankWorklist.reasons[reason])
      i18n.global.locale.value = 'zh'
      await flushPromises()
      expect(drawer().textContent).toContain(zh.bankWorklist.reasons[reason])
      i18n.global.locale.value = 'en'
      await flushPromises()
      label.click()
      await flushPromises()
      expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(1)
      expect(drawer().textContent).toContain('Second page')
      expect(document.activeElement?.id).toBe('bank-entry-review-heading')
      button('Close bank entry review').click()
      await vi.waitFor(() => expect(document.activeElement).toBe(origin.element))
    },
  )

  it('explains why a deferred closed-year review is read-only', async () => {
    const snapshot = worklistSnapshot([winter])
    reviewMock.mockImplementation(async () => json(snapshot))
    const readEvidence = async () => json({
      ...snapshot.items[0]!, observations: [], review_actions: [],
      review_closed_year: {
        code: 'BOOK_YEAR_CLOSED', affected_years: [2026],
        resolution: { kind: 'reopen_book_year', year: 2026 },
      },
    } satisfies BankReviewDetail)
    const { wrapper } = await setup(readEvidence)
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const alert = drawer().querySelector('[data-book-year-conflict="BOOK_YEAR_CLOSED"]')
    expect(alert?.textContent).toContain('2026')
    expect(button(en.bankReview.action.resume)).toBeUndefined()
    expect(button(en.bankReview.action.defer)).toBeUndefined()
    expect(button(en.bankDecision.closeEntry).disabled).toBe(false)
  })

  it.each(['en', 'zh'] as const)('uses keyboard-distinct original debits and preserves selected evidence in %s history', async locale => {
    const messages = locale === 'zh' ? zh : en
    const debit = { ...summer, booking_date: winter.booking_date, amount: '-24.01', description: 'Same supplier' }
    const other = { ...debit, id: source.id }
    const reference = 'Second synthetic reference ' + 'LONG-'.repeat(30)
    const first = { ...debit, reference: 'First synthetic reference', location: { kind: 'ROW', row: 4 } } as const
    const second = { ...other, reference, location: { kind: 'ROW', row: 5 } } as const
    const result = worklistSnapshot([winter, debit, other])
    let history: BankReviewHistory = { current: null, history: [] }
    reviewMock.mockImplementation(async () => json(result))
    const readEvidence = async () => json({
      ...result.items[0]!, observations: [], review: history, review_version: history.current?.version ?? 0,
      related_entries: [first, second], reversal_candidate_ids: [first.id, second.id],
      risk_groups: [{ reason: 'opposing_supplier_movement', related_entry_ids: [first.id, second.id] }],
      review_actions: ['record_reversal'],
    } satisfies BankReviewDetail)
    const write = vi.fn(async (_url: string, init?: RequestInit) => {
      const command = JSON.parse(String(init?.body)) as BankReviewCommand
      if (command.action !== 'record_reversal') throw new Error('Expected reversal')
      const revision = {
        version: 1, previous_version: null, action: command.action, reason: command.reason,
        actor_id: winter.id, changed_at: '2026-01-19T14:00:00Z', classification_version: 0,
        deferred: false, review_date: null, document_follow_up: true,
        reversal_entry_id: command.original_entry_id, reversal_explanation: command.reason,
        document_related_entry_ids: [first.id],
      }
      history = { current: revision, history: [revision] }
      return json(history)
    })
    const { wrapper, i18n } = await setup(readEvidence, detail(winter), write)
    i18n.global.locale.value = locale
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    button(messages.bankReview.action.record_reversal).click()
    await flushPromises()
    reason('Selected debit from original statement')
    const input = drawer().querySelector<HTMLInputElement>('#bank-queue-debit')!
    input.focus()
    async function key(key: string) {
      input.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true }))
      await flushPromises()
    }
    await key('ArrowDown')
    const items = [...document.querySelectorAll('.n-base-select-option')]
    expect(items.map(item => item.textContent)).toEqual([
      expect.stringContaining(first.reference), expect.stringContaining(second.reference),
    ])
    await key('ArrowDown')
    await key('Enter')
    button(messages.bankReview.action.record_reversal).click()
    await flushPromises()
    expect(JSON.parse(String(write.mock.lastCall?.[1]?.body)).original_entry_id).toBe(second.id)
    button(messages.bankDecision.closeEntry).click()
    await flushPromises()
    await wrapper.get(`#bank-review-${winter.id}`).trigger('click')
    await flushPromises()
    const audit = drawer().querySelector('[aria-labelledby="bank-queue-history"]')!
    expect(audit.textContent).toContain(messages.bankReview.originalDebit)
    expect(audit.textContent).toContain(second.reference)
    expect(audit.textContent).toContain(messages.bankReview.documentEntries)
    expect(audit.textContent).toContain(first.reference)
    expect(drawer().textContent).toContain(messages.bankReview.relatedBankEntries)
  })
})
