import { createHash } from 'node:crypto'
import { fail } from './accounts.mjs'
import { matchesIfNoneMatch } from './http-compression.mjs'

const ALLOWED_FIELDS = new Set(['session_id', 'knownRevision'])
const REVISION_RE = /^[A-Za-z0-9._:"/-]{1,128}$/

/** 只接受会话身份与可选已知版本；由后端直查会话存在性省去重复 ensureSession 往返，并支持增量 revision / ETag 短路。 */
export async function sessionDocuments(service, user, body, authorize, options = {}) {
  if (!body || typeof body !== 'object' || Array.isArray(body)
    || Object.keys(body).some(key => !ALLOWED_FIELDS.has(key))
    || typeof body.session_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(body.session_id)) {
    fail(400, '稿件请求只支持有效的当前会话标识。')
  }
  const knownRevision = body.knownRevision === undefined || body.knownRevision === null ? '' : body.knownRevision
  if (typeof knownRevision !== 'string' || (knownRevision && !REVISION_RE.test(knownRevision))) {
    fail(400, '稿件版本标识格式不正确。')
  }
  if (service.deletingStored?.has(user.profile + ':' + body.session_id)) {
    fail(409, '这段聊天正在删除，请稍后重试。')
  }
  authorize()
  // 去掉冗余的提前 ensureSession HTTP 往返：下游 /api/studio/session-documents 自身已校验当前 profile 下的会话存在性并返回 404。
  const transport = await service.transport(user)
  authorize()
  const url = new URL('/api/studio/session-documents', transport.endpoint)
  url.searchParams.set('profile', transport.profile)
  const response = await fetch(url, { method: 'POST', headers: {
    'X-Hermes-Session-Token': transport.token, 'Content-Type': 'application/json'
  }, body: JSON.stringify({ session_id: body.session_id }), signal: AbortSignal.timeout(120_000), redirect: 'error' })
  if (!response.ok) {
    await response.body?.cancel()
    fail(response.status === 404 ? 404 : 503, response.status === 404 ? '对话不存在。' : '暂时无法整理稿件，请稍后重试。')
  }
  const data = await response.json()
  authorize()
  if (data?.ok !== true) fail(503, '稿件整理尚未完成，请稍后重试。')
  const project = await service.presentation.project(user, data.project)
  authorize()
  const documents = project?.artifacts ?? []
  const normalizedProject = project ?? null
  const revision = createHash('sha256')
    .update(JSON.stringify({ documents, project: normalizedProject }))
    .digest('hex')
    .slice(0, 24)
  const etag = `W/"doc-${revision}"`
  const ifNoneMatch = typeof options.ifNoneMatch === 'string' ? options.ifNoneMatch.trim() : ''
  if (ifNoneMatch && (matchesIfNoneMatch(ifNoneMatch, etag) || matchesIfNoneMatch(ifNoneMatch, `"${revision}"`) || ifNoneMatch === revision)) {
    return { notModified: true, revision, etag }
  }
  if (knownRevision && (knownRevision === revision || matchesIfNoneMatch(knownRevision, etag))) {
    return { ok: true, unchanged: true, revision, etag }
  }
  return { ok: true, documents, project: normalizedProject, revision, etag }
}
