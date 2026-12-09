/**
 * The requests signing in starts with, asked together instead of one after another.
 *
 * `counts` checks the key: it rejects when the key is wrong. `accepted` runs as soon as it
 * answers, with the lists still on their way, so the app can show with its list loading.
 * Resolves once the lists are in as well.
 */
export async function openWithKey<Counts>(
  counts: () => Promise<Counts>,
  lists: () => Promise<unknown>,
  accepted: (counts: Counts) => void,
): Promise<void> {
  const checking = counts()
  const loading = lists()
  // A wrong key fails both; the caller hears of it once, from `counts`.
  loading.catch(() => {})
  accepted(await checking)
  await loading
}
