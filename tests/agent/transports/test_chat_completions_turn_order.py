"""Chat Completions 发送前轮次顺序归一化防回归测试（覆盖 Gemini 400 轮次校验）。"""

from agent.agent_runtime_helpers import drop_thinking_only_and_merge_users, normalize_chat_turn_order
from agent.transports.chat_completions import ChatCompletionsTransport


def _tool_call(cid="call_1", name="drama_agent_document", sig="sig_abc"):
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
        "extra_content": {"google": {"thought_signature": sig}},
    }


def test_clean_alternating_messages_return_same_object_for_prompt_cache():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "写第1集"},
        {"role": "assistant", "content": "正文", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
        {"role": "assistant", "content": "已保存"},
    ]
    assert normalize_chat_turn_order(msgs) is msgs


def test_adjacent_assistant_before_tool_call_merges_without_mutating_input():
    first = {"role": "assistant", "content": "过渡说明"}
    second = {"role": "assistant", "content": "第1集正文", "tool_calls": [_tool_call()], "reasoning_content": "思考"}
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "继续"},
        first,
        second,
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]

    wire = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", msgs)["messages"]
    assert [m["role"] for m in wire] == ["system", "user", "assistant", "tool"]
    assert wire[2]["content"] == "过渡说明\n第1集正文"
    assert wire[2]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig_abc"
    assert wire[2]["reasoning_content"] == "思考"
    # 绝不原地修改持久化历史 dict
    assert first == {"role": "assistant", "content": "过渡说明"}
    assert second["content"] == "第1集正文"


def test_cross_protocol_nudge_drop_collapses_newly_adjacent_assistants():
    nudge = "[Continue from where you left off]"
    msgs = [
        {"role": "user", "content": "开始写稿"},
        {"role": "assistant", "content": "前段说明"},
        {"role": "user", "content": nudge},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    cleaned = drop_thinking_only_and_merge_users(
        msgs, drop_codex_reasoning_items=True, drop_nudge_marker=nudge,
    )
    wire = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", cleaned)["messages"]
    assert [m["role"] for m in wire] == ["user", "assistant", "tool"]
    assert wire[1]["content"] == "前段说明"
    assert len(wire[1]["tool_calls"]) == 1


def test_shared_drop_thinking_preserves_anthropic_native_replay_blocks():
    """共享清理层不得合并相邻 assistant，避免 Anthropic 原生重放块覆盖并丢弃前一条正文。"""
    from agent.anthropic_message_convert import convert_messages_to_anthropic

    msgs = [
        {"role": "user", "content": "开始分析"},
        {"role": "assistant", "content": "前段重要结论"},
        {
            "role": "assistant",
            "content": "调用工具",
            "tool_calls": [_tool_call()],
            "anthropic_content_blocks": [
                {"type": "text", "text": "后段原生块"},
                {"type": "tool_use", "id": "call_1", "name": "drama_agent_document", "input": {}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    cleaned = drop_thinking_only_and_merge_users(msgs, drop_codex_reasoning_items=True)
    assert cleaned is msgs
    _, anthropic_msgs = convert_messages_to_anthropic(
        cleaned, base_url="https://api.anthropic.com", model="claude-opus-4-6"
    )
    rendered = str(anthropic_msgs)
    assert "前段重要结论" in rendered
    assert "后段原生块" in rendered
    assert "call_1" in rendered


def test_codex_responses_keeps_consecutive_assistants_untouched():
    msgs = [
        {"role": "user", "content": "开始"},
        {"role": "assistant", "content": "commentary"},
        {"role": "assistant", "content": "final"},
    ]
    wire = drop_thinking_only_and_merge_users(msgs, drop_codex_reasoning_items=False)
    assert wire is msgs


def test_mid_conversation_system_keeps_role_and_preserves_prefix_cache():
    """中段 system 保留原角色不降级，且追加后续工具调用时已发送前缀保持字节级一致。"""
    prefix = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "写稿"},
        {"role": "assistant", "content": "上一步回复"},
        {"role": "system", "content": "状态提示"},
    ]
    extended = [
        *prefix,
        {"role": "assistant", "content": "", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    wire_before = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", prefix)["messages"]
    wire_after = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", extended)["messages"]
    assert wire_after[: len(wire_before)] == wire_before
    assert wire_after[3] == {"role": "system", "content": "状态提示"}
    assert [m["role"] for m in wire_after] == ["system", "user", "assistant", "system", "user", "assistant", "tool"]
    assert normalize_chat_turn_order(wire_after) is wire_after


def test_single_pass_handles_assistant_system_assistant_text_and_tool_call():
    """单次归一化必须覆盖 assistant -> system -> assistant文本 -> assistant调用，且中转抽离 system 后依然合法并幂等。"""
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "写稿"},
        {"role": "assistant", "content": "第一段回复"},
        {"role": "system", "content": "系统提醒"},
        {"role": "assistant", "content": "过渡说明"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    wire = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", msgs)["messages"]
    assert [m["role"] for m in wire] == ["system", "user", "assistant", "system", "user", "assistant", "tool"]
    assert wire[3] == {"role": "system", "content": "系统提醒"}
    assert wire[5]["content"] == "过渡说明"
    assert len(wire[5]["tool_calls"]) == 1
    # 模拟中转把所有 system 抽到 systemInstruction 后的轮次：无连续 assistant，tool_calls 紧跟 user。
    non_system = [(m["role"], bool(m.get("tool_calls"))) for m in wire if m["role"] not in ("system", "developer")]
    assert non_system == [("user", False), ("assistant", False), ("user", False), ("assistant", True), ("tool", False)]
    assert normalize_chat_turn_order(wire) is wire


def test_leading_assistant_tool_call_gets_preceding_user_placeholder():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    wire = ChatCompletionsTransport().build_kwargs("gemini-4-hydrogen", msgs)["messages"]
    assert [m["role"] for m in wire] == ["system", "user", "assistant", "tool"]
    assert wire[1]["content"] == "[Conversation continues]"


def test_auxiliary_wire_prepare_chat_messages_normalizes_turn_order():
    from openai import OpenAI
    from agent.auxiliary_wire import prepare_chat_messages

    client = OpenAI(api_key="sk-test", base_url="https://example.com/v1")
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "过渡"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    prepared = prepare_chat_messages(client, {"model": "gemini-4-hydrogen", "messages": msgs})
    assert [m["role"] for m in prepared["messages"]] == ["system", "user", "assistant", "tool"]
    assert prepared["messages"][2]["content"] == "过渡"


def test_merge_whitespace_prev_with_list_content_and_shallow_copies_lists():
    """前一条 assistant 为纯空白字符串、后一条为列表内容与 reasoning_details 时不得丢弃内容，且浅拷贝不共享原列表。"""
    new_blocks = [{"type": "text", "text": "后段正文"}]
    new_details = [{"type": "thinking", "text": "思考明细"}]
    msgs = [
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "   "},
        {"role": "assistant", "content": new_blocks, "reasoning_details": new_details, "tool_calls": [_tool_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
    ]
    wire = normalize_chat_turn_order(msgs)
    assert [m["role"] for m in wire] == ["user", "assistant", "tool"]
    assert wire[1]["content"] == new_blocks and wire[1]["content"] is not new_blocks
    assert wire[1]["reasoning_details"] == new_details and wire[1]["reasoning_details"] is not new_details
    wire[1]["content"].append({"type": "text", "text": "mutated"})
    wire[1]["reasoning_details"].append({"type": "thinking", "text": "mutated"})
    assert len(new_blocks) == 1 and len(new_details) == 1
