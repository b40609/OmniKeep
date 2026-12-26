import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createRenderer, h, nextTick, reactive, ref } from 'vue'

const moduleUrl = (code) => `data:text/javascript;base64,${Buffer.from(code).toString('base64')}`
const transpile = (source) => ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText

const setupSource = transpile(await readFile(new URL('../src/lib/setup.ts', import.meta.url), 'utf8'))
const extraBodySource = transpile(await readFile(new URL('../src/lib/extraBody.ts', import.meta.url), 'utf8'))
const settingsTextSource = transpile(await readFile(new URL('../src/lib/settingsText.ts', import.meta.url), 'utf8'))

const CARDS = [
  {
    id: 'flm', label: 'FreeLLMAPI', kind: 'openai', base_url: 'https://flm.example/v1', model: 'm-flm',
    models: ['m-flm'], key_mode: 'none', key_url: '', editable_url: false, cost: '免費', limits: '免註冊',
    notes: '', no_signup: true, min_interval: 3, max_concurrency: 1, caps: { json_mode: true }, verified: '2026-12-01',
  },
  {
    id: 'kilo', label: 'Kilo Gateway', kind: 'openai', base_url: 'https://kilo.example/v1', model: 'm-kilo',
    models: ['m-kilo'], key_mode: 'none', key_url: '', editable_url: false, cost: '免費', limits: '免註冊',
    notes: '', no_signup: true, min_interval: 3, max_concurrency: 1, caps: { json_mode: true }, verified: '2026-12-01',
  },
  {
    id: 'gemini', label: 'Google Gemini', kind: 'gemini', base_url: '', model: 'gemini-2.5-flash',
    models: ['gemini-2.5-flash'], key_mode: 'required', key_url: 'https://aistudio.google.com/apikey',
    editable_url: false, cost: '免費層', limits: '', notes: '', no_signup: false,
    min_interval: 1, max_concurrency: 2, caps: { json_mode: true, video: true }, verified: '2026-12-01',
  },
]

const renderer = createRenderer({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setText() {}, setComment() {}, setElementText() {},
  patchProp() {}, parentNode: () => null, nextSibling: () => null,
})

let modCounter = 0

async function loadAiConnections() {
  const raw = await readFile(new URL('../src/components/settings/AiConnections.vue', import.meta.url), 'utf8')
  let outputText = transpile(compileScript(parse(raw).descriptor, { id: 'AiConnections.vue' }).content)
  const parsed = ts.createSourceFile('c.js', outputText, ts.ScriptTarget.ES2022, true)
  for (const statement of parsed.statements) {
    if (!ts.isImportDeclaration(statement)) continue
    const specifier = statement.moduleSpecifier.text
    let url
    if (specifier === 'vue') url = import.meta.resolve('vue')
    else if (specifier === '@/lib/setup') url = moduleUrl(setupSource)
    else if (specifier === '@/lib/extraBody') url = moduleUrl(extraBodySource)
    else if (specifier === '@/lib/settingsText') url = moduleUrl(settingsTextSource)
    else {
      const mocks = []
      if (statement.importClause?.name) mocks.push('export default {}')
      const bindings = statement.importClause?.namedBindings
      const names = bindings && ts.isNamedImports(bindings)
        ? bindings.elements.map((b) => (b.propertyName || b.name).text)
        : []
      for (const name of names) {
        let value = '{}'
        if (specifier.endsWith('/api')) value = `(...args) => globalThis.__aiSettings.api.${name}(...args)`
        else if (name === 'useUiStore') value = '() => globalThis.__aiSettings.ui'
        else if (name === 'useSettingsForm') value = '() => globalThis.__aiSettings.form'
        else if (name === 'toast') value = '({ success() {}, error: (...a) => globalThis.__aiSettings.errors.push(a) })'
        mocks.push(`export const ${name} = ${value}`)
      }
      url = moduleUrl(mocks.join('\n'))
    }
    outputText = outputText.replace(statement.moduleSpecifier.getText(parsed), JSON.stringify(url))
  }
  return (await import(moduleUrl(`${outputText}\n// ai-conn ${++modCounter}`))).default
}

const settle = async () => {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function makeCtx(connections = []) {
  const overview = {
    connections,
    slots: [{ id: 'analysis', label: '分析', help: '', entries: [] }],
    legacy_active: false,
    needs_setup: connections.length === 0,
  }
  const calls = { testDraft: [], create: [], update: [], testConn: [] }
  const ctx = {
    calls,
    errors: [],
    ui: reactive({ settingsCard: '', settingsVersion: 0 }),
    form: { extraDirty: ref(false) },
    api: {
      getAiCatalog: async () => ({
        verified: '2026-12-01',
        cards: CARDS,
        groups: [],
        recommended: [{ card: 'gemini', why: 'a' }, { card: 'flm', why: 'b' }],
      }),
      getAiConnections: async () => overview,
      testAiDraft: async (draft) => {
        calls.testDraft.push(draft)
        return { ok: true, status: 200, message: 'ok', detail: '' }
      },
      createAiConnection: async (input) => {
        calls.create.push(input)
        return overview
      },
      updateAiConnection: async (id, input) => {
        calls.update.push({ id, input })
        return overview
      },
      testAiConnection: async (id, draft) => {
        calls.testConn.push({ id, draft })
        return { ok: true, status: 200, message: 'ok', detail: '' }
      },
      deleteAiConnection: async () => overview,
      saveAiSlots: async () => overview,
      startOpenRouterOAuth: async () => ({ auth_url: '', state: '' }),
    },
  }
  globalThis.__aiSettings = ctx
  return ctx
}

async function mountAiConnections() {
  const Component = await loadAiConnections()
  let state
  const Wrapper = {
    setup() {
      const inner = Component.setup({}, { expose: () => {}, emit: () => {}, slots: {}, attrs: {} })
      state = inner
      return () => h('div')
    },
  }
  const app = renderer.createApp(Wrapper)
  app.mount({})
  await settle()
  return { state, unmount: () => app.unmount() }
}

test('設定 › AI requires per-card consent for new no_signup cards before testing or saving', async () => {
  const ctx = makeCtx([])
  const view = await mountAiConnections()
  try {
    const s = view.state
    s.startNew(CARDS[0]) // flm (no_signup)
    await nextTick()

    assert.equal(s.editor.value.cloudConsent, false)
    assert.ok(s.editorProblem.value, 'problem must block test/save before consent is checked')

    // Trying to test or save before consenting sends nothing
    await s.testEditor()
    await s.saveEditor()
    assert.equal(ctx.calls.testDraft.length, 0)
    assert.equal(ctx.calls.create.length, 0)

    // Checking consent unlocks test and save and passes cloud_consent: true
    s.editor.value.cloudConsent = true
    await nextTick()
    assert.equal(s.editorProblem.value, null)

    await s.testEditor()
    assert.equal(ctx.calls.testDraft.length, 1)
    assert.equal(ctx.calls.testDraft[0].cloud_consent, true)

    await s.saveEditor()
    assert.equal(ctx.calls.create.length, 1)
    assert.equal(ctx.calls.create[0].cloud_consent, true)

    // Switching to another no_signup card resets consent to false
    s.startNew(CARDS[1]) // kilo
    await nextTick()
    assert.equal(s.editor.value.cloudConsent, false)
    assert.ok(s.editorProblem.value)
  } finally {
    view.unmount()
  }
})

test('設定 › AI allows editing and testing an already-saved no_signup connection without re-consent', async () => {
  const savedConn = {
    id: 7, card: 'flm', kind: 'openai', label: 'Existing FLM', base_url: 'https://flm.example/v1',
    model: 'm-flm', key_configured: false, key_hint: '', key_undecryptable: false,
    caps: { json_mode: true }, min_interval: 3, max_concurrency: 1, effective_interval: 3,
    origin: '', enabled: true, used_in: ['analysis'], status: null, updated_at: '2026-12-01',
  }
  const ctx = makeCtx([savedConn])
  const view = await mountAiConnections()
  try {
    const s = view.state
    s.startEdit(savedConn)
    await nextTick()

    assert.equal(s.editorProblem.value, null)
    await s.testEditor()
    assert.equal(ctx.calls.testConn.length, 1)
    s.editor.value.baseUrl = 'https://changed.example/v1'
    assert.ok(s.editorProblem.value)
    await s.testEditor()
    assert.equal(ctx.calls.testConn.length, 1)
    s.editor.value.cloudConsent = true
    s.editor.value.baseUrl = 'https://another.example/v1'
    assert.equal(s.editor.value.cloudConsent, false)
    s.editor.value.baseUrl = savedConn.base_url

    await s.saveEditor()
    assert.equal(ctx.calls.update.length, 1)
  } finally {
    view.unmount()
  }
})

test('AiConnectionEditor template renders explicit third-party consent checkbox using shared notice', async () => {
  const source = await readFile(new URL('../src/components/settings/AiConnectionEditor.vue', import.meta.url), 'utf8')
  assert.match(source, /requiresConsent\(form\.baseUrl, form\.savedUrl\)/)
  assert.match(source, /v-model="form\.cloudConsent"/)
  assert.match(source, /noSignupConsentNotice\(card\.label, 'settings'\)/)
  const setup = await import(moduleUrl(setupSource))
  const notice = setup.noSignupConsentNotice('FreeLLMAPI', 'settings')
  assert.match(notice, /第三方 FreeLLMAPI/)
  assert.match(notice, /訓練/)
})
