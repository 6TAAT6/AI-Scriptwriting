import { ChevronDown, List, Search } from 'lucide-react'
import { marked, type Token, type Tokens } from 'marked'
import { memo, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { prepareDocument } from '../lib/document-layout'
import {
  cjkEmphasis,
  inlineTokensPlainText,
  MARKDOWN_LEXER_OPTIONS,
  renderBlockTokens,
  splitMarkdownBlocks
} from './MarkdownBody'
import './DocumentReader.css'

export interface DocumentChapter {
  id: string
  label: string
  level: number
}

interface ParsedDocumentChunk {
  index: number
  startHeadingIndex: number
  blocks: Token[][]
}

interface ParsedDocument {
  chapters: DocumentChapter[]
  chunks: ParsedDocumentChunk[]
}

/** 长稿件按块分组，每组默认 20 个 Markdown 块启用 content-visibility 降载布局成本。 */
const BLOCKS_PER_CHUNK = 20

function collectHeadingsFromTokens(
  tokens: Token[] | undefined,
  prefix: string,
  chapters: DocumentChapter[]
): void {
  if (!tokens?.length) return
  for (const token of tokens) {
    if (token.type === 'heading') {
      const heading = token as Tokens.Heading
      const id = `${prefix}-chapter-${chapters.length}`
      const label = inlineTokensPlainText(heading.tokens).replace(/\s+/g, ' ').trim() || '章节'
      chapters.push({ id, label, level: heading.depth })
      continue
    }
    if (token.type === 'blockquote') {
      collectHeadingsFromTokens((token as Tokens.Blockquote).tokens, prefix, chapters)
    } else if (token.type === 'list') {
      for (const item of (token as Tokens.List).items) {
        collectHeadingsFromTokens(item.tokens, prefix, chapters)
      }
    } else if ('tokens' in token && Array.isArray(token.tokens) && token.type !== 'paragraph' && token.type !== 'text') {
      collectHeadingsFromTokens(token.tokens as Token[], prefix, chapters)
    }
  }
}

/** 直接基于 marked.lexer AST 产出章节目录与分块 Token，彻底消除 MutationObserver 与全树 DOM 扫描。 */
export function parseDocumentAst(text: string, prefix: string): ParsedDocument {
  const formatted = prepareDocument(text)
  const rawBlocks = splitMarkdownBlocks(cjkEmphasis(formatted))
  const chapters: DocumentChapter[] = []
  const chunks: ParsedDocumentChunk[] = []
  let currentBlocks: Token[][] = []
  let chunkStartHeading = 0

  const flushChunk = () => {
    if (!currentBlocks.length) return
    chunks.push({
      index: chunks.length,
      startHeadingIndex: chunkStartHeading,
      blocks: currentBlocks
    })
    currentBlocks = []
  }

  for (const block of rawBlocks) {
    if (!currentBlocks.length) chunkStartHeading = chapters.length
    const tokens = marked.lexer(block, MARKDOWN_LEXER_OPTIONS)
    collectHeadingsFromTokens(tokens, prefix, chapters)
    currentBlocks.push(tokens)
    if (currentBlocks.length >= BLOCKS_PER_CHUNK) flushChunk()
  }
  flushChunk()
  return { chapters, chunks }
}

interface DocumentChunkProps {
  chunk: ParsedDocumentChunk
  prefix: string
  virtualized: boolean
  onHeadingElement: (id: string, element: HTMLHeadingElement | null) => void
}

const DocumentChunkView = memo(function DocumentChunkView({
  chunk,
  prefix,
  virtualized,
  onHeadingElement
}: DocumentChunkProps) {
  const nodes = useMemo(() => {
    let headingCursor = chunk.startHeadingIndex
    const nextHeadingId = () => `${prefix}-chapter-${headingCursor++}`
    return chunk.blocks.flatMap((tokens, blockIndex) =>
      renderBlockTokens(tokens, { chat: false, nextHeadingId, onHeadingElement }, `c${chunk.index}-b${blockIndex}`)
    )
  }, [chunk, prefix, onHeadingElement])

  return <div className={virtualized ? 'document-chunk is-virtualized' : 'document-chunk'}>{nodes}</div>
})

/** 文档正文所在的合法内层滚动容器选择器，严禁向外层 .studio-app 或视口冒泡滚动。 */
const DOCUMENT_SCROLL_CONTAINER_SELECTOR = '.document-preview, .transcript-scroll, .employee-viewer-transcript'
const DEFAULT_HEADING_SCROLL_OFFSET = 70

interface DocumentReaderProps { text: string }

export function DocumentReader({ text }: DocumentReaderProps) {
  const prefix = useId()
  const body = useRef<HTMLDivElement>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const targets = useRef(new Map<string, HTMLHeadingElement>())
  const [expanded, setExpanded] = useState(false)
  const [query, setQuery] = useState('')
  const [current, setCurrent] = useState('')

  const parsed = useMemo(() => parseDocumentAst(text, prefix), [text, prefix])
  const { chapters, chunks } = parsed

  const registerHeading = useCallback((id: string, element: HTMLHeadingElement | null) => {
    if (element) targets.current.set(id, element)
    else targets.current.delete(id)
  }, [])

  useEffect(() => {
    setQuery(''); setExpanded(false); setCurrent('')
  }, [text, prefix])

  useEffect(() => {
    if (!chapters.length || typeof IntersectionObserver === 'undefined') return
    const visible = new Map<string, number>()
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.set(entry.target.id, entry.boundingClientRect.top)
        else visible.delete(entry.target.id)
      }
      const first = [...visible].sort((a, b) => a[1] - b[1])[0]
      if (first) setCurrent(first[0])
    }, { root: body.current?.closest(DOCUMENT_SCROLL_CONTAINER_SELECTOR), rootMargin: '-48px 0px -60% 0px' })
    for (const chapter of chapters) {
      const target = targets.current.get(chapter.id)
      if (target) observer.observe(target)
    }
    return () => observer.disconnect()
  }, [chapters])

  function jump(id: string) {
    const target = targets.current.get(id) ?? (document.getElementById(id) as HTMLHeadingElement | null)
    if (!target) return
    setCurrent(id); setExpanded(false)
    // 仅改写最近内层阅读滚动容器的 scrollTop，绝不向外层工作区冒泡滚动。
    const container = body.current?.closest<HTMLElement>(DOCUMENT_SCROLL_CONTAINER_SELECTOR)
    if (container) {
      const parsedMargin = Number.parseFloat(getComputedStyle(target).scrollMarginTop)
      const offset = Number.isFinite(parsedMargin) && parsedMargin > 0 ? parsedMargin : DEFAULT_HEADING_SCROLL_OFFSET
      const nextTop = Math.max(0, container.scrollTop + target.getBoundingClientRect().top - container.getBoundingClientRect().top - offset)
      container.scrollTop = nextTop
    }
    target.focus({ preventScroll: true })
  }

  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean)
  const filtered = chapters.filter(chapter => terms.every(term => chapter.label.toLocaleLowerCase().replace(/\s+/g, '').includes(term)))
  const baseLevel = chapters.reduce((level, chapter) => Math.min(level, chapter.level), 6)
  return <div className="document-reader">
    {chapters.length > 0 && <div className="document-toc">
      <button ref={toggle} type="button" className="document-toc-toggle" aria-expanded={expanded} aria-controls={`${prefix}-toc`} onClick={() => setExpanded(value => !value)}>
        <List size={15} /><strong>章节目录 · {chapters.length}</strong><span>{chapters.find(chapter => chapter.id === current)?.label || '快速跳转'}</span><ChevronDown size={14} />
      </button>
      <div id={`${prefix}-toc`} className="document-toc-menu" hidden={!expanded} onKeyDown={event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setExpanded(false); toggle.current?.focus() } }}>
        <label className="document-toc-search"><Search size={14} /><input type="search" aria-label="搜索章节" placeholder="搜索集数或章节标题" value={query} onChange={event => setQuery(event.target.value)} /></label>
        <nav aria-label="章节目录">{filtered.map(chapter => <button type="button" key={chapter.id} className="document-toc-item" style={{ paddingLeft: 12 + Math.min(3, chapter.level - baseLevel) * 14 }} aria-current={current === chapter.id ? 'location' : undefined} onClick={() => jump(chapter.id)}>{chapter.label}</button>)}</nav>
        {!filtered.length && <p className="document-toc-empty">没有匹配的章节</p>}
      </div>
    </div>}
    <div ref={body} className="document-reader-body">
      <div className="markdown">
        {chunks.map(chunk => (
          <DocumentChunkView
            key={chunk.index}
            chunk={chunk}
            prefix={prefix}
            virtualized={chunks.length > 1 && chunk.index > 0}
            onHeadingElement={registerHeading}
          />
        ))}
      </div>
    </div>
  </div>
}
