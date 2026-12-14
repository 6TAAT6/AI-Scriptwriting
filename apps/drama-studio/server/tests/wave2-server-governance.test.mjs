import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { mkdtemp, mkdir, writeFile, readFile, stat, rm, realpath } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { DatabaseSync } from 'node:sqlite'
import { WebSocket, WebSocketServer } from 'ws'
import { AccountStore } from '../accounts.mjs'
import { StudioBackend } from '../backend.mjs'
import { openControlPlaneDb } from '../control-plane-db.mjs'
import { EmployeeAccess } from '../employee-access.mjs'
import { FileHandles } from '../file-handles.mjs'
import { sendJson } from '../http-compression.mjs'
import { createStudioEdge } from '../index.mjs'
import { ModelDisplayNames } from '../model-display-names.mjs'
import { createOriginPolicy } from '../origin-policy.mjs'
import { StudioPresentation } from '../presentation.mjs'
import { enrichReasoning } from '../reasoning.mjs'
import { startStudioServer } from '../serve.mjs'
import { createSidebarService } from '../sidebar.mjs'
import { createSocketBridge } from '../socket.mjs'
import { WorkerPool } from '../worker-pool.mjs'
import { fixtureActivationCode } from './account-fixtures.mjs'

test('断电语义守卫：全部 4 个控制面 SQLite 领域库强制 WAL + synchronous=FULL + busy_timeout=5000 + 0600，且旧 JSON 平滑一次性零丢失迁移', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-sqlite-full-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const dataDir = path.join(root, 'state')
  await mkdir(dataDir, { recursive: true, mode: 0o700 })

  // 预埋旧版 JSON 文件验证平滑一次性迁移且原文件保留零丢失。
  const legacySidebar = {
    version: 2,
    accounts: [{
      userId: 'u-legacy',
      profile: 'studio-' + 'a'.repeat(20),
      projects: [{ id: 'default', title: '遗留项目', pinned: true, hidden: false }],
      sessions: [{ id: 's-legacy', title: '遗留剧本', pinned: false, archived: false, projectId: 'default' }]
    }]
  }
  const legacyBindings = [{
    user: 'u-legacy',
    profile: 'studio-' + 'a'.repeat(20),
    stored: 's-legacy',
    slot: 'brand-text-1',
    model: 'gemini-pro-agent',
    provider: 'p1'
  }]
  const legacyAccess = {
    version: 1,
    assignments: [{ id: 'assign-legacy', employeeId: 'emp-1', createdBy: 'mgr-1', createdAt: '2026-10-01T00:00:00.000Z' }]
  }
  await writeFile(path.join(dataDir, 'sidebar.json'), JSON.stringify(legacySidebar), { mode: 0o600 })
  await writeFile(path.join(dataDir, 'session-brand-bindings.json'), JSON.stringify(legacyBindings), { mode: 0o600 })
  await writeFile(path.join(dataDir, 'employee-conversation-access.json'), JSON.stringify(legacyAccess), { mode: 0o600 })

  const store = await AccountStore.open(dataDir, async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const sidebar = await createSidebarService({ dataDir, store, service: { home: root, ownsFreshSession: () => true } })
  t.after(() => sidebar.close())
  const access = await EmployeeAccess.open(dataDir, store, null)
  t.after(() => access.close())
  const modelNames = await ModelDisplayNames.open(dataDir, async () => [])
  t.after(() => modelNames.close())

  // 验证 4 个控制面数据库全部严格符合 WAL + synchronous=FULL(2) + busy_timeout=5000 + 0600 权限。
  for (const [label, dbHandle] of [
    ['accounts-meta.sqlite', store.metaDb],
    ['sidebar.sqlite', sidebar.db],
    ['employee-access.sqlite', access.db],
    ['session-brand-bindings.sqlite', modelNames.bindingsDb]
  ]) {
    const pragmas = dbHandle.pragmas()
    assert.equal(pragmas.journal_mode, 'wal', `${label} 必须启用 WAL`)
    assert.equal(pragmas.synchronous, 2, `${label} 必须强制 PRAGMA synchronous=FULL(2)，严禁降为 NORMAL(1)`)
    assert.equal(pragmas.busy_timeout, 5000, `${label} 必须设置 busy_timeout=5000`)
    assert.equal((await stat(dbHandle.path)).mode & 0o777, 0o600, `${label} 必须为 0600 私有权限`)
  }

  // 验证迁移数据完整保留且原 JSON 未被删除。
  assert.equal(modelNames.sessionSlot({ id: 'u-legacy', profile: 'studio-' + 'a'.repeat(20) }, 's-legacy', { model: 'gemini-pro-agent' }), 'brand-text-1')
  assert.equal(access.assignments.length, 1)
  assert.equal(access.assignments[0].id, 'assign-legacy')
  assert.equal((await stat(path.join(dataDir, 'sidebar.json'))).isFile(), true)
  assert.equal((await stat(path.join(dataDir, 'session-brand-bindings.json'))).isFile(), true)
  assert.equal((await stat(path.join(dataDir, 'employee-conversation-access.json'))).isFile(), true)

  // 验证已激活账号常规登录仅写 accounts-meta.sqlite，不重写 accounts.json，且重启后保留最新 last_login_at。
  const accountsMtimeBefore = (await stat(path.join(dataDir, 'accounts.json'))).mtimeMs
  const loginRes = await store.login('root', 'root-wave2-password')
  assert.ok(loginRes.user.last_login_at)
  const accountsMtimeAfter = (await stat(path.join(dataDir, 'accounts.json'))).mtimeMs
  assert.equal(accountsMtimeAfter, accountsMtimeBefore, '常规登录写 last_login_at 不得重写 accounts.json')

  const reopenedStore = await AccountStore.open(dataDir, async () => {})
  t.after(() => reopenedStore.close())
  assert.equal(reopenedStore.user(loginRes.user.id).last_login_at, loginRes.user.last_login_at)
  assert.equal(reopenedStore.usersByName.get('root').id, loginRes.user.id)
  assert.equal(reopenedStore.usersById.get(loginRes.user.id).username, 'root')
})

test('锁外网络 I/O 守卫：慢侧栏删除在远端 RPC 挂起期间绝不阻塞并发登录与其他账号侧栏写入', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-lockfree-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const dataDir = path.join(root, 'state')
  const store = await AccountStore.open(dataDir, async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const rootLogin = await store.login('root', 'root-wave2-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const alice = await store.create(rootAuth, { username: 'alice', display_name: '甲', password: 'alice-wave2-password', role: 'employee' })
  const aliceCode = await store.generateActivationCode(rootAuth)
  const aliceLogin = await store.login('alice', 'alice-wave2-password', aliceCode.code)
  const aliceAuth = { ...store.authenticate(aliceLogin.token), token: aliceLogin.token }

  let enteredDelete
  const deleteEntered = new Promise(resolve => { enteredDelete = resolve })
  let releaseDelete
  const deleteGate = new Promise(resolve => { releaseDelete = resolve })

  const service = {
    home: root,
    ownsFreshSession: () => true,
    async session() { return { id: 'sess-1' } },
    async deleteSession() {
      enteredDelete()
      await deleteGate
    }
  }
  const sidebar = await createSidebarService({ dataDir, store, service })
  t.after(() => sidebar.close())

  const callSidebar = async (auth, method, pathname, body) => {
    const out = { statusCode: 200, text: '' }
    const res = {
      set statusCode(v) { out.statusCode = v },
      get statusCode() { return out.statusCode },
      setHeader() {},
      end(chunk = '') { out.text = String(chunk) }
    }
    await sidebar.handle({ method, headers: {} }, res, new URL('http://localhost' + pathname), auth, body)
    return { status: out.statusCode, data: out.text ? JSON.parse(out.text) : null }
  }

  // 先为 alice 绑定一条会话
  assert.equal((await callSidebar(aliceAuth, 'PATCH', '/studio/sidebar/sessions/s-hang', { title: '待删' })).status, 200)

  // 启动挂起在远端 deleteSession 的慢请求
  const slowDelete = callSidebar(aliceAuth, 'DELETE', '/studio/sidebar/sessions/s-hang', {})
  await deleteEntered

  // 挂起期间：并发登录与另一账号的侧栏项目创建必须立刻完成，绝不被慢删除锁死！
  const concurrentLogin = await Promise.race([
    store.login('root', 'root-wave2-password'),
    new Promise((_, reject) => setTimeout(() => reject(new Error('并发登录被侧栏网络 IO 阻塞')), 1500))
  ])
  assert.ok(concurrentLogin.token)

  const concurrentProject = await Promise.race([
    callSidebar(rootAuth, 'POST', '/studio/sidebar/projects', { title: '并发项目', requestId: randomUUID() }),
    new Promise((_, reject) => setTimeout(() => reject(new Error('另一账号侧栏写入被阻塞')), 1500))
  ])
  assert.equal(concurrentProject.status, 201)

  releaseDelete()
  const finished = await slowDelete
  assert.equal(finished.status, 200)
  assert.equal(finished.data.sessions.some(s => s.id === 's-hang'), false)
})

test('WebSocket 读/旁路帧并发解阻 + 0ms 即时撤权 + 背压保护 + 轻量 level 1 压缩守卫', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-ws-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const store = await AccountStore.open(path.join(root, 'state'), async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const rootLogin = await store.login('root', 'root-wave2-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const emp = await store.create(rootAuth, { username: 'wsuser', display_name: '编剧', password: 'wsuser-wave2-password', role: 'employee' })
  const code = await store.generateActivationCode(rootAuth)
  const empLogin = await store.login('wsuser', 'wsuser-wave2-password', code.code)

  let enteredResumeHttp, releaseResumeHttp
  const resumeHttpEntered = new Promise(resolve => { enteredResumeHttp = resolve })
  const resumeHttpGate = new Promise(resolve => { releaseResumeHttp = resolve })

  const native = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost')
    if (url.pathname === '/api/sessions/slow-stored') {
      enteredResumeHttp()
      await resumeHttpGate
      res.setHeader('Content-Type', 'application/json')
      res.end(JSON.stringify({ id: 'slow-stored' }))
      return
    }
    res.setHeader('Content-Type', 'application/json')
    res.end('{}')
  })
  const upstreamWss = new WebSocketServer({ server: native })
  const upstreamOrder = []
  upstreamWss.on('connection', ws => {
    ws.on('message', raw => {
      const call = JSON.parse(raw)
      upstreamOrder.push(call.method)
      if (call.method === 'gateway.ping') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { pong: true } }))
      else if (call.method === 'session.list') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { sessions: [] } }))
      else if (call.method === 'session.active_list') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { sessions: [] } }))
      else if (call.method === 'model.options') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { providers: [] } }))
      else if (call.method === 'subagent.list') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { subagents: [], delegations: [] } }))
      else if (call.method === 'session.resume') ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { session_id: 'rt-slow', stored_session_id: 'slow-stored', messages: [], info: {} } }))
      else ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: {} }))
    })
  })
  native.listen(0, '127.0.0.1')
  await once(native, 'listening')

  const backend = new StudioBackend({
    backend: `http://127.0.0.1:${native.address().port}`,
    backendToken: 'tok-wave2',
    repoRoot: root,
    hermesHome: path.join(root, 'state')
  })

  let forceRevoke = false
  let verifyCount = 0
  const origVerify = store.verifyActor.bind(store)
  store.verifyActor = async (auth, opts) => {
    verifyCount++
    if (forceRevoke) {
      store.sessions.clear()
      for (const fn of store.revoked) fn(null, auth.token)
      throw Object.assign(new Error('登录已失效，请重新登录。'), { status: 401 })
    }
    return origVerify(auth, opts)
  }

  const httpServer = createServer()
  httpServer.listen(0, '127.0.0.1')
  await once(httpServer, 'listening')
  const port = httpServer.address().port
  const originPolicy = createOriginPolicy(`http://127.0.0.1:${port}`)
  const bridge = createSocketBridge({
    backend,
    store,
    authenticateRequest: async req => {
      const m = (req.headers.cookie || '').match(/sess=([^;]+)/)
      const a = m && store.authenticate(m[1])
      return a ? store.verifyActor({ ...a, token: m[1] }) : null
    },
    sameOrigin: originPolicy.sameOrigin
  })
  httpServer.on('upgrade', bridge.upgrade)

  const client = new WebSocket(`ws://127.0.0.1:${port}/api/ws`, {
    headers: { Origin: `http://127.0.0.1:${port}`, Cookie: `sess=${empLogin.token}` }
  })
  await once(client, 'open')
  t.after(async () => {
    releaseResumeHttp?.()
    client.terminate()
    await bridge.close()
    for (const peer of upstreamWss.clients) peer.terminate()
    await new Promise(resolve => upstreamWss.close(resolve))
    await Promise.all([
      new Promise(resolve => httpServer.close(resolve)),
      new Promise(resolve => native.close(resolve))
    ])
  })

  const waitReply = id => new Promise((resolve, reject) => {
    const timer = setTimeout(() => { client.off('message', onMsg); reject(new Error(`reply timeout: ${id}`)) }, 2000)
    const onMsg = raw => {
      const frame = JSON.parse(String(raw))
      if (frame.id === id) { clearTimeout(timer); client.off('message', onMsg); resolve(frame) }
    }
    client.on('message', onMsg)
  })

  // 1) 发送挂起的慢写帧 session.resume
  const resumePromise = waitReply('slow-resume')
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'slow-resume', method: 'session.resume', params: { session_id: 'slow-stored' } }))
  await resumeHttpEntered

  // 2) 在 session.resume 仍被阻塞时，全部只读查询帧与旁路观测帧必须立刻返回！
  const verifyBefore = verifyCount
  const pingP = waitReply('fast-ping')
  const listP = waitReply('fast-list')
  const activeP = waitReply('fast-active')
  const modelsP = waitReply('fast-models')
  const obsP = waitReply('fast-obs')
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'fast-ping', method: 'gateway.ping', params: {} }))
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'fast-list', method: 'session.list', params: {} }))
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'fast-active', method: 'session.active_list', params: {} }))
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'fast-models', method: 'model.options', params: {} }))
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'fast-obs', method: 'studio.observation.selection', params: { generation: 1, runtime_id: null, stored_session_id: null } }))

  const [pingRes, listRes, activeRes, modelsRes, obsRes] = await Promise.all([pingP, listP, activeP, modelsP, obsP])
  assert.deepEqual(pingRes.result, { pong: true })
  assert.deepEqual(listRes.result, { sessions: [] })
  assert.deepEqual(activeRes.result, { sessions: [] })
  assert.ok(Array.isArray(modelsRes.result.providers))
  assert.deepEqual(obsRes.result, { accepted: true })
  assert.ok(verifyCount >= verifyBefore + 5, '每条只读/旁路帧都必须实时执行 verifyActor')

  // 放行慢写帧，确认最终也正常返回
  releaseResumeHttp()
  assert.equal((await resumePromise).result.session_id, 'rt-slow')

  // 3) 0ms 撤权守卫：立即撤权后下一条并发只读帧必须立刻以 4401 断开
  forceRevoke = true
  const closed = once(client, 'close')
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'revoked-ping', method: 'gateway.ping', params: {} }))
  const [closeCode] = await closed
  assert.equal(closeCode, 4401)

  // 4) 确认 perMessageDeflate 已调整为轻量 level: 1
  const socketSource = await readFile(new URL('../socket.mjs', import.meta.url), 'utf8')
  assert.match(socketSource, /zlibDeflateOptions:\s*\{\s*level:\s*1\s*\}/)
})

test('WebSocket 背压上限保护：慢消费者 bufferedAmount 超过上限时主动断开连接防撑爆堆内存', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-ws-bp-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const store = await AccountStore.open(path.join(root, 'state'), async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const login = await store.login('root', 'root-wave2-password')

  let upstreamPeer = null
  const native = createServer((_req, res) => { res.setHeader('Content-Type', 'application/json'); res.end('{}') })
  const upstreamWss = new WebSocketServer({ server: native })
  upstreamWss.on('connection', ws => {
    upstreamPeer = ws
    ws.on('message', raw => {
      const call = JSON.parse(raw)
      ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { pong: true } }))
    })
  })
  native.listen(0, '127.0.0.1')
  await once(native, 'listening')

  const backend = new StudioBackend({
    backend: `http://127.0.0.1:${native.address().port}`,
    backendToken: 'tok-bp',
    repoRoot: root,
    hermesHome: path.join(root, 'state')
  })
  const httpServer = createServer()
  httpServer.listen(0, '127.0.0.1')
  await once(httpServer, 'listening')
  const port = httpServer.address().port
  const originPolicy = createOriginPolicy(`http://127.0.0.1:${port}`)
  // 设小背压阈值（16 KiB）便于实测慢消费者保护路径
  const bridge = createSocketBridge({
    backend,
    store,
    authenticateRequest: async req => {
      const m = (req.headers.cookie || '').match(/sess=([^;]+)/)
      const a = m && store.authenticate(m[1])
      return a ? store.verifyActor({ ...a, token: m[1] }) : null
    },
    sameOrigin: originPolicy.sameOrigin,
    maxClientBufferedBytes: 16 * 1024
  })
  httpServer.on('upgrade', bridge.upgrade)

  const client = new WebSocket(`ws://127.0.0.1:${port}/api/ws`, {
    headers: { Origin: `http://127.0.0.1:${port}`, Cookie: `sess=${login.token}` },
    perMessageDeflate: false
  })
  await once(client, 'open')
  t.after(async () => {
    client.terminate()
    await bridge.close()
    for (const peer of upstreamWss.clients) peer.terminate()
    await new Promise(resolve => upstreamWss.close(resolve))
    await Promise.all([
      new Promise(resolve => httpServer.close(resolve)),
      new Promise(resolve => native.close(resolve))
    ])
  })

  // 等待上游就绪后暂停客户端读端，模拟慢消费者导致服务端 bufferedAmount 积压
  const pingDone = once(client, 'message')
  client.send(JSON.stringify({ jsonrpc: '2.0', id: 'bp-init', method: 'gateway.ping', params: {} }))
  await pingDone
  assert.ok(upstreamPeer)
  client._socket.pause()

  const closed = new Promise(resolve => client.once('close', code => resolve(code)))
  const bigChunk = '背压测试片段'.repeat(4096)
  for (let i = 0; i < 64 && client.readyState === WebSocket.OPEN; i++) {
    upstreamPeer.send(JSON.stringify({
      jsonrpc: '2.0',
      method: 'event',
      params: { type: 'gateway.ready', payload: { pad: bigChunk } }
    }) + '\n')
  }
  // 恢复读端以接收服务端发出的 1011 关闭帧或观察连接断开
  setTimeout(() => { try { client._socket?.resume() } catch {} }, 50)
  const closeCode = await Promise.race([
    closed,
    new Promise((_, reject) => setTimeout(() => reject(new Error('慢消费者背压保护未触发断开')), 3000))
  ])
  assert.ok([1006, 1011].includes(closeCode), `慢消费者背压超限应主动关闭，实际状态码 ${closeCode}`)
})

test('Idle Reaper 安全守卫：有活跃 WS、在途 running 回合或探针异常绝不回收；彻底空闲优雅停机并可选静默 TRUNCATE；冷启动并发闸门与 refreshModels 有界并发', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-pool-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const home = path.join(root, 'state')
  const makeProfile = ch => 'studio-' + ch.repeat(20)
  const pIdle = makeProfile('1')
  const pSocket = makeProfile('2')
  const pRunning = makeProfile('3')
  const pProbeErr = makeProfile('4')

  // 为 pIdle 准备含非空 WAL 的 state.db（复制仍打开的种子库文件以模拟带未合并 WAL 的停机落盘），
  // 验证容器彻底退出且无并发句柄后静默 TRUNCATE 生效。
  const idleWorkerHome = path.join(home, 'studio-workers', pIdle)
  const seedDir = path.join(root, 'wal-seed')
  await mkdir(idleWorkerHome, { recursive: true })
  await mkdir(seedDir, { recursive: true })
  const seedDb = new DatabaseSync(path.join(seedDir, 'state.db'))
  try {
    seedDb.exec("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0; CREATE TABLE t(x TEXT); INSERT INTO t VALUES ('wave2-idle-wal');")
    const walBytes = await readFile(path.join(seedDir, 'state.db-wal'))
    assert.ok(walBytes.length > 0)
    await writeFile(path.join(idleWorkerHome, 'state.db'), await readFile(path.join(seedDir, 'state.db')))
    await writeFile(path.join(idleWorkerHome, 'state.db-wal'), walBytes)
    const shmBytes = await readFile(path.join(seedDir, 'state.db-shm')).catch(() => null)
    if (shmBytes) await writeFile(path.join(idleWorkerHome, 'state.db-shm'), shmBytes)
  } finally {
    seedDb.close()
  }
  assert.ok((await stat(path.join(idleWorkerHome, 'state.db-wal'))).size > 0)

  const stoppedProfiles = []
  const probeStates = new Map([
    [pIdle, 'idle'],
    [pSocket, 'idle'],
    [pRunning, 'running'],
    [pProbeErr, 'error']
  ])
  const exitedProfiles = []
  const pool = new WorkerPool({
    repoRoot: root,
    hermesHome: home,
    idleTimeoutMs: 1000,
    reapIntervalMs: 60_000,
    maxConcurrentStarts: 3,
    onWorkerExit: profile => exitedProfiles.push(profile),
    probeWorkerIdle: async (_worker, profile) => {
      const state = probeStates.get(profile)
      if (state === 'error') throw new Error('probe failed')
      return state === 'idle'
    }
  })
  t.after(() => pool.close())
  pool.stopChild = async child => {
    stoppedProfiles.push(child.profile)
    child.exitCode = 0
  }

  const oldTs = Date.now() - 5000
  for (const profile of [pIdle, pSocket, pRunning, pProbeErr]) {
    pool.workers.set(profile, {
      endpoint: new URL('http://127.0.0.1:1'),
      token: 't',
      profile: 'default',
      home: path.join(home, 'studio-workers', profile),
      child: { profile, exitCode: null, signalCode: null },
      startedAt: oldTs
    })
    pool.lastActivity.set(profile, oldTs)
  }
  pool.connectionOpened(pSocket)
  pool.lastActivity.set(pSocket, oldTs)

  const reaped = await pool.reapIdleWorkers()
  assert.deepEqual(reaped, [pIdle], '只有 0 连接且探针确认 0 活跃任务的空闲容器才可被回收')
  assert.deepEqual(stoppedProfiles, [pIdle])
  assert.ok(exitedProfiles.includes(pIdle), '空闲回收必须触发 onWorkerExit 清理运行时映射')
  assert.equal(pool.workers.has(pSocket), true, '有活跃 WS 连接的容器绝不可回收')
  assert.equal(pool.workers.has(pRunning), true, '有活跃 running 回合的容器绝不可回收')
  assert.equal(pool.workers.has(pProbeErr), true, '探针异常时故障关闭绝不可回收')

  // 验证彻底停机后可选静默 TRUNCATE 已归零 WAL 文件。
  const walAfter = await stat(path.join(idleWorkerHome, 'state.db-wal')).catch(() => null)
  assert.ok(!walAfter || walAfter.size === 0, '容器彻底停机且无并发句柄后应完成可选静默 TRUNCATE')

  // 验证冷启动并发闸门（maxConcurrentStarts = 3）与有界 refreshModels（<= 4）
  let inflightStarts = 0
  let peakStarts = 0
  const gatePool = new WorkerPool({ repoRoot: root, hermesHome: home, maxConcurrentStarts: 3, idleTimeoutMs: 0 })
  t.after(() => gatePool.close())
  gatePool.initialize = async () => { gatePool.broker = { updateProviders() {}, revoke() {}, async close() {} } }
  const origAcquire = gatePool.acquireStartSlot.bind(gatePool)
  const origRelease = gatePool.releaseStartSlot.bind(gatePool)
  gatePool.start = async (user, _home, generation) => {
    await origAcquire(user.profile, generation)
    try {
      inflightStarts++
      peakStarts = Math.max(peakStarts, inflightStarts)
      await new Promise(resolve => setTimeout(resolve, 25))
      const worker = { endpoint: new URL('http://127.0.0.1:1'), token: 't', profile: 'default', home: _home, child: null, startedAt: Date.now() }
      gatePool.workers.set(user.profile, worker)
      return worker
    } finally {
      inflightStarts--
      origRelease()
    }
  }
  const users = Array.from({ length: 8 }, (_, i) => ({ id: `u-${i}`, profile: 'studio-' + i.toString(16).repeat(20) }))
  await Promise.all(users.map(u => gatePool.get(u)))
  assert.ok(peakStarts <= 3, `冷启动并发数峰值 ${peakStarts} 不得超过闸门上限 3`)
  assert.equal(gatePool.workers.size, 8)

  // 验证 refreshModels 有界并发 <= 4
  let inflightRefresh = 0
  let peakRefresh = 0
  gatePool.readSettings = async () => ({ baseUrl: 'http://127.0.0.1:1/v1', apiKey: 'k', providers: [] })
  gatePool.refresh = async () => {
    inflightRefresh++
    peakRefresh = Math.max(peakRefresh, inflightRefresh)
    await new Promise(resolve => setTimeout(resolve, 20))
    inflightRefresh--
  }
  await gatePool.refreshModels()
  assert.ok(peakRefresh <= 4, `refreshModels 并发峰值 ${peakRefresh} 不得超过 4`)
})

test('grantVersion 单调递增持久化守卫 + 批量离线读取有界并发（4）守卫', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-grant-version-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const stateDir = path.join(root, 'state')
  const store = await AccountStore.open(stateDir, async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const rootLogin = await store.login('root', 'root-wave2-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }

  const emps = []
  for (let i = 0; i < 8; i++) {
    const emp = await store.create(rootAuth, { username: `emp_${i}`, display_name: `编剧${i}`, password: 'emp-wave2-password', role: 'employee' })
    emps.push(emp)
    const empHome = path.join(stateDir, 'studio-workers', emp.profile)
    await mkdir(empHome, { recursive: true })
    await writeFile(path.join(empHome, 'state.db'), 'placeholder')
  }

  let inflightCore = 0
  let peakCore = 0
  const service = {
    workerPool: {
      workers: new Map(),
      homeFor(emp) { return path.join(stateDir, 'studio-workers', emp.profile) }
    },
    async fetchCore() {
      inflightCore++
      peakCore = Math.max(peakCore, inflightCore)
      await new Promise(resolve => setTimeout(resolve, 25))
      inflightCore--
      return Response.json({ sessions: [] })
    },
    presentation: { async messagesAs(_v, _s, m) { return m } }
  }

  const access = await EmployeeAccess.open(stateDir, store, service)
  t.after(() => access.close())
  const v0 = access.grantVersion
  assert.ok(Number.isSafeInteger(v0) && v0 >= 1)

  const assignments = []
  for (const emp of emps) {
    assignments.push(await access.add(rootAuth, emp.id))
  }
  const vAfterAdds = access.grantVersion
  assert.equal(vAfterAdds, v0 + emps.length)

  // 重复添加同一员工幂等返回，不递增 grantVersion
  await access.add(rootAuth, emps[0].id)
  assert.equal(access.grantVersion, vAfterAdds)

  // GET /studio/employee-conversations 携带 grantVersion 且并发读取 <= 4
  const callList = async () => {
    const out = { text: '' }
    await access.handle(
      { method: 'GET', headers: {} },
      { statusCode: 200, setHeader() {}, end(chunk = '') { out.text = String(chunk) } },
      new URL('http://localhost/studio/employee-conversations'),
      rootAuth,
      undefined,
      service
    )
    return JSON.parse(out.text)
  }
  const listed = await callList()
  assert.equal(listed.grantVersion, vAfterAdds)
  assert.equal(listed.groups.length, emps.length)
  assert.ok(peakCore <= 4, `批量离线读取并发峰值 ${peakCore} 不得超过 4`)

  // remove 撤销授权立即递增 grantVersion 并持久化
  const removed = await access.remove(rootAuth, assignments[0].id)
  assert.equal(removed.grantVersion, vAfterAdds + 1)
  assert.equal((await callList()).grantVersion, vAfterAdds + 1)

  // removeUser 删除账号清理授权同样递增 grantVersion
  await access.removeUser(emps[1].id)
  assert.equal(access.grantVersion, vAfterAdds + 2)

  // 重启恢复后 grantVersion 保持单调不回退
  const reopened = await EmployeeAccess.open(stateDir, store, service)
  t.after(() => reopened.close())
  assert.equal(reopened.grantVersion, vAfterAdds + 2)
})

test('跨层契约守卫：/api/sessions/:id/messages since_row_id+ETag 鉴权后304、/studio/session-documents 无冗余 ensureSession+knownRevision/304、/api/fs/download Range+ETag', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-http-contracts-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const home = profile => path.join(root, '.hermes/profiles', profile)

  let sessionCheckCalls = 0
  let lastMessagesQuery = null
  let lastDownloadRange = null
  let lastDownloadIfNoneMatch = null
  let mockDataVersion = 7
  const mockMessages = [
    { row_id: 10, role: 'user', text: '旧消息' },
    { row_id: 20, role: 'assistant', text: '新消息' }
  ]
  const sampleFileBytes = Buffer.from('0123456789abcdefghijklmnopqrstuvwxyz')
  const sampleFileEtag = '"file-etag-v1"'

  const runtime = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost')
    const profile = url.searchParams.get('profile')
    if (url.pathname === `/api/sessions/${profile}-stored`) {
      sessionCheckCalls++
      res.setHeader('Content-Type', 'application/json')
      res.end(JSON.stringify({ id: `${profile}-stored` }))
      return
    }
    if (url.pathname === `/api/sessions/${profile}-stored/messages`) {
      lastMessagesQuery = Object.fromEntries(url.searchParams.entries())
      const since = Number(url.searchParams.get('since_row_id') || 0)
      const filtered = since > 0 ? mockMessages.filter(row => row.row_id > since) : mockMessages
      const latest = mockMessages[mockMessages.length - 1]?.row_id ?? 0
      res.setHeader('Content-Type', 'application/json')
      res.end(JSON.stringify({
        session_id: `${profile}-stored`,
        messages: filtered,
        latest_row_id: latest,
        data_version: mockDataVersion,
        pagination: { limit: 500, offset: 0, order: 'latest', returned: filtered.length, has_more: false, next_offset: null }
      }))
      return
    }
    if (url.pathname === '/api/studio/session-documents') {
      let body = ''
      for await (const chunk of req) body += chunk
      const parsed = JSON.parse(body)
      if (parsed.session_id !== `${profile}-stored`) {
        res.statusCode = 404
        res.end('{}')
        return
      }
      res.setHeader('Content-Type', 'application/json')
      res.end(JSON.stringify({
        ok: true,
        project: {
          id: 'agent-documents',
          title: '剧本项目',
          agent_id: 'gm3-1',
          artifacts: [{ id: 'doc-1', name: '第1集', kind: 'script', content: '正文内容。' }],
          exports: []
        }
      }))
      return
    }
    if (url.pathname === '/api/fs/download') {
      lastDownloadRange = req.headers.range || null
      lastDownloadIfNoneMatch = req.headers['if-none-match'] || null
      if (req.headers['if-none-match'] === sampleFileEtag) {
        res.statusCode = 304
        res.setHeader('ETag', sampleFileEtag)
        res.end()
        return
      }
      if (req.headers.range === 'bytes=0-9') {
        res.statusCode = 206
        res.setHeader('Content-Type', 'application/octet-stream')
        res.setHeader('Accept-Ranges', 'bytes')
        res.setHeader('Content-Range', `bytes 0-9/${sampleFileBytes.length}`)
        res.setHeader('Content-Length', '10')
        res.setHeader('ETag', sampleFileEtag)
        res.end(sampleFileBytes.subarray(0, 10))
        return
      }
      res.statusCode = 200
      res.setHeader('Content-Type', 'application/octet-stream')
      res.setHeader('Accept-Ranges', 'bytes')
      res.setHeader('Content-Length', String(sampleFileBytes.length))
      res.setHeader('ETag', sampleFileEtag)
      res.end(sampleFileBytes)
      return
    }
    res.statusCode = 404
    res.end('{}')
  })
  runtime.listen(0, '127.0.0.1')
  await once(runtime, 'listening')

  const edge = await createStudioEdge({
    backend: `http://127.0.0.1:${runtime.address().port}`,
    backendToken: 'tok-wave2-http',
    repoRoot: root,
    dataDir: path.join(root, 'accounts'),
    provisionProfile: async profile => {
      await mkdir(path.join(home(profile), 'workspace'), { recursive: true })
      await writeFile(path.join(home(profile), 'workspace/demo.txt'), sampleFileBytes)
      return { profile }
    }
  })
  await edge.seedRoot('root-wave2-password')
  let middleware
  const server = createServer((req, res) => middleware(req, res, () => { res.statusCode = 404; res.end() }))
  edge.install({ middlewares: { use(fn) { middleware = fn } }, httpServer: server })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const origin = `http://127.0.0.1:${server.address().port}`
  t.after(async () => {
    await edge.close()
    server.closeAllConnections()
    runtime.closeAllConnections()
    await Promise.all([
      new Promise(resolve => server.close(resolve)),
      new Promise(resolve => runtime.close(resolve))
    ])
  })

  const loginRes = await fetch(`${origin}/studio/auth/login`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json' },
    body: JSON.stringify({ username: 'root', password: 'root-wave2-password' })
  })
  const rootCookie = loginRes.headers.get('set-cookie').split(';')[0]
  const rootData = await loginRes.json()
  await fetch(`${origin}/studio/admin/users`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: rootCookie, 'x-studio-csrf': rootData.csrfToken },
    body: JSON.stringify({ username: 'writer', display_name: '编剧', password: 'writer-wave2-password', role: 'employee' })
  })
  const writerCode = await fixtureActivationCode(edge.store, 'writer', 'root-wave2-password')
  const wLogin = await fetch(`${origin}/studio/auth/login`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json' },
    body: JSON.stringify({ username: 'writer', password: 'writer-wave2-password', activation_code: writerCode })
  })
  const writerCookie = wLogin.headers.get('set-cookie').split(';')[0]
  const writer = await wLogin.json()
  const sid = `${writer.user.profile}-stored`

  // 1) /studio/session-documents 去掉冗余 ensureSession，返回 revision + ETag，支持 knownRevision 与 If-None-Match 304
  sessionCheckCalls = 0
  const docRes1 = await fetch(`${origin}/studio/session-documents`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: writerCookie, 'x-studio-csrf': writer.csrfToken },
    body: JSON.stringify({ session_id: sid })
  })
  assert.equal(docRes1.status, 200)
  assert.equal(sessionCheckCalls, 0, '/studio/session-documents 不应再发出冗余的提前 ensureSession 请求')
  const docEtag = docRes1.headers.get('etag')
  const docBody1 = await docRes1.json()
  assert.ok(docEtag && docBody1.revision)

  const docUnchanged = await fetch(`${origin}/studio/session-documents`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: writerCookie, 'x-studio-csrf': writer.csrfToken },
    body: JSON.stringify({ session_id: sid, knownRevision: docBody1.revision })
  })
  assert.equal(docUnchanged.status, 200)
  assert.deepEqual(await docUnchanged.json(), { ok: true, unchanged: true, revision: docBody1.revision })

  const doc304 = await fetch(`${origin}/studio/session-documents`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: writerCookie, 'x-studio-csrf': writer.csrfToken, 'if-none-match': docEtag },
    body: JSON.stringify({ session_id: sid })
  })
  assert.equal(doc304.status, 304)
  assert.equal(doc304.headers.get('etag'), docEtag)

  // 前端回退传裸 revision 作为 If-None-Match 时同样命中 304
  const docBare304 = await fetch(`${origin}/studio/session-documents`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: writerCookie, 'x-studio-csrf': writer.csrfToken, 'if-none-match': docBody1.revision },
    body: JSON.stringify({ session_id: sid })
  })
  assert.equal(docBare304.status, 304)
  assert.equal(docBare304.headers.get('etag'), docEtag)

  // 2) /api/sessions/:id/messages 全量加载 -> 携带 since_row_id=20 与同一 ETag 增量校验直接 304 -> 有新消息/data_version 变化返 200 -> 再携带新 ETag 返 304
  const fullMsgRes = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false`, {
    headers: { cookie: writerCookie }
  })
  assert.equal(fullMsgRes.status, 200)
  const fullMsgEtag = fullMsgRes.headers.get('etag')
  const fullMsgBody = await fullMsgRes.json()
  assert.equal(fullMsgBody.latest_row_id, 20)
  assert.equal(fullMsgBody.data_version, 7)
  assert.equal(fullMsgBody.messages.length, 2)
  assert.ok(fullMsgEtag)

  const incr304 = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false&since_row_id=20`, {
    headers: { cookie: writerCookie, 'if-none-match': fullMsgEtag }
  })
  assert.equal(incr304.status, 304, '全量加载后紧跟 since_row_id=latest 且无新消息应共享水位 ETag 直接命中 304')
  assert.equal(lastMessagesQuery.since_row_id, '20')
  assert.equal(incr304.headers.get('etag'), fullMsgEtag)

  // 新增一条消息并推进 data_version 后，沿用旧 ETag 必须返回 200 增量消息和新 ETag
  mockMessages.push({ row_id: 30, role: 'user', text: '追加消息' })
  mockDataVersion = 'v8-string'
  const msgRes = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false&since_row_id=20`, {
    headers: { cookie: writerCookie, 'if-none-match': fullMsgEtag }
  })
  assert.equal(msgRes.status, 200)
  assert.equal(lastMessagesQuery.since_row_id, '20')
  const msgEtag = msgRes.headers.get('etag')
  const msgBody = await msgRes.json()
  assert.equal(msgBody.latest_row_id, 30)
  assert.equal(msgBody.data_version, 'v8-string')
  assert.equal(msgBody.messages.length, 1)
  assert.equal(msgBody.messages[0].row_id, 30)
  assert.ok(msgEtag && msgEtag !== fullMsgEtag)

  const msg304 = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false&since_row_id=30`, {
    headers: { cookie: writerCookie, 'if-none-match': msgEtag }
  })
  assert.equal(msg304.status, 304)
  assert.equal(msg304.headers.get('etag'), msgEtag)

  // 客户端游标落后且存在新增消息时，即使携带命中最新水位的 If-None-Match 也必须返回 200 而绝不误返 304 漏消息
  const laggingRes = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false&since_row_id=10`, {
    headers: { cookie: writerCookie, 'if-none-match': msgEtag }
  })
  assert.equal(laggingRes.status, 200, 'since_row_id 有新增消息时严禁返回 304')
  const laggingBody = await laggingRes.json()
  assert.equal(laggingBody.messages.length, 2)
  assert.equal(laggingBody.latest_row_id, 30)

  // 3) /api/fs/download 透传 Range / If-None-Match 与 ETag / Accept-Ranges / Content-Range / 206 / 304
  await mkdir(path.join(home(rootData.user.profile), 'workspace'), { recursive: true })
  const rootFilePath = path.join(home(rootData.user.profile), 'workspace/demo.txt')
  await writeFile(rootFilePath, sampleFileBytes)

  const rangeRes = await fetch(`${origin}/api/fs/download?path=${encodeURIComponent(rootFilePath)}`, {
    headers: { cookie: rootCookie, range: 'bytes=0-9' }
  })
  assert.equal(rangeRes.status, 206)
  assert.equal(lastDownloadRange, 'bytes=0-9')
  assert.equal(rangeRes.headers.get('accept-ranges'), 'bytes')
  assert.equal(rangeRes.headers.get('content-range'), `bytes 0-9/${sampleFileBytes.length}`)
  assert.equal(rangeRes.headers.get('etag'), sampleFileEtag)
  assert.equal(rangeRes.headers.get('cache-control'), 'private, no-cache')
  assert.equal(await rangeRes.text(), '0123456789')

  const dl304 = await fetch(`${origin}/api/fs/download?path=${encodeURIComponent(rootFilePath)}`, {
    headers: { cookie: rootCookie, 'if-none-match': sampleFileEtag }
  })
  assert.equal(dl304.status, 304)
  assert.equal(lastDownloadIfNoneMatch, sampleFileEtag)

  // 4) 撤权后携带合法 If-None-Match 必须返回 401，绝不能返 304！
  await edge.store.logout(writerCookie.split('=')[1])
  const revokedMsg = await fetch(`${origin}/api/sessions/${sid}/messages?limit=500&order=latest&inline_images=false&since_row_id=30`, {
    headers: { cookie: writerCookie, 'if-none-match': msgEtag }
  })
  assert.equal(revokedMsg.status, 401, '已登出/撤权账号携带命中 ETag 必须返 401 而绝不能返 304')
  const revokedDoc = await fetch(`${origin}/studio/session-documents`, {
    method: 'POST',
    headers: { origin, 'content-type': 'application/json', cookie: writerCookie, 'x-studio-csrf': writer.csrfToken, 'if-none-match': docEtag },
    body: JSON.stringify({ session_id: sid })
  })
  assert.equal(revokedDoc.status, 401, '已登出/撤权账号请求 session-documents 携带 ETag 必须返 401')
})

test('热路径与 3 处 Map 泄漏清理守卫：FileHandles LRU 上限、runtimeOwners/runtimeStates 释放与上限、sessionBindings 删会话清理、reasoning 跨目录哈希共享、serve keepAlive 与 level 2 动态 JSON 压缩', async t => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), 'studio-wave2-perf-leaks-')))
  t.after(() => rm(root, { recursive: true, force: true }))

  // 1) FileHandles 有界 LRU 守卫
  const userHome = path.join(root, 'profiles', 'u1')
  await mkdir(path.join(userHome, 'workspace'), { recursive: true })
  const backend = new StudioBackend({
    backend: 'http://127.0.0.1:1',
    backendToken: 'tok',
    repoRoot: root,
    hermesHome: root,
    maxRuntimeEntries: 3,
    runtimeIdleTtlMs: 50
  })
  const handles = new FileHandles(backend, { maxEntries: 3 })
  const user = { id: 'u1', role: 'employee', profile: 'u1' }
  const createdHandles = []
  for (let i = 0; i < 5; i++) {
    const f = path.join(userHome, 'workspace', `doc-${i}.txt`)
    await writeFile(f, `content-${i}`)
    createdHandles.push(await handles.register(user, f, 'export'))
  }
  assert.equal(handles.handles.size, 3, 'FileHandles.handles 必须严格受 LRU 上限约束')
  assert.equal(handles.paths.size, 3, 'FileHandles.paths 必须与 handles 1:1 同步淘汰')
  await assert.rejects(() => handles.resolveEntry(user, createdHandles[0]), err => err.status === 403)
  assert.ok((await handles.resolveEntry(user, createdHandles[4])).path.endsWith('doc-4.txt'))

  // 验证新建数据子目录（cache/generated/images）在 profileRootsCache 缓存期内自动刷新识别
  const imgDir = path.join(userHome, 'cache/generated/images')
  await mkdir(imgDir, { recursive: true })
  const imgFile = path.join(imgDir, 'new-img.png')
  await writeFile(imgFile, 'png')
  assert.equal(await backend.file(user, imgFile), imgFile)

  // 2) backend runtimeOwners / runtimeStates 有界上限与退出释放守卫（且不淘汰 running 回合）
  await backend.rememberSession(user, { session_id: 'rt-run', stored_session_id: 'st-run', running: true, info: {} })
  await backend.rememberSession(user, { session_id: 'rt-1', stored_session_id: 'st-1', running: false, info: {} })
  await backend.rememberSession(user, { session_id: 'rt-2', stored_session_id: 'st-2', running: false, info: {} })
  await backend.rememberSession(user, { session_id: 'rt-3', stored_session_id: 'st-3', running: false, info: {} })
  assert.equal(backend.runtimeOwners.size, 3)
  assert.equal(backend.runtimeOwners.has('rt-run'), true, '有界淘汰绝不得驱逐正在 running 的会话')
  assert.equal(backend.hasRunningTurnForProfile('u1'), true)
  assert.equal(backend.releaseProfileRuntimes('u1'), 3)
  assert.equal(backend.runtimeOwners.size, 0)
  assert.equal(backend.runtimeStates.size, 0)

  // 3) ModelDisplayNames.forgetSession 同步清理内存 Map 与 SQLite 行，保留 historicalModels
  const modelDir = path.join(root, 'models')
  const modelNames = await ModelDisplayNames.open(modelDir, async () => [])
  t.after(() => modelNames.close())
  const slot = modelNames.models.find(row => row.kind === 'text')
  await modelNames.rememberSession(user, 'sess-forget', slot.id, { model: slot.model, provider: 'p1' })
  assert.equal(modelNames.sessionSlot(user, 'sess-forget', { model: slot.model }), slot.id)
  assert.equal(modelNames.forgetSession(user, 'sess-forget'), true)
  assert.equal(modelNames.sessionSlot(user, 'sess-forget', { model: slot.model }), undefined)
  assert.ok(modelNames.historicalModels.has(slot.model))
  const reopenedModels = await ModelDisplayNames.open(modelDir, async () => [])
  t.after(() => reopenedModels.close())
  assert.equal(reopenedModels.sessionSlot(user, 'sess-forget', { model: slot.model }), undefined)

  // 4) presentation.mjs 预编译正则与复用既有 source_sha256
  const pres = new StudioPresentation({ files: handles, workerPool: { modelServiceOrigins: [] } })
  const hidden = await pres.hideDetails('使用 gpt-6.1-sol 和 gemini-3.8-flash-high 调用 sk-123456789012345678901234')
  assert.ok(!hidden.includes('gpt-6.1-sol') && !hidden.includes('gemini-3.8-flash-high') && !hidden.includes('sk-123456'))
  const textBody = '第一集测试正文'
  const expectedSha = createHash('sha256').update(textBody).digest('hex')
  const projectedProject = await pres.project(user, {
    id: 'p1',
    artifacts: [{ id: 'a1', name: '第一集', content: textBody, source_sha256: expectedSha }],
    exports: []
  })
  assert.equal(projectedProject.artifacts[0].content_sha256, expectedSha)

  // 5) reasoning.mjs 跨目录共享同一 config.yaml 内容哈希缓存（仅启动 1 次子进程）
  const fakeRepo = path.join(root, 'fake-repo')
  await mkdir(path.join(fakeRepo, 'apps/drama-studio/server'), { recursive: true })
  const counterFile = path.join(root, 'reasoning-runs.txt')
  const fakePy = path.join(root, 'fake-py.mjs')
  await writeFile(fakePy, `#!${process.execPath}
import { appendFileSync } from 'node:fs'
appendFileSync(${JSON.stringify(counterFile)}, '1\\n')
let body = ''
for await (const chunk of process.stdin) body += chunk
console.log(body.trim())
`, { mode: 0o700 })
  const homeA = path.join(root, 'emp-a')
  const homeB = path.join(root, 'emp-b')
  await mkdir(homeA, { recursive: true })
  await mkdir(homeB, { recursive: true })
  await writeFile(path.join(homeA, 'config.yaml'), 'providers:\n  demo:\n    api_mode: chat_completions\n')
  await writeFile(path.join(homeB, 'config.yaml'), 'providers:\n  demo:\n    api_mode: chat_completions\n')
  const sampleCatalog = { providers: [{ slug: 'demo', models: ['m1'], capabilities: {} }] }
  const nativeRuntime = { python: fakePy, pythonPath: fakeRepo, pythonPaths: [fakeRepo], runtimeDir: root }
  await enrichReasoning(sampleCatalog, homeA, fakeRepo, nativeRuntime)
  await enrichReasoning(sampleCatalog, homeB, fakeRepo, nativeRuntime)
  const spawnCount = (await readFile(counterFile, 'utf8')).trim().split('\n').filter(Boolean).length
  assert.equal(spawnCount, 1, 'config.yaml 内容一致的不同员工目录必须命中共享内容哈希缓存')

  // 6) http-compression.mjs 传 level: 2 且仅传单个 UTF-8 Buffer
  let seenBuf = null
  let seenOpts = null
  const mockRes = { statusCode: 0, headers: {}, setHeader(k, v) { this.headers[k] = v }, end() {} }
  await sendJson(
    { method: 'GET', headers: { 'accept-encoding': 'gzip' } },
    mockRes,
    200,
    { payload: 'x'.repeat(2048) },
    {
      compressImpl: async (buf, opts) => {
        seenBuf = buf
        seenOpts = opts
        return buf
      }
    }
  )
  assert.ok(Buffer.isBuffer(seenBuf))
  assert.equal(seenOpts?.level, 2)

  // 7) serve.mjs 配置 keepAliveTimeout=65000 / headersTimeout=66000
  const appRoot = path.join(root, 'app')
  await mkdir(path.join(appRoot, 'dist/assets'), { recursive: true })
  await writeFile(path.join(appRoot, 'dist/index.html'), '<!doctype html><title>test</title>')
  await writeFile(path.join(appRoot, 'dist/assets/chunk-12345678.js'), 'export const ok = 1;\n'.repeat(60))
  const srv = await startStudioServer({
    repoRoot: root,
    appRoot,
    backend: 'http://127.0.0.1:1',
    backendToken: 'tok',
    hermesHome: path.join(root, 'srv-home'),
    dataDir: path.join(root, 'srv-data'),
    port: 0,
    workerPool: { home: path.join(root, 'srv-home'), workers: new Map(), async initialize() {}, async close() {}, async revoke() {} }
  })
  t.after(() => srv.close())
  assert.equal(srv.httpServer.keepAliveTimeout, 65_000)
  assert.equal(srv.httpServer.headersTimeout, 66_000)
  const baseUrl = `http://127.0.0.1:${srv.httpServer.address().port}`
  const r1 = await fetch(`${baseUrl}/assets/chunk-12345678.js`)
  assert.equal(r1.status, 200)
  const r2 = await fetch(`${baseUrl}/assets/chunk-12345678.js`)
  assert.equal(r2.status, 200)
  assert.equal(await r2.text(), await r1.text())
})

test('linux_worker.py 硬性内存与 CPU 配额及配置覆盖校验（不削弱既有安全边界）', async t => {
  const { execFileSync } = await import('node:child_process')
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-linux-worker-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const serverDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
  const script = `
import json, sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(serverDir)})
import linux_worker

root = Path(${JSON.stringify(root)})
repo = root / "repo"
home = root / "home"
deps = root / "deps"
ipc = root / "ipc"
sock = root / "broker.sock"
for d in (repo / "agent", home / "workspace", home / "plugins", home / "skills", deps, ipc):
    d.mkdir(parents=True, exist_ok=True)
(repo / "run_agent.py").write_text("# ok\\n")
for fn in ("config.yaml", ".env", "SOUL.md"):
    (home / fn).write_text("ok\\n")
sock.write_text("")

base_opts = {
    "linuxWorkerImage": "sha256:" + "b" * 64,
    "repoRoot": str(repo),
    "home": str(home),
    "pythonPaths": [str(deps)],
    "brokerSocket": str(sock),
    "brokerPort": 19001,
    "python": sys.executable,
}
default_cmd = linux_worker.container_command(base_opts, ipc, "studio-worker-default", 19002, {})
override_cmd = linux_worker.container_command({
    **base_opts,
    "linuxWorkerMemory": "2g",
    "linuxWorkerMemorySwap": "2g",
    "linuxWorkerCpus": "1.5",
}, ipc, "studio-worker-override", 19002, {})

bad_errors = []
for bad in ({"linuxWorkerMemory": "1g;rm -rf /"}, {"linuxWorkerMemorySwap": "-1"}, {"linuxWorkerCpus": "0"}):
    try:
        linux_worker.container_command({**base_opts, **bad}, ipc, "bad", 19002, {})
    except ValueError as exc:
        bad_errors.append(str(exc))

print(json.dumps({"default_cmd": default_cmd, "override_cmd": override_cmd, "bad_count": len(bad_errors)}))
`
  const out = JSON.parse(execFileSync('python3', ['-c', script], { encoding: 'utf8' }).trim())
  const valAfter = (arr, flag) => arr[arr.indexOf(flag) + 1]
  assert.equal(valAfter(out.default_cmd, '--memory'), '1g')
  assert.equal(valAfter(out.default_cmd, '--memory-swap'), '1g')
  assert.equal(valAfter(out.default_cmd, '--cpus'), '2')
  assert.equal(valAfter(out.override_cmd, '--memory'), '2g')
  assert.equal(valAfter(out.override_cmd, '--memory-swap'), '2g')
  assert.equal(valAfter(out.override_cmd, '--cpus'), '1.5')
  assert.equal(out.bad_count, 3, '非法内存/swap/CPU 配额参数必须被拒绝')
})

test('一次性旧 JSON 迁移永不回滚守卫：迁移并写入 SQLite 生产数据后修改遗留 JSON 再重启，SQLite 新数据必须 100% 保留', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-no-remigrate-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const dataDir = path.join(root, 'state')
  await mkdir(dataDir, { recursive: true })

  const store = await AccountStore.open(dataDir, async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const rootLogin = await store.login('root', 'root-wave2-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const emp1 = await store.create(rootAuth, { username: 'emp1', display_name: '编剧一', password: 'emp1-wave2-password', role: 'employee' })
  const emp2 = await store.create(rootAuth, { username: 'emp2', display_name: '编剧二', password: 'emp2-wave2-password', role: 'employee' })

  // 写入初始遗留旧 JSON 文件（sidebar / employee-access / session-brand-bindings）
  const legacySidebarPath = path.join(dataDir, 'sidebar.json')
  const legacyAccessPath = path.join(dataDir, 'employee-conversation-access.json')
  const legacyBindingsPath = path.join(dataDir, 'session-brand-bindings.json')
  await writeFile(legacySidebarPath, JSON.stringify({
    version: 2,
    accounts: [{
      userId: rootAuth.user.id,
      profile: rootAuth.user.profile,
      projects: [{ id: 'default', title: '初始旧项目', pinned: false, hidden: false }],
      sessions: [{ id: 's-old', title: '初始旧会话' }]
    }]
  }), { mode: 0o600 })
  await writeFile(legacyAccessPath, JSON.stringify({
    version: 1,
    assignments: [{ id: 'assign-old', employeeId: emp1.id, createdBy: rootAuth.user.id, createdAt: '2026-10-01T00:00:00.000Z' }]
  }), { mode: 0o600 })
  await writeFile(legacyBindingsPath, JSON.stringify([
    { user: rootAuth.user.id, profile: rootAuth.user.profile, stored: 's-old', slot: 'brand-text-1', model: 'gemini-pro-agent', provider: 'p1' }
  ]), { mode: 0o600 })

  const callJson = async (handler, method, pathname, auth, body) => {
    const out = { status: 200, text: '' }
    await handler(
      { method, headers: {} },
      { set statusCode(v) { out.status = v }, get statusCode() { return out.status }, setHeader() {}, end(c = '') { out.text = String(c) } },
      new URL(`http://localhost${pathname}`),
      auth,
      body
    )
    return { status: out.status, data: out.text ? JSON.parse(out.text) : null }
  }

  // 首次启动完成一次性迁移
  const sidebar1 = await createSidebarService({ dataDir, store, service: { home: root, ownsFreshSession: () => true } })
  const access1 = await EmployeeAccess.open(dataDir, store, null)
  const names1 = await ModelDisplayNames.open(dataDir, async () => [])

  // 在 SQLite 中写入全新生产数据
  const createdProj = await callJson(sidebar1.handle, 'POST', '/studio/sidebar/projects', rootAuth, { title: '生产新项目', requestId: randomUUID() })
  assert.equal(createdProj.status, 201)
  const newProjectId = createdProj.data.createdProjectId
  await callJson(sidebar1.handle, 'PATCH', '/studio/sidebar/sessions/s-prod', rootAuth, { title: '生产新对话', projectId: newProjectId })
  await access1.add(rootAuth, emp2.id)
  const expectedGrantVersion = access1.grantVersion
  assert.equal(expectedGrantVersion, 2)
  await names1.rememberSession(rootAuth.user, 's-prod', 'brand-text-2', { model: 'gemini-3.8-flash-high', provider: 'p2' })

  await sidebar1.close()
  await access1.close()
  await names1.close()

  // 模拟运维同步/备份误触导致遗留旧 JSON 内容与哈希发生变化（故意写入完全不同的旧数据）
  await writeFile(legacySidebarPath, JSON.stringify({
    version: 2,
    accounts: [{
      userId: rootAuth.user.id,
      profile: rootAuth.user.profile,
      projects: [{ id: 'default', title: '被篡改的陈旧备份', pinned: false, hidden: false }],
      sessions: [{ id: 's-tampered', title: '绝不能回滚覆盖' }]
    }]
  }), { mode: 0o600 })
  await writeFile(legacyAccessPath, JSON.stringify({ version: 1, assignments: [] }), { mode: 0o600 })
  await writeFile(legacyBindingsPath, JSON.stringify([]), { mode: 0o600 })

  // 重启加载后，SQLite 生产数据必须 100% 完整保留，严禁被修改后的旧 JSON 清空或覆盖！
  const sidebar2 = await createSidebarService({ dataDir, store, service: { home: root, ownsFreshSession: () => true } })
  t.after(() => sidebar2.close())
  const access2 = await EmployeeAccess.open(dataDir, store, null)
  t.after(() => access2.close())
  const names2 = await ModelDisplayNames.open(dataDir, async () => [])
  t.after(() => names2.close())

  const stateAfter = await callJson(sidebar2.handle, 'GET', '/studio/sidebar', rootAuth)
  assert.ok(stateAfter.data.projects.some(p => p.id === newProjectId && p.title === '生产新项目'), 'SQLite 新建项目必须保留')
  assert.ok(stateAfter.data.sessions.some(s => s.id === 's-prod' && s.title === '生产新对话'), 'SQLite 新建会话必须保留')
  assert.ok(!stateAfter.data.sessions.some(s => s.id === 's-tampered'), '绝不能回读被修改的旧 sidebar.json 覆盖 SQLite')
  assert.equal(access2.assignments.length, 2, 'SQLite 生产授权记录必须 100% 保留')
  assert.equal(access2.grantVersion, expectedGrantVersion, 'grantVersion 必须保持不回退')
  assert.equal(names2.sessionSlot(rootAuth.user, 's-prod', { model: 'gemini-3.8-flash-high' }), 'brand-text-2', 'SQLite 生产品牌绑定必须保留')
})

test('sidebar 跨网络异步 I/O 后实时 verifyActor 0ms 撤权守卫：删除项目、删除会话与修改会话归属中途撤权必须立刻返 401 且 SQLite 零写入', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-wave2-sidebar-revoke-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const dataDir = path.join(root, 'state')
  const store = await AccountStore.open(dataDir, async () => {})
  t.after(() => store.close())
  await store.seedRoot('root-wave2-password')
  const rootLogin = await store.login('root', 'root-wave2-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const emp = await store.create(rootAuth, { username: 'sso_emp', display_name: '公司员工', password: 'emp-wave2-password', role: 'employee' })
  const code = await store.generateActivationCode(rootAuth)
  const empLogin = await store.login('sso_emp', 'emp-wave2-password', code.code)
  const empAuth = { ...store.authenticate(empLogin.token), token: empLogin.token }

  // 模拟公司 SSO 实时 verifyActor：本地内存会话尚存在，但公司侧在异步 RPC 往返中途撤销了该员工权限（返回 401）
  let ssoRevoked = false
  const origVerifyActor = store.verifyActor.bind(store)
  store.verifyActor = async auth => {
    if (auth?.user?.id === emp.id && ssoRevoked) {
      const err = new Error('公司账号已被撤权，请重新登录。')
      err.status = 401
      throw err
    }
    return origVerifyActor(auth)
  }

  const deletedRemoteSessions = []
  let revokeOnDeleteCall = false
  let revokeOnSessionLookup = false
  const service = {
    home: root,
    ownsFreshSession: () => false,
    async projectSessionIds(_user, metadata, projectId) {
      return metadata.filter(s => s.projectId === projectId).map(s => s.id)
    },
    async assertSessionsIdle() {},
    async deleteSession(_user, sessionId) {
      deletedRemoteSessions.push(sessionId)
      if (revokeOnDeleteCall) ssoRevoked = true
    },
    async session(_user, sessionId) {
      if (revokeOnSessionLookup) ssoRevoked = true
      return { id: sessionId }
    }
  }

  const sidebar = await createSidebarService({ dataDir, store, service })
  t.after(() => sidebar.close())
  const invoke = async (method, pathname, body) => {
    const out = { status: 200, text: '' }
    await sidebar.handle(
      { method, headers: {} },
      { set statusCode(v) { out.status = v }, get statusCode() { return out.status }, setHeader() {}, end(c = '') { out.text = String(c) } },
      new URL(`http://localhost${pathname}`),
      empAuth,
      body
    )
    return { status: out.status, data: out.text ? JSON.parse(out.text) : null }
  }

  // 准备：1 个已归档项目 + 2 条关联会话 + 1 条独立会话
  const proj = await invoke('POST', '/studio/sidebar/projects', { title: '待删项目', requestId: randomUUID() })
  const projId = proj.data.createdProjectId
  await invoke('PATCH', `/studio/sidebar/projects/${projId}`, { hidden: true })
  await invoke('PATCH', '/studio/sidebar/sessions/s-1', { title: '会话一', projectId: projId })
  await invoke('PATCH', '/studio/sidebar/sessions/s-2', { title: '会话二', projectId: projId })
  await invoke('PATCH', '/studio/sidebar/sessions/s-3', { title: '独立会话' })

  // 场景 1：DELETE /projects/:id 删除第 1 条会话期间公司 SSO 撤权 -> 必须立刻中止（不删第 2 条），返 401 且项目与会话在 SQLite 保持原样
  deletedRemoteSessions.length = 0
  ssoRevoked = false
  revokeOnDeleteCall = true
  await assert.rejects(
    () => invoke('DELETE', `/studio/sidebar/projects/${projId}`, {}),
    err => err.status === 401
  )
  assert.deepEqual(deletedRemoteSessions, ['s-1'], '第 1 条会话删除后检测到撤权必须立即中止，绝不能继续删除第 2 条会话')

  // 恢复校验检查 SQLite 零写入
  ssoRevoked = false
  revokeOnDeleteCall = false
  const afterProjAbort = await invoke('GET', '/studio/sidebar')
  assert.ok(afterProjAbort.data.projects.some(p => p.id === projId), '撤权中止后项目不得从 SQLite 删除')
  assert.ok(afterProjAbort.data.sessions.some(s => s.id === 's-1') && afterProjAbort.data.sessions.some(s => s.id === 's-2'))

  // 场景 2：DELETE /sessions/:id 在远端 deleteSession 往返期间撤权 -> 必须返 401 且 SQLite 不得删掉 s-3
  revokeOnDeleteCall = true
  await assert.rejects(
    () => invoke('DELETE', '/studio/sidebar/sessions/s-3', {}),
    err => err.status === 401
  )
  ssoRevoked = false
  revokeOnDeleteCall = false
  const afterSessDelAbort = await invoke('GET', '/studio/sidebar')
  assert.ok(afterSessDelAbort.data.sessions.some(s => s.id === 's-3'), '删会话中途撤权不得提交 SQLite 删除')

  // 场景 3：PATCH /sessions/:id 在远端 service.session 校验往返期间撤权 -> 必须返 401 且 SQLite 不得写入新标题
  revokeOnSessionLookup = true
  await assert.rejects(
    () => invoke('PATCH', '/studio/sidebar/sessions/s-3', { title: '越权改名' }),
    err => err.status === 401
  )
  ssoRevoked = false
  revokeOnSessionLookup = false
  const afterPatchAbort = await invoke('GET', '/studio/sidebar')
  assert.equal(afterPatchAbort.data.sessions.find(s => s.id === 's-3')?.title, '独立会话', '改会话归属中途撤权 SQLite 必须零写入')
})
