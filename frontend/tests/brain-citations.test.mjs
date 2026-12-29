import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/lib/brainCitations.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
})
const { answerParts, locateCitation } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'))

const doc = { kind: 'original', revision: 'v1', body: '🌊段落\r\n段落。' }
const cite = { ...doc, citation_index: 1, start: 5, end: 7, quote: '段落' }

test('only a number in this answer can become a citation button', () => {
  const parts = answerParts('<a href="x">[99]</a> [1][0][01] [1]', [cite])
  assert.deepEqual(parts.filter(p => p.cite).map(p => p.cite), [cite, cite])
  assert.equal(parts.map(p => p.text).join(''), '<a href="x"></a> [1] [1]')
  assert.ok(answerParts('[1]').every(p => !p.cite))
})

test('code point offsets pick the correct copy after emoji and CRLF', () => {
  assert.deepEqual(locateCitation(cite, doc), { before: '🌊段落\r\n', quote: '段落', after: '。' })
})

test('stale, deleted, mismatched and incomplete sources never get highlighted', () => {
  assert.match(locateCitation(cite, null).error, /已刪除/)
  assert.match(locateCitation(cite, { ...doc, revision: 'v2' }).error, /過期/)
  assert.match(locateCitation(cite, { ...doc, kind: 'summary' }).error, /過期/)
  for (const bad of [{ start: -1 }, { end: 100 }, { start: undefined }, { quote: '錯誤' }]) {
    assert.match(locateCitation({ ...cite, ...bad }, doc).error, /找不到/)
  }
})
