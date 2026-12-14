import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createInferenceBroker } from '../inference-broker.mjs'

const VALID_PNG_B64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
const VALID_PNG_BYTES = Buffer.from(VALID_PNG_B64, 'base64')

test('Gemini 生图使用原生接口且与普通 GPT 的密钥、模型白名单和纯净请求体分开', async t => {
  const calls = []
  const server = createServer(async (req, res) => {
    let text = ''; for await (const chunk of req) text += chunk
    calls.push({ url: req.url, auth: req.headers.authorization, body: JSON.parse(text) })
    res.setHeader('Content-Type', 'application/json')
    res.end(JSON.stringify(req.url.includes('generateContent') ? { candidates: [{ content: { parts: [{ inlineData: { mimeType: 'image/png', data: VALID_PNG_B64 } }] } }] } : { data: [{ b64_json: VALID_PNG_B64 }] }))
  })
  server.listen(0, '127.0.0.1'); await once(server, 'listening')
  const baseUrl = `http://127.0.0.1:${server.address().port}/v1`
  const broker = await createInferenceBroker({ baseUrl, apiKey: 'gpt-fixture-key', models: ['gpt-text'], defaultModel: 'gpt-text', apiMode: 'responses', imageModels: ['gpt-image-2'], imageModel: 'gpt-image-2', providers: [{ id: 'gemini', name: 'Gemini', baseUrl, apiKey: 'gemini-fixture-key', models: ['gemini-text'], defaultModel: 'gemini-text', apiMode: 'chat_completions', imageModels: ['gemini-3.1-flash-image'], imageModel: 'gemini-3.1-flash-image' }] })
  t.after(async () => { await broker.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve)) })
  const scope = broker.scope('alice'), gemini = scope.providers[0]
  const request = (route, model) => fetch(route.base_url + '/images/generations', { method: 'POST', headers: { Authorization: 'Bearer ' + scope.token, 'Content-Type': 'application/json' }, body: JSON.stringify({ model, prompt: '雨夜', size: '1024x1536', n: 1 }) })
  assert.equal((await request(gemini, 'gpt-image-2')).status, 403)
  const image = await request(gemini, 'gemini-3.1-flash-image')
  assert.equal(image.status, 200); assert.equal((await image.json()).data[0].b64_json, VALID_PNG_B64)
  assert.equal((await request(scope, 'gpt-image-2')).status, 200)
  assert.equal(calls[0].url, '/v1beta/models/gemini-3.1-flash-image:generateContent')
  assert.equal(calls[0].auth, 'Bearer gemini-fixture-key'); assert.equal(calls[1].auth, 'Bearer gpt-fixture-key')
  assert.equal(calls[0].body.generationConfig.imageConfig.aspectRatio, '2:3')
  assert.equal(calls[1].url, '/v1/images/generations')
  // 普通 GPT 请求体不得混入火山方舟专属的 response_format 或 watermark 字段
  assert.deepEqual(calls[1].body, { model: 'gpt-image-2', prompt: '雨夜', size: '1024x1536', n: 1 })
  assert.equal('response_format' in calls[1].body, false)
  assert.equal('watermark' in calls[1].body, false)
})

test('Gemini 原生生图路径在各种兼容接入基址上只出现一次 /v1beta，保留代理前缀', async () => {
  const { geminiImageRequest } = await import('../gemini-images.mjs')
  const path = base => geminiImageRequest(base, { model: 'gemini-image', prompt: '海报', size: '1024x1024' }).target.pathname
  const expected = '/v1beta/models/gemini-image:generateContent'
  assert.equal(path('https://relay.invalid/v1'), expected)
  assert.equal(path('https://relay.invalid/v1/'), expected)
  assert.equal(path('https://generativelanguage.invalid/v1beta/openai'), expected)
  assert.equal(path('https://generativelanguage.invalid/v1beta/openai/'), expected)
  assert.equal(path('http://127.0.0.1:18080/v1beta/openai'), expected)
  assert.equal(path('https://gateway.invalid/google/v1beta/openai'), '/google' + expected)
  assert.equal(path('https://gateway.invalid/proxy/v1'), '/proxy' + expected)
})

test('火山方舟 Seedream 与阿里云百炼万相受控传输夹具：官方白名单 GET、无 n 字段、风控透传、重定向零后续、超限关流与取消断开', async t => {
  const calls = []
  let mode = 'normal'
  let streamCancelCount = 0
  let hangResolve = null

  const jsonResponse = (status, obj) => new Response(JSON.stringify(obj), {
    status,
    headers: { 'content-type': 'application/json' },
  })

  const controlledFetch = async (input, init = {}) => {
    const href = input instanceof URL ? input.href : String(input)
    const method = init.method || 'GET'
    const headers = init.headers || {}
    const auth = headers.authorization || headers.Authorization || null
    const body = init.body ? JSON.parse(String(init.body)) : null
    calls.push({ method, href, auth, redirect: init.redirect, body, hasDispatcher: Boolean(init.dispatcher) })

    // 模拟 fetch 的 redirect: 'error' 规范行为：收到 302 时直接抛 TypeError 且绝不发起第二次重定向请求
    if (href.startsWith('https://ark.cn-beijing.volces.com/api/v3/images/generations')) {
      if (mode === 'ark_filter_input') {
        return jsonResponse(400, {
          error: { code: 'InputTextSensitiveContentDetected', message: 'Sensitive input.', param: 'prompt', type: 'BadRequest' },
        })
      }
      if (mode === 'ark_filter_output_suffix') {
        return jsonResponse(400, {
          error: { code: 'OutputImageSensitiveContentDetected.PolicyViolation', message: 'Policy violation.', type: 'BadRequest' },
        })
      }
      return jsonResponse(200, { data: [{ b64_json: VALID_PNG_B64 }] })
    }

    if (href === 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation') {
      if (mode === 'bailian_filter_400') {
        return jsonResponse(400, { code: 'DataInspectionFailed', message: 'Inappropriate content.' })
      }
      if (mode === 'bailian_filter_200') {
        return jsonResponse(200, { code: 'DataInspectionFailed', message: 'Inappropriate content.' })
      }
      const ossUrl = {
        normal: 'https://dashscope-f4de.oss-accelerate.aliyuncs.com/1d/ca/20261209/ok.png?Expires=1999999999',
        ssrf_same_host_api: 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/internal/secret.png',
        ssrf_generic_aliyuncs: 'https://attacker-bucket.oss-cn-beijing.aliyuncs.com/evil.png',
        redirect_302: 'https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/redirect.png',
        oversize_stream: 'https://dashscope-f4de.oss-accelerate.aliyuncs.com/oversize.png',
        hang_abort: 'https://dashscope-f4de.oss-accelerate.aliyuncs.com/hang.png',
      }[mode]
      return jsonResponse(200, {
        request_id: 'req-bl',
        output: { choices: [{ message: { role: 'assistant', content: [{ type: 'image', image: ossUrl }] } }] },
      })
    }

    if (href.startsWith('https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/redirect.png')) {
      assert.equal(init.redirect, 'error')
      throw new TypeError('fetch failed: unexpected redirect')
    }

    if (href.startsWith('https://dashscope-f4de.oss-accelerate.aliyuncs.com/oversize.png')) {
      // 分块吐出超过 24 MiB 数据，验证读取器在超限时立刻 cancel 关流，不会继续读后续块
      let emittedChunks = 0
      const eightMb = new Uint8Array(8 * 1024 * 1024)
      VALID_PNG_BYTES.copy(eightMb, 0)
      const stream = new ReadableStream({
        pull(controller) {
          emittedChunks++
          if (emittedChunks <= 5) controller.enqueue(eightMb)
          else controller.close()
        },
        cancel() {
          streamCancelCount++
        },
      })
      return new Response(stream, { status: 200, headers: { 'content-type': 'image/png' } })
    }

    if (href.startsWith('https://dashscope-f4de.oss-accelerate.aliyuncs.com/hang.png')) {
      const stream = new ReadableStream({
        start(controller) {
          init.signal?.addEventListener('abort', () => {
            streamCancelCount++
            try { controller.error(init.signal.reason || new DOMException('Aborted', 'AbortError')) } catch {}
            hangResolve?.()
          }, { once: true })
        },
        cancel() {
          streamCancelCount++
          hangResolve?.()
        },
      })
      return new Response(stream, { status: 200, headers: { 'content-type': 'image/png' } })
    }

    if (href.startsWith('https://dashscope-f4de.oss-accelerate.aliyuncs.com/')) {
      return new Response(VALID_PNG_BYTES, { status: 200, headers: { 'content-type': 'image/png' } })
    }

    throw new Error('Unexpected fetch target: ' + href)
  }

  const broker = await createInferenceBroker({
    baseUrl: 'https://ark.cn-beijing.volces.com/api/v3',
    apiKey: 'ark-secret-key',
    models: ['doubao-seed-2-1-pro'],
    defaultModel: 'doubao-seed-2-1-pro',
    apiMode: 'chat_completions',
    imageModels: ['doubao-seedream-5-5-261028'],
    imageModel: 'doubao-seedream-5-5-261028',
    fetchImpl: controlledFetch,
    providers: [{
      id: 'bailian',
      name: '阿里百炼',
      baseUrl: 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
      apiKey: 'bailian-secret-key',
      models: ['qwen3.8-flash'],
      defaultModel: 'qwen3.8-flash',
      apiMode: 'chat_completions',
      imageModels: ['wan2.7-image'],
      imageModel: 'wan2.7-image',
    }],
  })
  t.after(async () => { await broker.close() })

  const scope = broker.scope('bob')
  const bailianRoute = scope.providers[0]
  const postImg = (route, model, size, signal) => fetch(route.base_url + '/images/generations', {
    method: 'POST',
    signal,
    headers: { Authorization: 'Bearer ' + scope.token, 'Content-Type': 'application/json' },
    body: JSON.stringify({ model, prompt: '江南茶山春雨', size, n: 1 }),
  })

  // 1. 火山 Seedream 5.5：不带 n 字段，包含 response_format=b64_json 与 watermark=false
  const arkRes = await postImg(scope, 'doubao-seedream-5-5-261028', '1536x1024')
  assert.equal(arkRes.status, 200)
  assert.equal((await arkRes.json()).data[0].b64_json, VALID_PNG_B64)
  assert.deepEqual(calls[0].body, {
    model: 'doubao-seedream-5-5-261028',
    prompt: '江南茶山春雨',
    size: '1536x1024',
    response_format: 'b64_json',
    watermark: false,
  })
  assert.equal('n' in calls[0].body, false)

  // 2. 火山内容风控（含子后缀 .PolicyViolation 及 param=prompt）精准映射为 400 provider_content_filtered
  for (const filterMode of ['ark_filter_input', 'ark_filter_output_suffix']) {
    mode = filterMode
    const r = await postImg(scope, 'doubao-seedream-5-5-261028', '1024x1024')
    assert.equal(r.status, 400)
    assert.equal((await r.json()).error.code, 'provider_content_filtered')
  }

  // 3. 百炼官方 DashScope OSS 白名单 GET：不带 Authorization，强制 redirect='error'
  mode = 'normal'
  calls.length = 0
  const blRes = await postImg(bailianRoute, 'wan2.7-image', '1024x1536')
  assert.equal(blRes.status, 200)
  assert.equal((await blRes.json()).data[0].b64_json, VALID_PNG_B64)
  assert.equal(calls.length, 2)
  assert.equal(calls[0].href, 'https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation')
  assert.equal(calls[0].auth, 'Bearer bailian-secret-key')
  assert.equal(calls[0].body.parameters.size, '1024*1536')
  assert.equal(calls[1].method, 'GET')
  assert.equal(calls[1].auth, null)
  assert.equal(calls[1].redirect, 'error')
  assert.equal(calls[1].hasDispatcher, true)

  // 4. 同源 API 主机与非 dashscope 前缀 OSS 桶全部在发起 GET 前被直接拦截（零下载请求）
  for (const badMode of ['ssrf_same_host_api', 'ssrf_generic_aliyuncs']) {
    mode = badMode
    calls.length = 0
    const r = await postImg(bailianRoute, 'wan2.7-image', '1024x1024')
    assert.equal(r.status, 502)
    assert.equal(calls.length, 1) // 只有生成 POST，绝无第二次 GET
  }

  // 5. OSS 返回 302 重定向时立即失败，零后续跟随请求
  mode = 'redirect_302'
  calls.length = 0
  const redirRes = await postImg(bailianRoute, 'wan2.7-image', '1024x1024')
  assert.equal(redirRes.status, 502)
  assert.equal(calls.length, 2)

  // 6. 百炼 HTTP 400 与 HTTP 200 DataInspectionFailed 均统一映射为 400 provider_content_filtered
  for (const blFilter of ['bailian_filter_400', 'bailian_filter_200']) {
    mode = blFilter
    const r = await postImg(bailianRoute, 'wan2.7-image', '1024x1024')
    assert.equal(r.status, 400)
    assert.equal((await r.json()).error.code, 'provider_content_filtered')
  }

  // 7. 超过 24 MiB 立即取消并关闭下载流
  mode = 'oversize_stream'
  streamCancelCount = 0
  const overRes = await postImg(bailianRoute, 'wan2.7-image', '1024x1024')
  assert.equal(overRes.status, 502)
  assert.ok(streamCancelCount >= 1)

  // 8. 客户端取消请求时，上游 OSS 下载流同步断开
  mode = 'hang_abort'
  streamCancelCount = 0
  const ac = new AbortController()
  const abortedDone = new Promise(resolve => { hangResolve = resolve })
  const inflight = postImg(bailianRoute, 'wan2.7-image', '1024x1024', ac.signal).catch(err => err)
  setTimeout(() => ac.abort(), 30)
  await abortedDone
  await inflight
  assert.ok(streamCancelCount >= 1)
})

test('DashScope OSS 主机白名单与连接期公网 IP 校验（防 DNS 重绑定）', async () => {
  const { isAllowedBailianAssetUrl, isPublicIpAddress, createPublicOssLookup } = await import('../gemini-images.mjs')

  assert.equal(isAllowedBailianAssetUrl('https://dashscope-f4de.oss-accelerate.aliyuncs.com/1d/ca/test.png?Expires=123'), true)
  assert.equal(isAllowedBailianAssetUrl('https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/1d/ca/test.png'), true)
  // 严禁同源回退、HTTP、非 443 端口及非 dashscope 官方桶
  assert.equal(isAllowedBailianAssetUrl('http://dashscope-f4de.oss-accelerate.aliyuncs.com/1d/ca/test.png'), false)
  assert.equal(isAllowedBailianAssetUrl('https://dashscope-f4de.oss-accelerate.aliyuncs.com:8443/1d/ca/test.png'), false)
  assert.equal(isAllowedBailianAssetUrl('https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/1d/ca/test.png'), false)
  assert.equal(isAllowedBailianAssetUrl('https://other-bucket.oss-cn-beijing.aliyuncs.com/1d/ca/test.png'), false)
  assert.equal(isAllowedBailianAssetUrl('http://127.0.0.1:8080/test.png'), false)

  for (const badIp of ['127.0.0.1', '10.0.0.1', '172.16.5.4', '192.168.10.36', '100.64.0.1', '169.254.169.254', '0.0.0.0', '::1', '::', 'fe80::1', 'fc00::1', '::ffff:127.0.0.1', '::ffff:192.168.1.1']) {
    assert.equal(isPublicIpAddress(badIp), false, `expected non-public: ${badIp}`)
  }
  for (const goodIp of ['47.95.10.20', '8.8.8.8', '2408:4005:100::1']) {
    assert.equal(isPublicIpAddress(goodIp), true, `expected public: ${goodIp}`)
  }

  const lookupRebind = createPublicOssLookup((_host, _opts, cb) => cb(null, [{ address: '47.95.10.20', family: 4 }, { address: '127.0.0.1', family: 4 }]))
  await assert.rejects(
    new Promise((resolve, reject) => lookupRebind('dashscope-f4de.oss-accelerate.aliyuncs.com', {}, (err, addr) => err ? reject(err) : resolve(addr))),
    /non_public_oss_ip_rejected/,
  )

  const lookupOk = createPublicOssLookup((_host, _opts, cb) => cb(null, [{ address: '47.95.10.20', family: 4 }]))
  const resolved = await new Promise((resolve, reject) => lookupOk('dashscope-f4de.oss-accelerate.aliyuncs.com', {}, (err, addr) => err ? reject(err) : resolve(addr)))
  assert.equal(resolved, '47.95.10.20')
})
