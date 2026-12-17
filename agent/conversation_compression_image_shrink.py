"""模型供应商因图片过大或请求体 413 拒收时，按写时复制策略自动重编码内联图片并按路由缓存。

移植自 Hermes Agent v1.0.6（PR #167519），挂接于：
- ``agent/vision_message_prep.py``（``_try_shrink_image_parts_in_messages``）
- ``agent/turn_recovery.py``（``image_too_large`` 恢复路径）
- ``agent/turn_overflow.py``（HTTP 413 优先缩图与单轮超限防重置守卫）
- ``agent/turn_context.py``（后续轮次复用路由缓存，保持提示词缓存前缀字节稳定）
"""

from __future__ import annotations

from collections import OrderedDict
import contextlib
import hashlib
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)


# 4 MB 给 Anthropic 5 MB 上限留出编码余量；缩图仅在供应商明确拒收后触发。
_IMAGE_SHRINK_TARGET_BYTES = 4 * 1024 * 1024
_MIN_413_IMAGE_BYTES = 256 * 1024
_MIN_413_PER_IMAGE_BYTES = 128 * 1024
_DEFAULT_413_TOTAL_IMAGE_BUDGET = 4 * 1024 * 1024
_AGGRESSIVE_413_TOTAL_IMAGE_BUDGET = 1536 * 1024
_PAYLOAD_LIMIT_MIN_BYTES = 64 * 1024
_PAYLOAD_LIMIT_MAX_BYTES = 512 * 1024 * 1024
_SHRUNK_IMAGE_CACHE_MAX = 32
_BYTE_UNIT_MULTIPLIERS = {
    "byte": 1,
    "bytes": 1,
    "kb": 1024,
    "kib": 1024,
    "mb": 1024 * 1024,
    "mib": 1024 * 1024,
    "gb": 1024 * 1024 * 1024,
    "gib": 1024 * 1024 * 1024,
}
_BYTE_SIZE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(bytes?|kib|kb|mib|mb|gib|gb)\b", re.IGNORECASE)
_IMAGE_SUFFIX_BY_MIME = {
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/bmp": ".bmp",
}


def parse_payload_limit_bytes(error_msg: str) -> Optional[int]:
    """从 413 报错文本解析供应商声明的请求体字节上限；无法解析时返回 None。

    当报错同时出现发送体积与上限（例如 ``18.5 MB exceeds 10 MB``）时，
    因触发 413 必然满足 ``sent > cap``，取较小的合法值作为上限。
    """
    if not isinstance(error_msg, str) or not error_msg:
        return None
    candidates: list[int] = []
    for raw_num, raw_unit in _BYTE_SIZE_RE.findall(error_msg):
        mult = _BYTE_UNIT_MULTIPLIERS.get(raw_unit.lower())
        if not mult:
            continue
        size = int(float(raw_num) * mult)
        if _PAYLOAD_LIMIT_MIN_BYTES <= size <= _PAYLOAD_LIMIT_MAX_BYTES:
            candidates.append(size)
    return min(candidates) if candidates else None


def _extract_part_data_url(part: Any) -> Optional[str]:
    """提取 Anthropic 或 OpenAI 图片分片携带的内联 ``data:`` URL，不含则返回 None。"""
    if not isinstance(part, dict):
        return None
    ptype = part.get("type")
    if ptype == "image":
        url = _source_to_data_url(part.get("source"))
    elif ptype in {"image_url", "input_image"}:
        image_value = part.get("image_url")
        url = image_value.get("url") if isinstance(image_value, dict) else image_value
    else:
        return None
    return url if isinstance(url, str) and url.startswith("data:") else None


def _replace_part_data_url(part: dict, new_url: str) -> Optional[dict]:
    """以写时复制方式返回承载 ``new_url`` 的新分片字典，不支持则返回 None。"""
    ptype = part.get("type")
    if ptype == "image":
        source = part.get("source")
        if isinstance(source, dict):
            return {**part, "source": _write_data_url_to_source(source, new_url)}
        return None
    if ptype in {"image_url", "input_image"}:
        image_value = part.get("image_url")
        if isinstance(image_value, dict):
            return {**part, "image_url": {**image_value, "url": new_url}}
        if isinstance(image_value, str):
            return {**part, "image_url": new_url}
    return None


def _iter_data_url_parts(api_messages: list):
    """遍历消息中所有内联 ``data:`` 图片分片，产出 ``(msg_idx, part_idx, part, url)``。"""
    for msg_idx, msg in enumerate(api_messages or ()):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part_idx, part in enumerate(content):
            url = _extract_part_data_url(part)
            if url is not None:
                yield msg_idx, part_idx, part, url


def _water_fill_per_image_budget(
    lengths: list[int],
    total_budget: int,
    *,
    min_per_image: int = _MIN_413_PER_IMAGE_BYTES,
) -> Optional[int]:
    """水填充算法计算单图字节上限：尽量不误伤本就很小的图片，只压大图以落入总预算。"""
    remaining = total_budget
    pending = sorted(lengths)
    for idx, size in enumerate(pending):
        share = remaining // (len(pending) - idx)
        if size <= share:
            remaining -= size
        else:
            target = max(min_per_image, min(_IMAGE_SHRINK_TARGET_BYTES, share))
            return target if max(pending) > target else None
    return None


def compute_payload_image_target_bytes(
    api_messages: list,
    *,
    total_serialized_bytes: int,
    error_msg: str = "",
    aggressive: bool = False,
) -> Optional[int]:
    """计算 HTTP 413 恢复时的单图字节目标；若图片并非超限主因则返回 None。"""
    lengths = [len(url) for _, _, _, url in _iter_data_url_parts(api_messages)]
    if not lengths:
        return None
    total_img = sum(lengths)
    limit_bytes = parse_payload_limit_bytes(error_msg)
    # 即使单张小图也可能导致整包越过明确上限；仅在删掉图片仍无法落回上限时才跳过缩图。
    crosses_cap = limit_bytes is not None and total_serialized_bytes - total_img < limit_bytes <= total_serialized_bytes
    if not crosses_cap and (
        total_img < _MIN_413_IMAGE_BYTES
        or (total_img < 1024 * 1024 and total_img < total_serialized_bytes * 0.15)
    ):
        return None
    min_per_image = _MIN_413_PER_IMAGE_BYTES
    if limit_bytes is not None:
        non_image = max(0, total_serialized_bytes - total_img)
        # 预留 30% 给系统提示词、工具声明与 JSON 封装开销。
        safe_body = int(limit_bytes * 0.70)
        if non_image >= limit_bytes and total_img < safe_body:
            return None
        if not aggressive:
            headroom = safe_body - non_image if non_image < safe_body else int((limit_bytes - non_image) * 0.85)
            if crosses_cap and headroom > 0:
                min_per_image = min(_MIN_413_PER_IMAGE_BYTES, max(16 * 1024, headroom // len(lengths)))
            budget_from_cap = max(min_per_image * len(lengths), headroom)
            total_budget = min(budget_from_cap, int(total_img * 0.65))
        else:
            if crosses_cap and limit_bytes > non_image:
                min_per_image = min(
                    _MIN_413_PER_IMAGE_BYTES,
                    max(16 * 1024, int((limit_bytes - non_image) * 0.60) // len(lengths)),
                )
            total_budget = min(_AGGRESSIVE_413_TOTAL_IMAGE_BUDGET, int(total_img * 0.40))
    elif aggressive:
        total_budget = min(_AGGRESSIVE_413_TOTAL_IMAGE_BUDGET, int(total_img * 0.40))
    else:
        total_budget = min(_DEFAULT_413_TOTAL_IMAGE_BUDGET, int(total_img * 0.45))
    return _water_fill_per_image_budget(lengths, total_budget, min_per_image=min_per_image)


def snapshot_image_urls(api_messages: list) -> dict[tuple[int, int], str]:
    """记录缩图前 ``{(msg_idx, part_idx): data_url}`` 快照。"""
    return {(m_idx, p_idx): url for m_idx, p_idx, _, url in _iter_data_url_parts(api_messages)}


def collect_image_url_replacements(before: dict[tuple[int, int], str], api_messages: list) -> dict[str, str]:
    """收集缩图前后发生变化的 ``original_url -> new_url`` 映射。"""
    if not before:
        return {}
    replacements: dict[str, str] = {}
    for m_idx, p_idx, _, new_url in _iter_data_url_parts(api_messages):
        orig_url = before.get((m_idx, p_idx))
        if orig_url and orig_url != new_url:
            replacements[orig_url] = new_url
    return replacements


def _normalize_route_base_url(raw: Any) -> str:
    """仅规范化协议与主机名大小写，保留路径大小写（区分大小写敏感的路由前缀）。"""
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urlsplit(text)
    if not parsed.scheme or not parsed.netloc:
        return text
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, parsed.fragment))


def _route_cache_key(agent: Any) -> tuple[str, str, str, str]:
    return (
        str(getattr(agent, "provider", None) or "").strip().lower(),
        _normalize_route_base_url(getattr(agent, "base_url", None)),
        str(getattr(agent, "model", None) or "").strip(),
        str(getattr(agent, "api_mode", None) or "").strip().lower(),
    )


def _url_digest(url: str) -> str:
    return hashlib.sha256(url.encode("ascii", "replace")).hexdigest()


def _get_shrunk_image_cache(agent: Any) -> Optional[OrderedDict]:
    try:
        cache = agent._shrunk_image_cache
    except AttributeError:
        return None
    return cache if isinstance(cache, OrderedDict) else None


def has_cached_image_shrinks(agent: Any) -> bool:
    """当前 agent 是否持有按路由缓存的缩图记录。"""
    return bool(_get_shrunk_image_cache(agent))


def record_shrunk_image_replacements(
    agent: Any,
    replacements: dict[str, str],
    *,
    active_urls: Optional[Any] = None,
) -> None:
    """按 ``(provider, base_url, model)`` 路由记忆缩图结果，使后续工具循环与重放复用完全相同字节而不污染持久化历史。"""
    if not replacements:
        return
    cache = _get_shrunk_image_cache(agent)
    if cache is None:
        cache = OrderedDict()
        agent._shrunk_image_cache = cache
    rkey = _route_cache_key(agent)
    protected: set[tuple[tuple[str, str, str], str]] = set()
    for orig_url, shrunk_url in replacements.items():
        if not orig_url or not shrunk_url or orig_url == shrunk_url:
            continue
        # 二次压缩进一步缩小了第一轮产物时，原地更新原始键，避免中间键占位挤出活跃条目。
        chained = False
        for existing_key, existing_val in list(cache.items()):
            if existing_key[0] == rkey and existing_val == orig_url:
                cache[existing_key] = shrunk_url
                cache.move_to_end(existing_key)
                protected.add(existing_key)
                chained = True
        if not chained:
            entry_key = (rkey, _url_digest(orig_url))
            cache[entry_key] = shrunk_url
            cache.move_to_end(entry_key)
            protected.add(entry_key)
    if active_urls:
        active_set = {u for u in active_urls if isinstance(u, str) and u}
        active_digests = {_url_digest(u) for u in active_set}
        for existing_key, existing_val in list(cache.items()):
            if existing_key[0] == rkey and (existing_key[1] in active_digests or existing_val in active_set):
                cache.move_to_end(existing_key)
                protected.add(existing_key)
    max_entries = max(_SHRUNK_IMAGE_CACHE_MAX, len(protected))
    while len(cache) > max_entries:
        cache.popitem(last=False)


def apply_cached_image_shrinks(agent: Any, api_messages: list) -> int:
    """以写时复制方式将当前路由已缓存的缩图应用到 ``api_messages``。"""
    cache = _get_shrunk_image_cache(agent)
    if not cache or not api_messages:
        return 0
    rkey = _route_cache_key(agent)
    if not any(key[0] == rkey for key in cache):
        return 0
    replaced = 0
    for msg in api_messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        new_content: list | None = None
        for part_idx, part in enumerate(content):
            url = _extract_part_data_url(part)
            if url is None:
                continue
            entry_key = (rkey, _url_digest(url))
            shrunk = cache.get(entry_key)
            if shrunk is None or shrunk == url:
                continue
            if isinstance(cache, OrderedDict):
                cache.move_to_end(entry_key)
            replacement = _replace_part_data_url(part, shrunk)
            if replacement is not None:
                if new_content is None:
                    new_content = list(content)
                new_content[part_idx] = replacement
                replaced += 1
        if new_content is not None:
            msg["content"] = new_content
    return replaced


def shrink_and_cache_image_parts(agent: Any, api_messages: list, **shrink_kwargs: Any) -> bool:
    """执行缩图并将替换结果按当前路由记入缓存。"""
    before_urls = snapshot_image_urls(api_messages)
    if not agent._try_shrink_image_parts_in_messages(api_messages, **shrink_kwargs):
        return False
    record_shrunk_image_replacements(
        agent,
        collect_image_url_replacements(before_urls, api_messages),
        active_urls=before_urls.values(),
    )
    return True


def _data_url_mime(header: str, default: str = "image/jpeg") -> str:
    """从 ``data:`` URL 头部解析 ``image/*`` MIME 类型，缺省回退 ``default``。"""
    if header.startswith("data:"):
        candidate = header[len("data:") :].split(";", 1)[0].strip()
        if candidate.startswith("image/"):
            return candidate
    return default


def _decode_pixels(data_url: str) -> Optional[tuple]:
    """解析 base64 图片的 ``(width, height)``；缺少 Pillow 或数据损坏时返回 None。"""
    try:
        import base64
        import io
        _, _, data_d = data_url.partition(",")
        if not data_d or not data_url.startswith("data:"):
            return None
        from PIL import Image
        with Image.open(io.BytesIO(base64.b64decode(data_d))) as _img:
            return _img.size
    except Exception:
        return None


def _shrink_data_url(
    url: str,
    *,
    max_dimension: int,
    resize_fn: Any,
    target_bytes: Optional[int] = None,
    force_jpeg: bool = False,
) -> tuple:
    """缩放单张 data URL，返回 ``(resized_url, unshrinkable)``。

    验收标准与触发维度保持一致：因字节超限触发必须缩小字节；因像素超限触发则允许压缩后像素达标即放行。
    """
    effective_target = (
        target_bytes if isinstance(target_bytes, int) and target_bytes > 0 else _IMAGE_SHRINK_TARGET_BYTES
    )
    if not isinstance(url, str) or not url.startswith("data:"):
        return None, False
    triggered_by = "bytes" if len(url) > effective_target else None
    if triggered_by is None:
        dims = _decode_pixels(url)
        if dims is None or max(dims) <= max_dimension:
            return None, False
        triggered_by = "dimension"
    try:
        header, _, data = url.partition(",")
        mime = _data_url_mime(header)
        import base64 as _b64
        raw = _b64.b64decode(data)
        tmp = tempfile.NamedTemporaryFile(
            prefix="hermes_shrink_", suffix=_IMAGE_SUFFIX_BY_MIME.get(mime, ".jpg"), delete=False
        )
        try:
            tmp.write(raw)
            tmp.close()
            resize_kwargs: dict[str, Any] = {
                "mime_type": mime,
                "max_base64_bytes": effective_target,
                "max_dimension": max_dimension,
            }
            if force_jpeg:
                resize_kwargs["force_jpeg"] = True
            resized = resize_fn(Path(tmp.name), **resize_kwargs)
        finally:
            with contextlib.suppress(Exception):
                Path(tmp.name).unlink(missing_ok=True)
        if not resized:
            return None, True
        new_dims = _decode_pixels(resized)
        if triggered_by == "bytes":
            ok = len(resized) < len(url) and (new_dims is None or max(new_dims) <= max_dimension)
        elif new_dims is not None:
            ok = max(new_dims) <= max_dimension
        else:
            ok = len(resized) < len(url)
        return (resized, False) if ok else (None, True)
    except Exception as exc:
        logger.warning("image-shrink recovery: re-encode failed — %s", exc)
        return None, triggered_by is not None


def _source_to_data_url(source: Any) -> Optional[str]:
    """将 Anthropic ``{"type": "base64", ...}`` 图片源转换为 data URL。"""
    if not isinstance(source, dict) or source.get("type") != "base64":
        return None
    data = source.get("data")
    if not isinstance(data, str) or not data:
        return None
    media_type = str(source.get("media_type") or "image/jpeg").strip()
    return f"data:{media_type if media_type.startswith('image/') else 'image/jpeg'};base64,{data}"


def _write_data_url_to_source(source: dict, data_url: str) -> dict:
    """以写时复制方式返回承载重编码数据的新 Anthropic 图片源字典。"""
    header, _, data = data_url.partition(",")
    return {**source, "type": "base64", "media_type": _data_url_mime(header), "data": data}


def try_shrink_image_parts_in_messages(
    api_messages: list,
    *,
    max_dimension: int = 8000,
    target_bytes: Optional[int] = None,
    force_jpeg: bool = False,
    allow_partial: bool = False,
) -> bool:
    """写时复制重编码消息中的超大内联图片，用于从 image-too-large 或 HTTP 413 恢复。

    当 ``allow_partial=True``（整包 413 恢复）时，即使个别图片无法进一步缩小，
    只要总内联图片字节降幅达到 5% 以上仍视为有效进展并允许重试。
    """
    if not api_messages:
        return False
    try:
        from tools.vision_tools import _resize_image_for_vision
    except Exception as exc:
        logger.warning("image-shrink recovery: vision_tools unavailable — %s", exc)
        return False
    effective_target = (
        target_bytes if isinstance(target_bytes, int) and target_bytes > 0 else _IMAGE_SHRINK_TARGET_BYTES
    )
    changed_count = 0
    unshrinkable_oversized = 0
    bytes_before = 0
    bytes_after = 0

    def _shrink(url: Any) -> tuple:
        return _shrink_data_url(
            url,
            max_dimension=max_dimension,
            resize_fn=_resize_image_for_vision,
            target_bytes=effective_target,
            force_jpeg=force_jpeg,
        )

    for msg in api_messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        new_content: list | None = None
        for part_idx, part in enumerate(content):
            url = _extract_part_data_url(part)
            if url is None:
                continue
            bytes_before += len(url)
            resized, unshrinkable = _shrink(url)
            replacement = _replace_part_data_url(part, resized) if resized else None
            if replacement is not None and resized is not None:
                if new_content is None:
                    new_content = list(content)
                new_content[part_idx] = replacement
                changed_count += 1
                bytes_after += len(resized)
            else:
                bytes_after += len(url)
                if unshrinkable:
                    unshrinkable_oversized += 1
        if new_content is not None:
            msg["content"] = new_content
    target_mb = effective_target / (1024 * 1024)
    if changed_count:
        logger.info("image-shrink recovery: re-encoded %d image part(s) to fit under %.2f MB", changed_count, target_mb)
    if unshrinkable_oversized:
        if allow_partial and changed_count > 0 and bytes_before > 0 and bytes_after < bytes_before * 0.95:
            logger.info(
                "image-shrink recovery: %d image part(s) stayed unshrinkable, but total inline image "
                "payload shrank (%d -> %d bytes) — retrying",
                unshrinkable_oversized, bytes_before, bytes_after,
            )
            return True
        logger.warning(
            "image-shrink recovery: %d oversized image part(s) could not be "
            "shrunk under %.2f MB — not retrying (would re-send rejected payload)",
            unshrinkable_oversized,
            target_mb,
        )
        return False
    return changed_count > 0
