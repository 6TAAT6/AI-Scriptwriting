import { useState } from 'react'

const noticeKey = 'drama-studio:release-notice:20261209-v2.8.2'
const noticeUntil = Date.parse('2027-01-22T00:00:00+08:00')

export function ReleaseNotice() {
  const [visible, setVisible] = useState(() => Date.now() < noticeUntil && !localStorage.getItem(noticeKey))
  const dismiss = () => { localStorage.setItem(noticeKey, 'read'); setVisible(false) }
  if (!visible) return null
  return <div className="update-banner release-notice" role="note" aria-label="V2.8.2 更新说明">
    <div className="release-notice-header">
      <strong>V2.8.2 更新</strong>
      <button type="button" className="release-notice-dismiss" onClick={dismiss}>知道了</button>
    </div>
    <ul>
      <li>优化对话切换与边栏资料打开速度，翻看近期记录更顺畅。</li>
      <li>巨豹生图 V1.0、V2.0 升级：画海报、分镜和概念图出图更快更稳。</li>
      <li>优化看图体验：对话中上传截图或参考图，选哪款文字模型都能直接看图分析。</li>
    </ul>
  </div>
}
