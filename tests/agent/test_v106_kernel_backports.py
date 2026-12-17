"""Hermes v1.0.6 四类高价值内核移植能力与第 1 轮审查阻断项全链路防回归测试。

覆盖：
1. HTTP 413 / image-too-large 内联图片自动缩放、路由级缓存（区分路径大小写/模型大小写/api_mode）与单轮超限防重置守卫；
2. 工具调用前置参数校验 + 插件归属不变量：
   - 装饰器插件保留定义模块归属与 profile 隔离（恢复原 test_plugin_ownership_ledger 守卫）；
   - 真实内置工具（file_tools / skill_manage）缺必填拒调、未知参数告警、旧扁平格式兼容、空请求拒调；
   - 真实受限 jubao-drama 插件 `drama_project_create` 接受 `outline_batch_size`/`script_batch_size` 且仍拒绝其他未知字段；
   - 动态覆盖参数定义按实际下发整体替换，静态闭合动态开放时放行合法额外参数；
3. 批量并行子代理提示词缓存错峰共享（PrefixCacheGate）：
   - 首块到达解锁同路由兄弟、不同路由不等待；
   - 中断与首块到达/完成/超时同时发生时，中断优先，等待者执行次数为 0 且只清理一次；
4. 辅助模型 429 临时限流短退避与凭证轮换：
   - 凭证池 429 仅重发一次再轮换（恢复原 test_auxiliary_client 守卫，无双重重发）；
   - 长冷却（60s）不等待也不原凭证重发，直接交由轮换/备选；
   - 429 重试后遭遇 503 正常落入备选供应商链；
   - 真实 `_async_call_llm_impl` 429 后成功与持续失败两条异步分支（验证 asyncio 可见且行为一致）；
5. 长对话压缩诚实假设分栏（UNVERIFIED）与旧工具输出归档门控：
   - 默认 fail-closed：无回调时不写盘、不拼绝对路径；
   - 受限员工会话与隐藏文件工具的创作会话经真实中间件校验返回 False，不写盘不泄露绝对路径；
   - 允许 read_file 的非受限会话按 A -> B -> A profile 隔离独占创建 0o600 归档文件并可回读。
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import stat
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# ── 1. 图片自动缩放、路由区分与 HTTP 413 防会话重置 ─────────────────────────

def test_parse_payload_limit_bytes_picks_cap():
    from agent.conversation_compression_image_shrink import parse_payload_limit_bytes

    assert parse_payload_limit_bytes("18.5 MB exceeds 10 MB limit") == 10 * 1024 * 1024
    assert parse_payload_limit_bytes("Payload too large: max 512 KB") == 512 * 1024
    assert parse_payload_limit_bytes("generic error without size") is None


def test_compute_payload_image_target_bytes_water_fills_large_images_only():
    from agent.conversation_compression_image_shrink import compute_payload_image_target_bytes

    small_url = "data:image/jpeg;base64," + ("a" * (100 * 1024))
    huge_url = "data:image/jpeg;base64," + ("b" * (6 * 1024 * 1024))
    msgs = [
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": small_url}},
            {"type": "image_url", "image_url": {"url": huge_url}},
        ]}
    ]
    total = len(small_url) + len(huge_url) + 4096
    target = compute_payload_image_target_bytes(
        msgs, total_serialized_bytes=total, error_msg="request exceeds 4 MB"
    )
    assert target is not None
    assert target < len(huge_url)


def test_route_scoped_image_shrink_cache_distinguishes_path_case_model_case_and_api_mode():
    from agent.conversation_compression_image_shrink import (
        apply_cached_image_shrinks,
        has_cached_image_shrinks,
        shrink_and_cache_image_parts,
    )

    orig_url = "data:image/png;base64," + ("X" * 6000)
    shrunk_url = "data:image/jpeg;base64," + ("Y" * 1200)

    def _fake_shrink(api_messages, **_kw):
        api_messages[0]["content"] = [{"type": "image_url", "image_url": {"url": shrunk_url}}]
        return True

    agent = SimpleNamespace(
        provider="custom",
        base_url="HTTP://Example.COM:9999/ScopeA/v1/",
        model="Gemini-4-Neon",
        api_mode="chat_completions",
        _try_shrink_image_parts_in_messages=_fake_shrink,
    )
    canonical = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": orig_url}}]}]
    wire_1 = [{"role": "user", "content": list(canonical[0]["content"])}]

    assert shrink_and_cache_image_parts(agent, wire_1) is True
    assert has_cached_image_shrinks(agent) is True
    assert canonical[0]["content"][0]["image_url"]["url"] == orig_url

    # 仅协议/主机名大小写不同应视为同一路由命中缓存。
    agent.base_url = "http://example.com:9999/ScopeA/v1"
    wire_same = [{"role": "user", "content": list(canonical[0]["content"])}]
    assert apply_cached_image_shrinks(agent, wire_same) == 1
    assert wire_same[0]["content"][0]["image_url"]["url"] == shrunk_url

    # 路径大小写不同不得复用。
    agent.base_url = "http://example.com:9999/scopea/v1"
    wire_diff_path = [{"role": "user", "content": list(canonical[0]["content"])}]
    assert apply_cached_image_shrinks(agent, wire_diff_path) == 0

    # 模型标识大小写不同不得复用。
    agent.base_url = "http://example.com:9999/ScopeA/v1"
    agent.model = "gemini-4-neon"
    wire_diff_model = [{"role": "user", "content": list(canonical[0]["content"])}]
    assert apply_cached_image_shrinks(agent, wire_diff_model) == 0

    # 传输协议 api_mode 不同不得复用。
    agent.model = "Gemini-4-Neon"
    agent.api_mode = "codex_responses"
    wire_diff_mode = [{"role": "user", "content": list(canonical[0]["content"])}]
    assert apply_cached_image_shrinks(agent, wire_diff_mode) == 0


def test_413_recovery_shrinks_images_first_and_never_resets_single_oversized_turn():
    from agent.error_classifier import FailoverReason
    from agent.turn_overflow import recover_from_overflow
    from agent.turn_retry_state import TurnRetryState

    big_img = "data:image/jpeg;base64," + ("A" * (5 * 1024 * 1024))
    small_img = "data:image/jpeg;base64," + ("B" * (300 * 1024))

    agent = MagicMock()
    agent.provider = "custom"
    agent.base_url = "http://127.0.0.1:10640/v1"
    agent.model = "test-model"
    agent.api_mode = "chat_completions"
    agent.log_prefix = ""
    agent._shrunk_image_cache = None

    def _shrink_once(api_messages, **_kw):
        api_messages[0]["content"] = [{"type": "image_url", "image_url": {"url": small_img}}]
        return True

    agent._try_shrink_image_parts_in_messages.side_effect = _shrink_once

    messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": big_img}}]}]
    api_messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": big_img}}]}]
    retry = TurnRetryState()
    classified = SimpleNamespace(reason=FailoverReason.payload_too_large)

    verdict = recover_from_overflow(
        agent, RuntimeError("413"), classified, retry,
        status_code=413, error_msg="Error code: 413 - payload exceeds 4 MB",
        wrapped_output_cap_budget=None, messages=messages, api_messages=api_messages,
        system_message="", active_system_prompt="", conversation_history=[],
        approx_tokens=1000, compression_attempts=0, max_compression_attempts=2,
        api_call_count=1, effective_task_id="t1",
    )
    assert verdict.action == "continue"
    assert retry.payload_image_shrink_attempts == 1
    assert api_messages[0]["content"][0]["image_url"]["url"] == small_img
    agent._compress_context.assert_not_called()

    huge_text = "x" * (2 * 1024 * 1024)
    text_msgs = [{"role": "user", "content": huge_text}]
    verdict2 = recover_from_overflow(
        agent, RuntimeError("413"), classified, TurnRetryState(),
        status_code=413, error_msg="Error code: 413 - body limit is 1 MB",
        wrapped_output_cap_budget=None, messages=text_msgs, api_messages=list(text_msgs),
        system_message="", active_system_prompt="", conversation_history=[],
        approx_tokens=500000, compression_attempts=0, max_compression_attempts=2,
        api_call_count=1, effective_task_id="t2",
    )
    assert verdict2.action == "return"
    assert verdict2.result is not None
    assert "compression_exhausted" not in verdict2.result
    assert verdict2.result.get("failure_reason") == FailoverReason.payload_too_large.value


# ── 2. 插件归属守卫 + 工具参数防错校验（真实内置与插件工具） ────────────────

def test_decorated_plugin_callable_keeps_its_defining_module_scope(tmp_path):
    """阻断 1 守卫：functools.wraps 装饰的插件处理函数必须保留定义模块归属与 profile 隔离。"""
    from tools.registry import ToolRegistry

    reg = ToolRegistry()
    module_name = "third_party.decorated_plugin"
    scope = str((tmp_path / "decorated-profile").resolve())
    reg.register_plugin_override_policy(module_name, False, scope=scope)
    namespace = {"__name__": module_name, "functools": functools}
    exec(
        "@functools.wraps(str)\n"
        "def handler(args, **kwargs):\n"
        "    return 'decorated'\n",
        namespace,
    )
    reg.register(
        name="decorated_plugin_tool",
        toolset="decorated_plugin",
        schema={"name": "decorated_plugin_tool", "parameters": {"type": "object", "properties": {}}},
        handler=namespace["handler"],
    )

    assert reg.snapshot_registration("decorated_plugin_tool", scope=scope) is not None
    assert reg.snapshot_registration("decorated_plugin_tool") is None


def test_real_builtin_and_dynamic_schema_arg_validation():
    """使用真实内置工具（read_file、skill_manage）及静态闭合动态开放第三方工具验证参数校验契约。"""
    import tools.file_tools  # noqa: F401
    import tools.skill_manager_tool  # noqa: F401
    from tools.arg_validation import call_with_arg_checks, check_tool_args
    from tools.registry import ToolEntry, registry

    # 真实内置 read_file：缺必填 path 在调用前拒调。
    read_entry = registry.get_entry("read_file")
    assert read_entry is not None and registry.is_builtin(read_entry) is True
    refusal, _, _ = check_tool_args(read_entry, {})
    assert refusal is not None and "path" in refusal and "NOT invoked" in refusal

    # 真实内置 skill_manage：空请求拒调（缺 operations），旧扁平格式经 compat_args 放行。
    sm_entry = registry.get_entry("skill_manage")
    assert sm_entry is not None and registry.is_builtin(sm_entry) is True
    empty_refusal, _, _ = check_tool_args(sm_entry, {})
    assert empty_refusal is not None and "operations" in empty_refusal
    legacy_refusal, legacy_unknown, _ = check_tool_args(
        sm_entry, {"action": "create", "name": "demo-skill", "content": "---\nname: demo-skill\n---\nbody"}
    )
    assert legacy_refusal is None and legacy_unknown == []

    # 建议 2 守卫：静态闭合但动态覆盖为开放对象（省略 additionalProperties）的第三方工具必须放行合法额外参数。
    def _third_party(args):
        return json.dumps({"ok": True, "got": args})

    dyn_entry = ToolEntry(
        name="dynamic_open_plugin_tool",
        toolset="plugin-demo",
        schema={
            "name": "dynamic_open_plugin_tool",
            "parameters": {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        handler=_third_party,
        check_fn=None,
        requires_env=[],
        is_async=False,
        description="",
        emoji="",
        dynamic_schema_overrides=lambda: {
            "parameters": {"type": "object", "properties": {"a": {"type": "string"}}}
        },
    )
    assert registry.is_builtin(dyn_entry) is False
    dyn_res = call_with_arg_checks(dyn_entry, {"a": "1", "extra": "allowed"}, _third_party)
    assert json.loads(dyn_res)["ok"] is True

    # 显式闭合第三方工具仍拦截未知参数（含 arguments 二次包裹提示）。
    closed_entry = ToolEntry(
        name="strict_closed_plugin_tool",
        toolset="mcp-demo",
        schema={
            "name": "strict_closed_plugin_tool",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "additionalProperties": False,
            },
        },
        handler=_third_party,
        check_fn=None,
        requires_env=[],
        is_async=False,
        description="",
        emoji="",
    )
    refused = call_with_arg_checks(closed_entry, {"arguments": {"query": "x"}}, _third_party)
    assert 'Do not wrap the arguments in an "arguments" field' in json.loads(refused)["error"]


def test_drama_project_create_accepts_batch_sizes_and_rejects_unknown_fields(tmp_path):
    """阻断 4 守卫：经真实 registry.dispatch 调用 drama_project_create，接受批次大小且拒绝其他未知字段。"""
    import importlib.util
    import sys
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.registry import ToolRegistry

    home = tmp_path / "studio-emp-test"
    (home / "workspace").mkdir(parents=True)
    tok = set_hermes_home_override(home)
    pkg_name = "jubao_drama_probe_pkg"
    try:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            os.path.abspath("extensions/jubao-drama/__init__.py"),
            submodule_search_locations=[os.path.abspath("extensions/jubao-drama")],
        )
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)

        local_reg = ToolRegistry()

        class _Ctx:
            llm = None

            def register_tool(self, name, toolset, schema, handler, **_kw):
                local_reg.register(name=name, toolset=toolset, schema=schema, handler=handler)

            def __getattr__(self, _name):
                return lambda *_a, **_kw: None

        mod.register(_Ctx())
        ok_raw = local_reg.dispatch(
            "drama_project_create",
            {"title": "测试漫剧", "outline_batch_size": 3, "script_batch_size": 1},
        )
        ok_data = json.loads(ok_raw)
        assert ok_data["ok"] is True
        assert ok_data["project"]["outline_batch_size"] == 3
        assert ok_data["project"]["script_batch_size"] == 1

        bad_raw = local_reg.dispatch(
            "drama_project_create",
            {"title": "测试漫剧", "unexpected_param": 99},
        )
        assert "not a parameter of drama_project_create" in json.loads(bad_raw)["error"]
    finally:
        for k in [k for k in sys.modules if k == pkg_name or k.startswith(pkg_name + ".")]:
            sys.modules.pop(k, None)
        reset_hermes_home_override(tok)


# ── 3. 并行子代理提示词缓存错峰共享（含中断与完成竞态守卫） ─────────────────

def test_prefix_cache_gate_interrupt_wins_over_first_chunk_done_and_timeout():
    """阻断 6 守卫：中断与首块到达、leader 完成或超时同时发生时，等待者执行次数为 0 且仅清理一次。"""
    from agent.subagents.prefix_gate import PrefixCacheGate
    from tools.delegate_tool_dispatch import _run_gated

    def _child(model="m1", caching=True):
        return SimpleNamespace(
            provider="custom", base_url="http://127.0.0.1:8000", model=model,
            api_mode="chat_completions", _use_prompt_caching=caching,
            session_api_calls=0, _last_activity_desc=None, _interrupt_requested=False,
            _delegate_role="worker",
        )

    # 场景 A：首块到达与中断同时置位。
    leader_a, follower_a = _child(), _child()
    gate_a = PrefixCacheGate(leader_a, 5.0)
    entered = threading.Event()
    proceed = threading.Event()

    orig_wait = gate_a._leader_done.wait

    def _sync_wait(timeout=None):
        entered.set()
        proceed.wait(timeout=2)
        return orig_wait(0)

    gate_a._leader_done.wait = _sync_wait
    runs = []
    res_holder = []

    def _worker_a():
        res_holder.append(gate_a.run(follower_a, lambda: runs.append("ran") or "OK"))

    t = threading.Thread(target=_worker_a)
    t.start()
    assert entered.wait(timeout=2)
    leader_a._last_activity_desc = "receiving stream response"
    follower_a._interrupt_requested = True
    proceed.set()
    t.join(timeout=2)
    assert res_holder == [None] and runs == []

    # 场景 B：leader 完成事件与父代理中断同时置位 -> _run_gated 只清理一次、不执行 run_child。
    leader_b, follower_b = _child(), _child()
    close_calls = []
    follower_b.close = lambda: close_calls.append("closed")
    parent_b = SimpleNamespace(_interrupt_requested=False, _active_children=[follower_b])
    gate_b = PrefixCacheGate(leader_b, 5.0)
    batch_b = MagicMock()
    batch_b.parent_agent = parent_b
    batch_b.run_child.side_effect = AssertionError("interrupted child must not start")

    leader_b._last_activity_desc = None
    gate_b._leader_done.set()
    parent_b._interrupt_requested = True
    entry = _run_gated(batch_b, gate_b, True, 1, {"goal": "g"}, follower_b)
    assert entry["status"] == "interrupted"
    assert len(close_calls) == 1
    batch_b.run_child.assert_not_called()

    # 场景 C：等待超时与中断同时发生 -> 同样返回 None 且不执行。
    leader_c, follower_c = _child(), _child()
    follower_c._interrupt_requested = True
    gate_c = PrefixCacheGate(leader_c, 0.01)
    assert gate_c.run(follower_c, lambda: "SHOULD_NOT_RUN") is None


# ── 4. 辅助模型 429 短退避、凭证轮换、长冷却、503 回退与真实异步路径 ──────────

def _make_dummy_response(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, reasoning=None, reasoning_content=None), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def test_aux_429_single_retry_before_pool_rotation_and_long_cooldown_skips_retry():
    """阻断 3 守卫：恢复 429 凭证池轮换用例（仅重发一次不叠加），并验证长冷却直接轮换不原凭证重发。"""
    from agent.auxiliary_client import call_llm

    def _run_case(headers, expected_stale_calls):
        rate_err = Exception("usage limit reached")
        rate_err.status_code = 429
        if headers is not None:
            rate_err.response = SimpleNamespace(headers=headers)

        stale_client = MagicMock()
        stale_client.base_url = "https://chatgpt.com/backend-api/codex"
        stale_client.chat.completions.create.side_effect = [rate_err, rate_err, rate_err]

        fresh_client = MagicMock()
        fresh_client.base_url = "https://chatgpt.com/backend-api/codex"
        fresh_client.chat.completions.create.return_value = _make_dummy_response("rotated-sync")

        class _Pool:
            def __init__(self):
                self.rotate_calls = []

            def has_credentials(self):
                return True

            def try_refresh_current(self):
                return None

            def mark_exhausted_and_rotate(self, **kwargs):
                self.rotate_calls.append(kwargs)
                return SimpleNamespace(id="cred-b")

        pool = _Pool()
        with (
            patch("agent.auxiliary_client._resolve_task_provider_model", return_value=("openai-codex", "gpt-5.4", None, None, None)),
            patch("agent.auxiliary_client._get_cached_client", side_effect=[(stale_client, "gpt-5.4"), (fresh_client, "gpt-5.4")]),
            patch("agent.auxiliary_client._refresh_provider_credentials", return_value=False),
            patch("agent.auxiliary_client.load_pool", return_value=pool),
            patch("agent.auxiliary_client._try_payment_fallback") as mock_fallback,
            patch("agent.auxiliary_client.time.sleep") as mock_sleep,
        ):
            resp = call_llm(
                task="compression",
                provider="openai-codex",
                model="gpt-5.4",
                messages=[{"role": "user", "content": "hi"}],
            )
        assert resp.choices[0].message.content == "rotated-sync"
        assert stale_client.chat.completions.create.call_count == expected_stale_calls
        assert fresh_client.chat.completions.create.call_count == 1
        assert len(pool.rotate_calls) == 1
        mock_fallback.assert_not_called()
        return mock_sleep

    # 短限流（1s）：主调用 + 退避后单次重发 = 2 次，绝不叠加成 3 次。
    sleep_short = _run_case({"Retry-After": "1"}, expected_stale_calls=2)
    sleep_short.assert_called_once_with(1.0)

    # 长冷却（60s）：不睡眠也不原凭证重发，主调用 1 次后直接轮换。
    sleep_long = _run_case({"Retry-After": "60"}, expected_stale_calls=1)
    sleep_long.assert_not_called()


def test_aux_429_followed_by_503_falls_back_to_configured_chain():
    """阻断 3 守卫：429 短退避重试后遇到 503 必须落入既有备选路由，不能直接抛出。"""
    from agent.auxiliary_client import call_llm

    err_429 = Exception("429 Too Many Requests")
    err_429.status_code = 429
    err_429.response = SimpleNamespace(headers={"Retry-After": "0.5"})

    err_503 = Exception("503 Service Unavailable")
    err_503.status_code = 503

    primary_client = MagicMock()
    primary_client.base_url = "https://primary.invalid/v1"
    primary_client.chat.completions.create.side_effect = [err_429, err_503]

    fb_client = MagicMock()
    fb_client.base_url = "https://fallback.invalid/v1"
    fb_client.chat.completions.create.return_value = _make_dummy_response("from-fallback")

    with (
        patch("agent.auxiliary_client._resolve_task_provider_model", return_value=("custom", "m-primary", "https://primary.invalid/v1", "k", None)),
        patch("agent.auxiliary_client._get_cached_client", return_value=(primary_client, "m-primary")),
        patch("agent.auxiliary_client.load_pool", return_value=None),
        patch("agent.auxiliary_client._try_configured_fallback_chain", return_value=(fb_client, "m-fb", "custom:fb")),
        patch("agent.auxiliary_client._call_fallback_candidate_sync", return_value=_make_dummy_response("from-fallback")) as mock_fb_call,
        patch("agent.auxiliary_client.time.sleep") as mock_sleep,
    ):
        resp = call_llm(
            task="compression",
            provider="custom",
            model="m-primary",
            messages=[{"role": "user", "content": "hi"}],
        )

    assert resp.choices[0].message.content == "from-fallback"
    assert primary_client.chat.completions.create.call_count == 2
    mock_sleep.assert_called_once_with(0.5)
    mock_fb_call.assert_called_once()


def test_async_call_llm_impl_handles_429_sleep_success_and_persistent_failure():
    """阻断 2 守卫：真实运行 _async_call_llm_impl，验证 await asyncio.sleep 无 NameError 且覆盖成功与持续失败。"""
    from agent.auxiliary_client import _async_call_llm_impl

    err_429 = Exception("429 Too Many Requests")
    err_429.status_code = 429
    err_429.response = SimpleNamespace(headers={"Retry-After": "0.01"})

    async def _run():
        # 分支 1：429 短退避后成功。
        ok_client = MagicMock()
        ok_client.base_url = "https://primary.invalid/v1"
        calls = {"n": 0}

        async def _create_ok(**_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise err_429
            return _make_dummy_response("async-recovered")

        ok_client.chat.completions.create = _create_ok

        with (
            patch("agent.auxiliary_client._resolve_task_provider_model", return_value=("custom", "m-async", "https://primary.invalid/v1", "k", None)),
            patch("agent.auxiliary_client._get_cached_client", return_value=(ok_client, "m-async")),
            patch("agent.auxiliary_client.load_pool", return_value=None),
        ):
            resp = await _async_call_llm_impl(
                task="compression",
                provider="custom",
                model="m-async",
                messages=[{"role": "user", "content": "hi"}],
            )
        assert resp.choices[0].message.content == "async-recovered"
        assert calls["n"] == 2

        # 分支 2：429 持续失败且无备选路由时正常抛出原 429（绝非 NameError）。
        fail_client = MagicMock()
        fail_client.base_url = "https://primary.invalid/v1"
        fail_calls = {"n": 0}

        async def _create_fail(**_kw):
            fail_calls["n"] += 1
            raise err_429

        fail_client.chat.completions.create = _create_fail
        with (
            patch("agent.auxiliary_client._resolve_task_provider_model", return_value=("custom", "m-async", "https://primary.invalid/v1", "k", None)),
            patch("agent.auxiliary_client._get_cached_client", return_value=(fail_client, "m-async")),
            patch("agent.auxiliary_client.load_pool", return_value=None),
            patch("agent.auxiliary_client._try_configured_fallback_chain", return_value=(None, None, None)),
            patch("agent.auxiliary_client._try_main_agent_model_fallback", return_value=(None, None, None)),
        ):
            with pytest.raises(Exception, match="429 Too Many Requests"):
                await _async_call_llm_impl(
                    task="compression",
                    provider="custom",
                    model="m-async",
                    messages=[{"role": "user", "content": "hi"}],
                )
        assert fail_calls["n"] == 2

    asyncio.run(_run())


# ── 5. 长对话压缩诚实假设分栏 + 权限感知归档门控与 0o600 独占落盘 ──────────

def test_compressor_archive_gate_blocks_restricted_sessions_and_isolates_allowed_profiles(tmp_path):
    """阻断 5 & 建议 3 守卫：受限/无 read_file 权限会话绝不写盘也不泄露绝对路径；开放会话按 A->B->A 隔离且权限 0o600。"""
    from agent.context_compressor import ContextCompressor, _PRUNED_ARCHIVE_POINTER_SEP, _is_summary_stub
    from agent.context_compressor_prompt_rules import UNVERIFIED_SECTION_HEADING
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    # 1. 默认 fail-closed：未显式授权回读的会话（含受限员工创作）不写盘也不暴露内部绝对路径。
    comp_default = ContextCompressor(model="test-model", config_context_length=128_000, quiet_mode=True)
    prompt = comp_default._build_summary_prompt("User: 检查第 3 集节奏\nAssistant: 可能是转场偏慢", 1500, None, "", True)
    assert UNVERIFIED_SECTION_HEADING in prompt and "UNVERIFIED:" in prompt

    home_restricted = tmp_path / "studio-restricted"
    home_restricted.mkdir()
    long_output = "第 1 集完整剧本大纲内容：" + ("镜头与台词细节。" * 250)

    def _sample_msgs():
        return [
            {"role": "user", "content": "读取素材"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_read_1", "type": "function", "function": {"name": "drama_material_import", "arguments": '{"path": "ep1.txt"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_read_1", "content": long_output},
            {"role": "assistant", "content": "好的"},
            {"role": "user", "content": "继续第 2 集"},
            {"role": "assistant", "content": "第 2 集完成"},
        ]

    tok_r = set_hermes_home_override(home_restricted)
    try:
        pruned_r, cnt_r = comp_default._prune_old_tool_results(_sample_msgs(), protect_tail_count=2)
    finally:
        reset_hermes_home_override(tok_r)

    assert cnt_r >= 1
    assert _PRUNED_ARCHIVE_POINTER_SEP not in pruned_r[2]["content"]
    assert str(home_restricted) not in pruned_r[2]["content"]
    assert not (home_restricted / "cache" / "pruned").exists()

    # 2. 经中间件实时校验：开放会话（模拟中间件放行 read_file）按 A -> B -> A 隔离独占创建 0o600 文件。
    comp_allowed = ContextCompressor(
        model="test-model",
        config_context_length=128_000,
        quiet_mode=True,
        can_archive_pruned_output=lambda: True,
    )
    home_a = tmp_path / "profile_a"
    home_b = tmp_path / "profile_b"
    home_a.mkdir()
    home_b.mkdir()

    def _run_prune(home):
        tok = set_hermes_home_override(home)
        try:
            return comp_allowed._prune_old_tool_results(_sample_msgs(), protect_tail_count=2)
        finally:
            reset_hermes_home_override(tok)

    pruned_a, cnt_a = _run_prune(home_a)
    pruned_b, cnt_b = _run_prune(home_b)
    pruned_a2, _ = _run_prune(home_a)

    assert cnt_a >= 1 and cnt_b >= 1
    stub_a = pruned_a[2]["content"]
    stub_b = pruned_b[2]["content"]
    assert _PRUNED_ARCHIVE_POINTER_SEP in stub_a and _PRUNED_ARCHIVE_POINTER_SEP in stub_b
    assert _is_summary_stub(stub_a) is True
    assert str(home_a) in stub_a and str(home_b) not in stub_a
    assert str(home_b) in stub_b and str(home_a) not in stub_b
    assert stub_a == pruned_a2[2]["content"]

    archive_path_a = stub_a.split(_PRUNED_ARCHIVE_POINTER_SEP, 1)[1].split(" (use read_file", 1)[0]
    assert open(archive_path_a, encoding="utf-8").read() == long_output
    assert stat.S_IMODE(os.stat(archive_path_a).st_mode) == 0o600


def test_agent_init_archive_probe_respects_llm_and_tool_middleware(tmp_path):
    """阻断 5 中间件集成守卫：直接调用 agent.agent_init._can_agent_read_pruned_archives 验证两类中间件拦截。"""
    from agent.agent_init import _can_agent_read_pruned_archives
    from agent.context_compressor import ContextCompressor
    from hermes_cli.middleware import RequestMiddlewareResult
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = tmp_path / "probe-home"
    home.mkdir()
    agent = SimpleNamespace(valid_tool_names={"read_file", "drama_material_import"}, session_id="s-1", platform="web")
    comp = ContextCompressor(
        model="m",
        config_context_length=128_000,
        quiet_mode=True,
        can_archive_pruned_output=lambda: _can_agent_read_pruned_archives(agent),
    )
    tok = set_hermes_home_override(home)
    try:
        # 情况 0：valid_tool_names 不含 read_file（模拟禁用 file 工具集的员工账号）。
        agent.valid_tool_names = {"drama_material_import"}
        assert comp._should_archive_pruned_output() is False
        agent.valid_tool_names = {"read_file", "drama_material_import"}

        # 情况 1：llm_request 中间件隐藏 read_file（模拟运营创作 tool_scope）。
        with patch(
            "hermes_cli.middleware.apply_llm_request_middleware",
            return_value=RequestMiddlewareResult(payload={"tools": []}, original_payload={}),
        ):
            assert comp._should_archive_pruned_output() is False

        # 情况 2：llm_request 保留，但 tool_execution 中间件拒绝（模拟员工 security.py）。
        with (
            patch(
                "hermes_cli.middleware.apply_llm_request_middleware",
                return_value=RequestMiddlewareResult(
                    payload={"tools": [{"type": "function", "function": {"name": "read_file"}}]},
                    original_payload={},
                ),
            ),
            patch(
                "hermes_cli.middleware.run_tool_execution_middleware",
                return_value=json.dumps({"error": "account_tool_not_allowed"}),
            ),
        ):
            assert comp._should_archive_pruned_output() is False

        # 情况 3：两道中间件均放行 -> 返回 True。
        with (
            patch(
                "hermes_cli.middleware.apply_llm_request_middleware",
                return_value=RequestMiddlewareResult(
                    payload={"tools": [{"type": "function", "function": {"name": "read_file"}}]},
                    original_payload={},
                ),
            ),
            patch(
                "hermes_cli.middleware.run_tool_execution_middleware",
                side_effect=lambda _n, _a, nxt, **_kw: nxt(_a),
            ),
        ):
            assert comp._should_archive_pruned_output() is True
    finally:
        reset_hermes_home_override(tok)


def test_pruned_archive_preserves_readonly_dir_and_rejects_symlink_escape(tmp_path):
    """第 2 轮复审阻断守卫：绝不修改既有 0500 只读目录权限，且逐级拒绝指向另一账号的符号链接。"""
    from agent.context_compressor import ContextCompressor, _PRUNED_ARCHIVE_POINTER_SEP
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    comp = ContextCompressor(
        model="test-model",
        config_context_length=128_000,
        quiet_mode=True,
        can_archive_pruned_output=lambda: True,
    )
    long_output = "第 1 集归档安全测试正文：" + ("严格隔离不跨账号写入。" * 200)

    def _msgs():
        return [
            {"role": "user", "content": "读材料"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_sec_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_sec_1", "content": long_output},
            {"role": "assistant", "content": "已读"},
            {"role": "user", "content": "继续"},
            {"role": "assistant", "content": "完成"},
        ]

    # 对照 1：甲自己的归档目录权限为 0500 -> 保持 0500，不写文件，仅保留干净摘要且无归档路径。
    home_ro = tmp_path / "acct_readonly"
    ro_pruned = home_ro / "cache" / "pruned"
    ro_pruned.mkdir(parents=True)
    os.chmod(ro_pruned, 0o500)
    try:
        tok = set_hermes_home_override(home_ro)
        try:
            pruned_ro, cnt_ro = comp._prune_old_tool_results(_msgs(), protect_tail_count=2)
        finally:
            reset_hermes_home_override(tok)
        assert cnt_ro >= 1
        assert stat.S_IMODE(os.stat(ro_pruned).st_mode) == 0o500
        assert list(ro_pruned.iterdir()) == []
        assert _PRUNED_ARCHIVE_POINTER_SEP not in pruned_ro[2]["content"]
    finally:
        os.chmod(ro_pruned, 0o700)

    # 对照 2：甲的 cache/pruned 符号链接到乙的 0500 目录 -> 乙保持 0500 且无新增文件，甲仅保留摘要。
    home_a = tmp_path / "acct_a"
    home_b = tmp_path / "acct_b"
    b_target = home_b / "cache" / "pruned"
    b_target.mkdir(parents=True)
    (home_a / "cache").mkdir(parents=True)
    os.chmod(b_target, 0o500)
    os.symlink(b_target, home_a / "cache" / "pruned")
    try:
        tok = set_hermes_home_override(home_a)
        try:
            pruned_a, cnt_a = comp._prune_old_tool_results(_msgs(), protect_tail_count=2)
        finally:
            reset_hermes_home_override(tok)
        assert cnt_a >= 1
        assert stat.S_IMODE(os.stat(b_target).st_mode) == 0o500
        assert list(b_target.iterdir()) == []
        assert _PRUNED_ARCHIVE_POINTER_SEP not in pruned_a[2]["content"]
        assert str(home_b) not in pruned_a[2]["content"]
    finally:
        os.chmod(b_target, 0o700)

