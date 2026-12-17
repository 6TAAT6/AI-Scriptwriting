import { randomBytes, randomUUID, scrypt as derive, timingSafeEqual, createHash } from 'node:crypto'
import { promisify } from 'node:util'
import { mkdir, readFile, writeFile, rename, chmod, rm } from 'node:fs/promises'
import path from 'node:path'
import { activationRequired, activationDigest, loadActivationKey, newActivationCode, publicActivationCode } from './activation-codes.mjs'
import { validOrganization, validScope } from '../shared/organizations.mjs'
import { openControlPlaneDb } from './control-plane-db.mjs'

const scrypt = promisify(derive)
export const SESSION_TTL = 7 * 24 * 60 * 60 * 1000
const SESSION_FILE_VERSION = 1
const SESSION_DIGEST = /^[a-f0-9]{64}$/
export class StudioError extends Error { constructor(status, message) { super(message); this.status = status } }
export const fail = (status, message) => { throw new StudioError(status, message) }
const digest = text => createHash('sha256').update(text).digest('hex')
const now = () => new Date().toISOString()

function passwordValue(value) {
  if (typeof value !== 'string' || value.length < 6 || value.length > 256) fail(400, '密码长度应为 6 至 256 个字符。')
  return value
}
function nameValue(value) {
  if (typeof value !== 'string' || !value.trim() || value.trim().length > 80) fail(400, '请输入 1 至 80 个字符的姓名。')
  return value.trim()
}
async function hashPassword(password) {
  const salt = randomBytes(16)
  const key = await scrypt(password, salt, 64)
  return `${salt.toString('hex')}:${key.toString('hex')}`
}
async function matches(password, hash) {
  const [salt, key] = hash.split(':')
  const actual = await scrypt(password, Buffer.from(salt, 'hex'), 64)
  return timingSafeEqual(actual, Buffer.from(key, 'hex'))
}
function publicUser(user) {
  const { passwordHash, version, ...data } = user
  return { ...data, activated_at: user.activated_at ?? null, activation_required: activationRequired(user) }
}
export function companyUsername(employee) {
  return typeof employee.account === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$/.test(employee.account) ? employee.account.toLowerCase() : `company_${employee.id}`
}
function activate(user, codes, activationCode) {
  if (!activationRequired(user)) return
  if (!activationCode) fail(403, '账号尚未激活，请填写一次性激活码。')
  const hash = activationDigest(activationCode)
  const code = hash && codes.find(row => row.code_hash === hash && !row.used_at && !row.used_by && !row.deleted_at)
  if (!code) fail(403, '激活码无效或已使用，请向超级管理员领取新的激活码。')
  code.used_at = now(); code.used_by = user.id
  user.activated_at = code.used_at; user.updated_at = code.used_at
}

export class AccountStore {
  constructor(file, users, provisionProfile, removeProfile, activationCodes = [], activationKey, metaDb = null) {
    this.file = file; this.users = users; this.provisionProfile = provisionProfile; this.removeProfile = removeProfile
    this.activationCodes = activationCodes
    this.activationKey = activationKey
    this.metaDb = metaDb
    this.sessionsFile = path.join(path.dirname(file), 'studio-sessions.json')
    this.sessions = new Map(); this.queue = Promise.resolve(); this.pendingOperations = 0; this.revoked = new Set(); this.sessionsDirty = false
    // 单调记录已撤销令牌摘要及其过期时间，防止并发登录快照覆盖或落盘失败导致已撤销会话复活。
    this.revokedSessionDigests = new Map()
    // 仅绑定单次请求内刚通过 verifyActor 的临时 auth 引用（一次性消费、零 TTL、绝不跨请求共享）。
    this.freshlyVerified = new WeakSet()
    // 维护 O(1) 账号主键、用户名与公司员工号索引，消除鉴权/登录热路径 O(N) 线性扫描。
    this.usersById = new Map()
    this.usersByName = new Map()
    this.usersByEmployeeId = new Map()
    this.upsertLoginMetaStmt = this.metaDb?.db.prepare(`
      INSERT INTO account_login_meta (user_id, last_login_at) VALUES (?, ?)
      ON CONFLICT(user_id) DO UPDATE SET last_login_at = excluded.last_login_at
    `) ?? null
    this.deleteLoginMetaStmt = this.metaDb?.db.prepare('DELETE FROM account_login_meta WHERE user_id = ?') ?? null
    this.rebuildIndexes()
  }
  rebuildIndexes() {
    this.usersById.clear()
    this.usersByName.clear()
    this.usersByEmployeeId.clear()
    for (const user of this.users) {
      if (!user || typeof user !== 'object') continue
      this.usersById.set(user.id, user)
      if (typeof user.username === 'string') this.usersByName.set(user.username.toLowerCase(), user)
      if (user.auth_source === 'company' && user.employee_id) this.usersByEmployeeId.set(user.employee_id, user)
    }
  }
  hasCompanyEmployee(employeeId) {
    return this.usersByEmployeeId.has(employeeId)
  }
  recordLastLogin(userId, timestamp) {
    if (!this.metaDb || this.metaDb.closed) return
    this.metaDb.transaction(() => {
      this.upsertLoginMetaStmt.run(userId, timestamp)
    })
  }
  removeLastLogin(userId) {
    if (!this.metaDb || this.metaDb.closed) return
    this.metaDb.transaction(() => {
      this.deleteLoginMetaStmt.run(userId)
    })
  }
  static async open(dataDir, provisionProfile, removeProfile, options = {}) {
    await mkdir(dataDir, { recursive: true, mode: 0o700 })
    await chmod(dataDir, 0o700)
    const file = path.join(dataDir, 'accounts.json')
    let users = [], activationCodes = [], persistedSessions = []
    try {
      const saved = JSON.parse(await readFile(file, 'utf8'))
      if (![1, 2].includes(saved.version) || !Array.isArray(saved.users) || saved.version === 2 && !Array.isArray(saved.activation_codes)) throw new Error('账号存储格式不受支持。')
      users = saved.users
      activationCodes = saved.version === 2 ? saved.activation_codes : []
      await chmod(file, 0o600)
    } catch (error) { if (error.code !== 'ENOENT') throw error }
    const sessionsFile = path.join(dataDir, 'studio-sessions.json')
    try {
      const saved = JSON.parse(await readFile(sessionsFile, 'utf8'))
      if (saved.version !== SESSION_FILE_VERSION || !Array.isArray(saved.sessions)) throw new Error('登录会话存储格式不受支持。')
      persistedSessions = saved.sessions
      await chmod(sessionsFile, 0o600)
    } catch (error) { if (error.code !== 'ENOENT') throw error }
    const metaDb = openControlPlaneDb(path.join(dataDir, 'accounts-meta.sqlite'))
    try {
      metaDb.db.exec(`
        CREATE TABLE IF NOT EXISTS account_login_meta (
          user_id TEXT PRIMARY KEY,
          last_login_at TEXT NOT NULL
        );
      `)
      const loginMetaRows = metaDb.db.prepare('SELECT user_id, last_login_at FROM account_login_meta').all()
      if (loginMetaRows.length) {
        const loginById = new Map(loginMetaRows.map(row => [String(row.user_id), String(row.last_login_at)]))
        for (const user of users) {
          const recorded = loginById.get(user.id)
          if (recorded && (!user.last_login_at || recorded > user.last_login_at)) {
            user.last_login_at = recorded
          }
        }
      }
    } catch (error) {
      metaDb.close()
      throw error
    }
    const store = new AccountStore(file, users, provisionProfile, removeProfile, activationCodes, await loadActivationKey(dataDir, activationCodes), metaDb)
    try {
      store.organizations = options.organizations === true || users.some(user => Object.hasOwn(user, 'organization'))
      store.company = options.company
      if (store.organizations && users.some(user => !validOrganization(user.organization) || !['local', 'company'].includes(user.auth_source) ||
        !validScope(user.managed_organizations) ||
        user.auth_source === 'company' && !/^[1-9][0-9]{0,19}$/.test(user.employee_id))) throw new Error('账号组织资料不完整，请先预览并确认身份迁移。')
      const employeeIds = users.filter(user => user.auth_source === 'company').map(user => user.employee_id)
      if (new Set(employeeIds).size !== employeeIds.length) throw new Error('公司员工身份存在重复绑定。')
      store.dummyHash = await hashPassword(randomBytes(32).toString('hex'))
      store.restoreSessions(persistedSessions)
      if (store.sessionsDirty) {
        await store.persistSessions()
        store.sessionsDirty = false
      }
      return store
    } catch (error) {
      metaDb.close()
      throw error
    }
  }
  restoreSessions(rows) {
    const current = Date.now()
    for (const row of rows) {
      const tokenDigest = typeof row?.token_digest === 'string' ? row.token_digest : ''
      const userId = typeof row?.user_id === 'string' ? row.user_id : ''
      const version = Number.isInteger(row?.version) ? row.version : 0
      const expires = Number.isFinite(row?.expires) ? row.expires : 0
      const user = this.usersById.get(userId)
      if (row.source === 'company' || this.organizations && user?.auth_source === 'company' || !SESSION_DIGEST.test(tokenDigest) || !userId || version < 1 || expires <= current ||
          !user?.enabled || user.version !== version || activationRequired(user)) {
        this.sessionsDirty = true
        continue
      }
      // CSRF token 不跨进程持久化。浏览器必须先从 /studio/auth/me 获取本次启动新生成的值，
      // 再提交会修改状态的请求。
      this.sessions.set(tokenDigest, { userId, version, csrfToken: randomBytes(24).toString('base64url'), expires })
    }
  }
  pruneRevokedDigests(nowMs = Date.now()) {
    for (const [tokenDigest, until] of this.revokedSessionDigests) {
      if (until <= nowMs && !this.sessions.has(tokenDigest)) this.revokedSessionDigests.delete(tokenDigest)
    }
  }
  revokeSessionDigest(tokenDigest, expires = Date.now() + SESSION_TTL) {
    const nowMs = Date.now()
    const retainUntil = Math.max(Number.isFinite(expires) ? expires : 0, nowMs + 60_000)
    this.revokedSessionDigests.set(tokenDigest, retainUntil)
    this.sessions.delete(tokenDigest)
    this.sessionsDirty = true
    if (this.revokedSessionDigests.size > 4096) this.pruneRevokedDigests(nowMs)
  }
  sessionRows(sessions = this.sessions) {
    return [...sessions.entries()]
      .filter(([tokenDigest]) => !this.revokedSessionDigests.has(tokenDigest))
      .map(([tokenDigest, session]) => ({
        token_digest: tokenDigest,
        user_id: session.userId,
        version: session.version,
        expires: session.expires,
        ...(session.source === 'company' ? { source: 'company' } : {})
      }))
  }
  async persistSessions(sessions = this.sessions) {
    const temp = `${this.sessionsFile}.${randomUUID()}.tmp`
    try {
      await writeFile(temp, JSON.stringify({ version: SESSION_FILE_VERSION, sessions: this.sessionRows(sessions) }), { mode: 0o600, flag: 'wx' })
      await rename(temp, this.sessionsFile)
      await chmod(this.sessionsFile, 0o600)
    } catch (error) {
      await rm(temp, { force: true })
      throw error
    }
  }
  async commitSessions(mutator) {
    const next = new Map(this.sessions)
    const now = Date.now()
    // 每次提交顺手清理已过期及已撤销会话（含公司 SSO 会话），防止长期运行内存与磁盘持续膨胀。
    for (const [tokenDigest, entry] of next) {
      if (!entry || !Number.isFinite(entry.expires) || entry.expires <= now || this.revokedSessionDigests.has(tokenDigest)) {
        next.delete(tokenDigest)
      }
    }
    const value = await mutator(next)
    for (const tokenDigest of this.revokedSessionDigests.keys()) next.delete(tokenDigest)
    await this.persistSessions(next)
    // 持久化异步期间若有并发 401 撤销发生，发布副本前必须再次剔除，确保撤销在内存中单调生效。
    let revokedDuringPersist = false
    for (const tokenDigest of this.revokedSessionDigests.keys()) {
      if (next.delete(tokenDigest)) revokedDuringPersist = true
    }
    this.sessions = next
    this.sessionsDirty = revokedDuringPersist
    this.pruneRevokedDigests(Date.now())
    return value
  }
  serialize(fn) {
    const contended = this.pendingOperations > 0
    this.pendingOperations++
    const operation = this.queue.then(() => fn(contended)).finally(() => {
      this.pendingOperations = Math.max(0, this.pendingOperations - 1)
    })
    this.queue = operation.catch(() => {})
    return operation
  }
  /** 一次性消费同请求刚完成的外部身份核验标记，绝不跨请求复用。 */
  consumeFreshVerification(auth) {
    return Boolean(auth && typeof auth === 'object' && this.freshlyVerified.delete(auth))
  }
  /** 在进入可能耗时较长的异步 I/O 前清除单次请求核验复用标记，强制后续写入前重新核验。 */
  clearFreshVerification(auth) {
    if (auth && typeof auth === 'object') this.freshlyVerified.delete(auth)
  }
  requireActor(auth) {
    const current = auth && this.authenticate(auth.token)
    if (!current || current.user.id !== auth.user.id || current.version !== auth.version || current.user.role !== auth.user.role) fail(401, '账号状态已变化，请重新登录。')
    return current.user
  }
  publicUser(user) { return { ...publicUser(user), ...(this.organizations ? { organization_policy: true } : {}) } }
  async verifyActor(auth, { activation = false } = {}) {
    const current = auth && this.authenticate(auth.token, { activation })
    if (!current || current.user.id !== auth.user.id || current.version !== auth.version) fail(401, '登录已失效，请重新登录。')
    if (current.source !== 'company') return { ...current, token: auth.token }
    if (!this.company) fail(503, '公司登录尚未配置，请联系管理员。')
    try {
      const employee = await this.company.verify(current.upstream, current.employeeId)
      const latest = this.authenticate(auth.token, { activation })
      if (!latest || latest.version !== current.version) fail(401, '账号状态已变化，请重新登录。')
      const verified = { ...latest, token: auth.token, user: { ...latest.user, display_name: employee.name } }
      this.freshlyVerified.add(verified)
      return verified
    } catch (error) {
      if (error instanceof StudioError && error.status === 401) {
        this.clearFreshVerification(auth)
        const tokenDigest = digest(auth.token)
        this.revokeSessionDigest(tokenDigest, current.expires)
        for (const fn of this.revoked) fn(null, auth.token)
        this.onCompanyInvalidated?.(current.user.id)
        // 通过串行 commitSessions 持久化撤销；即使落盘失败也保持内存单调拒绝并记录错误，不静默吞错。
        void this.serialize(() => this.commitSessions(next => { next.delete(tokenDigest) })).catch(persistError => {
          this.sessionsDirty = true
          console.error('studio session revocation persist failed:', persistError?.message || 'unknown')
        })
      }
      throw error
    }
  }
  async mutate(fn, auth, afterCommit) {
    return this.serialize(async contended => {
      // 锁内仅在未刚于同请求完成核验或存在排队竞争时执行前置外调，最终 rename 落盘前始终再做一次实时外调核验。
      const reuseFresh = Boolean(auth && !contended && this.consumeFreshVerification(auth))
      if (auth && !reuseFresh) await this.verifyActor(auth)
      const actor = auth ? this.requireActor(auth) : null
      const users = structuredClone(this.users)
      const activationCodes = structuredClone(this.activationCodes)
      const value = await fn(users, actor, activationCodes)
      if (auth) this.requireActor(auth)
      const temp = `${this.file}.${randomUUID()}.tmp`
      try {
        // 消耗激活码与账号激活共用一次原子落盘，失败时两者均保持原状态。
        await writeFile(temp, JSON.stringify({ version: 2, users, activation_codes: activationCodes }), { mode: 0o600, flag: 'wx' })
        if (auth) await this.verifyActor(auth)
        await rename(temp, this.file)
      } catch (error) {
        await rm(temp, { force: true })
        throw error
      }
      // 写入成功前不发布副本，避免并发读取观察到尚未落盘的停用或密码版本。
      this.users = users
      this.activationCodes = activationCodes
      this.rebuildIndexes()
      await afterCommit?.()
      return value
    })
  }
  async seedRoot(password) {
    return this.mutate(async users => {
      const existing = users.find(user => user.username === 'root')
      if (existing) return this.publicUser(existing)
      const user = { id: randomUUID(), username: 'root', display_name: '系统管理员', role: 'super_admin', enabled: true,
        profile: 'jubao-drama', created_at: now(), updated_at: now(), last_login_at: null, version: 1,
        passwordHash: await hashPassword(passwordValue(password)),
        ...(this.organizations ? { organization: 'unassigned', auth_source: 'local', managed_organizations: [], conversation_organizations: [] } : {}) }
      users.push(user); return this.publicUser(user)
    })
  }
  listUsers(auth) {
    if (auth) this.requireActor(auth)
    return this.users.map(user => this.publicUser(user))
  }
  user(id) { const user = this.usersById.get(id); return user ? this.publicUser(user) : null }
  listActivationCodes(auth) {
    if (this.requireActor(auth).role !== 'super_admin') fail(403, '只有超级管理员可以管理激活码。')
    return this.activationCodes.filter(row => !row.deleted_at).toReversed().map(row => publicActivationCode(row, this.users, this.activationKey))
  }
  async generateActivationCode(auth) {
    return this.mutate(async (users, actor, codes) => {
      if (actor?.role !== 'super_admin') fail(403, '只有超级管理员可以生成激活码。')
      if (codes.filter(row => !row.used_at && !row.deleted_at).length >= 1000) fail(400, '未使用的激活码已达上限，请先使用或删除现有激活码。')
      const { code, record } = newActivationCode(actor, this.activationKey)
      codes.push(record)
      return { code, activation_code: publicActivationCode(record, users, this.activationKey) }
    }, auth)
  }
  async deleteActivationCode(auth, id) {
    return this.mutate(async (_users, actor, codes) => {
      if (actor?.role !== 'super_admin') fail(403, '只有超级管理员可以删除激活码。')
      const code = codes.find(row => row.id === id)
      if (!code) fail(404, '激活码不存在。')
      if (!code.deleted_at) { code.deleted_at = now(); code.deleted_by = actor.id }
      return { ok: true, deleted: id }
    }, auth)
  }
  manage(actor, target, role = target?.role) {
    if (!actor || !['super_admin', 'admin'].includes(actor.role)) fail(403, '此操作需要管理员权限。')
    if (actor.role !== 'super_admin' && (target?.role !== 'employee' && target || role !== 'employee')) fail(403, '只有系统管理员可以管理管理员账号。')
  }
  async create(auth, body) {
    const role = body.role ?? 'employee'
    if (!['admin', 'employee'].includes(role)) fail(400, '账号角色不正确。')
    if (typeof body.username !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$/.test(body.username)) fail(400, '账号应为 3 至 64 位字母、数字、下划线、点或短横线。')
    const username = body.username.toLowerCase(), display_name = nameValue(body.display_name), password = passwordValue(body.password)
    return this.mutate(async (users, actor) => {
      this.manage(actor, null, role)
      const organization = body.organization ?? 'chongqing'
      if (this.organizations && !validOrganization(organization)) fail(400, '请选择账号所属公司。')
      if (this.organizations && organization === 'hangzhou') fail(400, '横店新员工请使用公司账号首次登录。')
      if (users.some(user => user.username === username)) fail(409, '这个账号已经存在。')
      const id = randomUUID(), profile = `studio-${id.replaceAll('-', '').slice(0, 20)}`
      await this.provisionProfile(profile)
      const user = { id, username, display_name, role, enabled: true, activated_at: null, profile, created_at: now(), updated_at: now(), last_login_at: null, version: 1, passwordHash: await hashPassword(password),
        ...(this.organizations ? { organization, auth_source: 'local', managed_organizations: role === 'admin' ? [organization] : [], conversation_organizations: [] } : {}) }
      users.push(user); return this.publicUser(user)
    }, auth)
  }
  async update(auth, id, body) {
    if ('enabled' in body && typeof body.enabled !== 'boolean') fail(400, '账号状态不正确。')
    if ('display_name' in body) nameValue(body.display_name)
    let invalidate = false
    return this.mutate(async (users, actor) => {
      const user = users.find(row => row.id === id)
      if (!user) fail(404, '账号不存在。')
      this.manage(actor, user, body.role ?? user.role)
      if (this.organizations && ['organization', 'managed_organizations'].some(key => key in body)) {
        if (actor.role !== 'super_admin' || actor.id === user.id || user.role === 'super_admin') fail(403, '只有平台管理员可以配置其他人员的归属。')
        if ('organization' in body && (!validOrganization(body.organization) || user.auth_source === 'company' && !['hangzhou', 'chongqing'].includes(body.organization))) fail(400, '账号公司归属不正确。')
        if (body.organization === 'hangzhou' && user.auth_source !== 'company' && user.organization !== 'hangzhou') fail(400, '横店归属须先确认并绑定公司身份。')
        if ('managed_organizations' in body && !validScope(body.managed_organizations)) fail(400, '负责团队资料不正确。')
        for (const key of ['organization', 'managed_organizations']) if (key in body) {
          user[key] = structuredClone(body[key])
        }
      }
      if (this.organizations && user.auth_source === 'company' && 'display_name' in body && body.display_name.trim() !== user.display_name) fail(400, '公司员工姓名由公司后台维护。')
      if (user.username === 'root' && (body.enabled === false || body.role && body.role !== 'super_admin')) fail(400, '系统管理员不能停用或降低权限。')
      if ('role' in body && !['admin', 'employee'].includes(body.role) && !(user.username === 'root' && body.role === 'super_admin')) fail(400, '账号角色不正确。')
      if ('display_name' in body) user.display_name = body.display_name.trim()
      invalidate ||= 'role' in body && body.role !== user.role || 'enabled' in body && body.enabled !== user.enabled
      if ('role' in body) user.role = body.role
      if ('enabled' in body) user.enabled = body.enabled
      if (invalidate) user.version++
      user.updated_at = now(); return this.publicUser(user)
    }, auth, async () => { if (invalidate) await this.revokeInQueue(id) })
  }
  async delete(auth, id) {
    let deleted
    await this.mutate(async (users, actor) => {
      if (actor?.role !== 'super_admin') fail(403, '只有超级管理员可以删除账号。')
      const index = users.findIndex(user => user.id === id)
      if (index < 0) fail(404, '账号不存在。')
      const user = users[index]
      this.manage(actor, user)
      if (user.username === 'root' || user.role === 'super_admin' || user.id === actor.id) fail(400, '系统管理员账号不能删除。')
      deleted = this.publicUser(user)
      users.splice(index, 1)
      return deleted
    }, auth, async () => {
      this.removeLastLogin(id)
      await this.revokeInQueue(id)
      await this.removeProfile?.(deleted.profile)
    })
    return { ok: true, deleted: deleted.id }
  }
  async renameSelf(auth, body) {
    const name = nameValue(body.display_name)
    return this.mutate(async (users, actor) => {
      const user = users.find(row => row.id === actor.id)
      if (this.organizations && user.auth_source === 'company') fail(400, '公司员工姓名由公司后台维护。')
      user.display_name = name; user.updated_at = now(); return this.publicUser(user)
    }, auth)
  }
  async setPassword(auth, id, password, currentPassword) {
    passwordValue(password)
    await this.mutate(async (users, actor) => {
      const user = users.find(row => row.id === id)
      if (!user) fail(404, '账号不存在。')
      if (this.organizations && user.auth_source === 'company') fail(400, '该账号通过公司后台管理密码。')
      if (currentPassword !== undefined) {
        if (actor.id !== id || typeof currentPassword !== 'string' || currentPassword.length > 256 || !await matches(currentPassword, user.passwordHash)) fail(400, '当前密码不正确。')
      } else this.manage(actor, user)
      user.passwordHash = await hashPassword(password)
      user.version++; user.updated_at = now()
    }, auth, () => this.revokeInQueue(id))
  }
  async login(username, password, activationCode) {
    if (typeof username !== 'string' || username.length > 64 || typeof password !== 'string' || password.length > 256) fail(401, '账号或密码不正确。')
    const target = this.usersByName.get(username.toLowerCase())
    const version = target?.version
    const valid = await matches(password, target?.passwordHash ?? this.dummyHash)
    if (!valid || !target?.enabled) fail(401, '账号或密码不正确，或账号已停用。')
    if (this.organizations && target.auth_source === 'company') fail(403, '请使用横店公司账号登录。')
    // 已激活账号的常规登录只做 SQLite WAL 单行 last_login_at 写入，不再克隆或整文件重写 accounts.json。
    if (!activationRequired(target)) {
      const fastResult = await this.serialize(async () => {
        const user = this.usersById.get(target.id)
        if (!user?.enabled || user.version !== version) fail(401, '账号状态已变化，请重新登录。')
        if (activationRequired(user)) return null
        const loginAt = now()
        this.recordLastLogin(user.id, loginAt)
        user.last_login_at = loginAt
        const token = randomBytes(32).toString('base64url')
        const csrfToken = randomBytes(24).toString('base64url')
        const newSession = { userId: user.id, version: user.version, csrfToken, expires: Date.now() + SESSION_TTL }
        await this.commitSessions(next => {
          for (const [key, session] of next) if (session.expires <= Date.now()) next.delete(key)
          next.set(digest(token), newSession)
        })
        return { token, csrfToken, user: this.publicUser(user), expiresAt: newSession.expires }
      })
      if (fastResult) return fastResult
    }
    // 密码校验让出事件循环后再次确认账号版本，避免改密/停用与登录并发时签发旧权限。
    let newSession, token, loginUserId, loginAt
    return this.mutate(async (users, _actor, codes) => {
      const user = users.find(row => row.id === target.id)
      if (!user?.enabled || user.version !== version) fail(401, '账号状态已变化，请重新登录。')
      activate(user, codes, activationCode)
      loginAt = now()
      loginUserId = user.id
      user.last_login_at = loginAt
      token = randomBytes(32).toString('base64url')
      const csrfToken = randomBytes(24).toString('base64url')
      newSession = { userId: user.id, version: user.version, csrfToken, expires: Date.now() + SESSION_TTL }
      return { token, csrfToken, user: this.publicUser(user), expiresAt: newSession.expires }
    }, null, async () => {
      this.recordLastLogin(loginUserId, loginAt)
      await this.commitSessions(next => {
        for (const [key, session] of next) if (session.expires <= Date.now()) next.delete(key)
        next.set(digest(token), newSession)
      })
    })
  }
  authenticate(token, { activation = false } = {}) {
    if (!token) return null
    const key = digest(token)
    if (this.revokedSessionDigests.has(key)) {
      this.sessions.delete(key)
      return null
    }
    const session = this.sessions.get(key)
    const user = session && this.usersById.get(session.userId)
    if (session?.source === 'company' && session.activationPending && activationRequired(user) && !activation) return null
    if (!session || session.expires <= Date.now() || !user?.enabled || user.version !== session.version ||
        this.organizations && (user.auth_source === 'company') !== (session.source === 'company') ||
        activationRequired(user) && !(activation && session.source === 'company' && session.activationPending)) {
      if (session) { this.sessions.delete(key); this.sessionsDirty = true }
      return null
    }
    return { ...session, user: this.publicUser(user) }
  }
  /** 新建公司员工账号记录并加入 users；首次登录自动建号和管理员预先分配共用。 */
  async companyUser(users, employee, organization) {
    const username = companyUsername(employee)
    if (users.some(row => row.username === username)) fail(409, '已有账号尚待身份绑定，请联系管理员。')
    const id = randomUUID(), profile = `studio-${id.replaceAll('-', '').slice(0, 20)}`
    await this.provisionProfile(profile)
    const user = { id, username, display_name: employee.name, role: 'employee', enabled: true, activated_at: null,
      profile, created_at: now(), updated_at: now(), last_login_at: null, version: 1, organization, auth_source: 'company',
      employee_id: employee.id, managed_organizations: [], conversation_organizations: [], passwordHash: await hashPassword(randomBytes(32).toString('base64url')) }
    users.push(user)
    return user
  }
  /**
   * 公司目录里没有配置归属的新员工，由管理员选横店/重庆后预先建号；员工之后用公司账号首次登录，
   * 按 employee_id 进入这个账号，仍走原激活码流程。employee 由调用方事先从公司目录读取，避免在账号写队列里等上游。
   */
  async assignCompany(auth, employee, organization) {
    if (!['hangzhou', 'chongqing'].includes(organization)) fail(400, '请选择横店或重庆。')
    return this.mutate(async (users, actor) => {
      this.manage(actor, null, 'employee')
      if (users.some(row => row.auth_source === 'company' && row.employee_id === employee.id)) fail(409, '这位员工已有智能体账号，请刷新人员列表。')
      return this.publicUser(await this.companyUser(users, employee, organization))
    }, auth)
  }
  async companyLogin(result) {
    const { employee, upstream, server: companyServer, expires } = result
    if (!this.organizations || !this.company || expires <= Date.now()) fail(401, '公司登录已失效。')
    // 外部公司身份核验移至持久化锁外执行，避免上游网络往返阻塞并发登录。
    await this.company.verify(upstream, employee.id, companyServer)
    const existing = this.usersByEmployeeId.get(employee.id)
    if (existing && existing.display_name === employee.name) {
      const fastResult = await this.serialize(async () => {
        const user = this.usersByEmployeeId.get(employee.id)
        if (!user || user.display_name !== employee.name) return null
        if (!user.enabled || !validOrganization(user.organization) || user.organization === 'unassigned') fail(403, '智能体账号已停用或组织无效，请联系管理员。')
        const loginAt = now()
        this.recordLastLogin(user.id, loginAt)
        user.last_login_at = loginAt
        const token = randomBytes(32).toString('base64url')
        const csrfToken = randomBytes(24).toString('base64url'), activationPending = activationRequired(user)
        const newSession = { userId: user.id, version: user.version, csrfToken, expires: Math.min(expires, Date.now() + (activationPending ? 600_000 : 28800_000)),
          source: 'company', upstream, employeeId: employee.id, companyServer, activationPending, companyExpires: expires }
        await this.commitSessions(next => { next.set(digest(token), newSession) })
        return { token, csrfToken, user: this.publicUser(user), expiresAt: newSession.expires }
      })
      if (fastResult) return fastResult
    }
    let newSession, token, loginUserId, loginAt
    return this.mutate(async users => {
      let user = users.find(row => row.auth_source === 'company' && row.employee_id === employee.id)
      let provisioned = false
      if (!user) {
        if (!validOrganization(employee.organization) || employee.organization === 'unassigned') fail(403, '你的公司账号还没有分配所属公司（横店或重庆），请联系管理员在人员管理中分配后再登录。')
        user = await this.companyUser(users, employee, employee.organization)
        provisioned = true
      }
      if (!user.enabled || !validOrganization(user.organization) || user.organization === 'unassigned') fail(403, '智能体账号已停用或组织无效，请联系管理员。')
      // 仅在首次自动建号执行异步工作区初始化后复核一次，老员工正常登录避免紧邻重复 /sso/session。
      if (provisioned) await this.company.verify(upstream, employee.id, companyServer)
      loginAt = now()
      loginUserId = user.id
      user.display_name = employee.name; user.last_login_at = loginAt
      token = randomBytes(32).toString('base64url')
      const csrfToken = randomBytes(24).toString('base64url'), activationPending = activationRequired(user)
      newSession = { userId: user.id, version: user.version, csrfToken, expires: Math.min(expires, Date.now() + (activationPending ? 600_000 : 28800_000)),
        source: 'company', upstream, employeeId: employee.id, companyServer, activationPending, companyExpires: expires }
      return { token, csrfToken, user: this.publicUser(user), expiresAt: newSession.expires }
    }, null, async () => {
      this.recordLastLogin(loginUserId, loginAt)
      await this.commitSessions(next => { next.set(digest(token), newSession) })
    })
  }
  async activateCompany(auth, code) {
    const initial = auth && this.authenticate(auth.token, { activation: true })
    if (!initial || initial.user.id !== auth.user.id || initial.version !== auth.version) fail(401, '登录已失效，请重新登录。')
    if (auth.source !== 'company' || !auth.activationPending) fail(400, '当前账号无需激活。')
    await this.serialize(async contended => {
      const reuseFresh = Boolean(!contended && this.consumeFreshVerification(auth))
      const current = reuseFresh ? this.authenticate(auth.token, { activation: true }) : await this.verifyActor(auth, { activation: true })
      if (!current || current.user.id !== auth.user.id || current.version !== auth.version) fail(401, '登录已失效，请重新登录。')
      const users = structuredClone(this.users), codes = structuredClone(this.activationCodes)
      const user = users.find(row => row.id === current.user.id)
      activate(user, codes, code)
      const temp = `${this.file}.${randomUUID()}.tmp`
      try {
        await writeFile(temp, JSON.stringify({ version: 2, users, activation_codes: codes }), { mode: 0o600, flag: 'wx' })
        await this.verifyActor(auth, { activation: true })
        await rename(temp, this.file)
      } catch (error) { await rm(temp, { force: true }); throw error }
      this.users = users; this.activationCodes = codes
      this.rebuildIndexes()
    })
    const result = await this.companyLogin({ employee: { id: auth.employeeId, name: this.user(auth.user.id).display_name }, upstream: auth.upstream, expires: auth.companyExpires })
    await this.logout(auth.token)
    return result
  }
  async revokeInQueue(id) {
    await this.commitSessions(next => {
      for (const [key, session] of next) if (id === null || session.userId === id) next.delete(key)
    })
    for (const fn of this.revoked) fn(id)
  }
  async revoke(id) {
    return this.serialize(() => this.revokeInQueue(id))
  }
  async logout(token) {
    return this.serialize(async () => {
      await this.commitSessions(next => { next.delete(digest(token)) })
      for (const fn of this.revoked) fn(null, token)
    })
  }
  async close() {
    await this.queue
    this.metaDb?.close()
  }
}
