import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { WebSocket, WebSocketServer } from 'ws'
import { StudioBackend } from '../backend.mjs'
import { createSocketBridge } from '../socket.mjs'

// 连接上的身份每 30 秒复核一次。公司身份服务临时不可用（503）不能把在线员工当作登录失效踢回登录页；
// 明确失效（401）时仍立即关闭连接（4401）。
test('周期复核遇到身份服务临时故障保留连接，登录确实失效时关闭', async t => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const native = createServer((req, res) => { res.setHeader('content-type', 'application/json'); res.end('{}') })
  const wss = new WebSocketServer({ server: native }), peers = []
  wss.on('connection', ws => { peers.push(ws); ws.on('message', raw => { const call = JSON.parse(raw); ws.send(JSON.stringify({ jsonrpc: '2.0', id: call.id, result: {} })) }) })
  native.listen(0, '127.0.0.1'); await once(native, 'listening')
  const backend = new StudioBackend({ backend: `http://127.0.0.1:${native.address().port}`, backendToken: 'fixture-token', repoRoot: process.cwd() })
  const auth = { token: 'fixture-cookie', user: { id: 'staff', profile: 'jubao-drama', role: 'employee' } }
  let outcome = 'ok'
  const store = { revoked: new Set(), authenticate: () => auth, verifyActor: async value => {
    if (outcome === 'ok') return value
    throw Object.assign(new Error(outcome === 'down' ? '暂时无法验证公司身份，请稍后重试。' : '登录已失效，请重新登录。'), { status: outcome === 'down' ? 503 : 401 })
  } }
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
  const closed = new Promise(resolve => client.once('close', code => resolve(code)))
  outcome = 'down'
  t.mock.timers.tick(30_000)
  await new Promise(resolve => setTimeout(resolve, 50))
  assert.equal(client.readyState, WebSocket.OPEN)
  outcome = 'expired'
  t.mock.timers.tick(30_000)
  assert.equal(await closed, 4401)
})
