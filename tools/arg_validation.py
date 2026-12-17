"""工具参数名与必填项前置校验（移植自 Hermes Agent v1.0.6）。

行为契约：
- 内置工具缺少必填参数时在调用前直接拒绝，明确指出缺失字段名及枚举候选值；
- 内置工具传入未声明的额外参数时仍保持原样执行，但在 JSON 结果中追加 ``_warning`` 提醒模型；
- 第三方工具（MCP / 插件）若显式闭合对象（``additionalProperties: false``），传入未知参数
  （尤其是模型误将参数二次包裹在 ``arguments`` 字段下）会在执行前直接拒绝，避免静默丢参。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from tools.registry import ToolEntry, registry, tool_error

logger = logging.getLogger(__name__)

# 存在联合或引用关键字时，顶层 properties/required 不再完整穷举合法参数集合。
_OPEN_ROOT_KEYWORDS = ("anyOf", "oneOf", "allOf", "$ref", "patternProperties")


def _closed_parameters(entry: Optional[ToolEntry]) -> Optional[dict]:
    """当内置工具参数 schema 完整列举属性时返回参数字典，否则返回 None。"""
    if entry is None or not registry.is_builtin(entry):
        return None
    params = entry.schema.get("parameters")
    if not isinstance(params, dict) or not isinstance(params.get("properties"), dict) or not params["properties"]:
        return None
    if params.get("additionalProperties") or any(key in params for key in _OPEN_ROOT_KEYWORDS):
        return None
    return params


def _served_parameters(entry: ToolEntry, params: dict) -> Optional[dict]:
    """按 ``tools/registry.py`` 实际下发语义返回生效 parameters（动态覆盖整体替换）；失败返回 None 以跳过误拦。"""
    override_fn = entry.dynamic_schema_overrides
    if override_fn is None:
        return params
    try:
        overrides = override_fn()
    except Exception:
        logger.debug("Dynamic schema unavailable for %s; skipping argument checks", entry.name, exc_info=True)
        return None
    if not isinstance(overrides, dict) or "parameters" not in overrides:
        return params
    live = overrides.get("parameters")
    return live if isinstance(live, dict) else params


def _missing_and_unknown(entry: ToolEntry, params: dict, args: dict) -> tuple[list[str], list[str]]:
    unknown = [key for key in args if key not in params["properties"] and key not in entry.compat_args]
    # 使用了旧兼容参数形态时交由 handler 自行校验。
    if any(key in entry.compat_args for key in args):
        return [], unknown
    return [
        key for key in params.get("required") or ()
        if key not in args and key not in entry.self_checked_args
    ], unknown


def _with_choices(key: str, properties: dict) -> str:
    """若字段声明了 enum，则一并列出允许取值。"""
    spec = properties.get(key)
    choices = spec.get("enum") if isinstance(spec, dict) else None
    return f"{key} (one of: {', '.join(map(str, choices))})" if choices else key


def _closed_schema_refusal(entry: Optional[ToolEntry], args: Any) -> Optional[str]:
    """对最终生效 schema 显式声明 ``additionalProperties: false`` 的第三方工具拦截未声明参数。"""
    if entry is None or not isinstance(args, dict) or registry.is_builtin(entry):
        return None
    params = entry.schema.get("parameters")
    if not isinstance(params, dict):
        return None
    if entry.dynamic_schema_overrides is not None:
        params = _served_parameters(entry, params)
        if not isinstance(params, dict):
            return None
    properties = params.get("properties", {})
    if (
        not isinstance(properties, dict)
        or params.get("additionalProperties") is not False
        or any(key in params for key in _OPEN_ROOT_KEYWORDS)
    ):
        return None
    unknown = [key for key in args if key not in properties]
    if not unknown:
        return None
    valid = ", ".join(properties) or "none"
    unwrap = (
        ' Do not wrap the arguments in an "arguments" field (that shape is only for tool_call);'
        " pass each one at the top level."
        if "arguments" in unknown else ""
    )
    return tool_error(
        f"{', '.join(unknown)}: not a parameter of {entry.name}. The tool was NOT invoked. "
        f"Valid parameters: {valid}.{unwrap}"
    )


def check_tool_args(entry: Optional[ToolEntry], args: Any) -> tuple[Optional[str], list[str], str]:
    """返回 ``(refusal, unknown, valid)``：refusal 非空时直接拒调，否则透传并在必要时追加 unknown 告警。"""
    if (refusal := _closed_schema_refusal(entry, args)) is not None:
        return refusal, [], ""
    if entry is None:
        return None, [], ""
    params = _closed_parameters(entry)
    if params is None or not isinstance(args, dict):
        return None, [], ""
    name = entry.name
    missing, unknown = _missing_and_unknown(entry, params, args)
    # 仅在静态 schema 发现异常时才按需计算动态 schema，零额外热路径开销。
    if (missing or unknown) and entry.dynamic_schema_overrides is not None:
        params = _served_parameters(entry, params)
        if (
            params is None
            or not isinstance(params.get("properties"), dict)
            or not params["properties"]
            or params.get("additionalProperties")
            or any(key in params for key in _OPEN_ROOT_KEYWORDS)
        ):
            return None, [], ""
        missing, unknown = _missing_and_unknown(entry, params, args)
    valid = ", ".join(params["properties"])
    if missing:
        return tool_error(
            f"{name} is missing required argument(s): "
            f"{', '.join(_with_choices(key, params['properties']) for key in missing)}. "
            f"The tool was NOT invoked. Valid parameters: {valid}."
        ), [], valid
    return None, unknown, valid


def flag_unknown_args(result: Any, name: str, unknown: list[str], valid: str) -> Any:
    """向 JSON 对象结果追加 ``_warning`` 指出未声明参数；其他结果原样返回。"""
    if not unknown or not isinstance(result, str):
        return result
    try:
        payload = json.loads(result)
    except ValueError:
        return result
    if not isinstance(payload, dict):
        return result
    warning = (
        f"{', '.join(unknown)}: not a parameter of {name} and was probably ignored. "
        f"Valid parameters: {valid}."
    )
    previous = payload.get("_warning")
    if previous and (not isinstance(previous, str) or warning in previous):
        return result
    payload["_warning"] = f"{previous}\n{warning}" if previous else warning
    return json.dumps(payload, ensure_ascii=False)


def call_with_arg_checks(entry: Optional[ToolEntry], args: Any, call: Callable[[Any], Any]) -> Any:
    """在执行 ``call(args)`` 前置校验参数；未拒绝时执行并在存在未知参数时补充提醒。"""
    refusal, unknown, valid = check_tool_args(entry, args)
    if refusal is not None:
        return refusal
    result = call(args)
    return flag_unknown_args(result, entry.name, unknown, valid) if (unknown and entry is not None) else result
