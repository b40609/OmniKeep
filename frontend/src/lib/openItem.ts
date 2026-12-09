/**
 * Opening an item asks for two things at once: the item, and what is related to it (相關收藏 and
 * 關聯圖, which take the server a vector search each). The item is shown when it arrives; what
 * is related is added whenever it follows.
 *
 * `still` says whether the reader is still on this item: nothing is shown or added once it is
 * not. Rejects when the item cannot be loaded. If only what is related cannot, the item stays
 * as shown and `add` is never called.
 */
export async function openItem<Item, Related>(
  item: () => Promise<Item>,
  related: () => Promise<Related>,
  still: () => boolean,
  show: (item: Item) => void,
  add: (related: Related) => void,
): Promise<void> {
  const loading = item()
  const asked = (async () => ({ more: await related() }))().catch(() => null)
  const full = await loading
  if (!still()) return
  show(full)
  const answer = await asked
  if (answer && still()) add(answer.more)
}
