// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { $currentUser, clearAuthentication, loadCurrentUser, refreshCsrfToken, type StudioUser } from '../accounts/api'
import { AuthGate } from '../accounts/AuthGate'
import { GeneratedImage } from '../components/GeneratedImage'
import { MaintenanceGate } from '../maintenance/MaintenanceGate'
import { Workspace } from '../store/workspace'
import { authorizeAccountCaches, purgeAccountCaches } from './cache-lifecycle'
import { StudioGateway, gateway } from './gateway'
import { imageCache } from './image-cache'
import {
  extractLatestRowId,
  MAX_MEMORY_CACHED_SESSIONS,
  MAX_PERSISTED_CACHED_SESSIONS,
  mergeIncrementalMessages,
  SelfSessionCache,
  sessionCache
} from './session-cache'

/** 内存可控 IndexedDB 测试替身，支持模拟慢速异步 clear() 以验证清空完成前严格阻断全部读。 */
function createControllableIndexedDb() {
  const storeData = new Map<string, unknown>()
  let pendingClearGate: Promise<void> | null = null
  let releaseClear: (() => void) | null = null
  let readAttempts = 0

  const makeRequest = <T,>(run: () => T) => {
    const req: {
      result?: T
      onsuccess: ((event?: unknown) => void) | null
      onerror: ((event?: unknown) => void) | null
      onupgradeneeded?: ((event?: unknown) => void) | null
      onblocked?: ((event?: unknown) => void) | null
    } = { onsuccess: null, onerror: null }
    queueMicrotask(() => {
      try {
        req.result = run()
        req.onsuccess?.({})
      } catch {
        req.onerror?.({})
      }
    })
    return req
  }

  const db = {
    objectStoreNames: { contains: () => true },
    createObjectStore: () => ({}),
    close: () => {},
    transaction: (_name: string, _mode: string) => {
      const tx: { oncomplete: (() => void) | null; onerror: (() => void) | null; onabort: (() => void) | null } = {
        oncomplete: null,
        onerror: null,
        onabort: null
      }
      let waitClear = false
      const store = {
        get: (key: string) => {
          readAttempts++
          return makeRequest(() => storeData.get(key))
        },
        getAll: () => makeRequest(() => [...storeData.values()]),
        put: (value: { scopeKey: string }) => {
          storeData.set(value.scopeKey, structuredClone(value))
          return makeRequest(() => value.scopeKey)
        },
        delete: (key: string) => {
          storeData.delete(key)
          return makeRequest(() => undefined)
        },
        clear: () => {
          waitClear = true
          const finish = () => {
            storeData.clear()
            tx.oncomplete?.()
          }
          if (pendingClearGate) {
            void pendingClearGate.then(finish)
          } else {
            queueMicrotask(finish)
          }
          return {}
        }
      }
      queueMicrotask(() => {
        if (!waitClear) queueMicrotask(() => tx.oncomplete?.())
      })
      return {
        ...tx,
        set oncomplete(fn: (() => void) | null) { tx.oncomplete = fn },
        get oncomplete() { return tx.oncomplete },
        set onerror(fn: (() => void) | null) { tx.onerror = fn },
        get onerror() { return tx.onerror },
        set onabort(fn: (() => void) | null) { tx.onabort = fn },
        get onabort() { return tx.onabort },
        objectStore: () => store
      }
    }
  }

  const factory = {
    open: () => {
      const req: {
        result?: unknown
        onsuccess: (() => void) | null
        onerror: (() => void) | null
        onupgradeneeded: (() => void) | null
        onblocked: (() => void) | null
      } = { onsuccess: null, onerror: null, onupgradeneeded: null, onblocked: null }
      queueMicrotask(() => {
        req.result = db
        req.onupgradeneeded?.()
        req.onsuccess?.()
      })
      return req
    }
  } as unknown as IDBFactory

  return {
    factory,
    storeData,
    get readAttempts() { return readAttempts },
    resetReadAttempts() { readAttempts = 0 },
    holdNextClear() {
      pendingClearGate = new Promise<void>(resolve => { releaseClear = resolve })
    },
    releaseHeldClear() {
      const done = releaseClear
      releaseClear = null
      pendingClearGate = null
      done?.()
    }
  }
}

const userA: StudioUser = {
  id: 'user-a',
  username: 'writer_a',
  display_name: '编剧甲',
  role: 'employee',
  enabled: true,
  created_at: '2026-10-01T00:00:00Z',
  profile: 'profile-a',
  version: 1
}

const userB: StudioUser = {
  ...userA,
  id: 'user-b',
  username: 'writer_b',
  display_name: '编剧乙',
  profile: 'profile-b',
  version: 1
}

beforeEach(async () => {
  localStorage.clear()
  sessionStorage.clear()
  await purgeAccountCaches()
  sessionCache.setIndexedDbFactoryForTest(undefined)
})

afterEach(async () => {
  cleanup()
  clearAuthentication()
  await purgeAccountCaches()
  sessionCache.setIndexedDbFactoryForTest(undefined)
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

test('单账号自属会话缓存严格按 (userId, profile, accountVersion) 隔离，超限按 LRU 淘汰并拒绝员工对话键', async () => {
  const idb = createControllableIndexedDb()
  const cache = new SelfSessionCache()
  cache.setIndexedDbFactoryForTest(idb.factory)

  // 未鉴权冷启动严禁读写任何本地缓存。
  expect(cache.isAuthorized('profile-a')).toBe(false)
  expect(await cache.set('s1', { messages: [{ row_id: 1, role: 'user', text: '草稿' }], latestRowId: 1, project: null, sources: [] }, 'profile-a')).toBe(false)
  expect(cache.getSync('s1', 'profile-a')).toBeNull()

  // 未激活账号严禁放行，并触发异步 IDB 清空；清空完成前仍阻断读取。
  cache.authorize({ ...userA, activation_required: true })
  expect(cache.isAuthorized('profile-a')).toBe(false)
  await cache.waitForPurge()

  // 认证通过后可读写本人自属会话，且严格拒绝员工对话路径。
  cache.authorize(userA)
  expect(cache.isAuthorized('profile-a')).toBe(true)
  expect(await cache.set('/studio/employee-conversations/emp-1/sessions/s1', { messages: [], latestRowId: null, project: null, sources: [] }, 'profile-a')).toBe(false)
  expect(await cache.set('employee:emp-1:s1', { messages: [], latestRowId: null, project: null, sources: [] }, 'profile-a')).toBe(false)

  // 写入 23 个本人会话：内存 LRU 严格上限 8 条，IndexedDB 严格保留最近 20 条。
  for (let i = 1; i <= 23; i++) {
    await cache.set(`s-${i}`, {
      messages: [{ row_id: i, role: 'assistant', text: `第${i}集正文` }],
      latestRowId: i,
      project: null,
      sources: []
    }, 'profile-a')
  }
  expect(cache.memorySize).toBe(MAX_MEMORY_CACHED_SESSIONS)
  expect(idb.storeData.size).toBe(MAX_PERSISTED_CACHED_SESSIONS)
  expect(cache.getSync('s-23', 'profile-a')?.messages[0].text).toBe('第23集正文')
  expect(cache.getSync('s-10', 'profile-a')).toBeNull()
  // 内存已淘汰但在 IndexedDB 最近 20 条内的会话仍可命中并回填内存 LRU。
  const fromIdb = await cache.get('s-10', 'profile-a')
  expect(fromIdb?.messages[0].text).toBe('第10集正文')
  expect(await cache.get('s-1', 'profile-a')).toBeNull()

  // 不同 profile、不同 userId 或不同 accountVersion 均严格隔离不可读。
  expect(cache.getSync('s-23', 'profile-b')).toBeNull()
  cache.authorize({ ...userA, version: 2 })
  await cache.waitForPurge()
  expect(await cache.get('s-23', 'profile-a')).toBeNull()
  expect(idb.storeData.size).toBe(0)
})

test('401/4401、登出、切号与维护激活立即同步清空内存并在 IndexedDB 清空完成前阻断全部读', async () => {
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)

  authorizeAccountCaches(userA)
  await sessionCache.set('secret-session', {
    messages: [{ row_id: 9, role: 'assistant', text: '绝密剧本正文' }],
    latestRowId: 9,
    project: null,
    sources: []
  }, userA.profile)
  expect(sessionCache.getSync('secret-session', userA.profile)?.messages[0].text).toBe('绝密剧本正文')
  expect(idb.storeData.size).toBe(1)

  // 1) 挂起 IndexedDB clear()，验证清空完成前任何读都被立即阻断且绝不访问 IDB。
  idb.holdNextClear()
  const purgePromise = purgeAccountCaches()
  expect(sessionCache.memorySize).toBe(0)
  expect(sessionCache.isPurging).toBe(true)
  expect(sessionCache.getSync('secret-session', userA.profile)).toBeNull()
  // 即使账号立刻重新认证，在旧 IDB 清空尚未完成前依然严格阻断读取！
  sessionCache.authorize(userA)
  idb.resetReadAttempts()
  expect(await sessionCache.get('secret-session', userA.profile)).toBeNull()
  expect(idb.readAttempts).toBe(0)

  idb.releaseHeldClear()
  await purgePromise
  expect(sessionCache.isPurging).toBe(false)
  expect(idb.storeData.size).toBe(0)

  // 2) 验证登出（clearAuthentication）与 401（gateway.file）立即触发同步清空。
  vi.stubGlobal('fetch', vi.fn(async (input: URL | string) => {
    const path = String(input)
    if (path === '/studio/auth/me') return new Response(JSON.stringify({ user: userA, csrfToken: 'csrf-a' }), { status: 200 })
    if (path.includes('/api/fs/download')) return new Response('{}', { status: 401 })
    return new Response(JSON.stringify({ id: 'm1', phase: 'paused', version: 'v2', message: '维护中', deadline: null }), { status: 200 })
  }))
  await loadCurrentUser()
  await sessionCache.set('owned-1', { messages: [{ row_id: 1, role: 'user', text: 'A 稿件' }], latestRowId: 1, project: null, sources: [] }, userA.profile)
  expect(sessionCache.memorySize).toBe(1)

  const gw = new StudioGateway()
  gw.profile = userA.profile
  await expect(gw.file('/a.txt', 'owned-1')).rejects.toThrow()
  expect(sessionCache.memorySize).toBe(0)
  await sessionCache.waitForPurge()
  expect(idb.storeData.size).toBe(0)

  // 3) 验证维护门禁激活时同步清空缓存与 IDB。
  await loadCurrentUser()
  await sessionCache.set('owned-2', { messages: [{ row_id: 2, role: 'user', text: '维护前稿件' }], latestRowId: 2, project: null, sources: [] }, userA.profile)
  expect(sessionCache.memorySize).toBe(1)
  render(<MaintenanceGate><div>主工作区</div></MaintenanceGate>)
  await waitFor(() => expect(screen.getByRole('alertdialog')).toBeTruthy())
  expect(sessionCache.memorySize).toBe(0)
  await sessionCache.waitForPurge()
  expect(idb.storeData.size).toBe(0)
})

test('冷启动必须等待 /studio/auth/me 返回 200 认证通过后才解锁缓存与渲染工作区', async () => {
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)
  // 预先向 IDB 写入旧会话数据，模拟冷刷新打开浏览器标签页。
  authorizeAccountCaches(userA)
  await sessionCache.set('cold-s1', {
    messages: [{ row_id: 5, role: 'assistant', text: '缓存剧本' }],
    latestRowId: 5,
    project: null,
    sources: []
  }, userA.profile)
  // 模拟冷刷新：重置内存认证态但不清空 IDB。
  const coldCache = new SelfSessionCache()
  coldCache.setIndexedDbFactoryForTest(idb.factory)
  expect(coldCache.isAuthorized(userA.profile)).toBe(false)
  expect(await coldCache.get('cold-s1', userA.profile)).toBeNull()

  let resolveAuthMe!: (response: Response) => void
  vi.stubGlobal('fetch', vi.fn((input: URL | string) => {
    const path = String(input)
    if (path === '/studio/auth/options') return Promise.resolve(new Response(JSON.stringify({ company: false, organizations: false }), { status: 200 }))
    if (path === '/studio/auth/me') return new Promise<Response>(resolve => { resolveAuthMe = resolve })
    return Promise.resolve(new Response('{}', { status: 200 }))
  }))
  // 模拟未通过 auth/me 前的状态。
  clearAuthentication()
  await sessionCache.waitForPurge()
  render(<AuthGate><div data-testid="workspace-ready">已认证工作区</div></AuthGate>)
  expect(screen.queryByTestId('workspace-ready')).toBeNull()
  expect(sessionCache.isAuthorized(userA.profile)).toBe(false)

  resolveAuthMe(new Response(JSON.stringify({ user: userA, csrfToken: 'csrf-cold' }), { status: 200 }))
  await screen.findByTestId('workspace-ready')
  expect(sessionCache.isAuthorized(userA.profile)).toBe(true)
})

test('热切本人会话 <10ms 秒开渲染缓存，并走 since_row_id + If-None-Match 增量校验平滑追加新消息', async () => {
  refreshCsrfToken('wave2-inc-csrf')
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)
  authorizeAccountCaches(userA)

  const cachedMessages = [
    { row_id: 1, role: 'user' as const, text: '第一轮需求' },
    { row_id: 2, role: 'assistant' as const, text: '第一集初稿' }
  ]
  const cachedProject = { id: 'p-1', title: '剧本', stage: 'M3', artifacts: [{ id: 'a1', name: '第1集', content: '正文', kind: 'result' as const }] }
  await sessionCache.set('self-chat-1', {
    runtimeId: 'rt-1',
    info: { model: 'gpt-6' },
    messages: cachedMessages,
    latestRowId: 2,
    messagesEtag: '"msg-v2"',
    documentsRevision: 'doc-rev-2',
    documentsEtag: '"doc-v2"',
    documentsComplete: true,
    documentsProject: cachedProject,
    project: cachedProject,
    sources: []
  }, userA.profile)

  let seenSinceRowId = ''
  let seenMessagesIfNoneMatch = ''
  let seenDocsIfNoneMatch = ''
  vi.stubGlobal('fetch', vi.fn(async (input: URL | string, init?: RequestInit) => {
    const urlStr = String(input)
    const headers = (init?.headers ?? {}) as Record<string, string>
    if (urlStr === '/studio/session-documents') {
      seenDocsIfNoneMatch = headers['If-None-Match'] || ''
      return new Response(JSON.stringify({ ok: true, unchanged: true, revision: 'doc-rev-2' }), { status: 200, headers: { ETag: '"doc-v2"' } })
    }
    const parsed = new URL(urlStr)
    seenSinceRowId = parsed.searchParams.get('since_row_id') || ''
    seenMessagesIfNoneMatch = headers['If-None-Match'] || ''
    return new Response(JSON.stringify({
      messages: [{ row_id: 3, role: 'assistant', text: '新增的第二集正文' }],
      latest_row_id: 3,
      data_version: 11
    }), { status: 200, headers: { ETag: '"msg-v3"' } })
  }))

  let resolveResume!: (value: unknown) => void
  const gw = new StudioGateway()
  gw.profile = userA.profile
  const ws = new Workspace({
    profile: userA.profile,
    materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
    rpc: (async method => {
      if (method === 'session.resume') return new Promise<unknown>(resolve => { resolveResume = resolve })
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      return {}
    }) as Workspace['api']['rpc']
  })

  const openStart = performance.now()
  const opening = ws.open('self-chat-1')
  const syncElapsed = performance.now() - openStart
  // 热切在 session.resume 返回之前已同步从内存 LRU 渲染，loading 立即为 false。
  expect(syncElapsed).toBeLessThan(50)
  expect(ws.navigation.get().loading).toBe(false)
  expect(ws.conversation.get().entries.map(e => e.text)).toEqual(['第一轮需求', '第一集初稿'])
  const firstEntryRef = ws.conversation.get().entries[0]

  // resume 返回紧凑裁剪（触发增量 since_row_id 校验）。
  resolveResume({
    session_id: 'rt-1',
    stored_session_id: 'self-chat-1',
    info: { model: 'gpt-6' },
    running: false,
    tool_results_complete: false,
    messages: cachedMessages,
    message_count: 2
  })
  await opening

  await waitFor(() => expect(ws.conversation.get().entries).toHaveLength(3))
  expect(seenSinceRowId).toBe('2')
  expect(seenMessagesIfNoneMatch).toBe('"msg-v2"')
  expect(seenDocsIfNoneMatch).toBe('"doc-v2"')
  // 平滑追加：旧条目引用保持不变，新消息追加在尾部。
  expect(ws.conversation.get().entries[0]).toBe(firstEntryRef)
  expect(ws.conversation.get().entries[2].text).toBe('新增的第二集正文')
  expect(ws.project.get()?.artifacts[0].id).toBe('a1')
  expect(extractLatestRowId([{ row_id: 1, role: 'user' }, { row_id: 5, role: 'assistant' }])).toBe(5)
  expect(mergeIncrementalMessages(cachedMessages, [{ row_id: 3, role: 'assistant', text: '续写' }])).toHaveLength(3)
})

test('图片组件按 profile 隔离缓存、使用 IntersectionObserver 懒加载，登出同步 revoke 并清空', async () => {
  const createdUrls: string[] = []
  const revokedUrls: string[] = []
  const originalCreate = URL.createObjectURL
  const originalRevoke = URL.revokeObjectURL
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, writable: true, value: () => { const u = `blob:img-${createdUrls.length + 1}`; createdUrls.push(u); return u } })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: (u: string) => { revokedUrls.push(u) } })

  let triggerIntersect!: (intersecting: boolean) => void
  class MockIntersectionObserver {
    private readonly cb: IntersectionObserverCallback
    constructor(cb: IntersectionObserverCallback) { this.cb = cb }
    observe(target: Element) {
      triggerIntersect = (isIntersecting: boolean) => {
        this.cb([{ isIntersecting, intersectionRatio: isIntersecting ? 1 : 0, target } as IntersectionObserverEntry], this as unknown as IntersectionObserver)
      }
    }
    disconnect() {}
    unobserve() {}
  }
  vi.stubGlobal('IntersectionObserver', MockIntersectionObserver)

  const fileSpy = vi.spyOn(gateway, 'file').mockImplementation(async () => new Response('png-bytes', { headers: { 'Content-Type': 'image/png' } }))
  gateway.profile = 'profile-a'

  try {
    const first = render(<GeneratedImage path="/assets-data/a/img1.png" />)
    // 尚未进入视口时不触发网络下载。
    expect(fileSpy).not.toHaveBeenCalled()
    triggerIntersect(true)
    const img = await screen.findByRole('img', { name: '生成的图片' })
    expect(img.getAttribute('src')).toBe('blob:img-1')
    expect(fileSpy).toHaveBeenCalledTimes(1)
    first.unmount()

    // 同 profile 再次渲染命中 LRU 缓存，不重复下载。
    const second = render(<GeneratedImage path="/assets-data/a/img1.png" />)
    expect((await screen.findByRole('img', { name: '生成的图片' })).getAttribute('src')).toBe('blob:img-1')
    expect(fileSpy).toHaveBeenCalledTimes(1)
    second.unmount()

    // 切换 profile 后按 profile 隔离，不共享旧 profile 的图片缓存。
    gateway.profile = 'profile-b'
    const third = render(<GeneratedImage path="/assets-data/a/img1.png" />)
    triggerIntersect(true)
    expect((await screen.findByRole('img', { name: '生成的图片' })).getAttribute('src')).toBe('blob:img-2')
    expect(fileSpy).toHaveBeenCalledTimes(2)
    third.unmount()

    // 登出/清空缓存时同步 revoke 全部 ObjectURL。
    expect(imageCache.size).toBe(2)
    await purgeAccountCaches()
    expect(imageCache.size).toBe(0)
    expect(revokedUrls).toEqual(expect.arrayContaining(['blob:img-1', 'blob:img-2']))
  } finally {
    URL.createObjectURL = originalCreate
    URL.revokeObjectURL = originalRevoke
  }
})

test('缓存秒开窗口期内 restoring=true 拦截 send/attach 绝不误建空白新会话，且恢复后保留输入正常发送', async () => {
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)
  authorizeAccountCaches(userA)
  await sessionCache.set('self-window-1', {
    runtimeId: 'rt-old',
    info: { model: 'gpt-6' },
    messages: [{ row_id: 1, role: 'assistant', text: '旧缓存第一集' }],
    latestRowId: 1,
    project: null,
    sources: []
  }, userA.profile)

  const rpcCalls: Array<{ method: string; params: unknown }> = []
  let resolveResume!: (value: unknown) => void
  const ws = new Workspace({
    profile: userA.profile,
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      rpcCalls.push({ method, params })
      if (method === 'session.resume') return new Promise<unknown>(resolve => { resolveResume = resolve })
      if (method === 'prompt.submit') return { accepted: true }
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      throw new Error(`不应调用 ${method}`)
    }) as Workspace['api']['rpc']
  })
  ws.connection.set('open')

  const opening = ws.open('self-window-1')
  // 秒开窗口内界面可读、允许输入草稿，但 preparing 必须为 true，阻止 send/attach 触发 session.create。
  expect(ws.navigation.get().loading).toBe(false)
  expect(ws.restoring.get()).toBe(true)
  expect(ws.preparing.get()).toBe(true)
  ws.editComposer({ text: '秒开时先写好的修改意见' })
  await ws.send()
  await ws.attach([new File(['原文'], 'note.txt', { type: 'text/plain' })])
  expect(rpcCalls.map(item => item.method)).toEqual(['session.resume'])

  // session.resume 返回真实 runtimeId 后，restoring 复位，草稿保留，再发送直接提交给真实会话且不建新会话。
  resolveResume({
    session_id: 'rt-live-1',
    stored_session_id: 'self-window-1',
    info: { model: 'gpt-6' },
    running: false,
    tool_results_complete: true,
    messages: [{ row_id: 1, role: 'assistant', text: '旧缓存第一集' }],
    message_count: 1
  })
  await opening
  expect(ws.restoring.get()).toBe(false)
  expect(ws.preparing.get()).toBe(false)
  expect(ws.composer.get().text).toBe('秒开时先写好的修改意见')

  await ws.send()
  expect(rpcCalls.some(item => item.method === 'session.create')).toBe(false)
  expect(rpcCalls.some(item => item.method === 'prompt.submit' && (item.params as { session_id?: string }).session_id === 'rt-live-1')).toBe(true)
})

test('不完整裁剪的 resume 报文绝不覆写完整自属缓存，含省略工具回执的缓存绝不走 since_row_id 短路', async () => {
  refreshCsrfToken('wave2-tool-guard-csrf')
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)
  authorizeAccountCaches(userA)

  const completeMessages = [
    { row_id: 1, role: 'user' as const, text: '生成第一集' },
    { row_id: 2, role: 'tool' as const, tool_call_id: 'call-1', name: 'drama_submit', content: { ok: true, saved: true, project: { id: 'p-full', stage: 'M3' } } }
  ]
  await sessionCache.set('self-tool-1', {
    runtimeId: 'rt-tool-1',
    info: {},
    messages: completeMessages,
    latestRowId: 2,
    project: { id: 'p-full', title: '完整稿件', stage: 'M3', artifacts: [] },
    sources: []
  }, userA.profile)

  let releaseMaterials!: () => void
  const ws = new Workspace({
    profile: userA.profile,
    materials: () => new Promise(resolve => {
      releaseMaterials = () => resolve({ project: null, sources: [] })
    }),
    rpc: (async method => {
      if (method === 'session.resume') {
        return {
          session_id: 'rt-tool-1',
          stored_session_id: 'self-tool-1',
          info: {},
          running: false,
          tool_results_complete: false,
          messages: [
            { row_id: 1, role: 'user', text: '生成第一集' },
            { row_id: 2, role: 'tool', tool_call_id: 'call-1', name: 'drama_submit', content: null, content_omitted: true }
          ],
          message_count: 2
        }
      }
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      return {}
    }) as Workspace['api']['rpc']
  })

  await ws.open('self-tool-1')
  // 即使在 loadMaterials 完成前切走，原完整缓存中的 tool 回执不得被含 content_omitted 的 resume 报文覆盖。
  const cachedAfterResume = sessionCache.getSync('self-tool-1', userA.profile)
  expect(cachedAfterResume?.messages[1].content).toEqual(completeMessages[1].content)
  ws.newConversation()
  releaseMaterials()

  // 若缓存自身含 content_omitted 工具回执，再次打开不得走 since_row_id 短路，必须全量补拉。
  await sessionCache.set('self-tool-omitted', {
    runtimeId: 'rt-om',
    info: {},
    messages: [
      { row_id: 1, role: 'user', text: '生成' },
      { row_id: 2, role: 'tool', tool_call_id: 'call-2', name: 'drama_submit', content: null, content_omitted: true }
    ],
    latestRowId: 2,
    project: null,
    sources: []
  }, userA.profile)

  const seenUrls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: URL | string) => {
    const urlStr = String(input)
    seenUrls.push(urlStr)
    if (urlStr === '/studio/session-documents') return new Response(JSON.stringify({ ok: true, project: null }), { status: 200 })
    return new Response(JSON.stringify({ messages: completeMessages, latest_row_id: 2 }), { status: 200 })
  }))
  const gw = new StudioGateway()
  gw.profile = userA.profile
  const ws2 = new Workspace({
    profile: userA.profile,
    materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
    rpc: (async method => {
      if (method === 'session.resume') {
        return {
          session_id: 'rt-om',
          stored_session_id: 'self-tool-omitted',
          info: {},
          running: false,
          tool_results_complete: false,
          messages: [
            { row_id: 1, role: 'user', text: '生成' },
            { row_id: 2, role: 'tool', tool_call_id: 'call-2', name: 'drama_submit', content: null, content_omitted: true }
          ],
          message_count: 2
        }
      }
      if (method === 'subagent.list') return { subagents: [] }
      if (method === 'session.events.since') return { events: [] }
      return {}
    }) as Workspace['api']['rpc']
  })
  await ws2.open('self-tool-omitted')
  await waitFor(() => expect(seenUrls.some(url => url.includes('/api/sessions/self-tool-omitted/messages'))).toBe(true))
  const msgUrl = seenUrls.find(url => url.includes('/api/sessions/self-tool-omitted/messages'))!
  expect(new URL(msgUrl).searchParams.get('since_row_id')).toBeNull()
})

test('首次连接前默认 profile 占位值不误清 AuthGate 刚授权的同归属缓存，真实切换 profile 时立即清空', async () => {
  const idb = createControllableIndexedDb()
  sessionCache.setIndexedDbFactoryForTest(idb.factory)
  class MockSocket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    readyState = 0
    constructor(_url: string) {
      super()
      queueMicrotask(() => { this.readyState = 1; this.dispatchEvent(new Event('open')) })
    }
    send() {}
    close() { this.readyState = 3; this.dispatchEvent(new Event('close')) }
  }
  vi.stubGlobal('WebSocket', MockSocket)

  authorizeAccountCaches(userA)
  await sessionCache.set('keep-me', { messages: [{ row_id: 1, role: 'user', text: '保留稿件' }], latestRowId: 1, project: null, sources: [] }, userA.profile)

  let bootstrapProfile = userA.profile
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ profile: bootstrapProfile, csrfToken: 'csrf-1' }), { status: 200 })))

  // 新建 StudioGateway（默认占位 profile='jubao-drama'）连上 userA.profile，不得误清刚授权的 userA 缓存。
  const gw = new StudioGateway()
  await gw.start()
  expect(sessionCache.isAuthorized(userA.profile)).toBe(true)
  expect(sessionCache.getSync('keep-me', userA.profile)?.messages[0].text).toBe('保留稿件')
  gw.stop()

  // 真实切到不同 profile 时立即清空缓存。
  gw.profile = userA.profile
  bootstrapProfile = userB.profile
  await gw.start()
  expect(sessionCache.memorySize).toBe(0)
  gw.stop()
})

test('登出清空全部账号级 localStorage 元数据键，仅保留纯设备级 UI 偏好键与外部键；冷启动切号自动清扫旧账号元数据', async () => {
  // 写入纯设备级 UI 偏好键与非本站键。
  localStorage.setItem('drama-studio:theme', 'dark')
  localStorage.setItem('drama-studio:skin', 'yaoye')
  localStorage.setItem('drama-studio:yaoye-intro', '1')
  localStorage.setItem('drama-studio:sidebar-width', '260')
  localStorage.setItem('drama-studio:inspector-width', '340')
  localStorage.setItem('drama-studio:release-notice:20261209-v2.8.2', 'read')
  localStorage.setItem('unrelated-app:key', 'keep-me')

  // 写入账号 A 的全部账号/profile/会话级元数据键与常规草稿键。
  const accountKeys = [
    `drama-studio:${userA.profile}:selected`,
    `drama-studio:${userA.profile}:unread-v1`,
    `drama-studio:${userA.id}:${userA.profile}:project-context`,
    `drama-studio:${userA.id}:${userA.profile}:project`,
    `drama-studio:preferences:v1:${JSON.stringify([userA.profile, 'session', 'sess-a1'])}`,
    `drama-studio:preferences:v1:${JSON.stringify([userA.profile, 'draft', null])}`,
    `drama-studio:composer-draft:v1:${JSON.stringify([userA.id, userA.profile, '1'])}`
  ]
  for (const key of accountKeys) localStorage.setItem(key, '{"sample":true}')

  // 1) 同账号冷启动鉴权保留本人全部账号元数据键。
  authorizeAccountCaches(userA)
  for (const key of accountKeys.filter(k => !k.endsWith(':project'))) {
    expect(localStorage.getItem(key)).toBe('{"sample":true}')
  }
  // 旧版已废弃的 :project 键顺带清扫。
  expect(localStorage.getItem(`drama-studio:${userA.id}:${userA.profile}:project`)).toBeNull()

  // 2) 登出（clearAuthentication -> purgeAccountCaches）清空全部账号级元数据键，设备级偏好与外部键全部保留。
  clearAuthentication()
  for (const key of accountKeys) {
    expect(localStorage.getItem(key)).toBeNull()
  }
  expect(localStorage.getItem('drama-studio:theme')).toBe('dark')
  expect(localStorage.getItem('drama-studio:skin')).toBe('yaoye')
  expect(localStorage.getItem('drama-studio:yaoye-intro')).toBe('1')
  expect(localStorage.getItem('drama-studio:sidebar-width')).toBe('260')
  expect(localStorage.getItem('drama-studio:inspector-width')).toBe('340')
  expect(localStorage.getItem('drama-studio:release-notice:20261209-v2.8.2')).toBe('read')
  expect(localStorage.getItem('unrelated-app:key')).toBe('keep-me')

  // 3) 共用电脑上若残留账号 A 的键，账号 B 冷启动鉴权时自动清扫账号 A 键并保留账号 B 键与设备偏好。
  localStorage.setItem(`drama-studio:${userA.profile}:selected`, 'sess-a1')
  localStorage.setItem(`drama-studio:preferences:v1:${JSON.stringify([userA.profile, 'session', 'sess-a1'])}`, '{"region":"中国"}')
  localStorage.setItem(`drama-studio:${userB.profile}:selected`, 'sess-b1')
  localStorage.setItem(`drama-studio:preferences:v1:${JSON.stringify([userB.profile, 'session', 'sess-b1'])}`, '{"region":"北美"}')
  authorizeAccountCaches(userB)
  expect(localStorage.getItem(`drama-studio:${userA.profile}:selected`)).toBeNull()
  expect(localStorage.getItem(`drama-studio:preferences:v1:${JSON.stringify([userA.profile, 'session', 'sess-a1'])}`)).toBeNull()
  expect(localStorage.getItem(`drama-studio:${userB.profile}:selected`)).toBe('sess-b1')
  expect(localStorage.getItem(`drama-studio:preferences:v1:${JSON.stringify([userB.profile, 'session', 'sess-b1'])}`)).toBe('{"region":"北美"}')
  expect(localStorage.getItem('drama-studio:theme')).toBe('dark')
})
