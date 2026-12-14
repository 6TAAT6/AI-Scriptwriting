// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ErrorBoundary } from './ErrorBoundary'
import { Transcript } from './Transcript'
import { Composer } from './Composer'
import { workspace } from '../store/workspace'

afterEach(() => {
  cleanup()
  workspace.reset()
  vi.restoreAllMocks()
})

test('局部 ErrorBoundary 拦截单个组件渲染异常并优雅降级，不影响同屏其他内容与未发送草稿', () => {
  const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
  let shouldThrow = true
  function FlakyCard() {
    if (shouldThrow) throw new Error('测试卡片崩溃')
    return <div>正常恢复后的卡片</div>
  }

  const { rerender } = render(
    <div>
      <div data-testid="safe-sibling">正常消息内容</div>
      <ErrorBoundary label="稿件卡片" resetKey="doc-1" compact>
        <FlakyCard />
      </ErrorBoundary>
      <textarea aria-label="草稿输入框" defaultValue="未发送的重要大纲" />
    </div>
  )

  expect(screen.getByTestId('safe-sibling').textContent).toBe('正常消息内容')
  expect(screen.getByRole('alert').textContent).toContain('稿件卡片暂时无法显示')
  expect((screen.getByRole('textbox', { name: '草稿输入框' }) as HTMLTextAreaElement).value).toBe('未发送的重要大纲')

  // 点击重试显示可局部恢复。
  shouldThrow = false
  fireEvent.click(screen.getByRole('button', { name: '重试显示' }))
  expect(screen.getByText('正常恢复后的卡片')).toBeTruthy()

  // 再次崩溃后通过 resetKey 变化自动重置恢复。
  shouldThrow = true
  rerender(
    <div>
      <ErrorBoundary label="稿件卡片" resetKey="doc-1" compact>
        <FlakyCard />
      </ErrorBoundary>
    </div>
  )
  expect(screen.getByRole('alert')).toBeTruthy()
  shouldThrow = false
  rerender(
    <div>
      <ErrorBoundary label="稿件卡片" resetKey="doc-2" compact>
        <FlakyCard />
      </ErrorBoundary>
    </div>
  )
  expect(screen.getByText('正常恢复后的卡片')).toBeTruthy()
  consoleSpy.mockRestore()
})

test('对话流中单条异常消息仅局部降级，其余消息与底部输入草稿保持完好', () => {
  const consoleSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
  workspace.connection.set('open')
  workspace.editComposer({ text: '不能丢失的未发草稿' })
  // 构造一条仅在消息卡片内部渲染读取 verb 时抛错的活动条目，验证外层对话流与底部草稿完好无损。
  const brokenCall = {
    id: 'c-broken',
    name: 'read_file',
    label: 'read_file',
    state: 'complete' as const,
    get verb(): string {
      throw new Error('单条消息卡片渲染异常')
    }
  }
  workspace.conversation.set({
    runtimeId: 'rt-boundary',
    running: false,
    error: '',
    entries: [
      { id: 'u1', role: 'user', text: '正常的第一条请求', calls: [] },
      { id: 'bad-act', role: 'activity', text: '', calls: [brokenCall] },
      { id: 'a1', role: 'assistant', text: '正常的后续回复正文', calls: [] }
    ]
  })

  render(<>
    <Transcript />
    <Composer />
  </>)

  expect(screen.getByText('正常的第一条请求')).toBeTruthy()
  expect(screen.getByRole('alert').textContent).toContain('消息内容暂时无法显示')
  expect(screen.getByText('正常的后续回复正文')).toBeTruthy()
  expect((screen.getByRole('textbox', { name: '给巨豹智能体发送消息' }) as HTMLTextAreaElement).value).toBe('不能丢失的未发草稿')
  consoleSpy.mockRestore()
})
