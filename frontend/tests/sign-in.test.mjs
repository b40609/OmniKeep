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

const { openWithKey } = await load('../src/lib/signIn.ts')
const api = await load('../src/lib/api.ts')
globalThis.window ??= new EventTarget()

function deferred() {
  let resolve, reject
  const promise = new Promise((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}
const tick = () => new Promise((done) => setTimeout(done, 0))

test('the list is asked for before the counts have answered', async () => {
  const counts = deferred()
  const lists = deferred()
  const asked = []
  const opening = openWithKey(
    () => { asked.push('counts'); return counts.promise },
    () => { asked.push('lists'); return lists.promise },
    () => asked.push('accepted'),
  )
  await tick()
  assert.deepEqual(asked, ['counts', 'lists'])
  counts.resolve({ total: 3 })
  lists.resolve()
  await opening
})

test('the app is let in as soon as the key is accepted, with the list still loading', async () => {
  const counts = deferred()
  const lists = deferred()
  let accepted = null
  let opened = false
  const opening = openWithKey(() => counts.promise, () => lists.promise, (value) => { accepted = value }).then(() => { opened = true })

  counts.resolve({ total: 3 })
  await tick()
  assert.deepEqual(accepted, { total: 3 })
  assert.equal(opened, false)

  lists.resolve()
  await opening
  assert.equal(opened, true)
})

test('a wrong key is refused once, lets nothing in, and the list failing with it is not a second error', async () => {
  const unhandled = []
  const note = (reason) => unhandled.push(reason)
  process.on('unhandledRejection', note)
  try {
    let accepted = false
    await assert.rejects(
      openWithKey(
        () => Promise.reject(new Error('Invalid API key')),
        () => Promise.reject(new Error('Invalid API key')),
        () => { accepted = true },
      ),
      /Invalid API key/,
    )
    await tick()
    assert.equal(accepted, false)
    assert.deepEqual(unhandled, [])
  } finally {
    process.off('unhandledRejection', note)
  }
})

test('components asking for the service status at the same moment share one request', async () => {
  api.setApiKey('synthetic-session-a')
  const answer = deferred()
  let calls = 0
  globalThis.fetch = (url) => {
    calls++
    assert.equal(url, '/api/settings/status')
    return answer.promise
  }
  const banner = api.getServiceStatus()
  const wizard = api.getServiceStatus()
  answer.resolve(new Response('{"needs_setup":false}'))
  assert.deepEqual(await banner, { needs_setup: false })
  assert.deepEqual(await wizard, { needs_setup: false })
  assert.equal(calls, 1)

  // The answer is not kept: the next poll asks the server again.
  globalThis.fetch = async () => { calls++; return new Response('{"needs_setup":true}') }
  assert.deepEqual(await api.getServiceStatus(), { needs_setup: true })
  assert.equal(calls, 2)
})

test('a failed status request is not shared with whoever asks next', async () => {
  api.setApiKey('synthetic-session-a')
  globalThis.fetch = async () => new Response('{"detail":"down"}', { status: 503 })
  await assert.rejects(api.getServiceStatus(), /down/)
  globalThis.fetch = async () => new Response('{"needs_setup":false}')
  assert.deepEqual(await api.getServiceStatus(), { needs_setup: false })
})

test('signing in waits for the list but not for the session hint', async () => {
  const app = await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')
  const login = app.slice(app.indexOf('async function login('), app.indexOf('async function signInWithCode'))
  assert.match(login, /await openWithKey\(getStats, \(\) => Promise\.all\(\[items\.loadCategories\(\), items\.loadItems\(\)\]\)/)
  assert.match(login, /void maybeShowSessionHint\(\)/)
  assert.doesNotMatch(login, /await maybeShowSessionHint\(\)/)
  // The spinner gives way once the key is accepted, not once everything after it has finished.
  assert.match(app, /v-if="isCheckingAuth && !signedIn"/)
})
