// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { $currentUser, clearAuthentication } from '../accounts/api'
import { $employeeGroups, resetEmployeeConversations } from '../employee-access/api'
import { SelectMenu } from '../components/SelectMenu'
import { Sidebar } from '../components/Sidebar'
import { gateway } from '../lib/gateway'
import { $sidebar } from '../lib/sidebar'
import { workspace } from './workspace'
import { startWorkspaceSync, stopWorkspaceSync } from './workspace-sync'

afterEach(() => {
  stopWorkspaceSync()
  cleanup()
  clearAuthentication()
  resetEmployeeConversations()
  workspace.reset()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

test('workspace-sync 在隐藏标签页完全暂停轮询，WS 在线仅 60s 刷第 1 页且不主动拉取折叠态员工对话', async () => {
  vi.useFakeTimers()
  const originalVisibility = Object.getOwnPropertyDescriptor(document, 'visibilityState')
  let visibility: DocumentVisibilityState = 'hidden'
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })

  $currentUser.set({
    id: 'admin-1',
    username: 'admin',
    display_name: '管理员',
    role: 'admin',
    enabled: true,
    created_at: '',
    profile: 'admin-profile'
  })
  vi.spyOn(gateway, 'connectionState', 'get').mockReturnValue('open')
  vi.spyOn(gateway, 'start').mockResolvedValue(true)
  vi.spyOn(workspace, 'initialize').mockImplementation(async () => {
    workspace.startup.set({ history: false, models: false })
  })
  const syncSpy = vi.spyOn(workspace, 'synchronize').mockResolvedValue()
  const fetchCalls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: URL | string) => {
    fetchCalls.push(String(url))
    return new Response(JSON.stringify({ groups: [] }), { status: 200 })
  }))

  try {
    startWorkspaceSync()
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000) })
    // 后台隐藏 120s：零周期轮询，且管理员未展开员工对话时零请求 /studio/employee-conversations。
    expect(syncSpy).not.toHaveBeenCalled()
    expect(fetchCalls.filter(url => url.includes('/employee-conversations'))).toEqual([])

    // 切回可见态：WS 在线每 60s 仅做第 1 页轻量同步。
    visibility = 'visible'
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(syncSpy).toHaveBeenCalledTimes(1)
    expect(syncSpy).toHaveBeenCalledWith(expect.objectContaining({
      firstPageOnly: true,
      lightMaterials: true,
      refreshProjects: false
    }))
    expect(fetchCalls.filter(url => url.includes('/employee-conversations'))).toEqual([])
  } finally {
    if (originalVisibility) Object.defineProperty(document, 'visibilityState', originalVisibility)
    else delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState
  }
})

test('管理员侧栏员工对话默认折叠不发请求，首次展开时才拉取 /studio/employee-conversations', async () => {
  $currentUser.set({
    id: 'admin-2',
    username: 'admin2',
    display_name: '管理员乙',
    role: 'admin',
    enabled: true,
    created_at: '',
    profile: 'admin-2-profile'
  })
  const project = { id: 'default', title: '我的剧本', pinned: false, hidden: false }
  const sidebarData = { project, projects: [project], sessions: [], canReveal: false }
  $sidebar.set({ ...sidebarData, loaded: true, busy: false, error: '' })

  const requestedPaths: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: URL | string) => {
    const path = String(url)
    requestedPaths.push(path)
    if (path === '/studio/employee-conversations') {
      return new Response(JSON.stringify({
        groups: [{
          id: 'g-1',
          employeeId: 'emp-1',
          createdBy: 'admin-2',
          createdAt: '',
          employee: { id: 'emp-1', username: 'writer1', display_name: '编剧一', role: 'employee', profile: 'p-1' },
          sessions: [{ id: 's-1', title: '测试剧本' }]
        }]
      }), { status: 200 })
    }
    return new Response(JSON.stringify(sidebarData), { status: 200 })
  }))

  render(<Sidebar active theme="light" onTheme={() => {}} onSettings={() => {}} onCollapse={() => {}} onSelect={() => {}} />)
  expect(requestedPaths.filter(path => path === '/studio/employee-conversations')).toEqual([])

  // 点击展开员工对话后触发首次按需加载。
  fireEvent.click(screen.getByRole('button', { name: '展开员工对话' }))
  await waitFor(() => expect(requestedPaths.filter(path => path === '/studio/employee-conversations')).toHaveLength(1))
  expect($employeeGroups.get()).toHaveLength(1)
})

test('SelectMenu 关闭态不挂载 Portal 浮层，打开时挂载且关闭后立即卸载', () => {
  render(
    <SelectMenu
      label="创作模型"
      value="m1"
      options={[{ value: 'm1', label: '模型甲' }, { value: 'm2', label: '模型乙' }]}
      onChange={() => {}}
    />
  )
  expect(document.querySelector('.select-menu-panel')).toBeNull()
  expect(screen.queryByRole('listbox')).toBeNull()

  fireEvent.click(screen.getByRole('combobox', { name: '创作模型' }))
  expect(document.querySelector('.select-menu-panel')).toBeTruthy()
  expect(screen.getByRole('listbox', { name: '创作模型' })).toBeTruthy()

  fireEvent.click(screen.getByRole('option', { name: '模型乙' }))
  expect(document.querySelector('.select-menu-panel')).toBeNull()
})
