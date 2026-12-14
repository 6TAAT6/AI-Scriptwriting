// 2026-11-25 正式版审查清单第 05、12—17、28—30 项的回归用例（源自审查夹具，均为离线合成数据）。
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { workspace, Workspace, type WorkspaceApi } from './store/workspace'
import { MaintenanceGate } from './maintenance/MaintenanceGate'
import { $currentUser, $authenticationNotice, type StudioUser } from './accounts/api'
import { AuthGate } from './accounts/AuthGate'
import { Inspector } from './components/Inspector'
import { App } from './App'
import { $employeeViewer, resetEmployeeConversations } from './employee-access/api'
import { GeneratedImage } from './components/GeneratedImage'
import { gateway } from './lib/gateway'
import { checkWorkspaceUpdate } from './lib/workspace-update'
import { UsersPanel } from './accounts/UsersPanel'
import { EmployeeConversationViewer } from './components/EmployeeConversationViewer'

const synthetic: StudioUser = { id: 'demo', username: 'demo', display_name: '离线角色', profile: 'offline-review', role: 'employee', enabled: true, created_at: '' }
const blank = { project: null, sources: [] }
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}
function localWorkspace(rpc: Function, projects?: ConstructorParameters<typeof Workspace>[1]) {
  return new Workspace({ profile: 'offline-review', rpc: rpc as WorkspaceApi['rpc'], materials: async () => blank }, projects)
}
beforeEach(() => {
  localStorage.clear(); sessionStorage.clear()
  workspace.reset(); workspace.api.profile = 'offline-review'; $currentUser.set(null); $authenticationNotice.set('')
  resetEmployeeConversations()
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('离线夹具不提供该请求') }))
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers() })

it.each([false, true])('维护解除时只有草稿已持久保存才自动刷新（写入失败=%s）', async blocked => {
  vi.useFakeTimers()
  const id = blocked ? 'memory-only' : 'disk-only'
  const user = { ...synthetic, id }
  $currentUser.set(user)
  workspace.editComposer({ text: '本页独有的临时草稿' })
  const original = Storage.prototype.setItem
  const writes = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key, value) {
    if (blocked && this === sessionStorage && !key.startsWith('drama-studio:maintenance-refresh:')) throw new DOMException('临时配额不足', 'QuotaExceededError')
    return original.call(this, key, value)
  })
  let phase = 'paused'
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ id: phase === 'paused' ? id : '', phase, version: '', deadline: null, message: '' })))
  render(<MaintenanceGate><span>临时页面</span></MaintenanceGate>)
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  expect($currentUser.get()).toBeNull()
  if (blocked) expect(screen.getByText(/草稿已暂存在当前页面/)).toBeTruthy()
  phase = 'inactive'
  await act(async () => { window.dispatchEvent(new Event('focus')); await vi.advanceTimersByTimeAsync(0) })
  expect(writes.mock.calls.some(([key, val]) => key === 'drama-studio:maintenance-refresh:' + id && val === 'done')).toBe(!blocked)
  if (blocked) expect(screen.getByText(/请先备份后刷新页面/)).toBeTruthy()
})
it.each([false, true])('切换模型期间删除其他聊天不影响当前切换完成（删除其他聊天=%s）', async removeOther => {
  const pending = deferred<unknown>()
  const w = localWorkspace(async (method: string) => { if (method === 'config.set') return pending.promise; throw Error('未配置的方法') })
  w.session.set({ runtimeId: 'run-a', storedId: 'a', info: { model: 'one', provider: 'studio' } })
  w.connection.set('open')
  w.models.set({ providers: [{ slug: 'studio', name: '离线', models: ['one', 'two'] }] })
  const switching = w.selectModel('two', 'studio')
  expect(w.modelSwitch.get().saving).toBe(true)
  if (removeOther) w.forgetConversation('b')
  pending.resolve({ key: 'model', value: 'two', info: { model: 'two', provider: 'studio' } })
  await switching
  expect({ session: w.session.get().storedId, model: w.session.get().info.model, saving: w.modelSwitch.get().saving }).toEqual({ session: 'a', model: 'two', saving: false })
})
it('不同路径的同名原稿恢复后都能从资料面板分别打开', async () => {
  const names = ['a', 'b'].map(id => '/assets-data/' + id.repeat(32) + '/分场.md')
  const messages = names.map((path, i) => ({ row_id: i + 1, role: 'user', content: '@file:`' + path + '`' }))
  vi.spyOn(workspace.api, 'rpc').mockImplementation((async method => {
    if (method === 'session.resume') return { session_id: 'r', stored_session_id: 's', info: {}, messages }
    if (method === 'session.events.since') return { events: [] }
    return { subagents: [] }
  }) as WorkspaceApi['rpc'])
  // 不向磁盘或服务器取文件；此处仅检查已收到的前端历史投影。
  vi.spyOn(workspace.api, 'materials').mockImplementation(() => new Promise(() => {}))
  await workspace.open('s')
  expect(workspace.conversation.get().entries.flatMap(e => e.attachments?.map(a => a.path) || [])).toEqual(names)
  const choose = vi.fn()
  render(<Inspector selected={null} onSelect={choose} onClose={() => {}} />)
  for (const row of screen.getAllByRole('button', { name: /分场.md/ })) fireEvent.click(row)
  expect(choose.mock.calls.map(([a]) => a.path)).toEqual(names)
})
it('侧栏恢复上次项目前输入的草稿只归属一个位置', async () => {
  const history = deferred<unknown>()
  let selected: string | null = null
  const projects = { selected: () => selected, select: (value: string | null) => { selected = value }, load: async () => { await history.promise; selected = '剧本甲' }, owner: () => null, attach: async () => true }
  const w = localWorkspace(async (method: string) => method === 'session.list' ? { sessions: [] } : method === 'model.options' ? { providers: [] } : { sessions: [] }, projects)
  const startup = w.initialize()
  w.editComposer({ text: '机场场景初稿' })
  history.resolve(null)
  await startup
  const snapshot = w.maintenanceDraftSnapshot()
  w.newConversation(null)
  const recent = w.composer.get().text
  w.newConversation('剧本甲')
  const project = w.composer.get().text
  expect({ keys: snapshot.drafts.filter(row => row.composer.text === '机场场景初稿').map(row => row.key), copies: [recent, project].filter(Boolean).length }).toEqual({ keys: expect.any(Array), copies: 1 })
})
it('从员工只读查看点新的创作后主栏回到自己的输入框', async () => {
  $employeeViewer.set({ group: { id: 'view', employeeId: 'reader', createdAt: '', createdBy: 'owner', employee: synthetic, sessions: [] }, session: { id: 'fiction' }, entries: [], loading: false, error: '' })
  workspace.session.set({ runtimeId: 'own-live', storedId: 'own', info: {} })
  render(<App />)
  expect(await screen.findByText('只读 · 自动同步')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '新的创作' }))
  expect(workspace.session.get().storedId).toBe('')
  expect(Boolean(screen.queryByRole('textbox', { name: '给巨豹智能体发送消息' }))).toBe(true)
})
it('生成图片已读到但无法解码时显示错误', async () => {
  const originalCreate = URL.createObjectURL, originalRevoke = URL.revokeObjectURL
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, writable: true, value: () => 'blob:offline' })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, writable: true, value: () => {} })
  try {
    vi.spyOn(gateway, 'file').mockResolvedValue(new Response('占位符', { headers: { 'Content-Type': 'image/png' } }))
    render(<GeneratedImage path="离线图.png" />)
    fireEvent.error(await screen.findByRole('img', { name: '生成的图片' }))
    expect(Boolean(screen.queryByText('图片文件无法显示。'))).toBe(true)
  } finally { cleanup(); URL.createObjectURL = originalCreate; URL.revokeObjectURL = originalRevoke }
})
it('公司登录首页显示维护结束后需要重新登录的原因', async () => {
  $authenticationNotice.set('维护已结束，请重新登录后继续。')
  vi.stubGlobal('fetch', vi.fn(async (path: string) => Response.json(path === '/studio/auth/options' ? { company: true } : { user: null })))
  render(<AuthGate><span>临时工作台</span></AuthGate>)
  await screen.findByRole('button', { name: '开发人员登录' })
  expect(Boolean(screen.queryByText('维护已结束，请重新登录后继续。'))).toBe(true)
})

it.each([false, true])('检测到更新时等待其他会话的生成结束（其他会话在运行=%s）', async otherRunning => {
  const marker = document.createElement('script')
  marker.type = 'module'; marker.setAttribute('src', '/assets/index-old.js'); document.head.appendChild(marker)
  try {
    workspace.connection.set('open')
    vi.spyOn(workspace.api, 'rpc').mockImplementation((async method => {
      if (method === 'model.options') return { providers: [] }
      throw Error('未配置的临时方法')
    }) as WorkspaceApi['rpc'])
    workspace.session.set({ runtimeId: 'old-run', storedId: 'old-saved', info: {} })
    workspace.conversation.set({ runtimeId: 'old-run', entries: [], running: false, error: '' })
    workspace.activity.bind('old-run', 'old-saved', false)
    if (otherRunning) workspace.receive({ type: 'message.start', session_id: 'old-run', payload: {} })
    workspace.newConversation()
    expect(workspace.activity.running.get().has('old-saved')).toBe(otherRunning)
    vi.stubGlobal('fetch', async () => new Response('<script type="module" src="/assets/index-next.js"></script>', { headers: { 'Content-Type': 'text/html' } }))
    expect(await checkWorkspaceUpdate()).toBe(!otherRunning)
  } finally { marker.remove() }
})

it('公司同步后的刷新先完成时，迟到的首次加载不覆盖新成员', async () => {
  const slow = deferred<Response>()
  let lists = 0
  const added = { ...synthetic, display_name: '离线新增成员' }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/studio/admin/company-employees') return Response.json({ available: true, changed: true, employees: [] })
    if (path === '/studio/admin/users') {
      lists += 1
      return lists === 1 ? slow.promise : Response.json({ users: [added] })
    }
    throw Error('未知临时接口')
  }))
  render(<UsersPanel actor={{ ...synthetic, id: 'screen-actor', role: 'super_admin', organization_policy: true }} />)
  await screen.findByText('离线新增成员')
  expect(lists).toBe(2)
  await act(async () => { slow.resolve(Response.json({ users: [] })) })
  expect(Boolean(screen.queryByText('离线新增成员'))).toBe(true)
})

it('同一只读会话迟到的旧轮询不覆盖新消息', async () => {
  vi.useFakeTimers()
  $employeeViewer.set({ group: { id: 'g', employeeId: 'demo', createdAt: '', createdBy: 'offline', employee: synthetic, sessions: [] }, session: { id: 's' }, entries: [], loading: false, error: '' })
  const slow = deferred<Response>()
  let reads = 0
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/studio/employee-conversations') return Response.json({ groups: [] })
    if (path !== '/studio/employee-conversations/demo/sessions/s/messages') throw Error('未知临时接口')
    reads += 1
    return reads === 1 ? slow.promise : Response.json({ messages: [{ role: 'user', row_id: 1, content: '离线新增台词' }] })
  }))
  render(<EmployeeConversationViewer />)
  await act(async () => { await vi.advanceTimersByTimeAsync(3000); window.dispatchEvent(new Event('focus')) })
  expect(reads).toBe(2)
  expect(screen.getByText('离线新增台词')).toBeTruthy()
  await act(async () => { slow.resolve(Response.json({ messages: [] })) })
  expect(Boolean(screen.queryByText('离线新增台词'))).toBe(true)
})

it('员工对话超过一页时提示只显示最近的消息', () => {
  $employeeViewer.set({ group: { id: 'g', employeeId: 'demo', createdAt: '', createdBy: 'offline', employee: synthetic, sessions: [] }, session: { id: 's' }, entries: [], loading: false, error: '', truncated: true })
  render(<EmployeeConversationViewer />)
  expect(screen.getByText('对话较长，这里显示最近 500 条消息。')).toBeTruthy()
})
