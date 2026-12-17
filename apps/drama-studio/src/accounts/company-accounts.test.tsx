import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { AuthGate } from './AuthGate'
import { UserEditor } from './UserEditor'
import { $currentUser, canManageUser, clearAuthentication, type StudioUser } from './api'

const manager: StudioUser = { id: 'manager', username: 'company-manager', display_name: '横店经理', profile: 'original-profile', role: 'admin', enabled: true,
  created_at: '2026-10-01', organization_policy: true, organization: 'hangzhou', auth_source: 'company', managed_organizations: ['chongqing'], conversation_organizations: [] }
const json = (data: unknown) => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })

afterEach(() => {
  cleanup(); clearAuthentication(); window.history.replaceState(null, '', '/'); vi.unstubAllGlobals(); vi.restoreAllMocks()
})

test('新凭证优先清理旧身份，首次激活前保持工作区隐藏，激活后只初始化新身份', async () => {
  const calls: string[] = []
  let resolveLogin!: (response: Response) => void
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    calls.push(url)
    if (url === '/studio/auth/options') return json({ company: true, organizations: true })
    if (url === '/studio/auth/company/launch') return new Promise<Response>(resolve => { resolveLogin = resolve })
    if (url === '/studio/auth/company/activate') {
      expect(new Headers(init?.headers).get('X-Studio-CSRF')).toBe('pending-csrf')
      expect(JSON.parse(String(init?.body))).toEqual({ activation_code: 'JB-ISOLATED' })
      return json({ user: { ...manager, activation_required: false }, csrfToken: 'ready-csrf' })
    }
    throw new Error('不应恢复旧员工会话')
  })
  $currentUser.set({ ...manager, id: 'old-employee', auth_source: 'local' })
  window.history.replaceState(null, '', '/#launch=' + 'L'.repeat(43))
  const authenticated = vi.fn()
  render(<AuthGate onAuthenticated={authenticated}><div>受保护工作区</div></AuthGate>)
  expect(screen.queryByText('受保护工作区')).toBeNull()
  expect($currentUser.get()).toBeNull()
  expect(window.location.hash).toBe('')
  await act(async () => { resolveLogin(json({ user: { ...manager, activation_required: true }, csrfToken: 'pending-csrf' })) })
  await screen.findByRole('heading', { name: '开通创作工作区' })
  expect(authenticated).not.toHaveBeenCalled()
  expect(screen.queryByText('受保护工作区')).toBeNull()
  fireEvent.change(screen.getByLabelText('绑定机器 ID'), { target: { value: 'JB-ISOLATED' } })
  fireEvent.click(screen.getByRole('button', { name: '激活并进入' }))
  await screen.findByText('受保护工作区')
  await waitFor(() => expect(authenticated).toHaveBeenCalledTimes(1))
  expect(authenticated.mock.calls[0][0].id).toBe(manager.id)
  expect(calls).not.toContain('/studio/auth/me')
})

test('管理员沿用原创建与角色限制，员工操作不按公司隐藏且无新增范围编辑入口', async () => {
  const saved = vi.fn()
  let payload: unknown
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    expect(url).toBe('/studio/admin/users')
    payload = JSON.parse(String(init?.body))
    return json({ user: { ...manager, id: 'new-branch', auth_source: 'local', organization: 'chongqing', role: 'employee' } })
  })
  render(<UserEditor actor={manager} mode={{ kind: 'create' }} onCancel={() => {}} onSaved={saved} />)
  expect((screen.getByLabelText('所属公司') as HTMLSelectElement).value).toBe('chongqing')
  expect(screen.queryByRole('radio', { name: '管理员' })).toBeNull()
  expect(screen.queryByText('人员管理范围')).toBeNull()
  expect(canManageUser(manager, { ...manager, id: 'hq-employee', role: 'employee' })).toBe(true)
  expect(canManageUser(manager, { ...manager, id: 'branch-employee', organization: 'chongqing', role: 'employee' })).toBe(true)
  expect(canManageUser(manager, { ...manager, id: 'another-admin', organization: 'chongqing', role: 'admin' })).toBe(false)
  fireEvent.change(screen.getByLabelText('账号'), { target: { value: 'branch-new' } })
  fireEvent.change(screen.getByLabelText('姓名 / 备注'), { target: { value: '重庆新员工' } })
  fireEvent.change(screen.getByLabelText('初始密码'), { target: { value: 'fixture-local-password' } })
  fireEvent.click(screen.getByRole('button', { name: '确认创建' }))
  await waitFor(() => expect(saved).toHaveBeenCalledTimes(1))
  expect(payload).toEqual({ username: 'branch-new', display_name: '重庆新员工', password: 'fixture-local-password', role: 'employee', organization: 'chongqing' })
})

test('内网导航至公网 #company_login=switch 时立即清理哈希并在公网同源发起切换账号事务', async () => {
  const calls: Array<{ url: string; body: unknown }> = []
  let startRejected!: (reason: Error) => void
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null })
    if (url === '/studio/auth/options') return json({ company: true, organizations: true })
    if (url === '/studio/auth/company/start') {
      return new Promise<Response>((_, reject) => { startRejected = reject })
    }
    throw new Error('不应请求 /studio/auth/me：' + url)
  })
  window.history.replaceState(null, '', '/#company_login=switch')
  render(<AuthGate><div>受保护工作区</div></AuthGate>)
  expect(window.location.hash).toBe('')
  await waitFor(() => expect(calls.some(c => c.url === '/studio/auth/company/start')).toBe(true))
  expect(calls.find(c => c.url === '/studio/auth/company/start')?.body).toEqual({ switch_account: true })
  expect(calls.some(c => c.url === '/studio/auth/me')).toBe(false)
  await act(async () => { startRejected(new Error('测试中止跳转')) })
})

test('从巨豹工作台 #launch= 再次进入同一账号时保留本地选中记录，切换不同账号或失败时立即全清', async () => {
  const sameUser: StudioUser = { ...manager, id: 'emp-same', profile: 'studio-same123456789012', role: 'employee' }
  const otherUser: StudioUser = { ...manager, id: 'emp-other', profile: 'studio-other12345678901', role: 'employee' }
  const selectedKey = `drama-studio:${sameUser.profile}:selected`
  localStorage.setItem(selectedKey, 'saved-session-1')

  // 1) 同一账号从工作台重新跳转：保留其本人 selected 元数据。
  vi.stubGlobal('fetch', async (url: string) => {
    if (url === '/studio/auth/options') return json({ company: true, organizations: true })
    if (url === '/studio/auth/company/launch') return json({ user: sameUser, csrfToken: 'csrf-same' })
    throw new Error('意外请求：' + url)
  })
  window.history.replaceState(null, '', '/#launch=' + 'S'.repeat(43))
  render(<AuthGate><div>受保护工作区</div></AuthGate>)
  await screen.findByText('受保护工作区')
  expect(localStorage.getItem(selectedKey)).toBe('saved-session-1')
  cleanup()

  // 2) 切换为不同账号进入：前账号元数据必须立刻清扫。
  vi.stubGlobal('fetch', async (url: string) => {
    if (url === '/studio/auth/options') return json({ company: true, organizations: true })
    if (url === '/studio/auth/company/launch') return json({ user: otherUser, csrfToken: 'csrf-other' })
    throw new Error('意外请求：' + url)
  })
  window.history.replaceState(null, '', '/#launch=' + 'O'.repeat(43))
  render(<AuthGate><div>受保护工作区</div></AuthGate>)
  await screen.findByText('受保护工作区')
  expect(localStorage.getItem(selectedKey)).toBeNull()
})
