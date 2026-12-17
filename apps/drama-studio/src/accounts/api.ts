import { atom } from 'nanostores'
import { publicError } from '../../shared/public-errors.mjs'
import { type OrganizationId } from '../../shared/organizations.mjs'
import { authorizeAccountCaches, purgeAccountCaches, suspendAccountCaches } from '../lib/cache-lifecycle'
import { resolveAccountVersion } from '../lib/session-cache'

export interface StudioUser {
  id: string
  username: string
  display_name: string
  role: 'super_admin' | 'admin' | 'employee'
  enabled: boolean
  created_at: string
  profile: string
  /** 可选账号版本标识，用于本地自属缓存与草稿的强隔离校验。 */
  version?: string | number
  activated_at?: string | null
  activation_required?: boolean
  organization_policy?: boolean
  organization?: OrganizationId
  auth_source?: 'local' | 'company'
  managed_organizations?: OrganizationId[]
  conversation_organizations?: OrganizationId[]
  local_login_reason?: 'test' | 'pending_company'
  company_removed_at?: string
  company_sync_disabled?: boolean
}
export const $currentUser = atom<StudioUser | null>(null)
export const $authenticationNotice = atom('')
export const roleLabels: Record<StudioUser['role'], string> = { super_admin: 'root', admin: '管理员', employee: '编剧' }
/** 头像取姓名首字：公司账号的用户名是手机号，只有没填姓名时才退回用户名。 */
export function userInitial(user: Pick<StudioUser, 'display_name' | 'username'> | null | undefined, fallback = '巨'): string {
  return Array.from(user?.display_name?.trim() || user?.username?.trim() || '')[0]?.toUpperCase() || fallback
}
let csrfToken = ''
let sessionRevision = 0
let sessionExpiresAt: number | null = null
let logoutPending = false
const COMPANY_SWITCH_INTENT = 'studio-company-switch'
const PRELOADED_BOOTSTRAP_TTL_MS = 30_000

export interface StudioBootstrapData { profile: string; user?: StudioUser; csrfToken?: string }
interface SessionResponse { user: StudioUser | null; csrfToken?: string; expiresAt?: number; bootstrap?: StudioBootstrapData }
let preloadedBootstrap: { userId: string; revision: number; data: StudioBootstrapData; receivedAt: number } | null = null
export interface UserInput {
  username: string
  display_name: string
  password: string
  role: 'admin' | 'employee'
  organization?: OrganizationId
}
export interface UserPatch { display_name?: string; role?: 'admin' | 'employee'; enabled?: boolean; organization?: OrganizationId; managed_organizations?: OrganizationId[] }

/** 携带 HTTP 状态码的 Studio 请求异常，便于上层精准响应 401/403 撤权语义。 */
export class StudioHttpError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'StudioHttpError'
    this.status = status
  }
}

/** 判断错误是否由 AbortController 主动中止引起。 */
export function isAbortError(reason: unknown): boolean {
  return (reason instanceof Error || (typeof reason === 'object' && reason !== null && 'name' in reason))
    && (reason as { name?: unknown }).name === 'AbortError'
}

export interface StudioRequestOptions {
  signal?: AbortSignal
  headers?: Record<string, string>
  allowNotModified?: boolean
}

export interface StudioResponseMeta<T> {
  status: number
  data: T | null
  etag: string | null
}

export async function studioRequestWithMeta<T>(
  path: string,
  method = 'GET',
  body?: unknown,
  options?: StudioRequestOptions
): Promise<StudioResponseMeta<T>> {
  const revision = sessionRevision
  const headers: Record<string, string> = { Accept: 'application/json', ...(options?.headers ?? {}) }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (method !== 'GET' && csrfToken && path !== '/auth/login') headers['X-Studio-CSRF'] = csrfToken
  let response: Response
  try {
    response = await fetch(`/studio${path}`, {
      method,
      credentials: 'same-origin',
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      ...(options?.signal ? { signal: options.signal } : {})
    })
  } catch (reason) {
    if (options?.signal?.aborted || isAbortError(reason)) throw reason
    throw new Error('暂时无法连接服务，请稍后重试。')
  }
  const etag = response.headers?.get?.('etag') ?? null
  if (response.status === 304 && options?.allowNotModified) {
    if (revision !== sessionRevision) throw new Error('登录状态已变化，请重试。')
    return { status: 304, data: null, etag }
  }
  const data = await response.json().catch(() => null)
  if (revision !== sessionRevision) throw new Error('登录状态已变化，请重试。')
  if (!response.ok) {
    if (response.status === 401 && path !== '/auth/login') expireAuthentication()
    const message = typeof data?.error === 'string' ? data.error : typeof data?.detail === 'string' ? data.detail : null
    const fallback = response.status === 401 ? '登录已失效，请重新登录。' : response.status === 403 ? '没有权限执行此操作。' : '操作暂未完成，请稍后重试。'
    throw new StudioHttpError(response.status, publicError(message, fallback))
  }
  return { status: response.status, data: data as T, etag }
}

export async function studioRequest<T>(
  path: string,
  method = 'GET',
  body?: unknown,
  options?: StudioRequestOptions
): Promise<T> {
  const result = await studioRequestWithMeta<T>(path, method, body, options)
  return result.data as T
}

function setSession(data: SessionResponse) {
  const previous = $currentUser.get()
  const ownerChanged = Boolean(
    previous
    && (
      previous.id !== data.user?.id
      || previous.profile !== data.user?.profile
      || (data.user && resolveAccountVersion(previous) !== resolveAccountVersion(data.user))
    )
  )
  if (ownerChanged) window.dispatchEvent(new Event('studio:auth-clearing'))
  if ($currentUser.get()?.id !== data.user?.id || csrfToken !== (data.csrfToken || '')) sessionRevision += 1
  csrfToken = data.csrfToken || ''
  sessionExpiresAt = data.user && typeof data.expiresAt === 'number' && Number.isFinite(data.expiresAt) ? data.expiresAt : null
  // 严守未激活门禁：仅已激活账号允许暂存 /auth/me 附带的一次性 bootstrap，未激活或登出立即清空。
  preloadedBootstrap = null
  if (data.user && !data.user.activation_required
    && data.bootstrap && typeof data.bootstrap.profile === 'string' && data.bootstrap.profile === data.user.profile) {
    preloadedBootstrap = {
      userId: data.user.id,
      revision: sessionRevision,
      data: data.bootstrap,
      receivedAt: Date.now()
    }
  }
  // 仅服务端鉴权通过且已激活账号可授权本地自属缓存；登出/切号/切 profile/未激活立即同步清空内存并触发 IDB 清空。
  authorizeAccountCaches(data.user)
  if (data.user) $authenticationNotice.set('')
  $currentUser.set(data.user)
  return data.user
}

/** 立即丢弃暂存的首屏 bootstrap（用于登出、失权 401/4401、维护门禁或卸载清理）。 */
export function clearPreloadedBootstrap(): void {
  preloadedBootstrap = null
}

/** 一次性消费首屏 /studio/auth/me 或登录接口附带的 bootstrap；未激活账号、超时、切号或重连均返回 null 回退实时请求。 */
export function consumePreloadedBootstrap(): StudioBootstrapData | null {
  const current = $currentUser.get()
  const cached = preloadedBootstrap
  preloadedBootstrap = null
  if (!cached || !current || current.activation_required) return null
  if (cached.userId !== current.id || cached.revision !== sessionRevision) return null
  if (Date.now() - cached.receivedAt > PRELOADED_BOOTSTRAP_TTL_MS) return null
  return cached.data
}

/** WebSocket 重连后的 bootstrap 会刷新 CSRF，但不会重新登录账号。 */
export function refreshCsrfToken(next: string) {
  if (csrfToken !== next) sessionRevision += 1
  csrfToken = next
}

export async function loadCurrentUser() { return setSession(await studioRequest<SessionResponse>('/auth/me')) }
export async function loginOptions(): Promise<{ company: boolean; organizations: boolean }> {
  const response = await fetch('/studio/auth/options', { credentials: 'same-origin', headers: { Accept: 'application/json' } })
  if (!response.ok) throw new Error('暂时无法读取登录选项。')
  const data = await response.json()
  return { company: data.company === true, organizations: data.organizations === true }
}
function setCompanySwitchIntent() {
  try { sessionStorage.setItem(COMPANY_SWITCH_INTENT, '1') } catch {}
  window.dispatchEvent(new Event('studio:company-switch'))
}
export function consumeCompanySwitchIntent() {
  try {
    const requested = sessionStorage.getItem(COMPANY_SWITCH_INTENT) === '1'
    sessionStorage.removeItem(COMPANY_SWITCH_INTENT)
    return requested
  } catch { return false }
}
export async function startCompanyLogin(switchAccount = false) {
  clearAuthentication()
  const result = await studioRequest<{ url: string }>('/auth/company/start', 'POST', switchAccount ? { switch_account: true } : {})
  window.location.assign(result.url)
}
export async function completeCompanyLogin(ticket: string, state: string) {
  suspendAuthentication()
  try {
    return setSession(await studioRequest<SessionResponse>('/auth/company/complete', 'POST', { ticket, state }))
  } catch (reason) {
    clearAuthentication()
    throw reason
  }
}
export async function launchCompanyLogin(code: string) {
  suspendAuthentication()
  try {
    return setSession(await studioRequest<SessionResponse>('/auth/company/launch', 'POST', { code }))
  } catch (reason) {
    clearAuthentication()
    throw reason
  }
}
export async function activateCompanyAccount(activation_code: string) {
  return setSession(await studioRequest<SessionResponse>('/auth/company/activate', 'POST', { activation_code }))
}
export async function login(username: string, password: string, activationCode = '') {
  sessionRevision += 1
  return setSession(await studioRequest<SessionResponse>('/auth/login', 'POST', { username, password, ...(activationCode.trim() ? { activation_code: activationCode.trim() } : {}) }))
}

export interface ActivationCode {
  id: string
  code?: string | null
  suffix: string
  created_at: string
  status: 'unused' | 'used'
  used_at: string | null
  used_by: string | null
  used_by_name?: string | null
}
export async function listActivationCodes() { return (await studioRequest<{ codes: ActivationCode[] }>('/admin/activation-codes')).codes }
export async function generateActivationCode() { return studioRequest<{ code: string; activation_code: ActivationCode }>('/admin/activation-codes', 'POST', {}) }
export async function deleteActivationCode(id: string) { return studioRequest<{ ok: true; deleted: string }>(`/admin/activation-codes/${encodeURIComponent(id)}`, 'DELETE', {}) }
/** 公司工作台换票期间暂挂旧登录态与内存授权，待新身份确认后再决定保留同账号本地缓存还是全量清扫。 */
export function suspendAuthentication() {
  $authenticationNotice.set('')
  sessionRevision += 1
  csrfToken = ''
  sessionExpiresAt = null
  preloadedBootstrap = null
  suspendAccountCaches()
  $currentUser.set(null)
}
export function clearAuthentication(notice = '') {
  $authenticationNotice.set(notice)
  sessionRevision += 1
  setSession({ user: null })
}
export function expireAuthentication() {
  if (!$currentUser.get()) { clearPreloadedBootstrap(); void purgeAccountCaches(); return }
  if (logoutPending) { clearAuthentication(); return }
  const notice = $authenticationNotice.get() || (sessionExpiresAt !== null && Date.now() >= sessionExpiresAt
    ? '你长时间未登录，请重新登录。' : '登录已失效，请重新登录。')
  clearAuthentication(notice)
}
export async function logout({ switchCompany = false }: { switchCompany?: boolean } = {}) {
  sessionRevision += 1
  logoutPending = true
  try {
    await studioRequest('/auth/logout', 'POST', {})
    if (switchCompany) setCompanySwitchIntent()
    clearAuthentication()
  } finally { logoutPending = false }
}
export interface CompanyEmployee {
  employee_id: string
  name: string
  account: string
  department_name: string | null
  position_name: string | null
  department_organizations: OrganizationId[]
  username_conflict: boolean
}
export async function listCompanyEmployees() {
  return studioRequest<{ available: boolean; changed?: boolean; employees: CompanyEmployee[] }>('/admin/company-employees')
}
export async function assignCompanyEmployee(employee_id: string, organization: 'hangzhou' | 'chongqing') {
  return (await studioRequest<{ user: StudioUser }>('/admin/company-employees', 'POST', { employee_id, organization })).user
}
export async function listUsers() { return (await studioRequest<{ users: StudioUser[] }>('/admin/users')).users }
export async function createUser(input: UserInput) { return (await studioRequest<{ user: StudioUser }>('/admin/users', 'POST', input)).user }
export async function updateUser(id: string, patch: UserPatch) {
  const { user } = await studioRequest<{ user: StudioUser }>(`/admin/users/${encodeURIComponent(id)}`, 'PATCH', patch)
  if (user.id === $currentUser.get()?.id) {
    authorizeAccountCaches(user)
    $currentUser.set(user)
  }
  return user
}
export async function deleteUser(id: string) {
  return studioRequest<{ ok: true; deleted: string }>(`/admin/users/${encodeURIComponent(id)}`, 'DELETE', {})
}
export async function resetPassword(id: string, password: string) { await studioRequest(`/admin/users/${encodeURIComponent(id)}/password`, 'POST', { password }) }
export async function updateAccount(display_name: string) {
  const { user } = await studioRequest<{ user: StudioUser }>('/account', 'PATCH', { display_name })
  authorizeAccountCaches(user)
  $currentUser.set(user)
  return user
}
export async function changePassword(current_password: string, password: string) {
  await studioRequest('/account/password', 'POST', { current_password, password })
  clearAuthentication()
}

export function canManageUser(actor: StudioUser, subject: StudioUser) {
  return subject.role !== 'super_admin' && subject.id !== actor.id && (actor.role === 'super_admin' || (actor.role === 'admin' && subject.role === 'employee'))
}

export interface ModelEndpointInput {
  id?: string
  name: string
  base_url: string
  model: string
  models: string[]
  api_mode: 'chat_completions' | 'codex_responses'
  api_key?: string
  image_model?: string
  image_models?: string[]
}
export interface ModelEndpoint extends Omit<ModelEndpointInput, 'api_key'> { id: string; has_api_key: boolean; is_current?: boolean; enabled?: boolean }
export async function listModelEndpoints() { return (await studioRequest<{ endpoints: ModelEndpoint[] }>('/admin/models')).endpoints }
export async function saveModelEndpoint(input: ModelEndpointInput) { return studioRequest<{ ok: boolean; endpoints: ModelEndpoint[]; message: string }>('/admin/models', 'POST', input) }
export async function validateModelEndpoint(input: ModelEndpointInput) { return studioRequest<{ ok: boolean; models: string[]; message: string }>('/admin/models/validate', 'POST', input) }
export async function setModelEndpointEnabled(id: string, enabled: boolean) { return studioRequest<{ ok: boolean; endpoints: ModelEndpoint[]; message: string }>('/admin/models/enabled', 'POST', { id, enabled }) }

export interface ModelDisplayName { id: string; kind: 'text' | 'image'; provider: string; model: string; display_name: string; visible: boolean }
export interface ModelTarget { provider: string; provider_name: string; models: string[]; image_models: string[] }
export interface ModelBranding { models: ModelDisplayName[]; targets: ModelTarget[]; disabled_targets?: Pick<ModelTarget, 'provider' | 'provider_name'>[] }
export async function listModelDisplayNames() { return studioRequest<ModelBranding>('/admin/model-names') }
export async function saveModelDisplayNames(models: ModelDisplayName[]) { return studioRequest<ModelBranding>('/admin/model-names', 'POST', { models }) }
