import type { RouteLocationNormalizedLoaded, Router } from 'vue-router'

export function fundingSourceRouteChanged(
  current: RouteLocationNormalizedLoaded | undefined,
  previous: RouteLocationNormalizedLoaded | undefined,
) {
  return !!current && current !== previous && !!current.query.funding_year &&
    (current.fullPath === previous?.fullPath || current.query.funding_year !== previous?.query.funding_year)
}

export function fundingSourceTrigger(router: Router | undefined, route: RouteLocationNormalizedLoaded | undefined) {
  const element = document.activeElement
  if (router && route && element instanceof HTMLAnchorElement && element.hasAttribute('data-funding-source-link')
    && element.getAttribute('href') === router.resolve(route.fullPath).href) return element
  return null
}
