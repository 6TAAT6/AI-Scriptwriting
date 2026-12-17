import { createHash, timingSafeEqual } from 'node:crypto'
import { forwardBody } from './response-forwarding.mjs'
import path from 'node:path'
import { AccountStore, SESSION_TTL, StudioError, fail } from './accounts.mjs'
import { StudioBackend } from './backend.mjs'
import { profileProvisioner } from './provision.mjs'
import { createSocketBridge } from './socket.mjs'
import { createSidebarService } from './sidebar.mjs'
import { isEmployee } from './file-handles.mjs'
import { createModelSettingsService } from './model-settings.mjs'
import { createEmployeeAccess } from './employee-access.mjs'
import { rm } from 'node:fs/promises'
import { createOriginPolicy } from './origin-policy.mjs'
import { sessionDocuments } from './session-documents.mjs'
import { creativeMemory, editCreativeMemory } from './creative-memory.mjs'
import { ModelDisplayNames, createModelDisplayNamesService } from './model-display-names.mjs'
import { createMaintenance } from './maintenance.mjs'
import { CompanySso } from './company-sso.mjs'
import { handleCompanyEmployees, startCompanySync } from './company-employees.mjs'
import { sendJson } from './http-compression.mjs'
import { parseTrustedProxyPeers, loadTrustedProxyPeers, createLoginRateLimiter } from './login-ip.mjs'

// 登录 Cookie 名按部署配置区分：同一台机器上的几套环境端口不同，但浏览器按主机共用 Cookie，名字相同会互相顶掉登录。
const DEFAULT_COOKIE = 'drama_studio_refactor_session'
function readCookie(req, name) {
  const cookies = (req.headers.cookie || '').split(';').map(value => value.trim())
  const value = cookies.find(value => value.startsWith(name + '='))?.slice(name.length + 1) || ''
  return /^[A-Za-z0-9_-]{43}$/.test(value) ? value : ''
}
function json(res, status, data, req, options) {
  return sendJson(req, res, status, data, options)
}
async function bodyJson(req) {
  if (!String(req.headers['content-type'] || '').startsWith('application/json')) fail(400, '请求应使用 JSON 格式。')
  let size = 0, chunks = []
  for await (const chunk of req) { size += chunk.length; if (size > 64 * 1024) fail(413, '请求内容过大。'); chunks.push(chunk) }
  let data
  try { data = JSON.parse(Buffer.concat(chunks).toString()) } catch { fail(400, '请求内容不是有效 JSON。') }
  if (!data || typeof data !== 'object' || Array.isArray(data)) fail(400, '请求内容应为对象。')
  return data
}
function keys(body, fields) { if (Object.keys(body).some(key => !fields.includes(key))) fail(400, '请求包含不支持的字段。') }
function writeCookie(name, res, secure, token, expires = SESSION_TTL / 1000) {
  res.setHeader('Set-Cookie', `${name}=${token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=${expires}${secure ? '; Secure' : ''}`)
}

/** 账号边缘服务：浏览器始终使用账号 Cookie，后端万能凭证只留在此进程。 */
export async function createStudioEdge({ backend, dataDir, repoRoot, hermesHome = path.join(repoRoot, '.hermes'), provisionProfile, backendToken, workerPool, publicOrigin, allowedOrigins, cookieName, identity = {}, companySso, trustedProxyPeers }) {
  const COOKIE = cookieName || DEFAULT_COOKIE
  if (!/^[A-Za-z0-9_]{1,80}$/.test(COOKIE)) throw new Error('登录 Cookie 名称无效。')
  const cookieToken = req => readCookie(req, COOKIE)
  const setCookie = (...args) => writeCookie(COOKIE, ...args)
  const { sameOrigin, cookieSecure } = createOriginPolicy(publicOrigin, allowedOrigins)
  const provision = provisionProfile ?? workerPool?.provision ?? profileProvisioner(repoRoot, hermesHome)
  const removeProfile = async profile => {
    await workerPool?.revoke?.(profile)
    await Promise.all([
      rm(path.join(hermesHome, 'profiles', profile), { recursive: true, force: true }),
      rm(path.join(hermesHome, 'studio-workers', profile), { recursive: true, force: true })
    ])
  }
  const company = companySso ?? (identity.company ? new CompanySso(identity.company) : null)
  if (company && identity.enabled !== true) throw new Error('公司登录需要启用组织身份配置。')
  if (company && (!publicOrigin || new URL(company.callback).origin !== new URL(publicOrigin).origin)) throw new Error('公司回调必须与工作区公开入口同源。')
  const store = await AccountStore.open(dataDir, provision, removeProfile, { organizations: identity.enabled === true, company })
  const maintenance = await createMaintenance({ dataDir, store })
  const companySync = store.organizations && company ? startCompanySync({ store, company }) : null
  const service = new StudioBackend({ backend, repoRoot, hermesHome, backendToken, workerPool })
  const sidebar = await createSidebarService({ dataDir, store, service })
  const employeeAccess = await createEmployeeAccess(dataDir, store, service)
  const modelSettings = createModelSettingsService({ service, store, workerPool, endpointImpact: (id, patch) => modelNames.changeImpact(id, patch),
    configLock: fn => modelNames.exclusive(fn), onChanged: () => { modelNames.invalidateTargets(); socket.modelsChanged() } })
  const modelNames = await ModelDisplayNames.open(dataDir, () => modelSettings.managedEndpoints())
  service.modelNames = modelNames
  const displayNames = createModelDisplayNamesService({ modelNames, store, onChanged: () => { modelNames.invalidateTargets(); socket.modelsChanged() } })
  const explicitTrustedPeers = trustedProxyPeers ?? identity?.trustedProxyPeers
  const trustedPeers = explicitTrustedPeers !== undefined
    ? parseTrustedProxyPeers(explicitTrustedPeers)
    : await loadTrustedProxyPeers(process.env.JUBAO_OPS_SNAPSHOT, error => {
        console.error('登录可信代理配置未加载：' + error.name)
      })
  const loginRateLimiter = createLoginRateLimiter({
    trustedPeers,
    onExceeded: () => fail(429, '登录尝试过于频繁，请一分钟后重试。')
  })
  const installed = new Set()
  const authenticateRequest = async (req, required = true, { activation = false } = {}) => {
    const token = cookieToken(req), auth = store.authenticate(token, { activation })
    if (!auth && required) fail(401, '请先登录巨豹智能体。')
    return auth ? store.verifyActor({ ...auth, token }, { activation }) : null
  }
  const socket = createSocketBridge({ backend: service, store, authenticateRequest, sameOrigin, maintenance, workerPool })
  workerPool?.setLifecycleHooks?.({
    isProfileBusy: profile => socket.hasActiveProfile(profile) || service.hasConfirmedBusyTurnForProfile(profile),
    snapshotUnknownStates: profile => service.snapshotUnknownStatesForProfile(profile),
    resolveUnknownStates: (profile, snap) => service.reconcileIdleUnknownStatesForProfile(profile, snap),
    onWorkerExit: profile => service.releaseProfileRuntimes(profile)
  })
  // 可选的外部运维采集器；加载失败不会阻断业务服务。
  if (process.env.JUBAO_STUDIO_OBSERVER) {
    try {
      const { attach } = await import(process.env.JUBAO_STUDIO_OBSERVER)
      attach({ store, backend: service, socket })
    } catch (error) { console.error('运维采集器未加载：' + error.name) }
  }
  const workerRevocations = new Set()
  const revokeWorker = userId => {
    const user = userId && store.user(userId)
    if (!user || !workerPool?.revoke) return
    // 账号权限撤销同时停止后台工作；单个浏览器退出仅关闭它自己的连接。
    const cleanup = workerPool.revoke(user.profile)
    workerRevocations.add(cleanup)
    void cleanup.then(() => workerRevocations.delete(cleanup), () => {
      workerRevocations.delete(cleanup)
      console.error('账号工作进程撤销未完成，请检查本机服务。')
    })
  }
  store.revoked.add(revokeWorker)
  store.onCompanyInvalidated = revokeWorker
  const csrf = (req, auth) => {
    const supplied = req.headers['x-studio-csrf']
    if (typeof supplied !== 'string' || supplied.length !== auth.csrfToken.length || !timingSafeEqual(Buffer.from(supplied), Buffer.from(auth.csrfToken))) fail(403, '页面验证已过期，请刷新后重试。')
  }
  async function studio(req, res, url) {
    if (url.pathname === '/studio/maintenance' && req.method === 'GET') { await json(res, 200, maintenance.snapshot(), req); return }
    const prewarmEmployeeWorker = user => {
      if (user && !user.activation_required && isEmployee(user) && typeof workerPool?.get === 'function') {
        void workerPool.get(user).catch(() => {})
      }
    }
    const buildBootstrap = (targetUser, csrfToken) => ({
      profile: targetUser.profile,
      user: targetUser,
      csrfToken,
    })
    const sessionResponse = result => {
      const canBootstrap = Boolean(result.user && !result.activation_required && result.user.activation_required !== true)
      if (canBootstrap) prewarmEmployeeWorker(result.user)
      setCookie(res, cookieSecure(req), result.token, Math.max(0, Math.floor((result.expiresAt - Date.now()) / 1000)))
      return json(
        res,
        200,
        {
          user: result.user,
          csrfToken: result.csrfToken,
          expiresAt: result.expiresAt,
          ...(canBootstrap ? { bootstrap: buildBootstrap(result.user, result.csrfToken) } : {}),
        },
        req
      )
    }
    if (url.pathname === '/studio/auth/options' && req.method === 'GET') {
      await json(res, 200, { company: Boolean(company), organizations: store.organizations }, req); return
    }
    if (url.pathname === '/studio/auth/logout' && req.method === 'POST') {
      const token = cookieToken(req), auth = store.authenticate(token, { activation: true })
      if (!auth) fail(401, '登录已失效，请重新登录。')
      csrf(req, auth); keys(await bodyJson(req), [])
      await store.logout(token); setCookie(res, cookieSecure(req), '', 0); await json(res, 200, { ok: true }, req); return
    }
    if (['/studio/auth/company/start', '/studio/auth/company/complete', '/studio/auth/company/launch'].includes(url.pathname) && req.method === 'POST') {
      maintenance.assertLogin()
      loginRateLimiter.checkIp(req)
      if (!company) fail(503, '公司登录尚未配置，请联系管理员。')
      const oldToken = cookieToken(req)
      if (oldToken) await store.logout(oldToken)
      setCookie(res, cookieSecure(req), '', 0)
      const body = await bodyJson(req)
      if (url.pathname.endsWith('/start')) {
        keys(body, ['switch_account'])
        if ('switch_account' in body && typeof body.switch_account !== 'boolean') fail(400, '切换账号参数不正确。')
        const callbackOrigin = new URL(company.callback).origin
        if (req.headers.origin && req.headers.origin !== callbackOrigin) {
          res.setHeader('Set-Cookie', `${COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0${cookieSecure(req) ? '; Secure' : ''}`)
          await json(res, 200, { url: `${callbackOrigin}/#company_login=${body.switch_account === true ? 'switch' : '1'}` }, req); return
        }
        const result = company.begin({ switchAccount: body.switch_account === true })
        res.setHeader('Set-Cookie', [`${COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0${cookieSecure(req) ? '; Secure' : ''}`, `${COOKIE}_company=${result.transaction}; Path=/studio/auth/company/; HttpOnly; SameSite=Lax; Max-Age=120${cookieSecure(req) ? '; Secure' : ''}`])
        await json(res, 200, { url: result.url }, req); return
      }
      let result
      if (url.pathname.endsWith('/launch')) { keys(body, ['code']); result = await company.launch(body.code) }
      else { keys(body, ['ticket', 'state']); result = await company.complete(readCookie(req, COOKIE + '_company'), body.ticket, body.state) }
      maintenance.assertLogin()
      // 公司后台刚新建的员工：先同步一次目录，按部门定归属建号，再完成首次登录。
      if (companySync && !store.hasCompanyEmployee(result.employee.id)) await companySync.run()
      const session = await store.companyLogin(result)
      try { maintenance.assertLogin() }
      catch (error) { await store.logout(session.token); throw error }
      await sessionResponse(session); return
    }
    if (url.pathname === '/studio/auth/login' && req.method === 'POST') {
      maintenance.assertLogin()
      const { ip: clientIp } = loginRateLimiter.checkIp(req)
      const body = await bodyJson(req); keys(body, ['username', 'password', 'activation_code'])
      loginRateLimiter.checkAccount(clientIp, body.username)
      const result = await store.login(body.username, body.password, body.activation_code, { peer_ip: req.socket.remoteAddress, forwarded_ip: req.headers['x-real-ip'], response: res })
      try { maintenance.assertLogin() }
      catch (error) { await store.logout(result.token); throw error }
      const oldToken = cookieToken(req)
      if (oldToken) await store.logout(oldToken)
      prewarmEmployeeWorker(result.user)
      setCookie(res, cookieSecure(req), result.token)
      const canBootstrap = Boolean(result.user && result.user.activation_required !== true)
      await json(
        res,
        200,
        {
          user: result.user,
          csrfToken: result.csrfToken,
          expiresAt: result.expiresAt,
          ...(canBootstrap ? { bootstrap: buildBootstrap(result.user, result.csrfToken) } : {}),
        },
        req
      )
      return
    }
    const activation = ['/studio/auth/me', '/studio/auth/company/activate'].includes(url.pathname)
    let auth
    let body
    if (['GET', 'HEAD'].includes(req.method)) {
      auth = await authenticateRequest(req, url.pathname !== '/studio/auth/me' || req.method !== 'GET', { activation })
      if (url.pathname === '/studio/auth/me' && req.method === 'GET') {
        // 已激活账号随 /auth/me 一并返回 bootstrap 省去首屏串行往返；未激活账号严禁返回 bootstrap 或预热容器。
        const canBootstrap = Boolean(auth && !auth.activationPending && auth.user?.activation_required !== true)
        if (canBootstrap) prewarmEmployeeWorker(auth.user)
        await json(
          res,
          200,
          auth
            ? {
                user: auth.user,
                csrfToken: auth.csrfToken,
                expiresAt: auth.expires,
                ...(canBootstrap ? { bootstrap: buildBootstrap(auth.user, auth.csrfToken) } : {}),
              }
            : { user: null },
          req
        )
        return
      }
    } else {
      // 非 GET 请求先以本地会话与 CSRF 拦截无凭证/跨站请求，读完 <=64KB 请求体后再执行 1 次完整外部核验，
      // 消除读 body 前后紧邻两次 /sso/session 外调且保持核验时机更晚、更严。
      const token = cookieToken(req)
      const localAuth = store.authenticate(token, { activation })
      if (!localAuth) fail(401, '请先登录巨豹智能体。')
      csrf(req, localAuth)
      body = await bodyJson(req)
      auth = await authenticateRequest(req, true, { activation })
      csrf(req, auth)
    }
    if (url.pathname === '/studio/auth/company/activate' && req.method === 'POST') {
      maintenance.assertLogin()
      keys(body, ['activation_code'])
      const result = await store.activateCompany(auth, body.activation_code)
      try { maintenance.assertLogin() }
      catch (error) { await store.logout(result.token); throw error }
      await sessionResponse(result); return
    }
    const user = auth.user
    if (await sidebar.handle(req, res, url, auth, body)) return
    if (await employeeAccess.handle(req, res, url, auth, body, service)) return
    if (await modelSettings.handle(req, res, url, auth, body)) return
    if (await displayNames.handle(req, res, url, auth, body)) return
    if (url.pathname === '/studio/session-documents' && req.method === 'POST') {
      const result = await sessionDocuments(service, user, body, () => store.requireActor(auth), {
        ifNoneMatch: req.headers['if-none-match']
      })
      const { etag, notModified, ...payload } = result
      if (notModified) {
        // 条件 304 必须在实时 verifyActor 通过后才能返回，杜绝撤权后泄露状态。
        await store.verifyActor(auth)
        res.statusCode = 304
        if (etag) res.setHeader('ETag', etag)
        res.end()
        return
      }
      await json(res, 200, payload, req, {
        etag,
        beforeCommit: async () => { await store.verifyActor(auth) }
      })
      return
    }
    if (url.pathname === '/studio/creative-memory' && req.method === 'POST') {
      await json(res, 200, await creativeMemory(service, user, body, () => store.requireActor(auth)), req); return
    }
    if (url.pathname === '/studio/creative-memory/edit' && req.method === 'POST') {
      await json(res, 200, await editCreativeMemory(service, user, body, () => store.requireActor(auth)), req); return
    }
    if (url.pathname === '/studio/bootstrap' && req.method === 'GET') {
      prewarmEmployeeWorker(user)
      await json(res, 200, buildBootstrap(user, auth.csrfToken), req); return
    }
    if (url.pathname === '/studio/sessions' && req.method === 'GET') {
      // 员工容器尚未就绪（休眠或冷启动中）时，直接经主控后端只读快照返回本人会话列表，避免首屏侧栏死等容器启动；
      // 容器已在线或超管账号直接交由低延迟 WS session.list 处理，不重复查库。
      for (const key of url.searchParams.keys()) {
        if (!['limit', 'offset'].includes(key)) fail(400, '对话列表查询参数不支持。')
      }
      const rawLimit = url.searchParams.get('limit')
      const rawOffset = url.searchParams.get('offset')
      if (rawLimit !== null && !/^[1-9][0-9]{0,3}$/.test(rawLimit)) fail(400, '分页大小格式不正确。')
      if (rawOffset !== null && !/^(?:0|[1-9][0-9]{0,6})$/.test(rawOffset)) fail(400, '分页偏移格式不正确。')
      const pageLimit = Math.min(Math.max(Number(rawLimit) || 100, 1), 100)
      const pageOffset = Math.max(Number(rawOffset) || 0, 0)
      const pool = workerPool ?? service.workerPool
      if (!isEmployee(user) || !pool || !(pool.workers instanceof Map) || typeof service.fetchCore !== 'function') {
        await json(res, 200, { sessions: [], fallback: true }, req); return
      }
      const reapingTask = pool.reaping?.get?.(user.profile)
      if (reapingTask) await reapingTask.catch(() => {})
      if (pool.workers.has(user.profile)) {
        await json(res, 200, { sessions: [], fallback: true }, req); return
      }
      let payload = { sessions: [], fallback: true }
      try {
        const response = await service.fetchCore('/api/studio/worker-sessions', {
          worker_profile: user.profile,
          limit: pageLimit,
          offset: pageOffset,
          include_hidden: '1',
          include_archived: '0'
        })
        if (response.ok) {
          const data = await response.json()
          const rows = Array.isArray(data?.sessions) ? data.sessions : []
          payload = {
            sessions: rows.map(row => ({
              id: row.id,
              ...(row.resolved_id ? { resolved_id: row.resolved_id } : {}),
              title: row.title || '',
              preview: row.preview || '',
              started_at: row.started_at || 0,
              message_count: row.message_count || 0,
              source: row.source || ''
            })),
            source: 'offline',
            fallback: false
          }
        }
      } catch {
        // 只读预读失败时静默交回 WS session.list，绝不阻断首屏。
      }
      await json(res, 200, payload, req, {
        beforeCommit: async () => { await store.verifyActor(auth) }
      })
      return
    }
    if (url.pathname === '/studio/account' && req.method === 'PATCH') {
      keys(body, ['display_name'])
      await json(res, 200, { user: await store.renameSelf(auth, body) }, req); return
    }
    if (url.pathname === '/studio/account/password' && req.method === 'POST') {
      keys(body, ['current_password', 'password'])
      if (typeof body.current_password !== 'string') fail(400, '请输入当前密码。')
      await store.setPassword(auth, user.id, body.password, body.current_password)
      setCookie(res, cookieSecure(req), '', 0); await json(res, 200, { ok: true }, req); return
    }
    if (url.pathname === '/studio/admin/activation-codes') {
      if (user.role !== 'super_admin') fail(403, '只有超级管理员可以管理激活码。')
      if (req.method === 'GET') { await json(res, 200, { codes: store.listActivationCodes(auth) }, req); return }
      if (req.method === 'POST') {
        keys(body, [])
        await json(res, 201, await store.generateActivationCode(auth), req); return
      }
    }
    const activationCode = url.pathname.match(/^\/studio\/admin\/activation-codes\/([a-f0-9-]{36})$/)
    if (activationCode && req.method === 'DELETE') {
      keys(body, [])
      await json(res, 200, await store.deleteActivationCode(auth, activationCode[1]), req); return
    }
    if (url.pathname.startsWith('/studio/admin/company-employees')) store.clearFreshVerification(auth)
    const companyEmployees = await handleCompanyEmployees({ req, url, user, auth, body, store, company })
    if (companyEmployees) { await json(res, companyEmployees.status, companyEmployees.data, req); return }
    if (url.pathname === '/studio/admin/users') {
      if (!['admin', 'super_admin'].includes(user.role)) fail(403, '此操作需要管理员权限。')
      if (req.method === 'GET') { await json(res, 200, { users: store.listUsers(auth) }, req); return }
      if (req.method === 'POST') {
        keys(body, ['username', 'display_name', 'password', 'role', ...(store.organizations ? ['organization'] : [])])
        await json(res, 201, { user: await store.create(auth, body) }, req); return
      }
    }
    const match = url.pathname.match(/^\/studio\/admin\/users\/([a-f0-9-]{36})(\/password)?$/)
    if (match && req.method === 'DELETE' && !match[2]) {
      keys(body, [])
      const result = await store.delete(auth, match[1])
      await employeeAccess.removeUser(match[1])
      await json(res, 200, result, req); return
    }
    if (match && req.method === 'PATCH' && !match[2]) {
      keys(body, ['display_name', 'role', 'enabled', ...(store.organizations ? ['organization', 'managed_organizations'] : [])])
      await json(res, 200, { user: await store.update(auth, match[1], body) }, req); return
    }
    if (match && req.method === 'POST' && match[2]) {
      keys(body, ['password'])
      await store.setPassword(auth, match[1], body.password); await json(res, 200, { ok: true }, req); return
    }
    fail(404, '此功能不存在。')
  }
  async function api(req, res, url) {
    const auth = await authenticateRequest(req), { user } = auth
    let fileSourceId
    const authorizeRead = async () => {
      const verified = await store.verifyActor(auth)
      if (fileSourceId && !employeeAccess.canView(verified, fileSourceId)) fail(403, '已停止查看该员工的资料。')
    }
    service.requireEmployeeChannel(user)
    if (req.method !== 'GET') fail(403, '此接口不支持直接修改。')
    service.profile(user, url.searchParams.get('profile'))
    let response
    let pageLimit = 500
    let pageOffset = 0
    let sinceRowId
    let crossProfileDownload = false
    const sessionPath = url.pathname.match(/^\/api\/sessions\/([^/]+)\/messages$/)
    if (sessionPath) {
      await service.ensureSession(user, decodeURIComponent(sessionPath[1]))
      pageLimit = Math.min(Math.max(Number(url.searchParams.get('limit')) || 500, 1), 500)
      pageOffset = Math.max(Number(url.searchParams.get('offset')) || 0, 0)
      const rawSinceRowId = url.searchParams.get('since_row_id')
      if (rawSinceRowId !== null && rawSinceRowId !== '') {
        if (!/^(?:0|[1-9][0-9]{0,18})$/.test(rawSinceRowId)) fail(400, '消息游标格式不正确。')
        sinceRowId = Number(rawSinceRowId)
      }
      response = await service.fetch(url.pathname, user, {
        limit: pageLimit,
        offset: pageOffset,
        order: 'latest',
        inline_images: false,
        ...(sinceRowId !== undefined ? { since_row_id: sinceRowId } : {})
      })
    } else if (['/api/fs/read-text', '/api/fs/download'].includes(url.pathname)) {
      const requested = url.searchParams.get('path')
      const handleRequest = Boolean(requested?.startsWith('/assets-data/'))
      let fileUser = user, candidate
      if (isEmployee(user) || handleRequest) {
        const entry = await service.files.resolveEntry(user, requested)
        candidate = entry.path; fileUser = entry.sourceUser
      } else candidate = await service.file(user, requested)
      const crossProfileHandle = handleRequest && fileUser.profile !== user.profile
      crossProfileDownload = crossProfileHandle
      if (crossProfileHandle) { fileSourceId = fileUser.id; await authorizeRead(); fileUser = employeeAccess.employee(fileSourceId) }
      const sessionId = url.searchParams.get('session_id')
      const freshSession = sessionId && service.ownsFreshSession(user, sessionId)
      if (sessionId && !freshSession && !crossProfileHandle) await service.session(user, sessionId)
      const forwardHeaders = {}
      if (url.pathname === '/api/fs/download') {
        if (typeof req.headers.range === 'string' && req.headers.range.length <= 256) {
          forwardHeaders.Range = req.headers.range
        }
        if (typeof req.headers['if-none-match'] === 'string' && req.headers['if-none-match'].length <= 512) {
          forwardHeaders['If-None-Match'] = req.headers['if-none-match']
        }
      }
      // 空会话尚未写入 Hermes 数据库；已由本进程确认归属的会话使用校验后的绝对文件路径。
      response = await service.fetch(
        url.pathname,
        fileUser,
        { path: candidate, session_id: crossProfileHandle || freshSession ? undefined : sessionId },
        { headers: forwardHeaders }
      )
    } else fail(403, '工作区不支持此接口。')
    if (!response.ok && !(url.pathname === '/api/fs/download' && response.status === 304)) {
      fail(response.status >= 500 ? 503 : response.status, '暂时无法读取这项资料。')
    }
    if (sessionPath) {
      const data = await response.json()
      const rawMessages = Array.isArray(data.messages) ? data.messages : []
      const hasMore = typeof data.pagination?.has_more === 'boolean'
        ? data.pagination.has_more
        : rawMessages.length >= pageLimit
      const messages = isEmployee(user) ? await service.presentation.messages(user, rawMessages) : await service.presentation.nativeMessages(user, rawMessages)
      let latestRowId
      if (Number.isSafeInteger(data.latest_row_id) && data.latest_row_id >= 0) {
        latestRowId = data.latest_row_id
      } else {
        for (const row of rawMessages) {
          const candidateId = Number(row?.row_id ?? row?.id)
          if (Number.isSafeInteger(candidateId) && candidateId >= 0 && (latestRowId === undefined || candidateId > latestRowId)) {
            latestRowId = candidateId
          }
        }
        if (latestRowId === undefined && sinceRowId !== undefined) latestRowId = sinceRowId
      }
      const pagination = {
        limit: pageLimit,
        offset: pageOffset,
        order: 'latest',
        returned: messages.length,
        has_more: hasMore,
        next_offset: hasMore ? pageOffset + pageLimit : null
      }
      const dataVersion = (Number.isSafeInteger(data.data_version) && data.data_version >= 0)
        || (typeof data.data_version === 'string' && data.data_version.length > 0 && data.data_version.length <= 128)
        ? data.data_version
        : undefined
      const upstreamEtag = response.headers.get('etag') || undefined
      const watermarkVersion = dataVersion ?? upstreamEtag
      const decodedSessionId = decodeURIComponent(sessionPath[1])
      const basePayload = isEmployee(user)
        ? { session_id: decodedSessionId, messages, pagination }
        : { ...data, messages, pagination }
      const payload = {
        ...basePayload,
        ...(latestRowId !== undefined ? { latest_row_id: latestRowId } : {}),
        ...(dataVersion !== undefined ? { data_version: dataVersion } : {}),
        ...(sinceRowId !== undefined ? { since_row_id: sinceRowId } : {})
      }
      // 当位于最新页且后端提供了可靠水位版本（data_version 或上游 ETag）且本次已覆盖到会话末尾时，
      // 使用统一状态水位 ETag，使“首次全量加载 -> 后续携带 since_row_id 增量校验（无新消息）”共享同一 ETag 直接命中 304；
      // 任意新消息、撤回/重生成（data_version 变更）或品牌模型映射变更都会立即失效 ETag 返回 200。
      const brandSignature = Array.isArray(service.modelNames?.models)
        ? service.modelNames.models.map(item => `${item.id}:${item.model}:${item.display_name}:${item.visible ? 1 : 0}`).join('|')
        : ''
      const canWatermarkEtag = pageOffset === 0
        && latestRowId !== undefined
        && watermarkVersion !== undefined
        && (sinceRowId === undefined || !hasMore)
      const etagSource = canWatermarkEtag
        ? JSON.stringify([user.profile, decodedSessionId, watermarkVersion, latestRowId, pageLimit, isEmployee(user), brandSignature])
        : JSON.stringify(payload)
      const etag = `W/"msg-${createHash('sha256').update(etagSource).digest('hex').slice(0, 24)}"`
      await json(res, 200, payload, req, {
        etag,
        // 携带 since_row_id 且本次确实存在新增消息时显式禁 304，杜绝客户端落后却因异常 If-None-Match 漏收新消息。
        supportNotModified: !(sinceRowId !== undefined && rawMessages.length > 0),
        beforeCommit: async () => { await authenticateRequest(req) }
      })
      return
    }
    if (isEmployee(user) && url.pathname === '/api/fs/read-text') {
      const data = await response.json()
      await json(res, 200, { path: url.searchParams.get('path'), text: data.binary ? '' : typeof data.text === 'string' ? data.text : '', binary: Boolean(data.binary), truncated: Boolean(data.truncated) }, req, {
        beforeCommit: authorizeRead
      })
      return
    }
    await authorizeRead()
    if (url.pathname === '/api/fs/download' && !crossProfileDownload && response.headers.has('etag')) {
      // 本人自属文件允许浏览器携带 If-None-Match 做每次实时鉴权后的条件 304 复用；跨账号查看他人资料仍严格 no-store。
      res.setHeader('Cache-Control', 'private, no-cache')
    }
    res.statusCode = response.status
    for (const header of ['content-type', 'content-disposition', 'content-length', 'etag', 'last-modified', 'accept-ranges', 'content-range']) {
      if (response.headers.has(header)) res.setHeader(header, response.headers.get(header))
    }
    if (response.status === 304) {
      await response.body?.cancel()
      res.end()
      return
    }
    if (response.body) await forwardBody(response.body, res)
    else res.end()
  }
  const middleware = (req, res, next) => {
    let url
    try { url = new URL(req.url, 'http://localhost') } catch {
      void json(res, 400, { error: '地址格式不正确。' }, req).catch(() => { if (!res.destroyed) res.destroy() })
      return
    }
    const routed = url.pathname.startsWith('/studio/') || url.pathname.startsWith('/api/')
    if (routed) res.setHeader('Cache-Control', 'no-store')
    res.setHeader('X-Content-Type-Options', 'nosniff')
    res.setHeader('X-Frame-Options', 'DENY')
    res.setHeader('Referrer-Policy', 'no-referrer')
    Promise.resolve().then(async () => {
      sameOrigin(req, !['GET', 'HEAD'].includes(req.method))
      if (!routed) { next(); return }
      await (url.pathname.startsWith('/studio/') ? studio : api)(req, res, url)
    }).catch(error => {
      if (res.headersSent) { res.destroy(); return }
      return json(res, error instanceof StudioError ? error.status : 503, { error: error instanceof StudioError ? error.message : '服务暂时不可用，请稍后重试。' }, req)
    }).catch(() => {
      // 兜底吸收错误响应压缩或写入阶段异常，避免逃逸成 Node 24 unhandledRejection。
      if (!res.destroyed) res.destroy()
    })
  }
  return {
    store,
    maintenance,
    companySync,
    seedRoot: password => store.seedRoot(password),
    install({ middlewares, httpServer }) {
      middlewares.use(middleware)
      if (httpServer && !installed.has(httpServer)) { httpServer.on('upgrade', socket.upgrade); installed.add(httpServer) }
    },
    async close() {
      loginRateLimiter.close()
      for (const server of installed) server.off('upgrade', socket.upgrade)
      await companySync?.close()
      await maintenance.close()
      await socket.close()
      await store.queue
      await modelNames.close()
      await employeeAccess.close()
      sidebar.close()
      await store.close()
      await company?.close()
      store.revoked.delete(revokeWorker)
      await Promise.allSettled([...workerRevocations])
      await workerPool?.close()
    }
  }
}
