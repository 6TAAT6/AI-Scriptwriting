import { randomId } from '../lib/id'
import { atom, computed } from 'nanostores'
import type { ServerRequest } from '../../../shared/src/json-rpc-channel'
import type { SessionLiveInfo, SessionListRow, FileAttachResult, RpcMethods, TranscriptMessage } from '../../../shared/src/gateway-contract.generated'
import type { ConnectionState } from '../../../shared/src/json-rpc-gateway'
import { $currentUser, isAbortError } from '../accounts/api'
import { resolveNewConversationModel } from '../lib/new-conversation-model'
import { gateway, type MaterialsRequestOptions, type MaterialsResponse } from '../lib/gateway'
import { attachmentBlockReason, attachedFiles, attachedImages } from '../lib/attachments'
import { DOCUMENT_MAX_BYTES, IMAGE_MAX_BYTES, IMAGE_MAX_COUNT, isImageFile, isSupportedFile } from '../../shared/attachments.mjs'
import { historyProject, historySources, mergeProjectArtifacts, projectFromResult, projectMatchesSelection, type Artifact, type ProjectSummary, type SessionMaterials } from '../lib/creative'
import { historyEntries, reduceEvent, restoreToolReceipts, userDisplayText, type Conversation, type Entry, type StudioEvent } from '../lib/transcript'
import { beginTurn, restoreTurn } from '../lib/progress'
import { nativeNotice, restoreSubagents } from '../lib/native-activity'
import { availableSuggestions, selectedSuggestion } from '../lib/suggestions'
import { capabilitySubmissionError, conversationSelection, selectionAfter, composerCapabilityDraft, capabilityOperations, type CapabilityCommand } from '../lib/capabilities'
import { onComposerDraftsPurged, persistComposerDraftUpdates, readPersistedComposerDraft, REGULAR_DRAFT_DEBOUNCE_MS } from '../lib/composer-drafts'
import { extractLatestRowId, ownerFromUser, sameCacheOwner, sessionCache, type CachedSessionSnapshot, type SessionCacheOwner } from '../lib/session-cache'

/** 提示词模板大文本按需动态加载，首次发送消息时再拉取，不阻塞首屏主包。 */
type PromptLanguageModule = typeof import('../lib/prompt-language')
let loadedPromptLanguage: PromptLanguageModule | null = null
let promptLanguageModule: Promise<PromptLanguageModule> | null = null
function loadPromptLanguage() {
  if (loadedPromptLanguage) return Promise.resolve(loadedPromptLanguage)
  return (promptLanguageModule ??= import('../lib/prompt-language').then(mod => {
    loadedPromptLanguage = mod
    return mod
  }))
}
import { modelReasoning, type StudioModelOptions } from '../lib/reasoning'
import { SessionActivity } from './session-activity'
import { SessionPreferenceStore, defaultPreferences, type CreativePreferences, type PreferenceScope } from './session-preferences'
import { $selectedSidebarProjectId, canonicalSidebarSessionId, clearSessionRootAliases, loadSidebar, patchSidebarSession, registerSessionRootAlias, selectSidebarProject, sessionAliasFamily, sidebarSessionProjectId, syncSessionRootAliases } from '../lib/sidebar'

export interface SessionSelection { storedId: string; runtimeId: string; info: SessionLiveInfo }
export interface ComposerState extends CreativePreferences { text: string; attachments: FileAttachResult[]; busy: boolean; capabilityCommands?: CapabilityCommand[] }
export interface ComposerDraftSnapshot { key: string; storedId: string; projectId: string | null; composer: ComposerState }
export interface DraftResumeAlias { from: string; to: string }
export interface WorkspaceDraftSnapshot { selectedKey: string; drafts: ComposerDraftSnapshot[]; aliases: DraftResumeAlias[] }
export interface NavigationState { sessions: SessionListRow[]; loading: boolean; loadingMore?: boolean; historyIncomplete?: boolean; error: string }
export const CONNECTION_LOST_ERROR = '创作连接已断开，重新连接后可恢复已有进度。'
export function clearConnectionErrorOnOpen(state: ConnectionState, navigation: NavigationState): NavigationState {
  return state === 'open' && navigation.error === CONNECTION_LOST_ERROR ? { ...navigation, error: '' } : navigation
}
export interface WorkspaceApi {
  profile: string
  rpc<K extends keyof RpcMethods>(method: K, params: RpcMethods[K]['params']): Promise<RpcMethods[K]['result']>
  prefetchSessions?(limit?: number, offset?: number): Promise<SessionListRow[] | null>
  materials(
    storedId: string,
    prefetchedMessages?: TranscriptMessage[],
    options?: MaterialsRequestOptions
  ): Promise<MaterialsResponse>
  historyPageBatch?(storedId: string, startOffset: number, maxPages?: number, signal?: AbortSignal): Promise<MaterialsResponse>
  sessionReplayBarrier?(runtimeId: string): Promise<boolean> | undefined
  observeSelection?(selection: { runtimeId: string; storedId: string }): void
}

export interface WorkspaceRefreshOptions {
  background?: boolean
  restoreId?: string
  projectsReady?: Promise<void>
  firstPageOnly?: boolean
  onFirstPage?: () => void
  deferMaterialsRetry?: boolean
}

export interface WorkspaceProjects {
  load(): Promise<void>
  selected(): string | null
  select(id: string | null): void
  owner(sessionId: string): string | null
  attach(sessionId: string, projectId: string | null): Promise<boolean>
}

const MODEL_REFRESH_ERROR = '模型目录暂未刷新，请稍后新建对话重试。'
const MAX_MEMORY_DRAFTS = 50
const MAX_CLEARED_DRAFT_KEYS = 64
const MAX_SESSION_META_ENTRIES = 30
const draftHasContent = (draft: ComposerState) => Boolean(draft.text.trim() || draft.attachments.length || draft.capabilityCommands?.length)

function isHttpNotFoundError(reason: unknown): boolean {
  return Boolean(reason && typeof reason === 'object' && 'status' in reason && (reason as { status?: unknown }).status === 404)
}

/** 校验消息列表中的工具回执全部完整，严禁将含 content_omitted/null 的裁剪报文写入本地自属缓存或参与增量短路。 */
function hasCompleteToolResults(messages: TranscriptMessage[] | undefined): boolean {
  return Array.isArray(messages)
    && !messages.some(row => row.role === 'tool' && (row.content == null || row.content_omitted === true))
}

function sameEntry(a: Entry, b: Entry): boolean {
  return a.id === b.id
    && a.role === b.role
    && a.text === b.text
    && Boolean(a.pending) === Boolean(b.pending)
    && a.noticeKind === b.noticeKind
    && a.calls.length === b.calls.length
    && a.revision?.draft === b.revision?.draft
    && a.calls.every((call, idx) => call.id === b.calls[idx]?.id && call.state === b.calls[idx]?.state && call.image === b.calls[idx]?.image && (call.downloads?.length ?? 0) === (b.calls[idx]?.downloads?.length ?? 0))
}

/** 增量对账条目数组：无变化返回原引用零重绘；纯尾部追加时保留前缀对象引用，避免历史块重渲染。 */
function reconcileEntries(previous: Entry[], next: Entry[]): Entry[] {
  if (previous.length === next.length && previous.every((row, index) => sameEntry(row, next[index]))) {
    return previous
  }
  if (previous.length > 0 && next.length > previous.length && previous.every((row, index) => sameEntry(row, next[index]))) {
    return [...previous, ...next.slice(previous.length)]
  }
  return next
}

export class Workspace {
  readonly navigation = atom<NavigationState>({ sessions: [], loading: false, error: '' })
  readonly session = atom<SessionSelection>({ storedId: '', runtimeId: '', info: {} })
  readonly conversation = atom<Conversation>({ runtimeId: '', entries: [], running: false, error: '' })
  readonly activity = new SessionActivity()
  readonly lastSubmissionId = atom('')
  readonly composer = atom<ComposerState>({ text: '', ...defaultPreferences(), attachments: [], busy: false })
  readonly composerBusy = computed(this.composer, state => state.busy)
  readonly composerHasDraft = computed(this.composer, draftHasContent)
  readonly composerAttachments = computed(this.composer, state => state.attachments)
  readonly navigationLoading = computed(this.navigation, state => state.loading)
  readonly sessionStoredId = computed(this.session, state => state.storedId)
  readonly conversationRunning = computed(this.conversation, state => state.running)
  readonly conversationActive = computed(this.conversation, state => state.running || Boolean(state.asyncPending))
  readonly conversationError = computed(this.conversation, state => state.error)
  readonly conversationNeedsVerification = computed(this.conversation, state => state.turn?.state === 'unknown')
  readonly conversationCapabilitiesKey = computed(this.conversation, state => JSON.stringify(conversationSelection(state.entries)))
  readonly hasConversationEntries = computed(this.conversation, state => state.entries.length > 0)
  readonly draftChanges = atom(0)
  private readonly preferences = new SessionPreferenceStore()
  readonly preferenceError = this.preferences.error
  readonly project = atom<ProjectSummary | null>(null)
  readonly sources = atom<Artifact[]>([])
  readonly materialError = atom('')
  readonly olderHistoryOffset = atom<number | null>(null)
  readonly loadingOlderHistory = atom(false)
  readonly models = atom<StudioModelOptions>({ providers: [] })
  readonly reasoning = atom({ saving: false, error: '' })
  readonly modelSwitch = atom({ saving: false, error: '' })
  readonly requests = atom<ServerRequest[]>([])
  readonly connection = atom<ConnectionState>('idle')
  readonly startup = atom({ history: false, models: false })
  readonly restoring = atom(false)
  readonly preparing = computed([this.startup, this.restoring], (startup, restoring) => startup.history || startup.models || restoring)
  private generation = 0
  private accountGeneration = 0
  private refreshGeneration = 0
  private materialRequest = 0
  private restorePending = ''
  private materialsRefreshPending: { epoch: number; storedId: string; lightMaterials: boolean } | null = null
  private opening = ''
  private creationKey = randomId()
  private creating: Promise<SessionSelection> | null = null
  private synchronizing: Promise<void> | null = null
  private queuedSync: {
    models: boolean
    restore: boolean
    materials: boolean
    materialsTarget: { epoch: number; storedId: string } | null
    firstPageOnly: boolean
    lightMaterials: boolean
    refreshProjects: boolean
  } | null = null
  /** 合并同一帧内的正文增量，避免整段 Markdown 在每个 token 上重复解析和布局。 */
  private pendingStreamEvents: StudioEvent[] = []
  private streamFlushTimer: ReturnType<typeof setTimeout> | null = null
  private readonly drafts = new Map<string, ComposerState>()
  /** 仅记录明确清空/删除过的槽位键（有界集合），供维护草稿快照清理，不向 drafts Map 保留空对象。 */
  private readonly clearedDraftKeys = new Set<string>()
  private readonly pendingDraftWrites = new Map<string, ComposerState | null>()
  private draftPersistTimer: ReturnType<typeof setTimeout> | null = null
  private unsubscribeDraftPurge: (() => void) | null = null
  private readonly draftAliases = new Map<string, string>()
  private readonly pendingProjects = new Map<string, string | null>()
  private readonly pendingSessions = new Map<string, SessionListRow>()
  private readonly pendingMaterialsRetry = new Set<string>()
  private readonly forgottenSessions = new Map<string, number>()
  private readonly cancelledRestores = new Set<string>()
  // 将完整文稿库快照与 ETag/revision、profile、会话及主 Agent 原子绑定，仅完整匹配时允许发 304 条件请求。
  private readonly sessionDocMeta = new Map<string, {
    profile: string
    storedId: string
    agentId: string
    revision: string | null
    etag: string | null
    project: ProjectSummary
  }>()
  private liveEventEpoch = 0
  private lastCompletedRuntimeId = ''
  private lastCompletedEventEpoch = 0
  private materialAbortController: AbortController | null = null
  private olderHistoryAbortController: AbortController | null = null
  private deletionGeneration = 0
  private initGeneration = 0
  private hasCompletedFullHistory = false
  private draftProjectId: string | null

  constructor(readonly api: WorkspaceApi, readonly projects?: WorkspaceProjects, private readonly accountRole: () => string | null | undefined = () => undefined) {
    this.draftProjectId = projects?.selected() ?? null
    this.restoreDraftPreferences()
    this.session.subscribe(({ runtimeId, storedId }) => this.api.observeSelection?.({ runtimeId, storedId }))
  }

  get accountEpoch() { return this.accountGeneration }

  get isHistoryComplete() { return this.hasCompletedFullHistory }

  /** 当前内存草稿 Map 键数量（供防泄漏守卫核验）。 */
  get draftCount() { return this.drafts.size }

  /** 主动中止当前会话在途 HTTP 请求（切换会话、卸载或重置时调用，释放并发槽位）。 */
  abortInflightRequests() {
    if (this.materialAbortController) {
      this.materialAbortController.abort()
      this.materialAbortController = null
    }
    if (this.olderHistoryAbortController) {
      this.olderHistoryAbortController.abort()
      this.olderHistoryAbortController = null
    }
  }

  private cancelPendingDraftPersist() {
    if (this.draftPersistTimer !== null) {
      clearTimeout(this.draftPersistTimer)
      this.draftPersistTimer = null
    }
    this.pendingDraftWrites.clear()
    if (this.unsubscribeDraftPurge) {
      this.unsubscribeDraftPurge()
      this.unsubscribeDraftPurge = null
    }
  }

  private currentDraftOwner(): SessionCacheOwner | null {
    const owner = ownerFromUser($currentUser.get())
    if (!owner || owner.profile !== this.api.profile || !sessionCache.isAuthorized(this.api.profile)) return null
    return owner
  }

  private markClearedDraftKey(key: string) {
    this.clearedDraftKeys.delete(key)
    this.clearedDraftKeys.add(key)
    while (this.clearedDraftKeys.size > MAX_CLEARED_DRAFT_KEYS) {
      const oldest = this.clearedDraftKeys.values().next().value
      if (oldest === undefined) break
      this.clearedDraftKeys.delete(oldest)
    }
  }

  flushPendingDraftPersist() {
    if (this.draftPersistTimer !== null) {
      clearTimeout(this.draftPersistTimer)
      this.draftPersistTimer = null
    }
    if (!this.pendingDraftWrites.size) return
    const updates = new Map(this.pendingDraftWrites)
    this.pendingDraftWrites.clear()
    if (this.unsubscribeDraftPurge) {
      this.unsubscribeDraftPurge()
      this.unsubscribeDraftPurge = null
    }
    const activeOwner = this.currentDraftOwner()
    if (!activeOwner) return
    persistComposerDraftUpdates(activeOwner, updates)
  }

  private scheduleDraftPersist(key: string, draft: ComposerState | null) {
    const owner = this.currentDraftOwner()
    if (!owner) return
    const scheduledEpoch = this.accountGeneration
    this.pendingDraftWrites.set(key, draft)
    // 仅在存在在途防抖定时器期间订阅清空信号，登出/401/维护触发时立即清定时器且不长期滞留引用。
    this.unsubscribeDraftPurge ??= onComposerDraftsPurged(() => this.cancelPendingDraftPersist())
    if (this.draftPersistTimer !== null) clearTimeout(this.draftPersistTimer)
    this.draftPersistTimer = setTimeout(() => {
      this.draftPersistTimer = null
      const updates = new Map(this.pendingDraftWrites)
      this.pendingDraftWrites.clear()
      if (this.unsubscribeDraftPurge) {
        this.unsubscribeDraftPurge()
        this.unsubscribeDraftPurge = null
      }
      // 仅在仍处于同一已认证账号与同一账号纪元时落盘，登出/切号后防抖回调直接放弃。
      if (scheduledEpoch !== this.accountGeneration) return
      const activeOwner = this.currentDraftOwner()
      if (!activeOwner || !sameCacheOwner(owner, activeOwner)) return
      persistComposerDraftUpdates(activeOwner, updates)
    }, REGULAR_DRAFT_DEBOUNCE_MS)
  }

  private readDraft(key: string): ComposerState | undefined {
    const cached = this.drafts.get(key)
    if (cached && draftHasContent(cached)) return cached
    if (this.clearedDraftKeys.has(key)) return undefined
    const persisted = readPersistedComposerDraft(this.currentDraftOwner(), key)
    if (!persisted) return undefined
    const hydrated: ComposerState = { ...persisted, busy: false }
    this.drafts.set(key, hydrated)
    return hydrated
  }

  private rememberSessionDocMeta(
    storedId: string,
    revision: string | null,
    etag: string | null,
    project: ProjectSummary | null | undefined
  ) {
    if (!storedId) return
    if ((!revision && !etag) || !project || !project.artifacts.length) {
      this.sessionDocMeta.delete(storedId)
      return
    }
    this.sessionDocMeta.delete(storedId)
    this.sessionDocMeta.set(storedId, {
      profile: this.api.profile,
      storedId,
      agentId: project.agentId || '',
      revision,
      etag,
      project
    })
    while (this.sessionDocMeta.size > MAX_SESSION_META_ENTRIES) {
      const oldest = this.sessionDocMeta.keys().next().value
      if (oldest === undefined) break
      this.sessionDocMeta.delete(oldest)
    }
  }

  private isSameProjectSnapshot(a: ProjectSummary | null, b: ProjectSummary | null): boolean {
    if (a === b) return true
    if (!a || !b) return false
    if (a.id !== b.id || a.stage !== b.stage || a.agentId !== b.agentId || a.artifacts.length !== b.artifacts.length) return false
    return a.artifacts.every((item, idx) => {
      const other = b.artifacts[idx]
      return other && item.id === other.id && item.contentSha256 === other.contentSha256
        && item.downloadPath === other.downloadPath && item.path === other.path && item.content === other.content
    })
  }

  get canAutoUpdate() {
    const current = this.conversation.get()
    return !this.preferenceError.get() && !this.synchronizing && !this.navigation.get().loading && !this.preparing.get()
      && !current.running && !current.asyncPending && !this.requests.get().length && !this.reasoning.get().saving && !this.modelSwitch.get().saving
      && ![this.composer.get(), ...this.drafts.values()].some(draft => draft.busy || draft.text.trim() || draft.attachments.length || draft.capabilityCommands?.length)
      // README 约定其他项目或聊天仍在生成时也不自动刷新；等它们结束后再评估。
      && !this.activity.running.get().size
  }

  reset() {
    this.abortInflightRequests()
    this.cancelPendingDraftPersist()
    this.activity.reset()
    this.cancelStreamEvents()
    this.accountGeneration++
    this.generation++
    this.refreshGeneration++
    this.initGeneration++
    this.creationKey = randomId()
    this.creating = null
    this.synchronizing = null
    this.queuedSync = null
    this.restorePending = ''
    this.materialsRefreshPending = null
    this.opening = ''
    this.drafts.clear()
    this.clearedDraftKeys.clear()
    this.draftAliases.clear()
    this.sessionDocMeta.clear()
    this.liveEventEpoch = 0
    this.lastCompletedRuntimeId = ''
    this.lastCompletedEventEpoch = 0
    clearSessionRootAliases()
    this.pendingProjects.clear()
    this.pendingSessions.clear()
    this.pendingMaterialsRetry.clear()
    this.forgottenSessions.clear()
    this.cancelledRestores.clear()
    this.deletionGeneration = 0
    this.hasCompletedFullHistory = false
    this.draftProjectId = null
    this.navigation.set({ sessions: [], loading: false, error: '' })
    this.session.set({ storedId: '', runtimeId: '', info: {} })
    this.conversation.set({ runtimeId: '', entries: [], running: false, error: '' })
    this.lastSubmissionId.set('')
    this.composer.set({ text: '', ...defaultPreferences(), attachments: [], busy: false })
    this.preferences.clearErrors()
    this.project.set(null)
    this.sources.set([])
    this.materialError.set('')
    this.olderHistoryOffset.set(null)
    this.loadingOlderHistory.set(false)
    this.models.set({ providers: [] })
    this.reasoning.set({ saving: false, error: '' })
    this.modelSwitch.set({ saving: false, error: '' })
    this.requests.set([])
    this.connection.set('idle')
    this.startup.set({ history: false, models: false })
    this.restoring.set(false)
  }

  private storageKey() { return `drama-studio:${this.api.profile}:selected` }

  private preferenceScope(): PreferenceScope { return this.session.get().storedId ? ['session', this.session.get().storedId] : ['draft', this.draftProjectId] }

  private savePreferences() {
    const scope = this.preferenceScope()
    return this.preferences.save(this.api.profile, scope, { ...this.composer.get(), ...(scope[0] === 'draft' ? { draftModel: this.session.get().info } : {}) })
  }

  private restoreDraftPreferences() {
    const { draftModel, ...preferences } = this.preferences.read(this.api.profile, ['draft', this.draftProjectId])
    this.composer.set({ ...this.composer.get(), ...preferences })
    this.session.set({ ...this.session.get(), info: draftModel ?? {} })
    this.editComposer({})
  }

  editComposer(patch: Partial<ComposerState>) {
    const draft = { ...this.composer.get(), ...patch }
    if (draft.region === '欧美') draft.region = '北美'
    const commands = composerCapabilityDraft(draft.text, draft.capabilityCommands).commands
    const northAmericaSelected = selectionAfter(conversationSelection(this.conversation.get().entries), draft.text, commands).skills.includes('north-america-comic')
    const changed = draft.northAmericaSelected !== northAmericaSelected && (northAmericaSelected || draft.northAmericaSelected !== undefined)
    // 只在选中、停用及旧会话首次恢复的边界设置默认，后续手选不会被每次输入覆盖。
    if (changed) {
      draft.region = northAmericaSelected ? '北美' : '中国'
      draft.language = '仅中文'
    }
    draft.northAmericaSelected = northAmericaSelected
    if (['text', 'attachments', 'capabilityCommands'].some(key => Object.hasOwn(patch, key))) {
      this.rememberDraft(this.session.get().storedId || this.draftKey(), draft)
    }
    this.composer.set(draft)
    if (changed || ['region', 'language', 'imageModel'].some(key => Object.hasOwn(patch, key))) this.savePreferences()
  }

  private canUseSuggestion(entryId: string, prompt: string): boolean {
    const session = this.session.get(), conversation = this.conversation.get()
    if (!session.runtimeId || conversation.runtimeId !== session.runtimeId || this.connection.get() !== 'open'
      || this.preparing.get()
      || this.composer.get().busy || this.navigation.get().loading || this.reasoning.get().saving || this.modelSwitch.get().saving
      || this.requests.get().some(request => request.params.session_id === session.runtimeId)) return false
    const available = availableSuggestions(conversation)
    return available?.entryId === entryId && available.suggestions.some(suggestion => suggestion.prompt === prompt)
  }

  editSuggestedReply(entryId: string, prompt: string): boolean {
    if (!this.canUseSuggestion(entryId, prompt)) return false
    const draft = this.composer.get()
    if (!draft.text.endsWith(prompt)) this.editComposer({ text: draft.text.trim() ? `${draft.text}\n\n${prompt}` : prompt })
    return true
  }

  async sendSuggestedReply(entryId: string, prompt: string): Promise<boolean> {
    const draft = this.composer.get()
    if (!this.canUseSuggestion(entryId, prompt) || draft.text.trim() || draft.attachments.length || draft.capabilityCommands?.length) return false
    this.editComposer({ text: prompt })
    await this.send()
    return true
  }

  modelSelection(): SessionLiveInfo {
    const selected = this.session.get()
    if (selected.info.model_selection_required) throw new Error('历史模型当前不可用，请先选择可用的创作模型后继续；历史内容仍可正常查看。')
    return selected.storedId || selected.runtimeId ? selected.info : resolveNewConversationModel(this.models.get(), this.accountRole(), selected.info)
  }

  async selectModel(model: string, provider: string): Promise<void> {
    const selected = this.session.get()
    if (this.modelSwitch.get().saving || this.reasoning.get().saving || this.composer.get().busy || this.navigation.get().loading || this.preparing.get()
      || this.conversation.get().running || this.conversation.get().turn?.state === 'unknown') return
    const row = this.models.get().providers.find(row => row.slug === provider)
    if (!row?.models?.includes(model)) return
    const same = selected.info.model === model && (selected.info.provider === provider || row.aliases?.includes(selected.info.provider || ''))
    if (same && !selected.info.model_selection_required) { this.editComposer({ imageModel: undefined }); return }
    const info = { ...selected.info, model, provider }
    const { efforts, defaultEffort } = modelReasoning(this.models.get(), info)
    const effort = defaultEffort || efforts.find(value => value === info.reasoning_effort)
    if (!selected.runtimeId) {
      this.session.set({ ...selected, info: { ...info, reasoning_effort: effort, reasoning_effort_wire: undefined } })
      this.editComposer({ imageModel: undefined })
      this.reasoning.set({ saving: false, error: '' }); this.modelSwitch.set({ saving: false, error: '' })
      return
    }
    if (this.connection.get() !== 'open') { this.modelSwitch.set({ saving: false, error: '请等待连接恢复后再切换模型。' }); return }
    const generation = ++this.generation
    this.modelSwitch.set({ saving: true, error: '' })
    this.reasoning.set({ saving: false, error: '' })
    try {
      const result = await this.api.rpc('config.set', { profile: this.api.profile, session_id: selected.runtimeId, key: 'model', scope: 'session',
        value: { model, provider, ...(effort ? { reasoning_effort: effort } : {}) } })
      if (generation !== this.generation || this.session.get().runtimeId !== selected.runtimeId) return
      if (result.key !== 'model' || result.value !== model || result.confirm_required || result.info?.model !== model) throw new Error('服务端尚未确认模型切换，请重新打开对话核对。')
      this.session.set({ ...this.session.get(), info: { ...this.session.get().info, ...result.info } })
      this.editComposer({ imageModel: undefined })
    } catch (error) {
      if (generation === this.generation) this.modelSwitch.set({ saving: false, error: error instanceof Error ? error.message : '模型切换失败，请重试。' })
    } finally {
      if (generation === this.generation) this.modelSwitch.set({ ...this.modelSwitch.get(), saving: false })
    }
  }

  async setReasoningEffort(effort: string): Promise<void> {
    if (this.modelSwitch.get().saving || this.reasoning.get().saving || this.composer.get().busy || this.navigation.get().loading || this.preparing.get() || this.conversation.get().running) return
    const selected = this.session.get()
    let modelInfo: SessionLiveInfo
    try { modelInfo = this.modelSelection() }
    catch (error) { this.reasoning.set({ saving: false, error: error instanceof Error ? error.message : '请选择可用的创作模型。' }); return }
    const { efforts } = modelReasoning(this.models.get(), modelInfo)
    if (!efforts.some(value => value === effort)) return
    if (!selected.runtimeId) {
      this.session.set({ ...selected, info: { ...selected.info, reasoning_effort: effort, reasoning_effort_wire: undefined } })
      this.savePreferences()
      this.reasoning.set({ saving: false, error: '' })
      return
    }
    const generation = this.generation
    this.reasoning.set({ saving: true, error: '' })
    try {
      const result = await this.api.rpc('config.set', { profile: this.api.profile, session_id: selected.runtimeId, key: 'reasoning', value: effort, scope: 'session' })
      if (generation !== this.generation || this.session.get().runtimeId !== selected.runtimeId) return
      if (result.key !== 'reasoning' || typeof result.value !== 'string') throw new Error('服务端尚未确认思考强度，请重新打开会话核对。')
      const current = this.session.get()
      this.session.set({ ...current, info: { ...current.info, ...result.info, reasoning_effort: result.info?.reasoning_effort || result.value,
        reasoning_effort_wire: result.info?.reasoning_effort_wire || (current.info.reasoning_effort === result.value ? current.info.reasoning_effort_wire : undefined) } })
    } catch (error) {
      if (generation === this.generation) this.reasoning.set({ saving: false, error: error instanceof Error ? error.message : '思考强度保存失败，请重试。' })
    } finally {
      if (generation === this.generation) this.reasoning.set({ ...this.reasoning.get(), saving: false })
    }
  }

  selectImageModel(model: string, provider: string) {
    if (this.modelSwitch.get().saving || this.composer.get().busy || this.preparing.get() || this.conversation.get().running) return
    if (!this.models.get().providers.some(row => row.slug === provider && row.image_models?.includes(model))) return
    this.editComposer({ imageModel: { model, provider } })
  }

  async refresh({ background = false, restoreId = '', projectsReady, firstPageOnly = false, onFirstPage, deferMaterialsRetry = false }: WorkspaceRefreshOptions = {}): Promise<void> {
    const epoch = this.accountGeneration
    const refreshGeneration = ++this.refreshGeneration
    const activity = this.refreshActivity()
    const sessions: SessionListRow[] = []
    const scanSeenIds = new Set<string>()
    const pageSize = 100
    let restored = false
    let driftDetected = false
    let startDeletionGen = this.deletionGeneration
    const publish = (complete: boolean, terminal = false) => {
      if (epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration) return false
      const consistent = complete && !driftDetected && startDeletionGen === this.deletionGeneration
      const serverIds = new Set<string>()
      let retryConfirmedMaterials = false
      const activeStoredId = this.session.get().storedId
      for (const row of sessions) {
        serverIds.add(row.id)
        this.pendingSessions.delete(row.id)
        if (this.pendingMaterialsRetry.has(row.id)) {
          this.pendingMaterialsRetry.delete(row.id)
          if (activeStoredId && (activeStoredId === row.id || activeStoredId === row.resolved_id)) {
            retryConfirmedMaterials = true
          }
        }
      }
      if (consistent) {
        this.hasCompletedFullHistory = true
        for (const [forgottenId, forgottenAtDelGen] of this.forgottenSessions) {
          if (forgottenAtDelGen <= startDeletionGen && !serverIds.has(forgottenId)) {
            this.forgottenSessions.delete(forgottenId)
          }
        }
      }
      const pending = [...this.pendingSessions.values()].reverse().filter(row => !this.pendingProjects.has(row.id))
      const seen = new Set<string>()
      const merged: SessionListRow[] = []
      for (const row of [...pending, ...sessions]) {
        if (!row?.id || seen.has(row.id) || this.forgottenSessions.has(row.id)) continue
        seen.add(row.id)
        merged.push(row)
      }
      // 仅在无中途删除且无跨页重排漂移的一致完整快照收口时替换旧行；拉取中或发生漂移时保留已知旧行防止截空与漏行。
      if (!consistent) {
        for (const row of this.navigation.get().sessions) {
          if (!row?.id || seen.has(row.id) || this.forgottenSessions.has(row.id)) continue
          seen.add(row.id)
          merged.push(row)
        }
      }
      syncSessionRootAliases(merged)
      this.navigation.set({
        ...this.navigation.get(),
        sessions: merged,
        loadingMore: !consistent && !terminal,
        historyIncomplete: !this.hasCompletedFullHistory,
        error: ''
      })
      if (retryConfirmedMaterials && !deferMaterialsRetry && epoch === this.accountGeneration && this.session.get().storedId === activeStoredId) {
        void this.loadMaterials(this.session.get(), undefined, { documentsOnly: true })
      }
      const draft = this.composer.get()
      if (restoreId && !restored && !this.opening && !this.cancelledRestores.has(restoreId) && !this.forgottenSessions.has(restoreId)
        && !this.session.get().storedId && !draft.text.trim() && !draft.attachments.length && !draft.busy
        && sessions.some(row => (row.id === restoreId || row.resolved_id === restoreId) && !this.forgottenSessions.has(row.id))) {
        restored = true
        void (async () => {
          try {
            if (projectsReady) await projectsReady
          } catch {
            return
          }
          const currentDraft = this.composer.get()
          if (epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration
            || this.opening || this.cancelledRestores.has(restoreId) || this.forgottenSessions.has(restoreId)
            || !this.navigation.get().sessions.some(row => row.id === restoreId || row.resolved_id === restoreId)
            || this.session.get().storedId || currentDraft.text.trim() || currentDraft.attachments.length || currentDraft.busy) return
          await this.open(restoreId)
        })()
      }
      return true
    }
    const fetchPage = async (offset: number) => {
      for (let attempt = 0; ; attempt++) {
        try {
          return await this.api.rpc('session.list', { profile: this.api.profile, include_hidden: true, limit: pageSize, offset })
        } catch (error) {
          if (offset === 0 || attempt > 0 || epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration) throw error
          await new Promise(resolve => setTimeout(resolve, 600))
          if (epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration) throw error
        }
      }
    }
    const loadPage = async (offset: number) => {
      const page = await fetchPage(offset)
      if (offset === 0) onFirstPage?.()
      if (offset > 0 && page.sessions.some(row => row?.id && scanSeenIds.has(row.id))) {
        driftDetected = true
      }
      for (const row of page.sessions) {
        if (row?.id) scanSeenIds.add(row.id)
      }
      sessions.push(...page.sessions)
      const complete = page.sessions.length < pageSize
      return publish(complete) ? page.sessions.length : 0
    }
    const loadRemainingPages = async (firstLength: number) => {
      let currentFirstLength = firstLength
      let rescanAttempts = 0
      const maxRescanAttempts = 3
      while (epoch === this.accountGeneration && refreshGeneration === this.refreshGeneration) {
        for (let offset = pageSize; currentFirstLength === pageSize; offset += pageSize) {
          if (driftDetected || startDeletionGen !== this.deletionGeneration) break
          const pageLength = await loadPage(offset)
          if (epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration) return
          if (driftDetected || startDeletionGen !== this.deletionGeneration || pageLength < pageSize) break
        }
        if (epoch !== this.accountGeneration || refreshGeneration !== this.refreshGeneration) return
        if (!driftDetected && startDeletionGen === this.deletionGeneration) return
        if (rescanAttempts >= maxRescanAttempts) {
          publish(false, true)
          return
        }
        rescanAttempts++
        // 分页中途发生了本端删除或服务端活跃度重排导致跨页交叠：从首页重扫一致快照，避免边界会话漏行消失。
        startDeletionGen = this.deletionGeneration
        driftDetected = false
        scanSeenIds.clear()
        sessions.length = 0
        currentFirstLength = await loadPage(0)
      }
    }
    const reportBackgroundError = (error: unknown) => {
      if (epoch === this.accountGeneration && refreshGeneration === this.refreshGeneration) {
        this.navigation.set({
          ...this.navigation.get(),
          loadingMore: false,
          historyIncomplete: !this.hasCompletedFullHistory,
          error: error instanceof Error ? error.message : String((error as { message?: string })?.message || '历史记录暂未完全同步，请稍后重试。')
        })
      }
    }
    try {
      const firstPageLength = await loadPage(0)
      await activity
      if (firstPageOnly) {
        if (firstPageLength >= pageSize) publish(false, true)
        return
      }
      if (background) {
        void loadRemainingPages(firstPageLength).catch(reportBackgroundError)
        return
      }
      await loadRemainingPages(firstPageLength)
    } catch (error) {
      if (background) {
        reportBackgroundError(error)
        return
      }
      if (epoch === this.accountGeneration && refreshGeneration === this.refreshGeneration) {
        this.navigation.set({
          ...this.navigation.get(),
          loadingMore: false,
          historyIncomplete: !this.hasCompletedFullHistory
        })
      }
      throw error
    }
  }

  private async refreshActivity() {
    this.activity.scope(this.api.profile)
    const ticket = this.activity.ticket()
    try {
      const result = await this.api.rpc('session.active_list', { profile: this.api.profile })
      if (Array.isArray(result.sessions)) this.activity.reconcile(result.sessions, ticket)
    } catch { /* 读取失败保留最近的真实事件，下一次同步再校准。 */ }
  }

  async refreshModels(): Promise<void> {
    const epoch = this.accountGeneration
    // 服务重启等短暂中断时先自动重试一次；成功后清除旧的“目录未刷新”提示，避免提示一直停留在输入框下。
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const result = await this.api.rpc('model.options', { profile: this.api.profile, explicit_only: true, include_unconfigured: false })
        if (epoch !== this.accountGeneration) return
        this.models.set(result as StudioModelOptions)
        if (this.reasoning.get().error === MODEL_REFRESH_ERROR) this.reasoning.set({ ...this.reasoning.get(), error: '' })
        return
      } catch {
        if (epoch !== this.accountGeneration) return
        if (attempt === 0) await new Promise(resolve => setTimeout(resolve, 3000))
      }
    }
    if (epoch === this.accountGeneration) this.reasoning.set({ ...this.reasoning.get(), error: MODEL_REFRESH_ERROR })
  }

  async initialize(restorePrevious = true): Promise<void> {
    const epoch = this.accountGeneration
    const generation = this.generation
    const initGen = ++this.initGeneration
    this.startup.set({ history: true, models: true })
    this.navigation.set({ ...this.navigation.get(), error: '' })
    const restoreId = restorePrevious ? localStorage.getItem(this.storageKey()) || '' : ''
    const projectsReady = this.projects?.load()
    let liveFirstPageArrived = false
    const refreshPromise = this.refresh({
      background: true,
      restoreId,
      projectsReady,
      onFirstPage: () => { liveFirstPageArrived = true }
    })
    const initRefreshGen = this.refreshGeneration
    // 容器冷启动期间并行走边缘只读预读通道，毫秒级先出侧栏历史对话列表；WS session.list 到达后无缝接管校准。
    if (typeof this.api.prefetchSessions === 'function') {
      void this.api.prefetchSessions(100, 0).then(prefetched => {
        if (!prefetched || liveFirstPageArrived || epoch !== this.accountGeneration || initRefreshGen !== this.refreshGeneration) return
        const seen = new Set<string>()
        const merged: SessionListRow[] = []
        const pending = [...this.pendingSessions.values()].reverse().filter(row => !this.pendingProjects.has(row.id))
        for (const row of [...pending, ...prefetched]) {
          if (!row?.id || seen.has(row.id) || this.forgottenSessions.has(row.id)) continue
          seen.add(row.id)
          merged.push(row)
        }
        syncSessionRootAliases(merged)
        this.navigation.set({
          ...this.navigation.get(),
          sessions: merged,
          loadingMore: prefetched.length >= 100,
          historyIncomplete: !this.hasCompletedFullHistory,
          error: ''
        })
        if (initGen === this.initGeneration) {
          this.startup.set({ ...this.startup.get(), history: false })
        }
        const draft = this.composer.get()
        if (restoreId && !this.opening && !this.cancelledRestores.has(restoreId) && !this.forgottenSessions.has(restoreId)
          && !this.session.get().storedId && !draft.text.trim() && !draft.attachments.length && !draft.busy
          && merged.some(row => row.id === restoreId || row.resolved_id === restoreId)) {
          void (async () => {
            try {
              if (projectsReady) await projectsReady
            } catch {
              return
            }
            const currentDraft = this.composer.get()
            if (epoch !== this.accountGeneration || initRefreshGen !== this.refreshGeneration
              || this.opening || this.cancelledRestores.has(restoreId) || this.forgottenSessions.has(restoreId)
              || !this.navigation.get().sessions.some(row => row.id === restoreId || row.resolved_id === restoreId)
              || this.session.get().storedId || currentDraft.text.trim() || currentDraft.attachments.length || currentDraft.busy) return
            await this.open(restoreId)
          })()
        }
      }).catch(() => {})
    }
    const historyRequests = Promise.allSettled([refreshPromise, projectsReady])
    const models = this.api.rpc('model.options', { profile: this.api.profile, explicit_only: true, include_unconfigured: false })
      .then(result => { if (epoch === this.accountGeneration) this.models.set(result as StudioModelOptions) })
      .finally(() => { if (epoch === this.accountGeneration && initGen === this.initGeneration) this.startup.set({ ...this.startup.get(), models: false }) })
    const history = historyRequests.then(async results => {
      if (epoch !== this.accountGeneration) return
      const failure = results.find(result => result.status === 'rejected')
      if (failure?.status === 'rejected') throw failure.reason
      // 首页已可编辑；迟到的恢复不能切走用户主动打开的聊天或覆盖新输入。
      if (generation !== this.generation) return
      if (!this.session.get().storedId) {
        const previousKey = this.draftKey()
        this.draftProjectId = this.projects?.selected() ?? null
        const nextKey = this.draftKey()
        // 侧栏异步恢复上次项目前用户已开始输入：这份草稿随恢复后的归属迁移，旧入口不再保留同一份副本。
        const stored = this.drafts.get(previousKey)
        if (previousKey !== nextKey && stored && draftHasContent(stored) && !this.drafts.has(nextKey)) {
          this.rememberDraft(nextKey, stored)
          this.clearDraft(previousKey)
        } else if (!draftHasContent(this.composer.get())) {
          const persisted = this.readDraft(nextKey)
          if (persisted) this.composer.set({ ...persisted, busy: false })
        }
        this.restoreDraftPreferences()
      }
      const draft = this.composer.get()
      if (draft.text.trim() || draft.attachments.length || draft.busy) return
    }).finally(() => { if (epoch === this.accountGeneration && initGen === this.initGeneration) this.startup.set({ ...this.startup.get(), history: false }) })
    const results = await Promise.allSettled([history, models])
    if (epoch !== this.accountGeneration || initGen !== this.initGeneration) return
    if (results[0].status === 'rejected' && initRefreshGen === this.refreshGeneration) {
      this.navigation.set({ ...this.navigation.get(), error: String(results[0].reason?.message || '工作区数据加载失败，请重试。') })
    } else if (results[1].status === 'rejected' && !this.navigation.get().loadingMore) {
      this.navigation.set({ ...this.navigation.get(), error: String(results[1].reason?.message || '工作区数据加载失败，请重试。') })
    }
  }

  synchronize({
    models = false,
    restore = false,
    materials = false,
    materialsTarget = null as { epoch: number; storedId: string } | null,
    firstPageOnly = false,
    lightMaterials = false,
    refreshProjects = true
  } = {}): Promise<void> {
    const requestedTarget = materials
      ? (materialsTarget ?? (this.session.get().storedId ? { epoch: this.accountGeneration, storedId: this.session.get().storedId } : null))
      : null
    if (this.synchronizing) {
      const prev = this.queuedSync
      const activeStoredId = this.session.get().storedId
      const prevTargetValid = Boolean(
        prev?.materials
        && prev.materialsTarget
        && prev.materialsTarget.epoch === this.accountGeneration
        && prev.materialsTarget.storedId === activeStoredId
      )
      const nextTarget = requestedTarget ?? (prevTargetValid ? prev!.materialsTarget : null)
      this.queuedSync = {
        models: models || Boolean(prev?.models),
        restore: restore || Boolean(prev?.restore),
        materials: Boolean(nextTarget),
        materialsTarget: nextTarget,
        firstPageOnly: prev ? (firstPageOnly && prev.firstPageOnly) : firstPageOnly,
        lightMaterials: prev ? (lightMaterials && prev.lightMaterials) : lightMaterials,
        refreshProjects: prev ? (refreshProjects || prev.refreshProjects) : refreshProjects
      }
      return this.synchronizing
    }
    const epoch = this.accountGeneration, generation = this.generation, selected = this.session.get()
    const explicitMaterialsForSelected = Boolean(
      requestedTarget
      && requestedTarget.epoch === epoch
      && requestedTarget.storedId === selected.storedId
    )
    const hasPendingMaterials = Boolean(
      this.materialsRefreshPending
      && this.materialsRefreshPending.epoch === epoch
      && this.materialsRefreshPending.storedId === selected.storedId
    )
    const wantMaterialsAtStart = explicitMaterialsForSelected || hasPendingMaterials
    const effectiveLightMaterials = explicitMaterialsForSelected
      ? lightMaterials
      : (hasPendingMaterials ? this.materialsRefreshPending!.lightMaterials : lightMaterials)
    const before = this.navigation.get().sessions.find(row => row.id === selected.storedId)?.message_count
    const operation = (async () => {
      const refreshPromise = this.refresh({ firstPageOnly, deferMaterialsRetry: wantMaterialsAtStart })
      const syncRefreshGen = this.refreshGeneration
      const tasks: Promise<unknown>[] = [refreshPromise]
      if (refreshProjects && this.projects) tasks.push(this.projects.load())
      if (models) tasks.push(this.refreshModels())
      const results = await Promise.allSettled(tasks)
      if (epoch !== this.accountGeneration || generation !== this.generation) {
        if (wantMaterialsAtStart && epoch === this.accountGeneration && selected.storedId && this.session.get().storedId === selected.storedId) {
          this.materialsRefreshPending = { epoch, storedId: selected.storedId, lightMaterials: effectiveLightMaterials }
        }
        return
      }
      if (results[0].status === 'rejected') {
        if (wantMaterialsAtStart && selected.storedId && this.session.get().storedId === selected.storedId) {
          this.materialsRefreshPending = { epoch, storedId: selected.storedId, lightMaterials: effectiveLightMaterials }
        }
        if (syncRefreshGen === this.refreshGeneration) {
          this.navigation.set({
            ...this.navigation.get(),
            loadingMore: false,
            historyIncomplete: !this.hasCompletedFullHistory,
            error: '对话状态暂未同步，恢复连接后会自动重试。'
          })
        }
        return
      }
      if (syncRefreshGen !== this.refreshGeneration) {
        if (wantMaterialsAtStart && selected.storedId && this.session.get().storedId === selected.storedId) {
          this.materialsRefreshPending = { epoch, storedId: selected.storedId, lightMaterials: effectiveLightMaterials }
        }
        return
      }
      if (!selected.storedId || this.session.get().storedId !== selected.storedId) return
      if (this.navigation.get().loading || this.modelSwitch.get().saving) {
        if (wantMaterialsAtStart) {
          this.materialsRefreshPending = { epoch, storedId: selected.storedId, lightMaterials: effectiveLightMaterials }
        }
        if (restore) this.restorePending = selected.storedId
        return
      }
      const after = this.navigation.get().sessions.find(row => row.id === selected.storedId)?.message_count
      const pendingNow = Boolean(
        this.materialsRefreshPending
        && this.materialsRefreshPending.epoch === epoch
        && this.materialsRefreshPending.storedId === selected.storedId
      )
      const wantMaterials = explicitMaterialsForSelected || pendingNow
      const needsRestore = restore || this.restorePending === selected.storedId || this.conversation.get().turn?.state === 'unknown'
      if (!this.composer.get().busy && (needsRestore || !wantMaterials && before !== after && !this.conversation.get().running && !this.conversation.get().asyncPending)) {
        await this.open(selected.storedId, { background: true, forceMaterials: wantMaterials })
      } else {
        // 回合完成显式要求刷新资料（materials=true）时，即使首轮新会话仍在 pendingSessions 中也必须立即同步右侧创作资料。
        if (wantMaterials || (before !== after && !this.pendingSessions.has(selected.storedId))) {
          if (pendingNow) this.materialsRefreshPending = null
          // 轻量同步仅调用文档库接口，避免不传 prefetchedMessages 触发 16 页历史消息全量翻页。
          await this.loadMaterials(selected, undefined, effectiveLightMaterials ? { documentsOnly: true } : undefined)
        }
        if (this.conversation.get().asyncPending) {
          const beforeSubagents = this.conversation.get().entries.filter(row => row.subagent).map(row => row.subagent)
          const snapshot = await this.api.rpc('subagent.list', { profile: this.api.profile, session_id: selected.runtimeId })
          const current = this.conversation.get()
          const currentSubagents = current.entries.filter(row => row.subagent).map(row => row.subagent)
          if (epoch === this.accountGeneration && generation === this.generation && beforeSubagents.length === currentSubagents.length
            && beforeSubagents.every((row, index) => row === currentSubagents[index])) this.conversation.set(restoreSubagents(current, snapshot.subagents ?? [], snapshot.delegations ?? []))
        }
      }
    })().finally(() => {
      if (this.synchronizing !== operation) return
      this.synchronizing = null
      const queued = this.queuedSync
      this.queuedSync = null
      if (queued && epoch === this.accountGeneration) void this.synchronize(queued).catch(() => {})
    })
    this.synchronizing = operation
    return operation
  }

  private draftKey(projectId = this.draftProjectId) { return `new:${projectId ?? 'recent'}` }

  private draftFamily(key: string): Set<string> {
    const family = new Set([key])
    let changed = true
    while (changed) {
      changed = false
      for (const [from, to] of this.draftAliases) if (family.has(from) || family.has(to)) {
        if (!family.has(from)) { family.add(from); changed = true }
        if (!family.has(to)) { family.add(to); changed = true }
      }
    }
    return family
  }

  private rememberDraft(key: string, draft: ComposerState) {
    const filled = draftHasContent(draft)
    for (const other of this.draftFamily(key)) if (other !== key) {
      const previous = this.drafts.get(other)
      if (!filled || previous && !draftHasContent(previous)) {
        this.drafts.delete(other)
        if (!filled) {
          this.markClearedDraftKey(other)
          this.scheduleDraftPersist(other, null)
        }
      }
    }
    if (!filled) {
      // 清空内容直接 delete 避免 drafts Map 泄漏；用有界 clearedDraftKeys 记录墓碑供维护草稿同步清除。
      this.drafts.delete(key)
      this.markClearedDraftKey(key)
      this.scheduleDraftPersist(key, null)
      return
    }
    this.clearedDraftKeys.delete(key)
    const snapshot: ComposerState = { ...draft, busy: false }
    this.drafts.delete(key)
    this.drafts.set(key, snapshot)
    while (this.drafts.size > MAX_MEMORY_DRAFTS) {
      const oldest = this.drafts.keys().next().value
      if (oldest === undefined || oldest === key) break
      this.drafts.delete(oldest)
    }
    this.scheduleDraftPersist(key, snapshot)
  }

  restoreComposerDraft(draft: ComposerState) {
    this.rememberDraft(this.session.get().storedId || this.draftKey(), draft)
    this.composer.set(draft)
  }

  private stashDraft() {
    const key = this.session.get().storedId || this.draftKey(), draft = this.composer.get()
    if (this.drafts.has(key) || draftHasContent(draft)) this.rememberDraft(key, draft)
  }

  maintenanceDraftSnapshot(): WorkspaceDraftSnapshot {
    const selected = this.session.get(), selectedKey = selected.storedId || this.draftKey()
    const drafts = new Map(this.drafts), current = this.composer.get()
    if (drafts.has(selectedKey) || current.text.trim() || current.attachments.length || current.capabilityCommands?.length) drafts.set(selectedKey, { ...current })
    // 仅在生成维护草稿快照时附加已显式清空槽位的空墓碑，不回写进内存 drafts Map。
    for (const clearedKey of this.clearedDraftKeys) {
      if (!drafts.has(clearedKey)) {
        drafts.set(clearedKey, { text: '', ...defaultPreferences(), attachments: [], capabilityCommands: [], busy: false })
      }
    }
    return { selectedKey, aliases: [...this.draftAliases].map(([from, to]) => ({ from, to })), drafts: [...drafts].map(([key, composer]) => {
      const project = key.startsWith('new:') ? key.slice(4) : null
      return { key, storedId: key === selectedKey ? selected.storedId : project === null ? key : '',
        projectId: key === selectedKey && !selected.storedId ? this.draftProjectId : project === 'recent' ? null : project, composer }
    }) }
  }

  private clearDraft(key: string) {
    // 直接从内存 Map delete 防泄漏；有界 clearedDraftKeys 记录墓碑供维护副本清理，reset 的空集合不抹掉维护副本。
    for (const other of this.draftFamily(key)) {
      this.drafts.delete(other)
      this.markClearedDraftKey(other)
      this.scheduleDraftPersist(other, null)
    }
    this.draftChanges.set(this.draftChanges.get() + 1)
  }

  forgetConversation(storedId: string) {
    const family = new Set([
      ...this.draftFamily(storedId),
      ...sessionAliasFamily(storedId, this.navigation.get().sessions)
    ])
    for (const id of family) this.activity.forget(id)
    // 只有删掉的正是当前或正在打开的对话（含其压缩根/末端别名）才作废进行中的操作；删除其他聊天不影响当前对话。
    const current = family.has(this.session.get().storedId) || family.has(this.opening)
    if (current) {
      this.abortInflightRequests()
      this.cancelStreamEvents()
      this.generation++
      this.restoring.set(false)
    }
    this.clearDraft(storedId)
    this.deletionGeneration++
    for (const id of family) {
      void sessionCache.delete(id, this.api.profile)
      this.sessionDocMeta.delete(id)
      this.preferences.remove(this.api.profile, ['session', id])
      this.pendingProjects.delete(id)
      this.pendingSessions.delete(id)
      this.cancelledRestores.add(id)
      this.forgottenSessions.set(id, this.deletionGeneration)
    }
    if (family.has(this.restorePending)) this.restorePending = ''
    const selected = this.session.get()
    if (family.has(selected.storedId)) {
      this.creationKey = randomId()
      this.draftProjectId = this.projects ? this.projects.selected() : this.draftProjectId
      this.session.set({ storedId: '', runtimeId: '', info: {} })
      this.conversation.set({ runtimeId: '', entries: [], running: false, error: '' })
      this.requests.set(this.requests.get().filter(request => request.params.session_id !== selected.runtimeId))
      this.composer.set(this.readDraft(this.draftKey()) ?? { text: '', capabilityCommands: [], ...defaultPreferences(), attachments: [], busy: false })
      this.restoreDraftPreferences()
      this.reasoning.set({ saving: false, error: '' })
      this.modelSwitch.set({ saving: false, error: '' })
      this.project.set(null)
      this.sources.set([])
      this.materialError.set('')
    }
    const savedStored = localStorage.getItem(this.storageKey())
    if (savedStored && family.has(savedStored)) localStorage.removeItem(this.storageKey())
    this.navigation.set({
      ...this.navigation.get(),
      sessions: this.navigation.get().sessions.filter(row => !family.has(row.id) && (!row.resolved_id || !family.has(row.resolved_id))),
      loading: false
    })
  }

  newConversation(projectId: string | null = this.projects?.selected() ?? null) {
    if (this.composer.get().busy) return
    this.abortInflightRequests()
    this.cancelStreamEvents()
    this.generation++
    this.restorePending = ''
    this.opening = ''
    this.restoring.set(false)
    this.creationKey = randomId()
    this.stashDraft()
    const hadModelRefreshError = this.reasoning.get().error === MODEL_REFRESH_ERROR
    this.reasoning.set({ saving: false, error: '' })
    this.modelSwitch.set({ saving: false, error: '' })
    this.projects?.select(projectId)
    this.draftProjectId = projectId
    this.session.set({ storedId: '', runtimeId: '', info: {} })
    this.conversation.set({ runtimeId: '', entries: [], running: false, error: '' })
    this.project.set(null)
    this.sources.set([])
    this.materialError.set('')
    this.olderHistoryOffset.set(null)
    this.loadingOlderHistory.set(false)
    this.composer.set(this.readDraft(this.draftKey(projectId)) ?? { text: '', capabilityCommands: [], ...defaultPreferences(), attachments: [], busy: false })
    this.restoreDraftPreferences()
    this.navigation.set({ ...this.navigation.get(), loading: false, error: '' })
    localStorage.removeItem(this.storageKey())
    if (this.connection.get() === 'open' && (hadModelRefreshError || !this.models.get().providers.length)) void this.refreshModels()
  }

  /** 首页“保存到”：还没发送的新对话只改归属，正在输入的内容和创作偏好随之迁移，不另开对话。 */
  retargetNewConversation(projectId: string | null) {
    if (this.composer.get().busy || this.session.get().storedId || projectId === this.draftProjectId) return
    const from = this.draftKey(), to = this.draftKey(projectId)
    const current = this.composer.get(), waiting = this.readDraft(to)
    this.projects?.select(projectId)
    this.draftProjectId = projectId
    // 目标位置原有未发送的草稿换回原位置，两份都不丢。
    if (waiting && draftHasContent(waiting)) this.rememberDraft(from, waiting)
    else if (this.drafts.has(from) || this.currentDraftOwner()) this.clearDraft(from)
    if (draftHasContent(current) || this.drafts.has(to)) this.rememberDraft(to, current)
    this.savePreferences()
    this.draftChanges.set(this.draftChanges.get() + 1)
  }

  async open(storedId: string, { background = false, forceMaterials = false } = {}): Promise<void> {
    const entryEpoch = this.accountGeneration
    if (this.composer.get().busy || (background && this.modelSwitch.get().saving)) {
      if (forceMaterials && this.session.get().storedId === storedId) {
        this.materialsRefreshPending = { epoch: entryEpoch, storedId, lightMaterials: true }
      }
      return
    }
    const currentSession = this.session.get()
    const isSameStoredSession = Boolean(
      currentSession.storedId
      && (currentSession.storedId === storedId
        || sessionAliasFamily(storedId, this.navigation.get().sessions).has(currentSession.storedId))
    )
    if (!isSameStoredSession) {
      if (this.materialsRefreshPending && (this.materialsRefreshPending.epoch !== entryEpoch || this.materialsRefreshPending.storedId !== storedId)) {
        this.materialsRefreshPending = null
      }
      if (this.queuedSync?.materialsTarget && (this.queuedSync.materialsTarget.epoch !== entryEpoch || this.queuedSync.materialsTarget.storedId !== storedId)) {
        this.queuedSync = { ...this.queuedSync, materials: false, materialsTarget: null }
      }
    }
    const keepInput = background && isSameStoredSession
    const preserveLiveRuntime = isSameStoredSession && Boolean(currentSession.runtimeId)
    // 重开当前已有实时运行态的会话时保留已排队正文增量，避免丢失 32ms 批处理窗口内的实时 delta；
    // 切换至其他会话立即中止旧会话在途 HTTP 请求并清空旧流队列，释放浏览器并发连接槽位。
    if (!preserveLiveRuntime) {
      this.abortInflightRequests()
      this.cancelStreamEvents()
    } else if (!keepInput) {
      this.abortInflightRequests()
    }
    const before = this.conversation.get()
    const beforeRuntimeId = currentSession.runtimeId
    const startLiveEventEpoch = this.liveEventEpoch
    const generation = ++this.generation
    this.opening = storedId
    const accountEpoch = this.accountGeneration, profile = this.api.profile
    this.stashDraft()
    this.reasoning.set({ saving: false, error: '' })
    this.modelSwitch.set({ saving: false, error: '' })
    // 无论是后台重读还是主动点击重开同一会话（含缓存预填后双击），恢复完成前始终置 restoring=true，
    // 保持画面可见无骨架闪屏，同时严格拦截发送、切模型与重复新建会话。
    this.restoring.set(keepInput || isSameStoredSession)

    const cacheRef: { hit: CachedSessionSnapshot | null } = { hit: null }
    let appliedCache = false
    let resumeSettled = false
    const applyCachedSnapshot = (snapshot: CachedSessionSnapshot) => {
      if (resumeSettled || generation !== this.generation || accountEpoch !== this.accountGeneration) return
      if (!sessionCache.isAuthorized(profile)) return
      cacheRef.hit = snapshot
      appliedCache = true
      // 保持 loading=false 秒开可读与输入框可打字，同时置 restoring=true 拦截发送/传附件/切模型直至 session.resume 绑定真实 runtimeId。
      this.restoring.set(true)
      this.session.set({ storedId, runtimeId: '', info: snapshot.info ?? {} })
      const canonicalForCache = canonicalSidebarSessionId(storedId, this.navigation.get().sessions)
      if (this.projects) this.projects.select(this.projects.owner(canonicalForCache))
      // 缓存预填阶段始终使用只读占位 runtimeId，禁止在 session.resume 返回前提前吃进实时流造成残句闪屏。
      this.conversation.set({
        runtimeId: `cached:${storedId}`,
        entries: historyEntries(snapshot.messages),
        running: false,
        error: ''
      })
      this.project.set(snapshot.project)
      this.sources.set(snapshot.sources)
      this.materialError.set('')
      this.olderHistoryOffset.set(null)
      this.loadingOlderHistory.set(false)
      // 仅当缓存明确标记来自完整 /session-documents 200 且保存了独立完整快照时才恢复 ETag；旧格式缓存仅作界面预填。
      if (snapshot.documentsComplete === true && snapshot.documentsProject?.artifacts?.length && (snapshot.documentsRevision || snapshot.documentsEtag)) {
        this.rememberSessionDocMeta(storedId, snapshot.documentsRevision ?? null, snapshot.documentsEtag ?? null, snapshot.documentsProject)
      }
      this.composer.set({
        ...(this.readDraft(storedId) ?? { text: '', capabilityCommands: [], attachments: [], busy: false }),
        ...this.preferences.read(profile, ['session', storedId], snapshot.messages)
      })
      this.editComposer({})
      this.navigation.set({ ...this.navigation.get(), loading: false, error: '' })
    }

    // 仅在切换至其他会话且服务端鉴权通过时启用秒开缓存；重开当前会话直接沿用屏幕现态，避免回退旧缓存并清空 runtimeId。
    if (!background && !isSameStoredSession && sessionCache.isAuthorized(profile)) {
      const syncHit = sessionCache.getSync(storedId, profile)
      if (syncHit) {
        applyCachedSnapshot(syncHit)
      } else {
        this.navigation.set({ ...this.navigation.get(), loading: !keepInput, error: '' })
        void sessionCache.get(storedId, profile).then(idbHit => {
          if (idbHit) applyCachedSnapshot(idbHit)
        }).catch(() => {})
      }
    } else {
      this.navigation.set({ ...this.navigation.get(), loading: !keepInput && !isSameStoredSession, error: '' })
    }

    try {
      const resume = () => this.api.rpc('session.resume', {
        // lazy 只用于子代理观察窗口；创作续聊须恢复已保存的模型、供应商与思考配置。
        profile: this.api.profile, session_id: storedId, lazy: false,
        eager_build: false, source: 'web', close_on_disconnect: false,
        inline_images: false, include_tool_results: true
      })
      let result = await resume()
      if (generation !== this.generation) return
      const replay = this.api.sessionReplayBarrier?.(result.session_id)
      if (replay) {
        if (!await replay || generation !== this.generation) return
        // 其他会话也可能仍在重连回放；回放结束后重读，避免旧完成事件覆盖新轮正文。
        result = await resume()
      }
      if (generation !== this.generation) return
      resumeSettled = true
      if (preserveLiveRuntime) this.flushStreamEvents()
      const liveAdvancedSameRuntime = Boolean(
        preserveLiveRuntime
        && !appliedCache
        && result.session_id === beforeRuntimeId
        && (this.liveEventEpoch !== startLiveEventEpoch || this.conversation.get() !== before)
      )
      // 后台静默重读期间若收到同一运行会话的实时事件，让步并标记待同步，避免旧快照覆盖新进展。
      if (keepInput && liveAdvancedSameRuntime) {
        this.restorePending = storedId
        if (forceMaterials) this.materialsRefreshPending = { epoch: accountEpoch, storedId, lightMaterials: true }
        return
      }
      this.restorePending = ''
      this.opening = ''
      const selected = { runtimeId: result.session_id, storedId: result.stored_session_id || storedId, info: result.info }
      if (storedId !== selected.storedId) {
        registerSessionRootAlias(selected.storedId, storedId)
      }
      const migrateDraft = storedId !== selected.storedId && accountEpoch === this.accountGeneration && profile === this.api.profile
      if (migrateDraft) {
        const previous = this.draftAliases.get(storedId), key = this.drafts.has(storedId) ? storedId : previous
        const draft = key ? this.drafts.get(key) : undefined
        if (draft && !this.drafts.has(selected.storedId)) { this.drafts.set(selected.storedId, draft); this.drafts.delete(key!) }
        for (const [from, to] of this.draftAliases) if (to === storedId || to === previous) this.draftAliases.set(from, selected.storedId)
        if (previous && previous !== selected.storedId) this.draftAliases.set(previous, selected.storedId)
        this.draftAliases.set(storedId, selected.storedId)
      }
      this.session.set(selected)
      this.activity.scope(this.api.profile)
      this.activity.bind(selected.runtimeId, selected.storedId, Boolean(result.running ?? result.info.running))
      if (document.visibilityState !== 'hidden') { this.activity.markRead(storedId); this.activity.markRead(selected.storedId) }
      const canonicalStoredId = canonicalSidebarSessionId(selected.storedId, this.navigation.get().sessions)
      if (this.projects) this.projects.select(this.projects.owner(canonicalStoredId))
      const initialHistoryEntries = historyEntries(result.messages)
      const initialHistoryIds = new Set(initialHistoryEntries.map(entry => entry.id))
      const nextEntries: Entry[] = [...initialHistoryEntries]
      const running = Boolean(result.running ?? result.info.running)
      if (result.inflight?.assistant) nextEntries.push({ id: 'inflight', role: 'assistant', text: result.inflight.assistant, calls: [], pending: running })
      if (result.inflight?.display_kind === 'auto_continue') nextEntries.push(nativeNotice('inflight-auto-continue', 'auto_continue', '正在自动恢复上次中断的任务'))
      if (result.auto_continue) nextEntries.push(nativeNotice('resume-auto-continue', 'auto_continue', `正在自动恢复上次中断的任务（第 ${result.auto_continue.attempt} 次）`))
      const cachedHit = cacheRef.hit
      const reconciledEntries = cachedHit ? reconcileEntries(this.conversation.get().entries, nextEntries) : nextEntries
      const state: Conversation = {
        runtimeId: result.session_id,
        entries: reconciledEntries,
        running,
        error: result.inflight?.error || '',
        turn: restoreTurn(result)
      }
      const prevConv = this.conversation.get()
      // 主动重开期间只要同一 runtimeId 已消费实时事件（含同条回复上的新增流式文本、工具事件或完成事件），
      // 绝不用迟到的旧快照回退正文或丢失 seenEvents 去重记录，改为保留领先状态并标记后台同步。
      if (liveAdvancedSameRuntime) {
        this.restorePending = selected.storedId
        if (forceMaterials) this.materialsRefreshPending = { epoch: accountEpoch, storedId: selected.storedId, lightMaterials: true }
      } else {
        const convUnchanged = Boolean(
          cachedHit
          && prevConv.runtimeId === state.runtimeId
          && prevConv.entries === state.entries
          && prevConv.running === state.running
          && prevConv.error === state.error
          && JSON.stringify(prevConv.turn ?? null) === JSON.stringify(state.turn ?? null)
        )
        if (!convUnchanged) this.conversation.set(state)
      }
      const resumedProject = historyProject(result.messages)
      const resumedSources = historySources(result.messages)
      if (!cachedHit || resumedProject) {
        this.project.set(cachedHit ? mergeProjectArtifacts(resumedProject, cachedHit.project) : resumedProject)
      }
      if (!cachedHit || resumedSources.length) {
        this.sources.set(resumedSources.length ? resumedSources : (cachedHit?.sources ?? []))
      }
      this.materialError.set('')
      this.olderHistoryOffset.set(null)
      this.loadingOlderHistory.set(false)
      this.preferences.migrate(this.api.profile, storedId, selected.storedId)
      if (keepInput) {
        this.rememberDraft(selected.storedId, { ...this.composer.get(), busy: false })
        this.savePreferences()
      }
      else this.composer.set({ ...(this.readDraft(selected.storedId) ?? { text: '', capabilityCommands: [], attachments: [], busy: false }),
        ...this.preferences.read(this.api.profile, ['session', selected.storedId], result.messages) })
      this.editComposer({})
      if (migrateDraft) this.draftChanges.set(this.draftChanges.get() + 1)
      localStorage.setItem(this.storageKey(), selected.storedId)
      const toolCoverageComplete = typeof result.tool_results_complete === 'boolean'
        ? result.tool_results_complete
        : hasCompleteToolResults(result.messages)
      const prefetchedComplete = Array.isArray(result.messages)
        && toolCoverageComplete
        && !result.hydrating
        && !result.messages_omitted
        && !state.running
        && !state.asyncPending
      // 仅当 resume 返回完整无裁剪的历史（prefetchedComplete）时才在此阶段写入缓存，避免不完整报文覆盖已有完整缓存。
      if (sessionCache.isAuthorized(profile) && prefetchedComplete) {
        const docMeta = this.sessionDocMeta.get(selected.storedId)
        const hasVerifiedMeta = Boolean(docMeta && docMeta.profile === profile && docMeta.storedId === selected.storedId && docMeta.project.artifacts.length)
        // 压缩旋转到新编号（storedId !== selected.storedId）时，绝不把旧编号的 ETag/完整文稿快照转存到新编号。
        const sameCachedId = Boolean(cachedHit && cachedHit.storedId === selected.storedId)
        const hasVerifiedCachedDocs = Boolean(
          sameCachedId
          && cachedHit?.documentsComplete === true
          && cachedHit.documentsProject?.artifacts?.length
          && (cachedHit.documentsEtag || cachedHit.documentsRevision)
        )
        void sessionCache.set(selected.storedId, {
          runtimeId: selected.runtimeId,
          info: selected.info,
          messages: result.messages,
          latestRowId: extractLatestRowId(result.messages),
          messagesEtag: sameCachedId ? (cachedHit?.messagesEtag ?? null) : null,
          documentsRevision: hasVerifiedMeta ? docMeta!.revision : (hasVerifiedCachedDocs ? cachedHit!.documentsRevision ?? null : null),
          documentsEtag: hasVerifiedMeta ? docMeta!.etag : (hasVerifiedCachedDocs ? cachedHit!.documentsEtag ?? null : null),
          documentsComplete: hasVerifiedMeta || hasVerifiedCachedDocs,
          documentsProject: hasVerifiedMeta ? docMeta!.project : (hasVerifiedCachedDocs ? cachedHit!.documentsProject! : null),
          project: this.project.get(),
          sources: this.sources.get()
        }, profile)
      }
      const hadPendingMaterials = Boolean(
        this.materialsRefreshPending
        && this.materialsRefreshPending.epoch === accountEpoch
        && (this.materialsRefreshPending.storedId === storedId || this.materialsRefreshPending.storedId === selected.storedId)
      )
      const shouldForceMaterials = forceMaterials || hadPendingMaterials
      if (hadPendingMaterials && !liveAdvancedSameRuntime) this.materialsRefreshPending = null
      if (!this.pendingSessions.has(selected.storedId)) {
        const resumedLatestRowId = extractLatestRowId(result.messages)
        // 仅当本地缓存本身工具回执完整且无省略时才允许走 since_row_id 增量短路，否则全量补拉避免回执与稿件永久缺失。
        const canIncrementalSync = Boolean(
          cachedHit
          && !prefetchedComplete
          && !result.messages_omitted
          && cachedHit.latestRowId !== null
          && hasCompleteToolResults(cachedHit.messages)
          && (resumedLatestRowId === null || resumedLatestRowId >= cachedHit.latestRowId)
        )
        void this.loadMaterials(
          selected,
          prefetchedComplete ? result.messages : undefined,
          {
            backfillTranscript: Boolean(result.messages_omitted),
            initialHistoryIds,
            cachedSnapshot: cachedHit ?? undefined,
            incrementalSync: canIncrementalSync
          }
        )
      } else if (shouldForceMaterials) {
        // 恢复路径与首轮显式刷新重叠时，即便新会话仍在 pendingSessions，恢复完成后仍须用最新会话标识刷新一次轻量资料。
        void this.loadMaterials(selected, undefined, { documentsOnly: true })
      }
      void this.loadNativeActivity(selected, generation)
    } catch (error) {
      if (generation === this.generation) this.navigation.set({ ...this.navigation.get(), error: error instanceof Error ? error.message : '无法打开这段对话。' })
    } finally {
      if (this.opening === storedId && generation === this.generation) this.opening = ''
      if (generation === this.generation) {
        this.restoring.set(false)
        this.navigation.set({ ...this.navigation.get(), loading: false })
      }
    }
  }

  private async loadNativeActivity(selected: SessionSelection, generation: number) {
    const matches = () => generation === this.generation && selected.runtimeId === this.session.get().runtimeId
    const before = this.conversation.get().entries.filter(row => row.subagent).map(row => row.subagent)
    const results = await Promise.allSettled([
      this.api.rpc('subagent.list', { profile: this.api.profile, session_id: selected.runtimeId }),
      this.api.rpc('session.events.since', { session_id: selected.runtimeId, last_seen: 0 })
    ])
    if (!matches()) return
    let state = this.conversation.get()
    const current = state.entries.filter(row => row.subagent).map(row => row.subagent)
    const snapshotCurrent = before.length === current.length && before.every((row, index) => row === current[index])
    if (results[1].status === 'fulfilled') {
      // 历史消息已经包含正文与工具；这里只补原生状态，避免重放正文或重新触发任务。
      for (const event of results[1].value.events ?? []) {
        if (typeof event.type !== 'string' || !event.payload || typeof event.payload !== 'object') continue
        if (!event.type.startsWith('subagent.') && !['review.summary', 'background.complete'].includes(event.type)) continue
        state = reduceEvent(state, { ...event, replayed: true, replayEpoch: results[1].value.epoch } as StudioEvent)
      }
    }
    if (results[0].status === 'fulfilled' && snapshotCurrent) state = restoreSubagents(state, results[0].value.subagents ?? [], results[0].value.delegations ?? [])
    this.conversation.set(state)
  }

  private materialWatermark(entries: Entry[]): { key: string; docCalls: number } {
    const parts: string[] = []
    let docCalls = 0
    for (const entry of entries) {
      if (entry.role === 'user') {
        parts.push(`u:${entry.id}`)
      } else if (entry.role === 'activity') {
        for (const call of entry.calls) {
          parts.push(`t:${call.id}:${call.state === 'running' ? 'r' : 'd'}`)
          if (['drama_agent_document', 'drama_submit', 'drama_confirm', 'drama_export', 'drama_export_docx'].includes(call.name) && call.state !== 'running') {
            docCalls++
          }
        }
      }
    }
    return { key: parts.join('|'), docCalls }
  }

  async loadMaterials(
    selected = this.session.get(),
    prefetchedMessages?: TranscriptMessage[],
    options?: {
      backfillTranscript?: boolean
      initialHistoryIds?: Set<string>
      documentsOnly?: boolean
      cachedSnapshot?: CachedSessionSnapshot
      incrementalSync?: boolean
      force?: boolean
    }
  ) {
    const epoch = this.accountGeneration
    if (!selected.storedId) return
    const generation = this.generation, request = ++this.materialRequest, project = this.project.get()
    const sources = this.sources.get()
    const initialWatermark = this.materialWatermark(this.conversation.get().entries)
    const matches = () => epoch === this.accountGeneration && generation === this.generation
      && request === this.materialRequest && this.session.get().runtimeId === selected.runtimeId
    if (this.materialAbortController) this.materialAbortController.abort()
    const controller = new AbortController()
    this.materialAbortController = controller
    const docMeta = this.sessionDocMeta.get(selected.storedId)
    const cachedSnapshot = options?.cachedSnapshot ?? sessionCache.getSync(selected.storedId, this.api.profile) ?? undefined
    const activeAgentId = conversationSelection(this.conversation.get().entries).agent || ''
    // 仅当存在同账号、同会话、同主 Agent 且来自完整 /session-documents 200 的非空快照时，才允许发送 If-None-Match 条件请求。
    const metaValid = Boolean(
      docMeta
      && docMeta.profile === this.api.profile
      && docMeta.storedId === selected.storedId
      && (docMeta.etag || docMeta.revision)
      && docMeta.project.artifacts.length > 0
      && (!activeAgentId || !docMeta.agentId || docMeta.agentId === activeAgentId)
    )
    const cacheDocsValid = Boolean(
      cachedSnapshot
      && cachedSnapshot.ownerProfile === this.api.profile
      && cachedSnapshot.storedId === selected.storedId
      && cachedSnapshot.documentsComplete === true
      && (cachedSnapshot.documentsEtag || cachedSnapshot.documentsRevision)
      && cachedSnapshot.documentsProject
      && cachedSnapshot.documentsProject.artifacts.length > 0
      && (!activeAgentId || !cachedSnapshot.documentsProject.agentId || cachedSnapshot.documentsProject.agentId === activeAgentId)
    )
    const verifiedDocs = metaValid
      ? { revision: docMeta!.revision, etag: docMeta!.etag, project: docMeta!.project }
      : cacheDocsValid
        ? { revision: cachedSnapshot!.documentsRevision ?? null, etag: cachedSnapshot!.documentsEtag ?? null, project: cachedSnapshot!.documentsProject! }
        : null
    const allowConditionalDocs = !options?.force && verifiedDocs !== null
    const incrementalOpts: MaterialsRequestOptions = {
      signal: controller.signal,
      documentsRevision: allowConditionalDocs ? (verifiedDocs!.revision ?? undefined) : undefined,
      documentsEtag: allowConditionalDocs ? (verifiedDocs!.etag ?? undefined) : undefined,
      cachedProject: allowConditionalDocs ? verifiedDocs!.project : undefined,
      ...(options?.incrementalSync && !options?.force && cachedSnapshot?.latestRowId ? {
        sinceRowId: cachedSnapshot.latestRowId,
        messagesEtag: cachedSnapshot.messagesEtag ?? undefined,
        cachedMessages: cachedSnapshot.messages
      } : {})
    }
    try {
      const documentsOnly = options?.documentsOnly === true
      let materials = documentsOnly
        ? await this.api.materials(selected.storedId, [], { ...incrementalOpts, documentsOnly: true })
        : prefetchedMessages !== undefined
          ? await this.api.materials(selected.storedId, prefetchedMessages, incrementalOpts)
          : await this.api.materials(selected.storedId, undefined, incrementalOpts)
      if (!matches()) return
      // 仅当与资料有关的持久化用户消息或工具调用水位发生变化时才补读历史；子代理/后台展示事件不触发重复读取，且无新文稿工具时直接复用已拉取的文稿库结果。
      const latestWatermark = this.materialWatermark(this.conversation.get().entries)
      if (!documentsOnly && prefetchedMessages !== undefined && latestWatermark.key !== initialWatermark.key) {
        const reuseDocs = latestWatermark.docCalls === initialWatermark.docCalls && 'rawDocuments' in materials
        materials = await this.api.materials(
          selected.storedId,
          undefined,
          reuseDocs
            ? { ...incrementalOpts, savedDocuments: materials.rawDocuments, reuseDocuments: true }
            : incrementalOpts
        )
        if (!matches()) return
      }
      if (materials.documentsUnchanged !== true) {
        const authoritativeDocsProject = materials.documentsProject !== undefined ? materials.documentsProject : materials.project
        if ((materials.documentsRevision || materials.documentsEtag) && authoritativeDocsProject?.artifacts?.length) {
          this.rememberSessionDocMeta(
            selected.storedId,
            materials.documentsRevision ?? null,
            materials.documentsEtag ?? null,
            authoritativeDocsProject
          )
        } else {
          this.sessionDocMeta.delete(selected.storedId)
        }
      } else if (verifiedDocs) {
        this.rememberSessionDocMeta(
          selected.storedId,
          materials.documentsRevision ?? verifiedDocs.revision,
          materials.documentsEtag ?? verifiedDocs.etag,
          verifiedDocs.project
        )
      }
      // 恢复帧因 28MB 上限省略较早消息或增量拉取返回新消息时，平滑对账更新对话并保留在途新增项。
      if ((options?.backfillTranscript || options?.incrementalSync) && materials.messages?.length && materials.messagesUnchanged !== true) {
        const backfilled = historyEntries(materials.messages)
        const backfilledIds = new Set(backfilled.map(entry => entry.id))
        const initialIds = options.initialHistoryIds ?? new Set<string>()
        const current = this.conversation.get()
        const tailLive = current.entries.filter(entry => !backfilledIds.has(entry.id) && !initialIds.has(entry.id))
        const mergedEntries = reconcileEntries(current.entries, [...backfilled, ...tailLive])
        if (mergedEntries !== current.entries) {
          this.conversation.set({ ...current, entries: mergedEntries })
        }
      }
      if (!documentsOnly) {
        this.olderHistoryOffset.set(materials.hasMoreHistory ? (materials.nextHistoryOffset ?? null) : null)
      }
      // 等待期间的新交付与新附件优先于旧资料快照；收到 304 时若内存资料栏缺失或不完整，仍须将已校验快照回填至界面。
      if (materials.project && projectMatchesSelection(materials.project, conversationSelection(this.conversation.get().entries))) {
        const current = this.project.get()
        const nextProject = current === project
          ? mergeProjectArtifacts(materials.project, current)
          : mergeProjectArtifacts(current, materials.project)
        if (materials.documentsUnchanged !== true || !this.isSameProjectSnapshot(current, nextProject)) {
          this.project.set(nextProject)
        }
      }
      if (this.sources.get() === sources || materials.sources.length > this.sources.get().length) {
        const mergedSources = new Map(this.sources.get().map(item => [item.id, item]))
        for (const item of materials.sources) mergedSources.set(item.id, item)
        this.sources.set([...mergedSources.values()])
      }
      if (materials.receipts?.length) {
        const current = this.conversation.get()
        const updatedEntries = restoreToolReceipts(current.entries, materials.receipts)
        this.conversation.set({ ...current, entries: updatedEntries })
      }
      // 资料与完整历史收敛后写回单账号自属本地缓存；严禁写入含未补齐裁剪工具回执的不完整历史。
      if (sessionCache.isAuthorized(this.api.profile) && !this.conversation.get().running) {
        const latestMessages = materials.messages ?? prefetchedMessages ?? cachedSnapshot?.messages
        if (hasCompleteToolResults(latestMessages)) {
          const latestMeta = this.sessionDocMeta.get(selected.storedId)
          const hasCompleteDocs = Boolean(latestMeta && latestMeta.profile === this.api.profile && latestMeta.storedId === selected.storedId && latestMeta.project.artifacts.length)
          void sessionCache.set(selected.storedId, {
            runtimeId: selected.runtimeId,
            info: selected.info,
            messages: latestMessages!,
            latestRowId: materials.latestRowId ?? extractLatestRowId(latestMessages),
            dataVersion: materials.dataVersion ?? cachedSnapshot?.dataVersion ?? null,
            messagesEtag: materials.messagesEtag ?? cachedSnapshot?.messagesEtag ?? null,
            documentsRevision: hasCompleteDocs ? latestMeta!.revision : null,
            documentsEtag: hasCompleteDocs ? latestMeta!.etag : null,
            documentsComplete: hasCompleteDocs,
            documentsProject: hasCompleteDocs ? latestMeta!.project : null,
            project: this.project.get(),
            sources: this.sources.get()
          }, this.api.profile)
        }
      }
      this.pendingMaterialsRetry.delete(selected.storedId)
      this.materialError.set('')
    } catch (reason) {
      // 切换会话或卸载主动取消在途资料请求时静默退出，不弹出误报提示。
      if (controller.signal.aborted || isAbortError(reason)) return
      if (!matches()) return
      // 首轮新会话已分配 storedId 但服务端尚未完成落库时，/session-documents 可能短暂返回 404：
      // 仅对仍在 pendingSessions 的当前会话记一次待补读，待列表首次确认该 ID 时静默补读；其余错误照常提示。
      if (isHttpNotFoundError(reason) && this.pendingSessions.has(selected.storedId)) {
        this.pendingMaterialsRetry.add(selected.storedId)
        return
      }
      this.materialError.set('部分历史资料暂未读取，请刷新资料重试。')
    } finally {
      if (this.materialAbortController === controller) this.materialAbortController = null
    }
  }

  async loadOlderHistory(): Promise<boolean> {
    const selected = this.session.get()
    const startOffset = this.olderHistoryOffset.get()
    if (!selected.storedId || startOffset === null || this.loadingOlderHistory.get() || !this.api.historyPageBatch) return false
    const epoch = this.accountGeneration, generation = this.generation
    if (this.olderHistoryAbortController) this.olderHistoryAbortController.abort()
    const controller = new AbortController()
    this.olderHistoryAbortController = controller
    this.loadingOlderHistory.set(true)
    try {
      const batch = await this.api.historyPageBatch(selected.storedId, startOffset, 8, controller.signal)
      if (epoch !== this.accountGeneration || generation !== this.generation || this.session.get().runtimeId !== selected.runtimeId) return false
      if (batch.messages?.length) {
        const olderEntries = historyEntries(batch.messages)
        const current = this.conversation.get()
        const existingIds = new Set(current.entries.map(entry => entry.id))
        const prepended = olderEntries.filter(entry => !existingIds.has(entry.id))
        let mergedEntries = [...prepended, ...current.entries]
        if (batch.receipts?.length) mergedEntries = restoreToolReceipts(mergedEntries, batch.receipts)
        this.conversation.set({ ...current, entries: mergedEntries })
      }
      if (batch.sources.length) {
        const mergedSources = new Map(batch.sources.map(item => [item.id, item]))
        for (const item of this.sources.get()) mergedSources.set(item.id, item)
        this.sources.set([...mergedSources.values()])
      }
      if (batch.project && projectMatchesSelection(batch.project, conversationSelection(this.conversation.get().entries))) {
        this.project.set(mergeProjectArtifacts(this.project.get(), batch.project))
      }
      this.olderHistoryOffset.set(batch.hasMoreHistory ? (batch.nextHistoryOffset ?? null) : null)
      return true
    } catch (reason) {
      if (controller.signal.aborted || isAbortError(reason)) return false
      if (epoch === this.accountGeneration && generation === this.generation) {
        this.materialError.set('更早的历史消息暂未读取，请稍后重试。')
      }
      return false
    } finally {
      if (this.olderHistoryAbortController === controller) this.olderHistoryAbortController = null
      if (epoch === this.accountGeneration && generation === this.generation) {
        this.loadingOlderHistory.set(false)
      }
    }
  }

  async ensureSession(): Promise<SessionSelection> {
    if (this.restoring.get() || this.opening) {
      throw new Error('正在恢复当前对话，请稍候。')
    }
    const current = this.session.get()
    if (current.runtimeId) {
      await this.bindSessionProject(current)
      return current
    }
    if (current.storedId) {
      throw new Error('当前对话尚未完成恢复，请重新打开后再发送。')
    }
    if (this.creating) return this.creating
    const creating = this.createSession()
    this.creating = creating
    try { return await creating } finally { if (this.creating === creating) this.creating = null }
  }

  private async bindSessionProject(session: SessionSelection) {
    const projectId = this.pendingProjects.get(session.storedId)
    if (this.pendingProjects.has(session.storedId) && this.projects) {
      const epoch = this.accountGeneration
      const assigned = await this.projects.attach(session.storedId, projectId ?? null)
      if (epoch !== this.accountGeneration) throw new Error('账号已切换。')
      if (!assigned) throw new Error('项目归属暂未保存，消息尚未发送。请稍后再次发送以重试。')
      this.pendingProjects.delete(session.storedId)
    }
    const row = this.pendingSessions.get(session.storedId)
    const navigation = this.navigation.get()
    if (row && !navigation.sessions.some(item => item.id === row.id)) this.navigation.set({ ...navigation, sessions: [row, ...navigation.sessions] })
  }

  private async createSession(): Promise<SessionSelection> {
    const epoch = this.accountGeneration
    const projectId = this.draftProjectId
    const { model, provider, reasoning_effort: reasoningEffort } = this.modelSelection()
    // 首轮仅作为前端乐观占位显示，不传给 session.create.title，避免首轮完成时以 user 权威覆盖/锁死自动摘要标题。
    const placeholderTitle = this.composer.get().text.trim().slice(0, 35) || '新的剧本创作'
    const result = await this.api.rpc('session.create', {
      profile: this.api.profile, source: 'web',
      model, provider, ...(reasoningEffort ? { reasoning_effort: reasoningEffort } : {}),
      close_on_disconnect: false, idempotency_key: this.creationKey
    })
    if (epoch !== this.accountGeneration) throw new Error('账号已切换，请在当前账号中重新开始。')
    const selected = { runtimeId: result.session_id, storedId: result.stored_session_id, info: result.info }
    this.session.set(selected)
    this.activity.scope(this.api.profile)
    this.activity.bind(selected.runtimeId, selected.storedId, false)
    if (this.savePreferences()) this.preferences.remove(this.api.profile, ['draft', projectId])
    this.conversation.set({ runtimeId: selected.runtimeId, entries: historyEntries(result.messages), running: false, error: '' })
    this.clearDraft(this.draftKey(projectId))
    // 新会话在首轮落盘前不会出现在历史列表中；使用真实创建回执立即发布侧栏条目。
    this.pendingSessions.set(selected.storedId, { id: selected.storedId, title: placeholderTitle, source: 'web', started_at: Date.now() / 1000, message_count: result.message_count })
    if (this.projects) this.pendingProjects.set(selected.storedId, projectId)
    localStorage.setItem(this.storageKey(), selected.storedId)
    await this.bindSessionProject(selected)
    this.materialsRefreshPending = null
    if (this.synchronizing) {
      const prev = this.queuedSync
      this.queuedSync = {
        models: Boolean(prev?.models),
        restore: Boolean(prev?.restore),
        materials: false,
        materialsTarget: null,
        firstPageOnly: prev ? prev.firstPageOnly : true,
        lightMaterials: prev ? prev.lightMaterials : true,
        refreshProjects: Boolean(prev?.refreshProjects)
      }
    } else {
      void this.refresh({ background: true, firstPageOnly: true })
    }
    return selected
  }

  async send(): Promise<void> {
    const submittedAt = Date.now()
    const epoch = this.accountGeneration
    const draft = this.composer.get()
    const selectionDraft = composerCapabilityDraft(draft.text, draft.capabilityCommands)
    if (this.preparing.get() || this.navigation.get().loading
      || draft.busy || this.reasoning.get().saving || this.modelSwitch.get().saving || this.conversation.get().running
      || this.session.get().info.model_selection_required
      || this.conversation.get().turn?.state === 'unknown'
      || (!draft.text.trim() && !draft.attachments.length && !selectionDraft.commands.length)) return
    const current = this.conversation.get()
    const selectionError = capabilitySubmissionError(conversationSelection(current.entries), draft.text, Boolean(current.asyncPending), selectionDraft.commands)
    if (selectionError) {
      this.conversation.set({ ...current, error: selectionError })
      return
    }
    this.editComposer({ busy: true })
    try {
      const session = await this.ensureSession()
      if (epoch !== this.accountGeneration) return
      const conversation = this.conversation.get()
      const text = selectionDraft.body.trim() + (draft.attachments.length ? '\n\n' + draft.attachments.map(file => file.ref_text).join('\n') : '')
      const choice = !draft.attachments.length && !selectionDraft.commands.length && !this.requests.get().length
        ? selectedSuggestion(conversation, text) : null
      const capabilities = selectionAfter(conversationSelection(conversation.entries), draft.text, selectionDraft.commands)
      const entryId = randomId()
      const images = attachedImages(text)
      const attachments = attachedFiles(text)
      this.conversation.set({ ...conversation, running: true, error: '', turn: beginTurn(submittedAt), entries: [...conversation.entries, { id: entryId, role: 'user', text: userDisplayText(text), capabilities, capabilityCommands: selectionDraft.commands, calls: [], ...(images.length ? { images } : {}), ...(attachments.length ? { attachments } : {}) }] })
      this.activity.bind(session.runtimeId, session.storedId, true)
      this.lastSubmissionId.set(entryId)
      try {
        const canonicalId = canonicalSidebarSessionId(session.storedId, this.navigation.get().sessions)
        const projectId = this.pendingProjects.has(session.storedId)
          ? this.pendingProjects.get(session.storedId) ?? null
          : this.pendingProjects.has(canonicalId)
            ? this.pendingProjects.get(canonicalId) ?? null
            : this.projects
              ? this.projects.owner(canonicalId)
              : sidebarSessionProjectId(canonicalId, undefined, this.navigation.get().sessions)
        const { buildLanguageAwarePrompt } = loadedPromptLanguage ?? await loadPromptLanguage()
        if (epoch !== this.accountGeneration) return
        let prompt = buildLanguageAwarePrompt(text, draft.language, draft.region, capabilities, capabilityOperations(selectionDraft.commands), projectId)
        if (choice) prompt = prompt.replace('\n\n【用户本轮消息】\n',
          `\n\n【本轮选项选择】\n用户本轮回复选择了上一条回复中的「${choice.label}」。本轮具体请求：${choice.prompt}\n\n【用户本轮消息】\n`)
        const params = { profile: this.api.profile, session_id: session.runtimeId, text: prompt, surface: 'web' as const,
          image_model: draft.imageModel?.model || '', image_provider: draft.imageModel?.provider || '' }
        await this.api.rpc('prompt.submit', params)
        if (epoch !== this.accountGeneration) return
        if (capabilities.agent !== conversationSelection(conversation.entries).agent) {
          this.materialRequest++
          const project = this.project.get()
          if (project && !projectMatchesSelection(project, capabilities)) this.project.set(null)
        }
        this.sources.set([...this.sources.get(), ...draft.attachments.map(file => ({ id: file.path, name: file.name, path: file.path, kind: 'source' as const }))])
        this.editComposer({ text: '', attachments: [], capabilityCommands: [] })
      } catch (error) {
        if (epoch !== this.accountGeneration) return
        this.activity.bind(session.runtimeId, session.storedId, false)
        // 提交结果不明时保留输入，让用户恢复会话核实；不自动重发产生重复创作。
        const current = this.conversation.get()
        this.conversation.set({ ...current, running: false, turn: current.turn ? { ...current.turn, state: 'unknown', endedAt: undefined, status: '消息提交状态待核对' } : undefined,
          error: `消息提交未确认：${error instanceof Error ? error.message : '连接中断'}。请重新打开会话核实后继续。` })
      }
    } catch (error) {
      if (epoch !== this.accountGeneration) return
      this.conversation.set({ ...this.conversation.get(), error: error instanceof Error ? error.message : '发送失败，请重试。' })
    } finally { if (epoch === this.accountGeneration) this.editComposer({ busy: false }) }
  }

  async attach(files: File[]): Promise<void> {
    const epoch = this.accountGeneration
    if (!files.length || this.modelSwitch.get().saving) return
    const blocked = attachmentBlockReason({ busy: this.composer.get().busy, running: this.conversation.get().running,
      loading: this.navigation.get().loading, preparing: this.preparing.get(), connection: this.connection.get() })
    if (blocked) { this.conversation.set({ ...this.conversation.get(), error: blocked }); return }
    this.editComposer({ busy: true })
    try {
      // 整批先校验，避免拖入混合文件时只上传了前半批。
      for (const file of files) {
        if (!isSupportedFile(file.name)) throw new Error('支持 TXT、MD、DOCX、XLSX、XLS、XLSM、CSV、PDF，以及 PNG、JPG、WebP 图片。')
        if (!file.size) throw new Error('文件为空，请重新选择。')
        if (file.size > (isImageFile(file.name) ? IMAGE_MAX_BYTES : DOCUMENT_MAX_BYTES)) throw new Error(isImageFile(file.name) ? '单张图片请控制在 4 MB 以内。' : '单个原稿请控制在 20 MB 以内。')
      }
      if ([...this.composer.get().attachments, ...files].filter(file => isImageFile(file.name)).length > IMAGE_MAX_COUNT) throw new Error('每条消息最多添加 4 张图片。')
      for (const file of files) {
        const session = await this.ensureSession()
        if (epoch !== this.accountGeneration) return
        const dataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader()
          reader.onload = () => resolve(String(reader.result))
          reader.onerror = () => reject(new Error('读取原稿失败。'))
          reader.readAsDataURL(file)
        })
        if (epoch !== this.accountGeneration) return
        const result = await this.api.rpc('file.attach', { profile: this.api.profile, session_id: session.runtimeId, data_url: dataUrl, name: file.name })
        if (epoch !== this.accountGeneration) return
        if (!result.attached) throw new Error('原稿未能添加到工作区。')
        this.editComposer({ attachments: [...this.composer.get().attachments, result] })
      }
      this.conversation.set({ ...this.conversation.get(), error: '' })
    } catch (error) {
      if (epoch !== this.accountGeneration) return
      this.conversation.set({ ...this.conversation.get(), error: error instanceof Error ? error.message : '上传原稿失败。' })
    } finally { if (epoch === this.accountGeneration) this.editComposer({ busy: false }) }
  }

  async interrupt(): Promise<void> {
    const epoch = this.accountGeneration
    const generation = this.generation
    const current = this.conversation.get()
    if (current.turn?.state === 'running') this.conversation.set({ ...current, turn: { ...current.turn, stopRequested: true, status: '正在停止当前任务' } })
    try { await this.api.rpc('session.interrupt', { session_id: this.session.get().runtimeId, profile: this.api.profile }) }
    catch {
      if (epoch === this.accountGeneration && generation === this.generation) {
        this.conversation.set({ ...this.conversation.get(), error: '停止请求未确认，请检查连接。' })
      }
    }
  }

  private cancelStreamEvents() {
    if (this.streamFlushTimer !== null) {
      clearTimeout(this.streamFlushTimer)
      this.streamFlushTimer = null
    }
    this.pendingStreamEvents = []
  }

  private flushStreamEvents() {
    if (this.streamFlushTimer !== null) {
      clearTimeout(this.streamFlushTimer)
      this.streamFlushTimer = null
    }
    if (!this.pendingStreamEvents.length) return
    const rawEvents = this.pendingStreamEvents
    this.pendingStreamEvents = []
    // 合并同一运行会话、同一重放上下文且无 seq 的相邻纯文本 message.delta（正文载荷字段为 payload.text）。
    const coalesced: StudioEvent[] = []
    for (const event of rawEvents) {
      const prev = coalesced[coalesced.length - 1]
      if (
        prev
        && prev.type === 'message.delta'
        && event.type === 'message.delta'
        && prev.session_id === event.session_id
        && prev.replayed === event.replayed
        && prev.replayEpoch === event.replayEpoch
        && prev.epoch === event.epoch
        && typeof event.seq !== 'number'
        && typeof prev.seq !== 'number'
        && typeof prev.payload?.text === 'string'
        && typeof event.payload?.text === 'string'
      ) {
        coalesced[coalesced.length - 1] = {
          ...prev,
          payload: { ...prev.payload, text: prev.payload.text + event.payload.text }
        }
      } else {
        coalesced.push(event)
      }
    }
    const previous = this.conversation.get()
    let next = previous
    for (const event of coalesced) next = reduceEvent(next, event)
    if (next !== previous) {
      this.liveEventEpoch++
      this.conversation.set(next)
    }
  }

  private applyEvent(event: StudioEvent) {
    this.activity.scope(this.api.profile)
    this.activity.observe(event, this.session.get(), document.visibilityState !== 'hidden', this.conversation.get().asyncPending ?? 0)
    const previous = this.conversation.get()
    const next = reduceEvent(previous, event)
    if (next !== previous) {
      this.liveEventEpoch++
      if (event.type === 'message.complete' && event.session_id) {
        this.lastCompletedRuntimeId = event.session_id
        this.lastCompletedEventEpoch = this.liveEventEpoch
      }
    }
    this.conversation.set(next)
    if (event.type === 'request.cancel') this.requests.set(this.requests.get().filter(request => request.id !== event.payload.id))
    if (['message.complete', 'session.title', 'background.complete', 'subagent.complete'].includes(event.type)) {
      const currentSession = this.session.get()
      const isCurrent = event.session_id === currentSession.runtimeId
      const wantMaterials = isCurrent && event.type !== 'session.title'
      // 回合完成仅做轻量更新：刷会话列表第 1 页 + 直接同步文档库，不再全量重拉最多 16 页历史消息。
      void this.synchronize({
        materials: wantMaterials,
        materialsTarget: wantMaterials && currentSession.storedId
          ? { epoch: this.accountGeneration, storedId: currentSession.storedId }
          : null,
        lightMaterials: true,
        firstPageOnly: true,
        refreshProjects: false
      }).catch(() => {})
    }
    if (event.session_id !== this.session.get().runtimeId) return
    if (event.type === 'session.info') this.session.set({ ...this.session.get(), info: event.payload as SessionLiveInfo })
    if (event.type === 'tool.complete') {
      const project = projectFromResult(event.payload.result ?? event.payload.result_text)
      if (project && projectMatchesSelection(project, conversationSelection(this.conversation.get().entries))) this.project.set(mergeProjectArtifacts(project, this.project.get()))
    }
    if (event.type === 'session.title') {
      const id = this.session.get().storedId, title = String(event.payload.title)
      const pending = this.pendingSessions.get(id)
      if (pending) this.pendingSessions.set(id, { ...pending, title })
      const family = sessionAliasFamily(id, this.navigation.get().sessions)
      this.navigation.set({ ...this.navigation.get(), sessions: this.navigation.get().sessions.map(row => (family.has(row.id) || (row.resolved_id && family.has(row.resolved_id))) ? { ...row, title } : row) })
    }
  }

  receive(event: StudioEvent) {
    if (event.type === 'message.delta') {
      this.pendingStreamEvents.push(event)
      if (this.streamFlushTimer === null) this.streamFlushTimer = setTimeout(() => this.flushStreamEvents(), 32)
      return
    }
    // 完成、工具和错误事件必须先消费所有已排队正文，保持原有事件顺序。
    this.flushStreamEvents()
    this.applyEvent(event)
  }

  receiveRequest(request: ServerRequest): boolean {
    if (!['approval', 'clarify'].includes(request.method)) return false
    const key = request.params.pattern_key
    // 旧连接仍可能重放未经展示投影的管理员请求；这些技术权限不交给编剧确认。
    const rawApproval = request.method === 'approval' && (key !== undefined || request.params.command !== undefined)
    if (rawApproval && (typeof key !== 'string' || !/^plugin_rule:jubao-drama:[a-f0-9]{32}$/.test(key)
      || Array.isArray(request.params.pattern_keys) && request.params.pattern_keys.some(value => value !== key))) {
      request.respond({ choice: 'deny' })
      return true
    }
    this.requests.set([...this.requests.get().filter(item => item.id !== request.id), request])
    return true
  }

  answer(request: ServerRequest, result: Record<string, unknown>) {
    if (!this.requests.get().includes(request) || request.params.session_id !== this.session.get().runtimeId) return
    request.respond(result)
    this.requests.set(this.requests.get().filter(item => item.id !== request.id))
  }
}

export const workspace = new Workspace(gateway, {
  load: loadSidebar,
  selected: () => $selectedSidebarProjectId.get(),
  select: selectSidebarProject,
  owner: sidebarSessionProjectId,
  attach: (sessionId, projectId) => patchSidebarSession(sessionId, { projectId })
}, () => $currentUser.get()?.role)
gateway.onAny(event => workspace.receive(event as StudioEvent))
gateway.onState(state => {
  const previous = workspace.connection.get()
  workspace.connection.set(state)
  if (state === 'open') {
    const navigation = workspace.navigation.get()
    workspace.navigation.set(clearConnectionErrorOnOpen(state, navigation))
  }
  if (previous === 'open' && (state === 'closed' || state === 'error')) {
    const current = workspace.conversation.get()
    if (current.turn?.state === 'running') workspace.conversation.set({ ...current, turn: { ...current.turn, transportInterrupted: true } })
    workspace.navigation.set({ ...workspace.navigation.get(), error: CONNECTION_LOST_ERROR })
  }
})
gateway.onRequest(request => workspace.receiveRequest(request))

let connectingWorkspace: Promise<void> | null = null

export function connectWorkspace(): Promise<void> {
  if (connectingWorkspace) return connectingWorkspace
  const operation = restoreWorkspaceConnection().finally(() => { if (connectingWorkspace === operation) connectingWorkspace = null })
  connectingWorkspace = operation
  return operation
}

async function restoreWorkspaceConnection() {
  const epoch = workspace.accountEpoch
  const selected = workspace.session.get()
  workspace.startup.set({ history: true, models: true })
  try {
    if (await gateway.start() && epoch === workspace.accountEpoch) {
      await gateway.sessionReplayBarrier(selected.runtimeId)
      await workspace.initialize(!selected.storedId)
      if (selected.storedId && epoch === workspace.accountEpoch && workspace.session.get().storedId === selected.storedId) await workspace.open(selected.storedId, { background: true })
    }
  }
  catch (error) {
    if (epoch === workspace.accountEpoch) {
      workspace.startup.set({ history: false, models: false })
      workspace.navigation.set({
        ...workspace.navigation.get(),
        loading: false,
        loadingMore: false,
        historyIncomplete: !workspace.isHistoryComplete,
        error: error instanceof Error ? error.message : '连接失败，请重试。'
      })
    }
  }
}

export function disconnectWorkspace() {
  connectingWorkspace = null
  gateway.stop()
  workspace.reset()
}
