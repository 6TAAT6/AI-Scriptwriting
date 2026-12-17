import type { StudioUser } from '../accounts/api'
import { pruneForeignRegularComposerDrafts, purgeAllRegularComposerDrafts, REGULAR_DRAFT_STORAGE_PREFIX } from './composer-drafts'
import { imageCache } from './image-cache'
import { ownerFromUser, sameCacheOwner, sessionCache, type SessionCacheOwner } from './session-cache'

const STUDIO_STORAGE_PREFIX = 'drama-studio:'
const SESSION_PREFERENCES_PREFIX = 'drama-studio:preferences:v1:'

/** 纯设备级界面偏好键（不含账号、profile 或 session_id）：登出与切号时保留。 */
const DEVICE_UI_STORAGE_KEYS = new Set([
  'drama-studio:theme',
  'drama-studio:skin',
  'drama-studio:yaoye-intro',
  'drama-studio:sidebar-width',
  'drama-studio:inspector-width'
])

/** 纯设备级公告/提示前缀：不含任何账号或会话元数据，登出时保留。 */
const DEVICE_UI_STORAGE_PREFIXES = [
  'drama-studio:release-notice:'
]

function isDeviceUiStorageKey(key: string): boolean {
  if (DEVICE_UI_STORAGE_KEYS.has(key)) return true
  return DEVICE_UI_STORAGE_PREFIXES.some(prefix => key.startsWith(prefix))
}

function belongsToOwnerMetadata(key: string, owner: SessionCacheOwner): boolean {
  if (key === `drama-studio:${owner.profile}:selected`) return true
  if (key === `drama-studio:${owner.profile}:unread-v1`) return true
  if (key === `drama-studio:${owner.userId}:${owner.profile}:project-context`) return true
  if (key.startsWith(SESSION_PREFERENCES_PREFIX)) {
    try {
      const parsed = JSON.parse(key.slice(SESSION_PREFERENCES_PREFIX.length))
      return Array.isArray(parsed) && parsed[0] === owner.profile
    } catch {
      return false
    }
  }
  // 常规草稿键包含 accountVersion，由 pruneForeignRegularComposerDrafts 做精确校验。
  if (key.startsWith(REGULAR_DRAFT_STORAGE_PREFIX)) return true
  return false
}

/**
 * 清理 localStorage 中全部账号/profile/会话级元数据键
 * （如 selected、unread-v1、project-context、preferences:v1:*、composer-draft:v1:*），
 * 仅保留纯设备级界面偏好（theme、skin、栏宽、版本公告已读标记）。
 */
export function purgeAccountMetadataStorage(): void {
  if (typeof localStorage === 'undefined') return
  try {
    const toRemove: string[] = []
    for (let index = 0; index < localStorage.length; index++) {
      const key = localStorage.key(index)
      if (key && key.startsWith(STUDIO_STORAGE_PREFIX) && !isDeviceUiStorageKey(key)) {
        toRemove.push(key)
      }
    }
    for (const key of toRemove) localStorage.removeItem(key)
  } catch {
    // 浏览器存储受限时忽略，避免阻断登出。
  }
}

/** 冷启动已登录态仅清扫属于其他账号/profile 的遗留元数据键，保留当前账号与设备级 UI 偏好。 */
function pruneForeignAccountMetadataStorage(owner: SessionCacheOwner): void {
  if (typeof localStorage === 'undefined') return
  try {
    const toRemove: string[] = []
    for (let index = 0; index < localStorage.length; index++) {
      const key = localStorage.key(index)
      if (key && key.startsWith(STUDIO_STORAGE_PREFIX) && !isDeviceUiStorageKey(key) && !belongsToOwnerMetadata(key, owner)) {
        toRemove.push(key)
      }
    }
    for (const key of toRemove) localStorage.removeItem(key)
  } catch {
    // 浏览器存储受限时忽略。
  }
}

/**
 * 统一账号缓存生命周期协调器：
 * - 认证通过后授予本人自属会话缓存与常规草稿权限，并清扫非本账号遗留键；
 * - 收到 401/4401、登出、切号、切 profile 或维护门禁激活时，同步清空全部内存缓存、账号级 localStorage 元数据键并触发持久化清空。
 */
export function authorizeAccountCaches(user: StudioUser | null): void {
  const nextOwner = ownerFromUser(user)
  const previousOwner = sessionCache.currentOwner
  if (!nextOwner) {
    void purgeAccountCaches()
    return
  }
  if (previousOwner && !sameCacheOwner(previousOwner, nextOwner)) {
    // 切号、切 profile 或账号版本变更：先彻底清理旧账号敏感缓存与账号级元数据键，再放行新账号。
    imageCache.clearAll()
    purgeAllRegularComposerDrafts()
    purgeAccountMetadataStorage()
  }
  sessionCache.authorize(user)
  pruneForeignRegularComposerDrafts(nextOwner)
  pruneForeignAccountMetadataStorage(nextOwner)
}

/** 换票登录期间暂挂缓存读写并清内存图片副本，暂不清空同账号本地持久化缓存；若后续切号/失权/未激活则立即全清。 */
export function suspendAccountCaches(): void {
  imageCache.clearAll()
  sessionCache.suspend()
}

/** 立即同步清空内存 LRU、图片 ObjectURL、常规草稿与账号级元数据键，并触发 IndexedDB 清空（清空完成前阻断读取）。 */
export function purgeAccountCaches(): Promise<void> {
  imageCache.clearAll()
  purgeAllRegularComposerDrafts()
  purgeAccountMetadataStorage()
  return sessionCache.purge()
}
