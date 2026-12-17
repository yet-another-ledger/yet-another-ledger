import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub, type VueWrapper } from '@vue/test-utils'
import { NConfigProvider, NDatePicker, darkTheme, enUS, dateEnUS } from 'naive-ui'
import { createPinia } from 'pinia'
import { h } from 'vue'
import { createI18n } from 'vue-i18n'
import type {
  BankEntry, BankEntryClassification, BankReviewDetail, BankReviewEvidenceField, BankReviewSearch, BankSource,
} from '../../src/api/bank'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BankLedger from '../../src/views/bank/BankLedger.vue'
import BankEntryReview from '../../src/views/bank/BankEntryReview.vue'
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
) {
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  vi.stubGlobal('fetch', async (input: string, init?: RequestInit) => {
    if (input === '/api/v1/bank/entries?include_entries=false') return json({ sources: [source], entries: [], balances: [] })
    if (input.startsWith(`${reviewPath}/`) && input !== `${reviewPath}/search`) {
      const id = input.split('/').at(-1)
      if (id && readEvidence) return readEvidence(id)
      const entry = [winter, summer].find(item => item.id === id)
      return entry ? json({ ...worklistSnapshot([entry]).items[0], observations: [] })
        : new Response(null, { status: 404 })
    }
    if (input.startsWith(reviewPath)) return reviewMock(input, init)
    if (input === `/api/v1/bank/entries/${winter.id}/classification`) {
      detailMock()
      return json(classification)
    }
    throw new Error(`Unexpected request ${input}`)
  })
  view = mount({
    render: () => h(NConfigProvider, { theme: darkTheme, locale: enUS, dateLocale: dateEnUS }, () => h(BankLedger)),
  }, {
    attachTo: document.body,
    global: { plugins: [createPinia(), i18n], stubs: { RouterLink: RouterLinkStub, transition: false } },
  })
  await flushPromises()
  return { wrapper: view, i18n }
}

afterEach(() => {
  view?.unmount()
  view = undefined
  reviewMock.mockReset()
  detailMock.mockReset()
  vi.unstubAllGlobals()
})

describe('bank worklist controls', () => {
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
