import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { NSelect } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import IncomeTaxFiling from '../../src/views/reports/IncomeTaxFiling.vue'
import { worksheet } from '../fixtures/bookYearClose'
import { withBook } from '../fixtures/bookBalance'
import { entrepreneurDetails, unavailableYear, unsupportedCountry } from '../fixtures/incomeTax'

type S = components['schemas']
type Row = S['FilingRow']
type Workspace = S['FilingWorkspace']
type Detail = S['FilingRevisionDetail']
type Command = S['FilingPreviewCommand']
const reports = '/reports/income-tax'
const filing = `${reports}/2026/filing`
const api = `/api/v1${filing}`
const digest = '2'.repeat(64)
const previewToken = '4'.repeat(64)
const firstBook = { id: '00000000-0000-4000-8000-000000000012', version: 1 }
const secondBook = { id: '00000000-0000-4000-8000-000000000013', version: 2 }

const openBasis = {
  basis_version: '1'.repeat(64), book_year: worksheet.balance_sheet.book_year,
  book_version: null, work_state: 'open', edition: worksheet.edition,
} satisfies S['FilingBasis']
const closedBasis = { ...openBasis, work_state: 'closed', book_version: firstBook, basis_version: digest } satisfies S['FilingBasis']
const newBasis = { ...closedBasis, book_version: secondBook, basis_version: '3'.repeat(64) }
const savedBook = { ...worksheet, basis_status: 'finalized' } as const
const five = {
  kind: 'amount', amount: '5.00', applicability_basis: 'Asset qualifies', source_reference: 'Schedule p. 3',
  applicability_source_reference: 'Eligibility assessment p. 1', note: 'First review',
} satisfies S['FilingDecision-Output']
const eight = { ...five, amount: '8.00', source_reference: 'Schedule p. 4', note: 'Corrected record' }
const investment = { row_id: 'investment_deduction', decision: five } satisfies S['FilingInput']
const zero = { kind: 'amount', amount: '0.00', applicability_basis: 'In scope', source_reference: 'Receipt review' } as const
const inapplicable = { kind: 'not_applicable', applicability_basis: 'No reserve', source_reference: 'Reserve register' } as const
const applicable = { kind: 'applicable', applicability_basis: 'Relief applies', source_reference: 'Eligibility review' } as const
const unknown = {
  id: 'investment_deduction', label: 'Investeringsaftrek', status: 'unknown', label_kind: 'official',
  section: 'fiscal', explanation_key: 'incomeTax.rows.investment_deduction', sign: 'deduct',
  applicability: 'requires_assessment', input_mode: 'evidence_or_applicability',
  parent_total: 'fiscal_profit_total', citation: { url: 'https://www.belastingdienst.nl/', section: '8.9' },
  amount: null, known_amount: '0.00', signed_effect: null, can_edit: true, decision: null, source_references: [],
} satisfies Row

const otherRows: Row[] = [
  { ...unknown, id: 'disallowed_costs', label: 'Niet-aftrekbare kosten', status: 'confirmed_zero', amount: '0.00',
    signed_effect: '0.00', decision: zero, source_references: [zero.source_reference] },
  { ...unknown, id: 'reserve_adjustment', label: 'Reserveadjustment', status: 'not_applicable',
    decision: inapplicable, source_references: [inapplicable.source_reference] },
  { ...unknown, id: 'private_use', label: 'Correctie privégebruik', decision: applicable,
    source_references: [applicable.source_reference] },
  { ...unknown, id: 'sme_exemption', label: 'Mkb-winstvrijstelling' },
  { ...unknown, id: 'entrepreneur_deductions', label: 'Ondernemersaftrek', can_edit: false, input_mode: 'derived', known_amount: '2.00' },
  ...entrepreneurDetails.map(([id, label, section]): Row => ({
    ...unknown, id, label, explanation_key: `incomeTax.rows.${id}`, parent_total: 'entrepreneur_deductions',
    citation: { url: unknown.citation.url, section: `8.1, ${section}` },
  })),
]
const openProjection: S['FilingProjection'] = {
  rows: [unknown, ...otherRows],
  totals: { book_profit: '88.00', known_adjustments: '0.00', indicative_fiscal_profit: '88.00',
    complete_fiscal_profit: null, unknown_row_ids: [unknown.id] },
  checks: [
    { code: 'closing_balance', status: 'balanced', difference: '0.00', row_ids: [] },
    { code: 'fiscal_inputs', status: 'incomplete', difference: null, row_ids: [unknown.id] },
  ],
}
const withFive: S['FilingProjection'] = {
  ...openProjection,
  rows: [{ ...unknown, status: 'entered', amount: '5.00', known_amount: '5.00', signed_effect: '-5.00',
    decision: five, source_references: [five.source_reference] }, ...otherRows],
  totals: { ...openProjection.totals, indicative_fiscal_profit: '83.00', known_adjustments: '-5.00' },
}
const withEight: S['FilingProjection'] = {
  ...withFive,
  rows: [{ ...withFive.rows[0]!, amount: '8.00', known_amount: '8.00', signed_effect: '-8.00', decision: eight,
    source_references: [eight.source_reference] }, ...otherRows],
  totals: { ...withFive.totals, indicative_fiscal_profit: '80.00', known_adjustments: '-8.00' },
}
const withNewBook: S['FilingProjection'] = {
  ...openProjection, totals: { ...openProjection.totals, book_profit: '78.00', indicative_fiscal_profit: '78.00' },
}
const emptyDraft: Workspace = {
  basis: openBasis, state: 'draft', current_version: 0, applied_version: null, reference_revision: null,
  previous_closed_revision: null, worksheet, projection: openProjection,
}
const revised: Workspace = {
  ...emptyDraft, basis: closedBasis, state: 'revised', current_version: 2, applied_version: 2,
  worksheet: savedBook, projection: withFive,
}
const draftFive: Detail = {
  version: 1, previous_version: 0, basis: openBasis, previous_basis: null,
  mode: 'draft', actor_id: '11111111-2222-4333-8444-555555555555', saved_at: '2027-01-02T10:00:00Z',
  reason: 'Record initial estimate', previous_closed_revision: null, before_inputs: [], after_inputs: [investment],
  changes: [{ row_id: unknown.id, before: null, after: five }], worksheet, projection: withFive,
}
const firstClosed: Detail = {
  ...draftFive, version: 2, previous_version: 1, basis: closedBasis, previous_basis: openBasis, mode: 'revise',
  reason: 'Confirm fiscal inputs against the closed book', before_inputs: [investment], changes: [], worksheet: savedBook,
}
const amended: Detail = {
  ...firstClosed, version: 3, previous_version: 2, previous_basis: closedBasis, reason: 'Updated supplier schedule',
  after_inputs: [{ ...investment, decision: eight }], changes: [{ row_id: unknown.id, before: five, after: eight }],
  projection: withEight,
}
const pendingReview: Workspace = {
  ...revised, basis: newBasis, state: 'pending_basis_review', current_version: 3, applied_version: null,
  reference_revision: amended, projection: withNewBook,
}

const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined
const placeholder = { render: () => null }

function respond(path: string, value: unknown, method = 'GET', status = 200) {
  fetchMock.mockImplementationOnce(async (input, init) => {
    expect(input).toBe(path)
    expect(init?.method ?? 'GET').toBe(method)
    return Response.json(value, { status })
  })
}

function body(path: string, method: string) {
  return fetchMock.mock.calls.filter(([url, opts]) => url === path && opts?.method === method)
    .map(([, opts]) => JSON.parse(String(opts?.body)))
}

async function open(routePath = filing) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { name: 'report-income-tax', path: reports, component: placeholder },
    { name: 'report-income-tax-filing', path: `${reports}/:year/filing`, component: IncomeTaxFiling },
    { name: 'report-income-tax-filing-history', path: `${reports}/:year/filing/revisions`, component: IncomeTaxFiling },
    { name: 'report-income-tax-filing-revision', path: `${reports}/:year/filing/revisions/:version`, component: IncomeTaxFiling },
    { name: 'report-book-year-versions', path: `${reports}/:year/book-versions`, component: placeholder },
    { name: 'report-book-year-version', path: `${reports}/:year/book-versions/:version`, component: placeholder },
  ] })
  await router.push(routePath)
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const view = mount(RouterView, { attachTo: document.body, global: { plugins: [router, i18n] } })
  wrapper = view
  await flushPromises()
  return { view, i18n, router }
}

function button(view: VueWrapper, action: string) {
  return view.get<HTMLButtonElement>(`[data-filing-action="${action}"]`)
}

function editRow(view: VueWrapper) {
  return view.get(`[data-filing-edit-row="${unknown.id}"]`)
}

function submitPreview(view: VueWrapper) {
  expect(button(view, 'preview').element.disabled).toBe(false)
  return view.get('.editor-form').trigger('submit').then(flushPromises)
}

function previewResponse(
  basis: S['FilingBasis'], mode: Command['mode'], version: number,
  previous_basis: S['FilingBasis'] | null, revision: Detail,
) {
  return {
    basis, mode, expected_version: version, previous_basis, changes: revision.changes, candidate_inputs: revision.after_inputs,
    previous_closed_revision: revision.previous_closed_revision, projection: revision.projection, preview_token: previewToken,
  } satisfies S['FilingPreview']
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('income tax filing worksheet', () => {
  it('renders copyable server figures, distinct statuses and Dutch labels with dynamic English/Chinese explanations', async () => {
    respond(api, revised)
    const { view, i18n } = await open()
    const deduction = view.get('[data-filing-row="investment_deduction"]')
    const zeroRow = view.get('[data-filing-row="disallowed_costs"]')
    const notApplicable = view.get('[data-filing-row="reserve_adjustment"]')
    const documentedUnknown = view.get('[data-filing-row="private_use"]')
    expect(view.get('[data-filing-state]').attributes('data-filing-state')).toBe('revised')
    expect(deduction.get('.filing-label').text()).toBe('Investeringsaftrek')
    expect(deduction.get('.filing-label').attributes('lang')).toBe('nl')
    expect(deduction.get('.explanation').text()).toBe(en.incomeTax.rows.investment_deduction)
    expect(deduction.get('[aria-label="Copy 5.00"]').exists()).toBe(true)
    const clipboard = vi.spyOn(window.navigator.clipboard, 'writeText').mockResolvedValue()
    await deduction.get('[aria-label="Copy 5.00"]').trigger('click')
    expect(clipboard).toHaveBeenCalledWith('5.00')
    clipboard.mockRestore()
    expect(zeroRow.text()).toContain('Confirmed zero')
    expect(zeroRow.get('[aria-label="Copy 0.00"]').exists()).toBe(true)
    expect(notApplicable.text()).toContain('Not applicable')
    expect(notApplicable.find('code').exists()).toBe(false)
    expect(documentedUnknown.text()).toContain('Applicability recorded. Amount still unknown.')
    expect(view.get('[data-filing-row="sme_exemption"]').text()).toContain('Unknown')
    expect(view.findAll('[data-filing-row="entrepreneur_deductions"]')).toHaveLength(1)
    expect(view.get('[data-filing-row="entrepreneur_deductions"]').text()).toContain('Known subtotal')
    for (const [id, label, section] of entrepreneurDetails) {
      const row = view.get(`[data-filing-row="${id}"]`)
      expect(row.get('.filing-label').text()).toBe(label)
      expect(row.text()).toContain('Included in Ondernemersaftrek')
      expect(row.get('a').text()).toBe(`Guidance § 8.1, ${section}`)
    }
    expect(view.get('[data-filing-total="book_profit"]').get('code').text()).toBe('88.00')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(deduction.get('.filing-label').text()).toBe('Investeringsaftrek')
    expect(deduction.get('.explanation').text()).toBe(zh.incomeTax.rows.investment_deduction)
    expect(view.get('[data-filing-row="self_employed_deduction"]').text()).toContain('计入 Ondernemersaftrek')
    expect(zeroRow.text()).toContain(zh.incomeTax.filing.status.confirmed_zero)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('audits a draft save, guards the reason, then opens the first closed revision with the draft as reference', async () => {
    respond(api, emptyDraft)
    const { view, router } = await open()
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(button(view, 'preview').element.disabled).toBe(true)
    editRow(view).getComponent(NSelect).vm.$emit('update:value', 'amount')
    await nextTick()
    await editRow(view).get('[data-filing-field="amount"] input').setValue('5.00')
    expect(button(view, 'preview').element.disabled).toBe(true)
    await editRow(view).get('[data-filing-field="applicability_basis"] input').setValue(five.applicability_basis)
    await editRow(view).get('[data-filing-field="source_reference"] input').setValue(five.source_reference)
    await editRow(view).get('[data-filing-field="applicability_source_reference"] input').setValue(five.applicability_source_reference)
    await editRow(view).get('[data-filing-field="note"] textarea').setValue(five.note)
    respond(`${api}/preview`, previewResponse(openBasis, 'draft', 0, null, draftFive), 'POST')
    await submitPreview(view)
    expect(view.get('[data-filing-preview]').text()).toContain('Eligibility assessment p. 1')
    expect(button(view, 'save').text()).toBe('Save draft')
    expect(button(view, 'save').element.disabled).toBe(true)
    await view.get('[data-filing-field="reason"] textarea').setValue('   ')
    expect(button(view, 'save').element.disabled).toBe(true)
    await view.get('[data-filing-field="reason"] textarea').setValue(draftFive.reason)
    respond(api, draftFive, 'PUT')
    respond(api, { ...emptyDraft, current_version: 1, applied_version: 1, projection: withFive })
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(body(api, 'PUT')).toEqual([{
      mode: 'draft', expected_version: 0, expected_basis: openBasis.basis_version, edits: [investment],
      reason: draftFive.reason, preview_token: previewToken,
    }])
    expect(view.get('[data-filing-saved] a').attributes('href')).toBe(`${filing}/revisions/1`)

    const requiresRevision = { ...revised, state: 'revision_required', current_version: 1, applied_version: null,
      reference_revision: draftFive, projection: openProjection } satisfies Workspace
    respond(`${api}/revisions`, { book_year: revised.basis.book_year, current_version: 1, versions: [draftFive] })
    await router.push(`${filing}/revisions`)
    await flushPromises()
    expect(view.get('[data-filing-version="1"]').text()).toContain('Draft save')
    respond(api, requiresRevision)
    await router.push(filing)
    await flushPromises()
    expect(view.get('[data-filing-state]').attributes('data-filing-state')).toBe('revision_required')
    expect(view.get('[data-filing-reference] a').attributes('href')).toBe(`${filing}/revisions/1`)
    expect(button(view, 'edit').text()).toBe('Revise')
    respond(`${api}/revisions/1`, draftFive)
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(editRow(view).get<HTMLInputElement>('[data-filing-field="amount"] input').element.value).toBe('5.00')
    respond(`${api}/preview`, previewResponse(closedBasis, 'revise', 1, openBasis, firstClosed), 'POST')
    await submitPreview(view)
    expect(body(`${api}/preview`, 'POST').at(-1)).toMatchObject({ mode: 'revise', expected_version: 1, edits: [] })
    expect(view.get('[data-filing-no-changes]').exists()).toBe(true)
  })

  it('previews and explicitly saves unchanged filing evidence in a reopened draft', async () => {
    const reopened: Workspace = { ...emptyDraft, current_version: 3, reference_revision: amended }
    const carried: Detail = {
      ...amended, mode: 'draft', version: 4, previous_version: 3, basis: openBasis, previous_basis: closedBasis,
      reason: 'Reviewed prior evidence against the reopened books', before_inputs: amended.after_inputs,
      changes: [], worksheet,
    }
    respond(api, reopened)
    respond(`${api}/revisions/3`, amended)
    const { view } = await open()
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(view.get('[data-filing-carried-inputs]').text()).toBe(en.incomeTax.filing.carriedInputs)
    expect(editRow(view).get<HTMLInputElement>('[data-filing-field="amount"] input').element.value).toBe('8.00')

    const command: Command = { mode: 'draft', expected_version: 3, expected_basis: openBasis.basis_version, edits: [] }
    respond(`${api}/preview`, previewResponse(openBasis, 'draft', 3, closedBasis, carried), 'POST')
    await submitPreview(view)
    expect(body(`${api}/preview`, 'POST')).toEqual([command])
    expect(view.get('[data-filing-no-changes]').exists()).toBe(true)
    expect(view.get('[data-filing-previous-basis]').text()).toContain(firstBook.id)
    const input = view.get('[data-filing-preview] [data-filing-input="investment_deduction"]')
    expect(input.get('code').text()).toBe('8.00')
    expect(input.text()).toContain(eight.source_reference)
    expect(button(view, 'save').text()).toBe('Save draft')
    expect(button(view, 'save').element.disabled).toBe(true)
    await view.get('[data-filing-field="reason"] textarea').setValue(carried.reason)
    expect(button(view, 'save').element.disabled).toBe(false)
    respond(api, carried, 'PUT')
    respond(api, { ...reopened, current_version: 4, applied_version: 4, reference_revision: null, projection: withEight })
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(body(api, 'PUT')).toEqual([{ ...command, reason: carried.reason, preview_token: previewToken }])
    expect(view.get('[data-filing-saved] a').attributes('href')).toBe(`${filing}/revisions/4`)

    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(button(view, 'preview').element.disabled).toBe(true)
  })

  it.each([
    { name: 'empty', revision: { ...amended, after_inputs: [] } },
    { name: 'from another edition', revision: {
      ...amended, basis: { ...closedBasis, edition: { country_code: 'NL', year: 2026, version: 'test-v2' } },
    } },
  ])('requires an edit in a reopened draft when prior inputs are $name', async ({ revision }) => {
    respond(api, { ...emptyDraft, current_version: 3, reference_revision: revision } satisfies Workspace)
    respond(`${api}/revisions/3`, revision)
    const { view } = await open()
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(view.find('[data-filing-carried-inputs]').exists()).toBe(false)
    expect(button(view, 'preview').element.disabled).toBe(true)
  })

  it('preserves amount, source and reason on a competing save and requires a new preview against the current version', async () => {
    respond(api, revised)
    const { view } = await open()
    await button(view, 'edit').trigger('click')
    await flushPromises()
    const row = editRow(view)
    await row.get('[data-filing-field="amount"] input').setValue('8.00')
    await row.get('[data-filing-field="source_reference"] input').setValue(eight.source_reference)
    await row.get('[data-filing-field="note"] textarea').setValue(eight.note)
    respond(`${api}/preview`, previewResponse(closedBasis, 'revise', 2, closedBasis, amended), 'POST')
    await submitPreview(view)
    const diff = view.get('[data-filing-change="investment_deduction"]')
    expect(diff.get('[data-filing-before]').text()).toContain('Schedule p. 3')
    expect(diff.get('[data-filing-after]').text()).toContain('Schedule p. 4')
    expect(diff.get('[data-filing-after] code').text()).toBe('8.00')
    expect(view.get('[data-filing-proposed-basis]').text()).toContain(firstBook.id)
    await view.get('[data-filing-field="reason"] textarea').setValue(amended.reason)
    respond(api, { detail: { code: 'version_conflict', current_basis: closedBasis, current_version: 3, issues: [] } }, 'PUT', 409)
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(view.get('[data-filing-current-version]').text()).toBe('Current filing revision: 3')
    expect(view.find('[data-filing-preview]').exists()).toBe(false)
    expect(row.get<HTMLInputElement>('[data-filing-field="amount"] input').element.value).toBe('8.00')

    respond(api, { ...revised, current_version: 3, applied_version: 3 })
    await button(view, 'reload').trigger('click')
    await flushPromises()
    expect(view.get('[data-filing-reloaded]').text()).toContain('Filing revision 3')
    expect(row.get<HTMLInputElement>('[data-filing-field="source_reference"] input').element.value).toBe('Schedule p. 4')
    expect(row.get('.current-input').text()).toContain('Schedule p. 3')
    respond(`${api}/preview`, previewResponse(closedBasis, 'revise', 3, closedBasis, amended), 'POST')
    await submitPreview(view)
    expect(view.get<HTMLTextAreaElement>('[data-filing-field="reason"] textarea').element.value).toBe(amended.reason)
    expect(body(`${api}/preview`, 'POST').at(-1)).toMatchObject({ expected_version: 3, edits: [{ row_id: unknown.id, decision: eight }] })

    const final = { ...amended, version: 4, previous_version: 3 }
    respond(api, final, 'PUT')
    respond(api, { ...revised, current_version: 4, applied_version: 4, projection: withEight })
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(body(api, 'PUT').at(-1)).toMatchObject({ expected_version: 3, preview_token: previewToken })
    expect(view.get('[data-filing-saved]').text()).toContain('Filing revision 4')
    expect(view.get('[data-filing-row="investment_deduction"]').text()).toContain('8.00')
    expect(view.get('[data-filing-total="book_profit"]').get('code').text()).toBe('88.00')
    expect(fetchMock.mock.calls.every(([url]) => String(url).startsWith(api))).toBe(true)
  })

  it('shows pending review on a reclosed book and can explicitly re-attest the same €8 input', async () => {
    respond(api, pendingReview)
    const { view, router, i18n } = await open()
    expect(view.get('[data-filing-state]').attributes('data-filing-state')).toBe('pending_basis_review')
    expect(view.get('[data-filing-total="book_profit"]').get('code').text()).toBe('78.00')
    expect(view.get('[data-filing-row="investment_deduction"]').text()).toContain('Unknown')
    expect(view.get('[data-filing-reference] [data-filing-book-version="1"]').attributes('href')).toBe(`${reports}/2026/book-versions/1`)
    expect(view.find('[data-filing-previous-closed]').exists()).toBe(false)
    expect(view.get('[data-filing-book-history]').attributes('href')).toBe(`${reports}/2026/book-versions`)
    respond(`${api}/revisions/3`, amended)
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(editRow(view).get<HTMLInputElement>('[data-filing-field="amount"] input').element.value).toBe('8.00')

    const reviewed = { ...amended, version: 4, previous_version: 3, basis: newBasis, before_inputs: amended.after_inputs,
      previous_basis: closedBasis, changes: [], reason: 'Reviewed new accounting basis' }
    respond(`${api}/preview`, previewResponse(newBasis, 'revise', 3, closedBasis, reviewed), 'POST')
    await submitPreview(view)
    expect(body(`${api}/preview`, 'POST')).toEqual([{
      mode: 'revise', expected_version: 3, expected_basis: newBasis.basis_version, edits: [],
    }])
    expect(view.get('[data-filing-previous-basis]').text()).toContain(firstBook.id)
    expect(view.get('[data-filing-proposed-basis]').text()).toContain(secondBook.id)
    expect(view.find('[data-filing-previous-closed]').exists()).toBe(false)
    expect(view.get('[data-filing-preview] [data-filing-input="investment_deduction"] code').text()).toBe('8.00')
    await view.get('[data-filing-field="reason"] textarea').setValue(reviewed.reason)
    respond(api, reviewed, 'PUT')
    respond(api, { ...pendingReview, state: 'revised', current_version: 4, applied_version: 4, reference_revision: null,
      projection: { ...withEight, totals: { ...withEight.totals, book_profit: '78.00', indicative_fiscal_profit: '70.00' } } })
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(view.get('[data-filing-state]').attributes('data-filing-state')).toBe('revised')

    respond(`${api}/revisions/3`, amended)
    await router.push(`${filing}/revisions/3`)
    await flushPromises()
    expect(view.get('[data-filing-reason]').text()).toBe(amended.reason)
    expect(view.get('[data-filing-actor]').text()).toBe(amended.actor_id)
    expect(view.get('time').attributes('datetime')).toBe(amended.saved_at)
    expect(view.get('[data-filing-saved-basis]').text()).toContain(firstBook.id)
    expect(view.find('[data-filing-previous-closed]').exists()).toBe(false)
    expect(view.get('[data-filing-total="book_profit"]').get('code').text()).toBe('88.00')
    const historic = view.get('[data-filing-row="investment_deduction"]')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(historic.get('.filing-label').text()).toBe('Investeringsaftrek')
    expect(historic.get('.explanation').text()).toBe(zh.incomeTax.rows.investment_deduction)
    expect(view.get('[data-filing-before] code').text()).toBe('5.00')
    expect(view.get('[data-filing-after] code').text()).toBe('8.00')
  })

  it('uses the reopened €9 draft for re-attestation and keeps the closed €8 inputs on their original basis', async () => {
    const nine = { ...eight, amount: '9.00', source_reference: 'Reopened draft schedule' }
    const withNine: S['FilingProjection'] = {
      ...withNewBook,
      rows: [{ ...withEight.rows[0]!, amount: '9.00', known_amount: '9.00', signed_effect: '-9.00', decision: nine,
        source_references: [nine.source_reference] }, ...otherRows],
      totals: { ...withNewBook.totals, indicative_fiscal_profit: '69.00', known_adjustments: '-9.00' },
    }
    const draft: Detail = {
      ...amended, mode: 'draft', version: 4, previous_version: 3, basis: openBasis, previous_basis: closedBasis,
      reason: 'Update the reopened draft', before_inputs: amended.after_inputs, after_inputs: [{ ...investment, decision: nine }],
      changes: [{ row_id: investment.row_id, before: eight, after: nine }], worksheet, projection: withNine,
    }
    const pending: Workspace = { ...pendingReview, current_version: 4, reference_revision: draft, previous_closed_revision: amended }
    const reviewed: Detail = {
      ...draft, mode: 'revise', version: 5, previous_version: 4, basis: newBasis, previous_basis: openBasis,
      reason: 'Re-attest the draft on book version 2', previous_closed_revision: amended,
      before_inputs: draft.after_inputs, changes: [], worksheet: savedBook,
    }
    const closedReference = '[data-filing-previous-closed]'
    const oldInput = `[data-filing-previous-closed-input="${investment.row_id}"]`
    respond(api, pending)
    respond(`${api}/revisions/3`, amended)
    const { view, i18n } = await open()
    const closed = view.get(closedReference)
    expect(closed.get('h2').text()).toBe(en.incomeTax.filing.previousClosed)
    expect(closed.get('[data-filing-previous-closed-revision]').attributes('href')).toBe(`${filing}/revisions/3`)
    expect(closed.get('[data-filing-book-version="1"]').attributes('href')).toBe(`${reports}/2026/book-versions/1`)
    expect(closed.text()).toContain(firstBook.id)
    expect(closed.text()).toContain('NL · 2026 · nl-2026-v1')
    expect(closed.get(oldInput).get('code').text()).toBe('8.00')
    expect(closed.get(oldInput).text()).toContain(eight.source_reference)
    expect(view.get('[data-filing-reference] h2').text()).toBe(en.incomeTax.filing.latestDraft)
    expect(view.get('[data-filing-reference] a').attributes('href')).toBe(`${filing}/revisions/4`)
    expect(view.find('[data-filing-reference] [data-filing-book-version]').exists()).toBe(false)

    respond(`${api}/revisions/4`, draft)
    await button(view, 'edit').trigger('click')
    await flushPromises()
    expect(editRow(view).get<HTMLInputElement>('[data-filing-field="amount"] input').element.value).toBe('9.00')
    expect(editRow(view).get<HTMLInputElement>('[data-filing-field="source_reference"] input').element.value).toBe(nine.source_reference)
    respond(`${api}/preview`, previewResponse(newBasis, 'revise', 4, openBasis, reviewed), 'POST')
    respond(`${api}/revisions/3`, amended)
    await submitPreview(view)
    const preview = view.get('[data-filing-preview]')
    expect(body(`${api}/preview`, 'POST')).toEqual([{
      mode: 'revise', expected_version: 4, expected_basis: newBasis.basis_version, edits: [],
    }])
    expect(preview.get(closedReference).get(oldInput).get('code').text()).toBe('8.00')
    expect(preview.get('[data-filing-previous-basis] a').attributes('href')).toBe(`${filing}/revisions/4`)
    expect(preview.get('[data-filing-previous-basis]').text()).toContain(en.incomeTax.filing.openBook)
    expect(preview.get('[data-filing-proposed-basis]').text()).toContain(secondBook.id)
    expect(preview.get(`[data-filing-input="${investment.row_id}"] code`).text()).toBe('9.00')
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(preview.get(closedReference).get('h4').text()).toBe(zh.incomeTax.filing.previousClosed)
    expect(preview.get('[data-filing-previous-basis] h4').text()).toBe(zh.incomeTax.filing.precedingDraftBasis)
    expect(preview.get(oldInput).get('strong').text()).toBe(unknown.label)

    await view.get('[data-filing-field="reason"] textarea').setValue(reviewed.reason)
    respond(api, reviewed, 'PUT')
    respond(api, { ...pending, state: 'revised', current_version: 5, applied_version: 5, reference_revision: null,
      previous_closed_revision: null, projection: withNine })
    await view.get('.save-form').trigger('submit')
    await flushPromises()
    expect(body(api, 'PUT').at(-1)).toMatchObject({ expected_version: 4, preview_token: previewToken, edits: [] })
    expect(view.find(closedReference).exists()).toBe(false)
    respond(`${api}/revisions/5`, reviewed)
    respond(`${api}/revisions/3`, amended)
    await view.get('[data-filing-saved] a').trigger('click')
    await flushPromises()
    const record = view.get('[data-filing-version="5"]')
    expect(record.get(closedReference).text()).toContain(firstBook.id)
    expect(record.get(closedReference).get(oldInput).get('code').text()).toBe('8.00')
    expect(record.get(`a[href="${filing}/revisions/4"]`).element.closest('dd')?.previousElementSibling?.textContent)
      .toBe(zh.incomeTax.filing.precedingDraft)
    expect(record.get('[data-filing-previous-basis]').text()).toContain(zh.incomeTax.filing.openBook)
    expect(record.get('[data-filing-saved-basis]').text()).toContain(secondBook.id)
    expect(view.get('[data-filing-audit] details:first-of-type code').text()).toBe('9.00')
    expect(view.get(`[data-filing-audit] [data-filing-input="${investment.row_id}"] code`).text()).toBe('9.00')

    respond(`${api}/revisions/3`, amended)
    await record.get('[data-filing-previous-closed-revision]').trigger('click')
    await flushPromises()
    expect(view.get('[data-filing-version="3"] [data-filing-saved-basis]').text()).toContain(firstBook.id)
    expect(view.get('[data-filing-after] code').text()).toBe('8.00')
    expect(view.find(closedReference).exists()).toBe(false)
  })

  it('retains the closed basis and links when its saved inputs cannot be loaded inline', async () => {
    respond(api, { ...pendingReview, current_version: 4, reference_revision: { ...draftFive, version: 4 },
      previous_closed_revision: amended } satisfies Workspace)
    respond(`${api}/revisions/3`, { detail: 'Unavailable' }, 'GET', 503)
    const { view } = await open()
    const closed = view.get('[data-filing-previous-closed]')
    expect(closed.get('[role="status"]').text()).toBe(en.incomeTax.filing.error.previousClosedInputsFailed)
    expect(closed.get('[data-filing-previous-closed-revision]').attributes('href')).toBe(`${filing}/revisions/3`)
    expect(closed.get('[data-filing-book-version="1"]').attributes('href')).toBe(`${reports}/2026/book-versions/1`)
    expect(closed.text()).toContain(firstBook.id)
    expect(button(view, 'edit').element.disabled).toBe(false)
  })

  it('keeps entered values visible when a conflict reload changes to an unsupported country and keeps history reachable', async () => {
    respond(api, revised)
    const { view, i18n, router } = await open()
    await button(view, 'edit').trigger('click')
    await flushPromises()
    await editRow(view).get('[data-filing-field="amount"] input').setValue('17.00')
    const unsupportedBasis = { ...openBasis, edition: null, basis_version: '5'.repeat(64) }
    const unavailableProjection: S['FilingProjection'] = {
      rows: [], checks: [], totals: { book_profit: '88.00', known_adjustments: '0.00', indicative_fiscal_profit: null,
        complete_fiscal_profit: null, unknown_row_ids: [] },
    }
    respond(`${api}/preview`, { detail: { code: 'basis_conflict', current_basis: unsupportedBasis, current_version: 2, issues: [] } }, 'POST', 409)
    await submitPreview(view)
    expect(view.get('[data-filing-error]').text()).toContain('The filing basis changed.')
    respond(api, {
      ...revised, basis: unsupportedBasis, state: 'unavailable', applied_version: null, reference_revision: firstClosed,
      worksheet: withBook(unsupportedCountry), projection: unavailableProjection,
    } satisfies Workspace)
    await button(view, 'reload').trigger('click')
    await flushPromises()
    expect(view.get('[data-filing-retained]').text()).toContain('17.00')
    expect(view.get('[data-filing-availability]').text()).toBe('There is no published filing worksheet for BE.')
    expect(view.find('[data-filing-action="preview"]').exists()).toBe(false)
    expect(view.get('[data-filing-reference] [data-filing-book-version="1"]').attributes('href')).toBe(`${reports}/2026/book-versions/1`)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get('[data-filing-availability]').text()).toBe('BE 暂无已发布的申报工作表。')

    respond(`${api}/revisions`, { book_year: revised.basis.book_year, current_version: 2, versions: [firstClosed, draftFive] })
    await router.push(`${filing}/revisions`)
    await flushPromises()
    expect(view.get('[data-filing-version="2"] a').attributes('href')).toBe(`${filing}/revisions/2`)
    expect(view.get('[data-filing-timeline]').text()).toContain('NL · 2026 · nl-2026-v1')
  })

  it('distinguishes an unsupported year, an empty timeline and an unavailable revision', async () => {
    const nextYear = withBook(unavailableYear)
    const nextYearApi = api.replace('2026', '2027')
    respond(nextYearApi, {
      ...emptyDraft, basis: { ...openBasis, book_year: nextYear.balance_sheet.book_year, edition: null }, state: 'unavailable',
      worksheet: nextYear, projection: { ...openProjection, rows: [], checks: [] },
    } satisfies Workspace)
    const { view, i18n, router } = await open(filing.replace('2026', '2027'))
    expect(view.get('[data-filing-state]').attributes('data-filing-state')).toBe('unavailable')
    expect(view.get('[data-filing-availability]').text()).toContain('There is no published filing worksheet for NL in 2027.')
    expect(view.get('[data-filing-availability] a').attributes('href')).toBe(filing)
    expect(view.find('[data-filing-action="edit"]').exists()).toBe(false)
    i18n.global.locale.value = 'zh'
    await nextTick()
    expect(view.get('[data-filing-availability]').text()).toContain('NL 暂无 2027 年的申报工作表。')
    respond(`${nextYearApi}/revisions`, { book_year: nextYear.balance_sheet.book_year, current_version: 0, versions: [] })
    await router.push(`${filing.replace('2026', '2027')}/revisions`)
    await flushPromises()
    expect(view.get('[data-filing-empty-history]').text()).toBe(zh.incomeTax.filing.emptyHistory)
    respond(`${nextYearApi}/revisions/404`, {}, 'GET', 404)
    await router.push(`${filing.replace('2026', '2027')}/revisions/404`)
    await flushPromises()
    expect(view.get('[role="alert"]').text()).toContain(zh.incomeTax.filing.error.missing)
  })
})
