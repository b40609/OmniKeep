import type { BrainCitation, BrainSource } from './api'

// Model output is text. Never turn its HTML, links or arbitrary bracketed numbers into controls.
export function answerParts(text: string, citations: BrainCitation[] = []) {
  const known = new Map(citations.map((cite) => [String(cite.citation_index), cite]))
  return text.split(/(\[\d+\])/g).map((part) => {
    const marker = /^\[(\d+)\]$/.exec(part)
    const cite = marker ? known.get(marker[1]!) : undefined
    return { text: marker && !cite ? '（引用不存在）' : part, cite }
  })
}

export function locateCitation(cite: BrainCitation, source: BrainSource | null) {
  if (!source) return { error: '這則收藏已刪除或不存在，無法核對舊回答。' }
  if (source.kind !== cite.kind || source.revision !== cite.revision) {
    return { error: '收藏內容已更新，這則回答可能已過期。請重新提問。' }
  }
  // Python offsets count Unicode code points, including emoji, not JS UTF-16 units.
  const chars = Array.from(source.body)
  const { start, end, quote } = cite
  if (!quote || !Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end > chars.length ||
      chars.slice(start, end).join('') !== quote) {
    return { error: '找不到當時引用的段落，請重新提問。' }
  }
  return { before: chars.slice(0, start).join(''), quote, after: chars.slice(end).join('') }
}
