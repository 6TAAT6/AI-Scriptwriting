"""Wave 0 后端中继与 Linux 容器防泄漏回归守卫测试。"""
from __future__ import annotations

import importlib.util
import select
import selectors
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[3]
SERVER_DIR = REPO_ROOT / "apps/drama-studio/server"


def _load_server_module(name: str, filename: str):
    if str(SERVER_DIR) not in sys.path:
        sys.path.insert(0, str(SERVER_DIR))
    spec = importlib.util.spec_from_file_location(name, SERVER_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        data = sock.recv(min(65536, size - len(chunks)))
        if not data:
            break
        chunks.extend(data)
    return bytes(chunks)


def _recv_all(sock: socket.socket) -> bytes:
    chunks = bytearray()
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.extend(data)
    return bytes(chunks)


def test_worker_relay_uses_poll_selector_and_handles_large_backpressure_transfer(monkeypatch):
    """验证中继使用 PollSelector（完全不触碰 1024 FD 受限的 select.select），并可靠转发超 256KiB 双向负载。"""
    relay_mod = _load_server_module("wave0_worker_relay_poll", "worker_relay.py")

    if hasattr(selectors, "PollSelector"):
        selector = relay_mod._create_selector()
        try:
            assert isinstance(selector, selectors.PollSelector)
        finally:
            selector.close()

    def _forbid_select(*_args, **_kwargs):
        raise AssertionError("SocketRelay 不得再调用受 FD_SETSIZE=1024 限制的 select.select")

    monkeypatch.setattr(select, "select", _forbid_select)

    upstream_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    upstream_listener.bind(("127.0.0.1", 0))
    upstream_listener.listen(8)
    upstream_addr = upstream_listener.getsockname()

    relay_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    relay_listener.bind(("127.0.0.1", 0))
    relay_listener.listen(8)
    relay_addr = relay_listener.getsockname()

    received_by_server = bytearray()
    server_error: list[BaseException] = []
    # 发送 400 KiB 超过单向 262144 字节背压阈值，覆盖暂停读与写完恢复读的路径。
    payload = (b"JUBAO-WAVE0-RELAY-STREAM-" * 16_500)
    reply_payload = (b"REPLY-WAVE0-OK-" * 20_000)

    def _echo_server():
        try:
            conn, _ = upstream_listener.accept()
            with conn:
                conn.settimeout(5)
                received_by_server.extend(_recv_exact(conn, len(payload)))
                conn.sendall(reply_payload)
                conn.shutdown(socket.SHUT_WR)
        except BaseException as exc:  # pragma: no cover - 失败时转抛至主断言
            server_error.append(exc)

    server_thread = threading.Thread(target=_echo_server, daemon=True)
    server_thread.start()

    relay = relay_mod.SocketRelay(relay_listener, upstream_addr)
    relay.start()
    try:
        with socket.create_connection(relay_addr, timeout=5) as client:
            client.settimeout(5)
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)
            got_reply = _recv_all(client)
        server_thread.join(timeout=5)
        assert not server_error, f"上游回显线程异常: {server_error!r}"
        assert bytes(received_by_server) == payload
        assert got_reply == reply_payload
    finally:
        relay.close()
        upstream_listener.close()


def test_worker_relay_falls_back_to_default_selector_and_closes_cleanly(monkeypatch):
    """验证缺少 PollSelector 的平台优雅回退 DefaultSelector，半关闭与主动 close() 均正常收回资源。"""
    relay_mod = _load_server_module("wave0_worker_relay_fallback", "worker_relay.py")

    # 模拟无 PollSelector 的运行平台（如 Windows），确认回退 DefaultSelector 后仍能完整转发。
    monkeypatch.setattr(relay_mod.selectors, "PollSelector", None, raising=False)
    fallback_selector = relay_mod._create_selector()
    try:
        assert isinstance(fallback_selector, selectors.DefaultSelector)
    finally:
        fallback_selector.close()

    upstream_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    upstream_listener.bind(("127.0.0.1", 0))
    upstream_listener.listen(8)
    upstream_addr = upstream_listener.getsockname()

    relay_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    relay_listener.bind(("127.0.0.1", 0))
    relay_listener.listen(8)
    relay_addr = relay_listener.getsockname()

    accepted_idle: list[socket.socket] = []

    def _serve_two():
        # 第一条连接验证半关闭后仍能冲刷回包
        conn1, _ = upstream_listener.accept()
        with conn1:
            conn1.settimeout(5)
            data = _recv_all(conn1)
            conn1.sendall(b"echo:" + data)
            conn1.shutdown(socket.SHUT_WR)
        # 第二条连接保持空闲，等待 relay.close() 主动切断
        conn2, _ = upstream_listener.accept()
        accepted_idle.append(conn2)

    t = threading.Thread(target=_serve_two, daemon=True)
    t.start()

    relay = relay_mod.SocketRelay(relay_listener, upstream_addr)
    relay.start()
    try:
        with socket.create_connection(relay_addr, timeout=5) as client:
            client.settimeout(5)
            client.sendall(b"half-close-check")
            client.shutdown(socket.SHUT_WR)
            assert _recv_all(client) == b"echo:half-close-check"

        idle_client = socket.create_connection(relay_addr, timeout=5)
        idle_client.settimeout(2)
        t.join(timeout=5)
        relay.close()
        # 主动关闭后，空闲连接必须迅速断开，且连接池清空、并发槽位完整释放。
        try:
            tail = idle_client.recv(16)
            assert tail == b""
        except OSError:
            pass
        finally:
            idle_client.close()
        assert len(relay.connections) == 0
        # 128 个槽位应已全部归还（可无阻塞再获取 128 次）
        acquired = 0
        while relay.slots.acquire(blocking=False):
            acquired += 1
        assert acquired == 128
    finally:
        relay.close()
        for sock in accepted_idle:
            sock.close()
        upstream_listener.close()


def test_linux_worker_container_command_tmpfs_and_force_rm_v(tmp_path, monkeypatch):
    """验证 Linux 容器启动命令挂载只读 pgdata tmpfs 且强删容器携带 -v，防止后续匿名卷泄漏。"""
    linux_mod = _load_server_module("wave0_linux_worker", "linux_worker.py")

    repo = tmp_path / "repo"
    home = tmp_path / "home"
    py_dep = tmp_path / "pydeps"
    ipc = tmp_path / "ipc"
    broker_sock = tmp_path / "broker.sock"
    for directory in (repo / "agent", home / "workspace", home / "plugins", home / "skills", py_dep, ipc):
        directory.mkdir(parents=True)
    (repo / "run_agent.py").write_text("# fixture\n", encoding="utf-8")
    for filename in ("config.yaml", ".env", "SOUL.md"):
        (home / filename).write_text("fixture\n", encoding="utf-8")
    broker_sock.write_text("", encoding="utf-8")

    options = {
        "linuxWorkerImage": "sha256:" + "a" * 64,
        "repoRoot": str(repo),
        "home": str(home),
        "pythonPaths": [str(py_dep)],
        "brokerSocket": str(broker_sock),
        "brokerPort": 18081,
        "python": sys.executable,
        "ipcRoot": str(tmp_path / "ipc-root"),
    }
    cmd = linux_mod.container_command(options, ipc, "studio-worker-test123", 18082, {"HERMES_HOME": str(home)})

    assert "--read-only" in cmd
    assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "--cap-drop" in cmd and cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert "--pids-limit" in cmd and cmd[cmd.index("--pids-limit") + 1] == "256"
    assert "--tmpfs" in cmd
    tmpfs_spec = cmd[cmd.index("--tmpfs") + 1]
    assert tmpfs_spec == "/var/lib/postgresql/data:ro,size=1m,noexec,nosuid,nodev"

    # 校验原有安全守卫未被削弱：非 sha256 镜像仍被拒绝
    try:
        linux_mod.container_command({**options, "linuxWorkerImage": "postgres:latest"}, ipc, "n", 18082, {})
        raise AssertionError("非 sha256 镜像应被拒绝")
    except ValueError as exc:
        assert "sha256" in str(exc)

    # 校验 launch() 无论正常退出还是异常中断，finally 均以 docker rm --force -v 回收容器及其匿名卷
    rm_calls: list[list[str]] = []

    class _FakeRelay:
        def __init__(self, *_args, **_kwargs):
            self.closed = False

        def start(self):
            pass

        def close(self):
            self.closed = True

    def _run_launch(wait_raises: bool):
        class _FakePopen:
            def __init__(self, args, **_kwargs):
                self.args = args
                self.pid = 42424

            def terminate(self):
                pass

            def wait(self):
                if wait_raises:
                    raise RuntimeError("simulated wait failure")
                return 0

        monkeypatch.setattr(linux_mod, "SocketRelay", _FakeRelay)
        monkeypatch.setattr(subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(subprocess, "run", lambda argv, **_kw: rm_calls.append(list(argv)))

        import hermes_platform.resolver as resolver_mod
        monkeypatch.setattr(
            resolver_mod,
            "locate_command",
            lambda name: SimpleNamespace(found=(name == "docker"), command=["/usr/bin/docker"]),
        )
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        try:
            return linux_mod.launch(options, listener, {"HERMES_HOME": str(home)})
        finally:
            listener.close()

    assert _run_launch(wait_raises=False) == 0
    assert len(rm_calls) == 1
    assert rm_calls[0][:4] == ["/usr/bin/docker", "rm", "--force", "-v"]
    assert rm_calls[0][4].startswith("studio-worker-")

    try:
        _run_launch(wait_raises=True)
        raise AssertionError("预期抛出 simulated wait failure")
    except RuntimeError as exc:
        assert "simulated wait failure" in str(exc)
    assert len(rm_calls) == 2
    assert rm_calls[1][:4] == ["/usr/bin/docker", "rm", "--force", "-v"]
    assert rm_calls[1][4].startswith("studio-worker-")
