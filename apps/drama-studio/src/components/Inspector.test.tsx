// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import type { SessionMaterials } from '../lib/creative'
import { Workspace, workspace, type WorkspaceApi } from '../store/workspace'
import { Inspector } from './Inspector'
import { ManuscriptDelivery } from './ManuscriptDelivery'
import { gateway } from '../lib/gateway'
import * as downloads from '../lib/download'
import { strToU8, zipSync } from 'fflate'

beforeEach(() => {
  workspace.reset()
  workspace.session.set({ storedId: 'stored-session', runtimeId: 'runtime-session', info: {} })
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

test('创作资料的 Office 文档通过真实阅读器分行显示', async () => {
  const docx = zipSync({ 'word/document.xml': strToU8('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>第03集</w:t></w:r></w:p><w:p><w:r><w:t>3-1场  接待室  日  内</w:t></w:r></w:p><w:p><w:r><w:t>人物：人物甲、人物乙</w:t><w:br/><w:t>△人物甲坐下。</w:t><w:br/><w:t>人物甲：你来了。</w:t></w:r></w:p></w:body></w:document>') })
  vi.spyOn(gateway, 'file').mockResolvedValue(new Response(docx, { headers: { 'content-type': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' } }))
  const { container } = render(<Inspector selected={{ id: 'doc', name: '剧本.docx', path: '/workspace/剧本.docx', kind: 'document' }} onSelect={() => {}} onClose={() => {}} />)
  await screen.findByRole('heading', { name: '第03集' })
  const paragraph = container.querySelector('.document-reader p')!
  expect(getComputedStyle(paragraph).whiteSpace).toBe('pre-wrap')
  expect(paragraph.textContent?.split('\n')).toHaveLength(3)
})

test('阶段稿存在 Word 回执时，预览工具栏提供 Word 下载', async () => {
  const read = vi.spyOn(gateway, 'file').mockResolvedValue(new Response('word-bytes', { headers: { 'content-type': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' } }))
  const save = vi.spyOn(downloads, 'saveBlob').mockResolvedValue()
  render(<Inspector selected={{
    id: 'script-1', name: '剧本正文 · 第 1 批', content: '第1集\n\n△她推门。', kind: 'result',
    downloadPath: '/assets-data/abc/第1批正文.docx', downloadName: '第1批正文.docx', downloadFormat: 'docx', downloadStatus: 'draft',
  }} onSelect={() => {}} onClose={() => {}} />)

  expect(document.querySelector('.document-status')).toBeNull()
  fireEvent.click(screen.getAllByRole('button', { name: '下载 Word' })[0])
  await waitFor(() => expect(save).toHaveBeenCalledWith(expect.any(Blob), '第1批正文.docx'))
  expect(read).toHaveBeenCalledWith('/assets-data/abc/第1批正文.docx', 'stored-session')
  expect(save).toHaveBeenCalledWith(expect.any(Blob), '第1批正文.docx')
})

test('迟到的下载在账号切换后不会保存旧文件，并且等待期间正文仍可读', async () => {
  let finish!: (blob: Blob) => void
  vi.spyOn(gateway, 'file').mockResolvedValue({ blob: () => new Promise(resolve => { finish = resolve }) } as Response)
  const save = vi.spyOn(downloads, 'saveBlob').mockResolvedValue()
  render(<Inspector selected={{ id: 'script', name: '第1批正文', content: '△她推门。', kind: 'result', downloadPath: '/assets-data/a/正文.docx', downloadName: '正文.docx', downloadFormat: 'docx' }} onSelect={() => {}} onClose={() => {}} />)
  await screen.findByText('△她推门。')
  fireEvent.click(screen.getAllByRole('button', { name: '下载 Word' })[0])
  await waitFor(() => expect(finish).toBeTypeOf('function'))
  expect(screen.getByText('△她推门。')).toBeTruthy()
  act(() => { workspace.reset(); workspace.session.set({ storedId: 'stored-session', runtimeId: 'runtime-session', info: {} }) })
  await act(async () => finish(new Blob(['旧账号正文'])))
  expect(save).not.toHaveBeenCalled()
})

test('资料刷新期间阻止重复请求并在真实资料返回后恢复操作', async () => {
  let finish!: (materials: SessionMaterials) => void
  const materials = vi.spyOn(workspace.api, 'materials').mockImplementation(() => new Promise(resolve => { finish = resolve }))
  render(<Inspector selected={null} onSelect={() => {}} onClose={() => {}} />)
  const refresh = screen.getByRole('button', { name: '刷新创作资料' }) as HTMLButtonElement
  fireEvent.click(refresh)
  expect(refresh.disabled).toBe(true)
  fireEvent.click(refresh)
  expect(materials).toHaveBeenCalledTimes(1)
  await act(async () => finish({ project: null, sources: [{ id: 'source', name: '新原稿.md', kind: 'source', path: '/workspace/新原稿.md' }] }))
  expect(refresh.disabled).toBe(false)
  expect(screen.getByRole('button', { name: /新原稿.md/ })).toBeTruthy()
})

test('资料面板不再显示创作流程页签', () => {
  render(<Inspector selected={null} onSelect={() => {}} onClose={() => {}} />)

  expect(screen.queryByRole('tab', { name: '创作流程' })).toBeNull()
  expect(screen.getByRole('button', { name: '刷新创作资料' })).toBeTruthy()
})

test('稿件预览只保留顶部下载入口，并为下载和刷新提供即时提示', () => {
  const { container } = render(<Inspector selected={{
    id: 'script', name: '第1批正文', content: '△她推门。', kind: 'result',
    downloadPath: '/assets-data/a/正文.docx', downloadName: '正文.docx', downloadFormat: 'docx'
  }} onSelect={() => {}} onClose={() => {}} />)
  expect(screen.getAllByRole('button', { name: '下载 Word' })).toHaveLength(1)
  const download = screen.getByRole('button', { name: '下载 Word' })
  expect(download.closest('[data-tooltip]')?.getAttribute('data-tooltip')).toBe('下载 Word')
  expect(container.querySelector('.document-download')).toBeNull()
})

test('资料刷新按钮禁用时说明需要先准备会话', () => {
  workspace.session.set({ storedId: '', runtimeId: '', info: {} })
  render(<Inspector selected={null} onSelect={() => {}} onClose={() => {}} />)
  expect(screen.getByRole('button', { name: '刷新创作资料' }).closest('[data-tooltip]')?.getAttribute('data-tooltip')).toBe('连接创作服务后才能刷新资料。')
})

test('具有前版身份的稿件在资料栏合并为最新版并注明版本数', () => {
  workspace.project.set({ id: 'p', title: '项目', stage: '', artifacts: [
    { id: 'a1', contentSha256: 'a'.repeat(64), name: '第1集剧本正文', content: '首稿', kind: 'result', downloadPath: '/assets-data/a1', downloadFormat: 'docx' },
    { id: 'a2', previousDocumentId: 'a1', previousContentSha256: 'a'.repeat(64), name: '第1集剧本正文', content: '返修版', kind: 'result', downloadPath: '/assets-data/a2', downloadFormat: 'docx' },
    { id: 'b1', name: '第2集剧本正文', content: '正文', kind: 'result', downloadPath: '/assets-data/b1', downloadFormat: 'docx' },
  ] })
  const selected: unknown[] = []
  render(<Inspector selected={null} onSelect={file => selected.push(file)} onClose={() => {}} />)
  const rows = screen.getAllByRole('button').filter(button => button.classList.contains('file-row'))
  expect(rows.map(row => row.querySelector('strong')?.textContent)).toEqual(['第1集剧本正文', '第2集剧本正文'])
  expect(rows[0].textContent).toContain('第 2 版（最新）')
  fireEvent.click(rows[0])
  expect((selected[0] as { id: string }).id).toBe('a2')
})


test('历史质量状态不在资料栏或稿件卡显示，Word 下载入口仍保留', () => {
  const artifacts = ['checked', 'revision_required'].map((reviewStatus, index) => ({
    id: 'doc-' + index, name: '稿件' + index, content: '第1集\n\n△她推门。', kind: 'result' as const,
    documentKind: 'script', downloadPath: '/assets-data/doc-' + index + '.docx', downloadName: '稿件' + index + '.docx',
    downloadFormat: 'docx', reviewStatus: reviewStatus as 'checked' | 'revision_required'
  }))
  workspace.project.set({ id: 'p', title: '项目', stage: '', artifacts })
  render(<><Inspector selected={null} onSelect={() => {}} onClose={() => {}} />{artifacts.map(artifact => <ManuscriptDelivery key={artifact.id} artifact={artifact} showDownload />)}</>)
  expect(document.body.textContent).not.toMatch(/通过|核验/)
  expect(screen.getByRole('button', { name: /稿件0.*可下载/ })).toBeTruthy()
  expect(screen.getAllByRole('button', { name: /稿件[01]\.docx/ })).toHaveLength(2)
})

test('从对话下载卡片点击阅读时直接复用内存稿件正文，不重新下载解析 Word 文件', () => {
  const fetchSpy = vi.fn(() => Promise.reject(new Error('不应触发远程下载')))
  vi.stubGlobal('fetch', fetchSpy)
  workspace.project.set({ id: 'p', title: '项目', stage: '', artifacts: [{
    id: 'doc-fast', name: '第1集剧本正文', content: '第1集\n\n△林岚推开门，直接显示内存正文。', kind: 'result',
    documentKind: 'script', downloadPath: '/assets-data/a/第1集剧本正文.docx', downloadName: '第1集剧本正文.docx', downloadFormat: 'docx'
  }] })
  render(<Inspector selected={{
    id: '/assets-data/a/第1集剧本正文.docx',
    name: '第1集剧本正文.docx',
    path: '/assets-data/a/第1集剧本正文.docx',
    kind: 'result'
  }} onSelect={() => {}} onClose={() => {}} />)
  expect(document.body.textContent).toContain('林岚推开门，直接显示内存正文')
  expect(fetchSpy).not.toHaveBeenCalled()
})

test('新建对话首次发送不等待慢侧栏列表，首页刷新拒绝不抛未捕获异常且保留新建侧栏项', async () => {
  let resolveList!: (value: { sessions: never[] }) => void
  let listCalls = 0
  let submitted = false
  const localWorkspace = new Workspace({
    profile: 'chat',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method: string) => {
      if (method === 'session.create') {
        return { session_id: 'rt-new', stored_session_id: 'st-new', info: {}, messages: [] }
      }
      if (method === 'prompt.submit') {
        submitted = true
        return { accepted: true }
      }
      if (method === 'session.list') {
        listCalls++
        if (listCalls === 1) {
          return await new Promise<{ sessions: never[] }>(resolve => { resolveList = resolve })
        }
        throw new Error('网络暂时抖动')
      }
      return { sessions: [] }
    }) as WorkspaceApi['rpc']
  })

  localWorkspace.editComposer({ text: '写第一场雨夜戏' })
  await localWorkspace.send()
  expect(submitted).toBe(true)
  expect(localWorkspace.navigation.get().sessions.map(item => item.id)).toContain('st-new')

  // 慢速空列表晚到后，尚未落盘的新建对话仍保留在侧栏中。
  resolveList({ sessions: [] })
  await waitFor(() => expect(localWorkspace.navigation.get().sessions.map(item => item.id)).toContain('st-new'))

  // 再次新建对话遇到首页列表请求失败时，错误写入 navigation.error，不产生未处理拒绝。
  localWorkspace.newConversation()
  localWorkspace.editComposer({ text: '写第二场追逐戏' })
  await localWorkspace.send()
  await waitFor(() => expect(localWorkspace.navigation.get().error).toContain('网络暂时抖动'))
})

test('同账号新一轮刷新成功后，过期的旧后台首页失败不会反向覆盖新状态', async () => {
  let rejectFirstList!: (reason?: unknown) => void
  let listCount = 0
  const localWorkspace = new Workspace({
    profile: 'chat',
    materials: async () => ({ project: null, sources: [] }),
    rpc: (async (method: string) => {
      if (method === 'session.create') {
        return { session_id: 'rt-1', stored_session_id: 'st-1', info: {}, messages: [], message_count: 0 }
      }
      if (method === 'session.list') {
        listCount++
        if (listCount === 1) {
          return await new Promise((_resolve, reject) => { rejectFirstList = reject })
        }
        return { sessions: [{ id: 'st-1', title: '已同步对话' }] }
      }
      return { sessions: [] }
    }) as WorkspaceApi['rpc']
  })

  localWorkspace.editComposer({ text: '已同步对话' })
  await localWorkspace.ensureSession()
  // 第二次主动刷新先成功清空错误。
  await localWorkspace.refresh()
  expect(localWorkspace.navigation.get().error).toBe('')
  expect(localWorkspace.navigation.get().sessions.map(item => item.id)).toEqual(['st-1'])

  // 第一次后台首页请求迟到失败时，不得把 error 改回旧错误。
  rejectFirstList(new Error('过期的旧首页失败'))
  await new Promise(resolve => setTimeout(resolve, 30))
  expect(localWorkspace.navigation.get().error).toBe('')
})

test('后台刷新仅改变对象引用而路径与版本未变时，不重复下载解压外部文档', async () => {
  const docx = zipSync({ 'word/document.xml': strToU8('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>第一集原稿正文</w:t></w:r></w:p></w:body></w:document>') })
  const read = vi.spyOn(gateway, 'file').mockImplementation(async () => new Response(docx, { headers: { 'content-type': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' } }))
  const baseArtifact = { id: 'doc-ext', name: '原稿.docx', path: '/workspace/原稿.docx', kind: 'document' as const, contentSha256: 'sha-v1', versions: 1 }
  workspace.project.set({ id: 'p-1', title: '项目', stage: 'M1', artifacts: [{ ...baseArtifact }] })

  const { rerender } = render(<Inspector selected={{ ...baseArtifact }} onSelect={() => {}} onClose={() => {}} />)
  await screen.findByText('第一集原稿正文')
  expect(read).toHaveBeenCalledTimes(1)

  // 模拟后台轮询/推送反复刷新 project 与 selected 对象引用，但目标文件路径与版本标识均未改变。
  act(() => {
    workspace.project.set({
      id: 'p-1',
      title: '项目',
      stage: 'M2A',
      artifacts: [
        { ...baseArtifact },
        { id: 'other-doc', name: '其他稿件', content: '无关内容', kind: 'result' }
      ]
    })
  })
  rerender(<Inspector selected={{ ...baseArtifact }} onSelect={() => {}} onClose={() => {}} />)
  await new Promise(resolve => setTimeout(resolve, 20))

  expect(read).toHaveBeenCalledTimes(1)
  expect(screen.getByText('第一集原稿正文')).toBeTruthy()
})

test('外部预览文件路径或版本标识更新时重新下载最新内容', async () => {
  const makeDocx = (text: string) => zipSync({
    'word/document.xml': strToU8(`<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>${text}</w:t></w:r></w:p></w:body></w:document>`)
  })
  let versionCounter = 0
  const read = vi.spyOn(gateway, 'file').mockImplementation(async path => {
    if (path === '/workspace/同路径稿件.docx') {
      versionCounter += 1
      return new Response(makeDocx(versionCounter === 1 ? '第一版外部正文' : '第二版外部正文'))
    }
    return new Response(JSON.stringify({ text: '另一份文本原稿', binary: false, truncated: false }), {
      headers: { 'content-type': 'application/json' }
    })
  })

  const v1 = { id: 'doc-same', name: '同路径稿件.docx', path: '/workspace/同路径稿件.docx', kind: 'document' as const, contentSha256: 'sha-v1', versions: 1 }
  workspace.project.set({ id: 'p-1', title: '项目', stage: 'M1', artifacts: [v1] })

  const { rerender } = render(<Inspector selected={v1} onSelect={() => {}} onClose={() => {}} />)
  await screen.findByText('第一版外部正文')
  expect(read).toHaveBeenCalledTimes(1)

  // 同路径文件版本哈希更新：必须重新下载并展示新正文。
  act(() => {
    workspace.project.set({
      id: 'p-1',
      title: '项目',
      stage: 'M2A',
      artifacts: [{ ...v1, contentSha256: 'sha-v2', versions: 2 }]
    })
  })
  await screen.findByText('第二版外部正文')
  expect(read).toHaveBeenCalledTimes(2)

  // 切换到新路径文件：也必须重新下载。
  rerender(<Inspector selected={{ id: 'doc-txt', name: '新原稿.txt', path: '/workspace/新原稿.txt', kind: 'source' }} onSelect={() => {}} onClose={() => {}} />)
  await screen.findByText('另一份文本原稿')
  expect(read).toHaveBeenCalledTimes(3)
})

test('切换文件与卸载时中止前一个在途下载，并优雅忽略 AbortError 不报预览错误', async () => {
  const signals = new Map<string, AbortSignal>()
  const read = vi.spyOn(gateway, 'file').mockImplementation((path, _sessionId, _preview, signal) => {
    if (signal) signals.set(path, signal)
    if (path === '/workspace/慢文档甲.docx' || path === '/workspace/卸载前慢文档.docx') {
      return new Promise<Response>((_resolve, reject) => {
        signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
      })
    }
    return Promise.resolve(new Response(JSON.stringify({ text: '文档乙正文内容', binary: false, truncated: false }), {
      headers: { 'content-type': 'application/json' }
    }))
  })

  const { rerender, unmount } = render(
    <Inspector selected={{ id: 'a', name: '慢文档甲.docx', path: '/workspace/慢文档甲.docx', kind: 'document' }} onSelect={() => {}} onClose={() => {}} />
  )
  await waitFor(() => expect(signals.has('/workspace/慢文档甲.docx')).toBe(true))
  const signalA = signals.get('/workspace/慢文档甲.docx')!
  expect(signalA.aborted).toBe(false)

  // 切换到文档乙：前一个未完成下载必须立即被 AbortController 中止。
  rerender(
    <Inspector selected={{ id: 'b', name: '文档乙.txt', path: '/workspace/文档乙.txt', kind: 'source' }} onSelect={() => {}} onClose={() => {}} />
  )
  expect(signalA.aborted).toBe(true)
  await screen.findByText('文档乙正文内容')
  expect(screen.queryByRole('alert')).toBeNull()

  // 再切回一个慢文档后直接卸载面板：在途下载也必须被中止。
  rerender(
    <Inspector selected={{ id: 'c', name: '卸载前慢文档.docx', path: '/workspace/卸载前慢文档.docx', kind: 'document' }} onSelect={() => {}} onClose={() => {}} />
  )
  await waitFor(() => expect(signals.has('/workspace/卸载前慢文档.docx')).toBe(true))
  const signalC = signals.get('/workspace/卸载前慢文档.docx')!
  expect(signalC.aborted).toBe(false)
  unmount()
  expect(signalC.aborted).toBe(true)
  expect(read).toHaveBeenCalledTimes(3)
})
