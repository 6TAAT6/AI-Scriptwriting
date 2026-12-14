import { test } from 'node:test'
import assert from 'node:assert/strict'
import http from 'node:http'
import { once } from 'node:events'
import { createInferenceBroker } from '../inference-broker.mjs'

const pause = () => new Promise(resolve => setTimeout(resolve, 15))

// SSE 允许 CRLF、LF、单独 CR 三种行结束；行结束或中文字符被拆在两个网络块之间时，转发结果也必须一致。
test('三种行结束及跨块拆分的同一段 SSE 都能完整转发正文与完成标记', async t => {
  let pieces = []
  const upstream = http.createServer(async (req, res) => {
    for await (const _chunk of req) {}
    res.writeHead(200, { 'content-type': 'text/event-stream' })
    for (const piece of pieces) { res.write(piece); await pause() }
    res.end()
  })
  upstream.listen(0, '127.0.0.1'); await once(upstream, 'listening')
  const broker = await createInferenceBroker({ baseUrl: 'http://127.0.0.1:' + upstream.address().port + '/v1', apiKey: 'fixture', models: ['writer'], defaultModel: 'writer', apiMode: 'chat_completions', onDiagnostic: () => {} })
  t.after(async () => { await broker.close(); upstream.closeAllConnections(); await new Promise(resolve => upstream.close(resolve)) })
  const scope = broker.scope('fixture-writer')
  const frame = 'data: ' + JSON.stringify({ choices: [{ delta: { content: '正常正文' } }] })
  const whole = eol => Buffer.from(frame + eol + eol + 'data: [DONE]' + eol + eol)
  const bytes = Buffer.from(frame + '\r')
  const splitChinese = Buffer.from(frame + '\n\n' + 'data: [DONE]\n\n')
  const at = splitChinese.indexOf(Buffer.from('正')) + 1
  const cases = {
    LF: [whole('\n')], CRLF: [whole('\r\n')], CR: [whole('\r')],
    'CRLF 跨块': [bytes, Buffer.from('\n\r\n'), Buffer.from('data: [DONE]\r'), Buffer.from('\n\r\n')],
    '中文跨块': [splitChinese.subarray(0, at), splitChinese.subarray(at)],
  }
  const observed = {}
  for (const [name, chunks] of Object.entries(cases)) {
    pieces = chunks
    const res = await fetch(scope.base_url + '/chat/completions', { method: 'POST', headers: { 'content-type': 'application/json', authorization: 'Bearer ' + scope.token }, body: JSON.stringify({ model: 'writer', messages: [{ role: 'user', content: '请写一行' }], stream: true }) })
    const text = await res.text()
    observed[name] = { status: res.status, text: text.includes('正常正文'), done: text.includes('[DONE]'), error: text.includes('event: error') }
  }
  for (const [name, row] of Object.entries(observed)) assert.deepEqual(row, { status: 200, text: true, done: true, error: false }, name)
})
