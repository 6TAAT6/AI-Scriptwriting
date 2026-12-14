import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { WebSocket, WebSocketServer } from 'ws'
import { StudioBackend } from '../backend.mjs'
import { createSocketBridge } from '../socket.mjs'

// 网页每次发送都带 image_model/image_provider（未选生图时为空串）。上轮已结束但结束事件丢失时，
// 必须先按原生空闲回执解除残留忙态，再保存生图选择并提交；原生确实仍在工作时继续拒绝。
async function fixture(t, { status = 'idle', state }) {
  const imageSaves = []
  const native = createServer(async (req, res) => {
    let body = ''; for await (const chunk of req) body += chunk
    imageSaves.push(JSON.parse(body || '{}'))
    res.setHeader('content-type', 'application/json'); res.end(JSON.stringify({ ok: true }))
  })
  const wss = new WebSocketServer({ server: native }), peers = []
  let prompts = 0
  wss.on('connection', ws => {
    peers.push(ws)
    ws.on('message', raw => {
      const call = JSON.parse(raw)
      let result = {}
      if (call.method === 'session.active_list') result = { sessions: [{ id: 'live', session_key: 'saved', status }] }
      else if (call.method === 'delegation.status') result = { active: [] }
      else if (call.method === 'prompt.submit') { prompts++; result = { status: 'streaming' } }
      ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }))
    })
  })
  native.listen(0, '127.0.0.1'); await once(native, 'listening')
  const backend = new StudioBackend({ backend: `http://127.0.0.1:${native.address().port}`, backendToken: 'fixture-token', repoRoot: process.cwd() })
  backend.runtimeOwners.set('live', 'root')
  backend.runtimeStates.set('live', { storedSessionId: 'saved', ...state })
  const auth = { token: 'fixture-cookie', user: { id: 'root', profile: 'jubao-drama', role: 'super_admin' } }
  const store = { revoked: new Set(), authenticate: () => auth, verifyActor: async value => value }
  const bridge = createSocketBridge({ backend, store, authenticateRequest: () => auth, sameOrigin: () => {} })
  const server = createServer(); server.on('upgrade', bridge.upgrade)
  server.listen(0, '127.0.0.1'); await once(server, 'listening')
  const peerReady = once(wss, 'connection')
  const client = new WebSocket(`ws://127.0.0.1:${server.address().port}/api/ws`)
  await once(client, 'open'); await peerReady
  t.after(async () => {
    client.terminate(); await bridge.close()
    for (const peer of peers) peer.terminate()
    await new Promise(resolve => wss.close(resolve))
    await Promise.all([new Promise(resolve => server.close(resolve)), new Promise(resolve => native.close(resolve))])
  })
  const submit = id => {
    const reply = new Promise(resolve => client.on('message', raw => { const frame = JSON.parse(raw); if (frame.id === id) resolve(frame) }))
    client.send(JSON.stringify({ jsonrpc: '2.0', id, method: 'prompt.submit', params: { session_id: 'live', profile: 'jubao-drama', surface: 'web', image_model: '', image_provider: '', text: '继续下一幕' } }))
    return reply
  }
  return { submit, prompts: () => prompts, imageSaves }
}

test('上轮已完成但结束事件丢失：网页正常参数先按原生空闲恢复，再保存生图选择并只提交一次', async t => {
  const f = await fixture(t, { state: { running: true, submitting: true, submissionAccepted: true } })
  const frame = await f.submit('continue')
  assert.equal(frame.error, undefined)
  assert.equal(frame.result.status, 'streaming')
  assert.equal(f.prompts(), 1)
  assert.deepEqual(f.imageSaves, [{ session_id: 'live', model: '', provider: '' }])
})

test('原生确实仍在生成或上次提交回执未知时，继续拒绝重复提交且不改生图选择', async t => {
  for (const [label, status, state] of [
    ['仍在工作', 'working', { running: true, submitting: true, submissionAccepted: true }],
    ['回执未知', 'idle', { running: true, submitting: true, submissionAccepted: false }],
  ]) {
    await t.test(label, async t => {
      const f = await fixture(t, { status, state })
      const frame = await f.submit('again')
      assert.equal(frame.error?.code, 409)
      assert.equal(f.prompts(), 0)
      assert.deepEqual(f.imageSaves, [])
    })
  }
})
