import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { WebSocket, WebSocketServer } from 'ws'
import { createStudioEdge } from '../index.mjs'
import { fixtureActivationCode } from './account-fixtures.mjs'

const rawCatalog = { model: 'gpt-6.1-sol', provider: 'private-vendor', providers: [{
  slug: 'private-vendor', aliases: ['custom:private-vendor'], name: '供应商真实名称', authenticated: true,
  models: ['gpt-6.1-sol', 'gemini-pro-agent', 'gemini-3.1-pro-low', 'grok-4.7', 'new-private-model'],
  image_models: ['doubao-seedream-5-5-261028', 'wan2.7-image'], image_model: 'doubao-seedream-5-5-261028',
  capabilities: { 'gpt-6.1-sol': { reasoning: true, supported_efforts: ['low', 'high'] } }
}] }

async function fixture(t) {
  const directory = await mkdtemp(path.join(tmpdir(), 'studio-display-names-')), calls = [], imageSelections = []
  let runtimeEpoch = 0
  const native = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost')
    res.setHeader('Content-Type', 'application/json')
    if (url.pathname === '/api/studio/model-endpoints') return res.end(JSON.stringify({ endpoints: [{ id: 'private-vendor', name: '供应商真实名称', is_current: true, models: rawCatalog.providers[0].models, image_models: rawCatalog.providers[0].image_models }, { id: 'a', name: '短名称接入', models: ['a'] }, { id: 'paused-vendor', name: '已停用接入', enabled: false, models: ['gpt-6.1-sol', 'paused-only-model'] }] }))
    if (url.pathname === '/api/studio/image-selection') {
      const chunks = []; for await (const chunk of req) chunks.push(chunk)
      imageSelections.push(JSON.parse(Buffer.concat(chunks).toString()))
      return res.end('{"ok":true}')
    }
    res.end('{}')
  })
  const wss = new WebSocketServer({ server: native })
  wss.on('connection', socket => socket.on('message', raw => {
    const call = JSON.parse(raw); calls.push(call)
    if (call.method === 'gateway.ping') return socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, error: { code: 503, message: '模型 new-private-model 暂不可用，请稍后重试。' } }))
    let result = {}
    if (call.method === 'model.options') {
      result = structuredClone(rawCatalog)
      if (call.params.profile !== 'jubao-drama') { result.provider = 'studio-inference'; result.providers[0].slug = 'studio-inference'; result.providers[0].aliases = ['custom:studio-inference'] }
    }
    if (call.method === 'session.create') result = { session_id: 'live-' + call.params.profile + '-' + runtimeEpoch, stored_session_id: 'stored', messages: [], info: { model: call.params.model || 'gpt-6.1-sol', provider: call.params.provider || 'private-vendor' } }
    if (call.method === 'session.resume') result = { session_id: 'live-' + call.params.profile + '-' + runtimeEpoch, stored_session_id: 'stored', messages: [], info: { model: call.params.session_id === 'stored-current' ? 'gpt-6.1-sol' : 'gemini-3.1-pro-low', provider: 'custom:studio-inference' } }
    if (call.method === 'config.set') {
      const [model, , provider] = call.params.value.split(' ')
      result = { key: 'model', value: model, scope: 'session', info: { model, provider } }
    }
    if (call.method === 'subagent.list') result = { subagents: [{ agent_id: 'child', status: 'running', model: 'gpt-6.1-sol' }], delegations: [] }
    if (call.method === 'prompt.submit') {
      result = { accepted: true }
      if (call.params.text === '模型身份探测') {
        for (const text of ['使用 new-private-', 'model 完成。 A rainy day.']) socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'message.delta', session_id: call.params.session_id, payload: { text } } }))
        socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'error', session_id: call.params.session_id, payload: { message: '模型 new-private-model 暂不可用，请稍后重试。' } } }))
        socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'message.complete', session_id: call.params.session_id, payload: { text: '使用 new-private-model 完成。 A rainy day.', error: '模型 new-private-model 暂不可用，请稍后重试。' } } }))
      }
    }
    socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }))
  }))
  native.listen(0, '127.0.0.1'); await once(native, 'listening')
  const options = { backend: `http://127.0.0.1:${native.address().port}`, backendToken: 'fixture-only', repoRoot: directory, dataDir: directory, provisionProfile: async () => ({}) }
  let edge = await createStudioEdge(options)
  await edge.seedRoot('fixture-root-password')
  let middleware
  const web = createServer((req, res) => middleware(req, res, () => res.end()))
  const install = () => edge.install({ middlewares: { use(fn) { middleware = fn } }, httpServer: web })
  install(); web.listen(0, '127.0.0.1'); await once(web, 'listening')
  const origin = `http://127.0.0.1:${web.address().port}`
  const request = async (route, actor, body) => {
    const response = await fetch(origin + route, { method: body === undefined ? 'GET' : 'POST', headers: { origin, ...(actor ? { cookie: actor.cookie, 'x-studio-csrf': actor.csrf } : {}), ...(body === undefined ? {} : { 'content-type': 'application/json' }) }, body: body === undefined ? undefined : JSON.stringify(body) })
    return { status: response.status, data: await response.json(), cookie: response.headers.get('set-cookie')?.split(';')[0] }
  }
  const login = async username => {
    const response = await request('/studio/auth/login', null, { username, password: 'fixture-root-password', activation_code: await fixtureActivationCode(edge.store, username, 'fixture-root-password') })
    assert.equal(response.status, 200)
    return { ...response, csrf: response.data.csrfToken }
  }
  const sockets = []
  const connect = async actor => {
    const socket = new WebSocket(origin.replace('http:', 'ws:') + '/api/ws', { headers: { origin, cookie: actor.cookie } })
    sockets.push(socket); await once(socket, 'open')
    let sequence = 0
    const frames = []
    socket.on('message', raw => frames.push(JSON.parse(raw)))
    const rpc = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++sequence, timer = setTimeout(() => { socket.off('message', on); reject(new Error('验收超时')) }, 5000)
      const on = raw => { const frame = JSON.parse(raw); if (frame.id === id) { clearTimeout(timer); socket.off('message', on); resolve(frame) } }
      socket.on('message', on); socket.send(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
    })
    rpc.frames = frames
    return rpc
  }
  const restart = async () => { await edge.close(); runtimeEpoch++; edge = await createStudioEdge(options); install() }
  t.after(async () => { for (const socket of sockets) socket.terminate(); await edge.close(); for (const peer of wss.clients) peer.terminate(); await new Promise(resolve => wss.close(resolve)); await Promise.all([new Promise(resolve => native.close(resolve)), new Promise(resolve => web.close(resolve))]); await rm(directory, { recursive: true, force: true }) })
  return { request, login, connect, calls, imageSelections, restart, directory }
}

test('模型名称仅 root 可修改，新增模型自动纳入并在重启后保留名称，非法保存不覆盖旧值', async t => {
  const f = await fixture(t), root = await f.login('root')
  const initial = await f.request('/studio/admin/model-names', root)
  assert.equal(initial.status, 200)
  assert.ok(Array.isArray(initial.data.targets))
  assert.ok(initial.data.targets.some(row => row.models.includes('new-private-model')))
  assert.ok(initial.data.models.every(row => row.id && row.provider === 'private-vendor' || row.provider === ''))
  const models = initial.data.models.map(row => row.model === 'gpt-6.1-sol' ? { ...row, display_name: '  团队精品模型  ' } : row)
  for (const role of ['admin', 'employee']) {
    assert.equal((await f.request('/studio/admin/users', root, { username: role, display_name: role, password: 'fixture-root-password', role })).status, 201)
    const actor = await f.login(role)
    for (const body of [undefined, { models }]) assert.equal((await f.request('/studio/admin/model-names', actor, body)).status, 403)
  }
  assert.equal((await f.request('/studio/admin/model-names', { ...root, csrf: '' }, { models })).status, 403)
  assert.equal((await f.request('/studio/admin/model-names', root, { models })).status, 200)
  const changed = patch => models.map((row, index) => index === 0 ? { ...row, ...patch } : row)
  for (const bad of [{ models, extra: true }, ...[{ display_name: '  ' }, { display_name: 'a\nb' }, { provider: 'missing-provider' }, { model: 'missing-model' }].map(patch => ({ models: changed(patch) })), { models: [models[0], models[0], ...models.slice(2)] }]) assert.equal((await f.request('/studio/admin/model-names', root, bad)).status, 400)
  await f.restart()
  const restored = await f.request('/studio/admin/model-names', root)
  assert.equal(restored.status, 200)
  assert.equal(restored.data.models.find(row => row.model === 'gpt-6.1-sol').display_name, '团队精品模型')
  assert.ok((await readFile(path.join(f.directory, 'model-display-names.json'), 'utf8')).includes('团队精品模型'))
  assert.equal(f.calls.length, 0)
})

test('停用的接入不进入可选目录，也不让同名模型变成多接入；可见入口绑定停用接入时拒绝保存', async t => {
  const f = await fixture(t), root = await f.login('root')
  const initial = await f.request('/studio/admin/model-names', root)
  assert.equal(initial.status, 200)
  assert.equal(initial.data.targets.some(row => row.provider === 'paused-vendor'), false)
  assert.deepEqual(initial.data.disabled_targets, [{ provider: 'paused-vendor', provider_name: '已停用接入' }])
  assert.equal(initial.data.models.find(row => row.model === 'gpt-6.1-sol').provider, 'private-vendor')
  const bound = initial.data.models.map(row => row.model === 'gpt-6.1-sol' ? { ...row, provider: 'paused-vendor', model: 'paused-only-model' } : row)
  const rejected = await f.request('/studio/admin/model-names', root, { models: bound })
  assert.equal(rejected.status, 400)
  assert.match(rejected.data.error, /已停用/)
  assert.deepEqual((await f.request('/studio/admin/model-names', root)).data.models, initial.data.models)
})

test('管理员和员工只得到公开模型标识，文字和生图选择可还原真实路由，隐藏旧会话继续保留显示名', async t => {
  const f = await fixture(t)
  let root = await f.login('root')
  for (const role of ['admin', 'employee']) {
    assert.equal((await f.request('/studio/admin/users', root, { username: role, display_name: role, password: 'fixture-root-password', role })).status, 201)
    const settings = (await f.request('/studio/admin/model-names', root)).data.models
    assert.equal((await f.request('/studio/admin/model-names', root, { models: settings.map(row => row.id === 'brand-text-3' ? { ...row, model: 'gpt-6.1-sol' } : row) })).status, 200)
    const rpc = await f.connect(await f.login(role))
    const catalog = (await rpc('model.options')).result
    assert.ok(!JSON.stringify(catalog).includes('gpt-6.1-sol'))
    assert.ok(!JSON.stringify(catalog).includes('private-vendor'))
    const provider = catalog.providers[0]
    const model = Object.keys(provider.display_names).find(id => provider.display_names[id] === '巨豹测试版 V2.1')
    assert.ok(model)
    assert.ok(!provider.models.some(id => provider.display_names[id] === '巨豹创作模型'))
    assert.equal(provider.display_names[catalog.model], '巨豹满血版 V1.1')
    const created = (await rpc('session.create', { model, provider: provider.slug, reasoning_effort: 'high' })).result
    assert.equal(created.info.model, model)
    assert.equal(created.info.model_display_name, provider.display_names[model])
    assert.deepEqual(f.calls.at(-1).params.model, 'gpt-6.1-sol')
    const switched = await rpc('config.set', { session_id: created.session_id, key: 'model', scope: 'session', value: { model, provider: provider.slug } })
    assert.equal(switched.result.value, model)
    assert.equal(switched.result.info.provider, provider.slug)
    assert.match(f.calls.at(-1).params.value, /^gpt-6\.1-sol --provider studio-inference --session$/)
    const image = provider.image_models[0]
    assert.equal((await rpc('prompt.submit', { session_id: created.session_id, text: '准备图片', image_model: image, image_provider: provider.slug })).result.accepted, true)
    assert.deepEqual(f.imageSelections.at(-1), { session_id: created.session_id, model: 'doubao-seedream-5-5-261028', provider: 'studio-inference' })
    assert.equal((await rpc('session.create', { model: 'gpt-6.1-sol', provider: 'private-vendor' })).error.code, 403)
    assert.equal((await rpc('session.create', { model: 'unknown-brand', provider: provider.slug })).error.code, 403)
    const resumed = (await rpc('session.resume', { session_id: 'stored' })).result
    assert.ok(!resumed.info.model.includes('gemini'))
    assert.ok(resumed.info.model_display_name && !resumed.info.model_display_name.includes('gemini'))
    const subagents = (await rpc('subagent.list', { session_id: resumed.session_id })).result
    assert.equal(subagents.subagents[0].model, model)
    await rpc('session.create', { model, provider: provider.slug })
    const changed = settings.map(row => row.id === model ? { ...row, model: 'new-private-model' } : row)
    assert.equal((await f.request('/studio/admin/model-names', root, { models: changed })).status, 200)
    const updated = (await rpc('model.options')).result
    assert.ok(updated.providers[0].models.includes(model))
    assert.equal(updated.providers[0].display_names[model], provider.display_names[model])
    const existing = (await rpc('session.resume', { session_id: 'stored-current' })).result
    assert.equal(existing.info.model, model)
    assert.equal(existing.info.model_display_name, provider.display_names[model])
    assert.equal(existing.info.model_capabilities.model, model)
    assert.deepEqual(existing.info.model_capabilities.capabilities.supported_efforts, ['low', 'high'])
    assert.deepEqual(updated.providers[0].capabilities[model].supported_efforts, [])
    await rpc('session.create', { model, provider: provider.slug })
    assert.equal(f.calls.at(-1).params.model, 'new-private-model')
    assert.equal(f.calls.at(-1).params.provider, 'studio-inference')
    await rpc('prompt.submit', { session_id: existing.session_id, text: '模型身份探测' })
    const deltas = rpc.frames.filter(frame => frame.params?.type === 'message.delta').map(frame => frame.params.payload.text).join('')
    assert.equal(deltas, '使用 当前模型 完成。 A rainy day.')
    const error = await rpc('gateway.ping')
    assert.equal(error.error.message, '模型 当前模型 暂不可用，请稍后重试。')
    assert.ok(!JSON.stringify(rpc.frames).includes('new-private-model'))
    const duplicate = changed.map(row => row.id === 'brand-text-5' ? { ...row, provider: 'private-vendor', model: 'gpt-6.1-sol' } : row)
    assert.equal((await f.request('/studio/admin/model-names', root, { models: duplicate })).status, 200)
    await rpc('model.options')
    await rpc('session.create', { model: 'brand-text-5', provider: provider.slug })
    await f.restart()
    root = await f.login('root')
    const reopened = await f.connect(await f.login(role))
    await reopened('model.options')
    const recovered = (await reopened('session.resume', { session_id: 'stored-current' })).result
    assert.equal(recovered.info.model, 'brand-text-5')
    assert.equal(recovered.info.model_display_name, duplicate.find(row => row.id === 'brand-text-5').display_name)
  }
})

test('applyOfficialImageChannelBindings 按追加→改绑→选择性清理三阶段零空窗切换，保留独立生图入口并确保双角色默认回退 V1.0', async t => {
  const { createHash } = await import('node:crypto')
  const { writeFile } = await import('node:fs/promises')
  const { ModelDisplayNames } = await import('../model-display-names.mjs')
  const { createInferenceBroker } = await import('../inference-broker.mjs')
  const { applyOfficialImageChannelBindings } = await import('../official-image-channels.mjs')

  const dir = await mkdtemp(path.join(tmpdir(), 'studio-official-image-bind-'))
  t.after(async () => { await rm(dir, { recursive: true, force: true }) })

  // 模拟两家官方接入在改绑前已各自挂有旧生图模型、百炼为默认文字主接入（is_current=true），且存在第 3 个独立海报接入与独立品牌槽位 brand-image-3
  const endpoints = [
    {
      id: 'studio-bailian',
      name: '阿里百炼官方',
      base_url: 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
      api_mode: 'chat_completions',
      model: 'qwen3.8-flash',
      models: ['qwen3.8-flash'],
      image_model: 'old-bailian-img',
      image_models: ['old-bailian-img'],
      is_current: true,
      enabled: true,
      has_api_key: true,
    },
    {
      id: 'doubao-ark',
      name: '豆包火山官方',
      base_url: 'https://ark.cn-beijing.volces.com/api/v3',
      api_mode: 'chat_completions',
      model: 'doubao-seed-2-1-pro-260915',
      models: ['doubao-seed-2-1-pro-260915'],
      image_model: 'old-ark-img',
      image_models: ['old-ark-img'],
      is_current: false,
      enabled: true,
      has_api_key: true,
    },
    {
      id: 'studio-new-gpt',
      name: '旧中转GPT',
      base_url: 'https://codex2api.xlbby.com/v1',
      api_mode: 'responses',
      model: 'gpt-6.1-sol',
      models: ['gpt-6.1-sol'],
      image_model: 'gpt-image-2.6',
      image_models: ['gpt-image-2.6'],
      is_current: false,
      enabled: true,
      has_api_key: true,
    },
    {
      id: 'studio-custom-poster',
      name: '独立海报专用接入',
      base_url: 'https://poster.example.com/v1',
      api_mode: 'chat_completions',
      model: 'poster-chat-1',
      models: ['poster-chat-1'],
      image_model: 'poster-pro-v1',
      image_models: ['poster-pro-v1', 'gemini-3.1-flash-image'],
      is_current: false,
      enabled: true,
      has_api_key: true,
    },
  ]

  await writeFile(path.join(dir, 'model-display-names.json'), JSON.stringify({
    version: 1,
    secret: 'a'.repeat(64),
    models: [
      { id: 'brand-text-1', kind: 'text', model: 'qwen3.8-flash', provider: 'studio-bailian', display_name: '巨豹满血版 V1.1', visible: true },
      { id: 'brand-image-1', kind: 'image', model: 'old-ark-img', provider: 'doubao-ark', display_name: '巨豹生图 V1.0', visible: true },
      { id: 'brand-image-2', kind: 'image', model: 'old-bailian-img', provider: 'studio-bailian', display_name: '巨豹生图 V2.0', visible: true },
      { id: 'brand-image-3', kind: 'image', model: 'poster-pro-v1', provider: 'studio-custom-poster', display_name: '巨豹海报专版', visible: true },
    ],
  }), { mode: 0o600 })

  const sha = text => createHash('sha256').update(text).digest('hex')
  const workerProviderName = ep => ep.is_current
    ? 'studio-inference'
    : 'studio-model-' + sha('provider-' + sha(ep.id).slice(0, 24)).slice(0, 16)

  const listEndpoints = async () => ({ endpoints: structuredClone(endpoints) })
  const modelNames = await ModelDisplayNames.open(dir, async () => (await listEndpoints()).endpoints)
  t.after(async () => { await modelNames.close() })

  const readCatalogForRole = async actor => ({
    model: 'qwen3.8-flash',
    provider: actor.role === 'super_admin' ? 'studio-bailian' : workerProviderName(endpoints[0]),
    providers: endpoints.map(ep => {
      const slug = actor.role === 'super_admin' ? ep.id : workerProviderName(ep)
      return {
        slug,
        aliases: ['custom:' + slug],
        name: ep.name,
        authenticated: true,
        models: [...ep.models],
        image_models: [...ep.image_models],
        image_model: ep.image_model,
      }
    }),
  })

  const observedSnapshots = []
  const assertNoSlotEverVanishes = async stepLabel => {
    await modelNames.refreshTargets({ force: true })
    for (const role of ['super_admin', 'employee']) {
      const actor = { id: `watch-${role}`, role, profile: role === 'super_admin' ? 'jubao-drama' : 'studio-watch000000000000000' }
      const pub = await modelNames.catalog(actor, await readCatalogForRole(actor))
      const slots = pub.providers[0].image_models
      observedSnapshots.push({ stepLabel, role, slots })
      assert.deepEqual(slots, ['brand-image-1', 'brand-image-2', 'brand-image-3'], `${stepLabel} (${role}) 出现生图槽位短暂丢失: ${JSON.stringify(slots)}`)
    }
  }

  let lastNonEmptyDefaultEndpoint = ''
  const saveEndpoint = async body => {
    const row = endpoints.find(item => item.id === body.id)
    assert.ok(row)
    row.image_model = body.image_model
    row.image_models = [...body.image_models]
    if (row.image_model) lastNonEmptyDefaultEndpoint = row.id
    await assertNoSlotEverVanishes(`saveEndpoint:${body.id}`)
    return { ok: true, endpoints: structuredClone(endpoints) }
  }

  const receipt = await applyOfficialImageChannelBindings({
    listEndpoints,
    saveEndpoint,
    listBrandSlots: async () => modelNames.list(),
    saveBrandSlots: async payload => {
      await modelNames.exclusive(() => modelNames.save(payload))
      await assertNoSlotEverVanishes('saveBrandSlots')
      return modelNames.list()
    },
    verifyRoleRouting: async (role, expected) => {
      const actor = { id: `verify-${role}`, role, profile: role === 'super_admin' ? 'jubao-drama' : 'studio-verify00000000000000' }
      const nativeCatalog = await readCatalogForRole(actor)
      const publicCatalog = await modelNames.catalog(actor, nativeCatalog)
      const serialized = JSON.stringify(publicCatalog)
      assert.equal(serialized.includes(expected.expectedV1Model), false)
      assert.equal(serialized.includes(expected.expectedV2Model), false)
      assert.equal(serialized.includes(expected.arkEndpointId), false)
      assert.equal(serialized.includes(expected.bailianEndpointId), false)
      const pubProvider = publicCatalog.providers[0]
      assert.deepEqual(pubProvider.image_models, ['brand-image-1', 'brand-image-2', 'brand-image-3'])
      const sel1 = modelNames.selection(actor, nativeCatalog, 'image', { model: 'brand-image-1', provider: 'jubao-models' })
      const sel2 = modelNames.selection(actor, nativeCatalog, 'image', { model: 'brand-image-2', provider: 'jubao-models' })
      const sel3 = modelNames.selection(actor, nativeCatalog, 'image', { model: 'brand-image-3', provider: 'jubao-models' })
      return {
        visible_image_slots: pubProvider.image_models,
        resolved_v1: { model: sel1.model, worker_provider_kind: sel1.provider.startsWith('studio-model-') || sel1.provider === 'studio-inference' ? 'isolated_worker_route' : 'operator_direct_route' },
        resolved_v2: { model: sel2.model, worker_provider_kind: sel2.provider.startsWith('studio-model-') || sel2.provider === 'studio-inference' ? 'isolated_worker_route' : 'operator_direct_route' },
        resolved_v3: { model: sel3.model },
      }
    },
  })

  assert.equal(receipt.ok, true)
  assert.ok(observedSnapshots.length >= 10)
  // 退役旧生图模型（old-ark-img / old-bailian-img / gpt-image-2.6 / gemini-3.1-flash-image）均已清除，独立海报模型完整保留
  assert.equal(endpoints.find(e => e.id === 'studio-new-gpt').image_model, '')
  assert.deepEqual(endpoints.find(e => e.id === 'studio-new-gpt').image_models, [])
  assert.deepEqual(endpoints.find(e => e.id === 'doubao-ark').image_models, ['doubao-seedream-5-5-261028'])
  assert.equal(endpoints.find(e => e.id === 'doubao-ark').image_model, 'doubao-seedream-5-5-261028')
  assert.deepEqual(endpoints.find(e => e.id === 'studio-bailian').image_models, ['wan2.7-image'])
  assert.equal(endpoints.find(e => e.id === 'studio-bailian').image_model, '')
  assert.deepEqual(endpoints.find(e => e.id === 'studio-custom-poster').image_models, ['poster-pro-v1'])
  assert.equal(endpoints.find(e => e.id === 'studio-custom-poster').image_model, 'poster-pro-v1')
  // 运营 profile 最后一次非空 image_model 写入必为 doubao-ark（保证 image_gen.openai 默认落 V1.0）
  assert.equal(lastNonEmptyDefaultEndpoint, 'doubao-ark')
  assert.equal(receipt.role_verification.super_admin.resolved_v1.model, 'doubao-seedream-5-5-261028')
  assert.equal(receipt.role_verification.super_admin.resolved_v2.model, 'wan2.7-image')
  assert.equal(receipt.role_verification.super_admin.resolved_v3.model, 'poster-pro-v1')
  assert.equal(receipt.role_verification.employee.resolved_v1.model, 'doubao-seedream-5-5-261028')
  assert.equal(receipt.role_verification.employee.resolved_v2.model, 'wan2.7-image')
  assert.equal(receipt.role_verification.employee.resolved_v3.model, 'poster-pro-v1')

  // 验证 createInferenceBroker 在 primary（百炼）image_model='' 且 image_models=['wan2.7-image'] 时仍向员工 scope 导出 image_models 且不抢占默认 image_model
  const primaryEp = endpoints[0]
  const broker = await createInferenceBroker({
    baseUrl: primaryEp.base_url,
    apiKey: 'sk-test-primary',
    models: primaryEp.models,
    defaultModel: primaryEp.model,
    apiMode: primaryEp.api_mode,
    imageModels: primaryEp.image_models,
    imageModel: primaryEp.image_model,
    providers: endpoints.slice(1).filter(e => e.id !== 'studio-custom-poster').map(ep => ({
      id: 'provider-' + sha(ep.id).slice(0, 24),
      name: ep.name,
      baseUrl: ep.base_url,
      apiKey: 'sk-test-' + ep.id,
      models: ep.models,
      defaultModel: ep.model,
      apiMode: ep.api_mode,
      imageModels: ep.image_models,
      imageModel: ep.image_model,
    })),
  })
  t.after(async () => { await broker.close() })
  const empScope = broker.scope('studio-emp00000000000000000')
  assert.deepEqual(empScope.image_models, ['wan2.7-image'])
  assert.equal(empScope.image_model, undefined)
  const arkInScope = empScope.providers.find(p => p.image_model === 'doubao-seedream-5-5-261028')
  assert.ok(arkInScope)
  assert.deepEqual(arkInScope.image_models, ['doubao-seedream-5-5-261028'])
})

test('runRebindCli 校验员工角色、支持已登录公司员工会话 Cookie 并通过真实 prompt.submit 验证双槽落盘与 V1.0 默认回退', async t => {
  const { createHash } = await import('node:crypto')
  const { mkdir, readFile, unlink, writeFile } = await import('node:fs/promises')
  const { runRebindCli } = await import('../../scripts/rebind-official-image-channels.mjs')
  const sha = text => createHash('sha256').update(text).digest('hex')
  const workerProviderId = id => 'studio-model-' + sha('provider-' + sha(id).slice(0, 24)).slice(0, 16)

  const directory = await mkdtemp(path.join(tmpdir(), 'studio-rebind-cli-e2e-'))
  const hermesHome = path.join(directory, 'state')
  await mkdir(path.join(hermesHome, 'profiles', 'jubao-drama'), { recursive: true })

  const endpoints = [
    { id: 'studio-bailian', name: '阿里百炼', base_url: 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1', api_mode: 'chat_completions', model: 'qwen3.8-flash', models: ['qwen3.8-flash'], image_model: '', image_models: [], is_current: true, enabled: true, has_api_key: true },
    { id: 'doubao-ark', name: '火山方舟', base_url: 'https://ark.cn-beijing.volces.com/api/v3', api_mode: 'chat_completions', model: 'doubao-seed-2-1-pro', models: ['doubao-seed-2-1-pro'], image_model: '', image_models: [], is_current: false, enabled: true, has_api_key: true },
    { id: 'studio-old-gpt', name: '旧中转', base_url: 'https://codex2api.xlbby.com/v1', api_mode: 'responses', model: 'gpt-6.1-sol', models: ['gpt-6.1-sol'], image_model: 'gpt-image-2.6', image_models: ['gpt-image-2.6'], is_current: false, enabled: true, has_api_key: true },
  ]
  let currentDefaultImage = { provider: 'studio-old-gpt', model: 'gpt-image-2.6' }

  const writeAllConfigs = async empProfile => {
    const adminEndpointsJson = Object.fromEntries(endpoints.map(ep => [ep.id, { model: ep.image_model, models: ep.image_models }]))
    await writeFile(
      path.join(hermesHome, 'profiles', 'jubao-drama', 'config.yaml'),
      '# profile yaml\n' + JSON.stringify({ image_gen: { provider: 'openai', openai: currentDefaultImage, studio_endpoints: adminEndpointsJson } }) + '\n',
      { mode: 0o600 }
    )
    if (empProfile) {
      const empDir = path.join(hermesHome, 'studio-workers', empProfile)
      await mkdir(empDir, { recursive: true })
      const empEndpointsJson = {}
      let empDefault = { provider: '', model: '' }
      for (const ep of endpoints) {
        const slug = ep.is_current ? 'studio-inference' : workerProviderId(ep.id)
        empEndpointsJson[slug] = { model: ep.image_model, models: ep.image_models }
        if (!empDefault.model && ep.image_model) {
          empDefault = { provider: slug, model: ep.image_model }
        }
      }
      await writeFile(
        path.join(empDir, 'config.yaml'),
        '# worker yaml\n' + JSON.stringify({ image_gen: { provider: 'openai', openai: empDefault, studio_endpoints: empEndpointsJson } }) + '\n',
        { mode: 0o600 }
      )
    }
  }
  let empProfileName = ''

  const native = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://localhost')
    res.setHeader('Content-Type', 'application/json')
    if (url.pathname === '/api/studio/model-endpoints' && req.method === 'GET') {
      return res.end(JSON.stringify({ endpoints }))
    }
    if (url.pathname === '/api/studio/model-endpoints' && req.method === 'POST') {
      const chunks = []; for await (const c of req) chunks.push(c)
      const body = JSON.parse(Buffer.concat(chunks).toString())
      const row = endpoints.find(e => e.id === body.id)
      row.image_model = body.image_model || ''
      row.image_models = body.image_models || []
      if (row.image_model) currentDefaultImage = { provider: row.id, model: row.image_model }
      await writeAllConfigs(empProfileName)
      return res.end(JSON.stringify({ ok: true, id: row.id, endpoints }))
    }
    if (url.pathname === '/api/studio/image-selection' && req.method === 'POST') {
      const chunks = []; for await (const c of req) chunks.push(c)
      const body = JSON.parse(Buffer.concat(chunks).toString())
      const profile = url.searchParams.get('profile')
      const baseHome = profile === 'jubao-drama'
        ? path.join(hermesHome, 'profiles', 'jubao-drama')
        : path.join(hermesHome, 'studio-workers', profile)
      const selDir = path.join(baseHome, '.studio-image-selections')
      await mkdir(selDir, { recursive: true })
      const selFile = path.join(selDir, sha(body.session_id) + '.json')
      if (!body.model) {
        await unlink(selFile).catch(() => {})
      } else {
        await writeFile(selFile, JSON.stringify({ provider: String(body.provider || '').replace(/^custom:/, ''), model: body.model }), { mode: 0o600 })
      }
      return res.end('{"ok":true}')
    }
    res.end('{}')
  })

  const wss = new WebSocketServer({ server: native })
  wss.on('connection', socket => {
    socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready' } }))
    socket.on('message', raw => {
      const call = JSON.parse(raw)
      if (call.method === 'model.options') {
        const isSuper = call.params.profile === 'jubao-drama'
        const result = {
          model: 'qwen3.8-flash',
          provider: isSuper ? 'studio-bailian' : 'studio-inference',
          providers: endpoints.map(ep => {
            const slug = isSuper ? ep.id : (ep.is_current ? 'studio-inference' : workerProviderId(ep.id))
            return { slug, aliases: ['custom:' + slug], name: ep.name, authenticated: true, models: ep.models, image_models: ep.image_models, image_model: ep.image_model }
          }),
        }
        socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }))
        return
      }
      if (call.method === 'session.create') {
        const sid = 'sid-' + call.params.profile + '-' + call.id
        const result = { session_id: sid, stored_session_id: sid, messages: [], info: { model: call.params.model || 'qwen3.8-flash', provider: call.params.provider || 'studio-bailian' } }
        socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }))
        return
      }
      if (call.method === 'prompt.submit') {
        const sid = call.params.session_id
        socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { accepted: true } }))
        setImmediate(() => {
          socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { session_id: sid, type: 'message.start', payload: {} } }))
          socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { session_id: sid, type: 'message.complete', payload: { status: 'complete', text: '收到' } } }))
        })
        return
      }
      socket.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: { ok: true } }))
    })
  })

  native.listen(0, '127.0.0.1'); await once(native, 'listening')
  const edge = await createStudioEdge({
    backend: `http://127.0.0.1:${native.address().port}`,
    backendToken: 'fixture-only',
    repoRoot: directory,
    hermesHome,
    dataDir: directory,
    provisionProfile: async profile => {
      empProfileName = profile
      await writeAllConfigs(profile)
      return {}
    },
  })
  await edge.seedRoot('fixture-root-password')
  let middleware
  const web = createServer((req, res) => middleware(req, res, () => res.end()))
  edge.install({ middlewares: { use(fn) { middleware = fn } }, httpServer: web })
  web.listen(0, '127.0.0.1'); await once(web, 'listening')
  const origin = `http://127.0.0.1:${web.address().port}`
  t.after(async () => {
    await edge.close()
    for (const p of wss.clients) p.terminate()
    await new Promise(r => wss.close(r))
    await Promise.all([new Promise(r => native.close(r)), new Promise(r => web.close(r))])
    await rm(directory, { recursive: true, force: true })
  })

  const httpReq = async (route, actor, body) => {
    const res = await fetch(origin + route, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { origin, ...(actor ? { cookie: actor.cookie, 'x-studio-csrf': actor.csrf } : {}), ...(body === undefined ? {} : { 'content-type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    return { status: res.status, data: await res.json(), cookie: res.headers.get('set-cookie')?.split(';')[0] }
  }

  const rootActCode = await fixtureActivationCode(edge.store, 'root', 'fixture-root-password')
  const rootLogin = await httpReq('/studio/auth/login', null, { username: 'root', password: 'fixture-root-password', activation_code: rootActCode })
  assert.equal(rootLogin.status, 200)
  const rootActor = { cookie: rootLogin.cookie, csrf: rootLogin.data.csrfToken }

  assert.equal((await httpReq('/studio/admin/users', rootActor, { username: 'emp1', display_name: '公司员工1', password: 'fixture-emp-password', role: 'employee' })).status, 201)
  const initBrands = (await httpReq('/studio/admin/model-names', rootActor)).data.models.map(row => {
    if (row.id === 'brand-text-1') return { ...row, provider: 'studio-bailian', model: 'qwen3.8-flash', visible: true }
    if (row.kind === 'text') return { ...row, provider: 'studio-old-gpt', model: 'gpt-6.1-sol', visible: false }
    return { ...row, provider: 'studio-old-gpt', model: 'gpt-image-2.6', visible: true }
  })
  assert.equal((await httpReq('/studio/admin/model-names', rootActor, { models: initBrands })).status, 200)
  await httpReq('/studio/auth/logout', rootActor, {})

  const adminCredPath = path.join(directory, 'admin.cred.json')
  const empCookiePath = path.join(directory, 'emp.cookie.json')
  const receiptPath = path.join(directory, 'receipt.json')
  await writeFile(adminCredPath, JSON.stringify({ username: 'root', password: 'fixture-root-password' }), { mode: 0o600 })

  // 1) 错误地把管理员账号传给 --employee-cred 时，必须严格拒绝，防止失真双角色回执
  await assert.rejects(
    runRebindCli(['node', 'rebind-official-image-channels.mjs', '--origin', origin, '--admin-cred', adminCredPath, '--employee-cred', adminCredPath, '--hermes-home', hermesHome]),
    /真实员工角色账号/
  )

  // 2) 模拟公司 SSO 员工已登录会话 Cookie（JSON 是合法 YAML，可用 python3 yaml.safe_load 读取 config.yaml）
  const empActCode = await fixtureActivationCode(edge.store, 'emp1', 'fixture-root-password')
  const empLogin = await httpReq('/studio/auth/login', null, { username: 'emp1', password: 'fixture-emp-password', activation_code: empActCode })
  assert.equal(empLogin.status, 200)
  empProfileName = empLogin.data.user.profile
  await writeAllConfigs(empProfileName)
  await writeFile(empCookiePath, JSON.stringify({ cookie: empLogin.cookie }), { mode: 0o600 })

  // 使用携带 PyYAML 的本机测试 Python
  const receipt = await runRebindCli([
    'node', 'rebind-official-image-channels.mjs',
    '--origin', origin,
    '--admin-cred', adminCredPath,
    '--employee-cred', empCookiePath,
    '--hermes-home', hermesHome,
    '--output', receiptPath,
  ])

  assert.equal(receipt.ok, true)
  assert.equal(receipt.role_verification.super_admin.role, 'super_admin')
  assert.equal(receipt.role_verification.employee.role, 'employee')
  assert.equal(receipt.role_verification.employee.auth_mode, 'existing_cookie')
  assert.equal(receipt.role_verification.super_admin.persisted_v1_verified.model, 'doubao-seedream-5-5-261028')
  assert.equal(receipt.role_verification.super_admin.persisted_v2_verified.model, 'wan2.7-image')
  assert.equal(receipt.role_verification.super_admin.default_v1_fallback_verified.fallback_model, 'doubao-seedream-5-5-261028')
  assert.equal(receipt.role_verification.employee.persisted_v1_verified.model, 'doubao-seedream-5-5-261028')
  assert.equal(receipt.role_verification.employee.persisted_v2_verified.model, 'wan2.7-image')
  assert.equal(receipt.role_verification.employee.default_v1_fallback_verified.fallback_model, 'doubao-seedream-5-5-261028')

  // 核实外部传入的已登录公司员工 Cookie 未被登出撤销，且落盘回执不含任何密钥或密码
  const stillAlive = await fetch(origin + '/studio/bootstrap', { headers: { origin, cookie: empLogin.cookie } })
  assert.equal(stillAlive.status, 200)
  const savedReceiptText = await readFile(receiptPath, 'utf8')
  assert.equal(savedReceiptText.includes('fixture-root-password'), false)
  assert.equal(savedReceiptText.includes('fixture-emp-password'), false)
  assert.equal(savedReceiptText.includes(empLogin.cookie), false)
})
