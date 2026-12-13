// Offline integration: no production homes, process launches, or fixed ports.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL, fileURLToPath } from 'node:url'
import { createHash } from 'node:crypto'
import { once } from 'node:events'

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'xcapi-routes-'))
const source = process.env.XCAPI_TEST_GATEWAY || fileURLToPath(new URL('../gateway', import.meta.url))
const servers = []
const originalInterval = globalThis.setInterval
const originalHome = os.homedir
const put = (file, text) => {
  fs.mkdirSync(path.dirname(file), { recursive: true })
  fs.writeFileSync(file, text)
}
const read = file => fs.readFileSync(file, 'utf8')
const digest = text => createHash('sha256').update(text).digest('hex')
const readJson = file => JSON.parse(read(file))
const json = (file, doc) => put(file, JSON.stringify(doc))
async function listener(up) {
  const server = http.createServer((req, res) => {
    server.onCheck?.()
    res.end(JSON.stringify(server.answer))
  })
  servers.push(server)
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  server.port = server.address().port
  server.answer = { service: 'xcapi-gateway', port: server.port, up_port: up, ok: true }
  return server
}
let dispose
try {
  os.homedir = () => root
  process.env.APPDATA = path.join(root, 'roaming')
  process.env.LOCALAPPDATA = path.join(root, 'local')
  const { apply } = await import(pathToFileURL(path.resolve(source, '../index.js')))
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
  const url = port => `http://127.0.0.1:${port}/v1`
  const initial = `\uFEFFprovider:\r\n  baseURL: ${prefix}/v1\r\n# ${prefix}0/v1 ${url(main.port)}\r\n`
  put(profile, initial)
  put(codex, 'model = "offline"\n')
  const originalModel = '\uFEFF{ "base": "https://api.xingchiapi.com/v1" }\n'
  put(model, originalModel)
  json(statePath, { known_bridge_ports: [main.port] })
  let refresh, ready
  const started = new Promise(resolve => { ready = resolve })
  globalThis.setInterval = (fn, delay, ...args) => {
    if (delay === 5000) { refresh = fn; ready(); return null }
    return originalInterval(fn, delay, ...args)
  }
  dispose = apply({}, { port: main.port, magpiePort: first.port, autoStart: false,
    magpieUpstream: prefix, magpieDest, dest })
  const timeout = setTimeout(() => ready(), 5000)
  await started
  clearTimeout(timeout)
  assert.ok(refresh, read(path.join(dest, 'plugin.log')))
  assert.equal(readJson(statePath).fixed_upstream, true)
  assert.equal(readJson(statePath).auto_start, false)
  assert.equal(readJson(statePath).magpie_host, 'localhost')
  assert.equal(read(profile + '.bak-gw'), initial)
  assert.equal(read(model + '.bak-gw'), originalModel)
  assert.ok(read(model).includes(url(main.port)))
  assert.ok(read(codex).includes(url(main.port)))
  const routed = read(profile)
  assert.ok(routed.includes(url(first.port)))
  assert.ok(routed.includes('streamIdleTimeoutMs: 1800000'))
  assert.ok(routed.includes(`${prefix}0/v1 ${url(main.port)}`))
  assert.equal(read(profile + '.bak-gw.sha256'), `${digest(initial)} ${digest(routed)}`)
  // Both ports remain open. Simulate migration during an outstanding health request.
  first.onCheck = () => {
    json(configPath, { ...readJson(configPath), listen_port: second.port })
    json(statePath, { ...readJson(statePath), bridge_port: second.port, bridge_ready: true })
  }
  await refresh()
  assert.equal(read(profile), routed)
  second.answer.up_port = main.port
  await refresh()
  assert.equal(read(profile), routed)
  second.answer.up_port = upstream
  await refresh()
  assert.equal(read(profile), routed.replace(url(first.port), url(second.port)))
  assert.equal(read(profile + '.bak-gw'), initial)
  assert.equal(read(profile + '.bak-gw.sha256'), `${digest(initial)} ${digest(read(profile))}`)
  fs.appendFileSync(profile, `# user edit ${prefix}/v1\r\n`)
  await refresh()
  assert.ok(read(profile).includes('# user edit ' + url(second.port)))
  assert.equal(read(profile + '.bak-gw.sha256'), 'modified')
  assert.equal(read(profile + '.bak-gw'), initial)
  dispose()
  put(profile, initial)
  await refresh()
  assert.equal(read(profile), initial)
  console.log('PASS: isolated plugin boot, health, live migration, receipts, edit protection and disposal')
} finally {
  dispose?.()
  globalThis.setInterval = originalInterval
  os.homedir = originalHome
  for (const s of servers) { s.closeAllConnections(); s.close() }
  assert.equal(path.dirname(root), path.resolve(os.tmpdir()))
  assert.ok(path.basename(root).startsWith('xcapi-routes-'))
  fs.rmSync(root, { recursive: true, force: true })
}
