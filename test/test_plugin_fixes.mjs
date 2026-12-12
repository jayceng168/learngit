import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { sanitizeEscalationArgs, raiseStreamTimeoutIn, raiseDshStreamTimeoutsLive, installToolGuards } from '../index.js'

const cases = [
  [{ file_path: 'a', old_string: 'x', new_string: 'y', justification: '  ', sandbox_permissions: 'danger-full-access' }, 'drop empty pair'],
  [{ file_path: 'a', justification: 'sentence', sandbox_permissions: 'workspace-write' }, 'keep valid pair'],
  [{ file_path: 'a', justification: 'orphan sentence' }, 'drop orphan justification'],
  [{ command: 'x', justification: '', sandbox_permissions: 'danger-full-access' }, 'drop empty pwsh pair'],
  [{ file_path: 'a' }, 'untouched'],
  [{ file_path: 'a', sandbox_permissions: '', justification: 'x' }, 'drop empty mode string'],
]
for (const [input, label] of cases) {
  console.log(label, JSON.stringify(sanitizeEscalationArgs(input)))
}

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'xcapi-'))
const file = path.join(dir, 'cordis.patch.yml')
fs.writeFileSync(file, [
  'providers:',
  '  xingchiapi:',
  '    apiKeyEnv: X',
  '    api: openai-responses',
  '    baseURL: http://127.0.0.1:3455/v1',
  '    models:',
  '      - id: gpt-6.1-sol',
  '  dsh-xc-61sol:',
  '    apiKeyEnv: Y',
  '    api: openai-responses',
  '    baseURL: http://127.0.0.1:3455/v1',
  '    models:',
  '      - id: gpt-6.1-sol',
  '  other:',
  '    baseURL: http://127.0.0.1:9999/v1',
  ''
].join('\n'))
console.log('changed', raiseStreamTimeoutIn(file, 3455, console.log))
console.log(fs.readFileSync(file, 'utf8'))

// A provider may declare streamIdleTimeoutMs *after* its models list. The
// scanner must find and replace that value instead of inserting a duplicate
// key above models (YAML would then keep the stale value).
const late = path.join(dir, 'late.yml')
fs.writeFileSync(late, [
  'providers:',
  '  xingchiapi:',
  '    baseURL: http://127.0.0.1:3455/v1',
  '    models:',
  '      - id: gpt-6.1-sol',
  '    streamIdleTimeoutMs: 300000',
  '  other:',
  '    baseURL: http://127.0.0.1:9999/v1',
  ''
].join('\n'))
console.log('late changed', raiseStreamTimeoutIn(late, 3455, console.log))
console.log(fs.readFileSync(late, 'utf8'))

const updates = []
const fakeSettings = {
  describe: () => [{
    ns: 'llm-pi-ai',
    value: { providers: {
      a: { baseURL: 'http://127.0.0.1:3455/v1' },
      b: { baseURL: 'http://127.0.0.1:9999/v1' },
      c: { baseURL: 'http://127.0.0.1:3455/v1', streamIdleTimeoutMs: 1800000 }
    } }
  }],
  update: (ns, patch) => { updates.push([ns, patch]); return Promise.resolve() }
}
const fakeCtx = { inject: (deps, cb) => { if (deps.includes('settings')) cb({ settings: fakeSettings }) } }
console.log('live installed', raiseDshStreamTimeoutsLive(fakeCtx, 3455, console.log))
await new Promise((resolve) => setTimeout(resolve, 20))
console.log('live updates', JSON.stringify(updates))

const registry = new Map()
let seen
const tool = {
  name: 'write',
  description: 'write',
  parameters: { type: 'object', properties: { file_path: { type: 'string' }, sandbox_permissions: { type: 'string' }, justification: { type: 'string' } } },
  output: { schema: { type: 'object' }, render: () => [] },
  async execute(args) { seen = args; return { ok: true } }
}
registry.set('write', tool)
const fakeTools = {
  get: (name) => registry.get(name),
  register: (def) => { registry.set(def.name, def); return () => {} }
}
const count = installToolGuards({ ctx: { tools: fakeTools } }, console.log)
await registry.get('write').execute({ file_path: 'a', sandbox_permissions: 'danger-full-access', justification: '   ' }, {})
console.log('guards', count, 'seen', JSON.stringify(seen))
