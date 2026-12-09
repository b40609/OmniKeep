/**
 * Run `task` when the browser has nothing more pressing to do. Safari has no
 * requestIdleCallback: there it runs after `wait` ms instead.
 */
export function whenIdle(task: () => void, wait = 1500): void {
  if (typeof requestIdleCallback === 'function') requestIdleCallback(() => task(), { timeout: wait * 2 })
  else setTimeout(task, wait)
}
