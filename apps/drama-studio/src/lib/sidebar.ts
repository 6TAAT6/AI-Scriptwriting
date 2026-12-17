import { atom } from 'nanostores'
import { $currentUser, studioRequest } from '../accounts/api'
import { publicError } from '../../shared/public-errors.mjs'

export interface SidebarProject { id: string; title: string; pinned: boolean; hidden: boolean }
export interface SidebarSession { id: string; projectId?: string | null; title?: string; pinned?: boolean; archived?: boolean }
export interface SidebarData { project: Omit<SidebarProject, 'id'>; projects: SidebarProject[]; sessions: SidebarSession[]; canReveal: boolean }
interface SidebarState extends SidebarData { loaded: boolean; error: string; busy: boolean }
const empty = (): SidebarState => {
  const project = { title: '我的剧本', pinned: false, hidden: false }
  return { project, projects: [{ id: 'default', ...project }], sessions: [], canReveal: false, loaded: false, error: '', busy: false }
}
export const $sidebar = atom<SidebarState>(empty())
export const $selectedSidebarProjectId = atom<string | null>(null)
let accountKey = ''
let revision = 0
let requestRevision = 0
let loadedAt = 0
const SIDEBAR_FRESH_MS = 5_000
let inflightLoad: { revision: number; request: number; promise: Promise<void> } | null = null
// 维护压缩末端会话 -> 根会话的别名映射，确保面包屑、发送、创作资料与归档删除对压缩后会话保持同一项目归属。
const sessionRootAliases = new Map<string, string>()

export function clearSessionRootAliases() {
  sessionRootAliases.clear()
}

export function registerSessionRootAlias(tipId: string, rootId: string) {
  if (!tipId || !rootId || tipId === rootId) return
  let canonical = rootId
  const seen = new Set<string>([tipId, rootId])
  while (sessionRootAliases.has(canonical)) {
    const parent = sessionRootAliases.get(canonical)!
    if (!parent || seen.has(parent)) break
    seen.add(parent)
    canonical = parent
  }
  if (canonical === tipId) return
  sessionRootAliases.set(tipId, canonical)
  // 若已有更下游的末端指向旧 tipId，一并收敛到最新根会话。
  for (const [key, value] of sessionRootAliases) {
    if (value === tipId && key !== canonical) sessionRootAliases.set(key, canonical)
  }
}

export function syncSessionRootAliases(rows: readonly { id: string; resolved_id?: string | null }[]) {
  for (const row of rows) {
    if (row?.id && row.resolved_id && row.resolved_id !== row.id) {
      registerSessionRootAlias(row.resolved_id, row.id)
    }
  }
}

export function canonicalSidebarSessionId(id: string, rows?: readonly { id: string; resolved_id?: string | null }[]): string {
  if (!id) return ''
  if (rows?.length) {
    const matched = rows.find(row => row.id === id || row.resolved_id === id)
    if (matched?.id) {
      if (matched.resolved_id && matched.resolved_id !== matched.id) {
        registerSessionRootAlias(matched.resolved_id, matched.id)
      }
      return matched.id
    }
  }
  let current = id
  const seen = new Set<string>([current])
  while (sessionRootAliases.has(current)) {
    const next = sessionRootAliases.get(current)!
    if (!next || seen.has(next)) break
    seen.add(next)
    current = next
  }
  return current
}

export function sessionAliasFamily(id: string, rows?: readonly { id: string; resolved_id?: string | null }[]): Set<string> {
  const family = new Set<string>()
  if (!id) return family
  const root = canonicalSidebarSessionId(id, rows)
  family.add(id)
  if (root) family.add(root)
  for (const [tip, parent] of sessionRootAliases) {
    if (tip === id || tip === root || parent === id || parent === root) {
      family.add(tip)
      family.add(parent)
    }
  }
  if (rows?.length) {
    for (const row of rows) {
      if (family.has(row.id) || (row.resolved_id && family.has(row.resolved_id))) {
        family.add(row.id)
        if (row.resolved_id) family.add(row.resolved_id)
      }
    }
  }
  return family
}

$currentUser.subscribe(user => {
  // 旧版自动写入默认项目；新选择记录只保存明确选择过的项目或“最近”。
  const next = user ? `drama-studio:${user.id}:${user.profile}:project-context` : ''
  if (accountKey === next) return
  accountKey = next; revision++; loadedAt = 0; inflightLoad = null; sessionRootAliases.clear(); $sidebar.set(empty()); $selectedSidebarProjectId.set(null)
})

export function selectSidebarProject(id: string | null) {
  const state = $sidebar.get()
  const selected = id !== null && state.loaded && !state.projects.some(project => project.id === id && !project.hidden) ? null : id
  $selectedSidebarProjectId.set(selected)
  if (accountKey && state.loaded) localStorage.setItem(accountKey, selected ?? '')
}
export function sidebarSessionProjectId(
  id: string,
  data = $sidebar.get(),
  rows?: readonly { id: string; resolved_id?: string | null }[]
) {
  // 统一先解析规范根编号，保证发送、面包屑与创作资料读写永远对齐同一项目归属（根显式 null 同样优先于冲突末端）。
  const canonical = canonicalSidebarSessionId(id, rows)
  if (canonical) {
    const byRoot = data.sessions.find(row => row.id === canonical)
    if (byRoot && byRoot.projectId !== undefined) return byRoot.projectId
  }
  if (id && id !== canonical) {
    const direct = data.sessions.find(row => row.id === id)
    if (direct && direct.projectId !== undefined) return direct.projectId
  }
  const family = sessionAliasFamily(id, rows)
  if (family.size > 1) {
    const byFamily = data.sessions.find(row => family.has(row.id) && row.projectId !== undefined)
    if (byFamily) return byFamily.projectId ?? null
  }
  return 'default'
}

function applyData(data: SidebarData) {
  const selected = !$sidebar.get().loaded && accountKey ? localStorage.getItem(accountKey) || null : $selectedSidebarProjectId.get()
  loadedAt = Date.now()
  $sidebar.set({ ...data, projects: data.projects ?? [{ id: 'default', ...data.project }], loaded: true, error: '', busy: false })
  selectSidebarProject(selected)
}

export function sidebarSessionTitle(
  id: string,
  title?: string,
  data = $sidebar.get(),
  rows?: readonly { id: string; resolved_id?: string | null }[]
) {
  const canonical = canonicalSidebarSessionId(id, rows)
  const custom = (canonical ? data.sessions.find(row => row.id === canonical)?.title : undefined)
    || (id && id !== canonical ? data.sessions.find(row => row.id === id)?.title : undefined)
  return custom || (!title || title === 'Bot Chat' ? '剧本创作工作区' : title)
}
export async function loadSidebar({ force = false }: { force?: boolean } = {}) {
  const state = $sidebar.get()
  if (state.busy) return
  if (inflightLoad && inflightLoad.revision === revision && inflightLoad.request === requestRevision) return inflightLoad.promise
  // 首屏 Sidebar 挂载与 workspace.initialize 会紧邻调用两次 loadSidebar；短时复用刚成功拉取的同账号结果。
  if (!force && state.loaded && !state.error && loadedAt > 0 && Date.now() - loadedAt < SIDEBAR_FRESH_MS) return
  const current = revision, request = ++requestRevision
  const task = (async () => {
    try {
      const data = await studioRequest<SidebarData>('/sidebar')
      if (current === revision && request === requestRevision) applyData(data)
    } catch (reason) {
      if (current === revision && request === requestRevision) $sidebar.set({ ...$sidebar.get(), error: publicError(reason instanceof Error ? reason.message : '', '侧栏暂未加载，请重试。') })
    } finally {
      if (inflightLoad?.request === request) inflightLoad = null
    }
  })()
  inflightLoad = { revision: current, request, promise: task }
  return task
}
async function mutate<T extends SidebarData = SidebarData>(route: string, method: string, patch: unknown): Promise<T | null> {
  if ($sidebar.get().busy) return null
  const current = revision
  requestRevision++
  loadedAt = 0
  inflightLoad = null
  $sidebar.set({ ...$sidebar.get(), busy: true, error: '' })
  try {
    const data = await studioRequest<T>(route, method, patch)
    if (current !== revision) return null
    applyData(data); return data
  } catch (reason) {
    if (current === revision) $sidebar.set({ ...$sidebar.get(), busy: false, error: publicError(reason instanceof Error ? reason.message : '', '操作未完成，请重试。') })
    return null
  }
}
export const patchSidebarProject = async (patch: Partial<Omit<SidebarProject, 'id'>>, id = 'default') => Boolean(await mutate(`/sidebar/projects/${encodeURIComponent(id)}`, 'PATCH', patch))
export const patchSidebarSession = async (id: string, patch: Omit<Partial<SidebarSession>, 'id'>) => Boolean(await mutate(`/sidebar/sessions/${encodeURIComponent(id)}`, 'PATCH', patch))
export const deleteSidebarSession = async (id: string) => Boolean(await mutate(`/sidebar/sessions/${encodeURIComponent(id)}`, 'DELETE', {}))
export async function deleteSidebarProject(id: string): Promise<string[] | null> {
  const result = await mutate<SidebarData & { deletedSessionIds: string[] }>(`/sidebar/projects/${encodeURIComponent(id)}`, 'DELETE', {})
  return result?.deletedSessionIds ?? null
}
export async function createSidebarProject(title: string, requestId: string): Promise<string | null> {
  if (!title.trim()) return null
  const data = await mutate<SidebarData & { createdProjectId: string }>('/sidebar/projects', 'POST', { title: title.trim(), requestId })
  return data?.createdProjectId || null
}
export async function revealSidebarWorkspace() {
  const current = revision
  try { await studioRequest('/sidebar/project/reveal', 'POST', {}); return current === revision }
  catch (reason) {
    if (current === revision) $sidebar.set({ ...$sidebar.get(), error: publicError(reason instanceof Error ? reason.message : '', '未能打开 Finder。') })
    return false
  }
}
