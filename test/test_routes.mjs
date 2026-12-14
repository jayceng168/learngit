// Offline integration: temporary HOME, dynamic loopback listeners, and mocked launches only.
import assert from 'node:assert/strict'
import childProcess from 'node:child_process'
import { EventEmitter, once } from 'node:events'
import fs from 'node:fs'
import http from 'node:http'
import { syncBuiltinESMExports } from 'node:module'
import os from 'node:os'
import path from 'node:path'
import { PassThrough } from 'node:stream'
import { pathToFileURL } from 'node:url'

assert.ok(process.env.XCAPI_TEST_GATEWAY, 'Set XCAPI_TEST_GATEWAY explicitly; this test must not silently import repo index.js')
const selected = path.resolve(process.env.XCAPI_TEST_GATEWAY)
const entry = selected.endsWith('.js') ? selected : path.join(selected, path.basename(selected) === 'gateway' ? '../index.js' : 'index.js')
const payload = path.join(path.dirname(entry), 'gateway')
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'xcapi-routes-'))
const servers = []
const originalInterval = globalThis.setInterval
const originalHome = os.homedir
const originalSpawn = childProcess.spawn
const environment = { APPDATA: process.env.APPDATA, LOCALAPPDATA: process.env.LOCALAPPDATA }
const put = (file, text) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, text) }
const read = file => fs.readFileSync(file, 'utf8')
const readJson = file => JSON.parse(read(file))
const json = (file, doc) => put(file, JSON.stringify(doc))
const url = port => `http://127.0.0.1:${port}/v1`
const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)) }
async function listener(up) {
  const server = http.createServer((req, res) => {
    assert.equal(req.url, '/healthz')
    server.onCheck?.()
    res.end(JSON.stringify(server.answer))
  })
  servers.push(server)
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  server.port = server.address().port
  server.answer = { service: 'xcapi-gateway', port: server.port, up_port: up, ok: true, capabilities: ['managed-retry-v1'] }
  return server
}
let dispose
let refresh
let onInterval
const controlCalls = []
const watcherStarts = []
const controlHandlers = new Map()
const controlChildren = []
const fixtures = []
const python = process.env.XCAPI_TEST_PYTHON || 'python.exe'
let controlComplete = null
try {
  os.homedir = () => root
  process.env.APPDATA = path.join(root, 'roaming')
  process.env.LOCALAPPDATA = path.join(root, 'local')
  childProcess.spawn = (...args) => {
    const [exe, argv, options] = args
    if (path.basename(argv[0]) === 'config_watch.py') {
      const directory = path.dirname(argv[0])
      const config = readJson(path.join(directory, 'gateway_config.json'))
      const state = readJson(path.join(directory, 'bridge_state.json'))
      assert.equal(config.listen_port, state.bridge_port, 'watcher receives the selected bootstrap port')
      assert.notEqual(config.listen_port, state.main_port)
      assert.notEqual(config.listen_port, state.magpie_port)
      watcherStarts.push(directory)
      const child = new EventEmitter()
      child.unref = () => {}
      return child
    }
    assert.equal(argv[0], path.join(payload, 'lifecycle.py'), 'plugin may launch only the shipped lifecycle controller or an explicitly tested watcher')
    const target = argv[argv.indexOf('--dest') + 1]
    const action = argv[1]
    controlCalls.push({ action, target })
    const handler = controlHandlers.get(target)
    if (handler === 'real' || (handler === 'real-prepare' && action === 'prepare-update')) {
      const child = originalSpawn(python, argv, options)
      controlChildren.push({ child, closed: once(child, 'close') })
      child.once('close', () => controlComplete?.(target))
      return child
    }
    const child = new EventEmitter()
    child.stdout = new PassThrough()
    child.stderr = new PassThrough()
    child.unref = () => {}
    queueMicrotask(async () => {
      const result = typeof handler === 'function' ? await handler(action, target) : null
      child.stdout.end(JSON.stringify(result || { success: true, status: action === 'prepare-update' ? 'stopped' : 'started', message: 'offline controller fixture' }))
      child.emit('close', result?.success === false ? 2 : 0)
      controlComplete?.(target)
    })
    return child
  }
  syncBuiltinESMExports()
  const { apply } = await import(pathToFileURL(entry))
  console.log(`Testing plugin: ${entry}`)
  const main = await listener(443)
  const upstream = (await listener(0)).port
  const first = await listener(upstream)
  const second = await listener(upstream)
  const dest = path.join(root, 'main')
  const magpieDest = path.join(root, 'bridge')
  const statePath = path.join(magpieDest, 'bridge_state.json')
  const configPath = path.join(magpieDest, 'gateway_config.json')
  const profile = path.join(root, '.dsh/profiles/web/cordis.patch.yml')
  const codex = path.join(root, '.codex/config.toml')
  const model = path.join(root, '.cache/magpie/models/test.json')
  const prefix = `http://localhost:${upstream}`
  const initial = `\uFEFFprovider:\r\n  baseURL: ${prefix}/v1\r\n# ${prefix}0/v1 ${url(main.port)}\r\n`
  put(profile, initial)
  put(codex, 'model = "offline"\n')
  const originalModel = '\uFEFF{ "base": "https://api.xingchiapi.com/v1" }\n'
  put(model, originalModel)
  const ownership = { 'test-client': { before: 'old-route', after: 'managed-route' } }
  const conflicts = [{ file: 'user-config', reason: 'external edit' }]
  json(statePath, { known_bridge_ports: [main.port], route_ownership: ownership, route_conflicts: conflicts,
    watcher_control_version: 1, watcher_control_ack: 'keep-ack', watcher_status: 'stopped' })
  json(path.join(dest, 'gateway_config.json'), { listen_port: main.port, up_port: 443, customKeep: { count: 17 } })
  json(configPath, { listen_port: first.port, up_port: upstream, up_host: 'localhost', up_scheme: 'http', customKeep: { count: 29 } })
  const mainConfigBefore = read(path.join(dest, 'gateway_config.json'))
  const bridgeConfigBefore = read(configPath)
  const events = new Map()
  const profiles = Object.fromEntries([main, first, second].map(server => [String(server.port), { baseURL: url(server.port), retryPolicy: { mode: 'normal' } }]))
  const updates = []
  let revision = 0
  const settings = {
    describe: () => [{ ns: 'include:llm-pi-ai', value: { providers: structuredClone(profiles) }, revision }],
    update: async (ns, patch, expectedRevision) => {
      assert.equal(ns, 'include:llm-pi-ai'); assert.equal(expectedRevision, revision)
      updates.push(structuredClone(patch))
      for (const [name, change] of Object.entries(patch.providers)) Object.assign(profiles[name], change)
      revision++
    },
  }
  const ctx = { on: (name, fn) => { events.set(name, fn) }, inject: (_deps, fn) => fn({ settings,
    configEditor: { entries: () => [{ options: { id: 'include:llm-pi-ai', name: '@deepseek-ai/dsh-llm-pi-ai' } }] },
  }) }
  const marked = port => {
    const headers = new Headers()
    events.get('llm-pi-ai/request-headers')({ baseURL: url(port) }, headers, () => headers)
    return headers.get('X-Xcapi-Managed-Retry')
  }
  globalThis.setInterval = (fn, delay, ...args) => {
    if (delay === 5000) { refresh = fn; onInterval?.(); return null }
    return originalInterval(fn, delay, ...args)
  }
  const start = async config => {
    let ready
    const started = new Promise(resolve => { ready = resolve })
    refresh = undefined
    onInterval = ready
    dispose = apply(ctx, { fixToolArgs: false, fixStreamTimeout: false, liveSettingsOnRequest: false, ...config })
    const timeout = setTimeout(ready, 5000)
    await started
    clearTimeout(timeout)
    assert.equal(typeof refresh, 'function', read(path.join(config.dest, 'plugin.log')))
    await flush()
  }
  await start({ port: main.port, magpiePort: first.port, autoStart: false,
    magpieUpstream: prefix, magpieDest, dest, liveSettingsOnRequest: false })
  assert.equal(readJson(statePath).fixed_upstream, true)
  assert.equal(readJson(statePath).auto_start, false)
  assert.equal(readJson(statePath).magpie_host, 'localhost')
  assert.deepEqual(readJson(statePath).route_ownership, ownership)
  assert.deepEqual(readJson(statePath).route_conflicts, conflicts)
  assert.equal(readJson(statePath).watcher_control_ack, 'keep-ack')
  // The very first JS bridge refresh is read-only too; Python owns all route rewrites.
  assert.equal(read(profile), initial)
  assert.equal(read(model), originalModel)
  for (const file of [profile, model]) {
    assert.equal(fs.existsSync(file + '.bak-gw'), false)
    assert.equal(fs.existsSync(file + '.bak-gw.sha256'), false)
  }
  assert.ok(read(codex).includes(url(main.port)), 'main Codex provider creation remains supported')
  assert.equal(read(path.join(dest, 'gateway_config.json')), mainConfigBefore)
  assert.equal(read(configPath), bridgeConfigBefore, 'existing bridge user configuration is not overwritten')
  assert.equal(marked(main.port), 'dsh')
  assert.equal(marked(first.port), 'dsh')
  assert.equal(marked(second.port), null)
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 2, 'retry coordination is independent of fixStreamTimeout')
  assert.ok(updates.length)
  assert.ok(fs.existsSync(path.join(payload, 'lifecycle.py')), 'the run.py dependency must be present in the selected payload')
  for (const directory of [dest, magpieDest]) {
    for (const name of ['lifecycle.py', 'manage.ps1', 'safe_gateway.ps1']) {
      assert.deepEqual(fs.readFileSync(path.join(directory, name)), fs.readFileSync(path.join(payload, name)))
    }
    assert.equal(fs.readdirSync(directory).some(name => name.endsWith('.tmp')), false, 'atomic copies leave no temp files')
  }
  const stableState = read(statePath)
  const controlCount = controlCalls.length
  dispose()
  await start({ port: main.port, magpiePort: first.port, autoStart: false,
    magpieUpstream: prefix, magpieDest, dest, liveSettingsOnRequest: false })
  assert.equal(read(statePath), stableState, 'a repeated boot must not rewrite watcher-owned state')
  assert.equal(controlCalls.length, controlCount, 'unchanged code and state need no stop/restart')

  first.answer.capabilities = []
  profiles[first.port].retryPolicy = { mode: 'normal', maxRetries: 5 }
  await refresh(); await flush()
  assert.equal(marked(first.port), null, 'a healthy old gateway without capability must not receive a marker')
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 5)
  first.answer.capabilities = ['managed-retry-v1']
  await refresh(); await flush()
  assert.equal(marked(first.port), 'dsh')
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 2)
  first.answer.capabilities = ['managed-retry-v1', 'preoutput-retry-v1', 'stream-retry-bridge-v1']
  profiles[first.port].retryPolicy = { mode: 'always' }
  await refresh(); await flush()
  assert.equal(marked(first.port), 'dsh-stream')
  assert.equal(profiles[first.port].retryPolicy.mode, 'normal')
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 5)
  profiles[first.port].retryPolicy = { mode: 'normal', maxRetries: 9 }
  await refresh(); await flush()
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 5)
  first.answer.capabilities = ['managed-retry-v1']
  profiles[first.port].retryPolicy = { mode: 'normal', maxRetries: 5 }
  await refresh(); await flush()
  assert.equal(marked(first.port), 'dsh')
  assert.equal(profiles[first.port].retryPolicy.maxRetries, 2)
  // Both ports stay open: changing state during the health request must revoke the old route.
  first.onCheck = () => {
    json(configPath, { ...readJson(configPath), listen_port: second.port })
    json(statePath, { ...readJson(statePath), bridge_port: second.port, bridge_ready: true })
  }
  await refresh(); await flush()
  assert.equal(marked(first.port), null)
  assert.equal(marked(second.port), null, 'do not trust a route that changed during validation')
  first.onCheck = null
  second.answer.up_port = main.port
  await refresh()
  assert.equal(marked(second.port), null, 'wrong upstream identity is rejected')
  second.answer.up_port = upstream
  await refresh(); await flush()
  assert.equal(marked(second.port), 'dsh')
  assert.equal(marked(first.port), null, 'retired open listeners never retain retry ownership')
  assert.equal(profiles[second.port].retryPolicy.maxRetries, 2)
  json(statePath, { ...readJson(statePath), bridge_ready: false })
  await refresh()
  assert.equal(marked(second.port), null)
  json(statePath, { ...readJson(statePath), bridge_ready: true })
  await refresh()
  fs.appendFileSync(profile, `# user edit ${prefix}/v1\r\n`)
  const userEdited = read(profile)
  await refresh()
  assert.equal(read(profile), userEdited)
  assert.equal(read(model), originalModel)
  dispose()
  assert.equal(marked(main.port), null)
  assert.equal(marked(second.port), null, 'dispose clears marker state immediately')
  await refresh()
  assert.equal(read(profile), userEdited)

  // Cold startup uses the same lifecycle start protocol; no direct run.py spawn.
  const coldDest = path.join(root, 'cold')
  main.answer.ok = false
  profiles[main.port].retryPolicy = { mode: 'normal' }
  let spawned = 0
  controlHandlers.set(coldDest, action => {
    spawned++
    assert.equal(action, 'start', 'an empty cold installation needs no prepare-update')
    main.answer.ok = true
  })
  await start({ dest: coldDest, port: main.port, autoStart: true, wireClients: false })
  assert.equal(spawned, 1)
  assert.equal(marked(main.port), 'dsh', 'cold-start success registers retry ownership')
  assert.equal(profiles[main.port].retryPolicy.maxRetries, 2)
  main.answer.service = 'unrelated-service'
  await refresh()
  assert.equal(marked(main.port), null, 'service identity loss revokes the main listener')
  dispose()

  const guardedFiles = ['gateway.py', 'run.py', 'gateway_config.json', 'bridge_state.json']
  const snapshot = directory => Object.fromEntries(guardedFiles.map(name => [name,
    fs.existsSync(path.join(directory, name)) ? fs.readFileSync(path.join(directory, name)) : null]))
  const assertUnchanged = (directory, before) => {
    for (const name of guardedFiles) {
      const file = path.join(directory, name)
      if (before[name] === null) assert.equal(fs.existsSync(file), false, name)
      else assert.deepEqual(fs.readFileSync(file), before[name], name)
    }
  }
  const legacyDirectory = label => {
    const directory = path.join(root, label)
    put(path.join(directory, 'gateway.py'), '# legacy gateway code\n')
    put(path.join(directory, 'run.py'), '# legacy supervisor code\n')
    json(path.join(directory, 'gateway_config.json'), { listen_port: main.port, up_port: 443, user: label })
    json(path.join(directory, 'bridge_state.json'), { route_ownership: ownership, route_conflicts: conflicts, watcher_control_ack: 'unchanged' })
    return directory
  }
  const waitControl = target => new Promise(resolve => {
    controlComplete = directory => { if (directory === target) { controlComplete = null; resolve() } }
  })
  const lockFixture = async (directory, lockName) => {
    const release = path.join(directory, 'fixture.release')
    const script = [
      'import sys,time', 'from pathlib import Path', 'sys.path.insert(0,sys.argv[1])',
      'from lifecycle import acquire_lock', 'lock=acquire_lock(sys.argv[2],sys.argv[3])',
      'assert lock is not None', 'print("ready",flush=True)',
      'while not Path(sys.argv[4]).exists(): time.sleep(.025)', 'lock.close()',
    ].join('\n')
    const child = originalSpawn(python, ['-u', '-c', script, payload, directory, lockName, release], {
      stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
    })
    fixtures.push({ child, release })
    let output = ''
    await new Promise((resolve, reject) => {
      child.stdout.on('data', chunk => { output += chunk; if (output.includes('ready')) resolve() })
      child.once('error', reject)
      child.once('exit', code => { if (!output.includes('ready')) reject(new Error(`legacy fixture exited ${code}`)) })
    })
  }
  // A real legacy supervisor holds the old lock and publishes no supervisor-v1
  // state. The actual lifecycle controller must refuse it before plugin copies.
  const legacyMain = legacyDirectory('legacy-main')
  const legacyBefore = snapshot(legacyMain)
  await lockFixture(legacyMain, 'supervisor.lock')
  controlHandlers.set(legacyMain, 'real')
  let finished = waitControl(legacyMain)
  dispose = apply(ctx, { dest: legacyMain, port: main.port, autoStart: false, wireClients: false, fixToolArgs: false, fixStreamTimeout: false })
  await finished; await flush()
  assertUnchanged(legacyMain, legacyBefore)
  assert.equal(fs.existsSync(path.join(legacyMain, 'lifecycle.py')), false)
  assert.ok(read(path.join(legacyMain, 'plugin.log')).includes('needs-manual'))
  dispose()

  // Exercise the bridge path independently with a real unrecognized watcher.
  main.answer.service = 'xcapi-gateway'; main.answer.ok = true
  const legacyBridge = legacyDirectory('legacy-bridge')
  const bridgeBefore = snapshot(legacyBridge)
  await lockFixture(legacyBridge, 'config_watch.lock')
  controlHandlers.set(legacyBridge, 'real')
  finished = waitControl(legacyBridge)
  dispose = apply(ctx, { dest, port: main.port, magpieDest: legacyBridge, magpiePort: first.port,
    magpieUpstream: prefix, autoStart: false, fixToolArgs: false, fixStreamTimeout: false })
  await finished; await flush()
  assertUnchanged(legacyBridge, bridgeBefore)
  assert.equal(fs.existsSync(path.join(legacyBridge, 'lifecycle.py')), false)
  dispose()

  // Existing configs may point at a now-occupied upstream/main port, or a user
  // may explicitly select another bridge port. Stop confirmation must precede
  // the minimal config correction; start must then see config/state agreement.
  for (const [label, oldPort, explicitPort] of [
    ['upstream-collision', upstream, undefined],
    ['main-collision', main.port, undefined],
    ['explicit-bridge-port', first.port, second.port],
  ]) {
    const directory = path.join(root, label)
    const configPath = path.join(directory, 'gateway_config.json')
    const bridgeStatePath = path.join(directory, 'bridge_state.json')
    const initialConfig = { listen_port: oldPort, up_port: upstream, up_host: 'localhost', up_scheme: 'http',
      user_options: { retry_attempts: 7, timeout: 913 }, unrelated: ['keep', 'all'] }
    json(configPath, initialConfig)
    json(bridgeStatePath, { route_ownership: ownership, route_conflicts: conflicts })
    const originalConfigText = read(configPath)
    const originalStateText = read(bridgeStatePath)
    let prepared = false
    controlHandlers.set(directory, action => {
      if (action === 'prepare-update') {
        assert.equal(read(configPath), originalConfigText, 'do not patch the collision before stop confirmation')
        assert.equal(read(bridgeStatePath), originalStateText)
        assert.equal(fs.existsSync(path.join(directory, 'run.py')), false, 'do not copy code before stop confirmation')
        prepared = true
        // Preserve a final watcher/user write that arrives while stopping.
        json(configPath, { ...initialConfig, final_user_field: 'keep-after-drain' })
        json(bridgeStatePath, { route_ownership: ownership, route_conflicts: conflicts, watcher_control_ack: 'final-ack' })
      } else {
        assert.equal(action, 'start')
        assert.equal(prepared, true)
        const config = readJson(configPath)
        const state = readJson(bridgeStatePath)
        assert.equal(config.listen_port, state.bridge_port, 'lifecycle start must not receive the old collision port')
        assert.notEqual(config.listen_port, main.port)
        assert.notEqual(config.listen_port, upstream)
      }
    })
    await start({ dest, port: main.port, magpieDest: directory, magpieUpstream: prefix,
      ...(explicitPort ? { magpiePort: explicitPort } : {}), autoStart: true })
    const config = readJson(configPath)
    const state = readJson(bridgeStatePath)
    assert.equal(config.listen_port, state.bridge_port)
    if (explicitPort) assert.equal(config.listen_port, explicitPort)
    assert.deepEqual(config, { ...initialConfig, listen_port: state.bridge_port, final_user_field: 'keep-after-drain' })
    assert.deepEqual(state.route_ownership, ownership)
    assert.deepEqual(state.route_conflicts, conflicts)
    assert.equal(state.watcher_control_ack, 'final-ack')
    assert.ok(watcherStarts.includes(directory), 'the watcher gets a chance to start after the port correction')
    assert.equal(main.listening, true)
    assert.equal(servers.find(server => server.port === upstream).listening, true)
    dispose()
  }

  // Fresh supervisor state identifies its own listener even when the user's
  // old listen_port now points at the unrelated main listener.
  const managedDirectory = path.join(root, 'managed-port-collision')
  const releaseManaged = path.join(managedDirectory, 'fixture.release')
  json(path.join(managedDirectory, 'gateway_config.json'), { listen_port: main.port, up_port: upstream, user: { preserve: true } })
  const managedScript = [
    'import sys,time,os,threading,json', 'from pathlib import Path', 'from http.server import HTTPServer,BaseHTTPRequestHandler',
    'sys.path.insert(0,sys.argv[1])', 'from lifecycle import acquire_lock,write_json',
    'root=Path(sys.argv[2]); lock=acquire_lock(root); assert lock is not None',
    'class Handler(BaseHTTPRequestHandler):',
    ' def do_GET(self):',
    '  self.send_response(200); self.end_headers(); self.wfile.write(b"{}")',
    ' def log_message(self,*args): pass',
    'server=HTTPServer(("127.0.0.1",0),Handler)',
    'thread=threading.Thread(target=server.serve_forever); thread.start()',
    'def state(): return dict(protocol="supervisor-v1",updated_at=time.time(),pid=os.getpid(),gateway_pid=os.getpid(),port=server.server_port)',
    'write_json(root/"supervisor_state.json",state()); print(json.dumps(state()),flush=True)',
    'while not (root/"supervisor_stop.json").exists() and not Path(sys.argv[3]).exists():',
    ' write_json(root/"supervisor_state.json",state()); time.sleep(.025)',
    'server.shutdown(); server.server_close(); thread.join(); lock.close()',
  ].join('\n')
  const managedChild = originalSpawn(python, ['-u', '-c', managedScript, payload, managedDirectory, releaseManaged], {
    stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
  })
  const managedClosed = once(managedChild, 'close')
  fixtures.push({ child: managedChild, release: releaseManaged })
  await new Promise((resolve, reject) => { managedChild.stdout.once('data', resolve); managedChild.once('error', reject) })
  controlHandlers.set(managedDirectory, 'real-prepare')
  await start({ dest, port: main.port, magpieDest: managedDirectory, magpieUpstream: prefix, autoStart: true })
  await managedClosed
  const migratedConfig = readJson(path.join(managedDirectory, 'gateway_config.json'))
  const migratedState = readJson(path.join(managedDirectory, 'bridge_state.json'))
  assert.equal(managedChild.exitCode, 0, 'the owned supervisor cooperatively exited')
  assert.equal(migratedConfig.listen_port, migratedState.bridge_port)
  assert.notEqual(migratedConfig.listen_port, main.port)
  assert.notEqual(migratedConfig.listen_port, upstream)
  assert.deepEqual(migratedConfig.user, { preserve: true })
  assert.ok(watcherStarts.includes(managedDirectory))
  assert.equal(main.listening, true)
  assert.equal(servers.find(server => server.port === upstream).listening, true)
  dispose()

  // Without ownership proof the real controller retains its needs-manual
  // boundary, including when the broken config points at main or upstream.
  for (const collisionPort of [main.port, upstream]) {
    const directory = path.join(root, `unowned-collision-${collisionPort}`)
    json(path.join(directory, 'gateway_config.json'), { listen_port: collisionPort, up_port: upstream, user: 'untouched' })
    json(path.join(directory, 'bridge_state.json'), { route_ownership: ownership, route_conflicts: conflicts })
    const before = snapshot(directory)
    controlHandlers.set(directory, 'real')
    await start({ dest, port: main.port, magpieDest: directory, magpieUpstream: prefix, autoStart: true })
    assertUnchanged(directory, before)
    assert.equal(watcherStarts.includes(directory), false)
    assert.equal(controlCalls.some(call => call.target === directory && call.action === 'start'), false)
    assert.equal(main.listening, true)
    assert.equal(servers.find(server => server.port === upstream).listening, true)
    dispose()
  }

  const pendingCollision = path.join(root, 'pending-collision')
  json(path.join(pendingCollision, 'gateway_config.json'), { listen_port: main.port, up_port: upstream, keep: true })
  json(path.join(pendingCollision, 'bridge_state.json'), { route_ownership: ownership, route_conflicts: conflicts })
  const pendingCollisionBefore = snapshot(pendingCollision)
  controlHandlers.set(pendingCollision, action => {
    assert.equal(action, 'prepare-update')
    return { success: false, status: 'pending', message: 'offline drain still pending' }
  })
  await start({ dest, port: main.port, magpieDest: pendingCollision, magpieUpstream: prefix, autoStart: true })
  assertUnchanged(pendingCollision, pendingCollisionBefore)
  assert.equal(watcherStarts.includes(pendingCollision), false)
  dispose()

  // An incomplete payload must fail before stopping an existing installation.
  const incomplete = path.join(root, 'incomplete-plugin')
  put(path.join(incomplete, 'package.json'), '{"type":"module"}')
  put(path.join(incomplete, 'index.js'), read(entry))
  for (const name of fs.readdirSync(payload)) {
    if (name !== 'safe_gateway.ps1' && fs.statSync(path.join(payload, name)).isFile()) {
      put(path.join(incomplete, 'gateway', name), fs.readFileSync(path.join(payload, name)))
    }
  }
  const incompleteDestination = legacyDirectory('incomplete-destination')
  const incompleteBefore = snapshot(incompleteDestination)
  const controlsBefore = controlCalls.length
  const incompletePlugin = await import(pathToFileURL(path.join(incomplete, 'index.js')))
  dispose = incompletePlugin.apply(ctx, { dest: incompleteDestination, port: main.port, autoStart: false, wireClients: false })
  await new Promise(resolve => setTimeout(resolve, 650))
  assertUnchanged(incompleteDestination, incompleteBefore)
  assert.equal(controlCalls.length, controlsBefore)
  assert.ok(read(path.join(incompleteDestination, 'plugin.log')).includes('required gateway payload missing: safe_gateway.ps1'))
  dispose()

  // Use the real authenticated HTTP drain protocol. Files stay old while the
  // listener remains open, then update only after the controller confirms exit.
  const drainScenario = async (label, mode) => {
    const directory = legacyDirectory(label)
    const server = http.createServer((req, res) => {
      if (req.url === '/healthz') return res.end(JSON.stringify({ ok: true, service: 'xcapi-gateway',
        port: server.address().port, up_port: 443, capabilities: ['drain-v1', 'managed-retry-v1'] }))
      assert.equal(req.url, '/__gateway/drain')
      assert.equal(req.headers['x-xcapi-control'], 'offline-control-token')
      res.writeHead(202); res.end('{}'); drained()
    })
    servers.push(server)
    server.listen(0, '127.0.0.1'); await once(server, 'listening')
    const port = server.address().port
    json(path.join(directory, 'gateway_config.json'), { listen_port: port, up_port: 443, preserve: label })
    put(path.join(directory, 'control.token'), 'offline-control-token')
    const before = snapshot(directory)
    controlHandlers.set(directory, 'real')
    let drained
    const drainRequested = new Promise(resolve => { drained = resolve })
    finished = waitControl(directory)
    let intervalReady
    const bootReady = new Promise(resolve => { intervalReady = resolve })
    onInterval = intervalReady
    dispose = apply(ctx, { dest: directory, port, autoStart: false, wireClients: false, fixToolArgs: false, fixStreamTimeout: false })
    await drainRequested
    assertUnchanged(directory, before)
    if (mode === 'dispose') dispose()
    if (mode === 'pending') {
      await finished; await flush()
      assertUnchanged(directory, before)
      assert.ok(read(path.join(directory, 'plugin.log')).includes('pending'))
    }
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
    if (mode === 'update') {
      await finished; await bootReady; await flush()
      for (const name of ['gateway.py', 'run.py', 'lifecycle.py']) {
        assert.deepEqual(fs.readFileSync(path.join(directory, name)), fs.readFileSync(path.join(payload, name)))
      }
      assert.deepEqual(fs.readFileSync(path.join(directory, 'gateway_config.json')), before['gateway_config.json'])
    } else {
      await flush()
      assertUnchanged(directory, before)
    }
    dispose()
  }
  await drainScenario('cooperative-update', 'update')
  await drainScenario('pending-update', 'pending')
  await drainScenario('disposed-update', 'dispose')
  console.log('PASS: read-only routes, retry lifecycle, state preservation, cold install, real legacy refusal, real drain/pending/dispose guards')
} finally {
  dispose?.()
  globalThis.setInterval = originalInterval
  os.homedir = originalHome
  childProcess.spawn = originalSpawn
  syncBuiltinESMExports()
  for (const fixture of fixtures) put(fixture.release, 'release')
  await Promise.all(fixtures.map(({ child }) => child.exitCode !== null ? Promise.resolve() : once(child, 'close')))
  for (const [key, value] of Object.entries(environment)) {
    if (value === undefined) delete process.env[key]
    else process.env[key] = value
  }
  await Promise.all(servers.map(server => new Promise(resolve => {
    server.closeAllConnections(); server.close(resolve)
  })))
  await Promise.all(controlChildren.map(({ closed }) => closed))
  assert.equal(path.dirname(root), path.resolve(os.tmpdir()))
  assert.ok(path.basename(root).startsWith('xcapi-routes-'))
  fs.rmSync(root, { recursive: true, force: true })
}
