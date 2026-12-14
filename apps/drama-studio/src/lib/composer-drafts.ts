import type { FileAttachResult } from '../../../shared/src/gateway-contract.generated'
import { CAPABILITIES, type CapabilityCommand } from './capabilities'
import type { CreativePreferences } from '../store/session-preferences'
import { isAllowedSelfSessionId, type SessionCacheOwner } from './session-cache'

export const REGULAR_DRAFT_STORAGE_PREFIX = 'drama-studio:composer-draft:v1:'
export const REGULAR_DRAFT_DEBOUNCE_MS = 400
const MAX_STORED_DRAFTS = 30
const VALID_ACTIONS = new Set(['调用', '启用', '使用', '停用', '确认切换为'])

export interface PersistedDraftPayload extends CreativePreferences {
  text: string
  attachments: FileAttachResult[]
  capabilityCommands?: CapabilityCommand[]
}

interface SerializedDraftRecord {
  schema: 1
  key: string
  savedAt: number
  text: string
  region: CreativePreferences['region']
  language: CreativePreferences['language']
  attachments: FileAttachResult[]
  capabilityCommands: Array<{ id: string; action: string }>
  imageModel?: { model: string; provider: string }
  northAmericaSelected?: boolean
}

interface SerializedDraftBag {
  schema: 1
  userId: string
  profile: string
  accountVersion: string
  drafts: Record<string, SerializedDraftRecord>
}

const boundedText = (value: unknown, max: number): value is string => typeof value === 'string' && value.length <= max

function storageKeyFor(owner: SessionCacheOwner): string {
  return `${REGULAR_DRAFT_STORAGE_PREFIX}${JSON.stringify([owner.userId, owner.profile, owner.accountVersion])}`
}

function isAllowedDraftKey(key: string): boolean {
  if (!key || key.length > 512) return false
  if (key.startsWith('new:')) return true
  return isAllowedSelfSessionId(key)
}

function parseRecord(raw: unknown): SerializedDraftRecord | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null
  const row = raw as SerializedDraftRecord
  if (row.schema !== 1 || !boundedText(row.key, 512) || !isAllowedDraftKey(row.key)
    || !Number.isFinite(row.savedAt) || row.savedAt < 0
    || !boundedText(row.text, 1_000_000)
    || !['中国', '北美', '欧美'].includes(row.region)
    || !['仅中文', '中英双语'].includes(row.language)
    || !Array.isArray(row.attachments) || row.attachments.length > 100
    || row.attachments.some(file => !file || typeof file.attached !== 'boolean' || typeof file.uploaded !== 'boolean'
      || !boundedText(file.name, 240) || !boundedText(file.path, 4096) || !boundedText(file.ref_path, 4096) || !boundedText(file.ref_text, 8192))
    || !Array.isArray(row.capabilityCommands) || row.capabilityCommands.length > 30
    || row.capabilityCommands.some(cmd => !cmd || !boundedText(cmd.id, 256) || !VALID_ACTIONS.has(cmd.action))
    || (row.imageModel && (!boundedText(row.imageModel.model, 256) || !boundedText(row.imageModel.provider, 256)))
    || (row.northAmericaSelected !== undefined && typeof row.northAmericaSelected !== 'boolean')) {
    return null
  }
  return {
    schema: 1,
    key: row.key,
    savedAt: row.savedAt,
    text: row.text,
    region: row.region === '欧美' ? '北美' : row.region,
    language: row.language,
    attachments: row.attachments.map(file => ({
      attached: file.attached,
      uploaded: file.uploaded,
      name: file.name,
      path: file.path,
      ref_path: file.ref_path,
      ref_text: file.ref_text
    })),
    capabilityCommands: row.capabilityCommands.map(cmd => ({ id: cmd.id, action: cmd.action })),
    ...(row.imageModel ? { imageModel: { model: row.imageModel.model, provider: row.imageModel.provider } } : {}),
    ...(row.northAmericaSelected !== undefined ? { northAmericaSelected: row.northAmericaSelected } : {})
  }
}

function readBag(owner: SessionCacheOwner): SerializedDraftBag {
  const empty: SerializedDraftBag = {
    schema: 1,
    userId: owner.userId,
    profile: owner.profile,
    accountVersion: owner.accountVersion,
    drafts: {}
  }
  try {
    const raw = localStorage.getItem(storageKeyFor(owner))
    if (!raw) return empty
    const parsed = JSON.parse(raw) as SerializedDraftBag
    if (
      !parsed || typeof parsed !== 'object' || Array.isArray(parsed)
      || parsed.schema !== 1
      || parsed.userId !== owner.userId
      || parsed.profile !== owner.profile
      || parsed.accountVersion !== owner.accountVersion
      || !parsed.drafts || typeof parsed.drafts !== 'object' || Array.isArray(parsed.drafts)
    ) {
      return empty
    }
    const drafts: Record<string, SerializedDraftRecord> = {}
    for (const [key, value] of Object.entries(parsed.drafts)) {
      const record = parseRecord(value)
      if (record && record.key === key) drafts[key] = record
    }
    return { ...empty, drafts }
  } catch {
    return empty
  }
}

function writeBag(owner: SessionCacheOwner, bag: SerializedDraftBag) {
  const entries = Object.values(bag.drafts)
  const storageKey = storageKeyFor(owner)
  try {
    if (!entries.length) {
      localStorage.removeItem(storageKey)
      return
    }
    const trimmed = entries.sort((a, b) => b.savedAt - a.savedAt).slice(0, MAX_STORED_DRAFTS)
    const drafts = Object.fromEntries(trimmed.map(item => [item.key, item]))
    localStorage.setItem(storageKey, JSON.stringify({ ...bag, drafts }))
  } catch {
    // 浏览器本地存储不可用或配额已满时降级为纯内存草稿，不中断正常创作输入。
  }
}

function hasDraftContent(draft: Pick<PersistedDraftPayload, 'text' | 'attachments' | 'capabilityCommands'>): boolean {
  return Boolean(draft.text.trim() || draft.attachments.length || draft.capabilityCommands?.length)
}

let lastDraftSavedAt = 0

function serializeDraft(key: string, draft: PersistedDraftPayload): SerializedDraftRecord {
  lastDraftSavedAt = Math.max(Date.now(), lastDraftSavedAt + 1)
  return {
    schema: 1,
    key,
    savedAt: lastDraftSavedAt,
    text: draft.text,
    region: draft.region === '欧美' ? '北美' : draft.region,
    language: draft.language,
    attachments: draft.attachments.map(file => ({
      attached: file.attached,
      uploaded: file.uploaded,
      name: file.name,
      path: file.path,
      ref_path: file.ref_path,
      ref_text: `@file:\`${file.ref_path || file.path}\``
    })),
    capabilityCommands: (draft.capabilityCommands || []).map(command => ({ id: command.capability.id, action: command.action })),
    ...(draft.imageModel ? { imageModel: { model: draft.imageModel.model, provider: draft.imageModel.provider } } : {}),
    ...(draft.northAmericaSelected !== undefined ? { northAmericaSelected: draft.northAmericaSelected } : {})
  }
}

function deserializeDraft(record: SerializedDraftRecord): PersistedDraftPayload {
  const capabilityCommands: CapabilityCommand[] = record.capabilityCommands.flatMap(command => {
    const capability = CAPABILITIES.find(row => row.id === command.id)
    return capability ? [{ action: command.action as CapabilityCommand['action'], capability }] : []
  })
  return {
    text: record.text,
    region: record.region,
    language: record.language,
    attachments: record.attachments,
    capabilityCommands,
    ...(record.imageModel ? { imageModel: record.imageModel } : {}),
    ...(record.northAmericaSelected !== undefined ? { northAmericaSelected: record.northAmericaSelected } : {})
  }
}

/** 读取当前账号下指定会话或新创作槽位已持久化的常规草稿。 */
export function readPersistedComposerDraft(owner: SessionCacheOwner | null, key: string): PersistedDraftPayload | null {
  if (!owner || !isAllowedDraftKey(key)) return null
  const bag = readBag(owner)
  const record = bag.drafts[key]
  if (!record) return null
  const restored = deserializeDraft(record)
  return hasDraftContent(restored) ? restored : null
}

/** 立即将一批草稿变更同步至 localStorage（仅限本人自属槽位，已清空条目同步删除）。 */
export function persistComposerDraftUpdates(
  owner: SessionCacheOwner | null,
  updates: Map<string, PersistedDraftPayload | null>
): void {
  if (!owner || !updates.size) return
  const bag = readBag(owner)
  let changed = false
  for (const [key, draft] of updates) {
    if (!isAllowedDraftKey(key)) continue
    if (!draft || !hasDraftContent(draft)) {
      if (key in bag.drafts) {
        delete bag.drafts[key]
        changed = true
      }
      continue
    }
    const serialized = serializeDraft(key, draft)
    if (parseRecord(serialized)) {
      bag.drafts[key] = serialized
      changed = true
    }
  }
  if (changed) writeBag(owner, bag)
}

const activePurgeListeners = new Set<() => void>()

export function onComposerDraftsPurged(listener: () => void): () => void {
  activePurgeListeners.add(listener)
  return () => { activePurgeListeners.delete(listener) }
}

/** 清空本地全部常规输入草稿（登出、切号、401/4401 或维护激活时立即执行）。 */
export function purgeAllRegularComposerDrafts(): void {
  for (const listener of activePurgeListeners) {
    try { listener() } catch { /* 忽略回调异常 */ }
  }
  try {
    const toRemove: string[] = []
    for (let index = 0; index < localStorage.length; index++) {
      const key = localStorage.key(index)
      if (key && key.startsWith(REGULAR_DRAFT_STORAGE_PREFIX)) toRemove.push(key)
    }
    for (const key of toRemove) localStorage.removeItem(key)
  } catch {
    // 浏览器存储不可用时静默跳过。
  }
}

/** 清理非当前登录账号的遗留常规草稿键，防止跨账号残留。 */
export function pruneForeignRegularComposerDrafts(owner: SessionCacheOwner): void {
  const keepKey = storageKeyFor(owner)
  try {
    const toRemove: string[] = []
    for (let index = 0; index < localStorage.length; index++) {
      const key = localStorage.key(index)
      if (key && key.startsWith(REGULAR_DRAFT_STORAGE_PREFIX) && key !== keepKey) toRemove.push(key)
    }
    for (const key of toRemove) localStorage.removeItem(key)
  } catch {
    // 忽略存储读取异常。
  }
}
