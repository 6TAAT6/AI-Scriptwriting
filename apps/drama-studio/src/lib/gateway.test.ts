import { afterEach, expect, it, vi } from 'vitest'
import { gateway, StudioGateway } from './gateway'
import { disconnectWorkspace, Workspace } from '../store/workspace'
import { startWorkspaceSync, stopWorkspaceSync } from '../store/workspace-sync'
import { JsonRpcRequestChannel, type ServerRequest } from '../../../shared/src/json-rpc-channel'
import { clearAuthentication, clearPreloadedBootstrap, consumePreloadedBootstrap, loadCurrentUser, login, refreshCsrfToken } from '../accounts/api'

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

it('缺少文案的失败响应仍显示可读提示并保留错误状态', async () => {
  const channel = new JsonRpcRequestChannel()
  let outgoing: { id: string } | undefined
  channel.attach({ send: text => { outgoing = JSON.parse(text) } })
  const result = channel.request('session.list').catch(error => error)
  channel.handleFrame(JSON.stringify({ jsonrpc: '2.0', id: outgoing!.id, error: { code: 503 } }))
  const error = await result
  channel.detach(new Error('测试结束'))
  expect(error).toBeInstanceOf(Error)
  expect(error).toMatchObject({ code: 503, message: expect.stringMatching(/[\u3400-\u9fff]/) })
})

it.each(['materials', 'file'] as const)('旧账号迟到的 %s 请求401不能退出新账号', async method => {
  const pending: ((value: Response) => void)[] = []
  vi.stubGlobal('fetch', () => new Promise<Response>(resolve => { pending.push(resolve) }))
  const gateway = new StudioGateway()
  gateway.profile = 'account-a'
  const expired = vi.fn()
  window.addEventListener('studio:auth-expired', expired)
  try {
    const reading = method === 'materials' ? gateway.materials('session-a') : gateway.file('/old-script.md', 'session-a')
    gateway.stop()
    gateway.profile = 'account-b'
    for (const resolve of pending) resolve(new Response('{}', { status: 401 }))
    await expect(reading).rejects.toThrow()
    expect(expired).not.toHaveBeenCalled()
  } finally { window.removeEventListener('studio:auth-expired', expired) }
})

it('正式资料库恢复旧稿并合并 OA 阶段成果，保留每类每批文件与来源消息', async () => {
  refreshCsrfToken('material-test-csrf')
  const calls: { path: string; options?: RequestInit }[] = []
  vi.stubGlobal('fetch', async (input: URL | string, options?: RequestInit) => {
    const path = String(input)
    calls.push({ path, options })
    if (path === '/studio/session-documents') return new Response(JSON.stringify({ ok: true, project: {
      id: 'agent-docs', title: '创作稿件', agent_id: 'oa6-1', stage: 'skill',
      artifacts: [{ id: 'old-novel', name: '旧小说第一批', content: '第一章\n\n很久以前的已保存正文。', kind: 'novel', source_message_id: 12 }],
      exports: [{ artifact_id: 'old-novel', path: '/assets-data/old/小说.docx', name: '小说.docx', format: 'docx' }]
    } }))
    return new Response(JSON.stringify({ messages: [
      { role: 'user', content: '@file:`/assets-data/source/原稿.md`' },
      { role: 'tool', tool_call_id: 'oa-save', content: { ok: true, project: {
        id: 'oa-project', agent_id: 'oa6-1', stage: 'M3', script_batches: [{ id: 'script', content: '第八集\n\n△她打开门。' }],
        exports: [{ artifact_id: 'script', path: '/assets-data/new/剧本.docx', name: '剧本.docx', format: 'docx' }]
      } } }
    ] }))
  })
  const gateway = new StudioGateway()
  const result = await gateway.materials('saved-session')
  expect(result.project?.stage).toBe('M3')
  expect(result.project?.artifacts).toEqual(expect.arrayContaining([
    expect.objectContaining({ id: 'old-novel', sourceMessageId: '12', documentKind: 'novel', downloadPath: '/assets-data/old/小说.docx' }),
    expect.objectContaining({ id: 'script', downloadPath: '/assets-data/new/剧本.docx' })
  ]))
  expect(result.project?.artifacts.filter(row => row.kind === 'document').map(row => row.path).sort()).toEqual(['/assets-data/new/剧本.docx', '/assets-data/old/小说.docx'])
  expect(result.sources.map(row => row.name)).toEqual(['原稿.md'])
  const request = calls.find(row => row.path === '/studio/session-documents')
  expect(request?.options).toMatchObject({ method: 'POST', headers: { 'X-Studio-CSRF': 'material-test-csrf' } })
  expect(JSON.parse(String(request?.options?.body))).toEqual({ session_id: 'saved-session' })
})

it('并发start必须等真实WebSocket打开后才返回成功', async () => {
  vi.useFakeTimers()
  class Socket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    static current: Socket
    readyState = 0
    constructor(_url: string) { super(); Socket.current = this }
    send(_text: string) {}
    close() { this.readyState = 3; this.dispatchEvent(new Event('close')) }
    open() { this.readyState = 1; this.dispatchEvent(new Event('open')) }
  }
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ profile: 'account-a' })))
  const gateway = new StudioGateway()
  const first = gateway.start()
  await vi.advanceTimersByTimeAsync(0)
  expect(gateway.connectionState).toBe('connecting')
  let secondResult: boolean | undefined
  const second = gateway.start().then(result => { secondResult = result; return result })
  await vi.advanceTimersByTimeAsync(0)
  const beforeOpen = secondResult
  Socket.current.open()
  const results = await Promise.all([first, second])
  gateway.stop()
  expect(beforeOpen).toBeUndefined()
  expect(results).toEqual([true, true])
})

it('连接中断后自动重连并通知恢复，退出后不再尝试连接', async () => {
  vi.useFakeTimers()
  class Socket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    static instances: Socket[] = []
    readyState = 0
    constructor(_url: string) { super(); Socket.instances.push(this) }
    send(_text: string) {}
    close() { this.readyState = 3; this.dispatchEvent(new CloseEvent('close', { code: 1006 })) }
    open() { this.readyState = 1; this.dispatchEvent(new Event('open')) }
  }
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ profile: 'account-a' })))
  const gateway = new StudioGateway(), recovered = vi.fn()
  window.addEventListener('studio:reconnected', recovered)
  try {
    const initial = gateway.start()
    await vi.advanceTimersByTimeAsync(0)
    Socket.instances[0].open(); await initial
    Socket.instances[0].close()
    await vi.advanceTimersByTimeAsync(2000)
    expect(Socket.instances).toHaveLength(2)
    Socket.instances[1].open()
    await vi.advanceTimersByTimeAsync(0)
    expect(gateway.connectionState).toBe('open')
    expect(recovered).toHaveBeenCalledTimes(1)
    gateway.stop()
    await vi.advanceTimersByTimeAsync(60_000)
    expect(Socket.instances).toHaveLength(2)
  } finally { gateway.stop(); window.removeEventListener('studio:reconnected', recovered) }
})

it('bootstrap返回401时停止重连并通知登录状态失效', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ error: '请先登录' }), { status: 401 }))
  const gateway = new StudioGateway(), expired = vi.fn()
  window.addEventListener('studio:auth-expired', expired)
  try {
    await expect(gateway.start()).rejects.toThrow(/请先登录/)
    expect(expired).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(['idle', 'closed', 'error']).toContain(gateway.connectionState)
  } finally { gateway.stop(); window.removeEventListener('studio:auth-expired', expired) }
})

it('已被reset清空的旧审批对象不可向新连接回应', () => {
  const channel = new JsonRpcRequestChannel()
  channel.attach({ send: () => {} })
  let request!: ServerRequest
  channel.onRequest(value => { request = value; return true })
  channel.deliverRequest('approval-a', 'approval', { session_id: 'runtime-a' })
  const workspace = new Workspace({ profile: 'account-a', rpc: () => { throw new Error('不调用RPC') }, materials: async () => ({ project: null, sources: [] }) })
  const oldRequest = request
  workspace.requests.set([oldRequest])
  workspace.reset()
  channel.detach(new Error('退出账号'))
  const writes: string[] = []
  channel.attach({ send: text => writes.push(text) })
  channel.deliverRequest('approval-a', 'approval', { session_id: 'runtime-b' })
  const currentRequest = request
  workspace.session.set({ storedId: 'stored-b', runtimeId: 'runtime-b', info: {} })
  workspace.requests.set([currentRequest])
  workspace.answer(oldRequest, { choice: 'once' })
  expect(writes).toEqual([])
  expect(workspace.requests.get()).toEqual([currentRequest])
  workspace.answer(currentRequest, { choice: 'deny' })
  expect(writes.map(text => JSON.parse(text))).toEqual([{ jsonrpc: '2.0', id: 'approval-a', result: { choice: 'deny' } }])
  expect(workspace.requests.get()).toEqual([])
})

it('恢复报文已携带工具回执时直接内存提取，不再二次发起 HTTP 消息列表请求', async () => {
  refreshCsrfToken('material-reuse-csrf')
  const calls: string[] = []
  vi.stubGlobal('fetch', async (input: URL | string) => {
    const path = String(input)
    calls.push(path)
    if (path === '/studio/session-documents') {
      return new Response(JSON.stringify({
        ok: true,
        project: {
          id: 'agent-docs',
          title: '创作稿件',
          agent_id: 'novel-1-2',
          stage: 'skill',
          artifacts: [{ id: 'outline-1', name: '第1集细纲', content: '第1集 绝境手记\n\n细纲正文', kind: 'outline', source_message_id: 8 }],
          exports: [{ artifact_id: 'outline-1', path: '/assets-data/doc1/第1集细纲.docx', name: '第1集细纲.docx', format: 'docx' }]
        }
      }))
    }
    throw new Error(`不应二次拉取历史消息接口: ${path}`)
  })
  const gateway = new StudioGateway()
  const result = await gateway.materials('saved-fast-session', [
    { role: 'user', text: '@file:`/assets-data/src1/原书.txt`' },
    { role: 'tool', tool_call_id: 'call-1', name: 'drama_agent_document', content: { ok: true, saved: true, receipt: { artifact_id: 'outline-1', path: '/assets-data/doc1/第1集细纲.docx', name: '第1集细纲.docx', format: 'docx' } } }
  ])
  expect(calls).toEqual(['/studio/session-documents'])
  expect(result.sources.map(row => row.name)).toEqual(['原书.txt'])
  expect(result.receipts).toHaveLength(1)
  expect(result.project?.artifacts.some(row => row.id === 'outline-1')).toBe(true)
})

it('紧凑省略或超预算裁剪的工具回执（content 为 null 或 content_omitted）自动走分页补拉；过滤系统行及异步子代理回放不触发重复资料请求', async () => {
  refreshCsrfToken('material-contract-csrf')
  const httpCalls: string[] = []
  vi.stubGlobal('fetch', async (input: URL | string) => {
    const urlStr = String(input)
    httpCalls.push(urlStr)
    if (urlStr === '/studio/session-documents') {
      return new Response(JSON.stringify({ ok: true, project: null }))
    }
    const parsed = new URL(urlStr)
    const offset = Number(parsed.searchParams.get('offset') || '0')
    if (offset === 0) {
      // 模拟满页 500 条触发下一页补拉
      const page0 = Array.from({ length: 500 }, (_, idx) => (
        idx === 499
          ? { role: 'tool', tool_call_id: 'call-latest', content: { ok: true, saved: true, project: { id: 'p-oa', stage: 'M1', core: { content: '核心期待' } } } }
          : { role: 'assistant', text: `片段${idx}` }
      ))
      return new Response(JSON.stringify({ messages: page0 }))
    }
    return new Response(JSON.stringify({
      messages: [
        { role: 'user', text: '@file:`/assets-data/early/早期设定.txt`' },
        { role: 'tool', tool_call_id: 'call-early', content: { ok: true, summary: '早期回执' } }
      ]
    }))
  })

  const gw = new StudioGateway()
  gw.profile = 'emp-p'
  // 1) content: null（紧凑恢复省略）不能误判为可复用，必须触发分页补拉并合并跨页资料。
  const backfilled = await gw.materials('sess-compact', [
    { role: 'tool', tool_call_id: 'call-latest', name: 'drama_submit', content: null }
  ])
  expect(httpCalls.filter(u => u.includes('/api/sessions/sess-compact/messages'))).toHaveLength(2)
  expect(backfilled.sources.map(s => s.name)).toEqual(['早期设定.txt'])
  expect(backfilled.project?.stage).toBe('M1')

  // 2) Workspace 打开静态完整会话：即使边缘过滤系统行导致 message_count(3) > messages.length(1)，且 loadNativeActivity 回放子代理事件，也只请求一次资料。
  let materialInvocations = 0
  let prefetchedArg: unknown
  const ws = new Workspace({
    profile: 'emp-p',
    materials: async (_id, prefetched) => {
      materialInvocations++
      prefetchedArg = prefetched
      await new Promise(resolve => setTimeout(resolve, 15))
      return { project: null, sources: [] }
    },
    rpc: (async (method: string) => {
      if (method === 'session.resume') {
        return {
          session_id: 'rt-static',
          stored_session_id: 'stored-static',
          message_count: 3,
          messages_omitted: false,
          tool_results_complete: true,
          messages: [{ row_id: 2, role: 'user', text: '写茶山第一章' }],
          info: {},
          running: false
        }
      }
      if (method === 'subagent.list') {
        return { subagents: [{ subagent_id: 'sub-1', status: 'completed', goal: '核对人物名' }], delegations: [] }
      }
      if (method === 'session.events.since') {
        return {
          epoch: 1,
          events: [{ type: 'review.summary', session_id: 'rt-static', payload: { text: '审稿摘要' } }],
          open_requests: []
        }
      }
      throw new Error(`意外 RPC: ${method}`)
    }) as Workspace['api']['rpc']
  })
  await ws.open('stored-static')
  await new Promise(resolve => setTimeout(resolve, 40))
  expect(materialInvocations).toBe(1)
  expect(Array.isArray(prefetchedArg)).toBe(true)
})

it('员工边缘投影过滤系统行后返回 499 条短页时仍按 pagination.has_more 继续翻页，且 messages_omitted 时自动回填早期可见对话与目录', async () => {
  refreshCsrfToken('short-page-backfill-csrf')
  const seenOffsets: number[] = []
  vi.stubGlobal('fetch', async (input: URL | string) => {
    const urlStr = String(input)
    if (urlStr === '/studio/session-documents') {
      return new Response(JSON.stringify({ ok: true, project: null }))
    }
    const parsed = new URL(urlStr)
    const offset = Number(parsed.searchParams.get('offset') || '0')
    seenOffsets.push(offset)
    if (offset === 0) {
      // 上游原始满页 500 条被边缘过滤 1 条系统消息后只剩 499 条，但存储层标明 has_more: true
      const filteredPage = Array.from({ length: 499 }, (_, idx) => (
        idx === 498
          ? { row_id: 600, role: 'assistant', text: '最新第二轮答复' }
          : { row_id: 100 + idx, role: 'user', text: idx === 497 ? '最新第二轮提问' : `中间消息${idx}` }
      ))
      return new Response(JSON.stringify({
        messages: filteredPage,
        pagination: { limit: 500, offset: 0, order: 'latest', returned: 499, has_more: true, next_offset: 500 }
      }))
    }
    return new Response(JSON.stringify({
      messages: [
        { row_id: 1, role: 'user', text: '第一轮开书提问 @file:`/assets-data/first/设定集.docx`' },
        { row_id: 2, role: 'tool', tool_call_id: 'early-oa', name: 'drama_submit', content: { ok: true, project: { id: 'p-early', stage: 'M2A', plan: { content: '早期方案' } } } },
        { row_id: 3, role: 'assistant', text: '第一轮开书答复' }
      ],
      pagination: { limit: 500, offset: 500, order: 'latest', returned: 3, has_more: false, next_offset: null }
    }))
  })

  const gw = new StudioGateway()
  gw.profile = 'emp-short-page'
  const ws = new Workspace({
    profile: 'emp-short-page',
    materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
    historyPageBatch: (id, startOffset, maxPages) => gw.historyPageBatch(id, startOffset, maxPages),
    rpc: (async (method: string) => {
      if (method === 'session.resume') {
        // 模拟整帧预算裁剪了前序可见历史（messages_omitted: true，仅返回最新 2 条）
        return {
          session_id: 'rt-omitted',
          stored_session_id: 'sess-omitted',
          message_count: 503,
          messages_omitted: true,
          tool_results_complete: false,
          messages: [
            { row_id: 597, role: 'user', text: '最新第二轮提问' },
            { row_id: 600, role: 'assistant', text: '最新第二轮答复' }
          ],
          info: {},
          running: false
        }
      }
      if (method === 'subagent.list') return { subagents: [], delegations: [] }
      if (method === 'session.events.since') return { epoch: 1, events: [], open_requests: [] }
      throw new Error(`意外 RPC: ${method}`)
    }) as Workspace['api']['rpc']
  })

  await ws.open('sess-omitted')
  await new Promise(resolve => setTimeout(resolve, 40))

  expect(seenOffsets).toEqual([0, 500])
  expect(ws.sources.get().map(s => s.name)).toEqual(['设定集.docx'])
  expect(ws.project.get()?.stage).toBe('M2A')
  expect(ws.conversation.get().entries.some(e => e.text.includes('第一轮开书提问'))).toBe(true)
  expect(ws.conversation.get().entries.some(e => e.text.includes('第一轮开书答复'))).toBe(true)
  expect(ws.conversation.get().entries.some(e => e.text.includes('最新第二轮答复'))).toBe(true)
})

it('网络瞬断重连保留续流，主动 stop() 或 4401 切号后彻底清空水位不跨账号串请求', async () => {
  vi.useFakeTimers()
  class Socket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    static instances: Socket[] = []
    readyState = 0
    sent: Array<{ id?: string; method?: string; params?: Record<string, unknown> }> = []
    constructor(_url: string) { super(); Socket.instances.push(this) }
    send(text: string) { this.sent.push(JSON.parse(text)) }
    close(code = 1006) { this.readyState = 3; this.dispatchEvent(new CloseEvent('close', { code })) }
    open() { this.readyState = 1; this.dispatchEvent(new Event('open')) }
    serverFrame(frame: unknown) { this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(frame) })) }
  }
  vi.stubGlobal('WebSocket', Socket)
  let currentProfile = 'account-a'
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify({ profile: currentProfile })))

  const gateway = new StudioGateway()
  const observedEpochs: Array<string | undefined> = []
  gateway.on('message.delta', event => observedEpochs.push(event.replayEpoch))
  try {
    // 1) 账号 A 连接并接收事件建立水位与纪元。
    const first = gateway.start()
    await vi.advanceTimersByTimeAsync(0)
    Socket.instances[0].open()
    await first
    Socket.instances[0].serverFrame({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready', payload: { replay_epoch: 'epoch-a' } } })
    Socket.instances[0].serverFrame({ jsonrpc: '2.0', method: 'event', params: { type: 'message.delta', session_id: 'rt-account-a', seq: 8 } })
    expect(gateway.getSeqWatermarks()).toEqual({ 'rt-account-a': 8 })

    // 2) 模拟弱网瞬断（1006）：自动重连必须保留水位并请求 session.events.since 断点续流。
    Socket.instances[0].close(1006)
    await vi.advanceTimersByTimeAsync(2000)
    expect(Socket.instances).toHaveLength(2)
    Socket.instances[1].open()
    await vi.advanceTimersByTimeAsync(0)
    expect(Socket.instances[1].sent).toContainEqual(expect.objectContaining({
      method: 'session.events.since',
      params: { session_id: 'rt-account-a', last_seen: 8 }
    }))

    // 3) 主动停止/登出并切换到账号 B：必须清空水位与纪元，新连接不得发旧账号续流请求。
    gateway.stop()
    expect(gateway.getSeqWatermarks()).toEqual({})
    currentProfile = 'account-b'
    const second = gateway.start()
    await vi.advanceTimersByTimeAsync(0)
    Socket.instances[2].open()
    await second
    await vi.advanceTimersByTimeAsync(0)
    expect(Socket.instances[2].sent.filter(item => item.method === 'session.events.since')).toEqual([])
    Socket.instances[2].serverFrame({ jsonrpc: '2.0', method: 'event', params: { type: 'message.delta', session_id: 'rt-account-b', seq: 1 } })
    expect(observedEpochs.at(-1)).toBeUndefined()

    // 4) 服务端 4401 鉴权失效踢下线时也必须清空水位，直接再连账号 C 不会串发账号 B 会话。
    Socket.instances[2].close(4401)
    expect(gateway.getSeqWatermarks()).toEqual({})
    currentProfile = 'account-c'
    const third = gateway.start()
    await vi.advanceTimersByTimeAsync(0)
    Socket.instances[3].open()
    await third
    await vi.advanceTimersByTimeAsync(0)
    expect(Socket.instances[3].sent.filter(item => item.method === 'session.events.since')).toEqual([])
  } finally {
    gateway.stop()
  }
})

it('gateway.file 透传 AbortSignal 并在取消时抛出 AbortError', async () => {
  let receivedSignal: AbortSignal | undefined
  vi.stubGlobal('fetch', (_input: URL | string, init?: RequestInit) => {
    receivedSignal = init?.signal ?? undefined
    return new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    })
  })
  const gateway = new StudioGateway()
  gateway.profile = 'account-a'
  const controller = new AbortController()
  const pending = gateway.file('/workspace/剧本.docx', 'session-1', false, controller.signal)
  expect(receivedSignal).toBe(controller.signal)
  controller.abort()
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
})

it('回合完成与标题更新仅刷新会话第1页和文档库，绝不触发 /messages 翻页风暴且不丢稿件更新', async () => {
  refreshCsrfToken('wave1-light-sync-csrf')
  const httpCalls: string[] = []
  const rpcCalls: Array<{ method: string; params: Record<string, unknown> }> = []
  let sidebarLoads = 0

  vi.stubGlobal('fetch', async (input: URL | string) => {
    const urlStr = String(input)
    httpCalls.push(urlStr)
    if (urlStr === '/studio/session-documents') {
      return new Response(JSON.stringify({
        ok: true,
        project: {
          id: 'p-wave1',
          title: '轻量同步项目',
          agent_id: 'oa6-1',
          stage: 'skill',
          artifacts: [{ id: 'doc-new', name: '第2集正文', content: '第2集\n\n新保存的正文。', kind: 'script', source_message_id: 20 }],
          exports: [{ artifact_id: 'doc-new', path: '/assets-data/' + 'c'.repeat(32) + '/第2集正文.docx', name: '第2集正文.docx', format: 'docx' }]
        }
      }))
    }
    throw new Error(`回合完成轻量同步不应请求历史分页接口: ${urlStr}`)
  })

  const gw = new StudioGateway()
  gw.profile = 'writer-wave1'
  const ws = new Workspace(
    {
      profile: 'writer-wave1',
      materials: (id, prefetched, options) => gw.materials(id, prefetched, options),
      rpc: (async (method: string, params: Record<string, unknown>) => {
        rpcCalls.push({ method, params })
        if (method === 'session.list') {
          // 返回满页 100 条，验证 firstPageOnly 不会继续翻 offset=100。
          return {
            sessions: Array.from({ length: 100 }, (_, i) => ({
              id: i === 0 ? 'stored-live' : `old-${i}`,
              title: i === 0 ? '当前创作' : `历史${i}`,
              message_count: i === 0 ? 4 : 2
            }))
          }
        }
        if (method === 'session.active_list') return { sessions: [] }
        throw new Error(`意外 RPC: ${method}`)
      }) as Workspace['api']['rpc']
    },
    {
      load: async () => { sidebarLoads++ },
      selected: () => null,
      select: () => {},
      owner: () => null,
      attach: async () => true
    }
  )
  ws.session.set({ storedId: 'stored-live', runtimeId: 'rt-live', info: {} })
  ws.conversation.set({ runtimeId: 'rt-live', running: true, error: '', entries: [{ id: 'u1', role: 'user', text: '写第2集', calls: [] }] })
  ws.sources.set([{ id: '/src/原稿.txt', name: '原稿.txt', path: '/src/原稿.txt', kind: 'source' }])

  ws.receive({ type: 'message.complete', session_id: 'rt-live', payload: { text: '第2集已完成。', status: 'complete' } })
  await vi.waitFor(() => expect(ws.project.get()?.artifacts.some(item => item.id === 'doc-new')).toBe(true))

  expect(httpCalls).toEqual(['/studio/session-documents'])
  expect(httpCalls.some(url => url.includes('/api/sessions/'))).toBe(false)
  expect(rpcCalls.filter(call => call.method === 'session.list').map(call => call.params.offset)).toEqual([0])
  expect(sidebarLoads).toBe(0)
  // 内存态既有原稿列表完整保留，不被轻量文档刷新清空。
  expect(ws.sources.get().map(item => item.name)).toEqual(['原稿.txt'])

  // session.title 事件不触发文档库与历史消息拉取。
  httpCalls.length = 0
  ws.receive({ type: 'session.title', session_id: 'rt-live', payload: { title: '雨夜悬案' } })
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(httpCalls).toEqual([])
})

it('首屏 /studio/auth/me 附带 bootstrap 时跳过二次 /studio/bootstrap，重连回退实时请求且严格拦截未激活账号', async () => {
  vi.useFakeTimers()
  clearAuthentication()
  class Socket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    static instances: Socket[] = []
    readyState = 0
    constructor(_url: string) { super(); Socket.instances.push(this) }
    send(_text: string) {}
    close() { this.readyState = 3; this.dispatchEvent(new CloseEvent('close', { code: 1006 })) }
    open() { this.readyState = 1; this.dispatchEvent(new Event('open')) }
  }
  vi.stubGlobal('WebSocket', Socket)

  const fetched: string[] = []
  const activeUser = { id: 'u-active', username: 'writer', display_name: '编剧甲', role: 'employee' as const, enabled: true, created_at: '', profile: 'prof-active', activation_required: false }
  const pendingUser = { ...activeUser, id: 'u-pending', profile: 'prof-pending', activation_required: true }

  let mePayload: Record<string, unknown> = {
    user: activeUser,
    csrfToken: 'csrf-from-me',
    bootstrap: { profile: 'prof-active', user: activeUser, csrfToken: 'csrf-from-me' }
  }
  vi.stubGlobal('fetch', async (input: URL | string) => {
    const path = String(input)
    fetched.push(path)
    if (path === '/studio/auth/me') return new Response(JSON.stringify(mePayload), { status: 200 })
    if (path === '/studio/bootstrap') return new Response(JSON.stringify({ profile: 'prof-active', csrfToken: 'csrf-from-bootstrap' }), { status: 200 })
    throw new Error(`意外请求: ${path}`)
  })

  const gw = new StudioGateway()
  try {
    // 1) 已激活账号首屏 /auth/me 附带 bootstrap -> 首次 start() 跳过 /studio/bootstrap。
    await loadCurrentUser()
    const first = gw.start()
    await vi.advanceTimersByTimeAsync(0)
    Socket.instances[0].open()
    await first
    expect(fetched).toEqual(['/studio/auth/me'])
    expect(gw.profile).toBe('prof-active')

    // 2) 断线自动重连时预置 bootstrap 已消费，必须平滑回退实时请求 /studio/bootstrap。
    Socket.instances[0].close()
    await vi.advanceTimersByTimeAsync(2000)
    expect(fetched).toEqual(['/studio/auth/me', '/studio/bootstrap'])
    Socket.instances[1].open()
    await vi.advanceTimersByTimeAsync(0)
    gw.stop()

    // 3) 未激活账号（activation_required=true）即使响应混入 bootstrap 也严禁消费，必须回退门禁。
    fetched.length = 0
    mePayload = {
      user: pendingUser,
      csrfToken: 'csrf-pending',
      bootstrap: { profile: 'prof-pending', user: pendingUser, csrfToken: 'csrf-pending' }
    }
    await loadCurrentUser()
    expect(consumePreloadedBootstrap()).toBeNull()
  } finally {
    gw.stop()
    clearAuthentication()
  }
})

it('复现 main.tsx 登录与刷新 authenticated() 全链路：disconnectWorkspace/stop 不误清 preloadedBootstrap，GET /studio/bootstrap 严格 0 次；登出与 401/4401 立即清空', async () => {
  vi.useFakeTimers()
  clearAuthentication()
  class Socket extends EventTarget {
    static OPEN = 1
    static CONNECTING = 0
    static CLOSED = 3
    static instances: Socket[] = []
    readyState = 0
    constructor(_url: string) { super(); Socket.instances.push(this) }
    send(_text: string) {}
    close(code = 1000) { this.readyState = 3; this.dispatchEvent(new CloseEvent('close', { code })) }
    open() { this.readyState = 1; this.dispatchEvent(new Event('open')) }
  }
  vi.stubGlobal('WebSocket', Socket)

  const fetched: string[] = []
  const activeUser = { id: 'u-main', username: 'writer_main', display_name: '主力编剧', role: 'employee' as const, enabled: true, created_at: '', profile: 'prof-main', activation_required: false }
  const authPayload = {
    user: activeUser,
    csrfToken: 'csrf-main',
    bootstrap: { profile: 'prof-main', user: activeUser, csrfToken: 'csrf-main' }
  }
  vi.stubGlobal('fetch', async (input: URL | string) => {
    const path = String(input)
    fetched.push(path)
    if (path === '/studio/auth/me' || path === '/studio/auth/login') {
      return new Response(JSON.stringify(authPayload), { status: 200 })
    }
    if (path === '/studio/bootstrap') {
      return new Response(JSON.stringify({ profile: 'prof-main', csrfToken: 'csrf-boot' }), { status: 200 })
    }
    if (path.includes('/api/fs/download')) {
      return new Response('{}', { status: 401 })
    }
    throw new Error(`意外请求: ${path}`)
  })

  try {
    // 1) 刷新场景：/studio/auth/me 后执行与 main.tsx 一致的 authenticated() 序列，GET /studio/bootstrap 必须为 0 次。
    await loadCurrentUser()
    stopWorkspaceSync()
    disconnectWorkspace()
    startWorkspaceSync()
    await vi.advanceTimersByTimeAsync(0)
    expect(Socket.instances).toHaveLength(1)
    expect(fetched.filter(path => path === '/studio/bootstrap')).toHaveLength(0)
    expect(gateway.profile).toBe('prof-main')

    // 2) 登出/disconnected() 场景：重新写入 preloadedBootstrap 后模拟 disconnected()，必须立即清空。
    await loadCurrentUser()
    clearPreloadedBootstrap()
    stopWorkspaceSync()
    disconnectWorkspace()
    expect(consumePreloadedBootstrap()).toBeNull()

    // 3) 登录场景：POST /studio/auth/login 后执行 authenticated() 序列，GET /studio/bootstrap 仍必须为 0 次。
    fetched.length = 0
    Socket.instances.length = 0
    clearAuthentication()
    await login('writer_main', 'secret')
    stopWorkspaceSync()
    disconnectWorkspace()
    startWorkspaceSync()
    await vi.advanceTimersByTimeAsync(0)
    expect(Socket.instances).toHaveLength(1)
    expect(fetched.filter(path => path === '/studio/bootstrap')).toHaveLength(0)
    expect(gateway.profile).toBe('prof-main')

    // 4) 4401 踢线与 401 下载失权必须立即清空任何残留的 preloadedBootstrap。
    await loadCurrentUser()
    Socket.instances[0].close(4401)
    expect(consumePreloadedBootstrap()).toBeNull()

    await loadCurrentUser()
    await expect(gateway.file('/tmp/doc.txt', 'sess-1')).rejects.toThrow()
    expect(consumePreloadedBootstrap()).toBeNull()
  } finally {
    clearPreloadedBootstrap()
    stopWorkspaceSync()
    disconnectWorkspace()
    clearAuthentication()
  }
})
