import { Children, Fragment, memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useStore } from '@nanostores/react'
import { marked, type Token, type Tokens } from 'marked'
import { isAbortError } from '../accounts/api'
import { gateway } from '../lib/gateway'
import { imageCache, useImageScope, useLazyVisible } from '../lib/image-cache'
import { workspace } from '../store/workspace'
import { ImageIcon, LoaderCircle } from 'lucide-react'
import { FileDownloadLink } from './FileDownloadLink'
import { isSupportedFile } from '../../shared/attachments.mjs'
import { emphasizeEpisodeHeadings } from '../lib/episode-headings'

function downloadPath(href: string): string | null {
  let path: string
  try { path = decodeURIComponent(href) } catch { return null }
  return /^\/assets-data\/[A-Za-z0-9_-]{32}\/[^/\\\x00-\x1f\x7f]+$/i.test(path) && isSupportedFile(path) ? path : null
}

function imagePath(href: string): string | null {
  let path: string
  try { path = decodeURIComponent(href) } catch { return null }
  return /^\/assets-data\/[A-Za-z0-9_-]{32}\/[^/\\\x00-\x1f\x7f]+\.(?:png|jpe?g|webp)$/i.test(path) ? path : null
}

function InlineImage({ path, alt }: { path: string; alt: string }) {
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

  if (error) return <span ref={rootRef} className="document-reference"><ImageIcon size={14} />{alt || '图片加载失败'}</span>
  return url
    ? <figure className="markdown-image"><img src={url} alt={alt || '生成图片'} loading="lazy" onError={() => { imageCache.invalidate(profile, storedSessionId, path, scope?.employeeId); setError(true) }} /></figure>
    : <span ref={rootRef} className="document-reference"><LoaderCircle size={14} className="spin" />正在载入图片…</span>
}

// 列表项保留 pre-wrap（正文里的换行要原样显示），但解析器会在项内文字与嵌套列表、段落之间插入只含换行的文本节点，
// 在 pre-wrap 下它们显示成整行空白（员工看到的“列表空白很多”）。去掉这些空白节点，并去掉文字两端紧挨块元素的换行。
function listItemChildren(children: ReactNode): ReactNode[] {
  return Children.toArray(children).flatMap(child => {
    if (typeof child !== 'string') return [child]
    const text = child.replace(/^\n+|\n+$/g, '')
    return text.trim() ? [text] : []
  })
}

// “**“战利品献礼”**”这类粗体紧贴中文引号或括号时，按 CommonMark 规则不算粗体，界面会露出星号。
// 把成对的中文标点移到粗体标记外面（“**战利品献礼**”），文字与原意不变。
// CommonMark 里“**”紧贴中文标点时常不能成对生效（“**承接与取舍：**保留”“文字**「标题」**”）。逐行把“**”两两配对，
// 把贴在内侧、阻止生效的标点移到加粗外面；配对后才处理，不会误连相邻两段加粗。代码块与含行内代码的行不改。
const EMPHASIS_LEAD = /^[“‘「『《（(【]+/
const EMPHASIS_TRAIL = /[”’」』》）)】，。：；！？、,.:;!?…]+$/

function emphasisLine(line: string): string {
  if (line.includes('`')) return line
  const parts = line.split('**')
  for (let index = 1; index + 1 < parts.length; index += 2) {
    let inner = parts[index]
    const lead = inner.match(EMPHASIS_LEAD)?.[0] ?? ''
    if (lead && lead.length < inner.length) { parts[index - 1] += lead; inner = inner.slice(lead.length) }
    const trail = inner.match(EMPHASIS_TRAIL)?.[0] ?? ''
    if (trail && trail.length < inner.length) { parts[index + 1] = trail + parts[index + 1]; inner = inner.slice(0, -trail.length) }
    parts[index] = inner
  }
  return parts.join('**')
}

export function cjkEmphasis(text: string): string {
  let fenced = false
  return text.split('\n').map(line => {
    if (/^\s*(```|~~~)/.test(line)) { fenced = !fenced; return line }
    return fenced ? line : emphasisLine(line)
  }).join('\n')
}

// ----- 对话里的剧本稿页排版（只改显示）-----
function plainText(children: ReactNode): string {
  return Children.toArray(children).map(child => typeof child === 'string' || typeof child === 'number' ? String(child) : '').join('')
}

const SCENE = /^(\d{1,3}\s*[-—]\s*\d{1,3})\s*场?[\s.．、]*(.*)$/
const SCENE_TAG = /^(?:[日夜晨昏午]|清晨|黄昏|傍晚|凌晨|深夜|雨夜|白天|夜晚|内|外|内外|内\/外|外\/内)$/

/** 场次标题：场次号悬在页边，地点在前，日夜、内外作为小标记。 */
function SceneHeading({ children }: { children: ReactNode }) {
  const text = plainText(children).trim()
  const match = text.match(SCENE)
  if (!match) return <h4>{children}</h4>
  const tokens = match[2].split(/\s+/).filter(Boolean)
  const tags: string[] = []
  while (tokens.length > 1 && SCENE_TAG.test(tokens[tokens.length - 1])) tags.unshift(tokens.pop()!)
  return <h4 className="scene-slug"><span className="scene-no">{match[1].replace(/\s+/g, '')}</span><span className="scene-place">{tokens.join(' ')}</span>{tags.map((tag, index) => <span key={index} className="scene-tag">{tag}</span>)}</h4>
}

function EpisodeHeading({ children }: { children: ReactNode }) {
  const text = plainText(children).trim()
  const match = text.match(/^(.*?)\s*⟨(\d+)⟩$/)
  if (!match) return <h3>{children}</h3>
  return <h3 className="episode-heading"><span>{match[1]}</span><span className="episode-count" title="本集汉字数（不含集标题）">{match[2]} 汉字</span></h3>
}

const SPEAKER = /^([^\s：:△▲【「“]{1,12})([：:])/
const CUE = /^\s*([（(][^）)]{0,20}[）)])/

/** 剧本行：△动作、“人物：”、“角色：（情绪）台词”分别排版，其余段落照常。 */
function ScriptParagraph({ children }: { children: ReactNode }) {
  const parts = Children.toArray(children)
  const first = parts[0]
  if (typeof first !== 'string') return <p style={{ whiteSpace: 'pre-wrap' }}>{children}</p>
  if (/^[△▲]/.test(first)) return <p className="script-act" style={{ whiteSpace: 'pre-wrap' }}>{children}</p>
  const speaker = first.match(SPEAKER)
  if (!speaker) return <p style={{ whiteSpace: 'pre-wrap' }}>{children}</p>
  if (speaker[1] === '人物' || speaker[1] === '出场人物') return <p className="script-cast" style={{ whiteSpace: 'pre-wrap' }}>{children}</p>
  let rest = first.slice(speaker[0].length)
  const cue = rest.match(CUE)
  if (cue) rest = rest.slice(cue[0].length)
  return <p className="script-line" style={{ whiteSpace: 'pre-wrap' }}><span className="speaker">{speaker[1]}{speaker[2]}</span>{cue && <span className="cue">{cue[1]}</span>}{rest}{parts.slice(1)}</p>
}

function PlainParagraph({ children }: { children?: ReactNode }) {
  return <p style={{ whiteSpace: 'pre-wrap' }}>{children}</p>
}

interface RenderContext {
  chat: boolean
  onReadFile?: (file: { path: string; name: string }) => void
  /** 文档阅读模式按序为标题分配稳定 ID，并支持回调注册 DOM 引用供目录跳转与滚动高亮。 */
  nextHeadingId?: () => string
  onHeadingElement?: (id: string, element: HTMLHeadingElement | null) => void
}

export const MARKDOWN_LEXER_OPTIONS = { gfm: true, breaks: false } as const
const LEXER_OPTIONS = MARKDOWN_LEXER_OPTIONS
const RAW_OPEN_TAG = /^<\s*(script|style|iframe|object|embed)\b/i
const RAW_CLOSE_TAG = /^<\s*\/\s*(script|style|iframe|object|embed)\s*>/i
// 仅匹配标准 Markdown 引用式链接目标，避免中文剧本“[旁白]: …”“[注]: …”误触发全篇单块退化。
const REF_DEF_PATTERN = /^[ \t]{0,3}\[[^\]]+\]:[ \t]*(?:<[^>\r\n]+>|(?:https?:\/\/|mailto:|\/|\.{1,2}\/|#)\S+)/m
const LIST_ITEM_START = /^\s*(?:[-*+]|\d+[.)])\s+/
const QUOTE_LINE = /^\s*>/
const INDENTED_CONTINUATION = /^(?: {2,}|\t)/

/** 合并相邻字符串子节点，确保 ScriptParagraph 能拿到完整前缀文本。 */
function coalesceInlineNodes(nodes: ReactNode[]): ReactNode[] {
  const merged: ReactNode[] = []
  for (const node of nodes) {
    if (node === null || node === undefined || node === false) continue
    if (typeof node === 'string' && typeof merged[merged.length - 1] === 'string') {
      merged[merged.length - 1] = `${merged[merged.length - 1] as string}${node}`
    } else {
      merged.push(node)
    }
  }
  return merged
}

/** 渲染行内 Token；所有原始 HTML 均直接跳过，严防 XSS 注入。 */
function renderInlineTokens(tokens: Token[] | undefined, ctx: RenderContext, keyPrefix: string): ReactNode[] {
  if (!tokens?.length) return []
  const output: ReactNode[] = []
  let skippingRawTag = false
  for (let index = 0; index < tokens.length; index++) {
    const token = tokens[index]
    const key = `${keyPrefix}-${index}`
    if (token.type === 'html') {
      const raw = token.raw ?? ''
      if (RAW_OPEN_TAG.test(raw) && !raw.includes('</')) skippingRawTag = true
      else if (RAW_CLOSE_TAG.test(raw)) skippingRawTag = false
      // 严禁输出任何原始 HTML 标签（等价于 skipHtml）。
      continue
    }
    if (skippingRawTag) continue
    switch (token.type) {
      case 'text': {
        const textToken = token as Tokens.Text
        if (textToken.tokens?.length) output.push(...renderInlineTokens(textToken.tokens, ctx, key))
        else output.push(textToken.text)
        break
      }
      case 'escape':
        output.push((token as Tokens.Escape).text)
        break
      case 'strong':
        output.push(<strong key={key}>{renderInlineTokens((token as Tokens.Strong).tokens, ctx, key)}</strong>)
        break
      case 'em':
        output.push(<em key={key}>{renderInlineTokens((token as Tokens.Em).tokens, ctx, key)}</em>)
        break
      case 'del':
        output.push(<del key={key}>{renderInlineTokens((token as Tokens.Del).tokens, ctx, key)}</del>)
        break
      case 'codespan':
        output.push(<code key={key}>{(token as Tokens.Codespan).text}</code>)
        break
      case 'br':
        output.push(<br key={key} />)
        break
      case 'link': {
        const link = token as Tokens.Link
        const rawChildren = link.tokens?.length ? renderInlineTokens(link.tokens, ctx, key) : [link.text]
        // 单段纯文本子节点解包为 string，保持 FileDownloadLink 对链接标题文本的识别与 aria-label 一致。
        const children: ReactNode = rawChildren.length === 1 && typeof rawChildren[0] === 'string' ? rawChildren[0] : rawChildren
        const path = link.href ? downloadPath(link.href) : null
        if (path) {
          output.push(<FileDownloadLink key={key} path={path} onRead={ctx.onReadFile}>{children}</FileDownloadLink>)
        } else if (link.href && /^https?:\/\//i.test(link.href)) {
          output.push(<a key={key} href={link.href} target="_blank" rel="noopener noreferrer">{children}</a>)
        } else {
          output.push(<span key={key} className="document-reference">{children}</span>)
        }
        break
      }
      case 'image': {
        const image = token as Tokens.Image
        const path = typeof image.href === 'string' ? imagePath(image.href) : null
        output.push(path
          ? <InlineImage key={key} path={path} alt={image.text || '参考图片'} />
          : <span key={key} className="document-reference">{image.text || '参考图片'}</span>)
        break
      }
      default:
        if ('tokens' in token && Array.isArray(token.tokens)) {
          output.push(...renderInlineTokens(token.tokens as Token[], ctx, key))
        } else if ('text' in token && typeof token.text === 'string') {
          output.push(token.text)
        }
    }
  }
  return coalesceInlineNodes(output)
}

/** 渲染列表项内部节点，保持嵌套列表与松散列表紧凑无空白文本行。 */
function renderListItemTokens(tokens: Token[] | undefined, ctx: RenderContext, keyPrefix: string): ReactNode[] {
  if (!tokens?.length) return []
  const rawChildren: ReactNode[] = []
  for (let index = 0; index < tokens.length; index++) {
    const token = tokens[index]
    const key = `${keyPrefix}-${index}`
    if (token.type === 'text') {
      const textToken = token as Tokens.Text
      rawChildren.push(...(textToken.tokens?.length ? renderInlineTokens(textToken.tokens, ctx, key) : [textToken.text]))
    } else if (token.type === 'paragraph') {
      rawChildren.push(<p key={key} style={{ whiteSpace: 'pre-wrap' }}>{renderInlineTokens((token as Tokens.Paragraph).tokens, ctx, key)}</p>)
    } else {
      const rendered = renderBlockToken(token, ctx, key)
      if (rendered !== null) rawChildren.push(rendered)
    }
  }
  return listItemChildren(rawChildren)
}

/** 渲染单个块级 Token；严格跳过原始 HTML 块。 */
function renderBlockToken(token: Token, ctx: RenderContext, key: string): ReactNode {
  switch (token.type) {
    case 'space':
    case 'def':
    case 'html':
      return null
    case 'heading': {
      const heading = token as Tokens.Heading
      const children = renderInlineTokens(heading.tokens, ctx, key)
      const headingId = ctx.nextHeadingId?.()
      const headingProps = headingId
        ? {
            id: headingId,
            tabIndex: -1,
            ref: ctx.onHeadingElement
              ? (element: HTMLHeadingElement | null) => ctx.onHeadingElement!(headingId, element)
              : undefined
          }
        : undefined
      switch (heading.depth) {
        case 1: return <h1 key={key} {...headingProps}>{children}</h1>
        case 2: return <h2 key={key} {...headingProps}>{children}</h2>
        case 3: return ctx.chat ? <EpisodeHeading key={key}>{children}</EpisodeHeading> : <h3 key={key} {...headingProps}>{children}</h3>
        case 4: return ctx.chat ? <SceneHeading key={key}>{children}</SceneHeading> : <h4 key={key} {...headingProps}>{children}</h4>
        case 5: return <h5 key={key} {...headingProps}>{children}</h5>
        default: return <h6 key={key} {...headingProps}>{children}</h6>
      }
    }
    case 'paragraph': {
      const paragraph = token as Tokens.Paragraph
      // 独占一段的合法生成图片直接输出块级 <figure>，避免 <p> 内嵌套 <figure> 的非法 HTML 结构。
      if (paragraph.tokens?.length === 1 && paragraph.tokens[0].type === 'image') {
        const image = paragraph.tokens[0] as Tokens.Image
        const path = typeof image.href === 'string' ? imagePath(image.href) : null
        if (path) return <InlineImage key={key} path={path} alt={image.text || '参考图片'} />
      }
      const children = renderInlineTokens(paragraph.tokens, ctx, key)
      if (!children.length) return null
      return ctx.chat ? <ScriptParagraph key={key}>{children}</ScriptParagraph> : <PlainParagraph key={key}>{children}</PlainParagraph>
    }
    case 'text': {
      const textToken = token as Tokens.Text
      const children = textToken.tokens?.length ? renderInlineTokens(textToken.tokens, ctx, key) : [textToken.text]
      if (!children.length) return null
      return ctx.chat ? <ScriptParagraph key={key}>{children}</ScriptParagraph> : <PlainParagraph key={key}>{children}</PlainParagraph>
    }
    case 'code': {
      const code = token as Tokens.Code
      const lang = code.lang?.trim().split(/\s+/)[0]
      return <pre key={key}><code className={lang ? `language-${lang}` : undefined}>{code.text}</code></pre>
    }
    case 'blockquote': {
      const quote = token as Tokens.Blockquote
      const children = renderBlockTokens(quote.tokens, ctx, key)
      return children.length ? <blockquote key={key}>{children}</blockquote> : null
    }
    case 'list': {
      const list = token as Tokens.List
      const items = list.items.map((item, idx) => {
        const itemKey = `${key}-li-${idx}`
        const content = renderListItemTokens(item.tokens, ctx, itemKey)
        return <li key={itemKey} style={{ whiteSpace: 'pre-wrap' }}>
          {item.task && <input type="checkbox" disabled checked={Boolean(item.checked)} readOnly />}
          {content}
        </li>
      })
      if (list.ordered) {
        const start = typeof list.start === 'number' && list.start !== 1 ? list.start : undefined
        return <ol key={key} start={start}>{items}</ol>
      }
      return <ul key={key}>{items}</ul>
    }
    case 'table': {
      const table = token as Tokens.Table
      return <table key={key}>
        <thead>
          <tr>
            {table.header.map((cell, idx) => (
              <th key={`${key}-h-${idx}`} style={cell.align ? { textAlign: cell.align } : undefined}>
                {renderInlineTokens(cell.tokens, ctx, `${key}-h-${idx}`)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {table.rows.map((row, rowIdx) => (
            <tr key={`${key}-r-${rowIdx}`}>
              {row.map((cell, cellIdx) => (
                <td key={`${key}-r-${rowIdx}-c-${cellIdx}`} style={cell.align ? { textAlign: cell.align } : undefined}>
                  {renderInlineTokens(cell.tokens, ctx, `${key}-r-${rowIdx}-c-${cellIdx}`)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    }
    case 'hr':
      return <hr key={key} />
    default:
      if ('tokens' in token && Array.isArray(token.tokens)) {
        return <Fragment key={key}>{renderBlockTokens(token.tokens as Token[], ctx, key)}</Fragment>
      }
      return null
  }
}

export function renderBlockTokens(tokens: Token[] | undefined, ctx: RenderContext, keyPrefix: string): ReactNode[] {
  if (!tokens?.length) return []
  const output: ReactNode[] = []
  for (let index = 0; index < tokens.length; index++) {
    const rendered = renderBlockToken(tokens[index], ctx, `${keyPrefix}-${index}`)
    if (rendered !== null) output.push(rendered)
  }
  return output
}

/** 从行内 Token 提取纯文本（忽略原始 HTML），用于由 marked.lexer AST 直接生成文档章节目录。 */
export function inlineTokensPlainText(tokens: Token[] | undefined): string {
  if (!tokens?.length) return ''
  let text = ''
  let skippingRawTag = false
  for (const token of tokens) {
    if (token.type === 'html') {
      const raw = token.raw ?? ''
      if (RAW_OPEN_TAG.test(raw) && !raw.includes('</')) skippingRawTag = true
      else if (RAW_CLOSE_TAG.test(raw)) skippingRawTag = false
      continue
    }
    if (skippingRawTag) continue
    if ('tokens' in token && Array.isArray(token.tokens) && token.tokens.length) {
      text += inlineTokensPlainText(token.tokens as Token[])
    } else if ('text' in token && typeof token.text === 'string') {
      text += token.text
    }
  }
  return text
}

/**
 * 将长 Markdown 文本按顶层空行切分为可独立冻结的段落块。
 * 围栏代码块内部、连续松散列表项、缩进续行与连续引用不强行拆开，保证编号与块语义完整。
 */
export function splitMarkdownBlocks(text: string): string[] {
  if (!text) return []
  if (REF_DEF_PATTERN.test(text)) return [text]
  const normalized = text.replace(/\r\n?/g, '\n')
  const lines = normalized.split('\n')
  const blocks: string[] = []
  let current: string[] = []
  let fenceMarker = ''
  let pendingBlanks: string[] = []
  let inList = false
  let inQuote = false

  const flush = () => {
    if (!current.length) return
    blocks.push(current.join('\n'))
    current = []
    inList = false
    inQuote = false
  }

  for (let index = 0; index < lines.length; index++) {
    const line = lines[index]
    const trimmed = line.trim()
    const fenceMatch = line.match(/^\s*(`{3,}|~{3,})/)
    if (fenceMatch) {
      if (!fenceMarker) fenceMarker = fenceMatch[1][0].repeat(fenceMatch[1].length)
      else if (trimmed.startsWith(fenceMarker[0].repeat(fenceMarker.length)) && trimmed.replace(new RegExp(`^${fenceMarker[0]}+`), '').trim() === '') fenceMarker = ''
    }

    if (fenceMarker) {
      if (pendingBlanks.length) { current.push(...pendingBlanks); pendingBlanks = [] }
      current.push(line)
      continue
    }

    if (!trimmed) {
      if (current.length) pendingBlanks.push(line)
      continue
    }

    if (pendingBlanks.length) {
      const continueList = inList && (LIST_ITEM_START.test(line) || INDENTED_CONTINUATION.test(line))
      const continueQuote = inQuote && QUOTE_LINE.test(line)
      if (continueList || continueQuote) {
        current.push(...pendingBlanks, line)
        pendingBlanks = []
        continue
      }
      flush()
      pendingBlanks = []
    }

    if (!current.length) {
      inList = LIST_ITEM_START.test(line)
      inQuote = QUOTE_LINE.test(line)
    } else if (LIST_ITEM_START.test(line)) {
      inList = true
    } else if (QUOTE_LINE.test(line)) {
      inQuote = true
    }
    current.push(line)
  }

  flush()
  return blocks
}

interface MarkdownBlockProps {
  source: string
  chat: boolean
  streaming: boolean
  prepared: boolean
  onReadFile?: (file: { path: string; name: string }) => void
}

/** 单个已闭合块级段落按原始文本与显示模式记忆化，流式增量仅重解析最后一个活跃段落。 */
const MarkdownBlock = memo(function MarkdownBlock({ source, chat, streaming, prepared, onReadFile }: MarkdownBlockProps) {
  const nodes = useMemo(() => {
    const markdown = prepared ? source : cjkEmphasis(emphasizeEpisodeHeadings(source, chat, streaming))
    const tokens = marked.lexer(markdown, LEXER_OPTIONS)
    return renderBlockTokens(tokens, { chat, onReadFile }, 'b')
  }, [source, chat, streaming, prepared, onReadFile])
  return <>{nodes}</>
})

// 用户和模型文本都作为 Markdown 数据解析，不接收原始 HTML。
const MarkdownBody = memo(function MarkdownBody({ text, streaming, onReadFile, chat = false }: { text: string; streaming: boolean; onReadFile?: (file: { path: string; name: string }) => void; chat?: boolean }) {
  // 保持阅读回调引用稳定，避免正文增长期间已冻结块中的文件按钮和图片节点重挂载。
  const onReadFileRef = useRef(onReadFile)
  onReadFileRef.current = onReadFile
  const handleReadFile = useCallback((file: { path: string; name: string }) => onReadFileRef.current?.(file), [])
  const readFileHandler = onReadFile ? handleReadFile : undefined

  // 流式阶段先按原始块切分，仅最后一个活跃段落随 delta 变化并触发单块解析；
  // 完成后（非流式）一次性补充完整集标题字数，再切分渲染。
  const blocks = useMemo(() => {
    if (streaming) return splitMarkdownBlocks(text)
    return splitMarkdownBlocks(cjkEmphasis(emphasizeEpisodeHeadings(text, chat, false)))
  }, [text, chat, streaming])

  return <div className="markdown">
    {blocks.map((block, index) => (
      <MarkdownBlock
        key={index}
        source={block}
        chat={chat}
        streaming={streaming}
        prepared={!streaming}
        onReadFile={readFileHandler}
      />
    ))}
  </div>
})

export default MarkdownBody
