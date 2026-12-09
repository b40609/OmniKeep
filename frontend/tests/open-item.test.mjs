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

const { openItem } = await load('../src/lib/openItem.ts')
const api = await load('../src/lib/api.ts')
globalThis.window ??= new EventTarget()

function deferred() {
  let resolve, reject
  const promise = new Promise((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
const tick = () => new Promise((done) => setTimeout(done, 0))

function opening(still = () => true) {
  const item = deferred(), related = deferred()
  const seen = []
  const done = openItem(
    () => { seen.push('asked item'); return item.promise },
    () => { seen.push('asked related'); return related.promise },
    still,
    (full) => seen.push(`show ${full}`),
    (more) => seen.push(`add ${more}`),
  )
  return { item, related, seen, done }
}

test('the item and what is related are asked for together, and the item is shown without waiting', async () => {
  const { item, related, seen, done } = opening()
  assert.deepEqual(seen, ['asked item', 'asked related'])
  item.resolve('article')
  await tick()
  assert.deepEqual(seen.slice(2), ['show article'])
  related.resolve('neighbours')
  await done
  assert.deepEqual(seen.slice(2), ['show article', 'add neighbours'])
})

test('what is related is held until the item is shown when it arrives first', async () => {
  const { item, related, seen, done } = opening()
  related.resolve('neighbours')
  await tick()
  assert.deepEqual(seen.slice(2), [])
  item.resolve('article')
  await done
  assert.deepEqual(seen.slice(2), ['show article', 'add neighbours'])
})

test('an item whose related part fails is shown all the same', async () => {
  const { item, related, seen, done } = opening()
  related.reject(new Error('search is down'))
  item.resolve('article')
  await done
  assert.deepEqual(seen.slice(2), ['show article'])
})

test('a related part that cannot even be asked for does not stop the item', async () => {
  const seen = []
  await openItem(async () => 'article', () => { throw new Error('no such call') }, () => true,
    (full) => seen.push(`show ${full}`), (more) => seen.push(`add ${more}`))
  assert.deepEqual(seen, ['show article'])
})

test('an item that cannot be loaded is an error, and nothing is added to what was there', async () => {
  const { item, related, seen, done } = opening()
  related.resolve('neighbours')
  item.reject(new Error('offline'))
  await assert.rejects(done, /offline/)
  await tick()
  assert.deepEqual(seen.slice(2), [])
})

test('nothing is shown or added once the reader has moved on', async () => {
  let on = true
  const first = opening(() => on)
  on = false
  first.item.resolve('article')
  first.related.resolve('neighbours')
  await first.done
  assert.deepEqual(first.seen.slice(2), [])

  on = true
  const second = opening(() => on)
  second.item.resolve('article')
  await tick()
  on = false   // left between the item and what is related to it
  second.related.resolve('neighbours')
  await second.done
  assert.deepEqual(second.seen.slice(2), ['show article'])
})

test('the reader asks for the item without its related part, and for that part on its own', async () => {
  api.setApiKey('synthetic-session-a')
  const asked = []
  globalThis.fetch = async (url) => { asked.push(url); return new Response('{}') }
  await api.getItem(7)
  await api.getItemRelated(7)
  assert.deepEqual(asked, ['/api/items/7?related=false', '/api/items/7/related'])
})
