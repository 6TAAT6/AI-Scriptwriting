"""批量并行子代理提示词缓存预热门（``delegation.prefix_stagger_seconds``，移植自 Hermes Agent v1.0.6）。

同一批并行子代理通常共享相同的 tools[] 与系统提示词前缀，仅首个用户目标不同。
若同时发出首轮请求，每个子代理都会错过供应商提示词缓存而全额付费。
本门控允许首个子代理（leader）立即发起请求，同路由且开启提示词缓存的兄弟子代理仅等待至
leader 收到首个流式数据块、执行结束或达到最大等待上限即刻放行，用极小首字延迟换取显著缓存命中降本。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional

# 流式响应首个数据块到达时由传输层写入的活动状态标识。
_FIRST_CHUNK_ACTIVITY = "receiving stream response"
_POLL_S = 0.05


def _route_key(child: Any) -> tuple:
    return tuple(getattr(child, attr, None) for attr in ("provider", "base_url", "model", "api_mode"))


def _caches_prompts(child: Any) -> bool:
    """仅对已明确启用提示词缓存的路由生效，避免对无缓存路由引入纯等待延迟。"""
    return getattr(child, "_use_prompt_caching", False) is True


def _first_response_started(child: Any) -> bool:
    return (getattr(child, "session_api_calls", 0) or 0) >= 1 or (
        getattr(child, "_last_activity_desc", None) == _FIRST_CHUNK_ACTIVITY
    )


def _stop_requested(child: Any) -> bool:
    return getattr(child, "_interrupt_requested", False) is True


class PrefixCacheGate:
    """阻塞同路由且启用缓存的兄弟子代理，直至 leader 首个响应开始流式返回或超时。"""

    def __init__(self, leader: Any, max_wait_s: float) -> None:
        self.leader = leader
        self.max_wait_s = max_wait_s
        self._leader_route = _route_key(leader)
        self._leader_done = threading.Event()

    @classmethod
    def for_children(cls, children: list, max_wait_s: float) -> Optional[PrefixCacheGate]:
        """为 ``(index, task, child)`` 列表构建缓存预热门；无共享收益时返回 None。"""
        if max_wait_s <= 0 or len(children) < 2 or not _caches_prompts(children[0][2]):
            return None
        return cls(children[0][2], max_wait_s)

    def follows(self, child: Any) -> bool:
        return child is not self.leader and _caches_prompts(child) and _route_key(child) == self._leader_route

    def run(self, child: Any, run: Callable[[], Any], *, parent: Any = None) -> Optional[Any]:
        """在门控打开后执行 ``run``；等待期间或启动前若自身或父代理被中断则返回 None。"""
        if child is self.leader:
            try:
                return run()
            finally:
                self._leader_done.set()
        if self.follows(child) and not self._wait(child, parent):
            return None
        # 中断优先：无论首块到达、leader 完成还是等待超时，启动前再次复核停止标记。
        if _stop_requested(child) or (parent is not None and _stop_requested(parent)):
            return None
        return run()

    def _wait(self, child: Any, parent: Any) -> bool:
        deadline = time.monotonic() + self.max_wait_s
        while True:
            if _stop_requested(child) or (parent is not None and _stop_requested(parent)):
                return False
            if self._leader_done.is_set() or _first_response_started(self.leader):
                return not (_stop_requested(child) or (parent is not None and _stop_requested(parent)))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return not (_stop_requested(child) or (parent is not None and _stop_requested(parent)))
            self._leader_done.wait(min(_POLL_S, remaining))
