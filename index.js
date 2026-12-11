// xcapi-gateway 鈥?keeps long sessions alive.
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

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms))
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

      log(`ready port=${port} health=${up ? 'up' : 'down'} dest=${dest}`)
    } catch (e) {
      log(`boot: ${e && e.message ? e.message : e}`)
    }
  }

  // Never block harness startup on a network or process check.
  const timer = setTimeout(() => { boot() }, 400)

  if (typeof ctx.effect === 'function') {
    ctx.effect(() => () => clearTimeout(timer))
  }
  return () => clearTimeout(timer)
}


