import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createHash, randomBytes, randomUUID, scryptSync } from 'node:crypto'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { WebSocket, WebSocketServer } from 'ws'
import { CompanySso } from '../company-sso.mjs'
import { createStudioEdge } from '../index.mjs'

const SECRET = 'wave1-fixture-company-secret-123456'
const PASSWORD = 'wave1-fixture-password'
const opaque = () => randomBytes(32).toString('base64url')
const sha256 = value => createHash('sha256').update(value).digest('hex')

function readDispatcherOptions(dispatcher) {
  const sym = Object.getOwnPropertySymbols(dispatcher).find(symbol => symbol.toString() === 'Symbol(options)')
  return sym ? dispatcher[sym] : null
}

function makeUserRecord(id, username, name, role, extra = {}) {
  const salt = randomBytes(16)
  return {
    id,
    username,
    display_name: name,
    role,
    enabled: true,
    activated_at: '2026-10-01T00:00:00Z',
    profile: 'studio-' + id.replaceAll('-', '').slice(0, 20),
    version: 1,
    created_at: '2026-10-01T00:00:00Z',
    passwordHash: salt.toString('hex') + ':' + scryptSync(PASSWORD, salt, 64).toString('hex'),
    ...extra,
  }
}

async function companyFixture(t, { onProvision } = {}) {
  const directory = await mkdtemp(path.join(tmpdir(), 'studio-wave1-sso-'))
  const managerId = '18311314-470b-471f-a907-199af477d6cb'
  const empId = '22222222-470b-471f-a907-199af477d6cb'
  const root = makeUserRecord(randomUUID(), 'root', '系统管理员', 'super_admin', {
    profile: 'jubao-drama', organization: 'unassigned', auth_source: 'local', managed_organizations: [], conversation_organizations: [],
  })
  const manager = makeUserRecord(managerId, 'hq-manager', '横店经理', 'admin', {
    organization: 'hangzhou', auth_source: 'company', employee_id: '104', managed_organizations: ['chongqing'], conversation_organizations: [],
  })
  const employee = makeUserRecord(empId, 'hq-writer', '横店编剧', 'employee', {
    organization: 'hangzhou', auth_source: 'company', employee_id: '9002', managed_organizations: [], conversation_organizations: [],
  })
  await writeFile(path.join(directory, 'accounts.json'), JSON.stringify({ version: 2, users: [root, manager, employee], activation_codes: [] }))

  const launches = new Map()
  const tickets = new Map()
  const sessions = new Map()
  const revoked = new Set()
  const workerRevocations = []
  const prewarmCalls = []
  let sessionVerifyCalls = 0
  let verifyDelayMs = 0
  const employees = new Map([['104', '横店经理'], ['9002', '横店编剧']])
  let callback, middleware

  const accountServer = createServer(async (req, res) => {
    res.setHeader('Content-Type', 'application/json')
    const reject = () => { res.statusCode = 401; res.end(JSON.stringify({ ok: false })) }
    if (req.headers['x-sso-secret'] !== SECRET) return reject()
    const chunks = []; for await (const chunk of req) chunks.push(chunk)
    const data = JSON.parse(Buffer.concat(chunks).toString())
    if (data.appId !== 'web-wave1-company') return reject()
    let output
    if (req.url === '/sso/launch') {
      const id = launches.get(data.code); launches.delete(data.code)
      if (!id || revoked.has(id)) return reject()
      const ticket = randomUUID().replaceAll('-', '')
      tickets.set(ticket, { id, state: data.state, challenge: data.challenge })
      output = { url: callback + '#ticket=' + ticket + '&state=' + data.state }
    } else if (req.url === '/sso/exchange') {
      const saved = tickets.get(data.ticket); tickets.delete(data.ticket)
      if (!saved || saved.state !== data.state || saved.challenge !== sha256(data.verifier) || revoked.has(saved.id)) return reject()
      const session = 'jbs_' + opaque(); sessions.set(session, saved.id)
      output = {
        session, employeeId: saved.id,
        employee: { employeeId: saved.id, name: employees.get(saved.id), account: 'company-' + saved.id },
        expiresIn: 3600,
      }
    } else if (req.url === '/sso/session') {
      sessionVerifyCalls++
      if (verifyDelayMs > 0) await new Promise(resolve => setTimeout(resolve, verifyDelayMs))
      const id = sessions.get(data.session)
      if (!id || revoked.has(id)) return reject()
      output = { employeeId: id, employee: { employeeId: id, name: employees.get(id), account: 'company-' + id } }
    } else if (req.url === '/sso/employees') {
      const rows = [...employees].map(([employeeId, name]) => ({
        employeeId, name, account: 'company-' + employeeId, departmentId: 'd1', departmentName: '编剧部',
      }))
      output = { employees: rows, page: 1, pageSize: 200, total: rows.length, hasMore: false }
    } else return reject()
    res.end(JSON.stringify({ ok: true, code: 0, data: output }))
  })
  accountServer.listen(0, '127.0.0.1')
  await once(accountServer, 'listening')

  const runtime = createServer((req, res) => {
    res.setHeader('Content-Type', 'application/json')
    if (req.url?.startsWith('/api/sessions')) return res.end(JSON.stringify({ sessions: [] }))
    res.end('{}')
  })
  const nativeWss = new WebSocketServer({ server: runtime })
  nativeWss.on('connection', socket => socket.on('message', raw => {
    const call = JSON.parse(raw)
    socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { sessions: [] } }))
  }))
  runtime.listen(0, '127.0.0.1')
  await once(runtime, 'listening')

  const server = createServer((req, res) => middleware(req, res, () => { res.statusCode = 404; res.end() }))
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const origin = `http://127.0.0.1:${server.address().port}`
  callback = origin + '/auth/company/callback'
  const backend = `http://127.0.0.1:${runtime.address().port}`

  const company = new CompanySso({
    serverUrl: `http://127.0.0.1:${accountServer.address().port}`,
    callbackUrl: callback,
    appId: 'web-wave1-company',
    secret: SECRET,
    organizationByEmployee: { 104: 'hangzhou', 9002: 'hangzhou' },
  })
  const edge = await createStudioEdge({
    backend,
    backendToken: 'fixture-runtime',
    repoRoot: directory,
    dataDir: directory,
    publicOrigin: origin,
    cookieName: 'wave1_company_session',
    identity: { enabled: true },
    companySso: company,
    workerPool: {
      provision: async profile => { if (onProvision) await onProvision(profile) },
      get: async user => {
        prewarmCalls.push(user.profile)
        return { endpoint: backend, profile: user.profile, token: 'fixture-runtime' }
      },
      revoke: async profile => { workerRevocations.push(profile) },
      close: async () => {},
    },
  })
  edge.install({ middlewares: { use(fn) { middleware = fn } }, httpServer: server })

  const request = async (route, { body, session, cookie, method = body === undefined ? 'GET' : 'POST' } = {}) => {
    const response = await fetch(origin + '/studio' + route, {
      method,
      headers: {
        Origin: origin,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...((session?.cookie || cookie) ? { Cookie: session?.cookie || cookie } : {}),
        ...(session?.csrf ? { 'X-Studio-CSRF': session.csrf } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const data = await response.json()
    const cookies = response.headers.getSetCookie().map(value => value.split(';')[0])
    return {
      status: response.status,
      data,
      cookie: cookies.find(value => value.startsWith('wave1_company_session=') && !value.endsWith('=')),
      csrf: data.csrfToken,
    }
  }
  const loginCompany = id => {
    const code = opaque()
    launches.set(code, id)
    return request('/auth/company/launch', { body: { code } })
  }

  t.after(async () => {
    await edge.close()
    for (const socket of nativeWss.clients) socket.terminate()
    nativeWss.close()
    await Promise.all([server, accountServer, runtime].map(srv => new Promise(resolve => { srv.closeAllConnections(); srv.close(resolve) })))
    await rm(directory, { recursive: true, force: true })
  })

  return {
    origin, edge, company, managerId, empId, revoked, workerRevocations, prewarmCalls, request, loginCompany,
    getVerifyCalls: () => sessionVerifyCalls,
    resetVerifyCalls: () => { sessionVerifyCalls = 0 },
    setVerifyDelay: ms => { verifyDelayMs = ms },
  }
}

test('CompanySso 使用持久化 Keep-Alive 连接池并优雅关闭，保持并发 inflight 去重与 0ms 跨请求缓存', async t => {
  let upstreamHits = 0
  const srv = createServer(async (req, res) => {
    upstreamHits++
    const chunks = []; for await (const chunk of req) chunks.push(chunk)
    await new Promise(resolve => setTimeout(resolve, 40))
    res.setHeader('Content-Type', 'application/json')
    res.end(JSON.stringify({
      ok: true,
      data: { employeeId: '104', employee: { employeeId: '104', name: '横店经理', account: 'mgr' } },
    }))
  })
  srv.listen(0, '127.0.0.1')
  await once(srv, 'listening')
  t.after(() => { srv.closeAllConnections(); return new Promise(resolve => srv.close(resolve)) })

  const seenDispatchers = []
  const realFetch = globalThis.fetch
  const sso = new CompanySso(
    { serverUrl: `http://127.0.0.1:${srv.address().port}`, callbackUrl: 'http://studio.example/auth/company/callback', appId: 'web-sso-pool', secret: SECRET },
    {
      fetcher: (url, init) => {
        seenDispatchers.push(init?.dispatcher)
        return realFetch(url, init)
      },
    }
  )
  t.after(() => sso.close())

  const token = 'jbs_' + 'A'.repeat(43)
  // 1. 同毫秒并发两次 verify 共享同一条 in-flight 请求
  const [r1, r2] = await Promise.all([sso.verify(token, '104'), sso.verify(token, '104')])
  assert.equal(r1.id, '104')
  assert.equal(r2.id, '104')
  assert.equal(upstreamHits, 1, '并发 in-flight 应合并为 1 次上游校验')

  // 2. 紧接着串行发起下一次 verify：绝无跨请求 TTL 缓存，必须再次请求上游并复用同一 Keep-Alive 连接池
  const r3 = await sso.verify(token, '104')
  assert.equal(r3.id, '104')
  assert.equal(upstreamHits, 2, '0ms 即时撤权红线：串行新请求不得命中跨请求缓存')
  assert.equal(seenDispatchers.length, 2)
  assert.ok(seenDispatchers[0], '必须注入 Keep-Alive dispatcher')
  assert.equal(seenDispatchers[0], seenDispatchers[1], '多次请求应复用同一个 Keep-Alive 连接池实例')
  const opts = readDispatcherOptions(seenDispatchers[0])
  assert.equal(opts?.keepAliveTimeout, 60_000)
  assert.equal(opts?.connections, 32)

  // 3. close() 幂等优雅关闭连接池
  await Promise.all([sso.close(), sso.close()])
  assert.equal(seenDispatchers[0].closed, true)

  // 4. close() 与连接池异步创建竞态时，延迟产出的连接池必须立即回收不泄漏
  let releaseAgent
  let markStarted
  const started = new Promise(resolve => { markStarted = resolve })
  let disposed = false
  const racing = new CompanySso(
    { serverUrl: `http://127.0.0.1:${srv.address().port}`, callbackUrl: 'http://studio.example/auth/company/callback', appId: 'web-sso-race', secret: SECRET },
    {
      createDispatcher: () => {
        markStarted()
        return new Promise(resolve => { releaseAgent = resolve })
      },
    }
  )
  const pendingReq = racing.verify(token, '104').catch(() => null)
  await started
  const closing = racing.close()
  releaseAgent({ async close() { disposed = true } })
  await Promise.all([closing, pendingReq])
  assert.equal(disposed, true, 'close() 后延迟完成的 dispatcher 必须被立即关闭')
})

test('单请求内 SSO 去重：非 GET 请求 1 次、AccountStore/EmployeeAccess 写操作 2 次、0ms 即时撤权与在途落盘前撤权完好', async t => {
  let revokeOnProvision = false
  let fixtureRef
  const f = await companyFixture(t, {
    onProvision: async () => {
      if (revokeOnProvision) fixtureRef.revoked.add('104')
    },
  })
  fixtureRef = f

  // 1. 回访老员工登录：避免紧邻两次重复 /sso/session（仅 1 次）
  f.resetVerifyCalls()
  const manager = await f.loginCompany('104')
  assert.equal(manager.status, 200)
  assert.equal(f.getVerifyCalls(), 1, '已存在公司账号登录应仅触发 1 次 /sso/session')

  // 2. 普通非 GET 请求（如创建侧栏项目）：消除读 body 前后双验，仅触发 1 次 /sso/session
  f.resetVerifyCalls()
  const createdProject = await f.request('/sidebar/projects', {
    session: manager,
    body: { title: '新剧本项目', requestId: randomUUID() },
  })
  assert.equal(createdProject.status, 201)
  assert.equal(f.getVerifyCalls(), 1, '非 GET 普通请求应仅触发 1 次 /sso/session（而非 2 次）')

  // 3. AccountStore.mutate（新建与更新账号）：从 5 次收敛至 2 次（入口 1 次 + rename 提交前 1 次）
  f.resetVerifyCalls()
  const createdUser = await f.request('/admin/users', {
    session: manager,
    body: { username: 'cq-writer-1', display_name: '重庆编剧一', password: PASSWORD, role: 'employee', organization: 'chongqing' },
  })
  assert.equal(createdUser.status, 201)
  assert.equal(f.getVerifyCalls(), 2, 'POST /studio/admin/users 外部 /sso/session 应由 5 次降至 2 次')

  f.resetVerifyCalls()
  const patched = await f.request(`/admin/users/${createdUser.data.user.id}`, {
    method: 'PATCH', session: manager, body: { display_name: '重庆编剧改名' },
  })
  assert.equal(patched.status, 200)
  assert.equal(f.getVerifyCalls(), 2, 'PATCH /studio/admin/users/:id 外部 /sso/session 应降至 2 次')

  // 4. EmployeeAccess.mutate（新增与删除查看授权）：从 6 次收敛至 2 次
  f.resetVerifyCalls()
  const assigned = await f.request('/employee-conversations', { session: manager, body: { employee_id: f.empId } })
  assert.equal(assigned.status, 201)
  assert.equal(f.getVerifyCalls(), 2, 'POST /studio/employee-conversations 外部 /sso/session 应由 6 次降至 2 次')

  // 5. GET /studio/employee-conversations：消除 sendJson 前后冗余连验，收敛至 2 次（入口 1 次 + beforeCommit 1 次）
  f.resetVerifyCalls()
  const listed = await f.request('/employee-conversations', { session: manager })
  assert.equal(listed.status, 200)
  assert.equal(f.getVerifyCalls(), 2, 'GET /studio/employee-conversations 应由 3 次降至 2 次')

  f.resetVerifyCalls()
  const removed = await f.request(`/employee-conversations/assignments/${assigned.data.assignment.id}`, {
    method: 'DELETE', session: manager, body: {},
  })
  assert.equal(removed.status, 200)
  assert.equal(f.getVerifyCalls(), 2, 'DELETE 授权外部 /sso/session 应降至 2 次')

  // 6. 在途落盘前撤权保护：在 provisionProfile 执行期间公司后台撤权，rename 前核验必截断并返回 401，绝不落盘新账号
  revokeOnProvision = true
  const aborted = await f.request('/admin/users', {
    session: manager,
    body: { username: 'must-not-persist', display_name: '绝不落盘', password: PASSWORD, role: 'employee', organization: 'chongqing' },
  })
  assert.equal(aborted.status, 401)
  assert.equal(f.edge.store.listUsers().some(u => u.username === 'must-not-persist'), false, '在途撤权后绝不能将新账号提交落盘')
  assert.ok(f.workerRevocations.length >= 1)

  // 7. 0ms 即时撤权验证（WebSocket + HTTP）：另一名在线员工刚完成一次请求，0ms 后被公司撤权，下一条 WS 与 HTTP 立刻断开/401
  const writer = await f.loginCompany('9002')
  assert.equal(writer.status, 200)
  const ws = new WebSocket(f.origin.replace('http:', 'ws:') + '/api/ws', {
    headers: { Origin: f.origin, Cookie: writer.cookie },
  })
  await once(ws, 'open')
  t.after(() => ws.terminate())
  const firstReply = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('WS timeout')), 3000)
    ws.once('message', raw => { clearTimeout(timer); resolve(JSON.parse(raw)) })
  })
  ws.send(JSON.stringify({ jsonrpc: '2.0', id: 'ok-1', method: 'session.list', params: {} }))
  assert.equal((await firstReply).id, 'ok-1')

  // 立即撤权（0ms 延迟）
  const revocationsBefore = f.workerRevocations.length
  f.revoked.add('9002')
  const wsClosed = new Promise(resolve => ws.once('close', code => resolve(code)))
  ws.send(JSON.stringify({ jsonrpc: '2.0', id: 'revoked-next', method: 'session.list', params: {} }))
  assert.equal(await wsClosed, 4401, '公司撤权后下一条 WS 请求必须 0ms 立即以 4401 断开')
  assert.equal((await f.request('/bootstrap', { session: writer })).status, 401)
  assert.deepEqual((await f.request('/auth/me', { session: writer })).data, { user: null })
  assert.ok(f.workerRevocations.length > revocationsBefore, '撤权必须同步收回员工工作进程')

  // 8. 纯 HTTP 路径 0ms 即时撤权：刚拿到 200 的会话 0ms 后被公司撤权，下一次 GET /auth/me 立即返回 401 并清会话
  f.revoked.delete('9002')
  const writer2 = await f.loginCompany('9002')
  assert.equal((await f.request('/auth/me', { session: writer2 })).status, 200)
  f.revoked.add('9002')
  assert.equal((await f.request('/auth/me', { session: writer2 })).status, 401, '公司撤权后下一次 HTTP /auth/me 必须 0ms 立即 401')
  assert.deepEqual((await f.request('/auth/me', { session: writer2 })).data, { user: null }, '401 后本地会话必须已清除')

  // 9. 排队竞争场景：两条并发写操作进入 store.serialize 时，排队的第二条必须重新执行前置 verifyActor
  f.revoked.delete('104')
  revokeOnProvision = false
  const mgr2 = await f.loginCompany('104')
  assert.equal(mgr2.status, 200)
  f.resetVerifyCalls()
  const [c1, c2] = await Promise.all([
    f.request('/admin/users', {
      session: mgr2,
      body: { username: 'cq-concurrent-1', display_name: '并发甲', password: PASSWORD, role: 'employee', organization: 'chongqing' },
    }),
    f.request('/admin/users', {
      session: mgr2,
      body: { username: 'cq-concurrent-2', display_name: '并发乙', password: PASSWORD, role: 'employee', organization: 'chongqing' },
    }),
  ])
  assert.equal(c1.status, 201)
  assert.equal(c2.status, 201)
  assert.ok(f.getVerifyCalls() >= 4, `并发写操作至少应保留每次入口与落盘前实时核验：实际 ${f.getVerifyCalls()}`)
})

test('/studio/auth/me 对已激活账号附带与 /studio/bootstrap 一致的 bootstrap，对未激活账号严禁返回 bootstrap 或预热容器', async t => {
  const f = await companyFixture(t)

  // 1. 未登录时仍精确返回 { user: null }
  const anon = await f.request('/auth/me')
  assert.equal(anon.status, 200)
  assert.deepEqual(anon.data, { user: null })

  // 2. 已激活员工：/auth/me 返回与 /bootstrap 完全一致的 bootstrap 对象（无任何内部 token），且触发容器预热
  const writer = await f.loginCompany('9002')
  assert.equal(writer.status, 200)
  assert.equal(writer.data.bootstrap?.profile, writer.data.user.profile)
  assert.equal(writer.data.bootstrap?.csrfToken, writer.data.csrfToken)
  assert.ok(!('token' in writer.data.bootstrap))

  f.prewarmCalls.length = 0
  const me = await f.request('/auth/me', { session: writer })
  const boot = await f.request('/bootstrap', { session: writer })
  assert.equal(me.status, 200)
  assert.equal(boot.status, 200)
  assert.deepEqual(me.data.bootstrap, boot.data, '/auth/me 返回的 bootstrap 必须与 /bootstrap 字段完全一致')
  assert.ok(!('token' in me.data.bootstrap))
  assert.ok(f.prewarmCalls.includes(writer.data.user.profile), '已激活员工访问 /auth/me 应正常预热容器')

  // 3. 安全门禁：未激活账号（activation_required === true / activationPending === true）
  //    构造处于待激活状态的会话，确认 /auth/me 绝不返回 bootstrap 字段、绝不提前预热容器，且 /bootstrap 拒绝访问
  const pendingToken = opaque()
  const pendingDigest = sha256(pendingToken)
  const pendingProfile = 'studio-' + 'f'.repeat(20)
  const pendingUserId = randomUUID()
  const pendingSession = {
    userId: pendingUserId,
    version: 1,
    csrfToken: randomBytes(24).toString('base64url'),
    expires: Date.now() + 600_000,
    source: 'company',
    upstream: 'jbs_' + opaque(),
    employeeId: '9002',
    activationPending: true,
    companyExpires: Date.now() + 3_600_000,
  }
  const origAuth = f.edge.store.authenticate.bind(f.edge.store)
  const origVerify = f.edge.store.verifyActor.bind(f.edge.store)
  const pendingPublicUser = {
    id: pendingUserId,
    username: 'pending_emp',
    display_name: '待激活员工',
    role: 'employee',
    enabled: true,
    profile: pendingProfile,
    activated_at: null,
    activation_required: true,
    auth_source: 'company',
  }
  t.mock.method(f.edge.store, 'authenticate', (token, opts = {}) => {
    if (token === pendingToken) {
      if (!opts.activation) return null
      return { ...pendingSession, user: pendingPublicUser }
    }
    return origAuth(token, opts)
  })
  t.mock.method(f.edge.store, 'verifyActor', async (auth, opts = {}) => {
    if (auth?.token === pendingToken) {
      if (!opts.activation) {
        const err = new Error('请先激活账号。')
        err.status = 401
        throw err
      }
      return { ...pendingSession, token: pendingToken, user: pendingPublicUser }
    }
    return origVerify(auth, opts)
  })
  void pendingDigest

  f.prewarmCalls.length = 0
  const pendingCookie = `wave1_company_session=${pendingToken}`
  const pendingMe = await f.request('/auth/me', { cookie: pendingCookie })
  assert.equal(pendingMe.status, 200)
  assert.equal(pendingMe.data.user.activation_required, true)
  assert.equal('bootstrap' in pendingMe.data, false, '未激活账号访问 /auth/me 严禁返回 bootstrap 字段')
  assert.equal(f.prewarmCalls.length, 0, '未激活账号访问 /auth/me 严禁提前预热员工容器')

  const pendingBoot = await f.request('/bootstrap', { cookie: pendingCookie })
  assert.equal(pendingBoot.status, 401, '未激活账号访问 /bootstrap 仍必须返回 401')
})
