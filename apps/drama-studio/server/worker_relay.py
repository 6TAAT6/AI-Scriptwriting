"""将固定 TCP 入口接到指定 Unix 通道，保持 WebSocket 与 SSE 的原始字节流。"""
from __future__ import annotations

import os
import selectors
import socket
import stat
import threading


def _create_selector():
    """优先使用 PollSelector 突破 Linux select() 的 1024 FD 上限；不支持 poll 的平台回退默认选择器。"""
    selector_cls = getattr(selectors, "PollSelector", None) or selectors.DefaultSelector
    return selector_cls()


def connect_unix(destination: str, *, pin=False) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(2)
    try:
        if pin:
            # 员工可写 IPC 目录，但不能让宿主代连任意套接字；固定 inode 消除替换竞态。
            descriptor = os.open(destination, os.O_PATH | os.O_NOFOLLOW)
            try:
                if not stat.S_ISSOCK(os.fstat(descriptor).st_mode):
                    raise PermissionError("员工通信入口不是独立套接字。")
                connection.connect(f"/proc/self/fd/{descriptor}")
            finally:
                os.close(descriptor)
        else:
            connection.connect(destination)
        return connection
    except BaseException:
        connection.close()
        raise


class SocketRelay:
    def __init__(self, listener: socket.socket, destination: str | tuple[str, int], *, pin_destination=False):
        self.listener = listener
        self.destination = destination
        self.pin_destination = pin_destination
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.connections: set[socket.socket] = set()
        self.slots = threading.BoundedSemaphore(128)
        self.thread = threading.Thread(target=self._accept, daemon=True)

    def start(self):
        self.listener.settimeout(0.25)
        self.thread.start()

    def close(self):
        self.closed.set()
        self.listener.close()
        with self.lock:
            for connection in self.connections:
                connection.close()
        if self.thread.is_alive():
            self.thread.join(timeout=1)

    def _accept(self):
        while not self.closed.is_set():
            try:
                incoming, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self.slots.acquire(blocking=False):
                incoming.close()
                continue
            with self.lock:
                if self.closed.is_set():
                    incoming.close(); self.slots.release(); break
                self.connections.add(incoming)
            threading.Thread(target=self._forward, args=(incoming,), daemon=True).start()

    def _forward(self, incoming):
        outgoing = None
        try:
            outgoing = (socket.create_connection(self.destination, timeout=2) if isinstance(self.destination, tuple)
                        else connect_unix(self.destination, pin=self.pin_destination))
            with self.lock:
                if self.closed.is_set():
                    return
                self.connections.add(outgoing)
            sockets = (incoming, outgoing)
            peer = {incoming: outgoing, outgoing: incoming}
            pending = {incoming: bytearray(), outgoing: bytearray()}
            ended, shut = set(), set()
            for connection in sockets:
                connection.setblocking(False)
            registered: dict[socket.socket, int] = {}
            with _create_selector() as selector:
                while not self.closed.is_set():
                    for connection in ended:
                        target = peer[connection]
                        if target not in shut and not pending[target]:
                            target.shutdown(socket.SHUT_WR)
                            shut.add(target)
                    if len(shut) == 2:
                        break
                    has_interest = False
                    for connection in sockets:
                        events = 0
                        if connection not in ended and len(pending[peer[connection]]) < 262144:
                            events |= selectors.EVENT_READ
                        if pending[connection]:
                            events |= selectors.EVENT_WRITE
                        current = registered.get(connection, 0)
                        if events != current:
                            if events == 0:
                                selector.unregister(connection)
                                registered.pop(connection, None)
                            elif current == 0:
                                selector.register(connection, events)
                                registered[connection] = events
                            else:
                                selector.modify(connection, events)
                                registered[connection] = events
                        if events:
                            has_interest = True
                    if not has_interest:
                        self.closed.wait(0.25)
                        continue
                    for key, mask in selector.select(0.25):
                        connection = key.fileobj
                        interest = registered.get(connection, 0)
                        # PollSelector 在 POLLHUP/POLLERR 时会同时返回 READ/WRITE；仅按当前注册事件分派读写，
                        # 避免对已半关闭或背压暂停的套接字误调 recv()。
                        if (mask & selectors.EVENT_READ) and (interest & selectors.EVENT_READ):
                            try:
                                data = connection.recv(65536)
                            except BlockingIOError:
                                data = None
                            if data:
                                pending[peer[connection]].extend(data)
                            elif data == b"":
                                ended.add(connection)
                        if (mask & selectors.EVENT_WRITE) and (interest & selectors.EVENT_WRITE) and pending[connection]:
                            try:
                                sent = connection.send(pending[connection])
                            except BlockingIOError:
                                sent = 0
                            if sent:
                                del pending[connection][:sent]
        except (OSError, ValueError):
            # 客户端断连、容器退出和服务撤销都终止同一条字节通道。
            pass
        finally:
            with self.lock:
                self.connections.discard(incoming)
                self.connections.discard(outgoing)
            incoming.close()
            if outgoing is not None:
                outgoing.close()
            self.slots.release()
