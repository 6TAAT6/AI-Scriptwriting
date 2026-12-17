import { useState } from 'react'
import { version } from '../../package.json'

const releaseLabel = `V${version}`
const noticeKey = `drama-studio:release-notice:20261217-v${version}`
const noticeUntil = Date.parse('2027-01-17T00:00:00+08:00')

export function ReleaseNotice() {
  const [visible, setVisible] = useState(() => Date.now() < noticeUntil && !localStorage.getItem(noticeKey))
  const dismiss = () => { localStorage.setItem(noticeKey, 'read'); setVisible(false) }
  if (!visible) return null
  return <div className="update-banner release-notice" role="note" aria-label={`${releaseLabel} 更新说明`}>
    <div className="release-notice-header">
      <strong>{releaseLabel} 更新</strong>
      <button type="button" className="release-notice-dismiss" onClick={dismiss}>知道了</button>
    </div>
    <ul>
      <li>优化稿件保存与历史记录体验，章纲、正文存稿与导出 Word 更稳定。</li>
      <li>升级底层创作引擎，发送高清大图或长篇续写时不易超限中断，遇短暂拥挤自动重试。</li>
    </ul>
  </div>
}
