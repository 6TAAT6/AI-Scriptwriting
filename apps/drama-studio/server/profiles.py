"""创建仅连接账号模型代理的独立创作运行目录，不继承运营账号的凭证或插件。"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from urllib.parse import urlsplit


_PROVIDER = "studio-inference"
_TOKEN_ENV = "STUDIO_INFERENCE_TOKEN"
# 所有创作账号共用：最多一次首次补审与一次集中修改，不能反复强制续写。
_MAX_VERIFY_NUDGES = 2
_PLUGIN_SOURCE = Path(__file__).resolve().parents[3] / "extensions" / "jubao-drama"
_PLUGIN_FILES = (
    "plain_documents.py",
    "requirement_checks.py", "requirement_control.py", "requirement_review.py", "requirement_policy.py",
    "requirement_delivery.py", "requirement_turn_delivery.py", "requirement_revision.py", "requirement_workflow.py", "task_requirement_extract.py",
    "delivery_authorization.py", "continuation_context.py",
    "creative_scope.py", "ledger.py", "story_bible.py", "bible_approvals.py", "capsule.py", "context_hygiene.py",
    "creative_tools.py", "project_view.py", "tool_scope.py", "bible_suggest.py", "progress.py", "reply_text.py", "market.py", "skill_paths.py", "length_rules.py", "memory/__init__.py", "memory/base.py", "memory/sqlite_store.py",
    "fanqie_reference.py", "material_cells.py", "document_parameters.py", "document_read_response.py", "manuscript_text.py",
    "__init__.py", "agent_profiles.py", "child_readonly.py", "creative_delegation.py", "agent_documents.py", "agent_document_reading.py", "agent_document_delegation.py", "document_evidence.py", "agent_delivery.py", "document_execution_control.py", "document_execution_evidence.py", "material_pages.py", "capability_selection.py", "capabilities.json", "skill-source-manifest.json", "security.py", "workflow.py", "documents.py", "approvals.py", "images.py", "plugin.yaml",
    "vendor/drama-agent-v3/runtime/guards.py",
    "vendor/drama-agent-v3/rules/RULES.md", "vendor/drama-agent-v3/rules/MODULES.md",
    "vendor/drama-agent-v3/prompts/ALL_IN_ONE.md", "vendor/drama-agent-v3/prompts/00_system.md",
    "vendor/drama-agent-v3/prompts/01_M0_入口路由.md", "vendor/drama-agent-v3/prompts/02_M1_原剧分析.md",
    "vendor/drama-agent-v3/prompts/03_M2A_替换方案.md", "vendor/drama-agent-v3/prompts/04_M2B_事件与新纲.md",
    "vendor/drama-agent-v3/prompts/05_M3_正文创作.md", "vendor/drama-agent-v3/prompts/06_M4_独立审核.md",
    "vendor/drama-agent-v3/prompts/07_M5_阶段导出.md", "vendor/drama-agent-v3/prompts/90_batch_controller.md",
)


# 已从分发中移除的文件：同步时从工作区删除，避免旧模块被误导入、旧的整份参考文档仍出现在技能文件列表里。
_RETIRED_FILES = (
    "task_requirements.py", "memory/openviking_store.py",
    *(f"skills/jubao-agent-gm3-1/references/{name}.md" for name in (
        "writing", "framework", "doctor", "writing-craft-library", "pattern-library", "lines-library",
        "martial-arts-library", "sound-design-library")),
)


def _remove_retired(plugin_root: Path) -> None:
    allowed = set(_plugin_files())
    for relative in _RETIRED_FILES:
        path = plugin_root / relative
        if path.is_symlink() or path.is_file():
            path.unlink()
    skills_dir = plugin_root / "skills"
    if skills_dir.is_symlink():
        skills_dir.unlink()
        return
    if skills_dir.is_dir():
        for root_str, dirnames, filenames in os.walk(skills_dir, topdown=False, followlinks=False):
            root_path = Path(root_str)
            for fname in filenames:
                existing = root_path / fname
                rel = existing.relative_to(plugin_root)
                if existing.is_symlink() or rel not in allowed:
                    existing.unlink()
            for dname in dirnames:
                dpath = root_path / dname
                if dpath.is_symlink():
                    dpath.unlink()
                else:
                    try:
                        dpath.rmdir()
                    except OSError:
                        pass


def _plugin_files():
    """只分发业务目录中已登记的规则，独立技能与主 Agent 使用同一白名单。"""
    skill_files = []
    catalog = json.loads((_PLUGIN_SOURCE / "capabilities.json").read_text(encoding="utf-8"))
    for entry in catalog:
        name = entry["skill"]
        if not re.fullmatch(r"jubao-(?:agent|skill)-[a-z0-9-]+", name):
            raise ValueError("创作技能名称不可信")
        directory = _PLUGIN_SOURCE / "skills" / name
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError("剧本 Agent skill 目录不可信")
        skill_files.extend(
            path.relative_to(_PLUGIN_SOURCE)
            for path in sorted(directory.rglob("*"))
            if path.is_file() and not path.is_symlink()
            and "scripts" not in path.relative_to(directory).parts
            and "__pycache__" not in path.parts
        )
    return (*_PLUGIN_FILES, *skill_files)
# 创作账号配置 27 万 token 压缩上限（单次摘要输入超过 16 万字符上限时按首尾预算采样省略），关闭 6.4 万提前裁剪以保留前缀缓存；
# 保留尾部 4 轮真实用户消息，被压缩掉的要求与设定由创作胶囊每轮补回。
_COMPRESSION = {"threshold_tokens": 270000, "proactive_prune_tokens": 0, "min_tail_user_messages": 4}
# 长期记忆只开启编剧个人画像 USER.md，关闭全局笔记 MEMORY.md，防止单部作品角色名与临时设定跨对话串戏。
_MEMORY = {"memory_enabled": False, "user_profile_enabled": True, "provider": ""}
# SQLite 纯读提速参数：正式主库与员工工作区均强制保留 synchronous=FULL（断电防丢稿红线），严禁降为 NORMAL。
_WORKER_DATABASE = {
    "journal_mode": "wal",
    "synchronous": "FULL",
    "cache_size": -32768,
    "mmap_size": 268435456,
    "temp_store": 2,
    "journal_size_limit": 67108864,
}
_OPERATOR_DATABASE = {
    "journal_mode": "wal",
    "synchronous": "FULL",
    "cache_size": -65536,
    "mmap_size": 268435456,
    "temp_store": 2,
    "journal_size_limit": 67108864,
}
# 创作工作区关闭 trigram 写放大（在 messages_fts_cjk 可用时跳过 trigram 写入，保留 CLI 默认开启）。
_STUDIO_SESSIONS = {"trigram_fts": False}
# 同题强冲突短剧摘要实测：阿里百炼 qwen3.8-flash 15.8 秒（真 1M 窗口）、glm-5.4 18.4 秒（零思考空转、真 1M 窗口），
# codex2api.xlbby.com 的 gpt-6.2-sol 25.9 秒（1.05M 窗口、跨站防百炼整站故障与网关内容风控拦截）。
_SUMMARY_MODEL = "qwen3.8-flash"
_SUMMARY_FALLBACK_MODEL = "glm-5.4"
_SUMMARY_CROSS_SITE_FALLBACK_MODEL = "gpt-6.2-sol"
_SUMMARY_FALLBACK_MODELS = (_SUMMARY_FALLBACK_MODEL, _SUMMARY_CROSS_SITE_FALLBACK_MODEL)
_LEGACY_SUMMARY_MODELS = frozenset({"gemini-3.8-flash-high", "qwen4-max", "gpt-6-astra", "gpt-6.1-sol"})


def _classify_site_id(endpoint) -> str:
    """从非回环真实上游地址提取可信站点标识；本机匿名回环代理地址返回空字符串，绝不猜测。"""
    host = (urlsplit(str(endpoint or "")).hostname or "").strip().lower()
    if not host or host in {"127.0.0.1", "localhost", "::1"}:
        return ""
    if host == "codex2api.xlbby.com" or host.startswith("codex2api."):
        return "codex2api"
    if host.endswith(".maas.aliyuncs.com") or host.endswith(".aliyuncs.com"):
        return "bailian"
    if host.endswith(".volces.com"):
        return "volcengine"
    return "site-" + hashlib.sha256(host.encode("utf-8")).hexdigest()[:16]


def _provider_identities(config) -> dict:
    """读取受控 studio_security 命名空间下的接入身份映射，避免向 Hermes 核心 providers 字典写入未知键触发告警。"""
    if not isinstance(config, dict):
        return {}
    security = config.get("studio_security")
    identities = security.get("provider_identities") if isinstance(security, dict) else None
    return identities if isinstance(identities, dict) else {}


def _provider_site_id(entry, identity=None) -> str:
    """优先使用代理下发的可信 site_id；运营侧直连配置回退到真实公网域名分类。"""
    for source in (identity, entry):
        if isinstance(source, dict):
            explicit = source.get("site_id")
            if isinstance(explicit, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", explicit):
                return explicit
    if not isinstance(entry, dict):
        return ""
    return _classify_site_id(entry.get("base_url"))


def _resolve_policy_provider_id(providers, raw_provider: str, is_operator: bool, identities=None):
    """将策略中的运营接入 ID 解析为当前配置中的实际键名：先匹配默认接入携带的 operator_id，再做员工侧双重哈希映射。"""
    if not isinstance(providers, dict) or not isinstance(raw_provider, str) or not raw_provider:
        return None
    if is_operator:
        return raw_provider if raw_provider in providers else None
    ident_map = identities if isinstance(identities, dict) else {}
    for identifier, entry in providers.items():
        meta = ident_map.get(identifier)
        op_id = (meta.get("operator_id") if isinstance(meta, dict) else None) or (
            entry.get("operator_id") if isinstance(entry, dict) else None
        )
        if op_id == raw_provider:
            return identifier
    if raw_provider in providers:
        return raw_provider
    mapped = _worker_provider_id(raw_provider)
    return mapped if mapped in providers else None


def _studio_policy(home, name, label):
    """读取运营目录下由服务账号独占的策略文件；不存在返回 None，属主、权限或大小不对时拒绝使用。"""
    path = Path(home).parent.parent / 'studio' / name
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, 'r', encoding='utf-8') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096):
            raise ValueError(label + '策略文件不可信')
        value = json.loads(handle.read(4097))
    if not isinstance(value, dict):
        raise ValueError(label + '策略格式不正确')
    return value


def _summary_policy(home):
    """策略仅保存模型与服务标识；连接和凭据始终从账号当前授权配置取得。"""
    value = _studio_policy(home, 'compression-policy.json', '压缩服务')
    if value is None:
        return None
    is_operator = Path(home).parent.name == 'profiles'
    if value.get('version') == 3:
        routes = value.get('routes')
        effort = value.get('reasoning_effort', 'low')
        if (set(value) - {'version', 'routes', 'reasoning_effort'}
                or effort not in _EFFORTS
                or not isinstance(routes, list) or not 1 <= len(routes) <= 4
                or any(not isinstance(row, dict) or set(row) != {'provider', 'model'}
                       or not isinstance(row['provider'], str)
                       or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', row['provider'])
                       or not isinstance(row['model'], str)
                       or not _MODEL_NAME.fullmatch(row['model']) for row in routes)):
            raise ValueError('压缩服务策略格式不正确')
        return {'version': 3, 'reasoning_effort': effort, 'routes': [dict(row) for row in routes], 'is_operator': is_operator}
    if value.get('version') == 1:
        if (set(value) != {'version', 'provider', 'model'}
                or not isinstance(value.get('model'), str) or not _MODEL_NAME.fullmatch(value['model'])
                or not isinstance(value.get('provider'), str)
                or not re.fullmatch(r'studio-model-[a-f0-9]{16}', value['provider'])):
            raise ValueError('压缩服务策略格式不正确')
        if value['model'] != _SUMMARY_MODEL:
            if value['model'] in _LEGACY_SUMMARY_MODELS:
                return None
            raise ValueError('压缩服务策略格式不正确')
        return None if is_operator else value['provider']
    if value.get('version') == 2:
        if (set(value) != {'version', 'provider', 'operator_provider', 'model', 'replace_model'}
                or value.get('model') != 'gpt-6-astra'
                or not isinstance(value.get('replace_model'), str) or not _MODEL_NAME.fullmatch(value['replace_model'])
                or value.get('provider') != _PROVIDER
                or not isinstance(value.get('operator_provider'), str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}', value['operator_provider'])):
            raise ValueError('压缩服务策略格式不正确')
        if value['replace_model'] != _SUMMARY_MODEL:
            if value['replace_model'] in _LEGACY_SUMMARY_MODELS:
                return None
            raise ValueError('压缩服务策略格式不正确')
        return {**value, 'provider': value['operator_provider']} if is_operator else value
    raise ValueError('压缩服务策略格式不正确')


def _compression_route_entry(identifier, entry, model, effort="low"):
    """校验单个候选接入并构造标准压缩路由节点；未启用、未包含字符串模型或连接要素不全时返回 None。"""
    if not isinstance(identifier, str) or not identifier or not isinstance(entry, dict) or entry.get("enabled") is False:
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    models = entry.get("models") or {}
    if model not in (models if isinstance(models, (dict, list)) else ()):
        return None
    connection = {
        "base_url": entry.get("base_url"),
        "key_env": entry.get("key_env"),
        "api_mode": entry.get("transport") or entry.get("api_mode"),
    }
    if not all(connection.values()):
        return None
    return {
        "provider": identifier,
        "model": model,
        **connection,
        "timeout": 600,
        "no_progress_timeout": 180,
        "reasoning_effort": effort,
    }


def _summary_route(config, preferred_provider=None, current_provider=None, current_model=None, *, strict_all_routes=False):
    """在账号已接入的服务中组装主压缩与双层备用路由（同站快速备用 + 跨站异构保底）；无获批主候选时返回 None。"""
    current = (config.get("auxiliary") or {}).get("compression") or {}
    providers = config.get('providers') or {}
    identities = _provider_identities(config)
    if isinstance(preferred_provider, dict) and preferred_provider.get('version') == 3:
        effort = preferred_provider.get('reasoning_effort', 'low')
        is_operator = bool(preferred_provider.get('is_operator'))
        routes = preferred_provider['routes']
        first = routes[0]
        first_id = _resolve_policy_provider_id(providers, first['provider'], is_operator, identities=identities)
        primary_node = _compression_route_entry(first_id, providers.get(first_id), first['model'], effort=effort)
        if primary_node is None:
            raise ValueError('首选压缩服务未在当前账号代理中获准，不能回退到旧服务')
        primary_site = _provider_site_id(providers.get(first_id), identities.get(first_id))
        if not primary_site:
            raise ValueError('首选压缩服务缺少可信站点标识')
        seen = {(primary_node['provider'], primary_node['model'])}
        backups = []
        for idx, row in enumerate(routes[1:], start=1):
            pid = _resolve_policy_provider_id(providers, row['provider'], is_operator, identities=identities)
            node = _compression_route_entry(pid, providers.get(pid), row['model'], effort=effort)
            if node is None:
                if strict_all_routes:
                    raise ValueError(f"压缩策略备用路由未启用或缺少模型：{row['provider']} / {row['model']}")
                continue
            node_site = _provider_site_id(providers.get(pid), identities.get(pid))
            if len(routes) >= 3 and idx == 1:
                if not node_site or node_site != primary_site:
                    raise ValueError('压缩策略第一备用路由必须与主压缩位于同一可信站点')
            elif len(routes) >= 3 or row['provider'] != first['provider']:
                if not node_site or node_site == primary_site:
                    raise ValueError('压缩策略跨站保底路由必须与主压缩位于不同可信站点')
            key = (node['provider'], node['model'])
            if key not in seen:
                seen.add(key)
                backups.append(node)
        return {**primary_node, "fallback_chain": backups, "allow_main_model_fallback": False}

    summary_model = _SUMMARY_MODEL
    explicit_policy = False
    if isinstance(preferred_provider, dict):
        explicit_policy = True
        previous_model = current.get('model') if current_model is None else current_model
        if previous_model and previous_model not in (preferred_provider['replace_model'], preferred_provider['model']):
            return None
        summary_model = preferred_provider['model']
        preferred_provider = preferred_provider['provider']
    elif preferred_provider:
        explicit_policy = True

    preference = preferred_provider or current_provider or current.get('provider')
    candidates = [
        identifier for identifier, entry in providers.items()
        if _compression_route_entry(identifier, entry, summary_model) is not None
    ]
    if explicit_policy:
        if preference not in candidates:
            raise ValueError('首选压缩服务未在当前账号代理中获准，不能回退到旧服务')
        ordered = [preference]
    else:
        # 自动发现优先选用可信百炼站点；既有偏好仅在当前仍启用且包含主压缩模型时优先。
        candidates.sort(key=lambda cid: (
            0 if cid == preference else 1,
            0 if _provider_site_id(providers.get(cid), identities.get(cid)) == "bailian" else 1,
        ))
        ordered = candidates

    for identifier in ordered:
        primary_entry = providers.get(identifier)
        primary_node = _compression_route_entry(identifier, primary_entry, summary_model)
        if primary_node is None:
            continue
        primary_site = _provider_site_id(primary_entry, identities.get(identifier))
        seen = {(identifier, summary_model)}
        backups = []
        # 第一备用（glm-5.4）：同接入优先，其次同站点其他已启用接入。
        if _SUMMARY_FALLBACK_MODEL != summary_model:
            same_node = _compression_route_entry(identifier, primary_entry, _SUMMARY_FALLBACK_MODEL)
            if same_node is not None:
                seen.add((identifier, _SUMMARY_FALLBACK_MODEL))
                backups.append(same_node)
            elif primary_site:
                for cid, centry in providers.items():
                    if cid != identifier and _provider_site_id(centry, identities.get(cid)) == primary_site:
                        sib_node = _compression_route_entry(cid, centry, _SUMMARY_FALLBACK_MODEL)
                        if sib_node is not None:
                            seen.add((cid, _SUMMARY_FALLBACK_MODEL))
                            backups.append(sib_node)
                            break
        # 第二备用（gpt-6.2-sol）：强制跨不同站点，且仅在首选站点与第二备用站点均具备可信来源且不同时建立。
        if _SUMMARY_CROSS_SITE_FALLBACK_MODEL != summary_model and primary_site:
            for cid, centry in providers.items():
                if cid == identifier:
                    continue
                cand_site = _provider_site_id(centry, identities.get(cid))
                if not cand_site or cand_site != "codex2api" or cand_site == primary_site:
                    continue
                cross_node = _compression_route_entry(cid, centry, _SUMMARY_CROSS_SITE_FALLBACK_MODEL)
                if cross_node is not None and (cid, _SUMMARY_CROSS_SITE_FALLBACK_MODEL) not in seen:
                    seen.add((cid, _SUMMARY_CROSS_SITE_FALLBACK_MODEL))
                    backups.append(cross_node)
                    break
        return {**primary_node, "fallback_chain": backups, "allow_main_model_fallback": False}
    return None


def _validated_fallback_compression_route(config, existing_preference=None):
    """当账号未接入全局主压缩模型时，重新按当前已启用 providers 白名单校验既有或默认压缩路由，绝不残留已停用接入。"""
    providers = config.get("providers") or {}
    candidates_to_check = []
    if isinstance(existing_preference, dict) and existing_preference.get("provider") and existing_preference.get("model"):
        candidates_to_check.append(existing_preference)
    current = (config.get("auxiliary") or {}).get("compression") or {}
    if isinstance(current, dict) and current.get("provider") and current.get("model"):
        candidates_to_check.append(current)
    for source in candidates_to_check:
        cur_provider = source.get("provider")
        cur_model = source.get("model")
        primary = _compression_route_entry(cur_provider, providers.get(cur_provider), cur_model)
        if primary is not None:
            seen = {(primary["provider"], primary["model"])}
            valid_backups = []
            for item in source.get("fallback_chain") or []:
                if not isinstance(item, dict):
                    continue
                bp, bm = item.get("provider"), item.get("model")
                node = _compression_route_entry(bp, providers.get(bp), bm) if bp and bm else None
                if node is not None and (bp, bm) not in seen:
                    seen.add((bp, bm))
                    valid_backups.append(node)
            return {**primary, "fallback_chain": valid_backups, "allow_main_model_fallback": False}
    def_provider, cfg_def_model = _config_default_model(config)
    def_entry = providers.get(def_provider) if def_provider in providers else None
    models = list((def_entry.get("models") or {})) if isinstance(def_entry, dict) else []
    def_model = next(
        (m for m in ("gpt-6.2-sol", "gpt-6.1-sol") if m in models),
        cfg_def_model or (def_entry.get("model") if isinstance(def_entry, dict) else None),
    )
    fallback_primary = _compression_route_entry(def_provider, def_entry, def_model) if def_provider and def_model else None
    if fallback_primary is not None:
        alt = next((m for m in models if m != def_model), None)
        alt_node = _compression_route_entry(def_provider, def_entry, alt) if alt else None
        return {
            **fallback_primary,
            "fallback_chain": [alt_node] if alt_node is not None else [],
            "allow_main_model_fallback": False,
        }
    return None


def _existing_summary_preference(home):
    """仅沿用服务标识、模型名与禁止隐式回退的选择；旧 scope 地址和凭据绝不进入新配置。"""
    try:
        descriptor = os.open(Path(home)/'config.yaml', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    from utils import fast_safe_load
    with os.fdopen(descriptor, 'r', encoding='utf-8') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 131072:
            raise ValueError('既有压缩服务配置不可信')
        config = fast_safe_load(handle.read(131073)) or {}
    route = (config.get('auxiliary') or {}).get('compression') or {}
    value = route.get('provider')
    chain = [
        {'provider': row['provider'], 'model': row['model']}
        for row in (route.get('fallback_chain') or [])
        if isinstance(row, dict) and isinstance(row.get('provider'), str) and isinstance(row.get('model'), str)
    ]
    return {**({'provider': value} if isinstance(value, str) else {}),
            **({'model': route['model']} if isinstance(route.get('model'), str) else {}),
            **({'fallback_chain': chain} if chain else {}),
            **({'allow_main_model_fallback': False} if route.get('allow_main_model_fallback') is False else {})}
_DENIED_TOOLSETS = [
    "terminal", "file", "code_execution", "browser", "web", "search",
    "cronjob", "messaging", "project", "desktop_ui", "computer_use",
    "vision", "video", "video_gen", "tts", "connectors", "kanban", "moa",
]


def _inference_route(value):
    required = {"base_url", "token", "model", "models", "api_mode"}
    optional_identity = {"operator_id", "site_id"}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - {"providers", "image_models", "image_model", "model_metadata"} - optional_identity:
        raise ValueError("账号创建需要完整的受限模型代理配置")
    if "operator_id" in value and (not isinstance(value["operator_id"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value["operator_id"])):
        raise ValueError("模型接入运营标识无效")
    if "site_id" in value and (not isinstance(value["site_id"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", value["site_id"])):
        raise ValueError("模型接入站点标识无效")
    endpoint = value["base_url"]
    if not isinstance(endpoint, str):
        raise ValueError("模型代理地址无效")
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not re.fullmatch(r"/(?:scope/[A-Za-z0-9_-]{32}/)?v1", parsed.path)):
        raise ValueError("模型代理必须使用独立的本机回环服务")
    if not isinstance(value["token"], str) or not re.fullmatch(r"[A-Za-z0-9._~-]{24,512}", value["token"]):
        raise ValueError("模型代理凭证格式不正确")
    models = value["models"]
    if (not isinstance(models, list) or not 1 <= len(models) <= 100
            or any(not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}", model)
                   for model in models)
            or value["model"] not in models or len(set(models)) != len(models)):
        raise ValueError("模型代理允许列表不正确")
    modes = {"chat_completions": "chat_completions", "responses": "codex_responses", "codex_responses": "codex_responses"}
    if not isinstance(value["api_mode"], str) or value["api_mode"] not in modes:
        raise ValueError("模型代理接口类型不支持")
    providers = value.get("providers", [])
    image_models = value.get("image_models", [])
    image_model = value.get("image_model", "")
    if (not isinstance(image_models, list) or len(image_models) > 30
            or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}", item) for item in image_models)
            or image_model and image_model not in image_models):
        raise ValueError("图片模型配置无效")
    if not isinstance(providers, list) or len(providers) > 30:
        raise ValueError("模型接入列表无效")
    metadata = value.get('model_metadata', {})
    if not isinstance(metadata, dict) or any(name not in models for name in metadata):
        raise ValueError('模型能力必须属于当前允许列表')
    efforts = {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}
    for entry in metadata.values():
        if not isinstance(entry, dict) or set(entry) - {'context_length', 'supported_efforts', 'default_reasoning_effort'}:
            raise ValueError('模型能力字段无效')
        if 'context_length' in entry and (type(entry['context_length']) is not int or entry['context_length'] <= 0):
            raise ValueError('模型上下文配置无效')
        levels = entry.get('supported_efforts', [])
        if not isinstance(levels, list) or any(not isinstance(level, str) or level not in efforts for level in levels):
            raise ValueError('模型思考档位无效')
        if 'default_reasoning_effort' in entry and entry['default_reasoning_effort'] not in levels:
            raise ValueError('默认思考档位不受支持')
    accepted, seen = [], set()
    for entry in providers:
        if not isinstance(entry, dict) or not required | {"id", "name"} <= set(entry) or set(entry) - required - {"id", "name", "image_models", "image_model", "model_metadata"} - optional_identity:
            raise ValueError("模型接入配置无效")
        identifier, name = entry["id"], entry["name"]
        if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier)
                or identifier in seen or not isinstance(name, str) or not 1 <= len(name) <= 80):
            raise ValueError("模型接入名称无效")
        seen.add(identifier)
        route = _inference_route({key: entry[key] for key in required | {"image_models", "image_model", "model_metadata"} | optional_identity if key in entry})
        if urlsplit(route["base_url"]).netloc != parsed.netloc or route["token"] != value["token"]:
            raise ValueError("多个模型接入必须共用当前账号的受限代理")
        accepted.append({"id": identifier, "name": name, **route})
    return {**value, "models": list(models), "api_mode": modes[value["api_mode"]], "providers": accepted}


# 剧本插件的后台任务（要求核验、要求提取、设定与末态整理）默认用本轮会话的模型；员工选的模型连接
# 在回合结束后释放，回合后执行的审稿与整理会报“main provider unavailable”（重放中约两成失败，审稿全部落空）。
# 给这些任务配上账号默认模型作为后备，先用会话模型，不可用时改用账号默认模型。
_PLUGIN_AUX_TASKS = ("jubao_drama_review", "jubao_requirement_review", "jubao_requirement_extract",
                     "jubao_bible_suggest", "jubao_timeline")


# 语义审稿在回合保存时同步等待，审稿慢多少员工就多等多少。2026-11-26 测试版用约 3 万 token 的真实规模审稿请求
# 实测：aigateway 的 gemini-3.8-flash 默认思考 143 秒，思考档位 low 为 12–24 秒且结论齐全（json_schema 同样可用）；
# codex2api.xlbby 的 gpt-6.2-astra 61–81 秒。策略文件指定接入与模型，第一项为主、其余依次备用；主模型超时、断连或报错时
# 直接换下一项，不在同一接入上重试（默认会再试两次，卡住时要四分多钟才轮到备用）。
_REVIEW_TASK = "jubao_requirement_review"
_REVIEW_TIMEOUT, _REVIEW_FALLBACK_TIMEOUT = 60, 120
# 要求提取每轮都在后台跑，下一次模型调用前的钩子最多等它 30 秒、保存核验最多等 25 秒。2026-11-26 正式版：提取跟随
# 会话模型，gemini-3.8-flash（默认思考）367 次里 182 次 60 秒超时，再在同一接入重试两次，约 3 分钟后才换备用；钩子因此
# 超时 72 次（每次让员工多等 30 秒），保存核验也跟着拖到 420 秒上限。提取请求只有约 3 千 token，与审稿共用同一策略接入。
_EXTRACT_TASK = "jubao_requirement_extract"
_EXTRACT_TIMEOUT, _EXTRACT_FALLBACK_TIMEOUT = 30, 90
_POLICY_TASKS = {_REVIEW_TASK: (_REVIEW_TIMEOUT, _REVIEW_FALLBACK_TIMEOUT),
                 _EXTRACT_TASK: (_EXTRACT_TIMEOUT, _EXTRACT_FALLBACK_TIMEOUT)}
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,255}")
_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def _review_policy(home):
    value = _studio_policy(home, 'review-policy.json', '审稿服务')
    if value is None:
        return None
    routes = value.get('routes')
    if (value.get('version') != 1 or set(value) - {'version', 'routes', 'reasoning_effort'}
            or value.get('reasoning_effort', 'low') not in _EFFORTS
            or not isinstance(routes, list) or not 1 <= len(routes) <= 3
            or any(not isinstance(row, dict) or set(row) != {'provider', 'model'}
                   or not isinstance(row['provider'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', row['provider'])
                   or not isinstance(row['model'], str) or not _MODEL_NAME.fullmatch(row['model']) for row in routes)):
        raise ValueError('审稿服务策略格式不正确')
    return value


def _worker_provider_id(operator_provider):
    """运营配置里的接入名 → 员工工作区里的接入标识：worker-settings.py 先生成代理接入标识，_config 再取其摘要。"""
    destination = "provider-" + hashlib.sha256(operator_provider.encode()).hexdigest()[:24]
    return "studio-model-" + hashlib.sha256(destination.encode()).hexdigest()[:16]


def _review_route(config, policy, timeout=_REVIEW_TIMEOUT, fallback_timeout=_REVIEW_FALLBACK_TIMEOUT, *, is_operator=False):
    """策略里本账号当前已启用、已授权的接入按顺序组成审稿/提取路由；一项都不可用时返回 None。"""
    providers = config.get("providers") or {}
    identities = _provider_identities(config)
    entries = []
    for row in policy['routes']:
        identifier = _resolve_policy_provider_id(providers, row['provider'], is_operator=is_operator, identities=identities)
        node = _provider_aux_node(identifier, providers.get(identifier), row['model']) if identifier else None
        if node is not None:
            entries.append(node)
    if not entries:
        return None
    primary, *backups = entries
    return {**primary, "timeout": timeout, "transient_retries": 0,
            "extra_body": {"reasoning_effort": policy.get('reasoning_effort', 'low')},
            "fallback_chain": [{**entry, "timeout": fallback_timeout} for entry in backups]}


def _config_default_model(config):
    """按 runtime_provider 语义提取默认 (provider, model)，兼容 model 为字符串、字典及 default 为字典形态。"""
    model_cfg = config.get("model") if isinstance(config, dict) else None
    if isinstance(model_cfg, str):
        return "", model_cfg.strip()
    if not isinstance(model_cfg, dict):
        return "", ""
    provider = model_cfg.get("provider")
    default = model_cfg.get("default")
    if not default and model_cfg.get("model"):
        default = model_cfg.get("model")
    if isinstance(default, dict):
        nested_model = default.get("model") or default.get("default") or ""
        nested_provider = default.get("provider") or ""
        default = nested_model
        if not provider and nested_provider:
            provider = nested_provider
    clean_provider = provider.strip().removeprefix("custom:") if isinstance(provider, str) else ""
    clean_model = default.strip() if isinstance(default, str) else ""
    return clean_provider, clean_model


def _provider_aux_node(identifier, entry, model):
    """校验单个辅助路由候选并构造标准节点（强制校验启用状态与字符串模型白名单，绝不写入明文 api_key）。"""
    if not isinstance(identifier, str) or not identifier or not isinstance(entry, dict) or entry.get("enabled") is False:
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    models = entry.get("models") or {}
    if not isinstance(models, (dict, list)) or model not in models:
        return None
    connection = {
        "base_url": entry.get("base_url"),
        "key_env": entry.get("key_env"),
        "api_mode": entry.get("transport") or entry.get("api_mode"),
    }
    if not all(connection.values()):
        return None
    return {"provider": identifier, "model": model, **connection}


def _provider_default_model(entry):
    """从已启用接入中选取有效默认模型名（兼容 list 与 dict 两种 models 形态）。"""
    if not isinstance(entry, dict):
        return None
    models = entry.get("models") or {}
    if isinstance(models, dict):
        names = list(models.keys())
    elif isinstance(models, list):
        names = [m for m in models if isinstance(m, str) and m]
    else:
        names = []
    if not names:
        return None
    preferred = entry.get("model")
    return preferred if isinstance(preferred, str) and preferred in names else names[0]


def _aux_fallback_routes(config, home, *, policy=None, compression_route=None, max_entries=3):
    """按优先级收集账号内当前已授权且已启用的多路辅助后备路由。

    优先跨接入分散（第一轮先选不同 provider，仍有余位再补同接入次选模型）；所有候选必须通过
    当前 providers 的启用与模型白名单校验，被停用、移除或撤下模型的接入绝不重新放回备用链。
    """
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    identities = _provider_identities(config)
    is_operator = Path(home).parent.name == "profiles"
    default_provider, default_model = _config_default_model(config)
    candidates = []
    seen_pairs = set()

    def _collect(identifier, model):
        if not identifier or not model:
            return
        node = _provider_aux_node(identifier, providers.get(identifier), model)
        if node is None:
            return
        key = (node["provider"], node["model"])
        if key not in seen_pairs:
            seen_pairs.add(key)
            candidates.append(node)

    # 1. 优先复用审稿策略中本账号当前已授权且已启用的路由。
    active_policy = policy if policy is not None else _review_policy(home)
    if isinstance(active_policy, dict):
        for row in active_policy.get("routes") or []:
            pid = _resolve_policy_provider_id(providers, row["provider"], is_operator=is_operator, identities=identities)
            _collect(pid, row["model"])

    # 2. 其次复用已校验的压缩路由（先非默认接入，防默认接入单点 401 牵连全局）。
    comp = compression_route if isinstance(compression_route, dict) else (config.get("auxiliary") or {}).get("compression")
    if isinstance(comp, dict):
        comp_candidates = [(comp.get("provider"), comp.get("model"))]
        for item in comp.get("fallback_chain") or []:
            if isinstance(item, dict):
                comp_candidates.append((item.get("provider"), item.get("model")))
        for pid, model in comp_candidates:
            if pid and pid != default_provider:
                _collect(pid, model)

    # 3. 补充账号内其他已启用的非默认接入，保证无策略文件时同样具备跨接入冗余。
    for pid, entry in providers.items():
        if pid == default_provider or not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        _collect(pid, _provider_default_model(entry))

    # 4. 最后补入账号默认模型（严格经由当前 providers 校验，已停用/已移除/模型已撤下时直接跳过）。
    if default_provider and default_model:
        _collect(default_provider, default_model)

    # 两轮选取：先尽量安排不同接入，仍有空位再补同接入次选模型，防止单接入占满全部后备位。
    routes = []
    seen_providers = set()
    deferred = []
    for node in candidates:
        if len(routes) >= max_entries:
            break
        if node["provider"] not in seen_providers:
            seen_providers.add(node["provider"])
            routes.append(node)
        else:
            deferred.append(node)
    for node in deferred:
        if len(routes) >= max_entries:
            break
        routes.append(node)
    return routes


_TITLE_MANAGED_ROUTE_KEYS = frozenset({
    "provider", "model", "base_url", "api_key", "key_env", "api_mode", "transport",
    "fallback_chain", "transient_retries",
})


def _title_generation_route(config, home, *, compression_route=None, existing=None):
    """标题生成优先跟随当前会话已连通主模型（auto），不可用时再走账号内健康多路备用；
    同步时仅接管路由与语言字段，清理旧固定连接，完整保留 enabled/model_upgrade_enabled/timeout 等独立控制项。"""
    preserved = {
        k: v for k, v in (existing.items() if isinstance(existing, dict) else ())
        if k not in _TITLE_MANAGED_ROUTE_KEYS
    }
    return {
        **preserved,
        "provider": "auto",
        "language": "简体中文",
        "prefer_fast_model": False,
        "transient_retries": 0,
        "fallback_chain": _aux_fallback_routes(config, home, compression_route=compression_route),
    }


_VISION_MANAGED_ROUTE_KEYS = frozenset({
    "provider", "model", "base_url", "api_key", "key_env", "api_mode", "transport",
    "fallback_chain", "transient_retries", "reasoning_effort", "max_tokens",
})
_VISION_NON_MULTIMODAL_TOKENS = (
    "-image", "seedream", "wan2", "flux", "dall-e",
    "embed", "rerank", "tts", "whisper", "asr", "-coder",
)
_VISION_MULTIMODAL_PREFIXES = (
    "qwen3.8", "qwen4", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "qwen3-vl",
    "doubao-seed-2", "doubao-1-5-vision", "doubao-vision",
    "gemini-", "claude-3", "claude-4", "claude-sonnet", "claude-opus", "claude-haiku",
    "gpt-4o", "gpt-4.1", "gpt-5", "gpt-6",
    "grok-2-vision", "grok-4", "pixtral", "internvl",
)


def _is_multimodal_vision_model(model: str) -> bool:
    """判定模型名是否为支持图片输入的对话多模态模型（排除纯文本推理、代码及文生图专用模型）。"""
    if not isinstance(model, str) or not model.strip():
        return False
    slug = model.strip().lower().rsplit("/", 1)[-1]
    if any(tok in slug for tok in _VISION_NON_MULTIMODAL_TOKENS):
        return False
    if slug.startswith(("deepseek-", "qwq", "codestral")):
        return False
    if slug.startswith("glm-"):
        return "v" in slug or "vision" in slug
    return slug.startswith(_VISION_MULTIMODAL_PREFIXES)


def _iter_provider_models(entry) -> list[str]:
    if not isinstance(entry, dict):
        return []
    models = entry.get("models") or {}
    if isinstance(models, dict):
        names = [m for m in models.keys() if isinstance(m, str) and m]
    elif isinstance(models, list):
        names = [m for m in models if isinstance(m, str) and m]
    else:
        names = []
    preferred = entry.get("model")
    if isinstance(preferred, str) and preferred in names:
        return [preferred, *[m for m in names if m != preferred]]
    return names


def _vision_model_rank(entry, model: str, site_id: str) -> tuple[int, int]:
    """为多模态看图候选排序：优先国内官方 chat_completions 多模态快速模型，其次常规 chat_completions，最后 responses/codex2api。"""
    slug = model.strip().lower().rsplit("/", 1)[-1]
    api_mode = str(entry.get("transport") or entry.get("api_mode") or "").strip().lower()
    is_chat = api_mode == "chat_completions"
    if is_chat and (site_id in {"bailian", "volcengine"} or slug.startswith("doubao-seed-2")):
        if slug.startswith(("qwen3.8-flash", "qwen-vl", "qwen2.5-vl", "qwen3-vl")):
            return (0, 0)
        if slug.startswith("doubao-seed-2"):
            return (0, 1)
        return (0, 2)
    if is_chat and site_id != "codex2api":
        sub = 0 if ("flash" in slug and "-high" not in slug) else 1
        return (1, sub)
    return (2, 0 if is_chat else 1)


def _vision_route(config, home, *, compression_route=None, existing=None):
    """为看图工具构建独立多模态主路由 + 跨站点/跨接入多模态备用链：
    即使员工当前对话选择了纯文本模型（如 DeepSeek）或账号默认主接入停在旧 responses 中转，
    看图仍稳定落到已启用的健康多模态通道并支持跨接入故障转移。"""
    preserved = {
        k: v for k, v in (existing.items() if isinstance(existing, dict) else ())
        if k not in _VISION_MANAGED_ROUTE_KEYS
    }
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    identities = _provider_identities(config)
    scored: list[tuple[tuple[int, int, int], str, dict]] = []
    idx = 0
    for pid, entry in providers.items():
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        site_id = _provider_site_id(entry, identities.get(pid))
        for model in _iter_provider_models(entry):
            if not _is_multimodal_vision_model(model):
                continue
            node = _provider_aux_node(pid, entry, model)
            if node is None:
                continue
            tier, sub = _vision_model_rank(entry, model, site_id)
            scored.append(((tier, sub, idx), site_id or pid, node))
            idx += 1
    scored.sort(key=lambda row: row[0])

    selected: list[dict] = []
    seen_providers: set[str] = set()
    seen_sites: set[str] = set()
    deferred: list[tuple[str, dict]] = []
    for _rank, site_key, node in scored:
        if len(selected) >= 4:
            break
        if node["provider"] not in seen_providers and site_key not in seen_sites:
            seen_providers.add(node["provider"])
            seen_sites.add(site_key)
            selected.append(node)
        else:
            deferred.append((site_key, node))
    for _site_key, node in deferred:
        if len(selected) >= 4:
            break
        if node["provider"] not in seen_providers:
            seen_providers.add(node["provider"])
            selected.append(node)
    for _site_key, node in deferred:
        if len(selected) >= 4:
            break
        if node not in selected:
            selected.append(node)

    default_timeout = preserved.get("timeout", 45)
    if not selected:
        return {
            **preserved,
            "provider": "auto",
            "reasoning_effort": "none",
            "timeout": default_timeout,
            "max_tokens": 1200,
            "transient_retries": 0,
            "fallback_chain": _aux_fallback_routes(config, home, compression_route=compression_route),
        }
    primary, *backups = selected
    return {
        **preserved,
        **primary,
        "reasoning_effort": "none",
        "timeout": default_timeout,
        "max_tokens": 1200,
        "transient_retries": 0,
        "fallback_chain": [dict(item) for item in backups],
    }


_FAST_EXTRACT_MODELS = (
    "qwen3.8-flash",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
    "gpt-4o-mini",
    "gpt-5-mini",
)
_FAST_EXTRACT_NON_TEXT_SUBSTRINGS = (
    "image", "seedream", "wan2", "flux", "dall-e",
    "embed", "rerank", "whisper", "video", "audio",
    "realtime", "transcribe", "moderation",
)
_FAST_EXTRACT_NON_TEXT_SEGMENTS = frozenset({"tts", "asr"})
_FAST_EXTRACT_SEGMENTS = frozenset({"flash", "mini", "nano", "lite", "haiku"})


def _is_text_extract_model(model: str) -> bool:
    """判定模型是否为可用于文本要求提取的对话文本模型（排除图片、嵌入、重排、语音、视频等非文本模型）。"""
    slug = str(model or "").strip().lower().rsplit("/", 1)[-1]
    if not slug:
        return False
    segments = [seg for seg in re.split(r"[^a-z0-9]+", slug) if seg]
    return not (
        any(tok in slug for tok in _FAST_EXTRACT_NON_TEXT_SUBSTRINGS)
        or any(seg in _FAST_EXTRACT_NON_TEXT_SEGMENTS for seg in segments)
    )


def _fast_extract_candidate(node):
    """判定路由节点是否适合承担轻量后台要求提取（按完整型号或独立型号段识别，排除非文本及 gemini 子串误伤）。"""
    model = str((node or {}).get("model") or "").strip().lower().rsplit("/", 1)[-1]
    if not _is_text_extract_model(model):
        return False
    segments = [seg for seg in re.split(r"[^a-z0-9]+", model) if seg]
    return model in _FAST_EXTRACT_MODELS or any(seg in _FAST_EXTRACT_SEGMENTS for seg in segments)


def _text_extract_fallback_routes(config, home, *, policy=None, compression_route=None, exclude=None, max_entries=3):
    """为后台要求提取构造纯文本备用链：排除全部非文本模型，优先跨接入分散，允许常规文本模型兜底。"""
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    default_provider, _default_model = _config_default_model(config)
    excluded = set(exclude or ())
    raw_pool = _aux_fallback_routes(config, home, policy=policy, compression_route=compression_route, max_entries=12)
    candidates = []
    seen_pairs = set(excluded)

    def _add(node):
        if not node or not _is_text_extract_model(node.get("model")):
            return
        key = (node["provider"], node["model"])
        if key not in seen_pairs:
            seen_pairs.add(key)
            candidates.append(node)

    for row in raw_pool:
        _add(row)
    # 若某接入默认模型为非文本模型，仍扫描其已授权的其他文本模型补足备用链。
    for pid, entry in providers.items():
        if pid == default_provider or not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        for model in _iter_provider_models(entry):
            if _is_text_extract_model(model):
                _add(_provider_aux_node(pid, entry, model))
    if default_provider and isinstance(providers.get(default_provider), dict):
        for model in _iter_provider_models(providers[default_provider]):
            if _is_text_extract_model(model):
                _add(_provider_aux_node(default_provider, providers[default_provider], model))

    selected = []
    seen_providers = set()
    deferred = []
    for node in candidates:
        if len(selected) >= max_entries:
            break
        if node["provider"] not in seen_providers:
            seen_providers.add(node["provider"])
            selected.append(node)
        else:
            deferred.append(node)
    for node in deferred:
        if len(selected) >= max_entries:
            break
        selected.append(node)
    return selected


def _fast_extract_candidates(config, *, compression_route=None):
    """扫描当前全部已启用接入下的全部已授权模型，按“非默认接入优选 → 预设快模型序 → 默认接入快模型”排序。"""
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    default_provider, _default_model = _config_default_model(config)
    seen_pairs = set()
    ordered_nodes = []

    def _collect(pid, model):
        if not pid or not model:
            return
        node = _provider_aux_node(pid, providers.get(pid), model)
        if node is None or not _fast_extract_candidate(node):
            return
        key = (node["provider"], node["model"])
        if key not in seen_pairs:
            seen_pairs.add(key)
            ordered_nodes.append(node)

    # 1. 先检查已校验压缩路由里的非默认接入，保证高可用通道优先。
    comp = compression_route if isinstance(compression_route, dict) else (config.get("auxiliary") or {}).get("compression")
    if isinstance(comp, dict):
        comp_pairs = [(comp.get("provider"), comp.get("model"))]
        for item in comp.get("fallback_chain") or []:
            if isinstance(item, dict):
                comp_pairs.append((item.get("provider"), item.get("model")))
        for pid, model in comp_pairs:
            if pid and pid != default_provider:
                _collect(pid, model)

    # 2. 遍历全部已启用非默认接入的所有已授权模型（不受常规备用链 3 项截断限制）。
    for pid, entry in providers.items():
        if pid == default_provider or not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        for model in _iter_provider_models(entry):
            _collect(pid, model)

    # 3. 遍历默认接入的全部已授权模型（覆盖同接入下默认重型模型 + 授权快模型，如 gpt-6.2-astra + gpt-5-mini）。
    if default_provider and isinstance(providers.get(default_provider), dict):
        for model in _iter_provider_models(providers[default_provider]):
            _collect(default_provider, model)

    def _rank(item):
        idx, node = item
        slug = str(node["model"]).strip().lower().rsplit("/", 1)[-1]
        is_default = 1 if node["provider"] == default_provider else 0
        if slug in _FAST_EXTRACT_MODELS:
            return (is_default, 0, _FAST_EXTRACT_MODELS.index(slug), idx)
        return (is_default, 1, 0, idx)

    return [node for _, node in sorted(enumerate(ordered_nodes), key=_rank)]


def _extract_reasoning_effort(config, node):
    """按目标模型已声明的 supported_efforts 选择低思考档位；明确声明空列表时省略该字段。"""
    providers = config.get("providers") if isinstance(config.get("providers"), dict) else {}
    entry = providers.get((node or {}).get("provider"))
    models = entry.get("models") if isinstance(entry, dict) else None
    meta = models.get(node.get("model")) if isinstance(models, dict) else None
    if isinstance(meta, dict) and isinstance(meta.get("supported_efforts"), (list, tuple)):
        supported = [str(item).strip().lower() for item in meta["supported_efforts"] if isinstance(item, str) and item.strip()]
        if not supported:
            return None
        for preferred in ("low", "minimal", "none"):
            if preferred in supported:
                return preferred
        return supported[0]
    return "low"


def _plugin_aux(config, home, *, compression_route=None):
    """为员工工作区与运营账号统一构建全部剧本插件后台辅助任务路由（清空全部接入时也重设为空链 auto）。"""
    if not isinstance(config, dict):
        return {}
    is_operator = Path(home).parent.name == "profiles"
    policy = _review_policy(home)
    fallbacks = _aux_fallback_routes(config, home, policy=policy, compression_route=compression_route)
    tasks = {task: {"provider": "auto", "fallback_chain": [dict(row) for row in fallbacks]} for task in _PLUGIN_AUX_TASKS}
    # 没有策略接入时，审稿和提取仍不重试同接入；后台要求整理优先直连已授权快模型（任务级低思考、30 秒超时），
    # 避免跟随重型思考主模型每轮白等 60 秒超时后再切备用，同时让 Chat Completions 与 Responses 各自正确映射思考强度。
    for task in _POLICY_TASKS:
        tasks[task]["transient_retries"] = 0
    if not policy:
        fast_candidates = _fast_extract_candidates(config, compression_route=compression_route)
        if fast_candidates:
            fast_primary = fast_candidates[0]
            text_backups = _text_extract_fallback_routes(
                config,
                home,
                policy=policy,
                compression_route=compression_route,
                exclude={(fast_primary["provider"], fast_primary["model"])},
                max_entries=3,
            )
            fast_backups = [{**row, "timeout": _EXTRACT_FALLBACK_TIMEOUT} for row in text_backups]
            effort = _extract_reasoning_effort(config, fast_primary)
            extract_route = {
                **fast_primary,
                "timeout": _EXTRACT_TIMEOUT,
                "transient_retries": 0,
                "fallback_chain": fast_backups,
            }
            if effort is not None:
                extract_route["reasoning_effort"] = effort
            tasks[_EXTRACT_TASK] = extract_route
        else:
            tasks[_EXTRACT_TASK]["fallback_chain"] = _text_extract_fallback_routes(
                config, home, policy=policy, compression_route=compression_route, max_entries=3
            )
    for task, (timeout, fallback_timeout) in _POLICY_TASKS.items():
        routed = _review_route(config, policy, timeout, fallback_timeout, is_operator=is_operator) if policy else None
        if routed:
            tasks[task] = routed
    return tasks


def _config(home, inference):
    from hermes_cli.config import DEFAULT_CONFIG

    route = {"provider": _PROVIDER, "model": inference["model"], "base_url": inference["base_url"],
             "key_env": _TOKEN_ENV, "api_mode": inference["api_mode"], "fallback_chain": []}
    auxiliary = {name: dict(route) for name, default in DEFAULT_CONFIG["auxiliary"].items()
                 if isinstance(default, dict) and "provider" in default}
    auxiliary["background_review"]["enabled"] = False
    # 压缩独立使用账号内已批准的模型及当前代理凭据，重建进程后不会沿用旧连接。
    summary_model = next(
        (name for name in ("gpt-6.2-sol", "gpt-6.1-sol") if name in inference["models"]),
        inference["model"],
    )
    auxiliary['compression'].update(model=summary_model, timeout=600, no_progress_timeout=180,
                                    reasoning_effort='low', allow_main_model_fallback=False)
    fallback = next((model for model in inference['models'] if model != summary_model), None)
    if fallback:
        auxiliary['compression']['fallback_chain'] = [{
            **route, 'model': fallback, 'timeout': 600, 'no_progress_timeout': 180, 'reasoning_effort': 'low',
        }]
    providers = {_PROVIDER: {
        "base_url": inference["base_url"], "key_env": _TOKEN_ENV,
        "transport": inference["api_mode"],
        "models": {name: inference['model_metadata'].get(name, {}) for name in inference['models']} if inference.get('model_metadata') else inference['models'],
        "discover_models": False,
    }}
    provider_identities = {}
    if inference.get("operator_id") or inference.get("site_id"):
        provider_identities[_PROVIDER] = {
            **({"operator_id": inference["operator_id"]} if inference.get("operator_id") else {}),
            **({"site_id": inference["site_id"]} if inference.get("site_id") else {}),
        }
    image_provider = _PROVIDER if inference.get("image_model") else ""
    image_model = inference.get("image_model", "")
    image_endpoints = {_PROVIDER: {"model": image_model, "models": inference.get("image_models", [])}}
    for entry in inference.get("providers", []):
        identifier = "studio-model-" + hashlib.sha256(entry["id"].encode()).hexdigest()[:16]
        providers[identifier] = {
            "name": entry["name"], "base_url": entry["base_url"], "key_env": _TOKEN_ENV,
            "transport": entry["api_mode"],
            "models": {name: entry['model_metadata'].get(name, {}) for name in entry['models']} if entry.get('model_metadata') else entry['models'],
            "discover_models": False,
        }
        if entry.get("operator_id") or entry.get("site_id"):
            provider_identities[identifier] = {
                **({"operator_id": entry["operator_id"]} if entry.get("operator_id") else {}),
                **({"site_id": entry["site_id"]} if entry.get("site_id") else {}),
            }
        image_endpoints[identifier] = {"model": entry.get("image_model", ""), "models": entry.get("image_models", [])}
        if not image_model and entry.get("image_model"):
            image_provider, image_model = identifier, entry["image_model"]
    toolsets = ["jubao_drama", "skills", "todo", "memory", "session_search", "clarify", "delegation", "no_mcp", *(["image_gen"] if image_model else [])]
    config = {
        "model": {"provider": _PROVIDER, "default": inference["model"], "base_url": inference["base_url"],
                  "api_mode": inference["api_mode"]},
        "model_catalog": {"enabled": False},
        "providers": providers,
        "fallback_providers": [], "auxiliary": auxiliary,
        "image_gen": {"provider": "openai", "openai": {"provider": image_provider, "model": image_model}, "studio_endpoints": image_endpoints},
        "studio_security": {
            "restricted": True,
            "require_agent_invocation": True,
            **({"provider_identities": provider_identities} if provider_identities else {}),
        },
        "platform_toolsets": {platform: list(toolsets) for platform in ("cli", "web", "tui", "desktop")},
        "toolsets": list(toolsets),
        "tools": {"tool_search": {"enabled": "off"}},
        "agent": {"disabled_toolsets": list(_DENIED_TOOLSETS), "coding_context": "off", "max_verify_nudges": _MAX_VERIFY_NUDGES,
                  "reasoning_overrides": {name: detail['default_reasoning_effort'] for source in [inference, *inference.get('providers', [])] for name, detail in source.get('model_metadata', {}).items() if detail.get('default_reasoning_effort')},
                  "environment_probe": False, "bot_mode_protocol": False},
        "delegation": {"max_spawn_depth": 1, "max_concurrent_children": 2,
                       "orchestrator_enabled": False, "subagent_auto_approve": False,
                       "inherit_mcp_toolsets": False, "worktree_isolation": False,
                       "prefix_stagger_seconds": 8.0,
                       "fallback_providers": []},
        "terminal": {"backend": "local", "cwd": str(home / "workspace")},
        "database": dict(_WORKER_DATABASE),
        "sessions": dict(_STUDIO_SESSIONS),
        "compression": dict(_COMPRESSION),
        "attachments": {"storage": "hermes-home"},
        "plugins": {"enabled": ["jubao-drama"], "entries": {"jubao-drama": {"llm": {
            "allow_provider_override": False, "allow_model_override": False,
            "allow_profile_override": False, "allow_agent_id_override": False, "allow_task_override": False}}}},
        "skills": {"project_discovery": False, "auto_load": [], "inline_shell": False},
        # 员工与运营工作区仅开启编剧个人画像 USER.md，关闭全局笔记 MEMORY.md 以防单剧设定跨剧污染。
        "memory": dict(_MEMORY),
        "onboarding": {"profile_build": "off"},
        "curator": {"enabled": False}, "approvals": {"mode": "manual"},
        "display": {"language": "zh", "show_reasoning": False},
    }
    preference = _existing_summary_preference(home)
    route = _summary_route(config, preferred_provider=_summary_policy(home),
                           current_provider=preference.get('provider'), current_model=preference.get('model', ''))
    if route is None:
        route = _validated_fallback_compression_route(config, existing_preference=preference)
    if route:
        config["auxiliary"]["compression"] = route
    config["auxiliary"]["title_generation"] = _title_generation_route(config, home, compression_route=route)
    config["auxiliary"]["vision"] = _vision_route(config, home, compression_route=route)
    config["auxiliary"].update(_plugin_aux(config, home, compression_route=route))
    return config


def _worker_home(name, workers_root):
    if not isinstance(name, str) or not re.fullmatch(r"studio-[a-f0-9]{20}", name):
        raise ValueError("账号工作区标识不正确")
    from hermes_constants import get_default_hermes_root
    root = Path(workers_root) if workers_root is not None else get_default_hermes_root() / "studio-workers"
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("创作运行目录不正确")
    return root / name


def _write_proxy_token(home, token):
    descriptor, temporary = tempfile.mkstemp(prefix=".proxy-", dir=home)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(_TOKEN_ENV + "=" + token + "\n")
        os.replace(temporary, home / ".env")
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _directory_fd(path):
    """从根逐级打开目录，父目录链接也不能把运营进程引向别处。"""
    if not path.is_absolute() or ".." in path.parts or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("创作目录无法安全访问")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _file_identity(directory, filename):
    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("创作配置必须是独立普通文件，不能是链接")
    return info.st_dev, info.st_ino


def _read_restricted_marker(directory):
    from utils import fast_safe_load

    identities = {name: _file_identity(directory, name) for name in ("config.yaml", ".env")}
    descriptor = os.open("config.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != identities["config.yaml"]:
            raise ValueError("创作配置已经变化，无法轮换")
        text = handle.read(131073)
    if len(text) > 131072:
        raise ValueError("创作配置超出允许范围")
    existing = fast_safe_load(text)
    security = existing.get("studio_security") if isinstance(existing, dict) else None
    if not isinstance(security, dict) or security.get("restricted") is not True:
        raise ValueError("不能为未受限账号配置创作代理")
    return identities


def _assert_home_binding(home, parent_fd, home_fd):
    with _directory_fd(home.parent) as current:
        before, after = os.fstat(parent_fd), os.fstat(current)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("创作目录父级已经变化")
    current = os.stat(home.name, dir_fd=parent_fd, follow_symlinks=False)
    bound = os.fstat(home_fd)
    if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (bound.st_dev, bound.st_ino):
        raise ValueError("账号创作目录已经变化")


def provision(name: str, inference=None, workers_root=None) -> dict:
    inference = _inference_route(inference)
    from hermes_cli.config import atomic_config_replace

    home = _worker_home(name, workers_root)
    root = home.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = root.resolve(strict=True)
    home = root / name
    if home.exists() or home.is_symlink():
        raise FileExistsError("账号创作运行目录已存在，不能覆盖")
    staging = Path(tempfile.mkdtemp(prefix=".creating-", dir=root))
    try:
        for folder in ("workspace", "attachments", "skills", "plugins"):
            (staging / folder).mkdir(mode=0o700)
        atomic_config_replace(staging / "config.yaml", _config(home, inference))
        (staging / "config.yaml").chmod(0o600)
        _write_proxy_token(staging, inference["token"])
        # 仅复制本仓库审读过的代码与固定规则；源运营账号的任何安装目录都不读取。
        for relative in _plugin_files():
            source = _PLUGIN_SOURCE / relative
            if source.is_symlink() or not source.is_file():
                raise ValueError("创作能力文件缺失或不可信")
            target = staging / "plugins" / "jubao-drama" / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            source_stat = source.lstat()
            shutil.copyfile(source, target)
            target.chmod(0o600)
            os.utime(target, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        soul_source = _PLUGIN_SOURCE / "SOUL.md"
        soul_stat = soul_source.lstat()
        shutil.copyfile(soul_source, staging / "SOUL.md")
        (staging / "SOUL.md").chmod(0o600)
        os.utime(staging / "SOUL.md", ns=(soul_stat.st_atime_ns, soul_stat.st_mtime_ns))
        from hermes_cli.profiles import NO_BUNDLED_SKILLS_MARKER
        (staging / NO_BUNDLED_SKILLS_MARKER).write_text("创作账号不启用通用技能。\n", encoding="utf-8")
        os.rename(staging, home)
    except BaseException:
        shutil.rmtree(staging)
        raise
    return {"profile": name, "name": name, "home": str(home)}


def refresh_inference(name: str, inference, workers_root=None) -> dict:
    """刷新账号模型连接，保留稿件与状态；已有代理凭证不变时无需重启进程。"""
    inference = _inference_route(inference)
    home = _worker_home(name, workers_root)
    from hermes_cli.config import atomic_config_replace

    with _directory_fd(home.parent) as parent_fd, _directory_fd(home) as home_fd:
        _assert_home_binding(home, parent_fd, home_fd)
        identities = _read_restricted_marker(home_fd)
        # canonical writer 会保留既有链接，因此只让它操作员工无权写入的全新父级临时目录。
        # 员工配置不是产品内的可编辑资料；重建固定配置，不能继承未知命令、插件或环境字段。
        staging = Path(tempfile.mkdtemp(prefix=".refresh-", dir=home.parent))
        try:
            atomic_config_replace(staging / "config.yaml", _config(home, inference))
            (staging / "config.yaml").chmod(0o600)
            _write_proxy_token(staging, inference["token"])
            _assert_home_binding(home, parent_fd, home_fd)
            for filename, identity in identities.items():
                if _file_identity(home_fd, filename) != identity:
                    raise ValueError("创作配置已经变化，无法轮换")
            # renameat 不跟随目标链接；目录描述符将发布位置绑定到已验证的账号目录。
            for filename in ("config.yaml", ".env"):
                os.replace(staging / filename, filename, dst_dir_fd=home_fd)
            _assert_home_binding(home, parent_fd, home_fd)
            for filename in identities:
                _file_identity(home_fd, filename)
        finally:
            shutil.rmtree(staging)
    return {"profile": name, "name": name, "home": str(home)}


@contextmanager
def _relative_directory_fd(base_fd, relative_dir: Path):
    """基于已校验账号根目录描述符逐级打开子目录，避免对每个文件重复从系统根目录遍历。"""
    if ".." in relative_dir.parts or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("创作目录无法安全访问")
    parts = [part for part in relative_dir.parts if part not in ("", ".")]
    if not parts:
        yield base_fd
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(parts[0], flags, dir_fd=base_fd)
    try:
        for component in parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


# 进程内受控源文件字节缓存：避免多员工同步重复读同一源文件，目标文件始终逐字节实读核验。
_CAPABILITY_SOURCE_CACHE: dict[str, tuple[tuple[int, int, int, int, int], bytes]] = {}


def _read_capability_source(source: Path) -> bytes:
    st = source.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("创作能力文件缺失或不可信")
    sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    key = str(source)
    cached = _CAPABILITY_SOURCE_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    data = source.read_bytes()
    after = source.lstat()
    after_sig = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    if after_sig == sig:
        _CAPABILITY_SOURCE_CACHE[key] = (sig, data)
    return data


def _capability_matches_in_dir(directory, filename: str, source: Path) -> bool:
    """在已验证父目录描述符内校验目标文件权限、独立性与完整字节内容（绝不凭 mtime 跳过字节比对）。"""
    expected = _read_capability_source(source)
    try:
        identity = _file_identity(directory, filename)
        descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != identity):
                raise ValueError("创作能力文件已经变化，无法同步")
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != len(expected):
                matches = False
            else:
                matches = handle.read(len(expected) + 1) == expected
        if _file_identity(directory, filename) != identity:
            raise ValueError("创作能力文件已经变化，无法同步")
        return matches
    except FileNotFoundError:
        return False


def _capability_matches(home, relative, source):
    """从已验证目录读取目标，不能用内容相同绕过链接或权限检查。"""
    try:
        with _directory_fd(home / relative.parent) as directory:
            return _capability_matches_in_dir(directory, relative.name, source)
    except FileNotFoundError:
        return False


def sync_worker_capabilities(home) -> None:
    """仅在工作进程启动前更新受控能力文件；热更新模型配置不得调用此入口。"""
    home = Path(home)
    if _worker_home(home.name, home.parent) != home:
        raise ValueError("账号创作目录无效")
    files = [(relative, Path("plugins/jubao-drama") / relative) for relative in _plugin_files()]
    files.append(("SOUL.md", Path("SOUL.md")))
    with _directory_fd(home.parent) as parent_fd, _directory_fd(home) as home_fd:
        _assert_home_binding(home, parent_fd, home_fd)
        _read_restricted_marker(home_fd)
        changes = []
        grouped: dict[Path, list[tuple[str | Path, Path, Path]]] = {}
        # 先校验全部源文件和目标边界；后续文件不可信时，不得先更新前面的文件。
        for relative, target in files:
            source = _PLUGIN_SOURCE / relative
            if source.is_symlink() or not source.is_file():
                raise ValueError("创作能力文件缺失或不可信")
            grouped.setdefault(target.parent, []).append((relative, target, source))
        for parent_rel, items in grouped.items():
            try:
                with _relative_directory_fd(home_fd, parent_rel) as directory:
                    for relative, target, source in items:
                        if not _capability_matches_in_dir(directory, target.name, source):
                            changes.append((relative, target))
            except FileNotFoundError:
                for relative, target, _source in items:
                    changes.append((relative, target))
        if not changes:
            _assert_home_binding(home, parent_fd, home_fd)
            _remove_retired(home / "plugins" / "jubao-drama")
            staging = Path(tempfile.mkdtemp(prefix=".capabilities-", dir=home.parent))
            try:
                _sync_compression(home, home_fd, staging)
            finally:
                shutil.rmtree(staging)
            return
        staging = Path(tempfile.mkdtemp(prefix=".capabilities-", dir=home.parent))
        try:
            for index, (relative, _) in enumerate(changes):
                source = _PLUGIN_SOURCE / relative
                if source.is_symlink() or not source.is_file():
                    raise ValueError("创作能力文件缺失或不可信")
                target = staging / str(index)
                shutil.copyfile(source, target)
                target.chmod(0o600)
            for index, (_, relative) in enumerate(changes):
                _assert_home_binding(home, parent_fd, home_fd)
                (home / relative.parent).mkdir(mode=0o700, parents=True, exist_ok=True)
                with _directory_fd(home / relative.parent) as directory:
                    try:
                        _file_identity(directory, relative.name)
                    except FileNotFoundError:
                        pass
                    os.replace(staging / str(index), relative.name, dst_dir_fd=directory)
                    _file_identity(directory, relative.name)
            _assert_home_binding(home, parent_fd, home_fd)
            _remove_retired(home / "plugins" / "jubao-drama")
            _sync_compression(home, home_fd, staging)
        finally:
            shutil.rmtree(staging)


def sync_operator_capabilities(hermes_home) -> list[str]:
    """主后端启动前，把运营 profile 中已安装的业务插件对齐到当前发布代码。

    员工工作区每次启动都会同步能力文件，运营 profile（超级管理员沿用的 jubao-drama）此前只靠发布
    脚本拷贝，曾漏掉 vendor 下的守卫模块导致整个插件加载失败。这里只覆盖白名单文件、删除已退役文件，
    配置只对齐压缩策略、摘要模型与工具检索开关（与员工工作区一致），不改写 profile 自己的 SOUL 与其他配置。
    """
    root = Path(hermes_home)
    candidates = [root / "plugins" / "jubao-drama", *sorted((root / "profiles").glob("*/plugins/jubao-drama"))]
    synced = []
    for target in candidates:
        if target.is_symlink() or not target.is_dir():
            continue
        for relative in _plugin_files():
            source = _PLUGIN_SOURCE / relative
            if source.is_symlink() or not source.is_file():
                raise ValueError("创作能力文件缺失或不可信")
            destination = target / relative
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if destination.is_file() and not destination.is_symlink() and destination.read_bytes() == source.read_bytes():
                continue
            handle, temporary = tempfile.mkstemp(prefix=".sync-", dir=destination.parent)
            with os.fdopen(handle, "wb") as stream:
                stream.write(source.read_bytes())
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        _remove_retired(target)
        _align_operator_config(target.parents[1])
        synced.append(str(target))
    return synced


# 员工工作区关闭了 Hermes 的工具检索；运营 profile 未关闭时，剧本工具被藏在 tool_describe/tool_call
# 中转之后，每次调用多一到两轮往返，中转还会丢参数（实测 drama_agent_document 缺 action 报错）。
_TOOL_SEARCH = {"enabled": "off"}


def _align_operator_config(profile_home: Path) -> None:
    import hermes_yaml as yaml
    from hermes_cli.config import atomic_config_replace

    path = profile_home / "config.yaml"
    if path.is_symlink() or not path.is_file():
        return
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(config, dict):
        return
    route = _summary_route(config, preferred_provider=_summary_policy(profile_home))
    if route is None:
        route = _validated_fallback_compression_route(config)
    current = (config.get("auxiliary") or {}).get("compression") or {}
    summary_aligned = route is None or current == route
    effective_compression = route if route is not None else current
    existing_title = (config.get("auxiliary") or {}).get("title_generation")
    title_route = _title_generation_route(
        config, profile_home, compression_route=effective_compression, existing=existing_title,
    )
    title_aligned = existing_title == title_route
    existing_vision = (config.get("auxiliary") or {}).get("vision")
    vision_route = _vision_route(
        config, profile_home, compression_route=effective_compression, existing=existing_vision,
    )
    vision_aligned = existing_vision == vision_route
    plugin_aux = _plugin_aux(config, profile_home, compression_route=effective_compression)
    aux_aligned = all((config.get("auxiliary") or {}).get(task) == entry for task, entry in plugin_aux.items())
    tools = config.get("tools") if isinstance(config.get("tools"), dict) else {}
    search_aligned = (tools.get("tool_search") or {}) == _TOOL_SEARCH
    # 与员工工作区一致关闭 Hermes 的自我改进回顾与技能整理，并仅开启个人画像 USER.md。
    review = ((config.get("auxiliary") or {}).get("background_review") or {})
    reflection_aligned = review.get("enabled") is False and (config.get("curator") or {}).get("enabled") is False
    memory_aligned = config.get("memory") == _MEMORY
    verify_aligned = (config.get("agent") or {}).get("max_verify_nudges") == _MAX_VERIFY_NUDGES
    database = config.get("database") if isinstance(config.get("database"), dict) else {}
    database_aligned = all(database.get(k) == v for k, v in _OPERATOR_DATABASE.items())
    sessions_cfg = config.get("sessions") if isinstance(config.get("sessions"), dict) else {}
    sessions_aligned = all(sessions_cfg.get(k) == v for k, v in _STUDIO_SESSIONS.items())
    if (config.get("compression") == _COMPRESSION and summary_aligned and title_aligned and vision_aligned and aux_aligned
            and search_aligned and reflection_aligned and memory_aligned and verify_aligned
            and database_aligned and sessions_aligned):
        return
    config.setdefault("auxiliary", {}).setdefault("background_review", {})["enabled"] = False
    config["curator"] = {**(config.get("curator") or {}), "enabled": False}
    config["memory"] = dict(_MEMORY)
    config["compression"] = dict(_COMPRESSION)
    config.setdefault("agent", {})["max_verify_nudges"] = _MAX_VERIFY_NUDGES
    if not summary_aligned:
        config.setdefault("auxiliary", {})["compression"] = route
    config.setdefault("auxiliary", {})["title_generation"] = title_route
    config.setdefault("auxiliary", {})["vision"] = vision_route
    config.setdefault("auxiliary", {}).update(plugin_aux)
    config["tools"] = {**tools, "tool_search": dict(_TOOL_SEARCH)}
    config["database"] = {**database, **_OPERATOR_DATABASE}
    config["sessions"] = {**sessions_cfg, **_STUDIO_SESSIONS}
    staging = Path(tempfile.mkdtemp(prefix=".operator-config-", dir=profile_home))
    try:
        atomic_config_replace(staging / "config.yaml", config)
        (staging / "config.yaml").chmod(0o600)
        os.replace(staging / "config.yaml", path)
    finally:
        shutil.rmtree(staging)


def _sync_compression(home, home_fd, staging):
    """已有账号的固定配置在创建时生成；启动前将压缩、标题与插件辅助路由、长期记忆及数据库参数对齐到当前版本，其余独立控制项原样保留。"""
    import hermes_yaml as yaml
    from hermes_cli.config import atomic_config_replace

    identity = _file_identity(home_fd, "config.yaml")
    descriptor = os.open("config.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=home_fd)
    with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    if not isinstance(config, dict):
        return
    preference = _summary_policy(home)
    route = _summary_route(config, preferred_provider=preference)
    if route is None:
        route = _validated_fallback_compression_route(config)
    current = (config.get("auxiliary") or {}).get("compression") or {}
    summary_aligned = route is None or current == route
    effective_compression = route if route is not None else current
    existing_title = (config.get("auxiliary") or {}).get("title_generation")
    title_route = _title_generation_route(
        config, home, compression_route=effective_compression, existing=existing_title,
    )
    title_aligned = existing_title == title_route
    existing_vision = (config.get("auxiliary") or {}).get("vision")
    vision_route = _vision_route(
        config, home, compression_route=effective_compression, existing=existing_vision,
    )
    vision_aligned = existing_vision == vision_route
    plugin_aux = _plugin_aux(config, home, compression_route=effective_compression)
    aux_aligned = all((config.get("auxiliary") or {}).get(task) == entry for task, entry in plugin_aux.items())
    memory_aligned = config.get("memory") == _MEMORY
    verify_aligned = (config.get("agent") or {}).get("max_verify_nudges") == _MAX_VERIFY_NUDGES
    database = config.get("database") if isinstance(config.get("database"), dict) else {}
    database_aligned = all(database.get(k) == v for k, v in _WORKER_DATABASE.items())
    sessions_cfg = config.get("sessions") if isinstance(config.get("sessions"), dict) else {}
    sessions_aligned = all(sessions_cfg.get(k) == v for k, v in _STUDIO_SESSIONS.items())
    if (config.get("compression") == _COMPRESSION and summary_aligned and title_aligned and vision_aligned and aux_aligned
            and memory_aligned and verify_aligned and database_aligned and sessions_aligned):
        return
    config["compression"] = dict(_COMPRESSION)
    config["memory"] = dict(_MEMORY)
    config.setdefault("agent", {})["max_verify_nudges"] = _MAX_VERIFY_NUDGES
    config["database"] = {**database, **_WORKER_DATABASE}
    config["sessions"] = {**sessions_cfg, **_STUDIO_SESSIONS}
    if not summary_aligned:
        config.setdefault("auxiliary", {})["compression"] = route
    config.setdefault("auxiliary", {})["title_generation"] = title_route
    config.setdefault("auxiliary", {})["vision"] = vision_route
    config.setdefault("auxiliary", {}).update(plugin_aux)
    atomic_config_replace(staging / "config.yaml", config)
    (staging / "config.yaml").chmod(0o600)
    if _file_identity(home_fd, "config.yaml") != identity:
        raise ValueError("创作配置已经变化，无法同步压缩策略")
    os.replace(staging / "config.yaml", "config.yaml", dst_dir_fd=home_fd)


if __name__ == "__main__":
    try:
        payload = sys.stdin.read(65537)
        if len(payload) > 65536:
            raise ValueError("代理配置过长")
        action = refresh_inference if sys.argv[2:] == ["--refresh"] else provision
        if sys.argv[2:] and sys.argv[2:] != ["--refresh"]:
            raise ValueError("未知账号操作")
        print(json.dumps(action(sys.argv[1], inference=json.loads(payload)), ensure_ascii=False))
    except Exception:
        print("人员工作区创建失败。", file=sys.stderr)
        sys.exit(1)
