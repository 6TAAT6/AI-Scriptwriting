import type { Entry, ToolDownload } from './transcript'
import type { Artifact } from './creative'
import { splitSuggestions } from './suggestions'

export interface EntryDownloadsPartition {
  /** 仅含正文未直接写链接的文件回执（渲染底栏独立交付按钮）。 */
  unlinked: Map<string, ToolDownload[]>
  /** 含全部归属文件回执（供稿件卡片匹配使用）。 */
  all: Map<string, ToolDownload[]>
}

const entryManuscriptCache = new WeakMap<Entry, { text: string; value: string }>()
const entryLinkedCache = new WeakMap<Entry, { text: string; pending: boolean; paths: Set<string> }>()
const artifactManuscriptCache = new WeakMap<Artifact, { content: string; value: string }>()
const artifactEntryMatchCache = new WeakMap<Artifact, { content: string; matches: WeakMap<Entry, { text: string; matched: boolean }> }>()
const artifactDocsMemo = new WeakMap<Artifact[], { assistants: Entry[]; documents: Map<string, ToolDownload[]> }>()

function linkedPaths(text: string): Set<string> {
  const paths = new Set<string>()
  for (const match of text.matchAll(/\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))/g)) {
    try { paths.add(decodeURIComponent(match[1] || match[2])) } catch { /* 无效链接不占用正式交付入口。 */ }
  }
  return paths
}

export function manuscriptText(text: string): string {
  return text.replace(/\r\n?/g, '\n').split('\n').map(line => line.trim())
    .filter(line => line && !/^(?:-{3,}|\*{3,}|_{3,})$/.test(line))
    .map(line => line.replace(/^#{1,6}\s+(.+?)(?:\s+#+)?$/, '$1').replace(/^\*\*(.+)\*\*$/, '$1'))
    .join('\n')
}

function cachedEntryManuscript(entry: Entry): string {
  const hit = entryManuscriptCache.get(entry)
  if (hit && hit.text === entry.text) return hit.value
  const value = manuscriptText(splitSuggestions(entry.text).text)
  entryManuscriptCache.set(entry, { text: entry.text, value })
  return value
}

function cachedEntryLinkedPaths(entry: Entry): Set<string> {
  const pending = Boolean(entry.pending)
  const hit = entryLinkedCache.get(entry)
  if (hit && hit.text === entry.text && hit.pending === pending) return hit.paths
  const paths = linkedPaths(splitSuggestions(entry.text, pending).text)
  entryLinkedCache.set(entry, { text: entry.text, pending, paths })
  return paths
}

function cachedArtifactManuscript(artifact: Artifact): string {
  const content = artifact.content ?? ''
  const hit = artifactManuscriptCache.get(artifact)
  if (hit && hit.content === content) return hit.value
  const value = manuscriptText(content)
  artifactManuscriptCache.set(artifact, { content, value })
  return value
}

function artifactMatchesLiveEntry(artifact: Artifact, entry: Entry): boolean {
  const content = artifact.content ?? ''
  let record = artifactEntryMatchCache.get(artifact)
  if (!record || record.content !== content) {
    record = { content, matches: new WeakMap() }
    artifactEntryMatchCache.set(artifact, record)
  }
  const hit = record.matches.get(entry)
  if (hit && hit.text === entry.text) return hit.matched
  const normalized = cachedArtifactManuscript(artifact)
  const matched = Boolean(normalized) && cachedEntryManuscript(entry).includes(normalized)
  record.matches.set(entry, { text: entry.text, matched })
  return matched
}

function sameEntryList(a: Entry[], b: Entry[]): boolean {
  if (a.length !== b.length) return false
  for (let index = a.length - 1; index >= 0; index--) {
    if (a[index] !== b[index] || a[index].text !== b[index].text) return false
  }
  return true
}

function buildDocumentsByOwner(entries: Entry[], artifacts: Artifact[]): Map<string, ToolDownload[]> {
  if (!artifacts.length) return new Map()
  const assistants: Entry[] = []
  for (const entry of entries) {
    if (entry.role === 'assistant' && !entry.pending) assistants.push(entry)
  }
  // 流式增量期间已完成历史消息与 artifacts 引用均不变，直接 O(1) 复用归属映射，消除每 32ms 全历史子串扫描。
  const memoized = artifactDocsMemo.get(artifacts)
  if (memoized && sameEntryList(memoized.assistants, assistants)) return memoized.documents

  const assistantById = new Map<string, Entry>()
  const liveAssistants: Entry[] = []
  for (const entry of assistants) {
    assistantById.set(entry.id, entry)
    if (entry.id.startsWith('message-')) liveAssistants.push(entry)
  }

  const documents = new Map<string, ToolDownload[]>()
  for (const artifact of artifacts) {
    if (!artifact.sourceMessageId || !artifact.downloadPath) continue
    let owner = assistantById.get(artifact.sourceMessageId)
    if (!owner && artifact.content) {
      // 兜底保存会去除排版标记；只忽略这些标记，不改写文句，也不猜测重复正文的归属。
      let matchedOwner: Entry | undefined
      let matchCount = 0
      for (const candidate of liveAssistants) {
        if (!artifactMatchesLiveEntry(artifact, candidate)) continue
        matchedOwner = candidate
        if (++matchCount > 1) break
      }
      if (matchCount === 1) owner = matchedOwner
    }
    if (!owner) continue
    const files = documents.get(owner.id) ?? []
    files.push({
      path: artifact.downloadPath,
      name: artifact.downloadName || artifact.name,
      format: artifact.downloadFormat || 'docx',
      status: artifact.downloadStatus
    })
    documents.set(owner.id, files)
  }
  artifactDocsMemo.set(artifacts, { assistants, documents })
  return documents
}

/** 单遍计算各回复条目的未链接下载与全部下载映射，供流式长对话复用。 */
export function partitionDownloadsByEntry(entries: Entry[], artifacts: Artifact[] = []): EntryDownloadsPartition {
  const unlinked = new Map<string, ToolDownload[]>()
  const all = new Map<string, ToolDownload[]>()
  const documents = buildDocumentsByOwner(entries, artifacts)
  let downloads = new Map<string, ToolDownload>()
  let linked = new Set<string>()
  let target: Entry | undefined

  const finish = () => {
    if (!target || downloads.size === 0) return
    const allFiles = [...downloads.values()]
    all.set(target.id, allFiles)
    const missing = allFiles.filter(file => !linked.has(file.path))
    if (missing.length) unlinked.set(target.id, missing)
  }

  for (const entry of entries) {
    if (entry.role === 'user') {
      finish()
      downloads = new Map()
      linked = new Set()
      target = undefined
      continue
    }
    if (entry.role === 'assistant') {
      target = entry
      for (const path of cachedEntryLinkedPaths(entry)) linked.add(path)
      const owned = documents.get(entry.id)
      if (owned) for (const file of owned) downloads.set(file.path, file)
    }
    for (const call of entry.calls) {
      if (!call.downloads?.length) continue
      for (const file of call.downloads) {
        downloads.set(file.path, file)
        target ??= entry
      }
    }
  }
  finish()
  return { unlinked, all }
}

/** 正式文件回执归属本次用户回合，不依赖模型是否重复写出下载链接。 */
export function downloadsByEntry(entries: Entry[], artifacts: Artifact[] = [], includeLinked = false): Map<string, ToolDownload[]> {
  const partition = partitionDownloadsByEntry(entries, artifacts)
  return includeLinked ? partition.all : partition.unlinked
}
