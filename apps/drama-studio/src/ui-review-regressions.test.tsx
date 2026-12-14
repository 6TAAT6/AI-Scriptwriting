// UI 审查清单第 4 版（2026-11-26）：#3 稿件状态条、#5 头像与角色、#14 面包屑、#23 新对话保存位置。
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { App } from './App'
import { Sidebar } from './components/Sidebar'
import { ManuscriptDelivery } from './components/ManuscriptDelivery'
import { workspace, type WorkspaceApi } from './store/workspace'
import { $sidebar, type SidebarData } from './lib/sidebar'
import { $currentUser, roleLabels, userInitial } from './accounts/api'

let data: SidebarData
beforeEach(() => {
  localStorage.clear()
  $currentUser.set({ id: 'u1', username: '13838688499', display_name: '田雨', role: 'employee', enabled: true, created_at: '', profile: 'studio-u1', auth_source: 'company' })
  const projects = [{ id: 'default', title: '我的剧本', pinned: false, hidden: false }, { id: 'p2', title: '验收测试 3', pinned: false, hidden: false }]
  data = { project: projects[0], projects, sessions: [], canReveal: false }
  $sidebar.set({ ...data, loaded: true, busy: false, error: '' })
  workspace.reset()
  workspace.connection.set('open')
  workspace.navigation.set({ sessions: [], loading: false, error: '' })
  workspace.conversation.set({ runtimeId: '', entries: [], running: false, error: '' })
  vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
    if (options?.method === 'PATCH') {
      const id = url.split('/').pop()!
      let row = data.sessions.find(value => value.id === id)
      if (!row) { row = { id }; data.sessions.push(row) }
      Object.assign(row, JSON.parse(String(options.body)))
    }
    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); $currentUser.set(null) })

test('侧栏头像取姓名首字而不是手机号首位，第二行保留手机号与角色', () => {
  render(<Sidebar active theme="light" onTheme={() => {}} onSettings={() => {}} onCollapse={() => {}} onSelect={() => {}} />)
  const account = screen.getByRole('button', { name: '系统设置' })
  expect(account.querySelector('.workspace-avatar')?.textContent).toBe('田')
  expect(within(account).getByText(`13838688499 · ${roleLabels.employee}`)).toBeTruthy()
  expect(userInitial({ display_name: ' ', username: 'root' })).toBe('R')
  expect(userInitial(null)).toBe('巨')
})

test('稿件卡片只陈述已完成的内容核对，不罗列没有执行的版式和 WPS 检查', () => {
  render(<ManuscriptDelivery artifact={{ id: 'a', name: '第一场', kind: 'document', content: '正文', contentVerified: true }} showDownload={false} />)
  expect(screen.getByText('文件内容已核对')).toBeTruthy()
  expect(screen.queryByText(/未检查/)).toBeNull()
})

test('面包屑显示对话名，不被最近保存的稿件名替换', () => {
  workspace.navigation.set({ sessions: [{ id: 's1', title: '外卖员林默的都市悬疑开场' }], loading: false, error: '' })
  workspace.session.set({ storedId: 's1', runtimeId: '', info: {} })
  workspace.project.set({ id: 'p', title: '《午夜婚约》第一场剧本', stage: 'M3', artifacts: [] })
  const { container } = render(<App />)
  const breadcrumb = container.querySelector<HTMLElement>('.workspace-breadcrumb')!
  expect(within(breadcrumb).getByText('外卖员林默的都市悬疑开场')).toBeTruthy()
  expect(within(breadcrumb).queryByText('《午夜婚约》第一场剧本')).toBeNull()
})

test('首页改保存位置时正在输入的内容随之迁移，发送后对话归入所选位置', async () => {
  vi.spyOn(workspace.api, 'rpc').mockImplementation((async method => {
    if (method === 'session.create') return { session_id: 'live-1', stored_session_id: 'new-1', messages: [], info: {}, message_count: 0 }
    if (method === 'session.list') return { sessions: [] }
    if (method === 'model.options') return { providers: [] }
    throw new Error('此测试不发送生成请求')
  }) as WorkspaceApi['rpc'])
  workspace.models.set({ providers: [{ slug: 'brand', name: '巨豹', models: ['brand-text-1'] }] } as unknown as ReturnType<typeof workspace.models.get>)
  workspace.newConversation('default')
  render(<App />)
  act(() => workspace.editComposer({ text: '外卖员林默的都市悬疑开场' }))
  expect(screen.queryByText('与本项目其他对话共享要求清单和设定库')).toBeNull()
  expect(screen.queryByText('独立对话，不共享项目里的要求和设定')).toBeNull()

  fireEvent.click(screen.getByRole('combobox', { name: '保存到' }))
  fireEvent.click(screen.getByRole('option', { name: '最近（独立对话）' }))
  expect(workspace.composer.get().text).toBe('外卖员林默的都市悬疑开场')
  expect(screen.queryByText('独立对话，不共享项目里的要求和设定')).toBeNull()

  await act(async () => { await workspace.ensureSession() })
  expect(data.sessions.find(row => row.id === 'new-1')?.projectId).toBeNull()
  // 草稿是迁移而不是复制：回到原项目新建时不会再出现同一段输入。
  act(() => workspace.newConversation('default'))
  expect(workspace.composer.get().text).toBe('')
})
