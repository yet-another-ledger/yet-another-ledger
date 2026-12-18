export function activateOnKey(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  const action = event.currentTarget as HTMLElement
  if (!event.repeat && action.getAttribute('aria-disabled') !== 'true') action.click()
}
