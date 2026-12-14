// @vitest-environment node
import { readFileSync } from 'node:fs'
import { expect, test } from 'vitest'

const css = readFileSync(new URL('./skin-yaoye.css', import.meta.url), 'utf8')
const baseStylesCss = readFileSync(new URL('./styles.css', import.meta.url), 'utf8')
const documentReaderTsx = readFileSync(new URL('./components/DocumentReader.tsx', import.meta.url), 'utf8')
const selectMenuTsx = readFileSync(new URL('./components/SelectMenu.tsx', import.meta.url), 'utf8')
const composerTsx = readFileSync(new URL('./components/Composer.tsx', import.meta.url), 'utf8')

test('曜夜主题已消除低配机高耗 GPU 陷阱并保持蓝青曜夜视觉配色', () => {
  // 1) 保留曜夜核心品牌配色变量。
  expect(css).toContain('--yy-a1: #8c9bff;')
  expect(css).toContain('--yy-a2: #3cc9b0;')
  expect(css).toContain('--yy-bg: #16181e;')

  // 2) 全屏无限漂移光球已静态化，移除 yy-drift 动画。
  expect(css).not.toContain('yy-drift-a')
  expect(css).not.toContain('yy-drift-b')

  // 3) 侧栏与资料栏全高面板去除大半径 backdrop-filter: blur(24px)，仅保留轻小浮层 blur。
  expect(css).not.toMatch(/\.sidebar,\s*\.inspector\)\s*\{[^}]*backdrop-filter/s)
  expect(css).toMatch(/\.select-menu-panel[^}]*backdrop-filter/s)

  // 4) 流式生成期输入框移除 @property 动态角度与 filter: blur(18px) 重绘。
  expect(css).not.toContain('@property --yy-angle')
  expect(css).not.toContain('filter: blur(18px)')

  // 5) 稿件卡片 yy-sheen 改为单次入场扫光而非无限循环。
  expect(css).not.toMatch(/animation:\s*yy-sheen[^;]*infinite/)
  expect(css).toMatch(/animation:\s*yy-sheen[^;]*\b1\b/)

  // 6) yy-live 改为 transform/opacity 纯合成器动画，不再逐帧重绘 box-shadow。
  const liveMatch = css.match(/@keyframes\s+yy-live\s*\{[^}]*\{[^}]*\}[^}]*\{[^}]*\}[^}]*\}/)
  expect(liveMatch).toBeTruthy()
  expect(liveMatch![0]).not.toContain('box-shadow')
  expect(liveMatch![0]).toContain('transform')
  expect(liveMatch![0]).toContain('opacity')
})

test('外层工作区、资料栏与登录壳层强制使用 overflow: clip 且交互组件禁用冒泡式 scrollIntoView', () => {
  // 1) styles.css 外层 .studio-app 与 .inspector 必须使用 overflow: clip，从结构上阻止程序化滚动顶出视口。
  expect(baseStylesCss).toMatch(/\.studio-app\s*\{[^}]*overflow:\s*clip;/s)
  expect(baseStylesCss).toMatch(/\.inspector\s*\{[^}]*overflow:\s*clip;/s)
  // 2) skin-yaoye.css .studio-login 同理启用 overflow: clip，避免环境光球撑高引发焦点滚动错位。
  expect(css).toMatch(/\.studio-login\s*\{[^}]*overflow:\s*clip;/s)
  // 3) 目录跳转与下拉/能力菜单均改用内层容器 scrollTop 计算，禁用冒泡式 scrollIntoView。
  expect(documentReaderTsx).not.toContain('.scrollIntoView')
  expect(selectMenuTsx).not.toContain('.scrollIntoView')
  expect(composerTsx).not.toContain('.scrollIntoView')
})
