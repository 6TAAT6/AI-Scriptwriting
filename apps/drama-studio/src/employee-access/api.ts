import { atom } from 'nanostores'
import { historyEntries, type Entry, type TranscriptMessage } from '../lib/transcript'
import { isAbortError, StudioHttpError, studioRequest, type StudioUser } from '../accounts/api'
import { imageCache } from '../lib/image-cache'
import { publicError } from '../../shared/public-errors.mjs'

export interface EmployeeConversationSession { id: string; title?: string; preview?: string; started_at?: number; message_count?: number; archived?: boolean }
export interface EmployeeConversationGroup {
  id: string
  employeeId: string
  createdBy: string
  createdAt: string
  employee: Pick<StudioUser, 'id' | 'username' | 'display_name' | 'role' | 'profile'>
  sessions: EmployeeConversationSession[]
  sync_error?: string
}
export interface EmployeeViewerState {
  group: EmployeeConversationGroup | null
  session: EmployeeConversationSession | null
  entries: Entry[]
  loading: boolean
  error: string
  /** 员工对话超过一页（500 条）时只显示最新一页。 */
  truncated?: boolean
  /** 离线快照数据版本水位；无变化时跳过重复传输与重渲染。 */
  revision?: string
}

/**
 * 员工只读对话状态：严格仅存内存，严禁写入 IndexedDB 或 localStorage，严禁 SWR 抢先展示未鉴权内容。
 */
export const $employeeGroups = atom<EmployeeConversationGroup[]>([])
/** 后端单调递增的授权版本号；一旦变化立即清空内存态员工对话与附件缓存。 */
export const $employeeGrantVersion = atom<number | null>(null)
/** 管理员「员工对话」区域是否已首次拉取或处于展开状态，折叠态不主动在首屏与后台轮询。 */
export const $employeeGroupsLoaded = atom(false)
export const $employeeGroupsExpanded = atom(false)
export const $employeeGroupsLoading = atom(false)
export const $employeeViewer = atom<EmployeeViewerState>({ group: null, session: null, entries: [], loading: false, error: '' })
let requestRevision = 0
let activeGroupsLoadId = 0
let viewerRevision = 0
// 轮询与聚焦同步可能重叠：只接受比已应用请求更新的读取结果，迟到的旧快照不能覆盖新进展。
let messageRequest = 0
let appliedMessageRequest = 0
let groupsAbortController: AbortController | null = null
let viewerAbortController: AbortController | null = null

function abortGroupsRequest() {
  if (groupsAbortController) {
    groupsAbortController.abort()
    groupsAbortController = null
  }
}

function abortViewerRequest() {
  if (viewerAbortController) {
    viewerAbortController.abort()
    viewerAbortController = null
  }
}

/** 立即清空指定员工在内存中的只读对话正文与图片附件缓存（撤权、403 或移出列表时触发）。 */
function purgeEmployeeMemory(employeeId: string) {
  if (!employeeId) return
  imageCache.revokeEmployee(employeeId)
  $employeeGroups.set($employeeGroups.get().filter(group => group.employeeId !== employeeId))
  if ($employeeViewer.get().group?.employeeId === employeeId) {
    closeEmployeeConversation()
  }
}

export async function loadEmployeeConversations() {
  const revision = ++requestRevision
  const loadId = ++activeGroupsLoadId
  abortGroupsRequest()
  const controller = new AbortController()
  groupsAbortController = controller
  $employeeGroupsLoading.set(true)
  try {
    const data = await studioRequest<{ groups: EmployeeConversationGroup[]; grantVersion?: number }>(
      '/employee-conversations',
      'GET',
      undefined,
      { signal: controller.signal }
    )
    if (revision === requestRevision) {
      const nextGroups = Array.isArray(data.groups) ? data.groups : []
      const previousGroups = $employeeGroups.get()
      const allowedEmployeeIds = new Set(nextGroups.map(group => group.employeeId))
      const previousGrantVersion = $employeeGrantVersion.get()
      const nextGrantVersion = typeof data.grantVersion === 'number' && Number.isFinite(data.grantVersion)
        ? data.grantVersion
        : null
      const grantVersionChanged = previousGrantVersion !== null
        && nextGrantVersion !== null
        && nextGrantVersion !== previousGrantVersion

      // 1) 某员工不再授权列表中：立即清空该员工内存态对话与附件缓存。
      for (const oldGroup of previousGroups) {
        if (!allowedEmployeeIds.has(oldGroup.employeeId)) {
          imageCache.revokeEmployee(oldGroup.employeeId)
        }
      }
      const openViewer = $employeeViewer.get()
      const openEmployeeRevoked = Boolean(openViewer.group && !allowedEmployeeIds.has(openViewer.group.employeeId))

      // 2) grantVersion 发生变化或当前查看员工已被移出授权列表：立即清空员工内存态与附件缓存。
      if (grantVersionChanged) {
        imageCache.revokeAllEmployees()
      }
      if (grantVersionChanged || openEmployeeRevoked) {
        if (openViewer.group) imageCache.revokeEmployee(openViewer.group.employeeId)
        closeEmployeeConversation()
      }

      if (nextGrantVersion !== null) $employeeGrantVersion.set(nextGrantVersion)
      $employeeGroups.set(nextGroups)
      $employeeGroupsLoaded.set(true)
    }
    return data.groups || []
  } catch (reason) {
    if (controller.signal.aborted || isAbortError(reason)) return $employeeGroups.get()
    if (reason instanceof StudioHttpError && reason.status === 403) {
      resetEmployeeConversations()
    }
    throw reason
  } finally {
    if (groupsAbortController === controller) groupsAbortController = null
    if (loadId === activeGroupsLoadId) $employeeGroupsLoading.set(false)
  }
}

export async function addEmployeeConversationAccess(employeeId: string) {
  await studioRequest('/employee-conversations', 'POST', { employee_id: employeeId })
  return loadEmployeeConversations()
}

export async function removeEmployeeConversationAccess(assignmentId: string) {
  requestRevision++
  const removed = $employeeGroups.get().find(group => group.id === assignmentId)
  await studioRequest(`/employee-conversations/assignments/${encodeURIComponent(assignmentId)}`, 'DELETE', {})
  $employeeGroups.set($employeeGroups.get().filter(group => group.id !== assignmentId))
  if (removed) imageCache.revokeEmployee(removed.employeeId)
  if ($employeeViewer.get().group?.id === assignmentId) closeEmployeeConversation()
}

export async function openEmployeeConversation(group: EmployeeConversationGroup, session: EmployeeConversationSession) {
  const revision = ++viewerRevision, request = ++messageRequest
  appliedMessageRequest = request
  abortViewerRequest()
  const controller = new AbortController()
  viewerAbortController = controller
  // 严禁 SWR 抢先展示旧缓存：打开他人对话前必须先清空正文并等待服务端 200 鉴权放行。
  $employeeViewer.set({ group, session, entries: [], loading: true, error: '' })
  try {
    const data = await studioRequest<{ messages: TranscriptMessage[]; truncated?: boolean; revision?: string }>(
      `/employee-conversations/${encodeURIComponent(group.employeeId)}/sessions/${encodeURIComponent(session.id)}/messages`,
      'GET',
      undefined,
      { signal: controller.signal }
    )
    if (revision === viewerRevision && request >= appliedMessageRequest) {
      appliedMessageRequest = request
      $employeeViewer.set({ group, session, entries: historyEntries(data.messages || []), loading: false, error: '', truncated: data.truncated === true, revision: data.revision })
    }
  } catch (reason) {
    if (controller.signal.aborted || isAbortError(reason)) return
    if (reason instanceof StudioHttpError && reason.status === 403) {
      // 收到 403 立即清空该员工全部内存态对话与附件缓存。
      purgeEmployeeMemory(group.employeeId)
      return
    }
    if (revision === viewerRevision) $employeeViewer.set({ group, session, entries: [], loading: false, error: publicError(reason instanceof Error ? reason.message : '', '员工对话暂时无法读取。') })
  } finally {
    if (viewerAbortController === controller) viewerAbortController = null
  }
}

export async function refreshEmployeeConversation() {
  const viewer = $employeeViewer.get()
  if (!viewer.group || !viewer.session || viewer.loading) return false
  const revision = viewerRevision, request = ++messageRequest
  const query = viewer.revision ? `?since_revision=${encodeURIComponent(viewer.revision)}` : ''
  // focus 与 3s 轮询并发重叠时，先中止前一次在途刷新请求，避免并发空转。
  abortViewerRequest()
  const controller = new AbortController()
  viewerAbortController = controller
  try {
    const data = await studioRequest<{ messages?: TranscriptMessage[]; truncated?: boolean; unchanged?: boolean; revision?: string }>(
      `/employee-conversations/${encodeURIComponent(viewer.group.employeeId)}/sessions/${encodeURIComponent(viewer.session.id)}/messages${query}`,
      'GET',
      undefined,
      { signal: controller.signal }
    )
    const current = $employeeViewer.get()
    if (revision !== viewerRevision || current.group?.id !== viewer.group.id || current.session?.id !== viewer.session.id) return false
    if (request < appliedMessageRequest) return false
    appliedMessageRequest = request
    if (data.unchanged === true) {
      if (current.error) $employeeViewer.set({ ...current, error: '' })
      return true
    }
    $employeeViewer.set({ ...current, entries: historyEntries(data.messages || []), error: '', truncated: data.truncated === true, revision: data.revision })
    return true
  } catch (reason) {
    if (controller.signal.aborted || isAbortError(reason)) return false
    if (reason instanceof StudioHttpError && reason.status === 403) {
      // 轮询期间撤权（403）：立即清空该员工内存态对话与附件缓存，绝不残留旧画面。
      purgeEmployeeMemory(viewer.group.employeeId)
      return false
    }
    if (reason instanceof StudioHttpError && reason.status === 404) {
      imageCache.revokeEmployee(viewer.group.employeeId)
      closeEmployeeConversation()
      return false
    }
    return false
  } finally {
    if (viewerAbortController === controller) viewerAbortController = null
  }
}

export function closeEmployeeConversation() {
  const openEmployeeId = $employeeViewer.get().group?.employeeId
  // 关闭只读查看器仅作废 viewerRevision 与查看器在途请求，不得干扰列表请求水位 requestRevision。
  viewerRevision++
  abortViewerRequest()
  if (openEmployeeId) imageCache.revokeEmployee(openEmployeeId)
  $employeeViewer.set({ group: null, session: null, entries: [], loading: false, error: '' })
}

/** 开始或打开自己的创作时退出员工只读查看，主栏回到本人工作区；没有打开员工对话时不做任何事。 */
export function leaveEmployeeConversation() {
  if ($employeeViewer.get().group) closeEmployeeConversation()
}

export function resetEmployeeConversations() {
  requestRevision++
  abortGroupsRequest()
  imageCache.revokeAllEmployees()
  $employeeGrantVersion.set(null)
  $employeeGroups.set([])
  $employeeGroupsLoaded.set(false)
  $employeeGroupsExpanded.set(false)
  $employeeGroupsLoading.set(false)
  closeEmployeeConversation()
}
