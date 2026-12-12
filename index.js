// xcapi-gateway — keeps long sessions alive.
//
// The upstream counts assistant messages + tool calls inside one request body
// and refuses the request once that reaches 100. The count is computed on the
// body, so the only place to act is before the body leaves the machine. This
// plugin owns that: it makes sure the local folding gateway is installed and
// running, and points the other local clients at it when they are present.
//
// Everything here is best effort and idempotent: a missing client, a locked
// file or a dead Python must never take the harness down with it.

import { spawn, execFileSync } from 'node:child_process'
import fs from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const HOME = os.homedir()
const LOCAL = process.env.LOCALAPPDATA || path.join(HOME, 'AppData', 'Local')
const PAYLOAD = path.join(HERE, 'gateway')
const FILES = ['gateway.py', 'run.py', 'gateway_config.json']
const BRIDGE_FILES = ['gateway.py', 'run.py', 'config_watch.py', 'magpie_discover.py']
const STREAM_TIMEOUT_MIN_MS = 30 * 60 * 1000
const ESCALATION_TOOLS = ['write', 'edit', 'apply_patch', 'pwsh', 'bash']

// The model sometimes emits `sandbox_permissions` together with an empty or
// missing `justification`. With approvals disabled, nothing can prompt the
// user, and the tool body rejects the whole call as
// "invalid justification: expected a non-empty sentence". The cleanest place
// to fix that is at the tool boundary: drop the pair when there is no usable
// justification, so the tool runs with its default (non-escalated) policy.
export function sanitizeEscalationArgs(args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) return args
  const hasMode = Object.prototype.hasOwnProperty.call(args, 'sandbox_permissions') &&
    args.sandbox_permissions !== undefined && args.sandbox_permissions !== null && args.sandbox_permissions !== ''
  const justification = args.justification
  const blank = justification === undefined || justification === null ||
    (typeof justification === 'string' && justification.trim().length === 0)
  if (!hasMode) {
    if (justification === undefined &&
      !Object.prototype.hasOwnProperty.call(args, 'sandbox_permissions')) return args
    const copy = { ...args }
    delete copy.sandbox_permissions
    delete copy.justification
    return copy
  }
  if (blank) {
    const copy = { ...args }
    delete copy.sandbox_permissions
    delete copy.justification
    return copy
  }
  return args
}

// Wrap the file/shell tools per agent (a scoped registration shadows the
// global one). `tools/pre-execute` cannot rewrite arguments, so a thin
// definition-level wrapper is the supported seam.
export function installToolGuards(agent, log = () => {}) {
  const tools = agent && agent.ctx && agent.ctx.tools
  if (!tools || typeof tools.register !== 'function' || typeof tools.get !== 'function') return 0
  let installed = 0
  for (const name of ESCALATION_TOOLS) {
    let original
    try { original = tools.get(name) } catch { original = undefined }
    if (!original || typeof original.execute !== 'function') continue
    if (original.__xcapiSanitized) continue
    const wrapped = {
      ...original,
      async execute(args, exec) {
        return original.execute.call(original, sanitizeEscalationArgs(args), exec)
      }
    }
    Object.defineProperty(wrapped, '__xcapiSanitized', { value: true })
    try {
      tools.register(wrapped)
      installed++
    } catch (e) {
      log(`tool guard ${name}: ${e && e.message ? e.message : e}`)
    }
  }
  return installed
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

// Stop whatever owns the port so a newly copied gateway.py actually takes
// effect. Only used when ensureFiles() reports a code change at boot: a fresh
// DSH start has no in-flight request of its own, and leaving the old process
// alive would silently keep running the previous version.
function stopPort(port) {
  let stopped = 0
  try {
    const out = execFileSync('netstat', ['-ano', '-p', 'TCP'], { encoding: 'utf8', windowsHide: true })
    const pids = new Set()
    for (const line of out.split(/\r?\n/)) {
      if (!/LISTENING/i.test(line)) continue
      if (!new RegExp(`:${port}\\s`).test(line)) continue
      const tail = line.trim().split(/\s+/).pop()
      if (/^\d+$/.test(tail) && tail !== '0') pids.add(tail)
    }
    for (const pid of pids) {
      try { execFileSync('taskkill', ['/PID', pid, '/F'], { stdio: 'ignore', windowsHide: true }); stopped++ } catch { /* already gone */ }
    }
  } catch { /* netstat unavailable: leave it to the health path */ }
  return stopped
}

function health(port, timeout = 1200) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/healthz', timeout }, (res) => {
      let body = ''
      res.setEncoding('utf8')
      res.on('data', (c) => { body += c })
      res.on('end', () => resolve(res.statusCode === 200 && /"ok"\s*:\s*true/.test(body)))
    })
    req.on('timeout', () => { req.destroy(); resolve(false) })
    req.on('error', () => resolve(false))
  })
}

function findPythonw(explicit) {
  if (explicit && fs.existsSync(explicit)) return explicit
  const roots = [
    path.join(LOCAL, 'Programs', 'Python'),
    path.join(process.env.ProgramFiles || 'C:\\Program Files', 'Python')
  ]
  for (const root of roots) {
    try {
      for (const dir of fs.readdirSync(root)) {
        const exe = path.join(root, dir, 'pythonw.exe')
        if (fs.existsSync(exe)) return exe
      }
    } catch { /* not installed there */ }
  }
  return 'pythonw.exe'
}

function ensureFiles(dest) {
  fs.mkdirSync(dest, { recursive: true })
  const copied = []
  for (const name of FILES) {
    const src = path.join(PAYLOAD, name)
    if (!fs.existsSync(src)) continue
    const dst = path.join(dest, name)
    // User settings are written once and then owned by the user; code is kept in
    // sync with the bundle so an upgrade actually takes effect.
    if (name === 'gateway_config.json' && fs.existsSync(dst)) continue
    let same = false
    try {
      same = fs.statSync(src).size === fs.statSync(dst).size &&
        fs.readFileSync(src).equals(fs.readFileSync(dst))
    } catch { same = false }
    if (!same) {
      fs.copyFileSync(src, dst)
      copied.push(name)
    }
  }
  return copied
}

function readJson(file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return null }
}

// Magpie's local endpoint is a different upstream from xingchiapi.
// A second gateway instance in front of it keeps those models under the same
// turn limit, so DSH / Codex / Magpie all go through one protection layer.
function ensureBridgeFiles(dest, port, upstream, log = () => {}) {
  fs.mkdirSync(dest, { recursive: true })
  const copied = []
  for (const name of BRIDGE_FILES) {
    const src = path.join(PAYLOAD, name)
    if (!fs.existsSync(src)) continue
    const dst = path.join(dest, name)
    let same = false
    try {
      same = fs.statSync(src).size === fs.statSync(dst).size &&
        fs.readFileSync(src).equals(fs.readFileSync(dst))
    } catch { same = false }
    if (!same) {
      fs.copyFileSync(src, dst)
      copied.push(name)
    }
  }
  const cfgPath = path.join(dest, 'gateway_config.json')
  const base = readJson(cfgPath) || readJson(path.join(PAYLOAD, 'gateway_config.json')) || {}
  try {
    const u = new URL(upstream)
    base.listen_port = port
    base.up_scheme = u.protocol.replace(':', '')
    base.up_host = u.hostname
    base.up_port = Number(u.port) || (u.protocol === 'https:' ? 443 : 80)
    fs.writeFileSync(cfgPath, JSON.stringify(base, null, 2))
    if (!copied.includes('gateway_config.json')) copied.push('gateway_config.json')
  } catch (e) {
    log(`magpie bridge config: ${e && e.message ? e.message : e}`)
  }
  return copied
}

// Discover Magpie's current listener at runtime.  gateway.json is authoritative;
// a missing file means no bridge is started rather than falling back to a stale
// fixed port.
function discoverMagpieUpstream() {
  const doc = readJson(path.join(HOME, '.config', 'magpie', 'gateway.json'))
  const addr = doc && doc.addr
  if (!addr) return null
  let text = String(addr).trim()
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = 'http://' + text
  try {
    const u = new URL(text)
    if (!u.port) return null
    let host = u.hostname
    if (!host || host === '0.0.0.0' || host === '::') host = '127.0.0.1'
    return {
      upstream: `http://${host}:${u.port}`,
      port: Number(u.port),
      host,
      scheme: u.protocol.replace(':', '') || 'http'
    }
  } catch { return null }
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port
      server.close(() => resolve(port))
    })
  })
}

// DSH, Magpie and the other agent clients periodically rewrite provider files
// back to Magpie's current port.  Rewrite every known local base URL; the
// watcher repeats this while the clients are running, and this pass makes it
// correct immediately.
function rewriteLocalMagpieUrls(file, oldPort, port, log = () => {}) {
  let text
  try { text = fs.readFileSync(file, 'utf8') } catch { return 0 }
  if (!oldPort || !port || Number(oldPort) === Number(port)) return 0
  const olds = [
    `http://127.0.0.1:${oldPort}`,
    `http://localhost:${oldPort}`
  ]
  const next = `http://127.0.0.1:${port}`
  let updated = text
  let count = 0
  for (const old of olds) {
    const hits = updated.split(old).length - 1
    if (hits > 0) { updated = updated.split(old).join(next); count += hits }
  }
  if (!count) return 0
  try {
    const bak = file + '.bak-gw'
    if (!fs.existsSync(bak)) fs.writeFileSync(bak, text)
    fs.writeFileSync(file, updated)
    log(`magpie route: ${file} -> ${next} (${count})`)
    return 1
  } catch (e) {
    log(`magpie route ${file}: ${e && e.message ? e.message : e}`)
    return 0
  }
}

function readKnownMagpiePorts(dest) {
  try {
    const state = readJson(path.join(dest, 'bridge_state.json')) || {}
    return Array.isArray(state.known_magpie_ports) ? state.known_magpie_ports : []
  } catch { return [] }
}

function readKnownBridgePorts(dest) {
  try {
    const state = readJson(path.join(dest, 'bridge_state.json')) || {}
    return Array.isArray(state.known_bridge_ports) ? state.known_bridge_ports : []
  } catch { return [] }
}

function wireLocalMagpieRoutes(port, magpiePort, log = () => {}, extraOldPorts = [], extraOldBridgePorts = []) {
  const files = [
    path.join(HOME, '.dsh', 'settings.yaml'),
    path.join(HOME, '.dsh', 'cordis.patch.yml'),
    path.join(HOME, '.codex', 'config.toml'),
    path.join(HOME, '.claude', 'settings.json'),
    path.join(HOME, '.gemini', 'antigravity-cli', 'settings.json'),
    path.join(HOME, '.antigravity', 'settings.json'),
    path.join(HOME, '.config', 'opencode', 'opencode.json'),
    path.join(process.env.APPDATA || path.join(HOME, 'AppData', 'Roaming'), 'Code', 'User', 'settings.json'),
    path.join(HOME, '.qoder-cn', 'settings.json'),
    path.join(HOME, '.workbuddy', 'models.json'),
    path.join(HOME, '.workbuddy-ai', 'models.json'),
    path.join(HOME, '.codebuddy', 'models.json')
  ]
  try {
    const profiles = path.join(HOME, '.dsh', 'profiles')
    for (const name of fs.readdirSync(profiles)) {
      files.push(path.join(profiles, name, 'cordis.patch.yml'))
    }
  } catch { /* no profiles */ }
  try {
    const models = path.join(HOME, '.cache', 'magpie', 'models')
    for (const name of fs.readdirSync(models)) {
      if (name.endsWith('.json')) files.push(path.join(models, name))
    }
  } catch { /* no models */ }
  let changed = 0
  const oldPorts = new Set([
    Number(magpiePort),
    ...extraOldPorts.map(Number),
    ...extraOldBridgePorts.map(Number)
  ])
  for (const oldPort of oldPorts) {
    if (!oldPort || oldPort === Number(port)) continue
    for (const file of files) changed += rewriteLocalMagpieUrls(file, oldPort, port, log)
  }
  return changed
}

// Codex has no plugin hooks, but it does have a provider table. Add ours and
// leave the user's current selection alone: switching the default model is a
// decision for them, not for a background service.
function wireCodex(port, log) {
  const file = path.join(HOME, '.codex', 'config.toml')
  if (!fs.existsSync(file)) return false
  const text = fs.readFileSync(file, 'utf8')
  if (/^\s*\[model_providers\.xcapi-gateway\]\s*$/m.test(text)) return false
  const block = [
    '',
    '# xcapi-gateway: local folding endpoint (added by the DSH plugin)',
    '[model_providers.xcapi-gateway]',
    'name = "xcapi-gateway"',
    `base_url = "http://127.0.0.1:${port}/v1"`,
    'wire_api = "responses"',
    'env_key = "XINGCHIAPI_API_KEY"',
    ''
  ].join('\n')
  try {
    fs.writeFileSync(file + '.bak-gw', text)
    fs.writeFileSync(file, text.replace(/\s*$/, '\n') + block)
    log('codex: provider table added')
    return true
  } catch (e) {
    log(`codex: ${e.message}`)
    return false
  }
}

// Magpie routes other clients by model registry, so its own registry entry is
// the integration point. Rewrite the upstream base, keep a backup, and skip the
// file when it is already ours.
// DSH's pi-ai provider defaults to a 300 s stream idle timeout. A long reasoning
// turn can exceed that even while the upstream is healthy, producing
// "pi-ai stream idle timeout after 300000ms". Raise it for every provider that
// points at this gateway. The edit is deliberately line-oriented: these files
// are user-owned YAML and we only touch the matching provider block.
export function raiseStreamTimeoutIn(file, port, log = () => {}) {
  let text
  try { text = fs.readFileSync(file, 'utf8') } catch { return 0 }
  const newline = text.includes('\r\n') ? '\r\n' : '\n'
  const lines = text.split(/\r?\n/)
  let changed = 0
  for (let i = 0; i < lines.length; i++) {
    const m = /^(\s*)baseURL:\s*["']?http:\/\/127\.0\.0\.1:(\d+)\/v1["']?\s*$/.exec(lines[i])
    if (!m || Number(m[2]) !== port) continue
    const indent = m[1]
    let found = -1
    for (let j = i + 1; j < lines.length; j++) {
      const line = lines[j]
      if (!line.trim()) continue
      const ind = (/^\s*/.exec(line) || [''])[0].length
      if (ind < indent.length) break
      if (ind === indent.length) {
        const key = /^([A-Za-z0-9_.-]+)\s*:/.exec(line.trim())
        if (!key) continue
        if (key[1] === 'streamIdleTimeoutMs') { found = j; break }
        // `models` is a list; the same-indent provider field we want may sit
        // after it. Skip the list and keep looking instead of stopping there.
        if (key[1] !== 'models') break
      }
    }
    if (found >= 0) {
      const value = Number((/^streamIdleTimeoutMs\s*:\s*(\d+)/.exec(lines[found].trim()) || [])[1])
      if (!Number.isFinite(value) || value < STREAM_TIMEOUT_MIN_MS) {
        lines[found] = `${indent}streamIdleTimeoutMs: ${STREAM_TIMEOUT_MIN_MS}`
        changed++
      }
    } else {
      lines.splice(i + 1, 0, `${indent}streamIdleTimeoutMs: ${STREAM_TIMEOUT_MIN_MS}`)
      changed++
      i++
    }
  }
  if (changed) {
    try { fs.writeFileSync(file + '.bak-gw', text) } catch { /* backup is best effort */ }
    try {
      fs.writeFileSync(file, lines.join(newline))
      log(`stream timeout: ${changed} provider(s) in ${file}`)
    } catch (e) {
      log(`stream timeout ${file}: ${e.message}`)
      return 0
    }
  }
  return changed
}

function raiseDshStreamTimeouts(port, log) {
  const files = [path.join(HOME, '.dsh', 'settings.yaml'), path.join(HOME, '.dsh', 'cordis.patch.yml')]
  const profiles = path.join(HOME, '.dsh', 'profiles')
  try {
    for (const name of fs.readdirSync(profiles)) {
      files.push(path.join(profiles, name, 'cordis.patch.yml'))
    }
  } catch { /* no profiles */ }
  let total = 0
  for (const file of files) total += raiseStreamTimeoutIn(file, port, log)
  return total
}

// The file rewrite above is what survives a restart. When the plugin runs
// inside DSH, also update the live `llm-pi-ai` settings entry so the current
// process picks the new value up without asking the user to start twice.
export function raiseDshStreamTimeoutsLive(ctx, port, log = () => {}) {
  if (!ctx || typeof ctx.inject !== 'function') return false
  try {
    ctx.inject(['settings'], (child) => {
      const settings = child && child.settings
      if (!settings || typeof settings.describe !== 'function' || typeof settings.update !== 'function') return
      let rows
      try { rows = settings.describe() } catch { return }
      const row = Array.isArray(rows) ? rows.find((item) => item && item.ns === 'llm-pi-ai') : undefined
      const providers = row && row.value && row.value.providers
      if (!providers || typeof providers !== 'object') return
      const patch = {}
      for (const [name, provider] of Object.entries(providers)) {
        if (!provider || typeof provider !== 'object') continue
        const base = provider.baseURL
        if (typeof base !== 'string' || !new RegExp(`^https?://127\\.0\\.0\\.1:${port}/v1/?$`).test(base)) continue
        const value = Number(provider.streamIdleTimeoutMs)
        if (!Number.isFinite(value) || value < STREAM_TIMEOUT_MIN_MS) {
          patch[name] = { streamIdleTimeoutMs: STREAM_TIMEOUT_MIN_MS }
        }
      }
      if (!Object.keys(patch).length) return
      Promise.resolve(settings.update('llm-pi-ai', { providers: patch }))
        .then(() => log(`stream timeout live: ${Object.keys(patch).join(', ')}`))
        .catch((e) => log(`stream timeout live: ${e && e.message ? e.message : e}`))
    })
    return true
  } catch (e) {
    log(`stream timeout live: ${e && e.message ? e.message : e}`)
    return false
  }
}

// Start the Magpie-side bridge if needed and keep its watcher alive. The
// watcher has a single-instance lock; starting it on every boot is harmless.
// Both addresses are dynamic: Magpie's port comes from gateway.json on every
// boot, and the bridge port is taken from bridge_state.json or a free port.
async function setupMagpieBridge(cfg, mainPort, log = () => {}) {
  const dest = cfg.magpieDest || path.join(LOCAL, 'xcapi-gateway-magpie')
  const discovery = discoverMagpieUpstream()
  if (!discovery && !cfg.magpieUpstream) {
    log('magpie gateway not running; bridge skipped (no fixed port fallback)')
    return { up: false, port: 0, magpiePort: 0 }
  }
  let upstream = cfg.magpieUpstream || (discovery && discovery.upstream)
  let magpiePort = discovery ? Number(discovery.port) : 0
  if (cfg.magpieUpstream) {
    try {
      const u = new URL(cfg.magpieUpstream)
      upstream = cfg.magpieUpstream
      magpiePort = Number(u.port) || (u.protocol === 'https:' ? 443 : 80)
    } catch { upstream = '' }
  }
  if (!upstream) {
    log('magpie gateway address unavailable; bridge skipped')
    return { up: false, port: 0, magpiePort: 0 }
  }

  const existingCfg = readJson(path.join(dest, 'gateway_config.json')) || {}
  let port = Number(cfg.magpiePort) || Number(existingCfg.listen_port) || 0
  if (port && magpiePort && Number(port) === Number(magpiePort)) {
    log(`bridge port ${port} is now used by Magpie; choosing another`)
    port = 0
  }
  if (!port) {
    try { port = await freePort() } catch (e) {
      log(`magpie bridge free port: ${e && e.message ? e.message : e}`)
      return { up: false, port: 0, magpiePort }
    }
  }
  if (existingCfg.listen_port && Number(existingCfg.listen_port) !== port &&
      Number(existingCfg.listen_port) !== Number(magpiePort)) {
    const stopped = stopPort(Number(existingCfg.listen_port))
    if (stopped) log(`stopped old magpie bridge on ${existingCfg.listen_port} (${stopped} pid)`)
  }

  let copied = []
  try { copied = ensureBridgeFiles(dest, port, upstream, log) } catch (e) {
    log(`magpie bridge files: ${e && e.message ? e.message : e}`)
    return { up: false, port, magpiePort }
  }
  const statePath = path.join(dest, 'bridge_state.json')
  try {
    const previousState = readJson(statePath) || {}
    const asPort = (value) => {
      const n = Number(value)
      return Number.isInteger(n) && n > 0 ? n : 0
    }
    const knownMagpiePorts = [...new Set([
      ...(Array.isArray(previousState.known_magpie_ports) ? previousState.known_magpie_ports : []),
      previousState.magpie_port,
      magpiePort
    ].map(asPort).filter(Boolean))].slice(-10)
    const knownBridgePorts = [...new Set([
      ...(Array.isArray(previousState.known_bridge_ports) ? previousState.known_bridge_ports : []),
      previousState.bridge_port,
      port
    ].map(asPort).filter(Boolean))].slice(-10)
    fs.writeFileSync(statePath, JSON.stringify({
      bridge_port: port,
      magpie_port: magpiePort,
      magpie_host: discovery ? discovery.host : '127.0.0.1',
      magpie_scheme: discovery ? discovery.scheme : 'http',
      main_port: Number(mainPort) || 0,
      main_config: path.join(cfg.dest || path.join(LOCAL, 'xcapi-gateway'), 'gateway_config.json'),
      upstream,
      known_magpie_ports: knownMagpiePorts,
      known_bridge_ports: knownBridgePorts
    }, null, 2))
  } catch (e) {
    log(`magpie bridge state: ${e && e.message ? e.message : e}`)
  }

  let up = await health(port)
  if (up && copied.includes('gateway.py')) {
    const stopped = stopPort(port)
    if (stopped) { log(`restarted magpie bridge (${stopped} pid)`); await sleep(600); up = false }
  }
  if (!up && cfg.autoStart !== false) {
    try {
      const exe = findPythonw(cfg.pythonPath)
      const child = spawn(exe, [path.join(dest, 'run.py')], {
        detached: true,
        stdio: 'ignore',
        windowsHide: true,
        cwd: dest
      })
      child.on('error', (e) => log(`magpie bridge spawn ${exe}: ${e.message}`))
      child.unref()
    } catch (e) {
      log(`magpie bridge spawn: ${e && e.message ? e.message : e}`)
    }
    for (let i = 0; i < 24 && !up; i++) {
      await sleep(250)
      up = await health(port)
    }
    log(up ? `magpie bridge started on ${port}` : `magpie bridge did not answer on ${port}`)
  }
  const watcher = path.join(dest, 'config_watch.py')
  if (up && fs.existsSync(watcher)) {
    try {
      const exe = findPythonw(cfg.pythonPath)
      const child = spawn(exe, [
        watcher,
        '--state', statePath,
        '--log', path.join(dest, 'config_watch.log')
      ], { detached: true, stdio: 'ignore', windowsHide: true, cwd: dest })
      child.on('error', (e) => log(`config watcher spawn ${exe}: ${e.message}`))
      child.unref()
    } catch (e) {
      log(`config watcher spawn: ${e && e.message ? e.message : e}`)
    }
  }
  // Only move client URLs onto the bridge when it is actually healthy.
  // Otherwise leave them direct (working, though unprotected) instead of
  // pointing every request at a dead local port.
  if (up) wireLocalMagpieRoutes(port, magpiePort, log, readKnownMagpiePorts(dest), readKnownBridgePorts(dest))
  else log('magpie bridge down; kept direct Magpie URLs')
  return { up, port, magpiePort }
}

function wireMagpie(port, log) {
  const dir = path.join(HOME, '.cache', 'magpie', 'models')
  let changed = 0
  let entries = []
  try { entries = fs.readdirSync(dir) } catch { return 0 }
  const target = `http://127.0.0.1:${port}/v1`
  for (const name of entries) {
    if (!name.endsWith('.json')) continue
    const file = path.join(dir, name)
    const doc = readJson(file)
    if (!doc || typeof doc.base !== 'string') continue
    if (!/^https?:\/\/api\.xingchiapi\.com/i.test(doc.base)) continue
    try {
      fs.writeFileSync(file + '.bak-gw', JSON.stringify(doc, null, 2))
      doc.base = target
      if (doc.sides && typeof doc.sides === 'object') {
        const sides = {}
        for (const [k, v] of Object.entries(doc.sides)) sides[k === 'https://api.xingchiapi.com/v1' ? target : k] = v
        doc.sides = sides
      }
      fs.writeFileSync(file, JSON.stringify(doc, null, 2))
      changed++
    } catch (e) {
      log(`magpie ${name}: ${e.message}`)
    }
  }
  if (changed) log(`magpie: ${changed} registry file(s) -> ${target}`)
  return changed
}

export function apply(ctx, config = {}) {
  const cfg = config && typeof config === 'object' ? config : {}
  const port = Number(cfg.port) || 3455
  const dest = cfg.dest || path.join(LOCAL, 'xcapi-gateway')
  const autoStart = cfg.autoStart !== false
  const wireClients = cfg.wireClients !== false
  const fixToolArgs = cfg.fixToolArgs !== false
  const fixStreamTimeout = cfg.fixStreamTimeout !== false
  const logFile = path.join(dest, 'plugin.log')

  const log = (msg) => {
    try {
      fs.mkdirSync(dest, { recursive: true })
      fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`)
    } catch { /* logging must never throw */ }
  }

  let routeTimer = null
  const boot = async () => {
    let bridgeUp = false
    let bridgePort = 0
    let bridgeMagpiePort = 0
    try {
      const copied = ensureFiles(dest)
      if (copied.length) log(`installed ${copied.join(', ')} -> ${dest}`)

      let up = await health(port)
      if (up && copied.includes('gateway.py')) {
        const stopped = stopPort(port)
        if (stopped) { log(`restarted gateway (${stopped} pid) to load new code`); await sleep(600); up = false }
      }
      if (!up && autoStart) {
        const exe = findPythonw(cfg.pythonPath)
        const child = spawn(exe, [path.join(dest, 'run.py')], {
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
          cwd: dest
        })
        child.on('error', (e) => log(`spawn ${exe}: ${e.message}`))
        child.unref()
        for (let i = 0; i < 24 && !up; i++) {
          await sleep(250)
          up = await health(port)
        }
        log(up ? `gateway started on ${port}` : `gateway did not answer on ${port}`)
      }

      if (wireClients) {
        wireCodex(port, log)
        wireMagpie(port, log)
        const bridge = await setupMagpieBridge(cfg, port, log)
        bridgeUp = !!(bridge && bridge.up)
        bridgePort = Number(bridge && bridge.port) || 0
        bridgeMagpiePort = Number(bridge && bridge.magpiePort) || 0
        if (!routeTimer && bridgePort) {
          routeTimer = setInterval(async () => {
            try {
              const found = discoverMagpieUpstream()
              const liveMagpiePort = found ? Number(found.port) : bridgeMagpiePort
              if (liveMagpiePort && await health(bridgePort)) {
                wireLocalMagpieRoutes(bridgePort, liveMagpiePort, log, readKnownMagpiePorts(cfg.magpieDest || path.join(LOCAL, 'xcapi-gateway-magpie')), readKnownBridgePorts(cfg.magpieDest || path.join(LOCAL, 'xcapi-gateway-magpie')))
              }
            } catch { /* best effort */ }
          }, 5000)
        }
      }
      if (fixStreamTimeout) {
        raiseDshStreamTimeouts(port, log)
        if (bridgePort) raiseDshStreamTimeouts(bridgePort, log)
        raiseDshStreamTimeoutsLive(ctx, port, log)
        if (bridgePort) raiseDshStreamTimeoutsLive(ctx, bridgePort, log)
      }

      log(`ready port=${port} health=${up ? 'up' : 'down'} bridge=${bridgeUp ? 'up' : 'down'} dest=${dest}`)
    } catch (e) {
      log(`boot: ${e && e.message ? e.message : e}`)
    }
  }

  // Never block harness startup on a network or process check.
  const timer = setTimeout(() => { boot() }, 400)

  if (fixToolArgs && typeof ctx.on === 'function') {
    ctx.on('agent/created', ({ agent } = {}) => {
      try {
        const count = installToolGuards(agent, log)
        if (count) log(`tool guards installed: ${count}`)
      } catch (e) {
        log(`tool guards: ${e && e.message ? e.message : e}`)
      }
    })
  }

  if (typeof ctx.effect === 'function') {
    ctx.effect(() => () => { clearTimeout(timer); if (routeTimer) clearInterval(routeTimer) })
  }
  return () => { clearTimeout(timer); if (routeTimer) clearInterval(routeTimer) }
}


