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

import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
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

// Only the supervisor may stop its own child. A busy port is not proof of ownership.
function health(port, upstreamPort, timeout = 1200) {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port, path: '/healthz', timeout }, (res) => {
      let body = ''
      res.setEncoding('utf8')
      res.on('error', () => resolve(false))
      res.on('data', (c) => {
        body += c
        if (body.length > 4096) { res.destroy(); resolve(false) }
      })
      res.on('end', () => {
        try {
          const info = JSON.parse(body)
          resolve(res.statusCode === 200 && info.ok === true && info.service === 'xcapi-gateway' &&
            info.port === port && info.up_port === upstreamPort)
        } catch { resolve(false) }
      })
    })
    const deadline = setTimeout(() => { req.destroy(); resolve(false) }, timeout)
    req.on('close', () => clearTimeout(deadline))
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

function ensureFiles(dest, port) {
  fs.mkdirSync(dest, { recursive: true })
  const copied = []
  for (const name of FILES) {
    const src = path.join(PAYLOAD, name)
    if (!fs.existsSync(src)) continue
    const dst = path.join(dest, name)
    // User settings are written once and then owned by the user; code is kept in
    // sync with the bundle so an upgrade actually takes effect.
    if (name === 'gateway_config.json') {
      if (!fs.existsSync(dst)) {
        writeJson(dst, { ...readJson(src), listen_port: port })
        copied.push(name)
      }
      continue
    }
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
  try { return JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '')) } catch { return null }
}

function writeJson(file, value) {
  const temp = `${file}.${process.pid}.tmp`
  fs.writeFileSync(temp, JSON.stringify(value, null, 2))
  fs.renameSync(temp, file)
}

// All three writers share the same first-backup and last-write receipt.
function saveClientText(file, original, updated) {
  const digest = value => createHash('sha256').update(value).digest('hex')
  const raw = Buffer.from(original)
  const backup = file + '.bak-gw'
  const record = backup + '.sha256'
  if (!fs.readFileSync(file).equals(raw)) throw new Error('unreadable UTF-8 or concurrent edit')
  if (!fs.existsSync(backup)) fs.writeFileSync(backup, raw, { flag: 'wx' })
  const first = digest(fs.readFileSync(backup))
  const before = digest(raw)
  const previous = fs.existsSync(record) ? fs.readFileSync(record, 'ascii').trim() : ''
  const trusted = first === before || previous === `${first} ${before}`
  if (!fs.readFileSync(file).equals(raw)) throw new Error('concurrent edit')
  if (!trusted) fs.writeFileSync(record, 'modified')
  fs.writeFileSync(file, updated)
  if (trusted) fs.writeFileSync(record, `${first} ${digest(updated)}`)
}

// Magpie's local endpoint is a different upstream from xingchiapi.
// A second gateway instance in front of it keeps those models under the same
// turn limit, so DSH / Codex / Magpie all go through one protection layer.
function ensureBridgeFiles(dest, port, upstream) {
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
  const base = readJson(fs.existsSync(cfgPath) ? cfgPath : path.join(PAYLOAD, 'gateway_config.json'))
  if (!base) throw new Error('cannot read bridge config')
  const u = new URL(upstream)
  base.listen_host = '127.0.0.1'
  base.listen_port = port
  base.up_scheme = u.protocol.replace(':', '')
  base.up_host = u.hostname
  base.up_port = Number(u.port) || (u.protocol === 'https:' ? 443 : 80)
  writeJson(cfgPath, base)
  copied.push('gateway_config.json')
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
      upstream: `${u.protocol}//${host}:${u.port}`,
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
  const next = `http://127.0.0.1:${port}`
  let count = 0
  const pattern = new RegExp(`http://(?:127\\.0\\.0\\.1|localhost):${oldPort}(?![\\w.:@-])`, 'g')
  const updated = text.replace(pattern, () => { count++; return next })
  if (!count) return 0
  try {
    saveClientText(file, text, updated)
    log(`magpie route: ${file} -> ${next} (${count})`)
    return 1
  } catch (e) {
    log(`magpie route ${file}: ${e && e.message ? e.message : e}`)
    return 0
  }
}

async function refreshBridgeRoutes(dest, mainPort, log, active) {
  const statePath = path.join(dest, 'bridge_state.json')
  const configPath = path.join(dest, 'gateway_config.json')
  const state = readJson(statePath)
  const config = readJson(configPath)
  if (!state || !config || state.bridge_ready === false) return 0
  const port = Number(state.bridge_port)
  const magpiePort = Number(state.magpie_port)
  if (!port || !magpiePort || port === magpiePort || port === mainPort ||
      port !== Number(config.listen_port) || magpiePort !== Number(config.up_port) ||
      Number(state.main_port) !== mainPort || !await health(port, magpiePort)) return 0
  // A watcher can migrate the bridge while /healthz is in flight.
  if (!active() || JSON.stringify(state) !== JSON.stringify(readJson(statePath)) ||
      JSON.stringify(config) !== JSON.stringify(readJson(configPath))) return 0
  wireLocalMagpieRoutes(port, state, log)
  return port
}

function wireLocalMagpieRoutes(port, state, log) {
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
    Number(state.magpie_port),
    ...(state.known_magpie_ports || []).map(Number),
    ...(state.known_bridge_ports || []).map(Number)
  ])
  for (const oldPort of oldPorts) {
    if (!Number.isInteger(oldPort) || oldPort <= 0 || oldPort > 65535 ||
        oldPort === port || oldPort === Number(state.main_port)) continue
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
    saveClientText(file, text, text.replace(/\s*$/, '\n') + block)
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
    try {
      saveClientText(file, text, lines.join(newline))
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
async function setupMagpieBridge(cfg, mainPort, log, active) {
  const dest = cfg.magpieDest || path.join(LOCAL, 'xcapi-gateway-magpie')
  const discovery = discoverMagpieUpstream()
  if (!discovery && !cfg.magpieUpstream) {
    log('magpie gateway not running; bridge skipped (no fixed port fallback)')
    return null
  }
  let endpoint
  try { endpoint = new URL(cfg.magpieUpstream || discovery.upstream) } catch { /* unavailable */ }
  if (!endpoint || !['http:', 'https:'].includes(endpoint.protocol)) {
    log('magpie gateway address unavailable; bridge skipped')
    return null
  }
  const upstream = endpoint.origin
  const magpiePort = Number(endpoint.port) || (endpoint.protocol === 'https:' ? 443 : 80)

  const existingCfg = readJson(path.join(dest, 'gateway_config.json')) || {}
  let port = Number(cfg.magpiePort) || Number(existingCfg.listen_port) || 0
  while (!Number.isInteger(port) || port <= 0 || port > 65535 || port === magpiePort || port === mainPort) {
    port = await freePort()
    if (!active()) return null
  }
  const statePath = path.join(dest, 'bridge_state.json')
  try {
    const previousState = fs.existsSync(statePath) ? readJson(statePath) : {}
    if (!previousState) throw new Error('cannot read existing bridge state')
    ensureBridgeFiles(dest, port, upstream)
    const asPort = (value) => {
      const n = Number(value)
      return Number.isInteger(n) && n > 0 && n <= 65535 ? n : 0
    }
    const knownMagpiePorts = [...new Set([
      ...(Array.isArray(previousState.known_magpie_ports) ? previousState.known_magpie_ports : []),
      previousState.magpie_port,
      magpiePort
    ].map(asPort).filter(Boolean))].slice(-10)
    const knownBridgePorts = [...new Set([
      ...(Array.isArray(previousState.known_bridge_ports) ? previousState.known_bridge_ports : []),
      previousState.bridge_port,
      existingCfg.listen_port,
      port
    ].map(asPort).filter(Boolean))].slice(-10)
    writeJson(statePath, {
      auto_start: cfg.autoStart !== false,
      fixed_upstream: Boolean(cfg.magpieUpstream),
      bridge_port: port,
      magpie_port: magpiePort,
      magpie_host: endpoint.hostname,
      magpie_scheme: endpoint.protocol.slice(0, -1),
      main_port: Number(mainPort) || 0,
      main_config: path.join(cfg.dest || path.join(LOCAL, 'xcapi-gateway'), 'gateway_config.json'),
      upstream,
      known_magpie_ports: knownMagpiePorts,
      known_bridge_ports: knownBridgePorts
    })
  } catch (e) {
    log(`magpie bridge state: ${e && e.message ? e.message : e}`)
    return null
  }

  // The watcher owns collision recovery and starts the supervisor, even on a cold boot.
  const watcher = path.join(dest, 'config_watch.py')
  if (cfg.autoStart !== false && fs.existsSync(watcher)) {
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
  return dest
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
    try {
      const text = fs.readFileSync(file, 'utf8')
      const doc = JSON.parse(text.replace(/^\uFEFF/, ''))
      if (!doc || typeof doc.base !== 'string' || !/^https?:\/\/api\.xingchiapi\.com(?:\/|$)/i.test(doc.base)) continue
      doc.base = target
      if (doc.sides && typeof doc.sides === 'object') {
        const sides = {}
        for (const [k, v] of Object.entries(doc.sides)) sides[k === 'https://api.xingchiapi.com/v1' ? target : k] = v
        doc.sides = sides
      }
      saveClientText(file, text, (text.startsWith('\uFEFF') ? '\uFEFF' : '') + JSON.stringify(doc, null, 2))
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
  let disposed = false
  const active = () => !disposed
  const boot = async () => {
    let bridgePort = 0
    try {
      const mainPath = path.join(dest, 'gateway_config.json')
      const port = Number(cfg.port) || Number(readJson(mainPath)?.listen_port) || 3455
      const copied = ensureFiles(dest, port)
      if (copied.length) log(`installed ${copied.join(', ')} -> ${dest}`)
      const main = readJson(mainPath)
      if (!main || Number(main.listen_port || port) !== port) throw new Error('main gateway config missing or port mismatch')
      const upstreamPort = Number(main.up_port) || 443
      let up = await health(port, upstreamPort)
      if (disposed) return
      if (!up && autoStart) {
        const exe = findPythonw(cfg.pythonPath)
        const child = spawn(exe, [path.join(dest, 'run.py')], {
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
          env: { ...process.env, XCAPI_GATEWAY_CONFIG: mainPath },
          cwd: dest
        })
        child.on('error', (e) => log(`spawn ${exe}: ${e.message}`))
        child.unref()
        for (let i = 0; i < 24 && !up && !disposed; i++) {
          await sleep(250)
          up = await health(port, upstreamPort)
        }
        log(up ? `gateway started on ${port}` : `gateway did not answer on ${port}`)
      }
      if (disposed) return
      if (fixStreamTimeout && up) {
        raiseDshStreamTimeouts(port, log)
        raiseDshStreamTimeoutsLive(ctx, port, log)
      }
      if (wireClients) {
        if (up) {
          wireCodex(port, log)
          wireMagpie(port, log)
        }
        const bridgeDest = await setupMagpieBridge(cfg, port, log, active)
        if (bridgeDest && !disposed) {
          const refresh = async () => {
            try {
              const live = await refreshBridgeRoutes(bridgeDest, port, log, active)
              if (live && live !== bridgePort && fixStreamTimeout && !disposed) {
                raiseDshStreamTimeouts(live, log)
                raiseDshStreamTimeoutsLive(ctx, live, log)
              }
              bridgePort = live
            } catch (e) { log(`bridge refresh: ${e.message}`) }
          }
          await refresh()
          if (!disposed) routeTimer = setInterval(refresh, 5000)
        }
      }

      log(`ready port=${port} health=${up ? 'up' : 'down'} bridge=${bridgePort || 'pending/off'} dest=${dest}`)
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

  const dispose = () => {
    disposed = true
    clearTimeout(timer)
    if (routeTimer) clearInterval(routeTimer)
  }
  if (typeof ctx.effect === 'function') ctx.effect(() => dispose)
  return dispose
}
