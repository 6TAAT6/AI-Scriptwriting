"""WebSocket transport for the tui_gateway JSON-RPC server: reuses :func:`tui_gateway.server.dispatch`
verbatim so every RPC, slash command, approval flow and agent event takes the same handlers as Ink over
stdio. Wire protocol is identical to stdio (newline-delimited JSON-RPC both ways; ``gateway.ready`` right
after accept). Mount as ``@app.websocket("/api/ws") async def ws(ws): await handle_ws(ws)``."""

from __future__ import annotations

import asyncio
import contextlib
import concurrent.futures
import json
import logging
import socket
import threading
import time
from typing import Any

from tui_gateway import server
from agent.message_sanitization import _sanitize_surrogates
from tui_gateway.event_replay import replay_epoch
from tui_gateway.transport import serialize_frame

_log = logging.getLogger(__name__)

# Scale-to-zero: tell the (separate) gateway process a dashboard/desktop/TUI client is attached via
# the mtime of a marker file it reads in its idle predicate (gateway/scale_to_zero.py). Clients ping
# every 15s; one write per 5s per process is plenty.
_DASHBOARD_CLIENT_TOUCH_MIN_INTERVAL_S = 5.0
_dashboard_client_touched_at = 0.0
_dashboard_client_touch_lock = threading.Lock()


def _note_dashboard_client_activity(*, force: bool = False) -> None:
    """Refresh the dashboard-client liveness marker (throttled, best-effort)."""
    global _dashboard_client_touched_at
    now = time.monotonic()
    with _dashboard_client_touch_lock:
        if not force and now - _dashboard_client_touched_at < _DASHBOARD_CLIENT_TOUCH_MIN_INTERVAL_S:
            return
        _dashboard_client_touched_at = now
    try:
        from gateway.scale_to_zero import touch_dashboard_client_heartbeat
        touch_dashboard_client_heartbeat()
    except Exception:  # noqa: BLE001 - liveness garnish must never break the WS
        _log.debug("dashboard client heartbeat touch failed", exc_info=True)


def _sanitize_ws_text(text: str) -> str:
    """Return *text* that can be UTF-8 encoded for a WebSocket frame.

    ``json.dumps(..., ensure_ascii=False)`` happily emits lone UTF-16 surrogates; Starlette's
    ``send_text`` then raises ``UnicodeEncodeError``, which used to latch the whole connection
    closed. Same U+FFFD replacement every other Hermes transport applies.

    See #97288.
    """
    return _sanitize_surrogates(text) if text else text


# 保留旧常量名以兼容既有测试引用；WSTransport.write 已改为非阻塞入队，不再在工作线程上阻塞等待 10s。
_WS_WRITE_TIMEOUT_S = 10.0
# 每连接有界异步发送队列上限（批次数）；慢客户端积压超过上限时按 1011 主动断连，防止内存膨胀与工作线程卡死。
_WS_SEND_QUEUE_MAX = 512
# Max seconds one send_text may await the socket once it is actually running on the loop. A healthy
# socket returns from send_text without waiting (the frame lands in the transport buffer); only kernel
# backpressure parks it, so a GIL/loop stall cannot start this clock. Deliberately 3x the worker wait
# above and under the client's 45s heartbeat deadline (apps/shared json-rpc-gateway): a peer that
# cannot drain ~48 KiB in 30s is gone, and closing here starts its reconnect instead of leaving every
# later frame and RPC reply parked behind the writer lock (#106369).
_WS_SEND_DEADLINE_S = 30.0
_WS_LOG_PAYLOAD_PREVIEW = 240
# Frames read ahead of a busy dispatcher. RPCs still dispatch one at a time in arrival order, but on a
# per-connection task so the read loop keeps answering gateway.ping while a handler blocks (a lock held
# by a long compaction, a GIL-heavy turn): the client's heartbeat deadline measures the transport, not
# handler latency (#108325). A full queue parks the reader — the old serial behaviour.
_WS_DISPATCH_QUEUE_MAX = 256

# Per-token streaming frames are coalesced: buffered and flushed as a batch on a short timer instead
# of waking the loop once per token (each wakeup competes with the agent turn for the GIL). Keep this
# set to genuinely high-frequency, display-only events — anything a client must see promptly
# (tool/approval/status/completion) is non-streaming and flushes the buffer ahead of itself, so
# ordering is preserved. _TOKEN_COALESCE_S: max buffer wait (~30 fps; imperceptible).
_STREAMING_EVENT_TYPES = frozenset({"message.delta", "reasoning.delta", "thinking.delta"})
_TOKEN_COALESCE_S = 0.033

# starlette stays optional at import time; fall back to a generic sentinel.
try:
    from starlette.websockets import WebSocketDisconnect as _WebSocketDisconnect
except ImportError:  # pragma: no cover - starlette is a required install path
    _WebSocketDisconnect = Exception  # type: ignore[assignment]


class WSTransport:
    """每连接 WebSocket 传输器：采用有界异步队列 + 单 writer task 保序发送。

    工作线程调用 ``write()`` 仅做非阻塞入队，不再阻塞 ``_pool`` 工作线程；
    事件循环线程需要等待落线确认时使用 ``write_async()``（复用同一条 FIFO 发送队列保证严格有序）。
    当慢客户端积压触发有界队列满时，主动以状态码 1011 断连并唤醒挂起等待者。"""

    def __init__(self, ws: Any, loop: asyncio.AbstractEventLoop, *, peer: str = "unknown",
                 auth_identity: dict | None = None) -> None:
        self._ws = ws
        self._loop = loop
        self._peer = peer
        #: Server-verified identity from the WS-upgrade credential, stamped by ``web_server_chat._ws_auth_reason``; None
        #: for legacy-token/stdio. RPC params can never populate it: sole identity authority for browser controllers
        #: and for the ``user_id`` the agent is built with (``server._session_auth_user_id``).
        self.auth_identity = auth_identity
        self._closed = False
        # Token-coalescing buffer. The lock guards the buffer + "armed" flag against worker threads
        # calling write(); the timer handle is only ever touched on the loop thread.
        self._token_lock = threading.Lock()
        self._pending_tokens: list[str] = []
        self._token_flush_handle: asyncio.TimerHandle | None = None
        self._token_flush_armed = False
        # 延迟在所属事件循环线程上创建有界队列与单 writer task，兼容测试在启动循环前构造 WSTransport。
        self._send_queue: asyncio.Queue[tuple[list[str], asyncio.Future[bool] | None] | None] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        # Socket writes need an async boundary: direct _safe_send_many callers still serialize on this lock.
        self._send_lock = asyncio.Lock()
        # 独立锁守卫一次性断连标志，避免在已持有 _token_lock 的循环线程路径中触发 QueueFull 时重入死锁。
        self._abort_lock = threading.Lock()
        self._abort_requested = False

    def _on_loop(self) -> bool:
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def _ensure_writer_started(self) -> None:  # loop thread
        """按需在所属事件循环线程上初始化有界发送队列和唯一 writer task。"""
        if self._send_queue is None:
            self._send_queue = asyncio.Queue(maxsize=max(1, int(_WS_SEND_QUEUE_MAX)))
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = self._loop.create_task(self._writer_loop())

    def _drain_queue_as_failed(self) -> None:  # loop thread
        """连接关闭或溢出时清空队列并立即通知所有挂起的 write_async / flush_async 调用方返回 False。"""
        q = self._send_queue
        if q is None:
            return
        while True:
            try:
                item = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is not None:
                _batch, done_future = item
                if done_future is not None and not done_future.done():
                    done_future.set_result(False)

    def _request_close_socket(self, code: int, reason: str) -> None:
        """一次性触发底层 socket 关闭，确保 1011 断连在溢出/超时/abort 并发时只执行一次。"""
        with self._abort_lock:
            if self._abort_requested:
                return
            self._abort_requested = True
        if self._on_loop():
            self._loop.create_task(self._close_socket(code, reason))
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(lambda: self._loop.create_task(self._close_socket(code, reason)))

    def _enqueue_batch_on_loop(
        self, batch: list[str], done_future: asyncio.Future[bool] | None = None
    ) -> None:  # loop thread
        """在事件循环线程上以非阻塞方式把一批帧压入有界发送队列；队列满时主动按 1011 断连慢客户端。"""
        if self._closed:
            if done_future is not None and not done_future.done():
                done_future.set_result(False)
            return
        self._ensure_writer_started()
        assert self._send_queue is not None
        try:
            self._send_queue.put_nowait((batch, done_future))
        except asyncio.QueueFull:
            self._closed = True
            _log.warning(
                "ws send queue overflow (maxsize=%d) peer=%s — closing slow client with 1011",
                self._send_queue.maxsize,
                self._peer,
            )
            if done_future is not None and not done_future.done():
                done_future.set_result(False)
            self._drain_queue_as_failed()
            if self._token_flush_handle is not None:
                self._token_flush_handle.cancel()
                self._token_flush_handle = None
            if self._writer_task is not None and not self._writer_task.done():
                self._writer_task.cancel()
            self._request_close_socket(1011, "send queue overflow")

    async def _writer_loop(self) -> None:
        """每连接唯一的异步发送协程：严格按 FIFO 顺序串行落线，遇到错误或关闭立即退出并释放等待者。"""
        assert self._send_queue is not None
        try:
            while True:
                item = await self._send_queue.get()
                if item is None:
                    break
                batch, done_future = item
                if self._closed:
                    if done_future is not None and not done_future.done():
                        done_future.set_result(False)
                    break
                if batch:
                    await self._safe_send_many(batch)
                ok = not self._closed
                if done_future is not None and not done_future.done():
                    done_future.set_result(ok)
                if not ok:
                    break
        except asyncio.CancelledError:
            pass
        finally:
            self._drain_queue_as_failed()

    def write(self, obj: dict) -> bool:
        if self._closed:
            return False
        line = serialize_frame(obj, self._peer, _log)
        on_loop = self._on_loop()
        # Streamed token: buffer it and arm the flush timer; the worker returns immediately.
        # call_soon_threadsafe is safe from a worker or the loop.
        params = obj.get("params") if isinstance(obj, dict) else None
        if isinstance(params, dict) and params.get("type") in _STREAMING_EVENT_TYPES:
            with self._token_lock:
                if self._closed:
                    return False
                self._pending_tokens.append(line)
                if not self._token_flush_armed:
                    self._token_flush_armed = True
                    try:
                        self._loop.call_soon_threadsafe(self._arm_token_flush)
                    except RuntimeError:
                        self._closed = True
                        return False
            return not self._closed
        # 非流式帧：与已缓冲的流式 token 合并为一个不可分割批次，在锁内按到达顺序投递至事件循环发送队列（绝不阻塞工作线程）。
        with self._token_lock:
            if self._closed:
                return False
            self._pending_tokens.append(line)
            batch, self._pending_tokens = self._pending_tokens, []
            if on_loop:
                self._enqueue_batch_on_loop(batch)
            else:
                try:
                    self._loop.call_soon_threadsafe(self._enqueue_batch_on_loop, batch)
                except RuntimeError:
                    self._closed = True
                    return False
        return not self._closed

    def _arm_token_flush(self) -> None:  # loop thread
        if not self._closed:
            self._token_flush_handle = self._loop.call_later(_TOKEN_COALESCE_S, self._flush_tokens)

    def _flush_tokens(self) -> None:
        """Timer callback (loop thread): send buffered tokens as one batch, scheduled under the lock so
        wire order is fixed relative to a concurrent ``write``."""
        with self._token_lock:
            self._token_flush_handle = None
            self._token_flush_armed = False
            batch, self._pending_tokens = self._pending_tokens, []
            if batch and not self._closed:
                self._enqueue_batch_on_loop(batch)

    @property
    def closed(self) -> bool:
        return self._closed

    async def write_async(self, obj: dict) -> bool:
        """Send from the owning loop; awaits until the frame is on the wire. Buffered tokens are flushed
        ahead of it in the SAME batch via the shared FIFO queue so nothing slips between."""
        if self._closed:
            return False
        line = serialize_frame(obj, self._peer, _log)
        done_future: asyncio.Future[bool] = self._loop.create_future()
        with self._token_lock:
            if self._closed:
                return False
            batch, self._pending_tokens = self._pending_tokens, []
            batch.append(line)
            self._enqueue_batch_on_loop(batch, done_future)
        return await done_future

    async def flush_async(self) -> bool:
        """等待在此之前已入队的全部帧完成发送（用于有序停机或测试屏障）。"""
        if self._closed:
            return False
        done_future: asyncio.Future[bool] = self._loop.create_future()
        with self._token_lock:
            if self._closed:
                return False
            batch, self._pending_tokens = self._pending_tokens, []
            self._enqueue_batch_on_loop(batch, done_future)
        return await done_future

    def flush(self, timeout: float = 5.0) -> bool:
        """从非事件循环线程同步等待当前已入队帧全部发送完毕。"""
        if self._closed or self._on_loop():
            return not self._closed
        try:
            fut = asyncio.run_coroutine_threadsafe(self.flush_async(), self._loop)
            return bool(fut.result(timeout=timeout))
        except Exception:
            return False

    async def _safe_send_many(self, lines: list[str]) -> None:
        """Send one indivisible batch of pre-serialized frames in wire order."""
        async with self._send_lock:
            if self._closed:
                return
            for line in lines:
                if self._closed:
                    return
                payload = _sanitize_ws_text(line)
                try:
                    await asyncio.wait_for(self._ws.send_text(payload), timeout=_WS_SEND_DEADLINE_S)
                except asyncio.TimeoutError:
                    # The loop is responsive (the timer fired) but the socket never drained: unlike the
                    # loop-stall wait in write(), this is a dead peer. Latch under the writer lock so queued
                    # batches bail, and close the socket so handle_ws's read loop ends and its teardown
                    # (session detach/reap, client reconnect) runs. See #106369.
                    self._closed = True
                    _log.warning("ws send deadline exceeded (socket stalled, loop responsive) peer=%s deadline=%ss — closing",
                                 self._peer, _WS_SEND_DEADLINE_S)
                    self._request_close_socket(1011, "send deadline")
                    return
                except UnicodeEncodeError as exc:
                    # A single illegal UTF-8 frame (lone surrogate) must not tear down the socket.
                    _log.warning("ws send skipped invalid utf-8 frame peer=%s error=%s", self._peer, exc)
                    continue
                except Exception as exc:
                    # Latch while holding the writer lock so queued batches observe the failure first.
                    self._closed = True
                    _log.warning("ws send failed peer=%s error_type=%s error=%s", self._peer, type(exc).__name__, exc)
                    return

    def close(self) -> None:  # loop thread (handle_ws finally), so the TimerHandle is safe
        self._closed = True
        if self._token_flush_handle is not None:
            self._token_flush_handle.cancel()
            self._token_flush_handle = None
        if self._on_loop():
            self._drain_queue_as_failed()
            if self._writer_task is not None and not self._writer_task.done():
                self._writer_task.cancel()

    def abort(self) -> None:
        """Close from any thread and drop the socket with 1011 so the client reconnects and replays
        (fanout overflow). One-shot: N mirrored sessions overflowing on this socket schedule one close."""
        self._closed = True
        with self._abort_lock:
            if self._abort_requested:
                return
            self._abort_requested = True
        if self._on_loop():
            self._finish_abort()
            return
        # A loop that already shut down has nothing left to cancel or close.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._finish_abort)

    def _finish_abort(self) -> None:  # loop thread
        self.close()
        self._loop.create_task(self._close_socket(1011, "fanout overflow"))

    async def _close_socket(self, code: int, reason: str) -> None:
        """Close the peer socket so ``handle_ws``'s ``receive_text`` unblocks and its disconnect teardown
        runs. The server library bounds this (websockets ``close_timeout`` → abort)."""
        try:
            await self._ws.close(code=code)
        except Exception as exc:  # noqa: BLE001 - the peer is already gone; teardown is what matters
            _log.debug("ws close after %s failed peer=%s error=%s", reason, self._peer, exc)


def _ws_peer_label(ws: Any) -> str:
    """``host:port`` when available, else a stable placeholder."""
    client = getattr(ws, "client", None)
    if client is None:
        return "unknown"
    host, port = getattr(client, "host", None) or "unknown", getattr(client, "port", None)
    return f"{host}:{port}" if port is not None else host


def _disable_nagle(ws: Any) -> None:
    """Disable Nagle + enable TCP keepalive on the raw socket (best-effort). Without TCP_NODELAY the kernel
    coalesces small per-token frames, so a burst after the model's think-pause lands in one tick and no
    client-side smoothing can recover the cadence. Without keepalive a silently-dropped client (SSH tunnel
    reset, sleep) leaves the leg half-open forever: receive_text() blocks and the disconnect teardown never runs."""
    try:
        scope = getattr(ws, "scope", None) or {}
        transport = (scope.get("extensions") or {}).get("transport") or getattr(ws, "transport", None)
        sock = transport.get_extra_info("socket") if transport is not None else None
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):  # Linux
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
            elif hasattr(socket, "TCP_KEEPALIVE"):  # macOS idle seconds
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, 30)
    except Exception as exc:  # pragma: no cover - best-effort tuning
        _log.debug("ws TCP_NODELAY skip: %s", exc)


class _SendFailed(Exception):
    """Raised by handle_ws._reply when a reply could not be written: ends the read loop."""


async def handle_ws(ws: Any, *, auth_identity: dict | None = None, subprotocol: str | None = None) -> None:
    """Run one WebSocket session. Wire-compatible with ``tui_gateway.entry``. *auth_identity* is the server-minted
    ``{user_id, provider}`` recorded at WS-upgrade auth, stored as ``WSTransport.auth_identity`` (the only identity
    authority for browser-controller registration); callers that omit it (harnesses, embedded TUI child) get None."""
    peer, transport = _ws_peer_label(ws), None
    messages = parse_errors = dispatch_crashes = send_failures = 0
    disconnect_reason = "not_connected"

    async def _reply(frame: dict, reason: str, msg: str, *args: Any) -> None:
        """write_async; on failure record *reason*, log *msg* and end the read loop."""
        nonlocal disconnect_reason, send_failures
        if not await transport.write_async(frame):
            disconnect_reason = reason
            send_failures += 1
            _log.warning(msg, *args)
            raise _SendFailed

    def _error(code: int, message: str, req_id: Any) -> dict:
        return {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": req_id}

    pending: asyncio.Queue = asyncio.Queue(maxsize=_WS_DISPATCH_QUEUE_MAX)
    dispatcher: asyncio.Task | None = None
    stop = object()  # queue sentinel; a JSON ``null`` frame parses to None, so None can't be it

    async def _dispatch_loop() -> None:
        """Dispatch queued requests one at a time in arrival order until the ``stop`` sentinel."""
        nonlocal dispatch_crashes
        while (req := await pending.get()) is not stop:
            req_id = req.get("id") if isinstance(req, dict) else None
            req_method = req.get("method") if isinstance(req, dict) else None
            # dispatch() may schedule long handlers on the pool; it returns None then and the worker
            # writes the response itself via transport.write (a separate thread, so that is the safe
            # path). Inline handlers return the response dict, written here from the loop.
            try:
                resp = await asyncio.to_thread(server.dispatch, req, transport)
            except Exception:
                dispatch_crashes += 1
                _log.exception("ws dispatch crash peer=%s id=%s method=%s", peer, req_id, req_method)
                await _reply(_error(-32603, "internal error", req_id), "send_failed_after_dispatch_crash",
                             "ws dispatch-crash reply send failed peer=%s id=%s method=%s", peer, req_id, req_method)
                continue
            if resp is not None:
                await _reply(resp, "send_failed_after_response",
                             "ws response send failed peer=%s id=%s method=%s", peer, req_id, req_method)

    async def _unless_dispatch_failed(aw: Any) -> Any:
        """Await *aw*, or raise _SendFailed once the dispatcher has ended on a reply it could not send."""
        assert dispatcher is not None
        step = asyncio.ensure_future(aw)
        try:
            await asyncio.wait({step, dispatcher}, return_when=asyncio.FIRST_COMPLETED)
            if step.done():
                return step.result()
            raise _SendFailed
        finally:
            step.cancel()  # no-op once done

    try:
        await (ws.accept(subprotocol=subprotocol) if subprotocol else ws.accept())
        disconnect_reason = "connected"
        # Mark the client attached before the (possibly slow) ready/skin setup so scale-to-zero sees it.
        _note_dashboard_client_activity(force=True)
        _disable_nagle(ws)
        _log.info("ws accepted peer=%s", peer)
        transport = WSTransport(ws, asyncio.get_running_loop(), peer=peer, auth_identity=auth_identity)
        # resolve_skin() is sync I/O + CPU; pooled so the read loop can drain the frontend's initial RPC burst.
        skin_payload = await asyncio.to_thread(server.resolve_skin)
        # change_events: this backend broadcasts pet/cron/sessions.changed, so clients can demote legacy
        # polls to backstops. replay_epoch lets reconnecting clients detect a backend restart and reset
        # their per-session seq watermarks (event_replay).
        ready_ok = await transport.write_async({
            "jsonrpc": "2.0", "method": "event",
            "params": {"type": "gateway.ready", "payload": {
                "skin": skin_payload, "change_events": True, "heartbeat": True, "replay_epoch": replay_epoch(),
            }},
        })
        if ready_ok:
            # Live-apply skins Hermes activates mid-conversation, and track this peer for session-less
            # global broadcasts write_json can't route.
            server._ensure_skin_watcher()
            server._ensure_lease_watcher()  # cross-process lease moves → display.lease
            server.register_live_transport(transport)
        # Cross-backend liveness: a heartbeat row lets the startup orphan sweep tell "live but idle
        # backend" from "truly orphaned". Idempotent and once-per-process, like the orphan sweep (the
        # desktop app and web dashboard reach the agent via this sidecar, not entry.main()).
        for start, what in (
            (server._start_backend_heartbeat_refresher, "backend heartbeat refresher start"),
            (server._schedule_startup_orphan_sweep, "startup orphan sweep scheduling"),
        ):
            try:
                start()
            except Exception:
                _log.warning("%s failed", what, exc_info=True)
        if not ready_ok:
            disconnect_reason = "ready_send_failed"
            send_failures += 1
            _log.warning("ws ready frame send failed peer=%s", peer)
            return

        dispatcher = asyncio.create_task(_dispatch_loop())
        while True:
            try:
                raw = await _unless_dispatch_failed(ws.receive_text())
                _note_dashboard_client_activity()
            except _SendFailed:
                raise
            except _WebSocketDisconnect as exc:
                disconnect_reason = f"client_disconnect(code={getattr(exc, 'code', None)},reason={getattr(exc, 'reason', None)})"
                break
            except Exception:
                disconnect_reason = "receive_failed"
                _log.exception("ws receive failed peer=%s", peer)
                break
            line = raw.strip()
            if not line:
                continue
            messages += 1
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                parse_errors += 1
                _log.warning("ws parse error peer=%s index=%d error=%s payload=%r", peer, messages, exc, line[:_WS_LOG_PAYLOAD_PREVIEW])
                await _reply(_error(-32700, "parse error", None), "send_failed_after_parse_error",
                             "ws parse-error reply send failed peer=%s", peer)
                continue
            if isinstance(req, dict) and req.get("method") == "gateway.ping":
                req_id = req.get("id")
                await _reply({"jsonrpc": "2.0", "result": {"ok": True}, "id": req_id}, "send_failed_after_heartbeat",
                             "ws heartbeat reply send failed peer=%s id=%s", peer, req_id)
                continue
            await _unless_dispatch_failed(pending.put(req))
    except _SendFailed:
        pass
    finally:
        if dispatcher is not None:
            # Finish the in-flight handler and the frames read before the disconnect (as the serial read loop
            # did) before the teardown below parks this transport's sessions. A cancelled connection (server
            # shutdown) stops at once instead, as the read loop's cancelled await did.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                dispatcher.cancel()
            else:
                with contextlib.suppress(_SendFailed):
                    await _unless_dispatch_failed(pending.put(stop))
            await asyncio.wait({dispatcher})
            failure = None if dispatcher.cancelled() else dispatcher.exception()
            if failure is not None and not isinstance(failure, _SendFailed):
                _log.error("ws dispatcher failed peer=%s", peer, exc_info=failure)
        reaped_sessions = detached_sessions = 0
        if transport is not None:
            server.unregister_live_transport(transport)
            # Owner-safely park browser controllers this transport registered (a same-identity reconnect may
            # deliver a terminal result for in-flight work). Offloaded: disconnect takes the controller's
            # send_lock, which a worker-thread dispatch may hold while blocking on THIS loop to transmit.
            try:
                from gateway.browser_control_broker import get_browser_control_broker
                await asyncio.to_thread(get_browser_control_broker().disconnect_owner, transport)
            except Exception:
                _log.exception("ws browser-controller disconnect failed peer=%s", peer)
            transport.close()
            try:
                await asyncio.to_thread(server._release_wake_for_transport, transport)
            except Exception:
                _log.exception("ws wake-word teardown failed peer=%s", peer)
            # The single WS-disconnect teardown path: reap sessions this transport owned (close_on_disconnect
            # sidecars) or detach the rest to the drop sentinel so later emits don't hit a closed socket; detached
            # ones go to the grace-windowed orphan reaper (a quick resume cancels it). Offloaded: worker.close()
            # blocks (terminate + waits) plus a sync DB write, which inline would freeze the loop for every peer.
            try:
                reaped_sessions, detached_sessions = await asyncio.to_thread(
                    server._close_sessions_for_transport, transport, end_reason="ws_disconnect"
                )
            except Exception:
                _log.exception("ws transport teardown failed peer=%s", peer)
        try:
            await ws.close()
        except Exception as exc:
            _log.debug("ws close failed peer=%s error=%s", peer, exc)
        _log.info(
            "ws closed peer=%s reason=%s messages=%d parse_errors=%d "
            "dispatch_crashes=%d send_failures=%d reaped_sessions=%d detached_sessions=%d",
            peer, disconnect_reason, messages, parse_errors, dispatch_crashes, send_failures, reaped_sessions, detached_sessions,
        )
