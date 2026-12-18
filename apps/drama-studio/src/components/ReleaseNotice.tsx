import { useState } from 'react'
import { version } from '../../package.json'

const releaseLabel = `V${version}`
const noticeKey = `drama-studio:release-notice:20261218-v${version}`
const noticeUntil = Date.parse('2027-01-18T00:00:00+08:00')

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
      <li>保存长篇大纲、章纲和正文后立即生成 Word，不再因后台审稿等待超时；小说 V1.2 搭 V1.0 存稿更顺畅。</li>
      <li>右侧创作资料保存后即时刷新，修复偶发建议卡代码外露和立项稿命名过短等细节问题。</li>
    </ul>
  </div>
}
