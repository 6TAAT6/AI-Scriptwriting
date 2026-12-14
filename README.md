# 巨豹智能体 · 剧本与小说创作工作区

本仓库保存巨豹智能体当前正式版源码。当前正式发布代次为 `20261210-v2.8.3-r1-formal`，工作区产品版本为 `2.8.3`。正式版已在 2026 年 12 月 10 日完成发布验收，代码快照与正式环境保持一致。

巨豹智能体基于 Hermes Agent，面向短剧、剧本与网文小说创作场景，提供网页创作工作区、独立创作 Agent 与专项技能、稿件保存与质量核验、多模态生图接入、附件解析、模型路由代理与公司统一登录能力。

## 当前正式版核心能力（v2.8.3）

- **多品类创作 Agent 与技能**：涵盖短剧/剧本 Agent（含 Agent1、Agent2.2、Agent3、短剧创作、小说改编、电影开发、剧本导演等）、小说创作 Agent v1.1 / v1.2 及对标参考分析，以及大纲变剧本、去 AI 味、剧本评估、北美 AI 漫剧、漫剧内容合规审核等专项技能。
- **稿件保存与字数/格式核验**：支持按章/集保存与版本追踪、带空格标题识别、定向字数返修与流式正文提取，保障长篇创作续写与刷新恢复一致。
- **官方生图通道与选图交互**：支持多官方生图通道接入配置、参考图附件处理与会话内图片选择。
- **工作区体验与稳定性**：内置 `ErrorBoundary` 页面容错、前端 Office 文档预览 Worker、草稿与会话本地缓存生命周期管理，以及维护门禁提示与恢复。
- **并发与性能治理**：控制面账号与侧边栏元数据迁移至本地 SQLite WAL，新增 HTTP 响应压缩、WebSocket 背压队列、周期性会话鉴权核验、工具并发批量持久化与流式重试恢复。
- **登录与运维边界**：保留公司统一登录（SSO）、可信代理登录 IP 记录和只读运维观测出口；生产账号、数据库、附件、日志、模型配置与密钥均不包含在源码仓库中。

## 目录结构

- `apps/drama-studio/`：React/Vite 创作工作区前端、Node 业务服务、模型推理代理与前后端测试。
- `extensions/jubao-drama/`：剧本与小说业务插件、Agent/Skill 规则包、设定库、参考拆解与稿件导出能力。
- `apps/shared/`：JSON-RPC 客户端与共享协议契约。
- `agent/`、`hermes_cli/`、`tui_gateway/`、`tools/`、`hermes_state*.py`：Hermes 核心运行时、状态存储、历史检索与上下文压缩能力。
- `tests/` 与 `tests-js/`：Python、JavaScript 与工作区回归测试。
- `scripts/`、`pm/`、`pyproject.toml`、`uv.lock`、`package-lock.json`：开发、依赖管理与构建脚本。

## 本机开发

Python 支持范围为 `>=3.11,<3.15`，Node.js 与 npm 兼容范围见根目录 `package.json`。建议使用独立的 `HERMES_HOME` 和 `HERMES_RUNTIME_DIR`，避免把本机运行状态写入源码目录。

```bash
source ./activate
npm ci --workspace apps/drama-studio --include-workspace-root
npm run start --workspace apps/drama-studio
```

本机开发入口默认使用 `http://localhost:10619/`。正式环境的端口、域名、公司登录配置与业务数据目录属于部署环境，不应写入源码或复制到本机开发环境。

## 构建、测试与 CI

```bash
npm run build --workspace apps/drama-studio
npm test --workspace apps/drama-studio
scripts/run_tests.sh tests/apps/drama_studio/ tests/plugins/
```

- 前端构建产物 `apps/drama-studio/dist/` 由构建命令生成，不作为源码快照提交。
- 仓库的 GitHub Actions 通过 `.github/workflows/drama-studio-ci.yml` 在标准 `ubuntu-latest` 环境下自动执行 `apps/drama-studio` 的 TypeScript 检查、构建与测试；原上游 `NousResearch/hermes-agent` 专属的每日 Canary 发版、12 小时桌面安装矩阵与大型专属 runner 流水线已做仓库隔离，不会在本仓库产生无效失败告警。

## 安全边界

请勿提交 `.env`、账号密码、API Key、私钥、数据库、会话、附件、日志、生产配置或任何员工数据。仓库中的 `.env.example` 只包含配置示例。正式环境与测试环境的账号、数据库、附件、日志和模型配置彼此独立，更新源码不会复制这些运行数据。

## 来源与许可证

Hermes 核心基线来自 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)。本项目保留上游许可证与版权说明，许可证见 [LICENSE](LICENSE)。剧本与小说业务层及工作区代码随本仓库维护。
