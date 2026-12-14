import { Component, type ErrorInfo, type ReactNode } from 'react'
import './ErrorBoundary.css'

export interface ErrorBoundaryProps {
  children: ReactNode
  /** 局部区域名称，用于在降级卡片里提示受影响范围。 */
  label: string
  /** 重置键：切换会话、稿件或弹窗重新打开时自动恢复渲染。 */
  resetKey?: string | number | null
  /** 紧凑布局，适用于单条对话消息、稿件卡片与侧边目录。 */
  compact?: boolean
  /** 额外操作（例如关闭异常弹窗或返回资料列表）。 */
  actionLabel?: string
  onAction?: () => void
}

interface ErrorBoundaryState {
  failed: boolean
}

/**
 * 局部渲染异常隔离边界：单条消息、稿件卡片、右侧资料栏、目录或设置弹窗渲染异常时仅局部优雅降级，
 * 绝不导致整页白屏或丢失未发送草稿。
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { failed: false }

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { failed: true }
  }

  componentDidCatch(_error: Error, _info: ErrorInfo) {
    // 局部边界已吸收异常，避免冒泡打断其他消息与输入框草稿。
  }

  componentDidUpdate(previous: ErrorBoundaryProps) {
    if (this.state.failed && previous.resetKey !== this.props.resetKey) {
      this.setState({ failed: false })
    }
  }

  private retry = () => {
    this.setState({ failed: false })
  }

  render() {
    if (!this.state.failed) return this.props.children
    const { label, compact = false, actionLabel, onAction } = this.props
    return (
      <div className={`local-error-boundary ${compact ? 'is-compact' : ''}`} role="alert">
        <div className="local-error-boundary-copy">
          <strong>{label}暂时无法显示</strong>
          <span>其他对话内容与未发送草稿不受影响，可尝试重新显示。</span>
        </div>
        <div className="local-error-boundary-actions">
          <button type="button" className="text-button" onClick={this.retry}>重试显示</button>
          {actionLabel && onAction && (
            <button type="button" className="text-button" onClick={() => { this.setState({ failed: false }); onAction() }}>
              {actionLabel}
            </button>
          )}
        </div>
      </div>
    )
  }
}
