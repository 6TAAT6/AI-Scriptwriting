"""针对 2026-12-09 最近 3 天线上日志报错、警告与侧边栏自动起名优化的防回归与端到端测试。

覆盖：
1. 看图能力探测 aux_probe_mode 下 _AuxProbeClientStub 不再被 _stamp_aux_effective_provider /
   _effective_provider_for_client 触发 RuntimeError，且真实客户端属性访问仍严格报错；
2. 受控托管代理 /scope/<32位令牌>/v1 端点判定严格限定本机回环 HTTP（不误伤远端或普通本地 /scope/ 服务），
   缺密钥与 no-key-required 占位符均发 0 次 /models 请求（在被测函数外断言传输调用计数），有真实令牌仍可正常探测；
3. 侧边栏自动起名与首轮完成完整链路（session.create 无 title → prompt.submit → _invoke_agent 传原始 title_user_message
   → message.complete / _after_complete_turn → session.list/重开）：覆盖自动标题早到/晚到、中文纯问候“你好→友好问候→次轮实质升级”、
   纯附件开场留空待次轮起名、手动改名 user 权威保留、真实宿主胶囊剥离与用户正文引用标记完整保留、中文独立提示词模板；
4. profiles.py 为标题生成与插件后台任务生成 auto + 跨接入优先的多路健康备用链（含 _config、_sync_compression、
   _align_operator_config 保留独立开关并同步后台任务），已停用/已移除/模型已撤下接入绝不重入（含 review-policy.json），
   双账号隔离与真实 HTTP 跨接入多跳降级验证；
5. memory 工具仅启用 user 画像时省略/None/空串/纯空白 target 与批量 operations 均统一落 user 且外部镜像收到 user
   （显式传已禁用 memory 被拒且 0 次镜像），clarify 兼容 {label, prompt}，压缩恢复防误猜 around_message_id。
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent.auxiliary_client as aux_mod
import agent.model_metadata as mm
from agent.aux_accounting import record_aux_usage, reset_accounting_context, set_accounting_context
from agent.context_compressor import _build_recovery_footer
from agent.inline_tool_executors import InlineToolContext, _memory as inline_memory_exec
from agent.memory_manager import MemoryManager
from agent.title_generator import (
    _ZH_PROMPT_VAGUE_EXAMPLE,
    _is_provisional_greeting_title,
    build_title_input,
    derive_title,
    generate_title,
    is_titleable_user_message,
    maybe_auto_title,
    title_upgrade_must_wait_for_turn,
    wait_for_title_upgrades,
)
from agent.usage_pricing import CanonicalUsage, estimate_usage_cost
from hermes_state import SessionDB
from tools.clarify_tool import _normalize_questions
from tools.memory_tool import memory_tool
from tools.memory_tool_store import MemoryStore

_PROFILES_PATH = Path(__file__).resolve().parents[2] / "apps" / "drama-studio" / "server" / "profiles.py"
_PROFILES_SPEC = importlib.util.spec_from_file_location("dec09_profiles", _PROFILES_PATH)
profiles = importlib.util.module_from_spec(_PROFILES_SPEC)
_PROFILES_SPEC.loader.exec_module(profiles)


# ---------------------------------------------------------------------------
# 1. 看图能力探测 _AuxProbeClientStub 崩溃防回归
# ---------------------------------------------------------------------------

def test_aux_probe_stub_safe_in_provider_stamp_and_vision_check(tmp_path, monkeypatch):
    """aux_probe_mode 下命名自定义接入与看图探测不得因 _stamp_aux_effective_provider 抛 RuntimeError。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("STUDIO_INFERENCE_TOKEN", "fixture-probe-token-1234567890")
    (home / "config.yaml").write_text(
        "model:\n"
        "  provider: studio-inference\n"
        "  default: gemini-3.8-flash\n"
        "  base_url: http://127.0.0.1:38059/scope/" + "a" * 32 + "/v1\n"
        "providers:\n"
        "  studio-inference:\n"
        "    base_url: http://127.0.0.1:38059/scope/" + "a" * 32 + "/v1\n"
        "    key_env: STUDIO_INFERENCE_TOKEN\n"
        "    transport: chat_completions\n"
        "    models:\n"
        "      - gemini-3.8-flash\n",
        encoding="utf-8",
    )
    stub = aux_mod._AuxProbeClientStub(api_key="tok", base_url="http://127.0.0.1:38059/scope/" + "a" * 32 + "/v1")
    aux_mod._stamp_aux_effective_provider(stub, "studio-inference")
    assert aux_mod._effective_provider_for_client(stub, "fallback-prov") == "fallback-prov"
    with pytest.raises(RuntimeError, match="_AuxProbeClientStub used as a real client"):
        _ = stub.chat

    with aux_mod.aux_probe_mode():
        prov, client, model = aux_mod.resolve_vision_provider_client(provider="auto")
        assert prov and model == "gemini-3.8-flash"
        assert isinstance(client, aux_mod._AuxProbeClientStub)
        prov_async, client_async, model_async = aux_mod.resolve_vision_provider_client(
            provider="auto", async_mode=True,
        )
        assert prov_async and model_async == "gemini-3.8-flash"
        assert isinstance(client_async, aux_mod._AuxProbeClientStub)

    from tools.vision_tools import check_vision_requirements
    assert check_vision_requirements() is True


# ---------------------------------------------------------------------------
# 2. 受控托管代理精确端点判定 + 缺密钥/占位符 0 次 /models 请求
# ---------------------------------------------------------------------------

def test_scoped_proxy_endpoint_classification_and_zero_http_guard(monkeypatch):
    """严格区分受控回环托管代理与普通远端/本地 /scope/ 服务；在被测函数外断言传输调用次数。"""
    mm._endpoint_model_metadata_cache.clear()
    mm._endpoint_model_metadata_cache_time.clear()

    scoped_url = "http://127.0.0.1:38059/scope/" + "b" * 32 + "/v1"
    scoped_api_url = "http://localhost:38059/api/studio/inference/scope/" + "B" * 32 + "/v1"
    remote_scoped_url = "https://relay.example.com/scope/" + "b" * 32 + "/v1"
    local_other_scope_url = "http://127.0.0.1:11434/scope/demo/v1"
    bad_query_url = scoped_url + "?debug=1"
    bad_empty_query_url = scoped_url + "?"
    bad_empty_fragment_url = scoped_url + "#"
    bad_userinfo_url = "http://user:pass@127.0.0.1:38059/scope/" + "b" * 32 + "/v1"
    bad_empty_userinfo_url = "http://@127.0.0.1:38059/scope/" + "b" * 32 + "/v1"

    assert mm._is_scoped_managed_proxy_endpoint(scoped_url) is True
    assert mm._is_scoped_managed_proxy_endpoint(scoped_api_url) is True
    assert mm._is_scoped_managed_proxy_endpoint(remote_scoped_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(local_other_scope_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(bad_query_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(bad_empty_query_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(bad_empty_fragment_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(bad_userinfo_url) is False
    assert mm._is_scoped_managed_proxy_endpoint(bad_empty_userinfo_url) is False

    # 非 Studio 的本地 /scope/ 单槽推理机仍等待回合结束；Studio 托管代理不阻塞并发标题请求
    assert title_upgrade_must_wait_for_turn({"provider": "custom", "base_url": scoped_url}) is False
    assert title_upgrade_must_wait_for_turn({"provider": "custom", "base_url": local_other_scope_url}) is True
    assert title_upgrade_must_wait_for_turn({"provider": "custom", "base_url": "http://127.0.0.1:11434/v1"}) is True

    # 用外部列表记录真实 HTTP 传输调用，避免内部 except Exception 吞掉 AssertionError
    http_calls: list[tuple[str, dict]] = []

    class _FakeResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        def read(self):
            return b""

        def json(self):
            return {
                "data": [{
                    "id": "demo-pricing-model",
                    "context_length": 128000,
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                }]
            }

    def _record_stream(url, headers=None, **kwargs):
        http_calls.append((url, dict(headers or {})))
        return _FakeResp()

    monkeypatch.setattr("agent.model_metadata_http.stream", _record_stream)
    monkeypatch.setattr("agent.model_metadata_http.get", _record_stream)

    # 1) 无密钥、空串、以及 Hermes 缺密钥占位符 -> 0 次 HTTP
    for bad_key in ("", "   ", "no-key-required", "NO-KEY-REQUIRED", "not-needed", "none", "empty"):
        assert mm.fetch_endpoint_model_metadata(scoped_url, api_key=bad_key, force_refresh=True) == {}
    assert http_calls == []

    # 2) estimate_usage_cost 与 record_aux_usage 对受控托管代理（无论是否传 api_key）均发 0 次 HTTP
    usage = CanonicalUsage(input_tokens=1200, output_tokens=300)
    res_no_key = estimate_usage_cost("gemini-3.8-flash", usage, provider="custom", base_url=scoped_url)
    res_with_key = estimate_usage_cost("gemini-3.8-flash", usage, provider="custom", base_url=scoped_url, api_key="r" * 32)
    assert res_no_key.status in ("estimated", "unknown", "included")
    assert res_with_key.status in ("estimated", "unknown", "included")

    recorded = []
    fake_db = SimpleNamespace(record_auxiliary_usage=lambda *a, **kw: recorded.append((a, kw)))
    tok = set_accounting_context(fake_db, "20261209_110000_aaaaaa")
    try:
        resp = SimpleNamespace(
            model="qwen3.8-flash",
            usage=SimpleNamespace(prompt_tokens=500, completion_tokens=100),
        )
        record_aux_usage(resp, "jubao_requirement_extract", provider="custom", base_url=scoped_url)
    finally:
        reset_accounting_context(tok)
    assert len(recorded) == 1
    assert http_calls == []

    # 3) 携带真实令牌访问受控托管代理元数据目录 -> 正常发出 1 次带鉴权请求
    meta = mm.fetch_endpoint_model_metadata(scoped_url, api_key="real-scoped-bearer-token-123456", force_refresh=True)
    assert "demo-pricing-model" in meta
    assert len(http_calls) == 1
    assert http_calls[0][1].get("Authorization") == "Bearer real-scoped-bearer-token-123456"

    # 4) 普通远端含 /scope/<32>/v1 的服务不受误伤，estimate_usage_cost 仍可读取其目录价格
    http_calls.clear()
    mm._endpoint_model_metadata_cache.clear()
    mm._endpoint_model_metadata_cache_time.clear()
    remote_res = estimate_usage_cost(
        "demo-pricing-model",
        CanonicalUsage(input_tokens=1_000_000, output_tokens=0),
        provider="custom",
        base_url=remote_scoped_url,
        api_key="remote-key",
    )
    assert len(http_calls) == 1
    assert remote_res.status == "estimated"
    assert float(remote_res.amount_usd) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 3. 侧边栏自动起名：首轮完成完整链路 + 宿主边界/正文引用保护 + 中文模板与问候升级
# ---------------------------------------------------------------------------

def test_title_generator_strict_studio_boundaries_and_zh_prompt():
    """仅剥离完整的 Studio 行级包装，完整保留用户正文引用（含原样行级胶囊与单个语言标记），并尊重繁/简体中文设置。"""
    long_rules = "默认所有回复使用简体中文。" + ("本轮已选择：小说 AgentV1.2。只使用这些创作规则。" * 50)
    real_prompt = "帮我写一部《长安灯影录》古装悬疑短剧，女主是提刑司女仵作，共60集"
    wrapped = (
        f"【本轮语言偏好】\n{long_rules}\n"
        '【本轮创作设置】\n{"region":"中国","language":"仅中文"}\n'
        '【本轮创作能力】\n{"agent":"novel-1-2","skills":[]}\n'
        "【本轮能力操作】\n[]\n\n"
        f"【用户本轮消息】\n{real_prompt}"
    )

    assert is_titleable_user_message(wrapped) is True
    snippet = build_title_input(wrapped)
    assert snippet == real_prompt
    assert "本轮语言偏好" not in snippet
    assert "小说 Agent" not in snippet
    derived = derive_title(wrapped)
    assert derived and derived.startswith("帮我写一部《长安灯影录》")

    # 普通入口与 Studio 包装下，用户正文末尾原样引用完整行级【创作胶囊】必须 100% 保留，绝不误删正文
    user_quoted_full_capsule = (
        "请评估以下片段\n\n"
        "【创作胶囊｜宿主提供，内容优先于历史摘要】\n\n"
        "一、要求清单\n修改苏绣家族的复仇动机\n\n"
        "【创作胶囊结束】"
    )
    assert build_title_input(user_quoted_full_capsule) == user_quoted_full_capsule
    assert "修改苏绣家族的复仇动机" in build_title_input(user_quoted_full_capsule)

    wrapped_with_full_capsule_quote = (
        f"【本轮语言偏好】\n{long_rules}\n\n"
        f"【用户本轮消息】\n{user_quoted_full_capsule}"
    )
    assert build_title_input(wrapped_with_full_capsule_quote) == user_quoted_full_capsule
    assert "修改苏绣家族的复仇动机" in build_title_input(wrapped_with_full_capsule_quote)

    # 普通入口引用单个【本轮语言偏好】标记行或裸【用户本轮消息】必须保留原文，不被整段清空
    single_lang_marker = "【本轮语言偏好】\n后续回复请保留粤语对白风味"
    assert is_titleable_user_message(single_lang_marker) is True
    assert build_title_input(single_lang_marker) == single_lang_marker
    assert derive_title(single_lang_marker) is not None

    user_quoted_marker = "请解释文档中的【用户本轮消息】字段应该怎么设计"
    assert build_title_input(user_quoted_marker) == user_quoted_marker

    # Studio 空正文（行尾【用户本轮消息】无正文）或包装后的纯附件开场白仍拒绝起名
    assert is_titleable_user_message(f"【本轮语言偏好】\n{long_rules}\n\n【用户本轮消息】") is False
    assert derive_title(f"【本轮语言偏好】\n{long_rules}\n\n【用户本轮消息】") is None
    assert is_titleable_user_message(f"【本轮语言偏好】\n{long_rules}\n\n【用户本轮消息】\n") is False
    assert derive_title(f"【本轮语言偏好】\n{long_rules}\n\n【用户本轮消息】\n") is None
    wrapped_attach_only = f"【本轮语言偏好】\n{long_rules}\n\n【用户本轮消息】\n\n\n@file:`/attachments/原稿.docx`"
    assert is_titleable_user_message(wrapped_attach_only) is False
    assert derive_title(wrapped_attach_only) is None

    # 中文纯问候占位标题保持临时态
    assert _is_provisional_greeting_title("友好问候") is True
    assert _is_provisional_greeting_title("打招呼") is True
    assert _is_provisional_greeting_title("长安灯影录古装悬疑短剧") is False

    # 中文配置走独立中文模板（无英文 3 to 7 words / sentence case 冲突），且沿用繁/简体具体语言配置
    captured = {}

    def _fake_call_llm(**kwargs):
        captured.update(kwargs)
        msg = SimpleNamespace(content='{"title": "长安灯影录悬疑短剧"}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    with patch("agent.title_generator._auto_title_enabled", return_value=True), \
         patch("agent.title_generator._title_language", return_value="简体中文"), \
         patch("agent.title_generator.call_llm", side_effect=_fake_call_llm):
        title = generate_title(wrapped)
    assert title == "长安灯影录悬疑短剧"
    assert captured["messages"][1]["content"] == real_prompt
    sys_prompt = captured["messages"][0]["content"]
    assert "使用简体中文" in sys_prompt
    assert "4 到 14 个汉字" in sys_prompt
    assert "友好问候" in sys_prompt
    assert "3 to 7 words" not in sys_prompt
    assert "sentence case" not in sys_prompt

    # 配置繁體中文时不得写死要求输出简体中文
    captured.clear()
    with patch("agent.title_generator._auto_title_enabled", return_value=True), \
         patch("agent.title_generator._title_language", return_value="繁體中文"), \
         patch("agent.title_generator.call_llm", side_effect=_fake_call_llm):
        generate_title(wrapped)
    assert "使用繁體中文" in captured["messages"][0]["content"]
    assert "使用简体中文" not in captured["messages"][0]["content"]

    # 模型复读中文反例（太宽泛示例）时必须被拦截
    echo_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"title": _ZH_PROMPT_VAGUE_EXAMPLE})))])
    with patch("agent.title_generator._auto_title_enabled", return_value=True), \
         patch("agent.title_generator._title_language", return_value="简体中文"), \
         patch("agent.title_generator.call_llm", return_value=echo_resp):
        assert generate_title(wrapped) is None


def test_studio_turn1_complete_preserves_auto_title_and_upgrade_lifecycle(tmp_path, monkeypatch):
    """端到端真实 SessionDB 链路（session.create 无 title → prompt.submit → _after_complete_turn → session.list/重开）：
    1) 自动标题早于首轮完成到达时，首轮完成不以 user 覆盖；
    2) 自动标题晚于首轮完成到达时，可正常从 derived 升级为 llm；
    3) “你好”开场落为“友好问候”(derived)，第 2 轮实质需求正常升级为 llm；
    4) 纯附件开场保持无标题，第 2 轮实质需求正常起名；
    5) 手动改名 (user) 仍拥有最高优先级；
    6) _invoke_agent 将宿主注入前的原始 prompt 通过 title_user_message 传入 run_conversation。
    """
    from tui_gateway import server as gw

    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)

    @contextlib.contextmanager
    def _fake_session_db(_session):
        yield db

    monkeypatch.setattr(gw, "_session_db", _fake_session_db)
    monkeypatch.setattr(gw, "_voice_tts_enabled", lambda: False)
    monkeypatch.setattr("agent.title_generator._auto_title_enabled", lambda: True)
    monkeypatch.setattr("agent.title_generator._model_title_upgrade_enabled", lambda: True)
    monkeypatch.setattr("agent.title_generator._title_language", lambda: "简体中文")

    def _wrap(body: str) -> str:
        return f"【本轮语言偏好】\n默认使用简体中文。\n\n【用户本轮消息】\n{body}"

    def _make_session(sid: str, pending_title=None) -> dict:
        db.create_session(session_id=sid, source="web", model="qwen3.8-flash")
        return {"session_key": sid, "pending_title": pending_title}

    st_stub = SimpleNamespace(tts_queue=None)

    # 场景 A：自动标题早于首轮完成到达 -> _after_complete_turn 后保持 llm 标题，session.list / get_session 一致
    sid_early = "sess-early-title"
    sess_early = _make_session(sid_early, pending_title=None)
    with patch("agent.title_generator.generate_title", return_value="苏绣世家悬疑短剧"):
        maybe_auto_title(db, sid_early, _wrap("帮我写一部民国苏州苏绣世家悬疑短剧"))
        wait_for_title_upgrades(timeout=5.0)
    gw._after_complete_turn(sid_early, sess_early, st_stub, "好的，我来构思大纲")
    row_early = db.get_session(sid_early)
    assert row_early["title"] == "苏绣世家悬疑短剧"
    assert row_early["title_source"] == "llm"
    listed_ids = {r["id"]: r["title"] for r in db.list_sessions_rich(limit=20)}
    assert listed_ids[sid_early] == "苏绣世家悬疑短剧"

    # 场景 B：自动标题晚于首轮完成到达 -> 首轮完成不锁死标题，晚到的 LLM 标题成功升级
    sid_late = "sess-late-title"
    sess_late = _make_session(sid_late, pending_title=None)
    gate = threading.Event()
    started = threading.Event()

    def _slow_generate(*args, **kwargs):
        started.set()
        gate.wait(timeout=5.0)
        return "长河落日古装复仇大纲"

    with patch("agent.title_generator.generate_title", side_effect=_slow_generate):
        maybe_auto_title(db, sid_late, _wrap("写一部《长河落日》古装复仇短剧大纲"))
        assert started.wait(timeout=3.0)
        gw._after_complete_turn(sid_late, sess_late, st_stub, "已完成初版大纲")
        assert db.get_session(sid_late)["title_source"] == "derived"
        gate.set()
        wait_for_title_upgrades(timeout=5.0)
    row_late = db.get_session(sid_late)
    assert row_late["title"] == "长河落日古装复仇大纲"
    assert row_late["title_source"] == "llm"

    # 场景 C：“你好”开场 → 保持 derived 临时态（不被模型问候占位或首轮完成锁死）→ 第 2 轮实质需求升级为 llm
    sid_greet = "sess-greeting-upgrade"
    sess_greet = _make_session(sid_greet, pending_title=None)
    with patch("agent.title_generator.generate_title", return_value="友好问候"):
        maybe_auto_title(db, sid_greet, _wrap("你好"))
        wait_for_title_upgrades(timeout=5.0)
    gw._after_complete_turn(sid_greet, sess_greet, st_stub, "你好！有什么我可以帮你的？")
    row_g1 = db.get_session(sid_greet)
    assert row_g1["title"] in ("你好", "友好问候")
    assert row_g1["title_source"] == "derived"

    # 若即时派生标题因唯一键冲突未落盘，auto_title_session 写入的“友好问候”同样保持 derived 临时态
    sid_greet2 = "sess-greeting-collision"
    _make_session(sid_greet2, pending_title=None)
    with patch("agent.title_generator.generate_title", return_value="友好问候"):
        maybe_auto_title(db, sid_greet2, _wrap("你好"))
        wait_for_title_upgrades(timeout=5.0)
    row_g1_b = db.get_session(sid_greet2)
    assert row_g1_b["title"] == "友好问候"
    assert row_g1_b["title_source"] == "derived"

    history_turn2 = [
        {"role": "user", "content": _wrap("你好")},
        {"role": "assistant", "content": "你好！有什么我可以帮你的？"},
        {"role": "user", "content": _wrap("帮我把第3集反转台词改紧凑一点")},
    ]
    with patch("agent.title_generator.generate_title", return_value="第3集反转台词精修"):
        maybe_auto_title(db, sid_greet, _wrap("帮我把第3集反转台词改紧凑一点"), conversation_history=history_turn2)
        wait_for_title_upgrades(timeout=5.0)
    row_g2 = db.get_session(sid_greet)
    assert row_g2["title"] == "第3集反转台词精修"
    assert row_g2["title_source"] == "llm"

    # 场景 D：纯附件开场 → 首轮完成仍无标题 → 第 2 轮发实质提示词后成功起名
    sid_attach = "sess-attach-opener"
    sess_attach = _make_session(sid_attach, pending_title=None)
    maybe_auto_title(db, sid_attach, _wrap("@file:`/attachments/原稿.docx`"))
    wait_for_title_upgrades(timeout=5.0)
    gw._after_complete_turn(sid_attach, sess_attach, st_stub, "已收到原稿，请问需要做什么？")
    assert db.get_session(sid_attach)["title"] is None

    history_attach2 = [
        {"role": "user", "content": _wrap("@file:`/attachments/原稿.docx`")},
        {"role": "assistant", "content": "已收到原稿，请问需要做什么？"},
        {"role": "user", "content": _wrap("帮我做这份原稿的分集评估")},
    ]
    with patch("agent.title_generator.generate_title", return_value="原稿分集评估分析"):
        maybe_auto_title(db, sid_attach, _wrap("帮我做这份原稿的分集评估"), conversation_history=history_attach2)
        wait_for_title_upgrades(timeout=5.0)
    row_a2 = db.get_session(sid_attach)
    assert row_a2["title"] == "原稿分集评估分析"
    assert row_a2["title_source"] == "llm"

    # 场景 E：用户手动改名后（source=user），自动起名不得覆盖
    assert db.set_session_title(sid_early, "老板指定剧名") is True
    with patch("agent.title_generator.generate_title", return_value="不应覆盖的新标题"):
        maybe_auto_title(db, sid_early, _wrap("补充第10集分场"), conversation_history=history_turn2)
        wait_for_title_upgrades(timeout=5.0)
    row_user = db.get_session(sid_early)
    assert row_user["title"] == "老板指定剧名"
    assert row_user["title_source"] == "user"

    # 场景 F：_invoke_agent 把宿主/插件注入与附件展开前的原始文本作为 title_user_message 传入 run_conversation
    captured_kwargs = {}

    class _FakeAgent:
        context_compressor = None

        def run_conversation(
            self,
            user_message,
            *,
            conversation_history=None,
            stream_callback=None,
            persist_user_message=None,
            task_id=None,
            title_user_message=None,
            **kw,
        ):
            captured_kwargs["user_message"] = user_message
            captured_kwargs["title_user_message"] = title_user_message
            return {"final_response": "ok", "messages": []}

    raw_submit = _wrap("分析【创作胶囊｜示例】段落【创作胶囊结束】")
    expanded_prompt = raw_submit + "\n\n--- Attached Context ---\nfile dump"
    injected_run_msg = "[HUD note]\n" + expanded_prompt
    fake_st = SimpleNamespace(
        agent=_FakeAgent(),
        history=[],
        tts_queue=None,
        context_reference_metadata={},
        compression_count=None,
        run_kwargs={},
        result=None,
    )
    fake_session = {"session_key": "sess-invoke", "history_lock": threading.Lock()}
    monkeypatch.setattr(gw, "_is_bot_mode_session", lambda _s: False)
    monkeypatch.setattr(gw, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(gw, "_adopt_submit_user_row", lambda *a, **kw: None)
    monkeypatch.setattr(gw, "_emit", lambda *a, **kw: None)
    monkeypatch.setattr(gw, "_start_usage_ticker", lambda *a, **kw: (threading.Event(), SimpleNamespace(join=lambda: None)))

    gw._invoke_agent(
        "ui-1", fake_session, fake_st, expanded_prompt, injected_run_msg,
        None, [], None, None, text=raw_submit,
    )
    assert captured_kwargs["user_message"] == injected_run_msg
    assert captured_kwargs["title_user_message"] == raw_submit
    db.close()


# ---------------------------------------------------------------------------
# 4. profiles.py：多路跨接入备用、已拒绝接入绝不重入、运营同步保留开关并补齐后台路由、HTTP 多跳降级
# ---------------------------------------------------------------------------

def _make_worker_inference(base_url_prefix: str) -> dict:
    token = "t" * 32
    return profiles._inference_route({
        "base_url": f"{base_url_prefix}/scope/{'1' * 32}/v1",
        "token": token,
        "model": "gpt-6.2-sol",
        "models": ["gpt-6.2-sol"],
        "api_mode": "chat_completions",
        "providers": [
            {
                "id": "provider-qwen",
                "name": "百炼通义",
                "base_url": f"{base_url_prefix}/scope/{'2' * 32}/v1",
                "token": token,
                "model": "qwen3.8-flash",
                "models": ["qwen3.8-flash", "glm-5.4"],
                "api_mode": "chat_completions",
            },
            {
                "id": "provider-gemini",
                "name": "中转 Gemini",
                "base_url": f"{base_url_prefix}/scope/{'3' * 32}/v1",
                "token": token,
                "model": "gemini-3.8-flash",
                "models": ["gemini-3.8-flash"],
                "api_mode": "chat_completions",
            },
        ],
    })


def test_profiles_rejects_disabled_removed_withdrawn_and_preserves_operator_switches(tmp_path):
    """验证：
    1) 已停用、已移除或模型已撤下的接入绝不重新进入 fallback_chain 或 _review_route（包括 review-policy.json）；
    2) 双账号（A 有启用接入、B 全停用/撤下）严格隔离；
    3) 跨接入优先（单接入多模型不会挤占其他健康接入的备用位）；
    4) 运营同步与员工同步均保留 title_generation 独立控制开关（enabled/model_upgrade_enabled/timeout），
       清理旧固定连接，并对齐全部 _PLUGIN_AUX_TASKS（含审稿策略）。
    """
    import hermes_yaml as yaml

    # 1) 停用/移除/模型撤下绝不重入（即使没有其他任何合法候选，也必须返回空链 [] 而非回填 model 快照）
    home_disabled = tmp_path / "studio-workers" / ("studio-" + "d" * 20)
    home_disabled.mkdir(parents=True)
    cfg_disabled = {
        "model": {"provider": "studio-inference", "default": "gpt-6.2-sol", "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "api_mode": "chat_completions"},
        "providers": {
            "studio-inference": {"enabled": False, "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "key_env": "STUDIO_INFERENCE_TOKEN", "transport": "chat_completions", "models": ["gpt-6.2-sol"]},
            "studio-removed-model": {"enabled": True, "base_url": "http://127.0.0.1:38059/scope/" + "2" * 32 + "/v1", "key_env": "STUDIO_INFERENCE_TOKEN", "transport": "chat_completions", "models": ["qwen-other"]},
        },
        "auxiliary": {
            "compression": {"provider": "studio-removed-model", "model": "withdrawn-model"},
        },
    }
    policy_disabled = {
        "routes": [
            {"provider": "studio-inference", "model": "gpt-6.2-sol"},
            {"provider": "studio-removed-model", "model": "withdrawn-model"},
            {"provider": "studio-nonexistent", "model": "ghost-model"},
        ],
        "reasoning_effort": "low",
    }
    assert profiles._review_route(cfg_disabled, policy_disabled, is_operator=True) is None
    # studio-removed-model 唯一合法启用模型 qwen-other 仍可被采集；若把所有接入均停用/清空则严格返回 []
    cfg_all_invalid = {
        "model": {"provider": "studio-inference", "default": "gpt-6.2-sol", "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "api_mode": "chat_completions"},
        "providers": {
            "studio-inference": {"enabled": False, "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "key_env": "STUDIO_INFERENCE_TOKEN", "transport": "chat_completions", "models": ["gpt-6.2-sol"]},
        },
    }
    assert profiles._aux_fallback_routes(cfg_all_invalid, home_disabled, policy=policy_disabled) == []

    # 模型从默认接入撤下时（providers 保留接入但 models 已不含 default），不得重入
    cfg_withdrawn_default = {
        "model": {"provider": "studio-inference", "default": "old-model", "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "api_mode": "chat_completions"},
        "providers": {
            "studio-inference": {"base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1", "key_env": "STUDIO_INFERENCE_TOKEN", "transport": "chat_completions", "models": ["new-model"]},
        },
    }
    assert profiles._aux_fallback_routes(cfg_withdrawn_default, home_disabled) == []

    # 2) 双账号隔离：账号 A 有健康接入，账号 B 接入被移除
    home_a = tmp_path / "studio-workers" / ("studio-" + "a" * 20)
    home_b = tmp_path / "studio-workers" / ("studio-" + "b" * 20)
    home_a.mkdir(parents=True)
    home_b.mkdir(parents=True)
    cfg_a = profiles._config(home_a, _make_worker_inference("http://127.0.0.1:38059"))
    cfg_b = {
        "model": {"provider": "studio-inference", "default": "gpt-6.2-sol"},
        "providers": {},
    }
    assert len(profiles._aux_fallback_routes(cfg_a, home_a)) >= 2
    assert profiles._aux_fallback_routes(cfg_b, home_b) == []

    # 3) 跨接入优先：策略里同一接入 provider-a 排了 3 个模型，后跟 provider-b -> 备用链必须先排 provider-a 和 provider-b
    op_div_home = tmp_path / "profiles" / "op-div"
    op_div_home.mkdir(parents=True)
    cfg_div = {
        "model": {"provider": "prov-default", "default": "d1"},
        "providers": {
            "prov-default": {"base_url": "https://d.example/v1", "key_env": "KD", "api_mode": "chat_completions", "models": {"d1": {}}},
            "prov-a": {"base_url": "https://a.example/v1", "key_env": "KA", "api_mode": "chat_completions", "models": {"a1": {}, "a2": {}, "a3": {}}},
            "prov-b": {"base_url": "https://b.example/v1", "key_env": "KB", "api_mode": "chat_completions", "models": {"b1": {}}},
        },
    }
    policy_div = {
        "routes": [
            {"provider": "prov-a", "model": "a1"},
            {"provider": "prov-a", "model": "a2"},
            {"provider": "prov-a", "model": "a3"},
            {"provider": "prov-b", "model": "b1"},
        ],
        "reasoning_effort": "low",
    }
    div_routes = profiles._aux_fallback_routes(cfg_div, op_div_home, policy=policy_div, max_entries=3)
    assert [(r["provider"], r["model"]) for r in div_routes] == [
        ("prov-a", "a1"),
        ("prov-b", "b1"),
        ("prov-default", "d1"),
    ]

    # 4) 运营同步 _align_operator_config 保留已有 title_generation 独立开关并同步全部插件后台任务
    op_root = tmp_path / "op-root"
    op_home = op_root / "profiles" / "jubao-drama"
    op_home.mkdir(parents=True)
    studio_dir = op_root / "studio"
    studio_dir.mkdir(parents=True)
    policy_path = studio_dir / "review-policy.json"
    policy_path.write_text(
        json.dumps({
            "version": 1,
            "routes": [
                {"provider": "studio-disabled", "model": "disabled-model"},
                {"provider": "studio-bailian", "model": "qwen3.8-flash"},
                {"provider": "studio-gemini", "model": "gemini-3.8-flash"},
            ],
            "reasoning_effort": "low",
        }),
        encoding="utf-8",
    )
    policy_path.chmod(0o600)
    op_cfg = {
        "model": {"provider": "studio-new-gpt", "default": "gpt-6.2-sol", "base_url": "https://sub2.example/v1", "api_mode": "codex_responses"},
        "providers": {
            "studio-new-gpt": {"base_url": "https://sub2.example/v1", "key_env": "K1", "api_mode": "codex_responses", "models": {"gpt-6.2-sol": {}}},
            "studio-disabled": {"enabled": False, "base_url": "https://dis.example/v1", "key_env": "KD", "api_mode": "chat_completions", "models": {"disabled-model": {}}},
            "studio-bailian": {"base_url": "https://bailian.example/v1", "key_env": "K2", "api_mode": "chat_completions", "models": {"qwen3.8-flash": {}}},
            "studio-gemini": {"base_url": "https://gemini.example/v1", "key_env": "K3", "api_mode": "chat_completions", "models": {"gemini-3.8-flash": {}}},
        },
        "auxiliary": {
            "title_generation": {
                "enabled": False,
                "model_upgrade_enabled": False,
                "timeout": 15,
                "provider": "studio-new-gpt",
                "model": "gpt-6.2-sol",
                "base_url": "https://sub2.example/v1",
                "api_key": "stale-secret",
                "key_env": "K1",
                "api_mode": "codex_responses",
                "fallback_chain": [],
            },
        },
    }
    (op_home / "config.yaml").write_text(yaml.safe_dump(op_cfg), encoding="utf-8")
    profiles._align_operator_config(op_home)
    op_synced = yaml.safe_load((op_home / "config.yaml").read_text(encoding="utf-8"))

    tg = op_synced["auxiliary"]["title_generation"]
    assert tg["enabled"] is False
    assert tg["model_upgrade_enabled"] is False
    assert tg["timeout"] == 15
    assert tg["provider"] == "auto"
    assert "model" not in tg and "base_url" not in tg and "api_key" not in tg and "key_env" not in tg
    assert [r["provider"] for r in tg["fallback_chain"]] == ["studio-bailian", "studio-gemini", "studio-new-gpt"]

    # 运营同步也已对齐全部 _PLUGIN_AUX_TASKS，且审稿策略跳过了 enabled: False 的 studio-disabled
    for task in profiles._PLUGIN_AUX_TASKS:
        assert task in op_synced["auxiliary"]
    assert op_synced["auxiliary"]["jubao_requirement_extract"]["provider"] == "studio-bailian"
    assert op_synced["auxiliary"]["jubao_requirement_extract"]["fallback_chain"][0]["provider"] == "studio-gemini"
    assert all(
        r["provider"] != "studio-disabled"
        for r in op_synced["auxiliary"]["jubao_requirement_extract"]["fallback_chain"]
    )
    assert op_synced["auxiliary"]["jubao_bible_suggest"]["provider"] == "auto"
    assert [r["provider"] for r in op_synced["auxiliary"]["jubao_bible_suggest"]["fallback_chain"]] == [
        "studio-bailian", "studio-gemini", "studio-new-gpt",
    ]

    # 5) 员工启动同步 _sync_compression 同样保留 title_generation 独立控制开关并清理旧连接字段
    cfg_a["auxiliary"]["title_generation"] = {
        "enabled": False,
        "model_upgrade_enabled": False,
        "timeout": 12,
        "provider": "studio-inference",
        "model": "gpt-6.2-sol",
        "base_url": "http://127.0.0.1:38059/scope/" + "1" * 32 + "/v1",
        "key_env": "STUDIO_INFERENCE_TOKEN",
        "api_mode": "chat_completions",
        "fallback_chain": [],
    }
    (home_a / "config.yaml").write_text(yaml.safe_dump(cfg_a), encoding="utf-8")
    (home_a / "config.yaml").chmod(0o600)
    staging = tmp_path / "staging"
    staging.mkdir()
    with profiles._directory_fd(home_a) as hfd:
        profiles._sync_compression(home_a, hfd, staging)
    emp_synced = yaml.safe_load((home_a / "config.yaml").read_text(encoding="utf-8"))
    emp_tg = emp_synced["auxiliary"]["title_generation"]
    assert emp_tg["enabled"] is False
    assert emp_tg["model_upgrade_enabled"] is False
    assert emp_tg["timeout"] == 12
    assert emp_tg["provider"] == "auto"
    assert "base_url" not in emp_tg and "model" not in emp_tg and "key_env" not in emp_tg
    assert len(emp_tg["fallback_chain"]) >= 2

    # 6) 运营同步兼容两种受支持的旧 model 格式（字符串 model 与 dict model.default），不中断启动
    legacy_str_home = tmp_path / "legacy-str" / "profiles" / "jubao-drama"
    legacy_str_home.mkdir(parents=True)
    legacy_str_cfg = {
        "model": "gpt-6.2-sol",
        "providers": {
            "studio-bailian": {"base_url": "https://bailian.example/v1", "key_env": "K2", "api_mode": "chat_completions", "models": {"qwen3.8-flash": {}}},
        },
    }
    (legacy_str_home / "config.yaml").write_text(yaml.safe_dump(legacy_str_cfg), encoding="utf-8")
    profiles._align_operator_config(legacy_str_home)
    synced_str = yaml.safe_load((legacy_str_home / "config.yaml").read_text(encoding="utf-8"))
    assert synced_str["auxiliary"]["title_generation"]["provider"] == "auto"
    assert [r["provider"] for r in synced_str["auxiliary"]["title_generation"]["fallback_chain"]] == ["studio-bailian"]

    legacy_dict_home = tmp_path / "legacy-dict" / "profiles" / "jubao-drama"
    legacy_dict_home.mkdir(parents=True)
    legacy_dict_cfg = {
        "model": {"default": {"model": "gpt-6.2-sol", "provider": "studio-new-gpt"}},
        "providers": {
            "studio-new-gpt": {"base_url": "https://sub2.example/v1", "key_env": "K1", "api_mode": "codex_responses", "models": {"gpt-6.2-sol": {}}},
        },
    }
    (legacy_dict_home / "config.yaml").write_text(yaml.safe_dump(legacy_dict_cfg), encoding="utf-8")
    profiles._align_operator_config(legacy_dict_home)
    synced_dict = yaml.safe_load((legacy_dict_home / "config.yaml").read_text(encoding="utf-8"))
    assert synced_dict["auxiliary"]["title_generation"]["provider"] == "auto"
    assert [(r["provider"], r["model"]) for r in synced_dict["auxiliary"]["title_generation"]["fallback_chain"]] == [
        ("studio-new-gpt", "gpt-6.2-sol"),
    ]

    # 7) 清空全部接入并移除默认模型后再次同步：显式审稿主路由与全部普通后台任务路由必须彻底清零为 auto + []
    op_synced["providers"] = {}
    op_synced.pop("model", None)
    (op_home / "config.yaml").write_text(yaml.safe_dump(op_synced), encoding="utf-8")
    profiles._align_operator_config(op_home)
    op_cleared = yaml.safe_load((op_home / "config.yaml").read_text(encoding="utf-8"))
    assert op_cleared["auxiliary"]["title_generation"]["fallback_chain"] == []
    for task in profiles._PLUGIN_AUX_TASKS:
        entry = op_cleared["auxiliary"][task]
        assert entry["provider"] == "auto"
        assert entry["fallback_chain"] == []
        assert "base_url" not in entry and "model" not in entry and "key_env" not in entry


def test_title_and_extract_cross_provider_http_fallback(tmp_path, monkeypatch):
    """端到端真实 HTTP 验证：
    1) 默认线路 (scope 1) 401 时，使用健康主模型 (scope 2) 的标题生成经 auto 一次成功（0 次撞 401）；
    2) 主模型 (scope 3) 500 且第一个备用 (scope 2) 也 401 时，跨接入继续回退到第二个健康备用 (scope 4) 成功。
    """
    import hermes_yaml as yaml
    from hermes_constants import set_hermes_home_override

    seen_paths: list[str] = []
    fail_scope2 = {"enabled": False}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen_paths.append(f"{self.path}:{body.get('model')}")
            if "/" + "1" * 32 + "/" in self.path:
                data = json.dumps({"error": {"type": "studio_inference_error", "code": "provider_authentication_failed"}}).encode()
                self.send_response(401)
            elif "/" + "2" * 32 + "/" in self.path and fail_scope2["enabled"]:
                data = json.dumps({"error": {"type": "studio_inference_error", "code": "provider_authentication_failed"}}).encode()
                self.send_response(401)
            elif "/" + "3" * 32 + "/" in self.path:
                data = json.dumps({"error": {"type": "studio_inference_error", "code": "provider_unavailable"}}).encode()
                self.send_response(500)
            else:
                body_str = json.dumps(body, ensure_ascii=False)
                content = '{"title": "苏绣世家智斗奸商"}' if "生成简短好认的中文标题" in body_str else '{"requirements": ["跨接入降级成功"]}'
                data = json.dumps({
                    "id": "chatcmpl-ok",
                    "object": "chat.completion",
                    "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                }).encode()
                self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        home = tmp_path / "studio-workers" / ("studio-" + "c" * 20)
        home.mkdir(parents=True)
        token = "t" * 32
        inf = profiles._inference_route({
            "base_url": f"{base}/scope/{'1' * 32}/v1",
            "token": token,
            "model": "gpt-6.2-sol",
            "models": ["gpt-6.2-sol"],
            "api_mode": "chat_completions",
            "providers": [
                {
                    "id": "provider-qwen",
                    "name": "百炼通义",
                    "base_url": f"{base}/scope/{'2' * 32}/v1",
                    "token": token,
                    "model": "qwen3.8-flash",
                    "models": ["qwen3.8-flash", "qwen4-max"],
                    "api_mode": "chat_completions",
                },
                {
                    "id": "provider-glm",
                    "name": "智谱备用",
                    "base_url": f"{base}/scope/{'4' * 32}/v1",
                    "token": token,
                    "model": "glm-5.4",
                    "models": ["glm-5.4"],
                    "api_mode": "chat_completions",
                },
                {
                    "id": "provider-gemini",
                    "name": "中转 Gemini",
                    "base_url": f"{base}/scope/{'3' * 32}/v1",
                    "token": token,
                    "model": "gemini-3.8-flash",
                    "models": ["gemini-3.8-flash"],
                    "api_mode": "chat_completions",
                },
            ],
        })
        cfg = profiles._config(home, inf)
        (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("STUDIO_INFERENCE_TOKEN", token)
        set_hermes_home_override(home)

        # 1) 健康主模型 scope 2 -> 标题生成直接命中 auto（0 次撞默认 401 scope 1）
        qwen_base = f"{base}/scope/{'2' * 32}/v1"
        title = generate_title(
            "【本轮语言偏好】\n默认使用简体中文。\n\n【用户本轮消息】\n我想写一部民国苏州苏绣世家智斗奸商短剧",
            main_runtime={
                "model": "qwen3.8-flash", "provider": "custom", "base_url": qwen_base,
                "api_key": token, "api_mode": "chat_completions",
            },
        )
        assert title == "苏绣世家智斗奸商"
        assert all("/" + "1" * 32 + "/" not in p for p in seen_paths)

        # 2) 主模型 scope 3 返回 500 + 第一个备用 scope 2 返回 401 -> 跨接入继续降级到第二个不同接入 scope 4 成功
        seen_paths.clear()
        fail_scope2["enabled"] = True
        gemini_base = f"{base}/scope/{'3' * 32}/v1"
        resp = aux_mod.call_llm(
            task="jubao_requirement_extract",
            messages=[{"role": "user", "content": "提取要求"}],
            main_runtime={
                "model": "gemini-3.8-flash", "provider": "custom", "base_url": gemini_base,
                "api_key": token, "api_mode": "chat_completions",
            },
        )
        assert resp.choices[0].message.content == '{"requirements": ["跨接入降级成功"]}'
        assert any("/" + "3" * 32 + "/" in p for p in seen_paths)
        assert any("/" + "2" * 32 + "/" in p for p in seen_paths)
        assert any("/" + "4" * 32 + "/" in p for p in seen_paths)
        assert all("/" + "1" * 32 + "/" not in p for p in seen_paths)
    finally:
        set_hermes_home_override(None)
        server.shutdown()


# ---------------------------------------------------------------------------
# 5. 工具小毛病收口：memory 目标规范化与镜像一致、clarify {label, prompt}、压缩恢复防误猜
# ---------------------------------------------------------------------------

def test_memory_target_normalization_and_mirror_consistency(tmp_path, monkeypatch):
    """Studio 仅开启 user 画像、禁用 memory 笔记时：
    - 省略/None/空串/纯空白 target 以及批量 operations 均落 user，且外部镜像一律收到 "user"；
    - 显式传入已禁用的 target="memory" 严格拒绝，且触发 0 次外部镜像。
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = MemoryStore(memory_enabled=False, user_profile_enabled=True)
    store.load_from_disk()

    mirrored: list[tuple[str, str, str]] = []

    class _RecordingProvider:
        name = "test-mirror"

        def on_memory_write(self, action, target, content, **kw):
            mirrored.append((action, target, content))

    mgr = MemoryManager()
    mgr._providers = [_RecordingProvider()]
    fake_agent = SimpleNamespace(
        _memory_store=store,
        _memory_manager=mgr,
        _build_memory_write_metadata=lambda **kw: {},
    )
    ctx = InlineToolContext(effective_task_id="task-1")

    cases = [
        {"action": "add", "content": "偏好省略 target 的画像记录"},
        {"action": "add", "target": None, "content": "偏好 None target 的画像记录"},
        {"action": "add", "target": "", "content": "偏好空串 target 的画像记录"},
        {"action": "add", "target": "   ", "content": "偏好纯空白 target 的画像记录"},
    ]
    for args in cases:
        res = json.loads(inline_memory_exec(fake_agent, args, ctx))
        assert res["success"] is True
        assert res["target"] == "user"

    # 批量 operations 传纯空白 target 与省略 target：全部落 user 且每条操作镜像 target 均为 "user"
    res_batch_ws = json.loads(
        inline_memory_exec(
            fake_agent,
            {
                "target": "  ",
                "operations": [
                    {"action": "add", "content": "批量空白目标条目一"},
                    {"action": "add", "content": "批量空白目标条目二"},
                ],
            },
            ctx,
        )
    )
    assert res_batch_ws["success"] is True
    assert res_batch_ws["target"] == "user"

    res_batch_omit = json.loads(
        inline_memory_exec(
            fake_agent,
            {"operations": [{"action": "add", "content": "批量省略目标条目"}]},
            ctx,
        )
    )
    assert res_batch_omit["success"] is True
    assert res_batch_omit["target"] == "user"

    assert len(mirrored) == 7
    assert all(target == "user" for _, target, _ in mirrored)

    # 显式传入已禁用的 target="memory"（单条与批量）均严格拒绝且 0 次镜像
    mirrored.clear()
    res_explicit = json.loads(
        inline_memory_exec(fake_agent, {"action": "add", "target": "memory", "content": "单部作品临时角色"}, ctx)
    )
    assert res_explicit["success"] is False and "MEMORY.md" in res_explicit["error"]
    res_explicit_direct = json.loads(
        memory_tool(action="add", target="memory", content="单部作品临时角色", store=store)
    )
    assert res_explicit_direct["success"] is False and "MEMORY.md" in res_explicit_direct["error"]
    assert mirrored == []


def test_clarify_coerces_label_prompt_object_choices():
    """模型传入 {label, prompt} 选项对象时保留方案说明，不再丢弃 prompt 内容或报类型错误。"""
    normalized, error = _normalize_questions([
        {
            "question": "核心主线按哪套方案定？",
            "choices": [
                {"label": "方案一", "prompt": "事业线为主，最贴合已锁定的七成升级比例"},
                {"label": "方案二", "prompt": "命运悬疑为主，更贴合系统秘密线索"},
            ],
        }
    ])
    assert error is None
    assert normalized is not None
    assert normalized[0]["choices_offered"] == [
        "方案一：事业线为主，最贴合已锁定的七成升级比例",
        "方案二：命运悬疑为主，更贴合系统秘密线索",
    ]


def test_compaction_recovery_footer_warns_against_guessed_ordinals():
    """压缩恢复指引必须明确禁止把 1..N 消息序号猜成 around_message_id。"""
    footer = _build_recovery_footer("20261209_090049_c0f14c", 116)
    assert "session_search(query='<keywords>', session_id='20261209_090049_c0f14c')" in footer
    assert "around_message_id" in footer


def test_vision_route_prioritizes_official_multimodal_and_cross_site_failover(tmp_path):
    """即使账号默认主接入仍停在旧 codex2api responses 中转且混有纯文本 DeepSeek/GLM 模型，
    看图路由（_config / _sync_compression / _align_operator_config）均优先落到百炼/火山/Gemini 多模态 chat_completions 并建立跨站点备用链。"""
    worker_home = tmp_path / "studio-workers" / "studio-11223344556677889900"
    worker_home.mkdir(parents=True)
    tok = "tok-worker-vision-1234567890"
    inference = {
        "base_url": "http://127.0.0.1:38059/scope/" + "c" * 32 + "/v1",
        "token": tok,
        "model": "gpt-6.2-sol",
        "models": ["gpt-6.2-sol", "gpt-6.2-astra"],
        "api_mode": "responses",
        "operator_id": "studio-new-gpt",
        "site_id": "codex2api",
        "providers": [
            {
                "id": "provider-" + "1" * 24,
                "name": "百炼主力",
                "base_url": "http://127.0.0.1:38059/scope/" + "d" * 32 + "/v1",
                "token": tok,
                "model": "deepseek-v4.1-flash-1017",
                "models": ["deepseek-v4.1-flash-1017", "glm-5.3", "qwen3.8-flash"],
                "api_mode": "chat_completions",
                "operator_id": "studio-bailian",
                "site_id": "bailian",
            },
            {
                "id": "provider-" + "2" * 24,
                "name": "火山方舟",
                "base_url": "http://127.0.0.1:38059/scope/" + "e" * 32 + "/v1",
                "token": tok,
                "model": "doubao-seed-2-1-pro-260915",
                "models": ["doubao-seed-2-1-pro-260915"],
                "api_mode": "chat_completions",
                "operator_id": "doubao-ark",
                "site_id": "volcengine",
            },
            {
                "id": "provider-" + "3" * 24,
                "name": "Gemini",
                "base_url": "http://127.0.0.1:38059/scope/" + "f" * 32 + "/v1",
                "token": tok,
                "model": "gemini-3.8-flash",
                "models": ["gemini-3.8-flash", "gemini-3.1-flash-image"],
                "api_mode": "chat_completions",
                "operator_id": "studio-gemini-ok",
                "site_id": "site-easyncloud",
            },
        ],
    }
    validated = profiles._inference_route(inference)
    cfg = profiles._config(worker_home, validated)
    vision = cfg["auxiliary"]["vision"]

    # 1. 主看图路由跳过默认 codex2api responses 与同接入的纯文本 deepseek/glm-5.3，精准选中百炼 qwen3.8-flash 并默认关闭深度思考
    assert vision["model"] == "qwen3.8-flash"
    assert vision["api_mode"] == "chat_completions"
    assert vision["reasoning_effort"] == "none"
    assert vision["timeout"] == 45
    assert vision["max_tokens"] == 1200
    assert vision["transient_retries"] == 0

    # 2. 备用链跨站点依次落到火山 doubao-seed-2-1-pro-260915 与 Gemini gemini-3.8-flash（过滤掉生图专用 *-image）
    chain_models = [item["model"] for item in vision["fallback_chain"]]
    assert chain_models[:2] == ["doubao-seed-2-1-pro-260915", "gemini-3.8-flash"]
    assert "deepseek-v4.1-flash-1017" not in chain_models
    assert "glm-5.3" not in chain_models
    assert "gemini-3.1-flash-image" not in chain_models

    # 3. 运营 profile 对齐时同样移除旧固定 codex2api vision，且停用接入绝不重入
    op_home = tmp_path / "profiles" / "jubao-drama"
    op_home.mkdir(parents=True)
    import hermes_yaml as yaml
    op_cfg = {
        "model": {"provider": "studio-new-gpt", "default": "gpt-6.2-sol"},
        "providers": {
            "studio-new-gpt": {
                "base_url": "https://codex2api.xlbby.com/v1",
                "key_env": "K1",
                "api_mode": "codex_responses",
                "models": ["gpt-6.2-sol"],
            },
            "studio-bailian": {
                "base_url": "https://ws-flkygxofn4sqgc4d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                "key_env": "K2",
                "api_mode": "chat_completions",
                "models": ["deepseek-v4.1-flash-1017", "qwen3.8-flash"],
            },
            "doubao-ark": {
                "base_url": "https://ark.cn-beijing.volces.com/api/v3",
                "key_env": "K3",
                "api_mode": "chat_completions",
                "models": ["doubao-seed-2-1-pro-260915"],
            },
            "disabled-gemini": {
                "enabled": False,
                "base_url": "https://sub2.jubaohuyuxlb.com/v1",
                "key_env": "K4",
                "api_mode": "chat_completions",
                "models": ["gemini-3.8-flash"],
            },
        },
        "auxiliary": {
            "vision": {
                "provider": "studio-new-gpt",
                "model": "gpt-6.2-sol",
                "base_url": "https://codex2api.xlbby.com/v1",
                "key_env": "K1",
                "api_mode": "codex_responses",
                "timeout": 120,
                "fallback_chain": [],
            }
        },
    }
    (op_home / "config.yaml").write_text(yaml.safe_dump(op_cfg), encoding="utf-8")
    profiles._align_operator_config(op_home)
    aligned = yaml.safe_load((op_home / "config.yaml").read_text(encoding="utf-8"))
    op_vision = aligned["auxiliary"]["vision"]
    assert op_vision["provider"] == "studio-bailian"
    assert op_vision["model"] == "qwen3.8-flash"
    assert op_vision["reasoning_effort"] == "none"
    assert op_vision["max_tokens"] == 1200
    assert op_vision["timeout"] == 120  # 保留独立 timeout 控制项
    assert [row["provider"] for row in op_vision["fallback_chain"]] == ["doubao-ark", "studio-new-gpt"]
    assert all(row["provider"] != "disabled-gemini" for row in op_vision["fallback_chain"])

    # 4. vision_tools._aux_call_kwargs 透传配置的 max_tokens，且工作区 tool_scope 在所有会话中隐藏冗余看图工具防二次重复识图
    import tools.vision_tools as vt
    with patch.object(vt, "_cfg_auxiliary", return_value={"timeout": 45, "temperature": 0.1, "max_tokens": 1200}):
        v_kwargs = vt._aux_call_kwargs([{"role": "user", "content": "hi"}], "qwen3.8-flash", 120.0)
    assert v_kwargs["timeout"] == 45.0
    assert v_kwargs["max_tokens"] == 1200

    import importlib
    import sys
    sys.path.insert(0, str((Path(__file__).resolve().parents[2] / "extensions").resolve()))
    ts_mod = importlib.import_module("jubao-drama.tool_scope")
    sample_req = {
        "tools": [
            {"type": "function", "function": {"name": "vision_analyze"}},
            {"type": "function", "function": {"name": "video_analyze"}},
            {"type": "function", "function": {"name": "drama_agent_document"}},
            {"type": "function", "function": {"name": "image_generate"}},
        ]
    }
    filtered = ts_mod.llm_request(sample_req, session_id="sess-vision-dedup-test")
    assert filtered is not None
    kept_names = [t["function"]["name"] for t in filtered["request"]["tools"]]
    assert "vision_analyze" not in kept_names
    assert "video_analyze" not in kept_names
    assert "drama_agent_document" in kept_names
    assert "image_generate" in kept_names
