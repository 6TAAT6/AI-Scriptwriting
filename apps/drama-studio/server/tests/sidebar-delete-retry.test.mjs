import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { tmpdir } from 'node:os'
import { DatabaseSync } from 'node:sqlite'
import { createSidebarService } from '../sidebar.mjs'

test('原生删除已成功而侧栏首次写入失败时，再次删除会清掉本账号的残留条目', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'sidebar-retry-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const user = { id: 'fixture', role: 'employee', profile: 'author' }
  const file = path.join(root, 'sidebar.json')
  await writeFile(file, JSON.stringify({ version: 2, accounts: [{ userId: user.id, profile: user.profile, projects: [],
    sessions: [{ id: 'stored', projectId: null }, { id: 'other', projectId: null }] }] }))
  let present = true
  let failNextCommit = false
  const service = { async deleteSession(_owner, id) {
    if (id !== 'stored' || !present) throw Object.assign(new Error('对话不存在。'), { status: 404 })
    present = false
    // 模拟原生删除成功后首次侧栏 SQLite 持久化事务失败。
    failNextCommit = true
  } }
  const store = { requireActor: () => user, serialize: fn => fn() }
  const sidebar = await createSidebarService({ dataDir: root, store, service })
  t.after(() => sidebar.close())
  const originalTransaction = sidebar.db.transaction.bind(sidebar.db)
  sidebar.db.transaction = fn => {
    if (failNextCommit) {
      failNextCommit = false
      throw Object.assign(new Error('simulated sqlite write failure'), { code: 'EIO' })
    }
    return originalTransaction(fn)
  }
  const readPersistedIds = () => {
    const db = new DatabaseSync(path.join(root, 'sidebar.sqlite'))
    try {
      return db.prepare('SELECT id FROM sidebar_sessions ORDER BY sort_order ASC').all().map(row => String(row.id))
    } finally { db.close() }
  }
  const remove = id => sidebar.handle({ method: 'DELETE' }, { setHeader() {}, end() {} }, new URL(`http://localhost/studio/sidebar/sessions/${id}`), { user }, {})
  await assert.rejects(remove('stored'), error => error.code === 'EIO')
  await remove('stored')
  assert.deepEqual(readPersistedIds(), ['other'])
  // 侧栏里没有的对话，原生 404 仍原样返回，不能借此误删其他条目。
  await assert.rejects(remove('missing'), error => error.status === 404)
  assert.deepEqual(readPersistedIds(), ['other'])
})
