import type { components } from '../../src/api/schema'

export const closedBookConflict = {
  detail: {
    code: 'BOOK_YEAR_CLOSED',
    affected_years: [2025, 2026],
    resolution: { kind: 'reopen_book_year', year: 2027 },
  },
} satisfies components['schemas']['ClosedBookYearConflictResponse']
