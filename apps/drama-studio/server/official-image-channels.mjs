import { isBailianEndpointUrl, isVolcengineArkBaseUrl } from './gemini-images.mjs'

export const OFFICIAL_IMAGE_SLOTS = Object.freeze({
  v1: { id: 'brand-image-1', display_name: '巨豹生图 V1.0', model: 'doubao-seedream-5-5-261028' },
  v2: { id: 'brand-image-2', display_name: '巨豹生图 V2.0', model: 'wan2.7-image' },
})

const KNOWN_RETIRED_IMAGE_MODELS = Object.freeze([
  'gpt-image-2.6',
  'gpt-image-2.5-sunburst',
  'gemini-3.1-flash-image',
])

function pickOfficialEndpoint(endpoints, predicate, preferredIds = []) {
  const active = endpoints.filter(row => row && row.enabled !== false && row.has_api_key !== false && predicate(row.base_url))
  if (!active.length) return null
  for (const id of preferredIds) {
    const matched = active.find(row => row.id === id)
    if (matched) return matched
  }
  return active.find(row => row.is_current) || active[0]
}

function buildEndpointPayload(row, imageModels, defaultImageModel) {
  const dedupedImageModels = [...new Set((imageModels || []).filter(Boolean))]
  const resolvedDefault = defaultImageModel && dedupedImageModels.includes(defaultImageModel)
    ? defaultImageModel
    : ''
  return {
    id: row.id,
    name: row.name,
    base_url: row.base_url,
    api_mode: row.api_mode === 'responses' ? 'codex_responses' : (row.api_mode || 'chat_completions'),
    model: row.model,
    models: [...row.models],
    image_model: resolvedDefault,
    image_models: dedupedImageModels,
  }
}

/**
 * 通过现有运营保存链（/studio/admin/models + /studio/admin/model-names 或等效服务接口）
 * 按「先追加并确认生效 → 再改绑双生图槽位并确认 → 最后仅清理未被任何保留入口引用的明确退役生图模型」三阶段零空窗切换：
 * 1. 追加阶段保留所有既有生图模型，杜绝改绑前旧槽位短暂消失；
 * 2. 改绑阶段仅更新 brand-image-1 / brand-image-2，完整保留其他文字及独立生图入口；
 * 3. 收尾阶段仅移除明确退役模型，且令百炼等非 V1.0 官方接入保持 image_model=''、火山方舟最后保存 image_model=V1.0，
 *    确保超级管理员与普通员工在未显式选择生图槽位时默认均稳定回退至巨豹生图 V1.0。
 */
export async function applyOfficialImageChannelBindings({
  listEndpoints,
  saveEndpoint,
  listBrandSlots,
  saveBrandSlots,
  verifyRoleRouting,
  preferredArkIds = ['doubao-ark'],
  preferredBailianIds = [],
}) {
  const initial = await listEndpoints()
  const endpoints = Array.isArray(initial?.endpoints) ? initial.endpoints : []
  const initialBrands = await listBrandSlots()
  const brandModels = Array.isArray(initialBrands?.models) ? initialBrands.models : []

  const text1 = brandModels.find(row => row.id === 'brand-text-1')
  const bailianPrefs = [...preferredBailianIds, ...(text1?.provider ? [text1.provider] : [])]

  const arkEndpoint = pickOfficialEndpoint(endpoints, isVolcengineArkBaseUrl, preferredArkIds)
  if (!arkEndpoint) throw new Error('未找到已启用且配置密钥的火山方舟官方接入（ark.*.volces.com）。')
  const bailianEndpoint = pickOfficialEndpoint(endpoints, isBailianEndpointUrl, bailianPrefs)
  if (!bailianEndpoint) throw new Error('未找到已启用且配置密钥的阿里云百炼官方接入（*.aliyuncs.com）。')

  const previousV1 = brandModels.find(row => row.id === OFFICIAL_IMAGE_SLOTS.v1.id && row.kind === 'image')
  const previousV2 = brandModels.find(row => row.id === OFFICIAL_IMAGE_SLOTS.v2.id && row.kind === 'image')
  const retiredModels = new Set(
    [...KNOWN_RETIRED_IMAGE_MODELS, previousV1?.model, previousV2?.model]
      .filter(m => typeof m === 'string' && m && m !== OFFICIAL_IMAGE_SLOTS.v1.model && m !== OFFICIAL_IMAGE_SLOTS.v2.model)
  )

  // 阶段 1：先在两家官方接入上追加目标生图模型（保留原 image_models 全部条目防空窗），并回读确认均已生效
  const bailianAppendedModels = [...new Set([...(bailianEndpoint.image_models || []), OFFICIAL_IMAGE_SLOTS.v2.model])]
  const bailianPreserveDefault = bailianEndpoint.image_model && bailianAppendedModels.includes(bailianEndpoint.image_model)
    ? bailianEndpoint.image_model
    : ''
  await saveEndpoint(buildEndpointPayload(bailianEndpoint, bailianAppendedModels, bailianPreserveDefault))

  const arkAppendedModels = [...new Set([...(arkEndpoint.image_models || []), OFFICIAL_IMAGE_SLOTS.v1.model])]
  await saveEndpoint(buildEndpointPayload(arkEndpoint, arkAppendedModels, OFFICIAL_IMAGE_SLOTS.v1.model))

  const afterAppendResp = await listEndpoints()
  const afterAppendEndpoints = Array.isArray(afterAppendResp?.endpoints) ? afterAppendResp.endpoints : []
  const confirmedArk = afterAppendEndpoints.find(row => row.id === arkEndpoint.id)
  const confirmedBailian = afterAppendEndpoints.find(row => row.id === bailianEndpoint.id)
  if (!confirmedArk?.image_models?.includes(OFFICIAL_IMAGE_SLOTS.v1.model)) {
    throw new Error('火山方舟生图模型追加后未在接入目录生效，中止品牌改绑。')
  }
  if (!confirmedBailian?.image_models?.includes(OFFICIAL_IMAGE_SLOTS.v2.model)) {
    throw new Error('阿里云百炼生图模型追加后未在接入目录生效，中止品牌改绑。')
  }

  // 阶段 2：通过品牌模型保存链仅改绑 brand-image-1 与 brand-image-2，完整保留所有文字与其他独立生图槽位，并确认生效
  const beforeSaveBrands = await listBrandSlots()
  const nextSlots = (beforeSaveBrands.models || []).map(({ id, kind, model, provider, display_name, visible }) => ({
    id, kind, model, provider, display_name, visible,
  }))
  const upsertSlot = (spec, providerId) => {
    const idx = nextSlots.findIndex(item => item.id === spec.id)
    const row = {
      id: spec.id,
      kind: 'image',
      model: spec.model,
      provider: providerId,
      display_name: spec.display_name,
      visible: true,
    }
    if (idx >= 0) nextSlots[idx] = row
    else nextSlots.push(row)
  }
  upsertSlot(OFFICIAL_IMAGE_SLOTS.v1, arkEndpoint.id)
  upsertSlot(OFFICIAL_IMAGE_SLOTS.v2, bailianEndpoint.id)
  await saveBrandSlots({ models: nextSlots })

  const confirmedBrands = await listBrandSlots()
  const activeImageSlots = (confirmedBrands.models || []).filter(row => row.kind === 'image')
  const checkBound = (spec, providerId) => activeImageSlots.some(
    row => row.id === spec.id && row.provider === providerId && row.model === spec.model && row.visible === true
  )
  if (!checkBound(OFFICIAL_IMAGE_SLOTS.v1, arkEndpoint.id) || !checkBound(OFFICIAL_IMAGE_SLOTS.v2, bailianEndpoint.id)) {
    throw new Error('品牌生图槽位改绑后未生效，中止退役模型清理。')
  }

  // 阶段 3：仅清理未被任何当前保留生图槽位引用的明确退役生图模型；保留一切独立生图入口与模型
  const isProtectedImageModel = (endpointId, modelName) => activeImageSlots.some(
    slot => slot.model === modelName && (!slot.provider || slot.provider === endpointId)
  )

  const latestEndpointsResp = await listEndpoints()
  const latestEndpoints = Array.isArray(latestEndpointsResp?.endpoints)
    ? latestEndpointsResp.endpoints
    : afterAppendEndpoints
  let prunedEndpointCount = 0
  let arkSavedLastWithV1Default = false

  for (const row of latestEndpoints) {
    if (!row || row.enabled === false || row.id === arkEndpoint.id) continue
    const currentImageModels = Array.isArray(row.image_models) ? row.image_models : []
    const nextImageModels = currentImageModels.filter(m => !retiredModels.has(m) || isProtectedImageModel(row.id, m))
    // 非 V1.0 官方百炼接入在仅承载 V2.0（或无其他独立槽位要求默认模型）时保持 image_model=''，
    // 防止其在作为默认文字主接入（is_current）时抢占员工容器的默认生图回退模型。
    let nextDefault = ''
    if (row.id !== bailianEndpoint.id && row.image_model && nextImageModels.includes(row.image_model)) {
      nextDefault = row.image_model
    }
    const listChanged = nextImageModels.length !== currentImageModels.length
      || nextImageModels.some((m, i) => m !== currentImageModels[i])
    const defaultChanged = (row.image_model || '') !== nextDefault
    if (listChanged || defaultChanged) {
      await saveEndpoint(buildEndpointPayload(row, nextImageModels, nextDefault))
      if (listChanged) prunedEndpointCount++
      arkSavedLastWithV1Default = false
    }
  }

  const latestArk = latestEndpoints.find(row => row.id === arkEndpoint.id) || confirmedArk
  const arkCurrentImageModels = Array.isArray(latestArk.image_models) ? latestArk.image_models : []
  const arkNextImageModels = arkCurrentImageModels.filter(m => !retiredModels.has(m) || isProtectedImageModel(arkEndpoint.id, m))
  if (!arkNextImageModels.includes(OFFICIAL_IMAGE_SLOTS.v1.model)) {
    arkNextImageModels.push(OFFICIAL_IMAGE_SLOTS.v1.model)
  }
  const arkListChanged = arkNextImageModels.length !== arkCurrentImageModels.length
    || arkNextImageModels.some((m, i) => m !== arkCurrentImageModels[i])
  if (arkListChanged || latestArk.image_model !== OFFICIAL_IMAGE_SLOTS.v1.model || !arkSavedLastWithV1Default) {
    await saveEndpoint(buildEndpointPayload(latestArk, arkNextImageModels, OFFICIAL_IMAGE_SLOTS.v1.model))
    if (arkListChanged) prunedEndpointCount++
  }

  // 阶段 4：校验超级管理员与普通员工两类账号的公开目录脱敏、双槽落盘选择与 V1.0 默认回退
  const roleVerification = {}
  if (typeof verifyRoleRouting === 'function') {
    for (const role of ['super_admin', 'employee']) {
      const check = await verifyRoleRouting(role, {
        arkEndpointId: arkEndpoint.id,
        bailianEndpointId: bailianEndpoint.id,
        expectedV1Model: OFFICIAL_IMAGE_SLOTS.v1.model,
        expectedV2Model: OFFICIAL_IMAGE_SLOTS.v2.model,
      })
      roleVerification[role] = check
    }
  }

  return {
    ok: true,
    cleared_stale_image_endpoint_count: prunedEndpointCount,
    bindings: [
      {
        slot: OFFICIAL_IMAGE_SLOTS.v1.id,
        display_name: OFFICIAL_IMAGE_SLOTS.v1.display_name,
        endpoint_id: arkEndpoint.id,
        endpoint_host: new URL(arkEndpoint.base_url).hostname,
        model: OFFICIAL_IMAGE_SLOTS.v1.model,
        visible: true,
      },
      {
        slot: OFFICIAL_IMAGE_SLOTS.v2.id,
        display_name: OFFICIAL_IMAGE_SLOTS.v2.display_name,
        endpoint_id: bailianEndpoint.id,
        endpoint_host: new URL(bailianEndpoint.base_url).hostname,
        model: OFFICIAL_IMAGE_SLOTS.v2.model,
        visible: true,
      },
    ],
    role_verification: roleVerification,
  }
}
