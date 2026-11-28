/**
 * Item covers come through this server (GET /api/items/{id}/cover, app/cover_proxy.py),
 * never straight from the host they were saved from. Bilibili's image host refuses a
 * foreign Referer (403) and GitHub's repository cards rate-limit a wall that asks for
 * many at once (429); the browser logged each of those as an error. The server answers
 * 200 with the image or 204 when there is none, so a missing cover is not an error.
 *
 * The route needs the Authorization header, which an <img src> cannot send, so covers
 * are fetched here and shown as object URLs. Results are shared between the cards, rows
 * and the reader showing the same item, and only a few are fetched at a time.
 */

/** What the server said about one cover. */
export type CoverAnswer =
  | { kind: 'image'; blob: Blob }
  | { kind: 'none'; retryAfter: number | null }

export type CoverResult =
  | { kind: 'image'; url: string }
  | { kind: 'none'; retryAfter: number | null }

export type CoverFetcher = (itemId: number | string) => Promise<CoverAnswer>

/** Fetches in flight at once; the server limits each host on its own as well. */
export const COVER_PARALLEL = 4
/** Object URLs kept; the oldest unused ones are released past this. */
export const COVER_KEEP = 300

/** Milliseconds before asking again for a cover the server could not give yet, or null. */
export function coverRetryMs(result: CoverResult, attempt: number): number | null {
  if (result.kind !== 'none' || result.retryAfter == null || attempt >= 2) return null
  return Math.min(Math.max(result.retryAfter, 2), 120) * 1000
}

export function createCoverCache(
  fetcher: CoverFetcher,
  toUrl: (blob: Blob) => string = (blob) => URL.createObjectURL(blob),
  release: (url: string) => void = (url) => URL.revokeObjectURL(url),
  parallel = COVER_PARALLEL,
  keep = COVER_KEEP,
) {
  const images = new Map<string, string>() // key -> object URL, oldest first
  const pending = new Map<string, Promise<CoverResult>>()
  const queue: Array<() => void> = []
  let running = 0

  function next() {
    while (running < parallel && queue.length) {
      running++
      queue.shift()!()
    }
  }

  function limited<T>(task: () => Promise<T>): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      queue.push(() => {
        task()
          .then(resolve, reject)
          .finally(() => {
            running--
            next()
          })
      })
      next()
    })
  }

  function remember(key: string, url: string) {
    images.set(key, url)
    while (images.size > keep) {
      const [oldest, old] = images.entries().next().value as [string, string]
      images.delete(oldest)
      release(old)
    }
  }

  /** The cover of one item; `cover` is its saved address, so a changed cover is fetched anew. */
  function load(itemId: number | string, cover: string): Promise<CoverResult> {
    const key = `${itemId}\n${cover}`
    const known = images.get(key)
    if (known) {
      images.delete(key)
      images.set(key, known) // most recently used last
      return Promise.resolve({ kind: 'image', url: known })
    }
    const inFlight = pending.get(key)
    if (inFlight) return inFlight
    const job = limited(() => fetcher(itemId))
      .then((answer): CoverResult => {
        if (answer.kind !== 'image') return answer
        const url = toUrl(answer.blob)
        remember(key, url)
        return { kind: 'image', url }
      })
      .catch((): CoverResult => ({ kind: 'none', retryAfter: null }))
      .finally(() => pending.delete(key))
    pending.set(key, job)
    return job
  }

  function clear() {
    for (const url of images.values()) release(url)
    images.clear()
  }

  return { load, clear, size: () => images.size }
}
