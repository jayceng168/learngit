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
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const HOME = os.homedir()
const LOCAL = process.env.LOCALAPPDATA || path.join(HOME, 'AppData', 'Local')
const PAYLOAD = path.join(HERE, 'gateway')
const FILES = ['gateway.py', 'run.py', 'gateway_config.json']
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

  const boot = async () => {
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
      }
      if (fixStreamTimeout) {
        raiseDshStreamTimeouts(port, log)
        raiseDshStreamTimeoutsLive(ctx, port, log)
      }

      log(`ready port=${port} health=${up ? 'up' : 'down'} dest=${dest}`)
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
    ctx.effect(() => () => clearTimeout(timer))
  }
  return () => clearTimeout(timer)
}


