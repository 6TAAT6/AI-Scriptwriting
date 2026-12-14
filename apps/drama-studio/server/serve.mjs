import { createServer } from 'node:http'
import { constants } from 'node:fs'
import { lstat, open, realpath, stat } from 'node:fs/promises'
import { promisify } from 'node:util'
import { gzip as gzipCallback } from 'node:zlib'
import path from 'node:path'
import { createStudioEdge } from './index.mjs'
import { staticBoundary } from './static-boundary.mjs'
import { WorkerPool } from './worker-pool.mjs'
import { acceptsGzipEncoding, matchesIfNoneMatch } from './http-compression.mjs'
import { parsePublicOrigin } from './origin-policy.mjs'

const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.png': 'image/png', '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon', '.woff': 'font/woff', '.woff2': 'font/woff2'
}
const gzipAsync = promisify(gzipCallback)
const COMPRESSIBLE_EXT = new Set(['.html', '.js', '.css', '.svg'])
const IMMUTABLE_ASSET_RE = /^\/assets\/.+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$/
const MAX_CACHEABLE_ASSET_BYTES = 8 * 1024 * 1024
const ASSET_CACHE_BUDGET_BYTES = 16 * 1024 * 1024
const PATH_META_CACHE_LIMIT = 512
const HTTP_KEEP_ALIVE_TIMEOUT_MS = 65_000
const HTTP_HEADERS_TIMEOUT_MS = 66_000

const LOOPBACK_HOSTS = new Map([['127.0.0.1', '127.0.0.1'], ['localhost', '127.0.0.1'], ['::1', '::1'], ['[::1]', '::1']])
const contains = (root, candidate) => candidate.startsWith(root + path.sep)
function missing(res) {
  if (res.headersSent) { res.destroy(); return }
  res.statusCode = 404
  res.setHeader('Content-Type', 'text/plain; charset=utf-8')
  res.setHeader('Cache-Control', 'no-store')
  res.end('页面不存在。')
}

/** 正式入口只读取已构建的公开资产，关闭时先收回会话与员工进程，再释放监听。 */
export async function startStudioServer({ repoRoot, appRoot, backend, backendToken, hermesHome = path.join(repoRoot, '.hermes'), dataDir, host = '127.0.0.1', port = 10619, workerPool, publicOrigin, allowedOrigins, cookieName, identity, companySso }) {
  const configured = parsePublicOrigin(publicOrigin)
  const bindHost = LOOPBACK_HOSTS.get(host) ?? (configured ? host : null)
  if (!bindHost) throw new Error('未设置公开访问地址时，工作区仅支持本机回环地址。')
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error('工作区端口无效。')
  const dist = await realpath(path.join(appRoot, 'dist'))
  const index = await realpath(path.join(dist, 'index.html'))
  if (!contains(dist, index) || !(await stat(index)).isFile()) throw new Error('请先构建工作区前端。')
  const pool = workerPool ?? new WorkerPool({ repoRoot, hermesHome })
  if (typeof pool.initialize === 'function') void pool.initialize().catch(() => {})
  const edge = await createStudioEdge({ repoRoot, backend, backendToken, hermesHome, dataDir, workerPool: pool, publicOrigin, allowedOrigins, cookieName, identity, companySso })
  const sockets = new Set()
  const assetCache = new Map()
  const assetInflight = new Map()
  const pathMetaCache = new Map()
  let assetCacheBytes = 0
  let closing, shuttingDown = false, middleware

  function storePathMeta(pathname, meta) {
    pathMetaCache.delete(pathname)
    while (pathMetaCache.size >= PATH_META_CACHE_LIMIT) {
      pathMetaCache.delete(pathMetaCache.keys().next().value)
    }
    pathMetaCache.set(pathname, meta)
  }

  function storeCachedAsset(key, entry) {
    const bytes = entry.raw.byteLength + (entry.gzipped ? entry.gzipped.byteLength : 0)
    const previous = assetCache.get(key)
    if (previous) {
      assetCacheBytes -= previous.bytes
      assetCache.delete(key)
    }
    while (assetCache.size > 0 && assetCacheBytes + bytes > ASSET_CACHE_BUDGET_BYTES) {
      const oldestKey = assetCache.keys().next().value
      const oldest = assetCache.get(oldestKey)
      assetCacheBytes -= oldest?.bytes || 0
      assetCache.delete(oldestKey)
    }
    if (bytes <= ASSET_CACHE_BUDGET_BYTES) {
      entry.bytes = bytes
      assetCache.set(key, entry)
      assetCacheBytes += bytes
    }
  }

  function sendCachedAsset(req, res, meta, cached, wantsGzip) {
    res.setHeader('Content-Type', meta.type)
    res.setHeader('Cache-Control', meta.cacheControl)
    res.setHeader('ETag', meta.etag)
    if (meta.compressible) res.setHeader('Vary', 'Accept-Encoding')
    if (!meta.isEntryHtml && matchesIfNoneMatch(req.headers['if-none-match'], meta.etag)) {
      res.statusCode = 304
      res.end()
      return
    }
    const useGzip = Boolean(wantsGzip && cached.gzipped)
    const payload = useGzip ? cached.gzipped : cached.raw
    res.statusCode = 200
    if (useGzip) res.setHeader('Content-Encoding', 'gzip')
    res.setHeader('Content-Length', payload.byteLength)
    if (req.method === 'HEAD') { res.end(); return }
    res.end(payload)
  }

  async function serveFile(req, res) {
    let handle
    try {
      const pathname = new URL(req.url, 'http://localhost').pathname
      const isEntryHtml = pathname === '/' || pathname === '/auth/company/callback'
      const filename = isEntryHtml ? 'index.html' : pathname.slice(1)

      // 静态资源快路径：内容哈希 immutable 资产命中内存缓存时零 syscall 直出；其余资产仅做单次 lstat 核验防符号链接替换。
      const meta = pathMetaCache.get(pathname)
      if (meta) {
        const wantsGzip = meta.compressible && acceptsGzipEncoding(req.headers['accept-encoding'])
        const cached = assetCache.get(meta.cacheKey)
        if (cached && (!wantsGzip || cached.gzipped)) {
          if (meta.immutable) {
            sendCachedAsset(req, res, meta, cached, wantsGzip)
            return
          }
          const currentStat = await lstat(meta.candidate).catch(() => null)
          if (
            currentStat
            && currentStat.isFile()
            && !currentStat.isSymbolicLink()
            && `${currentStat.dev}:${currentStat.ino}:${Math.trunc(currentStat.mtimeMs)}:${currentStat.size}` === meta.cacheKey
          ) {
            sendCachedAsset(req, res, meta, cached, wantsGzip)
            return
          }
          pathMetaCache.delete(pathname)
        }
      }

      const candidate = await realpath(path.join(dist, filename))
      if (!contains(dist, candidate)) { missing(res); return }
      const ext = path.extname(filename)
      const type = MIME[ext]
      if (!type) { missing(res); return }
      handle = await open(candidate, constants.O_RDONLY | constants.O_NOFOLLOW)
      const info = await handle.stat()
      if (!info.isFile()) { missing(res); return }
      const etag = `W/"${info.size.toString(16)}-${Math.trunc(info.mtimeMs).toString(16)}"`
      const immutable = !isEntryHtml && IMMUTABLE_ASSET_RE.test(pathname)
      const cacheControl = isEntryHtml
        ? 'no-store'
        : immutable
          ? 'public, max-age=31536000, immutable'
          : 'public, max-age=0, must-revalidate'
      const compressible = COMPRESSIBLE_EXT.has(ext) && info.size >= 512 && info.size <= MAX_CACHEABLE_ASSET_BYTES
      const cacheKey = `${info.dev}:${info.ino}:${Math.trunc(info.mtimeMs)}:${info.size}`
      if (info.size <= MAX_CACHEABLE_ASSET_BYTES) {
        storePathMeta(pathname, { candidate, type, etag, cacheControl, compressible, cacheKey, immutable, isEntryHtml })
      }
      res.setHeader('Content-Type', type)
      res.setHeader('Cache-Control', cacheControl)
      res.setHeader('ETag', etag)
      if (compressible) res.setHeader('Vary', 'Accept-Encoding')
      if (!isEntryHtml && matchesIfNoneMatch(req.headers['if-none-match'], etag)) {
        res.statusCode = 304
        res.end()
        return
      }
      const wantsGzip = compressible && acceptsGzipEncoding(req.headers['accept-encoding'])
      let cached = info.size <= MAX_CACHEABLE_ASSET_BYTES ? assetCache.get(cacheKey) : null
      if (info.size <= MAX_CACHEABLE_ASSET_BYTES && (!cached || (wantsGzip && !cached.gzipped))) {
        const inflightKey = `${cacheKey}:${wantsGzip ? 'gzip' : 'raw'}`
        let loading = assetInflight.get(inflightKey)
        if (!loading) {
          const rawPromise = cached ? Promise.resolve(cached.raw) : handle.readFile()
          loading = (async () => {
            const raw = await rawPromise
            const gzipped = cached?.gzipped ?? (wantsGzip ? await gzipAsync(raw, { level: 6 }) : null)
            const entry = { raw, gzipped, bytes: 0 }
            storeCachedAsset(cacheKey, entry)
            return entry
          })().finally(() => {
            if (assetInflight.get(inflightKey) === loading) assetInflight.delete(inflightKey)
          })
          assetInflight.set(inflightKey, loading)
        }
        cached = await loading
      }
      const useGzip = Boolean(wantsGzip && cached?.gzipped)
      const payload = useGzip ? cached.gzipped : cached?.raw
      res.statusCode = 200
      if (useGzip) res.setHeader('Content-Encoding', 'gzip')
      res.setHeader('Content-Length', payload ? payload.byteLength : info.size)
      if (req.method === 'HEAD') { res.end(); return }
      if (payload) { res.end(payload); return }
      const stream = handle.createReadStream({ autoClose: false })
      await new Promise((resolve, reject) => {
        const cleanup = () => stream.destroy()
        stream.on('error', error => { cleanup(); reject(error) })
        res.on('error', error => { cleanup(); reject(error) })
        res.on('close', () => { cleanup(); resolve() })
        stream.pipe(res)
      })
    } catch {
      missing(res)
    } finally { await handle?.close() }
  }

  const httpServer = createServer((req, res) => {
    try {
      staticBoundary(req, res, () => {
        if (shuttingDown) {
          res.writeHead(503, { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store', Connection: 'close' })
          res.end('工作区正在关闭，请稍后重试。'); return
        }
        middleware(req, res, () => { void serveFile(req, res) })
      })
    } catch { missing(res) }
  })
  // 对齐反向代理长连接回收窗口（Nginx/隧道常见 60s），避免半开连接误触发 502。
  httpServer.keepAliveTimeout = HTTP_KEEP_ALIVE_TIMEOUT_MS
  httpServer.headersTimeout = HTTP_HEADERS_TIMEOUT_MS
  httpServer.on('connection', socket => { sockets.add(socket); socket.once('close', () => sockets.delete(socket)) })
  httpServer.on('upgrade', (req, socket) => {
    try { if (shuttingDown || new URL(req.url, 'http://localhost').pathname !== '/api/ws') socket.destroy() }
    catch { socket.destroy() }
  })
  edge.install({ middlewares: { use(handler) { middleware = handler } }, httpServer })
  const close = () => {
    if (closing) return closing
    shuttingDown = true
    closing = (async () => {
      try { await edge.close() }
      finally {
        const stopped = new Promise((resolve, reject) => {
          httpServer.close(error => error && error.code !== 'ERR_SERVER_NOT_RUNNING' ? reject(error) : resolve())
        })
        httpServer.closeAllConnections()
        for (const socket of sockets) socket.destroy()
        await stopped
      }
    })()
    return closing
  }
  try {
    await new Promise((resolve, reject) => {
      const failed = error => { httpServer.off('listening', ready); reject(error) }
      const ready = () => { httpServer.off('error', failed); resolve() }
      httpServer.once('error', failed)
      httpServer.once('listening', ready)
      httpServer.listen(port, bindHost)
    })
  } catch (error) { await close(); throw error }
  return { httpServer, close }
}
