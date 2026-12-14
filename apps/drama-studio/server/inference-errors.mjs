const MESSAGES = {
  request_invalid: '创作请求参数不正确，请检查模型选项或重新打开对话。',
  model_not_allowed: '当前接入不支持所选模型，请切换到可用模型。',
  request_unauthorized: '创作请求验证已失效，请重新连接。',
  request_forbidden: '当前创作请求不符合接入权限要求。',
  request_not_found: '创作请求地址不存在，请重新连接。',
  request_method_not_allowed: '此创作接口不支持当前请求方式。',
  request_conflict: '创作接入状态已变化，请重新连接后继续。',
  request_too_large: '本次创作请求过大，请减少附件或分段提交。',
  queue_full: '当前账号的创作请求较多，等待队列已满，请稍后重试。',
  queue_timeout: '等待其他创作请求结束超时，请稍后继续。',
  provider_rate_limited: '模型服务返回限流，请稍后重试。',
  request_cancelled: '这次创作请求已取消。',
  provider_first_response_timeout: '模型长时间未开始返回内容，本次等待已超时，请稍后继续。',
  provider_idle_timeout: '模型响应长时间没有新数据，本次连接已超时，已返回的内容会保留。',
  provider_total_timeout: '本次模型请求已达到最长等待时间，请分段继续。',
  context_length_exceeded: '本次资料超过模型上下文限制，请精简资料或压缩对话后继续。',
  provider_authentication_failed: '模型接入认证失败，请管理员检查接入配置。',
  provider_response_schema_rejected: '模型服务未接受本次结构化输出格式。',
  provider_reasoning_required: '模型服务要求开启思考模式。',
  provider_reasoning_rejected: '模型服务未接受本次思考参数。',
  provider_content_filtered: '模型服务对本次内容触发了安全限制。',
  provider_request_rejected: '模型服务未接受本次请求，请查看后台诊断记录。',
  provider_unavailable: '创作模型服务暂时不可用，请稍后重试。',
  provider_stream_incomplete: '模型连接结束时没有完整回执，已返回的内容会保留。',
  provider_connection_failed: '暂时无法连接模型服务，请稍后重试。'
}

// 字段名不是安全边界：供应商可能把正文放进 code/type，只记录已知枚举。
const diagnosticEnums = {
  upstreamCode: new Set(['context_length_exceeded', 'invalid_api_key', 'invalid_request_error', 'rate_limit_exceeded',
    'insufficient_quota', 'model_not_found', 'content_filter', 'content_policy_violation', 'data_inspection_failed',
    'invalid_turn_order', 'thought_signature_required',
    'server_error', 'internal_server_error', 'service_unavailable', 'upstream_overloaded', 'overloaded_error']),
  upstreamType: new Set(['invalid_request_error', 'authentication_error', 'permission_error', 'not_found_error',
    'rate_limit_error', 'insufficient_quota', 'content_filter', 'content_policy_violation', 'data_inspection_failed',
    'api_error', 'server_error', 'overloaded_error', 'gateway_error']),
  causeCode: new Set(['ECONNREFUSED', 'ECONNRESET', 'ECONNABORTED', 'EPIPE', 'ETIMEDOUT', 'ENOTFOUND', 'EAI_AGAIN',
    'ENETUNREACH', 'EHOSTUNREACH', 'EADDRNOTAVAIL', 'ERR_TLS_CERT_ALTNAME_INVALID', 'CERT_HAS_EXPIRED',
    'DEPTH_ZERO_SELF_SIGNED_CERT', 'SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
    'UNABLE_TO_GET_ISSUER_CERT_LOCALLY', 'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_HEADERS_TIMEOUT', 'UND_ERR_BODY_TIMEOUT',
    'UND_ERR_SOCKET', 'UND_ERR_ABORTED', 'UND_ERR_DESTROYED', 'UND_ERR_CLOSED', 'UND_ERR_RES_CONTENT_LENGTH_MISMATCH']),
  causeName: new Set(['Error', 'TypeError', 'AggregateError', 'AbortError', 'TimeoutError', 'ConnectTimeoutError',
    'HeadersTimeoutError', 'BodyTimeoutError', 'SocketError', 'RequestAbortedError']),
  causeSyscall: new Set(['connect', 'read', 'write', 'getaddrinfo', 'getnameinfo', 'send', 'recv']),
}

function safeDiagnosticFields(values) {
  const fields = {}
  for (const [name, allowed] of Object.entries(diagnosticEnums)) {
    if (allowed.has(values[name])) fields[name] = values[name]
  }
  if (Number.isSafeInteger(values.causeErrno)) fields.causeErrno = values.causeErrno
  return fields
}

export function inferenceError(status, code, upstreamStatus, details = {}) {
  return Object.assign(new Error(code), { status, code, ...(upstreamStatus ? { upstreamStatus } : {}), ...details })
}

const incompleteReasons = new Set(['max_output_tokens', 'content_filter'])
const responseEvents = new Set(['response.completed', 'response.incomplete', 'response.failed', 'response.error', 'error'])

export function expectedIncompleteResponse(data) {
  const response = data?.response ?? data
  return (!data?.type || data.type === 'response.incomplete') && response?.status === 'incomplete'
    && !data?.error && !response.error && incompleteReasons.has(response.incomplete_details?.reason)
}

// OpenRouter 在余额不够覆盖进行中的请求时返回 402 in_flight_budget_exhausted（带 Retry-After），
// 等这些请求结束即可恢复，按限流转发给员工进程以便重试；余额真正耗尽返回的是其他 402，仍按拒绝处理。
export function admissionRetryAfter(status, data) {
  const metadata = data?.error?.metadata
  if (status !== 402 || metadata?.reason !== 'in_flight_budget_exhausted') return null
  const delay = Number(metadata.headers?.['Retry-After'])
  return Number.isFinite(delay) && delay > 0 ? delay : 0
}

export function upstreamFailure(status, data, options = {}) {
  const rawObj = data && typeof data === 'object' && !Array.isArray(data) ? data : {}
  const nestedError = (rawObj.error && typeof rawObj.error === 'object' && !Array.isArray(rawObj.error))
    ? rawObj.error
    : ((rawObj.response?.error && typeof rawObj.response.error === 'object' && !Array.isArray(rawObj.response.error))
      ? rawObj.response.error
      : (typeof rawObj.error === 'string' ? { message: rawObj.error } : null))
  const topEvent = ['error', 'response.failed', 'response.error'].includes(rawObj.type)
    || (!nestedError && (typeof rawObj.code === 'string' || typeof rawObj.message === 'string'))
  const error = {
    ...(topEvent ? {
      ...(typeof rawObj.code === 'string' ? { code: rawObj.code } : {}),
      ...(typeof rawObj.message === 'string' ? { message: rawObj.message } : {}),
      ...(typeof rawObj.param === 'string' ? { param: rawObj.param } : {}),
    } : {}),
    ...(nestedError || {}),
  }
  const detailItems = Array.isArray(data?.detail) ? data.detail.filter(item => item && typeof item === 'object') : []
  const normalizeLoc = loc => Array.isArray(loc)
    ? loc.map(part => String(part)).filter((part, idx) => !(idx === 0 && (part === 'body' || part === 'payload'))).join('.')
    : ''
  const parsedDetails = detailItems.map(item => ({
    loc: normalizeLoc(item.loc),
    type: typeof item.type === 'string' ? item.type.trim().toLowerCase() : '',
    msg: typeof item.msg === 'string' ? item.msg : '',
    input: item.input,
  }))
  const detailLocs = parsedDetails.map(item => item.loc).filter(Boolean)
  const detail = [
    String(error.code || error.type || ''),
    String(error.message || ''),
    typeof data?.detail === 'string' ? data.detail : '',
    ...parsedDetails.map(item => `${item.type} ${item.msg}`)
  ].filter(Boolean).join(' ')
  const response = data?.response ?? data
  // 只保留有限状态，供应商原始错误和未知 reason 可能包含请求正文或凭据。
  const diagnostic = {
    ...(responseEvents.has(data?.type) ? { upstreamEventType: data.type } : {}),
    ...(incompleteReasons.has(response?.incomplete_details?.reason) ? { upstreamIncompleteReason: response?.incomplete_details?.reason } : {}),
    ...safeDiagnosticFields({ upstreamCode: error.code, upstreamType: error.type })
  }
  const failure = (httpStatus, code) => Object.assign(inferenceError(httpStatus, code, status), diagnostic)
  if (status === 401 || status === 403) return failure(status, 'provider_authentication_failed')
  if (status === 429) return failure(429, 'provider_rate_limited')
  // 员工代理只传固定分类，使辅助调用可按原流程有界重试；明确的错误码和精确参数优先于自由文本匹配。
  const normCode = String(error.code || '').trim().toLowerCase()
  const normType = String(error.type || '').trim().toLowerCase()
  const structuredRequested = options?.structuredFormat !== false
  const param = typeof error.param === 'string' ? error.param.trim() : ''
  const namedParams = [param, ...detailLocs].filter(Boolean)
  const exactFormatParam = /^(?:response_format(?:\..+)?|text\.format(?:\..+)?|output_config(?:\.format(?:\..+)?)?|generation_config\.response_(?:json_)?schema(?:\..+)?|response_(?:json_)?schema|response(?:Json)?Schema|response[ _]mime[ _]type|json_schema|json_object|guided_grammar|xgrammar)$/i
  if (normCode === 'context_length_exceeded' || normType === 'context_length_exceeded') {
    return failure(400, 'context_length_exceeded')
  }
  const contentFilterCodes = new Set(['content_filter', 'content_policy_violation', 'data_inspection_failed', 'datainspectionfailed',
    'responsibleaipolicyviolation', 'new_sensitive'])
  const isContentFilterToken = token => Boolean(token) && (
    contentFilterCodes.has(token)
    || /^(?:input|output)(?:text|image|audio|video)?sensitivecontentdetected(?:\.[a-z0-9_.-]+)?$/i.test(token)
    || /^data_?inspection_?failed(?:\.[a-z0-9_.-]+)?$/i.test(token)
  )
  if ((status === 400 || status === 422 || status === 200 || !status)
    && !namedParams.some(p => exactFormatParam.test(p))
    && (isContentFilterToken(normCode) || isContentFilterToken(normType))) {
    return failure(status >= 400 && status < 500 ? status : 400, 'provider_content_filtered')
  }
  if (!namedParams.some(p => exactFormatParam.test(p)) && /\b(?:maximum context length|context[ _]length[ _]exceeded|context window)\b/i.test(detail)) {
    return failure(400, 'context_length_exceeded')
  }
  const formatToken = /(?:^|[^a-z0-9_])(?:response_format|text\.format|output_config(?:\.format)?|json_schema|json_object|json[ _-]mode|response_schema|response_json_schema|response(?:Json)?Schema)(?=$|[^a-z0-9_])/i
  const grammarToken = /\b(?:response[ _]mime[ _]type|guided_grammar|xgrammar|compile_grammar_error)\b/i
  const rejectionVerb = /\b(?:unsupported|not[ _-]support(?:ed)?|not[ _-]enabled|disabled|not[ _-]implemented|unknown (?:name|field|parameter)|unrecognized|invalid|cannot|str type expected|not[ _-]permitted|not[ _-]allowed|unavailable)\b/i
  const formatRejected = structuredRequested && (namedParams.some(p => exactFormatParam.test(p)) || (namedParams.length === 0 && (
    grammarToken.test(detail) || (formatToken.test(detail) && rejectionVerb.test(detail))
  )))
  if ((status === 400 || status === 422) && formatRejected) return failure(status, 'provider_response_schema_rejected')
  if ((status === 400 || status === 422) && options?.reasoningRequested === true) {
    const exactReasoningParam = /^(?:reasoning(?:[._](?:effort|enabled|summary|max_tokens))?|reasoning_effort|thinking(?:[._](?:type|budget_tokens))?|thinking_config|thinking_budget|enable_thinking|think)$/i
    const reasoningToken = /(?:^|[^a-z0-9_])(?:reasoning(?:[._]effort)?|thinking(?:_config|_budget)?|enable_thinking|think)(?=$|[^a-z0-9_])/i
    const unknownFieldVerb = /\b(?:unknown (?:name|field|parameter)|unrecognized (?:request argument|field|parameter)|unsupported (?:field|parameter)|parameter ['"`]?[a-z0-9_.-]+['"`]? is not supported|does not support (?:parameter|field)|extra inputs are not permitted|unexpected (?:field|keyword argument|property)|additional properties are not allowed)\b/i
    const mandatoryVerb = /\b(?:mandatory|cannot be (?:disabled|turned off)|can't be (?:disabled|turned off)|must be enabled|always enabled|reasoning is required)\b/i
    const isUnknownType = type => type === 'extra_forbidden' || type === 'unrecognized_field' || type.endsWith('.extra_forbidden')
    const isValueErrorType = type => type === 'enum' || type === 'literal_error' || type.startsWith('value_error')
    const isDisabledInput = val => val === false || ['none', 'off', 'disabled', 'false', '0'].includes(String(val ?? '').trim().toLowerCase())
    const matchesDisabledRejectionText = text => mandatoryVerb.test(text)
      || (/\b(?:none|disabled|off)\b/i.test(text) && /\b(?:minimal|low|medium|high|xhigh|max)\b/i.test(text))
      || /\b(?:invalid[ _-](?:value|option|enum)|unsupported[ _-](?:value|option|effort)|supported values|expected one of|must be one of|input should be)\b/i.test(text)
      || /['"`]?(?:none|disabled|off|false)['"`]?\s+(?:is\s+)?(?:not[ _-]supported|unsupported|invalid|not[ _-]allowed)\b/i.test(text)
      || /\b(?:not[ _-]support(?:ed)?|unsupported|invalid)\s+(?:value\s+)?['"`](?:none|disabled|off)['"`]/i.test(text)

    if (detailLocs.length > 0) {
      // 422 detail[] 按单项 loc 独立判定，避免同请求中 temperature 等无关字段的 extra_forbidden 干扰思考项分类。
      const reasoningItems = parsedDetails.filter(item => exactReasoningParam.test(item.loc))
      if (reasoningItems.length > 0) {
        const itemUnrecognized = reasoningItems.some(item => isUnknownType(item.type) || unknownFieldVerb.test(item.msg))
        if (itemUnrecognized) return failure(status, 'provider_reasoning_rejected')
        const itemDisableRejected = options?.reasoningDisabled === true && reasoningItems.some(item =>
          mandatoryVerb.test(item.msg)
          || isValueErrorType(item.type)
          || isDisabledInput(item.input)
          || matchesDisabledRejectionText(item.msg)
        )
        return failure(status, itemDisableRejected ? 'provider_reasoning_required' : 'provider_reasoning_rejected')
      }
    } else {
      const topDetail = [String(error.code || error.type || ''), String(error.message || ''), typeof data?.detail === 'string' ? data.detail : ''].filter(Boolean).join(' ')
      const reasoningParamMatched = Boolean(param) && exactReasoningParam.test(param)
      const reasoningDetailMatched = !param && reasoningToken.test(topDetail)
        && (rejectionVerb.test(topDetail) || mandatoryVerb.test(topDetail) || matchesDisabledRejectionText(topDetail))
      if (reasoningParamMatched || reasoningDetailMatched) {
        const fieldUnrecognized = [error.code, error.type].some(value => value === 'unknown_parameter' || value === 'unsupported_parameter' || value === 'unrecognized_parameter')
          || unknownFieldVerb.test(topDetail)
        if (fieldUnrecognized) return failure(status, 'provider_reasoning_rejected')
        const disableRejected = options?.reasoningDisabled === true && (
          [error.code, error.type].some(value => value === 'invalid_value' || value === 'invalid_enum_value' || value === 'invalid_reasoning_effort')
          || matchesDisabledRejectionText(topDetail)
        )
        return failure(status, disableRejected ? 'provider_reasoning_required' : 'provider_reasoning_rejected')
      }
    }
  }
  if (/context_length|context.window|maximum context|token.{0,30}(?:exceed|limit)/i.test(detail)) return failure(400, 'context_length_exceeded')
  const paramErrorCodes = new Set(['unknown_parameter', 'unsupported_parameter', 'unrecognized_parameter', 'invalid_parameter', 'invalid_value', 'missing_required_parameter'])
  const msgText = String(error.message || '')
  const contentFilterPhrase = /\b(?:(?:input|output)\s+data\s+may\s+contain\s+inappropriate\s+content|may\s+contain\s+inappropriate\s+content|data_inspection_failed|content\s+exists\s+risk|flagged\s+by\s+our\s+safety|violates\s+(?:our|openai's)\s+usage\s+policies|responses\s+cannot\s+be\s+generated\s+due\s+to\s+safety|blocked\s+by\s+(?:content\s+filter|safety))\b/i
  const looksLikeParamError = /\b(?:unknown|unrecognized|unsupported|unexpected|invalid|missing)\s+(?:request\s+)?(?:parameter|field|argument|property|option)\b/i.test(msgText)
  if ((status === 400 || status === 422 || status === 200 || !status)
    && namedParams.length === 0
    && !paramErrorCodes.has(normCode)
    && !looksLikeParamError
    && contentFilterPhrase.test(msgText)) {
    return failure(status >= 400 && status < 500 ? status : 400, 'provider_content_filtered')
  }
  if (status >= 400 && status < 500) {
    // 将常见的协议轮次/思考签名 400 归入低基数安全枚举，精确诊断优先于通用 invalid_request_error 且不泄露原文。
    if (!diagnostic.upstreamCode || diagnostic.upstreamCode === 'invalid_request_error') {
      if (/function call turn\s+(?:comes|must\s+come)\s+immediately\s+after|multiturn requests.*alternate/i.test(detail)) {
        diagnostic.upstreamCode = 'invalid_turn_order'
      } else if (/thought[_ -]?signature/i.test(detail)) {
        diagnostic.upstreamCode = 'thought_signature_required'
      }
    }
    return failure(status, 'provider_request_rejected')
  }
  if ((!data?.type || data.type === 'response.incomplete') && response?.status === 'incomplete' && !data?.error && !response.error) return failure(502, 'provider_stream_incomplete')
  return failure(502, 'provider_unavailable')
}

export function publicInferenceError(error, requestId) {
  const code = Object.hasOwn(MESSAGES, error?.code) ? error.code : 'provider_unavailable'
  return { error: { type: 'studio_inference_error', code, message: MESSAGES[code], request_id: requestId } }
}

export function inferenceDiagnostic(error, context) {
  return { event: 'studio.inference.failure', ...context, status: error.status || 502,
    code: Object.hasOwn(MESSAGES, error.code) ? error.code : 'provider_unavailable',
    ...(error.upstreamStatus ? { upstreamStatus: error.upstreamStatus } : {}),
    ...(responseEvents.has(error.upstreamEventType) ? { upstreamEventType: error.upstreamEventType } : {}),
    ...(incompleteReasons.has(error.upstreamIncompleteReason) ? { upstreamIncompleteReason: error.upstreamIncompleteReason } : {}),
    ...safeDiagnosticFields(error) }
}

export function transportCause(error) {
  const cause = error?.cause
  if (!cause || typeof cause !== 'object') return {}
  return safeDiagnosticFields({ causeCode: cause.code, causeName: cause.name, causeSyscall: cause.syscall, causeErrno: cause.errno })
}
