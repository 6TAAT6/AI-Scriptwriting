import { publicError, publicRuntimeFailure, errorEventPayload } from '../shared/public-errors.mjs'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { isEmployee } from './file-handles.mjs'
import { enrichReasoning, safeCapabilities } from './reasoning.mjs'
import { publicStatus, publicSkillArguments, publicSkillSummary, subagentFields, subagentStatuses, displayKinds, noticeTexts } from './presentation-activity.mjs'

const catalog = JSON.parse(readFileSync(new URL('../../../extensions/jubao-drama/capabilities.json', import.meta.url), 'utf8'))
const documentOwners = new Set(['independent-skills', ...catalog.filter(row => row.kind === 'agent').map(row => row.id)])

const object = value => {
  if (typeof value === 'string') { try { return object(JSON.parse(value)) } catch { return null } }
  return value && typeof value === 'object' && !Array.isArray(value) ? value : null
}
const pick = (value, keys) => Object.fromEntries(keys.filter(key => value?.[key] !== undefined && ['string', 'boolean', 'number'].includes(typeof value[key])).map(key => [key, value[key]]))
const array = value => Array.isArray(value) ? value : []
const sha256 = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
const textCount = value => Number.isSafeInteger(value) && value >= 0 && value <= 1_500_000
function documentEvidence(row, precomputed = null) {
  const result = {}, stats = row?.text_statistics
  const hasContent = typeof row?.content === 'string'
  const hasStats = Boolean(stats && typeof stats === 'object' && !Array.isArray(stats))
  let sourceHash = sha256(row?.source_sha256) ? row.source_sha256 : undefined
  // 复用既有有效 source_sha256（无 CRLF 时与内容哈希等价），仅在存在 text_statistics 校验需求且缺省时才现场计算。
  if (hasContent && hasStats && (!sourceHash || row.content.includes('\r'))) {
    if (precomputed?.normalizedSha256) {
      sourceHash = precomputed.normalizedSha256
    } else if (!row.content.includes('\r') && precomputed?.contentSha256) {
      sourceHash = precomputed.contentSha256
    } else {
      const normalized = row.content.includes('\r') ? row.content.replace(/\r\n?/g, '\n') : row.content
      sourceHash = createHash('sha256').update(normalized).digest('hex')
    }
  }
  if (sha256(row?.source_sha256)) result.source_sha256 = row.source_sha256
  if (hasStats
    && stats.method === 'unicode_han_and_non_whitespace_v1' && stats.scope === 'source_text_lf_normalized'
    && sha256(stats.source_sha256) && (!sourceHash || stats.source_sha256 === sourceHash)
    && textCount(stats.han_characters) && textCount(stats.non_whitespace_characters)
    && stats.han_characters <= stats.non_whitespace_characters && textCount(stats.episode_count)) {
    const projected = pick(stats, ['method', 'scope', 'source_sha256', 'han_characters', 'non_whitespace_characters', 'episode_count'])
    if (stats.total_scope === 'whole_source_including_headings') projected.total_scope = stats.total_scope
    const totals = stats.episode_body_totals
    if (totals?.scope === 'recognized_episode_bodies_excluding_headings' && totals.episode_count === stats.episode_count
      && textCount(totals.han_characters) && textCount(totals.non_whitespace_characters)
      && totals.han_characters <= totals.non_whitespace_characters
      && totals.han_characters <= stats.han_characters && totals.non_whitespace_characters <= stats.non_whitespace_characters
      && typeof totals.coverage_complete === 'boolean' && (!totals.coverage_complete || totals.episode_count > 0)) {
      projected.episode_body_totals = pick(totals, ['scope', 'han_characters', 'non_whitespace_characters', 'episode_count', 'coverage_complete'])
    }
    if (stats.episode_scope === 'body_excluding_episode_heading') projected.episode_scope = stats.episode_scope
    if (Array.isArray(stats.episodes)) {
      projected.episodes = stats.episodes.slice(0, 20).filter(item =>
        typeof item?.episode === 'string' && /^第(?:[0-9]{1,4}|[〇零一二三四五六七八九十百千两]{1,8})集$/.test(item.episode)
        && textCount(item.han_characters) && textCount(item.non_whitespace_characters)
        && item.han_characters <= item.non_whitespace_characters)
        .map(item => pick(item, ['episode', 'han_characters', 'non_whitespace_characters']))
      projected.episodes_truncated = stats.episodes_truncated === true || projected.episodes.length < stats.episode_count
    }
    result.text_statistics = projected
    if (sha256(sourceHash)) result.source_sha256 = sourceHash
  }
  const verification = row?.verification, checks = {}
  if (verification?.content_roundtrip === 'passed' && row.content_verified === true) checks.content_roundtrip = 'passed'
  if (verification?.layout === 'not_checked' && row.layout_verified === false) checks.layout = 'not_checked'
  if (verification?.wps === 'not_checked') checks.wps = 'not_checked'
  if (verification?.business_acceptance === 'not_assessed') checks.business_acceptance = 'not_assessed'
  if (Object.keys(checks).length) result.verification = checks
  if (row?.format === 'docx') {
    const scopes = row.hash_scopes, allowed = {
      source_sha256: 'source_text_lf_normalized',
      content_sha256: 'exported_text_lf_joined_without_layout_spacers', sha256: 'file_bytes'
    }
    const hashes = Object.fromEntries(Object.entries(allowed).filter(([key, value]) => sha256(row[key]) && scopes?.[key] === value))
    if (Object.keys(hashes).length) result.hash_scopes = hashes
    if (textCount(row.paragraphs) && row.paragraphs_scope === 'nonempty_top_level_content_paragraphs_excluding_table_cells') {
      result.paragraphs = row.paragraphs
      result.paragraphs_scope = row.paragraphs_scope
    }
  }
  return result
}
function logicalMessages(value) {
  const rows = [], positions = new Map()
  const active = row => Number(row.active === 1 || row.active === true)
  const physicalId = row => row.row_id ?? row.id ?? row._row_id
  for (const row of array(value)) {
    if (typeof row?.message_uid !== 'string' || !row.message_uid.trim() || typeof row.role !== 'string') { rows.push(row); continue }
    const key = JSON.stringify([row.role, row.message_uid]), position = positions.get(key)
    if (position === undefined) { positions.set(key, rows.length); rows.push(row); continue }
    const previous = rows[position], nextId = physicalId(row), previousId = physicalId(previous)
    // 原生 UID 跨压缩复制保持不变；更新代表行，不改变该逻辑消息首次出现的位置。
    if (active(row) > active(previous) || active(row) === active(previous)
      && (!Number.isSafeInteger(nextId) || !Number.isSafeInteger(previousId) || nextId >= previousId)) rows[position] = row
  }
  return rows
}
// 这里只统一平台自身展示身份；凭证保护由能力隔离和响应字段白名单承担。
const brands = ['Hermes Agent', 'Hermes-Agent', 'Hermes_Agent', 'Hermes'].map(token => [token, '创作引擎']).concat([['Nous Research', '创作团队']])
const privateModelNames = [
  'gpt-6-astra', 'gpt-6.1-sol', 'gemini-3.1-pro-low', 'gemini-3.8-flash-high', 'grok-4.7',
  'doubao-seedream-5-5-261028', 'wan2.7-image', 'doubao-ark',
  'gpt-image-2.5-sunburst', 'gemini-3.1-flash-image', 'gpt-image-2.6', 'jubao-sub2', 'studio-gemini', 'studio-grok'
]
// 模块加载期预编译常量正则，消除每条消息重复 new RegExp 的高频 CPU 开销。
const PRIVATE_MODEL_NAMES_RE = new RegExp(
  [...privateModelNames]
    .sort((a, b) => b.length - a.length)
    .map(name => name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
    .join('|'),
  'gi'
)
const URL_RE = /https?:\/\/[^\s<>()"'`;,，。；：！？、]+/gi
const URL_TRAILING_RE = /[。，、；：！？,.!?]+$/
const SK_TOKEN_RE = /\bsk-[A-Za-z0-9_-]{20,}\b/g
const MERGED_USER_SEGMENTS_KEY = 'merged_user_segments'
const MODEL_SWITCH_LINE_RE = /^\[System: The active model for this chat has changed to [^\n\]]+\.(?: From this point forward, use this runtime metadata when answering questions about what model\/provider is active\.)?\]$/
const GATEWAY_NOTICE_BODY = '(?:The active model for this chat has changed to [^\\n\\]]+\\.(?: From this point forward, use this runtime metadata when answering questions about what model\\/provider is active\\.)?|The user has (?:changed|cleared) the (?:assistant\'s personality|personality overlay)\\.[^\\n\\]]*|Your previous (?:response|tool call|message) [^\\n\\]]+|The previous response was cut off [^\\n\\]]+|Continue now\\. Execute the required tool calls [^\\n\\]]+|This conversation is now being answered on a different interface: [^\\n\\]]+|These tools stay listed for this conversation [^\\n\\]]+|the previous turn ended UNFINISHED — [^\\n\\]]+|You edited code in this turn, [^\\n\\]]+|You are a Hermes kanban worker\\. [^\\n\\]]+)'
const GATEWAY_NOTICE_LINE_RE = new RegExp(`^\\[System: ${GATEWAY_NOTICE_BODY}\\]$`)
const LEADING_GATEWAY_NOTICE_RE = new RegExp(`^(\\[System: ${GATEWAY_NOTICE_BODY}\\])[ \\t]*\\r?\\n(?:[ \\t]*\\r?\\n)*`)
const PREVIEW_GATEWAY_NOTICE_RE = new RegExp(`^(?:\\[System: ${GATEWAY_NOTICE_BODY}\\][ \\t\\r\\n]*)+`)
const STUDIO_CONTROL_START = '【本轮语言偏好】\n'
const STUDIO_USER_MARKER = '\n\n【用户本轮消息】\n'

function hasMergeEvidence(row) {
  if (!row || typeof row !== 'object') return false
  if (row._merged_turn_prefix || (Array.isArray(row._absorbed_row_ids) && row._absorbed_row_ids.length > 0)) return true
  for (const key of ['_absorbed_message_uids', 'absorbed_message_uids']) {
    const val = row[key]
    if (Array.isArray(val) && val.some(item => typeof item === 'string' && item.length > 0)) return true
    if (typeof val === 'string' && val.trim() && val.trim() !== '[]' && val.trim() !== 'null') {
      try {
        const parsed = JSON.parse(val)
        if (Array.isArray(parsed) && parsed.some(item => typeof item === 'string' && item.length > 0)) return true
      } catch { /* 忽略非法字符串 */ }
    }
  }
  return false
}

function startsWithCompleteStudioBlock(text) {
  const norm = text.replace(/\r\n?/g, '\n')
  if (!norm.startsWith(STUDIO_CONTROL_START)) return false
  const markerIdx = norm.indexOf(STUDIO_USER_MARKER)
  if (markerIdx < 0) return false
  const nestedHeader = norm.indexOf(`\n${STUDIO_CONTROL_START}`, STUDIO_CONTROL_START.length)
  return nestedHeader < 0 || nestedHeader > markerIdx
}

function stripAttachedContext(value) {
  if (typeof value !== 'string') return ''
  return value.split(/\r?\n\r?\n--- (?:Attached Context|Context Warnings) ---/, 1)[0]
}

function sanitizePublicDisplayMetadata(meta) {
  const parsed = object(meta)
  if (!parsed || !Object.hasOwn(parsed, MERGED_USER_SEGMENTS_KEY)) return meta
  const cleaned = { ...parsed }
  delete cleaned[MERGED_USER_SEGMENTS_KEY]
  return Object.keys(cleaned).length ? cleaned : undefined
}

function extractTrustedMergedSegments(rawText, row) {
  if (typeof rawText !== 'string' || !row || typeof row !== 'object') return null
  const meta = object(row.display_metadata)
  const spec = meta && object(meta[MERGED_USER_SEGMENTS_KEY])
  if (!spec || spec.content_len !== rawText.length || !Array.isArray(spec.segments)) return null
  let cursor = 0
  const userSegments = []
  for (const item of spec.segments) {
    if (!item || typeof item !== 'object') return null
    const { start, end, kind } = item
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < cursor || end < start || end > rawText.length) return null
    if (kind !== 'user' && kind !== 'gateway_notice') return null
    cursor = end
    if (kind === 'user') {
      const slice = rawText.slice(start, end)
      if (slice.trim()) userSegments.push(slice)
    }
  }
  return userSegments.length ? { segments: userSegments, hidden: false } : { segments: [], hidden: true }
}

/** 仅按行首剥离已知网关 [System: ...] 提示，绝不扫描正文中部或尾部，避免误删用户引用。 */
function peelLeadingGatewayNotices(value, row = null) {
  if (typeof value !== 'string') return { text: '', hidden: false }
  const trimmedStart = value.trimStart()
  if (!trimmedStart.startsWith('[System:')) return { text: value, hidden: false }
  let cursor = trimmedStart
  let peeled = 0
  let peeledModelSwitch = false
  while (true) {
    const match = cursor.match(LEADING_GATEWAY_NOTICE_RE)
    if (!match) break
    peeled++
    if (MODEL_SWITCH_LINE_RE.test(match[1])) peeledModelSwitch = true
    cursor = cursor.slice(match[0].length)
  }
  if (peeled === 0) {
    return GATEWAY_NOTICE_LINE_RE.test(trimmedStart.trim()) ? { text: '', hidden: true } : { text: value, hidden: false }
  }
  if (!cursor.trim() || cursor.trimStart().startsWith('[System:')) return { text: '', hidden: true }
  if (!peeledModelSwitch && !hasMergeEvidence(row) && !startsWithCompleteStudioBlock(cursor)) return { text: '', hidden: true }
  return { text: cursor, hidden: false }
}

function coerceUserText(value) {
  return typeof value === 'string' ? value : Array.isArray(value) ? value.filter(part => ['text', 'input_text'].includes(part?.type) && typeof part.text === 'string').map(part => part.text).join('\n') : ''
}

function resolveUserSegments(row) {
  if (Array.isArray(row?.display_segments) && row.display_segments.length > 0 && row.display_segments.every(item => typeof item === 'string')) {
    return { segments: row.display_segments, hidden: false }
  }
  const hasDisplayContent = row?.display_content !== undefined && row?.display_content !== null
  if (!hasDisplayContent) {
    const rawContent = coerceUserText(row?.text ?? row?.content)
    const trusted = extractTrustedMergedSegments(rawContent, row)
    if (trusted) return trusted
  }
  const rawSource = coerceUserText(hasDisplayContent ? row.display_content : (row?.text ?? row?.content))
  const peeled = peelLeadingGatewayNotices(rawSource, row)
  if (peeled.hidden) return { segments: [], hidden: true }
  return { segments: [peeled.text], hidden: false }
}

function sanitizeSidebarPreview(value) {
  if (typeof value !== 'string') return ''
  const trimmed = value.trim()
  if (!trimmed.startsWith('[System:')) return value
  const stripped = trimmed.replace(PREVIEW_GATEWAY_NOTICE_RE, '').trim()
  return !stripped || stripped.startsWith('[System:') ? '' : stripped
}

function hideAssistantDetails(value, privateOrigins) {
  let text = typeof value === 'string' ? value : ''
  text = text.replace(URL_RE, raw => {
    const trailing = raw.match(URL_TRAILING_RE)?.[0] || ''
    const candidate = trailing ? raw.slice(0, -trailing.length) : raw
    let url
    try { url = new URL(candidate) } catch { return '当前模型服务地址' + trailing }
    const internal = url.hostname === 'localhost' || url.hostname === '[::1]' || /^127\./.test(url.hostname)
    return !privateOrigins || privateOrigins.has(url.origin) || internal || url.username || url.password
      ? '当前模型服务地址' + trailing : candidate + trailing
  })
  text = text.replace(PRIVATE_MODEL_NAMES_RE, '当前模型')
  text = text.replace(SK_TOKEN_RE, '[已隐藏]')
  return text
}
const WORD_CHAR_RE = /[a-z0-9_-]/i
function compileTokenTable(tokens) {
  const byFirstChar = new Map()
  let maxLen = 0
  for (const entry of tokens) {
    const token = entry[0]
    if (!token) continue
    if (token.length > maxLen) maxLen = token.length
    const first = token[0]
    let bucket = byFirstChar.get(first)
    if (!bucket) { bucket = []; byFirstChar.set(first, bucket) }
    bucket.push(entry)
  }
  return { tokens, byFirstChar, maxLen }
}
function projectText(value, compiledOrTokens, final = true, previous = '') {
  const input = typeof value === 'string' ? value : ''
  if (!input) return { text: '', tail: '' }
  const table = Array.isArray(compiledOrTokens) ? compileTokenTable(compiledOrTokens) : compiledOrTokens
  if (!table.maxLen) return { text: input, tail: '' }
  const lower = input.toLowerCase(), { byFirstChar, maxLen } = table
  const boundary = index => !WORD_CHAR_RE.test(input[index] || (index < 0 ? previous : ''))
  const chunks = []
  let offset = 0, plainStart = 0
  while (offset < input.length) {
    const candidates = byFirstChar.get(lower[offset])
    if (!candidates) { offset++; continue }
    const remainingLen = input.length - offset
    if (!final && remainingLen < maxLen) {
      const tailLower = lower.slice(offset)
      if (candidates.some(([token, , bounded]) => (!bounded || boundary(offset - 1)) && token.length > remainingLen && token.startsWith(tailLower))) {
        if (offset > plainStart) chunks.push(input.slice(plainStart, offset))
        return { text: chunks.join(''), tail: input.slice(offset) }
      }
    }
    const match = candidates.find(([token, , bounded]) => lower.startsWith(token, offset) && (!bounded || boundary(offset - 1) && boundary(offset + token.length)))
    if (!final && match?.[2] && match[0].length === remainingLen) {
      if (offset > plainStart) chunks.push(input.slice(plainStart, offset))
      return { text: chunks.join(''), tail: input.slice(offset) }
    }
    if (match) {
      if (offset > plainStart) chunks.push(input.slice(plainStart, offset))
      chunks.push(match[1])
      offset += match[0].length
      plainStart = offset
    } else {
      offset++
    }
  }
  if (plainStart === 0) return { text: input, tail: '' }
  if (plainStart < input.length) chunks.push(input.slice(plainStart))
  return { text: chunks.join(''), tail: '' }
}
const publicTools = new Set(['read_file', 'terminal', 'execute_code', 'code_execution', 'write_file', 'patch', 'skill_view', 'skills_list', 'web_search', 'web_extract', 'delegate_task', 'todo', 'drama_rules_read', 'drama_agent_document', 'drama_project_create', 'drama_project_status', 'drama_material_import', 'drama_submit', 'drama_confirm', 'drama_review', 'drama_export', 'drama_story_bible', 'drama_requirements'])
publicTools.add('image_generate')
const safeName = value => publicTools.has(value) ? value : 'creative_task'
const publicArguments = (name, args) => {
  const data = object(args) || {}, result = {}
  if (name === 'skill_view') return publicSkillArguments(data)
  const enums = {
    drama_submit: { kind: ['source', 'core', 'candidates', 'outline_batch', 'script_batch', 'accept_batch', 'restart'] },
    drama_confirm: { gate: ['core', 'plan'] },
    drama_story_bible: { action: ['list', 'read', 'search', 'history', 'record', 'propose'] },
    drama_rules_read: { stage: ['all', 'M0', 'M1', 'M2A', 'M2B', 'M3', 'M4', 'M5', 'batch'] }
  }
  for (const [key, values] of Object.entries(enums[name] || {})) if (values.includes(data[key])) result[key] = data[key]
  return result
}
const info = value => pick(value, ['model', 'provider', 'running', 'turn_started_at', 'lazy', 'reasoning_effort', 'reasoning_effort_wire', 'model_selection_required', 'model_selection_error'])
const SPILLOVER_BATCH_CONCURRENCY = 4
const SPILLOVER_BATCH_MAX_BYTES = 16 * 1024 * 1024

function createSpilloverBudget() {
  return { remainingBytes: SPILLOVER_BATCH_MAX_BYTES, active: 0, queue: [] }
}

async function withSpilloverSlot(budget, fn) {
  if (!budget) return fn()
  if (budget.remainingBytes <= 0) return null
  if (budget.active >= SPILLOVER_BATCH_CONCURRENCY) {
    await new Promise(resolve => budget.queue.push(resolve))
  }
  budget.active++
  try {
    if (budget.remainingBytes <= 0) return null
    return await fn()
  } finally {
    budget.active--
    const next = budget.queue.shift()
    if (next) next()
  }
}

async function readReceipt(response, budget = null) {
  const singleLimit = 16 * 1024 * 1024
  const contentLength = Number(response.headers.get('content-length'))
  const maxInitial = budget ? Math.min(singleLimit, budget.remainingBytes) : singleLimit
  if (maxInitial <= 0 || !response.ok || !response.body || (Number.isFinite(contentLength) && contentLength > maxInitial)) {
    await response.body?.cancel()
    return null
  }
  const reader = response.body.getReader(), chunks = []
  let size = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) return Buffer.concat(chunks).toString('utf8')
      size += value.length
      if (size > singleLimit) return null
      if (budget) {
        // 按分块实时扣减共享预算，防止多路并发流在读完前突破批次总字节上限。
        if (value.length > budget.remainingBytes) {
          budget.remainingBytes = 0
          return null
        }
        budget.remainingBytes -= value.length
      }
      chunks.push(Buffer.from(value))
    }
  } finally { await reader.cancel().catch(() => {}) }
}

function unconfirmedSpilloverResult(viewer, presentation, persistedText) {
  if (typeof persistedText !== 'string' || !persistedText.startsWith('<persisted-output>')) return null
  const preview = persistedText.match(/Preview:\s*\n([\s\S]*?)(?:<\/persisted-output>|$)/)?.[1] ?? persistedText
  const explicitJsonFail = /"(?:ok|success)"\s*:\s*false\b/.test(preview) || /"error"\s*:\s*"[^"]+"/.test(preview)
  const nonJsonFailure = /\[TOOL_ERROR\]|(?:APIConnectionError|PermissionError|ValueError|Traceback)|\b(?:Error|Failed):/i.test(preview)
  const blockedMatch = preview.match(/"blocked_reason"\s*:\s*"([^"]+)"/)
  const actionMatch = preview.match(/"required_user_action"\s*:\s*"((?:\\.|[^"\\])*)"/)
  if (!explicitJsonFail && !nonJsonFailure && !blockedMatch && !actionMatch) return null
  const result = {
    ok: false,
    error: '创作操作未完成。',
    summary: '创作操作未完成，请根据当前阶段继续处理。'
  }
  if (nonJsonFailure && !explicitJsonFail) result.error_kind = 'tool_execution_error'
  if (blockedMatch?.[1]) result.blocked_reason = blockedMatch[1]
  if (actionMatch?.[1]) {
    let decoded = actionMatch[1]
    try { decoded = JSON.parse(`"${actionMatch[1]}"`) } catch { /* 保留原始预览片段 */ }
    result.required_user_action = presentation.display(viewer, decoded)
    result.summary = result.required_user_action
  }
  const retryMatch = preview.match(/"retryable"\s*:\s*(true|false)\b/)
  if (retryMatch) result.retryable = retryMatch[1] === 'true'
  return result
}

const HIDDEN_HISTORY_KEYS = ['reasoning', 'reasoning_content', 'reasoning_details', 'codex_reasoning_items', 'codex_message_items', 'api_content']

function narrowHistoricalAgentProject(data) {
  const project = object(data?.project)
  if (!project || project.id !== 'agent-documents') return data?.project
  const quality = object(data?.quality_check)
  const doc = object(data?.document)
  const receipt = object(data?.receipt)
  const docId = [data?.document_id, quality?.document_id, doc?.id, receipt?.artifact_id, receipt?.document_id]
    .find(value => typeof value === 'string' && value.length > 0)
  return {
    ...project,
    artifacts: docId && Array.isArray(project.artifacts) ? project.artifacts.filter(row => object(row)?.id === docId) : [],
    exports: docId && Array.isArray(project.exports) ? project.exports.filter(row => object(row)?.artifact_id === docId) : []
  }
}

function compactNativeToolContent(raw) {
  if (raw == null) return null
  if (typeof raw === 'string' && raw.startsWith('<persisted-output>')) return raw
  const data = object(raw)
  if (data) {
    const compact = {}
    for (const key of ['ok', 'success', 'error', 'exit_code', 'retryable', 'blocked_reason', 'required_user_action',
      'summary', 'saved', 'export_status', 'export_error', 'image', 'document_id', 'receipt', 'quality_check', 'document']) {
      if (data[key] !== undefined) compact[key] = data[key]
    }
    if (object(data.project)) compact.project = narrowHistoricalAgentProject(data)
    return Object.keys(compact).length ? compact : { ok: true }
  }
  if (typeof raw === 'string') return raw.length > 1200 ? raw.slice(0, 1200) : raw
  return raw
}

export class StudioPresentation {
  constructor(backend) { this.backend = backend; this.files = backend.files; this.streams = new Map(); this.tokenCache = new Map() }
  async hideDetails(value) {
    const pool = this.backend.workerPool
    if (pool && !pool.modelServiceOrigins) {
      // 配置暂不可读时维持旧版隐藏策略；恢复后重试，不阻断历史和正文交付。
      this.originsLoading ??= Promise.resolve().then(() => pool.readSettings()).then(() => true, () => false).finally(() => { this.originsLoading = null })
      if (!await this.originsLoading || !pool.modelServiceOrigins) return hideAssistantDetails(value, null)
    }
    const origins = new Set(pool?.modelServiceOrigins || [])
    if (this.backend.endpoint?.origin) origins.add(this.backend.endpoint.origin)
    return hideAssistantDetails(value, origins)
  }
  tokens(user) {
    const roots = [this.backend.homeFor?.(user), this.backend.repoRoot].filter(value => typeof value === 'string' && value.startsWith('/') && value.length > 1)
    const paths = roots.flatMap(value => [value, ...(value.startsWith('/var/') ? ['/private' + value] : value.startsWith('/private/var/') ? [value.slice(8)] : [])])
    const models = isEmployee(user) ? [...new Set([...privateModelNames, ...(this.backend.modelNames?.privateNames() || [])])].map(value => [value, '当前模型', true]) : []
    return [...brands, ...paths.map(value => [value, '工作区']), ...models].map(([token, replacement, bounded]) => [token.toLowerCase(), replacement, bounded]).sort((a, b) => b[0].length - a[0].length)
  }
  compiledTokens(user) {
    const version = this.backend.modelNames?.version ?? 0
    const cacheKey = `${user.id}:${user.role}:${user.profile}:${version}`
    const cached = this.tokenCache.get(cacheKey)
    if (cached) return cached
    const compiled = compileTokenTable(this.tokens(user))
    if (this.tokenCache.size >= 256) this.tokenCache.clear()
    this.tokenCache.set(cacheKey, compiled)
    return compiled
  }
  display(user, value) {
    const input = typeof value === 'string' ? value : '', table = this.compiledTokens(user)
    // 下载句柄是精确匹配的能力地址，文件名中的品牌文字也不能被展示替换改写。
    return input.split(/(\/assets-data\/[A-Za-z0-9_-]{32}\/[^\s<>()]+)/g)
      .map((part, index) => index % 2 ? part : projectText(part, table).text).join('')
  }
  stream(user, sessionId, value, streams) {
    const key = user.id + ':' + sessionId
    let state = streams.get(key)
    if (!state) { state = { tail: '', raw: '' }; streams.set(key, state) }
    state.raw += typeof value === 'string' ? value : ''
    const source = state.tail + (typeof value === 'string' ? value : '')
    const projected = projectText(source, isEmployee(user) ? this.compiledTokens(user) : { tokens: [], byFirstChar: new Map(), maxLen: 0 }, false, state.beforeTail || '')
    const consumed = source.length - projected.tail.length
    if (consumed) state.beforeTail = source[consumed - 1]
    state.tail = projected.tail
    while (streams.size > 1024) streams.delete(streams.keys().next().value)
    return projected.text
  }
  async finish(user, sessionId, value, streams) {
    const key = user.id + ':' + sessionId, state = streams.get(key)
    streams.delete(key)
    const raw = typeof value === 'string' && value ? value : state?.raw || ''
    return isEmployee(user) ? this.text(user, raw) : this.hideDetails(await this.files.localLinks(user, raw))
  }
  async project(user, value) {
    return this.projectAs(user, user, value)
  }
  async projectAs(viewer, sourceUser, value) {
    const data = object(value)
    if (!data || typeof data.id !== 'string') return undefined
    const result = pick(data, ['id', 'title', 'stage'])
    if (documentOwners.has(data.agent_id)) result.agent_id = data.agent_id
    if (Array.isArray(data.artifacts)) result.artifacts = data.artifacts.map(row => {
      let contentSha256
      if (typeof row?.content === 'string') {
        // 复用上游已校验的 source_sha256（无 CRLF 时与 content_sha256 等价），避免对长稿件重复执行两次 SHA-256。
        const hasCr = row.content.includes('\r')
        contentSha256 = !hasCr && sha256(row.source_sha256)
          ? row.source_sha256
          : createHash('sha256').update(row.content).digest('hex')
      }
      const evidence = documentEvidence(row, contentSha256 ? { contentSha256 } : null)
      return {
        ...pick(row, ['id', 'name', 'content', 'kind', 'status', 'export_status', 'source_message_id', 'source_response_sha256', 'previous_document_id', 'previous_content_sha256']),
        ...evidence,
        ...(contentSha256 ? { content_sha256: contentSha256 } : {}),
        ...(row?.export_error ? { export_error: 'Word 文件生成失败，正文已保存，可稍后重试导出。' } : {})
      }
    })
    for (const key of ['source', 'core', 'plan']) if (object(data[key])) result[key] = pick(data[key], ['content'])
    for (const key of ['outline_batches', 'script_batches']) result[key] = array(data[key]).map(row => pick(row, ['id', 'content', 'status', 'start', 'end', 'final']))
    result.exports = []
    for (const row of array(data.exports)) {
      let handle
      try { handle = await this.files.registerAs(viewer, sourceUser, row?.path ?? row?.destination, 'export') } catch (error) { if (!error.status) throw error }
      if (handle) result.exports.push({ ...pick(row, ['name', 'artifact_name', 'artifact_id', 'format', 'kind', 'source_kind', 'status', 'content_verified', 'layout_verified', 'content_sha256', 'sha256', 'source_message_id', 'source_response_sha256', 'previous_document_id', 'previous_content_sha256']), ...documentEvidence(row), path: handle })
    }
    return result
  }
  async businessResult(user, value) {
    return this.businessResultAs(user, user, value)
  }
  async businessResultAs(viewer, sourceUser, value, { historyRow = false, spilloverBudget = null } = {}) {
    let raw = value
    if (typeof raw === 'string' && raw.startsWith('<persisted-output>')) {
      const source = raw.match(/^Full output saved to: (.+)$/m)?.[1]
      let resolved = null
      if (source && /\/cache\/spillover\/call_[\w-]+\.txt$/.test(source)
        && !(viewer.id !== sourceUser.id && this.backend.isSleepingEmployee?.(sourceUser))) {
        try {
          resolved = await withSpilloverSlot(spilloverBudget, async () => {
            const target = await this.backend.file(sourceUser, source)
            // 内容读取发生在账号隔离进程内，路径校验与打开之间的替换不能借宿主进程越界。
            return readReceipt(await this.backend.fetch('/api/fs/download', sourceUser, { path: target }), spilloverBudget)
          })
        } catch { resolved = null }
      }
      if (resolved == null) {
        return unconfirmedSpilloverResult(viewer, this, value)
      }
      raw = resolved
    }
    const data = object(raw)
    const rawText = typeof raw === 'string' ? raw.trim() : ''
    const nonJsonFailure = !data && /\[TOOL_ERROR\]|(?:APIConnectionError|PermissionError|ValueError|Traceback)|\b(?:Error|Failed):/i.test(rawText)
    const failed = nonJsonFailure || data?.ok === false || data?.success === false || Boolean(data?.error) || typeof data?.exit_code === 'number' && data.exit_code !== 0
    const result = { ok: !failed, summary: failed ? '创作操作未完成，请根据当前阶段继续处理。' : '创作操作已返回。' }
    if (failed) {
      result.error = '创作操作未完成。'
      if (nonJsonFailure) result.error_kind = 'tool_execution_error'
      if (typeof data?.blocked_reason === 'string') result.blocked_reason = data.blocked_reason
      if (typeof data?.required_user_action === 'string') {
        result.required_user_action = this.display(viewer, data.required_user_action)
        result.summary = result.required_user_action
      }
      if (typeof data?.retryable === 'boolean') result.retryable = data.retryable
    }
    if (data?.saved === true) result.saved = true
    if (['ready', 'pending', 'internal', 'failed'].includes(data?.export_status)) result.export_status = data.export_status
    if (data?.export_status === 'failed') result.export_error = 'Word 文件生成失败，正文已保存，可稍后重试导出。'
    const receipt = object(data?.receipt)
    if (receipt) {
      let handle
      try { handle = await this.files.registerAs(viewer, sourceUser, receipt.path ?? receipt.destination, 'export') } catch (error) { if (!error.status) throw error }
      if (handle) result.receipt = { ...pick(receipt, ['name', 'format', 'artifact_id', 'artifact_name', 'kind', 'source_kind', 'status', 'content_verified', 'layout_verified', 'content_sha256', 'sha256', 'source_message_id', 'source_response_sha256']), ...documentEvidence(receipt), path: handle }
    }
    // 稿件核验结论只带公开部分：是否通过、剩余返修次数、问题类型与集号/差额，界面据此在正文下方写明 稿件核验发现了什么。
    const quality = object(data?.quality_check)
    if (quality && typeof quality.status === 'string') result.quality_check = {
      ...pick(quality, ['status', 'revisions_remaining', 'document_id', 'content_sha256', 'previous_document_id', 'previous_content_sha256']),
      issues: (Array.isArray(quality.issues) ? quality.issues : []).slice(0, 12)
        .flatMap(issue => object(issue) && typeof issue.code === 'string' ? [pick(issue, ['code', 'episode', 'difference'])] : [])
    }
    const projectInput = historyRow ? narrowHistoricalAgentProject(data) : data?.project
    const project = await this.projectAs(viewer, sourceUser, projectInput)
    if (project) { result.project = project; if (!failed) result.summary = result.receipt ? '稿件已保存，Word 文件可下载。' : '项目阶段已更新。' }
    if (data?.saved === true && data?.export_status === 'failed') result.summary = result.export_error
    return result
  }
  async text(user, value, role = 'assistant') {
    return this.textAs(user, user, value, role)
  }
  async textAs(viewer, sourceUser, value, role = 'assistant', row = null) {
    let text = coerceUserText(value)
    if (role === 'user') text = stripAttachedContext(peelLeadingGatewayNotices(text, row).text)
    else text = publicRuntimeFailure(text)
    text = await this.files.outgoingAs(viewer, sourceUser, text)
    if (role === 'assistant') text = await this.files.localLinksAs(viewer, sourceUser, text)
    return role === 'user' ? text : this.hideDetails(this.display(sourceUser, text))
  }
  async nativeMessages(user, rows) {
    return Promise.all(logicalMessages(rows).map(async row => {
      if (!row || typeof row !== 'object') return row
      const result = { ...row }
      for (const key of HIDDEN_HISTORY_KEYS) delete result[key]
      if (row.role === 'user') {
        if (result.display_metadata !== undefined) {
          const cleanMeta = sanitizePublicDisplayMetadata(result.display_metadata)
          if (cleanMeta === undefined) delete result.display_metadata
          else result.display_metadata = cleanMeta
        }
        if (Array.isArray(result.display_segments) && result.display_segments.every(item => typeof item === 'string')) {
          result.display_segments = result.display_segments.map(stripAttachedContext)
          result.display_content = result.display_segments.join('\n\n')
          return result
        }
        const trusted = row.display_content == null ? extractTrustedMergedSegments(coerceUserText(row.text ?? row.content), row) : null
        if (trusted) {
          if (trusted.hidden) {
            result.display_kind = 'hidden'
            return result
          }
          const cleanSegments = trusted.segments.map(stripAttachedContext)
          result.display_content = cleanSegments.join('\n\n')
          if (cleanSegments.length > 1) result.display_segments = cleanSegments
          return result
        }
        for (const key of ['content', 'text', 'display_content']) {
          if (typeof result[key] === 'string') result[key] = stripAttachedContext(result[key])
        }
        return result
      }
      if (row.role === 'tool') {
        if (row.content_omitted === true || !('content' in result) || result.content == null) {
          delete result.content
          result.content_omitted = true
        } else {
          result.content = compactNativeToolContent(result.content)
        }
        return result
      }
      if (row.role !== 'assistant') return result
      for (const key of ['content', 'text', 'display_content']) if (typeof result[key] === 'string') result[key] = await this.hideDetails(await this.files.localLinks(user, publicRuntimeFailure(result[key])))
      return result
    }))
  }
  async displayMetadata(user, value, kind) {
    const data = object(value) || {}, result = pick(data, ['delegation_id', 'task_count', 'completed_count', 'failed_count', 'duration_seconds', 'interrupted'])
    // 后台进程的 display_text 包含命令；仅子代理完成摘要由公开目标组成。
    if (kind === 'async_delegation_complete' && typeof data.display_text === 'string') result.display_text = await this.text(user, data.display_text)
    if (data.notification_category === 'diagnostic') result.notification_category = 'diagnostic'
    return result
  }
  async subagent(user, value) {
    const result = pick(value, subagentFields)
    if (typeof value?.goal === 'string') result.goal = await this.text(user, value.goal)
    if (subagentStatuses.has(value?.status)) result.status = value.status
    for (const key of ['tool_name', 'last_tool']) if (typeof value?.[key] === 'string') result[key] = safeName(value[key])
    return this.backend.modelNames?.info(user, result, this.backend.catalogs.get(user.id)) || result
  }
  async inflight(user, value) {
    const data = object(value)
    if (!data) return undefined
    const result = { ...pick(data, ['streaming', 'status', 'recoverable']), assistant: await this.text(user, data.assistant) }
    if (displayKinds.has(data.display_kind)) {
      result.display_kind = data.display_kind
      result.display_metadata = await this.displayMetadata(user, data.display_metadata, data.display_kind)
      result.user = result.display_metadata.display_text || noticeTexts[data.display_kind]
    } else result.user = await this.text(user, data.user, 'user')
    if (Array.isArray(data.corrections)) result.corrections = await Promise.all(data.corrections.filter(value => typeof value === 'string').map(value => this.text(user, value, 'user')))
    if (Array.isArray(data.correction_offsets) && data.correction_offsets.length === result.corrections?.length && data.correction_offsets.every(value => Number.isInteger(value) && value >= 0)) result.correction_offsets = data.correction_offsets
    if (data.error) result.error = '本轮创作未完成，请重试。'
    return result
  }
  async toolResult(user, name, value, args) {
    return this.toolResultAs(user, user, name, value, args)
  }
  async toolResultAs(viewer, sourceUser, name, value, args, options) {
    const result = await this.businessResultAs(viewer, sourceUser, value, options)
    if (result === null) return null
    if (name === 'image_generate') {
      const data = object(value)
      if (data?.success === true && typeof data.image === 'string') {
        const handle = await this.files.registerAs(viewer, sourceUser, data.image, 'image')
        if (handle) Object.assign(result, { image: handle, summary: '图片已生成，可查看和下载。', success: true })
      }
      if (!result.image) Object.assign(result, { ok: false, success: false, error: '图片未生成，请检查生图模型配置或稍后重试。' })
    }
    if (['skill_view', 'skills_list'].includes(name)) result.summary = publicSkillSummary(name, publicSkillArguments(object(args)), result)
    return result
  }
  async messages(user, value) {
    return this.messagesAs(user, user, value)
  }
  async messagesAs(viewer, sourceUser, value) {
    const spilloverBudget = createSpilloverBudget()
    const structuredTools = new Set(['skill_view', 'skills_list', 'drama_submit', 'drama_confirm', 'drama_agent_document', 'drama_export', 'drama_export_docx', 'image_generate'])
    const projected = await Promise.all(logicalMessages(value).map(async row => {
      if (row?.display_kind === 'hidden' || !['user', 'assistant', 'tool'].includes(row?.role)) return null
      const base = pick(row, ['row_id', 'id', 'role', 'tool_call_id', 'timestamp'])
      if (displayKinds.has(row.display_kind)) { base.display_kind = row.display_kind; base.display_metadata = await this.displayMetadata(sourceUser, row.display_metadata, row.display_kind) }
      if (row.role === 'tool') {
        const name = row.name || row.tool_name
        const hasPersistedContent = 'content' in row && row.content !== null && row.content !== undefined
        const hasFallbackText = !hasPersistedContent && typeof row.text === 'string' && Boolean(row.text.trim())
        const receipt = hasPersistedContent ? row.content : hasFallbackText ? row.text : null
        // 紧凑历史省略正文或落盘全文不可读时保留未知态，合法空输出与未提供回执严格区分。
        const missing = row.content_omitted === true
          || receipt === null
          || (typeof receipt === 'string' && !receipt.trim() && (!hasPersistedContent || structuredTools.has(name)))
        if (missing) {
          return { ...base, name: safeName(name), args: publicArguments(name, row.args), content: null, ...(row.content_omitted ? { content_omitted: true } : {}) }
        }
        const projectedReceipt = await this.toolResultAs(viewer, sourceUser, name, receipt, row.args, { historyRow: true, spilloverBudget })
        if (projectedReceipt === null) {
          return { ...base, name: safeName(name), args: publicArguments(name, row.args), content: null, content_omitted: true }
        }
        return { ...base, name: safeName(name), args: publicArguments(name, row.args), content: projectedReceipt }
      }
      if (base.display_kind) {
        const content = base.display_metadata.display_text || noticeTexts[base.display_kind]
        return { ...base, content, text: content }
      }
      if (row.role === 'user') {
        const resolved = resolveUserSegments(row)
        if (resolved.hidden) return null
        const cleanSegments = await Promise.all(
          resolved.segments.map(segment => this.files.outgoingAs(viewer, sourceUser, stripAttachedContext(segment)))
        )
        const content = cleanSegments.join('\n\n')
        if (/^\[(?:STILL IN PROGRESS|ASYNC DELEGATION)/.test(content)) return null
        return { ...base, content, text: content, ...(cleanSegments.length > 1 ? { display_segments: cleanSegments } : {}) }
      }
      const rawSource = row.display_content !== undefined && row.display_content !== null ? row.display_content : (row.text ?? row.content)
      const content = await this.textAs(viewer, sourceUser, rawSource, row.role, row)
      return { ...base, content, text: content }
    }))
    return projected.filter(Boolean)
  }
  modelInfo(user, value, sessionId) {
    const result = info(value)
    const slot = sessionId && this.backend.runtimeStates.get(sessionId)?.modelDisplaySlot
    const catalog = this.backend.catalogs.get(user.id)
    if (!this.backend.modelNames) return result
    const state = sessionId && this.backend.runtimeStates.get(sessionId)
    const model = value?.model || state?.model
    const provider = value?.provider || state?.provider
    const normalizeProvider = candidate => String(candidate || '').replace(/^custom:/, '')
    const normalizedProvider = normalizeProvider(provider)
    const source = array(catalog?.providers).find(row => row.slug === provider
      || normalizeProvider(row.slug) === normalizedProvider
      || array(row.aliases).some(alias => alias === provider || normalizeProvider(alias) === normalizedProvider))
    const projected = this.backend.modelNames.info(user, result, catalog, slot)
    if (model && projected.model && source?.capabilities && Object.hasOwn(source.capabilities, model)) {
      projected.model_capabilities = { model: projected.model, capabilities: safeCapabilities(source.capabilities, [model])[model] }
    }
    return projected
  }
  async catalog(user, value) {
    const providers = array(value?.providers).filter(row => row?.authenticated !== false).map(row => {
      const models = array(row.models).filter(model => typeof model === 'string')
      return { slug: String(row.slug || ''), aliases: array(row.aliases).filter(alias => typeof alias === 'string'), name: this.display(user, row.name || '创作模型'), models, capabilities: safeCapabilities(row.capabilities, models), image_models: array(row.image_models).filter(model => typeof model === 'string'), image_model: typeof row.image_model === 'string' ? row.image_model : '' }
    })
    const result = { ...pick(value, ['model', 'provider']), providers }
    if (typeof this.backend.setCatalog === 'function') this.backend.setCatalog(user.id, result)
    else this.backend.catalogs.set(user.id, result)
    return this.backend.modelNames ? this.backend.modelNames.catalog(user, result) : result
  }
  request(user, frame) {
    // 创作页面只承接剧本确认；技术权限仍由 Hermes 拒绝路径处理，超级管理员也不例外。
    const params = frame.params
    if (!params?.session_id || this.backend.runtimeOwners.get(params.session_id) !== user.id) return null
    if (frame.method === 'clarify') return { jsonrpc: '2.0', id: frame.id, method: 'clarify', params: { session_id: params.session_id,
      questions: array(params.questions).map(row => ({ qid: String(row.qid || ''), question: this.display(user, row.question), choices: array(row.choices).filter(value => typeof value === 'string').map(value => this.display(user, value)) })) } }
    const key = params.pattern_key
    if (frame.method !== 'approval' || typeof key !== 'string' || !/^plugin_rule:jubao-drama:[a-f0-9]{32}$/.test(key) || array(params.pattern_keys).some(value => value !== key)) return null
    return { jsonrpc: '2.0', id: frame.id, method: 'approval', params: { ...pick(params, ['session_id', 'request_id']), description: this.display(user, params.description), choices: ['once', 'deny'], allow_permanent: false, allow_session: false } }
  }
  answer(user, question, frame) {
    if (frame.error) return { jsonrpc: '2.0', id: frame.id, error: { code: -32601, message: '当前页面无法处理此请求。' } }
    if (question.method === 'approval') return { jsonrpc: '2.0', id: frame.id, result: { choice: frame.result?.choice === 'once' ? 'once' : 'deny' } }
    const answers = object(frame.result?.answers) || {}, accepted = {}
    for (const row of question.params.questions) if (typeof answers[row.qid] === 'string') accepted[row.qid] = answers[row.qid].slice(0, 20000)
    return { jsonrpc: '2.0', id: frame.id, result: { answers: accepted } }
  }
  async event(user, frame, streams = this.streams) {
    if (frame.method === 'event') frame = { ...frame, params: { ...frame.params, payload: errorEventPayload(frame.params?.type, frame.params?.payload || {}) } }
    if (!isEmployee(user)) {
      const event = frame.method === 'event' && frame.params, payload = event?.payload || {}
      if (event?.type === 'session.info') return { ...frame, params: { ...event, payload: this.modelInfo(user, payload, event.session_id) } }
      if (event?.type?.startsWith('subagent.')) return { ...frame, params: { ...event, payload: await this.subagent(user, payload) } }
      if (event?.type === 'message.start') streams.delete(user.id + ':' + event.session_id)
      if (event?.type === 'message.delta') this.stream(user, event.session_id, payload.text ?? payload.delta, streams)
      if (['message.complete', 'message.interim'].includes(event?.type)) return { ...frame, params: { ...event, payload: { ...payload, text: await this.finish(user, event.session_id, payload.text, streams) } } }
      return frame
    }
    if (frame.method !== 'event') return null
    const event = frame.params || {}, p = event.payload || {}, type = event.type
    if (type === 'gateway.ready') return { jsonrpc: '2.0', method: 'event', params: { type, payload: pick(p, ['replay_epoch', 'heartbeat']) } }
    if (!event.session_id || this.backend.runtimeOwners.get(event.session_id) !== user.id) return null
    const handlers = {
      'message.start': () => { streams.delete(user.id + ':' + event.session_id); return pick(p, ['message_id']) },
      'message.delta': () => ({ text: this.stream(user, event.session_id, p.text ?? p.delta, streams) }),
      'message.interim': async () => ({ ...pick(p, ['already_streamed']), text: await this.finish(user, event.session_id, p.text, streams) }),
      'message.complete': async () => ({ ...pick(p, ['status', 'response_previewed', 'response_transformed', 'recoverable', 'partial']), text: await this.finish(user, event.session_id, p.text, streams), ...(p.error || p.failure_reason ? { error: this.display(user, publicError(p.error || p.failure_reason, '本轮创作未完成，请重试。')) } : {}) }),
      'tool.start': () => ({ ...pick(p, ['tool_id']), name: safeName(p.name), args: publicArguments(p.name, p.args) }),
      'tool.complete': async () => ({ ...pick(p, ['tool_id', 'duration_s']), name: safeName(p.name), args: publicArguments(p.name, p.args), result: await this.toolResult(user, p.name, p.result ?? p.result_text, p.args) }),
      'tool.generating': () => ({ name: safeName(p.name) }),
      'session.info': () => this.modelInfo(user, p, event.session_id),
      'session.title': () => ({ title: this.display(user, p.title) }),
      'request.cancel': () => pick(p, ['id']),
      'error': () => ({ message: this.display(user, publicError(p.message)) }),
      'status.update': () => publicStatus(p),
      'review.summary': async () => ({ text: await this.text(user, p.text) }),
      'background.complete': async () => ({ ...pick(p, ['task_id']), text: await this.text(user, p.text) }),
      'notification.show': async () => ({ ...pick(p, ['key', 'id', 'ttl_ms']), level: ['info', 'warn', 'error', 'success'].includes(p.level) ? p.level : 'info', kind: ['sticky', 'ttl', 'agent'].includes(p.kind) ? p.kind : 'ttl', text: await this.text(user, p.text) }),
      'notification.clear': () => pick(p, ['key']),
      // 保留模型活动信号；等待动画、内部推理正文及其附带字段不进入员工页面。
      'thinking.delta': () => ({}),
      'reasoning.delta': () => ({}),
      'reasoning.available': () => ({}),
      ...Object.fromEntries(['spawn_requested', 'start', 'progress', 'thinking', 'tool', 'complete'].map(name => ['subagent.' + name, () => this.subagent(user, p)]))
    }
    if (!Object.hasOwn(handlers, type)) return null
    return { jsonrpc: '2.0', method: 'event', params: { ...pick(event, ['type', 'session_id', 'seq', 'epoch', 'replayed', 'timestamp']), payload: await handlers[type]() } }
  }
  async rpc(user, call, frame, onRequest) {
    if (frame.error) return { jsonrpc: '2.0', id: frame.id, error: { code: typeof frame.error.code === 'number' ? frame.error.code : 503, message: isEmployee(user) ? this.display(user, publicError(frame.error.message)) : publicError(frame.error.message) } }
    if (call.method === 'model.options' && !frame.error) {
      let value = frame.result
      try { value = await enrichReasoning(value, this.backend.homeFor(user), this.backend.repoRoot, this.backend.workerPool?.nativeRuntime) }
      catch { /* 能力目录不可用时保留模型列表，不猜测可调档位。 */ }
      return { ...frame, result: await this.catalog(user, value) }
    }
    const value = frame.result || {}
    if (call.method === 'session.active_list' && frame.result) return { ...frame, result: { sessions: array(value.sessions)
      .filter(row => typeof row?.id === 'string' && this.backend.runtimeOwners.get(row.id) === user.id
        && typeof this.backend.runtimeStates.get(row.id)?.storedSessionId === 'string'
        && ['idle', 'starting', 'waiting', 'working', 'streaming', 'resuming'].includes(row.status))
      .map(row => ({ id: row.id, session_key: this.backend.runtimeStates.get(row.id).storedSessionId, status: row.status })) } }
    const openRequests = () => array(value.open_requests).map(row => onRequest(row)).filter(Boolean)
    if (!isEmployee(user)) {
      const result = { ...value }
      if (object(value.info)) result.info = this.modelInfo(user, value.info, value.session_id || call.params?.session_id)
      if (call.method === 'config.set' && value.key === 'model' && typeof value.value === 'string') result.value = result.info?.model || ''
      if (Array.isArray(value.subagents)) result.subagents = await Promise.all(value.subagents.map(row => this.subagent(user, row)))
      if (Array.isArray(value.open_requests)) result.open_requests = openRequests()
      if (Array.isArray(value.messages)) {
        result.messages = await this.nativeMessages(user, value.messages)
        if (typeof value.tool_results_complete === 'boolean') {
          const omittedTool = result.messages.some(r => r?.role === 'tool' && (r.content_omitted === true || r.content == null))
          result.tool_results_complete = Boolean(value.tool_results_complete && !omittedTool && !result.messages_omitted && !result.hydrating)
        }
      }
      if (object(value.inflight)) result.inflight = { ...value.inflight, assistant: await this.files.localLinks(user, value.inflight.assistant) }
      if (Array.isArray(value.events)) {
        result.events = []
        const replayStreams = new Map()
        for (const row of value.events) result.events.push((await this.event(user, { method: 'event', params: row }, replayStreams)).params)
      }
      return frame.result ? { ...frame, result } : frame
    }
    const handlers = {
      'gateway.ping': () => ({ pong: true }),
      'client.capabilities': () => ({ ok: true }),
      'model.options': () => this.catalog(user, value),
      'config.set': () => {
        const projected = this.modelInfo(user, value.info, call.params?.session_id)
        return { ...pick(value, ['key', 'value', 'scope', 'deferred', 'confirm_required']), ...(value.key === 'model' ? { value: projected.model || '' } : {}), info: projected }
      },
      'session.list': () => ({ sessions: array(value.sessions).map(row => ({ ...pick(row, ['id', 'resolved_id', 'started_at', 'message_count', 'live_message_count']), title: this.display(user, row.title), preview: this.display(user, sanitizeSidebarPreview(row.preview)) })) }),
      'session.create': async () => ({ ...pick(value, ['session_id', 'stored_session_id', 'running', 'turn_started_at', 'message_count']), messages: await this.messages(user, value.messages), info: this.modelInfo(user, value.info, value.session_id), open_requests: openRequests() }),
      'session.resume': async () => {
        const projectedMessages = await this.messages(user, value.messages)
        const omittedTool = projectedMessages.some(r => r?.role === 'tool' && (r.content_omitted === true || r.content == null))
        return {
          ...pick(value, ['session_id', 'stored_session_id', 'running', 'turn_started_at', 'message_count', 'status', 'hydrating', 'messages_omitted', 'started_at']),
          ...(typeof value.tool_results_complete === 'boolean'
            ? { tool_results_complete: Boolean(value.tool_results_complete && !omittedTool && !value.messages_omitted && !value.hydrating) }
            : {}),
          messages: projectedMessages,
          info: this.modelInfo(user, value.info, value.session_id),
          open_requests: openRequests(),
          ...(object(value.inflight) ? { inflight: await this.inflight(user, value.inflight) } : {}),
          ...(object(value.auto_continue) ? { auto_continue: pick(value.auto_continue, ['attempt', 'interrupted_at']) } : {})
        }
      },
      'subagent.list': async () => ({ subagents: await Promise.all(array(value.subagents).map(row => this.subagent(user, row))), delegations: await Promise.all(array(value.delegations).map(async row => ({ ...pick(row, ['delegation_id', 'task_index', 'dispatched_at', 'completed_at']), ...(subagentStatuses.has(row?.status) ? { status: row.status } : {}), goal: await this.text(user, row?.goal) }))) }),
      'session.events.since': async () => {
        const events = [], replayStreams = new Map()
        for (const row of array(value.events)) { const event = await this.event(user, { method: 'event', params: row }, replayStreams); if (event) events.push(event.params) }
        return { ...pick(value, ['session_id', 'count', 'epoch', 'truncated', 'latest_seq']), events, open_requests: openRequests() }
      },
      'session.interrupt': () => pick(value, ['interrupted', 'ok', 'status']),
      'prompt.submit': () => pick(value, ['accepted', 'ok', 'status', 'queued', 'session_id']),
      'file.attach': async () => {
        const handle = value.attached && await this.files.register(user, value.path)
        if (!handle) return { attached: false, name: call.params.name, path: '', ref_path: '', ref_text: '', uploaded: false }
        return { attached: true, name: call.params.name, path: handle, ref_path: handle, ref_text: '@file:`' + handle + '`', uploaded: Boolean(value.uploaded) }
      }
    }
    return { jsonrpc: '2.0', id: frame.id, result: Object.hasOwn(handlers, call.method) ? await handlers[call.method]() : {} }
  }
}
