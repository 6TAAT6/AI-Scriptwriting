import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer, request as httpRequest } from 'node:http'
import { once } from 'node:events'
import { mkdtemp, mkdir, writeFile, rm, realpath } from 'node:fs/promises'
import { gunzipSync } from 'node:zlib'
import path from 'node:path'
import { tmpdir } from 'node:os'
import { AccountStore } from '../accounts.mjs'
import { StudioBackend } from '../backend.mjs'
import { EmployeeAccess } from '../employee-access.mjs'
import { FileHandles } from '../file-handles.mjs'
import { ModelDisplayNames } from '../model-display-names.mjs'
import { createOriginPolicy } from '../origin-policy.mjs'
import { StudioPresentation } from '../presentation.mjs'
import { startStudioServer } from '../serve.mjs'

test('管理员拉取休眠员工对话列表走只读后端接口，无库员工零请求跳过，在线员工仍走实时服务', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-offline-employee-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const stateRoot = path.join(root, 'state')
  const store = await AccountStore.open(stateRoot, async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const offlineEmp = await store.create(rootAuth, { username: 'offline', display_name: '离线编剧', password: 'offline-password-123', role: 'employee' })
  const emptyEmp = await store.create(rootAuth, { username: 'empty', display_name: '新入职编剧', password: 'empty-password-12345', role: 'employee' })
  const onlineEmp = await store.create(rootAuth, { username: 'online', display_name: '在线编剧', password: 'online-password-123', role: 'employee' })

  const offlineHome = path.join(stateRoot, 'studio-workers', offlineEmp.profile)
  await mkdir(offlineHome, { recursive: true })
  await writeFile(path.join(offlineHome, 'state.db'), 'sqlite-placeholder')

  let liveFetches = 0
  let coreFetches = 0
  const service = {
    workerPool: {
      workers: new Map([[onlineEmp.profile, { endpoint: 'http://127.0.0.1:1' }]]),
      homeFor(emp) { return path.join(stateRoot, 'studio-workers', emp.profile) },
      async get() { throw new Error('不应冷启动离线员工容器') }
    },
    async fetch(route, user) {
      liveFetches++
      assert.equal(user.id, onlineEmp.id)
      assert.equal(route, '/api/sessions')
      return Response.json({ sessions: [{ id: 'online-s1', title: '在线创作', started_at: 20, message_count: 4 }] })
    },
    async fetchCore(route, query) {
      coreFetches++
      assert.equal(route, '/api/studio/worker-sessions')
      assert.equal(query.worker_profile, offlineEmp.profile)
      return Response.json({ sessions: [{ id: 'offline-s1', title: '历史创作', started_at: 10, message_count: 2 }] })
    },
    presentation: { async messagesAs(_viewer, _source, messages) { return messages } }
  }
  const access = await EmployeeAccess.open(stateRoot, store, service)
  await access.add(rootAuth, offlineEmp.id)
  await access.add(rootAuth, emptyEmp.id)
  await access.add(rootAuth, onlineEmp.id)

  const output = { statusCode: 200, headers: {}, text: '' }
  const response = { setHeader(key, value) { output.headers[key] = value }, end(value = '') { output.text = value } }
  await access.handle({ method: 'GET' }, response, new URL('http://test/studio/employee-conversations'), rootAuth, undefined, service)
  const payload = JSON.parse(output.text)
  assert.equal(coreFetches, 1)
  assert.equal(liveFetches, 1)
  const ids = payload.groups.flatMap(group => group.sessions.map(item => item.id)).sort()
  assert.deepEqual(ids, ['offline-s1', 'online-s1'])
})

test('模型目录失效后不会采纳在途旧读取结果，会话品牌绑定按串行顺序保留 A→B→A 回切', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-model-targets-'))
  t.after(() => rm(root, { recursive: true, force: true }))

  let callCount = 0
  let releaseFirst
  const firstEntered = new Promise(resolve => {
    releaseFirst = null
    void resolve
  })
  let markFirstEntered
  const enteredPromise = new Promise(resolve => { markFirstEntered = resolve })
  const firstGate = new Promise(resolve => { releaseFirst = resolve })

  const modelNames = await ModelDisplayNames.open(root, async () => {
    const current = ++callCount
    if (current === 1) {
      markFirstEntered()
      await firstGate
      return [{ id: 'studio-model-1111111111111111', name: '旧接入', models: ['old-model-v1'], enabled: true }]
    }
    return [{ id: 'studio-model-2222222222222222', name: '新接入', models: ['new-model-v2'], enabled: true }]
  })

  const staleRead = modelNames.refreshTargets()
  await enteredPromise
  modelNames.invalidateTargets()
  const freshPromise = modelNames.refreshTargets()
  releaseFirst()
  const [afterStale, afterFresh] = await Promise.all([staleRead, freshPromise])
  assert.equal(afterFresh[0].provider, 'studio-model-2222222222222222')
  assert.equal(afterStale[0].provider, 'studio-model-2222222222222222')
  assert.equal(modelNames.list().targets[0].provider, 'studio-model-2222222222222222')
  assert.equal(callCount, 2)

  // 验证同会话 A -> B -> A 并发写入不会被队列外旧快照去重吃掉最后一次回切。
  const textSlots = modelNames.models.filter(row => row.kind === 'text')
  const slotA = textSlots[0]
  const slotB = textSlots[1]
  const user = { id: 'u-1', profile: 'studio-' + 'a'.repeat(20) }
  await modelNames.rememberSession(user, 'sess-aba', slotA.id, { model: slotA.model, provider: 'p1' })
  await Promise.all([
    modelNames.rememberSession(user, 'sess-aba', slotB.id, { model: slotB.model, provider: 'p1' }),
    modelNames.rememberSession(user, 'sess-aba', slotA.id, { model: slotA.model, provider: 'p1' })
  ])
  assert.equal(modelNames.sessionSlot(user, 'sess-aba', { model: slotA.model }), slotA.id)
})

test('流式文本投影编译词表与分块保留边界一致，保留已登记文件句柄并脱敏内部品牌词与路径', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-presentation-perf-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const profile = 'studio-' + 'a'.repeat(20)
  const userHome = path.join(root, 'studio-workers', profile)
  await mkdir(path.join(userHome, 'workspace'), { recursive: true })
  const docPath = path.join(userHome, 'workspace', 'OpenAI第一集.docx')
  await writeFile(docPath, 'docx-placeholder')

  const files = new FileHandles({
    homeFor: () => userHome,
    file: async (_u, rawPath) => realpath(rawPath),
    operatorHome: path.join(root, 'profiles', 'jubao-drama')
  })
  const presentation = new StudioPresentation({
    repoRoot: root,
    homeFor: () => userHome,
    files,
    workerPool: { modelServiceOrigins: ['https://internal-relay.example.com'] },
    modelNames: { version: 1, privateNames: () => ['gpt-6.2-secret-internal'] }
  })
  const user = { id: 'u1', role: 'employee', profile }
  const handle = await files.register(user, docPath, 'result')
  const fullText = `第1集完成 [下载稿件](${handle})，路径 ${userHome}/workspace 不应暴露，模型 gpt-6.2-secret-internal 与 OpenAI 品牌词在正文中应替换，但下载句柄内的文件名不得损坏。`
  const singleShot = presentation.display(user, fullText)
  assert.ok(singleShot.includes(handle))
  assert.ok(!singleShot.includes(userHome))
  assert.ok(!singleShot.includes('gpt-6.2-secret-internal'))

  const streams = new Map()
  let streamed = ''
  for (let i = 0; i < fullText.length; i += 3) {
    const chunk = fullText.slice(i, i + 3)
    streamed += presentation.stream(user, 'sess-1', chunk, streams)
    assert.ok(!streamed.includes(userHome))
    assert.ok(!streamed.includes('gpt-6.2-secret-internal'))
  }
  const state = streams.get('u1:sess-1')
  if (state?.tail) {
    streamed += presentation.display(user, state.tail)
  }
  assert.equal(streamed, singleShot)
})

test('静态资源服务遵守 q=0 编码协商、多值 If-None-Match、精确 Gzip 长度及登录回调 no-store', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-static-cache-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const appRoot = path.join(root, 'app')
  const distAssets = path.join(appRoot, 'dist', 'assets')
  await mkdir(distAssets, { recursive: true })
  const jsBody = 'export const banner = "' + '创作工作区性能优化验证'.repeat(120) + '";\n'
  await writeFile(path.join(appRoot, 'dist', 'index.html'), '<!doctype html><html><body><script type="module" src="/assets/index-Ab12Cd34Ef.js"></script></body></html>')
  await writeFile(path.join(distAssets, 'index-Ab12Cd34Ef.js'), jsBody)

  const backend = createServer((_req, res) => { res.setHeader('content-type', 'application/json'); res.end('{}') })
  backend.listen(0, '127.0.0.1')
  await once(backend, 'listening')
  t.after(() => new Promise(resolve => backend.close(resolve)))

  const workerPool = {
    home: path.join(root, 'state'),
    workers: new Map(),
    async initialize() {},
    async close() {},
    async revoke() {}
  }
  const server = await startStudioServer({
    repoRoot: root,
    appRoot,
    backend: `http://127.0.0.1:${backend.address().port}`,
    backendToken: 'test-token',
    hermesHome: path.join(root, 'state'),
    dataDir: path.join(root, 'accounts'),
    port: 0,
    workerPool
  })
  t.after(() => server.close())
  const baseUrl = `http://127.0.0.1:${server.httpServer.address().port}`

  for (const entryPath of ['/', '/auth/company/callback']) {
    const res = await fetch(`${baseUrl}${entryPath}`)
    assert.equal(res.status, 200)
    assert.equal(res.headers.get('cache-control'), 'no-store')
  }

  const rawRequest = (method, headers = {}) => new Promise((resolve, reject) => {
    const req = httpRequest(`${baseUrl}/assets/index-Ab12Cd34Ef.js`, { method, headers }, res => {
      const chunks = []
      res.on('data', chunk => chunks.push(chunk))
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }))
    })
    req.on('error', reject)
    req.end()
  })

  // 显式拒绝 gzip (q=0) 时必须返回未压缩原文且不附带 Content-Encoding。
  const identityRes = await rawRequest('GET', { 'accept-encoding': 'gzip;q=0, identity;q=1' })
  assert.equal(identityRes.status, 200)
  assert.equal(identityRes.headers['content-encoding'], undefined)
  assert.equal(identityRes.body.toString('utf8'), jsBody)

  // 允许 gzip 时返回压缩内容且 GET/HEAD Content-Length 严格一致。
  const rawGet = await rawRequest('GET', { 'accept-encoding': 'br, gzip;q=0.9' })
  assert.equal(rawGet.status, 200)
  assert.equal(rawGet.headers['cache-control'], 'public, max-age=31536000, immutable')
  assert.equal(rawGet.headers['content-encoding'], 'gzip')
  assert.equal(Number(rawGet.headers['content-length']), rawGet.body.length)
  assert.ok(rawGet.body.length < Buffer.byteLength(jsBody))
  assert.equal(gunzipSync(rawGet.body).toString('utf8'), jsBody)

  const rawHead = await rawRequest('HEAD', { 'accept-encoding': 'gzip' })
  assert.equal(rawHead.status, 200)
  assert.equal(rawHead.headers['content-length'], rawGet.headers['content-length'])
  assert.equal(rawHead.body.length, 0)

  // 多值 If-None-Match 列表命中时返回 304。
  const notModified = await rawRequest('GET', {
    'if-none-match': `W/"stale-1", ${rawGet.headers.etag}, W/"stale-2"`,
    'accept-encoding': 'gzip'
  })
  assert.equal(notModified.status, 304)
})

test('来源策略支持显式内网 allowedOrigins 且隔离 Cookie Secure 与跨站请求', () => {
  const policy = createOriginPolicy('https://ai.jbhyai.com', ['http://192.168.10.36:10659'])

  // 公网反向代理（内部明文连接）仍强制 Secure Cookie 与 https Origin。
  const publicReq = {
    socket: { encrypted: false },
    headers: { host: 'ai.jbhyai.com', origin: 'https://ai.jbhyai.com' }
  }
  assert.equal(policy.cookieSecure(publicReq), true)
  assert.doesNotThrow(() => policy.sameOrigin(publicReq, true))

  // 公网 Host 下伪造明文 http Origin 必须拒绝。
  assert.throws(() => policy.sameOrigin({
    socket: { encrypted: false },
    headers: { host: 'ai.jbhyai.com', origin: 'http://ai.jbhyai.com' }
  }, true), /不允许跨站访问/)

  // 白名单内网明文入口放行，且 Cookie 不带 Secure。
  const lanReq = {
    socket: { encrypted: false },
    headers: { host: '192.168.10.36:10659', origin: 'http://192.168.10.36:10659' }
  }
  assert.equal(policy.cookieSecure(lanReq), false)
  assert.doesNotThrow(() => policy.sameOrigin(lanReq, true))

  // 内网 Host 与公网 Origin 交叉请求必须拒绝。
  assert.throws(() => policy.sameOrigin({
    socket: { encrypted: false },
    headers: { host: '192.168.10.36:10659', origin: 'https://ai.jbhyai.com' }
  }, true), /不允许跨站访问/)

  // 未列入白名单的 Host 仍拒绝。
  assert.throws(() => policy.sameOrigin({
    socket: { encrypted: false },
    headers: { host: '192.168.10.99:10659', origin: 'http://192.168.10.99:10659' }
  }, true), /访问地址与工作区配置不一致/)

  // 非法 allowedOrigins 配置直接报错。
  assert.throws(() => createOriginPolicy('https://ai.jbhyai.com', [undefined]), /包含无效来源/)
})

test('休眠员工单条对话消息走只读后端接口不冷启动容器，且动态 JSON 支持按需 Gzip 压缩', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-offline-messages-gzip-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const stateRoot = path.join(root, 'state')
  const store = await AccountStore.open(stateRoot, async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const sleeping = await store.create(rootAuth, { username: 'sleep_writer', display_name: '休眠编剧', password: 'sleep-password-123', role: 'employee' })

  const sleepingHome = path.join(stateRoot, 'studio-workers', sleeping.profile)
  await mkdir(sleepingHome, { recursive: true })
  await writeFile(path.join(sleepingHome, 'state.db'), 'sqlite-placeholder')

  let coreMessageCalls = 0
  const longReply = '第一集长剧本正文片段。'.repeat(120)
  const service = {
    workerPool: {
      workers: new Map(),
      homeFor(emp) { return path.join(stateRoot, 'studio-workers', emp.profile) },
      async get() { throw new Error('只读查看休眠员工消息绝不能冷启动容器') }
    },
    isSleepingEmployee() { return true },
    async fetch() { throw new Error('休眠员工消息不应走在线 worker fetch') },
    async fetchCore(route, query) {
      coreMessageCalls++
      assert.equal(route, '/api/studio/worker-session-messages')
      assert.equal(query.worker_profile, sleeping.profile)
      assert.equal(query.session_id, 'sess-hist-1')
      return Response.json({
        session_id: 'sess-hist-1',
        truncated: true,
        messages: [{ row_id: 1, role: 'assistant', content: longReply }]
      })
    },
    presentation: { async messagesAs(_viewer, _source, messages) { return messages } }
  }
  const access = await EmployeeAccess.open(stateRoot, store, service)
  await access.add(rootAuth, sleeping.id)

  const gzOut = { statusCode: 200, headers: {}, body: null }
  const gzRes = {
    setHeader(key, value) { gzOut.headers[key.toLowerCase()] = value },
    end(value) { gzOut.body = value }
  }
  await access.handle(
    { method: 'GET', headers: { 'accept-encoding': 'gzip, deflate' } },
    gzRes,
    new URL(`http://test/studio/employee-conversations/${sleeping.id}/sessions/sess-hist-1/messages`),
    rootAuth,
    undefined,
    service
  )
  assert.equal(coreMessageCalls, 1)
  assert.equal(gzOut.headers['content-encoding'], 'gzip')
  assert.equal(gzOut.headers.vary, 'Accept-Encoding')
  assert.equal(Number(gzOut.headers['content-length']), gzOut.body.byteLength)
  const decoded = JSON.parse(gunzipSync(gzOut.body).toString('utf8'))
  assert.equal(decoded.truncated, true)
  assert.equal(decoded.messages[0].content, longReply)
})

test('超管消息投影剥离隐藏推理与展开附件全文及巨型工具回执，员工历史工具回执按单文档收敛避免平方膨胀', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-history-slim-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const profile = 'studio-' + 'b'.repeat(20)
  const userHome = path.join(root, 'studio-workers', profile)
  const adminHome = path.join(root, 'profiles', 'jubao-drama')
  await mkdir(path.join(userHome, 'workspace'), { recursive: true })
  await mkdir(path.join(adminHome, 'workspace'), { recursive: true })

  const files = new FileHandles({
    homeFor: u => u.role === 'super_admin' ? adminHome : userHome,
    file: async (_u, rawPath) => realpath(rawPath),
    operatorHome: adminHome
  })
  const presentation = new StudioPresentation({
    repoRoot: root,
    homeFor: u => u.role === 'super_admin' ? adminHome : userHome,
    files,
    workerPool: { modelServiceOrigins: [] },
    modelNames: { version: 1, privateNames: () => [] }
  })

  const superAdmin = { id: 'root-1', role: 'super_admin', profile: 'jubao-drama' }
  const native = await presentation.nativeMessages(superAdmin, [
    {
      role: 'user',
      content: '请拆解原稿 @file:`/tmp/demo.txt`\n\n--- Attached Context ---\n' + '原书正文内容'.repeat(8000)
    },
    {
      role: 'assistant',
      content: '已完成拆解。',
      reasoning: '内部推理'.repeat(3000),
      reasoning_content: '内部思维链'.repeat(3000),
      codex_reasoning_items: [{ text: '内部块' }]
    },
    {
      role: 'tool',
      tool_call_id: 'call_import',
      name: 'drama_material_import',
      content: JSON.stringify({ ok: true, summary: '已读取 50 章', full_text: '超长原稿'.repeat(20000) })
    }
  ])
  assert.ok(!native[0].content.includes('Attached Context'), '超管历史用户消息不应重复携带展开附件全文')
  assert.ok(native[0].content.includes('@file:`/tmp/demo.txt`'), '附件文件引用须完整保留')
  assert.equal(native[1].reasoning, undefined)
  assert.equal(native[1].reasoning_content, undefined)
  assert.equal(native[1].codex_reasoning_items, undefined)
  assert.equal(native[2].content.summary, '已读取 50 章')
  assert.equal(native[2].content.full_text, undefined)

  const emp = { id: 'emp-1', role: 'employee', profile }
  const manyArtifacts = Array.from({ length: 12 }, (_, idx) => ({
    id: `doc-${idx + 1}`,
    name: `第${idx + 1}集`,
    kind: 'script',
    content: `第${idx + 1}集长正文`.repeat(400)
  }))
  const empMessages = await presentation.messages(emp, [
    {
      role: 'tool',
      tool_call_id: 'save-12',
      name: 'drama_agent_document',
      content: JSON.stringify({
        ok: true,
        saved: true,
        document_id: 'doc-12',
        quality_check: { status: 'fail', document_id: 'doc-12', issues: [{ code: 'above_maximum', episode: 12, difference: 50 }] },
        project: { id: 'agent-documents', title: '剧本项目', agent_id: 'gm3-1', stage: 'skill', artifacts: manyArtifacts, exports: [] }
      })
    }
  ])
  assert.equal(empMessages[0].content.project.artifacts.length, 1, '单条历史工具回执仅保留自身关联稿件，防止多集累加平方膨胀')
  assert.equal(empMessages[0].content.project.artifacts[0].id, 'doc-12')
})

test('Accept-Encoding 编码质量值严格遵守 q=0 拒绝语义，且异步压缩完成前撤销授权或登出不会泄露 200 正文', async t => {
  const { acceptsGzipEncoding } = await import('../http-compression.mjs')
  assert.equal(acceptsGzipEncoding('gzip, deflate, br'), true)
  assert.equal(acceptsGzipEncoding('x-gzip;q=0.8'), true)
  assert.equal(acceptsGzipEncoding('br, *;q=0.5'), true)
  assert.equal(acceptsGzipEncoding('gzip;q=0, x-gzip;q=1'), false, '显式拒绝 gzip 时不得被后续别名覆盖')
  assert.equal(acceptsGzipEncoding('gzip;q=1, gzip;q=0'), false)
  assert.equal(acceptsGzipEncoding('gzip;q=0, *;q=1'), false)
  assert.equal(acceptsGzipEncoding('*;q=0'), false)

  const root = await mkdtemp(path.join(tmpdir(), 'studio-gzip-auth-gate-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const stateRoot = path.join(root, 'state')
  const store = await AccountStore.open(stateRoot, async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const adminUser = await store.create(rootAuth, { username: 'mgr', display_name: '主管', password: 'mgr-password-12345', role: 'admin' })
  const empA = await store.create(rootAuth, { username: 'empa', display_name: '甲员工', password: 'empa-password-12345', role: 'employee' })
  const empB = await store.create(rootAuth, { username: 'empb', display_name: '乙员工', password: 'empb-password-12345', role: 'employee' })
  const mgrAct = await store.generateActivationCode(rootAuth)
  const mgrLogin = await store.login('mgr', 'mgr-password-12345', mgrAct.code)
  const mgrAuth = { ...store.authenticate(mgrLogin.token), token: mgrLogin.token }

  for (const emp of [empA, empB]) {
    const home = path.join(stateRoot, 'studio-workers', emp.profile)
    await mkdir(home, { recursive: true })
    await writeFile(path.join(home, 'state.db'), 'sqlite-placeholder')
  }

  const service = {
    workerPool: {
      workers: new Map(),
      homeFor(emp) { return path.join(stateRoot, 'studio-workers', emp.profile) }
    },
    async fetchCore(route, query) {
      if (route === '/api/studio/worker-sessions') {
        return Response.json({ sessions: [{ id: `s-${query.worker_profile}`, title: '保密大纲'.repeat(200), started_at: 10, message_count: 5 }] })
      }
      return Response.json({
        session_id: query.session_id,
        messages: [{ role: 'assistant', content: '保密章节正文'.repeat(300) }],
        truncated: false,
        revision: 'rev-1'
      })
    },
    presentation: { async messagesAs(_viewer, _source, messages) { return messages } }
  }
  const access = await EmployeeAccess.open(stateRoot, store, service)
  const assignA = await access.add(mgrAuth, empA.id)
  await access.add(mgrAuth, empB.id)

  // 1) 单会话正文在 Gzip 等待期间撤销查看授权：不得设置 200 头或发送任何正文，必须抛出 403。
  let releaseMsgCompress
  const msgCompressStarted = new Promise(resolve => { releaseMsgCompress = resolve })
  let unblockMsgCompress
  const msgGate = new Promise(resolve => { unblockMsgCompress = resolve })
  const msgRes = {
    statusCode: 0,
    headers: {},
    ended: false,
    body: null,
    setHeader(k, v) { this.headers[k.toLowerCase()] = v },
    end(chunk) { this.ended = true; this.body = chunk ?? null }
  }
  const msgPromise = access.handle(
    { method: 'GET', headers: { 'accept-encoding': 'gzip' } },
    msgRes,
    new URL(`http://localhost/studio/employee-conversations/${empA.id}/sessions/s-1/messages`),
    mgrAuth,
    null,
    service,
    {
      compressImpl: async buf => {
        releaseMsgCompress()
        await msgGate
        return buf
      }
    }
  )
  await msgCompressStarted
  await access.remove(mgrAuth, assignA.id)
  unblockMsgCompress()
  await assert.rejects(msgPromise, err => err?.status === 403)
  assert.equal(msgRes.statusCode, 0, '授权撤销后不得写入 200 状态码')
  assert.equal(msgRes.ended, false, '授权撤销后不得发出已压缩响应体')

  // 2) 会话列表在 Gzip 等待期间撤销其中一个员工授权：最终提交列表自动剔除已撤销员工。
  const assignA2 = await access.add(mgrAuth, empA.id)
  let releaseListCompress
  const listStarted = new Promise(resolve => { releaseListCompress = resolve })
  let unblockListCompress
  const listGate = new Promise(resolve => { unblockListCompress = resolve })
  const listRes = {
    statusCode: 0,
    headers: {},
    body: null,
    setHeader(k, v) { this.headers[k.toLowerCase()] = v },
    end(chunk) { this.body = chunk ?? null }
  }
  const listPromise = access.handle(
    { method: 'GET', headers: { 'accept-encoding': 'gzip' } },
    listRes,
    new URL('http://localhost/studio/employee-conversations'),
    mgrAuth,
    null,
    service,
    {
      compressImpl: async buf => {
        releaseListCompress()
        await listGate
        return buf
      }
    }
  )
  await listStarted
  await access.remove(mgrAuth, assignA2.id)
  unblockListCompress()
  await listPromise
  assert.equal(listRes.statusCode, 200)
  const finalPayload = JSON.parse(String(listRes.body))
  assert.deepEqual(finalPayload.groups.map(g => g.employeeId), [empB.id], '在途撤销的员工不得出现在最终列表响应中')

  // 3) 在 Gzip 等待期间退出登录：必须拒绝并抛出 401。
  let releaseLogoutCompress
  const logoutStarted = new Promise(resolve => { releaseLogoutCompress = resolve })
  let unblockLogoutCompress
  const logoutGate = new Promise(resolve => { unblockLogoutCompress = resolve })
  const logoutRes = {
    statusCode: 0,
    headers: {},
    ended: false,
    setHeader(k, v) { this.headers[k.toLowerCase()] = v },
    end() { this.ended = true }
  }
  const logoutPromise = access.handle(
    { method: 'GET', headers: { 'accept-encoding': 'gzip' } },
    logoutRes,
    new URL(`http://localhost/studio/employee-conversations/${empB.id}/sessions/s-2/messages`),
    mgrAuth,
    null,
    service,
    {
      compressImpl: async buf => {
        releaseLogoutCompress()
        await logoutGate
        return buf
      }
    }
  )
  await logoutStarted
  await store.logout(mgrLogin.token)
  unblockLogoutCompress()
  await assert.rejects(logoutPromise, err => err?.status === 401)
  assert.equal(logoutRes.statusCode, 0)
  assert.equal(logoutRes.ended, false)
})

test('离线与在线员工查看未读落盘回执时保留未确认或明确失败状态，绝不伪造成功；投影保留回执完整度契约', async t => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), 'studio-spillover-parity-')))
  t.after(() => rm(root, { recursive: true, force: true }))
  const empHome = path.join(root, 'emp')
  await mkdir(path.join(empHome, 'cache', 'spillover'), { recursive: true })

  let sleeping = false
  let downloadReads = 0
  const spilloverPayloads = new Map([
    [`${empHome}/cache/spillover/call_fail.txt`, JSON.stringify({ ok: false, error: '结构校验未通过' })],
    [`${empHome}/cache/spillover/call_block.txt`, JSON.stringify({ ok: false, blocked_reason: 'missing_outline', required_user_action: '请先确认分集大纲。' })],
    [`${empHome}/cache/spillover/call_doc.txt`, JSON.stringify({
      ok: true,
      saved: true,
      document_id: 'd1',
      project: { id: 'agent-documents', title: '茶道', agent_id: 'novel-1-2', stage: 'skill', artifacts: [{ id: 'd1', name: '第1章', content: '茶香袅袅。' }], exports: [] }
    })]
  ])

  const backend = {
    homeFor: () => empHome,
    repoRoot: root,
    runtimeOwners: new Map([['rt-1', 'emp-1']]),
    runtimeStates: new Map(),
    catalogs: new Map(),
    isSleepingEmployee: () => sleeping,
    async file(_u, p) { return p },
    async fetch(_route, _u, query) {
      downloadReads++
      const body = spilloverPayloads.get(query.path)
      if (!body) return new Response('not found', { status: 404 })
      return new Response(body, { status: 200, headers: { 'content-length': String(Buffer.byteLength(body)) } })
    }
  }
  backend.files = new FileHandles(backend)
  const presentation = new StudioPresentation(backend)
  const admin = { id: 'admin-1', role: 'admin', profile: 'jubao-drama' }
  const emp = { id: 'emp-1', role: 'employee', profile: 'studio-emp1' }

  const makeSpill = (name, preview = '{ "partial": true }') =>
    `<persisted-output>\nFull output saved to: ${empHome}/cache/spillover/${name}\nPreview:\n${preview}\n</persisted-output>`

  // 在线路径：正常读取落盘全文，恢复失败、阻断与稿件证据；缺失文件返回 null（未确认），不伪造成功。
  const onlineRows = await presentation.messagesAs(admin, emp, [
    { role: 'tool', tool_call_id: 'c1', name: 'drama_submit', content: makeSpill('call_fail.txt') },
    { role: 'tool', tool_call_id: 'c2', name: 'drama_submit', content: makeSpill('call_block.txt') },
    { role: 'tool', tool_call_id: 'c3', name: 'drama_agent_document', content: makeSpill('call_doc.txt') },
    { role: 'tool', tool_call_id: 'c4', name: 'drama_submit', content: makeSpill('call_pruned.txt') }
  ])
  assert.equal(downloadReads, 4)
  assert.equal(onlineRows[0].content.ok, false)
  assert.equal(onlineRows[1].content.ok, false)
  assert.equal(onlineRows[1].content.blocked_reason, 'missing_outline')
  assert.equal(onlineRows[2].content.ok, true)
  assert.equal(onlineRows[2].content.project.artifacts[0].id, 'd1')
  assert.equal(onlineRows[3].content, null, '缺失落盘全文时须返回 null 未确认状态')
  assert.equal(onlineRows[3].content_omitted, true)

  // 离线休眠直接传入未解析占位时：零次容器读取，无状态预览返回 null 未确认，明确错误预览保留失败。
  sleeping = true
  downloadReads = 0
  const sleepingRows = await presentation.messagesAs(admin, emp, [
    { role: 'tool', tool_call_id: 's1', name: 'drama_submit', content: makeSpill('call_doc.txt', '{ "data": "..." }') },
    { role: 'tool', tool_call_id: 's2', name: 'drama_submit', content: makeSpill('call_block.txt', '{"ok": false, "blocked_reason": "missing_outline", "required_user_action": "请先确认分集大纲。"}') }
  ])
  assert.equal(downloadReads, 0, '休眠员工只读查看不得唤醒容器拉取文件')
  assert.equal(sleepingRows[0].content, null, '未读取落盘全文时绝不能伪造 { ok: true }')
  assert.equal(sleepingRows[0].content_omitted, true)
  assert.equal(sleepingRows[1].content.ok, false)
  assert.equal(sleepingRows[1].content.blocked_reason, 'missing_outline')

  // 边缘 session.resume 投影：过滤 system 行导致 message_count(2) > messages.length(1) 时，tool_results_complete 仍为 true。
  const resumeEnvelope = await presentation.rpc(
    emp,
    { method: 'session.resume', params: { session_id: 'stored-1' } },
    {
      jsonrpc: '2.0',
      id: 'r1',
      result: {
        session_id: 'rt-1',
        stored_session_id: 'stored-1',
        message_count: 2,
        messages_omitted: false,
        tool_results_complete: true,
        messages: [
          { role: 'system', text: '内部指令' },
          { role: 'user', text: '写第一集大纲' }
        ],
        info: { model: 'm1', provider: 'p1' },
        open_requests: []
      }
    },
    () => null
  )
  assert.equal(resumeEnvelope.result.message_count, 2)
  assert.equal(resumeEnvelope.result.messages.length, 1)
  assert.equal(resumeEnvelope.result.tool_results_complete, true)
})

test('真实 WebSocket 桥接同时通过预算内完整回执与超预算裁剪回执恢复帧，不触发 32MB 断连', async t => {
  const { WebSocket, WebSocketServer } = await import('ws')
  const { createSocketBridge } = await import('../socket.mjs')

  const root = await mkdtemp(path.join(tmpdir(), 'studio-ws-budget-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const store = await AccountStore.open(path.join(root, 'state'), async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const emp = await store.create(rootAuth, { username: 'wsemp', display_name: '桥接编剧', password: 'wsemp-password-12345', role: 'employee' })
  const empAct = await store.generateActivationCode(rootAuth)
  const empLogin = await store.login('wsemp', 'wsemp-password-12345', empAct.code)

  const upstreamWss = new WebSocketServer({ port: 0, maxPayload: 32_000_000 })
  await once(upstreamWss, 'listening')
  t.after(async () => {
    for (const ws of upstreamWss.clients) ws.terminate()
    await new Promise(resolve => upstreamWss.close(resolve))
  })
  const upstreamPort = upstreamWss.address().port

  upstreamWss.on('connection', ws => {
    ws.on('message', raw => {
      const req = JSON.parse(String(raw).trim())
      if (req.method === 'session.resume') {
        assert.equal(req.params.include_tool_results, true)
        assert.equal(req.params.inline_images, false)
        if (req.params.session_id === 'sess-19mb-visible') {
          const block = 'A'.repeat(4_800_000)
          ws.send(JSON.stringify({
            jsonrpc: '2.0',
            id: req.id,
            result: {
              session_id: 'rt-19mb',
              stored_session_id: 'sess-19mb-visible',
              message_count: 4,
              messages_omitted: false,
              tool_results_complete: true,
              messages: [
                { role: 'user', text: block },
                { role: 'assistant', text: block },
                { role: 'user', text: block },
                { role: 'assistant', text: block }
              ],
              info: { model: 'm1', provider: 'p1' },
              open_requests: []
            }
          }) + '\n')
          return
        }
        const overBudget = req.params.session_id === 'sess-over-budget'
        const toolRows = Array.from({ length: 40 }, (_, i) => (
          overBudget && i < 30
            ? { role: 'tool', tool_call_id: `tc-${i}`, name: 'drama_submit', content_omitted: true }
            : { role: 'tool', tool_call_id: `tc-${i}`, name: 'drama_submit', content: JSON.stringify({ ok: true, summary: '阶'.repeat(800) }) }
        ))
        ws.send(JSON.stringify({
          jsonrpc: '2.0',
          id: req.id,
          result: {
            session_id: `rt-${req.params.session_id}`,
            stored_session_id: req.params.session_id,
            message_count: toolRows.length + 1,
            messages_omitted: false,
            tool_results_complete: !overBudget,
            messages: [{ role: 'user', text: '测试恢复' }, ...toolRows],
            info: { model: 'm1', provider: 'p1' },
            open_requests: []
          }
        }) + '\n')
      }
    })
  })

  const backend = new StudioBackend({
    backend: `http://127.0.0.1:${upstreamPort}`,
    backendToken: 'tok',
    repoRoot: root,
    hermesHome: path.join(root, 'state')
  })
  backend.ownsFreshSession = () => true

  const httpServer = createServer()
  httpServer.listen(0, '127.0.0.1')
  await once(httpServer, 'listening')
  const edgePort = httpServer.address().port
  const originPolicy = createOriginPolicy(`http://127.0.0.1:${edgePort}`)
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

  let client = null
  t.after(async () => {
    client?.terminate()
    await bridge.close()
    await new Promise(resolve => httpServer.close(resolve))
  })

  client = new WebSocket(`ws://127.0.0.1:${edgePort}/api/ws`, {
    headers: {
      Origin: `http://127.0.0.1:${edgePort}`,
      Cookie: `sess=${empLogin.token}`
    },
    perMessageDeflate: true
  })
  await once(client, 'open')

  const callResume = (id, sessionId) => new Promise((resolve, reject) => {
    const onMessage = data => {
      const frame = JSON.parse(String(data))
      if (frame.id === id) {
        client.off('message', onMessage)
        resolve(frame)
      }
    }
    client.on('message', onMessage)
    client.once('error', reject)
    client.send(JSON.stringify({ jsonrpc: '2.0', id, method: 'session.resume', params: { profile: emp.profile, session_id: sessionId } }))
  })

  const within = await callResume('call-within', 'sess-within-budget')
  assert.equal(within.result.tool_results_complete, true)
  assert.equal(within.result.messages.filter(m => m.role === 'tool').every(m => m.content?.ok === true), true)

  const over = await callResume('call-over', 'sess-over-budget')
  assert.equal(over.result.tool_results_complete, false)
  assert.equal(over.result.messages.find(m => m.tool_call_id === 'tc-0').content, null)
  assert.equal(over.result.messages.find(m => m.tool_call_id === 'tc-39').content?.ok, true)

  const visible19mb = await callResume('call-19mb', 'sess-19mb-visible')
  assert.equal(visible19mb.result.messages_omitted, false)
  assert.equal(visible19mb.result.messages.length, 4)
  assert.equal(visible19mb.result.messages[3].text.length, 4_800_000)
})

test('会话列表连续两次异步复核撤销不同员工时最终响应严格为空，且并发流式落盘读取按分块实时扣减 16MiB 预算', async t => {
  const root = await realpath(await mkdtemp(path.join(tmpdir(), 'studio-double-revoke-')))
  t.after(() => rm(root, { recursive: true, force: true }))
  const stateRoot = path.join(root, 'state')
  const store = await AccountStore.open(stateRoot, async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const mgr = await store.create(rootAuth, { username: 'mgr2', display_name: '主管二', password: 'mgr2-password-12345', role: 'admin' })
  const empA = await store.create(rootAuth, { username: 'emp_a2', display_name: '甲', password: 'ea-password-12345', role: 'employee' })
  const empB = await store.create(rootAuth, { username: 'emp_b2', display_name: '乙', password: 'eb-password-12345', role: 'employee' })
  const act = await store.generateActivationCode(rootAuth)
  const mgrLogin = await store.login('mgr2', 'mgr2-password-12345', act.code)
  const mgrAuth = { ...store.authenticate(mgrLogin.token), token: mgrLogin.token }

  for (const emp of [empA, empB]) {
    const home = path.join(stateRoot, 'studio-workers', emp.profile)
    await mkdir(home, { recursive: true })
    await writeFile(path.join(home, 'state.db'), 'sqlite-placeholder')
  }

  const service = {
    workerPool: {
      workers: new Map(),
      homeFor(emp) { return path.join(stateRoot, 'studio-workers', emp.profile) }
    },
    async fetchCore(_route, query) {
      return Response.json({ sessions: [{ id: `s-${query.worker_profile}`, title: '长标题'.repeat(300), started_at: 1, message_count: 2 }] })
    },
    presentation: { async messagesAs(_v, _s, m) { return m } }
  }
  const access = await EmployeeAccess.open(stateRoot, store, service)
  const assignA = await access.add(mgrAuth, empA.id)
  const assignB = await access.add(mgrAuth, empB.id)

  // 第 1 次压缩期间撤销甲，触发重筛进入第 2 次压缩，第 2 次压缩期间再撤销乙：最终提交必须为 groups: []。
  let compressPass = 0
  const listRes = {
    statusCode: 0,
    headers: {},
    body: null,
    setHeader(k, v) { this.headers[k.toLowerCase()] = v },
    end(chunk) { this.body = chunk ?? null }
  }
  await access.handle(
    { method: 'GET', headers: { 'accept-encoding': 'gzip' } },
    listRes,
    new URL('http://localhost/studio/employee-conversations'),
    mgrAuth,
    null,
    service,
    {
      compressImpl: async buf => {
        compressPass++
        if (compressPass === 1) await access.remove(mgrAuth, assignA.id)
        else if (compressPass === 2) await access.remove(mgrAuth, assignB.id)
        return buf
      }
    }
  )
  assert.equal(listRes.statusCode, 200)
  const committed = JSON.parse(String(listRes.body))
  assert.deepEqual(committed.groups, [], '第二次复核期间撤销的乙员工绝不能残留在最终响应中')

  // 并发 8 路各 3MiB 无 Content-Length 的流式回执读取（单流 <= 4MiB 单文件上限，总计 24MiB > 16MiB 批次预算）：
  // 按 256KiB 分块实时扣减后超额流被中途拦截并取消，总拉取字节远低于 24MiB。
  let totalDeliveredBytes = 0
  const chunkBuf = Buffer.alloc(256 * 1024, 0x61) // 256 KiB ASCII 'a'
  const streamBackend = {
    homeFor: () => root,
    repoRoot: root,
    isSleepingEmployee: () => false,
    async file(_u, p) { return p },
    async fetch() {
      let sent = 0
      const stream = new ReadableStream({
        async pull(controller) {
          await new Promise(resolve => setTimeout(resolve, 2))
          if (sent >= 12) {
            controller.close()
            return
          }
          sent++
          totalDeliveredBytes += chunkBuf.byteLength
          controller.enqueue(chunkBuf)
        }
      })
      return new Response(stream, { status: 200 })
    }
  }
  streamBackend.files = new FileHandles(streamBackend)
  const pres = new StudioPresentation(streamBackend)
  const streamRows = await pres.messagesAs(
    { id: 'adm', role: 'admin', profile: 'jubao-drama' },
    empA,
    [0, 1, 2, 3, 4, 5, 6, 7].map(i => ({
      role: 'tool',
      tool_call_id: `st-${i}`,
      name: 'drama_submit',
      content: `<persisted-output>\nFull output saved to: ${root}/cache/spillover/call_${i}.txt\nPreview:\n{"partial":1}\n</persisted-output>`
    }))
  )
  assert.ok(streamRows.some(r => r.content === null), '八路各 3MiB 并发流超过 16MiB 总预算时必须按分块拦截超额流')
  assert.ok(totalDeliveredBytes <= 19 * 1024 * 1024, `并发流实际拉取字节必须在中途被拦截取消而非读满 24MiB：${totalDeliveredBytes}`)
})
