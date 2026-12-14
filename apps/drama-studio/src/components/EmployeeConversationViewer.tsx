import { useStore } from '@nanostores/react'
import { ArrowLeft, LoaderCircle, UserRound } from 'lucide-react'
import { useEffect, useMemo } from 'react'
import { $employeeViewer, closeEmployeeConversation, refreshEmployeeConversation } from '../employee-access/api'
import { ImageScopeContext, imageCache } from '../lib/image-cache'
import { Markdown } from './Markdown'
import { GeneratedImage } from './GeneratedImage'
import { UserMessageContent } from './UserMessageContent'
import { splitSuggestions } from '../lib/suggestions'
import { transcriptBlocks } from '../lib/transcript-blocks'
import { activityLine, publicActivitySummary, visibleActivities } from '../lib/activity-summary'
import { publicText } from '../lib/transcript'
import './EmployeeConversationViewer.css'

export function EmployeeConversationViewer() {
  const viewer = useStore($employeeViewer)
  const groupId = viewer.group?.id
  const employeeId = viewer.group?.employeeId
  const sessionId = viewer.session?.id
  const imageScope = useMemo(() => employeeId ? { employeeId } : undefined, [employeeId])
  useEffect(() => {
    if (!groupId || !sessionId) return
    let polling = false
    const sync = () => {
      if (document.visibilityState === 'hidden') return
      void refreshEmployeeConversation()
    }
    const tick = () => {
      if (polling || document.visibilityState === 'hidden') return
      polling = true
      void refreshEmployeeConversation().finally(() => { polling = false })
    }
    const messages = setInterval(tick, 3000)
    window.addEventListener('focus', sync)
    return () => {
      clearInterval(messages)
      window.removeEventListener('focus', sync)
      // 退出员工查看或切换员工时释放前一位员工的内存图片附件，杜绝跨视图残留。
      if (employeeId && $employeeViewer.get().group?.employeeId !== employeeId) {
        imageCache.revokeEmployee(employeeId)
      }
    }
  }, [groupId, employeeId, sessionId])
  const renderedEntries = useMemo(
    () => transcriptBlocks(viewer.entries).map(({ entry }) => entry).filter(entry => entry.role !== 'thinking'),
    [viewer.entries]
  )
  if (!viewer.group || !viewer.session) return null
  const employee = viewer.group.employee
  return <ImageScopeContext.Provider value={imageScope}><section className="employee-viewer" aria-label={`${employee.display_name}的员工对话`}>
    <header className="employee-viewer-header">
      <button className="text-button" onClick={closeEmployeeConversation}><ArrowLeft size={15} />返回员工对话</button>
      <div className="employee-viewer-title"><span className="employee-viewer-avatar"><UserRound size={14} /></span><span><strong>{employee.display_name}</strong><small>{employee.username} · {viewer.session.title || '未命名对话'}</small></span></div>
      <span className="employee-readonly">只读 · 自动同步</span>
    </header>
    {viewer.loading && <div className="employee-viewer-loading" role="status"><LoaderCircle size={19} className="account-spin" />正在同步员工对话…</div>}
    {viewer.error && <p className="employee-viewer-error" role="alert">{publicText(viewer.error, '员工对话暂时无法读取。')}</p>}
    {!viewer.loading && !viewer.error && viewer.truncated && <p className="employee-viewer-notice" role="status">对话较长，这里显示最近 500 条消息。</p>}
    {!viewer.loading && !viewer.error && <div className="employee-viewer-transcript">
      {!viewer.entries.length && <p className="employee-viewer-empty">这段对话暂无可显示内容。</p>}
      {/* 与员工界面同一分组：同一轮的返修稿已按集号并回初稿位置，只读视图同样只显示一份正文。 */}
      {renderedEntries.map(entry => entry.role === 'assistant' ? <article key={entry.id} className="employee-viewer-assistant"><Markdown text={splitSuggestions(entry.text).text} /></article>
        : entry.role === 'user' ? <article key={entry.id} className="employee-viewer-user"><UserMessageContent entry={entry} /></article>
        : entry.role === 'activity' ? <div key={entry.id}><details className="employee-viewer-activity"><summary>创作步骤（{visibleActivities(entry.calls).length} 步）</summary>{visibleActivities(entry.calls).map(call => { const line = activityLine({ ...call, resultSummary: call.resultSummary && publicActivitySummary(call.resultSummary, call.state === 'error' ? '操作未完成，请稍后重试。' : '操作已返回') }); return <p key={call.id}>{line.lead}{line.object ? ` ${line.object}` : ''}{line.detail ? ` · ${line.detail}` : ''}</p> })}</details>{entry.calls.filter(call => call.image).map(call => <GeneratedImage key={call.id} path={call.image!} />)}</div>
        : entry.text ? <p key={entry.id} className="employee-viewer-notice">{entry.text}</p> : null)}
    </div>}
  </section></ImageScopeContext.Provider>
}
