import { useStore } from '@nanostores/react'
import { ImageIcon, LoaderCircle } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { isAbortError } from '../accounts/api'
import { gateway } from '../lib/gateway'
import { imageCache, useImageScope, useLazyVisible } from '../lib/image-cache'
import { workspace } from '../store/workspace'
import './SourceImage.css'

interface SourceImageProps { path: string; name: string; compact?: boolean }

export function SourceImage({ path, name, compact = false }: SourceImageProps) {
  const storedSessionId = useStore(workspace.sessionStoredId)
  const scope = useImageScope()
  const rootRef = useRef<HTMLSpanElement>(null)
  const visible = useLazyVisible(rootRef, `${storedSessionId}:${path}`)
  const profile = gateway.profile || 'default'
  const [url, setUrl] = useState(() => imageCache.get(profile, storedSessionId, path, scope?.employeeId) ?? '')
  const [error, setError] = useState(false)

  useEffect(() => {
    const cached = imageCache.get(profile, storedSessionId, path, scope?.employeeId)
    if (cached) {
      setUrl(cached)
      setError(false)
      return
    }
    if (!visible) return
    let active = true
    const controller = new AbortController()
    setUrl(''); setError(false)
    void gateway.file(path, storedSessionId, false, controller.signal).then(response => response.blob()).then(blob => {
      if (!active || controller.signal.aborted) return
      if (!/^image\/(png|jpeg|webp)$/.test(blob.type)) throw new Error('图片格式无法预览')
      const cachedUrl = imageCache.set(profile, storedSessionId, path, blob, scope?.employeeId)
      setUrl(cachedUrl)
    }).catch(reason => {
      if (!active || controller.signal.aborted || isAbortError(reason)) return
      setError(true)
    })
    return () => { active = false; controller.abort() }
  }, [path, storedSessionId, profile, scope?.employeeId, visible])

  const handleError = () => {
    imageCache.invalidate(profile, storedSessionId, path, scope?.employeeId)
    setError(true)
  }

  return <span ref={rootRef} className={`source-image ${compact ? 'is-compact' : ''}`}>
    {url && !error ? <a href={url} target="_blank" rel="noopener noreferrer" aria-label={`查看图片 ${name}`}><img src={url} alt={name} loading="lazy" onError={handleError} /></a> :
      <span role="status" title={error ? '图片预览失败，请重新添加。' : '正在载入图片'}>{error ? <ImageIcon size={18} /> : <LoaderCircle size={18} className="spin" />}{!compact && (error ? '图片预览失败，请重新添加。' : '正在载入图片…')}</span>}
  </span>
}
