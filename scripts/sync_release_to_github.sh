#!/usr/bin/env bash
# 巨豹智能体发布后自动同步到 GitHub 私有仓库并清理本地快照脚本
#
# 用法示例：
#   ./scripts/sync_release_to_github.sh --env formal --version v2.8.4
#   ./scripts/sync_release_to_github.sh --env test --version v2.8.6 --cleanup-tasks
#   ./scripts/sync_release_to_github.sh --env formal --version v2.8.5 --no-cleanup-tasks
#
# 安全保障：
#   1. 提交前强制扫描暂存区，禁止提交 .env、密钥/证书、数据库或单文件超过上限的大文件；
#   2. 推送后通过 git ls-remote 校验远端分支与标签哈希已真实落盘；
#   3. 仅在远端推送校验完全成功后，才清理 tasks/ 下的临时快照子目录（保留 tasks/*.md 文档）。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

ENV_NAME="formal"
VERSION=""
REMOTE_NAME="origin"
BRANCH_NAME=""
CLEANUP_TASKS=1
DRY_RUN=0
MAX_FILE_BYTES="${SYNC_MAX_FILE_BYTES:-52428800}" # 默认单文件上限 50MB
NOTE=""

usage() {
  cat <<'EOF'
用法：
  scripts/sync_release_to_github.sh --version <版本号> [选项]

必选参数：
  --version <版本号>       本次发布版本号（例如 v2.8.4 或 20261215-v2.8.6）

可选参数：
  --env <formal|test>      发布环境标识，默认 formal
  --remote <名称>          Git 远端名称，默认 origin
  --branch <分支名>        推送目标分支，默认使用当前分支
  --note <说明>            补充到提交与标签的发布说明
  --cleanup-tasks          推送校验成功后清理 tasks/ 下临时快照子目录（默认开启）
  --no-cleanup-tasks       推送后不清理 tasks/ 目录
  --dry-run                仅执行安全检查与预演，不实际提交、推送或删除快照
  -h, --help               查看帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env)
      ENV_NAME="${2:-}"
      shift 2
      ;;
    --version)
      VERSION="${2:-}"
      shift 2
      ;;
    --remote)
      REMOTE_NAME="${2:-}"
      shift 2
      ;;
    --branch)
      BRANCH_NAME="${2:-}"
      shift 2
      ;;
    --note)
      NOTE="${2:-}"
      shift 2
      ;;
    --cleanup-tasks)
      CLEANUP_TASKS=1
      shift
      ;;
    --no-cleanup-tasks)
      CLEANUP_TASKS=0
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误：无法识别的参数 '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "${VERSION}" ]]; then
  echo "错误：必须通过 --version 指定发布版本号（例如 --version v2.8.4）。" >&2
  exit 2
fi

if [[ "${ENV_NAME}" != "formal" && "${ENV_NAME}" != "test" ]]; then
  echo "错误：--env 只能为 formal 或 test，当前传入：${ENV_NAME}" >&2
  exit 2
fi

cd "${REPO_ROOT}"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "错误：当前目录不是有效的 Git 仓库：${REPO_ROOT}" >&2
  exit 1
fi

if [[ -z "${BRANCH_NAME}" ]]; then
  BRANCH_NAME="$(git symbolic-ref --short HEAD 2>/dev/null || true)"
  if [[ -z "${BRANCH_NAME}" ]]; then
    echo "错误：当前处于游离 HEAD 状态，请先切到分支或通过 --branch 指定分支名。" >&2
    exit 1
  fi
fi

REMOTE_URL="$(git remote get-url "${REMOTE_NAME}" 2>/dev/null || true)"
if [[ -z "${REMOTE_URL}" ]]; then
  echo "错误：未配置 Git 远端 '${REMOTE_NAME}'。请先执行：git remote add ${REMOTE_NAME} git@github.com:6TAAT6/AI-Scriptwriting.git" >&2
  exit 1
fi

# 规范化版本号为合法的 Git Tag 名称
SAFE_VERSION="$(printf '%s' "${VERSION}" | sed -E 's/[^A-Za-z0-9._-]+/-/g; s/^-+//; s/-+$//')"
if [[ -z "${SAFE_VERSION}" ]]; then
  echo "错误：版本号 '${VERSION}' 无法生成合法标签名。" >&2
  exit 2
fi
TAG_NAME="release-${ENV_NAME}-${SAFE_VERSION}"

# 在提交前检查待跟踪/暂存文件是否存在敏感文件或超大文件
check_staging_safety() {
  local mode="$1"
  local files_output=""
  if [[ "${mode}" == "staged" ]]; then
    files_output="$(git diff --cached --name-only --diff-filter=ACMR)"
  else
    # dry-run 模式检查所有已修改与未忽略的新文件
    files_output="$(
      {
        git diff --name-only --diff-filter=ACMR
        git diff --cached --name-only --diff-filter=ACMR
        git ls-files --others --exclude-standard
      } | sort -u
    )"
  fi

  local blocked=0
  while IFS= read -r rel_path; do
    [[ -z "${rel_path}" ]] && continue
    [[ ! -e "${rel_path}" ]] && continue

    local base_name
    base_name="$(basename "${rel_path}")"

    # 拦截敏感环境文件（允许 .env.example 模板）
    if [[ "${base_name}" == ".env" || ( "${base_name}" == .env.* && "${base_name}" != ".env.example" ) ]]; then
      echo "阻断：检测到敏感环境文件 '${rel_path}'。请将其移出仓库或确认已加入 .gitignore 后重试。" >&2
      blocked=1
      continue
    fi

    # 拦截私钥、证书与本地数据库文件
    case "${base_name}" in
      *.pem|*.key|*.p12|*.pfx|*.db|*.sqlite|*.sqlite3)
        echo "阻断：检测到敏感密钥或数据库文件 '${rel_path}'。请移除该文件或将其加入 .gitignore 后重试。" >&2
        blocked=1
        continue
        ;;
    esac

    # 拦截临时快照目录 tasks/ 下的非文档文件
    if [[ "${rel_path}" == tasks/* && "${rel_path}" != *.md ]]; then
      echo "阻断：检测到本地临时快照文件 '${rel_path}' 即将被提交。请保持 tasks/* 在 .gitignore 中仅放行 *.md。" >&2
      blocked=1
      continue
    fi

    # 拦截单文件超过上限的大文件（默认 50MB，防触发 GitHub 100MB 拒绝）
    local file_size
    file_size="$(wc -c < "${rel_path}" | tr -d ' ')"
    if [[ "${file_size}" -gt "${MAX_FILE_BYTES}" ]]; then
      echo "阻断：文件 '${rel_path}' 大小为 ${file_size} 字节，超过上限 ${MAX_FILE_BYTES} 字节。请勿将大文件提交到代码仓库。" >&2
      blocked=1
    fi
  done <<< "${files_output}"

  if [[ "${blocked}" -ne 0 ]]; then
    if [[ "${mode}" == "staged" ]]; then
      git reset -q
    fi
    return 1
  fi
  return 0
}

# 校验远端可达性（在创建提交前先探活，避免离线时误操作）
if ! git ls-remote "${REMOTE_NAME}" >/dev/null 2>&1; then
  echo "错误：无法访问远端 '${REMOTE_NAME}' (${REMOTE_URL})。请确认 GitHub 仓库已创建且本机 SSH/网络正常，本地快照未删除。" >&2
  exit 1
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[预演] 开始执行提交前安全扫描..."
  check_staging_safety "worktree"
  echo "[预演] 安全扫描通过。远端=${REMOTE_NAME}(${REMOTE_URL})，分支=${BRANCH_NAME}，标签=${TAG_NAME}，清理快照=${CLEANUP_TASKS}"
  exit 0
fi

# 暂存变更并执行安全扫描
git add -A
check_staging_safety "staged"

COMMIT_MSG="release(${ENV_NAME}): ${VERSION}"
if [[ -n "${NOTE}" ]]; then
  COMMIT_MSG="${COMMIT_MSG} - ${NOTE}"
fi

if ! git diff --cached --quiet; then
  git commit -m "${COMMIT_MSG}"
else
  echo "提示：工作区无新增代码改动，将直接校验并同步当前最新提交与版本标签。"
fi

HEAD_SHA="$(git rev-parse HEAD)"

# 仅在标签不存在或指向不同提交时更新标签
if git rev-parse -q --verify "refs/tags/${TAG_NAME}" >/dev/null; then
  EXISTING_TAG_SHA="$(git rev-list -n 1 "${TAG_NAME}")"
  if [[ "${EXISTING_TAG_SHA}" != "${HEAD_SHA}" ]]; then
    git tag -fa "${TAG_NAME}" -m "${COMMIT_MSG}"
  fi
else
  git tag -a "${TAG_NAME}" -m "${COMMIT_MSG}"
fi

echo "正在推送分支 ${BRANCH_NAME} 与标签 ${TAG_NAME} 到 ${REMOTE_NAME}..."
git push "${REMOTE_NAME}" "${BRANCH_NAME}"
git push --force "${REMOTE_NAME}" "refs/tags/${TAG_NAME}"

# 二次核验：确认远端分支与标签都已真实落盘为本次 HEAD_SHA
REMOTE_BRANCH_SHA="$(git ls-remote "${REMOTE_NAME}" "refs/heads/${BRANCH_NAME}" | awk '{print $1}')"
REMOTE_TAG_PEEL_SHA="$(git ls-remote "${REMOTE_NAME}" "refs/tags/${TAG_NAME}^{}" | awk '{print $1}')"
REMOTE_TAG_DIRECT_SHA="$(git ls-remote "${REMOTE_NAME}" "refs/tags/${TAG_NAME}" | awk '{print $1}')"
REMOTE_TAG_TARGET="${REMOTE_TAG_PEEL_SHA:-${REMOTE_TAG_DIRECT_SHA}}"

if [[ "${REMOTE_BRANCH_SHA}" != "${HEAD_SHA}" || "${REMOTE_TAG_TARGET}" != "${HEAD_SHA}" ]]; then
  echo "错误：远端校验未通过（本地=${HEAD_SHA}，远端分支=${REMOTE_BRANCH_SHA:-空}，远端标签=${REMOTE_TAG_TARGET:-空}），已中止本地快照清理。" >&2
  exit 1
fi

echo "远端同步校验通过：${REMOTE_NAME} ${BRANCH_NAME}@${HEAD_SHA:0:10} (${TAG_NAME})"

# 仅在推送校验完全通过后，清理 tasks/ 下的临时快照子目录（保留 *.md 说明清单）
if [[ "${CLEANUP_TASKS}" -eq 1 && -d "${REPO_ROOT}/tasks" ]]; then
  REMOVED_COUNT=0
  shopt -s nullglob dotglob
  for entry in "${REPO_ROOT}/tasks"/*; do
    base="$(basename "${entry}")"
    if [[ "${base}" == ".DS_Store" ]]; then
      rm -f "${entry}"
      continue
    fi
    if [[ -f "${entry}" && "${base}" == *.md ]]; then
      continue
    fi
    rm -rf "${entry}"
    REMOVED_COUNT=$((REMOVED_COUNT + 1))
  done
  shopt -u nullglob dotglob
  echo "已清理本地临时快照目录/产物 ${REMOVED_COUNT} 项（已保留 tasks/*.md 清单文档）。"
fi

git gc --auto --quiet || true
echo "全部完成。"
