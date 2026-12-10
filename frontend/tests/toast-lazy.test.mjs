import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

test('lazy toast proxy keeps vue-sonner out of static entry imports and mounts Toaster on demand', async () => {
  const toastSrc = await readFile(new URL('../src/lib/toast.ts', import.meta.url), 'utf8')
  // Only type-only import + dynamic import('vue-sonner'), never a static value import.
  assert.doesNotMatch(toastSrc, /^import\s+(?!type\b)[^\n]*from\s+['"]vue-sonner['"]/m)
  assert.match(toastSrc, /import\(\s*['"]vue-sonner['"]\s*\)/)
  assert.match(toastSrc, /toasterNeeded\.value\s*=\s*true/)
  assert.match(toastSrc, /markToasterMounted/)

  const appSrc = await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(appSrc, /from\s+['"]vue-sonner['"]/)
  assert.match(appSrc, /const\s+Toaster\s*=\s*defineAsyncComponent\([\s\S]*?Toaster\.vue/)
  assert.match(appSrc, /<Toaster\s+v-if="toasterNeeded"/)
})

test('first-screen modals and virtual list are lazy-loaded via defineAsyncComponent', async () => {
  const appSrc = await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')
  for (const modal of ['AddDialog', 'DeckDialog', 'SetupWizard', 'DailyDeckDialog']) {
    assert.match(appSrc, new RegExp(`const\\s+${modal}\\s*=\\s*defineAsyncComponent`))
  }
  const listSrc = await readFile(new URL('../src/components/items/ItemList.vue', import.meta.url), 'utf8')
  assert.doesNotMatch(listSrc, /from\s+['"]virtua\/vue['"]/)
  assert.match(listSrc, /const\s+ItemVirtualList\s*=\s*defineAsyncComponent/)
})
