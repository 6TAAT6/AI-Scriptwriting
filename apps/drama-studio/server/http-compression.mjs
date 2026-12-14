import { promisify } from 'node:util'
import { gzip as gzipCallback } from 'node:zlib'

const gzipAsync = promisify(gzipCallback)
const MIN_GZIP_BYTES = 1024
const MAX_GZIP_INPUT_BYTES = 16 * 1024 * 1024
const MAX_CONCURRENT_GZIP = 8
const DYNAMIC_JSON_GZIP_LEVEL = 2
const Q_VALUE_RE = /^(?:0(?:\.\d{1,3})?|1(?:\.0{1,3})?)$/

let activeGzipCount = 0

/** 解析 If-None-Match 请求头，支持弱/强 ETag 精确比对与逗号分隔多值列表。 */
export function matchesIfNoneMatch(header, etag) {
  if (typeof header !== 'string' || !header.trim() || typeof etag !== 'string' || !etag) return false
  const trimmed = header.trim()
  if (trimmed === '*') return true
  const stripWeak = token => token.replace(/^W\//i, '')
  const target = stripWeak(etag)
  return trimmed.split(',').some(token => {
    const candidate = token.trim()
    return candidate === etag || stripWeak(candidate) === target
  })
}

/** 解析 Accept-Encoding 请求头，严格遵守 RFC 9110 q=0 显式拒绝与通配符优先级语义。 */
export function acceptsGzipEncoding(header) {
  if (typeof header !== 'string' || !header.trim()) return false
  let gzipAccepted = false
  let gzipRejected = false
  let wildcardAccepted = false
  let wildcardRejected = false

  for (const rawItem of header.split(',')) {
    const parts = rawItem.trim().split(';').map(part => part.trim()).filter(Boolean)
    const coding = (parts[0] || '').toLowerCase()
    if (!coding) continue
    let q = 1
    let valid = true
    for (let i = 1; i < parts.length; i++) {
      const [rawKey, rawVal, ...extra] = parts[i].split('=')
      if ((rawKey || '').trim().toLowerCase() !== 'q') continue
      const val = (rawVal || '').trim()
      if (extra.length > 0 || !Q_VALUE_RE.test(val)) {
        valid = false
        break
      }
      q = Number(val)
    }
    if (!valid) continue
    if (coding === 'gzip' || coding === 'x-gzip') {
      if (q === 0) gzipRejected = true
      else if (q > 0) gzipAccepted = true
    } else if (coding === '*') {
      if (q === 0) wildcardRejected = true
      else if (q > 0) wildcardAccepted = true
    }
  }
  if (gzipRejected) return false
  if (gzipAccepted) return true
  return !wildcardRejected && wildcardAccepted
}

function isResponseAborted(req, res) {
  // 注意：Node IncomingMessage 在 POST 请求体正常读完后 autoDestroy 会将 req.destroyed 置为 true；
  // 判断客户端连接是否中途断开必须看 res.destroyed / res.writableEnded / req.aborted。
  return Boolean(res?.destroyed || res?.writableEnded || req?.aborted)
}

/**
 * 输出 UTF-8 JSON 响应：
 * 1. 单次 UTF-8 Buffer 编码避免重复扫描，动态 JSON 采用 level: 2 低 CPU 异步压缩；
 * 2. 状态码、ETag 与响应头均延迟到压缩及 beforeCommit 权限复核全部通过后一次性提交（304 同样必须先过 beforeCommit）；
 * 3. 客户端中途断开时立即终止，不向已销毁连接写入。
 */
export async function sendJson(req, res, status, data, options = {}) {
  const request = req ?? res?.req
  const { beforeCommit, compressImpl = gzipAsync, etag, supportNotModified = false } = options
  let currentData = data

  // 条件请求命中 ETag 时跳过压缩，但必须在实时 beforeCommit 鉴权复核通过后才允许返回 304。
  if (
    status === 200
    && supportNotModified
    && typeof etag === 'string'
    && etag
    && matchesIfNoneMatch(request?.headers?.['if-none-match'], etag)
  ) {
    if (isResponseAborted(request, res)) return
    let replaced
    if (typeof beforeCommit === 'function') {
      replaced = await beforeCommit()
      if (isResponseAborted(request, res)) return
    }
    if (replaced === undefined) {
      res.statusCode = 304
      res.setHeader('ETag', etag)
      res.end()
      return
    }
    currentData = replaced
  }

  for (let pass = 0; pass < 2; pass++) {
    if (isResponseAborted(request, res)) return
    let rawBuffer = Buffer.from(JSON.stringify(currentData), 'utf8')
    let rawBytes = rawBuffer.byteLength
    let varyGzip = rawBytes >= MIN_GZIP_BYTES
    let compressed = null

    if (
      varyGzip
      && rawBytes <= MAX_GZIP_INPUT_BYTES
      && activeGzipCount < MAX_CONCURRENT_GZIP
      && acceptsGzipEncoding(request?.headers?.['accept-encoding'])
    ) {
      activeGzipCount++
      try {
        compressed = await compressImpl(rawBuffer, { level: DYNAMIC_JSON_GZIP_LEVEL })
      } finally {
        activeGzipCount = Math.max(0, activeGzipCount - 1)
      }
      if (isResponseAborted(request, res)) return
    }

    if (typeof beforeCommit === 'function') {
      const nextData = await beforeCommit()
      if (isResponseAborted(request, res)) return
      if (nextData !== undefined) {
        currentData = nextData
        if (pass === 0) continue
        // 连续第二次异步复核期间权限再次变化：直接绑定最新筛选结果同步序列化提交，绝不丢弃末次复核结果。
        rawBuffer = Buffer.from(JSON.stringify(currentData), 'utf8')
        rawBytes = rawBuffer.byteLength
        varyGzip = rawBytes >= MIN_GZIP_BYTES
        compressed = null
      }
    }

    if (isResponseAborted(request, res)) return
    res.statusCode = status
    res.setHeader('Content-Type', 'application/json; charset=utf-8')
    if (typeof etag === 'string' && etag) res.setHeader('ETag', etag)
    if (varyGzip) res.setHeader('Vary', 'Accept-Encoding')
    if (compressed) {
      res.setHeader('Content-Encoding', 'gzip')
      res.setHeader('Content-Length', String(compressed.byteLength))
      if (request?.method === 'HEAD') res.end()
      else res.end(compressed)
      return
    }
    if (request?.headers) res.setHeader('Content-Length', String(rawBytes))
    if (request?.method === 'HEAD') res.end()
    else res.end(rawBuffer)
    return
  }
}
