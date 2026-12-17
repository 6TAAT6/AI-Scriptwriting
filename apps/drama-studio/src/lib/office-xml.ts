/**
 * 轻量纯 JS 严格命名空间 XML 解析器（零依赖、不依赖 DOMParser，可直接运行在浏览器 Web Worker 与主线程）。
 * - 显式拒绝 DOCTYPE / ENTITY 声明，防御 XXE 与实体展开攻击；
 * - 校验标签成对闭合与标准实体语法，畸形 XML 立即抛出可读异常。
 */

export interface XmlAttribute {
  name: string
  localName: string
  ns: string
  value: string
}

export interface XmlElement {
  rawName: string
  localName: string
  ns: string
  attrs: XmlAttribute[]
  children: Array<XmlElement | string>
}

const PREDEFINED_ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'"
}

function decodeXmlEntities(input: string): string {
  if (!input.includes('&')) return input
  return input.replace(/&([^;&\s]+);|&/g, (match, body: string | undefined) => {
    if (!body) throw new Error('文档 XML 无法解析。')
    if (body in PREDEFINED_ENTITIES) return PREDEFINED_ENTITIES[body]
    if (body.startsWith('#x') || body.startsWith('#X')) {
      const hex = body.slice(2)
      if (!/^[0-9a-fA-F]+$/.test(hex)) throw new Error('文档 XML 无法解析。')
      const code = Number.parseInt(hex, 16)
      if (!Number.isFinite(code) || code < 0 || code > 0x10ffff) throw new Error('文档 XML 无法解析。')
      return String.fromCodePoint(code)
    }
    if (body.startsWith('#')) {
      const dec = body.slice(1)
      if (!/^\d+$/.test(dec)) throw new Error('文档 XML 无法解析。')
      const code = Number.parseInt(dec, 10)
      if (!Number.isFinite(code) || code < 0 || code > 0x10ffff) throw new Error('文档 XML 无法解析。')
      return String.fromCodePoint(code)
    }
    throw new Error('文档 XML 无法解析。')
  })
}

function splitQualifiedName(rawName: string): { prefix: string; localName: string } {
  const colon = rawName.indexOf(':')
  if (colon === -1) return { prefix: '', localName: rawName }
  if (colon === 0 || colon === rawName.length - 1 || rawName.indexOf(':', colon + 1) !== -1) {
    throw new Error('文档 XML 无法解析。')
  }
  return { prefix: rawName.slice(0, colon), localName: rawName.slice(colon + 1) }
}

function isWhitespace(ch: string): boolean {
  return ch === ' ' || ch === '\t' || ch === '\n' || ch === '\r'
}

function isNameChar(ch: string): boolean {
  return !isWhitespace(ch) && ch !== '/' && ch !== '>' && ch !== '=' && ch !== '<' && ch !== '"' && ch !== "'"
}

/** 严格解析单根 XML 文档，返回带命名空间的节点树。 */
export function parseStrictXml(source: string): XmlElement {
  const text = source.startsWith('\uFEFF') ? source.slice(1) : source
  if (/<!DOCTYPE|<!ENTITY/i.test(text)) {
    throw new Error('不支持包含实体声明的 XML 文档。')
  }
  const length = text.length
  let pos = 0
  let root: XmlElement | null = null
  const stack: Array<{ node: XmlElement; nsMap: Record<string, string> }> = []

  const skipWhitespace = () => {
    while (pos < length && isWhitespace(text[pos])) pos++
  }

  const readName = (): string => {
    const start = pos
    while (pos < length && isNameChar(text[pos])) pos++
    const name = text.slice(start, pos)
    if (!name || /^[0-9.-]/.test(name)) throw new Error('文档 XML 无法解析。')
    return name
  }

  while (pos < length) {
    if (text[pos] === '<') {
      // 注释 <!-- ... -->
      if (text.startsWith('<!--', pos)) {
        const end = text.indexOf('-->', pos + 4)
        if (end === -1) throw new Error('文档 XML 无法解析。')
        pos = end + 3
        continue
      }
      // CDATA <![CDATA[ ... ]]>
      if (text.startsWith('<![CDATA[', pos)) {
        if (!stack.length) throw new Error('文档 XML 无法解析。')
        const end = text.indexOf(']]>', pos + 9)
        if (end === -1) throw new Error('文档 XML 无法解析。')
        stack[stack.length - 1].node.children.push(text.slice(pos + 9, end))
        pos = end + 3
        continue
      }
      // 处理指令 <? ... ?>
      if (text.startsWith('<?', pos)) {
        const end = text.indexOf('?>', pos + 2)
        if (end === -1) throw new Error('文档 XML 无法解析。')
        pos = end + 2
        continue
      }
      // 闭合标签 </name>
      if (text.startsWith('</', pos)) {
        pos += 2
        const closeName = readName()
        skipWhitespace()
        if (text[pos] !== '>') throw new Error('文档 XML 无法解析。')
        pos += 1
        const top = stack.pop()
        if (!top || top.node.rawName !== closeName) throw new Error('文档 XML 无法解析。')
        continue
      }
      // 其他不支持的 <! 声明
      if (text.startsWith('<!', pos)) {
        throw new Error('文档 XML 无法解析。')
      }
      // 开始标签 <name attrs... > 或 <name attrs... />
      pos += 1
      const rawName = readName()
      const rawAttrs: Array<{ name: string; value: string }> = []
      const seenAttrs = new Set<string>()
      let selfClosing = false
      while (pos < length) {
        const beforeWs = pos
        skipWhitespace()
        if (text[pos] === '>') {
          pos += 1
          break
        }
        if (text.startsWith('/>', pos)) {
          selfClosing = true
          pos += 2
          break
        }
        if (pos === beforeWs && rawAttrs.length > 0) throw new Error('文档 XML 无法解析。')
        const attrName = readName()
        if (seenAttrs.has(attrName)) throw new Error('文档 XML 无法解析。')
        seenAttrs.add(attrName)
        skipWhitespace()
        if (text[pos] !== '=') throw new Error('文档 XML 无法解析。')
        pos += 1
        skipWhitespace()
        const quote = text[pos]
        if (quote !== '"' && quote !== "'") throw new Error('文档 XML 无法解析。')
        pos += 1
        const valueStart = pos
        while (pos < length && text[pos] !== quote) {
          if (text[pos] === '<') throw new Error('文档 XML 无法解析。')
          pos++
        }
        if (pos >= length) throw new Error('文档 XML 无法解析。')
        const rawValue = text.slice(valueStart, pos)
        pos += 1
        rawAttrs.push({ name: attrName, value: decodeXmlEntities(rawValue) })
      }
      const parentNs = stack.length
        ? stack[stack.length - 1].nsMap
        : { xml: 'http://www.w3.org/XML/1998/namespace' }
      let nsMap: Record<string, string> = parentNs
      let copiedNs = false
      for (const attr of rawAttrs) {
        if (attr.name === 'xmlns') {
          if (!copiedNs) { nsMap = { ...parentNs }; copiedNs = true }
          nsMap[''] = attr.value
        } else if (attr.name.startsWith('xmlns:')) {
          if (!copiedNs) { nsMap = { ...parentNs }; copiedNs = true }
          nsMap[attr.name.slice(6)] = attr.value
        }
      }
      const { prefix, localName } = splitQualifiedName(rawName)
      const ns = prefix ? (nsMap[prefix] ?? '') : (nsMap[''] ?? '')
      if (prefix && !ns) throw new Error('文档 XML 无法解析。')
      const attrs: XmlAttribute[] = []
      for (const attr of rawAttrs) {
        if (attr.name === 'xmlns' || attr.name.startsWith('xmlns:')) continue
        const split = splitQualifiedName(attr.name)
        // XML 规范：无前缀属性不继承默认命名空间。
        const attrNs = split.prefix ? (nsMap[split.prefix] ?? '') : ''
        if (split.prefix && !attrNs) throw new Error('文档 XML 无法解析。')
        attrs.push({ name: attr.name, localName: split.localName, ns: attrNs, value: attr.value })
      }
      const node: XmlElement = { rawName, localName, ns, attrs, children: [] }
      if (stack.length) {
        stack[stack.length - 1].node.children.push(node)
      } else {
        if (root) throw new Error('文档 XML 无法解析。')
        root = node
      }
      if (!selfClosing) stack.push({ node, nsMap })
    } else {
      const nextTag = text.indexOf('<', pos)
      const rawText = nextTag === -1 ? text.slice(pos) : text.slice(pos, nextTag)
      pos = nextTag === -1 ? length : nextTag
      if (!stack.length) {
        if (rawText.trim()) throw new Error('文档 XML 无法解析。')
      } else {
        stack[stack.length - 1].node.children.push(decodeXmlEntities(rawText))
      }
    }
  }

  if (!root || stack.length > 0) throw new Error('文档 XML 无法解析。')
  return root
}

/** 按命名空间与本地标签名顺序查找全部后代节点（支持 tag="*" 通配）。 */
export function getElementsByTagNameNS(node: XmlElement, ns: string, tag: string): XmlElement[] {
  const result: XmlElement[] = []
  const visit = (children: Array<XmlElement | string>) => {
    for (const child of children) {
      if (typeof child === 'string') continue
      if ((ns === '*' || child.ns === ns) && (tag === '*' || child.localName === tag)) {
        result.push(child)
      }
      if (child.children.length) visit(child.children)
    }
  }
  visit(node.children)
  return result
}

export function getAttribute(node: XmlElement, name: string): string | null {
  for (const attr of node.attrs) {
    if (attr.name === name) return attr.value
  }
  return null
}

export function getAttributeNS(node: XmlElement, ns: string, localName: string): string | null {
  for (const attr of node.attrs) {
    if (attr.ns === ns && attr.localName === localName) return attr.value
  }
  return null
}

export function getTextContent(node: XmlElement): string {
  let out = ''
  for (const child of node.children) {
    if (typeof child === 'string') out += child
    else out += getTextContent(child)
  }
  return out
}
