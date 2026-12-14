"""插件技能内部参考文件路径安全校验与确定性归一化。

模型在跨轮调用 ``skill_view`` 读取分节参考资料时，常出现四类相对路径拼接偏差：
1. 将旧版 ``library/xigua/08/05.md`` 与标准 ``references/xigua/08/05.md`` 或省略前缀的 ``xigua/08/05.md`` 混用；
2. 按《西瓜出品》首篇原文中的英文单文件名（如 ``references/genre-frameworks-unified.md``）读取拆分后的专题；
3. 读取 ``references/``、``platforms/``、``agents/`` 下文档时多加或省略 ``references/`` 前缀，或附带 ``:行号`` / ``#锚点``；
4. 读取 ``references/modules/*``、``references/upstream/*``、``references/shuorenhua``、``vendor/*`` 子模块文档时，
   直接传入子模块内部相对路径或将 ``source-SKILL.md`` 写为 ``SKILL.md``。

执行链路分为两道守卫：
- ``tool_execution``（位于 ``security.tool_execution`` 之后、``market.tool_execution`` 之前）：
  先区分不安全路径与普通未找到路径——对越界跳转、绝对路径、``scripts/`` 目录及任意层级符号链接直接终止拒绝；
  仅将通过逐级目录边界校验的标准相对路径交给市场规则。
- ``enforce_canonical_boundary``（位于 ``market.tool_execution`` 之后、底层读取之前）：
  对市场改写后的最终路径再次执行同一目录边界与无符号链接校验，并过滤未找到提示中的脚本与链接项。
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re

from tools.path_security import has_traversal_component, validate_within_dir


_PLUGIN_ROOT = Path(__file__).resolve().parent
_SKILL_NAME_RE = re.compile(r"jubao-(?:agent|skill)-[a-z0-9-]+")
_LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:[-,]\d+)*|#[^\s/]+)$")
_XIGUA_SHORT_RE = re.compile(r"^\d{2}/(?:index|\d{2})\.md$")
_FORBIDDEN_PARTS = frozenset({"scripts", "__pycache__"})

# 《西瓜出品》总目录（references/xigua/index.md）登记的 18 个原作者英文专题标识。
_XIGUA_TOPIC_SLUGS = {
    "writing-process": "01",
    "advanced-plot-techniques": "02",
    "anti-ai-writing": "03",
    "character-design": "04",
    "dialogue-mastery": "05",
    "emotional-arc-design": "06",
    "expectation-techniques": "07",
    "genre-frameworks-unified": "08",
    "genre-opening-database": "09",
    "hook-techniques": "10",
    "micro-innovation": "11",
    "opening-design": "12",
    "outline-arrangement": "13",
    "quality-checklist": "14",
    "reversal-toolkit": "15",
    "story-structure": "16",
    "style-modules": "17",
    "writer-psychology": "18",
}


def _blocked_file(message: str, file_path: str) -> str:
    return json.dumps(
        {
            "success": False,
            "error": message,
            "blocked_reason": "unsafe_skill_file_path",
            "file": file_path,
            "retryable": False,
        },
        ensure_ascii=False,
    )


def _resolve_active_skill_entry(bare_skill: str) -> tuple[Path | None, Path | None]:
    """优先从当前账号作用域的 PluginManager 解析实际注册的技能主文件与目录，确保与底层 skill_view 完全同源。"""
    qualified = f"jubao-drama:{bare_skill}"
    try:
        from hermes_cli.plugins import discover_plugins, get_plugin_manager

        discover_plugins()
        skill_md = get_plugin_manager().find_plugin_skill(qualified)
        if skill_md is not None:
            md_path = Path(skill_md)
            return md_path.parent, md_path
    except Exception:
        pass
    try:
        from hermes_constants import get_hermes_home

        scoped = Path(get_hermes_home()) / "plugins" / "jubao-drama" / "skills" / bare_skill
        if scoped.exists() or scoped.is_symlink():
            return scoped, scoped / "SKILL.md"
    except Exception:
        pass
    fallback = _PLUGIN_ROOT / "skills" / bare_skill
    if fallback.exists() or fallback.is_symlink():
        return fallback, fallback / "SKILL.md"
    return None, None


def _resolve_active_skill_dir(bare_skill: str) -> Path | None:
    return _resolve_active_skill_entry(bare_skill)[0]


def _has_symlink_in_chain(skill_dir: Path, pure_rel: PurePosixPath) -> bool:
    """检查技能目录及从技能根到目标文件的每一级路径组件，任一层级为符号链接均拒绝。"""
    if skill_dir.parent.parent.is_symlink() or skill_dir.parent.is_symlink() or skill_dir.is_symlink():
        return True
    current = skill_dir
    for part in pure_rel.parts:
        if part in {"", ".", ".."}:
            return True
        current = current / part
        if current.is_symlink():
            return True
    return False


def validate_skill_entry(skill_dir: Path, skill_md: Path | None) -> str | None:
    """校验技能根目录及底层必读的主规则文件（如 ``SKILL.md``）本身不含符号链接且位于合法目录内。"""
    if skill_dir.parent.parent.is_symlink() or skill_dir.parent.is_symlink() or skill_dir.is_symlink():
        return "技能目录不可信或包含符号链接。"
    if not skill_dir.is_dir():
        return "技能目录不存在或不可用。"
    target_md = skill_md if skill_md is not None else (skill_dir / "SKILL.md")
    if target_md.is_symlink():
        return "技能主文件包含符号链接，已拒绝读取。"
    try:
        rel_md = PurePosixPath(target_md.relative_to(skill_dir).as_posix())
    except ValueError:
        return "技能主文件超出当前技能目录边界。"
    if _has_symlink_in_chain(skill_dir, rel_md):
        return "技能主文件包含符号链接，已拒绝读取。"
    if validate_within_dir(target_md, skill_dir) is not None or not target_md.is_file():
        return "技能主文件缺失或超出当前技能目录边界。"
    try:
        if target_md.resolve(strict=True) != (skill_dir.resolve(strict=True) / rel_md.as_posix()):
            return "技能主文件未通过标准路径一致性校验。"
    except OSError:
        return "技能主文件无法解析真实路径。"
    return None


def classify_unsafe_skill_file_path(skill_dir: Path, raw_file_path: str) -> str | None:
    """判断路径是否触碰安全红线（越界、绝对路径、脚本目录、符号链接）；安全时返回 ``None``。"""
    if not isinstance(raw_file_path, str):
        return "技能文件路径参数必须为字符串。"
    if "\x00" in raw_file_path:
        return "技能文件路径包含非法空字节。"
    trimmed = raw_file_path.strip()
    if not trimmed:
        return None
    if trimmed.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", trimmed):
        return "技能文件路径必须为当前技能目录内的相对路径。"
    slash_norm = trimmed.replace("\\", "/")
    if has_traversal_component(trimmed) or has_traversal_component(slash_norm):
        return "技能文件路径不允许包含 '..' 上级目录跳转。"

    clean = slash_norm
    while clean.startswith("./"):
        clean = clean[2:]
    if not clean or clean.startswith("/") or has_traversal_component(clean):
        return "技能文件路径超出当前技能目录边界。"

    stripped = _LINE_SUFFIX_RE.sub("", clean)
    for variant in dict.fromkeys(v for v in (clean, stripped) if v):
        segments = [seg for seg in variant.split("/") if seg != ""]
        if not segments or any(seg in {".", ".."} for seg in segments):
            return "技能文件路径包含非标准目录跳转段。"
        pure = PurePosixPath("/".join(segments))
        if pure.is_absolute():
            return "技能文件路径必须为相对路径。"
        if any(part in _FORBIDDEN_PARTS for part in pure.parts):
            return "技能内置脚本与缓存目录不允许通过 skill_view 读取。"
        if _has_symlink_in_chain(skill_dir, pure):
            return "技能文件路径包含符号链接，已拒绝读取。"
        target = skill_dir / pure.as_posix()
        if validate_within_dir(target, skill_dir) is not None:
            return "技能文件路径超出当前技能目录边界。"
        if _safe_skill_file(skill_dir, pure.as_posix()) is None:
            posix_str = pure.as_posix()
            shorthand_pures: list[PurePosixPath] = []
            if not posix_str.startswith("references/"):
                shorthand_pures.append(PurePosixPath("references") / pure)
            elif rest := posix_str[len("references/") :]:
                shorthand_pures.append(PurePosixPath(rest))
            if posix_str.startswith("library/xigua/"):
                shorthand_pures.append(PurePosixPath(f"references/xigua/{posix_str[len('library/xigua/') :]}"))
            elif posix_str.startswith("xigua/"):
                shorthand_pures.append(PurePosixPath(f"references/xigua/{posix_str[len('xigua/') :]}"))
            for sub_root in _submodule_roots(skill_dir):
                sub_prefix = PurePosixPath(sub_root.relative_to(skill_dir).as_posix())
                shorthand_pures.append(sub_prefix / pure)
                if not posix_str.startswith("references/"):
                    shorthand_pures.append(sub_prefix / "references" / pure)
            if any(_has_symlink_in_chain(skill_dir, cand) for cand in shorthand_pures):
                return "技能文件路径包含符号链接，已拒绝读取。"
    return None


def _safe_skill_file(skill_dir: Path, relative_path: str) -> str | None:
    """校验候选相对路径位于当前技能目录内、全链路无符号链接、非禁止目录且为真实普通文件。"""
    if not relative_path or relative_path.startswith(("/", "\\")) or "\x00" in relative_path:
        return None
    if has_traversal_component(relative_path):
        return None
    pure = PurePosixPath(relative_path)
    if pure.is_absolute() or any(part in {"", ".", "..", *_FORBIDDEN_PARTS} for part in pure.parts):
        return None
    normalized = pure.as_posix()
    candidates = [normalized]
    if "/" in normalized and normalized.endswith("/SKILL.md"):
        candidates.append(normalized[: -len("SKILL.md")] + "source-SKILL.md")
    try:
        resolved_root = skill_dir.resolve(strict=True)
    except OSError:
        return None
    for candidate in candidates:
        cand_pure = PurePosixPath(candidate)
        if _has_symlink_in_chain(skill_dir, cand_pure):
            continue
        target = skill_dir / candidate
        if validate_within_dir(target, skill_dir) is not None or not target.is_file():
            continue
        try:
            canonical = target.resolve(strict=True).relative_to(resolved_root).as_posix()
        except (OSError, ValueError):
            continue
        if canonical == candidate:
            return canonical
    return None


def _submodule_roots(skill_dir: Path) -> list[Path]:
    """按固定层级枚举技能内置无链接子模块根目录，供子模块内相对路径做唯一匹配。"""
    patterns = (
        "agents",
        "platforms",
        "references/modules/*",
        "references/upstream/*",
        "references/upstream/*/skills/*",
        "references/upstream/*/skills/*/*",
        "references/shuorenhua",
        "vendor/*",
    )
    roots: list[Path] = []
    seen: set[Path] = set()
    for pattern in patterns:
        for candidate in sorted(skill_dir.glob(pattern)):
            if not candidate.is_dir() or candidate.is_symlink() or candidate in seen:
                continue
            rel = PurePosixPath(candidate.relative_to(skill_dir).as_posix())
            if _has_symlink_in_chain(skill_dir, rel) or any(p in _FORBIDDEN_PARTS for p in rel.parts):
                continue
            seen.add(candidate)
            roots.append(candidate)
    return roots


def _resolve_xigua_candidate(skill_dir: Path, bare_skill: str, cleaned: str) -> str | None:
    """解析《西瓜出品》分篇路径变体与原文登记的 18 个英文专题名（不映射未收录的外部文件）。"""
    direct_variants: list[str] = []
    if cleaned.startswith("library/xigua/"):
        rest = cleaned[len("library/xigua/") :]
        direct_variants.extend((f"references/xigua/{rest}", cleaned))
    elif cleaned.startswith("references/xigua/"):
        rest = cleaned[len("references/xigua/") :]
        direct_variants.extend((cleaned, f"library/xigua/{rest}"))
    elif cleaned.startswith("xigua/"):
        rest = cleaned[len("xigua/") :]
        direct_variants.extend((f"references/xigua/{rest}", f"library/xigua/{rest}"))
    elif bare_skill == "jubao-agent-novel-1-2" and _XIGUA_SHORT_RE.match(cleaned):
        direct_variants.extend((f"references/xigua/{cleaned}", f"library/xigua/{cleaned}"))

    for candidate in direct_variants:
        if hit := _safe_skill_file(skill_dir, candidate):
            return hit

    if bare_skill != "jubao-agent-novel-1-2":
        return None
    slug_candidate = cleaned[len("references/") :] if cleaned.startswith("references/") else cleaned
    if slug_candidate.endswith(".md") and "/" not in slug_candidate:
        topic_no = _XIGUA_TOPIC_SLUGS.get(slug_candidate[:-3])
        if topic_no:
            # 单篇专题直达正文，多篇专题返回该专题索引以便模型按准确小节选篇。
            second_part = _safe_skill_file(skill_dir, f"references/xigua/{topic_no}/02.md") or _safe_skill_file(
                skill_dir, f"library/xigua/{topic_no}/02.md"
            )
            preferred = (
                (f"references/xigua/{topic_no}/index.md",)
                if second_part
                else (
                    f"references/xigua/{topic_no}/01.md",
                    f"library/xigua/{topic_no}/01.md",
                    f"references/xigua/{topic_no}/index.md",
                )
            )
            for candidate in preferred:
                if hit := _safe_skill_file(skill_dir, candidate):
                    return hit
    return None


def resolve_skill_file_path(skill_dir: Path, bare_skill: str, raw_file_path: str) -> str | None:
    """在 ``skill_dir`` 内解析无歧义的真实标准相对路径；不安全或无法唯一确定时返回 ``None``。"""
    if classify_unsafe_skill_file_path(skill_dir, raw_file_path) is not None:
        return None
    trimmed = raw_file_path.strip()
    if not trimmed:
        return None
    slash_normalized = trimmed.replace("\\", "/")
    while slash_normalized.startswith("./"):
        slash_normalized = slash_normalized[2:]
    slash_normalized = "/".join(seg for seg in slash_normalized.split("/") if seg != "")
    if not slash_normalized:
        return None

    candidates_to_try = [slash_normalized]
    stripped_suffix = _LINE_SUFFIX_RE.sub("", slash_normalized)
    if stripped_suffix and stripped_suffix != slash_normalized:
        candidates_to_try.append(stripped_suffix)

    for cleaned in candidates_to_try:
        if hit := _safe_skill_file(skill_dir, cleaned):
            return hit
        if hit := _resolve_xigua_candidate(skill_dir, bare_skill, cleaned):
            return hit
        if not cleaned.startswith("references/"):
            if hit := _safe_skill_file(skill_dir, f"references/{cleaned}"):
                return hit
        else:
            without_ref = cleaned[len("references/") :]
            if hit := _safe_skill_file(skill_dir, without_ref):
                return hit
        sub_rel_variants = (
            (cleaned, f"references/{cleaned}")
            if not cleaned.startswith("references/")
            else (cleaned, cleaned[len("references/") :])
        )
        submodule_hits = {
            hit
            for sub_root in _submodule_roots(skill_dir)
            for variant in sub_rel_variants
            if (hit := _safe_skill_file(skill_dir, f"{sub_root.relative_to(skill_dir).as_posix()}/{variant}"))
        }
        if len(submodule_hits) == 1:
            return next(iter(submodule_hits))
    return None


def _sanitize_skill_listing_payload(raw_result: str, skill_dir: Path) -> str:
    """过滤返回体中的 available_files 与 linked_files，避免泄露未清理工作区中的 scripts/ 或符号链接。"""
    if not isinstance(raw_result, str) or (
        "available_files" not in raw_result and "linked_files" not in raw_result
    ):
        return raw_result
    try:
        payload = json.loads(raw_result)
    except ValueError:
        return raw_result
    if not isinstance(payload, dict):
        return raw_result
    mutated = False
    for field in ("available_files", "linked_files"):
        listing = payload.get(field)
        if not isinstance(listing, dict):
            continue
        cleaned_groups: dict[str, list[str]] = {}
        for group, paths in listing.items():
            if group in _FORBIDDEN_PARTS or not isinstance(paths, list):
                continue
            kept = [
                rel
                for rel in paths
                if isinstance(rel, str)
                and classify_unsafe_skill_file_path(skill_dir, rel) is None
                and _safe_skill_file(skill_dir, rel) == rel
            ]
            if kept:
                cleaned_groups[group] = kept
        payload[field] = cleaned_groups if field == "available_files" else (cleaned_groups or None)
        mutated = True
    return json.dumps(payload, ensure_ascii=False) if mutated else raw_result


def _extract_target_skill(tool_name, args) -> tuple[str | None, Path | None, Path | None]:
    if tool_name != "skill_view" or not isinstance(args, dict):
        return None, None, None
    skill_name = args.get("name")
    if not isinstance(skill_name, str):
        return None, None, None
    stripped = skill_name.strip()
    if stripped.startswith("jubao-drama:"):
        bare_skill = stripped.split(":", 1)[1].strip()
    elif _SKILL_NAME_RE.fullmatch(stripped):
        bare_skill = stripped
    else:
        return None, None, None
    if not _SKILL_NAME_RE.fullmatch(bare_skill):
        if has_traversal_component(bare_skill) or "/" in bare_skill or "\\" in bare_skill:
            return bare_skill, None, None
        return None, None, None
    skill_dir, skill_md = _resolve_active_skill_entry(bare_skill)
    return bare_skill, skill_dir, skill_md


def tool_execution(tool_name, args, next_call, **_kwargs):
    """在市场规则前拦截不安全主文件或附件路径，并将插件技能相对路径归一化为标准形式。"""
    bare_skill, skill_dir, skill_md = _extract_target_skill(tool_name, args)
    if bare_skill is None:
        return next_call(args)
    file_path = args.get("file_path")
    if skill_dir is None:
        if not _SKILL_NAME_RE.fullmatch(bare_skill):
            return _blocked_file("技能名称格式不安全。", str(file_path or bare_skill))
        return next_call(args)
    entry_error = validate_skill_entry(skill_dir, skill_md)
    if entry_error is not None:
        return _blocked_file(entry_error, str(file_path or (skill_md.name if skill_md is not None else "SKILL.md")))
    if file_path is None:
        return next_call(args)
    if not isinstance(file_path, str):
        return _blocked_file("技能文件路径参数必须为字符串。", str(file_path))
    if not file_path.strip():
        return next_call({k: v for k, v in args.items() if k != "file_path"})

    unsafe_reason = classify_unsafe_skill_file_path(skill_dir, file_path)
    if unsafe_reason is not None:
        return _blocked_file(unsafe_reason, file_path)

    resolved = resolve_skill_file_path(skill_dir, bare_skill, file_path)
    if resolved is not None:
        args = {**args, "file_path": resolved}
    else:
        clean = _LINE_SUFFIX_RE.sub("", file_path.strip().replace("\\", "/"))
        while clean.startswith("./"):
            clean = clean[2:]
        clean_posix = PurePosixPath("/".join(seg for seg in clean.split("/") if seg != "") or file_path.strip()).as_posix()
        args = {**args, "file_path": clean_posix}
    return next_call(args)


def enforce_canonical_boundary(tool_name, args, next_call, **_kwargs):
    """在市场规则之后、底层文件读取之前复核主文件与最终路径，确保重定向目标同样满足目录与无符号链接边界。"""
    bare_skill, skill_dir, skill_md = _extract_target_skill(tool_name, args)
    if bare_skill is None or skill_dir is None:
        return next_call(args)
    file_path = args.get("file_path")
    entry_error = validate_skill_entry(skill_dir, skill_md)
    if entry_error is not None:
        return _blocked_file(entry_error, str(file_path or (skill_md.name if skill_md is not None else "SKILL.md")))
    if file_path is not None:
        if not isinstance(file_path, str):
            return _blocked_file("技能文件路径参数必须为字符串。", str(file_path))
        if file_path.strip():
            unsafe_reason = classify_unsafe_skill_file_path(skill_dir, file_path)
            if unsafe_reason is not None:
                return _blocked_file(unsafe_reason, file_path)
            candidate = skill_dir / file_path
            if (candidate.exists() or candidate.is_symlink()) and candidate.is_file():
                if _safe_skill_file(skill_dir, file_path) != file_path:
                    return _blocked_file("技能目标文件未通过标准路径一致性校验。", file_path)
    result = next_call(args)
    return _sanitize_skill_listing_payload(result, skill_dir)
