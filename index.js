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
import { createHash, randomUUID } from 'node:crypto'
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
const FILES = ['gateway.py', 'run.py', 'lifecycle.py', 'manage.ps1', 'safe_gateway.ps1', 'gateway_config.json']
const BRIDGE_FILES = ['gateway.py', 'run.py', 'lifecycle.py', 'manage.ps1', 'safe_gateway.ps1', 'config_watch.py', 'magpie_discover.py']
const STREAM_TIMEOUT_MIN_MS = 30 * 60 * 1000
const ESCALATION_TOOLS = ['write', 'edit', 'apply_patch', 'pwsh', 'bash']
const SESSION_TOOLS = ['session_search', 'session_event_search', 'session_trace', 'session_event_trace', 'session_event_read']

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

// 会话搜索类工具（session_*）的兼容清洗：部分模型（如 gpt-6.3-astra）会把所有可选参数
// 填成空串 ""、空数组 [] 或 null 而不是省略键，导致严格校验报错。
// 仅按工具 schema 清洗明确声明且非 required 的可选字段，绝不改动必填或未声明字段。
const BARE_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const SESSION_ID_SINGLE_KEYS = new Set(['session_id', 'sessionId'])
const SESSION_ID_ARRAY_KEYS = new Set(['session_ids', 'parent_session_ids'])

export function sanitizeSessionArgs(args, tool) {
  if (!args || typeof args !== 'object' || Array.isArray(args) || !/^session_/.test(tool?.name || '')) return args
  const schema = tool.parameters
  if (!schema || schema.type !== 'object' || schema.oneOf || schema.anyOf || schema.allOf || schema.$ref) return args
  const props = schema.properties
  if (!props || typeof props !== 'object') return args
  const required = new Set(Array.isArray(schema.required) ? schema.required : [])
  let result = args
  const cloneIfNeeded = () => {
    if (result === args) result = { ...args }
  }

  for (const [key, field] of Object.entries(props)) {
    if (!field || typeof field !== 'object' || required.has(key) || !Object.hasOwn(args, key)) continue
    const value = args[key]
    if (value === undefined || value === null) {
      cloneIfNeeded()
      delete result[key]
      continue
    }
    if (field.type === 'string') {
      if (typeof value !== 'string') continue
      const text = value.trim()
      if (!text) {
        cloneIfNeeded()
        delete result[key]
      } else if (SESSION_ID_SINGLE_KEYS.has(key) && BARE_UUID_RE.test(text)) {
        cloneIfNeeded()
        result[key] = `session-${text}`
      }
    } else if (field.type === 'array') {
      if (!Array.isArray(value)) continue
      const isIdArray = SESSION_ID_ARRAY_KEYS.has(key)
      let arrayChanged = false
      const cleaned = []
      for (const item of value) {
        if (item === undefined || item === null) {
          arrayChanged = true
          continue
        }
        if (typeof item === 'string') {
          const text = item.trim()
          if (!text) {
            arrayChanged = true
            continue
          }
          if (isIdArray && BARE_UUID_RE.test(text)) {
            cleaned.push(`session-${text}`)
            arrayChanged = true
          } else {
            cleaned.push(item)
          }
        } else {
          cleaned.push(item)
        }
      }
      if (cleaned.length === 0) {
        cloneIfNeeded()
        delete result[key]
      } else if (arrayChanged) {
        cloneIfNeeded()
        result[key] = cleaned
      }
    } else if (field.type === 'integer' || field.type === 'number' || field.type === 'boolean') {
      if (typeof value === 'string' && value.trim() === '') {
        cloneIfNeeded()
        delete result[key]
      }
    }
  }
  return result
}

// Wrap the file/shell tools per agent (a scoped registration shadows the
// global one). `tools/pre-execute` cannot rewrite arguments, so a thin
// definition-level wrapper is the supported seam.
export function installToolGuards(agent, log = () => {}) {
  const tools = agent && agent.ctx && agent.ctx.tools
  if (!tools || typeof tools.register !== 'function' || typeof tools.get !== 'function') return 0
  let installed = 0
  const wrappedNames = []
  const names = new Set([...ESCALATION_TOOLS, ...SESSION_TOOLS])
  for (const listFn of [
    () => tools.registrations?.getAll?.(agent),
    () => tools.getAll?.(agent),
    () => tools.getAll?.(),
  ]) {
    try {
      for (const tool of listFn() || []) if (/^session_/.test(tool?.name || '')) names.add(tool.name)
    } catch (e) { log(`session tool discovery: ${e && e.message ? e.message : e}`) }
  }
  for (const name of names) {
    let original
    for (const getFn of [
      () => tools.registered?.(name, agent),
      () => tools.get(name, agent),
      () => tools.get(name),
    ]) {
      try {
        const candidate = getFn()
        if (candidate && typeof candidate.execute === 'function') {
          original = candidate
          break
        }
      } catch { /* try next lookup */ }
    }
    if (!original || typeof original.execute !== 'function') continue
    if (original.__xcapiSanitized) continue
    const wrapped = {
      ...original,
      async execute(args, exec) {
        const guarded = ESCALATION_TOOLS.includes(name) ? sanitizeEscalationArgs(args) : sanitizeSessionArgs(args, original)
        return original.execute.call(original, guarded, exec)
      }
    }
    Object.defineProperty(wrapped, '__xcapiSanitized', { value: true })
    try {
      tools.register(wrapped)
      installed++
      wrappedNames.push(name)
    } catch (e) {
      log(`tool guard ${name}: ${e && e.message ? e.message : e}`)
    }
  }
  if (installed) log(`tool guards wrapped: ${wrappedNames.join(', ')}`)
  return installed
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
            info.port === port && info.up_port === upstreamPort ? info : null)
        } catch { resolve(false) }
      })
    })
    const deadline = setTimeout(() => { req.destroy(); resolve(false) }, timeout)
    req.on('close', () => clearTimeout(deadline))
    req.on('error', () => resolve(false))
  })
}

function managedRetries(info) {
  return Array.isArray(info?.capabilities) && info.capabilities.includes('managed-retry-v1')
}

function managedRetryMode(info) {
  if (!Array.isArray(info?.capabilities)) return null
  if (info.capabilities.includes('preoutput-retry-v1')) return 'dsh-stream'
  if (info.capabilities.includes('managed-retry-v1')) return 'dsh'
  return null
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (e) {
    return e?.code === 'EPERM'
  }
}

function atomicCopy(src, dst) {
  const temp = `${dst}.${process.pid}.${randomUUID()}.tmp`
  try {
    fs.copyFileSync(src, temp, fs.constants.COPYFILE_EXCL)
    fs.renameSync(temp, dst)
  } finally {
    if (fs.existsSync(temp)) fs.unlinkSync(temp)
  }
}

function changedCodeFiles(dest, names) {
  for (const name of names) {
    if (!fs.existsSync(path.join(PAYLOAD, name)) || !fs.statSync(path.join(PAYLOAD, name)).isFile()) {
      throw new Error(`required gateway payload missing: ${name}`)
    }
  }
  return names.filter(name => {
    if (name === 'gateway_config.json') return false
    const src = path.join(PAYLOAD, name)
    try { return !fs.readFileSync(src).equals(fs.readFileSync(path.join(dest, name))) }
    catch { return true }
  })
}

function installedRuntimePresent(dest) {
  return ['gateway.py', 'run.py', 'gateway_config.json', 'supervisor.lock', 'config_watch.lock', 'bridge_state.json']
    .some(name => fs.existsSync(path.join(dest, name)))
}

function findPython(explicit) {
  const executable = findPythonw(explicit)
  if (/pythonw(?:\.exe)?$/i.test(executable)) {
    const consoleExecutable = executable.replace(/pythonw(\.exe)?$/i, 'python$1')
    if (fs.existsSync(consoleExecutable)) return consoleExecutable
  }
  return explicit && !/pythonw(?:\.exe)?$/i.test(explicit) ? explicit : 'python.exe'
}

// Run the shipped controller, never the target's legacy controller. It owns the
// watcher/supervisor locks and authenticated drain protocol; an occupied port is
// never permission to replace files. Only exit 0 plus a successful JSON result
// permits the next mutation. No gateway/watcher process is killed here.
function invokeLifecycle(dest, cfg, action, active, log) {
  if (!active()) return Promise.resolve(false)
  return new Promise(resolve => {
    let child, output = '', error = '', settled = false
    let deadline, cancellation
    const finish = (success, detail) => {
      if (settled) return
      settled = true
      clearTimeout(deadline)
      clearInterval(cancellation)
      if (active()) log(`${action}: ${detail}`)
      resolve(success && active())
    }
    try {
      child = spawn(findPython(cfg.pythonPath), [path.join(PAYLOAD, 'lifecycle.py'), action,
        '--dest', dest, '--timeout', '5'], { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true, cwd: PAYLOAD,
        env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' } })
      child.stdout?.setEncoding('utf8')
      child.stderr?.setEncoding('utf8')
      child.stdout?.on('data', chunk => {
        if (settled) return
        output += chunk
        if (output.length > 65536) finish(false, 'pending/needs-manual: controller output exceeded limit')
      })
      child.stderr?.on('data', chunk => { error = (error + chunk).slice(-2000) })
      child.on('error', e => finish(false, `pending/needs-manual: ${e.message}`))
      child.on('close', code => {
        let result
        try { result = JSON.parse(output.trim()) } catch { /* fail closed */ }
        const success = code === 0 && result?.success === true &&
          (action === 'prepare-update' ? result.status === 'stopped' : ['started', 'already-running'].includes(result.status))
        finish(success, `${result?.status || 'pending/needs-manual'}: ${result?.message || error || `controller exit ${code}`}`)
      })
      // prepare-update has two bounded five-second phases plus local I/O.
      deadline = setTimeout(() => finish(false, 'pending/needs-manual: controller deadline exceeded'), 15000)
      cancellation = setInterval(() => {
        if (!active()) finish(false, 'disposed')
      }, 50)
    } catch (e) { finish(false, `pending/needs-manual: ${e.message}`) }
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
    if (!fs.existsSync(src)) throw new Error(`required gateway payload missing: ${name}`)
    const dst = path.join(dest, name)
    // User settings are written once and then owned by the user; code is kept in
    // sync with the bundle so an upgrade actually takes effect.
    if (name === 'gateway_config.json') {
      if (!fs.existsSync(dst)) {
        try {
          fs.writeFileSync(dst, JSON.stringify({ ...readJson(src), listen_port: port }, null, 2), { flag: 'wx' })
          copied.push(name)
        } catch (e) { if (e.code !== 'EEXIST') throw e }
      }
      continue
    }
    let same = false
    try {
      same = fs.statSync(src).size === fs.statSync(dst).size &&
        fs.readFileSync(src).equals(fs.readFileSync(dst))
    } catch { same = false }
    if (!same) {
      atomicCopy(src, dst)
      copied.push(name)
    }
  }
  return copied
}

function readJson(file) {
  try { return JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '')) } catch { return null }
}

function writeJson(file, value) {
  const temp = `${file}.${process.pid}.${randomUUID()}.tmp`
  try {
    fs.writeFileSync(temp, JSON.stringify(value, null, 2), { flag: 'wx' })
    fs.renameSync(temp, file)
  } finally {
    if (fs.existsSync(temp)) fs.unlinkSync(temp)
  }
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
    if (!fs.existsSync(src)) throw new Error(`required gateway payload missing: ${name}`)
    const dst = path.join(dest, name)
    let same = false
    try {
      same = fs.statSync(src).size === fs.statSync(dst).size &&
        fs.readFileSync(src).equals(fs.readFileSync(dst))
    } catch { same = false }
    if (!same) {
      atomicCopy(src, dst)
      copied.push(name)
    }
  }
  const cfgPath = path.join(dest, 'gateway_config.json')
  if (fs.existsSync(cfgPath)) {
    if (!readJson(cfgPath)) throw new Error('cannot read existing bridge config')
    return copied
  }
  const base = readJson(path.join(PAYLOAD, 'gateway_config.json'))
  if (!base) throw new Error('cannot read bridge config')
  const u = new URL(upstream)
  base.listen_host = '127.0.0.1'
  base.listen_port = port
  base.up_scheme = u.protocol.replace(':', '')
  base.up_host = u.hostname
  base.up_port = Number(u.port) || (u.protocol === 'https:' ? 443 : 80)
  try {
    fs.writeFileSync(cfgPath, JSON.stringify(base, null, 2), { flag: 'wx' })
    copied.push('gateway_config.json')
  } catch (e) { if (e.code !== 'EEXIST') throw e }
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
      Number(state.main_port) !== mainPort) return null
  const info = await health(port, magpiePort)
  if (!info) return null
  // A watcher can migrate the bridge while /healthz is in flight.
  if (!active() || JSON.stringify(state) !== JSON.stringify(readJson(statePath)) ||
      JSON.stringify(config) !== JSON.stringify(readJson(configPath))) return 0
  // config_watch.py is the sole writer for mutable client route files. Keeping
  // this health refresh read-only avoids racing the Python watcher or Magpie.
  return info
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
    let start = i
    while (start > 0) {
      const previous = lines[start - 1]
      if (previous.trim() && !previous.trimStart().startsWith('#') && /^\s*/.exec(previous)[0].length < indent.length) break
      start--
    }
    for (let j = start; j < lines.length; j++) {
      const line = lines[j]
      if (!line.trim() || line.trimStart().startsWith('#')) continue
      const ind = (/^\s*/.exec(line) || [''])[0].length
      if (ind < indent.length) break
      if (ind === indent.length) {
        const key = /^([A-Za-z0-9_.-]+)\s*:/.exec(line.trim())
        if (!key) continue
        if (key[1] === 'streamIdleTimeoutMs') { found = j; break }
        // Provider fields may appear in any order, including before baseURL.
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

// Retry ownership is split by boundary:
// - 新版网关声明 preoutput-retry-v1 时注入 `dsh-stream`：正文前 503/5xx/开场失败由网关静默无感重试最多 5 次
//   （耗尽后附带 Retry-After/Exhausted 防止 DSH 叠乘），流中途故障则规范化为 TRANSPORT 交 DSH 重跑当前步（最多 5 次）。
// - 旧版仅声明 managed-retry-v1 的网关保留 `dsh` 标记与 maxRetries=2，完全向后兼容。
export function markDshGatewayRequests(ctx, ports = new Set(), log = () => {}) {
  if (!ctx || typeof ctx.on !== 'function') return false
  try {
    ctx.on('llm-pi-ai/request-headers', (request, headers, next) => {
      const result = next()
      try {
        const mode = gatewayRouteMode(request && request.baseURL, ports)
        if (mode) {
          result.set('X-Xcapi-Managed-Retry', mode)
        }
      } catch { /* not a gateway URL */ }
      return result
    })
    return true
  } catch (e) {
    log(`retry marker: ${e && e.message ? e.message : e}`)
    return false
  }
}

// Settings namespaces are entry ids, not plugin names. configEditor supplies the
// owning package, including standalone provider rows; never guess from a shape
// shared by unrelated plugins. Both services are read through their public API.
const settingsQueues = new WeakMap()
const settingsJobs = new WeakMap()
function updateGatewaySettingsLive(ctx, key, ports, edit, log, defer = false) {
  if (!ctx || typeof ctx.inject !== 'function') return false
  let jobs = settingsJobs.get(ctx)
  if (!jobs) settingsJobs.set(ctx, jobs = new Map())
  const enqueue = (job) => {
    if (job.suspended) return
    // Keep the live service objects, not the injection child context: the
    // child is torn down whenever Settings reloads, while this timer keeps
    // running; reading child.settings later throws "inactive context".
    const settings = job.settings
    const editor = job.editor
    if (!settings || typeof settings.describe !== 'function' || typeof settings.update !== 'function') return
    const previous = settingsQueues.get(settings) || Promise.resolve()
    const current = previous.catch(() => {}).then(async () => {
      const rows = settings.describe()
      const entries = typeof editor?.entries === 'function' ? editor.entries() : []
      if (typeof editor?.entries !== 'function' && !job.warned) {
        job.warned = true
        log(`${key} live: configEditor.entries unavailable; only the legacy llm-pi-ai namespace is identifiable; custom ids and provider rows skipped`)
      }
      const owners = new Map(entries.map(entry => [entry.options?.id, entry.options?.name]))
      for (const row of Array.isArray(rows) ? rows : []) {
        const owner = owners.get(row?.ns)
        // Legacy fallback is deliberately limited to the known adapter id. A
        // settings-only API cannot identify arbitrary ids or flat provider rows.
        const adapter = owner === '@deepseek-ai/dsh-llm-pi-ai' || (!entries.length && row?.ns === 'llm-pi-ai')
        const standalone = owner === '@deepseek-ai/dsh-llm-pi-ai/provider'
        if ((!adapter && !standalone) || !row?.value || typeof row.value !== 'object') continue
        const profiles = adapter ? row.value.providers : { route: row.value }
        if (!profiles || typeof profiles !== 'object' || Array.isArray(profiles)) continue
        const patch = {}
        for (const [name, provider] of Object.entries(profiles)) {
          if (!gatewayRoute(provider?.baseURL, job.ports)) continue
          const change = job.edit(provider)
          if (change) Object.defineProperty(patch, name, { value: change, enumerable: true })
        }
        if (!Object.keys(patch).length) continue
        // A concurrent user edit rejects instead of overwriting the newer policy.
        await settings.update(row.ns, standalone ? patch.route : { providers: patch }, row.revision)
        log(`${key} live: ${row.ns} ${Object.keys(patch).join(', ')}`)
      }
    }).catch(e => {
      const text = e && e.message ? e.message : String(e)
      // A live update scheduled from an HMR-loaded plugin inherits the loader's
      // transaction; nesting another transaction is refused. Retrying every
      // health tick cannot succeed in this process, so wait for the next load.
      if (/HMR transactions cannot be nested/.test(text)) {
        if (!job.suspended) {
          job.suspended = true
          log(`${key} live: paused for this plugin load (${text})`)
        }
        return
      }
      log(`${key} live: ${text}`)
    })
    settingsQueues.set(settings, current)
  }
  let job = jobs.get(key)
  if (job) {
    job.ports = ports
    job.edit = edit
    if (job.child && !defer) enqueue(job)
    return true
  }
  job = { ports, edit, child: null, settings: null, editor: null, flush: null, suspended: false }
  jobs.set(key, job)
  try {
    ctx.inject(['settings'], child => {
      job.child = child
      job.settings = child.settings
      job.editor = typeof child.get === 'function' ? child.get('configEditor') : child.configEditor
      job.flush = () => enqueue(job)
      if (!defer) enqueue(job)
      child.effect?.(() => () => {
        if (job.child === child) {
          job.child = null
          job.settings = null
          job.editor = null
          job.flush = null
        }
      })
    })
    return true
  } catch (e) {
    jobs.delete(key)
    log(`${key} live: ${e && e.message ? e.message : e}`)
    return false
  }
}

// Request-driven flush: the request path runs outside the loader's HMR
// transaction, so a Settings update scheduled here cannot nest it. Deferring
// until the first model request also leaves a freshly loaded plugin idle.
export function triggerLiveSettings(ctx) {
  const jobs = ctx && settingsJobs.get(ctx)
  if (!jobs) return false
  let triggered = false
  for (const job of jobs.values()) {
    if (typeof job.flush !== 'function') continue
    job.flush()
    triggered = true
  }
  return triggered
}

function gatewayRouteMode(value, ports) {
  if (typeof value !== 'string' || !ports) return null
  try {
    const base = new URL(value)
    if (!(base.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(base.hostname) &&
      !base.username && !base.password && !base.search && !base.hash &&
      /^\/(?:v1)?\/?$/.test(base.pathname))) return null
    const port = Number(base.port) || 80
    if (ports instanceof Map) return ports.get(port) || null
    if (ports instanceof Set) return ports.has(port) ? 'dsh' : null
    return null
  } catch { return null }
}

function gatewayRoute(value, ports) {
  return Boolean(gatewayRouteMode(value, ports))
}

// Cap retries after the initial request, preserving a user's smaller count,
// transient-code selection and backoff. When `ports` is a Map<port, mode>,
// 'dsh-stream' routes allow up to 5 stream retries while legacy 'dsh' routes
// stay capped at `maxRetries` (default 2).
export function coordinateDshRetriesLive(ctx, ports, maxRetries = 2, log = () => {}, defer = false) {
  if ((!(ports instanceof Set) && !(ports instanceof Map)) || !Number.isSafeInteger(maxRetries) || maxRetries < 0) return false
  return updateGatewaySettingsLive(ctx, 'retry policy', ports, provider => {
    const mode = gatewayRouteMode(provider?.baseURL, ports)
    const cap = mode === 'dsh-stream' ? Math.max(maxRetries, 5) : maxRetries
    const policy = provider.retryPolicy
    const count = policy?.maxRetries ?? 5
    if ((!policy || policy.mode === 'normal') && Number.isSafeInteger(count) && count >= 0 && count <= cap) return null
    return { retryPolicy: { ...(policy || {}), mode: 'normal', maxRetries: cap } }
  }, log, defer)
}

// The supported Settings API persists live fields with revision protection;
// plugin startup does not scan or directly rewrite user-owned DSH profiles.
export function raiseDshStreamTimeoutsLive(ctx, port, log = () => {}, defer = false) {
  return updateGatewaySettingsLive(ctx, `stream timeout ${port}`, new Set([port]), provider => {
    const value = Number(provider.streamIdleTimeoutMs)
    return !Number.isFinite(value) || value < STREAM_TIMEOUT_MIN_MS ? { streamIdleTimeoutMs: STREAM_TIMEOUT_MIN_MS } : null
  }, log, defer)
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
  const statePath = path.join(dest, 'bridge_state.json')
  const previousState = fs.existsSync(statePath) ? readJson(statePath) : {}
  if (!previousState) { log('magpie bridge state: cannot read existing bridge state'); return null }
  let port = Number(cfg.magpiePort) || Number(previousState.bridge_port) || Number(existingCfg.listen_port) || 0
  while (!Number.isInteger(port) || port <= 0 || port > 65535 || port === magpiePort || port === mainPort) {
    port = await freePort()
    if (!active()) return null
  }
  try {
    const asPort = (value) => {
      const n = Number(value)
      return Number.isInteger(n) && n > 0 && n <= 65535 ? n : 0
    }
    const plannedState = previous => ({
      ...previous,
      auto_start: cfg.autoStart !== false,
      fixed_upstream: Boolean(cfg.magpieUpstream),
      bridge_port: port,
      magpie_port: magpiePort,
      magpie_host: endpoint.hostname,
      magpie_scheme: endpoint.protocol.slice(0, -1),
      main_port: Number(mainPort) || 0,
      main_config: path.join(cfg.dest || path.join(LOCAL, 'xcapi-gateway'), 'gateway_config.json'),
      upstream,
      known_magpie_ports: [...new Set([
        ...(Array.isArray(previous.known_magpie_ports) ? previous.known_magpie_ports : []),
        previous.magpie_port, magpiePort
      ].map(asPort).filter(Boolean))].slice(-10),
      known_bridge_ports: [...new Set([
        ...(Array.isArray(previous.known_bridge_ports) ? previous.known_bridge_ports : []),
        previous.bridge_port, existingCfg.listen_port, port
      ].map(asPort).filter(Boolean))].slice(-10)
    })
    const codeChanged = changedCodeFiles(dest, BRIDGE_FILES).length > 0
    const stateChanged = JSON.stringify(plannedState(previousState)) !== JSON.stringify(previousState)
    const configMissing = !fs.existsSync(path.join(dest, 'gateway_config.json'))
    const portChanged = !configMissing && Number(existingCfg.listen_port) !== port
    const changes = codeChanged || stateChanged || configMissing || portChanged
    if (changes && installedRuntimePresent(dest)) {
      if (!await invokeLifecycle(dest, cfg, 'prepare-update', active, log)) return null
    }
    if (!active()) return null
    if (changes) {
      // A cooperative watcher can write its final ownership/ack during drain.
      // Merge from that final document, never from the pre-drain snapshot.
      const stoppedState = fs.existsSync(statePath) ? readJson(statePath) : {}
      if (!stoppedState) throw new Error('cannot read stopped bridge state')
      const nextState = plannedState(stoppedState)
      ensureBridgeFiles(dest, port, upstream)
      // The watcher cannot recover a collision if lifecycle start first reads
      // the old occupied port. After confirmed stop, reconcile only this
      // managed field while retaining every other current user setting.
      const configPath = path.join(dest, 'gateway_config.json')
      const stoppedConfig = readJson(configPath)
      if (!stoppedConfig) throw new Error('cannot read stopped bridge config')
      if (Number(stoppedConfig.listen_port) !== port) writeJson(configPath, { ...stoppedConfig, listen_port: port })
      if (JSON.stringify(nextState) !== JSON.stringify(stoppedState)) writeJson(statePath, nextState)
    }
  } catch (e) {
    log(`magpie bridge state: ${e && e.message ? e.message : e}`)
    return null
  }

  // The watcher owns collision recovery and starts the supervisor, even on a cold boot.
  // 校验 watcher_pid 真实存活与桥接端口健康，避免异常退出后残留的 stale PID 导致桥接永久假死。
  const watcher = path.join(dest, 'config_watch.py')
  const currentState = readJson(statePath) || {}
  const watcherAlive = currentState.watcher_status === 'running' && pidAlive(currentState.watcher_pid)
  const bridgeUp = Boolean(await health(port, magpiePort))
  if (cfg.autoStart !== false && active() && fs.existsSync(watcher)) {
    try {
      if (!bridgeUp) {
        if (!await invokeLifecycle(dest, cfg, 'start', active, log) || !active()) return dest
      }
      if (!watcherAlive) {
        const exe = findPythonw(cfg.pythonPath)
        const child = spawn(exe, [
          watcher,
          '--state', statePath,
          '--log', path.join(dest, 'config_watch.log')
        ], { detached: true, stdio: 'ignore', windowsHide: true, cwd: dest })
        child.on('error', (e) => log(`config watcher spawn ${exe}: ${e.message}`))
        child.unref()
      }
    } catch (e) {
      log(`config watcher spawn: ${e && e.message ? e.message : e}`)
    }
  }
  return dest
}

export function apply(ctx, config = {}) {
  const cfg = config && typeof config === 'object' ? config : {}
  const dest = cfg.dest || path.join(LOCAL, 'xcapi-gateway')
  const autoStart = cfg.autoStart !== false
  const wireClients = cfg.wireClients !== false
  const fixToolArgs = cfg.fixToolArgs !== false
  const fixStreamTimeout = cfg.fixStreamTimeout !== false
  const liveSettingsOnRequest = cfg.liveSettingsOnRequest !== false
  const logFile = path.join(dest, 'plugin.log')

  const log = (msg) => {
    try {
      fs.mkdirSync(dest, { recursive: true })
      fs.appendFileSync(logFile, `[${new Date().toISOString()}] ${msg}\n`)
    } catch { /* logging must never throw */ }
  }

  let routeTimer = null
  let disposed = false
  const retryManagedPorts = new Map()
  const active = () => !disposed
  const boot = async () => {
    let bridgePort = 0
    let bridgeDest = null
    try {
      const mainPath = path.join(dest, 'gateway_config.json')
      const port = Number(cfg.port) || Number(readJson(mainPath)?.listen_port) || 3455
      const needsInstall = changedCodeFiles(dest, FILES).length > 0 || !fs.existsSync(mainPath)
      if (needsInstall && installedRuntimePresent(dest)) {
        if (!await invokeLifecycle(dest, cfg, 'prepare-update', active, log)) return
      }
      if (disposed) return
      const copied = ensureFiles(dest, port)
      if (copied.length) log(`installed ${copied.join(', ')} -> ${dest}`)
      const main = readJson(mainPath)
      if (!main || Number(main.listen_port || port) !== port) throw new Error('main gateway config missing or port mismatch')
      const upstreamPort = Number(main.up_port) || 443
      let up = await health(port, upstreamPort)
      if (disposed) return
      if (!up && autoStart) {
        if (!await invokeLifecycle(dest, cfg, 'start', active, log) || disposed) return
        up = await health(port, upstreamPort)
        if (disposed) return
        log(up ? `gateway started on ${port}` : `gateway did not answer on ${port}`)
      }
      if (disposed) return
      // This runs after the cold-start loop as well as for an already-running
      // gateway. Older healthy gateways remain usable without retry takeover.
      const mainMode = managedRetryMode(up)
      if (mainMode) retryManagedPorts.set(port, mainMode)
      coordinateDshRetriesLive(ctx, retryManagedPorts, 2, log, liveSettingsOnRequest)
      if (fixStreamTimeout && up) raiseDshStreamTimeoutsLive(ctx, port, log, liveSettingsOnRequest)
      if (wireClients) {
        if (up) {
          wireCodex(port, log)
        }
        bridgeDest = await setupMagpieBridge(cfg, port, log, active)
      }

      // Revalidate both listeners, revoke stale ports before any asynchronous
      // probe, and serialize refreshes. Only Python writes mutable route files.
      let refreshing = false
      let timeoutPorts = new Set(up ? [port] : [])
      const refresh = async () => {
        if (disposed || refreshing) return
        refreshing = true
        try {
          const currentMain = readJson(mainPath)
          const mainPort = Number(currentMain?.listen_port)
          const candidateBridgePort = bridgeDest ? Number(readJson(path.join(bridgeDest, 'bridge_state.json'))?.bridge_port) : 0
          // Keep the last verified unchanged listener marked while probing it;
          // a routine health request must not reopen duplicate retry ownership.
          for (const known of retryManagedPorts.keys()) {
            if (known !== mainPort && known !== candidateBridgePort) retryManagedPorts.delete(known)
          }
          const mainUpstream = Number(currentMain?.up_port) || 443
          const current = mainPort > 0 && mainPort <= 65535 ? await health(mainPort, mainUpstream) : null
          if (disposed) return
          const nextPorts = new Map()
          const healthyPorts = new Set()
          if (current && JSON.stringify(currentMain) === JSON.stringify(readJson(mainPath))) {
            healthyPorts.add(mainPort)
            const mMode = managedRetryMode(current)
            if (mMode) nextPorts.set(mainPort, mMode)
          }
          const bridge = bridgeDest ? await refreshBridgeRoutes(bridgeDest, mainPort, log, active) : null
          if (disposed) return
          bridgePort = bridge?.port || 0
          if (bridgePort) healthyPorts.add(bridgePort)
          const bMode = managedRetryMode(bridge)
          if (bMode) nextPorts.set(bridgePort, bMode)
          retryManagedPorts.clear()
          for (const [live, liveMode] of nextPorts) retryManagedPorts.set(live, liveMode)
          coordinateDshRetriesLive(ctx, retryManagedPorts, 2, log, liveSettingsOnRequest)
          if (fixStreamTimeout) {
            for (const live of healthyPorts) if (!timeoutPorts.has(live)) raiseDshStreamTimeoutsLive(ctx, live, log, liveSettingsOnRequest)
          }
          timeoutPorts = healthyPorts
        } catch (e) {
          retryManagedPorts.clear()
          log(`route health refresh: ${e.message}`)
        }
        finally { refreshing = false }
      }
      await refresh()
      if (!disposed) routeTimer = setInterval(refresh, 5000)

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

  // Flush live Settings work from a real model request, never from the
  // loader-owned health timer: the request path is outside HMR transactions.
  if (typeof ctx.on === 'function') {
    ctx.on('llm-pi-ai/request-headers', (request, headers, next) => {
      setImmediate(() => {
        try { triggerLiveSettings(ctx) } catch (e) { log(`live settings trigger: ${e && e.message ? e.message : e}`) }
      })
      return typeof next === 'function' ? next() : headers
    })
  }

  // The local gateway owns retries for Codex/Magpie; DSH's provider retry
  // policy owns DSH inference failures. Capability-verified routes receive a
  // request-scoped marker and a bounded policy, preserving stricter user limits.
  if (typeof ctx.on === 'function') markDshGatewayRequests(ctx, retryManagedPorts, log)

  const dispose = () => {
    disposed = true
    retryManagedPorts.clear()
    clearTimeout(timer)
    if (routeTimer) clearInterval(routeTimer)
  }
  if (typeof ctx.effect === 'function') ctx.effect(() => dispose)
  return dispose
}
