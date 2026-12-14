import { readFile, open } from 'node:fs/promises'
import { constants } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { startStudioServer } from '../server/serve.mjs'
import { WorkerPool } from '../server/worker-pool.mjs'
import { runtimeToken } from '../server/runtime-credentials.mjs'

const appRoot = fileURLToPath(new URL('..', import.meta.url))
const repoRoot = path.resolve(appRoot, '../..')
if (process.argv.length !== 4 || process.argv[2] !== '--config' || !path.isAbsolute(process.argv[3])) {
  throw new Error('请使用 --config 指定部署配置的绝对路径。')
}
const config = JSON.parse(await readFile(process.argv[3], 'utf8'))
if (!config || typeof config.hermesHome !== 'string' || !path.isAbsolute(config.hermesHome)
  || !config.nativeRuntime || !config.publicOrigin || !config.backend) throw new Error('部署配置不完整。')
const hermesHome = config.hermesHome
const identity = config.identity ? structuredClone(config.identity) : undefined
if (identity?.company) {
  const file = identity.company.secretFile
  if (typeof file !== 'string' || !path.isAbsolute(file) || 'secret' in identity.company) throw new Error('公司登录密钥必须从受保护文件读取。')
  const handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW)
  try {
    const info = await handle.stat()
    if (!info.isFile() || info.mode & 0o077 || info.size > 4096) throw new Error('公司登录密钥文件权限或大小不正确。')
    identity.company.secret = (await handle.readFile('utf8')).trim()
  } finally { await handle.close() }
  delete identity.company.secretFile
}
const dataDir = path.join(hermesHome, 'studio')
const backendToken = await runtimeToken(dataDir, { create: true })
const workerPool = new WorkerPool({ repoRoot, hermesHome, nativeRuntime: config.nativeRuntime,
  linuxWorkerImage: config.linuxWorkerImage, ipcRoot: config.ipcRoot })
const serverIdentity = config.trustedProxyPeers !== undefined
  ? { ...(identity ?? {}), trustedProxyPeers: config.trustedProxyPeers }
  : identity
const service = await startStudioServer({ repoRoot, appRoot, hermesHome, dataDir, backendToken, workerPool,
  backend: config.backend, host: config.host, port: config.port, publicOrigin: config.publicOrigin, allowedOrigins: config.allowedOrigins,
  cookieName: config.cookieName, identity: serverIdentity })
console.log(`巨豹智能体已启动：${config.publicOrigin}`)
// 进程异常日志仅输出错误类型、错误码与首条调用栈位置，严禁打印可能携带凭据或正文的异常消息。
const describeProcessError = error => {
  if (error instanceof Error) {
    const code = typeof error.code === 'string' || typeof error.code === 'number' ? ` [${error.code}]` : ''
    const frame = typeof error.stack === 'string'
      ? (error.stack.split('\n').slice(1).find(line => line.trim().startsWith('at ')) || '').trim().slice(0, 160)
      : ''
    return frame ? `${error.name}${code} ${frame}` : `${error.name}${code}`
  }
  return typeof error
}
let closing = false
const close = (exitCode = 0, { forceTimeoutMs = 0 } = {}) => {
  if (closing) return
  closing = true
  if (forceTimeoutMs > 0) {
    const timer = setTimeout(() => process.exit(exitCode || 1), forceTimeoutMs)
    timer.unref()
  }
  void service.close().then(() => process.exit(exitCode), () => process.exit(1))
}
// 兜底拦截未处理的异步拒绝，避免单次非关键异步异常击穿 Node 24 主进程并中断全站在线创作。
process.on('unhandledRejection', reason => {
  console.error(`工作区捕获到未处理的异步异常（保持运行）：${describeProcessError(reason)}`)
})
// 未捕获同步异常可能破坏进程状态：记录脱敏摘要并尽量优雅收回工作进程后以非零状态退出，交由 systemd 拉起。
process.once('uncaughtException', error => {
  console.error(`工作区捕获到未处理的同步异常，正在收回工作进程并退出：${describeProcessError(error)}`)
  close(1, { forceTimeoutMs: 5000 })
})
process.once('SIGINT', () => close(0))
process.once('SIGTERM', () => close(0))
