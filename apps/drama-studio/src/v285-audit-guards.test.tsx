import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { $currentUser } from './accounts/api'
import { Inspector } from './components/Inspector'
import { loadCreativeMemory } from './lib/creative-memory'
import type { Artifact, ProjectSummary } from './lib/creative'
import { resolveLatestDocumentVersion } from './lib/document-versions'
import { StudioGateway, gateway } from './lib/gateway'
import { sessionCache } from './lib/session-cache'
import { $sidebar, clearSessionRootAliases, registerSessionRootAlias, sidebarSessionProjectId } from './lib/sidebar'
import { Workspace, workspace, type WorkspaceApi } from './store/workspace'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  clearSessionRootAliases()
  void sessionCache.purge()
  $currentUser.set(null)
  workspace.reset()
})

const testUser = {
  id: 'u-b14',
  username: 'writer',
  display_name: '编剧',
  role: 'employee' as const,
  profile: 'studio-u-b14',
  enabled: true,
  created_at: '2026-01-01T00:00:00Z',
  version: 1,
  activation_required: false
}

describe('V2.8.5 前端阻断项行为守卫（B14–B17 + 建议 #13）', () => {
  test('B14：压缩旋转 R->T 后，非默认项目与“最近”均保留原归属且发送/资料/删除一致', async () => {
    $currentUser.set(testUser)
    $sidebar.set({
      project: { title: '我的剧本', pinned: false, hidden: false },
      projects: [
        { id: 'default', title: '我的剧本', pinned: false, hidden: false },
        { id: 'proj-alpha', title: '古装悬疑项目', pinned: false, hidden: false }
      ],
      sessions: [
        // 反例：根与末端同时存在冲突元数据时，必须一律以规范根会话元数据为准（含根显式 null 优先于冲突末端）。
        { id: 'root-proj', projectId: 'proj-alpha' },
        { id: 'tip-proj', projectId: null },
        { id: 'root-recent', projectId: null },
        { id: 'tip-recent', projectId: 'proj-alpha' }
      ],
      canReveal: false,
      loaded: true,
      error: '',
      busy: false
    })

    const submittedTexts: string[] = []
    const api: WorkspaceApi = {
      profile: testUser.profile,
      materials: async () => ({ project: null, sources: [] }),
      rpc: (async (method: string, params: Record<string, unknown>) => {
        if (method === 'session.resume') {
          const sid = String(params.session_id)
          const tip = sid === 'root-proj' ? 'tip-proj' : 'tip-recent'
          return {
            session_id: `rt-${tip}`,
            stored_session_id: tip,
            running: false,
            info: { model: 'gpt-6.3-astra', provider: 'demo' },
            messages: [{ role: 'user', content: '上一轮' }],
            tool_results_complete: true
          }
        }
        if (method === 'prompt.submit') {
          submittedTexts.push(String(params.text || ''))
          return { accepted: true }
        }
        return { sessions: [], subagents: [], events: [] }
      }) as WorkspaceApi['rpc']
    }

    const ws = new Workspace(api, {
      load: async () => {},
      selected: () => null,
      select: () => {},
      owner: id => sidebarSessionProjectId(id),
      attach: async () => true
    })
    ws.navigation.set({
      sessions: [
        { id: 'root-proj', resolved_id: 'tip-proj', title: '项目对话', source: 'web', started_at: 1, message_count: 2 },
        { id: 'root-recent', resolved_id: 'tip-recent', title: '独立对话', source: 'web', started_at: 2, message_count: 2 }
      ],
      loading: false,
      error: ''
    })

    // 1) 非默认项目压缩后恢复并发送：信封必须携带 proj-alpha，不得退化为 default。
    await ws.open('root-proj')
    expect(ws.session.get().storedId).toBe('tip-proj')
    ws.editComposer({ text: '继续写第二集' })
    await ws.send()
    expect(submittedTexts[0]).toContain('proj-alpha')
    expect(submittedTexts[0]).not.toContain('"project_id": "default"')

    // 2) “最近”（projectId: null）压缩后恢复并发送：不得退化为 default。
    ws.conversation.set({ ...ws.conversation.get(), running: false })
    await ws.open('root-recent')
    expect(ws.session.get().storedId).toBe('tip-recent')
    ws.editComposer({ text: '独立对话续写' })
    await ws.send()
    expect(submittedTexts[1]).not.toContain('default')

    // 3) 创作资料（creative-memory）按末端 T 请求时同样解析到原项目与 standalone。
    const memoryBodies: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn(async (_input: URL | string, init?: RequestInit) => {
      memoryBodies.push(JSON.parse(String(init?.body || '{}')))
      return new Response(JSON.stringify({ scope: 'ok', pending_extraction: false, requirements: [], bible: [], categories: { core: {}, notes: {} }, requirement_categories: [] }), { status: 200 })
    }))
    registerSessionRootAlias('tip-proj', 'root-proj')
    registerSessionRootAlias('tip-recent', 'root-recent')
    await loadCreativeMemory('tip-proj')
    await loadCreativeMemory('tip-recent')
    expect(memoryBodies[0]).toMatchObject({ session_id: 'tip-proj', project_id: 'proj-alpha' })
    expect(memoryBodies[1]).toMatchObject({ session_id: 'tip-recent', standalone: true })

    // 4) 删除根会话 root-recent 时，必须同步清理正在打开的压缩末端 tip-recent。
    ws.forgetConversation('root-recent')
    expect(ws.session.get().storedId).toBe('')
    expect(ws.navigation.get().sessions.some(row => row.id === 'root-recent' || row.resolved_id === 'tip-recent')).toBe(false)
  })

  test('B15：缓存预填后双击、主动重开期间发送、完成事件先于快照及失败后重试均不越界', async () => {
    $currentUser.set(testUser)
    sessionCache.authorize(testUser)
    await sessionCache.set('s-b15', {
      runtimeId: 'rt-old',
      info: { model: 'm1', provider: 'p1' },
      messages: [{ role: 'user', content: '历史提问' }, { role: 'assistant', content: '历史回复' }],
      latestRowId: 2,
      project: null,
      sources: []
    }, testUser.profile)

    const resolvers: Array<(v: unknown) => void> = []
    const rejectors: Array<(e: Error) => void> = []
    const rpcCalls: string[] = []
    const api: WorkspaceApi = {
      profile: testUser.profile,
      materials: async () => ({ project: null, sources: [] }),
      rpc: (async (method: string) => {
        rpcCalls.push(method)
        if (method === 'session.resume') {
          return new Promise<unknown>((resolve, reject) => {
            resolvers.push(resolve)
            rejectors.push(reject)
          })
        }
        return { subagents: [], events: [] }
      }) as WorkspaceApi['rpc']
    }
    const ws = new Workspace(api)

    // 1) 首次点击走缓存预填，立即双击同一会话：restoring 必须持续为 true，绝不能走 session.create。
    const open1 = ws.open('s-b15')
    expect(ws.restoring.get()).toBe(true)
    const open2 = ws.open('s-b15')
    expect(ws.restoring.get()).toBe(true)
    ws.editComposer({ text: '恢复期间尝试发送' })
    await ws.send()
    expect(rpcCalls).not.toContain('prompt.submit')
    expect(rpcCalls).not.toContain('session.create')

    // 2) 恢复失败后，runtimeId 为空但 storedId 非空：ensureSession 拒绝新建，重试 open 可恢复。
    rejectors[0](new Error('abandoned'))
    rejectors[1](new Error('network fail'))
    await Promise.allSettled([open1, open2])
    await expect(ws.ensureSession()).rejects.toThrow(/尚未完成恢复/)
    expect(rpcCalls).not.toContain('session.create')

    const open3 = ws.open('s-b15')
    resolvers[2]({
      session_id: 'rt-live',
      stored_session_id: 's-b15',
      running: true,
      info: { model: 'm1', provider: 'p1' },
      messages: [{ role: 'user', content: '历史提问' }],
      tool_results_complete: true
    })
    await open3
    expect(ws.session.get().runtimeId).toBe('rt-live')

    // 3) 主动重开当前正在流式生成的会话：同条回复上新增增量“乙”（条数不变、仍 running=true）早于旧快照到达，
    //    迟到的旧快照绝不能把正文从“甲乙”回退为“甲”，且后续增量“丙”继续正确追加！
    ws.conversation.set({
      runtimeId: 'rt-live',
      entries: [
        { id: 'u-1', role: 'user', text: '历史提问', calls: [] },
        { id: 'a-1', role: 'assistant', text: '甲', calls: [], pending: true }
      ],
      running: true,
      error: ''
    })
    const reopenStream = ws.open('s-b15')
    expect(ws.restoring.get()).toBe(true)
    ws.receive({ type: 'message.delta', session_id: 'rt-live', payload: { text: '乙' } })
    resolvers[3]({
      session_id: 'rt-live',
      stored_session_id: 's-b15',
      running: true,
      info: { model: 'm1', provider: 'p1' },
      messages: [{ role: 'user', content: '历史提问' }],
      inflight: { assistant: '甲' },
      tool_results_complete: true
    })
    await reopenStream
    expect(ws.conversation.get().entries.find(entry => entry.role === 'assistant')?.text).toBe('甲乙')
    ws.receive({ type: 'message.delta', session_id: 'rt-live', payload: { text: '丙' } })
    ws.receive({ type: 'message.complete', session_id: 'rt-live', payload: { text: '甲乙丙', status: 'complete' } })
    expect(ws.conversation.get().running).toBe(false)
    expect(ws.conversation.get().entries.some(entry => entry.text === '甲乙丙')).toBe(true)
  })

  test('B16：局部回执/空项目不发 304 条件请求；仅有缓存完整项目命中 304 时仍回填资料栏', async () => {
    $currentUser.set(testUser)
    sessionCache.authorize(testUser)

    const fullProject: ProjectSummary = {
      id: 'p-1',
      title: '双稿项目',
      stage: 'M1',
      agentId: 'coauthor-2-2',
      artifacts: [
        { id: 'doc-1', name: '第1集', kind: 'result', content: '第一集全文', contentSha256: 'sha1' },
        { id: 'doc-2', name: '第2集', kind: 'result', content: '第二集全文', contentSha256: 'sha2' }
      ]
    }
    const partialProject: ProjectSummary = { ...fullProject, artifacts: [fullProject.artifacts[0]] }

    const seenIfNoneMatch: string[] = []
    let docRespMode: '200-full' | '304' = '200-full'
    vi.stubGlobal('fetch', vi.fn(async (input: URL | string, init?: RequestInit) => {
      const urlStr = String(input)
      const headers = (init?.headers ?? {}) as Record<string, string>
      if (urlStr === '/studio/session-documents') {
        seenIfNoneMatch.push(headers['If-None-Match'] || '')
        if (docRespMode === '304') {
          return new Response(null, { status: 304, headers: { ETag: '"etag-2docs"' } })
        }
        return new Response(JSON.stringify({
          ok: true,
          revision: 'rev-2docs',
          project: {
            id: 'p-1',
            title: '双稿项目',
            stage: 'M1',
            agent_id: 'coauthor-2-2',
            artifacts: [
              { id: 'doc-1', name: '第1集', content: '第一集全文', content_sha256: 'sha1' },
              { id: 'doc-2', name: '第2集', content: '第二集全文', content_sha256: 'sha2' }
            ]
          }
        }), { status: 200, headers: { ETag: '"etag-2docs"' } })
      }
      return new Response(JSON.stringify({ messages: [] }), { status: 200 })
    }))

    const gw = new StudioGateway()
    gw.profile = testUser.profile
    const ws = new Workspace({
      profile: testUser.profile,
      materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
      rpc: (async () => ({})) as WorkspaceApi['rpc']
    })

    // 1) 内存只有局部 1 份回执或空项目壳（从未有完整 /session-documents 元信息）-> 不得携带 If-None-Match，拿到 200 两份稿件。
    ws.session.set({ storedId: 's-b16', runtimeId: 'rt-b16', info: {} })
    ws.project.set(partialProject)
    await ws.loadMaterials(ws.session.get(), [], { documentsOnly: true })
    expect(seenIfNoneMatch[0]).toBe('')
    expect(ws.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-1', 'doc-2'])

    // 2) 模拟空项目：仍不发 If-None-Match。
    ws.session.set({ storedId: 's-b16-empty', runtimeId: 'rt-b16-e', info: {} })
    ws.project.set({ id: 'p-e', title: '空', stage: 'M0', agentId: 'coauthor-2-2', artifacts: [] })
    await ws.loadMaterials(ws.session.get(), [], { documentsOnly: true })
    expect(seenIfNoneMatch[1]).toBe('')

    // 3) B16 跨实例反例：缓存里展示项目只有局部 1 稿，独立 documentsProject 有完整 2 稿且带 ETag ->
    //    sessionCache.set 必须完整落盘 documentsComplete + documentsProject，新工作区实例收到 304 后必须恢复全部 2 稿！
    await sessionCache.set('s-b16-304', {
      runtimeId: 'rt-b16-304',
      info: {},
      messages: [],
      latestRowId: null,
      documentsRevision: 'rev-2docs',
      documentsEtag: '"etag-2docs"',
      documentsComplete: true,
      documentsProject: fullProject,
      project: partialProject,
      sources: []
    }, testUser.profile)
    const persisted = sessionCache.getSync('s-b16-304', testUser.profile)
    expect(persisted?.documentsComplete).toBe(true)
    expect(persisted?.documentsProject?.artifacts.map(a => a.id)).toEqual(['doc-1', 'doc-2'])

    const ws2 = new Workspace({
      profile: testUser.profile,
      materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
      rpc: (async () => ({})) as WorkspaceApi['rpc']
    })
    ws2.session.set({ storedId: 's-b16-304', runtimeId: 'rt-b16-304', info: {} })
    ws2.project.set(null)
    docRespMode = '304'
    await ws2.loadMaterials(ws2.session.get(), [], { documentsOnly: true })
    expect(seenIfNoneMatch[2]).toBe('"etag-2docs"')
    expect(ws2.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-1', 'doc-2'])

    // 4) 缺少 documentsComplete=true 的旧缓存：不得发 If-None-Match，强制走 200 拉取完整双稿。
    await sessionCache.set('s-b16-legacy', {
      runtimeId: 'rt-b16-leg',
      info: {},
      messages: [],
      latestRowId: null,
      documentsRevision: 'rev-old',
      documentsEtag: '"etag-old"',
      project: partialProject,
      sources: []
    }, testUser.profile)
    ws2.session.set({ storedId: 's-b16-legacy', runtimeId: 'rt-b16-leg', info: {} })
    ws2.project.set(null)
    docRespMode = '200-full'
    await ws2.loadMaterials(ws2.session.get(), [], { documentsOnly: true })
    expect(seenIfNoneMatch[3]).toBe('')
    expect(ws2.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-1', 'doc-2'])
  })

  test('B17：稿件预览跨编号跟随新版整体替换不继承旧 Word，摘要不符/多分支/循环引用安全停留', async () => {
    const docA: Artifact = {
      id: 'doc-a',
      name: '第1集 初稿',
      kind: 'result',
      content: '旧版正文 A',
      contentSha256: 'sha-a',
      downloadPath: '/data/doc-a.docx',
      downloadName: '第1集 初稿.docx',
      downloadFormat: 'docx',
      contentVerified: true
    }
    const docB: Artifact = {
      id: 'doc-b',
      name: '第1集 修订稿',
      kind: 'result',
      content: '新版正文 B（尚未导出 Word）',
      contentSha256: 'sha-b',
      previousDocumentId: 'doc-a',
      previousContentSha256: 'sha-a'
    }
    // 1) 合法唯一后继：跨编号跟随到 B，且绝不保留 A 的 downloadPath。
    const resolved = resolveLatestDocumentVersion(docA, [docA, docB])
    expect(resolved?.crossedId).toBe(true)
    expect(resolved?.artifact.id).toBe('doc-b')
    expect(resolved?.artifact.downloadPath).toBeUndefined()

    // 2) 摘要不符 -> 不跟随。
    const badHash = { ...docB, previousContentSha256: 'sha-wrong' }
    expect(resolveLatestDocumentVersion(docA, [docA, badHash])?.artifact.id).toBe('doc-a')

    // 3) 两条分支 -> 不任选其一，停在 A。
    const branch2 = { ...docB, id: 'doc-c', name: '分支 C' }
    expect(resolveLatestDocumentVersion(docA, [docA, docB, branch2])?.artifact.id).toBe('doc-a')

    // 4) 循环引用 A -> B -> A -> 回退到起点 A，不死循环。
    const cycA = { ...docA, previousDocumentId: 'doc-b', previousContentSha256: 'sha-b' }
    expect(resolveLatestDocumentVersion(cycA, [cycA, docB])?.artifact.id).toBe('doc-a')

    // 5) 真实渲染 Inspector：预览显示 B，点击下载必须走 B 的源稿而非下载 A 的旧 Word！
    const fileSpy = vi.spyOn(gateway, 'file')
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const createdBlobs: Blob[] = []
    const createUrl = vi.spyOn(URL, 'createObjectURL').mockImplementation((obj: Blob | MediaSource) => {
      if (obj instanceof Blob) createdBlobs.push(obj)
      return 'blob:mock-b'
    })
    workspace.session.set({ storedId: 's-b17', runtimeId: 'rt-b17', info: {} })
    workspace.project.set({ id: 'p-b17', title: '测试', stage: 'M1', agentId: 'coauthor-2-2', artifacts: [docA, docB] })

    render(<Inspector selected={docA} onSelect={() => {}} onClose={() => {}} />)
    expect(screen.getByText('第1集 修订稿')).toBeTruthy()
    expect(screen.getByText(/新版正文 B/)).toBeTruthy()
    const dlButton = screen.getByRole('button', { name: '下载源稿' })
    fireEvent.click(dlButton)
    await waitFor(() => expect(anchorClick).toHaveBeenCalled())
    expect(fileSpy).not.toHaveBeenCalled()
    expect(createUrl).toHaveBeenCalled()
    expect(createdBlobs).toHaveLength(1)
    expect(await createdBlobs[0].text()).toBe(docB.content)
  })

  test('建议 #13：流式 message.delta 按 payload.text 合并无序号增量，带序号事件保留逐条去重', () => {
    vi.useFakeTimers()
    const ws = new Workspace({
      profile: 'p1',
      materials: async () => ({ project: null, sources: [] }),
      rpc: (async () => ({})) as WorkspaceApi['rpc']
    })
    ws.session.set({ storedId: 's-13', runtimeId: 'rt-13', info: {} })
    ws.conversation.set({ runtimeId: 'rt-13', entries: [], running: true, error: '' })

    ws.receive({ type: 'message.delta', session_id: 'rt-13', payload: { text: '第' } })
    ws.receive({ type: 'message.delta', session_id: 'rt-13', payload: { text: '一' } })
    ws.receive({ type: 'message.delta', session_id: 'rt-13', payload: { text: '章' } })
    // 带 seq 的重复事件必须逐条去重而非错误合并。
    ws.receive({ type: 'message.delta', session_id: 'rt-13', seq: 7, epoch: '1', payload: { text: '！' } })
    ws.receive({ type: 'message.delta', session_id: 'rt-13', seq: 7, epoch: '1', payload: { text: '！' } })

    vi.advanceTimersByTime(50)
    const assistant = ws.conversation.get().entries.find(entry => entry.role === 'assistant')
    expect(assistant?.text).toBe('第一章！')
  })

  test('V2.8.6：首轮新会话仍在 pendingSessions 中收到 message.complete 时，仍立即刷新右侧创作资料', async () => {
    const materialCalls: Array<{ id: string; documentsOnly?: boolean }> = []
    const savedProject: ProjectSummary = {
      id: 'agent-documents',
      title: '老茶厂',
      stage: 'M1',
      agentId: 'oa6-1',
      artifacts: [
        { id: 'doc-first', name: '《退婚后我继承了老茶厂》核心人物设定', kind: 'result', content: '人物设定全文', downloadPath: '/assets-data/abc/doc.docx', downloadName: '核心人物设定_第1版.docx', downloadFormat: 'docx' }
      ]
    }
    const ws = new Workspace({
      profile: 'p-v286',
      materials: async (id, _prefetched, options) => {
        materialCalls.push({ id, documentsOnly: options?.documentsOnly })
        return { project: savedProject, sources: [] }
      },
      rpc: (async (method: string) => {
        if (method === 'session.list') return { sessions: [] }
        if (method === 'session.active_list') return { sessions: [] }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws.session.set({ storedId: 's-new-first', runtimeId: 'rt-new-first', info: {} })
    ;(ws as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-new-first', {
      id: 's-new-first', title: '老茶厂', source: 'web', started_at: Date.now() / 1000, message_count: 1
    })

    await ws.synchronize({ materials: true, lightMaterials: true, firstPageOnly: true, refreshProjects: false })

    expect(materialCalls).toEqual([{ id: 's-new-first', documentsOnly: true }])
    expect(ws.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-first'])
  })

  test('B8：首轮显式刷新与后台会话恢复重叠时仍刷新资料，早退保留意图且切会话不串台', async () => {
    const materialCalls: Array<{ id: string; documentsOnly?: boolean }> = []
    let resolveResume!: (val: unknown) => void
    let resumeCount = 0
    const savedProject: ProjectSummary = {
      id: 'agent-documents',
      title: '老茶厂',
      stage: 'M1',
      agentId: 'oa6-1',
      artifacts: [
        { id: 'doc-b8', name: '核心人物设定', kind: 'result', content: '设定全文', downloadPath: '/assets-data/b8/doc.docx', downloadName: '核心人物设定.docx', downloadFormat: 'docx' }
      ]
    }
    const ws = new Workspace({
      profile: 'p-b8',
      materials: async (id, _prefetched, options) => {
        materialCalls.push({ id, documentsOnly: options?.documentsOnly })
        return { project: savedProject, sources: [] }
      },
      rpc: (async (method: string) => {
        if (method === 'session.list') return { sessions: [] }
        if (method === 'session.active_list') return { sessions: [] }
        if (method === 'session.resume') {
          resumeCount += 1
          if (resumeCount === 1) {
            return await new Promise<unknown>(resolve => { resolveResume = resolve })
          }
          if (resumeCount === 2) {
            return { session_id: 'rt-b8', stored_session_id: 's-b8', info: {}, messages: [], running: false }
          }
          return { session_id: 'rt-b8-other', stored_session_id: 's-b8-other', info: {}, messages: [], running: false }
        }
        if (method === 'subagent.list') return { subagents: [], delegations: [] }
        if (method === 'session.events.since') return { events: [], epoch: '1' }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws.session.set({ storedId: 's-b8', runtimeId: 'rt-b8', info: {} })
    ws.conversation.set({ runtimeId: 'rt-b8', entries: [], running: false, error: '' })
    ;(ws as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-b8', {
      id: 's-b8', title: '老茶厂', source: 'web', started_at: Date.now() / 1000, message_count: 1
    })

    // 1) 后台恢复期间收到同一运行会话新事件导致提前退出时，必须保留 materials 刷新意图。
    const sync1 = ws.synchronize({ restore: true, materials: true, lightMaterials: true, firstPageOnly: true, refreshProjects: false })
    await waitFor(() => expect(resolveResume).toBeTypeOf('function'))
    ws.receive({ type: 'message.complete', session_id: 'rt-b8', payload: { text: '已完成' } })
    resolveResume({ session_id: 'rt-b8', stored_session_id: 's-b8', info: {}, messages: [], running: false })
    await sync1
    expect(materialCalls).toEqual([])

    // 2) 下一次后台恢复顺利完成时，即使 s-b8 仍在 pendingSessions，也要用最新标识刷一次轻量资料。
    await ws.synchronize({ firstPageOnly: true, refreshProjects: false })
    expect(materialCalls).toEqual([{ id: 's-b8', documentsOnly: true }])
    await waitFor(() => expect(ws.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-b8']))

    // 3) 切换到另一会话时，旧会话残余待刷新意图不得串带到新会话。
    ;(ws as unknown as { materialsRefreshPending: string }).materialsRefreshPending = 's-b8'
    ;(ws as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-b8-other', {
      id: 's-b8-other', title: '新会话', source: 'web', started_at: Date.now() / 1000, message_count: 1
    })
    await ws.open('s-b8-other')
    expect(materialCalls).toEqual([{ id: 's-b8', documentsOnly: true }])
  })

  test('A3：首轮 pending 会话收到 404 不误弹错误并待列表确认后补读，其余错误照常展示', async () => {
    let phase: '404' | 'ok' | '500' = '404'
    let listHasSession = false
    const materialCalls: string[] = []
    const ws = new Workspace({
      profile: 'p-a3',
      materials: async (id) => {
        materialCalls.push(id)
        if (phase === '404') throw Object.assign(new Error('not found'), { status: 404 })
        if (phase === '500') throw Object.assign(new Error('boom'), { status: 500 })
        return {
          project: { id: 'agent-documents', title: '新会话', stage: 'M1', agentId: 'oa6-1', artifacts: [{ id: 'doc-a3', name: '稿件', kind: 'result', content: '内容' }] },
          sources: []
        }
      },
      rpc: (async (method: string) => {
        if (method === 'session.list') {
          return { sessions: listHasSession ? [{ id: 's-a3', title: '新会话', source: 'web', started_at: 1, message_count: 2 }] : [] }
        }
        if (method === 'session.active_list') return { sessions: [] }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws.session.set({ storedId: 's-a3', runtimeId: 'rt-a3', info: {} })
    ;(ws as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-a3', {
      id: 's-a3', title: '新会话', source: 'web', started_at: 1, message_count: 1
    })

    await ws.loadMaterials(ws.session.get(), undefined, { documentsOnly: true })
    expect(ws.materialError.get()).toBe('')

    // 列表首次确认该 ID 后自动补读一次，并成功回填右侧资料。
    phase = 'ok'
    listHasSession = true
    await ws.refresh({ firstPageOnly: true })
    await waitFor(() => expect(ws.project.get()?.artifacts.map(a => a.id)).toEqual(['doc-a3']))
    expect(materialCalls).toEqual(['s-a3', 's-a3'])
    expect(ws.materialError.get()).toBe('')

    // 非 404 错误照常展示错误提示。
    phase = '500'
    await ws.loadMaterials(ws.session.get(), undefined, { documentsOnly: true })
    expect(ws.materialError.get()).toContain('部分历史资料暂未读取')
  })

  test('B8 & A3 复审回归：切模型期间保留同会话刷新、排队刷新不串台到另一会话、列表确认与显式刷新合并为单次读取', async () => {
    // 1) 切模型在途触发 synchronize({restore:true, materials:true})，切模型结束后普通 restore 仍消费该刷新。
    const calls1: Array<{ id: string; documentsOnly?: boolean }> = []
    let resolveModelSet!: (val: unknown) => void
    const ws1 = new Workspace({
      profile: 'p-b8-r2-1',
      materials: async (id, _p, opts) => {
        calls1.push({ id, documentsOnly: opts?.documentsOnly })
        return { project: null, sources: [] }
      },
      rpc: (async (method: string) => {
        if (method === 'config.set') return await new Promise<unknown>(r => { resolveModelSet = r })
        if (method === 'session.list') return { sessions: [] }
        if (method === 'session.active_list') return { sessions: [] }
        if (method === 'session.resume') return { session_id: 'rt-m1', stored_session_id: 's-m1', info: { model: 'm2', provider: 'p' }, messages: [], running: false }
        if (method === 'subagent.list') return { subagents: [], delegations: [] }
        if (method === 'session.events.since') return { events: [], epoch: '1' }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws1.connection.set('open')
    ws1.models.set({ providers: [{ slug: 'p', name: 'P', models: ['m1', 'm2'] }] } as never)
    ws1.session.set({ storedId: 's-m1', runtimeId: 'rt-m1', info: { model: 'm1', provider: 'p' } })
    ;(ws1 as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-m1', {
      id: 's-m1', title: 'T', source: 'web', started_at: 1, message_count: 1
    })
    const switchPromise = ws1.selectModel('m2', 'p')
    await waitFor(() => expect(resolveModelSet).toBeTypeOf('function'))
    await ws1.synchronize({ restore: true, materials: true, lightMaterials: true, firstPageOnly: true, refreshProjects: false })
    expect(calls1).toEqual([])
    resolveModelSet({ key: 'model', value: 'm2', info: { model: 'm2', provider: 'p' } })
    await switchPromise
    await ws1.synchronize({ restore: true, firstPageOnly: true, refreshProjects: false })
    expect(calls1).toEqual([{ id: 's-m1', documentsOnly: true }])

    // 2) 甲后台恢复在途收到甲的 message.complete 排队后，切到乙并放行甲，乙不得收到甲触发的资料请求。
    const calls2: Array<{ id: string; documentsOnly?: boolean }> = []
    let resolveResumeA!: (val: unknown) => void
    const ws2 = new Workspace({
      profile: 'p-b8-r2-2',
      materials: async (id, _p, opts) => {
        calls2.push({ id, documentsOnly: opts?.documentsOnly })
        return { project: null, sources: [] }
      },
      rpc: (async (method: string, params: Record<string, unknown>) => {
        if (method === 'session.list') return { sessions: [] }
        if (method === 'session.active_list') return { sessions: [] }
        if (method === 'session.resume') {
          if (params.session_id === 's-a') return await new Promise<unknown>(r => { resolveResumeA = r })
          return { session_id: 'rt-b', stored_session_id: 's-b', info: {}, messages: [], running: false }
        }
        if (method === 'subagent.list') return { subagents: [], delegations: [] }
        if (method === 'session.events.since') return { events: [], epoch: '1' }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws2.session.set({ storedId: 's-a', runtimeId: 'rt-a', info: {} })
    ;(ws2 as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-a', {
      id: 's-a', title: 'A', source: 'web', started_at: 1, message_count: 1
    })
    ;(ws2 as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-b', {
      id: 's-b', title: 'B', source: 'web', started_at: 2, message_count: 1
    })
    const syncA = ws2.synchronize({ restore: true, firstPageOnly: true, refreshProjects: false })
    await waitFor(() => expect(resolveResumeA).toBeTypeOf('function'))
    ws2.receive({ type: 'message.complete', session_id: 'rt-a', payload: { text: '甲完成' } })
    await ws2.open('s-b')
    resolveResumeA({ session_id: 'rt-a', stored_session_id: 's-a', info: {}, messages: [], running: false })
    await syncA
    await new Promise(resolve => setTimeout(resolve, 20))
    expect(calls2).toEqual([])

    // 3) A3：首次 404 后，若列表首次确认恰由显式轻量刷新触发，总计只发 1 次 404 + 1 次补读（共 2 次，不再发第 3 次）。
    let a3Step = 0
    const a3Calls: string[] = []
    let a3Listed = false
    const ws3 = new Workspace({
      profile: 'p-a3-r2',
      materials: async (id) => {
        a3Calls.push(id)
        a3Step++
        if (a3Step === 1) throw Object.assign(new Error('not found'), { status: 404 })
        return { project: null, sources: [] }
      },
      rpc: (async (method: string) => {
        if (method === 'session.list') return { sessions: a3Listed ? [{ id: 's-a3-coalesce', title: 'C', source: 'web', started_at: 1, message_count: 2 }] : [] }
        if (method === 'session.active_list') return { sessions: [] }
        return {}
      }) as WorkspaceApi['rpc']
    })
    ws3.session.set({ storedId: 's-a3-coalesce', runtimeId: 'rt-a3-c', info: {} })
    ;(ws3 as unknown as { pendingSessions: Map<string, unknown> }).pendingSessions.set('s-a3-coalesce', {
      id: 's-a3-coalesce', title: 'C', source: 'web', started_at: 1, message_count: 1
    })
    await ws3.synchronize({ materials: true, lightMaterials: true, firstPageOnly: true, refreshProjects: false })
    expect(a3Calls).toEqual(['s-a3-coalesce'])
    expect(ws3.materialError.get()).toBe('')
    a3Listed = true
    await ws3.synchronize({ materials: true, lightMaterials: true, firstPageOnly: true, refreshProjects: false })
    expect(a3Calls).toEqual(['s-a3-coalesce', 's-a3-coalesce'])
  })
})
