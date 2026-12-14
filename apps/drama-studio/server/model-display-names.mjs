import { createHash, createHmac, randomBytes, randomUUID } from 'node:crypto'
import { mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { fail } from './accounts.mjs'
import { openControlPlaneDb } from './control-plane-db.mjs'

const BRAND_PROVIDER = 'jubao-models'
const defaults = [
  ['brand-text-1', 'text', 'gemini-pro-agent', '巨豹满血版 V1.1'],
  ['brand-text-2', 'text', 'gemini-3.8-flash-high', '巨豹满血版 V1.0'],
  ['brand-text-3', 'text', 'gpt-6.1-sol', '巨豹测试版 V2.1'],
  ['brand-text-4', 'text', 'gpt-6-astra', '巨豹测试版 V2.0'],
  ['brand-text-5', 'text', 'grok-4.7', '巨豹试用版 V3.0'],
  ['brand-image-1', 'image', 'doubao-seedream-5-5-261028', '巨豹生图 V1.0'],
  ['brand-image-2', 'image', 'wan2.7-image', '巨豹生图 V2.0']
].map(([id, kind, model, display_name]) => ({ id, kind, model, display_name, provider: '', visible: true }))
const legacyPrivateImageModels = ['gpt-image-2.5-sunburst', 'gemini-3.1-flash-image', 'gpt-image-2.6', 'gpt-image-2']
const rows = value => Array.isArray(value) ? value : []
const modelPattern = /^[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}$/
const providerPattern = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const slotPattern = /^brand-(text|image)-[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const field = kind => kind === 'image' ? 'image_models' : 'models'
const sha = text => createHash('sha256').update(text).digest('hex')
const hasModel = (target, kind, model) => rows(target?.[field(kind)]).includes(model)
const providerName = value => String(value || '').trim().replace(/^custom:/, '')

function validate(input) {
  if (!input || typeof input !== 'object' || Array.isArray(input) || Object.keys(input).some(key => key !== 'models') || !Array.isArray(input.models) || !input.models.length || input.models.length > 200) fail(400, '请保存完整的品牌模型列表，最多保留 200 个入口。')
  const seen = new Set()
  return input.models.map(row => {
    if (!row || typeof row !== 'object' || Array.isArray(row) || Object.keys(row).some(key => !['id', 'kind', 'model', 'provider', 'display_name', 'visible'].includes(key))
      || typeof row.id !== 'string' || !slotPattern.test(row.id) || !['text', 'image'].includes(row.kind) || !row.id.startsWith(`brand-${row.kind}-`) || typeof row.model !== 'string' || !modelPattern.test(row.model)
      || typeof row.provider !== 'string' || row.provider && !providerPattern.test(row.provider)
      || typeof row.display_name !== 'string' || !row.display_name.trim() || row.display_name.trim().length > 80 || /[\x00-\x1f\x7f]/.test(row.display_name)
      || typeof row.visible !== 'boolean' || seen.has(row.id)) fail(400, '品牌标识不可更改，请填写 1 至 80 个字符的显示名称并选择已接入模型。')
    seen.add(row.id)
    return { id: row.id, kind: row.kind, model: row.model, provider: row.provider, display_name: row.display_name.trim(), visible: row.visible }
  })
}

/** 品牌入口保持稳定；映射只决定下一次新建或主动切换使用的真实模型。 */
export class ModelDisplayNames {
  constructor(filename, secret, models, readEndpoints, bindingsDb = null) {
    this.filename = filename
    this.secret = secret
    this.models = models
    this.readEndpoints = readEndpoints
    this.queue = Promise.resolve()
    this.targets = []
    this.disabledTargets = []
    this.targetsExpiresAt = 0
    this.targetsInflight = null
    this.version = 1
    this.sessionFilename = path.join(path.dirname(filename), 'session-brand-bindings.json')
    this.bindingsDb = bindingsDb
    this.sessionBindings = new Map()
    this.historicalModels = new Set()
    this.upsertBindingStmt = this.bindingsDb?.db.prepare(`
      INSERT INTO session_brand_bindings (user_id, profile, stored, slot, model, provider)
      VALUES (?, ?, ?, ?, ?, ?)
      ON CONFLICT(user_id, profile, stored) DO UPDATE SET
        slot = excluded.slot,
        model = excluded.model,
        provider = excluded.provider
    `) ?? null
    this.deleteBindingStmt = this.bindingsDb?.db.prepare(
      'DELETE FROM session_brand_bindings WHERE user_id = ? AND profile = ? AND stored = ?'
    ) ?? null
    this.insertHistoricalModelStmt = this.bindingsDb?.db.prepare(
      'INSERT OR IGNORE INTO historical_brand_models (model) VALUES (?)'
    ) ?? null
  }
  static async open(dataDir, readEndpoints) {
    await mkdir(dataDir, { recursive: true, mode: 0o700 })
    const filename = path.join(dataDir, 'model-display-names.json')
    let data
    try { data = JSON.parse(await readFile(filename, 'utf8')) }
    catch (error) { if (error.code !== 'ENOENT') throw error }
    const bindingsDb = openControlPlaneDb(path.join(dataDir, 'session-brand-bindings.sqlite'))
    try {
      bindingsDb.db.exec(`
        CREATE TABLE IF NOT EXISTS session_brand_bindings (
          user_id TEXT NOT NULL,
          profile TEXT NOT NULL,
          stored TEXT NOT NULL,
          slot TEXT NOT NULL,
          model TEXT NOT NULL,
          provider TEXT NOT NULL,
          PRIMARY KEY (user_id, profile, stored)
        );
        CREATE TABLE IF NOT EXISTS historical_brand_models (
          model TEXT PRIMARY KEY
        );
      `)
    } catch (error) {
      bindingsDb.close()
      throw error
    }
    let result
    try {
      if (data) {
        if (data.version !== 1 || typeof data.secret !== 'string' || !/^[a-f0-9]{64}$/.test(data.secret)) throw new Error('品牌模型配置无效。')
        result = new ModelDisplayNames(filename, data.secret, validate({ models: data.models }), readEndpoints, bindingsDb)
      } else {
        result = new ModelDisplayNames(filename, randomBytes(32).toString('hex'), defaults.map(row => ({ ...row })), readEndpoints, bindingsDb)
        await result.persist(result.models)
      }
      // 平滑一次性迁移既有 session-brand-bindings.json 到本地 SQLite WAL（原文件不删除且一旦迁完永不再回读覆盖）。
      const migration = await bindingsDb.shouldMigrateLegacyJson(result.sessionFilename, 'session-brand-bindings')
      if (migration.needed) {
        const bindings = JSON.parse(migration.raw)
        if (!Array.isArray(bindings) || bindings.some(row => !row || ['user', 'profile', 'stored', 'slot', 'model', 'provider'].some(key => typeof row[key] !== 'string') || !result.models.some(slot => slot.id === row.slot && slot.kind === 'text'))) throw new Error('会话品牌记录无效。')
        bindingsDb.transaction(() => {
          for (const row of bindings) {
            result.upsertBindingStmt.run(row.user, row.profile, row.stored, row.slot, row.model, row.provider)
            result.insertHistoricalModelStmt.run(row.model)
          }
          bindingsDb.markLegacyJsonMigrated('session-brand-bindings', migration)
        })
      }
      const savedRows = bindingsDb.db.prepare('SELECT user_id, profile, stored, slot, model, provider FROM session_brand_bindings').all()
      result.sessionBindings = new Map(savedRows.map(row => {
        const item = {
          user: String(row.user_id),
          profile: String(row.profile),
          stored: String(row.stored),
          slot: String(row.slot),
          model: String(row.model),
          provider: String(row.provider)
        }
        return [JSON.stringify([item.user, item.profile, item.stored]), item]
      }))
      const historicalRows = bindingsDb.db.prepare('SELECT model FROM historical_brand_models').all()
      result.historicalModels = new Set([
        ...historicalRows.map(row => String(row.model)),
        ...[...result.sessionBindings.values()].map(row => row.model)
      ])
      return result
    } catch (error) {
      bindingsDb.close()
      throw error
    }
  }
  invalidateTargets() {
    this.targetsGeneration = (this.targetsGeneration || 0) + 1
    this.targetsExpiresAt = 0
    this.targetsInflight = null
    this.version++
  }
  parseEndpointTargets(endpoints) {
    const all = rows(endpoints).map(row => ({ provider: String(row.id || ''), provider_name: String(row.name || '模型接入'),
      models: rows(row.models).filter(value => typeof value === 'string' && modelPattern.test(value)),
      image_models: rows(row.image_models).filter(value => typeof value === 'string' && modelPattern.test(value)), is_current: row.is_current === true, enabled: row.enabled !== false }))
      .filter(row => providerPattern.test(row.provider))
    // 员工配置不含已停用接入；绑定、路由和可选列表只认已启用的接入，停用接入仅用于提示和脱敏。
    return { active: all.filter(row => row.enabled), disabled: all.filter(row => !row.enabled) }
  }
  async loadFreshTargets() {
    this.targetsGeneration = (this.targetsGeneration || 0) + 1
    const gen = this.targetsGeneration
    this.targetsInflight = null
    const snapshot = this.parseEndpointTargets(await this.readEndpoints())
    if (gen === this.targetsGeneration) {
      this.targets = snapshot.active
      this.disabledTargets = snapshot.disabled
      this.targetsExpiresAt = Date.now() + 10_000
      this.version++
    }
    return snapshot
  }
  async refreshTargets({ force = false } = {}) {
    this.targetsGeneration ??= 0
    if (force) {
      return (await this.loadFreshTargets()).active
    }
    if (this.targetsExpiresAt > Date.now()) return this.targets
    if (this.targetsInflight?.gen === this.targetsGeneration) return this.targetsInflight.promise
    const gen = this.targetsGeneration
    const promise = (async () => {
      const { active, disabled } = this.parseEndpointTargets(await this.readEndpoints())
      if (gen !== this.targetsGeneration) {
        return this.refreshTargets()
      }
      this.targets = active
      this.disabledTargets = disabled
      this.targetsExpiresAt = Date.now() + 10_000
      this.version++
      return this.targets
    })().finally(() => {
      if (this.targetsInflight?.promise === promise) this.targetsInflight = null
    })
    this.targetsInflight = { gen, promise }
    return promise
  }
  resolved(slot, targets = this.targets) {
    if (slot.provider) return slot
    const candidates = targets.filter(target => hasModel(target, slot.kind, slot.model))
    return candidates.length === 1 ? { ...slot, provider: candidates[0].provider } : slot
  }
  /** 模型配置的串行区：接入启停、接入编辑与品牌改绑各自的“读最新配置—核对—写入”在此依次完成，
   *  两个页面同时操作时，后提交的一方按前一方写入后的配置重新核对，员工不会因此失去全部文字入口。 */
  exclusive(fn) {
    const run = (this.configQueue ?? Promise.resolve()).then(fn)
    this.configQueue = run.catch(() => {})
    return run
  }
  /** 变更接入前评估影响：停用（enabled:false）或改模型列表后员工不能失去全部文字入口；受影响的可见入口会暂时隐藏。 */
  async changeImpact(provider, patch = {}) {
    const { active: currentTargets } = await this.loadFreshTargets()
    const remaining = currentTargets.flatMap(target => target.provider !== provider ? [target]
      : patch.enabled === false ? [] : [{ ...target, ...(patch.models ? { models: patch.models } : {}), ...(patch.image_models ? { image_models: patch.image_models } : {}) }])
    const reachable = (slot, targets) => hasModel(targets.find(target => target.provider === this.resolved(slot, targets).provider), slot.kind, slot.model)
    const visible = this.models.filter(slot => slot.visible)
    if (!visible.some(slot => slot.kind === 'text' && reachable(slot, remaining))) {
      return { blocked: patch.enabled === false
        ? '停用后员工将没有可用的文字模型入口。请先在下方品牌入口中把至少一个文字入口绑定到其他已启用的接入。'
        : '保存后员工将没有可用的文字模型入口：品牌入口绑定的模型不在这个接入的新模型列表中。请保留该模型，或先把文字入口改绑到其他已启用的接入。' }
    }
    return { hidden: visible.filter(slot => reachable(slot, currentTargets) && !reachable(slot, remaining)).map(slot => slot.display_name) }
  }
  async disableImpact(provider) { return this.changeImpact(provider, { enabled: false }) }
  list() {
    return { models: this.models.map(row => ({ ...this.resolved(row) })),
      targets: this.targets.map(({ is_current, enabled, ...target }) => target),
      disabled_targets: this.disabledTargets.map(({ provider, provider_name }) => ({ provider, provider_name })) }
  }
  privateNames() {
    return [...new Set([...defaults.map(row => row.model), ...legacyPrivateImageModels, ...this.models.map(row => row.model),
      ...[...this.targets, ...this.disabledTargets].flatMap(row => [...row.models, ...row.image_models]),
      ...this.historicalModels])].filter(value => value.length >= 5 && /[\d._:/-]/.test(value))
  }
  async persist(models, authorize = () => {}) {
    const pending = this.queue.catch(() => {}).then(async () => {
      authorize()
      const temporary = this.filename + '.' + randomUUID() + '.tmp'
      try {
        await writeFile(temporary, JSON.stringify({ version: 1, secret: this.secret, models }) + '\n', { flag: 'wx', mode: 0o600 })
        authorize()
        await rename(temporary, this.filename)
        this.models = models
        this.version++
      } finally { await unlink(temporary).catch(error => { if (error.code !== 'ENOENT') throw error }) }
    })
    this.queue = pending
    await pending
  }
  async save(input, authorize) {
    const previous = this.models
    const models = validate(input)
    if (this.models.some(existing => !models.some(row => row.id === existing.id))) fail(400, '请保留已有入口记录，使用删除按钮下架入口。')
    const { active: activeTargets, disabled: disabledTargets } = await this.loadFreshTargets()
    for (const row of models) {
      const existing = this.models.find(value => value.id === row.id)
      const target = activeTargets.find(value => value.provider === row.provider)
      // 尚未接入的默认入口可保持原样；任何改绑都必须指向当前接入目录中的具体模型。
      const unchangedUnbound = existing && !row.provider && !existing.provider && row.model === existing.model
      const unchangedHidden = existing && !row.visible && row.provider === existing.provider && row.model === existing.model
      if (!unchangedUnbound && !unchangedHidden && !hasModel(target, row.kind, row.model)) {
        const paused = disabledTargets.find(value => value.provider === row.provider)
        fail(400, paused ? `「${row.display_name}」绑定的模型接入「${paused.provider_name}」已停用，员工看不到这个入口。请改选已启用的接入，或删除该入口后再保存。` : '请选择当前已接入的模型；同名模型有多个接入时需要指定接入。')
      }
    }
    if (!models.some(row => row.visible && row.kind === 'text' && hasModel(activeTargets.find(target => target.provider === this.resolved(row, activeTargets).provider), 'text', row.model))) fail(400, '至少保留一个已接入的文字模型入口。')
    await this.persist(models, () => {
      authorize?.()
      if (this.models !== previous) fail(409, '品牌入口已被其他页面修改，请刷新目录后重试。')
    })
  }
  route(user, catalog, slot) {
    const resolved = this.resolved(slot)
    if (!resolved.provider) return null
    const target = this.targets.find(row => row.provider === resolved.provider)
    if (!hasModel(target, slot.kind, slot.model)) return null
    const workerProvider = target.is_current ? 'studio-inference' : 'studio-model-' + sha('provider-' + sha(target.provider).slice(0, 24)).slice(0, 16)
    const names = user.role === 'super_admin' ? [target.provider, 'custom:' + target.provider] : [workerProvider, 'custom:' + workerProvider, target.provider, 'custom:' + target.provider]
    const candidates = rows(catalog?.providers).filter(row => names.includes(row.slug) || rows(row.aliases).some(alias => names.includes(alias)))
    const row = candidates.find(row => hasModel(row, slot.kind, slot.model))
    return row ? { model: slot.model, provider: row.slug } : null
  }
  defaultModel(user, catalog) {
    const text = this.models.filter(slot => slot.visible && slot.kind === 'text' && this.route(user, catalog, slot))
    return (text.find(slot => slot.id === 'brand-text-1') || text[0])?.id || ''
  }
  async catalog(user, native) {
    await this.refreshTargets()
    const available = this.models.filter(slot => slot.visible).map(slot => ({ slot, route: this.route(user, native, slot) })).filter(row => row.route)
    const text = available.filter(row => row.slot.kind === 'text'), images = available.filter(row => row.slot.kind === 'image')
    return { model: this.defaultModel(user, native), provider: BRAND_PROVIDER, providers: [{
      slug: BRAND_PROVIDER, aliases: [], name: '巨豹创作模型', authenticated: true,
      models: text.map(row => row.slot.id), image_models: images.map(row => row.slot.id), image_model: images[0]?.slot.id || '',
      display_names: Object.fromEntries(text.map(({ slot }) => [slot.id, slot.display_name])),
      image_display_names: Object.fromEntries(images.map(({ slot }) => [slot.id, slot.display_name])),
      capabilities: Object.fromEntries(text.map(({ slot, route }) => [slot.id, native.providers.find(row => row.slug === route.provider)?.capabilities?.[route.model] || {}]))
    }] }
  }
  selection(user, catalog, kind, selection) {
    if (!selection.model && !selection.provider) return selection
    if (selection.provider && selection.provider !== BRAND_PROVIDER) fail(403, '请选择当前工作区提供的品牌模型。')
    const slot = this.models.find(row => row.id === selection.model && row.kind === kind && row.visible)
    const route = slot && this.route(user, catalog, slot)
    if (!route) fail(403, '所选品牌模型暂不可用，请刷新模型目录后重试。')
    return { ...selection, ...route }
  }
  binding(user, value, catalog) {
    const model = value?.model
    if (typeof model !== 'string' || !model) return undefined
    const requested = providerName(value?.provider)
    const candidates = this.models.filter(slot => slot.kind === 'text' && slot.visible && slot.model === model)
    return candidates.find(slot => {
      const route = this.route(user, catalog, slot)
      const row = rows(catalog?.providers).find(row => row.slug === route?.provider)
      if (route?.model !== model) return false
      if (!requested || requested === 'custom') return true
      return providerName(route.provider) === requested || rows(row?.aliases).some(alias => providerName(alias) === requested)
    })?.id || (candidates.length === 1 && !rows(catalog?.providers).length ? candidates[0].id : undefined)
  }
  sessionSlot(user, stored, info) {
    const row = this.sessionBindings.get(JSON.stringify([user.id, user.profile, stored]))
    const slot = row && this.models.find(item => item.id === row.slot && item.kind === 'text')
    return slot && slot.model === row.model && (!info?.model || row.model === info.model) ? slot.id : undefined
  }
  legacySlotForModel(model) {
    if (typeof model !== 'string' || !model) return undefined
    return defaults.find(slot => slot.kind === 'text' && slot.model === model)?.id
  }
  async rememberSession(user, stored, slot, info) {
    if (!slot || !this.models.some(row => row.id === slot) || !info?.model) return
    const key = JSON.stringify([user.id, user.profile, stored])
    const value = { user: user.id, profile: user.profile, stored, slot, model: info.model, provider: String(info.provider || '').replace(/^custom:/, '') }
    // 单行 SQLite WAL 事务同步提交：消除 635KB 整文件重写与全量 Map 克隆，同时按调用顺序精确保持 A→B→A 回切。
    const current = this.sessionBindings.get(key)
    if (current && current.slot === value.slot && current.model === value.model && current.provider === value.provider) return
    if (this.bindingsDb && !this.bindingsDb.closed) {
      this.bindingsDb.transaction(() => {
        this.upsertBindingStmt.run(value.user, value.profile, value.stored, value.slot, value.model, value.provider)
        this.insertHistoricalModelStmt.run(value.model)
      })
    }
    this.sessionBindings.set(key, value)
    if (!this.historicalModels.has(value.model)) {
      this.historicalModels.add(value.model)
      this.version++
    }
  }
  /** 删会话时同步清理内存与 SQLite 中的品牌绑定记录，消除 sessionBindings 长期增长泄漏；保留历史模型脱敏集合。 */
  forgetSession(user, stored) {
    if (!user?.id || !user?.profile || typeof stored !== 'string' || !stored) return false
    const key = JSON.stringify([user.id, user.profile, stored])
    const existed = this.sessionBindings.delete(key)
    if (this.bindingsDb && !this.bindingsDb.closed) {
      this.bindingsDb.transaction(() => {
        this.deleteBindingStmt.run(user.id, user.profile, stored)
      })
    }
    return existed
  }
  async close() {
    await this.queue
    this.bindingsDb?.close()
  }
  info(user, value, catalog, boundSlot) {
    const result = { ...value }
    if (typeof result.model === 'string' && result.model) {
      const slot = this.models.find(row => row.id === boundSlot)
        || this.models.find(row => row.id === this.binding(user, value, catalog))
        || this.models.find(row => row.kind === 'text' && row.model === result.model)
        || this.models.find(row => row.id === this.legacySlotForModel(result.model))
      result.model_display_name = slot?.display_name || '巨豹创作模型'
      result.model = slot?.id || 'history-model-' + createHmac('sha256', this.secret).update(JSON.stringify([user.id, result.model])).digest('hex').slice(0, 24)
    }
    if (typeof result.provider === 'string') result.provider = BRAND_PROVIDER
    return result
  }
}

export function createModelDisplayNamesService({ modelNames, store, onChanged }) {
  const authorize = auth => {
    const current = store.authenticate(auth.token)
    if (!current) fail(401, '登录已失效，请重新登录。')
    if (current.user.role !== 'super_admin') fail(403, '只有超级管理员可以修改品牌模型绑定。')
  }
  return { async handle(req, res, url, auth, input) {
    if (url.pathname !== '/studio/admin/model-names') return false
    authorize(auth)
    if (!['GET', 'POST'].includes(req.method)) fail(405, '此接口不支持该操作。')
    if (req.method === 'POST') { await modelNames.exclusive(() => modelNames.save(input, () => authorize(auth))); onChanged?.() }
    else await modelNames.refreshTargets()
    authorize(auth)
    res.statusCode = 200; res.setHeader('Content-Type', 'application/json; charset=utf-8')
    res.end(JSON.stringify(modelNames.list()))
    return true
  } }
}
