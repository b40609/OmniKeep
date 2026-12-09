// Reads the requests in a TypeScript source given on stdin (frontend/src/lib/api.ts) with the
// TypeScript parser, for tests/test_api_contract.py. Usage: node read_api_calls.mjs <frontend dir>
// Prints {"calls": [{"method": "GET", "paths": ["/api/items/*"]}], "unread": ["request(base)"]}.
//
// A request is a call of `request` or `fetch` outside of `request` itself. Its address must be a
// string or template literal starting with /api/, or a call of a function in the same file that
// returns only such literals; its method must be written in the options object of the call. A
// call this cannot read goes to "unread" instead of being guessed at.
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'

let ts
try {
  ts = createRequire(join(process.argv[2], 'package.json'))('typescript')
} catch {
  process.stderr.write('typescript is not installed: npm ci in frontend/, or set NODE_PATH to a node_modules that has it\n')
  process.exit(3)
}
const source = ts.createSourceFile('api.ts', readFileSync(0, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TS)

const functions = new Map()
for (const statement of source.statements) {
  if (ts.isFunctionDeclaration(statement) && statement.name) functions.set(statement.name.text, statement)
}

function literal(node) {
  return ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) ? node.text : null
}

// What `return` gives in a function, not counting the functions inside it.
function returned(body) {
  const found = []
  const visit = (node) => {
    if (ts.isReturnStatement(node)) found.push(node.expression)
    else if (!ts.isFunctionLike(node)) ts.forEachChild(node, visit)
  }
  ts.forEachChild(body, visit)
  return found
}

// The paths an address can stand for: `*` for a `${…}` that fills a whole segment, both names for
// one that picks between two, nothing for one in the query string or glued to a segment. Null when
// the address is not written out.
function paths(node, seen = new Set()) {
  while (ts.isParenthesizedExpression(node)) node = node.expression
  const text = literal(node)
  if (text !== null) return text.startsWith('/api/') ? [text] : null
  if (ts.isTemplateExpression(node)) {
    if (!node.head.text.startsWith('/api/')) return null
    let out = [node.head.text]
    for (const span of node.templateSpans) {
      const before = out[0]
      let fill = ['*']
      if (!before.endsWith('/') || before.includes('?')) fill = ['']
      else if (ts.isConditionalExpression(span.expression)) {
        const names = [literal(span.expression.whenTrue), literal(span.expression.whenFalse)]
        if (names.every((name) => name !== null && /^[\w-]+$/.test(name))) fill = names
      }
      out = out.flatMap((path) => fill.map((name) => path + name + span.literal.text))
    }
    return out
  }
  if (ts.isCallExpression(node) && ts.isIdentifier(node.expression)) {
    const helper = functions.get(node.expression.text)
    if (!helper?.body || seen.has(helper)) return null
    const all = returned(helper.body).map((expression) => (expression ? paths(expression, new Set([...seen, helper])) : null))
    return all.length && all.every(Boolean) ? all.flat() : null
  }
  return null
}

function method(options) {
  if (options === undefined || (ts.isIdentifier(options) && options.text === 'undefined')) return 'GET'
  if (!ts.isObjectLiteralExpression(options)) return null
  let written = 'GET'
  for (const property of options.properties) {
    if (ts.isSpreadAssignment(property) || (property.name && ts.isComputedPropertyName(property.name))) return null
    const name = property.name && (ts.isIdentifier(property.name) || ts.isStringLiteral(property.name)) ? property.name.text : null
    if (name !== 'method') continue
    const value = ts.isPropertyAssignment(property) ? literal(property.initializer) : null
    if (value === null) return null
    written = value.toUpperCase()
  }
  return written
}

const own = functions.get('request')
const calls = []
const unread = []
const visit = (node) => {
  if (node === own) return // request itself, and the fetch it makes for every call
  if (ts.isCallExpression(node)) {
    const callee = node.expression
    const name = ts.isIdentifier(callee) ? callee.text
      : ts.isPropertyAccessExpression(callee) && ts.isIdentifier(callee.expression) && ['window', 'globalThis', 'self'].includes(callee.expression.text) ? callee.name.text
        : null
    if (name === 'request' || name === 'fetch') {
      const [address, options] = node.arguments
      const found = address ? paths(address) : null
      const how = method(options)
      if (found && how) calls.push({ method: how, paths: found })
      else unread.push(node.getText(source).replace(/\s+/g, ' ').slice(0, 120))
    }
  }
  ts.forEachChild(node, visit)
}
visit(source)
process.stdout.write(JSON.stringify({ calls, unread }))
