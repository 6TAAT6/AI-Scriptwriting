"""V2.8.5 深度审计与性能优化全量行为守卫测试（覆盖 B01–B17 中所有 Python/后端阻断项及关键建议）。"""

from __future__ import annotations

import asyncio
import base64
import errno
import gc
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _load_jubao_drama_module(name: str):
    root = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"
    pkg = "jubao_drama_guard_pkg"
    if pkg not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg, root / "__init__.py", submodule_search_locations=[str(root)]
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg] = mod
        spec.loader.exec_module(mod)
    return importlib.import_module(f"{pkg}.{name}")


def _load_studio_server_module(name: str):
    root = Path(__file__).resolve().parents[2] / "apps" / "drama-studio" / "server"
    mod_name = f"_studio_server_guard_{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, root / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# B01：普通请求组装与选择器重用 413 缩图缓存
# ---------------------------------------------------------------------------


def test_b01_assemble_api_request_plain_and_post_selector_image_shrink():
    from agent.conversation_compression_image_shrink import record_shrunk_image_replacements
    from agent.turn_request_assembly import assemble_api_request

    orig_url = "data:image/png;base64," + ("A" * 2048)
    shrunk_url = "data:image/jpeg;base64,SMALL"

    class _DummyAgent:
        api_mode = "chat_completions"
        provider = "openai"
        model = "gpt-6.3-astra"
        base_url = "https://example.invalid/v1"
        prefill_messages = []
        tools = []
        _context_engine = None
        _last_prompt_tokens = 0
        _session_messages = []
        _rejected_thinking_signatures = set()
        _current_turn_timestamp = None
        _current_turn_timestamp_prefix = ""
        _persist_disabled = False
        _has_image_url_history = False
        _context_compressor = None
        context_compressor = None
        _use_prompt_caching = False
        _cache_ttl = "5m"
        _use_native_cache_layout = False
        ephemeral_system_prompt = None
        context_length = 128_000
        platform = "web"
        session_id = "b01-s1"
        _vprint = staticmethod(lambda *a, **k: None)
        _emit_warning = staticmethod(lambda *a, **k: None)

        def _copy_reasoning_content_for_api(self, msg, api_msg):
            return None

        def _should_sanitize_tool_calls(self):
            return False

        def _drop_thinking_only_and_merge_users(self, msgs, **_kwargs):
            return msgs

        def _sanitize_api_messages(self, msgs):
            return msgs

        def _prepare_api_messages(self, msgs, **_kwargs):
            return list(msgs)

        def _build_api_messages(self, msgs, **_kwargs):
            return list(msgs)

        def _format_system_prompt(self, sys_prompt):
            return sys_prompt

        def _inject_prompt_cache_control(self, msgs, **_kwargs):
            return msgs

        def _get_effective_system_prompt(self, sys_prompt):
            return sys_prompt

    # 1) 纯文本首轮组装：真实调用 assemble_api_request，不得出现缺失模块 ImportError。
    agent_plain = _DummyAgent()
    plain_msgs = [{"role": "user", "content": "写一个简短开场"}]
    assembled_plain = assemble_api_request(
        agent_plain,
        messages=plain_msgs,
        current_turn_user_idx=0,
        _ext_prefetch_cache="",
        _plugin_user_context="",
        moa_config=None,
        active_system_prompt="You are a helper.",
        original_user_message="写一个简短开场",
        pending_moa_prepared_request=None,
        request_logger=None,
    )
    assert any(m.get("role") == "user" and "简短开场" in str(m.get("content")) for m in assembled_plain.api_messages)

    # 2) 上下文选择器返回原始历史拷贝后，必须重用已缓存的 413 缩图结果。
    class _CopySelector:
        def select_context(self, **_kwargs):
            return [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": orig_url}}]},
            ]

    agent_img = _DummyAgent()
    agent_img._context_engine = _CopySelector()
    record_shrunk_image_replacements(agent_img, {orig_url: shrunk_url})
    img_msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": orig_url}}]}]
    assembled_img = assemble_api_request(
        agent_img,
        messages=img_msgs,
        current_turn_user_idx=0,
        _ext_prefetch_cache="",
        _plugin_user_context="",
        moa_config=None,
        active_system_prompt="sys",
        original_user_message="看图",
        pending_moa_prepared_request=None,
        request_logger=None,
    )
    user_rows = [m for m in assembled_img.api_messages if m.get("role") == "user"]
    assert user_rows
    assert user_rows[0]["content"][0]["image_url"]["url"] == shrunk_url


# ---------------------------------------------------------------------------
# B02：批读认证快照不得覆盖带锁写事务里的并发更新
# ---------------------------------------------------------------------------


def test_b02_batch_auth_store_read_does_not_clobber_concurrent_write(tmp_path):
    from hermes_cli.auth import batch_auth_store_reads, read_credential_pool, write_credential_pool

    home = tmp_path / "hermes-home"
    home.mkdir()
    with patch("hermes_cli.auth.get_hermes_home", return_value=home):
        write_credential_pool("provider-a", [{"id": "a-1", "label": "A1", "api_key": "sk-a1"}])
        barrier_read_done = threading.Barrier(2)
        barrier_peer_written = threading.Barrier(2)
        errors: list[BaseException] = []

        def worker_a():
            try:
                with batch_auth_store_reads():
                    # 先在批读范围内缓存旧 auth.json 快照
                    _ = read_credential_pool("provider-a")
                    barrier_read_done.wait(timeout=5)
                    # 等待线程 B 并发写入 provider-b 并轮换 provider-a 凭据
                    barrier_peer_written.wait(timeout=5)
                    # 线程 A 现在写入 provider-a 的新条目，锁内必须绕过批读缓存并合并磁盘最新代次，保留 provider-b 与 b 新增条目
                    write_credential_pool("provider-a", [{"id": "a-2", "label": "A2", "api_key": "sk-a2"}])
            except BaseException as exc:
                errors.append(exc)

        def worker_b():
            try:
                barrier_read_done.wait(timeout=5)
                write_credential_pool("provider-b", [{"id": "b-1", "label": "B1", "api_key": "sk-b1"}])
                write_credential_pool("provider-a", [{"id": "a-peer", "label": "APeer", "api_key": "sk-apeer"}])
                barrier_peer_written.wait(timeout=5)
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker_a)
        t2 = threading.Thread(target=worker_b)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors, f"并发写事务异常: {errors}"

        # 磁盘最终必须同时保留 provider-b 以及 provider-a 的全部并发条目。
        final_a_ids = {row["id"] for row in read_credential_pool("provider-a")}
        final_b_ids = {row["id"] for row in read_credential_pool("provider-b")}
        assert {"a-2", "a-peer"}.issubset(final_a_ids)
        assert "b-1" in final_b_ids


# ---------------------------------------------------------------------------
# B04 + 建议 #15：SSH 读取前校验真实目标并拦截敏感符号链接与只读目录 403
# ---------------------------------------------------------------------------


def test_b04_ssh_fs_blocks_sensitive_symlink_before_reading_and_write_403(tmp_path):
    from fastapi import HTTPException
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFs
    from hermes_cli.web_routers.files import FsWriteText, fs_list, fs_read_data_url, fs_read_text, fs_write_text

    read_bytes_called = False

    class _FakeSshBackend:
        def __init__(self, target_map: dict[str, tuple[str, int]], data_map: dict[str, bytes]):
            self._target_map = target_map
            self._data_map = data_map

        def inspect_file(self, path: str) -> tuple[str, int]:
            return self._target_map[path]

        def read_bytes(self, path: str, *, max_bytes: int, read_limit: int | None = None):
            nonlocal read_bytes_called
            read_bytes_called = True
            raw = self._data_map[path]
            return (raw[:read_limit] if read_limit else raw), len(raw), path

        def list_dir(self, path: str, hidden_names):
            return {
                "entries": [
                    {"name": "story.txt", "path": "/work/story.txt", "isDirectory": False},
                    {"name": ".env", "path": "/home/u/.hermes/.env", "isDirectory": False},
                ]
            }

    fake = _FakeSshBackend(
        target_map={
            "/work/alias-link.txt": ("/home/u/.hermes/.env", 32),
            "/work/dir-link/srv.json": ("/home/u/.hermes/mcp-tokens/srv.json", 64),
            "/work/huge.txt": ("/work/huge.txt", 99_999_999),
            "/work/ok.txt": ("/work/ok.txt", 11),
        },
        data_map={"/work/ok.txt": b"hello world"},
    )

    with patch("hermes_cli.web_routers.files._fs_backend", return_value=fake):
        # 1) 指向受保护文件的普通别名必须在读取正文前被 403 拒绝。
        with pytest.raises(HTTPException) as exc1:
            asyncio.run(fs_read_text("/work/alias-link.txt"))
        assert exc1.value.status_code == 403
        assert read_bytes_called is False

        # 2) 父目录符号链接指向敏感目录（mcp-tokens）在 data-url 入口同样读前拦截。
        with pytest.raises(HTTPException) as exc2:
            asyncio.run(fs_read_data_url("/work/dir-link/srv.json"))
        assert exc2.value.status_code == 403
        assert read_bytes_called is False

        # 3) 超限目标在读前返回 413，不触发 read_bytes。
        with pytest.raises(HTTPException) as exc3:
            asyncio.run(fs_read_text("/work/huge.txt"))
        assert exc3.value.status_code == 413
        assert read_bytes_called is False

        # 4) SSH 目录列表过滤敏感文件。
        listing = asyncio.run(fs_list("/work"))
        assert [row["name"] for row in listing["entries"]] == ["story.txt"]

        # 5) 正常可读文件允许读取。
        ok_res = asyncio.run(fs_read_text("/work/ok.txt"))
        assert ok_res["text"] == "hello world"
        assert read_bytes_called is True

    # 6) 真实 SshWorkspaceFs 命令在本地临时目录夹具上实跑：覆盖目录别名指向敏感目录、检查期间目标变化及文件增长超限。
    import subprocess as _sp

    real_root = tmp_path / "ssh-local-fixture"
    real_root.mkdir()
    secret_dir = real_root / "mcp-tokens"
    secret_dir.mkdir()
    (secret_dir / "tok.json").write_text('{"k":"v"}', encoding="utf-8")
    alias_dir = real_root / "public-alias"
    alias_dir.symlink_to(secret_dir)
    normal_file = real_root / "note.txt"
    normal_file.write_text("abc", encoding="utf-8")
    big_file = real_root / "big.txt"
    big_file.write_bytes(b"Z" * 2048)

    class _LocalShEnv:
        cwd = str(real_root)
        timeout = 10

        def execute(self, cmd, **_kw):
            proc = _sp.run(["sh", "-c", cmd], capture_output=True, text=True, timeout=10)
            return {"returncode": proc.returncode, "output": proc.stdout + proc.stderr}

    ssh = SshWorkspaceFs(_LocalShEnv())
    # 目录别名指向敏感目录 mcp-tokens：list_dir 返回 realDir，fs_list 必须返回 EACCES 且零泄露。
    with patch("hermes_cli.web_routers.files._fs_backend", return_value=ssh):
        alias_listing = asyncio.run(fs_list(str(alias_dir)))
        assert alias_listing["entries"] == []
        assert alias_listing.get("error") == "EACCES"

    # 正常读取绑定真实规范目标。
    data, size, resolved = ssh.read_bytes(str(normal_file), max_bytes=1024, expected_target=str(normal_file.resolve()))
    assert (data, size, resolved) == (b"abc", 3, str(normal_file.resolve()))

    # 检查期间目标变化（expected_target 不匹配）：立即 EACCES 拒绝。
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError
    with pytest.raises(SshWorkspaceFsError) as exc_swap:
        ssh.read_bytes(str(normal_file), max_bytes=1024, expected_target="/other/path.txt")
    assert exc_swap.value.code == "EACCES"

    # 文件大小超过上限（即使读路径无 read_limit）：远端直接 EFBIG 拒绝且不传输全量字节。
    with pytest.raises(SshWorkspaceFsError) as exc_big:
        ssh.read_bytes(str(big_file), max_bytes=1024)
    assert exc_big.value.code == "EFBIG"

    # 7) 建议 #15：不可写目录创建临时文件必须映射为 403 而非 500。
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    ro_file = ro_dir / "note.txt"
    ro_file.write_text("old", encoding="utf-8")
    ro_dir.chmod(0o500)
    try:
        with patch("hermes_cli.web_routers.files._fs_backend", return_value=None), patch(
            "hermes_cli.web_routers.files._fs_path", return_value=ro_file
        ):
            if os.geteuid() != 0:
                with pytest.raises(HTTPException) as exc_w:
                    asyncio.run(fs_write_text(FsWriteText(path=str(ro_file), content="new")))
                assert exc_w.value.status_code == 403
    finally:
        ro_dir.chmod(0o700)


# ---------------------------------------------------------------------------
# B05：员工插件同步不得把同长度+同纳秒 mtime 的篡改文件误判为一致
# ---------------------------------------------------------------------------


def test_b05_sync_worker_capabilities_detects_same_size_same_mtime_drift(tmp_path):
    profiles = _load_studio_server_module("profiles")

    workers_root = tmp_path / "studio-workers"
    workers_root.mkdir(mode=0o700)
    profile_name = "studio-0123456789abcdef0123"
    home = workers_root / profile_name
    home.mkdir(mode=0o700)
    cfg = home / "config.yaml"
    cfg.write_text("studio_security:\n  restricted: true\n", encoding="utf-8")
    cfg.chmod(0o600)
    env_file = home / ".env"
    env_file.write_text("", encoding="utf-8")
    env_file.chmod(0o600)

    # 先同步一次，再把受控插件 security.py 篡改为完全相同字节长度与相同纳秒 mtime 的不同内容。
    profiles.sync_worker_capabilities(home)
    src_sec = profiles._PLUGIN_SOURCE / "security.py"
    dst_sec = home / "plugins" / "jubao-drama" / "security.py"
    original_bytes = src_sec.read_bytes()
    src_st = src_sec.lstat()
    assert dst_sec.read_bytes() == original_bytes

    tampered = b"#" * len(original_bytes)
    assert len(tampered) == len(original_bytes) and tampered != original_bytes
    dst_sec.write_bytes(tampered)
    dst_sec.chmod(0o600)
    os.utime(dst_sec, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))

    # 再次启动前同步：必须检测出字节不一致并替换回发布源原文。
    profiles.sync_worker_capabilities(home)
    assert dst_sec.read_bytes() == original_bytes


# ---------------------------------------------------------------------------
# B06 + B07 + 建议 #4：异步识图上下文 A->B->A 隔离、历史前缀冻结与原生 image 块解析
# ---------------------------------------------------------------------------


def test_b06_b07_vision_context_isolation_prefix_freeze_and_anthropic_image(tmp_path):
    from agent.vision_message_prep import VisionMessagePrepMixin
    from hermes_constants import get_hermes_home, set_hermes_home_override, reset_hermes_home_override

    class _DummyVisionAgent(VisionMessagePrepMixin):
        def __init__(self):
            self.api_mode = "chat_completions"
            self.provider = "demo"
            self.model = "text-only"
            self.tools = []
            self._anthropic_image_fallback_cache = {}

        def _model_supports_vision(self) -> bool:
            return False

    home_a = tmp_path / "acct-a"
    home_b = tmp_path / "acct-b"
    home_a.mkdir()
    home_b.mkdir()
    observed_homes: list[str] = []

    async def fake_vision(image_url: str, user_prompt: str = ""):
        observed_homes.append(str(get_hermes_home()))
        return json.dumps({"success": True, "analysis": f"desc:{Path(get_hermes_home()).name}:{bool(image_url)}"})

    # B06：在运行中事件循环内按 A -> B -> A 切换多账号上下文，工作线程内必须精准看到对应 HERMES_HOME。
    async def run_aba():
        for idx, h in enumerate((home_a, home_b, home_a)):
            tok = set_hermes_home_override(h)
            try:
                agent = _DummyVisionAgent()
                msgs = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": f"看图{idx}"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(f"img-{idx}".encode()).decode()}},
                        ],
                    }
                ]
                out = agent._prepare_messages_for_non_vision_model(msgs)
                # 建议 #4：文字与原生 Anthropic image 块的识图描述必须同时保留。
                assert f"看图{idx}" in out[0]["content"]
                assert f"desc:{h.name}:True" in out[0]["content"]
            finally:
                reset_hermes_home_override(tok)

    with patch("tools.vision_tools.vision_analyze_tool", side_effect=fake_vision):
        asyncio.run(run_aba())
    assert observed_homes == [str(home_a), str(home_b), str(home_a)]

    # B07：首轮识图失败 -> 首发前重试 1 次后冻结该历史位置；次轮识图恢复后：
    # 1) 旧位置历史投影逐字节不变（保持 prompt caching 前缀稳定）；
    # 2) 新消息重发“完全相同的图片和文字”仍可重新识图并拿到真实视觉描述！
    attempt = 0

    async def flaky_vision(image_url: str, user_prompt: str = ""):
        nonlocal attempt
        attempt += 1
        if "FAIL_IMG" in image_url and attempt <= 2:
            return json.dumps({"success": False, "error": "temporary timeout"})
        return json.dumps({"success": True, "analysis": f"ok:{image_url[-8:]}"})

    agent_freeze = _DummyVisionAgent()
    turn1_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "帮我看这张图"},
            {"type": "image_url", "image_url": {"url": "https://img.example/FAIL_IMG"}},
        ],
    }
    with patch("tools.vision_tools.vision_analyze_tool", side_effect=flaky_vision):
        pass1 = agent_freeze._prepare_messages_for_non_vision_model([turn1_msg])
        assert attempt == 2  # 首发前重试了一次
        # 新一轮用户重发完全相同的图片与完全相同的文字：旧位置必须字节冻结，新位置必须恢复识图！
        turn2_same_msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "帮我看这张图"},
                {"type": "image_url", "image_url": {"url": "https://img.example/FAIL_IMG"}},
            ],
        }
        pass2 = agent_freeze._prepare_messages_for_non_vision_model([turn1_msg, {"role": "assistant", "content": "好的"}, turn2_same_msg])
        assert attempt == 3
        assert pass2[0] == pass1[0]
        assert "ok:FAIL_IMG" in pass2[2]["content"]


# ---------------------------------------------------------------------------
# B08 + 建议 #2：provider="main" 锁定主模型与实际端点 + 信号量无循环引用泄漏
# ---------------------------------------------------------------------------


def test_b08_main_fallback_locks_main_runtime_and_semaphore_releases_loop():
    from agent.auxiliary_client import (
        _acquire_async_aux_semaphore,
        _client_cache_key,
        _get_cached_client,
        _resolve_task_provider_model,
        resolve_provider_client,
    )

    # 1) 无 provider 名的失效辅助 base_url 不得被 provider="main" 继承。
    with patch(
        "agent.auxiliary_client._get_auxiliary_task_config",
        return_value={"base_url": "https://dead-aux.invalid/v1", "api_key": "sk-dead", "api_mode": "responses"},
    ):
        prov, model, base_url, api_key, api_mode = _resolve_task_provider_model("compression", provider="main", model=None)
    assert (prov, model, base_url, api_key, api_mode) == ("main", None, None, None, None)

    # 2) 带默认辅助模型的供应商（如 openrouter）：provider="main" 必须锁定主模型而非目录默认辅助模型，
    #    且主运行时换端点时缓存键必须随之变化。
    main_route_1 = {
        "provider": "openrouter",
        "model": "main-chat-model",
        "base_url": "https://gw-1.example/v1",
        "api_key": "sk-main-1",
        "api_mode": "chat_completions",
    }
    main_route_2 = {**main_route_1, "base_url": "https://gw-2.example/v1"}
    k1 = _client_cache_key("main", async_mode=False, main_runtime=main_route_1)
    k2 = _client_cache_key("main", async_mode=False, main_runtime=main_route_2)
    assert k1 != k2

    captured_routes = []

    def fake_main_route(provider, model, base_url, api_key, api_mode):
        captured_routes.append((provider, model, base_url, api_key, api_mode))
        return SimpleNamespace(tag=base_url), model

    with patch("agent.auxiliary_client._get_auxiliary_task_config", return_value={"base_url": "https://dead-aux.invalid/v1"}), \
         patch("agent.auxiliary_client._try_main_provider_route", side_effect=fake_main_route):
        client, resolved_model = resolve_provider_client(provider="main", task="compression", main_runtime=main_route_1)
    assert resolved_model == "main-chat-model"
    assert client.tag == "https://gw-1.example/v1"
    assert captured_routes[-1] == ("openrouter", "main-chat-model", "https://gw-1.example/v1", "sk-main-1", "chat_completions")

    # 3) B08 反例一：同供应商存在凭据池条目时，_get_cached_client(provider="main") 必须优先沿用会话运行时的 api_key，不能被池凭据覆盖。
    captured_routes.clear()
    fake_pool_entry = SimpleNamespace(id="pool-x", api_key="sk-pool-should-not-override")
    with patch("agent.auxiliary_client._client_cache", {}), \
         patch("agent.auxiliary_client._peek_pool_entry", return_value=fake_pool_entry), \
         patch("agent.auxiliary_client._pool_runtime_api_key", return_value="sk-pool-should-not-override"), \
         patch("agent.auxiliary_client._try_main_provider_route", side_effect=fake_main_route):
        c_rt, m_rt = _get_cached_client(
            "main", model=None, async_mode=False, main_runtime=main_route_1, task="compression",
        )
    assert m_rt == "main-chat-model"
    assert captured_routes[-1][3] == "sk-main-1"

    # 4) B08 反例二：主路由处于冷却/不可用（_try_main_provider_route 返回 (None, None)）时，
    #    必须明确返回 (None, None)，严禁落回目录默认辅助模型！
    with patch("agent.auxiliary_client._try_main_provider_route", return_value=(None, None)):
        c_none, m_none = resolve_provider_client(provider="main", task="compression", main_runtime=main_route_1)
    assert (c_none, m_none) == (None, None)

    # 建议 #2：在临时事件循环上制造真实等待队列后关闭并释放循环，不得因信号量反向引用导致循环驻留。
    async def exercise_semaphore():
        with patch("agent.auxiliary_client._get_task_max_concurrency", return_value=1):
            sem = _acquire_async_aux_semaphore("compression")
            assert sem is not None
            async with sem:
                waiter = asyncio.create_task(sem.acquire())
                await asyncio.sleep(0)
                waiter.cancel()
                try:
                    await waiter
                except asyncio.CancelledError:
                    pass

    loop = asyncio.new_event_loop()
    loop_ref = weakref.ref(loop)
    try:
        loop.run_until_complete(exercise_semaphore())
    finally:
        loop.close()
    del loop
    gc.collect()
    assert loop_ref() is None


# ---------------------------------------------------------------------------
# B09：同请求编号下的工具参数截断重试 vs 纯网络重试（走真实核心重试循环）
# ---------------------------------------------------------------------------


def test_b09_real_retry_loop_invalidates_checked_on_truncation_preserves_on_network_retry():
    from agent.conversation_loop import _LoopState, _run_api_retry_loop
    from agent.turn_retry_state import TurnRetryState

    reply_text = _load_jubao_drama_module("reply_text")

    def run_scenario(kind: str):
        sid = f"b09-{kind}"
        manuscript = "第1集 暗夜来信\n\n1-1场 书房 夜 内\n\n人物：林晚、沈砚\n\n△林晚推开门，把泛黄的账本拍在桌上，目光沉冷，全场一片死寂。"
        reply_text.post_api_request(
            session_id=sid,
            assistant_message={"role": "assistant", "content": manuscript},
            api_request_id="t1:api:1",
            turn_id="t1",
            finish_reason="stop",
        )
        # 登记本轮核验稿
        with reply_text._LOCK:
            reply_text._CHECKED[(reply_text.hermes_home_key(), sid)] = {
                "turn_id": "t1",
                "content": manuscript,
                "kind": "script",
                "name": "第1集 暗夜来信",
            }

        attempts = {"n": 0}

        def fake_build(agent, **kwargs):
            reply_text.pre_api_request(
                session_id=sid,
                api_request_id=kwargs["api_request_id"],
                turn_id=kwargs["turn_id"],
                conversation_history=kwargs["messages"],
                truncated_tool_call_retries=kwargs.get("truncated_tool_call_retries", 0),
            )
            return SimpleNamespace(action="continue")

        def fake_call(agent, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1 and kind == "network":
                raise ConnectionError("transient network drop")
            return SimpleNamespace(action="continue")

        def fake_check(agent, **kwargs):
            if attempts["n"] == 1 and kind == "truncation":
                # 模拟 _retry_truncated_tool_call：增加 truncated_tool_call_retries 并 continue，不改 api_request_id。
                return SimpleNamespace(
                    action="continue",
                    truncated_tool_call_retries=kwargs["truncated_tool_call_retries"] + 1,
                )
            return SimpleNamespace(action="break")

        def fake_err(agent, **kwargs):
            return SimpleNamespace(action="continue", retry_count=kwargs["retry_count"] + 1)

        def fake_guard(agent, **kwargs):
            return SimpleNamespace(action="continue")

        state = _LoopState(
            system_message=None,
            moa_config=None,
            max_compression_attempts=3,
            user_message="保存",
            original_user_message="保存",
            conversation_history=[],
            effective_task_id="task-1",
            turn_id="t1",
            _should_review_memory=False,
            _plugin_user_context="",
            _ext_prefetch_cache="",
            messages=[{"role": "user", "content": "保存"}],
            active_system_prompt="sys",
            current_turn_user_idx=0,
            _preflight_compression_blocked=False,
            api_call_count=2,
            retry_count=0,
            max_retries=3,
            _retry=TurnRetryState(),
            api_request_id="t1:api:2",
        )
        # 用真实 _run_api_retry_loop，仅替换阶段函数以便测试精确驱动两类同编号重试。
        with patch("agent.conversation_loop.nous_rate_limit_guard", fake_guard), \
             patch("agent.conversation_loop.build_api_request", fake_build), \
             patch("agent.conversation_loop.perform_api_call", fake_call), \
             patch("agent.conversation_loop.check_api_response", fake_check), \
             patch("agent.conversation_loop.handle_api_error", fake_err):
            # 替换 dataclass fields 遍历为简单属性更新
            with patch("agent.conversation_loop._run_phase") as rp:
                def _dispatch(fn, agent, st, **extra):
                    v = fn(agent, api_request_id=st.api_request_id, turn_id=st.turn_id,
                           messages=st.messages, retry_count=st.retry_count,
                           truncated_tool_call_retries=st.truncated_tool_call_retries, **extra)
                    if hasattr(v, "retry_count"):
                        st.retry_count = v.retry_count
                    if hasattr(v, "truncated_tool_call_retries"):
                        st.truncated_tool_call_retries = v.truncated_tool_call_retries
                    return v
                rp.side_effect = _dispatch
                _run_api_retry_loop(SimpleNamespace(), state)

        checked = reply_text.take_checked(sid, "t1", "第1集 暗夜来信", consume=False)
        unsaved, _, mode, _ = reply_text._unsaved_reply_text(sid, "t1", kind="script", target_name="第1集")
        reply_text.on_session_end(session_id=sid)
        return checked, unsaved, mode, attempts["n"]

    # 1) 纯网络重试：同 api_request_id 保持幂等，核验稿与待保存正文保留。
    chk_net, unsaved_net, mode_net, n_net = run_scenario("network")
    assert n_net == 2
    assert chk_net is not None and "暗夜来信" in chk_net["content"]
    assert mode_net == "same_turn" and "暗夜来信" in unsaved_net

    # 2) 同编号工具截断重试：truncated_tool_call_retries 增加，必须立刻作废旧核验稿与旧待保存正文。
    chk_trunc, unsaved_trunc, mode_trunc, n_trunc = run_scenario("truncation")
    assert n_trunc == 2
    assert chk_trunc is None
    assert unsaved_trunc == ""


# ---------------------------------------------------------------------------
# B10：首轮小说切换为普通剧本后补齐静态规则且前缀字节稳定 + 非法操作不退化旧声明
# ---------------------------------------------------------------------------


def test_b10_novel_to_drama_switch_injects_static_rules_once_and_invalid_op_safe(tmp_path):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    tok = set_hermes_home_override(tmp_path / "b10-home")
    try:
        (tmp_path / "b10-home").mkdir()
        capsule_mod = _load_jubao_drama_module("capsule")
        agent_profiles = _load_jubao_drama_module("agent_profiles")

        sid = "b10-switch-sess"
        novel_msg = (
            "【本轮语言偏好】\n简体中文\n"
            '【本轮创作能力】\n{"agent": "novel-1-2", "skills": []}\n'
            '【本轮能力操作】\n[{"id": "novel-1-2", "action": "enable"}]\n\n'
            "【用户本轮消息】\n开始写小说第一章"
        )
        # 1) 首轮小说：系统提示词跳过通用剧本规则并记录未冻结。
        frozen_section = capsule_mod.system_prompt_rules({"session_id": sid, "initial_user_message": novel_msg})
        assert frozen_section == ""
        agent_profiles.activate_agent(sid, "novel-1-2", replace=True)
        cap = capsule_mod.CreativeCapsule(llm=None)
        assert cap.pre_llm_call(user_message=novel_msg, session_id=sid, turn_id="t1", conversation_history=[], system_prompt="base-sys") is None

        # 2) 次轮切换为普通剧本 coauthor-2-2：冻结系统提示词保持不动，动态胶囊首次补齐通用静态规则一次。
        agent_profiles.activate_agent(sid, "coauthor-2-2", replace=True)
        drama_msg_2 = (
            "【本轮语言偏好】\n简体中文\n"
            '【本轮创作能力】\n{"agent": "coauthor-2-2", "skills": []}\n'
            '【本轮能力操作】\n[{"id": "coauthor-2-2", "action": "enable"}]\n\n'
            "【用户本轮消息】\n改写第1集剧本"
        )
        res2 = cap.pre_llm_call(user_message=drama_msg_2, session_id=sid, turn_id="t2", conversation_history=[], system_prompt="base-sys")
        assert res2 is not None and capsule_mod._SYSTEM_RULES_HEADER in res2["context"]
        assert "【首稿前置分配｜仅主会话】" in res2["context"]

        # 3) 第三轮继续普通剧本（历史中已有第二轮胶囊）：不得重复发送静态规则。
        hist_after_2 = [{"role": "user", "content": drama_msg_2, "api_content": drama_msg_2 + "\n\n" + res2["context"]}]
        res3 = cap.pre_llm_call(user_message=drama_msg_2, session_id=sid, turn_id="t3", conversation_history=hist_after_2, system_prompt="base-sys")
        if res3 is not None:
            assert capsule_mod._SYSTEM_RULES_HEADER not in res3["context"]

        # 4) 压缩之后（出现 _compressed_summary）：按有效窗口重新补齐一次。
        hist_compacted = [*hist_after_2, {"role": "assistant", "content": "summary", "_compressed_summary": True}]
        res4 = cap.pre_llm_call(user_message=drama_msg_2, session_id=sid, turn_id="t4", conversation_history=hist_compacted, system_prompt="base-sys")
        assert res4 is not None and capsule_mod._SYSTEM_RULES_HEADER in res4["context"]

        # 5) 非法能力操作绝不退化为旧声明快照。
        invalid_op_msg = (
            "【本轮语言偏好】\n简体中文\n"
            '【本轮创作能力】\n{"agent": "novel-1-2", "skills": []}\n'
            '【本轮能力操作】\n[{"id": "nonexistent-agent", "action": "enable"}]\n\n'
            "【用户本轮消息】\n你好"
        )
        assert capsule_mod._initial_message_own_protocol(invalid_op_msg) is False
    finally:
        reset_hermes_home_override(tok)


# ---------------------------------------------------------------------------
# B11：单集细纲既不吞合法主标题，也不放过多集正文
# ---------------------------------------------------------------------------


def test_b11_episode_outline_preserves_legit_titles_and_blocks_multi_episode():
    ev = _load_jubao_drama_module("document_evidence")
    body_520 = "林晚潜入档案室核对旧账，发现幕后主使竟是当年证人，她当场录下关键证据并设计反将一军。" * 13
    body_250 = "林晚潜入档案室核对旧账，发现幕后主使竟是当年证人，她决定设局反击。" * 8

    # 1) 以“伏笔”开头的合法主标题：提取与校验均必须通过。
    legit = f"第1集 伏笔成真\n\n{body_520}"
    extracted = ev.episode_outline_from_reply(legit)
    assert extracted.startswith("第1集 伏笔成真")
    assert ev.check_episode_outline_length(extracted)["ok"] is True

    # 2) 末尾带空格/冒号的真实过渡引用行：提取与校验均放行。
    for transition in ("第2集 预告：幕后黑手连夜封锁渡口。", "第2集：伏笔回收在寿宴之上。", "第2集衔接：次日朝堂对峙爆发。"):
        with_trans = f"第1集 暗室翻案\n\n{body_520}\n\n{transition}"
        ext = ev.episode_outline_from_reply(with_trans)
        assert ext and transition in ext
        assert ev.check_episode_outline_length(ext)["ok"] is True

    # 3) 两集正文合计约 500 字（半角空格、全角空格、非末行紧连过渡标签、带冒号后紧跟正文）：提取与校验均必须拒绝！
    multi_1 = f"第1集 伏笔成真\n\n{body_250}\n\n第2集 预告成真\n\n{body_250}"
    multi_2 = f"第1集 伏笔成真\n\n{body_250}\n\n第2集\u3000预告成真\n\n{body_250}"
    multi_3 = f"第1集 伏笔成真\n\n{body_250}\n\n第2集衔接：城南追击\n\n{body_250}"
    multi_4 = f"第1集 伏笔成真\n\n{body_250}\n\n第2集 预告：反转开始\n\n{body_250}"
    for bad in (multi_1, multi_2, multi_3, multi_4):
        assert ev.episode_outline_from_reply(bad) == ""
        res = ev.check_episode_outline_length(bad)
        assert res["ok"] is False and res.get("blocked_reason") == "episode_outline_scope"


# ---------------------------------------------------------------------------
# B12 + 建议 #9：小说开头卷标题保留、跨卷空章拦截及混排 Markdown 导出无残留 ##
# ---------------------------------------------------------------------------


def test_b12_novel_leading_volume_preserved_cross_volume_empty_blocked_and_mixed_md(tmp_path):
    delivery = _load_jubao_drama_module("agent_delivery")
    documents = _load_jubao_drama_module("documents")

    raw_novel = (
        "前言说明不入正文。\n\n"
        "第一卷 潜龙入渊\n\n"
        "第一章 雨夜来信\n\n"
        "　　林晚推开木窗，冷雨打湿了案头的**密信**，信纸末尾盖着一枚残缺的朱砂印。\n\n"
        "第二卷 风起云涌\n\n"
        "第二章 长街暗影\n\n"
        "　　她收起密信，转身没入长街雨幕。"
    )
    body = delivery.novel_chapter_body(raw_novel)
    assert body.startswith("第一卷 潜龙入渊\n\n第一章 雨夜来信")
    assert "第二卷 风起云涌\n\n第二章 长街暗影" in body
    # 二次规范化仍完整保留首卷与后续卷标题。
    assert delivery.novel_chapter_body(body) == body

    docx_path = tmp_path / "novel-vol.docx"
    receipt = documents.export_document(body, docx_path, document_kind="novel")
    assert receipt["content_verified"] is True
    read_back = documents.read_material(docx_path)["text"]
    assert "第一卷 潜龙入渊" in read_back
    assert "第二卷 风起云涌" in read_back
    assert "　　林晚推开木窗" in read_back
    assert "**密信**" not in read_back

    # 跨卷空章必须被拒绝。
    empty_cross_vol = (
        "第一章 空章标题\n\n"
        "第二卷 风起云涌\n\n"
        "第二章 正常章节\n\n"
        "　　这里有正文段落。"
    )
    assert delivery.novel_chapter_body(empty_cross_vol) == ""

    # 建议 #9：混排 Markdown 标题 + 全角双空格缩进段落，导出 Word 不得残留 ## 且保留全角缩进。
    mixed_md = "## 第一章 混排标题\n\n　　正文保留**强调**与全角缩进。"
    mixed_docx = tmp_path / "mixed.docx"
    receipt_mixed = documents.export_document(mixed_md, mixed_docx, document_kind="novel")
    assert receipt_mixed["content_verified"] is True
    mixed_back = documents.read_material(mixed_docx)["text"]
    assert "##" not in mixed_back
    assert "第一章 混排标题" in mixed_back
    assert "　　正文保留强调与全角缩进。" in mixed_back


# ---------------------------------------------------------------------------
# 建议 #5, #6, #8, #10, #12 + 既有核心性能守卫
# ---------------------------------------------------------------------------


def test_suggestions_5_6_8_lineage_owner_and_descriptor_hash(tmp_path):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    home = tmp_path / "sugg-home"
    home.mkdir()
    tok = set_hermes_home_override(home)
    try:
        reply_text = _load_jubao_drama_module("reply_text")
        req_ctrl = _load_jubao_drama_module("requirement_control")

        # 建议 #5：OA6.1 阶段提交跨压缩祖先链查找，正文与轮次取自同一命中键，禁止跨轮。
        parent_sid, child_sid = "parent-s1", "child-s2"
        key_parent = (reply_text.hermes_home_key(), parent_sid)
        with reply_text._LOCK:
            reply_text._USED[key_parent] = "这是一段足够长的阶段核心设定正文内容，用于验证跨压缩祖先链提交。"
            reply_text._USED_TURN[key_parent] = "turn-a"
        with patch.object(reply_text, "_lineage_keys", return_value=[(reply_text.hermes_home_key(), child_sid), key_parent]):
            captured = []
            reply_text._submit_from_reply(
                {"kind": "core", "from_reply": True, "data": {}},
                lambda a: (captured.append(a), json.dumps({"ok": True}))[1],
                child_sid,
                turn_id="turn-a",
            )
            assert "核心设定正文" in captured[-1]["data"].get("content", "")
            # 跨轮或缺失 turn_id 均不得跨编号复用旧祖先正文（使用干净子会话，确保命中祖先链而非本会话键）。
            for bad_idx, bad_tid in enumerate(("turn-b", "")):
                fresh_child = f"child-bad-{bad_idx}"
                captured.clear()
                with patch.object(reply_text, "_lineage_keys", return_value=[(reply_text.hermes_home_key(), fresh_child), key_parent]):
                    reply_text._submit_from_reply(
                        {"kind": "core", "from_reply": True, "data": {}},
                        lambda a: (captured.append(a), json.dumps({"ok": True}))[1],
                        fresh_child,
                        turn_id=bad_tid,
                    )
                assert "content" not in (captured[-1].get("data") or {})

        # 建议 #6：未确定归属时 _saved_baseline 返回 None，不得捞取其他 Agent 稿件。
        assert req_ctrl._saved_baseline("unowned-session-x") is None

        # 建议 #8：同大小+同 mtime 覆写（ctime 必然推进）必须产生新哈希，符号链接必须拒绝。
        doc_file = home / "note.txt"
        doc_file.write_text("AAAA", encoding="utf-8")
        st0 = doc_file.stat()
        h1 = req_ctrl._current_file_hash(str(doc_file))
        doc_file.write_text("BBBB", encoding="utf-8")
        os.utime(doc_file, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        h2 = req_ctrl._current_file_hash(str(doc_file))
        assert h1 != h2

        link_file = home / "alias.txt"
        link_file.symlink_to(doc_file)
        with pytest.raises((ValueError, PermissionError)):
            req_ctrl._current_file_hash(str(link_file))
    finally:
        reset_hermes_home_override(tok)


def test_suggestion_10_resume_payload_wire_bytes_strict_28mb_cap():
    from tui_gateway.session_history import _RESUME_ENVELOPE_MAX_BYTES, _cap_resume_payload_wire_bytes

    # 1) 200 条超大消息裁剪后整帧生产 JSON 字节数必须严格 <= 28,000,000。
    big_text = "x" * 200_000
    payload = {
        "session_id": "s1",
        "messages": [{"role": "assistant", "content": f"m{i}:{big_text}"} for i in range(200)],
    }
    capped = _cap_resume_payload_wire_bytes(payload)
    wire = len(json.dumps(capped, ensure_ascii=False).encode("utf-8"))
    assert capped["messages_omitted"] is True
    assert wire <= _RESUME_ENVELOPE_MAX_BYTES
    assert capped["messages"][-1]["content"].startswith("m199:")

    # 2) 恰好卡在 28MB 边界附近的多条消息（含分隔符 ", " 及服务端允许的最大 128 字符请求编号），整帧生产 JSON 同样不得超限。
    chunk = "a" * 999_980
    edge_payload = {"session_id": "s-edge", "messages": [{"role": "assistant", "content": chunk} for _ in range(30)]}
    capped_edge = _cap_resume_payload_wire_bytes(edge_payload)
    edge_envelope = {"jsonrpc": "2.0", "id": "r" * 128, "result": capped_edge}
    edge_wire = len(json.dumps(edge_envelope, ensure_ascii=False).encode("utf-8"))
    assert edge_wire <= _RESUME_ENVELOPE_MAX_BYTES


def test_suggestion_12_offline_snapshot_failure_releases_inflight_reservation(tmp_path):
    ms = _load_studio_server_module("model_settings")

    db_file = tmp_path / "state.db"
    wal_file = tmp_path / "state.db-wal"
    db_file.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    wal_file.write_bytes(b"\x00" * 4096)

    before_inflight = ms._OFFLINE_INFLIGHT_BYTES
    with open(db_file, "rb") as db_h, open(wal_file, "rb") as wal_h:
        with patch.object(ms.tempfile, "mkdtemp", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                ms._acquire_offline_wal_snapshot(
                    ("test-key-mkdtemp", 1),
                    dir_fd=-1,
                    db_handle=db_h,
                    db_size=4112,
                    wal_handle=wal_h,
                    wal_size=4096,
                    verify_source_unchanged=lambda: None,
                )
        assert ms._OFFLINE_INFLIGHT_BYTES == before_inflight
        assert ("test-key-mkdtemp", 1) not in ms._OFFLINE_KEY_LOCKS

        with patch("os.chmod", side_effect=PermissionError("chmod denied")):
            with pytest.raises(PermissionError):
                ms._acquire_offline_wal_snapshot(
                    ("test-key-chmod", 2),
                    dir_fd=-1,
                    db_handle=db_h,
                    db_size=4112,
                    wal_handle=wal_h,
                    wal_size=4096,
                    verify_source_unchanged=lambda: None,
                )
        assert ms._OFFLINE_INFLIGHT_BYTES == before_inflight
        assert ("test-key-chmod", 2) not in ms._OFFLINE_KEY_LOCKS


def test_structural_no_op_backoff_unlocks_when_new_messages_arrive():
    from agent.context_compressor import ContextCompressor

    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        comp = ContextCompressor(model="test-model", threshold_percent=0.2, quiet_mode=True)

    comp._record_structural_no_op("insufficient_messages", message_count=4)
    over = comp.threshold_tokens + 1_000
    should, reason = comp.should_compress_info(prompt_tokens=over)
    assert should is False and reason is not None and reason.startswith("structural_backoff:")

    comp.note_message_count(5)
    assert comp.should_compress_info(prompt_tokens=over)[0] is False

    comp.note_message_count(6)
    assert comp.should_compress_info(prompt_tokens=over) == (True, None)


def test_reappend_inflight_user_task_avoids_tool_to_user_transition():
    from agent.context_compressor import ContextCompressor, _SUMMARY_END_MARKER

    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        comp = ContextCompressor(model="test-model", quiet_mode=True)

    carrier = {
        "role": "assistant",
        "content": f"Summary body\n\n{_SUMMARY_END_MARKER}",
        "_compressed_summary": True,
    }
    compressed = [
        carrier,
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    result = comp._reappend_inflight_user_task(compressed, {"role": "user", "content": "继续完成第三章正文"})
    assert result[-1]["role"] == "tool"
    assert "继续完成第三章正文" in result[0]["content"]


def test_msg_tokens_cache_does_not_pin_large_base64_strings():
    from agent.model_metadata import _MSG_TOKENS_CACHE, _MSG_TOKENS_CACHE_LOCK, _estimate_message_tokens_cached

    huge = "data:image/png;base64," + ("A" * 20_000)
    msg = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": huge}}]}
    assert _estimate_message_tokens_cached(msg, image_cost=1000) >= 1000
    with _MSG_TOKENS_CACHE_LOCK:
        for pins, _text_t, _img_c in _MSG_TOKENS_CACHE.values():
            assert all(item is not huge for item in pins)


def test_batch_env_file_reads_reuses_snapshot_and_invalidates(tmp_path):
    from agent.secret_scope import batch_env_file_reads, invalidate_env_file_cache, load_env_file

    env_file = tmp_path / ".env"
    env_file.write_text("FOO=bar\n", encoding="utf-8")
    open_count = 0
    real_open = open

    def counting_open(path, *args, **kwargs):
        nonlocal open_count
        if str(path) == str(env_file):
            open_count += 1
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", side_effect=counting_open):
        with batch_env_file_reads():
            assert load_env_file(env_file)["FOO"] == "bar"
            assert load_env_file(env_file)["FOO"] == "bar"
            assert open_count == 1
            env_file.write_text("FOO=baz\n", encoding="utf-8")
            invalidate_env_file_cache(env_file)
            assert load_env_file(env_file)["FOO"] == "baz"
            assert open_count == 2


def test_dangling_symlink_blocked_and_logging_enoent(tmp_path):
    from fastapi import HTTPException
    from hermes_cli.web_server_files import ManagedFilesPolicy, _resolve_managed_path
    from hermes_logging import _is_unavailable_log_stream

    root = tmp_path / "managed"
    root.mkdir()
    dangling = root / "escape.txt"
    dangling.symlink_to(tmp_path / "outside-does-not-exist.txt")
    policy = ManagedFilesPolicy(default_path=root, locked_root=root, can_change_path=False)
    with patch("hermes_cli.web_server_files._managed_files_policy", return_value=policy):
        with pytest.raises(HTTPException) as exc_info:
            _resolve_managed_path("escape.txt", SimpleNamespace(), for_write=True)
        assert exc_info.value.status_code == 403

    assert _is_unavailable_log_stream(FileNotFoundError(errno.ENOENT, "No such file or directory")) is True


def test_auxiliary_resolve_zero_deepcopy_and_pool_copy_isolation(tmp_path):
    """辅助模型供应商探测热路径不得触发配置或凭据库深拷贝风暴，同时保留凭据池返回副本隔离。"""
    import copy

    from agent.auxiliary_client import _resolve_api_key_provider
    from hermes_cli import auth, config
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = tmp_path / "profile-zero-deepcopy"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  enabled: [jubao-drama]\n", encoding="utf-8")

    tok = set_hermes_home_override(home)
    try:
        config.load_config_readonly()
        deepcopies = []
        orig_deepcopy = copy.deepcopy

        def tracking_deepcopy(*args, **kwargs):
            deepcopies.append(type(args[0]).__name__ if args else "?")
            return orig_deepcopy(*args, **kwargs)

        with patch.object(copy, "deepcopy", side_effect=tracking_deepcopy):
            _resolve_api_key_provider()
        assert deepcopies == [], f"辅助供应商探测不应触发深拷贝（请使用 load_config_readonly / _load_auth_store(readonly=True)），实际={len(deepcopies)}"

        # 验证 read_credential_pool 返回切片仍做副本隔离，调用方原地改写不会污染批读缓存。
        (home / "auth.json").write_text(
            json.dumps({
                "version": auth.AUTH_STORE_VERSION,
                "providers": {},
                "credential_pool": {"gemini": [{"id": "k1", "api_key": "sk-original"}]},
            }),
            encoding="utf-8",
        )
        with auth.batch_auth_store_reads():
            first = auth.read_credential_pool("gemini")
            assert first[0]["api_key"] == "sk-original"
            first[0]["api_key"] = "sk-mutated"
            second = auth.read_credential_pool("gemini")
            assert second[0]["api_key"] == "sk-original"
    finally:
        reset_hermes_home_override(tok)
