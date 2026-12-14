import { Download, ImageIcon, LoaderCircle, RotateCw } from 'lucide-react'
import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState } from 'react'
import { isAbortError } from '../accounts/api'
import { gateway } from '../lib/gateway'
import { imageCache, useImageScope, useLazyVisible } from '../lib/image-cache'
import { workspace } from '../store/workspace'

export function GeneratedImage({ path }: { path: string }) {
  const storedSessionId = useStore(workspace.sessionStoredId)
  const scope = useImageScope()
  const figureRef = useRef<HTMLElement>(null)
  const visible = useLazyVisible(figureRef, `${storedSessionId}:${path}`)
  const profile = gateway.profile || 'default'
  const [url, setUrl] = useState(() => imageCache.get(profile, storedSessionId, path, scope?.employeeId) ?? '')
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const cached = attempt === 0 ? imageCache.get(profile, storedSessionId, path, scope?.employeeId) : null
    if (cached) {
      setUrl(cached)
      setError('')
      return
    }
    if (!visible) return
    let active = true
    const controller = new AbortController()
    setUrl(''); setError('')
    void gateway.file(path, storedSessionId, false, controller.signal).then(response => response.blob()).then(blob => {
      if (!active || controller.signal.aborted) return
      if (!/^image\/(png|jpeg|webp)/.test(blob.type)) throw new Error('图片文件暂时无法预览。')
      const cachedUrl = imageCache.set(profile, storedSessionId, path, blob, scope?.employeeId)
      setUrl(cachedUrl)
    }).catch(reason => {
      if (!active || controller.signal.aborted || isAbortError(reason)) return
      setError('图片加载失败，请重新打开这段对话。')
    })
    return () => { active = false; controller.abort() }
  }, [path, storedSessionId, profile, scope?.employeeId, visible, attempt])

  // 字节已下载但浏览器无法解码时清理该损坏缓存，并可只重试这一张图片。
  const handleImageError = () => {
    imageCache.invalidate(profile, storedSessionId, path, scope?.employeeId)
    setError('图片文件无法显示。')
  }

  const handleRetry = () => {
    imageCache.invalidate(profile, storedSessionId, path, scope?.employeeId)
    setAttempt(value => value + 1)
  }

  return <figure ref={figureRef} className="generated-image">
    {url && !error ? <a href={url} target="_blank" rel="noopener noreferrer" aria-label="查看生成图片"><img src={url} alt="生成的图片" loading="lazy" onError={handleImageError} /></a>
      : <div className="generated-image-loading">{error ? <ImageIcon size={20} /> : <LoaderCircle size={20} className="spin" />}{error || '正在载入图片…'}
        {error && <button type="button" className="text-button" onClick={handleRetry}><RotateCw size={14} />重试</button>}</div>}
    <figcaption><span>生成图片</span>{url && <a href={url} download={path.split('/').pop() || '生成图片.png'}><Download size={14} />下载图片</a>}</figcaption>
  </figure>
}
