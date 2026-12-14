import { afterEach, expect, it, vi } from 'vitest'
import type { SessionListRow } from '../../../shared/src/gateway-contract.generated'
import { Workspace, type WorkspaceApi } from './workspace'

afterEach(() => localStorage.clear())

function fixture() {
  let stored: SessionListRow[] = [], sequence = 0
  const createParams: Array<Record<string, unknown> | undefined> = []
  const workspace = new Workspace({ profile: 'sidebar', materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.create') {
        createParams.push(params as Record<string, unknown> | undefined)
        const id = ++sequence
        return { session_id: `live-${id}`, stored_session_id: `saved-${id}`, info: {}, messages: [], message_count: 0 }
      }
      if (method === 'session.list') return { sessions: stored }
      throw new Error('侧栏验收不发起模型生成')
    }) as WorkspaceApi['rpc'] })
  return { workspace, createParams, save(rows: SessionListRow[]) { stored = rows } }
}

it('新对话获得真实创建回执后立即进入侧栏，不向 session.create 传 title 锁定首轮标题，数据库列表稍后追上时不重复或丢失', async () => {
  const { workspace, createParams, save } = fixture()
  workspace.editComposer({ text: '新剧本的人物分析' })
  await workspace.ensureSession()
  expect(createParams[0]).toBeDefined()
  expect(createParams[0]).not.toHaveProperty('title')
  expect(workspace.navigation.get().sessions).toMatchObject([{ id: 'saved-1', title: '新剧本的人物分析' }])
  workspace.receive({ type: 'session.title', session_id: 'live-1', payload: { title: '人物关系与核心期待' } })
  await workspace.refresh()
  expect(workspace.navigation.get().sessions[0].title).toBe('人物关系与核心期待')
  workspace.newConversation()
  await workspace.ensureSession()
  expect(createParams[1]).toBeDefined()
  expect(createParams[1]).not.toHaveProperty('title')
  expect(workspace.navigation.get().sessions.map(row => row.id)).toEqual(['saved-2', 'saved-1'])
  save([{ id: 'saved-1', title: '已保存的正式标题' }])
  await workspace.refresh()
  expect(workspace.navigation.get().sessions.map(row => row.id)).toEqual(['saved-2', 'saved-1'])
  expect(workspace.navigation.get().sessions[1].title).toBe('已保存的正式标题')
})

it('删除或退出账号后，尚未写入数据库的新对话不会被后续刷新重新显示', async () => {
  const { workspace } = fixture()
  await workspace.ensureSession()
  workspace.forgetConversation('saved-1')
  await workspace.refresh()
  expect(workspace.navigation.get().sessions).toEqual([])
  await workspace.ensureSession()
  expect(workspace.navigation.get().sessions.map(row => row.id)).toEqual(['saved-2'])
  workspace.reset()
  await workspace.refresh()
  expect(workspace.navigation.get().sessions).toEqual([])
})

it('其他对话或后台任务完成也更新列表，保持当前会话和未发送草稿', async () => {
  const { workspace, save } = fixture()
  workspace.session.set({ storedId: 'current', runtimeId: 'current-live', info: {} })
  workspace.conversation.set({ runtimeId: 'current-live', entries: [], running: false, error: '' })
  workspace.editComposer({ text: '不能被刷新覆盖的输入' })
  save([{ id: 'other', title: '另一段新对话' }])
  workspace.receive({ type: 'message.complete', session_id: 'other-live', payload: { text: '已完成' } })
  await vi.waitFor(() => expect(workspace.navigation.get().sessions.map(row => row.id)).toEqual(['other']))
  save([{ id: 'other', title: '后台完成后的标题' }])
  workspace.receive({ type: 'subagent.complete', session_id: 'other-live', payload: { subagent_id: 'child', status: 'completed' } })
  await vi.waitFor(() => expect(workspace.navigation.get().sessions[0].title).toBe('后台完成后的标题'))
  expect(workspace.session.get().storedId).toBe('current')
  expect(workspace.composer.get().text).toBe('不能被刷新覆盖的输入')
})

it('超过 100 条历史记录跨页拉取与后台重连同步时，保留第 101 条之后的对话且不回退已删除记录', async () => {
  const allRows: SessionListRow[] = Array.from({ length: 205 }, (_, index) => ({
    id: `chat-${index + 1}`,
    title: index === 187 ? '史迪仔分集剧本' : `对话-${index + 1}`,
    started_at: 1_700_000_000 - index
  }))
  const gates = new Map<number, () => void>()
  let holdSecondPage = true
  let failSecondPageOnce = false
  const workspace = new Workspace({
    profile: 'sidebar-pages',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.active_list') return { sessions: [] }
      if (method === 'session.list') {
        const { limit = 100, offset = 0 } = (params ?? {}) as { limit?: number; offset?: number }
        if (offset === 100 && holdSecondPage) {
          await new Promise<void>(resolve => { gates.set(offset, resolve) })
        }
        if (offset === 100 && failSecondPageOnce) {
          failSecondPageOnce = false
          throw new Error('短暂连接抖动')
        }
        return { sessions: allRows.slice(offset, offset + limit) }
      }
      throw new Error('分页测试不触发模型生成')
    }) as WorkspaceApi['rpc']
  })

  // 1. 首次后台加载：第 1 页返回后 loadingMore 为 true，放行后续分页后完整加载全部 205 条。
  await workspace.refresh({ background: true })
  expect(workspace.navigation.get().sessions).toHaveLength(100)
  expect(workspace.navigation.get().loadingMore).toBe(true)
  await vi.waitFor(() => expect(gates.has(100)).toBe(true))
  holdSecondPage = false
  gates.get(100)!()
  gates.clear()
  await vi.waitFor(() => expect(workspace.navigation.get().loadingMore).toBe(false))
  expect(workspace.navigation.get().sessions).toHaveLength(205)
  expect(workspace.navigation.get().sessions.some(row => row.title === '史迪仔分集剧本')).toBe(true)

  // 2. 后续定时同步：synchronize 等待全部分页完成后校准第 188 条（第 2 页）的消息数变化并重载当前会话。
  let resumedCount = 0
  const baseRpc = workspace.api.rpc.bind(workspace.api)
  workspace.api.rpc = (async (method, params) => {
    if (method === 'session.resume') {
      resumedCount++
      return { session_id: 'live-188', stored_session_id: String((params as { session_id: string }).session_id), info: {}, messages: [], message_count: 2 }
    }
    if (method === 'subagent.list') return { subagents: [], delegations: [] }
    if (method === 'session.events.since') return { events: [] }
    return baseRpc(method, params)
  }) as WorkspaceApi['rpc']
  workspace.session.set({ storedId: 'chat-188', runtimeId: 'live-188', info: {} })
  workspace.conversation.set({ runtimeId: 'live-188', entries: [], running: false, error: '' })
  allRows[0] = { ...allRows[0], title: '最新更新的首条对话' }
  allRows[187] = { ...allRows[187], message_count: 2 }
  await workspace.synchronize()
  expect(workspace.navigation.get().sessions).toHaveLength(205)
  expect(workspace.navigation.get().sessions[0].title).toBe('最新更新的首条对话')
  expect(workspace.navigation.get().sessions.some(row => row.title === '史迪仔分集剧本')).toBe(true)
  expect(workspace.navigation.get().loadingMore).toBe(false)
  expect(resumedCount).toBe(1)

  // 3. 分页拉取中途删除某条旧对话，放行后续分页且经历一次网络抖动自动重试后，已删对话不会复活。
  workspace.forgetConversation('chat-188')
  expect(workspace.navigation.get().sessions.some(row => row.id === 'chat-188')).toBe(false)
  failSecondPageOnce = true
  holdSecondPage = false
  await workspace.refresh({ background: true })
  await vi.waitFor(() => expect(workspace.navigation.get().loadingMore).toBe(false), { timeout: 2500 })
  expect(workspace.navigation.get().error).toBe('')
  expect(workspace.navigation.get().sessions).toHaveLength(204)
  expect(workspace.navigation.get().sessions.some(row => row.id === 'chat-188')).toBe(false)
})

it('分页拉取中途删除首条对话导致服务端偏移左移时，自动重扫一致快照，原第 101 条边界记录不丢失', async () => {
  const serverRows: SessionListRow[] = Array.from({ length: 305 }, (_, index) => ({
    id: `row-${index + 1}`,
    title: `剧集-${index + 1}`,
    started_at: 1_700_000_000 - index
  }))
  let releasePageTwo!: () => void
  let interceptOnce = true
  const workspace = new Workspace({
    profile: 'boundary-delete',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.active_list') return { sessions: [] }
      if (method === 'session.list') {
        const { limit = 100, offset = 0 } = (params ?? {}) as { limit?: number; offset?: number }
        if (offset === 100 && interceptOnce) {
          interceptOnce = false
          await new Promise<void>(resolve => { releasePageTwo = resolve })
        }
        return { sessions: serverRows.slice(offset, offset + limit) }
      }
      throw new Error('边界删除测试不触发生成')
    }) as WorkspaceApi['rpc']
  })

  const refreshing = workspace.refresh()
  await vi.waitFor(() => expect(releasePageTwo).toBeTypeOf('function'))
  // 模拟首页返回后服务端删除了第 1 条，原第 101 条（row-101）左移到下标 99
  serverRows.shift()
  workspace.forgetConversation('row-1')
  releasePageTwo()
  await refreshing

  const ids = workspace.navigation.get().sessions.map(r => r.id)
  expect(workspace.navigation.get().loadingMore).toBe(false)
  expect(ids).toHaveLength(304)
  expect(ids).not.toContain('row-1')
  expect(ids).toContain('row-101')
})

it('启动恢复等待项目列表期间若待恢复对话已被删除，不再调用 open 恢复已删会话', async () => {
  let releaseProjects!: () => void
  let resumed = false
  const workspace = new Workspace(
    {
      profile: 'restore-deleted',
      materials: async () => ({ project: null, sources: [] }),
      rpc: (async method => {
        if (method === 'session.active_list') return { sessions: [] }
        if (method === 'session.list') return { sessions: [{ id: 'to-delete', title: '待删对话' }] }
        if (method === 'model.options') return { providers: [] }
        if (method === 'session.resume') {
          resumed = true
          return { session_id: 'live', stored_session_id: 'to-delete', info: {}, messages: [], message_count: 0 }
        }
        throw new Error('不应发起其他请求')
      }) as WorkspaceApi['rpc']
    },
    {
      load: () => new Promise<void>(resolve => { releaseProjects = resolve }),
      selected: () => null,
      select: () => {},
      owner: () => null,
      attach: async () => true
    }
  )
  localStorage.setItem('drama-studio:restore-deleted:selected', 'to-delete')
  const initPromise = workspace.initialize(true)
  await vi.waitFor(() => expect(workspace.navigation.get().sessions.map(r => r.id)).toEqual(['to-delete']))
  workspace.forgetConversation('to-delete')
  releaseProjects()
  await initPromise
  expect(resumed).toBe(false)
  expect(workspace.session.get().storedId).toBe('')
})

it('分页重扫完成并回收删除标记后项目列表才返回，仍不会恢复已删除对话', async () => {
  const serverRows = Array.from({ length: 120 }, (_, i) => ({ id: `chat-${i + 1}`, title: `对话 ${i + 1}` }))
  let releaseProjects!: () => void
  let releaseSecondPage!: () => void
  let blockSecondPageOnce = true
  let resumed = false
  const workspace = new Workspace(
    {
      profile: 'restore-rescan-deleted',
      materials: async () => ({ project: null, sources: [] }),
      rpc: (async (method, params) => {
        if (method === 'session.active_list') return { sessions: [] }
        if (method === 'model.options') return { providers: [] }
        if (method === 'session.list') {
          const { limit = 100, offset = 0 } = (params ?? {}) as { limit?: number; offset?: number }
          if (offset === 100 && blockSecondPageOnce) {
            blockSecondPageOnce = false
            await new Promise<void>(resolve => { releaseSecondPage = resolve })
          }
          return { sessions: serverRows.slice(offset, offset + limit) }
        }
        if (method === 'session.resume') {
          resumed = true
          return { session_id: 'live', stored_session_id: 'chat-1', info: {}, messages: [], message_count: 0 }
        }
        throw new Error('不应发起其他请求')
      }) as WorkspaceApi['rpc']
    },
    {
      load: () => new Promise<void>(resolve => { releaseProjects = resolve }),
      selected: () => null,
      select: () => {},
      owner: () => null,
      attach: async () => true
    }
  )
  localStorage.setItem('drama-studio:restore-rescan-deleted:selected', 'chat-1')
  const initPromise = workspace.initialize(true)
  await vi.waitFor(() => expect(releaseSecondPage).toBeTypeOf('function'))
  // 在尾页等待时删除待恢复会话 chat-1，放行尾页触发完整重扫收走删除标记，最后再放行项目列表
  const idx = serverRows.findIndex(r => r.id === 'chat-1')
  serverRows.splice(idx, 1)
  workspace.forgetConversation('chat-1')
  releaseSecondPage()
  await vi.waitFor(() => expect(workspace.navigation.get().loadingMore).toBe(false))
  releaseProjects()
  await initPromise
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(resumed).toBe(false)
  expect(workspace.session.get().storedId).toBe('')
})

it('分页中途其他窗口更新第 150 条会话导致服务端活跃度重排时，检测跨页交叠重扫并完整保留全部 305 条', async () => {
  const serverRows = Array.from({ length: 305 }, (_, i) => ({
    id: `reorder-${i + 1}`,
    title: `会话 ${i + 1}`,
    message_count: 2
  }))
  let holdSecondPage = false
  let releaseSecondPage!: () => void
  const workspace = new Workspace({
    profile: 'reorder-guard',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.active_list') return { sessions: [] }
      if (method === 'session.list') {
        const { limit = 100, offset = 0 } = (params ?? {}) as { limit?: number; offset?: number }
        if (offset === 100 && holdSecondPage) {
          holdSecondPage = false
          await new Promise<void>(resolve => { releaseSecondPage = resolve })
        }
        return { sessions: serverRows.slice(offset, offset + limit) }
      }
      throw new Error('重排测试不触发生成')
    }) as WorkspaceApi['rpc']
  })

  // 先建立完整的 305 条已知列表
  await workspace.refresh()
  expect(workspace.navigation.get().sessions).toHaveLength(305)

  // 第二轮刷新在第一页返回后，其他窗口向原第 150 条追加消息使其跃升到服务端榜首，原第 100 条推入第二页产生交叠
  holdSecondPage = true
  const secondRefresh = workspace.refresh()
  await vi.waitFor(() => expect(releaseSecondPage).toBeTypeOf('function'))
  const movedIdx = serverRows.findIndex(r => r.id === 'reorder-150')
  const [moved] = serverRows.splice(movedIdx, 1)
  serverRows.unshift({ ...moved, message_count: 3 })
  releaseSecondPage()
  await secondRefresh

  const finalIds = workspace.navigation.get().sessions.map(r => r.id)
  expect(workspace.navigation.get().loadingMore).toBe(false)
  expect(finalIds).toHaveLength(305)
  expect(new Set(finalIds).size).toBe(305)
  expect(finalIds[0]).toBe('reorder-150')
  expect(finalIds).toContain('reorder-100')
})

it('旧同步请求迟到失败时不会覆盖新一轮初始化正在进行的尾页加载状态', async () => {
  const serverRows = Array.from({ length: 150 }, (_, i) => ({ id: `race-${i + 1}`, title: `竞态 ${i + 1}` }))
  let rejectStaleFirstPage!: (err: Error) => void
  let releaseFreshTailPage!: () => void
  let listCall = 0
  const workspace = new Workspace({
    profile: 'stale-sync-race',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method, params) => {
      if (method === 'session.active_list') return { sessions: [] }
      if (method === 'model.options') return { providers: [] }
      if (method === 'session.list') {
        const { limit = 100, offset = 0 } = (params ?? {}) as { limit?: number; offset?: number }
        listCall++
        if (listCall === 1 && offset === 0) {
          return await new Promise((_, reject) => { rejectStaleFirstPage = reject })
        }
        if (offset === 100) {
          await new Promise<void>(resolve => { releaseFreshTailPage = resolve })
        }
        return { sessions: serverRows.slice(offset, offset + limit) }
      }
      throw new Error('不应触发其他请求')
    }) as WorkspaceApi['rpc']
  })

  const staleSync = workspace.synchronize()
  await vi.waitFor(() => expect(rejectStaleFirstPage).toBeTypeOf('function'))

  const freshInit = workspace.initialize(false)
  await vi.waitFor(() => expect(releaseFreshTailPage).toBeTypeOf('function'))
  expect(workspace.navigation.get().loadingMore).toBe(true)

  // 让已被新初始化接管的旧同步首页失败，不得把新一轮 loadingMore 改回 false 或写入旧错误
  rejectStaleFirstPage(new Error('stale socket closed'))
  await staleSync
  expect(workspace.navigation.get().loadingMore).toBe(true)
  expect(workspace.navigation.get().error).toBe('')

  releaseFreshTailPage()
  await freshInit
  await vi.waitFor(() => expect(workspace.navigation.get().loadingMore).toBe(false))
  expect(workspace.navigation.get().historyIncomplete).toBe(false)
  expect(workspace.navigation.get().sessions).toHaveLength(150)
})
