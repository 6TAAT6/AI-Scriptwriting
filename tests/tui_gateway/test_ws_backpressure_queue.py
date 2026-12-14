"""Wave 2 WSTransport 有界异步发送队列与背压断连防回归守卫单测。

验证三项核心契约：
1. 慢客户端阻塞 send_text 时，工作线程调用 write() 立即非阻塞返回，绝不卡死 _pool 工作线程。
2. 发送队列溢满时在事件循环线程与工作线程均无重入死锁，主动以 1011 关闭连接且仅关一次，
   并立即唤醒挂起中的 write_async() 返回 False。
3. 流式 delta、非流式 write() 与 write_async() 混排时严格遵循 FIFO 顺序落线。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

from tui_gateway import ws as ws_mod


def _run_loop_in_thread():
    """启动独立事件循环线程并返回 (loop, thread, stop_fn)。"""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _runner():
        asyncio.set_event_loop(loop)
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    ready.wait(timeout=2.0)

    def _stop():
        def _cancel_all():
            for task in asyncio.all_tasks(loop):
                task.cancel()
            loop.stop()

        if loop.is_running():
            loop.call_soon_threadsafe(_cancel_all)
        thread.join(timeout=2.0)
        loop.close()

    return loop, thread, _stop


def test_worker_write_is_nonblocking_under_slow_client():
    """慢客户端阻塞底层 send_text 时，工作线程 write() 必须立即返回而不阻塞工作池。"""
    loop, _thread, stop = _run_loop_in_thread()
    release_send = asyncio.Event()
    started_send = threading.Event()
    sent: list[str] = []

    class SlowWS:
        async def send_text(self, line: str) -> None:
            started_send.set()
            await release_send.wait()
            sent.append(line)

        async def close(self, code: int = 1000) -> None:
            release_send.set()

    transport = ws_mod.WSTransport(SlowWS(), loop, peer="slow-peer")
    try:
        t0 = time.monotonic()
        ok1 = transport.write({"jsonrpc": "2.0", "id": 1, "result": {"n": 1}})
        assert started_send.wait(timeout=2.0), "writer task 未及时开始消费首条帧"
        # 首条帧正阻塞在 send_text；后续非流式帧仍应立即非阻塞入队返回。
        ok2 = transport.write({"jsonrpc": "2.0", "id": 2, "result": {"n": 2}})
        ok3 = transport.write({"jsonrpc": "2.0", "id": 3, "result": {"n": 3}})
        elapsed = time.monotonic() - t0

        assert ok1 is True and ok2 is True and ok3 is True
        assert elapsed < 0.5, f"工作线程 write() 被慢客户端拖住：{elapsed:.3f}s"

        loop.call_soon_threadsafe(release_send.set)
        assert transport.flush(timeout=2.0) is True
        assert [json.loads(line)["id"] for line in sent] == [1, 2, 3]
    finally:
        loop.call_soon_threadsafe(transport.close)
        stop()


def test_queue_overflow_closes_once_with_1011_and_wakes_write_async(monkeypatch):
    """队列溢出时（含循环线程直接调用 write/write_async）无锁重入死锁、仅 1011 关闭一次并唤醒等待者。"""
    monkeypatch.setattr(ws_mod, "_WS_SEND_QUEUE_MAX", 2)

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        send_started = asyncio.Event()
        unblock_send = asyncio.Event()
        close_codes: list[int] = []

        class StalledWS:
            async def send_text(self, _line: str) -> None:
                send_started.set()
                await unblock_send.wait()

            async def close(self, code: int = 1000) -> None:
                close_codes.append(code)
                unblock_send.set()

        transport = ws_mod.WSTransport(StalledWS(), loop, peer="overflow-peer")
        # 第 1 条立即被 writer_task 取出并阻塞在 send_text
        assert transport.write({"jsonrpc": "2.0", "method": "evt", "params": {"seq": 1}}) is True
        await asyncio.wait_for(send_started.wait(), timeout=2.0)

        # 第 2、3 条占满 maxsize=2 队列，其中第 3 条为挂起等待回执的 write_async
        assert transport.write({"jsonrpc": "2.0", "method": "evt", "params": {"seq": 2}}) is True
        pending_async = asyncio.create_task(
            transport.write_async({"jsonrpc": "2.0", "method": "evt", "params": {"seq": 3}})
        )
        await asyncio.sleep(0)

        # 第 4 条在事件循环线程上直接触发 QueueFull：不能死锁 _token_lock，必须立刻 1011 断连
        ok4 = transport.write({"jsonrpc": "2.0", "method": "evt", "params": {"seq": 4}})
        assert ok4 is False
        assert transport.closed is True

        # 挂起中的 write_async 必须立即被唤醒并返回 False
        assert await asyncio.wait_for(pending_async, timeout=2.0) is False

        # 再并发触发一次 abort，底层 ws.close(1011) 仍应只执行一次
        transport.abort()
        await asyncio.sleep(0.05)
        assert close_codes == [1011]

    asyncio.run(_scenario())


def test_mixed_streaming_write_and_write_async_preserve_strict_fifo_order():
    """流式 delta、非流式 write() 与 write_async() 混排时严格按提交顺序发送。"""

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        delivered: list[dict] = []

        class RecordingWS:
            async def send_text(self, line: str) -> None:
                await asyncio.sleep(0.002)
                delivered.append(json.loads(line))

            async def close(self, code: int = 1000) -> None:
                pass

        transport = ws_mod.WSTransport(RecordingWS(), loop, peer="fifo-peer")
        try:
            assert transport.write({"method": "event", "params": {"type": "message.delta", "seq": 1}}) is True
            assert transport.write({"method": "event", "params": {"type": "message.delta", "seq": 2}}) is True
            assert transport.write({"method": "event", "params": {"type": "tool.started", "seq": 3}}) is True
            assert transport.write({"method": "event", "params": {"type": "message.delta", "seq": 4}}) is True
            ok = await transport.write_async({"method": "event", "params": {"type": "turn.done", "seq": 5}})
            assert ok is True
            assert await transport.flush_async() is True
            assert [frame["params"]["seq"] for frame in delivered] == [1, 2, 3, 4, 5]
        finally:
            transport.close()

    asyncio.run(_scenario())
