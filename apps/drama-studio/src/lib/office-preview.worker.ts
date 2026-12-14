import { parseOfficeBytes } from './office-parser'

interface OfficeWorkerRequest {
  id: number
  buffer: ArrayBuffer
  extension: 'docx' | 'xlsx'
}

interface OfficeWorkerResponse {
  id: number
  ok: boolean
  text?: string
  error?: string
}

/** 同源 Module Web Worker：在后台线程执行 fflate 解压与 OOXML 解析，彻底释放主线程。 */
self.onmessage = (event: MessageEvent<OfficeWorkerRequest>) => {
  const { id, buffer, extension } = event.data
  try {
    const text = parseOfficeBytes(new Uint8Array(buffer), extension)
    const reply: OfficeWorkerResponse = { id, ok: true, text }
    self.postMessage(reply)
  } catch (reason) {
    const reply: OfficeWorkerResponse = {
      id,
      ok: false,
      error: reason instanceof Error ? reason.message : '文档解析失败，请下载查看。'
    }
    self.postMessage(reply)
  }
}
