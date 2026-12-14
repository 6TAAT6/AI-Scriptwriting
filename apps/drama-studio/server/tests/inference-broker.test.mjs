import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer, request as httpRequest } from 'node:http'
import { EventEmitter, once } from 'node:events'
import { mkdtemp, rm, stat } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { createInferenceBroker } from '../inference-broker.mjs'

const CANARY = 'fixture-upstream-private-85632'
async function fixture(t, models = ['model-a', 'model-b']) {
  const received = [], releases = [], heldEvents = new EventEmitter()
  const upstream = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks).toString() || '{}')
    received.push({ url: req.url, headers: req.headers, body })
    if (req.url === '/v1/images/generations') { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify({ data: [{ b64_json: 'aW1hZ2U=' }] })); return }
    if (body.metadata?.test === 'redirect') { res.writeHead(307, { location: 'http://127.0.0.1:1/' + CANARY }); return res.end(CANARY) }
    if (body.metadata?.test === 'error') { res.writeHead(500, { 'x-private-key': CANARY, 'content-type': 'application/json' }); return res.end(JSON.stringify({ error: { message: CANARY } })) }
    if (body.metadata?.test === 'rate-limit') { res.writeHead(429, { 'retry-after': '30' }); return res.end(CANARY) }
    if (body.metadata?.test === 'in-flight-budget' || body.metadata?.test === 'no-credits') {
      res.writeHead(402, { 'content-type': 'application/json' })
      return res.end(JSON.stringify({ error: body.metadata.test === 'no-credits'
        ? { message: 'Insufficient credits. ' + CANARY, code: 402 }
        : { message: 'This request would exceed your available credits given your current in-flight requests. ' + CANARY, code: 402,
            metadata: { reason: 'in_flight_budget_exhausted', headers: { 'Retry-After': '45' } } } }))
    }
    if (body.metadata?.test === 'json-error') { res.setHeader('content-type', 'application/json'); return res.end(JSON.stringify({ error: { message: CANARY } })) }
    if (body.metadata?.test === 'hold') await new Promise(resolve => { releases.push(resolve); heldEvents.emit('held') })
    if (body.stream) {
      res.writeHead(200, { 'content-type': 'text/event-stream', 'x-private-key': CANARY })
      res.write(': private-debug=' + CANARY + '\r\n')
      res.write('data: {"choices":[{"delta":{"content":"正常"}}]}\r')
      await new Promise(resolve => setImmediate(resolve))
      res.write('\n\r\n')
      if (body.metadata?.test === 'stream-error') { res.write('event: error\ndata: {"error":{"message":"' + CANARY + '"}}\n\n') }
      else { res.write('data: {"choices":[{"delta":{"content":"回复"}}]}\n\n') }
      if (body.metadata?.test === 'stream-truncated') return res.end()
      if (body.metadata?.test === 'responses-completed') return res.end('event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed"}}\n\n')
      if (body.metadata?.test === 'chat-completed') return res.end('data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
      return res.end('data: [DONE]\n\n')
    }
    res.writeHead(200, { 'content-type': 'application/json', 'x-private-key': CANARY })
    res.end(JSON.stringify({ id: 'fixture', model: body.model, choices: [{ message: { content: '正常回复' } }] }))
  })
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening')
  const broker = await createInferenceBroker({ baseUrl: `http://127.0.0.1:${upstream.address().port}/v1`, apiKey: CANARY, models, defaultModel: models[0], apiMode: 'chat_completions' })
  t.after(async () => { for (const release of releases) release(); await broker.close(); await new Promise(resolve => upstream.close(resolve)) })
  const request = async (scope, route = '/chat/completions', body = { model: 'model-a', messages: [{ role: 'user', content: '你好' }] }, headers = {}) => {
    const res = await fetch(scope.base_url + route, { method: body === null ? 'GET' : 'POST', headers: { authorization: 'Bearer ' + scope.token, ...(body === null ? {} : { 'content-type': 'application/json' }), ...headers }, body: body === null ? undefined : JSON.stringify(body), redirect: 'manual' })
    return { status: res.status, headers: res.headers, text: await res.text() }
  }
  const waitHeld = async count => { while (releases.length < count) await once(heldEvents, 'held', { signal: AbortSignal.timeout(5000) }) }
  const startRequest = (scope, route = '/chat/completions', body = { model: 'model-a', messages: [] }) => {
    const ready = Promise.withResolvers(), done = Promise.withResolvers()
    const req = httpRequest(scope.base_url + route, { method: 'POST', headers: {
      authorization: 'Bearer ' + scope.token, 'content-type': 'application/json', expect: '100-continue'
    } }, response => { response.resume(); response.once('end', () => done.resolve(response.statusCode)) })
    req.once('continue', () => { req.end(JSON.stringify(body)); ready.resolve() })
    req.once('error', error => { ready.reject(error); done.reject(error) })
    req.setTimeout(5000, () => req.destroy(new Error('验收请求超时')))
    void ready.promise.catch(() => {}); void done.promise.catch(() => {})
    t.after(async () => { req.destroy(); await Promise.allSettled([ready.promise, done.promise]) })
    req.flushHeaders()
    return { ready: ready.promise, done: done.promise, cancel: () => req.destroy() }
  }
  return { broker, received, releases, request, waitHeld, startRequest, upstreamBase: `http://127.0.0.1:${upstream.address().port}/v1` }
}

test('其他中转的 Gemini 请求保留原始 schema 与消息', async t => {
  const f = await fixture(t, ['gemini-4-hydrogen', 'model-a']), scope = f.broker.scope('schema')
  const schema = { type: 'object', required: ['constraint'], additionalProperties: false, properties: {
    constraint: { type: ['object', 'null'], properties: { minimum: { type: ['integer', 'null'], minimum: 0 } } }
  } }
  const body = { model: 'gemini-4-hydrogen', messages: [{ role: 'user', content: '原文' }],
    response_format: { type: 'json_schema', json_schema: { name: 'requirements', strict: false, schema } } }
  assert.equal((await f.request(scope, '/chat/completions', body)).status, 200)
  assert.deepEqual(f.received[0].body.response_format, body.response_format)
  assert.deepEqual(f.received[0].body.messages, body.messages)
  assert.equal(f.received[0].body.stream, undefined)
})

test('带多张截图的原生视觉请求可通过代理，超出输入总量仍被拒绝', async t => {
  const f = await fixture(t), scope = f.broker.scope('images')
  const url = 'data:image/png;base64,' + 'A'.repeat(9 * 1024 * 1024)
  const content = [{ type: 'text', text: '对照截图找不同' }, { type: 'image_url', image_url: { url } }]
  const response = await f.request(scope, '/chat/completions', { model: 'model-a', messages: [{ role: 'user', content }], stream: true })
  assert.equal(response.status, 200); assert.ok(response.text.includes('[DONE]'))
  assert.deepEqual(f.received[0].body.messages[0].content, content)
  assert.equal((await f.request(scope, '/responses', { model: 'model-a', input: 'A'.repeat(33 * 1024 * 1024) })).status, 413)
  assert.equal(f.received.length, 1)
})

test('推理代理固定上游凭证并保留正常JSON和SSE，每个账号独立授权及撤销', async t => {
  const f = await fixture(t), a = f.broker.scope('alice'), b = f.broker.scope('bravo')
  assert.notEqual(a.token, b.token); assert.notEqual(a.base_url, b.base_url); assert.equal(f.broker.scope('alice').token, a.token)
  const models = await f.request(a, '/models', null)
  assert.equal(models.status, 200); assert.deepEqual(JSON.parse(models.text).data.map(row => row.id), ['model-a', 'model-b']); assert.equal(f.received.length, 0)
  const normal = await f.request(a, '/chat/completions', { model: 'model-b', messages: [{ role: 'user', content: '你好' }], tools: [{ type: 'function', function: { name: 'drama_review', parameters: { type: 'object' } } }] }, { 'x-api-key': 'caller-key', 'x-provider-url': 'https://ignored.invalid' })
  assert.equal(normal.status, 200); assert.equal(JSON.parse(normal.text).choices[0].message.content, '正常回复')
  assert.equal(f.received[0].headers.authorization, 'Bearer ' + CANARY); assert.equal(f.received[0].headers['x-api-key'], undefined); assert.equal(f.received[0].headers['x-provider-url'], undefined)
  assert.equal(normal.headers.get('x-private-key'), null)
  const stream = await f.request(b, '/responses', { model: 'model-a', input: '写作', stream: true, tools: [{ type: 'function', name: 'drama_review', parameters: { type: 'object' } }] })
  assert.equal(stream.status, 200); assert.ok(stream.text.includes('正常') && stream.text.includes('回复') && stream.text.includes('[DONE]'))
  f.broker.revoke('alice')
  assert.equal((await f.request(a)).status, 401); assert.equal((await f.request(b)).status, 200)
  const fresh = f.broker.scope('alice'); assert.notEqual(fresh.token, a.token); assert.equal((await f.request(fresh)).status, 200)
  assert.ok(!JSON.stringify([a, b, fresh]).includes(CANARY))
})

test('无网络容器通过私有 Unix 套接字访问同一账号模型目录，撤销和关闭同时生效', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-ipc-'))
  const unixSocket = path.join(root, 'broker.sock')
  const broker = await createInferenceBroker({ unixSocket, baseUrl: 'http://127.0.0.1:1/v1', apiKey: CANARY,
    models: ['fixture-model'], defaultModel: 'fixture-model', apiMode: 'chat_completions' })
  t.after(async () => { await broker.close(); await rm(root, { recursive: true, force: true }) })
  const a = broker.scope('alice'), b = broker.scope('bravo')
  const request = scope => new Promise((resolve, reject) => {
    const req = httpRequest({ socketPath: unixSocket, path: new URL(scope.base_url).pathname + '/models',
      headers: { authorization: 'Bearer ' + scope.token } }, res => {
      const chunks = []; res.on('data', chunk => chunks.push(chunk)); res.on('end', () => resolve({ status: res.statusCode, text: Buffer.concat(chunks).toString() }))
    }); req.once('error', reject); req.end()
  })
  assert.equal((await request(a)).status, 200)
  assert.equal((await stat(unixSocket)).mode & 0o777, 0o600)
  assert.equal((await request({ ...a, token: b.token })).status, 401)
  broker.revoke('alice')
  assert.equal((await request(a)).status, 401)
  assert.equal((await request(b)).status, 200)
  await broker.close()
  await assert.rejects(request(b))
})

test('推理代理拒绝越权及越界请求，上游异常和SSE错误不会泄露运营凭证', async t => {
  const f = await fixture(t), a = f.broker.scope('alice'), b = f.broker.scope('bravo')
  assert.equal((await f.request({ ...a, token: b.token })).status, 401)
  assert.equal((await f.request({ ...a, token: 'invalid' })).status, 401)
  for (const route of ['/files', '/../../models', '/chat/completions?url=https://evil.invalid']) assert.ok([400, 403, 404].includes((await f.request(a, route)).status))
  const invalid = [
    { model: 'unapproved', messages: [] }, { model: 'model-a', max_tokens: 131073 }, { model: 'model-a', max_output_tokens: -1 },
    { model: 'model-a', base_url: 'https://evil.invalid' }, { model: 'model-a', api_key: 'override' },
    { model: 'model-a', tools: [{ type: 'web_search_preview' }] }, { model: 'model-a', tools: [{ type: 'mcp', server_url: 'https://evil.invalid' }] },
    { model: 'model-a', input: 'x'.repeat(8 * 1024 * 1024) }, { model: 'model-a', store: true },
    { model: 'model-a', previous_response_id: 'foreign-session' }, { model: 'model-a', messages: [{ role: 'user', content: [{ type: 'file', file: { file_id: 'foreign-file' } }] }] }
  ]
  for (const body of invalid) assert.ok([400, 403, 413].includes((await f.request(a, '/chat/completions', body)).status))
  assert.equal(f.received.length, 0)
  for (const name of ['error', 'json-error', 'redirect', 'stream-error']) {
    const result = await f.request(a, '/chat/completions', { model: 'model-a', messages: [], stream: name === 'stream-error', metadata: { test: name } })
    assert.ok(!result.text.includes(CANARY)); assert.equal(result.headers.get('x-private-key'), null); assert.equal(result.headers.get('location'), null)
    assert.ok(result.text.includes('"type":"studio_inference_error"'), '两种传输都必须返回可识别且已脱敏的错误协议')
  }
  const limited = await f.request(a, '/chat/completions', { model: 'model-a', metadata: { test: 'rate-limit' } })
  assert.equal(limited.status, 429)
  assert.equal(limited.headers.get('retry-after'), '30')
  assert.equal(JSON.parse(limited.text).error.code, 'provider_rate_limited')
  assert.ok(!limited.text.includes(CANARY))
  // OpenRouter 进行中请求占满额度：按限流转发并带等待时间，员工进程可重试；余额耗尽仍是不可重试的拒绝。
  const inFlight = await f.request(a, '/chat/completions', { model: 'model-a', metadata: { test: 'in-flight-budget' } })
  assert.equal(inFlight.status, 429)
  assert.equal(inFlight.headers.get('retry-after'), '45')
  assert.equal(JSON.parse(inFlight.text).error.code, 'provider_rate_limited')
  assert.ok(!inFlight.text.includes(CANARY))
  const depleted = await f.request(a, '/chat/completions', { model: 'model-a', metadata: { test: 'no-credits' } })
  assert.equal(depleted.status, 402)
  assert.equal(depleted.headers.get('retry-after'), null)
  assert.equal(JSON.parse(depleted.text).error.code, 'provider_request_rejected')
  const held = Array.from({ length: 10 }, () => f.request(a, '/chat/completions', { model: 'model-a', metadata: { test: 'hold' } }))
  await f.waitHeld(10)
  const queued = f.startRequest(a)
  await queued.ready
  assert.equal((await f.request(b)).status, 200)
  for (const release of f.releases) release()
  assert.ok((await Promise.all(held)).every(result => result.status === 200))
  assert.equal(await queued.done, 200, '第十一条请求等待账号空位后执行，不消耗模型重试次数')
})

test('多模型接入按供应商路由和密钥隔离，新增或轮换凭证不重启代理', async t => {
  const f = await fixture(t), original = f.broker.scope('alice')
  const secondaryRequests = [], liveReleases = []
  let observeLive
  const secondary = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks).toString())
    secondaryRequests.push({ authorization: req.headers.authorization, model: body.model })
    if (body.metadata?.hold) await new Promise(resolve => { liveReleases.push(resolve); observeLive?.() })
    res.setHeader('content-type', 'application/json'); res.end(JSON.stringify({ choices: [{ message: { content: '第二模型' } }] }))
  })
  secondary.listen(0, '127.0.0.1'); await once(secondary, 'listening')
  t.after(() => { for (const release of liveReleases) release(); secondary.closeAllConnections(); return new Promise(resolve => secondary.close(resolve)) })
  const endpoint = { id: 'additional', name: '第二接入', baseUrl: `http://127.0.0.1:${secondary.address().port}/v1`, apiKey: 'second-secret', models: ['model-c'], defaultModel: 'model-c', apiMode: 'responses' }
  f.broker.updateProviders([endpoint])
  const updated = f.broker.scope('alice'), other = f.broker.scope('bravo')
  assert.equal(updated.base_url, original.base_url); assert.equal(updated.token, original.token)
  assert.equal(updated.providers.length, 1)
  const extra = updated.providers[0]
  assert.equal(new URL(extra.base_url).port, new URL(original.base_url).port)
  assert.equal(extra.api_mode, 'responses')
  assert.equal((await f.request(extra, '/responses', { model: 'model-c', input: '写作' })).status, 200)
  assert.equal((await f.request({ ...extra, token: other.token }, '/responses', { model: 'model-c', input: '写作' })).status, 401)
  assert.equal((await f.request(extra, '/responses', { model: 'model-a', input: '写作' })).status, 403)
  assert.deepEqual(secondaryRequests, [{ authorization: 'Bearer second-secret', model: 'model-c' }])
  f.broker.updateProviders([{ ...endpoint, apiKey: 'rotated-secret' }])
  assert.equal((await f.request(extra, '/responses', { model: 'model-c', input: '写作' })).status, 200)
  assert.equal(secondaryRequests[1].authorization, 'Bearer rotated-secret')
  assert.equal((await f.request(original)).status, 200)
  assert.equal(JSON.stringify(updated).includes('second-secret'), false)
  const held = Array.from({ length: 10 }, () => f.request(original, '/chat/completions', { model: 'model-a', metadata: { test: 'hold' } }))
  await f.waitHeld(10)
  const queued = f.startRequest(extra, '/responses', { model: 'model-c', input: '写作' })
  await queued.ready
  for (const release of f.releases) release()
  await Promise.all(held)
  assert.equal(await queued.done, 200)
  const partial = () => {
    const text = JSON.stringify({ model: 'model-c', input: '写作' })
    const done = Promise.withResolvers(), ready = Promise.withResolvers()
    const request = httpRequest(extra.base_url + '/responses', { method: 'POST', headers: {
      authorization: 'Bearer ' + extra.token, 'content-type': 'application/json',
      'content-length': Buffer.byteLength(text), expect: '100-continue'
    } }, response => {
      response.resume(); response.once('end', () => done.resolve(response.statusCode))
    })
    request.once('continue', () => { request.write(text.slice(0, 10)); ready.resolve() })
    request.once('error', error => { ready.reject(error); done.reject(error) })
    request.setTimeout(5000, () => request.destroy(new Error('测试请求未及时结束')))
    // 断言失败也要观察清理阶段的请求拒绝，避免退出测试后产生未处理错误。
    void done.promise.catch(() => {})
    void ready.promise.catch(() => {})
    t.after(async () => { request.destroy(); await Promise.allSettled([done.promise, ready.promise]) })
    request.flushHeaders()
    return { done: done.promise, ready: ready.promise, finish: () => request.end(text.slice(10)) }
  }
  const changes = [[], [{ ...endpoint, apiKey: 'new-secret' }], [{ ...endpoint, models: ['model-d'], defaultModel: 'model-d' }]]
  for (const changed of changes) {
    f.broker.updateProviders([endpoint])
    const uploads = [partial(), partial()]
    // 上传尚未完成时不能占用供应商执行名额，但仍受轮换与撤销约束。
    await Promise.all(uploads.map(upload => upload.ready))
    assert.equal((await f.request(extra, '/responses', { model: 'model-c', input: '屏障' })).status, 200)
    const before = secondaryRequests.length
    f.broker.updateProviders(changed)
    for (const upload of uploads) upload.finish()
    assert.ok((await Promise.all(uploads.map(upload => upload.done))).every(status => status >= 400), '旧配置请求不能在撤销或轮换后继续发送')
    assert.equal(secondaryRequests.length, before, '未上传完的请求不能使用已撤销的接入、模型或密钥')
  }
  for (const changed of [[], [{ ...endpoint, apiKey: 'another-secret' }]]) {
    f.broker.updateProviders([endpoint])
    const entered = new Promise(resolve => { observeLive = resolve })
    const running = f.request(extra, '/responses', { model: 'model-c', input: '写作', metadata: { hold: true } })
    await entered
    f.broker.updateProviders(changed)
    const cancelled = await running
    assert.ok(cancelled.status >= 400); assert.ok(!cancelled.text.includes('second-secret'))
    liveReleases.at(-1)()
  }
})

test('账号队列有上限，等待请求随账号撤销取消，不会在释放槽位后执行', async t => {
  const f = await fixture(t), account = f.broker.scope('alice')
  const running = Array.from({ length: 10 }, () => f.request(account, '/chat/completions', { model: 'model-a', metadata: { test: 'hold' } }))
  void Promise.allSettled(running)
  await f.waitHeld(10)
  const queued = Array.from({ length: 40 }, () => f.startRequest(account))
  const prematurelyFinished = []
  for (const request of queued) void request.done.then(code => prematurelyFinished.push(code), () => {})
  await Promise.all(queued.map(request => request.ready))
  assert.equal((await f.request(account)).status, 429, '满队列才返回过载，不无限积压请求')
  assert.equal(prematurelyFinished.length, 0, '已入队请求应保持等待，不立即被限流拒绝')
  assert.equal(f.received.length, 10)
  f.broker.revoke('alice')
  assert.ok((await Promise.all(queued.map(request => request.done))).every(code => code >= 400))
  for (const release of f.releases) release()
  await Promise.all(running)
  assert.equal(f.received.length, 10, '已撤销的排队请求不能使用旧账号或凭证进入上游')
  const fresh = f.broker.scope('alice')
  assert.equal((await f.request(fresh)).status, 200)
})

test('图片模型走专用接口，账号不能换密钥、请求外部图片或把图片模型当聊天模型', async t => {
  const f = await fixture(t)
  f.broker.updateProviders([], { baseUrl: f.upstreamBase, apiKey: CANARY, models: ['model-a'], defaultModel: 'model-a', apiMode: 'chat_completions', imageModels: ['image-a'], imageModel: 'image-a' })
  // 使用真实受控上游，图片调用与聊天继续共用账号凭证和并发队列。
  const settings = f.received
  const a = f.broker.scope('alice'), b = f.broker.scope('bravo')
  expectImage(a)
  function expectImage(scope) { assert.deepEqual(scope.image_models, ['image-a']); assert.equal(scope.image_model, 'image-a') }
  for (const body of [{ model: 'image-a', prompt: '测试', n: 2 }, { model: 'model-a', prompt: '测试' }, { model: 'image-a', prompt: '测试', image: 'http://private.invalid' }]) {
    assert.ok([400, 403].includes((await f.request(a, '/images/generations', body)).status))
  }
  assert.equal((await f.request({ ...a, token: b.token }, '/images/generations', { model: 'image-a', prompt: '测试' })).status, 401)
  assert.equal((await f.request(a, '/chat/completions', { model: 'image-a', messages: [] })).status, 403)
  assert.equal(settings.length, 0)
  const image = await f.request(a, '/images/generations', { model: 'image-a', prompt: '一座山', n: 1, size: '1024x1024' })
  assert.equal(image.status, 200)
  assert.deepEqual(JSON.parse(image.text).data, [{ b64_json: 'aW1hZ2U=' }])
  assert.equal(f.received[0].headers.authorization, 'Bearer ' + CANARY)
  assert.equal(f.received[0].body.store, undefined)
})

test('上游流缺少完成回执时返回明确错误，两种协议的正常结束仍保留', async t => {
  const f = await fixture(t), scope = f.broker.scope('truncated-stream')
  for (const [route, input, completed] of [
    ['/chat/completions', { messages: [] }, 'chat-completed'],
    ['/responses', { input: '写完本场戏' }, 'responses-completed']
  ]) {
    const truncated = await f.request(scope, route, { model: 'model-a', ...input, stream: true, metadata: { test: 'stream-truncated' } })
    assert.match(truncated.text, /event: error/, '收到部分正文后直接 EOF 不能被当成本轮成功')
    assert.ok(truncated.text.includes('正常') && truncated.text.includes('回复') && truncated.text.indexOf('回复') < truncated.text.indexOf('event: error'), '失败回执须保留之前已收到的正文')
    assert.ok(!truncated.text.includes(CANARY))
    const normal = await f.request(scope, route, { model: 'model-a', ...input, stream: true, metadata: { test: completed } })
    assert.equal(normal.status, 200)
    assert.ok(normal.text.includes('正常') && normal.text.includes('回复'))
    assert.ok(!normal.text.includes('event: error'), '原生完成回执无需额外伪造 [DONE]')
  }
})

test('员工私有通道只转发番茄官方公开书目且不泄露账号凭证', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-fanqie-'))
  const unixSocket = path.join(root, 'broker.sock')
  const broker = await createInferenceBroker({ unixSocket, baseUrl: 'http://127.0.0.1:1/v1', apiKey: CANARY,
    models: ['fixture-model'], defaultModel: 'fixture-model', apiMode: 'chat_completions' })
  t.after(async () => { await broker.close(); await rm(root, { recursive: true, force: true }) })
  const a = broker.scope('fanqie-a'), b = broker.scope('fanqie-b')
  const called = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    called.push([String(url), options])
    if (String(url).endsWith('/page/7676486220452482072'))
      return new Response('', { status: 302, headers: { location: 'http://127.0.0.1:1/' + CANARY } })
    return new Response('<html>公开书目</html>', { headers: { 'content-type': 'text/html', 'set-cookie': CANARY } })
  })
  const call = (route, { token = a.token, method = 'GET', headers = {} } = {}) => new Promise((resolve, reject) => {
    const req = httpRequest({ socketPath: unixSocket, path: new URL(a.base_url).pathname + route,
      method, headers: { authorization: 'Bearer ' + token, ...headers } }, res => {
      const chunks = []; res.on('data', chunk => chunks.push(chunk))
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, text: Buffer.concat(chunks).toString() }))
    }); req.once('error', reject); req.end()
  })
  const endpoint = '/reference/fanqie'
  assert.equal((await call(endpoint + '/rank', { token: b.token })).status, 401)
  assert.equal((await call(endpoint + '/rank', { method: 'POST' })).status, 405)
  assert.equal((await call(endpoint + '/rank', { headers: { origin: 'http://localhost' } })).status, 403)
  assert.equal((await call(endpoint + '/rank?url=https://example.invalid')).status, 404)
  assert.equal((await call(endpoint + '/page/https://example.invalid')).status, 404)
  assert.equal(called.length, 0)
  const rank = await call(endpoint + '/rank/0_2_1139', { headers: { cookie: CANARY, 'x-employee-data': CANARY } })
  assert.equal(rank.status, 200)
  assert.equal(rank.text, '<html>公开书目</html>')
  assert.equal(rank.headers['set-cookie'], undefined)
  assert.equal(called[0][0], 'https://fanqienovel.com/rank/0_2_1139')
  assert.equal(called[0][1].redirect, 'error')
  assert.ok(!JSON.stringify(called[0][1]).includes(CANARY) && !JSON.stringify(called[0][1]).includes(a.token))
  const redirect = await call(endpoint + '/page/7676486220452482072')
  assert.equal(redirect.status, 502)
  assert.ok(!redirect.text.includes(CANARY))
  assert.equal(redirect.headers.location, undefined)
  broker.revoke('fanqie-a')
  assert.equal((await call(endpoint + '/rank')).status, 401)
  assert.equal(called.length, 2)
})

test('上游拒绝结构化格式时按请求实际携带格式精确分类，不误判普通 400 或内容过滤', async t => {
  const { upstreamFailure } = await import('../inference-errors.mjs')
  for (const data of [
    { error: { message: 'Invalid json_schema: additionalProperties is not supported', type: 'invalid_request_error' } },
    { error: { param: 'json_schema', message: 'rejected' } },
    { error: { message: 'Unknown name "additionalProperties" at response_schema' } },
    { error: { message: 'json_object is not supported by this model', type: 'invalid_request_error' } },
    { error: { message: 'JSON mode is not enabled for this model' } },
    { error: { message: "Function calling with a response mime type: 'application/json' is unsupported" } },
    { error: { message: 'compile_grammar_error: grammar token limit exceeded for response_format' } },
    { error: { message: 'Unknown parameter: text.format' } },
    { error: { param: 'guided_grammar', message: 'grammar compilation failed' } },
  ]) {
    const err = upstreamFailure(400, data, { structuredFormat: true })
    assert.equal(err.code, 'provider_response_schema_rejected', JSON.stringify(data))
    assert.equal(err.status, 400)
  }
  // 明确的上下文超限枚举即使同时提及 json_schema，也必须保留 context_length_exceeded，避免重发超长请求。
  assert.equal(
    upstreamFailure(400, {
      error: { code: 'context_length_exceeded', message: 'Invalid request: maximum context length exceeded during json_schema generation' }
    }, { structuredFormat: true }).code,
    'context_length_exceeded'
  )
  // 请求未携带结构化格式时，即使上游错误消息包含 json_schema / json_object，也不能误判为格式拒绝。
  assert.equal(
    upstreamFailure(400, { error: { message: 'Invalid json_schema in prompt example' } }, { structuredFormat: false }).code,
    'provider_request_rejected'
  )
  // 请求虽携带结构化格式，但上游明确指出是其他参数（如 messages.0.content）报错，保持普通请求拒绝。
  assert.equal(
    upstreamFailure(400, { error: { param: 'messages.0.content', message: 'Invalid content mentioning json_schema' } }, { structuredFormat: true }).code,
    'provider_request_rejected'
  )
  // 内容过滤（含嵌套与顶层 ResponseErrorEvent SSE 结构）映射为专门的 provider_content_filtered；明确上下文超限和普通参数错误中出现 content_filter 字段名不得误分。
  assert.equal(
    upstreamFailure(400, { error: { code: 'content_filter', message: 'response_format blocked by safety' } }, { structuredFormat: true }).code,
    'provider_content_filtered'
  )
  assert.equal(
    upstreamFailure(400, { error: { code: 'data_inspection_failed', message: 'Output data may contain inappropriate content. ' + CANARY } }).code,
    'provider_content_filtered'
  )
  assert.equal(
    upstreamFailure(200, { type: 'error', error: { message: 'Output data may contain inappropriate content. ' + CANARY } }).code,
    'provider_content_filtered'
  )
  assert.equal(
    upstreamFailure(200, { type: 'error', code: 'data_inspection_failed', message: 'Output data may contain inappropriate content. ' + CANARY }).code,
    'provider_content_filtered'
  )
  assert.equal(
    upstreamFailure(400, { error: { code: 'context_length_exceeded', message: 'Prompt exceeds maximum tokens (content_filter skipped) ' + CANARY } }).code,
    'context_length_exceeded'
  )
  assert.equal(
    upstreamFailure(400, { error: { code: 'invalid_request_error', param: 'content_filter', message: 'Invalid value for content_filter ' + CANARY } }).code,
    'provider_request_rejected'
  )
  assert.equal(
    upstreamFailure(400, { error: { code: 'invalid_request_error', message: 'Unrecognized request argument supplied: content_filter ' + CANARY } }).code,
    'provider_request_rejected'
  )

  // 真实 HTTP 代理联测：首次带 json_object 被拒返回 provider_response_schema_rejected，员工剥离格式重试即返回裸 JSON。
  const seen = []
  const upstream = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk)
    const body = JSON.parse(Buffer.concat(chunks).toString() || '{}')
    seen.push(body)
    res.setHeader('content-type', 'application/json')
    if (body.metadata?.rejectContentParam) {
      res.writeHead(400)
      return res.end(JSON.stringify({ error: { param: 'messages.0.content', message: 'bad json_schema text ' + CANARY } }))
    }
    if (body.metadata?.reasoningCase === 'unknown_param_with_none') {
      res.writeHead(400)
      return res.end(JSON.stringify({
        error: { code: 'unknown_parameter', param: 'reasoning_effort', message: "Unknown parameter: 'reasoning_effort' " + CANARY }
      }))
    }
    if (body.metadata?.reasoningCase === 'pydantic_422_extra_forbidden') {
      res.writeHead(422)
      return res.end(JSON.stringify({
        detail: [{ loc: ['body', 'reasoning_effort'], msg: 'Extra inputs are not permitted ' + CANARY, type: 'extra_forbidden' }]
      }))
    }
    if (body.metadata?.reasoningCase === 'pydantic_422_disable_rejected') {
      res.writeHead(422)
      return res.end(JSON.stringify({
        detail: [{ loc: ['body', 'reasoning', 'effort'], msg: "Input should be 'low', 'medium' or 'high' " + CANARY, type: 'literal_error', input: 'none' }]
      }))
    }
    if (body.metadata?.reasoningCase === 'pydantic_422_mixed_temperature_extra_and_disable_rejected') {
      res.writeHead(422)
      return res.end(JSON.stringify({
        detail: [
          { loc: ['body', 'temperature'], msg: 'Extra inputs are not permitted ' + CANARY, type: 'extra_forbidden' },
          { loc: ['body', 'reasoning', 'effort'], msg: "Input should be 'low', 'medium' or 'high' " + CANARY, type: 'literal_error', input: 'none' },
        ]
      }))
    }
    if (body.metadata?.reasoningCase === 'enabled_effort_enum_mentions_none') {
      res.writeHead(400)
      return res.end(JSON.stringify({
        error: { param: 'reasoning_effort', code: 'invalid_value', message: "Invalid value: 'xhigh'. Supported values are: 'none', 'low', 'medium', 'high'. " + CANARY }
      }))
    }
    if (body.metadata?.reasoningCase === 'mention_without_reasoning_param') {
      res.writeHead(400)
      return res.end(JSON.stringify({
        error: { message: 'Prompt mentions reasoning_effort unsupported in example ' + CANARY, type: 'invalid_request_error' }
      }))
    }
    if (body.response_format) {
      res.writeHead(400)
      return res.end(JSON.stringify({ error: { message: 'json_object is not supported by this model ' + CANARY, type: 'invalid_request_error' } }))
    }
    res.writeHead(200)
    res.end(JSON.stringify({ id: 'ok-plain', model: body.model, choices: [{ message: { content: '{"operations":[]}' } }] }))
  })
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening')
  const diagnostics = []
  const broker = await createInferenceBroker({
    baseUrl: `http://127.0.0.1:${upstream.address().port}/v1`, apiKey: CANARY,
    models: ['model-a'], defaultModel: 'model-a', apiMode: 'chat_completions',
    onDiagnostic: entry => diagnostics.push(entry),
  })
  t.after(async () => { await broker.close(); await new Promise(resolve => upstream.close(resolve)) })
  const scope = broker.scope('aux-fallback')
  const post = body => fetch(scope.base_url + '/chat/completions', {
    method: 'POST', headers: { authorization: 'Bearer ' + scope.token, 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })

  const first = await post({ model: 'model-a', messages: [{ role: 'user', content: '提取要求' }], response_format: { type: 'json_object' } })
  const firstText = await first.text()
  assert.equal(first.status, 400)
  assert.equal(JSON.parse(firstText).error.code, 'provider_response_schema_rejected')
  assert.ok(!firstText.includes(CANARY))

  const second = await post({ model: 'model-a', messages: [{ role: 'user', content: '提取要求' }] })
  assert.equal(second.status, 200)
  assert.equal(JSON.parse(await second.text()).choices[0].message.content, '{"operations":[]}')
  assert.equal(seen.length, 2)
  assert.deepEqual(seen[0].response_format, { type: 'json_object' })
  assert.equal(seen[1].response_format, undefined)

  const nonFormat400 = await post({
    model: 'model-a', messages: [{ role: 'user', content: '异常参数' }],
    response_format: { type: 'json_object' }, metadata: { rejectContentParam: true },
  })
  assert.equal(nonFormat400.status, 400)
  assert.equal(JSON.parse(await nonFormat400.text()).error.code, 'provider_request_rejected')
  assert.ok(!JSON.stringify(diagnostics).includes(CANARY))

  // 思考参数分类校验：明确拒绝关闭时返回 provider_reasoning_required，未知思考字段（即使携带 none）及 422 extra_forbidden 返回 provider_reasoning_rejected，无思考参数请求保持 provider_request_rejected，且不泄露上游原文。
  assert.equal(
    upstreamFailure(400, {
      error: { param: 'reasoning.effort', message: "Invalid value: 'none'. Supported values are: 'low', 'medium', and 'high'. " + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_required'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { message: 'Reasoning is mandatory for this endpoint and cannot be disabled ' + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_required'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { code: 'unknown_parameter', param: 'reasoning_effort', message: "Unknown parameter: 'reasoning_effort' " + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_rejected'
  )
  assert.equal(
    upstreamFailure(422, {
      detail: [{ loc: ['body', 'reasoning_effort'], msg: 'Extra inputs are not permitted ' + CANARY, type: 'extra_forbidden' }]
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_rejected'
  )
  assert.equal(
    upstreamFailure(422, {
      detail: [{ loc: ['body', 'reasoning', 'effort'], msg: "Input should be 'low', 'medium' or 'high' " + CANARY, type: 'literal_error' }]
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_required'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { message: 'Unknown name "reasoning": Cannot find field. ' + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_reasoning_rejected'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { param: 'reasoning_effort', message: "Unsupported reasoning_effort 'xhigh' " + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: false }).code,
    'provider_reasoning_rejected'
  )
  // 已启用思考档位（如 xhigh）触发枚举拒绝时，即使上游支持的枚举文本包含 none，也不得误判为 provider_reasoning_required。
  assert.equal(
    upstreamFailure(400, {
      error: { param: 'reasoning_effort', code: 'invalid_value', message: "Invalid value: 'xhigh'. Supported values are: 'none', 'low', 'medium', 'high'. " + CANARY }
    }, { reasoningRequested: true, reasoningDisabled: false }).code,
    'provider_reasoning_rejected'
  )
  assert.equal(
    upstreamFailure(422, {
      detail: [{ loc: ['body', 'reasoning', 'effort'], msg: "Input should be 'none', 'low', 'medium' or 'high' " + CANARY, type: 'literal_error', input: 'xhigh' }]
    }, { reasoningRequested: true, reasoningDisabled: false }).code,
    'provider_reasoning_rejected'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { param: 'reasoning_effort', message: "Unsupported reasoning_effort 'none' " + CANARY }
    }, { reasoningRequested: false, reasoningDisabled: false }).code,
    'provider_request_rejected'
  )
  assert.equal(
    upstreamFailure(400, {
      error: { param: 'messages.0.content', message: 'Invalid content mentioning reasoning_effort' }
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_request_rejected'
  )
  assert.equal(
    upstreamFailure(422, {
      detail: [{ loc: ['body', 'messages', 0, 'content'], msg: 'Invalid content mentioning reasoning_effort ' + CANARY, type: 'string_type' }]
    }, { reasoningRequested: true, reasoningDisabled: true }).code,
    'provider_request_rejected'
  )

  // 真实 HTTP 代理入口校验：覆盖 unknown_parameter+none、422 detail[].loc、无思考参数对照及完整脱敏。
  const rUnknownNone = await post({
    model: 'model-a', messages: [{ role: 'user', content: '标题生成' }],
    reasoning_effort: 'none', metadata: { reasoningCase: 'unknown_param_with_none' },
  })
  const rUnknownNoneText = await rUnknownNone.text()
  assert.equal(rUnknownNone.status, 400)
  assert.equal(JSON.parse(rUnknownNoneText).error.code, 'provider_reasoning_rejected')
  assert.ok(!rUnknownNoneText.includes(CANARY))

  const r422Extra = await post({
    model: 'model-a', messages: [{ role: 'user', content: '标题生成' }],
    reasoning_effort: 'none', metadata: { reasoningCase: 'pydantic_422_extra_forbidden' },
  })
  const r422ExtraText = await r422Extra.text()
  assert.equal(r422Extra.status, 422)
  assert.equal(JSON.parse(r422ExtraText).error.code, 'provider_reasoning_rejected')
  assert.ok(!r422ExtraText.includes(CANARY))

  const r422Required = await post({
    model: 'model-a', messages: [{ role: 'user', content: '标题生成' }],
    reasoning: { effort: 'none' }, metadata: { reasoningCase: 'pydantic_422_disable_rejected' },
  })
  const r422RequiredText = await r422Required.text()
  assert.equal(r422Required.status, 422)
  assert.equal(JSON.parse(r422RequiredText).error.code, 'provider_reasoning_required')
  assert.ok(!r422RequiredText.includes(CANARY))

  const r422Mixed = await post({
    model: 'model-a', messages: [{ role: 'user', content: '标题生成' }],
    temperature: 0.2, reasoning: { effort: 'none' },
    metadata: { reasoningCase: 'pydantic_422_mixed_temperature_extra_and_disable_rejected' },
  })
  const r422MixedText = await r422Mixed.text()
  assert.equal(r422Mixed.status, 422)
  assert.equal(JSON.parse(r422MixedText).error.code, 'provider_reasoning_required')
  assert.ok(!r422MixedText.includes(CANARY))

  const rEnabledEnum = await post({
    model: 'model-a', messages: [{ role: 'user', content: '正文生成' }],
    reasoning_effort: 'xhigh', metadata: { reasoningCase: 'enabled_effort_enum_mentions_none' },
  })
  const rEnabledEnumText = await rEnabledEnum.text()
  assert.equal(rEnabledEnum.status, 400)
  assert.equal(JSON.parse(rEnabledEnumText).error.code, 'provider_reasoning_rejected')
  assert.ok(!rEnabledEnumText.includes(CANARY))

  const rNoReasoning = await post({
    model: 'model-a', messages: [{ role: 'user', content: '普通对话' }],
    metadata: { reasoningCase: 'mention_without_reasoning_param' },
  })
  const rNoReasoningText = await rNoReasoning.text()
  assert.equal(rNoReasoning.status, 400)
  assert.equal(JSON.parse(rNoReasoningText).error.code, 'provider_request_rejected')
  assert.ok(!rNoReasoningText.includes(CANARY))
  assert.ok(!JSON.stringify(diagnostics).includes(CANARY))
})
