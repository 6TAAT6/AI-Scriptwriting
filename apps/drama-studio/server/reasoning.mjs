import { spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { constants } from 'node:fs'
import { access, readFile, stat } from 'node:fs/promises'
import path from 'node:path'
import { pythonInvocation } from './python-runtime.mjs'

const EFFORTS = new Set(['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
const REASONING_CACHE_LIMIT = 128
const CONFIG_HASH_CACHE_LIMIT = 512
const COMMAND_ACCESS_TTL_MS = 60_000

const reasoningCache = new Map()
const reasoningInflight = new Map()
const configHashByStat = new Map()
const commandAccessCache = new Map()

async function commandAccessible(command) {
  const now = Date.now()
  const cached = commandAccessCache.get(command)
  if (cached && cached.expiresAt > now) return cached.ok
  const ok = await access(command, constants.F_OK).then(() => true, () => false)
  if (commandAccessCache.size >= 64) commandAccessCache.delete(commandAccessCache.keys().next().value)
  commandAccessCache.set(command, { ok, expiresAt: now + COMMAND_ACCESS_TTL_MS })
  return ok
}

async function configContentHash(home) {
  const configPath = path.join(home, 'config.yaml')
  const configInfo = await stat(configPath).catch(() => null)
  if (!configInfo) return 'missing'
  const statSig = `${configInfo.dev}:${configInfo.ino}:${configInfo.size}:${Math.trunc(configInfo.mtimeMs)}`
  const cached = configHashByStat.get(home)
  if (cached && cached.statSig === statSig) {
    configHashByStat.delete(home)
    configHashByStat.set(home, cached)
    return cached.hash
  }
  const content = await readFile(configPath, 'utf8').catch(() => null)
  if (content === null) return 'missing'
  // reasoning-catalog.py 只读取 providers/image_gen 的模型与档位，不读取账号私有代理地址或密钥；
  // 剥离每员工唯一的 base_url/api_key 行再哈希，使共享同一套模型目录的多员工可跨账号命中推理能力缓存。
  const normalized = content.replace(/^[ \t]*(?:base_url|api_key|api|key_env)[ \t]*:[^\n]*$/gm, '')
  const hash = createHash('sha256').update(normalized).digest('hex')
  configHashByStat.delete(home)
  if (configHashByStat.size >= CONFIG_HASH_CACHE_LIMIT) {
    configHashByStat.delete(configHashByStat.keys().next().value)
  }
  configHashByStat.set(home, { statSig, hash })
  return hash
}

function getCachedReasoning(key) {
  const cached = reasoningCache.get(key)
  if (!cached) return null
  reasoningCache.delete(key)
  reasoningCache.set(key, cached)
  return cached
}

function setCachedReasoning(key, value) {
  reasoningCache.delete(key)
  while (reasoningCache.size >= REASONING_CACHE_LIMIT) {
    reasoningCache.delete(reasoningCache.keys().next().value)
  }
  reasoningCache.set(key, value)
}

export function safeCapabilities(value, models) {
  return Object.fromEntries(models.map(model => {
    const entry = value?.[model] ?? {}
    const levels = Array.isArray(entry.supported_efforts) ? entry.supported_efforts.filter(level => EFFORTS.has(level)) : []
    return [model, { reasoning: entry.reasoning === true && levels.length > 0, can_disable_reasoning: entry.can_disable_reasoning !== false, fast: entry.fast === true, supported_efforts: levels,
      ...(levels.includes(entry.default_reasoning_effort) ? { default_reasoning_effort: entry.default_reasoning_effort } : {}),
      ...(Number.isSafeInteger(entry.context_length) && entry.context_length > 0 ? { context_length: entry.context_length } : {}) }]
  }))
}

export async function enrichReasoning(catalog, home, repoRoot, nativeRuntime) {
  const invocation = pythonInvocation(repoRoot, home, path.join(repoRoot, 'apps/drama-studio/server/reasoning-catalog.py'), [home], nativeRuntime)
  if (!await commandAccessible(invocation.command)) return catalog
  // 按 config.yaml 内容 SHA-256 共享 LRU 缓存，配置相同的多员工免重复冷启 Python 子进程。
  const configHash = await configContentHash(home)
  const serialized = JSON.stringify(catalog)
  const cacheKey = `${configHash}\0${serialized}`
  const cached = getCachedReasoning(cacheKey)
  if (cached) return structuredClone(cached)
  let pending = reasoningInflight.get(cacheKey)
  if (!pending) {
    pending = new Promise((resolve, reject) => {
      const child = spawn(invocation.command, invocation.args, {
        cwd: repoRoot, env: nativeRuntime ? invocation.env : { ...process.env, ...invocation.env }, stdio: ['pipe', 'pipe', 'pipe']
      })
      let output = '', failed = false
      const timer = setTimeout(() => { failed = true; child.kill('SIGTERM'); reject(new Error('模型能力读取超时。')) }, 30_000)
      child.stdout.on('data', chunk => { output += chunk; if (output.length > 2 * 1024 * 1024) { failed = true; child.kill('SIGTERM'); reject(new Error('模型目录过大。')) } })
      child.stderr.resume()
      child.stdin.on('error', () => {})
      child.once('error', () => { clearTimeout(timer); reject(new Error('模型能力读取失败。')) })
      child.once('exit', code => {
        clearTimeout(timer)
        if (failed) return
        try { if (code !== 0) throw new Error(); resolve(JSON.parse(output.trim().split('\n').at(-1))) }
        catch { reject(new Error('模型能力读取失败。')) }
      })
      child.stdin.end(serialized)
    }).then(result => {
      setCachedReasoning(cacheKey, result)
      return result
    }).finally(() => {
      if (reasoningInflight.get(cacheKey) === pending) reasoningInflight.delete(cacheKey)
    })
    reasoningInflight.set(cacheKey, pending)
  }
  return structuredClone(await pending)
}

export function supportedEfforts(catalog, info) {
  if (!catalog || !info) return []
  const provider = info.provider === 'custom' ? catalog.provider : info.provider || catalog.provider
  const rows = catalog.providers.filter(row => row.slug === provider || row.aliases?.includes(provider))
  const caps = rows.length === 1 ? rows[0].capabilities?.[info.model || catalog.model] : null
  return caps?.reasoning === true ? caps.supported_efforts || [] : []
}
