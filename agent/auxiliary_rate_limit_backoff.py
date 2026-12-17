"""辅助模型遭遇临时限流（HTTP 429 / 瞬时节流）时的同凭证短退避重试（移植自 Hermes Agent v1.0.6）。

辅助客户端单次调用关闭 SDK 内置重试（``max_retries=0``），若立即重发或直接切换备选路由，
容易把本来 1~4 秒即可恢复的瞬时限流误判为不可用。本模块通过恢复阶梯产出一个 ``wait`` 步骤，
由同步与异步驱动统一按 ``Retry-After``（上限 5 秒）或抖动退避等待一次后再重发；
若供应商要求更长冷却时间，则不阻塞当前任务，直接放行进入凭证轮换或备选路由。
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from agent import retry_utils

logger = logging.getLogger(__name__)

# 同凭证最多等待重试 1 次，之后交由凭证池轮换与备选供应商链处理。
RATE_LIMIT_RETRIES = 1
RATE_LIMIT_BACKOFF_BASE = 1.0
RATE_LIMIT_BACKOFF_CAP = 4.0
# 辅助调用（压缩、标题、摘要）不值得死等过长冷却，超过 5 秒直接轮换或回退。
RATE_LIMIT_RETRY_AFTER_CAP = 5.0


def rate_limit_retry_after(exc: Exception) -> Optional[float]:
    """解析供应商声明的限流冷却秒数（HTTP ``Retry-After`` 头或错误体），无有效值返回 None。"""
    response = getattr(exc, "response", None)
    value: Optional[float] = None
    if response is not None:
        headers = getattr(response, "headers", None)
        if headers is not None:
            value = retry_utils.parse_retry_after_seconds(headers)
        elif isinstance(response, dict):
            value = retry_utils.parse_retry_after_seconds(
                response.get("ResponseMetadata", {}).get("HTTPHeaders")
            )
    if value is None:
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            raw_ra = body.get("retry_after")
            if raw_ra is None and isinstance(body.get("error"), dict):
                raw_ra = body["error"].get("retry_after")
            if raw_ra is not None:
                value = retry_utils.parse_retry_after_seconds(raw_ra)
    return value if value is not None and value > 0 else None


def rate_limit_wait(exc: Exception, attempt: int) -> Optional[float]:
    """返回第 ``attempt`` 次（从 1 开始）同凭证重试的等待秒数；若声明冷却超出上限返回 None。"""
    declared = rate_limit_retry_after(exc)
    if declared is not None:
        return declared if declared <= RATE_LIMIT_RETRY_AFTER_CAP else None
    return retry_utils.jittered_backoff(
        attempt,
        base_delay=RATE_LIMIT_BACKOFF_BASE,
        max_delay=RATE_LIMIT_BACKOFF_CAP,
    )


def rate_limit_retry_rungs(
    first_err: Exception,
    route: Any,
    kwargs: dict[str, Any],
    accept: Optional[Callable[[Exception], bool]] = None,
):
    """阶梯生成器：遇到非欠费类 429 临时限流时先退避等待并同凭证重试一次。

    返回 ``(response, None)`` 或 ``(None, narrowed_err)`` 交给后续凭证/备选阶梯处理。
    """
    from agent.auxiliary_client import (
        _LadderStep,
        _credential_rung_accepts,
        _is_payment_error,
        _is_rate_limit_error,
        _rung,
    )

    if not (_is_rate_limit_error(first_err) and not _is_payment_error(first_err)):
        return None, first_err

    label = f"{route.task or 'call'}{route.tag}"
    rung_accept = accept or _credential_rung_accepts
    current_err = first_err
    for attempt in range(1, RATE_LIMIT_RETRIES + 1):
        wait = rate_limit_wait(current_err, attempt)
        if wait is None:
            logger.info(
                "Auxiliary %s: provider asked for a %.0fs cooldown; not waiting it out",
                label,
                rate_limit_retry_after(current_err) or 0.0,
            )
            break
        logger.info(
            "Auxiliary %s: rate limited (attempt %d/%d); retrying after %.2fs",
            label,
            attempt,
            RATE_LIMIT_RETRIES,
            wait,
        )
        yield _LadderStep("wait", (wait,))
        resp, current_err = yield from _rung(
            _LadderStep("call", (route.client, kwargs)),
            rung_accept,
        )
        if current_err is None:
            return resp, None
        if not (_is_rate_limit_error(current_err) and not _is_payment_error(current_err)):
            break
    return None, current_err
