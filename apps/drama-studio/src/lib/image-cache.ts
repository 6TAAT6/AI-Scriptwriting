import { createContext, useContext, useEffect, useState, type RefObject } from 'react'

/** 图片内存 LRU 缓存上限，兼顾翻阅流畅度与低配机内存控制。 */
export const MAX_CACHED_IMAGES = 48
export const MAX_CACHED_IMAGE_BYTES = 40 * 1024 * 1024

interface CachedImageEntry {
  key: string
  profile: string
  /** 仅管理员查看员工只读对话时记录员工 ID，便于撤权或 grantVersion 变更时瞬时 revoke。 */
  employeeId?: string
  url: string
  bytes: number
}

export interface ImageScope {
  employeeId?: string
}

/** 图片归属上下文：默认属于本人工作区；在员工对话只读查看器内自动标记员工 ID。 */
export const ImageScopeContext = createContext<ImageScope | undefined>(undefined)

export function useImageScope(): ImageScope | undefined {
  return useContext(ImageScopeContext)
}

function makeImageKey(profile: string, storedSessionId: string, path: string, employeeId?: string): string {
  return JSON.stringify([profile, employeeId ?? '', storedSessionId, path])
}

function safeRevokeObjectUrl(url: string) {
  try { URL.revokeObjectURL(url) } catch { /* 忽略测试或已释放 URL 异常 */ }
}

/**
 * 按 profile 隔离的有界内存 Blob/ObjectURL LRU 缓存（绝不落盘 IndexedDB/localStorage）。
 * 登出、切号、切 profile、401/4401、维护激活或员工查看撤权时立即同步 revoke 并清空。
 */
export class ProfileImageCache {
  private readonly entries = new Map<string, CachedImageEntry>()
  private totalBytes = 0

  get size(): number {
    return this.entries.size
  }

  get(profile: string, storedSessionId: string, path: string, employeeId?: string): string | null {
    const key = makeImageKey(profile, storedSessionId, path, employeeId)
    const hit = this.entries.get(key)
    if (!hit) return null
    this.entries.delete(key)
    this.entries.set(key, hit)
    return hit.url
  }

  set(profile: string, storedSessionId: string, path: string, blob: Blob, employeeId?: string): string {
    const key = makeImageKey(profile, storedSessionId, path, employeeId)
    const existing = this.entries.get(key)
    if (existing) {
      this.entries.delete(key)
      this.totalBytes = Math.max(0, this.totalBytes - existing.bytes)
      safeRevokeObjectUrl(existing.url)
    }
    const url = URL.createObjectURL(blob)
    const bytes = Math.max(0, blob.size || 0)
    this.entries.set(key, { key, profile, employeeId, url, bytes })
    this.totalBytes += bytes
    this.evictIfNeeded(key)
    return url
  }

  invalidate(profile: string, storedSessionId: string, path: string, employeeId?: string): void {
    const key = makeImageKey(profile, storedSessionId, path, employeeId)
    const entry = this.entries.get(key)
    if (!entry) return
    this.entries.delete(key)
    this.totalBytes = Math.max(0, this.totalBytes - entry.bytes)
    safeRevokeObjectUrl(entry.url)
  }

  /** 撤销指定员工的全部内存图片附件缓存并同步 revokeObjectURL。 */
  revokeEmployee(employeeId: string): void {
    if (!employeeId) return
    for (const [key, entry] of this.entries) {
      if (entry.employeeId === employeeId) {
        this.entries.delete(key)
        this.totalBytes = Math.max(0, this.totalBytes - entry.bytes)
        safeRevokeObjectUrl(entry.url)
      }
    }
  }

  /** 撤销全部他人（员工）图片附件缓存并同步 revokeObjectURL。 */
  revokeAllEmployees(): void {
    for (const [key, entry] of this.entries) {
      if (entry.employeeId) {
        this.entries.delete(key)
        this.totalBytes = Math.max(0, this.totalBytes - entry.bytes)
        safeRevokeObjectUrl(entry.url)
      }
    }
  }

  /** 同步 revoke 并清空全部图片缓存（登出、切号、401/4401、维护激活时调用）。 */
  clearAll(): void {
    for (const entry of this.entries.values()) {
      safeRevokeObjectUrl(entry.url)
    }
    this.entries.clear()
    this.totalBytes = 0
  }

  private evictIfNeeded(keepKey: string) {
    while (
      this.entries.size > 1
      && (this.entries.size > MAX_CACHED_IMAGES || this.totalBytes > MAX_CACHED_IMAGE_BYTES)
    ) {
      const oldestKey = this.entries.keys().next().value
      if (oldestKey === undefined || oldestKey === keepKey) break
      const oldest = this.entries.get(oldestKey)
      this.entries.delete(oldestKey)
      if (oldest) {
        this.totalBytes = Math.max(0, this.totalBytes - oldest.bytes)
        safeRevokeObjectUrl(oldest.url)
      }
    }
  }
}

export const imageCache = new ProfileImageCache()

/**
 * 基于 IntersectionObserver 的图片懒加载钩子。
 * 无 IntersectionObserver 环境（如基础测试环境）直接放行，避免阻塞预览。
 */
export function useLazyVisible(ref: RefObject<Element | null>, resetKey?: string): boolean {
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === 'undefined')
  useEffect(() => {
    if (typeof IntersectionObserver === 'undefined') {
      setVisible(true)
      return
    }
    const element = ref.current
    if (!element) {
      setVisible(true)
      return
    }
    let active = true
    setVisible(false)
    const observer = new IntersectionObserver(entries => {
      if (!active) return
      if (entries.some(entry => entry.isIntersecting || entry.intersectionRatio > 0)) {
        setVisible(true)
        observer.disconnect()
      }
    }, { rootMargin: '200px 0px' })
    observer.observe(element)
    return () => {
      active = false
      observer.disconnect()
    }
  }, [ref, resetKey])
  return visible
}
