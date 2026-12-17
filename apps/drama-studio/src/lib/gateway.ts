import { JsonRpcGatewayClient } from '../../../shared/src/json-rpc-gateway'
import { isStableOpen, reconnectBackoffDelayMs } from '../../../shared/src/reconnect-backoff'
import type { RpcMethods, SessionListRow, TranscriptMessage } from '../../../shared/src/gateway-contract.generated'
import { historyProject, historySources, mergeProjectArtifacts, projectFromResult, spilloverPath, type ProjectSummary, type SessionMaterials } from './creative'
import { clearPreloadedBootstrap, consumePreloadedBootstrap, refreshCsrfToken, studioRequestWithMeta } from '../accounts/api'
import { purgeAccountCaches } from './cache-lifecycle'
import { extractLatestRowId, mergeIncrementalMessages, sessionCache } from './session-cache'
import { SelectionObserver, type ObservedSelection } from './selection-observer'

export interface MaterialsRequestOptions {
  savedDocuments?: unknown
  reuseDocuments?: boolean
  documentsOnly?: boolean
  signal?: AbortSignal
  sinceRowId?: number | null
  messagesEtag?: string | null
  documentsRevision?: string | null
  documentsEtag?: string | null
  cachedMessages?: TranscriptMessage[]
  cachedProject?: ProjectSummary | null
}

export interface MaterialsResponse extends SessionMaterials {
  rawDocuments?: unknown
  /** 来自 /session-documents 独立接口的完整项目快照（与仅含最近一次工具回执的 historyProject 区分）。 */
  documentsProject?: ProjectSummary | null
  latestRowId?: number | null
  dataVersion?: string | number | null
  messagesEtag?: string | null
  messagesUnchanged?: boolean
  documentsRevision?: string | null
  documentsEtag?: string | null
  documentsUnchanged?: boolean
}

interface SessionDocumentsPayload {
  ok?: boolean
  unchanged?: boolean
  revision?: string
  project?: unknown
}

export class StudioGateway extends JsonRpcGatewayClient {
  profile = 'jubao-drama'
  private startEpoch = 0
  private starting: Promise<boolean> | null = null
  private automatic = false
  private reconnectTimer: ReturnType<typeof setTimeout> | undefined
  private reconnectAttempt = 0
  private openedAt: number | null = null
  private readonly selectionObserver = new SelectionObserver(() => this.connectionState === 'open',
    params => this.request('studio.observation.selection', params, 5000))

  constructor() {
    super({
      closedErrorMessage: '创作连接已断开，请重新连接。',
      connectErrorMessage: '暂时无法连接创作服务。',
      notConnectedErrorMessage: '请先连接创作服务。',
      onSocketClose: event => {
        if (event.code === 4401) {
          this.automatic = false
          clearTimeout(this.reconnectTimer); this.reconnectTimer = undefined
          // 鉴权失效后立即清空重放水位、服务端纪元、预载 bootstrap 与本地自属缓存，防止旧账号会话残留。
          this.resetReplayState()
          clearPreloadedBootstrap()
          void purgeAccountCaches()
          window.dispatchEvent(new Event('studio:auth-expired'))
        }
      }
    })
    this.onState(state => {
      if (state === 'open') { this.openedAt = null; clearTimeout(this.reconnectTimer); this.reconnectTimer = undefined; this.selectionObserver.flush() }
      if (state === 'closed' || state === 'error') {
        if (isStableOpen(this.openedAt)) this.reconnectAttempt = 0
        this.openedAt = null
        this.scheduleReconnect()
      }
    })
    // 只有原生就绪后的稳定连接才清零退避，前端握手不代表员工启动成功。
    this.on('gateway.ready', () => { this.openedAt ??= Date.now() })
  }

  private scheduleReconnect() {
    if (!this.automatic || this.reconnectTimer !== undefined) return
    const delay = Math.max(250, reconnectBackoffDelayMs(this.reconnectAttempt++, { baseDelayMs: 1000, capMs: 15_000 }))
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = undefined
      if (!this.automatic) return
      void this.start().then(connected => { if (connected && this.automatic) window.dispatchEvent(new Event('studio:reconnected')) }).catch(() => {})
    }, delay)
  }

  async start(): Promise<boolean> {
    this.automatic = true
    clearTimeout(this.reconnectTimer); this.reconnectTimer = undefined
    if (this.connectionState === 'open') return true
    if (this.starting) return this.starting
    const starting = this.startConnection()
    this.starting = starting
    try { return await starting }
    catch (error) { this.scheduleReconnect(); throw error }
    finally { if (this.starting === starting) this.starting = null }
  }

  private async startConnection(): Promise<boolean> {
    const epoch = ++this.startEpoch
    // 首屏登录态已随 /studio/auth/me 带回 bootstrap 时直接复用，避免串行二次请求；重连或未携带时平滑回退。
    const preloaded = consumePreloadedBootstrap()
    let data: { profile?: unknown; csrfToken?: unknown; error?: unknown }
    if (preloaded) {
      data = preloaded
    } else {
      const response = await fetch('/studio/bootstrap', { cache: 'no-store', credentials: 'same-origin', signal: AbortSignal.timeout(10_000) })
      data = await response.json()
      if (epoch !== this.startEpoch) return false
      if (response.status === 401) {
        // Cookie 会在网页服务重启后失效；停止当前重连循环，清空本地缓存并让 AuthGate 回到登录页，
        // 不要把失效会话当成网络抖动反复拨号。
        this.automatic = false
        clearTimeout(this.reconnectTimer); this.reconnectTimer = undefined
        this.resetReplayState()
        clearPreloadedBootstrap()
        void purgeAccountCaches()
        window.dispatchEvent(new Event('studio:auth-expired'))
      }
      if (!response.ok) throw new Error(typeof data.error === 'string' && data.error ? data.error : '创作服务连接失败。')
    }
    if (epoch !== this.startEpoch) return false
    if (typeof data.profile !== 'string') throw new Error(typeof data.error === 'string' && data.error ? data.error : '创作服务连接失败。')
    if (typeof data.csrfToken === 'string') refreshCsrfToken(data.csrfToken)
    if (this.profile && this.profile !== data.profile) {
      this.resetReplayState()
      // 仅当当前已授权缓存的归属 profile 与目标不一致时清空，防止首次连接默认占位 profile 误清刚鉴权通过的缓存。
      if (sessionCache.currentOwner?.profile !== data.profile) {
        clearPreloadedBootstrap()
        void purgeAccountCaches()
      }
    }
    this.profile = data.profile
    const url = new URL('/api/ws', window.location.href)
    url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    await this.connect(url.toString())
    return epoch === this.startEpoch
  }

  stop() {
    this.automatic = false; clearTimeout(this.reconnectTimer); this.reconnectTimer = undefined
    this.reconnectAttempt = 0; this.openedAt = null
    // stop() 会在 authenticated() 建连前通过 disconnectWorkspace() 触发，严禁在此误清刚由 /auth/me 或登录写入的 preloadedBootstrap；
    // 失权/登出清理统一由 clearAuthentication()/disconnected()/401/4401 调用 clearPreloadedBootstrap() 负责。
    this.startEpoch++; this.starting = null; this.close(); this.profile = ''; this.selectionObserver.reset()
  }

  observeSelection(value: ObservedSelection) { this.selectionObserver.select(value) }

  rpc<K extends keyof RpcMethods>(method: K, params: RpcMethods[K]['params']): Promise<RpcMethods[K]['result']> {
    return this.request(method, params as Record<string, unknown>)
  }

  /** 员工容器冷启动期间经边缘只读快照预拉本人第 1 页对话列表；容器已就绪或失败时返回 null 交回 WS session.list。 */
  async prefetchSessions(limit = 100, offset = 0): Promise<SessionListRow[] | null> {
    const epoch = this.startEpoch
    try {
      const safeLimit = Math.min(Math.max(limit, 1), 100)
      const safeOffset = Math.max(offset, 0)
      const result = await studioRequestWithMeta<{ sessions?: SessionListRow[]; fallback?: boolean }>(
        `/sessions?limit=${safeLimit}&offset=${safeOffset}`,
        'GET'
      )
      if (epoch !== this.startEpoch) return null
      if (!result.data || result.data.fallback || !Array.isArray(result.data.sessions)) return null
      return result.data.sessions
    } catch {
      return null
    }
  }

  private async fetchSessionDocuments(
    storedId: string,
    epoch: number,
    options?: MaterialsRequestOptions
  ): Promise<{
    unchanged: boolean
    project: ProjectSummary | null
    rawDocuments?: unknown
    revision: string | null
    etag: string | null
  }> {
    if (options?.reuseDocuments) {
      return {
        unchanged: false,
        project: projectFromResult(options.savedDocuments),
        rawDocuments: options.savedDocuments,
        revision: options.documentsRevision ?? null,
        etag: options.documentsEtag ?? null
      }
    }
    const ifNoneMatch = options?.documentsEtag || options?.documentsRevision || ''
    const result = await studioRequestWithMeta<SessionDocumentsPayload>(
      '/session-documents',
      'POST',
      { session_id: storedId },
      {
        signal: options?.signal,
        headers: ifNoneMatch ? { 'If-None-Match': ifNoneMatch } : undefined,
        allowNotModified: true
      }
    )
    if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
    if (result.status === 304 || result.data?.unchanged === true) {
      const revision = typeof result.data?.revision === 'string'
        ? result.data.revision
        : options?.documentsRevision ?? null
      return {
        unchanged: true,
        project: options?.cachedProject ?? null,
        rawDocuments: undefined,
        revision,
        etag: result.etag ?? options?.documentsEtag ?? null
      }
    }
    return {
      unchanged: false,
      project: projectFromResult(result.data),
      rawDocuments: result.data,
      revision: typeof result.data?.revision === 'string' ? result.data.revision : null,
      etag: result.etag ?? null
    }
  }

  async materials(
    storedId: string,
    prefetchedMessages?: TranscriptMessage[],
    options?: MaterialsRequestOptions
  ): Promise<MaterialsResponse> {
    const epoch = this.startEpoch
    // 回合完成或轻量同步仅拉取持久化稿件库，支持 If-None-Match/304 增量短路，彻底跳过最多 16 页历史消息重拉。
    if (options?.documentsOnly) {
      const docs = await this.fetchSessionDocuments(storedId, epoch, options)
      return {
        project: docs.project,
        documentsProject: docs.project,
        sources: [],
        rawDocuments: docs.rawDocuments,
        documentsRevision: docs.revision,
        documentsEtag: docs.etag,
        documentsUnchanged: docs.unchanged
      }
    }
    // 仅当恢复报文工具回执全部齐备（无 null/undefined 或 content_omitted 裁剪标记）时直接内存提取；否则分页或增量补拉。
    const canReusePrefetched = Array.isArray(prefetchedMessages)
      && !prefetchedMessages.some(row => row.role === 'tool' && (row.content == null || row.content_omitted === true))
    const canIncremental = !canReusePrefetched && typeof options?.sinceRowId === 'number' && options.sinceRowId > 0
    const [history, docs] = await Promise.all([
      canReusePrefetched
        ? this.extractMaterials(storedId, prefetchedMessages, epoch, options?.signal).then(extracted => ({
            ...extracted,
            latestRowId: extractLatestRowId(prefetchedMessages)
          }))
        : canIncremental
          ? this.incrementalHistoryMaterials(storedId, epoch, options!)
          : this.historyMaterials(storedId, epoch, 0, 16, options?.signal),
      this.fetchSessionDocuments(storedId, epoch, options)
    ])
    if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
    const documents = docs.project
    const workflow = history.project
    const preferred = workflow && workflow.stage !== 'skill' && (!documents?.agentId || workflow.agentId === documents.agentId) ? workflow : documents
    return {
      ...history,
      project: mergeProjectArtifacts(preferred, preferred === workflow ? documents : workflow),
      documentsProject: documents,
      rawDocuments: docs.rawDocuments,
      documentsRevision: docs.revision,
      documentsEtag: docs.etag,
      documentsUnchanged: docs.unchanged
    }
  }

  async historyPageBatch(storedId: string, startOffset: number, maxPages = 8, signal?: AbortSignal): Promise<MaterialsResponse> {
    return this.historyMaterials(storedId, this.startEpoch, startOffset, maxPages, signal)
  }

  /** 带 since_row_id 与 If-None-Match 的增量消息校验；兼容返回 304、纯增量或完整全量列表的服务端。 */
  private async incrementalHistoryMaterials(
    storedId: string,
    epoch: number,
    options: MaterialsRequestOptions
  ): Promise<MaterialsResponse> {
    const sinceRowId = options.sinceRowId!
    const url = new URL(`/api/sessions/${encodeURIComponent(storedId)}/messages`, window.location.origin)
    url.searchParams.set('profile', this.profile)
    url.searchParams.set('limit', '500')
    url.searchParams.set('order', 'latest')
    url.searchParams.set('inline_images', 'false')
    url.searchParams.set('since_row_id', String(sinceRowId))
    const headers: Record<string, string> = {}
    if (options.messagesEtag) headers['If-None-Match'] = options.messagesEtag
    const init: RequestInit = {
      credentials: 'same-origin',
      ...(Object.keys(headers).length ? { headers } : {}),
      ...(options.signal ? { signal: options.signal } : {})
    }
    const response = await fetch(url, init)
    if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
    if (response.status === 401) {
      clearPreloadedBootstrap()
      void purgeAccountCaches()
      window.dispatchEvent(new Event('studio:auth-expired'))
    }
    if (response.status === 304) {
      const cached = options.cachedMessages ?? []
      return {
        project: options.cachedProject ?? null,
        sources: historySources(cached),
        messages: cached,
        latestRowId: sinceRowId,
        messagesEtag: response.headers?.get?.('etag') ?? options.messagesEtag ?? null,
        messagesUnchanged: true,
        hasMoreHistory: false,
        nextHistoryOffset: null
      }
    }
    if (!response.ok) throw new Error('历史资料读取失败。')
    const data = await response.json() as {
      messages?: TranscriptMessage[]
      latest_row_id?: number | string | null
      data_version?: string | number | null
      pagination?: { has_more?: boolean; next_offset?: number | null }
    }
    if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
    const incoming = Array.isArray(data.messages) ? data.messages : []
    const etag = response.headers?.get?.('etag') ?? options.messagesEtag ?? null
    const cached = options.cachedMessages ?? []
    if (!incoming.length) {
      const latest = typeof data.latest_row_id === 'number' && Number.isSafeInteger(data.latest_row_id)
        ? data.latest_row_id
        : sinceRowId
      return {
        project: options.cachedProject ?? null,
        sources: historySources(cached),
        messages: cached,
        latestRowId: latest,
        dataVersion: data.data_version ?? null,
        messagesEtag: etag,
        messagesUnchanged: true,
        hasMoreHistory: false,
        nextHistoryOffset: null
      }
    }
    const merged = mergeIncrementalMessages(cached, incoming)
    const extracted = await this.extractMaterials(storedId, merged, epoch, options.signal)
    const parsedLatest = typeof data.latest_row_id === 'number' && Number.isSafeInteger(data.latest_row_id)
      ? data.latest_row_id
      : extractLatestRowId(merged)
    const hasMore = data.pagination?.has_more === true
    return {
      ...extracted,
      messages: merged,
      latestRowId: parsedLatest,
      dataVersion: data.data_version ?? null,
      messagesEtag: etag,
      messagesUnchanged: false,
      hasMoreHistory: hasMore,
      nextHistoryOffset: hasMore ? (data.pagination?.next_offset ?? null) : null
    }
  }

  private async historyMaterials(
    storedId: string,
    epoch: number,
    startOffset = 0,
    maxPages = 16,
    signal?: AbortSignal
  ): Promise<MaterialsResponse> {
    const pageSize = 500
    let allMessages: TranscriptMessage[] = []
    let currentOffset = Math.max(0, startOffset)
    let hasMoreHistory = false
    let latestRowId: number | null = null
    let dataVersion: string | number | null = null
    let messagesEtag: string | null = null
    for (let pageIndex = 0; pageIndex < maxPages; pageIndex++) {
      const url = new URL(`/api/sessions/${encodeURIComponent(storedId)}/messages`, window.location.origin)
      url.searchParams.set('profile', this.profile)
      url.searchParams.set('limit', String(pageSize))
      if (currentOffset > 0) url.searchParams.set('offset', String(currentOffset))
      url.searchParams.set('order', 'latest')
      url.searchParams.set('inline_images', 'false')
      const response = await fetch(url, signal ? { credentials: 'same-origin', signal } : { credentials: 'same-origin' })
      if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
      if (response.status === 401) {
        clearPreloadedBootstrap()
        void purgeAccountCaches()
        window.dispatchEvent(new Event('studio:auth-expired'))
      }
      if (!response.ok) throw new Error('历史资料读取失败。')
      if (pageIndex === 0) messagesEtag = response.headers?.get?.('etag') ?? null
      const data = await response.json() as {
        messages: TranscriptMessage[]
        latest_row_id?: number | string | null
        data_version?: string | number | null
        pagination?: { has_more?: boolean; next_offset?: number | null }
      }
      if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
      if (pageIndex === 0) {
        if (typeof data.latest_row_id === 'number' && Number.isSafeInteger(data.latest_row_id)) latestRowId = data.latest_row_id
        if (data.data_version !== undefined) dataVersion = data.data_version
      }
      const page = Array.isArray(data.messages) ? data.messages : []
      allMessages = pageIndex === 0 ? page : [...page, ...allMessages]
      const hasMore = typeof data.pagination?.has_more === 'boolean'
        ? data.pagination.has_more
        : page.length >= pageSize
      currentOffset = typeof data.pagination?.next_offset === 'number'
        ? data.pagination.next_offset
        : currentOffset + pageSize
      if (!hasMore) {
        hasMoreHistory = false
        break
      }
      hasMoreHistory = true
    }
    const extracted = await this.extractMaterials(storedId, allMessages, epoch, signal)
    return {
      ...extracted,
      messages: allMessages,
      latestRowId: latestRowId ?? extractLatestRowId(allMessages),
      dataVersion,
      messagesEtag,
      hasMoreHistory,
      nextHistoryOffset: hasMoreHistory ? currentOffset : null
    }
  }

  private async extractMaterials(
    storedId: string,
    messages: TranscriptMessage[],
    epoch: number,
    signal?: AbortSignal
  ): Promise<SessionMaterials> {
    const sources = historySources(messages)
    const receipts = messages.filter(row => row.role === 'tool' && row.tool_call_id && row.content != null).map(row => ({ id: row.tool_call_id!, content: row.content }))
    let project = historyProject(messages)
    if (project) {
      for (const row of messages) if (row.role === 'tool') project = mergeProjectArtifacts(project, projectFromResult(row.content))
      return { project, sources, receipts }
    }
    let recoveredFiles = 0
    // 恢复该会话自己的最近回执，不用“最新项目”猜测当前会话的归属。
    for (const row of messages.toReversed()) {
      if (row.role !== 'tool') continue
      const path = spilloverPath(row.content)
      if (!path) continue
      if (recoveredFiles++ >= 3) break
      const saved = await this.file(path, storedId, false, signal)
      if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
      if (Number(saved.headers.get('content-length')) > 16 * 1024 * 1024) throw new Error('项目回执过大，请在对话中查看项目进度。')
      const project = projectFromResult(await saved.text())
      if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
      if (project) return { project, sources, receipts }
    }
    return { project: historyProject(messages), sources, receipts }
  }

  async file(path: string, storedSessionId: string, preview = false, signal?: AbortSignal): Promise<Response> {
    const epoch = this.startEpoch
    const url = new URL(preview ? '/api/fs/read-text' : '/api/fs/download', window.location.origin)
    url.searchParams.set('profile', this.profile)
    url.searchParams.set('path', path)
    url.searchParams.set('session_id', storedSessionId)
    const response = await fetch(url, signal ? { credentials: 'same-origin', signal } : { credentials: 'same-origin' })
    if (epoch !== this.startEpoch) throw new Error('账号连接已变化。')
    if (response.status === 401) {
      clearPreloadedBootstrap()
      void purgeAccountCaches()
      window.dispatchEvent(new Event('studio:auth-expired'))
    }
    if (!response.ok) throw new Error('暂时无法读取这个文件，请检查它是否仍在项目中。')
    return response
  }
}

export const gateway = new StudioGateway()
