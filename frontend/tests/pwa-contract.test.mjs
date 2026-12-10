import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

// 2026-11-17: the built worker routed navigations to a precached index.html that was no longer precached,
// so it threw on start and never installed. Guard the config, and the build when one is present.
test('the worker config does not fall back to a page it does not precache', async () => {
  const cfg = await readFile(new URL('../vite.config.ts', import.meta.url), 'utf8')
  assert.match(cfg, /navigateFallback:\s*null/)
  assert.doesNotMatch(cfg, /globPatterns:[^\n]*index\.html/)
})

test('a built worker only binds navigations to precached pages', async (t) => {
  let sw
  try { sw = await readFile(new URL('../../static/dist/sw.js', import.meta.url), 'utf8') } catch { t.skip('no build here'); return }
  for (const m of sw.matchAll(/createHandlerBoundToURL\("([^"]+)"\)/g)) {
    assert.match(sw, new RegExp(`url:"${m[1].replace('.', '\.')}"`), `${m[1]} is routed to but not precached`)
  }
})

function splitTopLevelCommas(str) {
  const parts = []
  let start = 0
  let parenDepth = 0
  let bracketDepth = 0
  for (let i = 0; i < str.length; i++) {
    const ch = str[i]
    if (ch === '"' || ch === "'") {
      const q = ch
      i++
      while (i < str.length && str[i] !== q) {
        if (str[i] === '\\') i++
        i++
      }
      continue
    }
    if (ch === '(') parenDepth++
    else if (ch === ')' && parenDepth > 0) parenDepth--
    else if (ch === '[') bracketDepth++
    else if (ch === ']' && bracketDepth > 0) bracketDepth--
    else if (ch === ',' && parenDepth === 0 && bracketDepth === 0) {
      parts.push(str.slice(start, i).trim())
      start = i + 1
    }
  }
  parts.push(str.slice(start).trim())
  return parts.filter(Boolean)
}

function parseHtmlTagAttrs(tag) {
  const attrs = new Map()
  const inner = tag.replace(/^<\w+\s*|\s*\/?>$/g, '')
  const attrRe = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g
  for (const m of inner.matchAll(attrRe)) {
    const key = m[1].toLowerCase()
    const val = m[2] ?? m[3] ?? m[4] ?? ''
    if (!attrs.has(key)) attrs.set(key, val)
  }
  return attrs
}

function extractTopLevelRuleBodies(css, exactSelector) {
  const noComments = css.replace(/\/\*[\s\S]*?\*\//g, '')
  const bodies = []
  let i = 0
  let headerStart = 0
  while (i < noComments.length) {
    const ch = noComments[i]
    if (ch === '"' || ch === "'") {
      const q = ch
      i++
      while (i < noComments.length && noComments[i] !== q) {
        if (noComments[i] === '\\') i++
        i++
      }
      i++
      continue
    }
    if (ch === ';') {
      headerStart = i + 1
      i++
      continue
    }
    if (ch === '{') {
      const header = noComments.slice(headerStart, i).trim()
      const bodyStart = i + 1
      let depth = 1
      i++
      while (i < noComments.length && depth > 0) {
        const c = noComments[i]
        if (c === '"' || c === "'") {
          const q = c
          i++
          while (i < noComments.length && noComments[i] !== q) {
            if (noComments[i] === '\\') i++
            i++
          }
        } else if (c === '{') {
          depth++
        } else if (c === '}') {
          depth--
        }
        i++
      }
      const body = noComments.slice(bodyStart, i - 1)
      if (!header.startsWith('@')) {
        const selectors = splitTopLevelCommas(header)
        if (selectors.includes(exactSelector)) bodies.push(body)
      }
      headerStart = i
      continue
    }
    i++
  }
  return bodies
}

test('iOS standalone PWA pushes top chrome past the system status-bar blur veil', async () => {
  const html = (await readFile(new URL('../index.html', import.meta.url), 'utf8')).replace(/<!--[\s\S]*?-->/g, '')
  const statusBarMetas = [...html.matchAll(/<meta\b[^>]*>/gi)]
    .map((m) => parseHtmlTagAttrs(m[0]))
    .filter((attrs) => (attrs.get('name') ?? '').toLowerCase() === 'apple-mobile-web-app-status-bar-style')
  assert.equal(statusBarMetas.length, 1, 'expected exactly one active apple-mobile-web-app-status-bar-style meta tag')
  assert.equal((statusBarMetas[0].get('content') ?? '').toLowerCase(), 'default')
  const css = await readFile(new URL('../src/assets/main.css', import.meta.url), 'utf8')
  assert.match(css, /@supports\s*\(-webkit-touch-callout:\s*none\)/)
  assert.match(css, /@media\s*\(display-mode:\s*standalone\)/)
  assert.match(css, /--safe-top:\s*calc\(max\(0px,\s*env\(safe-area-inset-top\)\)\s*\+\s*18px\)/)
})

test('mobile scroll panes avoid iOS WebKit scroll-freeze traps', async () => {
  const wallCss = await readFile(new URL('../src/assets/wall.css', import.meta.url), 'utf8')
  assert.doesNotMatch(wallCss, /content-visibility:\s*auto/)
  const mainCss = await readFile(new URL('../src/assets/main.css', import.meta.url), 'utf8')
  const scrollBodies = extractTopLevelRuleBodies(mainCss, '.mobile-scroll')
  assert.ok(scrollBodies.length > 0, 'top-level .mobile-scroll rule block must exist in main.css')
  const hasAllProps = scrollBodies.some(
    (body) =>
      /-webkit-overflow-scrolling\s*:\s*touch/.test(body) &&
      /overscroll-behavior\s*:\s*contain/.test(body) &&
      /touch-action\s*:\s*pan-y/.test(body),
  )
  assert.equal(hasAllProps, true, '.mobile-scroll must declare touch scrolling, contain overscroll, and pan-y')
})
