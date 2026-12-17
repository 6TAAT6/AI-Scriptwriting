// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ReleaseNotice } from './ReleaseNotice'
import { version } from '../../package.json'

const expectedLabel = `V${version}`

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  localStorage.clear()
})

test('有效期内首次展示与当前 package.json 版本对齐的更新说明，点击知道了后持久化关闭状态', () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-12-17T12:00:00+08:00'))

  const first = render(<ReleaseNotice />)
  expect(screen.getByRole('note', { name: `${expectedLabel} 更新说明` })).toBeTruthy()
  expect(screen.getByText(`${expectedLabel} 更新`)).toBeTruthy()
  expect(screen.getByText('优化稿件保存与历史记录体验，章纲、正文存稿与导出 Word 更稳定。')).toBeTruthy()
  expect(screen.getByText('升级底层创作引擎，发送高清大图或长篇续写时不易超限中断，遇短暂拥挤自动重试。')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '知道了' }))
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
  first.unmount()

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
})

test('到达自动隐藏截止时间后不再展示更新说明', () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2027-01-17T00:00:00+08:00'))

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
})
