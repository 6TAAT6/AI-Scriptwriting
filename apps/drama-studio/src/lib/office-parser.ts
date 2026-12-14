import { unzipSync } from 'fflate'
import { getAttribute, getAttributeNS, getElementsByTagNameNS, getTextContent, parseStrictXml, type XmlElement } from './office-xml'

const W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
const S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
const STRICT_S = 'http://purl.oclc.org/ooxml/spreadsheetml/main'
const R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
const STRICT_R = 'http://purl.oclc.org/ooxml/officeDocument/relationships'
const P = 'http://schemas.openxmlformats.org/package/2006/relationships'
export const OFFICE_MAX_BYTES = 20 * 1024 * 1024

/** 纯函数解析已鉴权下载的 Office 正文 XML；无 DOMParser 依赖，可在 Web Worker 与主线程一致执行。 */
export function parseOfficeBytes(data: Uint8Array, extension: 'docx' | 'xlsx'): string {
  if (data.length > OFFICE_MAX_BYTES) throw new Error('文档过大，请下载查看。')
  let unpacked = 0, count = 0
  const names = new Set<string>()
  const files = unzipSync(data, {
    filter: file => {
      unpacked += file.originalSize
      if (unpacked > 60 * 1024 * 1024 || ++count > 10000) throw new Error('解压后的文档过大，请下载查看。')
      if (names.has(file.name) || file.name.startsWith('/') || file.name.includes('\\') || file.name.split('/').includes('..')) {
        throw new Error('文档包含无效的文件路径。')
      }
      names.add(file.name)
      return /\.(xml|rels)$/.test(file.name)
    }
  })

  const xml = (name: string): XmlElement => {
    if (!files[name]) throw new Error('文档缺少必要内容。')
    const text = new TextDecoder('utf-8', { fatal: true }).decode(files[name])
    return parseStrictXml(text)
  }

  let text: string
  if (extension === 'docx') {
    const doc = xml('word/document.xml')
    const body = getElementsByTagNameNS(doc, W, 'body')[0]
    if (!body) throw new Error('文档缺少剧本正文。')
    text = getElementsByTagNameNS(body, W, 'p').map(paragraph => getElementsByTagNameNS(paragraph, W, '*').map(node => {
      if (node.localName === 't') return getTextContent(node)
      if (node.localName === 'tab') return '\t'
      return ['br', 'cr'].includes(node.localName) ? '\n' : ''
    }).join('')).join('\n\n')
  } else {
    const workbook = xml('xl/workbook.xml')
    const namespace = workbook.ns
    if (namespace !== S && namespace !== STRICT_S) throw new Error('工作簿 XML 格式无法识别。')
    const spreadsheetElements = (node: XmlElement, tag: string) => getElementsByTagNameNS(node, namespace, tag)
    const relations = new Map(getElementsByTagNameNS(xml('xl/_rels/workbook.xml.rels'), P, 'Relationship').map(node => [getAttribute(node, 'Id'), node]))
    const shared = files['xl/sharedStrings.xml']
      ? spreadsheetElements(xml('xl/sharedStrings.xml'), 'si').map(node => spreadsheetElements(node, 't').map(part => getTextContent(part)).join(''))
      : []
    text = spreadsheetElements(workbook, 'sheet').filter(sheet => {
      const state = getAttribute(sheet, 'state')
      return !state || state === 'visible'
    }).map(sheet => {
      const relation = relations.get(getAttributeNS(sheet, namespace === S ? R : STRICT_R, 'id'))
      const target = (relation && getAttribute(relation, 'Target')) || ''
      if (!target || (relation && getAttribute(relation, 'TargetMode') === 'External') || target.includes('\\') || target.split('/').includes('..')) {
        throw new Error('工作表关系无效。')
      }
      const member = target.startsWith('/') ? target.slice(1) : `xl/${target}`
      if (!member.startsWith('xl/')) throw new Error('工作表关系超出文档范围。')
      const labels = new Map<string, string>()
      const rows = spreadsheetElements(xml(member), 'row').map((row, index) => {
        const cells = spreadsheetElements(row, 'c').map((cell, position) => {
          const column = getAttribute(cell, 'r')?.match(/^[A-Z]+/)?.[0] || String(position + 1)
          const kind = getAttribute(cell, 't')
          const cached = spreadsheetElements(cell, 'v')[0]
          const formula = spreadsheetElements(cell, 'f')[0]
          let value = cached ? getTextContent(cached) : ''
          if (formula && (!cached || (!value && kind !== 'str'))) {
            const formulaText = getTextContent(formula)
            value = `[公式未计算${formulaText ? `：=${formulaText}` : ''}]`
          } else if (kind === 'inlineStr') {
            value = spreadsheetElements(cell, 't').map(node => getTextContent(node)).join('')
          } else if (kind === 's') {
            if (!/^\d+$/.test(value) || shared[Number(value)] === undefined) throw new Error('工作表文字索引无效。')
            value = shared[Number(value)]
          }
          if (index === 0 && value && value.length <= 40 && !value.includes('\n')) labels.set(column, value)
          return value ? `${index > 0 ? labels.get(column) || `${column}列` : `${column}列`}：${value}` : ''
        }).filter(Boolean)
        return cells.length ? `### 第${getAttribute(row, 'r') || index + 1}行\n\n${cells.join('\n\n')}` : ''
      }).filter(Boolean)
      return `## ${getAttribute(sheet, 'name') || '工作表'}\n\n${rows.join('\n\n')}`
    }).join('\n\n')
  }
  if (!text.trim()) throw new Error('文档没有可读取的正文。')
  if (text.length > 1500000) throw new Error('正文过长，请下载查看全文。')
  return text.replace(/\r\n?/g, '\n')
}
