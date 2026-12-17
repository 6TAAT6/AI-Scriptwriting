import { test } from 'node:test'
import assert from 'node:assert/strict'
import { chmod, mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { AccountStore, StudioError } from '../accounts.mjs'
import { StudioBackend, authorizeRpc } from '../backend.mjs'
import { StudioPresentation } from '../presentation.mjs'
import { enrichReasoning } from '../reasoning.mjs'
import { WorkerPool } from '../worker-pool.mjs'

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..')

test('多标签页独立 streams 缓冲隔离：同账号并发流式增量互不串乱 tail 与 raw', async () => {
  const backend = {
    files: {
      localLinks: async (_user, text) => text,
      outgoingAs: async (_viewer, _source, text) => text,
      localLinksAs: async (_viewer, _source, text) => text
    },
    modelOrigins: () => [],
    catalogs: new Map()
  }
  const presentation = new StudioPresentation(backend)
  const user = { id: 'emp-1', role: 'employee', profile: 'studio-emp-1' }
  const tabA = new Map()
  const tabB = new Map()

  const a1 = presentation.stream(user, 'sess-1', '第一章 ', tabA)
  const b1 = presentation.stream(user, 'sess-1', '第二章 ', tabB)
  const a2 = presentation.stream(user, 'sess-1', '林晚推门。', tabA)
  const b2 = presentation.stream(user, 'sess-1', '沈砚点灯。', tabB)
  const finA = await presentation.finish(user, 'sess-1', '', tabA)
  const finB = await presentation.finish(user, 'sess-1', '', tabB)

  assert.equal(a1 + a2, '第一章 林晚推门。')
  assert.equal(b1 + b2, '第二章 沈砚点灯。')
  assert.equal(finA, '第一章 林晚推门。')
  assert.equal(finB, '第二章 沈砚点灯。')
  assert.equal(tabA.size, 0)
  assert.equal(tabB.size, 0)
})

test('B03：公司登录 401 撤销单调生效，并发登录在途提交和撤销落盘失败均不得复活旧令牌', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'studio-b03-sso-race-'))
  t.after(async () => { await rm(dir, { recursive: true, force: true }) })

  let rejectOldUpstream = false
  const company = {
    async verify(upstream, employeeId) {
      if (rejectOldUpstream && upstream === 'up-old') throw new StudioError(401, '公司登录已失效。')
      return { id: employeeId, name: employeeId === '1001' ? '旧员工' : '新员工', organization: 'hangzhou' }
    }
  }
  const store = await AccountStore.open(dir, async () => {}, async () => {}, { organizations: true, company })
  t.after(() => store.close())

  // 先建立两位已激活公司员工并完成旧令牌登录。
  const oldLogin = await store.companyLogin({
    employee: { id: '1001', name: '旧员工', organization: 'hangzhou' },
    upstream: 'up-old',
    expires: Date.now() + 3600_000
  })
  const newEmpSetup = await store.companyLogin({
    employee: { id: '1002', name: '新员工', organization: 'hangzhou' },
    upstream: 'up-new-init',
    expires: Date.now() + 3600_000
  })
  assert.ok(store.authenticate(oldLogin.token, { activation: true }))
  assert.ok(store.authenticate(newEmpSetup.token, { activation: true }))

  // 可暂停持久化控制：第 1 次写入暂停在并发登录 A 提交期间，第 2 次写入（排队撤销）模拟磁盘错误。
  const realPersist = store.persistSessions.bind(store)
  let persistCall = 0
  let releaseFirstPersist
  let firstPersistEntered
  const firstEnteredPromise = new Promise(resolve => { firstPersistEntered = resolve })
  const firstReleasePromise = new Promise(resolve => { releaseFirstPersist = resolve })
  let secondPersistAttempted
  const secondAttemptedPromise = new Promise(resolve => { secondPersistAttempted = resolve })

  store.persistSessions = async sessions => {
    persistCall++
    if (persistCall === 1) {
      firstPersistEntered()
      await firstReleasePromise
      return realPersist(sessions)
    }
    if (persistCall === 2) {
      secondPersistAttempted()
      throw new Error('simulated disk full on revocation')
    }
    return realPersist(sessions)
  }

  // 登录 A 开始提交并停在 persistSessions 中途（其快照里仍包含旧令牌）。
  const loginAPromise = store.companyLogin({
    employee: { id: '1002', name: '新员工', organization: 'hangzhou' },
    upstream: 'up-new-2',
    expires: Date.now() + 3600_000
  })
  await firstEnteredPromise

  // 并发请求 B 触发公司 SSO 401，立即撤销旧令牌并排队持久化。
  rejectOldUpstream = true
  const oldAuth = { ...store.authenticate(oldLogin.token, { activation: true }), token: oldLogin.token }
  await assert.rejects(() => store.verifyActor(oldAuth, { activation: true }), err => err.status === 401)
  assert.equal(store.authenticate(oldLogin.token, { activation: true }), null)

  // 放行登录 A 完成提交：登录 A 自己的新令牌必须生效，而旧令牌绝不能被登录 A 的早先副本复活！
  releaseFirstPersist()
  const loginA = await loginAPromise
  assert.equal(store.authenticate(oldLogin.token, { activation: true }), null)
  assert.ok(store.authenticate(loginA.token, { activation: true }))

  // 等待排队的撤销持久化触发并失败：旧令牌在内存中仍单调拒绝，新令牌继续有效。
  await secondAttemptedPromise
  await store.queue
  assert.equal(store.authenticate(oldLogin.token, { activation: true }), null)
  assert.ok(store.authenticate(loginA.token, { activation: true }))
})

test('B13：WS 断连后经真实 authorizeRpc->prepareRequest->noteRequest 链路支持切模核对、过期回执全隔离与空闲探针回收', async t => {
  const backend = new StudioBackend({ backend: 'http://127.0.0.1:1', repoRoot, hermesHome: tmpdir(), backendToken: 't' })
  const user = { id: 'u1', profile: 'studio-0123456789abcdef0123', role: 'employee' }
  backend.setCatalog(user.id, {
    providers: [
      { slug: 'prov1', models: ['shared-model'], capabilities: { 'shared-model': { reasoning: true, supported_efforts: ['low', 'high'] } } },
      { slug: 'prov2', models: ['shared-model'], capabilities: { 'shared-model': { reasoning: true, supported_efforts: ['low', 'medium'] } } }
    ]
  })
  await backend.rememberSession(user, {
    session_id: 'rt-1',
    stored_session_id: 'st-1',
    running: false,
    info: { model: 'shared-model', provider: 'prov1' }
  })

  // 1) 标签 A 发出 prompt.submit 后断连：标签 B 通过真实 authorizeRpc -> prepareRequest -> noteRequest 切模型。
  const callA = { method: 'prompt.submit', params: { session_id: 'rt-1', text: 'turn A' } }
  backend.noteRequest(callA, user)
  backend.notePendingDisconnected(callA)

  // 原生仍 busy 时：authorizeRpc 放行至 prepareRequest 核对，最终由 noteRequest 返回 409！
  let verifyCalls = 0
  const switchFrame = {
    jsonrpc: '2.0', id: 'sw-1', method: 'config.set',
    params: { profile: user.profile, session_id: 'rt-1', key: 'model', scope: 'session', value: { model: 'shared-model', provider: 'prov2' } }
  }
  const outgoingBusy = await authorizeRpc(switchFrame, user, backend)
  await backend.prepareRequest(outgoingBusy, async method => {
    verifyCalls++
    return method === 'session.active_list'
      ? { sessions: [{ id: 'rt-1', session_key: 'st-1', status: 'running', model: 'shared-model', provider: 'prov1' }] }
      : { active: [] }
  })
  assert.ok(verifyCalls >= 1)
  assert.throws(() => backend.noteRequest(outgoingBusy, user), err => err.status === 409)

  // 原生汇报空闲后：同一真实链路通过核对并进入切模，切模在回执前再次断连。
  const outgoingSwitch = await authorizeRpc(switchFrame, user, backend)
  await backend.prepareRequest(outgoingSwitch, async method => method === 'session.active_list'
    ? { sessions: [{ id: 'rt-1', session_key: 'st-1', status: 'idle', model: 'shared-model', provider: 'prov1' }] }
    : { active: [] })
  backend.noteRequest(outgoingSwitch, user)
  backend.notePendingDisconnected(outgoingSwitch)
  assert.equal(backend.runtimeStates.get('rt-1').switchingModelUnknown, true)

  // 同名模型跨供应商切模未知态：原生缺少 provider 字段时保持锁定，补齐 provider='prov2' 后解锁并更新供应商！
  const reasoningFrame = {
    jsonrpc: '2.0', id: 'r-1', method: 'config.set',
    params: { profile: user.profile, session_id: 'rt-1', key: 'reasoning', scope: 'session', value: 'medium' }
  }
  const outNoProv = await authorizeRpc(reasoningFrame, user, backend)
  await backend.prepareRequest(outNoProv, async method => method === 'session.active_list'
    ? { sessions: [{ id: 'rt-1', session_key: 'st-1', status: 'idle', model: 'shared-model' }] }
    : { active: [] })
  assert.throws(() => backend.noteRequest(outNoProv, user), err => err.status === 409)

  const outWithProv = await authorizeRpc(reasoningFrame, user, backend)
  await backend.prepareRequest(outWithProv, async method => method === 'session.active_list'
    ? { sessions: [{ id: 'rt-1', session_key: 'st-1', status: 'idle', model: 'shared-model', provider: 'prov2' }] }
    : { active: [] })
  backend.noteRequest(outWithProv, user)
  assert.equal(backend.runtimeStates.get('rt-1').provider, 'prov2')
  assert.equal(backend.runtimeStates.get('rt-1').switchingModel, false)

  // 过期切模回执不得覆写最新已核对的模型/供应商！
  const nextSwitch = { method: 'config.set', params: { session_id: 'rt-1', key: 'model' } }
  backend.noteRequest(nextSwitch, user)
  await backend.noteReply(outgoingSwitch, { result: { info: { model: 'stale-model', provider: 'prov1' } } }, user)
  assert.equal(backend.runtimeStates.get('rt-1').model, 'shared-model')
  assert.equal(backend.runtimeStates.get('rt-1').provider, 'prov2')
  assert.equal(backend.runtimeStates.get('rt-1').switchingModel, true)

  // 无连接且仅剩断连未知态时，空闲回收器允许进入原生只读探针并在确认空闲后安全回收！
  backend.notePendingDisconnected(nextSwitch)
  const dir = await mkdtemp(path.join(tmpdir(), 'studio-b13-reap-'))
  t.after(async () => { await rm(dir, { recursive: true, force: true }) })
  let probeCount = 0
  let stopped = false
  const pool = new WorkerPool({
    hermesHome: dir,
    repoRoot,
    idleTimeoutMs: 1000,
    probeWorkerIdle: async () => { probeCount++; return true },
    settingsLoader: async () => ({ baseUrl: 'https://primary.example/v1', providers: [], python: process.execPath, pythonPath: repoRoot })
  })
  pool.stopChild = async () => { stopped = true }
  pool.setLifecycleHooks({
    isProfileBusy: profile => backend.hasConfirmedBusyTurnForProfile(profile),
    snapshotUnknownStates: profile => backend.snapshotUnknownStatesForProfile(profile),
    resolveUnknownStates: (profile, snap) => backend.reconcileIdleUnknownStatesForProfile(profile, snap),
    onWorkerExit: profile => backend.releaseProfileRuntimes(profile)
  })
  pool.workers.set(user.profile, { startedAt: 0, child: {} })
  pool.lastActivity.set(user.profile, 0)
  const reaped = await pool.reapIdleWorkers({ now: 5000 })
  assert.equal(probeCount, 1)
  assert.equal(stopped, true)
  assert.deepEqual(reaped, [user.profile])
  assert.equal(backend.runtimeStates.size, 0)
})

test('建议 #11：WorkerPool.refreshModels 隔离单账号异常并统一上报部分失败', async t => {
  const dir = await mkdtemp(path.join(tmpdir(), 'studio-wp-refresh-'))
  t.after(async () => { await rm(dir, { recursive: true, force: true }) })
  const refreshed = []
  const pool = new WorkerPool({
    hermesHome: dir,
    repoRoot,
    settingsLoader: async () => ({ baseUrl: 'https://primary.example/v1', providers: [], python: process.execPath, pythonPath: repoRoot })
  })
  pool.refresh = async profile => {
    if (profile === 'p-bad') throw new Error('boom')
    refreshed.push(profile)
  }
  pool.broker = { updateProviders() {}, revoke() {}, close: async () => {}, baseUrl: 'http://127.0.0.1:1' }
  pool.workers.set('p-bad', { endpoint: new URL('http://127.0.0.1:2') })
  pool.workers.set('p-good', { endpoint: new URL('http://127.0.0.1:3') })

  await assert.rejects(() => pool.refreshModels(), /部分员工模型目录暂未刷新/)
  assert.deepEqual(refreshed, ['p-good'])
})

test('建议 #16：reasoning.mjs 真实补齐推理档位、按子进程计数验证跨员工缓存命中及变更失效', async t => {
  const python = process.env.HERMES_PYTHON || process.env.__HERMES_TEST_PYTHON
  assert.ok(python, '测试环境必须提供 HERMES_PYTHON 或 __HERMES_TEST_PYTHON')

  const dir = await mkdtemp(path.join(tmpdir(), 'studio-reasoning-cache-'))
  t.after(async () => { await rm(dir, { recursive: true, force: true }) })
  const homeA = path.join(dir, 'emp-a')
  const homeB = path.join(dir, 'emp-b')
  const countFile = path.join(dir, 'spawn-count.txt')
  const spyBin = path.join(dir, 'python-spy.sh')
  await mkdir(homeA, { recursive: true })
  await mkdir(homeB, { recursive: true })
  await writeFile(countFile, '', 'utf8')
  await writeFile(
    spyBin,
    `#!/bin/sh\necho x >> ${JSON.stringify(countFile)}\nexec ${JSON.stringify(python)} "$@"\n`,
    'utf8'
  )
  await chmod(spyBin, 0o755)

  const makeCfg = (port, token, efforts) => [
    'providers:',
    '  demo:',
    '    api_mode: chat_completions',
    `    base_url: http://127.0.0.1:${port}/p/${token}`,
    `    api_key: sk-emp-${token}`,
    '    models:',
    '      gpt-6.3-astra:',
    `        supported_efforts: [${efforts}]`,
  ].join('\n') + '\n'
  await writeFile(path.join(homeA, 'config.yaml'), makeCfg(19001, 'tok-aaa', 'low, medium, high'), 'utf8')
  await writeFile(path.join(homeB, 'config.yaml'), makeCfg(19002, 'tok-bbb', 'low, medium, high'), 'utf8')

  const nativeRuntime = { python: spyBin, pythonPath: repoRoot, pythonPaths: [repoRoot], runtimeDir: path.join(repoRoot, '.hermes-runtime') }
  const catalog = { providers: [{ slug: 'demo', models: ['gpt-6.3-astra'] }] }
  const spawnCount = async () => (await readFile(countFile, 'utf8')).split('\n').filter(Boolean).length

  const first = await enrichReasoning(structuredClone(catalog), homeA, repoRoot, nativeRuntime)
  assert.deepEqual(first.providers[0].capabilities['gpt-6.3-astra'].supported_efforts, ['low', 'medium', 'high'])
  assert.equal(await spawnCount(), 1)

  // 第二位不同 base_url/api_key 的员工必须命中缓存，不产生第 2 次 Python 子进程。
  const second = await enrichReasoning(structuredClone(catalog), homeB, repoRoot, nativeRuntime)
  assert.deepEqual(second, first)
  assert.equal(await spawnCount(), 1)

  // 修改有效模型元数据后缓存必须失效并重新计算。
  await writeFile(path.join(homeB, 'config.yaml'), makeCfg(19002, 'tok-bbb', 'low, high'), 'utf8')
  const updated = await enrichReasoning(structuredClone(catalog), homeB, repoRoot, nativeRuntime)
  assert.deepEqual(updated.providers[0].capabilities['gpt-6.3-astra'].supported_efforts, ['low', 'high'])
  assert.equal(await spawnCount(), 2)
})
