#!/usr/bin/env node
/**
 * 通过运行中 Drama Studio 的官方运营接口（/studio/admin/models 与 /studio/admin/model-names）
 * 零空窗切换巨豹生图 V1.0（火山方舟 Seedream 5.5）与 V2.0（阿里云百炼通义万相 2.7），
 * 并分别使用超级管理员与真实员工会话（支持本地密码凭证、公司 SSO 启动码或已授权会话 Cookie）
 * 通过真实 prompt.submit 验证公开目录脱敏、V1.0/V2.0 落盘选择及清空选择后的 V1.0 默认回退，输出零凭据脱敏回执。
 */
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { access, readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { WebSocket } from 'ws'
import { isEmployee } from '../server/file-handles.mjs'
import { applyOfficialImageChannelBindings, OFFICIAL_IMAGE_SLOTS } from '../server/official-image-channels.mjs'

function parseArgs(argv) {
  const args = {}
  for (let i = 2; i < argv.length; i += 2) {
    const key = argv[i]?.replace(/^--/, '')
    const val = argv[i + 1]
    if (!key || !val) {
      throw new Error('参数格式：--origin <url> --admin-cred <file> --employee-cred <file> --hermes-home <dir> [--python <bin>] [--output <file>]')
    }
    args[key] = val
  }
  if (!args.origin || !args['admin-cred'] || !args['employee-cred'] || !args['hermes-home']) {
    throw new Error('缺少必需参数：--origin、--admin-cred、--employee-cred、--hermes-home')
  }
  if (!path.isAbsolute(args['hermes-home'])) {
    throw new Error('--hermes-home 必须为绝对路径')
  }
  return args
}

function extractSessionCookie(setCookieHeaders) {
  return (setCookieHeaders || [])
    .map(v => v.split(';')[0].trim())
    .find(v => /^drama_studio_[a-z0-9_]*session=[A-Za-z0-9_-]+$/.test(v)) || ''
}

async function parseCredentialSpec(credFile) {
  const raw = (await readFile(credFile, 'utf8')).trim()
  if (/^drama_studio_[a-z0-9_]*session=[A-Za-z0-9_-]+$/.test(raw)) {
    return { cookie: raw }
  }
  const parsed = JSON.parse(raw)
  if (!parsed || typeof parsed !== 'object') {
    throw new Error('凭证文件格式无效')
  }
  return parsed
}

export async function studioSession(origin, credFile) {
  const cred = await parseCredentialSpec(credFile)
  let cookie = ''
  let createdSession = false

  if (typeof cred.cookie === 'string' && cred.cookie.trim()) {
    const candidate = cred.cookie.trim().split(';')[0].trim()
    if (!/^drama_studio_[a-z0-9_]*session=[A-Za-z0-9_-]+$/.test(candidate)) {
      throw new Error('提供的会话 Cookie 格式无效')
    }
    cookie = candidate
  } else if (typeof cred.launch_code === 'string' && cred.launch_code.trim()) {
    const launchRes = await fetch(origin + '/studio/auth/company/launch', {
      method: 'POST',
      redirect: 'error',
      headers: { Origin: origin, 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: cred.launch_code.trim() }),
    })
    if (launchRes.status !== 200) {
      throw new Error(`公司账号启动码登录失败: HTTP ${launchRes.status}`)
    }
    cookie = extractSessionCookie(launchRes.headers.getSetCookie?.())
    createdSession = true
  } else if (typeof cred.username === 'string' && typeof cred.password === 'string') {
    const loginRes = await fetch(origin + '/studio/auth/login', {
      method: 'POST',
      redirect: 'error',
      headers: { Origin: origin, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: cred.username,
        password: cred.password,
        ...(cred.activation_code ? { activation_code: cred.activation_code } : {}),
      }),
    })
    if (loginRes.status !== 200) {
      throw new Error(`账号 ${cred.username} 登录失败: HTTP ${loginRes.status}`)
    }
    cookie = extractSessionCookie(loginRes.headers.getSetCookie?.())
    createdSession = true
  } else {
    throw new Error('凭证文件须包含 {username, password}、{launch_code} 或 {cookie}')
  }

  if (!cookie) throw new Error('登录未返回有效会话 Cookie')

  const bootRes = await fetch(origin + '/studio/bootstrap', {
    redirect: 'error',
    headers: { Origin: origin, Cookie: cookie },
  })
  if (bootRes.status !== 200) throw new Error(`bootstrap 失败: HTTP ${bootRes.status}`)
  const boot = await bootRes.json()
  if (!boot?.user?.role || !boot?.profile || !boot?.csrfToken) {
    throw new Error('会话未处于有效已授权工作区状态')
  }
  const csrf = boot.csrfToken

  const request = async (route, body) => {
    const res = await fetch(origin + route, {
      method: body === undefined ? 'GET' : 'POST',
      redirect: 'error',
      headers: {
        Origin: origin,
        Cookie: cookie,
        'X-Studio-CSRF': csrf,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) throw new Error(`${route} 失败 (${res.status}): ${data.error || JSON.stringify(data)}`)
    return data
  }

  const closeSession = async () => {
    // 若复用外部传入的已登录公司员工 Cookie，绝不主动登出打断在线员工会话。
    if (!createdSession) return
    await fetch(origin + '/studio/auth/logout', {
      method: 'POST',
      redirect: 'error',
      headers: { Origin: origin, Cookie: cookie, 'X-Studio-CSRF': csrf, 'Content-Type': 'application/json' },
      body: '{}',
    }).catch(() => {})
  }

  return {
    user: boot.user,
    profile: boot.profile,
    role: boot.user.role,
    authMode: cred.cookie ? 'existing_cookie' : cred.launch_code ? 'company_sso_launch' : 'password_login',
    request,
    cookie,
    closeSession,
  }
}

async function openRpc(origin, cookie) {
  const ws = new WebSocket(origin.replace(/^http/, 'ws') + '/api/ws', {
    headers: { Origin: origin, Cookie: cookie },
  })
  let activeTurn = null
  const pending = new Map()

  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('ws_ready_timeout')), 60_000)
    ws.on('error', err => { clearTimeout(timer); reject(err) })
    ws.on('close', () => {
      clearTimeout(timer)
      const err = new Error('ws_closed_unexpectedly')
      for (const waiter of pending.values()) waiter.reject(err)
      activeTurn?.reject(err)
    })
    ws.on('message', raw => {
      for (const line of raw.toString().split('\n').filter(Boolean)) {
        const frame = JSON.parse(line)
        const ev = frame.params
        if (ev?.type === 'gateway.ready') {
          clearTimeout(timer)
          resolve()
        }
        const waiter = frame.id !== undefined ? pending.get(String(frame.id)) : null
        if (waiter) {
          pending.delete(String(frame.id))
          clearTimeout(waiter.timer)
          frame.error
            ? waiter.reject(new Error(`${waiter.method}_error:${JSON.stringify(frame.error)}`))
            : waiter.resolve(frame.result)
        }
        if (activeTurn && ev?.session_id === activeTurn.sessionId) {
          if (ev.type === 'message.start') activeTurn.started = true
          if (ev.type === 'message.complete') activeTurn.resolve(ev.payload)
          if (ev.type === 'error') activeTurn.reject(new Error(`turn_error:${JSON.stringify(ev.payload)}`))
        }
      }
    })
  })

  let seq = 0
  const call = (method, params = {}, timeoutMs = 45_000) => new Promise((resolve, reject) => {
    const id = ++seq
    const timer = setTimeout(() => {
      pending.delete(String(id))
      reject(new Error(`rpc_timeout_${method}`))
    }, timeoutMs)
    pending.set(String(id), { method, resolve, reject, timer })
    ws.send(JSON.stringify({ jsonrpc: '2.0', id, method, params }))
  })

  const submitPromptAndSettle = async (sessionId, imageSlot, imageProvider) => {
    let settleTurn
    const turnDone = new Promise((resolve, reject) => {
      settleTurn = { sessionId, started: false, resolve, reject }
      activeTurn = settleTurn
    })
    const turnTimer = setTimeout(() => settleTurn?.reject(new Error('prompt_verify_turn_timeout')), 90_000)
    try {
      const ack = await call('prompt.submit', {
        session_id: sessionId,
        surface: 'web',
        text: '请仅回复“收到”两个字，不要调用任何工具。',
        image_model: imageSlot,
        image_provider: imageProvider,
      })
      if (!ack || typeof ack !== 'object' || ack.accepted === false) {
        throw new Error(`prompt.submit 未被接受: ${JSON.stringify(ack)}`)
      }
      await turnDone
    } finally {
      clearTimeout(turnTimer)
      activeTurn = null
    }
  }

  return {
    call,
    submitPromptAndSettle,
    close: () => new Promise(resolve => {
      if (ws.readyState === WebSocket.CLOSED) { resolve(); return }
      ws.once('close', resolve)
      ws.close(1000)
      setTimeout(() => { ws.terminate(); resolve() }, 2000).unref()
    }),
  }
}

async function readProfileImageGenConfig(pythonBin, configYamlPath) {
  const raw = await readFile(configYamlPath, 'utf8')
  if (raw.trimStart().startsWith('{')) {
    try {
      const parsed = JSON.parse(raw)
      return parsed?.image_gen || {}
    } catch {
      // 非纯 JSON 时继续走 Python YAML 安全解析
    }
  }
  const pyCode = [
    'import json, pathlib, sys',
    'raw = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")',
    'try:\n from ruamel.yaml import YAML\n cfg = YAML(typ="safe").load(raw) or {}\nexcept ImportError:\n import yaml\n cfg = yaml.safe_load(raw) or {}',
    'print(json.dumps(cfg.get("image_gen") or {}))',
  ].join('\n')
  const out = execFileSync(pythonBin, ['-c', pyCode, configYamlPath], { encoding: 'utf8', timeout: 15_000 })
  return JSON.parse(out.trim())
}

async function fileExists(targetPath) {
  try {
    await access(targetPath)
    return true
  } catch {
    return false
  }
}

export async function runRebindCli(argv = process.argv) {
  const args = parseArgs(argv)
  const hermesHome = args['hermes-home']
  const pythonBin = args.python || process.env.HERMES_PYTHON || 'python'

  const admin = await studioSession(args.origin, args['admin-cred'])
  if (admin.role !== 'super_admin') {
    await admin.closeSession()
    throw new Error(`admin-cred 必须是 super_admin 角色账号（实际为 ${admin.role || '未知'}）。`)
  }

  let employee = null
  try {
    employee = await studioSession(args.origin, args['employee-cred'])
    if (!isEmployee(employee.user)) {
      throw new Error(`employee-cred 必须是非超级管理员的真实员工角色账号（实际为 ${employee.role || '未知'}）。`)
    }

    const receipt = await applyOfficialImageChannelBindings({
      listEndpoints: () => admin.request('/studio/admin/models'),
      saveEndpoint: payload => admin.request('/studio/admin/models', payload),
      listBrandSlots: () => admin.request('/studio/admin/model-names'),
      saveBrandSlots: payload => admin.request('/studio/admin/model-names', payload),
      verifyRoleRouting: async (role, expected) => {
        const actor = role === 'super_admin' ? admin : employee
        if (role === 'super_admin' && actor.role !== 'super_admin') {
          throw new Error('超级管理员核验会话角色失配')
        }
        if (role === 'employee' && !isEmployee(actor.user)) {
          throw new Error('员工核验会话角色失配')
        }

        const rpc = await openRpc(args.origin, actor.cookie)
        let createdStoredId = ''
        try {
          const catalog = await rpc.call('model.options', { profile: actor.profile, explicit_only: true })
          const raw = JSON.stringify(catalog)
          if (raw.includes(expected.expectedV1Model) || raw.includes(expected.expectedV2Model)
              || raw.includes(expected.arkEndpointId) || raw.includes(expected.bailianEndpointId)) {
            throw new Error(`${role} 公开目录泄露了底层私有生图模型或接入 ID`)
          }
          const pub = catalog.providers?.[0]
          if (!pub?.image_models?.includes(OFFICIAL_IMAGE_SLOTS.v1.id) || !pub?.image_models?.includes(OFFICIAL_IMAGE_SLOTS.v2.id)) {
            throw new Error(`${role} 目录未展示完整双生图入口: ${JSON.stringify(pub?.image_models)}`)
          }
          if (pub.image_model !== OFFICIAL_IMAGE_SLOTS.v1.id) {
            throw new Error(`${role} 目录默认生图槽位未落在 ${OFFICIAL_IMAGE_SLOTS.v1.id}: ${pub.image_model}`)
          }

          const created = await rpc.call('session.create', { model: catalog.model, provider: pub.slug })
          const sid = created.session_id
          createdStoredId = created.stored_session_id || sid
          const selHash = createHash('sha256').update(sid).digest('hex') + '.json'
          const homeDir = role === 'super_admin'
            ? path.join(hermesHome, 'profiles', actor.profile)
            : path.join(hermesHome, 'studio-workers', actor.profile)
          const selPath = path.join(homeDir, '.studio-image-selections', selHash)
          const configYamlPath = path.join(homeDir, 'config.yaml')

          // 1. 真实发送 brand-image-1 选择并核验落盘文件与允许列表
          await rpc.submitPromptAndSettle(sid, OFFICIAL_IMAGE_SLOTS.v1.id, pub.slug)
          const persistedV1 = JSON.parse(await readFile(selPath, 'utf8'))
          const imageGenCfg = await readProfileImageGenConfig(pythonBin, configYamlPath)
          const v1Allowed = imageGenCfg?.studio_endpoints?.[persistedV1.provider]?.models || []
          if (persistedV1.model !== expected.expectedV1Model || !v1Allowed.includes(expected.expectedV1Model)) {
            throw new Error(`${role} 落盘 V1.0 选择不匹配: ${JSON.stringify(persistedV1)}`)
          }
          if (role === 'super_admin' && persistedV1.provider !== expected.arkEndpointId) {
            throw new Error(`super_admin V1.0 落盘 provider 不匹配: ${persistedV1.provider}`)
          }

          // 2. 真实发送 brand-image-2 选择并核验落盘文件与允许列表
          await rpc.submitPromptAndSettle(sid, OFFICIAL_IMAGE_SLOTS.v2.id, pub.slug)
          const persistedV2 = JSON.parse(await readFile(selPath, 'utf8'))
          const v2Allowed = imageGenCfg?.studio_endpoints?.[persistedV2.provider]?.models || []
          if (persistedV2.model !== expected.expectedV2Model || !v2Allowed.includes(expected.expectedV2Model)) {
            throw new Error(`${role} 落盘 V2.0 选择不匹配: ${JSON.stringify(persistedV2)}`)
          }
          if (role === 'super_admin' && persistedV2.provider !== expected.bailianEndpointId) {
            throw new Error(`super_admin V2.0 落盘 provider 不匹配: ${persistedV2.provider}`)
          }

          // 3. 发送空生图选择，核验落盘选择文件已清理且 config.yaml 默认回退（image_gen.openai）稳定指向 V1.0
          await rpc.submitPromptAndSettle(sid, '', '')
          if (await fileExists(selPath)) {
            throw new Error(`${role} 清空生图选择后落盘文件仍残留`)
          }
          const fallbackOpenai = imageGenCfg?.openai || {}
          const fallbackAllowed = imageGenCfg?.studio_endpoints?.[fallbackOpenai.provider]?.models || []
          if (fallbackOpenai.model !== expected.expectedV1Model || !fallbackAllowed.includes(expected.expectedV1Model)) {
            throw new Error(`${role} 默认回退生图模型未指向 V1.0: ${JSON.stringify(fallbackOpenai)}`)
          }

          return {
            role: actor.role,
            auth_mode: actor.authMode,
            visible_image_slots: pub.image_models,
            image_display_names: pub.image_display_names,
            default_image_slot: pub.image_model,
            persisted_v1_verified: {
              model: persistedV1.model,
              route_kind: role === 'super_admin' ? 'operator_direct' : 'isolated_worker_scope',
            },
            persisted_v2_verified: {
              model: persistedV2.model,
              route_kind: role === 'super_admin' ? 'operator_direct' : 'isolated_worker_scope',
            },
            default_v1_fallback_verified: {
              selection_cleared_on_disk: true,
              fallback_model: fallbackOpenai.model,
            },
          }
        } finally {
          await rpc.close()
          if (createdStoredId) {
            await actor.request('/studio/sessions/delete', { session_id: createdStoredId }).catch(() => {})
          }
        }
      },
    })

    if (args.output) {
      await writeFile(args.output, JSON.stringify(receipt, null, 2) + '\n', { mode: 0o600 })
    }
    return receipt
  } finally {
    if (employee) await employee.closeSession()
    await admin.closeSession()
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const receipt = await runRebindCli(process.argv)
  console.log(JSON.stringify(receipt, null, 2))
}
