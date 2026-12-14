// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { $currentUser, clearAuthentication, loadCurrentUser, studioRequest, type StudioUser } from '../accounts/api'
import { purgeAccountCaches } from '../lib/cache-lifecycle'
import { REGULAR_DRAFT_DEBOUNCE_MS, REGULAR_DRAFT_STORAGE_PREFIX } from '../lib/composer-drafts'
import { DOWNLOAD_REVOKE_DELAY_MS, saveBlob } from '../lib/download'
import { StudioGateway } from '../lib/gateway'
import { MAX_ACTIVITY_RECORDS, SessionActivity } from './session-activity'
import { Workspace, type WorkspaceApi } from './workspace'

const ownerA: StudioUser = {
  id: 'draft-user-a',
  username: 'writer_a',
  display_name: '编剧甲',
  role: 'employee',
  enabled: true,
  created_at: '2026-10-01T00:00:00Z',
  profile: 'draft-prof-a',
  version: 1
}

beforeEach(async () => {
  localStorage.clear()
  sessionStorage.clear()
  clearAuthentication()
  await purgeAccountCaches()
})

afterEach(async () => {
  clearAuthentication()
  await purgeAccountCaches()
  localStorage.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

test('切换会话立即通过 AbortController 取消在途历史与文档请求且不误报 AbortError', async () => {
  const receivedSignals: AbortSignal[] = []
  vi.stubGlobal('fetch', vi.fn((_input: URL | string, init?: RequestInit) => {
    const signal = init?.signal
    if (signal) receivedSignals.push(signal)
    return new Promise<Response>((_resolve, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('已取消', 'AbortError')), { once: true })
    })
  }))

  const gw = new StudioGateway()
  gw.profile = 'abort-prof'
  const ws = new Workspace({
    profile: 'abort-prof',
    materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
    rpc: (async (method, params) => {
      if (method === 'session.resume') {
        const id = String((params as { session_id: string }).session_id)
        return { session_id: `rt-${id}`, stored_session_id: id, info: {}, messages: [], running: false, tool_results_complete: false }
      }
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      return {}
    }) as WorkspaceApi['rpc']
  })

  await ws.open('session-a')
  // 等待 loadMaterials 发起 /messages 与 /session-documents 请求。
  await vi.waitFor(() => expect(receivedSignals.length).toBeGreaterThanOrEqual(2))
  const firstSignals = [...receivedSignals]
  expect(firstSignals.every(s => !s.aborted)).toBe(true)

  // 切换到会话 B，前一个会话的在途请求必须立即被 abort。
  await ws.open('session-b')
  expect(firstSignals.every(s => s.aborted)).toBe(true)
  expect(ws.materialError.get()).toBe('')
  expect(ws.navigation.get().error).toBe('')

  // 验证 studioRequest 同样支持 AbortSignal 并在取消时原样抛出 AbortError。
  const controller = new AbortController()
  const pending = studioRequest('/employee-conversations', 'GET', undefined, { signal: controller.signal })
  controller.abort()
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
})

test('常规创作草稿 400ms 防抖落盘、刷新后按账号恢复，登出/401 彻底清理且 clearDraft 直接 delete 不泄漏 Map', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ user: ownerA, csrfToken: 'csrf-draft' }), { status: 200 })))
  await loadCurrentUser()

  const makeWorkspace = () => new Workspace({
    profile: ownerA.profile,
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.resume') {
        const id = String((params as { session_id: string }).session_id)
        return { session_id: `rt-${id}`, stored_session_id: id, info: {}, messages: [], running: false }
      }
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      return {}
    }) as WorkspaceApi['rpc']
  })

  const ws1 = makeWorkspace()
  await ws1.open('chat-draft-1')
  ws1.editComposer({ text: '写一半的悬疑反转大纲' })
  expect(ws1.draftCount).toBe(1)

  // 未满 400ms 防抖窗口不写盘。
  await vi.advanceTimersByTimeAsync(REGULAR_DRAFT_DEBOUNCE_MS - 50)
  const keysBefore = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) || '')
  expect(keysBefore.some(k => k.startsWith(REGULAR_DRAFT_STORAGE_PREFIX))).toBe(false)

  // 超过 400ms 持久化到 localStorage。
  await vi.advanceTimersByTimeAsync(100)
  const keysAfter = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) || '')
  expect(keysAfter.some(k => k.startsWith(REGULAR_DRAFT_STORAGE_PREFIX))).toBe(true)

  // 模拟整页刷新（重新实例化 Workspace，同一账号重新打开该会话）自动恢复未发草稿。
  const ws2 = makeWorkspace()
  await ws2.open('chat-draft-1')
  expect(ws2.composer.get().text).toBe('写一半的悬疑反转大纲')

  // 清空输入或 forgetConversation 后直接从内存 drafts Map delete，防止 Map 无限增长。
  ws2.editComposer({ text: '' })
  expect(ws2.draftCount).toBe(0)
  ws2.editComposer({ text: '待删除草稿' })
  expect(ws2.draftCount).toBe(1)
  ws2.forgetConversation('chat-draft-1')
  expect(ws2.draftCount).toBe(0)

  // 再次写入草稿并登出：localStorage 常规草稿必须立即清理，防抖定时器不得在登出后回写。
  await ws2.open('chat-draft-2')
  ws2.editComposer({ text: '登出前未发送内容' })
  await vi.advanceTimersByTimeAsync(REGULAR_DRAFT_DEBOUNCE_MS + 50)
  ws2.editComposer({ text: '登出前最后敲击' })
  clearAuthentication()
  const keysAfterLogout = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) || '')
  expect(keysAfterLogout.some(k => k.startsWith(REGULAR_DRAFT_STORAGE_PREFIX))).toBe(false)
  await vi.advanceTimersByTimeAsync(REGULAR_DRAFT_DEBOUNCE_MS + 100)
  const keysLater = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) || '')
  expect(keysLater.some(k => k.startsWith(REGULAR_DRAFT_STORAGE_PREFIX))).toBe(false)
})

test('SessionActivity 维持有界容量上限且优先保留运行中会话；download.ts 延长 ObjectURL 释放至 30s', async () => {
  vi.useFakeTimers()
  const activity = new SessionActivity()
  activity.bind('running-rt', 'running-stored', true)
  for (let i = 0; i < MAX_ACTIVITY_RECORDS + 80; i++) {
    activity.bind(`idle-rt-${i}`, `idle-stored-${i}`, false)
  }
  expect(activity.recordCount).toBeLessThanOrEqual(MAX_ACTIVITY_RECORDS)
  expect(activity.running.get().has('running-stored')).toBe(true)

  const revoked: string[] = []
  const originalCreate = URL.createObjectURL
  const originalRevoke = URL.revokeObjectURL
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, writable: true, value: () => 'blob:download-30s' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: (u: string) => { revoked.push(u) } })
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  try {
    expect(DOWNLOAD_REVOKE_DELAY_MS).toBe(30_000)
    await saveBlob(new Blob(['稿件内容']), '第一集.docx')
    await vi.advanceTimersByTimeAsync(10_000)
    expect(revoked).toEqual([])
    await vi.advanceTimersByTimeAsync(20_000)
    expect(revoked).toEqual(['blob:download-30s'])
  } finally {
    URL.createObjectURL = originalCreate
    URL.revokeObjectURL = originalRevoke
  }
})
