import type { BankEntry, BankReviewList } from '../../src/api/bank'

export function worklistSnapshot(entries: BankEntry[]): BankReviewList {
  return {
    items: entries.map(entry => ({
      ...entry, classification: 'UNCLASSIFIED', classification_version: 0,
      link_status: 'unlinked', link_version: 0, reasons: [],
      batch_classifiable: true, batch_version: 'a'.repeat(64),
      direction: entry.amount.startsWith('-') ? 'outflow' : 'inflow',
    })),
    counts: { all: entries.length, unclassified: entries.length, high_confidence: 0,
      needs_review: 0, deferred: 0, classified: 0 },
    batch_scope_version: 'b'.repeat(64), batch_eligible_count: entries.length,
    total: entries.length, signed_total: '0.00', ledger_count: entries.length,
    unknown_booking_dates_excluded: 0, page: 1, page_size: 25,
  }
}

/** Adapt existing modal and form tests to the separate worklist read. */
export function withBankWorklist(fetch: typeof globalThis.fetch): typeof globalThis.fetch {
  let entries: BankEntry[] = []
  return async (input, init) => {
    const url = String(input)
    if (url.startsWith('/api/v1/bank/review/')) {
      return new Response(JSON.stringify({ detail: 'BANK_ENTRY_NOT_FOUND' }), { status: 404 })
    }
    if (url.startsWith('/api/v1/bank/review?')) {
      return new Response(JSON.stringify(worklistSnapshot(entries)))
    }
    const result = await fetch(input, init)
    if (url === '/api/v1/bank/entries?include_entries=false' && result.ok) {
      entries = (await result.clone().json()).entries
    }
    return result
  }
}


// Legacy decision tests exercise edits and conflict reads inside the drawer slot.
// The worklist tests drive the teleported drawer with its own focus trap.
export const inlineBankDrawer = {
  props: ['show'],
  emits: ['afterLeave'],
  watch: {
    show(this: { show: boolean; $emit: (event: string) => void }) {
      if (!this.show) this.$emit('afterLeave')
    },
  },
  template: '<div v-if="show"><slot /></div>',
}
