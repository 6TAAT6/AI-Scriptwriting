"""针对 2026-12-07 线上错误日志修复项及审查阻断项的防回归与真实配置路径测试。

覆盖：
1. Studio 代理返回 provider_reasoning_required / provider_reasoning_rejected 时，
   辅助请求与主对话 400/422（含 Pydantic detail[].loc）均进入既有思考参数恢复而非 format_error；
2. 辅助思考 floor 记忆按 (HERMES_HOME profile, Studio 完整 scope 路由 URL + 接入标识, model) 严格隔离（A→B→A）；
3. 员工 config.yaml 中 providers.<接入>.models.<model>.supported_efforts（如仅声明 [low]）在真实配置解析路径下
   同时约束 CodexAuxiliaryClient（Responses）与 Chat Completions 请求，将 xhigh 钳制为 low 且不误发不支持的 none；
4. _get_cached_client 缓存命中处自动排除已关闭客户端（is_closed），且瞬时重试重建保留 auto 的 task 与 Codex no_progress_timeout；
5. qwen4-max 旧 131072 / gpt-6.2-sol 旧 256000 兜底持久化缓存定向失效，同时保留明确接入 context_length 配置；
   豆包默认值范围严格限定在 doubao-seed-2；
6. 流式请求首字交付前按最终异常与外层主循环实际可重试判决定级：502/429/可恢复思考拒绝打 WARNING，
   探测揭露的 403 与主循环不重试的 409/425 打 ERROR。
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from openai import (
    BadRequestError,
    ConflictError,
    InternalServerError,
    PermissionDeniedError,
    UnprocessableEntityError,
)

import agent.auxiliary_client as aux_mod
from agent.auxiliary_reasoning_floor import (
    _FLOORED_ROUTES,
    known_reasoning_floor,
    remember_reasoning_floor,
)
from agent.error_classifier import (
    FailoverReason,
    classify_api_error,
    is_reasoning_field_rejection,
    is_reasoning_required_rejection,
)
from agent.model_metadata import (
    DEFAULT_CONTEXT_LENGTHS,
    get_cached_context_length,
    get_model_context_length,
    save_context_length,
)
from agent.title_generator import generate_title
from agent.turn_retry_state import TurnRetryState


def _studio_http_error(cls, status: int, code: str, message: str = "模型服务未接受本次思考参数。"):
    req = httpx.Request("POST", "http://127.0.0.1:34373/scope/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/v1/chat/completions")
    body = {"error": {"type": "studio_inference_error", "code": code, "message": message, "request_id": "req-1"}}
    resp = httpx.Response(status, json=body, request=req)
    return cls(f"Error code: {status} - {body}", response=resp, body=body)


def _pydantic_422_error(detail_list: list[dict], text_only_str: bool = False):
    req = httpx.Request("POST", "http://127.0.0.1:34373/v1/chat/completions")
    body = {"detail": detail_list}
    resp = httpx.Response(422, json=body, request=req)
    msg = "Unprocessable Entity" if text_only_str else f"Error code: 422 - {body}"
    return UnprocessableEntityError(msg, response=resp, body=body)


def test_studio_reasoning_error_codes_trigger_floor_then_strip(monkeypatch):
    """验证 Studio 掩码后的思考参数 400 能触发先抬升 low（并缓存记忆）、再按需剥离的两级恢复阶梯。"""
    assert is_reasoning_required_rejection("Error code: 400 - {'error': {'code': 'provider_reasoning_required'}}")
    assert is_reasoning_field_rejection("Error code: 400 - {'error': {'code': 'provider_reasoning_rejected'}}")

    _FLOORED_ROUTES.clear()
    seen_calls: list[dict] = []

    class FakeCompletions:
        def __init__(self, mode: str):
            self.mode = mode

        def create(self, **kwargs):
            seen_calls.append(dict(kwargs))
            eff = kwargs.get("reasoning_effort")
            eb_reasoning = (kwargs.get("extra_body") or {}).get("reasoning")
            has_disabled = eff == "none" or (isinstance(eb_reasoning, dict) and eb_reasoning.get("enabled") is False)
            has_any_reasoning = eff is not None or eb_reasoning is not None
            if self.mode == "require_low" and has_disabled:
                raise _studio_http_error(BadRequestError, 400, "provider_reasoning_required", "模型服务要求开启思考模式。")
            if self.mode == "reject_all_reasoning" and has_disabled:
                raise _studio_http_error(BadRequestError, 400, "provider_reasoning_required", "模型服务要求开启思考模式。")
            if self.mode == "reject_all_reasoning" and has_any_reasoning:
                raise _studio_http_error(BadRequestError, 400, "provider_reasoning_rejected")
            msg = SimpleNamespace(role="assistant", content='{"title": "修仙带货系统设定"}', tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(index=0, message=msg, finish_reason="stop")], usage=None)

    base_url = "http://127.0.0.1:34373/scope/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/v1"
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions("require_low")),
        base_url=base_url,
        api_key="tok",
    )

    monkeypatch.setattr(aux_mod, "_auto_title_check", True, raising=False)
    monkeypatch.setattr("agent.title_generator._auto_title_enabled", lambda: True)
    monkeypatch.setattr("agent.title_generator._title_language", lambda: "简体中文")
    monkeypatch.setattr(
        aux_mod,
        "_resolve_task_provider_model",
        lambda task, p, m, b, k: ("custom", "gemini-3.8-flash", base_url, "tok", "chat_completions"),
    )
    monkeypatch.setattr(
        aux_mod,
        "_resolve_call_client",
        lambda *a, **kw: (fake_client, "gemini-3.8-flash", "custom", "custom"),
    )

    title1 = generate_title("我想写一本现代头部带货主播穿越到修仙界靠拼多多系统卖仙丹的双男主长篇小说")
    assert title1 == "修仙带货系统设定"
    assert len(seen_calls) == 2
    assert seen_calls[0].get("reasoning_effort") == "none"
    assert seen_calls[1].get("reasoning_effort") == "low"

    seen_calls.clear()
    title2 = generate_title("继续讨论第二卷宗门拍卖会的冲突大纲")
    assert title2 == "修仙带货系统设定"
    assert len(seen_calls) == 1
    assert seen_calls[0].get("reasoning_effort") == "low"

    _FLOORED_ROUTES.clear()
    seen_calls.clear()
    fake_client.chat.completions = FakeCompletions("reject_all_reasoning")
    title3 = generate_title("帮我整理一份现代悬疑短剧的人物小传")
    assert title3 == "修仙带货系统设定"
    assert len(seen_calls) == 3
    assert "reasoning_effort" not in seen_calls[2]
    assert "reasoning" not in (seen_calls[2].get("extra_body") or {})


def test_main_loop_400_and_422_reasoning_errors_enter_reasoning_recovery():
    """验证主对话分类器在 400 与 422 两条状态路径均将思考参数拒绝归为 reasoning_mandatory 并正确传递给 turn_recovery。"""
    from agent.turn_recovery import recover_after_classification

    err_400_req = _studio_http_error(BadRequestError, 400, "provider_reasoning_required", "模型服务要求开启思考模式。")
    # 即使 str(exc) 不含错误码，仅靠结构化 body.error.code 也必须进入 reasoning_mandatory 且标记 floor
    req = httpx.Request("POST", "http://127.0.0.1:34373/v1/chat/completions")
    bare_body_req = {"error": {"type": "studio_inference_error", "code": "provider_reasoning_required", "message": "模型服务要求开启思考模式。"}}
    err_400_bare_str = BadRequestError("模型服务要求开启思考模式。", response=httpx.Response(400, json=bare_body_req, request=req), body=bare_body_req)
    err_422_req = _studio_http_error(UnprocessableEntityError, 422, "provider_reasoning_required", "模型服务要求开启思考模式。")
    err_422_rej = _studio_http_error(UnprocessableEntityError, 422, "provider_reasoning_rejected", "模型服务未接受本次思考参数。")
    err_422_pydantic_extra = _pydantic_422_error(
        [{"loc": ["body", "reasoning_effort"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}],
        text_only_str=True,
    )
    err_422_pydantic_literal = _pydantic_422_error(
        [{"loc": ["body", "reasoning", "effort"], "msg": "Input should be 'low', 'medium' or 'high'", "type": "literal_error", "input": "none"}],
        text_only_str=True,
    )

    for err, expect_floor in (
        (err_400_req, True),
        (err_400_bare_str, True),
        (err_422_req, True),
        (err_422_rej, False),
        (err_422_pydantic_extra, False),
        (err_422_pydantic_literal, True),
    ):
        classified = classify_api_error(err, provider="custom", model="gemini-3.8-flash")
        assert classified.reason == FailoverReason.reasoning_mandatory
        assert classified.retryable is True

        fake_agent = SimpleNamespace(
            model="gemini-3.8-flash",
            provider="custom",
            log_prefix="",
            _wire_reasoning_config={"enabled": False},
            _reasoning_disable_rejected=False,
            _reasoning_floor_required=False,
            _reasoning_effort_rejected=False,
            _recover_with_credential_pool=lambda **kw: (False, False),
            _vprint=lambda *a, **kw: None,
            _buffer_vprint=lambda *a, **kw: None,
        )
        retry_state = TurnRetryState()
        msgs = [{"role": "user", "content": "你好"}]
        recovered, _ = recover_after_classification(
            fake_agent,
            api_error=err,
            classified=classified,
            _retry=retry_state,
            status_code=classified.status_code,
            error_context=classified.error_context,
            messages=msgs,
            api_messages=msgs,
        )
        assert recovered is True
        assert fake_agent._reasoning_disable_rejected is True
        assert fake_agent._reasoning_floor_required is expect_floor


def test_reasoning_floor_isolated_by_profile_home_and_full_studio_route(tmp_path, monkeypatch):
    """验证思考 floor 记忆同时受 HERMES_HOME（A→B→A）与 Studio 完整 scope 路由 URL + 接入标识约束。"""
    _FLOORED_ROUTES.clear()
    home_a = tmp_path / "profile_a"
    home_b = tmp_path / "profile_b"
    home_a.mkdir()
    home_b.mkdir()

    route_a = "http://127.0.0.1:34373/api/studio/inference/scope/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/v1"
    route_b = "http://127.0.0.1:34373/api/studio/inference/scope/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/v1"
    disabled = {"enabled": False}

    # 1. Profile A 在 route_a（接入 A）上学习到 gemini-3.8-flash 不能关闭思考
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    remember_reasoning_floor(
        "jubao-models",
        route_a,
        {"model": "gemini-3.8-flash", "reasoning_effort": "none"},
        RuntimeError("provider_reasoning_required"),
    )
    assert known_reasoning_floor(disabled, "jubao-models", route_a, "gemini-3.8-flash") == {
        "enabled": True,
        "effort": "low",
    }

    # 2. 同进程、同 Profile A、同主机端口 127.0.0.1:34373、同模型，但走另一 Studio 接入 route_b：绝不串用 floor
    assert known_reasoning_floor(disabled, "studio-model-second", route_b, "gemini-3.8-flash") == disabled
    assert known_reasoning_floor(disabled, "jubao-models", route_b, "gemini-3.8-flash") == disabled

    # 3. 切换到 Profile B（HERMES_HOME=home_b），即便 URL、provider、model 完全一致，也不得读取 Profile A 的记忆
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert known_reasoning_floor(disabled, "jubao-models", route_a, "gemini-3.8-flash") == disabled

    # 4. 切回 Profile A（A→B→A），Profile A 在 route_a 上的记忆依然有效
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    assert known_reasoning_floor(disabled, "jubao-models", route_a, "gemini-3.8-flash") == {
        "enabled": True,
        "effort": "low",
    }

    # 5. 日志脱敏守卫：包含合成 userinfo、路径 scope 与查询令牌的 URL 经标准 RedactingFormatter 后仅输出接入名与安全主机端口
    from agent.redact import RedactingFormatter

    url_with_secrets = "https://synth_user:synth_secret_pw@relay.example.com:8443/scope/private_scope_id/v1?api_key=query_tok_999"
    remember_reasoning_floor(
        "jubao-models",
        url_with_secrets,
        {"model": "gemini-3.8-flash", "reasoning_effort": "none"},
        RuntimeError("provider_reasoning_required"),
    )
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _ListHandler(level=logging.INFO)
    rf_logger = logging.getLogger("agent.auxiliary_reasoning_floor")
    prev_level = rf_logger.level
    rf_logger.addHandler(handler)
    rf_logger.setLevel(logging.INFO)
    try:
        known_reasoning_floor(disabled, "jubao-models", url_with_secrets, "gemini-3.8-flash", task="title_generation")
    finally:
        rf_logger.removeHandler(handler)
        rf_logger.setLevel(prev_level)
    assert records
    formatted = RedactingFormatter("%(message)s").format(records[-1])
    assert "jubao-models@relay.example.com:8443" in formatted
    for forbidden in ("synth_user", "synth_secret_pw", "private_scope_id", "query_tok_999"):
        assert forbidden not in formatted
    _FLOORED_ROUTES.clear()


def test_real_config_provider_models_supported_efforts_clamps_xhigh_to_low(tmp_path, monkeypatch):
    """在真实 HERMES_HOME/config.yaml 解析路径下，员工接入仅声明 supported_efforts: [low] 时请求 xhigh 必须发 low。"""
    home = tmp_path / "employee_home"
    home.mkdir()
    responses_url = "http://127.0.0.1:34373/api/studio/inference/scope/11111111111111111111111111111111/v1"
    chat_url = "http://127.0.0.1:34373/api/studio/inference/scope/22222222222222222222222222222222/v1"
    token_env = "JUBAO_STUDIO_INFERENCE_TOKEN_TEST"

    config_data = {
        "model": {
            "provider": "jubao-models",
            "default": "gpt-6.2-sol",
            "base_url": responses_url,
            "api_mode": "responses",
        },
        "providers": {
            "jubao-models": {
                "base_url": responses_url,
                "key_env": token_env,
                "transport": "responses",
                "models": {
                    "gpt-6.2-sol": {
                        "context_length": 1050000,
                        "supported_efforts": ["low"],
                        "default_reasoning_effort": "low",
                    },
                },
                "discover_models": False,
            },
            "studio-chat-lane": {
                "name": "备用聊天接入",
                "base_url": chat_url,
                "key_env": token_env,
                "transport": "chat_completions",
                "models": {
                    "gpt-6.2-sol": {
                        "supported_efforts": ["low"],
                    },
                },
                "discover_models": False,
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv(token_env, "test-studio-token")

    with aux_mod._client_cache_lock:
        aux_mod._client_cache.clear()

    # 1. 真实 resolve_provider_client 解析命名接入 -> CodexAuxiliaryClient（同步与异步）
    sync_client, resolved_model = aux_mod.resolve_provider_client("jubao-models", "gpt-6.2-sol", async_mode=False)
    assert isinstance(sync_client, aux_mod.CodexAuxiliaryClient)
    assert resolved_model == "gpt-6.2-sol"
    assert getattr(sync_client, "_hermes_aux_effective_provider", "") == "jubao-models"
    assert getattr(sync_client._real_client, "_hermes_aux_effective_provider", "") == "jubao-models"

    async_client, _ = aux_mod.resolve_provider_client("jubao-models", "gpt-6.2-sol", async_mode=True)
    assert isinstance(async_client, aux_mod.AsyncCodexAuxiliaryClient)
    assert getattr(async_client, "_hermes_aux_effective_provider", "") == "jubao-models"

    # 通过真实 _build_call_kwargs + _CodexCompletionsAdapter._build_responses_kwargs 检验 xhigh -> low
    call_kwargs = aux_mod._build_call_kwargs(
        "jubao-models",
        "gpt-6.2-sol",
        [{"role": "user", "content": "测试思考档位钳制"}],
        reasoning_config={"enabled": True, "effort": "xhigh"},
        base_url=responses_url,
    )
    adapter = sync_client.chat.completions
    resp_kwargs, _, _ = adapter._build_responses_kwargs(call_kwargs)
    assert resp_kwargs["reasoning"] == {"effort": "low", "summary": "auto"}

    # 当请求关闭思考（enabled=False）且声明列表 [low] 不含 none 时，不得发出必被拒绝的 none
    disabled_call_kwargs = aux_mod._build_call_kwargs(
        "jubao-models",
        "gpt-6.2-sol",
        [{"role": "user", "content": "生成标题"}],
        reasoning_config={"enabled": False},
        base_url=responses_url,
        task="title_generation",
    )
    resp_disabled, _, _ = adapter._build_responses_kwargs(disabled_call_kwargs)
    assert "reasoning" not in resp_disabled

    # 2. Chat Completions 接入同样读取 supported_efforts: [low]，将 xhigh 钳制为 low，关闭时不发 none
    chat_kwargs = aux_mod._build_call_kwargs(
        "studio-chat-lane",
        "gpt-6.2-sol",
        [{"role": "user", "content": "测试聊天通道档位"}],
        reasoning_config={"enabled": True, "effort": "xhigh"},
        base_url=chat_url,
    )
    assert chat_kwargs.get("reasoning_effort") == "low"

    chat_disabled = aux_mod._build_call_kwargs(
        "studio-chat-lane",
        "gpt-6.2-sol",
        [{"role": "user", "content": "测试聊天通道关闭思考"}],
        reasoning_config={"enabled": False},
        base_url=chat_url,
    )
    assert "reasoning_effort" not in chat_disabled


def test_closed_cached_client_evicted_on_lookup_and_retry_preserves_task_and_no_progress_timeout(tmp_path, monkeypatch):
    """验证缓存命中自动剔除底层 is_closed 的死实例，且 auto 重建保留首发 task 与 Codex no_progress_timeout。"""
    home = tmp_path / "retry_home"
    home.mkdir()
    scope_url = "http://127.0.0.1:34373/api/studio/inference/scope/33333333333333333333333333333333/v1"
    token_env = "JUBAO_STUDIO_RETRY_TOKEN"
    config_data = {
        "model": {
            "provider": "jubao-models",
            "default": "gpt-6.2-sol",
            "base_url": scope_url,
            "api_mode": "responses",
        },
        "providers": {
            "jubao-models": {
                "base_url": scope_url,
                "key_env": token_env,
                "transport": "responses",
                "models": ["gpt-6.2-sol"],
                "discover_models": False,
            },
        },
        "auxiliary": {
            "compression": {
                "provider": "auto",
                "model": "gpt-6.2-sol",
                "timeout": 600,
                "no_progress_timeout": 180,
                "transient_retries": 1,
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv(token_env, "retry-token")
    monkeypatch.setattr(aux_mod.time, "sleep", lambda _s: None)

    with aux_mod._client_cache_lock:
        aux_mod._client_cache.clear()

    # 1. 先通过 _get_cached_client 缓存一个真实 CodexAuxiliaryClient，直接 close 底层 HTTP 连接（不手工驱逐）
    first_cached, _ = aux_mod._get_cached_client(
        "jubao-models", "gpt-6.2-sol", async_mode=False, base_url=scope_url,
        api_mode="codex_responses", task="compression",
    )
    assert isinstance(first_cached, aux_mod.CodexAuxiliaryClient)
    first_cached.close()
    assert aux_mod._is_client_transport_poisoned(first_cached) is True

    # 再次调用 _get_cached_client 时，6093 行命中处必须识别并剔除死实例，返回全新健康客户端
    second_cached, _ = aux_mod._get_cached_client(
        "jubao-models", "gpt-6.2-sol", async_mode=False, base_url=scope_url,
        api_mode="codex_responses", task="compression",
    )
    assert second_cached is not first_cached
    assert aux_mod._is_client_transport_poisoned(second_cached) is False

    # 2. 验证 provider="auto" + task="compression" 超时关闭旧 client 后的瞬时重试：保留 task 与 no_progress_timeout=180
    seen_tasks: list[str | None] = []
    seen_kwargs: list[dict] = []
    attempt_counter = {"n": 0}

    orig_resolve = aux_mod.resolve_provider_client

    def spy_resolve(prov, mod=None, async_mode=False, **kw):
        seen_tasks.append(kw.get("task"))
        client_obj, resolved_mod = orig_resolve(
            "jubao-models" if prov == "auto" else prov,
            mod or "gpt-6.2-sol",
            async_mode,
            explicit_base_url=scope_url,
            api_mode="codex_responses",
            task=kw.get("task"),
        )

        def fake_create(**ckw):
            seen_kwargs.append(dict(ckw))
            attempt_counter["n"] += 1
            if attempt_counter["n"] == 1:
                getattr(client_obj, "_real_client", client_obj).close()
                raise TimeoutError(
                    "Codex auxiliary Responses stream produced no output within 180.0s (no-progress timeout, 180.0s elapsed)"
                )
            msg = SimpleNamespace(role="assistant", content="压缩摘要完成", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(index=0, message=msg, finish_reason="stop")], usage=None)

        if async_mode:
            async def fake_acreate(**ackw):
                return fake_create(**ackw)
            client_obj.chat.completions.create = fake_acreate
        else:
            client_obj.chat.completions.create = fake_create
        return client_obj, resolved_mod

    with aux_mod._client_cache_lock:
        aux_mod._client_cache.clear()
    monkeypatch.setattr(aux_mod, "resolve_provider_client", spy_resolve)

    res = aux_mod.call_llm(
        task="compression",
        provider="auto",
        messages=[{"role": "user", "content": "请压缩上文对话"}],
    )
    assert res.choices[0].message.content == "压缩摘要完成"
    assert len(seen_kwargs) == 2
    assert seen_kwargs[0].get("no_progress_timeout") == 180.0
    assert seen_kwargs[1].get("no_progress_timeout") == 180.0
    assert seen_tasks == ["compression", "compression"]

    # 异步路径同样验证
    with aux_mod._client_cache_lock:
        aux_mod._client_cache.clear()
    seen_tasks.clear()
    seen_kwargs.clear()
    attempt_counter["n"] = 0

    res_async = asyncio.run(
        aux_mod.async_call_llm(
            task="compression",
            provider="auto",
            messages=[{"role": "user", "content": "请异步压缩上文对话"}],
        )
    )
    assert res_async.choices[0].message.content == "压缩摘要完成"
    assert len(seen_kwargs) == 2
    assert seen_kwargs[0].get("no_progress_timeout") == 180.0
    assert seen_kwargs[1].get("no_progress_timeout") == 180.0
    assert seen_tasks == ["compression", "compression"]

    # 3. 真实 auto 解析链探针：首发因主接入不可用落到备用接入 backup-lane，死连接重建必须固定在 backup-lane，不得在瞬时重试里切回主接入
    backup_url = "http://127.0.0.1:34373/api/studio/inference/scope/44444444444444444444444444444444/v1"
    auto_cfg = {
        "model": {
            "provider": "primary-lane",
            "default": "gpt-6.2-sol",
            "base_url": scope_url,
            "api_mode": "responses",
        },
        "providers": {
            "primary-lane": {
                "base_url": scope_url,
                "key_env": token_env,
                "transport": "responses",
                "models": ["gpt-6.2-sol"],
                "discover_models": False,
            },
            "backup-lane": {
                "base_url": backup_url,
                "key_env": token_env,
                "transport": "responses",
                "models": ["gpt-6.2-sol"],
                "discover_models": False,
            },
        },
        "auxiliary": {
            "compression": {
                "provider": "auto",
                "timeout": 600,
                "no_progress_timeout": 180,
                "transient_retries": 1,
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(auto_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    with aux_mod._client_cache_lock:
        aux_mod._client_cache.clear()

    resolved_providers_seen: list[str] = []
    backup_attempts = {"n": 0}

    def auto_route_chooses_backup(main_runtime=None, task=None):
        # 首发 auto 选定 backup-lane；若重建错误重走 auto 且此时主接入恢复，就会误切回 primary-lane
        if backup_attempts["n"] == 0:
            c, m = orig_resolve("backup-lane", "gpt-6.2-sol", False, explicit_base_url=backup_url, api_mode="codex_responses", task=task)
            return c, m, "backup-lane"
        c, m = orig_resolve("primary-lane", "gpt-6.2-sol", False, explicit_base_url=scope_url, api_mode="codex_responses", task=task)
        return c, m, "primary-lane"

    def resolve_concrete(prov, mod=None, async_mode=False, **kw):
        resolved_providers_seen.append(prov)
        c_obj, r_mod = orig_resolve(prov, mod, async_mode, **kw)

        def run_backup(**ckw):
            assert str(getattr(c_obj, "base_url", "")).rstrip("/") == backup_url
            backup_attempts["n"] += 1
            if backup_attempts["n"] == 1:
                getattr(c_obj, "_real_client", c_obj).close()
                raise TimeoutError(
                    "Codex auxiliary Responses stream produced no output within 180.0s (no-progress timeout, 180.0s elapsed)"
                )
            msg = SimpleNamespace(role="assistant", content="备用接入重试恢复", tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(index=0, message=msg, finish_reason="stop")], usage=None)

        c_obj.chat.completions.create = run_backup
        return c_obj, r_mod

    monkeypatch.setattr(aux_mod, "_resolve_auto_route", auto_route_chooses_backup)
    monkeypatch.setattr(aux_mod, "resolve_provider_client", resolve_concrete)
    res_backup = aux_mod.call_llm(
        task="compression",
        provider="auto",
        messages=[{"role": "user", "content": "测试首发备用接入同路重建"}],
    )
    assert res_backup.choices[0].message.content == "备用接入重试恢复"
    assert resolved_providers_seen == ["auto", "backup-lane"]


def test_stale_qwen4_max_cache_invalidated_while_explicit_provider_config_preserved(tmp_path, monkeypatch):
    """验证旧 qwen4-max 131072 / gpt-6.2-sol 256000 持久化兜底缓存自动失效，而明确接入配置保留，豆包仅限 doubao-seed-2。"""
    home = tmp_path / "ctx_home"
    home.mkdir()
    scope_default = "http://127.0.0.1:34373/api/studio/inference/scope/dddddddddddddddddddddddddddddddd/v1"
    scope_pinned = "http://127.0.0.1:34373/api/studio/inference/scope/eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee/v1"
    config_data = {
        "providers": {
            "pinned-lane": {
                "base_url": scope_pinned,
                "key_env": "JUBAO_STUDIO_CTX_TOKEN",
                "transport": "chat_completions",
                "models": {
                    "qwen4-max": {"context_length": 131072},
                },
                "discover_models": False,
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(config_data, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    # 1. 模拟升级前遗留的 endpoint_model_metadata.json 旧兜底缓存（qwen4-max=131072, gpt-6.2-sol=256000, grok-4.7=256000）
    save_context_length("qwen4-max", scope_default, 131072)
    save_context_length("gpt-6.2-sol", scope_default, 256000)
    save_context_length("grok-4.7", scope_default, 256000)
    assert get_cached_context_length("qwen4-max", scope_default) == 131072

    # 解析时必须定向失效旧兜底缓存并采用新表值（避免被本地 34373 未启动端口探测干扰，直接验证完整本地链路）
    assert get_model_context_length("qwen4-max", base_url=scope_default) == 262_144
    assert get_cached_context_length("qwen4-max", scope_default) is None
    assert get_model_context_length("gpt-6.2-sol", base_url=scope_default) == 1_050_000
    assert get_cached_context_length("gpt-6.2-sol", scope_default) is None
    assert get_model_context_length("gpt-6.2-astra", base_url=scope_default) == 1_050_000
    assert get_model_context_length("grok-4.7", base_url=scope_default) == 500_000
    assert get_cached_context_length("grok-4.7", scope_default) is None

    # 2. 若员工接入配置显式指定了 providers.pinned-lane.models.qwen4-max.context_length=131072，必须优先保留（无论按 base_url 还是按 provider）
    assert get_model_context_length("qwen4-max", base_url=scope_pinned, provider="pinned-lane") == 131_072
    assert get_model_context_length("qwen4-max", provider="pinned-lane") == 131_072

    # 3. A/B 两个命名接入共享同一 URL 时：明确选 B 绝不借用 A 的 supported_efforts，且 B 接入级显式 context_length=131072 不被 A 的 500000 覆盖
    from hermes_cli.config import get_custom_provider_context_length, get_custom_provider_supported_efforts

    shared_url = "http://127.0.0.1:34373/api/studio/inference/scope/abababababababababababababababab/v1"
    shared_cfg = {
        "providers": {
            "lane-a": {
                "base_url": shared_url,
                "key_env": "JUBAO_STUDIO_CTX_TOKEN",
                "transport": "responses",
                "models": {
                    "qwen4-max": {
                        "context_length": 500_000,
                        "supported_efforts": ["high"],
                    },
                },
                "discover_models": False,
            },
            "lane-b": {
                "base_url": shared_url,
                "key_env": "JUBAO_STUDIO_CTX_TOKEN",
                "transport": "responses",
                "context_length": 131_072,
                "models": ["qwen4-max"],
                "discover_models": False,
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(shared_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    assert get_custom_provider_supported_efforts("qwen4-max", base_url=shared_url, provider="lane-b") is None
    assert get_custom_provider_supported_efforts("custom:qwen4-max", base_url=shared_url, provider="custom:lane-b") is None
    assert get_custom_provider_context_length("qwen4-max", base_url=shared_url, provider="lane-b") == 131_072
    assert get_model_context_length("qwen4-max", base_url=shared_url, provider="lane-b") == 131_072

    # 4. 豆包静态默认值范围仅限本批指定的 doubao-seed-2，不包含宽泛的 doubao-seed
    assert "doubao-seed-2" in DEFAULT_CONTEXT_LENGTHS
    assert "doubao-seed" not in DEFAULT_CONTEXT_LENGTHS
    assert get_model_context_length("doubao-seed-2-1-pro-260915", base_url=scope_default) == 256_000


def test_pre_delivery_log_levels_match_final_error_and_outer_loop_retryability(caplog):
    """验证首字前异常按最终异常（含 5xx 非流式探测揭露出的 4xx）与外层主循环实际可重试判决定级。"""
    from agent.chat_completion_helpers import _StreamingCall

    def make_call():
        fake_agent = MagicMock()
        fake_agent._interrupt_requested = False
        fake_agent.api_mode = "chat_completions"
        fake_agent.base_url = "http://127.0.0.1:34373/scope/ffffffffffffffffffffffffffffffff/v1"
        fake_agent.provider = "custom"
        fake_agent.model = "gemini-3.8-flash"
        fake_agent._stream_5xx_probe_ts = 1e18
        fake_agent._is_provider_stream_parse_error.return_value = False
        c = _StreamingCall(fake_agent, {"model": "gemini-3.8-flash", "messages": []}, None)
        c._maybe_disable_streaming = lambda _e: None
        return c

    # 1. 瞬时 502（外层会重试） -> WARNING
    call_502 = make_call()
    call_502._unmask_server_error_with_nonstreaming = lambda _e: False
    err_502 = _studio_http_error(InternalServerError, 502, "provider_unavailable", "服务暂不可用")
    with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
        caplog.clear()
        assert call_502._handle_stream_error(err_502, attempt=0, max_retries=2) is False
        levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
        assert levels == [logging.WARNING]

    # 2. 直接 403 与主循环判定不可重试的 409 / 425 -> 均必须记录为 ERROR（不得把 409/425 误标为会重试）
    err_403 = _studio_http_error(PermissionDeniedError, 403, "request_forbidden", "无权限")
    err_409 = _studio_http_error(ConflictError, 409, "request_conflict", "接入状态已变化")
    req = httpx.Request("POST", "http://127.0.0.1:34373/v1/chat/completions")
    body_425 = {"error": {"code": "too_early", "message": "Too Early"}}
    err_425 = ConflictError("Error code: 425 - Too Early", response=httpx.Response(425, json=body_425, request=req), body=body_425)

    for non_retryable_err in (err_403, err_409, err_425):
        c_nr = make_call()
        c_nr._unmask_server_error_with_nonstreaming = lambda _e: False
        with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
            caplog.clear()
            assert c_nr._handle_stream_error(non_retryable_err, attempt=0, max_retries=2) is False
            levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
            assert levels == [logging.ERROR]

    # 3. 500 触发 _unmask_server_error_with_nonstreaming 探测揭露出 403 时，按最终 403 定级为 ERROR（绝不降为 WARNING）
    call_probe_403 = make_call()
    err_500 = _studio_http_error(InternalServerError, 500, "provider_unavailable", "opaque 500")

    def fake_unmask_403(_e):
        call_probe_403.result["error"] = err_403
        return True

    call_probe_403._unmask_server_error_with_nonstreaming = fake_unmask_403
    with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
        caplog.clear()
        assert call_probe_403._handle_stream_error(err_500, attempt=0, max_retries=2) is False
        assert call_probe_403.result["error"] is err_403
        levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
        assert levels == [logging.ERROR]

    # 4. 500 触发探测揭露出外层可单次恢复的 400 provider_reasoning_required 时，定级为 WARNING
    call_probe_rec = make_call()
    err_400_rec = _studio_http_error(BadRequestError, 400, "provider_reasoning_required", "模型服务要求开启思考模式。")

    def fake_unmask_rec(_e):
        call_probe_rec.result["error"] = err_400_rec
        return True

    call_probe_rec._unmask_server_error_with_nonstreaming = fake_unmask_rec
    with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
        caplog.clear()
        assert call_probe_rec._handle_stream_error(err_500, attempt=0, max_retries=2) is False
        assert call_probe_rec.result["error"] is err_400_rec
        levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
        assert levels == [logging.WARNING]

    # 5. 外层已用完一次思考恢复（reasoning_mandatory_retry_attempted=True）且无备用接入时，再次报相同错误必须按 ERROR 定级
    call_spent = make_call()
    call_spent._unmask_server_error_with_nonstreaming = lambda _e: False
    spent_retry = TurnRetryState(reasoning_mandatory_retry_attempted=True)
    call_spent.agent._active_turn_retry_ctx = {"retry": spent_retry, "retry_count": 0, "max_retries": 3}
    call_spent.agent._has_pending_fallback.return_value = False
    with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
        caplog.clear()
        assert call_spent._handle_stream_error(err_400_rec, attempt=0, max_retries=2) is False
        levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
        assert levels == [logging.ERROR]

    # 6. 外层瞬时重试预算已耗尽（retry_count + 1 >= max_retries）且无备用接入时，最后一次 502 也必须定级为 ERROR
    call_exhausted = make_call()
    call_exhausted._unmask_server_error_with_nonstreaming = lambda _e: False
    call_exhausted.agent._active_turn_retry_ctx = {"retry": TurnRetryState(), "retry_count": 2, "max_retries": 3}
    call_exhausted.agent._has_pending_fallback.return_value = False
    with caplog.at_level(logging.WARNING, logger="agent.chat_completion_helpers"):
        caplog.clear()
        assert call_exhausted._handle_stream_error(err_502, attempt=0, max_retries=2) is False
        levels = [rec.levelno for rec in caplog.records if "Streaming failed before delivery" in rec.getMessage()]
        assert levels == [logging.ERROR]
