/** 延长 Blob ObjectURL 释放窗口至 30 秒，避免弱网或大体积 Word/Excel 导出尚未落盘即失效。 */
export const DOWNLOAD_REVOKE_DELAY_MS = 30_000

export async function saveBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url; anchor.download = name; anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_REVOKE_DELAY_MS)
}
