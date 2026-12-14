import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { tmpdir } from 'node:os'
import { AccountStore } from '../accounts.mjs'
import { EmployeeAccess } from '../employee-access.mjs'

async function fixture(t, messageCount = 0) {
  const root = await mkdtemp(path.join(tmpdir(), 'studio-employee-consistency-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const store = await AccountStore.open(path.join(root, 'state'), async () => {})
  await store.seedRoot('root-test-password')
  const rootLogin = await store.login('root', 'root-test-password')
  const rootAuth = { ...store.authenticate(rootLogin.token), token: rootLogin.token }
  const employee = await store.create(rootAuth, { username: 'writer', display_name: '编剧甲', password: 'writer-test-password', role: 'employee' })
  const all = Array.from({ length: messageCount }, (_, index) => ({ role: 'user', row_id: 'm' + (index + 1), text: '第' + (index + 1) + '条' }))
  const requests = []
  const service = {
    async fetch(_route, _user, params = {}) {
      requests.push(params)
      // 与原生 /messages 相同：latest 从最新往前翻页，返回时间正序。
      const limit = Number(params.limit), offset = Number(params.offset || 0)
      const page = params.order === 'latest' ? all.slice(0, Math.max(0, all.length - offset)).slice(-limit) : all.slice(offset, offset + limit)
      return Response.json({ messages: page })
    },
    async session() {},
    presentation: { async messagesAs(_viewer, _source, messages) { return messages } }
  }
  const access = await EmployeeAccess.open(path.join(root, 'state'), store, service)
  const call = async (method, url, body) => {
    const output = { text: '' }
    await access.handle({ method }, { statusCode: 200, setHeader() {}, end(value = '') { output.text = value } }, new URL(url, 'http://test'), rootAuth, body, service)
    return JSON.parse(output.text)
  }
  return { root, store, rootAuth, employee, access, call, requests }
}

test('同一管理员同时添加两次只留一条查看授权，撤销后同一对的历史重复也一并失效', async t => {
  const f = await fixture(t)
  const [first, second] = await Promise.all([f.access.add(f.rootAuth, f.employee.id), f.access.add(f.rootAuth, f.employee.id)])
  assert.equal(first.id, second.id)
  assert.equal(f.access.list(f.rootAuth).length, 1)
  // 旧版本可能已写入重复授权：重开后撤销其中一条，查看权限必须随之消失。
  const duplicate = { id: 'legacy-duplicate', employeeId: f.employee.id, createdBy: f.rootAuth.user.id, createdAt: new Date().toISOString() }
  await writeFile(path.join(f.root, 'state', 'employee-conversation-access.json'),
    JSON.stringify({ version: 1, assignments: [{ ...first, employee: undefined }, duplicate] }))
  const reopened = await EmployeeAccess.open(path.join(f.root, 'state'), f.store, null)
  await reopened.remove(f.rootAuth, duplicate.id)
  assert.equal(reopened.canView(f.rootAuth, f.employee.id), false)
  assert.equal(reopened.list(f.rootAuth).length, 0)
})

test('员工长对话默认显示最新一页，超过一页时标明还有更早消息', async t => {
  for (const [count, truncated] of [[499, false], [500, false], [501, true]]) {
    await t.test(`${count} 条`, async t => {
      const f = await fixture(t, count)
      await f.access.add(f.rootAuth, f.employee.id)
      const data = await f.call('GET', `/studio/employee-conversations/${f.employee.id}/sessions/chat-1/messages`)
      assert.equal(data.messages.length, Math.min(count, 500))
      assert.equal(data.messages.at(-1).row_id, 'm' + count)
      assert.equal(data.truncated, truncated)
    })
  }
})
