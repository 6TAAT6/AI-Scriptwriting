// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ReleaseNotice } from './ReleaseNotice'

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  localStorage.clear()
})

test('有效期内首次展示 V2.8.2 更新说明，点击知道了后持久化关闭状态', () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-12-09T20:00:00+08:00'))

  const first = render(<ReleaseNotice />)
  expect(screen.getByRole('note', { name: 'V2.8.2 更新说明' })).toBeTruthy()
  expect(screen.getByText('V2.8.2 更新')).toBeTruthy()
  expect(screen.getByText('优化对话切换与边栏资料打开速度，翻看近期记录更顺畅。')).toBeTruthy()
  expect(screen.getByText('巨豹生图 V1.0、V2.0 升级：画海报、分镜和概念图出图更快更稳。')).toBeTruthy()
  expect(screen.getByText('优化看图体验：对话中上传截图或参考图，选哪款文字模型都能直接看图分析。')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '知道了' }))
  expect(screen.queryByRole('note', { name: 'V2.8.2 更新说明' })).toBeNull()
  first.unmount()

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: 'V2.8.2 更新说明' })).toBeNull()
})

test('到达自动隐藏截止时间后不再展示更新说明', () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2027-01-22T00:00:00+08:00'))

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: 'V2.8.2 更新说明' })).toBeNull()
})
