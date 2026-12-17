import { spawn, execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { randomBytes, randomUUID } from 'node:crypto'
import { mkdir, mkdtemp, rm, open, lstat, chmod } from 'node:fs/promises'
import path from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { fileURLToPath } from 'node:url'
import { WebSocket } from 'ws'
import { createInferenceBroker } from './inference-broker.mjs'
import { profileProvisioner, inferenceRefresher } from './provision.mjs'
import { pythonInvocation, activePythonPath } from './python-runtime.mjs'
import { rememberModelOrigins } from './model-origins.mjs'

const exec = promisify(execFile)
const here = path.dirname(fileURLToPath(import.meta.url))
const DEFAULT_IDLE_TIMEOUT_MS = 30 * 60_000
const DEFAULT_REAP_INTERVAL_MS = 60_000
const DEFAULT_MAX_CONCURRENT_STARTS = 4
const REFRESH_BATCH_CONCURRENCY = 4

const safeEnv = () => Object.fromEntries(['PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'TMPDIR', 'LANG', 'LC_ALL']
  .filter(key => process.env[key] !== undefined).map(key => [key, process.env[key]]))
const stopTree = (child, signal) => {
  if (!child.pid) return
  try { process.kill(-child.pid, signal) } catch (error) { if (error.code !== 'ESRCH') throw error }
}

/** 有界并发执行器，避免配置刷新或批量操作瞬间拉满宿主 CPU/子进程。 */
async function runWithConcurrency(items, limit, worker) {
  if (!items.length) return
  const concurrency = Math.max(1, Math.min(limit, items.length))
  let cursor = 0
  await Promise.all(Array.from({ length: concurrency }, async () => {
    while (true) {
      const index = cursor++
      if (index >= items.length) return
      await worker(items[index])
    }
  }))
}

/**
 * 故障关闭式运行态探针：回收空闲员工容器前直连其内部 WS 核实
 * 0 个非空闲运行回合 AND 0 个活跃后台子任务，任何异常/超时均判为不可回收。
 */
async function defaultProbeWorkerIdle(worker) {
  if (!worker?.endpoint || !worker?.token) return false
  const wsUrl = new URL('/api/ws', worker.endpoint)
  wsUrl.protocol = 'ws:'
  wsUrl.searchParams.set('token', worker.token)
  const socket = new WebSocket(wsUrl, { handshakeTimeout: 5000, maxPayload: 4 * 1024 * 1024, perMessageDeflate: false })
  const pending = new Map()
  const failAll = () => {
    for (const waiter of pending.values()) waiter.reject(new Error('probe closed'))
    pending.clear()
  }
  socket.on('message', raw => {
    for (const line of raw.toString().split('\n').filter(Boolean)) {
      let frame
      try { frame = JSON.parse(line) } catch { socket.terminate(); return }
      if (!frame.method && pending.has(frame.id)) {
        const waiter = pending.get(frame.id)
        pending.delete(frame.id)
        waiter.resolve(frame)
      }
    }
  })
  socket.on('close', failAll)
  socket.on('error', failAll)
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('probe timeout')), 5000)
      timer.unref()
      socket.once('open', () => { clearTimeout(timer); resolve() })
      socket.once('error', err => { clearTimeout(timer); reject(err) })
      socket.once('close', () => { clearTimeout(timer); reject(new Error('probe closed')) })
    })
    const call = method => new Promise((resolve, reject) => {
      const id = 'reap-probe:' + randomUUID()
      const timer = setTimeout(() => { pending.delete(id); reject(new Error('rpc timeout')) }, 5000)
      timer.unref()
      pending.set(id, {
        resolve: frame => { clearTimeout(timer); resolve(frame) },
        reject: err => { clearTimeout(timer); reject(err) }
      })
      socket.send(JSON.stringify({ jsonrpc: '2.0', id, method, params: { profile: worker.profile || 'default' } }))
    })
    const activeReply = await call('session.active_list')
    const sessions = activeReply?.result?.sessions
    if (activeReply?.error || !Array.isArray(sessions)) return false
    if (sessions.some(row => row?.status !== 'idle')) return false
    const delegationReply = await call('delegation.status')
    const delegations = delegationReply?.result?.active
    if (delegationReply?.error || !Array.isArray(delegations)) return false
    return delegations.length === 0
  } catch {
    return false
  } finally {
    socket.terminate()
  }
}

/**
 * 仅在员工容器彻底退出、确认无活跃连接/新启动且 WAL 非空时执行可选静默 TRUNCATE；
 * busy_timeout=0 确保一旦存在任何并发打开句柄（离线查看/运维采集）立即放弃跳过，严禁破坏 B-tree。
 */
async function maybeTruncateIdleStateDb(home) {
  if (!home || typeof home !== 'string') return false
  const dbPath = path.join(home, 'state.db')
  const walPath = `${dbPath}-wal`
  let dbInfo, walInfo
  try {
    ;[dbInfo, walInfo] = await Promise.all([lstat(dbPath), lstat(walPath)])
  } catch {
    return false
  }
  if (!dbInfo.isFile() || dbInfo.isSymbolicLink() || !walInfo.isFile() || walInfo.isSymbolicLink() || walInfo.size === 0) {
    return false
  }
  let db
  try {
    db = new DatabaseSync(dbPath)
    db.exec('PRAGMA synchronous = FULL;')
    db.exec('PRAGMA busy_timeout = 0;')
    const row = db.prepare('PRAGMA wal_checkpoint(TRUNCATE);').get()
    return Number(row?.busy ?? 1) === 0
  } catch {
    return false
  } finally {
    try { db?.close() } catch { /* 静默忽略关闭异常 */ }
    for (const filePath of [dbPath, walPath, `${dbPath}-shm`]) {
      try {
        const info = await lstat(filePath)
        if (info.isFile() && !info.isSymbolicLink()) await chmod(filePath, 0o600)
      } catch { /* 文件不存在或不可达时静默忽略 */ }
    }
  }
}

/** 每个非超级管理员使用独立进程树；无法建立隔离时不回退到共享后端。 */
export class WorkerPool {
  constructor({
    repoRoot,
    hermesHome,
    settingsLoader,
    linuxWorkerImage,
    linuxWorkerMemory,
    linuxWorkerMemorySwap,
    linuxWorkerCpus,
    nativeRuntime,
    ipcRoot,
    idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS,
    reapIntervalMs = DEFAULT_REAP_INTERVAL_MS,
    maxConcurrentStarts = DEFAULT_MAX_CONCURRENT_STARTS,
    isProfileBusy = null,
    probeWorkerIdle = null,
    onWorkerExit = null,
    truncateOnIdleExit = true
  }) {
    this.repoRoot = path.resolve(repoRoot)
    this.home = hermesHome
    this.settingsLoader = settingsLoader
    this.linuxWorkerImage = linuxWorkerImage
    this.linuxWorkerMemory = linuxWorkerMemory
    this.linuxWorkerMemorySwap = linuxWorkerMemorySwap
    this.linuxWorkerCpus = linuxWorkerCpus
    // 发布目录才是当前代码的权威来源。部署配置可能跨 release 保留，
    // 不能让旧 pythonPath 把 worker 的模块导入切回过期版本。
    this.nativeRuntime = nativeRuntime ? { ...nativeRuntime, pythonPath: activePythonPath(this.repoRoot) } : nativeRuntime
    if (ipcRoot !== undefined && (typeof ipcRoot !== 'string' || !path.isAbsolute(ipcRoot))) throw new Error('员工通信目录必须使用绝对路径。')
    this.ipcRoot = ipcRoot
    this.idleTimeoutMs = Number.isFinite(idleTimeoutMs) && idleTimeoutMs > 0 ? idleTimeoutMs : 0
    this.reapIntervalMs = Number.isFinite(reapIntervalMs) && reapIntervalMs > 0 ? reapIntervalMs : DEFAULT_REAP_INTERVAL_MS
    this.maxConcurrentStarts = Number.isInteger(maxConcurrentStarts) && maxConcurrentStarts >= 1 ? maxConcurrentStarts : DEFAULT_MAX_CONCURRENT_STARTS
    this.isProfileBusy = typeof isProfileBusy === 'function' ? isProfileBusy : null
    this.probeWorkerIdle = typeof probeWorkerIdle === 'function' ? probeWorkerIdle : defaultProbeWorkerIdle
    this.onWorkerExit = typeof onWorkerExit === 'function' ? onWorkerExit : null
    this.truncateOnIdleExit = truncateOnIdleExit !== false
    this.workers = new Map()
    this.pending = new Map()
    this.startFailures = new Map()
    this.scopeOwners = new Map()
    this.generations = new Map()
    this.revoking = new Map()
    this.reaping = new Map()
    this.startingChildren = new Map()
    this.stopping = new WeakMap()
    this.lastActivity = new Map()
    this.activeConnections = new Map()
    this.activeStarts = 0
    this.startWaiters = []
    this.reapTimer = null
    this.reapInProgress = false
    this.initializing = null
    this.broker = null
    this.closed = false
    this.provision = profileProvisioner(repoRoot, hermesHome, async profile => {
      const generation = this.generations.get(profile) || 0
      await this.initialize()
      this.assertGeneration(profile, generation)
      return this.broker.scope(profile)
    }, nativeRuntime)
    this.refresh = inferenceRefresher(repoRoot, hermesHome, profile => {
      if (this.closed || this.revoking.has(profile)) throw new Error('账号工作进程已撤销。')
      return this.broker.scope(profile)
    }, nativeRuntime)
    this.defaultRefresh = this.refresh
  }
  setLifecycleHooks({ isProfileBusy, onWorkerExit, snapshotUnknownStates, resolveUnknownStates } = {}) {
    if (typeof isProfileBusy === 'function') this.isProfileBusy = isProfileBusy
    if (typeof onWorkerExit === 'function') this.onWorkerExit = onWorkerExit
    if (typeof snapshotUnknownStates === 'function') this.snapshotUnknownStates = snapshotUnknownStates
    if (typeof resolveUnknownStates === 'function') this.resolveUnknownStates = resolveUnknownStates
  }
  touch(profile) {
    if (typeof profile === 'string' && profile) this.lastActivity.set(profile, Date.now())
  }
  connectionOpened(profile) {
    if (typeof profile !== 'string' || !profile) return
    this.activeConnections.set(profile, (this.activeConnections.get(profile) || 0) + 1)
    this.touch(profile)
  }
  connectionClosed(profile) {
    if (typeof profile !== 'string' || !profile) return
    const next = (this.activeConnections.get(profile) || 0) - 1
    if (next <= 0) this.activeConnections.delete(profile)
    else this.activeConnections.set(profile, next)
    this.touch(profile)
  }
  ensureReaperTimer() {
    if (this.closed || this.reapTimer || !this.idleTimeoutMs) return
    this.reapTimer = setInterval(() => {
      void this.reapIdleWorkers().catch(() => {})
    }, this.reapIntervalMs)
    this.reapTimer.unref()
  }
  acquireStartSlot(profile, generation) {
    this.assertGeneration(profile, generation)
    if (this.activeStarts < this.maxConcurrentStarts) {
      this.activeStarts++
      return Promise.resolve()
    }
    return new Promise((resolve, reject) => {
      this.startWaiters.push({ profile, generation, resolve, reject })
    })
  }
  releaseStartSlot() {
    this.activeStarts = Math.max(0, this.activeStarts - 1)
    while (this.activeStarts < this.maxConcurrentStarts && this.startWaiters.length > 0) {
      const waiter = this.startWaiters.shift()
      if (this.closed) {
        waiter.reject(new Error('创作服务已关闭。'))
        continue
      }
      if ((this.generations.get(waiter.profile) || 0) !== waiter.generation) {
        waiter.reject(new Error('账号权限已撤销，请重新登录。'))
        continue
      }
      this.activeStarts++
      waiter.resolve()
    }
  }
  rejectStartWaiters(profile, error) {
    if (!this.startWaiters.length) return
    const remaining = []
    for (const waiter of this.startWaiters) {
      if (profile === null || waiter.profile === profile) waiter.reject(error)
      else remaining.push(waiter)
    }
    this.startWaiters = remaining
  }
  homeFor(user) {
    if (!/^studio-[a-f0-9]{20}$/.test(user.profile)) throw new Error('账号创作目录无效。')
    return path.join(this.home, 'studio-workers', user.profile)
  }
  async readSettings() {
    let settings
    try {
      if (this.settingsLoader) settings = await this.settingsLoader()
      else {
        const invocation = pythonInvocation(this.repoRoot, this.home, path.join(here, 'worker-settings.py'), [this.home, ...(this.nativeRuntime ? ['--native-runtime'] : [])], this.nativeRuntime)
        const result = await exec(invocation.command, invocation.args, {
          cwd: this.repoRoot, env: invocation.env, timeout: 120_000, maxBuffer: 1024 * 1024
        })
        settings = JSON.parse(result.stdout.trim().split('\n').at(-1))
      }
      // 仅保留来源用于正文脱敏；轮换前的地址仍可能出现在历史记录中。
      const origins = [settings, ...(settings.providers || [])].map(row => new URL(row.baseUrl).origin)
      const update = (this.originsUpdate ?? Promise.resolve()).catch(() => {}).then(async () => {
        // 展示元数据不可写时隐藏全部地址，不能阻断有效的创作模型配置。
        this.modelServiceOrigins = await rememberModelOrigins(this.home, origins).catch(() => null)
      })
      this.originsUpdate = update
      await update
      return settings
    } catch { throw new Error('无法读取员工创作模型连接。') }
  }
  refreshModels() {
    const pending = (this.modelRefresh ?? Promise.resolve()).catch(() => {}).then(async () => {
      await this.initialize()
      const settings = await this.readSettings()
      if (this.closed) throw new Error('创作服务已关闭。')
      this.broker.updateProviders(settings.providers || [], settings)
      this.modelsGeneration = (this.modelsGeneration || 0) + 1
      settings.apiKey = ''
      for (const provider of settings.providers || []) provider.apiKey = ''
      // 跳过仍在冷启动中的 pending 员工（启动流程本身会读取最新配置），逐账号隔离执行并在全部完成后上报部分失败。
      const profiles = [...this.workers.keys()].filter(profile => !this.revoking.has(profile) && !this.pending.has(profile))
      const failedProfiles = []
      // 有界并发（4）批量刷新在线员工配置，避免同时拉起几十个 Python 子进程抖动宿主机。
      await runWithConcurrency(profiles, REFRESH_BATCH_CONCURRENCY, async profile => {
        if (this.closed || this.revoking.has(profile) || this.pending.has(profile)) return
        try {
          await this.refresh(profile)
        } catch (error) {
          failedProfiles.push(profile)
          console.error(`studio worker model refresh failed (${profile}):`, error?.message || 'unknown')
        }
      })
      if (failedProfiles.length) {
        throw new Error(`部分员工模型目录暂未刷新（${failedProfiles.length}个账号）。`)
      }
    })
    this.modelRefresh = pending
    return pending
  }
  async initialize() {
    if (this.closed) throw new Error('创作服务已关闭。')
    if (this.broker) return
    if (this.initializing) return this.initializing
    this.initializing = (async () => {
      if (!['darwin', 'linux'].includes(process.platform)) throw new Error('此主机尚未配置员工进程隔离。')
      if (process.platform === 'linux' && !/^(?:sha256:|[^\s]+@sha256:)[a-f0-9]{64}$/.test(this.linuxWorkerImage || '')) throw new Error('Linux 员工镜像必须配置固定 sha256 标识。')
      const settings = await this.readSettings()
      if (this.closed) throw new Error('创作服务已关闭。')
      this.runtime = this.nativeRuntime ?? { python: settings.python, pythonPath: settings.pythonPath, pythonPaths: settings.pythonPaths }
      let broker
      try {
        if (process.platform === 'linux') {
          this.ipcRoot ??= path.join(this.home, 'studio', 'worker-ipc')
          await mkdir(this.ipcRoot, { mode: 0o700, recursive: true })
          const info = await lstat(this.ipcRoot)
          if (!info.isDirectory() || info.isSymbolicLink() || info.mode & 0o077) throw new Error('员工通信目录未安全配置。')
          this.brokerIPC = await mkdtemp(path.join(this.ipcRoot, 'b-'))
          settings.unixSocket = path.join(this.brokerIPC, 'broker.sock')
          // Linux sockaddr_un 的 108 字节包含结尾空字节，中文路径需按 UTF-8 计长。
          if (Buffer.byteLength(settings.unixSocket, 'utf8') >= 108) throw new Error('员工通信目录过长，请将 ipcRoot 配置为较短的绝对路径。')
        }
        broker = await createInferenceBroker(settings)
      } catch (error) {
        if (this.brokerIPC) await rm(this.brokerIPC, { recursive: true, force: true })
        throw error
      }
      settings.apiKey = ''
      for (const provider of settings.providers || []) provider.apiKey = ''
      if (this.closed) {
        await broker.close()
        if (this.brokerIPC) await rm(this.brokerIPC, { recursive: true, force: true })
        throw new Error('创作服务已关闭。')
      }
      this.broker = broker
      this.ensureReaperTimer()
    })().finally(() => { this.initializing = null })
    return this.initializing
  }
  async get(user) {
    if (this.closed) throw new Error('创作服务已关闭。')
    const home = this.homeFor(user)
    this.touch(user.profile)
    const generation = this.generations.get(user.profile) || 0
    const cleanup = this.revoking.get(user.profile)
    if (cleanup) await cleanup
    const reaping = this.reaping.get(user.profile)
    if (reaping) await reaping
    this.assertGeneration(user.profile, generation)
    const existing = this.workers.get(user.profile)
    if (existing) {
      this.touch(user.profile)
      return existing
    }
    if (this.pending.has(user.profile)) return this.pending.get(user.profile)
    const previous = this.startFailures.get(user.profile)
    if (previous && previous.retryAt > Date.now()) {
      throw Object.assign(new Error('员工创作服务启动未完成，请稍后重连。'), {
        status: 503, retryAfterSeconds: Math.ceil((previous.retryAt - Date.now()) / 1000)
      })
    }
    const promise = this.start(user, home, generation).then(worker => {
      this.startFailures.delete(user.profile)
      this.touch(user.profile)
      this.ensureReaperTimer()
      return worker
    }, error => {
      if (!this.closed && (this.generations.get(user.profile) || 0) === generation) {
        const attempts = (previous?.attempts || 0) + 1
        this.startFailures.set(user.profile, { attempts, retryAt: Date.now() + Math.min(60_000, 5000 * 2 ** Math.min(attempts - 1, 4)) })
      }
      throw error
    }).finally(() => { if (this.pending.get(user.profile) === promise) this.pending.delete(user.profile) })
    this.pending.set(user.profile, promise)
    return promise
  }
  assertGeneration(profile, generation) {
    if (this.closed) throw new Error('创作服务已关闭。')
    if ((this.generations.get(profile) || 0) !== generation) throw new Error('账号权限已撤销，请重新登录。')
  }
  stopChild(child) {
    if (!child) return Promise.resolve()
    if (this.stopping.has(child)) return this.stopping.get(child)
    const stopped = new Promise(resolve => {
      let finished = false
      const finish = () => {
        if (finished) return
        finished = true; clearTimeout(timer); child.off('exit', finish); stopTree(child, 'SIGKILL'); resolve()
      }
      const timer = setTimeout(finish, 5000)
      if (child.exitCode !== null || child.signalCode !== null) { finish(); return }
      child.once('exit', finish)
      stopTree(child, 'SIGTERM')
    })
    this.stopping.set(child, stopped)
    return stopped
  }
  /**
   * 安全空闲回收（Idle Reaper）：
   * 仅回收满足「超过空闲阈值 AND 0 个活跃 WS 连接 AND 0 个活跃 running 回合/后台子任务」的员工容器；
   * 优雅 SIGTERM 退出期间仅允许容器自身执行 PASSIVE 关闭，彻底停机确认无句柄后才做可选静默 TRUNCATE。
   */
  async reapIdleWorkers({ now = Date.now() } = {}) {
    if (this.closed || !this.idleTimeoutMs || this.reapInProgress) return []
    this.reapInProgress = true
    const reaped = []
    try {
      for (const [profile, worker] of [...this.workers.entries()]) {
        if (this.closed) break
        if (this.pending.has(profile) || this.revoking.has(profile) || this.reaping.has(profile)) continue
        if ((this.activeConnections.get(profile) || 0) > 0 || this.isProfileBusy?.(profile)) continue
        const seenBeforeProbe = this.lastActivity.get(profile) ?? worker.startedAt ?? 0
        if (now - seenBeforeProbe < this.idleTimeoutMs) continue
        const unknownSnap = this.snapshotUnknownStates?.(profile)

        // 向容器内部运行时发起故障关闭式探针，绝不中断任何在途创作或后台委派。
        const runtimeIdle = await Promise.resolve(this.probeWorkerIdle(worker, profile)).catch(() => false)
        if (!runtimeIdle) {
          this.touch(profile)
          continue
        }

        const seenAfterProbe = this.lastActivity.get(profile) ?? worker.startedAt ?? 0
        if (
          this.closed
          || this.workers.get(profile) !== worker
          || this.pending.has(profile)
          || this.revoking.has(profile)
          || this.reaping.has(profile)
          || (this.activeConnections.get(profile) || 0) > 0
          || this.isProfileBusy?.(profile)
          || seenAfterProbe !== seenBeforeProbe
        ) {
          continue
        }
        // 原生只读探针已确认空闲且无委派，按同代次安全清理遗留的断连未知态后再优雅停机。
        if (unknownSnap) this.resolveUnknownStates?.(profile, unknownSnap)

        const task = (async () => {
          this.workers.delete(profile)
          await this.stopChild(worker.child)
          this.onWorkerExit?.(profile)
          if (
            this.truncateOnIdleExit
            && !this.closed
            && !this.workers.has(profile)
            && !this.pending.has(profile)
            && !this.revoking.has(profile)
            && (this.activeConnections.get(profile) || 0) === 0
          ) {
            await maybeTruncateIdleStateDb(worker.home)
          }
        })().finally(() => {
          if (this.reaping.get(profile) === task) this.reaping.delete(profile)
        })
        this.reaping.set(profile, task)
        await task
        reaped.push(profile)
      }
      return reaped
    } finally {
      this.reapInProgress = false
    }
  }
  revoke(profile) {
    this.startFailures.delete(profile)
    this.generations.set(profile, (this.generations.get(profile) || 0) + 1)
    this.rejectStartWaiters(profile, new Error('账号权限已撤销，请重新登录。'))
    this.scopeOwners.delete(profile)
    this.broker?.revoke(profile)
    const existing = this.revoking.get(profile)
    if (existing) return existing
    const worker = this.workers.get(profile)
    this.workers.delete(profile)
    const pending = this.pending.get(profile)
    const reaping = this.reaping.get(profile)
    const children = [...new Set([worker?.child, this.startingChildren.get(profile)].filter(Boolean))]
    const cleanup = (async () => {
      await Promise.allSettled([
        ...(pending ? [pending] : []),
        ...(reaping ? [reaping] : []),
        ...children.map(child => this.stopChild(child))
      ])
      this.onWorkerExit?.(profile)
    })().finally(() => { if (this.revoking.get(profile) === cleanup) this.revoking.delete(profile) })
    this.revoking.set(profile, cleanup)
    return cleanup
  }
  async start(user, home, generation) {
    await this.initialize()
    this.assertGeneration(user.profile, generation)
    // 冷启动并发闸门：早高峰几十人同时登录时限制并行冷启容器数（默认 4），防止拉爆宿主机 CPU。
    await this.acquireStartSlot(user.profile, generation)
    try {
      this.assertGeneration(user.profile, generation)
      const scopeOwner = Symbol(user.profile)
      this.scopeOwners.set(user.profile, scopeOwner)
      const releaseScope = () => {
        if (this.scopeOwners.get(user.profile) !== scopeOwner) return
        this.scopeOwners.delete(user.profile)
        this.broker?.revoke(user.profile)
      }
      let log, inlineInference = null, inlineModelsGen = 0
      try {
        const directory = await lstat(home)
        this.assertGeneration(user.profile, generation)
        if (!directory.isDirectory() || directory.isSymbolicLink() || directory.mode & 0o077) throw new Error('账号创作目录未安全配置。')
        if (this.refresh === this.defaultRefresh && !this.settingsLoader) {
          if (this.closed || this.revoking.has(user.profile)) throw new Error('账号工作进程已撤销。')
          inlineModelsGen = this.modelsGeneration || 0
          inlineInference = this.broker.scope(user.profile)
        } else {
          inlineModelsGen = this.modelsGeneration || 0
          await this.refresh(user.profile)
        }
        this.assertGeneration(user.profile, generation)
        const logs = path.join(this.home, 'studio', 'worker-logs')
        await mkdir(logs, { mode: 0o700, recursive: true })
        this.assertGeneration(user.profile, generation)
        log = await open(path.join(logs, `${user.profile}.log`), 'a', 0o600)
        this.assertGeneration(user.profile, generation)
      } catch (error) { await log?.close(); releaseScope(); throw error }
      const token = randomBytes(32).toString('base64url')
      const child = spawn(this.runtime.python, [path.join(here, 'worker-launch.py')], {
        cwd: this.repoRoot, env: { ...safeEnv(), PYTHONPATH: this.runtime.pythonPath, PYTHONDONTWRITEBYTECODE: '1',
          ...(this.nativeRuntime ? { HERMES_HOME: this.home, HERMES_RUNTIME_DIR: this.nativeRuntime.runtimeDir, PYTHONNOUSERSITE: '1' } : {}) },
        stdio: ['pipe', 'pipe', log.fd], detached: true
      })
      this.startingChildren.set(user.profile, child)
      let ended = false, spawnError = false, worker
      child.once('error', () => { spawnError = true })
      child.once('exit', () => {
        ended = true
        if (worker && this.workers.get(user.profile) === worker) this.workers.delete(user.profile)
        if (this.startingChildren.get(user.profile) === child) this.startingChildren.delete(user.profile)
        releaseScope()
        this.onWorkerExit?.(user.profile)
      })
      await log.close()
      child.stdin.on('error', () => {})
      child.stdin.end(JSON.stringify({ home, repoRoot: this.repoRoot, token, ...this.runtime,
        ...(inlineInference ? { profile: user.profile, inference: inlineInference, workersRoot: path.join(this.home, 'studio-workers') } : {}),
        ...(this.linuxWorkerMemory ? { linuxWorkerMemory: this.linuxWorkerMemory } : {}),
        ...(this.linuxWorkerMemorySwap ? { linuxWorkerMemorySwap: this.linuxWorkerMemorySwap } : {}),
        ...(this.linuxWorkerCpus ? { linuxWorkerCpus: this.linuxWorkerCpus } : {}),
        brokerPort: Number(new URL(this.broker.baseUrl).port), linuxWorkerImage: this.linuxWorkerImage,
        brokerSocket: this.broker.unixSocket, ipcRoot: this.ipcRoot }))
      let info
      try {
        this.assertGeneration(user.profile, generation)
        if (ended || spawnError) throw new Error('账号创作进程无法启动。')
        info = await new Promise((resolve, reject) => {
          let output = ''
          const timeout = setTimeout(() => { stopTree(child, 'SIGTERM'); reject(new Error('账号创作进程启动超时。')) }, 20_000)
          const done = value => { clearTimeout(timeout); resolve(value) }
          child.once('error', () => { clearTimeout(timeout); reject(new Error('账号创作进程无法启动。')) })
          child.once('exit', () => { clearTimeout(timeout); reject(new Error('账号创作进程未通过隔离检查。')) })
          child.stdout.on('data', chunk => {
            output += chunk.toString()
            if (output.length > 8192) { stopTree(child, 'SIGTERM'); clearTimeout(timeout); reject(new Error('账号创作进程响应无效。')); return }
            const line = output.split('\n')[0]
            if (!output.includes('\n')) return
            try { const value = JSON.parse(line); if (!Number.isInteger(value.port) || value.port < 1 || value.port > 65535) throw new Error(); done(value) }
            catch { clearTimeout(timeout); reject(new Error('账号创作进程响应无效。')) }
          })
        })
        const endpoint = new URL(`http://127.0.0.1:${info.port}`)
        const deadline = Date.now() + 60_000
        let ready = false, pollDelay = 40
        while (Date.now() < deadline && !ended && !spawnError && !this.closed && (this.generations.get(user.profile) || 0) === generation) {
          try {
            const response = await fetch(endpoint, { headers: { 'X-Hermes-Session-Token': token }, signal: AbortSignal.timeout(1500), redirect: 'error' })
            ready = response.ok && (await response.json()).service === 'studio-runtime'
          } catch { ready = false }
          if (ready) break
          await new Promise(resolve => setTimeout(resolve, pollDelay))
          pollDelay = Math.min(200, Math.round(pollDelay * 1.5))
        }
        this.assertGeneration(user.profile, generation)
        if (!ready || ended || spawnError || child.exitCode !== null || child.signalCode !== null || this.closed) throw new Error('账号创作进程未能就绪，请联系超级管理员。')
        let appliedModelsGen = inlineModelsGen
        let catchupLoops = 0
        while ((this.modelsGeneration || 0) !== appliedModelsGen && catchupLoops < 8) {
          const targetGen = this.modelsGeneration || 0
          await this.refresh(user.profile)
          this.assertGeneration(user.profile, generation)
          appliedModelsGen = targetGen
          catchupLoops++
        }
        if ((this.modelsGeneration || 0) !== appliedModelsGen) {
          throw new Error('模型配置连续变更，账号创作进程尚未对齐最新配置，请稍后重试。')
        }
        worker = { endpoint, token, profile: 'default', home, child, startedAt: Date.now() }
        if (this.startingChildren.get(user.profile) === child) this.startingChildren.delete(user.profile)
        this.workers.set(user.profile, worker)
        this.touch(user.profile)
        return worker
      } catch (error) { await this.stopChild(child); releaseScope(); throw error }
    } finally {
      this.releaseStartSlot()
    }
  }
  async close() {
    this.closed = true
    if (this.reapTimer) {
      clearInterval(this.reapTimer)
      this.reapTimer = null
    }
    this.rejectStartWaiters(null, new Error('创作服务已关闭。'))
    const profiles = new Set([...this.workers.keys(), ...this.pending.keys(), ...this.reaping.keys(), ...this.startingChildren.keys(), ...this.scopeOwners.keys()])
    const revocations = [...profiles].map(profile => this.revoke(profile))
    if (this.initializing) await Promise.allSettled([this.initializing])
    await Promise.allSettled([...revocations, ...this.revoking.values(), ...this.reaping.values(), ...this.pending.values()])
    this.workers.clear()
    await this.broker?.close()
    if (this.brokerIPC) await rm(this.brokerIPC, { recursive: true, force: true })
  }
}
