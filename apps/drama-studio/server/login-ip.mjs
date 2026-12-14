import { open } from 'node:fs/promises'
import { isIP } from 'node:net'
import path from 'node:path'

const MAX_CONFIG_BYTES = 65_536
const MAX_TRUSTED_PEERS = 64

export const LOGIN_RATE_WINDOW_MS = 60_000
export const LOGIN_RATE_ACCOUNT_LIMIT = 20
export const LOGIN_RATE_IP_LIMIT = 120
export const LOGIN_RATE_MAX_ENTRIES = 10_000

/** 规范化单个 IPv4/IPv6 地址，并将 IPv4-mapped IPv6（::ffff:x.x.x.x）折算为标准 IPv4；非法或多值返回 null。 */
export function normalizeIp(value) {
  if (typeof value !== 'string' || value.length > 80 || !isIP(value) || value.includes('%')) return null
  if (isIP(value) === 4) return value
  const normalized = new URL('http://[' + value + ']/').hostname.slice(1, -1)
  const mapped = /^::ffff:([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(normalized)
  if (!mapped) return normalized
  const high = parseInt(mapped[1], 16)
  const low = parseInt(mapped[2], 16)
  return [high >>> 8, high & 255, low >>> 8, low & 255].join('.')
}

/** 校验并规范化可信反向代理对端 IP 列表。 */
export function parseTrustedProxyPeers(peers = []) {
  if (!Array.isArray(peers) || peers.length > MAX_TRUSTED_PEERS) {
    throw new TypeError('可信代理对端配置无效。')
  }
  const trusted = new Set()
  for (const peer of peers) {
    const ip = normalizeIp(peer)
    if (!ip) throw new TypeError('可信代理对端地址无效。')
    trusted.add(ip)
  }
  return trusted
}

async function readBoundedJson(file, limit = MAX_CONFIG_BYTES) {
  const handle = await open(file, 'r')
  try {
    const buffer = Buffer.alloc(limit + 1)
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0)
    if (bytesRead > limit) throw new RangeError('可信代理配置文件超过读取上限。')
    return JSON.parse(buffer.subarray(0, bytesRead).toString('utf8'))
  } finally {
    await handle.close()
  }
}

/**
 * 复用运维采集器的 login_ip.trusted_proxy_peers 配置，使线上反代开箱即按可信对端识别真实来源 IP。
 * 配置缺失或读取异常时一律按空集合闭环降级（不信任任何转发头），且不阻断主服务启动。
 */
export async function loadTrustedProxyPeers(snapshotPath = process.env.JUBAO_OPS_SNAPSHOT, onError = () => {}) {
  if (typeof snapshotPath !== 'string' || !path.isAbsolute(snapshotPath)) return new Set()
  const configFile = path.join(path.dirname(path.dirname(snapshotPath)), 'config.json')
  try {
    const config = await readBoundedJson(configFile)
    const settings = config?.login_ip
    if (settings?.enabled !== true) return new Set()
    return parseTrustedProxyPeers(settings.trusted_proxy_peers ?? [])
  } catch (error) {
    if (error?.code !== 'ENOENT') onError(error)
    return new Set()
  }
}

/** 仅当直连对端命中可信代理白名单时采信单值 x-real-ip，否则一律回落直连对端 IP，防止客户端伪造头绕过限流。 */
export function resolveClientIp(req, trustedPeers) {
  const peer = normalizeIp(req?.socket?.remoteAddress)
  if (peer && trustedPeers?.has(peer)) {
    const forwarded = normalizeIp(req?.headers?.['x-real-ip'])
    if (forwarded) return { ip: forwarded, source: 'trusted_proxy' }
    return { ip: peer, source: 'peer' }
  }
  return { ip: peer || 'local', source: 'peer' }
}

/** 规范化用于限流分桶的账号标识，避免大小写或空白差异绕过单账号限流。 */
export function normalizeRateAccount(username) {
  if (typeof username !== 'string') return '_invalid'
  const trimmed = username.trim().toLowerCase()
  if (!trimmed) return '_invalid'
  return trimmed.slice(0, 64)
}

/**
 * 有界登录限流器：
 * 1. 按可信代理规则识别客户端真实 IP，防反代全员共享单一桶，同时严格拦截不可信客户端伪造 x-real-ip；
 * 2. 结合客户端 IP 总额度与 (IP, 账号) 单账号维度，既防早高峰同出口 NAT 误伤，又不放宽单账号暴力破解防护；
 * 3. 定时清理 + 插入时惰性过期淘汰 + 容量上限保护，彻底消除 attempts Map 内存泄漏。
 */
export function createLoginRateLimiter({
  trustedPeers = new Set(),
  windowMs = LOGIN_RATE_WINDOW_MS,
  accountLimit = LOGIN_RATE_ACCOUNT_LIMIT,
  ipLimit = LOGIN_RATE_IP_LIMIT,
  maxEntries = LOGIN_RATE_MAX_ENTRIES,
  now = () => Date.now(),
  onExceeded,
} = {}) {
  const attempts = new Map()
  const exceed = onExceeded ?? (() => {
    const error = new Error('登录尝试过于频繁，请一分钟后重试。')
    error.status = 429
    throw error
  })

  function prune(current = now()) {
    for (const [key, row] of attempts) {
      if (row.reset <= current) attempts.delete(key)
    }
  }

  function consume(key, limit) {
    const current = now()
    const existing = attempts.get(key)
    if (existing && existing.reset > current) {
      if (++existing.count > limit) exceed()
      return
    }
    if (existing) attempts.delete(key)
    if (attempts.size >= maxEntries) {
      prune(current)
      while (attempts.size >= maxEntries) {
        const oldestKey = attempts.keys().next().value
        if (oldestKey === undefined) break
        attempts.delete(oldestKey)
      }
    }
    attempts.set(key, { count: 1, reset: current + windowMs })
  }

  const cleanupTimer = setInterval(() => prune(), windowMs)
  cleanupTimer.unref()

  return {
    get size() { return attempts.size },
    prune,
    resolveClientIp: req => resolveClientIp(req, trustedPeers),
    checkIp(req) {
      const resolved = resolveClientIp(req, trustedPeers)
      consume(`ip:${resolved.ip}`, ipLimit)
      return resolved
    },
    checkAccount(clientIp, username) {
      consume(`login:${clientIp}:${normalizeRateAccount(username)}`, accountLimit)
    },
    close() {
      clearInterval(cleanupTimer)
      attempts.clear()
    }
  }
}
