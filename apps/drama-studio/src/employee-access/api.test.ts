import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { $currentUser } from '../accounts/api'
import { imageCache } from '../lib/image-cache'
import { sessionCache } from '../lib/session-cache'
import { $employeeGrantVersion, $employeeGroups, $employeeGroupsLoading, $employeeViewer, loadEmployeeConversations, openEmployeeConversation, refreshEmployeeConversation, removeEmployeeConversationAccess, resetEmployeeConversations } from './api'

const group = { id: 'access-1', employeeId: 'employee-1', createdBy: 'admin-1', createdAt: '2026-10-09T00:00:00.000Z', employee: { id: 'employee-1', username: 'writer', display_name: '编剧甲', role: 'employee' as const, profile: 'studio-employee' }, sessions: [{ id: 'chat-1', title: '第一场' }] }

beforeEach(() => {
  localStorage.clear()
  $currentUser.set({ id: 'admin-1', username: 'admin', display_name: '管理员', role: 'admin', enabled: true, created_at: '', profile: 'studio-admin' })
  resetEmployeeConversations()
  imageCache.clearAll()
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); $currentUser.set(null); resetEmployeeConversations(); imageCache.clearAll() })

test('加载员工分组并打开对话时只读映射为可展示的历史条目', async () => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(url.endsWith('/employee-conversations') ? { groups: [group] } : { messages: [{ role: 'user', row_id: 'm1', text: '员工消息' }, { role: 'assistant', row_id: 'm2', text: '已收到' }] }), { status: 200, headers: { 'Content-Type': 'application/json' } })))
  await loadEmployeeConversations()
  expect($employeeGroups.get()).toHaveLength(1)
  await openEmployeeConversation(group, group.sessions[0])
  expect($employeeViewer.get()).toMatchObject({ loading: false, group, session: group.sessions[0] })
  expect($employeeViewer.get().entries.map(entry => [entry.role, entry.text])).toEqual([['user', '员工消息'], ['assistant', '已收到']])
})

test('打开员工会话后刷新会合并员工刚写入的新消息', async () => {
  let latest = false
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const messages = latest ? [{ role: 'user', row_id: 'm1', text: '员工消息' }, { role: 'assistant', row_id: 'm2', text: '新的回复' }] : [{ role: 'user', row_id: 'm1', text: '员工消息' }]
    return new Response(JSON.stringify(url.includes('/sessions/') ? { messages } : { groups: [group] }), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
  await openEmployeeConversation(group, group.sessions[0])
  latest = true
  await refreshEmployeeConversation()
  expect($employeeViewer.get().entries.map(entry => entry.text)).toEqual(['员工消息', '新的回复'])
})

test('移除查看授权只清除管理员侧分组和当前查看页', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })))
  $employeeGroups.set([group])
  $employeeViewer.set({ group, session: group.sessions[0], entries: [], loading: false, error: '' })
  await removeEmployeeConversationAccess(group.id)
  expect($employeeGroups.get()).toEqual([])
  expect($employeeViewer.get().group).toBeNull()
})

test('他人对话绝不写入 IndexedDB 或 localStorage，不 SWR 抢先展示，grantVersion 变化与 403 立即清空内存与图片附件', async () => {
  const revoked: string[] = []
  const originalCreate = URL.createObjectURL
  const originalRevoke = URL.revokeObjectURL
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, writable: true, value: () => 'blob:emp-img-1' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: (u: string) => { revoked.push(u) } })

  const cacheSetSpy = vi.spyOn(sessionCache, 'set')
  let grantVersion = 1
  let messagesStatus = 200
  let releaseOpen!: (res: Response) => void

  vi.stubGlobal('fetch', vi.fn((url: string) => {
    if (url.endsWith('/employee-conversations')) {
      return Promise.resolve(new Response(JSON.stringify({ groups: [group], grantVersion }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    }
    if (messagesStatus === 403) {
      return Promise.resolve(new Response(JSON.stringify({ error: '已停止查看该员工对话。' }), { status: 403, headers: { 'Content-Type': 'application/json' } }))
    }
    if (!releaseOpen) {
      return new Promise<Response>(resolve => { releaseOpen = resolve })
    }
    return Promise.resolve(new Response(JSON.stringify({ messages: [{ role: 'assistant', row_id: 'm1', text: '员工机密原稿' }], revision: 'rev-1' }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
  }))

  try {
    await loadEmployeeConversations()
    expect($employeeGrantVersion.get()).toBe(1)

    // 打开员工对话时先清正文进入 loading，严禁在服务端 200 前展示旧内容。
    const opening = openEmployeeConversation(group, group.sessions[0])
    expect($employeeViewer.get().loading).toBe(true)
    expect($employeeViewer.get().entries).toEqual([])
    releaseOpen(new Response(JSON.stringify({ messages: [{ role: 'assistant', row_id: 'm1', text: '员工机密原稿' }], revision: 'rev-1' }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    await opening

    // 模拟员工对话内的图片附件缓存。
    imageCache.set('studio-admin', 'chat-1', '/assets-data/emp/pic.png', new Blob(['img'], { type: 'image/png' }), group.employeeId)
    expect(imageCache.size).toBe(1)
    expect($employeeViewer.get().entries).toHaveLength(1)
    // 严格核验零持久化：既不写 sessionCache，也不写 localStorage。
    expect(cacheSetSpy).not.toHaveBeenCalled()
    expect(localStorage.length).toBe(0)

    // 1) grantVersion 变化：立即清空内存态员工对话与附件缓存，且 $employeeGroupsLoading 不得卡死在 true。
    grantVersion = 2
    await loadEmployeeConversations()
    expect($employeeGrantVersion.get()).toBe(2)
    expect($employeeGroupsLoading.get()).toBe(false)
    expect($employeeViewer.get().group).toBeNull()
    expect($employeeViewer.get().entries).toEqual([])
    expect(imageCache.size).toBe(0)
    expect(revoked).toContain('blob:emp-img-1')

    // 2) 员工从授权列表移除并关闭 viewer 后，$employeeGroupsLoading 必须复位为 false。
    await openEmployeeConversation(group, group.sessions[0])
    expect($employeeViewer.get().entries).toHaveLength(1)
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.endsWith('/employee-conversations')) {
        return new Response(JSON.stringify({ groups: [], grantVersion: 3 }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      }
      return new Response(JSON.stringify({ error: '已停止查看该员工对话。' }), { status: 403, headers: { 'Content-Type': 'application/json' } })
    }))
    await loadEmployeeConversations()
    expect($employeeGroupsLoading.get()).toBe(false)
    expect($employeeViewer.get().group).toBeNull()
    expect($employeeGroups.get()).toEqual([])

    // 3) 重新打开后在轮询期间收到 403：立即清空内存态对话、移除该员工分组并 revoke 图片缓存。
    vi.stubGlobal('fetch', vi.fn((url: string) => {
      if (url.endsWith('/employee-conversations')) {
        return Promise.resolve(new Response(JSON.stringify({ groups: [group], grantVersion: 4 }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      }
      if (messagesStatus === 403) {
        return Promise.resolve(new Response(JSON.stringify({ error: '已停止查看该员工对话。' }), { status: 403, headers: { 'Content-Type': 'application/json' } }))
      }
      return Promise.resolve(new Response(JSON.stringify({ messages: [{ role: 'assistant', row_id: 'm1', text: '员工机密原稿' }], revision: 'rev-1' }), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    }))
    await loadEmployeeConversations()
    await openEmployeeConversation(group, group.sessions[0])
    imageCache.set('studio-admin', 'chat-1', '/assets-data/emp/pic2.png', new Blob(['img'], { type: 'image/png' }), group.employeeId)
    expect($employeeViewer.get().entries).toHaveLength(1)
    messagesStatus = 403
    const refreshed = await refreshEmployeeConversation()
    expect(refreshed).toBe(false)
    expect($employeeViewer.get().group).toBeNull()
    expect($employeeViewer.get().entries).toEqual([])
    expect($employeeGroups.get()).toEqual([])
    expect(imageCache.size).toBe(0)
  } finally {
    URL.createObjectURL = originalCreate
    URL.revokeObjectURL = originalRevoke
  }
})

test('并发重叠调用 refreshEmployeeConversation 时立即中止前一个在途刷新请求', async () => {
  const signals: AbortSignal[] = []
  let resolveSecond!: (res: Response) => void
  let call = 0
  vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => {
    call++
    if (init?.signal) signals.push(init.signal)
    if (call === 1) {
      return Promise.resolve(new Response(JSON.stringify({ messages: [{ role: 'user', row_id: 'm1', text: '初稿' }], revision: 'r1' }), { status: 200 }))
    }
    if (call === 2) {
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(new DOMException('已取消', 'AbortError')), { once: true })
      })
    }
    return new Promise<Response>(resolve => { resolveSecond = resolve })
  }))

  await openEmployeeConversation(group, group.sessions[0])
  const firstRefresh = refreshEmployeeConversation()
  const secondRefresh = refreshEmployeeConversation()
  expect(signals).toHaveLength(3)
  expect(signals[1].aborted).toBe(true)
  expect(signals[2].aborted).toBe(false)
  resolveSecond(new Response(JSON.stringify({ unchanged: true, revision: 'r1' }), { status: 200 }))
  expect(await firstRefresh).toBe(false)
  expect(await secondRefresh).toBe(true)
})
