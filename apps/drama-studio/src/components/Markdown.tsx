import MarkdownBody from './MarkdownBody'

/** 轻量 marked 渲染器已移除原 500KB 重型依赖，直接同步渲染以支持秒开零闪烁。 */
export function Markdown({ text, streaming = false, onReadFile, chat = false }: { text: string; streaming?: boolean; onReadFile?: (file: { path: string; name: string }) => void; chat?: boolean }) {
  return <MarkdownBody text={text} streaming={streaming} onReadFile={onReadFile} chat={chat} />
}
