// 模型配置变更的串行与可达性：真实边缘服务 + 真实 HTTP，原生接入后端用内存夹具。
// 任何合法的启停、编辑接入或品牌改绑组合，完成后员工至少仍有一个可达的文字模型入口。
import { fixtureActivationCode } from './account-fixtures.mjs'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { createStudioEdge } from '../index.mjs'
import { ModelDisplayNames } from '../model-display-names.mjs'
import { authorizeRpc } from '../backend.mjs'

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

async function raceFixture(t, { postDelay = 0, holdPost } = {}) {
  const directory = await mkdtemp(path.join(tmpdir(), 'model-config-'))
  const log = []
  let endpoints = [
    { id: 'base', name: '默认接入', base_url: 'https://base.example/v1', model: 'base-model', models: ['base-model'], has_api_key: true, is_current: true },
    { id: 'east', name: '东', base_url: 'https://east.example/v1', model: 'east-writer', models: ['east-writer'], has_api_key: true },
    { id: 'west', name: '西', base_url: 'https://west.example/v1', model: 'west-writer', models: ['west-writer'], has_api_key: true }
  ]
  const upstream = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost')
    res.setHeader('Content-Type', 'application/json')
    if (url.pathname === '/api/studio/model-endpoints' && req.method === 'GET') { log.push('GET'); return res.end(JSON.stringify({ endpoints })) }
    if (url.pathname === '/api/studio/model-endpoints/enabled' && req.method === 'POST') {
      const chunks = []; for await (const chunk of req) chunks.push(chunk)
      const body = JSON.parse(Buffer.concat(chunks).toString())
      log.push('POST-arrive ' + body.id)
      if (holdPost) await holdPost(body)
      if (postDelay) await sleep(postDelay)
      // Python 端在 _CONFIG_MUTATION_LOCK 内只核对默认接入与压缩接入，不重算品牌可达性。
      endpoints = endpoints.map(row => row.id === body.id ? { ...row, enabled: body.enabled } : row)
      log.push('POST-commit ' + body.id)
      return res.end(JSON.stringify({ ok: true, id: body.id, endpoints }))
    }
    if (url.pathname === '/api/studio/model-endpoints' && req.method === 'POST') {
      const chunks = []; for await (const chunk of req) chunks.push(chunk)
      const body = JSON.parse(Buffer.concat(chunks).toString())
      endpoints = endpoints.map(row => row.id === body.id ? { ...row, model: body.model, models: body.models } : row)
      return res.end(JSON.stringify({ ok: true, id: body.id, endpoints }))
    }
    res.statusCode = 404; res.end('{}')
  })
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening')
  const backend = `http://127.0.0.1:${upstream.address().port}`
  const edge = await createStudioEdge({ backend, dataDir: directory, repoRoot: directory, backendToken: 'fixture-backend-token', provisionProfile: async () => ({}) })
  await edge.seedRoot('fixture-root-password')
  let middleware
  const server = createServer((req, res) => middleware(req, res, () => { res.writeHead(404); res.end() }))
  edge.install({ middlewares: { use(value) { middleware = value } }, httpServer: server })
  server.listen(0, '127.0.0.1'); await once(server, 'listening')
  const origin = `http://127.0.0.1:${server.address().port}`
  const request = async (route, actor, body) => {
    const response = await fetch(origin + route, { method: body === undefined ? 'GET' : 'POST', headers: { origin, ...(actor ? { cookie: actor.cookie, 'x-studio-csrf': actor.csrf } : {}), ...(body === undefined ? {} : { 'content-type': 'application/json' }) }, body: body === undefined ? undefined : JSON.stringify(body) })
    return { status: response.status, data: await response.json(), cookie: response.headers.get('set-cookie')?.split(';')[0] }
  }
  const login = async (username, password) => { const response = await request('/studio/auth/login', null, { username, password, activation_code: await fixtureActivationCode(edge.store, username, 'fixture-root-password') }); return { ...response, csrf: response.data.csrfToken } }
  t.after(async () => { await edge.close(); await Promise.all([new Promise(resolve => server.close(resolve)), new Promise(resolve => upstream.close(resolve))]); await rm(directory, { recursive: true, force: true }) })
  const root = await login('root', 'fixture-root-password')
  // 两个可见文字品牌分别绑 east / west；默认接入 base 上没有可见文字品牌。
  const names = (await request('/studio/admin/model-names', root)).data.models
  const bound = names.map(row => row.id === 'brand-text-1' ? { ...row, provider: 'east', model: 'east-writer' }
    : row.id === 'brand-text-2' ? { ...row, provider: 'west', model: 'west-writer' }
    : row.kind === 'text' ? { ...row, visible: false } : row)
  const saved = await request('/studio/admin/model-names', root, { models: bound })
  assert.equal(saved.status, 200, JSON.stringify(saved.data))
  log.length = 0
  // 员工侧真实效果：用同一份磁盘品牌配置 + 当前启用接入构造员工目录，并走 session.create 授权。
  const employeeView = async () => {
    const names = await ModelDisplayNames.open(directory, async () => structuredClone(endpoints))
    const native = { providers: endpoints.filter(row => row.enabled !== false).map(row => ({ slug: row.id, aliases: [], models: row.models, image_models: [] })) }
    const user = { id: 'u-employee', role: 'employee', profile: 'jubao-drama' }
    const catalog = await names.catalog(user, native)
    const backendStub = { modelNames: names, catalogs: new Map([[user.id, native]]), profile() {}, requireEmployeeChannel() {} }
    let create
    try { await authorizeRpc({ jsonrpc: '2.0', id: 1, method: 'session.create', params: {} }, user, backendStub); create = 'ok' }
    catch (error) { create = `${error.status} ${error.message}` }
    return { textModels: catalog.providers[0].models, defaultModel: catalog.model, sessionCreate: create }
  }
  const reachable = async () => {
    const listed = (await request('/studio/admin/model-names', root)).data
    return listed.models.filter(slot => slot.visible && slot.kind === 'text'
      && listed.targets.some(target => target.provider === slot.provider && target.models.includes(slot.model))).map(slot => slot.id)
  }
  return { request, root, log, reachable, employeeView, endpoints: () => endpoints }
}

test('两个页面同时停用不同接入：只有满足约束的一次生效，另一次得到明确拒绝', async t => {
  let arrivals = 0, release
  const gate = new Promise(resolve => { release = resolve })
  const fallback = setTimeout(() => release(), 300)
  t.after(() => clearTimeout(fallback))
  const f = await raceFixture(t, { holdPost: async () => { if (++arrivals === 2) release(); await gate } })
  const results = await Promise.all([
    f.request('/studio/admin/models/enabled', f.root, { id: 'east', enabled: false }),
    f.request('/studio/admin/models/enabled', f.root, { id: 'west', enabled: false })
  ])
  const summary = { statuses: results.map(r => r.status), messages: results.map(r => r.data.message || r.data.error), log: f.log, reachable: await f.reachable(), employee: await f.employeeView() }
  t.diagnostic(JSON.stringify(summary))
  assert.ok(summary.reachable.length > 0, '并发停用后可达文字品牌为 0')
  assert.deepEqual([...summary.statuses].sort(), [200, 400])
})

test('写配置耗时期间先后发出的两次停用，不论间隔都不会让文字入口归零', async t => {
  const rows = []
  for (const offset of [0, 15, 40]) {
    await t.test(`Δ=${offset}ms`, async t => {
      const f = await raceFixture(t, { postDelay: 20 })
      const first = f.request('/studio/admin/models/enabled', f.root, { id: 'east', enabled: false })
      await sleep(offset)
      const second = f.request('/studio/admin/models/enabled', f.root, { id: 'west', enabled: false })
      const results = await Promise.all([first, second])
      const row = { offset, statuses: results.map(r => r.status), reachable: (await f.reachable()).length }
      rows.push(row)
      t.diagnostic(JSON.stringify(row))
    })
  }
  t.diagnostic(JSON.stringify(rows))
  assert.ok(rows.every(row => row.reachable > 0), '存在时序使可达文字品牌为 0')
})

test('停用接入与品牌改绑交错提交时，按先写入一方的结果重新核对', async t => {
  let toggleArrived, releaseToggle
  const arrived = new Promise(resolve => { toggleArrived = resolve })
  const hold = new Promise(resolve => { releaseToggle = resolve })
  const fallback = setTimeout(() => releaseToggle(), 300)
  t.after(() => clearTimeout(fallback))
  const f = await raceFixture(t, { holdPost: async () => { toggleArrived(); await hold } })
  // 初始：只让 brand-text-1 (east) 可见，brand-text-2 (west) 隐藏。
  const names = (await f.request('/studio/admin/model-names', f.root)).data.models
  const start = names.map(row => row.id === 'brand-text-2' ? { ...row, visible: false } : row)
  assert.equal((await f.request('/studio/admin/model-names', f.root, { models: start })).status, 200)
  const toggle = f.request('/studio/admin/models/enabled', f.root, { id: 'west', enabled: false })
  await Promise.race([arrived, new Promise(resolve => setTimeout(resolve, 300))])
  // 另一标签页把唯一可见文字品牌改绑到 west（此时 west 仍启用）。
  const rebind = start.map(row => row.id === 'brand-text-1' ? { ...row, provider: 'west', model: 'west-writer' } : row)
  const brandSave = f.request('/studio/admin/model-names', f.root, { models: rebind })
  const brandResult = await Promise.race([brandSave, new Promise(resolve => setTimeout(() => resolve({ status: 'pending' }), 300))])
  releaseToggle()
  const toggleResult = await toggle
  const brandFinal = brandResult.status === 'pending' ? await brandSave : brandResult
  const summary = { toggle: [toggleResult.status, toggleResult.data.message || toggleResult.data.error], brand: [brandFinal.status, brandFinal.data.error || 'ok'], reachable: await f.reachable(), employee: await f.employeeView() }
  t.diagnostic(JSON.stringify(summary))
  assert.ok(summary.reachable.length > 0, '停用与改绑交错后可达文字品牌为 0')
})

test('页面状态陈旧时串行停用最后一个可达接入被拦截', async t => {
  const f = await raceFixture(t, { postDelay: 20 })
  const first = await f.request('/studio/admin/models/enabled', f.root, { id: 'east', enabled: false })
  const second = await f.request('/studio/admin/models/enabled', f.root, { id: 'west', enabled: false })
  const summary = { statuses: [first.status, second.status], second: second.data.error, reachable: await f.reachable() }
  t.diagnostic(JSON.stringify(summary))
  assert.equal(second.status, 400)
  assert.ok(summary.reachable.length > 0)
})

test('编辑接入的模型列表不能拿走唯一可见文字入口绑定的模型', async t => {
  const f = await raceFixture(t)
  assert.equal((await f.request('/studio/admin/models/enabled', f.root, { id: 'west', enabled: false })).status, 200)
  const edit = await f.request('/studio/admin/models', f.root, { id: 'east', name: '东', base_url: 'https://east.example/v1', model: 'east-other', models: ['east-other'], api_mode: 'chat_completions' })
  const summary = { edit: [edit.status, edit.data.message || edit.data.error], reachable: await f.reachable(), employee: await f.employeeView() }
  t.diagnostic(JSON.stringify(summary))
  assert.ok(summary.reachable.length > 0, '单次编辑接入后可达文字品牌为 0')
  assert.equal(edit.status, 400)
  assert.ok(summary.employee.textModels.length > 0)
})
