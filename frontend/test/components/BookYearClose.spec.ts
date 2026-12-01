import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import type { components } from '../../src/api/schema'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'
import BookYearClose from '../../src/views/reports/BookYearClose.vue'
import IncomeTaxWorksheet from '../../src/views/reports/IncomeTaxWorksheet.vue'
import { bankAccountId, bankEntryId, bankImportId, carriedBook, withBook } from '../fixtures/bookBalance'
import { expense } from '../fixtures/incomeTax'
import { blockedPreview, emptyHistory, fixedAssetEvidence, history, manualMovementId, newerVersion, readyPreview, savedVersion, worksheet } from '../fixtures/bookYearClose'

type S = components['schemas']
const report = '/reports/income-tax'
const preview = `${report}/2026/pre-close`
const versions = `${report}/2026/book-versions`
const api = '/api/v1/book-years/2026'
const worksheetApi = '/api/v1/reports/income-tax/2026'
const placeholder = { render: () => null }
const fetchMock = vi.fn<typeof fetch>()
let wrapper: VueWrapper | undefined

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

function pending(url: string) {
  let release!: (response: Response) => void
  const response = new Promise<Response>(resolve => { release = resolve })
  fetchMock.mockImplementationOnce(async input => {
    expect(input).toBe(url)
    return response
  })
  return (body: unknown, status = 200) => release(reply(body, status))
}

async function open(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { name: 'report-income-tax', path: report, component: IncomeTaxWorksheet },
      { name: 'report-income-tax-filing', path: `${report}/:year/filing`, component: placeholder },
      { name: 'report-book-year-preview', path: `${report}/:year/pre-close`, component: BookYearClose },
      { name: 'report-book-year-versions', path: `${report}/:year/book-versions`, component: BookYearClose },
      { name: 'report-book-year-version', path: `${report}/:year/book-versions/:version`, component: BookYearClose },
      { name: 'fixed-asset-register', path: '/fixed-assets', component: placeholder },
      { name: 'bank-ledger', path: '/bank-ledger', component: placeholder },
      { name: 'bank-imports', path: '/bank-ledger/imports', component: placeholder },
      { name: 'bank-import-preview', path: '/bank-ledger/imports/:id', component: placeholder },
      { name: 'expense-edit', path: '/expenses/:id/edit', component: placeholder },
      { name: 'invoice-edit', path: '/invoices/:id/edit', component: placeholder },
      { name: 'external-sales-detail', path: '/external-sales/:id', component: placeholder },
    ],
  })
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  await router.push(path)
  const view = mount(RouterView, { attachTo: document.body, global: { plugins: [router, i18n] } })
  wrapper = view
  await flushPromises()
  return { view, router, i18n }
}

beforeEach(() => {
  fetchMock.mockReset().mockRejectedValue(new Error('Unexpected request'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('annual book pre-close checks', () => {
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
    expect(view.get(`a[href="${report}?year=2026"]`).text()).toBe('Annual income tax worksheet')
    expect(view.get('[data-close-status="ready"]').text()).toBe('Ready to close')
    expect(view.get('[aria-labelledby="close-blocker-heading"]').text()).toContain('No blockers found.')
    const notice = view.get('[data-close-issue="optional_business_link_missing"][data-severity="notice"]')
    expect(notice.text()).toContain('Classified Mollie payout')
    expect(notice.text()).toContain('118.00')
    expect(notice.get('a').attributes('href')).toBe(`/bank-ledger?entry=${bankEntryId}&account=${bankAccountId}`)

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
    const blocker = view.get('[data-close-issue="closing_balance_difference"][data-severity="blocker"]')
    expect(blocker.text()).toContain('1.00')
    expect(blocker.get('a').attributes('href')).toBe(`${report}?year=2026#book-total-difference-closing`)
    const opening = view.get('[data-coverage-position="opening"]')
    expect(opening.get('[data-coverage-amount="signed_balance"]').text()).toBe('-17.00')
    expect(opening.get('[data-coverage-amount="asset_amount"]').text()).toBe('0.00')
    expect(opening.get('[data-coverage-amount="overdraft_amount"]').text()).toBe('17.00')
    expect(view.get('[data-coverage-position="closing"] [data-coverage-amount="signed_balance"]').text()).toBe('—')
    respond(worksheetApi, blockedPreview.worksheet)
    await blocker.get('a').trigger('click')
    await flushPromises()
    expect(document.activeElement?.id).toBe('book-total-difference-closing')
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
      source: { kind: 'book_row', id: 'trade_creditors' }, resolution: { kind: 'book_amount', year: 2026, row_id: 'trade_creditors', position: 'closing' },
    }, {
      code: 'profit_loss_input_needs_review', severity: 'blocker', year: 2026,
      source: { kind: 'income_tax_row', id: 'purchases' }, resolution: { kind: 'income_tax_row', year: 2026, row_id: 'purchases' },
    }]
    respond(`${api}/preview`, { ...blockedPreview, issues })
    const { view } = await open(preview)
    const target = (issue: string) => view.get(`[data-close-issue="${issue}"] a`).attributes('href')
    expect(target('bank_coverage_gap')).toBe(`/bank-ledger?account=${bankAccountId}`)
    expect(target('import_needed_for_books')).toBe(`/bank-ledger/imports/${bankImportId}`)
    expect(target('asset_use_missing')).toBe(`/fixed-assets?asset=${fixedAsset}&year=2026`)
    expect(target('book_input_needs_review')).toBe(`${report}?year=2026#book-row-trade_creditors-closing`)
    expect(target('profit_loss_input_needs_review')).toBe(`${report}?year=2026#income-tax-row-purchases`)
  })

  it('explains a preceding open-year blocker and opens that year’s pre-close checks', async () => {
    const balanceSheet = carriedBook(true)
    const predecessor = readyPreview.book_year
    const preview2027: S['BookYearPreview'] = {
      ...readyPreview, book_year: balanceSheet.book_year, ready: false,
      earliest_close_at: '2028-01-01T00:00:00+01:00', coverage: [],
      worksheet: withBook({ ...worksheet, year: 2027 }, balanceSheet),
      issues: [{
        code: 'predecessor_not_closed', severity: 'blocker', year: 2027,
        source: { kind: 'book_year', id: predecessor.id, reference: '2026', position: 'opening' },
        resolution: { kind: 'book_year', year: 2026, resource_id: predecessor.id },
      }],
    }
    respond('/api/v1/book-years/2027/preview', preview2027)
    const { view, router, i18n } = await open(`${report}/2027/pre-close`)
    const blocker = view.get('[data-close-issue="predecessor_not_closed"][data-severity="blocker"]')
    expect(view.get('[data-close-status="blocked"]').exists()).toBe(true)
    expect(blocker.get('strong').text()).toBe('Close the preceding book year before closing this year.')
    expect(blocker.text()).toContain('Book year · 2026')
    const reconciliation = view.get('[aria-labelledby="close-balance-heading"]')
    expect(reconciliation.text()).toContain('Provisional amounts from the preceding open year.')
    const link = blocker.get('a')
    expect(link.attributes('href')).toBe(preview)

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
      ...readyPreview, book_year: bookYear, coverage: [], issues: [],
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
