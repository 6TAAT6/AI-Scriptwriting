import type { SessionLiveInfo, TranscriptMessage } from '../../../shared/src/gateway-contract.generated'
import type { StudioUser } from '../accounts/api'
import type { Artifact, ProjectSummary } from './creative'

/** 内存热切 LRU 上限（单账号自属会话）。 */
export const MAX_MEMORY_CACHED_SESSIONS = 8
/** IndexedDB 本地持久化上限（单账号自属会话）。 */
export const MAX_PERSISTED_CACHED_SESSIONS = 20

const IDB_NAME = 'drama-studio-self-session-cache-v1'
const IDB_VERSION = 1
const IDB_STORE = 'sessions'

export interface SessionCacheOwner {
  userId: string
  profile: string
  accountVersion: string
}

export interface CachedSessionSnapshot {
  schema: 1
  scopeKey: string
  ownerUserId: string
  ownerProfile: string
  accountVersion: string
  /** 明确限定仅本人自属会话，绝不缓存任何员工他人对话。 */
  ownership: 'self'
  storedId: string
  runtimeId?: string
  info?: SessionLiveInfo
  messages: TranscriptMessage[]
  latestRowId: number | null
  dataVersion?: string | number | null
  messagesEtag?: string | null
  documentsRevision?: string | null
  documentsEtag?: string | null
  /** 仅当 documentsProject 来自完整的 /session-documents 200 回执时为 true，才允许配对发起条件请求。 */
  documentsComplete?: boolean
  documentsProject?: ProjectSummary | null
  project: ProjectSummary | null
  sources: Artifact[]
  updatedAt: number
}

export type SessionSnapshotInput = Omit<
  CachedSessionSnapshot,
  'schema' | 'scopeKey' | 'ownerUserId' | 'ownerProfile' | 'accountVersion' | 'ownership' | 'storedId' | 'updatedAt'
>

/** 计算账号版本签名：优先使用服务端下发的 version，缺省时按账号激活/创建元信息稳定派生。 */
export function resolveAccountVersion(
  user: Pick<StudioUser, 'version' | 'created_at' | 'activated_at' | 'role'>
): string {
  if (user.version !== undefined && user.version !== null) {
    const raw = String(user.version).trim()
    if (raw) return raw
  }
  return `v1:${user.created_at || ''}:${user.activated_at || ''}:${user.role}`
}

/** 仅已通过登录态验证且完成激活的账号允许派生缓存归属身份。 */
export function ownerFromUser(user: StudioUser | null | undefined): SessionCacheOwner | null {
  if (!user || !user.id || !user.profile || user.activation_required) return null
  return {
    userId: user.id,
    profile: user.profile,
    accountVersion: resolveAccountVersion(user)
  }
}

export function sameCacheOwner(a: SessionCacheOwner | null, b: SessionCacheOwner | null): boolean {
  return Boolean(a && b && a.userId === b.userId && a.profile === b.profile && a.accountVersion === b.accountVersion)
}

function makeScopeKey(owner: SessionCacheOwner, storedId: string): string {
  return JSON.stringify([owner.userId, owner.profile, owner.accountVersion, storedId])
}

/** 拦截空标识或任何员工对话路径，严禁误写入本人自属缓存。 */
export function isAllowedSelfSessionId(storedId: string): boolean {
  if (!storedId || storedId.length > 256) return false
  const lower = storedId.toLowerCase()
  if (lower.includes('employee-conversation') || lower.includes('/employee/') || lower.startsWith('employee:')) return false
  return true
}

function parseNumericRowId(value: unknown): number | null {
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) return value
  if (typeof value === 'string' && /^\d+$/.test(value)) {
    const parsed = Number(value)
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null
  }
  return null
}

/** 从消息列表中提取最大的数字行号水位，用于 since_row_id 增量校验。 */
export function extractLatestRowId(messages: TranscriptMessage[] | undefined): number | null {
  if (!Array.isArray(messages) || !messages.length) return null
  let maxId: number | null = null
  for (const row of messages) {
    const id = parseNumericRowId(row.row_id)
    if (id !== null && (maxId === null || id > maxId)) maxId = id
  }
  return maxId
}

/** 合并增量拉取到的新消息；同时兼容旧版服务端仍返回全量消息列表的场景。 */
export function mergeIncrementalMessages(
  existing: TranscriptMessage[],
  incoming: TranscriptMessage[]
): TranscriptMessage[] {
  if (!incoming.length) return existing
  if (!existing.length) return incoming
  const existingMax = extractLatestRowId(existing)
  let incomingMin: number | null = null
  let incomingHasNumeric = false
  for (const row of incoming) {
    const id = parseNumericRowId(row.row_id)
    if (id !== null) {
      incomingHasNumeric = true
      if (incomingMin === null || id < incomingMin) incomingMin = id
    }
  }
  // 服务端按 since_row_id 返回纯增量（全部严格大于已有最大 row_id）时直接平滑追加。
  if (existingMax !== null && incomingHasNumeric && incomingMin !== null && incomingMin > existingMax) {
    return [...existing, ...incoming]
  }
  // 服务端返回全量历史（或与旧消息重叠）：优先识别是否存在旧行重叠，避免重复堆叠。
  if (incomingHasNumeric) {
    const seen = new Map<number, TranscriptMessage>()
    const existingIds = new Set<number>()
    for (const row of existing) {
      const id = parseNumericRowId(row.row_id)
      if (id !== null) {
        existingIds.add(id)
        seen.set(id, row)
      }
    }
    const overlapsExisting = incoming.some(row => {
      const id = parseNumericRowId(row.row_id)
      return id !== null && existingIds.has(id)
    })
    if (overlapsExisting && incoming.length >= existing.length) {
      return incoming
    }
    const merged: TranscriptMessage[] = []
    const emitted = new Set<number>()
    for (const row of existing) {
      const id = parseNumericRowId(row.row_id)
      if (id !== null) {
        const updated = incoming.find(item => parseNumericRowId(item.row_id) === id) ?? row
        merged.push(updated)
        emitted.add(id)
      } else {
        merged.push(row)
      }
    }
    for (const row of incoming) {
      const id = parseNumericRowId(row.row_id)
      if (id === null || !emitted.has(id)) {
        merged.push(row)
        if (id !== null) emitted.add(id)
      }
    }
    return merged
  }
  return incoming
}

function isValidSnapshot(value: unknown, owner: SessionCacheOwner, storedId: string): value is CachedSessionSnapshot {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const row = value as CachedSessionSnapshot
  return row.schema === 1
    && row.ownership === 'self'
    && row.ownerUserId === owner.userId
    && row.ownerProfile === owner.profile
    && row.accountVersion === owner.accountVersion
    && row.storedId === storedId
    && Array.isArray(row.messages)
    && Array.isArray(row.sources)
    && Number.isFinite(row.updatedAt)
}

/**
 * 单账号本人自属会话秒开缓存（内存 LRU 8 条 + 原生 IndexedDB 20 条）。
 * - 冷启动默认未鉴权，必须经 AuthGate /studio/auth/me 200 放行后才允许读写；
 * - 严格按 (ownerUserId, ownerProfile, accountVersion) 三元组隔离；
 * - 收到 401/4401、登出、切号、切 profile 或维护门禁激活时，同步清空内存并阻断读取直至 IndexedDB 清空完成。
 */
export class SelfSessionCache {
  private authVerified = false
  private owner: SessionCacheOwner | null = null
  private purgeEpoch = 0
  private writeTimestamp = 0
  private pendingPurgeCount = 0
  private pendingPurgePromise: Promise<void> = Promise.resolve()
  private readonly memory = new Map<string, CachedSessionSnapshot>()
  private dbPromise: Promise<IDBDatabase | null> | null = null
  private idbFactoryOverride: IDBFactory | null | undefined = undefined

  /** 仅用于单测注入可控 IndexedDB 工厂，生产环境始终使用全局 indexedDB。 */
  setIndexedDbFactoryForTest(factory: IDBFactory | null | undefined) {
    this.closeDatabase()
    this.idbFactoryOverride = factory
  }

  private getIndexedDbFactory(): IDBFactory | null {
    if (this.idbFactoryOverride !== undefined) return this.idbFactoryOverride
    return typeof globalThis.indexedDB !== 'undefined' ? globalThis.indexedDB : null
  }

  private closeDatabase() {
    const current = this.dbPromise
    this.dbPromise = null
    if (current) {
      void current.then(db => { try { db?.close() } catch { /* 忽略关闭异常 */ } }).catch(() => {})
    }
  }

  private openDatabase(): Promise<IDBDatabase | null> {
    const factory = this.getIndexedDbFactory()
    if (!factory) return Promise.resolve(null)
    if (this.dbPromise) return this.dbPromise
    const opening = new Promise<IDBDatabase | null>(resolve => {
      try {
        const request = factory.open(IDB_NAME, IDB_VERSION)
        request.onupgradeneeded = () => {
          const db = request.result
          if (!db.objectStoreNames.contains(IDB_STORE)) {
            db.createObjectStore(IDB_STORE, { keyPath: 'scopeKey' })
          }
        }
        request.onsuccess = () => {
          const db = request.result
          db.onversionchange = () => {
            try { db.close() } catch { /* 忽略关闭异常 */ }
            if (this.dbPromise === opening) this.dbPromise = null
          }
          resolve(db)
        }
        request.onerror = () => {
          if (this.dbPromise === opening) this.dbPromise = null
          resolve(null)
        }
        request.onblocked = () => {
          if (this.dbPromise === opening) this.dbPromise = null
          resolve(null)
        }
      } catch {
        if (this.dbPromise === opening) this.dbPromise = null
        resolve(null)
      }
    })
    this.dbPromise = opening
    return opening
  }

  /** 当前是否处于鉴权有效、无清空阻塞且 profile 匹配的可读状态。 */
  isAuthorized(profile?: string): boolean {
    if (!this.authVerified || !this.owner || this.pendingPurgeCount > 0) return false
    if (profile && this.owner.profile !== profile) return false
    return true
  }

  /** 当前是否存在尚未完成的 IndexedDB 清空任务。 */
  get isPurging(): boolean {
    return this.pendingPurgeCount > 0
  }

  /** 当前内存 LRU 条数（供监控与单测校验）。 */
  get memorySize(): number {
    return this.memory.size
  }

  get currentOwner(): SessionCacheOwner | null {
    return this.owner ? { ...this.owner } : null
  }

  /** 仅在 /studio/auth/me 等服务端 200 鉴权通过后调用，授予当前账号缓存读写权。 */
  authorize(user: StudioUser | null): void {
    const nextOwner = ownerFromUser(user)
    if (!nextOwner) {
      void this.purge()
      return
    }
    if (this.owner && !sameCacheOwner(this.owner, nextOwner)) {
      // 跨账号、跨 profile 或账号版本变更：先同步清空内存并触发全量 IDB 清空。
      void this.purge()
    }
    this.owner = nextOwner
    this.authVerified = true
    const targetOwner = nextOwner
    const targetEpoch = this.purgeEpoch
    // 在任何历史清空完成后，静默清理非当前账号/版本的遗留 IndexedDB 条目。
    void this.pendingPurgePromise.then(() => this.pruneForeignEntries(targetOwner, targetEpoch)).catch(() => {})
  }

  /** 换票登录期间暂挂内存授权：禁止读写并清空内存热副本，保留持久化 IDB 待新身份校验后放行或清空。 */
  suspend(): void {
    this.authVerified = false
    this.memory.clear()
  }

  /** 同步撤销认证态、清空内存 LRU，并触发 IndexedDB 全量清空（清空完成前阻断全部读写）。 */
  purge(): Promise<void> {
    this.purgeEpoch += 1
    this.authVerified = false
    this.owner = null
    this.memory.clear()
    this.pendingPurgeCount += 1
    const run = this.pendingPurgePromise
      .catch(() => {})
      .then(() => this.clearIndexedDb())
      .catch(() => {})
      .finally(() => {
        this.pendingPurgeCount = Math.max(0, this.pendingPurgeCount - 1)
      })
    this.pendingPurgePromise = run
    return run
  }

  waitForPurge(): Promise<void> {
    return this.pendingPurgePromise
  }

  private async clearIndexedDb(): Promise<void> {
    const db = await this.openDatabase()
    if (!db) return
    await new Promise<void>(resolve => {
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite')
        const store = tx.objectStore(IDB_STORE)
        store.clear()
        tx.oncomplete = () => resolve()
        tx.onerror = () => resolve()
        tx.onabort = () => resolve()
      } catch {
        resolve()
      }
    })
  }

  private async pruneForeignEntries(owner: SessionCacheOwner, epoch: number): Promise<void> {
    if (!this.authVerified || this.pendingPurgeCount > 0 || this.purgeEpoch !== epoch || !sameCacheOwner(this.owner, owner)) return
    const db = await this.openDatabase()
    if (!db || this.purgeEpoch !== epoch) return
    await new Promise<void>(resolve => {
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite')
        const store = tx.objectStore(IDB_STORE)
        const request = store.getAll()
        request.onsuccess = () => {
          if (this.purgeEpoch !== epoch) return
          const rows = Array.isArray(request.result) ? request.result as CachedSessionSnapshot[] : []
          for (const row of rows) {
            if (
              row.ownership !== 'self'
              || row.ownerUserId !== owner.userId
              || row.ownerProfile !== owner.profile
              || row.accountVersion !== owner.accountVersion
            ) {
              if (typeof row.scopeKey === 'string') store.delete(row.scopeKey)
            }
          }
        }
        tx.oncomplete = () => resolve()
        tx.onerror = () => resolve()
        tx.onabort = () => resolve()
      } catch {
        resolve()
      }
    })
  }

  private putMemory(entry: CachedSessionSnapshot) {
    if (this.memory.has(entry.scopeKey)) this.memory.delete(entry.scopeKey)
    this.memory.set(entry.scopeKey, entry)
    while (this.memory.size > MAX_MEMORY_CACHED_SESSIONS) {
      const oldest = this.memory.keys().next().value
      if (oldest === undefined) break
      this.memory.delete(oldest)
    }
  }

  /** 同步读取内存 LRU（用于热切会话 <10ms 秒开）；未认证或清空在途时严格返回 null。 */
  getSync(storedId: string, profile?: string): CachedSessionSnapshot | null {
    if (!this.isAuthorized(profile) || !isAllowedSelfSessionId(storedId)) return null
    const owner = this.owner!
    const key = makeScopeKey(owner, storedId)
    const hit = this.memory.get(key)
    if (!hit || !isValidSnapshot(hit, owner, storedId)) return null
    this.putMemory(hit)
    return hit
  }

  /** 读取单账号自属缓存（先查内存 LRU，未命中再查 IndexedDB）；清空未完成前严格阻断读取返回 null。 */
  async get(storedId: string, profile?: string): Promise<CachedSessionSnapshot | null> {
    if (!this.isAuthorized(profile) || !isAllowedSelfSessionId(storedId)) return null
    const memoryHit = this.getSync(storedId, profile)
    if (memoryHit) return memoryHit
    const owner = this.owner!
    const epoch = this.purgeEpoch
    const key = makeScopeKey(owner, storedId)
    const db = await this.openDatabase()
    if (!db || !this.isAuthorized(profile) || this.purgeEpoch !== epoch || !sameCacheOwner(this.owner, owner)) return null
    const raw = await new Promise<unknown>(resolve => {
      try {
        const tx = db.transaction(IDB_STORE, 'readonly')
        const request = tx.objectStore(IDB_STORE).get(key)
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => resolve(null)
      } catch {
        resolve(null)
      }
    })
    if (!this.isAuthorized(profile) || this.purgeEpoch !== epoch || !sameCacheOwner(this.owner, owner)) return null
    if (!isValidSnapshot(raw, owner, storedId)) return null
    this.putMemory(raw)
    return raw
  }

  /** 写入本人自属会话快照（内存 LRU + IndexedDB 最近 20 条）；未认证、非自属或清空期间直接跳过。 */
  async set(storedId: string, input: SessionSnapshotInput, profile?: string): Promise<boolean> {
    if (!this.isAuthorized(profile) || !isAllowedSelfSessionId(storedId)) return false
    const owner = this.owner!
    const epoch = this.purgeEpoch
    const hasCompleteDocs = Boolean(
      input.documentsComplete === true
      && input.documentsProject
      && input.documentsProject.artifacts.length > 0
      && (input.documentsEtag || input.documentsRevision)
    )
    const entry: CachedSessionSnapshot = {
      schema: 1,
      scopeKey: makeScopeKey(owner, storedId),
      ownerUserId: owner.userId,
      ownerProfile: owner.profile,
      accountVersion: owner.accountVersion,
      ownership: 'self',
      storedId,
      runtimeId: input.runtimeId,
      info: input.info,
      messages: input.messages,
      latestRowId: input.latestRowId ?? extractLatestRowId(input.messages),
      dataVersion: input.dataVersion ?? null,
      messagesEtag: input.messagesEtag ?? null,
      documentsRevision: hasCompleteDocs ? (input.documentsRevision ?? null) : null,
      documentsEtag: hasCompleteDocs ? (input.documentsEtag ?? null) : null,
      documentsComplete: hasCompleteDocs,
      documentsProject: hasCompleteDocs ? (input.documentsProject ?? null) : null,
      project: input.project,
      sources: input.sources,
      // 保证同毫秒连续写入仍具有严格递增的时间戳，使 IndexedDB 最近 20 条 LRU 淘汰顺序确定。
      updatedAt: (this.writeTimestamp = Math.max(Date.now(), this.writeTimestamp + 1))
    }
    this.putMemory(entry)
    const db = await this.openDatabase()
    if (!db || !this.isAuthorized(profile) || this.purgeEpoch !== epoch || !sameCacheOwner(this.owner, owner)) return true
    await new Promise<void>(resolve => {
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite')
        const store = tx.objectStore(IDB_STORE)
        store.put(entry)
        const allRequest = store.getAll()
        allRequest.onsuccess = () => {
          if (this.purgeEpoch !== epoch) return
          const rows = Array.isArray(allRequest.result) ? allRequest.result as CachedSessionSnapshot[] : []
          const owned = rows
            .filter(row =>
              row.ownership === 'self'
              && row.ownerUserId === owner.userId
              && row.ownerProfile === owner.profile
              && row.accountVersion === owner.accountVersion
            )
            .sort((a, b) => b.updatedAt - a.updatedAt)
          for (const stale of owned.slice(MAX_PERSISTED_CACHED_SESSIONS)) {
            store.delete(stale.scopeKey)
          }
        }
        tx.oncomplete = () => resolve()
        tx.onerror = () => resolve()
        tx.onabort = () => resolve()
      } catch {
        resolve()
      }
    })
    return true
  }

  /** 删除指定本人会话的本地缓存（如用户删除对话）。 */
  async delete(storedId: string, profile?: string): Promise<void> {
    const owner = this.owner
    if (!owner || (profile && owner.profile !== profile)) return
    const key = makeScopeKey(owner, storedId)
    this.memory.delete(key)
    const db = await this.openDatabase()
    if (!db) return
    await new Promise<void>(resolve => {
      try {
        const tx = db.transaction(IDB_STORE, 'readwrite')
        tx.objectStore(IDB_STORE).delete(key)
        tx.oncomplete = () => resolve()
        tx.onerror = () => resolve()
        tx.onabort = () => resolve()
      } catch {
        resolve()
      }
    })
  }
}

export const sessionCache = new SelfSessionCache()
