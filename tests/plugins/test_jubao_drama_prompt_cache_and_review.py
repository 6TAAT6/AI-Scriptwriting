"""Wave 1 防回归守卫测试：
1. 静态创作规则冻结进系统提示词前缀，不再每轮重复塞入用户消息；
2. 连续 3 轮真实线上传输消息严格满足 Prompt Caching 前缀逐字符完全一致（`prefix(Turn N+1) == wire(Turn N)`），
   角色交替合法，动态状态仅在真实变化时增量注入，压缩与重启后自动衔接；
3. `_project_tools()` 只读投影缓存消除同回合重复解析/序列化，且多 Profile A→B→A 严格隔离；
4. `requirement_review.py` 审稿 payload 仅下发带行号 `evidence_catalog`（去双份正文），
   提示词与回执校验、段落回填及质量判定完全正常。
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import importlib
import json
from pathlib import Path
import shutil
import time
from types import SimpleNamespace

import pytest

from agent.system_prompt import build_system_prompt, invalidate_system_prompt
from agent.turn_context import build_api_messages, compose_user_api_content
from run_agent import AIAgent


SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"


@contextmanager
def profile_scope(home: Path):
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.terminal_scope import reset_terminal_scope, set_terminal_scope

    home_token = set_hermes_home_override(home)
    secret_token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
    terminal_token = set_terminal_scope({})
    try:
        yield
    finally:
        reset_terminal_scope(terminal_token)
        reset_secret_scope(secret_token)
        reset_hermes_home_override(home_token)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager

    homes = [tmp_path / "studio-cache-a", tmp_path / "studio-cache-b"]
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(homes[0]))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    previous = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    set_multiplex_active(True)
    modules = {}
    try:
        for home in homes:
            shutil.copytree(
                SOURCE,
                home / "plugins" / "jubao-drama",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            (home / "workspace").mkdir()
            (home / "attachments").mkdir()
            (home / "config.yaml").write_text(
                "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n"
                "  restricted: true\n  require_agent_invocation: true\n",
                encoding="utf-8",
            )
            with profile_scope(home):
                manager = get_plugin_manager()
                manager.discover_and_load()
                loaded = manager._plugins["jubao-drama"]
                assert loaded.error is None
                modules[home] = loaded.module
        yield homes, modules
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(previous)


def _web_envelope(body: str, *, agent: str = "gm3-1", operations: list | None = None) -> str:
    return (
        "【本轮语言偏好】\n简体中文\n"
        "【本轮创作能力】\n" + json.dumps({"agent": agent, "skills": []}, ensure_ascii=False)
        + "\n【本轮能力操作】\n" + json.dumps(operations if operations is not None else [], ensure_ascii=False)
        + "\n\n【用户本轮消息】\n" + body
    )


def _make_agent(session_id: str) -> AIAgent:
    agent = AIAgent(
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        model="test/model",
        provider="openrouter",
        platform="web",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
        session_id=session_id,
    )
    agent._current_turn_timestamp = time.time()
    return agent


def _assert_role_alternation(api_messages: list[dict]) -> None:
    """验证除首条 system 与合法 tool 结果外，严格遵守角色交替，绝不出现连续同角色消息。"""
    assert api_messages and api_messages[0]["role"] == "system"
    non_system = api_messages[1:]
    assert non_system[0]["role"] == "user"
    for prev, curr in zip(non_system, non_system[1:]):
        if prev["role"] == "user":
            assert curr["role"] == "assistant", (prev["role"], curr["role"])
        elif prev["role"] == "assistant":
            if prev.get("tool_calls"):
                assert curr["role"] == "tool", (prev["role"], curr["role"])
            else:
                assert curr["role"] == "user", (prev["role"], curr["role"])
        elif prev["role"] == "tool":
            assert curr["role"] in {"tool", "assistant"}, (prev["role"], curr["role"])


def _run_turn_wire(agent: AIAgent, messages: list[dict], *, user_text: str, session_id: str, system_prompt: str):
    """按真实 Hermes 运行时顺序执行 pre_llm_call -> api_content 盖章 -> build_api_messages（含 transform_api_messages）。"""
    from hermes_cli.lifecycle import invoke_hook

    user_msg = {"role": "user", "content": user_text}
    messages.append(user_msg)
    current_idx = len(messages) - 1
    results = invoke_hook(
        "pre_llm_call",
        session_id=session_id,
        user_message=user_text,
        conversation_history=list(messages),
        platform="web",
    )
    plugin_ctx = "\n\n".join(
        str(item["context"]) for item in results if isinstance(item, dict) and item.get("context")
    )
    composed = compose_user_api_content(user_msg["content"], "", plugin_ctx)
    if composed is not None:
        user_msg["api_content"] = composed

    wire, effective_system = build_api_messages(
        agent,
        messages,
        current_turn_user_idx=current_idx,
        ext_prefetch_cache="",
        plugin_user_context=plugin_ctx,
        moa_config=None,
        active_system_prompt=system_prompt,
    )
    return wire, effective_system, plugin_ctx, current_idx


def test_three_turn_prompt_cache_prefix_is_byte_identical_and_static_rules_frozen(runtime, monkeypatch):
    """硬守卫：连续 3 轮（含工具调用、动态设定/进度更新与无变化轮）线上传输历史前缀逐字符 100% 一致。"""
    monkeypatch.setattr(
        "agent.coding_context.build_coding_workspace_block",
        lambda cwd=None: "Workspace (snapshot at session start):\n- Root: /pinned",
    )
    homes, modules = runtime
    home = homes[0]
    with profile_scope(home):
        pkg = modules[home].__name__
        capsule_mod = importlib.import_module(pkg + ".capsule")
        story_bible = importlib.import_module(pkg + ".story_bible")
        creative_scope = importlib.import_module(pkg + ".creative_scope")
        docs_mod = importlib.import_module(pkg + ".agent_documents")

        sid = "cache-guard-3turns"
        agent = _make_agent(sid)
        frozen_system = build_system_prompt(agent)
        agent._cached_system_prompt = frozen_system

        # 静态规则必须已冻结进系统提示词前缀中。
        assert "## Plugin Context: jubao-drama.creative-rules" in frozen_system
        assert capsule_mod._RULES in frozen_system
        assert capsule_mod._PREFLIGHT_RULES in frozen_system

        messages: list[dict] = []

        # ── 第 1 轮：启用 gm3-1 并完成一次带 tool_calls / tool 结果的创作回合 ──
        u1_text = _web_envelope("写第1集剧本正文，主角叫林岚。", operations=[{"id": "gm3-1", "action": "enable"}])
        wire_t1_iter1, sys_t1, ctx_t1, idx_t1 = _run_turn_wire(
            agent, messages, user_text=u1_text, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t1_iter1)
        assert capsule_mod._CAPSULE_FULL_HEADER in ctx_t1
        assert capsule_mod._RULES not in ctx_t1, "静态使用规则严禁重复写入用户轮消息"
        assert capsule_mod._PREFLIGHT_RULES not in ctx_t1, "静态前置规则严禁重复写入用户轮消息"

        # 模拟第 1 轮内工具迭代：调用 skill_view 与 drama_agent_document(save)
        large_skill_payload = json.dumps({"success": True, "content": "技能正文" * 800}, ensure_ascii=False)
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc_skill_1", "type": "function", "function": {"name": "skill_view", "arguments": '{"name":"jubao-drama:jubao-agent-gm3-1"}'}}],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": "tc_skill_1",
            "tool_name": "skill_view",
            "content": large_skill_payload,
        })
        wire_t1_iter2, _sys_t1_i2 = build_api_messages(
            agent,
            messages,
            current_turn_user_idx=idx_t1,
            ext_prefetch_cache="",
            plugin_user_context=ctx_t1,
            moa_config=None,
            active_system_prompt=frozen_system,
        )
        _assert_role_alternation(wire_t1_iter2)
        # 同回合第 2 次迭代前缀必须与第 1 次迭代逐字节完全一致。
        assert json.dumps(wire_t1_iter2[: len(wire_t1_iter1)], ensure_ascii=False) == json.dumps(wire_t1_iter1, ensure_ascii=False)

        # 保存真实第 1 集稿件，使第 2 轮“当前进度”发生真实变化，同时向设定库写入人物设定。
        ep1 = "第1集\n\n1-1场 书房 夜 内\n\n人物：林岚\n\n△" + "林岚推门。" * 260
        docs_mod.document_action({"action": "save", "kind": "script", "name": "第01集 剧本正文", "content": ep1}, sid)
        story_bible.apply_changes(
            creative_scope.scope_for(sid),
            [{"op": "add", "category": "character", "name": "林岚", "content": "女主，冷静果断的调查记者"}],
            actor="user",
            session_id=sid,
            allow_core=True,
        )
        messages.append({"role": "assistant", "content": ep1})
        wire_t1_final, _ = build_api_messages(
            agent,
            messages,
            current_turn_user_idx=idx_t1,
            ext_prefetch_cache="",
            plugin_user_context=ctx_t1,
            moa_config=None,
            active_system_prompt=frozen_system,
        )

        # ── 第 2 轮：状态发生真实变更（设定库 + 当前进度更新） ──
        u2_text = _web_envelope("继续写第2集，让林岚去码头找线索。")
        wire_t2, sys_t2, ctx_t2, idx_t2 = _run_turn_wire(
            agent, messages, user_text=u2_text, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t2)
        assert sys_t2 == sys_t1 == frozen_system
        # 硬断言：第 2 轮发给模型的完整历史前缀与第 1 轮线上字节 100% 逐字符一致！
        assert json.dumps(wire_t2[: len(wire_t1_final)], ensure_ascii=False) == json.dumps(wire_t1_final, ensure_ascii=False)
        # 第 2 轮用户消息仅包含轻量变更增量（含新增设定与进度，不重复未变化的要求清单与静态规则）。
        assert capsule_mod._CAPSULE_DELTA_HEADER in ctx_t2
        assert "二、设定库" in ctx_t2 and "林岚" in ctx_t2
        assert "三、当前进度" in ctx_t2 and "第01集 剧本正文" in ctx_t2
        assert "一、要求清单" not in ctx_t2, "未变化的要求清单不应在第 2 轮重复注入"
        assert capsule_mod._RULES not in ctx_t2 and capsule_mod._PREFLIGHT_RULES not in ctx_t2

        messages.append({"role": "assistant", "content": "第2集\n\n2-1场 码头 夜 外\n\n△林岚抵达码头。"})
        wire_t2_final, _ = build_api_messages(
            agent,
            messages,
            current_turn_user_idx=idx_t2,
            ext_prefetch_cache="",
            plugin_user_context=ctx_t2,
            moa_config=None,
            active_system_prompt=frozen_system,
        )

        # ── 第 3 轮：动态状态无变化，且模拟进程重启清空内存快照缓存（验证冷恢复解析同样精确） ──
        with capsule_mod._CACHE_LOCK:
            capsule_mod._CAPSULE_SNAPSHOT_CACHE.clear()
        u3_text = _web_envelope("林岚这一场的台词节奏不错，解释一下伏笔。")
        wire_t3, sys_t3, ctx_t3, _idx_t3 = _run_turn_wire(
            agent, messages, user_text=u3_text, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t3)
        assert sys_t3 == sys_t2 == sys_t1 == frozen_system
        # 硬断言：第 3 轮历史前缀（System + 第 1..2 轮全部消息）与第 2 轮对应线上字节 100% 逐字符一致！
        assert json.dumps(wire_t3[: len(wire_t2_final)], ensure_ascii=False) == json.dumps(wire_t2_final, ensure_ascii=False)
        # 第 3 轮状态无变化时，不应注入任何多余胶囊文本。
        assert ctx_t3 == "", f"动态状态未变化时应零注入，实际收到：{ctx_t3!r}"

        # ── 第 4 轮：启用再停用 content-compliance，前缀持续稳定且停用后准确下发撤销增量 ──
        messages.append({"role": "assistant", "content": "伏笔在于信封邮戳时间。"})
        wire_t3_final, _ = build_api_messages(
            agent,
            messages,
            current_turn_user_idx=_idx_t3,
            ext_prefetch_cache="",
            plugin_user_context=ctx_t3,
            moa_config=None,
            active_system_prompt=frozen_system,
        )
        u4_on = _web_envelope("审核这段内容。", operations=[{"id": "content-compliance", "action": "enable"}])
        wire_t4_on, _sys_t4_on, ctx_t4_on, idx_t4_on = _run_turn_wire(
            agent, messages, user_text=u4_on, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t4_on)
        assert json.dumps(wire_t4_on[: len(wire_t3_final)], ensure_ascii=False) == json.dumps(wire_t3_final, ensure_ascii=False)
        assert "漫剧剧本内容合规审核规范" in ctx_t4_on
        messages.append({"role": "assistant", "content": "审核完成。"})
        wire_t4_on_final, _ = build_api_messages(
            agent,
            messages,
            current_turn_user_idx=idx_t4_on,
            ext_prefetch_cache="",
            plugin_user_context=ctx_t4_on,
            moa_config=None,
            active_system_prompt=frozen_system,
        )
        u5_off = _web_envelope("继续正常创作。", operations=[{"id": "content-compliance", "action": "disable"}])
        wire_t5_off, _sys_t5_off, ctx_t5_off, _idx_t5_off = _run_turn_wire(
            agent, messages, user_text=u5_off, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t5_off)
        assert json.dumps(wire_t5_off[: len(wire_t4_on_final)], ensure_ascii=False) == json.dumps(wire_t4_on_final, ensure_ascii=False)
        assert "已停用：内容合规审核专项技能" in ctx_t5_off
        assert "漫剧剧本内容合规审核规范" not in ctx_t5_off

        # ── 第 6 轮：模拟上下文压缩后自动重新注入完整动态胶囊，且摘要行清理旧要求清单 ──
        compacted_history = [
            {
                "role": "user",
                "content": (
                    "[CONTEXT COMPACTION SUMMARY]\n前情提要。\n\n"
                    "## Persistent User Requirements\n"
                    "<!-- hermes-persistent-user-requirements:v1 -->\n- 旧要求\n"
                ),
                "_compressed_summary": True,
            },
            {"role": "assistant", "content": "已承接前情摘要。"},
        ]
        u6_text = _web_envelope("继续写第3集。")
        wire_t6, _sys_t6, ctx_t6, _idx_t6 = _run_turn_wire(
            agent, compacted_history, user_text=u6_text, session_id=sid, system_prompt=frozen_system
        )
        _assert_role_alternation(wire_t6)
        assert capsule_mod._CAPSULE_FULL_HEADER in ctx_t6, "压缩边界后的首轮必须补回完整动态胶囊"
        assert "林岚" in ctx_t6 and "第01集 剧本正文" in ctx_t6
        assert "Persistent User Requirements" not in wire_t6[1]["content"]


def test_project_tools_cache_eliminates_repeat_parsing_and_isolates_profiles(runtime, monkeypatch):
    """`_project_tools()` 对已投影历史大结果命中只读缓存，避免反复反序列化；重复 skill 仍折叠且 A→B→A 隔离。"""
    homes, modules = runtime
    hygiene = importlib.import_module(modules[homes[0]].__name__ + ".context_hygiene")

    with hygiene._LOCK:
        hygiene._TOOL_PROJECTION_CACHE.clear()

    big_project_json = json.dumps(
        {
            "ok": True,
            "project": {
                "id": "p1",
                "title": "大项目",
                "mode": "full",
                "agent_id": "oa6-1",
                "stage": "M2B",
                "region": "中国",
                "language": "chinese",
                "revision": 3,
                "generation_revision": 2,
                "outline_batch_size": 4,
                "script_batch_size": 2,
                "updated_at": 1.0,
                "request": "改编原稿",
                "source": {"name": "原稿.docx", "content": "原稿正文" * 2000, "content_hash": "h1"},
                "outline_batches": [],
                "script_batches": [],
                "reviews": [],
                "exports": [],
                "archives": [],
            },
        },
        ensure_ascii=False,
    )
    big_doc_json = json.dumps(
        {
            "ok": True,
            "document": {"id": "d1", "name": "第1集", "kind": "script"},
            "quality_check": {
                "status": "pass",
                "checks": [{"id": "c1", "status": "pass", "evidence": "超长证据" * 500}],
            },
        },
        ensure_ascii=False,
    )
    big_skill_json = json.dumps({"success": True, "content": "完整技能规范" * 600}, ensure_ascii=False)

    def _build_rows():
        return [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c_proj", "function": {"name": "drama_project_status", "arguments": '{"project_id":"p1"}'}},
                    {"id": "c_doc", "function": {"name": "drama_agent_document", "arguments": '{"action":"save"}'}},
                    {"id": "c_sk1", "function": {"name": "skill_view", "arguments": '{"name":"jubao-drama:jubao-agent-gm3-1"}'}},
                    {"id": "c_sk2", "function": {"name": "skill_view", "arguments": '{"name":"jubao-drama:jubao-agent-gm3-1"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "c_proj", "content": big_project_json},
            {"role": "tool", "tool_call_id": "c_doc", "content": big_doc_json},
            {"role": "tool", "tool_call_id": "c_sk1", "content": big_skill_json},
            {"role": "tool", "tool_call_id": "c_sk2", "content": big_skill_json},
        ]

    compute_calls = 0
    orig_compute = hygiene._compute_tool_projection

    def _counted_compute(*args, **kwargs):
        nonlocal compute_calls
        compute_calls += 1
        return orig_compute(*args, **kwargs)

    monkeypatch.setattr(hygiene, "_compute_tool_projection", _counted_compute)

    # Profile A：首次投影计算 4 条；连续再次调用全部命中只读缓存（0 次重算），且结果完全一致。
    with profile_scope(homes[0]):
        rows_a1 = _build_rows()
        hygiene._project_tools(rows_a1)
        assert compute_calls == 4
        assert "原稿正文" not in rows_a1[1]["content"]
        assert "超长证据" not in rows_a1[2]["content"]
        assert rows_a1[3]["content"] == big_skill_json
        assert rows_a1[4]["content"] == hygiene._DUPLICATE_SKILL

        rows_a2 = _build_rows()
        hygiene._project_tools(rows_a2)
        assert compute_calls == 4, "同一回合重复迭代应 100% 命中只读投影缓存"
        assert rows_a2 == rows_a1

    # Profile B：切换账号后不得借用 Profile A 缓存；再切回 A 仍命中 A 自身缓存。
    with profile_scope(homes[1]):
        rows_b = _build_rows()
        hygiene._project_tools(rows_b)
        assert compute_calls == 8, "不同 Profile 必须隔离缓存键，不得跨账号复用"

    with profile_scope(homes[0]):
        rows_a3 = _build_rows()
        hygiene._project_tools(rows_a3)
        assert compute_calls == 8, "切回 Profile A 仍命中独立缓存"


def test_system_prompt_rules_skip_subagents_and_own_protocol_rebuilds(runtime):
    """子代理与已识别自带协议会话在系统提示词重建时跳过通用剧本静态规则。"""
    from agent.delegation_context import delegated_child_context

    homes, modules = runtime
    home = homes[0]
    with profile_scope(home):
        pkg = modules[home].__name__
        capsule_mod = importlib.import_module(pkg + ".capsule")
        profiles = importlib.import_module(pkg + ".agent_profiles")

        assert capsule_mod._RULES in capsule_mod.system_prompt_rules({"session_id": "new-main", "platform": "web"})
        assert capsule_mod.system_prompt_rules({"session_id": "sub-1", "platform": "subagent"}) == ""
        with delegated_child_context("sub-ctx"):
            assert capsule_mod.system_prompt_rules({"session_id": "sub-ctx", "platform": "web"}) == ""
            assert capsule_mod.CreativeCapsule(None)._context("分析", "sub-ctx", "", []) == {"context": capsule_mod._CHILD_RULES}

        profiles.activate_agent("vee-rebuilt", "vee-2-1")
        assert capsule_mod.system_prompt_rules({"session_id": "vee-rebuilt", "platform": "web"}) == ""


def test_requirement_review_drops_duplicate_manuscript_and_preserves_catalog_quality(runtime):
    """审稿 payload 不再携带冗余 `manuscript`（只发按行编号的 `evidence_catalog`），行号回填与质量核验全通过。"""
    homes, modules = runtime
    home = homes[0]
    with profile_scope(home):
        review_mod = importlib.import_module(modules[home].__name__ + ".requirement_review")

        captured = []

        class _FakeReviewLlm:
            def complete_structured(self, *, instructions, input, json_schema, **kwargs):
                payload = json.loads(input[0]["text"])
                captured.append({"instructions": instructions, "payload": payload, "schema": json_schema})
                req_ids = [row["id"] for row in payload["requirements"]]
                # 针对每条要求引用 evidence_catalog 中的真实行号（例如 P00004）
                target_id = next(
                    row["id"] for row in payload["evidence_catalog"] if "五百万" in row["text"]
                )
                checks = [
                    {
                        "requirement_id": rid,
                        "status": "pass",
                        "evidence": target_id,
                        "reason": f"已在 {target_id} 核对到“{payload['evidence_catalog'][-1]['text']}”，符合要求。",
                        "suggestion": "",
                    }
                    for rid in req_ids
                ]
                return SimpleNamespace(
                    text=json.dumps({"checks": checks}, ensure_ascii=False),
                    parsed={"checks": checks},
                )

        content = (
            "<p>第1集</p>\n"
            "1-1场  会议室  日  内\n"
            "人物：林岚、沈舟\n"
            "△沈舟签下协议，将注资改为五百万元，并把合同推到林岚面前。\n"
            "林岚：五百万元注资到位，今晚我们就启动调查。\n"
        )
        contract = {
            "session_id": "review-dedupe-sess",
            "turn_id": "t-review-1",
            "revision": 3,
            "source": {"original_text": "把注资金额从一千万改为五百万，且不要修仙设定。"},
            "current_task": {"output_kind": "script"},
            "settings": {"region": "中国"},
            "market_hints": [],
            "active_requirements": [
                {
                    "id": "req-amount",
                    "kind": "plot",
                    "origin": "user_message",
                    "status": "active",
                    "quote": "把注资金额从一千万改为五百万",
                    "value": "把注资金额从一千万改为五百万",
                },
                {
                    "id": "req-bible",
                    "kind": "story_bible_consistency",
                    "origin": "story_bible",
                    "status": "active",
                    "value": {"characters": ["林岚", "沈舟"]},
                },
            ],
        }

        result = review_mod.semantic_review(
            _FakeReviewLlm(),
            content,
            "script",
            contract,
            contract["active_requirements"],
            source_evidence=[],
            objective_evidence={"episodes": 1},
        )

        assert result["status"] == "pass", result
        assert result["performed"] is True
        assert result["evidence_scope"] == "visible_manuscript"
        assert result["contract_revision"] == 3
        assert result["receipt_id"]
        assert len(result["checks"]) == 2
        # 段落编号必须被程序准确回填为原句（非裸编号）。
        for row in result["checks"]:
            assert row["status"] == "pass"
            assert "五百万" in row["evidence"]
            assert not row["evidence"].startswith("P0")

        # 核心断言：所有分组审稿请求均彻底移除冗余 `manuscript` 字段，仅传按行编号的 `evidence_catalog`。
        assert len(captured) == 2  # ordinary + story_bible_consistency
        for call in captured:
            assert "manuscript" not in call["payload"], "审稿 payload 不得再发送双份冗余 manuscript 正文"
            assert "evidence_catalog" in call["payload"] and len(call["payload"]["evidence_catalog"]) == 5
            assert call["payload"]["evidence_catalog"][0] == {"id": "P00001", "text": "第1集"}
            assert "evidence_catalog" in call["instructions"]
            assert "manuscript已去除" not in call["instructions"]
