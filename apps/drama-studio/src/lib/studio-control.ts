import { attachmentText } from './attachments'

/** 工作台标准用户消息控制头起始标记。 */
export const STUDIO_CONTROL_START = '【本轮语言偏好】\n'
export const STUDIO_USER_MARKER = '\n\n【用户本轮消息】\n'

export interface ParsedUserSegment {
  /** 是否为带有完整【本轮语言偏好】头与【用户本轮消息】尾边界的受信任工作台控制段。 */
  isStudio: boolean
  /** 仅当 isStudio 为 true 时存在：从【本轮语言偏好】至【用户本轮消息】之前的控制头（LF）。 */
  header?: string
  /** 本段面向用户的正文（LF，已截掉本段附带的 Attached Context / Context Warnings）。 */
  body: string
}

const GATEWAY_NOTICE_BODY =
  '(?:The active model for this chat has changed to [^\\n\\]]+\\.(?: From this point forward, use this runtime metadata when answering questions about what model\\/provider is active\\.)?'
  + '|The user has (?:changed|cleared) the (?:assistant\'s personality|personality overlay)\\.[^\\n\\]]*'
  + '|Your previous (?:response|tool call|message) [^\\n\\]]+'
  + '|The previous response was cut off [^\\n\\]]+'
  + '|Continue now\\. Execute the required tool calls [^\\n\\]]+'
  + '|This conversation is now being answered on a different interface: [^\\n\\]]+'
  + '|These tools stay listed for this conversation [^\\n\\]]+'
  + '|the previous turn ended UNFINISHED — [^\\n\\]]+'
  + '|You edited code in this turn, [^\\n\\]]+'
  + '|You are a Hermes kanban worker\\. [^\\n\\]]+)'

const LEADING_GATEWAY_NOTICE_RE = new RegExp(`^(?:\\[System: ${GATEWAY_NOTICE_BODY}\\][ \\t]*\\n(?:[ \\t]*\\n)*)+`)

/** 严格优先读取展示副本（display_content）；仅在缺失时退回 text/content。 */
export function messageDisplayValue(message: { display_content?: unknown; text?: unknown; content?: unknown }): unknown {
  if (message.display_content !== undefined && message.display_content !== null) return message.display_content
  return message.text ?? message.content
}

/** 仅在单一分段内截掉附带的内部上下文说明（兼容 CRLF），绝不在附件内容中提前停止。 */
export function stripAttachedContext(body: string): string {
  return body.replace(/\r\n?/g, '\n').split(/\n\n--- (?:Attached Context|Context Warnings) ---/, 1)[0]
}

function parseStrictStudioHeader(text: string): { header: string; body: string } | null {
  if (!text.startsWith(STUDIO_CONTROL_START)) return null
  const markerIdx = text.indexOf(STUDIO_USER_MARKER)
  if (markerIdx < 0) return null
  // 若起止之间再次出现【本轮语言偏好】头，说明首段残缺且试图借用后续示例的尾标志，一律拒绝。
  const nestedHeader = text.indexOf(`\n${STUDIO_CONTROL_START}`, STUDIO_CONTROL_START.length)
  if (nestedHeader >= 0 && nestedHeader < markerIdx) return null
  return {
    header: text.slice(0, markerIdx),
    body: stripAttachedContext(text.slice(markerIdx + STUDIO_USER_MARKER.length))
  }
}

/**
 * 解析单条已确认边界的用户分段（兼容 CRLF）；绝不凭空行或正文示例拆分新段。
 * allowLeadingGatewayStrip 仅用于尚未带 display_segments 的历史单段兼容，且仅在剩余文本构成完整控制段时生效。
 */
export function parseSingleUserSegment(raw: string, allowLeadingGatewayStrip = true): ParsedUserSegment {
  if (typeof raw !== 'string') return { isStudio: false, body: '' }
  const normalized = raw.replace(/\r\n?/g, '\n')
  const candidate = allowLeadingGatewayStrip && normalized.startsWith('[System:')
    ? normalized.replace(LEADING_GATEWAY_NOTICE_RE, '')
    : normalized
  const studio = parseStrictStudioHeader(candidate)
  if (studio) return { isStudio: true, header: studio.header, body: studio.body }
  return { isStudio: false, body: stripAttachedContext(normalized) }
}

/**
 * 按服务端保留的可信分段（display_segments）独立解析用户消息；无 display_segments 时仅按单段解析展示副本。
 */
export function parseMessageUserSegments(message: {
  display_segments?: unknown
  display_content?: unknown
  text?: unknown
  content?: unknown
}): ParsedUserSegment[] {
  if (
    Array.isArray(message.display_segments)
    && message.display_segments.length > 0
    && message.display_segments.every(item => typeof item === 'string')
  ) {
    return message.display_segments.map(segment => parseSingleUserSegment(segment, false))
  }
  return [parseSingleUserSegment(attachmentText(messageDisplayValue(message)), true)]
}
