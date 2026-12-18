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
  vi.setSystemTime(new Date('2026-12-18T12:00:00+08:00'))

  const first = render(<ReleaseNotice />)
  expect(screen.getByRole('note', { name: `${expectedLabel} 更新说明` })).toBeTruthy()
  expect(screen.getByText(`${expectedLabel} 更新`)).toBeTruthy()
  expect(screen.getByText('保存长篇大纲、章纲和正文后立即生成 Word，不再因后台审稿等待超时；小说 V1.2 搭 V1.0 存稿更顺畅。')).toBeTruthy()
  expect(screen.getByText('右侧创作资料保存后即时刷新，修复偶发建议卡代码外露和立项稿命名过短等细节问题。')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: '知道了' }))
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
  first.unmount()

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
})

test('到达自动隐藏截止时间后不再展示更新说明', () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2027-01-18T00:00:00+08:00'))

  render(<ReleaseNotice />)
  expect(screen.queryByRole('note', { name: `${expectedLabel} 更新说明` })).toBeNull()
})
