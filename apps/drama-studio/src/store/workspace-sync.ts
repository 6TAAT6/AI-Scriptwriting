import { $currentUser } from '../accounts/api'
import { gateway } from '../lib/gateway'
import { $updateAvailable, checkWorkspaceUpdate } from '../lib/workspace-update'
import { connectWorkspace, workspace } from './workspace'
import { $employeeGroupsExpanded, $employeeGroupsLoaded, loadEmployeeConversations, resetEmployeeConversations } from '../employee-access/api'

let stop = () => {}

export function stopWorkspaceSync() { stop(); stop = () => {}; $updateAvailable.set(false) }

export function startWorkspaceSync() {
  stopWorkspaceSync()
  let disposed = false, syncing = false, reloading = false
  let lastModels = Date.now(), lastVersion = 0, lastWakeAt = 0, lastEmployeeSyncAt = 0
  let recoveryTimer: ReturnType<typeof setTimeout> | undefined
  const active = () => !disposed && Boolean($currentUser.get())
  const employeeAccess = () => $currentUser.get()?.role !== 'employee'
  const syncEmployeeConversations = async (force = false) => {
    // 管理员未展开「员工对话」区域时不主动拉取，避免首屏与后台空转扫描员工库。
    if (!employeeAccess() || (!$employeeGroupsExpanded.get() && !$employeeGroupsLoaded.get())) return
    const now = Date.now()
    if (!force && now - lastEmployeeSyncAt < 60_000) return
    lastEmployeeSyncAt = now
    try { await loadEmployeeConversations() } catch { /* 员工查看区在下次同步时重试，不影响当前创作。 */ }
  }
  const recover = () => {
    if (!active()) return
    clearTimeout(recoveryTimer)
    if (workspace.composer.get().busy || workspace.navigation.get().loading) {
      recoveryTimer = setTimeout(recover, 1000)
      return
    }
    void connectWorkspace().then(() => syncEmployeeConversations(true))
  }
  const synchronize = async (restore = false, models = false, includeEmployees = false) => {
    if (!active() || document.visibilityState === 'hidden' || syncing || reloading) return
    if (gateway.connectionState !== 'open') { recover(); return }
    if (workspace.preparing.get() || workspace.navigation.get().loading || workspace.composer.get().busy) return
    syncing = true
    try {
      const refreshModels = models || Date.now() - lastModels >= 60_000
      if (refreshModels) lastModels = Date.now()
      // WS 在线周期校准仅拉第 1 页会话列表与轻量文档同步，避免每轮周期触发全量翻页风暴。
      await workspace.synchronize({
        models: refreshModels,
        restore,
        firstPageOnly: true,
        lightMaterials: true,
        refreshProjects: false
      })
      if (includeEmployees) await syncEmployeeConversations(false)
      if (active() && ($updateAvailable.get() || Date.now() - lastVersion >= 60_000)) {
        lastVersion = Date.now()
        if (await checkWorkspaceUpdate() && active()) { reloading = true; window.location.reload() }
      }
    } catch { /* 下次可见页面校准或恢复连接时再次读取，保留当前画面和草稿。 */ }
    finally { syncing = false }
  }
  const wake = () => {
    if (document.visibilityState === 'hidden') return
    if (gateway.connectionState !== 'open') { recover(); return }
    const now = Date.now()
    if (now - lastWakeAt < 15_000) return
    lastWakeAt = now
    // 连接保持在线时切回窗口仅做轻量增量校准，不强制重载当前对话或冷启动模型目录，避免锁死输入栏。
    void synchronize(false, false, true)
  }
  const online = () => {
    if (document.visibilityState === 'hidden') return
    lastWakeAt = Date.now()
    void synchronize(false, false)
  }
  // 目录下架在生成过程中也要及时可见，只刷新目录，不恢复历史或切换当前模型。
  const modelsChanged = () => { if (active() && gateway.connectionState === 'open') void workspace.refreshModels() }
  const unsubscribeModels = gateway.onAny(event => { if ((event.type as string) === 'studio.models.changed') modelsChanged() })
  // WS 在线态将周期兜底校准放宽至 60s，隐藏页完全跳过。
  const poll = setInterval(() => { if (document.visibilityState !== 'hidden') void synchronize() }, 60_000)
  window.addEventListener('focus', wake)
  window.addEventListener('online', online)
  window.addEventListener('studio:reconnected', recover)
  window.addEventListener('studio:models-changed', modelsChanged)
  document.addEventListener('visibilitychange', wake)
  stop = () => {
    disposed = true; clearInterval(poll); clearTimeout(recoveryTimer)
    unsubscribeModels()
    window.removeEventListener('focus', wake)
    window.removeEventListener('online', online)
    window.removeEventListener('studio:reconnected', recover)
    window.removeEventListener('studio:models-changed', modelsChanged)
    document.removeEventListener('visibilitychange', wake)
    resetEmployeeConversations()
  }
  recover()
}
