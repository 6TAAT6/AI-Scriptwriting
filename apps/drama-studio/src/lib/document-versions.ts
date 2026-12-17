import type { Artifact } from './creative'

/** 仅按稿件编号与已确认的前版关系归并；同名方案和分支各自保留。 */
export function latestDocumentVersions(artifacts: Artifact[]): Artifact[] {
  const byId = new Map(artifacts.map(artifact => [artifact.id, artifact]))
  const ancestors = (artifact: Artifact): Set<string> => {
    const seen = new Set<string>([artifact.id])
    let current = artifact
    let previous = current.previousDocumentId
    while (previous && byId.has(previous) && !seen.has(previous)) {
      const prior = byId.get(previous)!
      if (!prior.contentSha256 || current.previousContentSha256 !== prior.contentSha256) break
      seen.add(previous)
      current = prior
      previous = current.previousDocumentId
    }
    // 损坏的循环关系不能隐藏任意稿件。
    return previous && seen.has(previous) ? new Set([artifact.id]) : seen
  }
  const superseded = new Set<string>()
  for (const artifact of byId.values()) for (const id of ancestors(artifact)) if (id !== artifact.id) superseded.add(id)
  return [...byId.values()].filter(artifact => !superseded.has(artifact.id))
    .map(artifact => ({ ...artifact, versions: Math.max(artifact.versions ?? 1, ancestors(artifact).size) }))
}

/**
 * 复用与稿件列表一致的 previousDocumentId + previousContentSha256 校验规则：
 * 仅当存在唯一、已核验摘要且无环的后继版本时自动跟随；遇到摘要不符、多分支或循环引用时立即停在当前安全版本。
 */
export function resolveLatestDocumentVersion(
  selected: Artifact,
  artifacts: readonly Artifact[]
): { artifact: Artifact; crossedId: boolean } | null {
  const base = artifacts.find(artifact => artifact.id === selected.id && artifact.content)
    ?? (selected.path ? artifacts.find(artifact => artifact.downloadPath === selected.path && artifact.content) : undefined)
    ?? (selected.path ? artifacts.find(artifact => artifact.downloadPath === selected.path) : undefined)
    ?? artifacts.find(artifact => artifact.id === selected.id)
    ?? (selected.path ? artifacts.find(artifact => artifact.path && artifact.path === selected.path) : undefined)
  if (!base) return null

  const seen = new Set<string>([base.id])
  let current = base
  while (current.contentSha256) {
    const byId = new Map<string, Artifact>()
    for (const item of artifacts) {
      if (item.id === current.id) continue
      if (item.previousDocumentId !== current.id) continue
      if (item.previousContentSha256 !== current.contentSha256) continue
      const existing = byId.get(item.id)
      if (!existing || (!existing.content && item.content) || (!existing.downloadPath && item.downloadPath)) {
        byId.set(item.id, item)
      }
    }
    // 0 个后继（已是最新）或 >= 2 个分支后继（不能任意替用户挑分支）：停止推进。
    if (byId.size !== 1) break
    const next = [...byId.values()][0]
    if (seen.has(next.id)) {
      // 检测到损坏的循环前版关系：回退到原始起点，绝不沿坏链推进。
      return { artifact: base, crossedId: base.id !== selected.id }
    }
    seen.add(next.id)
    current = next
  }
  return { artifact: current, crossedId: current.id !== selected.id }
}
