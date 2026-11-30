import type { components } from '../../src/api/schema'

type Bank = components['schemas']
const actorId = '87000000-0000-4000-8000-000000000003'
export const entryId = '87000000-0000-4000-8000-000000000001'
export const payment = {
  kind: 'PAYMENT', id: '87000000-0000-4000-8000-000000000004', number: 'INV-2026-041',
  label: 'Sample buyer', date: '2026-01-12', amount: '120.000', currency: 'EUR', comparable_amount: '120.000',
} satisfies Bank['BankBusinessLinkTarget']
export const invoice = {
  ...payment, kind: 'INVOICE', id: '87000000-0000-4000-8000-000000000002', date: '2026-01-02',
} satisfies Bank['BankBusinessLinkTarget']
export const secondInvoice = {
  ...invoice, id: '87000000-0000-4000-8000-000000000005', number: 'INV-2026-088',
  label: 'Trade customer', amount: '38.00', comparable_amount: '38.00',
} satisfies Bank['BankBusinessLinkTarget']

export const empty = {
  entry_id: entryId, bank_amount: '118.000', currency: 'EUR', version: 0, candidates: [], confirmed: null, history: [],
} satisfies Bank['BankBusinessLinksRead']
export const suggestions = {
  ...empty, candidates: [
    { ...invoice, match_sources: ['DESCRIPTION'] },
    { ...payment, match_sources: ['DESCRIPTION', 'REFERENCE'] },
  ],
} satisfies Bank['BankBusinessLinksRead']
const link = {
  targets: [{ target: payment, allocated_amount: null }],
  bank_amount: '118.000', business_amount: '120.000', difference: '-2.000',
} satisfies Bank['BankBusinessLinkRead']
const initialConfirmation = {
  version: 1, action: 'CONFIRM', reason: 'Matched the January settlement',
  actor_id: actorId, changed_at: '2026-01-14T08:30:00Z', link,
} satisfies Bank['BankBusinessLinkRevisionRead']
export const difference = {
  ...suggestions, version: 1, confirmed: link, history: [initialConfirmation],
} satisfies Bank['BankBusinessLinksRead']

export const removed = {
  ...suggestions, version: 2, confirmed: null, history: [initialConfirmation, {
    version: 2, action: 'REMOVE', reason: 'Settlement reference belongs to another transfer',
    actor_id: actorId, changed_at: '2026-01-14T08:35:00Z', link,
  }],
} satisfies Bank['BankBusinessLinksRead']
export const stale = {
  detail: { code: 'BANK_BUSINESS_LINK_VERSION_CONFLICT', current_version: 2 },
} satisfies Bank['BankBusinessLinkConflictResponse']
