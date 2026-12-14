// Offline assertions against an explicitly selected plugin build; never silently test repo index.js.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

assert.ok(process.env.XCAPI_TEST_GATEWAY, 'Set XCAPI_TEST_GATEWAY to the plugin root, gateway directory, or index.js under test')
const selected = path.resolve(process.env.XCAPI_TEST_GATEWAY)
const entry = selected.endsWith('.js') ? selected : path.join(selected, path.basename(selected) === 'gateway' ? '../index.js' : 'index.js')
assert.ok(fs.statSync(entry).isFile(), `plugin entry missing: ${entry}`)
const { apply, sanitizeEscalationArgs, sanitizeSessionArgs, raiseStreamTimeoutIn, raiseDshStreamTimeoutsLive,
  markDshGatewayRequests, coordinateDshRetriesLive, triggerLiveSettings, installToolGuards } = await import(pathToFileURL(entry))
console.log(`Testing plugin: ${entry}`)

for (const [input, expected] of [
  [{ file_path: 'a', justification: '  ', sandbox_permissions: 'danger-full-access' }, { file_path: 'a' }],
  [{ file_path: 'a', justification: 'sentence', sandbox_permissions: 'workspace-write' }, { file_path: 'a', justification: 'sentence', sandbox_permissions: 'workspace-write' }],
  [{ file_path: 'a', justification: 'orphan' }, { file_path: 'a' }],
  [{ command: 'x', justification: '', sandbox_permissions: 'danger-full-access' }, { command: 'x' }],
  [{ file_path: 'a' }, { file_path: 'a' }],
  [{ file_path: 'a', sandbox_permissions: '', justification: 'x' }, { file_path: 'a' }],
  [{ file_path: 'a', sandbox_permissions: null }, { file_path: 'a' }],
]) {
  const before = structuredClone(input)
  assert.deepEqual(sanitizeEscalationArgs(input), expected)
  assert.deepEqual(input, before, 'argument sanitizer must not mutate the caller')
}
assert.equal(sanitizeEscalationArgs(null), null)
assert.deepEqual(sanitizeEscalationArgs(['x']), ['x'])

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'xcapi-plugin-'))
try {
  const file = path.join(root, 'cordis.patch.yml')
  const original = [
    'providers:', '  missing:', '    baseURL: http://127.0.0.1:3455/v1', '    models:', '      - id: test',
    '  late:', '    baseURL: http://127.0.0.1:3455/v1', '    api: openai-responses', '    models:', '      - id: test',
    '    streamIdleTimeoutMs: 300000', '  longer:', '    streamIdleTimeoutMs: 2400000',
    '    baseURL: http://127.0.0.1:3455/v1', '  other:', '    baseURL: http://127.0.0.1:9999/v1', ''
  ].join('\r\n')
  fs.writeFileSync(file, original)
  assert.equal(raiseStreamTimeoutIn(file, 3455), 2)
  const changed = fs.readFileSync(file, 'utf8')
  assert.equal((changed.match(/streamIdleTimeoutMs: 1800000/g) || []).length, 2)
  assert.equal((changed.match(/streamIdleTimeoutMs:/g) || []).length, 3, 'no duplicate timeout fields')
  assert.ok(changed.includes('streamIdleTimeoutMs: 2400000'), 'keep a user timeout above the floor')
  assert.equal(fs.readFileSync(file + '.bak-gw', 'utf8'), original)
  assert.equal(raiseStreamTimeoutIn(file, 3455), 0)
  assert.equal(fs.readFileSync(file, 'utf8'), changed)
  assert.ok(changed.includes('\r\n'))

  const local = port => `http://127.0.0.1:${port}/v1`
  const policy = { mode: 'normal', maxRetries: 5, retryableCodes: ['TIMEOUT'], backoff: { initialDelayMs: 2000 } }
  const rows = [
    { ns: 'include:llm-pi-ai', revision: 4, value: { providers: {
      missing: { baseURL: local(3455) }, undefinedCount: { baseURL: local(3455), retryPolicy: { mode: 'normal' } },
      normal: { baseURL: local(3455), retryPolicy: structuredClone(policy) },
      zero: { baseURL: local(3455), retryPolicy: { mode: 'normal', maxRetries: 0 } },
      strict: { baseURL: local(3455), retryPolicy: { mode: 'normal', maxRetries: 1 } },
      bounded: { baseURL: local(3455), retryPolicy: { mode: 'normal', maxRetries: 2 } },
      always: { baseURL: 'http://localhost:3456/v1', retryPolicy: { mode: 'always', backoff: { maxDelayMs: 3000 } } },
      external: { baseURL: 'https://api.example.com/v1' }, wrongPath: { baseURL: local(3455) + '/other' },
      credentials: { baseURL: 'http://name@localhost:3455/v1' }, query: { baseURL: local(3455) + '?x=1' },
      longer: { baseURL: local(3455), streamIdleTimeoutMs: 2400000 },
    } } },
    { ns: 'custom-provider-row', revision: 2, value: { baseURL: local(3456), retryPolicy: { mode: 'normal' } } },
    { ns: 'unrelated', revision: 1, value: { providers: { never: { baseURL: local(3455) } } } },
  ]
  const owners = ['@deepseek-ai/dsh-llm-pi-ai', '@deepseek-ai/dsh-llm-pi-ai/provider', 'unrelated-plugin']
  const updates = []
  const merge = (target, patch) => {
    for (const [key, value] of Object.entries(patch)) {
      if (value && typeof value === 'object' && !Array.isArray(value)) merge(target[key] ||= {}, value)
      else target[key] = value
    }
  }
  const settings = {
    describe: () => structuredClone(rows),
    update: async (ns, patch, revision) => {
      const row = rows.find(item => item.ns === ns)
      assert.equal(revision, row.revision, 'use the revision from this descriptor')
      updates.push({ ns, patch: structuredClone(patch), revision })
      merge(row.value, patch)
      row.revision++
    },
  }
  let injections = 0
  const ctx = { inject: (deps, callback) => {
    assert.deepEqual(deps, ['settings'])
    injections++
    callback({ settings, configEditor: { entries: () => rows.map((row, i) => ({ options: { id: row.ns, name: owners[i] } })) } })
  } }
  const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)) }
  const ports = new Set([3455, 3456])
  assert.equal(coordinateDshRetriesLive(ctx, ports, 2), true)
  assert.equal(raiseDshStreamTimeoutsLive(ctx, 3455), true)
  await flush()
  const retry = updates.find(update => update.ns === rows[0].ns).patch.providers
  assert.equal(retry.undefinedCount.retryPolicy.maxRetries, 2, 'omitted maxRetries means DSH default 5')
  assert.equal(retry.missing.retryPolicy.maxRetries, 2)
  assert.deepEqual(retry.normal.retryPolicy, { ...policy, maxRetries: 2 })
  assert.deepEqual(retry.always.retryPolicy, { mode: 'normal', maxRetries: 2, backoff: { maxDelayMs: 3000 } })
  for (const name of ['zero', 'strict', 'bounded', 'external', 'wrongPath', 'credentials', 'query']) assert.equal(retry[name], undefined, name)
  assert.ok(updates.some(update => update.ns === 'custom-provider-row' && update.patch.retryPolicy.maxRetries === 2))
  assert.equal(updates.some(update => update.ns === 'unrelated'), false)
  assert.equal(rows[0].value.providers.longer.streamIdleTimeoutMs, 2400000)
  const count = updates.length
  coordinateDshRetriesLive(ctx, ports, 2)
  raiseDshStreamTimeoutsLive(ctx, 3455)
  await flush()
  assert.equal(updates.length, count, 'live changes are idempotent')
  assert.equal(injections, 2, 'repeated health refresh must not create more injection contexts')
  ports.clear()
  rows[0].value.providers.normal.retryPolicy.maxRetries = 5
  coordinateDshRetriesLive(ctx, ports, 2)
  await flush()
  assert.equal(updates.length, count, 'removed routes must not be coordinated')
  ports.add(3455)
  rows[0].value.providers.undefinedCount.retryPolicy = { mode: 'normal' }
  coordinateDshRetriesLive(ctx, ports, 10)
  await flush()
  assert.equal(updates.length, count, 'a looser cap must preserve the implicit default of five retries')
  assert.equal(coordinateDshRetriesLive(ctx, ports, -1), false)
  assert.equal(coordinateDshRetriesLive(ctx, ports, NaN), false)

  // A deferred update must stay idle until the request path flushes it; this
  // is what keeps the plugin out of the loader's HMR transaction.
  const deferredRows = [{ ns: 'llm-pi-ai', revision: 1, value: { providers: { local: {
    baseURL: local(3455), retryPolicy: { mode: 'normal', maxRetries: 5 },
  } } } }]
  const deferredUpdates = []
  const deferredCtx = { inject: (_deps, callback) => callback({ settings: {
    describe: () => structuredClone(deferredRows),
    update: async (_ns, patch, revision) => {
      assert.equal(revision, 1)
      deferredUpdates.push(structuredClone(patch))
      Object.assign(deferredRows[0].value.providers.local, patch.providers.local)
      deferredRows[0].revision++
    },
  }, configEditor: { entries: () => [{ options: { id: 'llm-pi-ai', name: '@deepseek-ai/dsh-llm-pi-ai' } }] } }) }
  assert.equal(coordinateDshRetriesLive(deferredCtx, new Set([3455]), 2, () => {}, true), true)
  await flush()
  assert.equal(deferredUpdates.length, 0, 'deferred update waits for a request event')
  assert.equal(triggerLiveSettings(deferredCtx), true)
  await flush()
  assert.equal(deferredUpdates.length, 1)
  assert.equal(deferredUpdates[0].providers.local.retryPolicy.maxRetries, 2)

  let conflictWrites = 0
  const conflictLogs = []
  const conflictCtx = { inject: (_deps, callback) => callback({ settings: {
    describe: () => [{ ns: 'llm-pi-ai', revision: 7, value: { providers: { local: { baseURL: local(3455) } } } }],
    update: async (_ns, _patch, revision) => {
      conflictWrites++
      assert.equal(revision, 7)
      throw new Error('SETTINGS_CONFLICT')
    },
  } }) }
  coordinateDshRetriesLive(conflictCtx, new Set([3455]), 2, text => conflictLogs.push(text))
  await flush()
  assert.equal(conflictWrites, 1, 'a revision conflict is not blindly retried')
  assert.ok(conflictLogs.some(text => text.includes('SETTINGS_CONFLICT')))

  let headersListener
  const marked = new Set([3455])
  assert.equal(markDshGatewayRequests({ on: (name, listener) => {
    assert.equal(name, 'llm-pi-ai/request-headers'); headersListener = listener
  } }, marked), true)
  const request = baseURL => {
    const headers = new Headers({ Existing: 'value' })
    let called = 0
    const returned = headersListener({ baseURL }, headers, () => { called++; return headers })
    assert.equal(returned, headers); assert.equal(called, 1); assert.equal(headers.get('Existing'), 'value')
    return headers
  }
  assert.equal(request(local(3455)).get('X-Xcapi-Managed-Retry'), 'dsh')
  for (const base of [local(9999), 'https://localhost:3455/v1', local(3455) + '/other', local(3455) + '?x=1', 'http://name@localhost:3455/v1']) {
    assert.equal(request(base).has('X-Xcapi-Managed-Retry'), false, base)
  }
  marked.clear()
  assert.equal(request(local(3455)).has('X-Xcapi-Managed-Retry'), false)

  const uuid = '12345678-1234-1234-1234-123456789abc'
  const sessionSchema = { type: 'object', properties: { session_id: { type: 'string' }, seq: { type: 'number' } }, required: ['seq'] }
  const optional = { name: 'session_event_read', parameters: sessionSchema }
  assert.deepEqual(sanitizeSessionArgs({ session_id: ' \t', seq: 1 }, optional), { seq: 1 })
  assert.deepEqual(sanitizeSessionArgs({ session_id: uuid, seq: 1 }, optional), { session_id: `session-${uuid}`, seq: 1 })
  const canonical = { session_id: `session-${uuid}`, seq: 1 }
  assert.equal(sanitizeSessionArgs(canonical, optional), canonical)
  for (const changedTool of [
    { ...optional, name: 'other_tool' },
    { ...optional, parameters: { ...sessionSchema, required: ['session_id'] } },
    { ...optional, parameters: { ...sessionSchema, oneOf: [{}] } },
    { ...optional, parameters: { type: 'object', properties: {} } },
  ]) {
    const input = { session_id: ' ', seq: 1 }
    assert.equal(sanitizeSessionArgs(input, changedTool), input, 'only explicit optional session fields may change')
  }
  assert.deepEqual(sanitizeSessionArgs({ sessionId: uuid }, { name: 'session_trace', parameters: {
    type: 'object', properties: { sessionId: { type: 'string' } }, required: []
  } }), { sessionId: `session-${uuid}` })
  const input = { session_id: 'not-a-session', seq: 1 }
  assert.equal(sanitizeSessionArgs(input, optional), input)
  const registry = new Map()
  const seen = []
  const makeTool = (name, parameters) => ({ name, parameters, description: name,
    output: { schema: { type: 'object' }, render: () => [] },
    async execute(args, exec) { assert.equal(this.name, name); seen.push([name, args, exec]); return { ok: true } },
  })
  registry.set('write', makeTool('write', { type: 'object', properties: {} }))
  registry.set(optional.name, makeTool(optional.name, optional.parameters))
  const tools = { get: name => registry.get(name), getAll: () => [...registry.values()], register: tool => { registry.set(tool.name, tool); return () => {} } }
  assert.equal(installToolGuards({ ctx: { tools } }), 2)
  assert.equal(installToolGuards({ ctx: { tools } }), 0)
  const execution = { test: true }
  await registry.get('write').execute({ file_path: 'a', sandbox_permissions: 'danger-full-access', justification: ' ' }, execution)
  await registry.get('session_event_read').execute({ session_id: ' ', seq: 1, justification: 'must stay' }, execution)
  assert.deepEqual(seen, [['write', { file_path: 'a' }, execution], [optional.name, { seq: 1, justification: 'must stay' }, execution]])

  // 回归断言 1：session_* 工具所有非必填空字符串、空数组、null 以及 session_ids 裸 UUID 自动清洗
  const eventSearchTool = {
    name: 'session_event_search',
    parameters: {
      type: 'object',
      properties: {
        session_id: { type: 'string' }, query: { type: 'string' },
        seq_from: { type: 'integer' }, seq_to: { type: 'integer' },
        time_from: { type: 'string' }, time_to: { type: 'string' },
        event_types: { type: 'array', items: { type: 'string' } },
        surfaces: { type: 'array', items: { type: 'string' } },
      },
      required: ['query'],
    },
  }
  assert.deepEqual(sanitizeSessionArgs({
    session_id: '  ', query: 'task', seq_from: 1, seq_to: 1000,
    time_from: '', time_to: null, event_types: [], surfaces: ['current', '  '],
  }, eventSearchTool), {
    query: 'task', seq_from: 1, seq_to: 1000, surfaces: ['current'],
  })
  const sessionSearchTool = {
    name: 'session_search',
    parameters: {
      type: 'object',
      properties: {
        query: { type: 'string' },
        session_ids: { type: 'array', items: { type: 'string' } },
        parent_session_ids: { type: 'array', items: { type: 'string' } },
        created_at_from: { type: 'string' },
        include_root_sessions: { type: 'boolean' },
      },
      required: ['query'],
    },
  }
  assert.deepEqual(sanitizeSessionArgs({
    query: 'q', session_ids: ['', uuid], parent_session_ids: [], created_at_from: '', include_root_sessions: null,
  }, sessionSearchTool), {
    query: 'q', session_ids: [`session-${uuid}`],
  })

  // 回归断言 2：PTC 模式下 getAll() 仅返回 run_code 时，仍需通过 registrations/registered 包装全部 session_* 工具
  const ptcBacking = new Map()
  const ptcSeen = []
  for (const name of ['write', 'session_search', 'session_event_search', 'session_trace', 'session_event_trace', 'session_event_read']) {
    ptcBacking.set(name, {
      name, parameters: eventSearchTool.parameters,
      async execute(args) { ptcSeen.push([name, args]); return 'ok' },
    })
  }
  const ptcAgent = {
    ctx: {
      tools: {
        getAll: () => [{ name: 'run_code' }],
        get: () => undefined,
        registered: (name, scope) => (scope === ptcAgent ? ptcBacking.get(name) : undefined),
        registrations: { getAll: (scope) => (scope === ptcAgent ? [...ptcBacking.values()] : []) },
        register: tool => { ptcBacking.set(tool.name, tool) },
      },
    },
  }
  assert.equal(installToolGuards(ptcAgent), 6)
  assert.equal(installToolGuards(ptcAgent), 0)
  await ptcBacking.get('session_event_search').execute({ query: 'hi', time_from: '', event_types: [] })
  assert.deepEqual(ptcSeen, [['session_event_search', { query: 'hi' }]])

  // 回归断言 3：apply() 注册的全部 llm-pi-ai/request-headers 监听器必须遵守 waterfall 契约并透传 Headers
  const wfListeners = []
  const wfDispose = apply({
    on: (name, listener) => { if (name === 'llm-pi-ai/request-headers') wfListeners.push(listener) },
    effect: () => {},
    inject: () => {},
  }, { autoStart: false, wireClients: false, fixToolArgs: false, fixStreamTimeout: false })
  try {
    assert.ok(wfListeners.length >= 2, 'apply must register both live-settings trigger and retry marker header hooks')
    const initial = new Headers({ 'X-Orig': '1' })
    let idx = 0
    const next = () => (idx < wfListeners.length ? wfListeners[idx++]({ baseURL: local(3455) }, initial, next) : initial)
    const out = next()
    assert.equal(out, initial, 'request-headers waterfall must return the Headers instance, never undefined')
    assert.equal(out.get('X-Orig'), '1')
  } finally {
    wfDispose()
  }

  console.log('PASS: source selection, argument guards, timeout preservation, revisioned multi-row settings, retry limits and header scope')
} finally {
  assert.equal(path.dirname(root), path.resolve(os.tmpdir()))
  assert.ok(path.basename(root).startsWith('xcapi-plugin-'))
  fs.rmSync(root, { recursive: true, force: true })
}
