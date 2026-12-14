import dns from 'node:dns'
import net from 'node:net'
import { inferenceError } from './inference-errors.mjs'

export const MAX_IMAGE_BINARY_BYTES = 24 * 1024 * 1024
export const MAX_IMAGE_BASE64_CHARS = 34 * 1024 * 1024

const SEEDREAM_MODEL_RE = /^(?:doubao-)?seedream-[A-Za-z0-9._-]+$/i
const BAILIAN_IMAGE_MODEL_RE = /^(?:wan\d*(?:\.\d+)?-image|qwen-image|z-image)(?:[-._][A-Za-z0-9._-]+)?$/i
const VOLCENGINE_ARK_HOST_RE = /^ark\.[a-z0-9-]+\.volces\.com$/i
const BAILIAN_ENDPOINT_HOST_RE = /^(?:dashscope(?:-[a-z0-9]+)*|[a-z0-9-]+\.[a-z0-9-]+\.maas)\.aliyuncs\.com$/i
const DASHSCOPE_OSS_HOST_RE = /^dashscope(?:-[a-z0-9]+)*\.oss(?:-[a-z0-9]+)+\.aliyuncs\.com$/i

export function isVolcengineArkBaseUrl(baseUrl) {
  try {
    const parsed = new URL(baseUrl)
    return ['https:', 'http:'].includes(parsed.protocol) && VOLCENGINE_ARK_HOST_RE.test(parsed.hostname)
  } catch {
    return false
  }
}

export function isBailianEndpointUrl(baseUrl) {
  try {
    const parsed = new URL(baseUrl)
    return ['https:', 'http:'].includes(parsed.protocol) && BAILIAN_ENDPOINT_HOST_RE.test(parsed.hostname)
  } catch {
    return false
  }
}

export function isSeedreamImageRequest(baseUrl, model) {
  return typeof model === 'string' && SEEDREAM_MODEL_RE.test(model) && isVolcengineArkBaseUrl(baseUrl)
}

export function isBailianImageRequest(baseUrl, model) {
  return typeof model === 'string' && BAILIAN_IMAGE_MODEL_RE.test(model) && isBailianEndpointUrl(baseUrl)
}

export function geminiImageRequest(baseUrl, body) {
  const target = new URL(baseUrl)
  // 接入基址可能是 OpenAI 兼容入口（…/v1、Google 官方 …/v1beta/openai），原生生图路径只拼一次 /v1beta，保留其前的代理前缀。
  target.pathname = target.pathname.replace(/\/+$/, '').replace(/\/(?:v1beta\/openai|v1beta|v1)$/, '') + '/v1beta/models/' + encodeURIComponent(body.model) + ':generateContent'
  const aspect = { '1536x1024': '3:2', '1024x1536': '2:3', '1024x1024': '1:1' }[body.size] || '1:1'
  return { target, body: { contents: [{ role: 'user', parts: [{ text: body.prompt }] }], generationConfig: { responseModalities: ['TEXT', 'IMAGE'], imageConfig: { aspectRatio: aspect } } } }
}

export function geminiImageData(data) {
  const parts = (data.candidates || []).flatMap(candidate => candidate.content?.parts || [])
  const image = parts.map(part => part.inlineData || part.inline_data).find(part => part && ['image/png', 'image/jpeg', 'image/webp'].includes(part.mimeType || part.mime_type) && typeof part.data === 'string')
  return { data: image ? [{ b64_json: image.data }] : [] }
}

export function seedreamImageRequest(baseUrl, body) {
  const target = new URL(baseUrl)
  target.pathname = target.pathname.replace(/\/+$/, '') + '/images/generations'
  return {
    target,
    body: {
      model: body.model,
      prompt: body.prompt,
      size: body.size || '1024x1024',
      response_format: 'b64_json',
      watermark: false,
    },
  }
}

export function bailianImageRequest(baseUrl, body) {
  const target = new URL(baseUrl)
  // 兼容百炼专属接入点与通用 DashScope 兼容基址（…/compatible-mode/v1、…/api/v1、…/v1），保留前方代理前缀。
  target.pathname = target.pathname.replace(/\/+$/, '').replace(/\/(?:compatible-mode\/v1|api\/v1|v1)$/, '') + '/api/v1/services/aigc/multimodal-generation/generation'
  const size = String(body.size || '1024x1024').replace('x', '*')
  return {
    target,
    body: {
      model: body.model,
      input: {
        messages: [{ role: 'user', content: [{ text: body.prompt }] }],
      },
      parameters: {
        size,
        n: 1,
        watermark: false,
      },
    },
  }
}

export function isAllowedBailianAssetUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return false
  let parsed
  try { parsed = new URL(rawUrl) } catch { return false }
  if (parsed.protocol !== 'https:') return false
  if (parsed.port !== '' && parsed.port !== '443') return false
  if (parsed.username || parsed.password || parsed.hash) return false
  return DASHSCOPE_OSS_HOST_RE.test(parsed.hostname)
}

function parseIpv4Octets(ip) {
  const parts = ip.split('.')
  if (parts.length !== 4) return null
  const nums = parts.map(part => (/^\d{1,3}$/.test(part) ? Number(part) : NaN))
  return nums.every(n => Number.isInteger(n) && n >= 0 && n <= 255) ? nums : null
}

function isPublicIpv4(ip) {
  const octets = parseIpv4Octets(ip)
  if (!octets) return false
  const [a, b, c] = octets
  if (a === 0 || a === 10 || a === 127) return false
  if (a === 100 && b >= 64 && b <= 127) return false // 100.64.0.0/10 CGNAT
  if (a === 169 && b === 254) return false // 169.254.0.0/16 Link-local
  if (a === 172 && b >= 16 && b <= 31) return false // 172.16.0.0/12 Private
  if (a === 192 && b === 0 && (c === 0 || c === 2)) return false // 192.0.0.0/24, 192.0.2.0/24
  if (a === 192 && b === 168) return false // 192.168.0.0/16 Private
  if (a === 198 && (b === 18 || b === 19)) return false // 198.18.0.0/15 Benchmark
  if (a === 198 && b === 51 && c === 100) return false // 198.51.100.0/24 TEST-NET-2
  if (a === 203 && b === 0 && c === 113) return false // 203.0.113.0/24 TEST-NET-3
  if (a >= 224) return false // Multicast & Reserved (224.0.0.0/4, 240.0.0.0/4)
  return true
}

function expandIpv6Words(ip) {
  const zoneCut = ip.indexOf('%')
  if (zoneCut !== -1) return null // 拒绝携带本地作用域 zone id
  let normalized = ip.toLowerCase()
  const lastColon = normalized.lastIndexOf(':')
  if (lastColon !== -1 && normalized.includes('.')) {
    const v4 = parseIpv4Octets(normalized.slice(lastColon + 1))
    if (!v4) return null
    const hi = ((v4[0] << 8) | v4[1]).toString(16)
    const lo = ((v4[2] << 8) | v4[3]).toString(16)
    normalized = normalized.slice(0, lastColon + 1) + hi + ':' + lo
  }
  const halves = normalized.split('::')
  if (halves.length > 2) return null
  const left = halves[0] ? halves[0].split(':') : []
  const right = halves.length === 2 && halves[1] ? halves[1].split(':') : []
  const missing = 8 - (left.length + right.length)
  if (halves.length === 1 ? missing !== 0 : missing < 1) return null
  const full = [...left, ...Array(halves.length === 2 ? missing : 0).fill('0'), ...right]
  if (full.length !== 8) return null
  const words = full.map(w => (/^[0-9a-f]{1,4}$/.test(w) ? parseInt(w, 16) : NaN))
  return words.every(Number.isInteger) ? words : null
}

export function isPublicIpAddress(ip) {
  if (typeof ip !== 'string' || !ip) return false
  const family = net.isIP(ip)
  if (family === 4) return isPublicIpv4(ip)
  if (family !== 6) return false
  const words = expandIpv6Words(ip)
  if (!words) return false
  // ::/128 unspecified or ::1/128 loopback or IPv4-compatible ::w6:w7
  if (words.slice(0, 6).every(w => w === 0)) {
    if (words[6] === 0 && (words[7] === 0 || words[7] === 1)) return false
    const v4 = `${words[6] >> 8}.${words[6] & 0xff}.${words[7] >> 8}.${words[7] & 0xff}`
    return isPublicIpv4(v4)
  }
  // ::ffff:0:0/96 IPv4-mapped
  if (words.slice(0, 5).every(w => w === 0) && words[5] === 0xffff) {
    const v4 = `${words[6] >> 8}.${words[6] & 0xff}.${words[7] >> 8}.${words[7] & 0xff}`
    return isPublicIpv4(v4)
  }
  // 64:ff9b::/96 or 64:ff9b:1::/48 NAT64
  if (words[0] === 0x0064 && words[1] === 0xff9b) {
    const v4 = `${words[6] >> 8}.${words[6] & 0xff}.${words[7] >> 8}.${words[7] & 0xff}`
    return isPublicIpv4(v4)
  }
  if ((words[0] & 0xfe00) === 0xfc00) return false // fc00::/7 Unique Local
  if ((words[0] & 0xffc0) === 0xfe80) return false // fe80::/10 Link-Local
  if ((words[0] & 0xff00) === 0xff00) return false // ff00::/8 Multicast
  if (words[0] === 0x2001 && words[1] === 0x0db8) return false // 2001:db8::/32 Documentation
  if (words[0] === 0x0100 && words.slice(1, 4).every(w => w === 0)) return false // 100::/64 Discard-Only
  // Global Unicast 2000::/3
  return (words[0] & 0xe000) === 0x2000
}

export function createPublicOssLookup(lookupImpl = dns.lookup) {
  return (hostname, options, callback) => {
    const cb = typeof options === 'function' ? options : callback
    const opts = typeof options === 'object' && options !== null ? options : {}
    if (!DASHSCOPE_OSS_HOST_RE.test(String(hostname || ''))) {
      cb(Object.assign(new Error('non_dashscope_oss_host'), { code: 'ENOTFOUND' }))
      return
    }
    lookupImpl(hostname, { ...opts, all: true, verbatim: true }, (err, addresses) => {
      if (err) { cb(err); return }
      const list = Array.isArray(addresses) ? addresses : []
      if (!list.length || list.some(item => !item || !isPublicIpAddress(item.address))) {
        cb(Object.assign(new Error('non_public_oss_ip_rejected'), { code: 'EHOSTUNREACH' }))
        return
      }
      if (opts.all) cb(null, list)
      else cb(null, list[0].address, list[0].family)
    })
  }
}

export function hasSupportedImageSignature(buffer) {
  if (!Buffer.isBuffer(buffer) || buffer.length < 12) return false
  // PNG: 89 50 4E 47 0D 0A 1A 0A
  if (buffer[0] === 0x89 && buffer[1] === 0x50 && buffer[2] === 0x4e && buffer[3] === 0x47
      && buffer[4] === 0x0d && buffer[5] === 0x0a && buffer[6] === 0x1a && buffer[7] === 0x0a) return true
  // JPEG: FF D8 FF
  if (buffer[0] === 0xff && buffer[1] === 0xd8 && buffer[2] === 0xff) return true
  // WEBP: RIFF....WEBP
  if (buffer[0] === 0x52 && buffer[1] === 0x49 && buffer[2] === 0x46 && buffer[3] === 0x46
      && buffer[8] === 0x57 && buffer[9] === 0x45 && buffer[10] === 0x42 && buffer[11] === 0x50) return true
  return false
}

export function verifyDecodedBase64Image(encoded) {
  if (typeof encoded !== 'string' || !encoded || encoded.length > MAX_IMAGE_BASE64_CHARS) return null
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(encoded) || encoded.length % 4 !== 0) return null
  const binary = Buffer.from(encoded, 'base64')
  if (!binary.length || binary.length > MAX_IMAGE_BINARY_BYTES || !hasSupportedImageSignature(binary)) return null
  return encoded
}

export async function bailianImageData(data, { signal, progress = () => {}, ossDispatcher, fetchImpl = fetch } = {}) {
  const contents = (data?.output?.choices || []).flatMap(choice => choice?.message?.content || [])
  const rawImage = contents.map(part => part?.image).find(val => typeof val === 'string' && val.length > 0)
  if (!rawImage) return { data: [] }

  if (!isAllowedBailianAssetUrl(rawImage)) {
    throw inferenceError(502, 'provider_unavailable')
  }
  const response = await fetchImpl(rawImage, {
    method: 'GET',
    redirect: 'error',
    signal,
    headers: { accept: 'image/png, image/jpeg, image/webp' },
    ...(ossDispatcher ? { dispatcher: ossDispatcher } : {}),
  })
  if (!response.ok || !response.body) {
    await response.body?.cancel().catch(() => {})
    throw inferenceError(502, 'provider_unavailable')
  }
  const declaredLength = Number(response.headers?.get?.('content-length'))
  if (Number.isFinite(declaredLength) && declaredLength > MAX_IMAGE_BINARY_BYTES) {
    await response.body.cancel().catch(() => {})
    throw inferenceError(502, 'provider_unavailable')
  }
  const reader = response.body.getReader()
  const chunks = []
  let size = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      progress()
      size += value.length
      if (size > MAX_IMAGE_BINARY_BYTES) throw inferenceError(502, 'provider_unavailable')
      chunks.push(Buffer.from(value))
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
  const binary = Buffer.concat(chunks)
  if (!hasSupportedImageSignature(binary)) throw inferenceError(502, 'provider_unavailable')
  return { data: [{ b64_json: binary.toString('base64') }] }
}
