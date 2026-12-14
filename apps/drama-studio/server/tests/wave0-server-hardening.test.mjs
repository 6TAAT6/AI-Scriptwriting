import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { mkdtemp, mkdir, readFile, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import {
  createInferenceBroker,
  createResponseIdHasher,
  createUpstreamDispatcher,
  describeNotFoundRequest,
} from '../inference-broker.mjs'
import { createStudioEdge } from '../index.mjs'
import {
  createLoginRateLimiter,
  loadTrustedProxyPeers,
  normalizeIp,
  parseTrustedProxyPeers,
  resolveClientIp,
} from '../login-ip.mjs'

const CANARY = 'fixture-wave0-secret-99182'

function readDispatcherOptions(dispatcher) {
  const sym = Object.getOwnPropertySymbols(dispatcher).find(symbol => symbol.toString() === 'Symbol(options)')
  return sym ? dispatcher[sym] : null
}

test('inference-broker 404 诊断输出低基数脱敏路径且永不泄密、保留真实 404 可见性', async t => {
  const diagnostics = []
  const broker = await createInferenceBroker({
    baseUrl: 'http://127.0.0.1:1/v1',
    apiKey: CANARY,
    models: ['model-a'],
    defaultModel: 'model-a',
    apiMode: 'chat_completions',
    onDiagnostic: row => diagnostics.push(row),
  })
  t.after(() => broker.close())
  const scope = broker.scope('diag-user')
  const scopeRouteId = new URL(scope.base_url).pathname.split('/')[2]

  // 1. 合法白名单路由携带 query 触发 404：记录 hasQuery=true、剥离 query 值、掩码 scope 令牌
  const withQuery = await fetch(
    `${scope.base_url}/chat/completions?api_key=${CANARY}&token=${scope.token}`,
    { method: 'POST', headers: { authorization: 'Bearer ' + scope.token } }
  )
  assert.equal(withQuery.status, 404)
  const diagQuery = diagnostics.at(-1)
  assert.equal(diagQuery.event, 'studio.inference.rejected')
  assert.equal(diagQuery.status, 404)
  assert.equal(diagQuery.code, 'request_not_found')
  assert.equal(diagQuery.method, 'POST')
  assert.equal(diagQuery.hasQuery, true)
  assert.equal(diagQuery.pathShape, '/scope/[redacted]/v1/chat/completions')

  // 2. 非白名单路径携带敏感段与数字 ID：高基数与密钥段均被脱敏，且正常路由段可读
  const badPath = await fetch(
    `${scope.base_url}/files/7676486220452482072/sk-proj-secret123456/${CANARY}/${scope.token}`,
    { method: 'GET' }
  )
  assert.equal(badPath.status, 404)
  const diagBadPath = diagnostics.at(-1)
  assert.equal(diagBadPath.method, 'GET')
  assert.equal(diagBadPath.hasQuery, false)
  assert.equal(diagBadPath.pathShape, '/scope/[redacted]/v1/files/[id]/[redacted]/[redacted]/[redacted]')

  // 3. 超长路径截断长度 <= 120
  const longPath = await fetch(`${scope.base_url}/` + Array.from({ length: 40 }, () => 'seg').join('/'), { method: 'GET' })
  assert.equal(longPath.status, 404)
  const diagLong = diagnostics.at(-1)
  assert.ok(diagLong.pathShape.length <= 120, `pathShape 超过 120 字符：${diagLong.pathShape.length}`)
  assert.ok(diagLong.pathShape.startsWith('/scope/[redacted]/v1/'))

  // 4. 短 scope（>=8 字符）及未知 HTTP 方法均归一化为低基数值
  const helperDiag = describeNotFoundRequest({ method: 'PROPFIND', url: '/scope/short_id_1234/v1/models?x=secret' }, [CANARY])
  assert.equal(helperDiag.method, 'OTHER')
  assert.equal(helperDiag.hasQuery, true)
  assert.equal(helperDiag.pathShape, '/scope/[redacted]/v1/models')

  // 5. 全部 404 均保留诊断可见性，且绝不包含任何密钥/令牌/query 值
  assert.equal(diagnostics.length, 3)
  const serialized = JSON.stringify(diagnostics)
  for (const secret of [CANARY, scope.token, scopeRouteId, 'sk-proj-secret123456', 'api_key']) {
    assert.ok(!serialized.includes(secret), `404 诊断意外泄露敏感信息：${secret}`)
  }
})

test('inference-broker 上游连接池关闭 300s 截断，支持精简运行期回退并优雅关闭连接池', async t => {
  // 1. 验证默认 undici 与无 undici 依赖时回退 Node 24 内置 Agent 均具备目标连接池参数
  const primaryDispatcher = await createUpstreamDispatcher()
  assert.ok(primaryDispatcher, '应构造有效的上游连接池')
  const primaryOpts = readDispatcherOptions(primaryDispatcher)
  assert.equal(primaryOpts?.headersTimeout, 0)
  assert.equal(primaryOpts?.bodyTimeout, 0)
  assert.equal(primaryOpts?.keepAliveTimeout, 60_000)
  assert.equal(primaryOpts?.connections, 128)
  await primaryDispatcher.close()
  assert.equal(primaryDispatcher.closed, true)

  const fallbackDispatcher = await createUpstreamDispatcher(undefined, async () => {
    const err = new Error('Cannot find package undici')
    err.code = 'ERR_MODULE_NOT_FOUND'
    throw err
  })
  assert.ok(fallbackDispatcher, '缺少 npm undici 时应无缝回退 Node 24 内置 Agent')
  const fallbackOpts = readDispatcherOptions(fallbackDispatcher)
  assert.equal(fallbackOpts?.headersTimeout, 0)
  assert.equal(fallbackOpts?.bodyTimeout, 0)
  assert.equal(fallbackOpts?.keepAliveTimeout, 60_000)
  assert.equal(fallbackOpts?.connections, 128)
  await fallbackDispatcher.close()
  assert.equal(fallbackDispatcher.closed, true)

  // 2. 验证真实代理转发将连接池传入上游 fetch，超时统一由 inferenceDeadline 管控且 close() 优雅关闭连接池
  let delayMs = 1300
  const upstream = createServer((req, res) => {
    req.resume()
    const timer = setTimeout(() => {
      if (res.destroyed) return
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ id: 'slow-1', choices: [{ message: { content: '深度思考完成' } }] }))
    }, delayMs)
    res.once('close', () => clearTimeout(timer))
  })
  upstream.listen(0, '127.0.0.1')
  await once(upstream, 'listening')
  t.after(() => { upstream.closeAllConnections(); return new Promise(resolve => upstream.close(resolve)) })

  const seenDispatchers = []
  const realFetch = globalThis.fetch
  const broker = await createInferenceBroker({
    baseUrl: `http://127.0.0.1:${upstream.address().port}/v1`,
    apiKey: CANARY,
    models: ['deep-think'],
    defaultModel: 'deep-think',
    apiMode: 'chat_completions',
    timeouts: { firstResponseMs: 3000, idleMs: 2000, totalMs: 8000 },
  })
  t.after(() => broker.close())
  const scope = broker.scope('deep-user')

  t.mock.method(globalThis, 'fetch', (input, init) => {
    if (String(input).includes(`:${upstream.address().port}/`)) {
      seenDispatchers.push(init?.dispatcher)
    }
    return realFetch(input, init)
  })

  const okRes = await realFetch(scope.base_url + '/chat/completions', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + scope.token, 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'deep-think', messages: [{ role: 'user', content: '长思考' }] }),
  })
  assert.equal(okRes.status, 200)
  assert.equal((await okRes.json()).choices[0].message.content, '深度思考完成')
  assert.equal(seenDispatchers.length, 1)
  const activeDispatcher = seenDispatchers[0]
  assert.ok(activeDispatcher, '上游推理 fetch 必须携带定制 dispatcher')
  assert.equal(readDispatcherOptions(activeDispatcher)?.headersTimeout, 0)
  assert.equal(readDispatcherOptions(activeDispatcher)?.bodyTimeout, 0)

  // 并发重复关闭 broker 须优雅关闭连接池且幂等
  await Promise.all([broker.close(), broker.close()])
  assert.equal(activeDispatcher.closed, true)

  // 另建短超时 broker 验证 inferenceDeadline 独立接管超时并返回 504 provider_first_response_timeout
  delayMs = 1500
  const shortBroker = await createInferenceBroker({
    baseUrl: `http://127.0.0.1:${upstream.address().port}/v1`,
    apiKey: CANARY,
    models: ['deep-think'],
    defaultModel: 'deep-think',
    apiMode: 'chat_completions',
    timeouts: { firstResponseMs: 400, idleMs: 1000, totalMs: 5000 },
  })
  t.after(() => shortBroker.close())
  const shortScope = shortBroker.scope('timeout-user')
  const timedOut = await realFetch(shortScope.base_url + '/chat/completions', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + shortScope.token, 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'deep-think', messages: [{ role: 'user', content: '超时检验' }] }),
  })
  assert.equal(timedOut.status, 504)
  assert.equal((await timedOut.json()).error.code, 'provider_first_response_timeout')
})

test('observeResponse 缓存上次响应 ID 的 SHA-256，流式逐 token 不重复哈希且 ID 变更时刷新', async t => {
  // 1. 哈希器单测：相同 ID 仅计算一次，空值不覆盖，ID 变更立即重算
  let hashCalls = 0
  const hasher = createResponseIdHasher(id => {
    hashCalls++
    return createHash('sha256').update(id).digest('hex')
  })
  const expectedA = createHash('sha256').update('chatcmpl-stream-a').digest('hex')
  const expectedB = createHash('sha256').update('chatcmpl-stream-b').digest('hex')
  for (let i = 0; i < 100; i++) assert.equal(hasher('chatcmpl-stream-a'), expectedA)
  assert.equal(hashCalls, 1)
  assert.equal(hasher(undefined), expectedA)
  assert.equal(hasher(''), expectedA)
  assert.equal(hashCalls, 1)
  assert.equal(hasher('chatcmpl-stream-b'), expectedB)
  assert.equal(hashCalls, 2)

  // 2. 真实 SSE 端到端验证：多块同 ID 与中途切换 ID 均在成功诊断中保留精确指纹且不泄露原始 ID
  let mode = 'same'
  const diagnostics = []
  const upstream = createServer((req, res) => {
    req.resume()
    res.writeHead(200, { 'content-type': 'text/event-stream' })
    for (let i = 0; i < 20; i++) {
      const id = mode === 'change' && i >= 15 ? 'chatcmpl-stream-b' : 'chatcmpl-stream-a'
      res.write(`data: ${JSON.stringify({ id, choices: [{ delta: { content: '字' } }] })}\n\n`)
    }
    res.end('data: [DONE]\n\n')
  })
  upstream.listen(0, '127.0.0.1')
  await once(upstream, 'listening')
  const broker = await createInferenceBroker({
    baseUrl: `http://127.0.0.1:${upstream.address().port}/v1`,
    apiKey: CANARY,
    models: ['model-a'],
    defaultModel: 'model-a',
    apiMode: 'chat_completions',
    onDiagnostic: row => diagnostics.push(row),
  })
  t.after(async () => {
    await broker.close()
    upstream.closeAllConnections()
    await new Promise(resolve => upstream.close(resolve))
  })
  const scope = broker.scope('hash-cache-user')
  const postStream = () => fetch(scope.base_url + '/chat/completions', {
    method: 'POST',
    headers: { authorization: 'Bearer ' + scope.token, 'content-type': 'application/json' },
    body: JSON.stringify({ model: 'model-a', messages: [{ role: 'user', content: '流式' }], stream: true }),
  }).then(r => r.text())

  await postStream()
  assert.equal(diagnostics.at(-1).event, 'studio.inference.success')
  assert.equal(diagnostics.at(-1).responseIdHash, expectedA)

  mode = 'change'
  await postStream()
  assert.equal(diagnostics.at(-1).responseIdHash, expectedB)
  assert.ok(!JSON.stringify(diagnostics).includes('chatcmpl-stream-a'))
  assert.ok(!JSON.stringify(diagnostics).includes('chatcmpl-stream-b'))
})

test('login-ip 规则规范化 IP、防不可信头伪造，且限流 Map 严格遵守过期清理与容量上限', () => {
  // 1. IP 规范化与异常值拒绝
  assert.equal(normalizeIp('192.168.10.36'), '192.168.10.36')
  assert.equal(normalizeIp('::ffff:192.168.10.36'), '192.168.10.36')
  assert.equal(normalizeIp('0:0:0:0:0:ffff:c0a8:a24'), '192.168.10.36')
  assert.equal(normalizeIp('2001:0DB8:0:0::1'), '2001:db8::1')
  assert.equal(normalizeIp('203.0.113.7, 203.0.113.8'), null)
  assert.equal(normalizeIp(['203.0.113.7']), null)
  assert.equal(normalizeIp('fe80::1%en0'), null)
  assert.equal(normalizeIp('not-an-ip'), null)

  // 2. 可信代理对端规则（仅命中白名单采信 x-real-ip，其余一律忽略）
  const trusted = parseTrustedProxyPeers(['192.168.10.36'])
  assert.deepEqual(
    resolveClientIp({ socket: { remoteAddress: '::ffff:192.168.10.36' }, headers: { 'x-real-ip': '203.0.113.7' } }, trusted),
    { ip: '203.0.113.7', source: 'trusted_proxy' }
  )
  assert.deepEqual(
    resolveClientIp({ socket: { remoteAddress: '198.51.100.9' }, headers: { 'x-real-ip': '203.0.113.99' } }, trusted),
    { ip: '198.51.100.9', source: 'peer' }
  )
  assert.deepEqual(
    resolveClientIp({ socket: { remoteAddress: '192.168.10.36' }, headers: { 'x-real-ip': '203.0.113.7, 203.0.113.8' } }, trusted),
    { ip: '192.168.10.36', source: 'peer' }
  )
  assert.throws(() => parseTrustedProxyPeers(['invalid-ip']), /无效/)

  // 3. attempts Map 过期清理与容量上限（<= maxEntries）
  let clock = 1_000_000
  const limiter = createLoginRateLimiter({
    trustedPeers: parseTrustedProxyPeers(['127.0.0.1']),
    windowMs: 60_000,
    accountLimit: 20,
    ipLimit: 120,
    maxEntries: 5,
    now: () => clock,
  })
  try {
    for (let i = 0; i < 20; i++) {
      limiter.checkIp({ socket: { remoteAddress: '127.0.0.1' }, headers: { 'x-real-ip': `203.0.113.${i + 1}` } })
      assert.ok(limiter.size <= 5, `Map 大小超限：${limiter.size}`)
    }
    assert.equal(limiter.size, 5)
    clock += 60_001
    limiter.prune()
    assert.equal(limiter.size, 0, '过期条目必须全部清理')
  } finally {
    limiter.close()
  }
})

test('index.mjs 反代登录限流按可信 x-real-ip 与账号隔离、拦截伪造头并复用运维可信代理配置', async t => {
  async function startEdge(t, { trustedProxyPeers, opsSnapshot } = {}) {
    const root = await mkdtemp(path.join(tmpdir(), 'studio-rate-'))
    const savedSnapshot = process.env.JUBAO_OPS_SNAPSHOT
    if (opsSnapshot) {
      const stateDir = path.join(root, 'ops', 'state')
      await mkdir(stateDir, { recursive: true })
      await writeFile(
        path.join(root, 'ops', 'config.json'),
        JSON.stringify({ login_ip: { enabled: true, trusted_proxy_peers: opsSnapshot, retention_days: 30 } })
      )
      process.env.JUBAO_OPS_SNAPSHOT = path.join(stateDir, 'live.json')
    } else {
      delete process.env.JUBAO_OPS_SNAPSHOT
    }
    const backend = createServer((_req, res) => { res.setHeader('content-type', 'application/json'); res.end('{}') })
    backend.listen(0, '127.0.0.1')
    await once(backend, 'listening')
    let middleware
    const server = createServer((req, res) => middleware(req, res, () => { res.statusCode = 404; res.end() }))
    server.listen(0, '127.0.0.1')
    await once(server, 'listening')
    const origin = `http://127.0.0.1:${server.address().port}`
    const companySso = {
      callback: `${origin}/auth/company/callback`,
      begin: () => ({ transaction: 'tx-' + Math.random().toString(36).slice(2), url: 'https://account.example/sso' }),
      close: () => {},
    }
    const edge = await createStudioEdge({
      backend: `http://127.0.0.1:${backend.address().port}`,
      backendToken: 'fixture-token',
      dataDir: path.join(root, 'state'),
      repoRoot: root,
      publicOrigin: origin,
      identity: { enabled: true },
      companySso,
      trustedProxyPeers,
      provisionProfile: async () => {},
    })
    await edge.seedRoot('root-wave0-pass')
    edge.install({ middlewares: { use(fn) { middleware = fn } }, httpServer: server })
    t.after(async () => {
      if (savedSnapshot === undefined) delete process.env.JUBAO_OPS_SNAPSHOT
      else process.env.JUBAO_OPS_SNAPSHOT = savedSnapshot
      await edge.close()
      server.closeAllConnections()
      backend.closeAllConnections()
      await Promise.all([new Promise(r => server.close(r)), new Promise(r => backend.close(r))])
      await rm(root, { recursive: true, force: true })
    })
    const post = (route, body, headers = {}) => fetch(origin + route, {
      method: 'POST',
      headers: { Origin: origin, 'Content-Type': 'application/json', ...headers },
      body: JSON.stringify(body),
    }).then(async r => ({ status: r.status, data: await r.json() }))
    return { post, edge }
  }

  // 场景 A：不可信对端（默认空列表）——客户端轮换伪造 X-Real-IP 爆破同一账号，第 21 次必被 429 拦截
  const untrusted = await startEdge(t)
  for (let i = 1; i <= 20; i++) {
    const res = await untrusted.post(
      '/studio/auth/login',
      { username: 'root', password: 'wrong-password' },
      { 'x-real-ip': `198.51.100.${i}` }
    )
    assert.equal(res.status, 401, `第 ${i} 次应为密码错误而非误限流`)
  }
  const spoofedBlocked = await untrusted.post(
    '/studio/auth/login',
    { username: 'root', password: 'wrong-password' },
    { 'x-real-ip': '198.51.100.99' }
  )
  assert.equal(spoofedBlocked.status, 429, '未配置可信代理时伪造 X-Real-IP 不得绕过单账号 20 次/分限流')

  // 场景 B：可信反代对端（通过 JUBAO_OPS_SNAPSHOT 自动读取 trusted_proxy_peers=['127.0.0.1']）
  const proxied = await startEdge(t, { opsSnapshot: ['127.0.0.1'] })

  // B1. 25 个不同客户端 IP 经反代调用公司 SSO /start 与登录：互不干扰，零 429
  for (let i = 1; i <= 25; i++) {
    const sso = await proxied.post('/studio/auth/company/start', {}, { 'x-real-ip': `203.0.113.${i}` })
    assert.equal(sso.status, 200, `独立客户端 IP ${i} 不应共享反代限流桶`)
  }

  // B2. 同一办公室 NAT IP 下 25 个不同账号登录：按 (IP, 账号) 分桶，避免早高峰共用 20 次/分误伤
  for (let i = 1; i <= 25; i++) {
    const res = await proxied.post(
      '/studio/auth/login',
      { username: `staff_${i}`, password: 'wrong-password' },
      { 'x-real-ip': '203.0.113.200' }
    )
    assert.equal(res.status, 401, `同 NAT 下第 ${i} 位不同员工不应触发 429`)
  }

  // B3. 同一客户端 IP 针对同一账号爆破 21 次 -> 精准返回 429，不影响其他账号或其他客户端 IP
  for (let i = 1; i <= 20; i++) {
    const res = await proxied.post(
      '/studio/auth/login',
      { username: 'root', password: 'wrong-password' },
      { 'x-real-ip': '203.0.113.201' }
    )
    assert.equal(res.status, 401)
  }
  const sameAccBlocked = await proxied.post(
    '/studio/auth/login',
    { username: 'root', password: 'root-wave0-pass' },
    { 'x-real-ip': '203.0.113.201' }
  )
  assert.equal(sameAccBlocked.status, 429)

  const otherIpOk = await proxied.post(
    '/studio/auth/login',
    { username: 'root', password: 'root-wave0-pass' },
    { 'x-real-ip': '203.0.113.202' }
  )
  assert.equal(otherIpOk.status, 200, '另一真实客户端 IP 应正常登录')

  // B4. 畸形多值 X-Real-IP 不得绕过限流（统一回落到代理对端 IP 桶）
  for (let i = 1; i <= 20; i++) {
    const res = await proxied.post(
      '/studio/auth/login',
      { username: 'malformed_target', password: 'wrong-password' },
      { 'x-real-ip': `198.51.100.${i}, 198.51.100.250` }
    )
    assert.equal(res.status, 401)
  }
  const malformedBlocked = await proxied.post(
    '/studio/auth/login',
    { username: 'malformed_target', password: 'wrong-password' },
    { 'x-real-ip': '198.51.100.99, 198.51.100.250' }
  )
  assert.equal(malformedBlocked.status, 429, '多值畸形 X-Real-IP 必须回落对端 IP 且触发 429')

  // B5. loadTrustedProxyPeers 在配置缺失时闭环降级为空集合
  const emptyPeers = await loadTrustedProxyPeers('/nonexistent/ops/state/live.json')
  assert.equal(emptyPeers.size, 0)
})

test('index.mjs 不存在未 await 的 json()/sessionResponse() 调用，且异步响应失败不会逃逸成 unhandledRejection', async t => {
  // 1. 源码静态守卫：确保 index.mjs 中所有 json( / sessionResponse( 调用均被 await、return 或带 .catch 兜底
  const indexSource = await readFile(new URL('../index.mjs', import.meta.url), 'utf8')
  const lines = indexSource.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (line.includes('function json(') || line.includes('const sessionResponse =')) continue
    for (const call of ['json(', 'sessionResponse(']) {
      let pos = 0
      while ((pos = line.indexOf(call, pos)) !== -1) {
        const beforeChar = pos > 0 ? line[pos - 1] : ''
        if (/[A-Za-z0-9_$.]/.test(beforeChar)) {
          pos += call.length
          continue
        }
        const prefix = line.slice(0, pos)
        const suffix = line.slice(pos)
        const handled = /\b(?:await|return)\s+$/.test(prefix) || /\.catch\(/.test(suffix)
        assert.ok(handled, `index.mjs:${i + 1} 发现未 await/catch 的异步响应调用：${line.trim()}`)
        pos += call.length
      }
    }
  }

  // 2. 运行时守卫：在响应提交阶段抛出同步/异步写入错误，验证完全被 middleware 吸收，不触发 unhandledRejection
  const root = await mkdtemp(path.join(tmpdir(), 'studio-unhandled-'))
  const backend = createServer((_req, res) => { res.setHeader('content-type', 'application/json'); res.end('{}') })
  backend.listen(0, '127.0.0.1')
  await once(backend, 'listening')
  const edge = await createStudioEdge({
    backend: `http://127.0.0.1:${backend.address().port}`,
    backendToken: 'fixture-token',
    dataDir: path.join(root, 'state'),
    repoRoot: root,
    provisionProfile: async () => {},
  })
  let middleware
  edge.install({ middlewares: { use(fn) { middleware = fn } } })
  t.after(async () => {
    await edge.close()
    backend.closeAllConnections()
    await new Promise(resolve => backend.close(resolve))
    await rm(root, { recursive: true, force: true })
  })

  const unhandled = []
  const onUnhandled = reason => unhandled.push(reason)
  process.on('unhandledRejection', onUnhandled)
  t.after(() => process.off('unhandledRejection', onUnhandled))

  // 构造模拟响应对象：允许中间件写基础安全头，但在 sendJson 设置 Content-Type 时抛错，模拟压缩/提交异常
  let destroyed = false
  const fakeReq = {
    method: 'GET',
    url: '/studio/auth/options',
    headers: { host: '127.0.0.1', 'accept-encoding': 'gzip' },
    socket: { remoteAddress: '127.0.0.1', encrypted: false },
  }
  const fakeRes = {
    headersSent: false,
    destroyed: false,
    writableEnded: false,
    setHeader(name) {
      if (String(name).toLowerCase() === 'content-type') throw new Error('simulated sendJson failure')
    },
    end() { this.writableEnded = true },
    destroy() { destroyed = true; this.destroyed = true },
  }
  middleware(fakeReq, fakeRes, () => {})

  // 同时触发畸形 URL 的早期 400 路径
  let badUrlDestroyed = false
  const badUrlRes = {
    headersSent: false,
    destroyed: false,
    writableEnded: false,
    setHeader() { throw new Error('simulated bad url failure') },
    end() {},
    destroy() { badUrlDestroyed = true; this.destroyed = true },
  }
  middleware({ method: 'GET', url: 'http://[::1', headers: {}, socket: {} }, badUrlRes, () => {})

  await new Promise(resolve => setTimeout(resolve, 60))
  assert.equal(destroyed, true, 'sendJson 异常后应安全销毁响应连接')
  assert.equal(badUrlDestroyed, true, '畸形 URL 响应写入异常后应安全销毁连接')
  assert.equal(unhandled.length, 0, `不得逃逸 unhandledRejection：${unhandled.map(String).join('; ')}`)
})

test('scripts/serve.mjs 已配置 unhandledRejection 保活与 uncaughtException 优雅收回兜底', async () => {
  const serveScript = await readFile(new URL('../../scripts/serve.mjs', import.meta.url), 'utf8')
  assert.match(serveScript, /process\.on\(\s*['"]unhandledRejection['"]/, 'scripts/serve.mjs 必须注册 unhandledRejection 兜底')
  assert.match(serveScript, /process\.once\(\s*['"]uncaughtException['"]/, 'scripts/serve.mjs 必须注册 uncaughtException 优雅退出')
  assert.match(serveScript, /config\.trustedProxyPeers/, 'scripts/serve.mjs 应透传可选的 trustedProxyPeers 配置')
})
