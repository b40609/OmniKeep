import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

async function load(path) {
  const source = await readFile(new URL(path, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  })
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
}

const covers = await load('../src/lib/coverCache.ts')
const api = await load('../src/lib/api.ts')
globalThis.window = new EventTarget()

function deferred() {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

const blob = (text = 'img') => new Blob([text], { type: 'image/jpeg' })

test('a cover asked for by several frames is fetched once and kept', async () => {
  let calls = 0
  const urls = []
  const cache = covers.createCoverCache(async () => { calls++; return { kind: 'image', blob: blob() } },
    () => { const url = `blob:${urls.length}`; urls.push(url); return url }, () => {})
  const [a, b] = await Promise.all([cache.load(1, 'https://x/a.jpg'), cache.load(1, 'https://x/a.jpg')])
  const c = await cache.load(1, 'https://x/a.jpg')
  assert.deepEqual(a, { kind: 'image', url: 'blob:0' })
  assert.deepEqual(b, a)
  assert.deepEqual(c, a)
  assert.equal(calls, 1)
  // A changed cover address is fetched anew.
  await cache.load(1, 'https://x/new.jpg')
  assert.equal(calls, 2)
})

test('only a few covers are fetched at once', async () => {
  const gates = []
  let now = 0
  let peak = 0
  const cache = covers.createCoverCache(async () => {
    now++
    peak = Math.max(peak, now)
    const gate = deferred()
    gates.push(gate)
    await gate.promise
    now--
    return { kind: 'image', blob: blob() }
  }, () => 'blob:x', () => {}, 2)
  const all = Promise.all([1, 2, 3, 4, 5].map((id) => cache.load(id, `https://x/${id}.jpg`)))
  for (let i = 0; i < 5; i++) {
    while (gates.length <= i) await new Promise((r) => setTimeout(r, 0))
    gates[i].resolve()
  }
  await all
  assert.equal(peak, 2)
})

test('the oldest object URLs are released past the limit', async () => {
  const released = []
  let n = 0
  const cache = covers.createCoverCache(async () => ({ kind: 'image', blob: blob() }),
    () => `blob:${n++}`, (url) => released.push(url), 4, 2)
  for (const id of [1, 2, 3]) await cache.load(id, `https://x/${id}.jpg`)
  assert.deepEqual(released, ['blob:0'])
  assert.equal(cache.size(), 2)
})

test('no cover and failed fetches are not cached as images and never throw', async () => {
  let calls = 0
  const cache = covers.createCoverCache(async () => {
    calls++
    if (calls === 1) throw new Error('offline')
    return { kind: 'none', retryAfter: 30 }
  }, () => 'blob:x', () => {})
  assert.deepEqual(await cache.load(7, 'https://x/7.jpg'), { kind: 'none', retryAfter: null })
  assert.deepEqual(await cache.load(7, 'https://x/7.jpg'), { kind: 'none', retryAfter: 30 })
  assert.equal(calls, 2)
})

test('a cover the server could not get yet is asked again twice, within bounds', () => {
  const later = { kind: 'none', retryAfter: 30 }
  assert.equal(covers.coverRetryMs(later, 0), 30_000)
  assert.equal(covers.coverRetryMs(later, 1), 30_000)
  assert.equal(covers.coverRetryMs(later, 2), null)
  assert.equal(covers.coverRetryMs({ kind: 'none', retryAfter: 0 }, 0), 2_000)
  assert.equal(covers.coverRetryMs({ kind: 'none', retryAfter: 9_999 }, 0), 120_000)
  assert.equal(covers.coverRetryMs({ kind: 'none', retryAfter: null }, 0), null)
  assert.equal(covers.coverRetryMs({ kind: 'image', url: 'blob:x' }, 0), null)
})

test('fetchItemCover sends the key, reads 200 as an image and 204 as none', async () => {
  api.setApiKey('synthetic-session-cover')
  const seen = []
  globalThis.fetch = async (url, init) => {
    seen.push([url, init.headers.Authorization])
    if (url.includes('/1/')) return new Response('img', { status: 200, headers: { 'content-type': 'image/jpeg' } })
    if (url.includes('/2/')) return new Response(null, { status: 204, headers: { 'Retry-After': '30' } })
    return new Response(null, { status: 204 })
  }
  const image = await api.fetchItemCover(1)
  assert.equal(image.kind, 'image')
  assert.equal(await image.blob.text(), 'img')
  assert.deepEqual(await api.fetchItemCover(2), { kind: 'none', retryAfter: 30 })
  assert.deepEqual(await api.fetchItemCover(3), { kind: 'none', retryAfter: null })
  assert.deepEqual(seen.map(([url]) => url), ['/api/items/1/cover', '/api/items/2/cover', '/api/items/3/cover'])
  assert.ok(seen.every(([, auth]) => auth === 'Bearer synthetic-session-cover'))
})

test('fetchItemCover without a session asks nothing', async () => {
  api.setApiKey('')
  globalThis.fetch = async () => { throw new Error('must not fetch') }
  assert.deepEqual(await api.fetchItemCover(1), { kind: 'none', retryAfter: null })
})

test('covers never load straight from the saved address', async () => {
  const component = await readFile(new URL('../src/components/items/ItemCover.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(component, /:src="src"/)
  assert.match(component, /:src="imageUrl"/)
  assert.match(component, /referrerpolicy="no-referrer"/)
  assert.match(component, /loading="lazy"/)
  assert.match(component, /createCoverCache\(fetchItemCover\)/)
})
