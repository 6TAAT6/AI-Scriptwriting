import { randomUUID } from 'node:crypto'
import { realpath, stat } from 'node:fs/promises'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import path from 'node:path'
import { fail } from './accounts.mjs'
import { openControlPlaneDb } from './control-plane-db.mjs'
import { isEmployee } from './file-handles.mjs'
import { sendJson } from './http-compression.mjs'

const runFile = promisify(execFile)
const defaultProject = () => ({ id: 'default', title: '我的剧本', pinned: false, hidden: false })
const contains = (root, candidate) => candidate === root || candidate.startsWith(root + path.sep)
const accountKey = user => `${user.id}\0${user.profile}`

function fields(body, names) {
  if (!body || Object.keys(body).some(key => !names.includes(key))) fail(400, '请求包含不支持的字段。')
}
function patchValue(body, names) {
  fields(body, names)
  if (!Object.keys(body).length) fail(400, '请选择需要修改的内容。')
  const patch = { ...body }
  if ('title' in patch) {
    if (typeof patch.title !== 'string' || !patch.title.trim() || patch.title.trim().length > 80 || /[\x00-\x1f\x7f]/.test(patch.title)) fail(400, '名称应为 1 至 80 个有效字符。')
    patch.title = patch.title.trim()
  }
  for (const key of ['pinned', 'archived', 'hidden']) if (key in patch && typeof patch[key] !== 'boolean') fail(400, '操作状态格式不正确。')
  if ('projectId' in patch && patch.projectId !== null && (typeof patch.projectId !== 'string' || !patch.projectId || patch.projectId.length > 80)) fail(400, '项目标识格式不正确。')
  return patch
}
function requireProject(projects, id) {
  const project = projects.find(value => value.id === id)
  if (!project) fail(404, '项目不存在。')
  return project
}

/** 侧栏整理保存在账号名下；按独立 SQLite WAL 领域库单行事务落盘，不占用全局账号写锁且锁外执行全部网络 I/O。 */
export async function createSidebarService({ dataDir, store, service }) {
  const legacyFile = path.join(dataDir, 'sidebar.json')
  const dbHandle = openControlPlaneDb(path.join(dataDir, 'sidebar.sqlite'))
  try {
    dbHandle.db.exec(`
      CREATE TABLE IF NOT EXISTS sidebar_accounts (
        user_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        PRIMARY KEY (user_id, profile)
      );
      CREATE TABLE IF NOT EXISTS sidebar_projects (
        user_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        id TEXT NOT NULL,
        sort_order INTEGER NOT NULL,
        creation_request_id TEXT,
        data_json TEXT NOT NULL,
        PRIMARY KEY (user_id, profile, id)
      );
      CREATE INDEX IF NOT EXISTS idx_sidebar_projects_owner_order
        ON sidebar_projects (user_id, profile, sort_order);
      CREATE TABLE IF NOT EXISTS sidebar_sessions (
        user_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        id TEXT NOT NULL,
        sort_order INTEGER NOT NULL,
        data_json TEXT NOT NULL,
        PRIMARY KEY (user_id, profile, id)
      );
      CREATE INDEX IF NOT EXISTS idx_sidebar_sessions_owner_order
        ON sidebar_sessions (user_id, profile, sort_order);
    `)
  } catch (error) {
    dbHandle.close()
    throw error
  }

  const insertAccountStmt = dbHandle.db.prepare('INSERT OR IGNORE INTO sidebar_accounts (user_id, profile) VALUES (?, ?)')
  const upsertProjectStmt = dbHandle.db.prepare(`
    INSERT INTO sidebar_projects (user_id, profile, id, sort_order, creation_request_id, data_json)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(user_id, profile, id) DO UPDATE SET
      sort_order = excluded.sort_order,
      creation_request_id = excluded.creation_request_id,
      data_json = excluded.data_json
  `)
  const deleteProjectStmt = dbHandle.db.prepare('DELETE FROM sidebar_projects WHERE user_id = ? AND profile = ? AND id = ?')
  const upsertSessionStmt = dbHandle.db.prepare(`
    INSERT INTO sidebar_sessions (user_id, profile, id, sort_order, data_json)
    VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(user_id, profile, id) DO UPDATE SET
      sort_order = excluded.sort_order,
      data_json = excluded.data_json
  `)
  const deleteSessionStmt = dbHandle.db.prepare('DELETE FROM sidebar_sessions WHERE user_id = ? AND profile = ? AND id = ?')

  // 兼容平滑一次性迁移既有 sidebar.json（v1/v2），原文件保持不删除且一旦迁完永不再回读覆盖 SQLite。
  try {
    const migration = await dbHandle.shouldMigrateLegacyJson(legacyFile, 'sidebar')
    if (migration.needed) {
      const data = JSON.parse(migration.raw)
      if (![1, 2].includes(data.version) || !Array.isArray(data.accounts)) throw new Error('侧栏存储格式不受支持。')
      // 旧聊天没有项目标记时仍属于默认项目，保留原有标题、置顶和归档状态。
      const legacyAccounts = data.version === 1
        ? data.accounts.map(({ project, ...row }) => ({ ...row, projects: [{ ...defaultProject(), ...project }] }))
        : data.accounts
      dbHandle.transaction(() => {
        for (const row of legacyAccounts) {
          if (typeof row?.userId !== 'string' || typeof row?.profile !== 'string') continue
          insertAccountStmt.run(row.userId, row.profile)
          const projects = Array.isArray(row.projects) ? row.projects : []
          projects.forEach((project, index) => {
            if (!project || typeof project.id !== 'string') return
            upsertProjectStmt.run(
              row.userId,
              row.profile,
              project.id,
              index,
              typeof project.creationRequestId === 'string' ? project.creationRequestId : null,
              JSON.stringify(project)
            )
          })
          const sessions = Array.isArray(row.sessions) ? row.sessions : []
          sessions.forEach((session, index) => {
            if (!session || typeof session.id !== 'string') return
            upsertSessionStmt.run(row.userId, row.profile, session.id, index, JSON.stringify(session))
          })
        }
        dbHandle.markLegacyJsonMigrated('sidebar', migration)
      })
    }
  } catch (error) {
    dbHandle.close()
    throw error
  }

  // 启动时将全部侧栏状态载入内存 Map，读路径 O(1)，写路径仅提交单行 SQLite WAL 事务。
  const accounts = new Map()
  for (const row of dbHandle.db.prepare('SELECT user_id, profile FROM sidebar_accounts').all()) {
    const userId = String(row.user_id), profile = String(row.profile)
    accounts.set(`${userId}\0${profile}`, { userId, profile, projects: [], sessions: [], minProjectOrder: 0, maxSessionOrder: -1 })
  }
  for (const row of dbHandle.db.prepare('SELECT user_id, profile, sort_order, data_json FROM sidebar_projects ORDER BY sort_order ASC').all()) {
    const key = `${row.user_id}\0${row.profile}`
    let entry = accounts.get(key)
    if (!entry) {
      entry = { userId: String(row.user_id), profile: String(row.profile), projects: [], sessions: [], minProjectOrder: 0, maxSessionOrder: -1 }
      accounts.set(key, entry)
    }
    const order = Number(row.sort_order)
    if (entry.projects.length === 0 || order < entry.minProjectOrder) entry.minProjectOrder = order
    entry.projects.push({ ...JSON.parse(String(row.data_json)), _sortOrder: order })
  }
  for (const row of dbHandle.db.prepare('SELECT user_id, profile, sort_order, data_json FROM sidebar_sessions ORDER BY sort_order ASC').all()) {
    const key = `${row.user_id}\0${row.profile}`
    let entry = accounts.get(key)
    if (!entry) {
      entry = { userId: String(row.user_id), profile: String(row.profile), projects: [], sessions: [], minProjectOrder: 0, maxSessionOrder: -1 }
      accounts.set(key, entry)
    }
    const order = Number(row.sort_order)
    if (order > entry.maxSessionOrder) entry.maxSessionOrder = order
    entry.sessions.push({ ...JSON.parse(String(row.data_json)), _sortOrder: order })
  }

  const publicSession = ({ _sortOrder, ...session }) => session
  const getAccount = user => accounts.get(accountKey(user))

  function ensureAccountInTx(user) {
    const key = accountKey(user)
    const existing = accounts.get(key)
    if (existing) return { entry: existing, created: false }
    const def = defaultProject()
    insertAccountStmt.run(user.id, user.profile)
    upsertProjectStmt.run(user.id, user.profile, def.id, 0, null, JSON.stringify(def))
    const entry = {
      userId: user.id,
      profile: user.profile,
      projects: [{ ...def, _sortOrder: 0 }],
      sessions: [],
      minProjectOrder: 0,
      maxSessionOrder: -1
    }
    return { entry, created: true }
  }

  function effectiveProjects(user) {
    const data = getAccount(user)
    return data ? data.projects : [{ ...defaultProject(), _sortOrder: 0 }]
  }

  async function workspacePath(user) {
    if (process.platform !== 'darwin') return null
    const home = path.resolve(service.home, 'profiles', user.profile)
    try {
      const [realHome, folder] = await Promise.all([realpath(home), realpath(path.join(home, 'workspace'))])
      const realProfiles = await realpath(path.join(service.home, 'profiles'))
      if (!contains(realProfiles, realHome) || realHome !== path.join(realProfiles, user.profile) || !contains(realHome, folder) || !(await stat(folder)).isDirectory()) return null
      return folder
    } catch (error) { if (['ENOENT', 'EACCES', 'ENOTDIR'].includes(error.code)) return null; throw error }
  }

  async function state(user) {
    const data = getAccount(user)
    const projects = (data ? data.projects : [defaultProject()]).map(({ id, title, pinned, hidden }) => ({ id, title, pinned, hidden }))
    const { id, ...project } = projects.find(value => value.id === 'default') || defaultProject()
    return { project, projects, sessions: data ? data.sessions.map(publicSession) : [], canReveal: !isEmployee(user) && Boolean(await workspacePath(user)) }
  }

  /** 跨网络异步 I/O 之后、同步 SQLite 事务提交之前执行实时身份核验（守住 0ms 即时撤权且事务锁内零网络 I/O）。 */
  const verifyLive = async auth => (typeof store.verifyActor === 'function' ? store.verifyActor(auth) : store.requireActor(auth))

  /** 提交毫秒级本地 SQLite 单行事务（严禁在事务内执行任何网络 RPC/WS）。 */
  function commitLocal(auth, apply) {
    const user = store.requireActor(auth)
    let onCommitted
    const result = dbHandle.transaction(() => {
      store.requireActor(auth)
      const outcome = apply(user)
      store.requireActor(auth)
      onCommitted = outcome?.onCommitted
      return outcome?.value
    })
    onCommitted?.()
    return result
  }

  const respond = (req, res, data, status = 200) => sendJson(req, res, status, data)
  async function respondState(req, res, auth, extra = {}, status = 200) {
    const data = await state(auth.user)
    store.requireActor(auth)
    await respond(req, res, { ...data, ...extra }, status)
  }

  async function handle(req, res, url, auth, body) {
    if (!url.pathname.startsWith('/studio/sidebar')) return false
    const user = store.requireActor(auth)
    if (url.search) fail(400, '侧栏操作不支持附加参数。')
    if (url.pathname === '/studio/sidebar' && req.method === 'GET') {
      await respondState(req, res, auth); return true
    }
    if (url.pathname === '/studio/sidebar/project' && req.method === 'PATCH') {
      const patch = patchValue(body, ['title', 'pinned', 'hidden'])
      commitLocal(auth, owner => {
        const { entry, created } = ensureAccountInTx(owner)
        const target = requireProject(entry.projects, 'default')
        const { _sortOrder, ...plain } = target
        const updated = { ...plain, ...patch }
        upsertProjectStmt.run(
          owner.id,
          owner.profile,
          updated.id,
          _sortOrder,
          typeof updated.creationRequestId === 'string' ? updated.creationRequestId : null,
          JSON.stringify(updated)
        )
        return {
          onCommitted() {
            if (created) accounts.set(accountKey(owner), entry)
            Object.assign(target, patch)
          }
        }
      })
      await respondState(req, res, auth); return true
    }
    if (url.pathname === '/studio/sidebar/projects' && req.method === 'POST') {
      const { title, requestId } = patchValue(body, ['title', 'requestId'])
      if (!title || typeof requestId !== 'string' || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(requestId)) fail(400, '项目名称和有效创建标识不能为空。')
      const creationRequestId = requestId.toLowerCase()
      const id = commitLocal(auth, owner => {
        const { entry, created } = ensureAccountInTx(owner)
        const existing = entry.projects.find(project => project.creationRequestId === creationRequestId)
        if (existing) {
          if (existing.creationTitle !== title) fail(409, '这次创建请求已使用其他名称，请重新发起创建。')
          return {
            value: existing.id,
            onCommitted() {
              if (created) accounts.set(accountKey(owner), entry)
            }
          }
        }
        const nextId = randomUUID()
        // 保持持久化顺序也按创建倒序位于未置顶项目组顶部，刷新后顺序一致。
        const nextOrder = entry.projects.length ? entry.minProjectOrder - 1 : 0
        const record = { id: nextId, title, pinned: false, hidden: false, creationRequestId, creationTitle: title }
        upsertProjectStmt.run(owner.id, owner.profile, nextId, nextOrder, creationRequestId, JSON.stringify(record))
        return {
          value: nextId,
          onCommitted() {
            if (created) accounts.set(accountKey(owner), entry)
            entry.minProjectOrder = nextOrder
            entry.projects.unshift({ ...record, _sortOrder: nextOrder })
          }
        }
      })
      await respondState(req, res, auth, { createdProjectId: id }, 201); return true
    }
    const projectMatch = url.pathname.match(/^\/studio\/sidebar\/projects\/([^/]+)$/)
    if (projectMatch && req.method === 'DELETE') {
      fields(body, [])
      let id
      try { id = decodeURIComponent(projectMatch[1]) } catch { fail(400, '项目标识格式不正确。') }
      // 跨网络 WS/HTTP 会话列举、空闲校验与逐会话删除一律放在持久化锁外完成，绝不阻塞登录及其他写入。
      const initialProject = requireProject(effectiveProjects(user), id)
      if (!initialProject.hidden) fail(409, '请先将项目移除到归档，再彻底删除。')
      const sessionsSnapshot = (getAccount(user)?.sessions || []).map(publicSession)
      const deletedSessionIds = await service.projectSessionIds(user, sessionsSnapshot, id)
      await service.assertSessionsIdle(user, deletedSessionIds)
      for (const sessionId of deletedSessionIds) {
        await verifyLive(auth)
        try { await service.deleteSession(user, sessionId, () => store.requireActor(auth)) }
        catch (error) { if (error.status !== 404) throw error }
      }
      await verifyLive(auth)
      commitLocal(auth, owner => {
        const { entry, created } = ensureAccountInTx(owner)
        const project = requireProject(entry.projects, id)
        if (!project.hidden) fail(409, '请先将项目移除到归档，再彻底删除。')
        for (const sessionId of deletedSessionIds) {
          deleteSessionStmt.run(owner.id, owner.profile, sessionId)
        }
        deleteProjectStmt.run(owner.id, owner.profile, id)
        const deletedSet = new Set(deletedSessionIds)
        return {
          onCommitted() {
            if (created) accounts.set(accountKey(owner), entry)
            entry.sessions = entry.sessions.filter(session => !deletedSet.has(session.id))
            entry.projects = entry.projects.filter(item => item.id !== id)
          }
        }
      })
      await respondState(req, res, auth, { deletedSessionIds }); return true
    }
    if (projectMatch && req.method === 'PATCH') {
      let id
      try { id = decodeURIComponent(projectMatch[1]) } catch { fail(400, '项目标识格式不正确。') }
      const patch = patchValue(body, ['title', 'pinned', 'hidden'])
      commitLocal(auth, owner => {
        const { entry, created } = ensureAccountInTx(owner)
        const target = requireProject(entry.projects, id)
        const { _sortOrder, ...plain } = target
        const updated = { ...plain, ...patch }
        upsertProjectStmt.run(
          owner.id,
          owner.profile,
          updated.id,
          _sortOrder,
          typeof updated.creationRequestId === 'string' ? updated.creationRequestId : null,
          JSON.stringify(updated)
        )
        return {
          onCommitted() {
            if (created) accounts.set(accountKey(owner), entry)
            Object.assign(target, patch)
          }
        }
      })
      await respondState(req, res, auth); return true
    }
    const match = url.pathname.match(/^\/studio\/sidebar\/sessions\/([^/]+)$/)
    if (match && req.method === 'DELETE') {
      fields(body, [])
      let id
      try { id = decodeURIComponent(match[1]) } catch { fail(400, '对话标识格式不正确。') }
      // 原生删除跨网络执行，放在本地持久化锁外；若上次原生删除已成功而侧栏落盘失败，重试遇到 404 时仍清掉残留条目。
      const hadSidebarEntry = Boolean(getAccount(user)?.sessions.some(session => session.id === id))
      try { await service.deleteSession(user, id, () => store.requireActor(auth)) }
      catch (error) { if (error.status !== 404 || !hadSidebarEntry) throw error }
      await verifyLive(auth)
      commitLocal(auth, owner => {
        const entry = getAccount(owner)
        if (!entry) return {}
        deleteSessionStmt.run(owner.id, owner.profile, id)
        return {
          onCommitted() {
            entry.sessions = entry.sessions.filter(session => session.id !== id)
          }
        }
      })
      await respondState(req, res, auth); return true
    }
    if (match && req.method === 'PATCH') {
      let id
      try { id = decodeURIComponent(match[1]) } catch { fail(400, '对话标识格式不正确。') }
      const patch = patchValue(body, ['title', 'pinned', 'archived', 'projectId'])
      // Hermes 在首次提交时才写会话行；可信创建回执允许先保存归属，再提交消息。远端校验在持久化锁外完成并即时复核身份。
      if (!service.ownsFreshSession(user, id)) {
        await service.session(user, id)
        await verifyLive(auth)
      }
      commitLocal(auth, owner => {
        const { entry, created } = ensureAccountInTx(owner)
        if ('projectId' in patch && patch.projectId !== null) requireProject(entry.projects, patch.projectId)
        const existing = entry.sessions.find(value => value.id === id)
        if (existing) {
          const { _sortOrder, ...plain } = existing
          const updated = { ...plain, ...patch }
          upsertSessionStmt.run(owner.id, owner.profile, id, _sortOrder, JSON.stringify(updated))
          return {
            onCommitted() {
              if (created) accounts.set(accountKey(owner), entry)
              Object.assign(existing, patch)
            }
          }
        }
        const nextOrder = entry.maxSessionOrder + 1
        const record = { id, ...patch }
        upsertSessionStmt.run(owner.id, owner.profile, id, nextOrder, JSON.stringify(record))
        return {
          onCommitted() {
            if (created) accounts.set(accountKey(owner), entry)
            entry.maxSessionOrder = nextOrder
            entry.sessions.push({ ...record, _sortOrder: nextOrder })
          }
        }
      })
      await respondState(req, res, auth); return true
    }
    if (url.pathname === '/studio/sidebar/project/reveal' && req.method === 'POST') {
      if (isEmployee(user)) fail(403, '员工账号不能打开服务器文件管理器。')
      fields(body, [])
      const folder = await workspacePath(user)
      if (!folder) fail(409, '当前设备无法在 Finder 中打开这个工作区。')
      await verifyLive(auth)
      try { await runFile('/usr/bin/open', ['-a', 'Finder', folder], { timeout: 5000 }) }
      catch { fail(503, '未能打开 Finder，请稍后重试。') }
      await respond(req, res, { ok: true }); return true
    }
    fail(404, '此侧栏操作不存在。')
  }
  return {
    handle,
    db: dbHandle,
    close() {
      dbHandle.close()
    }
  }
}
