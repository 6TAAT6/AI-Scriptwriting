import { randomUUID } from 'node:crypto'
import { stat } from 'node:fs/promises'
import path from 'node:path'
import { fail } from './accounts.mjs'
import { openControlPlaneDb } from './control-plane-db.mjs'
import { sendJson } from './http-compression.mjs'

const MESSAGE_PAGE = 500
const OFFLINE_BATCH_CONCURRENCY = 4

const ADMIN_ROLES = new Set(['admin', 'super_admin'])
const EMPLOYEE_ROLE = 'employee'

function actorFor(store, auth) {
  const actor = store.requireActor(auth)
  if (!ADMIN_ROLES.has(actor.role)) fail(403, '只有管理员可以查看员工对话。')
  return actor
}

function copyUser(user) {
  return user ? { id: user.id, username: user.username, display_name: user.display_name, role: user.role, profile: user.profile,
    ...(user.organization_policy ? { organization: user.organization, organization_policy: true } : {}) } : null
}

/** 有界并发映射：保持结果顺序不变，避免批量离线员工读取瞬间超过后端快照容量触发 503。 */
async function mapWithConcurrency(items, limit, worker) {
  if (!items.length) return []
  const concurrency = Math.max(1, Math.min(limit, items.length))
  const results = new Array(items.length)
  let nextIndex = 0
  await Promise.all(Array.from({ length: concurrency }, async () => {
    while (true) {
      const current = nextIndex++
      if (current >= items.length) return
      results[current] = await worker(items[current], current)
    }
  }))
  return results
}

export class EmployeeAccess {
  constructor(file, store, service, db = null) {
    this.file = file
    this.store = store
    this.service = service
    this.db = db
    this.assignments = []
    this.grantVersion = 1
    // 领域独立串行队列，彻底脱离全局 AccountStore.queue，互不阻塞登录与侧栏写入。
    this.queue = Promise.resolve()
    this.pendingOperations = 0
    this.insertStmt = this.db?.db.prepare(`
      INSERT INTO employee_access_assignments (id, employee_id, created_by, created_at)
      VALUES (?, ?, ?, ?)
    `) ?? null
    this.deletePairStmt = this.db?.db.prepare(
      'DELETE FROM employee_access_assignments WHERE created_by = ? AND employee_id = ?'
    ) ?? null
    this.deleteUserStmt = this.db?.db.prepare(
      'DELETE FROM employee_access_assignments WHERE employee_id = ? OR created_by = ?'
    ) ?? null
  }

  static async open(dataDir, store, service) {
    const legacyFile = path.join(dataDir, 'employee-conversation-access.json')
    const dbHandle = openControlPlaneDb(path.join(dataDir, 'employee-access.sqlite'))
    try {
      dbHandle.db.exec(`
        CREATE TABLE IF NOT EXISTS employee_access_assignments (
          id TEXT PRIMARY KEY,
          employee_id TEXT NOT NULL,
          created_by TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_employee_access_creator
          ON employee_access_assignments (created_by, employee_id);
      `)
    } catch (error) {
      dbHandle.close()
      throw error
    }
    const access = new EmployeeAccess(legacyFile, store, service, dbHandle)
    try {
      // 平滑一次性迁移既有 employee-conversation-access.json 到独立 SQLite WAL，原文件不删除且一旦迁完永不再回读覆盖。
      const migration = await dbHandle.shouldMigrateLegacyJson(legacyFile, 'employee-access')
      if (migration.needed) {
        const saved = JSON.parse(migration.raw)
        if (saved.version !== 1 || !Array.isArray(saved.assignments)) throw new Error('员工对话授权存储格式不受支持。')
        const rows = saved.assignments.filter(row => typeof row?.id === 'string' && typeof row?.employeeId === 'string')
        const migrateInsertStmt = dbHandle.db.prepare(`
          INSERT OR IGNORE INTO employee_access_assignments (id, employee_id, created_by, created_at)
          VALUES (?, ?, ?, ?)
        `)
        dbHandle.transaction(() => {
          for (const row of rows) {
            migrateInsertStmt.run(
              row.id,
              row.employeeId,
              typeof row.createdBy === 'string' ? row.createdBy : '',
              typeof row.createdAt === 'string' ? row.createdAt : new Date().toISOString()
            )
          }
          const existingVer = Number.parseInt(dbHandle.getMeta('grant_version') || '', 10)
          if (!Number.isSafeInteger(existingVer) || existingVer < 1) {
            dbHandle.setMeta('grant_version', '1')
          }
          dbHandle.markLegacyJsonMigrated('employee-access', migration)
        })
      } else if (dbHandle.getMeta('grant_version') === null) {
        dbHandle.transaction(() => {
          if (dbHandle.getMeta('grant_version') === null) dbHandle.setMeta('grant_version', '1')
        })
      }

      const persistedVersion = Number.parseInt(dbHandle.getMeta('grant_version') || '1', 10)
      access.grantVersion = Number.isSafeInteger(persistedVersion) && persistedVersion >= 1 ? persistedVersion : 1
      access.assignments = dbHandle.db
        .prepare('SELECT id, employee_id, created_by, created_at FROM employee_access_assignments ORDER BY rowid ASC')
        .all()
        .map(row => ({
          id: String(row.id),
          employeeId: String(row.employee_id),
          createdBy: String(row.created_by),
          createdAt: String(row.created_at)
        }))
      return access
    } catch (error) {
      dbHandle.close()
      throw error
    }
  }

  serializeDomain(fn) {
    const contended = this.pendingOperations > 0
    this.pendingOperations++
    const operation = this.queue.then(() => fn(contended)).finally(() => {
      this.pendingOperations = Math.max(0, this.pendingOperations - 1)
    })
    this.queue = operation.catch(() => {})
    return operation
  }

  async mutate(auth, applyInTx) {
    actorFor(this.store, auth)
    return this.serializeDomain(async contended => {
      // 无排队竞争且刚于同请求完成核验时复用入口结果；SQLite 事务开启前先完成全部实时 verifyActor，
      // 既保持 0ms 在途撤权保护，又确保 SQLite 事务锁内零网络 I/O。
      const reuseFresh = Boolean(!contended && this.store.consumeFreshVerification?.(auth))
      if (!reuseFresh) await this.store.verifyActor(auth)
      actorFor(this.store, auth)
      await this.store.verifyActor(auth)
      const actor = actorFor(this.store, auth)
      let onCommitted
      const result = this.db.transaction(() => {
        actorFor(this.store, auth)
        const outcome = applyInTx(actor)
        onCommitted = outcome?.onCommitted
        return outcome?.value
      })
      onCommitted?.()
      return result
    })
  }

  employee(id) {
    const employee = this.store.user(id)
    if (!employee || employee.role !== EMPLOYEE_ROLE || !employee.enabled) fail(404, '员工账号不存在或已停用。')
    return employee
  }

  canView(auth, employeeId) {
    actorFor(this.store, auth)
    this.employee(employeeId)
    return this.assignments.some(row => row.employeeId === employeeId && row.createdBy === auth.user.id)
  }

  list(auth) {
    const actor = actorFor(this.store, auth)
    const users = new Map(this.store.listUsers().map(user => [user.id, user]))
    return this.assignments
      .filter(row => row.createdBy === actor.id)
      .map(row => ({ ...row, employee: copyUser(users.get(row.employeeId)) }))
      // 停用账号的历史授权仍保留在存储中，重新启用后可恢复；停用期间不能作为查看目标。
      .filter(row => row.employee && users.get(row.employeeId)?.enabled)
  }

  async add(auth, employeeId) {
    const employee = this.employee(employeeId)
    const actor = actorFor(this.store, auth)
    const existing = this.assignments.find(row => row.createdBy === actor.id && row.employeeId === employee.id)
    if (existing) return { ...existing, employee: copyUser(employee) }
    return this.mutate(auth, verifiedActor => {
      this.employee(employeeId)
      // 双击或两个页面同时添加时，第二次在领域串行区内复查，返回已有授权且不递增 grantVersion。
      const current = this.assignments.find(row => row.createdBy === verifiedActor.id && row.employeeId === employee.id)
      if (current) return { value: { ...current, employee: copyUser(employee) } }
      const assignment = { id: randomUUID(), employeeId: employee.id, createdBy: verifiedActor.id, createdAt: new Date().toISOString() }
      const nextVersion = this.grantVersion + 1
      this.insertStmt.run(assignment.id, assignment.employeeId, assignment.createdBy, assignment.createdAt)
      this.db.setMeta('grant_version', String(nextVersion))
      return {
        value: { ...assignment, employee: copyUser(employee) },
        onCommitted: () => {
          this.assignments.push(assignment)
          this.grantVersion = nextVersion
        }
      }
    })
  }

  async remove(auth, assignmentId) {
    const actor = actorFor(this.store, auth)
    const existing = this.assignments.find(row => row.id === assignmentId && row.createdBy === actor.id)
    if (!existing) fail(404, '员工查看授权不存在。')
    await this.mutate(auth, verifiedActor => {
      // 一条有效查看关系以“管理员—员工”为唯一标识；撤销时同一对的全部记录一起删除（含历史重复），并递增 grantVersion。
      const nextVersion = this.grantVersion + 1
      this.deletePairStmt.run(verifiedActor.id, existing.employeeId)
      this.db.setMeta('grant_version', String(nextVersion))
      return {
        value: { ok: true, deleted: assignmentId },
        onCommitted: () => {
          this.assignments = this.assignments.filter(
            row => !(row.createdBy === verifiedActor.id && row.employeeId === existing.employeeId)
          )
          this.grantVersion = nextVersion
        }
      }
    })
    this.service?.files?.revokeViewer(actor.id, existing.employeeId)
    return { ok: true, deleted: assignmentId, grantVersion: this.grantVersion }
  }

  async removeUser(userId) {
    const affected = this.assignments.filter(row => row.employeeId === userId || row.createdBy === userId)
    if (!affected.length) return
    await this.serializeDomain(async () => {
      const hasRemaining = this.assignments.some(row => row.employeeId === userId || row.createdBy === userId)
      if (!hasRemaining) return
      const nextVersion = this.grantVersion + 1
      this.db.transaction(() => {
        this.deleteUserStmt.run(userId, userId)
        this.db.setMeta('grant_version', String(nextVersion))
      })
      this.assignments = this.assignments.filter(row => row.employeeId !== userId && row.createdBy !== userId)
      this.grantVersion = nextVersion
      this.service?.files?.revokeViewer(userId)
    })
  }

  isSleepingEmployee(employee) {
    const pool = this.service?.workerPool
    return Boolean(
      pool && pool.workers instanceof Map && typeof pool.homeFor === 'function'
      && !pool.closing && !pool.closed
      && !pool.workers.has(employee.profile)
      && !pool.pending?.has(employee.profile)
      && !pool.revoking?.has?.(employee.profile)
      && !pool.reaping?.has?.(employee.profile)
    )
  }

  async handle(req, res, url, auth, body, service, jsonOptions = {}) {
    if (!url.pathname.startsWith('/studio/employee-conversations')) return false
    const actor = actorFor(this.store, auth)
    if (url.pathname === '/studio/employee-conversations' && req.method === 'GET') {
      const assignments = this.list(auth)
      const groups = await mapWithConcurrency(assignments, OFFLINE_BATCH_CONCURRENCY, async assignment => {
        try { return { ...assignment, sessions: await this.sessions(actor, assignment.employee) } }
        catch { return { ...assignment, sessions: [], sync_error: '该员工工作区暂时无法同步，系统会自动重试。' } }
      })
      // 先按当前内存授权预过滤避免无效压缩，最终提交前由 beforeCommit 执行实时 verifyActor + 授权与版本号复核。
      const preAllowed = new Set(this.list(auth).map(row => row.employeeId))
      let activeGroups = groups.filter(group => preAllowed.has(group.employeeId))
      let activeIds = activeGroups.map(group => group.employeeId)
      let committedVersion = this.grantVersion
      await sendJson(req, res, 200, { groups: activeGroups, grantVersion: committedVersion }, {
        ...jsonOptions,
        beforeCommit: async () => {
          const verified = await this.store.verifyActor(auth)
          const allowed = new Set(this.list(verified).map(row => row.employeeId))
          const versionChanged = this.grantVersion !== committedVersion
          if (activeIds.some(id => !allowed.has(id)) || versionChanged) {
            activeGroups = activeGroups.filter(group => allowed.has(group.employeeId))
            activeIds = activeGroups.map(group => group.employeeId)
            committedVersion = this.grantVersion
            return { groups: activeGroups, grantVersion: committedVersion }
          }
          return undefined
        }
      })
      return true
    }
    if (url.pathname === '/studio/employee-conversations' && req.method === 'POST') {
      if (!body || Object.keys(body).some(key => key !== 'employee_id') || typeof body.employee_id !== 'string') fail(400, '员工账号不能为空。')
      const assignment = await this.add(auth, body.employee_id)
      await sendJson(req, res, 201, { assignment, grantVersion: this.grantVersion }, jsonOptions); return true
    }
    const remove = url.pathname.match(/^\/studio\/employee-conversations\/assignments\/([^/]+)$/)
    if (remove && req.method === 'DELETE') {
      let assignmentId
      try { assignmentId = decodeURIComponent(remove[1]) } catch { fail(400, '查看授权标识格式不正确。') }
      const result = await this.remove(auth, assignmentId)
      await sendJson(req, res, 200, result, jsonOptions); return true
    }
    const messages = url.pathname.match(/^\/studio\/employee-conversations\/([^/]+)\/sessions\/([^/]+)\/messages$/)
    if (messages && req.method === 'GET') {
      let employeeId, sessionId
      try { employeeId = decodeURIComponent(messages[1]); sessionId = decodeURIComponent(messages[2]) } catch { fail(400, '员工对话标识格式不正确。') }
      const employee = this.employee(employeeId)
      if (!this.canView(auth, employee.id)) fail(403, '未授权查看该员工对话。')
      const sinceRevision = (url.searchParams.get('since_revision') || '').trim()
      let rows = [], truncated = false, revision = undefined, unchanged = false, resolvedOffline = false

      const reapingTask = service?.workerPool?.reaping?.get?.(employee.profile)
      if (reapingTask) await reapingTask.catch(() => {})

      if (this.isSleepingEmployee(employee) && typeof service.fetchCore === 'function') {
        const dbFile = path.join(service.workerPool.homeFor(employee), 'state.db')
        const dbInfo = await stat(dbFile).catch(() => null)
        if (!dbInfo?.isFile()) fail(404, '对话不存在。')
        const response = await service.fetchCore('/api/studio/worker-session-messages', {
          worker_profile: employee.profile,
          session_id: sessionId,
          limit: MESSAGE_PAGE,
          ...(sinceRevision ? { since_revision: sinceRevision } : {})
        })
        if (response.ok) {
          const data = await response.json()
          revision = typeof data.revision === 'string' ? data.revision : undefined
          if (data.unchanged === true) {
            unchanged = true
          } else {
            rows = Array.isArray(data.messages) ? data.messages : []
            truncated = Boolean(data.truncated)
          }
          resolvedOffline = true
        } else if (response.status === 404) {
          fail(404, '对话不存在。')
        } else if (this.isSleepingEmployee(employee)) {
          fail(503, '暂时无法读取员工对话。')
        }
      }

      if (!resolvedOffline) {
        await (service.ensureSession ? service.ensureSession(employee, sessionId) : service.session(employee, sessionId))
        // 管理员看的是员工最新进展：取最新一页（原生每页上限 500 条，按时间正序返回）；满页时再探一条判断是否还有更早消息。
        const route = `/api/sessions/${encodeURIComponent(sessionId)}/messages`
        const response = await service.fetch(route, employee, { limit: MESSAGE_PAGE, order: 'latest', inline_images: false })
        if (!response.ok) fail(response.status === 404 ? 404 : 503, '暂时无法读取员工对话。')
        const data = await response.json()
        rows = Array.isArray(data.messages) ? data.messages : []
        if (rows.length >= MESSAGE_PAGE) {
          const older = await service.fetch(route, employee, { limit: 1, offset: MESSAGE_PAGE, order: 'latest', inline_images: false })
          if (!older.ok) fail(older.status === 404 ? 404 : 503, '暂时无法读取员工对话。')
          const rest = await older.json()
          truncated = Array.isArray(rest.messages) && rest.messages.length > 0
        }
      }

      const verifyViewBeforeCommit = async () => {
        const verified = await this.store.verifyActor(auth)
        if (!this.canView(verified, employee.id)) fail(403, '已停止查看该员工对话。')
      }

      if (unchanged) {
        await sendJson(req, res, 200, { session_id: sessionId, unchanged: true, ...(revision ? { revision } : {}) }, {
          ...jsonOptions,
          beforeCommit: verifyViewBeforeCommit
        })
        return true
      }

      const projected = await service.presentation.messagesAs(auth.user, employee, rows)
      await sendJson(req, res, 200, {
        session_id: sessionId,
        messages: projected,
        truncated,
        ...(revision ? { revision } : {})
      }, {
        ...jsonOptions,
        beforeCommit: verifyViewBeforeCommit
      })
      return true
    }
    fail(404, '员工对话操作不存在。')
  }

  async sessions(actor, employee) {
    this.employee(employee.id)
    if (!this.assignments.some(row => row.createdBy === actor.id && row.employeeId === employee.id)) return []
    const pool = this.service?.workerPool
    const reapingTask = pool?.reaping?.get?.(employee.profile)
    if (reapingTask) await reapingTask.catch(() => {})
    let sleepingEmployee = this.isSleepingEmployee(employee)
    if (sleepingEmployee) {
      const dbFile = path.join(pool.homeFor(employee), 'state.db')
      const dbInfo = await stat(dbFile).catch(() => null)
      if (!dbInfo?.isFile()) return []
    }
    const sessions = []
    const seenIds = new Set()
    for (let offset = 0; ; offset += 100) {
      let response
      if (sleepingEmployee && typeof this.service.fetchCore === 'function') {
        response = await this.service.fetchCore('/api/studio/worker-sessions', { worker_profile: employee.profile, limit: 100, offset })
        if (!response.ok && !this.isSleepingEmployee(employee)) {
          sleepingEmployee = false
          response = await this.service.fetch('/api/sessions', employee, { limit: 100, offset, order: 'recent', archived: 'include' })
        }
      } else {
        response = await this.service.fetch('/api/sessions', employee, { limit: 100, offset, order: 'recent', archived: 'include' })
      }
      if (!response.ok) fail(503, '暂时无法读取员工对话列表。')
      const data = await response.json()
      const page = Array.isArray(data.sessions) ? data.sessions : []
      for (const row of page) {
        if (!row?.id || seenIds.has(row.id)) continue
        seenIds.add(row.id)
        sessions.push(row)
      }
      if (page.length < 100) break
    }
    return sessions.map(row => ({ id: row.id, title: row.title, preview: row.preview, started_at: row.started_at, message_count: row.message_count, archived: Boolean(row.archived) }))
  }

  async close() {
    await this.queue
    this.db?.close()
  }
}

export async function createEmployeeAccess(dataDir, store, service) {
  return EmployeeAccess.open(dataDir, store, service)
}
