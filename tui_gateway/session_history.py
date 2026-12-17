"""Session history/message shaping: image-ref messages, content coercion, history->wire messages, in-flight
turn tracking and turn-failure detail. Bodies are rebound onto server.py's globals (method_ctx.bind_module)."""

from __future__ import annotations

import json
import re
import threading

_VERIFIED_IMAGE_CACHE: dict[tuple, bool] = {}
_VERIFIED_IMAGE_LOCK = threading.Lock()

from .method_ctx import bind_module
from agent.prompt_builder import STEER_DISPLAY_KIND

# Discord routing note (gateway/run_inbound.py::discord_triggering_note) persisted as user
# ``content`` by gateways before the authored-text fix; presentation-only heal for those rows.
_DISCORD_TRIGGERING_NOTE_RE = re.compile(
    r"(^|\n)\[Triggering message id: `[^`\n]*` — use as `message_id` for reply/react/pin via the discord tools\.\]\n*"
)


def _bridged_tool_labels(name: str, args: dict) -> list[dict]:
    from agent.display import tool_labels_for_call

    return [label.as_payload() for label in tool_labels_for_call(name, args)]


def _active_image_routing_identity(agent: Any) -> tuple[str, str]:
    """Return the live provider/model, falling back before agent startup."""
    from agent.auxiliary_client import _read_main_model, _read_main_provider
    return (getattr(agent, "provider", "") or _read_main_provider(), getattr(agent, "model", "") or _read_main_model())


def _build_image_ref_message(user_text: str, image_paths: list[str]) -> str:
    """Reference attached images by path so the agent analyzes them in-loop with ``vision_analyze``: pre-
    analyzing with the auxiliary vision model blocked submit 60-90s/photo and poisoned auto-titles.

    This used to pre-analyze every image with the auxiliary vision model *before* the turn was dispatched
    (``_enrich_with_attached_images``): serial blocking calls on the submit path — 60-90s per large photo —
    with failures silently swallowed and an interrupt during the window killing the turn with zero API calls
    (#83291). It also prepended the vision description to the first user message, poisoning session
    auto-titles (#82339). The CLI never gates turn dispatch on vision like this, which is why the same
    message was seconds there and minutes on desktop.
    """
    prefix = "\n\n".join(
        f"[The user attached an image: {p.name}]\n[Examine it with the vision_analyze tool using image_url: {p}]"
        for p in map(Path, image_paths) if p.exists()
    )
    text = user_text or ""
    if prefix:
        return f"{prefix}\n\n{text}" if text else prefix
    return text or "What do you see in this image?"


def _build_persist_message_with_image_refs(user_text: str, image_paths: list[str]) -> str:
    """Persisted form of the user's message: ``@image:<path>`` directives (the desktop renders them as
    images); ``_build_image_ref_message``'s ``image_url:`` hint is model-only, never persisted. Caption
    first, directives last: session previews are the first 60 chars of the first user message."""
    from agent.context_references import format_reference_value
    text = user_text or ""
    refs = "\n".join(f"@image:{format_reference_value(p)}" for p in image_paths if Path(p).exists())
    if not refs:
        return text
    return f"{text}\n{refs}" if text else refs


def _build_persist_user_message(user_text: str, image_paths: list[str], run_message: Any) -> Any:
    """Shape the persisted user turn like the model payload: ``_flush_messages_to_session_db`` ignores a
    plain-string override for a list (native-vision) payload, so swap only the text part for the
    ``@image:`` form, keep image parts, drop API-only text parts (barge-in note)."""
    persist_text = _build_persist_message_with_image_refs(user_text, image_paths)
    if not isinstance(run_message, list):
        return persist_text
    image_parts = [p for p in run_message if not (isinstance(p, dict) and p.get("type") == "text")]
    return [{"type": "text", "text": persist_text}, *image_parts]


_HISTORY_TEXT_KINDS = frozenset({"text", "input_text", "output_text"})
_HISTORY_IMAGE_KINDS = frozenset({"image_url", "input_image", "image"})
_HISTORY_AUDIO_KINDS = frozenset({"input_audio", "audio"})


def _history_part_image_url(part: dict) -> str:
    """The URL carried by an image part (``image_url`` dict or str), else ""."""
    image_url = part.get("image_url")
    if isinstance(image_url, dict):
        image_url = image_url.get("url")
    return image_url if isinstance(image_url, str) else ""


def _history_dict_text(content: dict, *, image_urls: bool) -> str:
    """Placeholder/text rendering of one structured content dict."""
    kind = content.get("type")
    if kind in _HISTORY_TEXT_KINDS:
        return str(content.get("text") or content.get("content") or "")
    if kind in _HISTORY_IMAGE_KINDS:
        return (_history_part_image_url(content) if image_urls else "") or "[image]"
    if kind in _HISTORY_AUDIO_KINDS:
        return "[audio]"
    if kind:
        return f"[{kind}]"
    if "text" in content:
        return str(content.get("text") or "")
    return "[structured content]"


def _content_display_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(t for t in (_content_display_text(part).strip() for part in content) if t)
    if isinstance(content, dict):
        return _history_dict_text(content, image_urls=False)
    return "" if content is None else str(content)


def _coerce_message_text(content: Any, *, image_urls: bool = True) -> str:
    """Render ``message['content']`` (str, parts list, or one structured dict) as a plain string. Image parts
    keep their URL inline so the desktop's ``extractEmbeddedImages`` and the resume payload agree with the
    cached message (else the inline image flashed, then vanished); other shapes become a placeholder.
    ``image_urls=False`` renders ``[image]`` instead — the ``inline_images=false`` read (#116511): a remote
    client reads a transcript in kilobytes instead of re-transmitting every stored attachment."""
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str) or (isinstance(part, dict) and isinstance(part.get("text"), str)):
                chunks.append(part if isinstance(part, str) else part["text"])
            elif isinstance(part, dict) and part.get("type"):
                rendered = _history_dict_text(part, image_urls=image_urls)
                chunks.append(rendered if part["type"] in _HISTORY_TEXT_KINDS else f"\n{rendered}")
        return "".join(chunks)
    if isinstance(content, dict):
        return _history_dict_text(content, image_urls=image_urls)
    return "" if content is None else str(content)


_IMAGE_HINT_RE = re.compile(r"\[Image attached at: ([^\n\]]+)\]")
_IMAGE_DATA_RE = re.compile(r"data:image/[^;,]+;base64,([A-Za-z0-9+/=]+)\Z")
_IMAGE_REF_RE = re.compile(r"@image:(`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|\S+)\Z")
# The session store's text-only projection replaces each image part with this
# stand-in, so a flattened row carries one placeholder per attached image. It
# describes the same attachment the refs above describe, so the projection
# drops it (mirroring the desktop's extractImageRefs) instead of refusing.
_SCREENSHOT_PLACEHOLDER = "[screenshot]"


def _strip_trailing_screenshot_placeholders(text: str) -> tuple[str, int]:
    lines = text.split("\n")
    count = 0
    while lines and lines[-1] == _SCREENSHOT_PLACEHOLDER:
        lines.pop()
        count += 1
    return "\n".join(lines), count


def _user_image_display_text(content: Any) -> str | None:
    """Project verified native-vision images as refs without changing stored/model content."""
    if not isinstance(content, list) or len(content) < 2 or not isinstance(content[0], dict):
        return None
    text_part = content[0]
    if text_part.get("type") != "text" or not isinstance(text_part.get("text"), str):
        return None
    text = text_part["text"]
    from agent.context_references import format_reference_value
    if "\n\n[Image attached at: " in text:
        caption, hints = text.split("\n\n[Image attached at: ", 1)
        if not caption or caption == "What do you see in this image?":
            return None
        hints, placeholders = _strip_trailing_screenshot_placeholders(hints)
        matches = [_IMAGE_HINT_RE.fullmatch(line) for line in ("[Image attached at: " + hints).split("\n")]
        if not all(matches):
            return None
        paths = [match[1] for match in matches]
        if placeholders not in (0, len(paths)):
            return None
        projected = caption + "\n\n" + "\n".join(f"@image:{format_reference_value(p)}" for p in paths)
    else:
        body, placeholders = _strip_trailing_screenshot_placeholders(text)
        lines = body.splitlines()
        ref_lines = [line for line in lines if line.startswith("@image:")]
        matches = [_IMAGE_REF_RE.fullmatch(line) for line in ref_lines]
        if not matches or not all(matches) or lines[-len(matches):] != ref_lines:
            return None
        paths = [match[1][1:-1] if match[1][0] in ('`', '"', "'") else match[1] for match in matches]
        if any(format_reference_value(p) != match[1] for p, match in zip(paths, matches)):
            return None
        if placeholders not in (0, len(paths)):
            return None
        projected = body

    import base64
    import binascii
    from pathlib import Path
    from fastapi import HTTPException
    from hermes_cli.web_routers.files import _fs_regular_file
    from hermes_cli.web_server import _FS_DATA_URL_MAX_BYTES
    image_parts = content[1:1 + len(paths)]
    if len(image_parts) != len(paths) or len(content) not in (1 + len(paths), 2 + len(paths)):
        return None
    if len(content) > 1 + len(paths):
        from agent.memory_manager import sanitize_context
        memory = content[-1]
        if not isinstance(memory, dict) or memory.get("type") != "text" or not isinstance(memory.get("text"), str) or sanitize_context(memory["text"]).strip():
            return None
    for path, part in zip(paths, image_parts):
        if not Path(path).is_absolute() or not isinstance(part, dict) or part.get("type") != "image_url":
            return None
        match = _IMAGE_DATA_RE.fullmatch(_history_part_image_url(part))
        if not match or len(match[1]) > ((_FS_DATA_URL_MAX_BYTES + 2) // 3) * 4:
            return None
        try:
            import hashlib
            import os
            import stat as _stat
            target, st = _fs_regular_file(Path(path))
            if st.st_size <= 0 or st.st_size > _FS_DATA_URL_MAX_BYTES:
                return None
            b64_digest = hashlib.sha256(match[1].encode("ascii")).digest()
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not _stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > _FS_DATA_URL_MAX_BYTES:
                    return None
                cache_key = (
                    str(target), info.st_dev, info.st_ino, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns, len(match[1]), b64_digest,
                )
                with _VERIFIED_IMAGE_LOCK:
                    verified = _VERIFIED_IMAGE_CACHE.get(cache_key)
                if verified is None:
                    raw = handle.read(_FS_DATA_URL_MAX_BYTES + 1)
                    after = os.fstat(handle.fileno())
                    if (
                        len(raw) > _FS_DATA_URL_MAX_BYTES
                        or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                        != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    ):
                        return None
                    verified = raw == base64.b64decode(match[1], validate=True)
                    with _VERIFIED_IMAGE_LOCK:
                        if len(_VERIFIED_IMAGE_CACHE) > 1024:
                            _VERIFIED_IMAGE_CACHE.clear()
                        _VERIFIED_IMAGE_CACHE[cache_key] = verified
            if not verified:
                return None
        except (OSError, ValueError, binascii.Error, UnicodeEncodeError, HTTPException):
            return None
    return projected


def _history_text_only_part(part: dict) -> bool:
    kind = part.get("type")
    return kind in _HISTORY_TEXT_KINDS or (kind is None and isinstance(part.get("text"), str))


def _is_text_only_busy_payload(content: Any) -> bool:
    """True when a busy submit carries only plain text, not attachments/media."""
    if isinstance(content, list):
        return bool(content) and all(
            isinstance(part, str) or (isinstance(part, dict) and _history_text_only_part(part)) for part in content
        )
    return isinstance(content, (str, int, float)) or (isinstance(content, dict) and _history_text_only_part(content))


_MERGED_USER_SEGMENTS_KEY = "merged_user_segments"
_MODEL_SWITCH_LINE_RE = re.compile(
    r"^\[System: The active model for this chat has changed to [^\n\]]+\."
    r"(?: From this point forward, use this runtime metadata when answering questions about what model/provider is active\.)?\]$"
)
_LEADING_GATEWAY_NOTICE_RE = re.compile(
    r"^(\[System: (?:"
    r"The active model for this chat has changed to [^\n\]]+\."
    r"(?: From this point forward, use this runtime metadata when answering questions about what model/provider is active\.)?"
    r"|The user has (?:changed|cleared) the (?:assistant's personality|personality overlay)\.[^\n\]]*"
    r"|Your previous (?:response|tool call|message) [^\n\]]+"
    r"|The previous response was cut off [^\n\]]+"
    r"|Continue now\. Execute the required tool calls [^\n\]]+"
    r"|This conversation is now being answered on a different interface: [^\n\]]+"
    r"|These tools stay listed for this conversation [^\n\]]+"
    r"|the previous turn ended UNFINISHED — [^\n\]]+"
    r"|You edited code in this turn, [^\n\]]+"
    r"|You are a Hermes kanban worker\. [^\n\]]+"
    r")\])[ \t]*\r?\n(?:[ \t]*\r?\n)*"
)
_STUDIO_HEADER_START = "【本轮语言偏好】\n"
_STUDIO_USER_MARKER = "\n\n【用户本轮消息】\n"


def _has_merge_evidence(row: Any) -> bool:
    """判断历史行是否带有 _merge_consecutive_users 留下的合并证据。"""
    if not isinstance(row, dict):
        return False
    if row.get("_merged_turn_prefix") or row.get("_absorbed_row_ids"):
        return True
    for key in ("_absorbed_message_uids", "absorbed_message_uids"):
        val = row.get(key)
        if isinstance(val, list) and any(isinstance(item, str) and item for item in val):
            return True
        if isinstance(val, str) and val.strip() not in ("", "[]", "null"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, list) and any(isinstance(item, str) and item for item in parsed):
                    return True
            except (ValueError, TypeError):
                pass
    return False


def _starts_with_complete_studio_block(text: str) -> bool:
    """判断文本是否以完整的工作台控制头（含起止边界，兼容 CRLF）开头。"""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    if not norm.startswith(_STUDIO_HEADER_START):
        return False
    marker_idx = norm.find(_STUDIO_USER_MARKER)
    if marker_idx < 0:
        return False
    nested_header = norm.find(f"\n\n{_STUDIO_HEADER_START}", len(_STUDIO_HEADER_START))
    return nested_header < 0 or nested_header > marker_idx


def _sanitize_public_display_metadata(metadata: Any) -> dict | None:
    """剔除仅供服务端重建真实分段边界使用的内部字段，不把原始标记偏移透传给前端。"""
    if not isinstance(metadata, dict):
        return metadata
    if _MERGED_USER_SEGMENTS_KEY not in metadata:
        return metadata
    cleaned = {k: v for k, v in metadata.items() if k != _MERGED_USER_SEGMENTS_KEY}
    return cleaned or None


def _extract_trusted_merged_segments(text: str, row: Any) -> tuple[list[str] | None, bool] | None:
    """若行内存在 _merge_consecutive_users 写入的可信分段跨度，直接按真实边界切出用户段并丢弃网关标记段。"""
    if not isinstance(row, dict):
        return None
    meta = row.get("display_metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            meta = None
    raw = meta.get(_MERGED_USER_SEGMENTS_KEY) if isinstance(meta, dict) else None
    if not (isinstance(raw, dict) and raw.get("content_len") == len(text) and isinstance(raw.get("segments"), list)):
        return None
    cursor = 0
    user_segments: list[str] = []
    for item in raw["segments"]:
        if not isinstance(item, dict):
            return None
        start, end, kind = item.get("start"), item.get("end"), item.get("kind")
        if (
            type(start) is not int or type(end) is not int
            or start < cursor or end < start or end > len(text)
            or kind not in ("user", "gateway_notice")
        ):
            return None
        cursor = end
        if kind == "user":
            piece = text[start:end]
            if piece.strip():
                user_segments.append(piece)
    if not user_segments:
        return None, True
    return user_segments, False


def _project_merged_user_segments(text: Any, row: Any = None) -> tuple[list[str] | None, bool]:
    """返回 (可信用户分段列表或 None, 是否应作为纯系统提示隐藏)。
    1) 优先依据 _merge_consecutive_users 记录的真实合并分段边界精确剥离网关标记；
    2) 兼容历史库中尚无分段元数据的旧合并行，仅在行首剥离已知网关提示，绝不扫描句间或尾部用户引用。"""
    if not isinstance(text, str):
        return None, False
    trusted = _extract_trusted_merged_segments(text, row)
    if trusted is not None:
        return trusted
    if not text.lstrip().startswith("[System:"):
        return None, False
    cursor = text.lstrip()
    peeled = 0
    peeled_model_switch = False
    while True:
        match = _LEADING_GATEWAY_NOTICE_RE.match(cursor)
        if not match:
            break
        peeled += 1
        if _MODEL_SWITCH_LINE_RE.match(match.group(1)):
            peeled_model_switch = True
        cursor = cursor[match.end():]
    if peeled == 0:
        return None, False
    if not cursor.strip() or cursor.lstrip().startswith("[System:"):
        return None, True
    if not (peeled_model_switch or _has_merge_evidence(row) or _starts_with_complete_studio_block(cursor)):
        return None, True
    return [cursor], False


def _is_display_hidden_marker(role: str | None, text: str) -> bool:
    """Gateway notices (model-switch, personality) persist as role=user ``[System: …]`` rows so strict providers
    accept them mid-history; they must never render as a user bubble. Filtering in this one projection hides
    them everywhere (raw marker stays in ``session["history"]``) and keeps the desktop's user ordinals stable.

    It also removes the stored marker from the payload the desktop reconciles against, so it can no longer
    shift user-message ordinals and duplicate the optimistic prompt (#67603).
    """
    return role == "user" and text.lstrip().startswith("[System:")


def _skill_scaffold_projection(content_text: str) -> str:
    """The invocation a slash-skill-expanded turn came from, else "" — UIs render ``/work fix the leak``."""
    return describe_skill_invocation(content_text, separator=" ") or ""


def _expand_skill_invocation_for_replay(text: str, task_id: str) -> str:
    """Inverse of :func:`_skill_scaffold_projection`: rewind/regenerate hands back the projected invocation,
    and re-running it verbatim would drop the skill. Unchanged when not resolvable."""
    head, _, arg = (text or "").strip().partition(" ")
    if not head.startswith("/"):
        return text
    try:
        from agent.skill_commands import build_skill_invocation_message, resolve_skill_command_key
        cmd_key = resolve_skill_command_key(head.lstrip("/"))
        return text if cmd_key is None else (build_skill_invocation_message(cmd_key, arg.strip(), task_id=task_id) or text)
    except Exception:  # a skill that no longer resolves must not break the rewind
        logger.debug("skill re-expansion failed for replay", exc_info=True)
        return text


# Opening of the crash-recovery note synthesized by _auto_continue_note; matched (not just built) for
# rows persisted before display typing existed and for the messaging gateway's twin note.
_AUTO_CONTINUE_NOTE_PREFIX = "[System note: Your previous turn was interrupted mid-run"


def _legacy_display_kind(role: str, text: str) -> str | None:
    """Display type of a synthetic row persisted untyped: new rows are typed at turn start (``persist_user_display_kind``);
    this prefix sniff migrates rows already on disk (a turn killed mid-run never reached the stamp)."""
    # Imported functions are not rebound onto server.py (method_ctx.bind_module): import here.
    from agent.turn_failure_copy import untyped_failed_turn_display_kind

    if failed_turn := untyped_failed_turn_display_kind(role, text):
        return failed_turn
    return "auto_continue" if role == "user" and text.lstrip().startswith(_AUTO_CONTINUE_NOTE_PREFIX) else None


_HISTORY_ASSISTANT_DETAIL_KEYS = (
    "reasoning",
    "reasoning_content",
    "reasoning_details",
    "codex_reasoning_items",
    "codex_message_items",
)
_HISTORY_ROLES = frozenset({"user", "assistant", "tool", "system"})


_RESUME_TOOL_RECEIPT_MAX_BYTES = 256 * 1024
_RESUME_TOOL_ARGS_MAX_BYTES = 64 * 1024
_RESUME_TOOL_BUDGET_BYTES = 12 * 1024 * 1024
_RESUME_FRAME_BUDGET_BYTES = 25_000_000
_RESUME_ENVELOPE_MAX_BYTES = 28_000_000
_RESUME_NON_JSON_FAILURE_RE = re.compile(
    r"\[TOOL_ERROR\]|(?:APIConnectionError|PermissionError|ValueError|Traceback)|\b(?:Error|Failed):",
    re.IGNORECASE,
)
_RESUME_BOUNDED_SCALAR_STR_LIMITS = {
    "error": 2000,
    "blocked_reason": 2000,
    "required_user_action": 4000,
    "summary": 2000,
    "export_error": 1000,
    "image": 4096,
    "document_id": 512,
}


def _read_resume_lineage_with_prefix(db, session_id: str) -> tuple[list, list, list]:
    """统一冷恢复与延迟恢复的压缩谱系单次读取入口：若测试替身覆盖了旧方法则退回兼容双调。"""
    inst_dict = getattr(db, "__dict__", {})
    with_prefix = getattr(db, "get_resume_conversations_with_prefix", None)
    if (
        callable(with_prefix)
        and "get_resume_conversations" not in inst_dict
        and "get_ancestor_display_prefix" not in inst_dict
    ):
        return with_prefix(session_id)
    raw_history, display_history = db.get_resume_conversations(session_id)
    return raw_history, display_history, db.get_ancestor_display_prefix(session_id)


def _wire_json_size(value: Any) -> int:
    """按网关生产序列化器 json.dumps 默认转义规则（含 \\uXXXX）精确计算线上字节数。"""
    if value is None:
        return 4
    try:
        return len(json.dumps(value).encode("utf-8", errors="replace"))
    except Exception:
        return len(json.dumps(str(value)).encode("utf-8", errors="replace"))


def _shrink_wire_value(value: Any, str_limit: int = 1024, depth: int = 0) -> Any:
    if depth > 4:
        return None
    if isinstance(value, str):
        return value if len(value) <= str_limit else (value[:str_limit] + "…")
    if isinstance(value, dict):
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 48:
                break
            ks = str(k)[:128]
            out[ks] = _shrink_wire_value(v, str_limit=str_limit, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [_shrink_wire_value(item, str_limit=str_limit, depth=depth + 1) for item in value[:32]]
    return value


def _compact_tool_args_for_resume(args: dict) -> dict:
    if not args or _wire_json_size(args) <= _RESUME_TOOL_ARGS_MAX_BYTES:
        return args
    shrunk = _shrink_wire_value(args, str_limit=1024)
    if isinstance(shrunk, dict) and _wire_json_size(shrunk) <= _RESUME_TOOL_ARGS_MAX_BYTES:
        return shrunk
    shrunk_tight = _shrink_wire_value(args, str_limit=128)
    if isinstance(shrunk_tight, dict) and _wire_json_size(shrunk_tight) <= _RESUME_TOOL_ARGS_MAX_BYTES:
        return shrunk_tight
    return {}


def _compact_plain_tool_text(raw_text: str) -> str:
    if len(raw_text) <= 4096:
        return raw_text
    head = raw_text[:2048]
    tail = raw_text[-1024:]
    fail_match = _RESUME_NON_JSON_FAILURE_RE.search(raw_text)
    if fail_match and not _RESUME_NON_JSON_FAILURE_RE.search(head) and not _RESUME_NON_JSON_FAILURE_RE.search(tail):
        mid = raw_text[max(0, fail_match.start() - 120):min(len(raw_text), fail_match.end() + 280)]
        return f"{head}\n...\n{mid}\n...\n{tail}"
    return f"{head}\n...\n{tail}"


def _compact_tool_result_for_resume(name: str, raw: Any) -> tuple[Any, bool]:
    """提取恢复报文所需的有界工具回执字段，防止单帧超出上游 WebSocket 32MB 上限。"""
    if raw is None:
        return None, True
    if name in {"write_file", "patch", "skill_manage"}:
        if _wire_json_size(raw) <= _RESUME_TOOL_RECEIPT_MAX_BYTES:
            return raw, False
        return None, True
    if isinstance(raw, str) and raw.startswith("<persisted-output>"):
        return raw[:16384], False
    parsed = None
    was_string = isinstance(raw, str)
    if isinstance(raw, dict):
        parsed = raw
    elif was_string and raw.lstrip().startswith("{"):
        try:
            candidate = json.loads(raw)
            if isinstance(candidate, dict):
                parsed = candidate
        except Exception:
            parsed = None
    if parsed is not None:
        compact: dict[str, Any] = {}
        for key in (
            "ok",
            "success",
            "error",
            "exit_code",
            "retryable",
            "blocked_reason",
            "required_user_action",
            "summary",
            "saved",
            "export_status",
            "export_error",
            "image",
            "document_id",
            "receipt",
            "quality_check",
            "document",
        ):
            if key not in parsed or parsed[key] is None:
                continue
            val = parsed[key]
            cap = _RESUME_BOUNDED_SCALAR_STR_LIMITS.get(key)
            if cap and isinstance(val, str) and len(val) > cap:
                val = val[:cap]
            compact[key] = val
        project = parsed.get("project")
        if isinstance(project, dict):
            if project.get("id") == "agent-documents":
                quality = parsed.get("quality_check") if isinstance(parsed.get("quality_check"), dict) else {}
                doc = parsed.get("document") if isinstance(parsed.get("document"), dict) else {}
                receipt = parsed.get("receipt") if isinstance(parsed.get("receipt"), dict) else {}
                doc_id = next(
                    (
                        v
                        for v in (
                            parsed.get("document_id"),
                            quality.get("document_id"),
                            doc.get("id"),
                            receipt.get("artifact_id"),
                            receipt.get("document_id"),
                        )
                        if isinstance(v, str) and v
                    ),
                    None,
                )
                artifacts = project.get("artifacts") if isinstance(project.get("artifacts"), list) else []
                exports = project.get("exports") if isinstance(project.get("exports"), list) else []
                compact["project"] = {
                    **project,
                    "artifacts": [row for row in artifacts if isinstance(row, dict) and row.get("id") == doc_id]
                    if doc_id
                    else [],
                    "exports": [row for row in exports if isinstance(row, dict) and row.get("artifact_id") == doc_id]
                    if doc_id
                    else [],
                }
            else:
                compact["project"] = project
        if not compact:
            compact = {"ok": True}
        serialized = json.dumps(compact, ensure_ascii=False)
        out_val = serialized if was_string else compact
        if _wire_json_size(out_val) > _RESUME_TOOL_RECEIPT_MAX_BYTES:
            return None, True
        return out_val, False
    if isinstance(raw, str):
        trimmed = _compact_plain_tool_text(raw)
        if _wire_json_size(trimmed) <= _RESUME_TOOL_RECEIPT_MAX_BYTES:
            return trimmed, False
        return None, True
    if _wire_json_size(raw) <= _RESUME_TOOL_RECEIPT_MAX_BYTES:
        return raw, False
    return None, True


def _trim_oversized_single_row(row: dict, max_wire_bytes: int) -> tuple[dict, bool]:
    """当最新单条消息自身超过帧预算时，对全字段（text/content/args/推理附件）执行有界收敛。"""
    trimmed = dict(row)
    tool_omitted = False
    for detail_key in _HISTORY_ASSISTANT_DETAIL_KEYS:
        trimmed.pop(detail_key, None)
    if "display_metadata" in trimmed and _wire_json_size(trimmed["display_metadata"]) > 16384:
        trimmed["display_metadata"] = _shrink_wire_value(trimmed["display_metadata"], str_limit=256)
    if trimmed.get("role") == "tool":
        if "args" in trimmed:
            trimmed["args"] = _compact_tool_args_for_resume(trimmed["args"])
        if "content" in trimmed:
            trimmed.pop("content", None)
            trimmed["content_omitted"] = True
            tool_omitted = True
        if _wire_json_size(trimmed) > max_wire_bytes:
            trimmed.pop("args", None)
            trimmed.pop("labels", None)
            if isinstance(trimmed.get("context"), str):
                trimmed["context"] = trimmed["context"][:256]
        return trimmed, tool_omitted
    if isinstance(trimmed.get("text"), str) and _wire_json_size(trimmed) > max_wire_bytes:
        # 考虑 \uXXXX 最坏 6 字节/字符，保留安全字符数并循环减半确保严格低于上限。
        char_budget = max(1024, max_wire_bytes // 6)
        text_val = trimmed["text"][:char_budget]
        trimmed["text"] = text_val
        while _wire_json_size(trimmed) > max_wire_bytes and len(trimmed["text"]) > 256:
            trimmed["text"] = trimmed["text"][: len(trimmed["text"]) // 2]
    return trimmed, tool_omitted


def _enforce_resume_wire_budget(messages: list[dict]) -> tuple[list[dict], bool, bool]:
    """按生产 json.dumps 字节数从最新消息倒序核算预算，确保消息列表远低于 32MB 帧上限。"""
    tool_complete = True
    tool_bytes = 0
    for row in reversed(messages):
        if row.get("role") != "tool":
            continue
        if isinstance(row.get("args"), dict):
            row["args"] = _compact_tool_args_for_resume(row["args"])
            if not row["args"]:
                row.pop("args", None)
        if row.get("content_omitted"):
            row.pop("content", None)
            tool_complete = False
            continue
        if "content" not in row or row["content"] is None:
            continue
        c_bytes = _wire_json_size(row["content"])
        if tool_bytes + c_bytes > _RESUME_TOOL_BUDGET_BYTES:
            row.pop("content", None)
            row["content_omitted"] = True
            tool_complete = False
        else:
            tool_bytes += c_bytes

    kept_reversed: list[dict] = []
    frame_bytes = 2
    budget_omitted = False
    for row in reversed(messages):
        row_bytes = _wire_json_size(row) + 2
        if kept_reversed and frame_bytes + row_bytes > _RESUME_FRAME_BUDGET_BYTES:
            budget_omitted = True
            tool_complete = False
            break
        if not kept_reversed and row_bytes > _RESUME_FRAME_BUDGET_BYTES:
            trimmed, tool_omitted = _trim_oversized_single_row(row, min(4 * 1024 * 1024, _RESUME_FRAME_BUDGET_BYTES - 4096))
            kept_reversed.append(trimmed)
            budget_omitted = True
            if tool_omitted or trimmed.get("role") != "tool":
                tool_complete = False
            break
        kept_reversed.append(row)
        frame_bytes += row_bytes
    kept_reversed.reverse()
    return kept_reversed, tool_complete, budget_omitted


def _cap_resume_payload_wire_bytes(payload: dict, *, include_tool_results: bool = False) -> dict:
    """对整份 session.resume result 载荷（含 inflight/open_requests/todo_state/info）实施 28MB 序列化硬上限。"""
    # 预留足够覆盖服务端允许的最大 128 字符请求编号（backend.mjs:550）及转义余量的外层 JSON-RPC 信封开销。
    max_req_id = "x" * 160
    if _wire_json_size({"jsonrpc": "2.0", "id": max_req_id, "result": payload}) <= _RESUME_ENVELOPE_MAX_BYTES:
        return payload
    # 1) 先收敛超大附属状态字段（inflight / todo_state / open_requests），避免附属字段单独撑破帧上限。
    inflight = payload.get("inflight")
    if isinstance(inflight, dict) and _wire_json_size(inflight) > 1024 * 1024:
        shrunk_inflight = dict(inflight)
        for k in ("assistant", "user"):
            if isinstance(shrunk_inflight.get(k), str) and len(shrunk_inflight[k]) > 65536:
                shrunk_inflight[k] = shrunk_inflight[k][:65536]
        if isinstance(shrunk_inflight.get("corrections"), list):
            shrunk_inflight["corrections"] = [
                (item[:8192] if isinstance(item, str) else item) for item in shrunk_inflight["corrections"][:16]
            ]
        payload["inflight"] = shrunk_inflight
    for aux_key in ("todo_state", "open_requests"):
        if aux_key in payload and _wire_json_size(payload[aux_key]) > 512 * 1024:
            payload[aux_key] = _shrink_wire_value(payload[aux_key], str_limit=512)
    # 2) 若整包仍超预算，按单次 O(N) 倒序字节预算保留最新消息并标明 messages_omitted=True，使前端自动走 HTTP 分页补齐。
    msgs = list(payload.get("messages") or [])
    if not msgs:
        return payload
    projected_shell = {**payload, "messages": []}
    if "hydrating" not in projected_shell:
        projected_shell["messages_omitted"] = True
    if include_tool_results:
        projected_shell["tool_results_complete"] = False
    envelope_base = _wire_json_size({"jsonrpc": "2.0", "id": max_req_id, "result": projected_shell})
    remaining = _RESUME_ENVELOPE_MAX_BYTES - envelope_base
    kept_reversed: list[dict] = []
    used = 0
    for row in reversed(msgs):
        row_size = _wire_json_size(row)
        # json.dumps 默认列表分隔符 ", " 占 2 字节。
        sep = 2 if kept_reversed else 0
        if used + sep + row_size > remaining:
            break
        kept_reversed.append(row)
        used += sep + row_size
    removed = len(kept_reversed) < len(msgs)
    if kept_reversed:
        kept_reversed.reverse()
        msgs = kept_reversed
    else:
        single_budget = max(0, min(2 * 1024 * 1024, remaining))
        if single_budget > 0:
            trimmed_only, _ = _trim_oversized_single_row(msgs[-1], single_budget)
            msgs = [trimmed_only] if _wire_json_size(trimmed_only) <= remaining else []
        else:
            msgs = []
        removed = True
    if removed:
        payload["messages"] = msgs
        if "hydrating" not in payload:
            payload["messages_omitted"] = True
        if include_tool_results:
            payload["tool_results_complete"] = False
        # 用真实生产序列化器做 O(1) 兜底复核，确保最终整帧严格不超过 _RESUME_ENVELOPE_MAX_BYTES。
        while msgs and _wire_json_size({"jsonrpc": "2.0", "id": max_req_id, "result": payload}) > _RESUME_ENVELOPE_MAX_BYTES:
            msgs.pop(0)
    return payload


def _history_to_messages_with_meta(
    history: list[dict], *, profile_home=None, image_urls: bool = True, include_tool_results: bool = False
) -> tuple[list[dict], bool, bool]:
    """投影历史消息并在开启 include_tool_results 时返回回执覆盖完整度与帧预算裁剪标记。"""
    from agent.history_commentary import project_history_commentary

    messages = []
    tool_call_args = {}
    for m in history:
        if not isinstance(m, dict):
            continue
        m = project_compaction_message_for_display(m)
        if m is None:
            continue
        role = m.get("role")
        # display_kind="hidden": model-facing scaffolding the "[System:" sniff does not catch.
        if role not in _HISTORY_ROLES or m.get("display_kind") == "hidden":
            continue
        content_text = _user_image_display_text(m.get("content")) if role == "user" else None
        if content_text is None:
            content_text = _coerce_message_text(m.get("content"), image_urls=image_urls)
        display_segments: list[str] | None = None
        if role == "user" and not m.get("display_kind"):
            projected_segments, is_hidden_merged = _project_merged_user_segments(content_text, m)
            if is_hidden_merged:
                continue
            if projected_segments is not None:
                content_text = "\n\n".join(projected_segments)
                if len(projected_segments) > 1:
                    display_segments = [_DISCORD_TRIGGERING_NOTE_RE.sub(r"\1", seg) for seg in projected_segments]
        if _is_display_hidden_marker(role, content_text):
            continue
        if role == "user":
            content_text = _DISCORD_TRIGGERING_NOTE_RE.sub(r"\1", content_text)
        if role == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                fn, tc_id = tc.get("function", {}), tc.get("id", "")
                if tc_id and fn.get("name"):
                    try:
                        args = json.loads(fn.get("arguments", "{}"))
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                    tool_call_args[tc_id] = (fn["name"], args)
        if role == "user" and m.get("display_kind") == STEER_DISPLAY_KIND:
            # Mid-turn /steer: show the user's own words, not the model-facing marker wrapper.
            from agent.conversation_compression import _extract_steer_text_from_message
            content_text = _extract_steer_text_from_message(m) or content_text
        if role == "tool":
            tc_name, tc_args = tool_call_args.get(m.get("tool_call_id") or "", (None, None))
            name = tc_name or m.get("tool_name") or "tool"
            args = tc_args or {}
            # `context` is an 80-char preview; ship args so a full-call renderer isn't truncated.
            labels = _bridged_tool_labels(name, args)
            tool_fields: dict[str, Any] = {}
            if include_tool_results:
                compacted, omitted = _compact_tool_result_for_resume(name, m.get("content"))
                if omitted:
                    tool_fields["content_omitted"] = True
                else:
                    tool_fields["content"] = compacted
            elif name in {"write_file", "patch", "skill_manage"}:
                tool_fields["content"] = m.get("content")
            messages.append({"role": "tool", "name": name, "context": _tool_ctx(name, args),
                             **tool_fields,
                             **{key: m[key] for key in ("tool_call_id", "timestamp", "display_metadata", "message_uid")
                                if m.get(key) is not None},
                             **({"args": args} if args else {}), **({"labels": labels} if labels else {})})
            continue
        # Assistant detail sidecars can carry the only visible reply or reasoning after resume/reload.
        has_assistant_detail = role == "assistant" and any(m.get(key) for key in _HISTORY_ASSISTANT_DETAIL_KEYS)
        if not content_text.strip() and not has_assistant_detail:
            continue
        msg = {"role": role, "text": content_text}
        if m.get("message_uid"):
            msg["message_uid"] = m["message_uid"]
        # Authoring time (Unix seconds) for display.timestamps; display-only.
        # Display-only: never fed back into model context. See #41531.
        ts = m.get("timestamp")
        if isinstance(ts, (int, float)) and ts > 0:
            msg["timestamp"] = float(ts)
        # Durable row identity (_rows_to_conversation); reactions etc. address persisted messages by it.
        if m.get("_row_id") is not None:
            msg["row_id"] = m["_row_id"]
        # A user turn shows its skill invocation, never the expanded body (rewind re-sends by ordinal).
        invocation = _skill_scaffold_projection(content_text) if role == "user" else ""
        if invocation:
            msg.update(text=invocation, display_kind="skill_invocation")
        if role == "assistant":
            msg.update((key, m[key]) for key in _HISTORY_ASSISTANT_DETAIL_KEYS if m.get(key) is not None)
        # Display-only timeline metadata (model switches, delegation events).
        display_kind = m.get("display_kind") or _legacy_display_kind(role, content_text)
        if display_kind:
            msg["display_kind"] = display_kind
        if display_segments is not None:
            msg["display_segments"] = display_segments
        if m.get("display_metadata"):
            public_meta = _sanitize_public_display_metadata(m["display_metadata"])
            if public_meta:
                msg["display_metadata"] = public_meta
        messages.append(msg)
    projected = project_history_commentary(messages, home=profile_home)
    if not include_tool_results:
        return projected, False, False
    return _enforce_resume_wire_budget(projected)


def _history_to_messages(
    history: list[dict], *, profile_home=None, image_urls: bool = True, include_tool_results: bool = False
) -> list[dict]:
    """``image_urls=False`` is the ``inline_images=false`` projection (#116511): image parts render ``[image]``
    so a remote client's history read stays kilobytes instead of re-transmitting every stored attachment."""
    return _history_to_messages_with_meta(
        history,
        profile_home=profile_home,
        image_urls=image_urls,
        include_tool_results=include_tool_results,
    )[0]


def _coerce_seed_history(value: Any) -> list[dict]:
    history = []
    for item in value if isinstance(value, list) else ():
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant", "system"):
            continue
        content = item.get("text") if item.get("content") is None else item.get("content")
        if isinstance(content, str) and content.strip():
            row = {"role": item["role"], "content": content}
            # "hidden" is the one display_kind a seeding client may author: model-facing scaffolding the
            # renderer must not paint (a guided-chat runbook). Every other kind is stamped by the gateway
            # at turn time, so it is not accepted from the wire.
            if item.get("display_kind") == "hidden":
                row["display_kind"] = "hidden"
            history.append(row)
    return history


def _inflight_text(value: Any) -> str:
    return _content_display_text(value).strip()


def _start_inflight_turn(
    session: dict, text: Any, *, display_kind: str | None = None,
    display_metadata: dict | None = None,
) -> None:
    now = time.time()
    turn = {
        "assistant": "", "started_at": now, "streaming": True, "updated_at": now,
        "user": _inflight_text(text),
    }
    if display_kind:
        turn["display_kind"] = display_kind
    if isinstance(display_metadata, dict):
        turn["display_metadata"] = dict(display_metadata)
    session["inflight_turn"] = turn


def _append_inflight_delta(session: dict, delta: Any) -> None:
    text = "" if delta is None else str(delta)
    if not text:
        return
    turn = session.get("inflight_turn")
    if not isinstance(turn, dict):
        turn = {"assistant": "", "streaming": True, "user": ""}
    turn.update(assistant=f"{turn.get('assistant') or ''}{text}", streaming=True, updated_at=time.time())
    session["inflight_turn"] = turn


def _record_inflight_correction(session: dict, text: Any) -> None:
    """Record an accepted mid-turn correction on the live turn — appended, never written over ``user``,
    so a resuming client can rebuild BOTH bubbles."""
    correction = _inflight_text(text)
    turn = session.get("inflight_turn")
    if not correction or not isinstance(turn, dict):
        return
    # correction_offsets: arrival-order boundary (assistant chars already streamed) so resuming clients
    # place the bubble between the output seen and the output redirected.
    turn = dict(turn)
    turn["corrections"] = [*(turn.get("corrections") or []), correction]
    turn["correction_offsets"] = [*(turn.get("correction_offsets") or []), len(str(turn.get("assistant") or ""))]
    turn["updated_at"] = time.time()
    session["inflight_turn"] = turn


def _clear_inflight_turn(session: dict) -> None:
    session["inflight_turn"] = None
    # A turn that never reached the agent (cancelled/refused before ready) leaves its submit-time row
    # as the durable record of the send; a later turn must not adopt it as its own input.
    session.pop("_submit_user_row", None)


def _fail_inflight_turn(session: dict, error: Any, error_surface: Optional[dict] = None) -> None:
    """Mark the in-flight turn terminal-error but keep it replayable: a failure's terminal frame can be lost on
    WS disconnect and the turn may never have been committed, so the snapshot lets ``session.resume`` replay
    prompt, partial text and error. Lives until the next turn starts or the session closes. Caller holds history_lock."""
    message = str(error) if not isinstance(error, BaseException) else (str(error) or type(error).__name__)
    now = time.time()
    turn = session.get("inflight_turn")
    if not isinstance(turn, dict):
        turn = {"assistant": "", "user": "", "started_at": now}
    turn.update(
        assistant=str(turn.get("assistant") or ""), user=str(turn.get("user") or ""),
        error=message or "turn failed", status="error", recoverable=True,
    )
    if error_surface:  # {layer, code, retryable} so a reconnect renders the same layered error card
        turn["error_surface"] = dict(error_surface)
    else:
        turn.pop("error_surface", None)
    turn.update(streaming=False, updated_at=now)
    session["inflight_turn"] = turn
    # The turn is over (build failed, agent missing, prologue raised): the submit-time row stays as the
    # durable record of the send, but a later turn must not adopt it as its own input.
    session.pop("_submit_user_row", None)


_TURN_FAILURE_DETAIL_LIMIT = 240
# Shortest prompt run counting as a quote-back: above shared boilerplate, below a quoted sentence.
_TURN_PROMPT_ECHO_WINDOW = 24
# Ceiling on the prompt we shingle (an @-expanded prompt can carry a whole file).
_TURN_PROMPT_ECHO_MAX_PROMPT = 65536


def _strip_prompt_echo(message: str, prompt: Any) -> str:
    """Blank runs of the submitted prompt that ``message`` quotes back: secret redaction is pattern-based and a
    provider 4xx echoing the request carries private prose matching no pattern. Any ``_TURN_PROMPT_ECHO_WINDOW``+
    char run shared with the prompt (or its JSON-escaped form) becomes ``<prompt>``; shingles keep it linear."""
    if not message or not prompt:
        return message
    needle = " ".join(str(prompt).split())[:_TURN_PROMPT_ECHO_MAX_PROMPT]
    window = _TURN_PROMPT_ECHO_WINDOW
    if len(needle) < window or len(message) < window:
        return message
    shingles = {needle[i:i + window] for i in range(len(needle) - window + 1)}
    escaped = json.dumps(needle)[1:-1]
    if escaped != needle:
        shingles.update(escaped[i:i + window] for i in range(len(escaped) - window + 1))
    out: list[str] = []
    i, n = 0, len(message)
    while i <= n - window:
        if message[i:i + window] in shingles:
            j = i + window
            while j < n and message[j - window + 1:j + 1] in shingles:
                j += 1
            out.append("<prompt>")
            i = j
        else:
            out.append(message[i])
            i += 1
    out.append(message[i:])
    return "".join(out)


def _turn_failure_detail(error: Any, reason: Any = None, prompt: Any = None) -> str:
    """Why a turn failed, for the ``tui turn finished`` bookend: ``""`` when nothing to say, else a fragment with
    its own leading space. ``redact_sensitive_text`` removes credentials; ``_strip_prompt_echo`` removes a 4xx
    body quoting ``prompt`` back. This record may gain failure detail, never the user's own content.

    86865 added the bookend to trace compression rotations, so it logs identities and a coarse ``status``
    and deliberately logs no content. 89117 is what the missing cause costs: a report consisting of two
    lines reading ``status=error error_retained=True duration=0.9s`` with no way to tell a provider 4xx from
    a budget wall from a crashed finalizer. The returned-error path -- the one a 0.9 s failure almost always
    takes -- emits no other log line at all; only the exception path prints to stderr, which is why the
    quiet failures are the ones that get filed. See #86865, #89117.
    Content discipline follows #86865's, and it takes two separate steps because it is two separate
    contracts. It does nothing about a 4xx body that quotes the request back, because ordinary private prose
    is not pattern-shaped -- so ``_strip_prompt_echo`` removes that separately, using the submitted
    ``prompt`` itself as the thing to look for.
    """
    reason_text = str(reason or "").strip()
    message = str(error or "").strip()
    if isinstance(error, BaseException):
        message = message or type(error).__name__
    if not message and not reason_text:
        return ""
    try:
        from agent.redact import redact_sensitive_text
        message = redact_sensitive_text(message, force=True)
    except Exception:
        message = "<unredactable>"  # never fail open
    message = " ".join(message.split())
    # After the collapse (same shape both sides), before truncation (a quote must not survive the cut).
    message = _strip_prompt_echo(message, prompt)
    if len(message) > _TURN_FAILURE_DETAIL_LIMIT:
        message = message[:_TURN_FAILURE_DETAIL_LIMIT] + "\u2026"
    out = " failure_reason=%s" % " ".join(reason_text.split()) if reason_text else ""
    return out + (" cause=%r" % message if message else "")


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
