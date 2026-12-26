import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

async function load(path) {
  const source = await readFile(new URL(`../src/${path}`, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  })
  return import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
}
const read = (path) => readFile(new URL(`../src/${path}`, import.meta.url), 'utf8')

const { MCP_ENABLED_KEY, MCP_ACCESS_NOTICE, turnsMcpOn } = await load('lib/mcpAccess.ts')
const off = { value: false, env_available: false }
const on = { value: true, env_available: false }

test('turning external AI (MCP) on asks for confirmation first', () => {
  assert.equal(MCP_ENABLED_KEY, 'MCP_ENABLED')
  assert.equal(turnsMcpOn(off, { MCP_ENABLED: true }, []), true)
})

test('turning it off, keeping it on, or unrelated changes never ask', () => {
  assert.equal(turnsMcpOn(on, { MCP_ENABLED: false }, []), false)
  assert.equal(turnsMcpOn(on, { MCP_ENABLED: true }, []), false)
  assert.equal(turnsMcpOn(off, { MCP_ENABLED: false }, []), false)
  assert.equal(turnsMcpOn(off, { BACKUP_KEEP: 3 }, []), false)
  assert.equal(turnsMcpOn(undefined, { MCP_ENABLED: true }, []), false)
})

test('resetting to .env asks only when .env enables MCP', () => {
  assert.equal(turnsMcpOn({ value: false, env_available: true, env_value: true }, {}, ['MCP_ENABLED']), true)
  assert.equal(turnsMcpOn({ value: false, env_available: true, env_value: false }, {}, ['MCP_ENABLED']), false)
  assert.equal(turnsMcpOn(off, {}, ['MCP_ENABLED']), false)
})

test('settings page renders plain disclosure and confirmation before enabling MCP', async () => {
  assert.equal(
    MCP_ACCESS_NOTICE,
    '打開後，連上的外部 AI 可以讀到你全部的收藏，包含要登入才看得到的頁面。',
  )
  const settingsText = await read('lib/settingsText.ts')
  assert.match(settingsText, /MCP_ENABLED/)
  assert.match(settingsText, /打開後，連上的外部 AI 可以讀到你全部的收藏，包含要登入才看得到的頁面。/)

  const general = await read('components/settings/GeneralSection.vue')
  assert.match(general, /<FieldRow field-key="MCP_ENABLED" auto \/>/)
  assert.doesNotMatch(general, /MCP_ALLOW_PRIVATE/)

  const form = await read('composables/useSettingsForm.ts')
  assert.match(form, /turnsMcpOn\(byKey\.value\.get\(MCP_ENABLED_KEY\), values, reset\)/)
  assert.match(form, /mcpEnablePending\.value = \{ values, reset \}\s+return false/)

  const page = await read('components/settings/SettingsPage.vue')
  assert.match(page, /:open="!!form\.mcpEnablePending\.value"/)
  assert.match(page, /@confirm="form\.confirmMcpEnable"/)
  assert.match(page, /form\.cancelMcpEnable\(\)/)
})
