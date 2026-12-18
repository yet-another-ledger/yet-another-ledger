import type { LocationQuery, RouteLocationRaw, Router } from 'vue-router'

const groupPattern = /^(?:eligibility|classification(?:-[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12})?|book_inputs|balances|coverage|opening|assets|funding|vat|filing|optional_links|blocker|notice)$/i

function validYear(year: unknown): year is string {
  return typeof year === 'string' && /^\d{4}$/.test(year) && +year >= 2000 && +year <= 2100
}

function validGroup(group: unknown): group is string {
  return typeof group === 'string' && groupPattern.test(group)
}

// A preceding-year visit can only return to later years. The flat trail has at
// most one group per supported year, so each return can remove its first item.
function closeAncestors(year: string, value: unknown): string | undefined {
  if (typeof value !== 'string' || value.length > 5700) return
  let previousYear = +year
  for (const entry of value.split(',')) {
    const [nextYear, group, extra] = entry.split(':')
    if (extra !== undefined || !validYear(nextYear) || +nextYear <= previousYear || !validGroup(group)) return
    previousYear = +nextYear
  }
  return value
}

export function bookCloseReturnQuery(query: LocationQuery) {
  const year = query.return_close_year
  const group = query.return_close_group
  if (!validYear(year) || !validGroup(group)) return
  return {
    return_close_year: year, return_close_group: group,
    return_close_ancestors: closeAncestors(year, query.return_close_ancestors),
  }
}

export function bookCloseDrilldownQuery(year: number, group: string, query: LocationQuery) {
  const parent = bookCloseReturnQuery(query)
  const ancestors = parent && +parent.return_close_year > year
    ? [`${parent.return_close_year}:${parent.return_close_group}`, parent.return_close_ancestors].filter(Boolean).join(',')
    : undefined
  return { return_close_year: String(year), return_close_group: group, return_close_ancestors: ancestors }
}

export function bookCloseGroupAnchor(key: string) {
  return `close-${key}-heading`
}

export function bookCloseReturn(query: LocationQuery): RouteLocationRaw | undefined {
  const origin = bookCloseReturnQuery(query)
  if (!origin) return
  const [parent, ...ancestors] = origin.return_close_ancestors?.split(',') ?? []
  const [year, group] = parent?.split(':') ?? []
  return {
    name: 'report-book-year-preview', params: { year: origin.return_close_year },
    query: parent ? {
      return_close_year: year, return_close_group: group,
      return_close_ancestors: ancestors.length ? ancestors.join(',') : undefined,
    } : undefined,
    hash: `#${bookCloseGroupAnchor(origin.return_close_group)}`,
  }
}

// Save focus on the preview history entry itself. During a pop that entry has
// already been left, so writing here would modify a different history entry.
export function rememberBookCloseOrigin(router: Router, from: string, year: number, query: LocationQuery) {
  const origin = bookCloseReturnQuery(query)
  const history = router.options.history
  if (origin?.return_close_year === String(year) && history.location === from) {
    history.replace(from, { bookCloseYear: year, bookCloseGroup: origin.return_close_group })
  }
}

export function bookCloseHistoryHash(router: Router, year: number) {
  const { bookCloseYear, bookCloseGroup } = router.options.history.state
  if (bookCloseYear === year && validGroup(bookCloseGroup)) return `#${bookCloseGroupAnchor(bookCloseGroup)}`
}
