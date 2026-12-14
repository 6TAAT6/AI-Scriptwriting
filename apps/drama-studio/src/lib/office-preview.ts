import { OFFICE_MAX_BYTES, parseOfficeBytes } from './office-parser'

const MAX_BYTES = OFFICE_MAX_BYTES

interface OfficeWorkerReply {
  id: number
  ok: boolean
  text?: string
  error?: string
}

let workerRequestSeq = 0

function createAbortError(): Error {
  return typeof DOMException !== 'undefined'
    ? new DOMException('已取消文档解析。', 'AbortError')
    : Object.assign(new Error('已取消文档解析。'), { name: 'AbortError' })
}

/** 只解析已鉴权下载的正文 XML；图片、宏和外部关系均不执行（同步主线程版本与测试回退入口）。 */
export function readOfficeText(data: Uint8Array, extension: 'docx' | 'xlsx'): string {
  return parseOfficeBytes(data, extension)
}

/**
 * 优先在同源 Module Web Worker 中解压与解析 Office 文档（完全满足 script-src 'self' CSP）；
 * 当运行环境不支持 Worker（如单测或受限环境）或 Worker 无法构造时自动回退主线程解析。
 */
export async function readOfficeTextAsync(
  data: Uint8Array,
  extension: 'docx' | 'xlsx',
  signal?: AbortSignal
): Promise<string> {
  if (signal?.aborted) throw createAbortError()
  if (data.length > MAX_BYTES) throw new Error('文档过大，请下载查看。')
  if (typeof Worker === 'undefined') {
    return parseOfficeBytes(data, extension)
  }

  let worker: Worker
  try {
    worker = new Worker(new URL('./office-preview.worker.ts', import.meta.url), { type: 'module' })
  } catch {
    return parseOfficeBytes(data, extension)
  }

  const requestId = ++workerRequestSeq
  // 拷贝独立 ArrayBuffer 转移所有权（Transferable），零额外拷贝阻塞且不破坏调用方视图。
  const transferable = data.byteOffset === 0 && data.byteLength === data.buffer.byteLength
    ? data.buffer.slice(0)
    : data.slice().buffer

  return new Promise<string>((resolve, reject) => {
    let settled = false
    const cleanup = () => {
      signal?.removeEventListener('abort', onAbort)
      worker.onmessage = null
      worker.onerror = null
      try { worker.terminate() } catch { /* 忽略终止异常 */ }
    }
    const onAbort = () => {
      if (settled) return
      settled = true
      cleanup()
      reject(createAbortError())
    }
    if (signal?.aborted) {
      onAbort()
      return
    }
    signal?.addEventListener('abort', onAbort, { once: true })

    worker.onmessage = (event: MessageEvent<OfficeWorkerReply>) => {
      const payload = event.data
      if (settled || !payload || payload.id !== requestId) return
      settled = true
      cleanup()
      if (payload.ok && typeof payload.text === 'string') resolve(payload.text)
      else reject(new Error(payload.error || '文档解析失败，请下载查看。'))
    }

    worker.onerror = () => {
      if (settled) return
      settled = true
      cleanup()
      // Worker 加载失败时平滑回退至主线程解析，确保弱网或受限浏览器仍可预览。
      try {
        resolve(parseOfficeBytes(data, extension))
      } catch (reason) {
        reject(reason)
      }
    }

    try {
      worker.postMessage({ id: requestId, buffer: transferable, extension }, [transferable])
    } catch {
      if (settled) return
      settled = true
      cleanup()
      try {
        resolve(parseOfficeBytes(data, extension))
      } catch (reason) {
        reject(reason)
      }
    }
  })
}

export async function readOfficeResponse(
  response: Response,
  extension: 'docx' | 'xlsx',
  signal?: AbortSignal
): Promise<string> {
  if (signal?.aborted) throw createAbortError()
  if (!response.body || Number(response.headers.get('content-length')) > MAX_BYTES) throw new Error('文档过大或无法读取。')
  const reader = response.body.getReader(), chunks: Uint8Array[] = []
  let size = 0
  try {
    while (true) {
      if (signal?.aborted) throw createAbortError()
      const { done, value } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > MAX_BYTES) throw new Error('文档过大，请下载查看。')
      chunks.push(value)
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
  const bytes = new Uint8Array(size)
  let offset = 0
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length }
  return readOfficeTextAsync(bytes, extension, signal)
}
