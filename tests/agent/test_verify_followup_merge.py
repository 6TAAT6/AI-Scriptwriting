"""核验 pre_verify 续跳后的工具跳折叠行为：空工具跳、持久化过渡语元数据、推理字段与图片载荷保护。"""

from __future__ import annotations

import copy
from pathlib import Path

from agent.agent_runtime_helpers import repair_message_sequence
from agent.message_metadata import VERIFY_FOLLOWUP_PRESERVE_PRIOR_KEY
from hermes_state import SessionDB


def _tool_call(call_id: str, sig: str) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "drama_agent_document",
            "arguments": '{"action":"save","kind":"outline","from_reply":true}',
        },
        "extra_content": {"google": {"thought_signature": sig}},
    }


def test_blank_and_empty_block_tool_followup_preserves_text_api_bytes_and_reasoning():
    """空文本/None/空白文本块工具跳折叠时，保留前文与 api_content 原字节、合并两跳推理字段与独立预期签名。"""
    expected_sig = "sig-gemini-exact-keep-001"
    raw_prev_content = "  第1集 灵堂退婚\n\n完整正文内容  "
    raw_api_bytes = "  第1集 灵堂退婚\n\n完整正文内容  "

    for blank_payload in (
        None,
        "",
        "   \n\t ",
        [{"type": "text", "text": "  \n "}],
        [{"type": "output_text", "text": ""}],
    ):
        prev_msg = {
            "role": "assistant",
            "content": raw_prev_content,
            "api_content": raw_api_bytes,
            "finish_reason": "verify_hook_continue",
            "reasoning": "reasoning-A",
            "reasoning_content": "rc-A",
            "reasoning_details": [{"type": "thought", "id": "r-a", "signature": "sig-a"}],
        }
        followup_msg = {
            "role": "assistant",
            "content": blank_payload,
            "tool_calls": [_tool_call("call_save_1", expected_sig)],
            "finish_reason": "tool_calls",
            "reasoning": "reasoning-B",
            "reasoning_content": "rc-B",
            "reasoning_details": [{"type": "thought", "id": "r-b", "signature": "sig-b"}],
        }
        messages = [
            {"role": "user", "content": "请写第1集细纲并保存"},
            prev_msg,
            followup_msg,
            {"role": "tool", "tool_call_id": "call_save_1", "name": "drama_agent_document", "content": '{"ok":true}'},
            {"role": "assistant", "content": "已保存第1集细纲。", "finish_reason": "stop"},
        ]

        repairs = repair_message_sequence(None, messages)
        assert repairs == 1, blank_payload
        assert len(messages) == 4
        merged = messages[1]
        # 前跳正文与 api_content 原字节完全不动（无 strip、不破坏缓存字节）。
        assert merged["content"] == raw_prev_content
        assert merged["api_content"] == raw_api_bytes
        assert merged["finish_reason"] == "tool_calls"
        # 两跳推理字段与有序签名明细全部保留。
        assert "reasoning-A" in merged["reasoning"] and "reasoning-B" in merged["reasoning"]
        assert "rc-A" in merged["reasoning_content"] and "rc-B" in merged["reasoning_content"]
        assert [d["id"] for d in merged["reasoning_details"]] == ["r-a", "r-b"]
        # 独立期望值比对 Gemini 嵌套签名（绝不与输入共享引用）。
        assert merged["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-gemini-exact-keep-001"


def test_image_block_and_real_text_rewrite_are_never_dropped_as_blank():
    """仅含图片块的列表和非空重答绝不当成空工具跳丢弃；真实非空重答仍保留 #65919 覆盖语义。"""
    img_blocks = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]
    img_msgs = [
        {"role": "user", "content": "核验图片"},
        {"role": "assistant", "content": "初稿说明", "finish_reason": "verify_hook_continue"},
        {
            "role": "assistant",
            "content": copy.deepcopy(img_blocks),
            "tool_calls": [_tool_call("call_img_1", "sig-img")],
            "finish_reason": "tool_calls",
        },
        {"role": "tool", "tool_call_id": "call_img_1", "name": "drama_agent_document", "content": '{"ok":true}'},
    ]
    assert repair_message_sequence(None, img_msgs) == 1
    assert len(img_msgs) == 3
    # 图片块必须保留，不得被折叠丢弃。
    assert img_msgs[1]["content"] == img_blocks

    # 普通非空文本重答（无 preserve_prior_verify_content 元数据）：保持 #65919 替代覆盖语义。
    text_rewrite_msgs = [
        {"role": "user", "content": "回答问题"},
        {"role": "assistant", "content": "旧草稿回答", "finish_reason": "verify_hook_continue"},
        {"role": "assistant", "content": "核验后的最终回答", "finish_reason": "stop"},
    ]
    assert repair_message_sequence(None, text_rewrite_msgs) == 1
    assert len(text_rewrite_msgs) == 2
    assert text_rewrite_msgs[1]["content"] == "核验后的最终回答"

    # 带非空文本块列表且无保留元数据时，同样不误并。
    nonempty_list_msgs = [
        {"role": "user", "content": "重写并保存"},
        {"role": "assistant", "content": "旧草稿", "finish_reason": "verify_hook_continue"},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "完整重写后的新版正文"}],
            "tool_calls": [_tool_call("call_rw_1", "sig-rw")],
            "finish_reason": "tool_calls",
        },
        {"role": "tool", "tool_call_id": "call_rw_1", "name": "drama_agent_document", "content": '{"ok":true}'},
    ]
    assert repair_message_sequence(None, nonempty_list_msgs) == 1
    assert nonempty_list_msgs[1]["content"] == [{"type": "text", "text": "完整重写后的新版正文"}]


def test_session_db_reload_preserves_prior_manuscript_for_marked_transition_followup(tmp_path: Path):
    """经 SessionDB 持久化并重载后，空跳与过渡语工具跳均保留前文、完整推理字段与工具调用 UID 配对，且元数据不发往模型。"""
    from agent.message_metadata import TOOL_CALL_UID, TOOL_CALL_UIDS, without_persistence_fields
    from agent.agent_runtime_helpers import normalize_chat_turn_order

    db = SessionDB(tmp_path / "state.db")
    try:
        for sid, followup_content, mark_meta in (
            ("sess-blank-reload", "", False),
            ("sess-transition-reload", "好的，现在为您保存第1集细纲。", True),
        ):
            db.create_session(sid, source="studio", model="gemini-4-hydrogen")
            full_outline = "第1集 灵堂退婚\n\n" + "林晚在灵堂拒签转让协议并拿出旧铜钥匙追查三年前冷库失火真相。" * 16
            call_uid = f"uid-{sid}-save-1"
            db.append_messages_batch(
                sid,
                [
                    {"role": "user", "content": "请写第1集细纲并保存"},
                    {
                        "role": "assistant", "content": full_outline, "finish_reason": "verify_hook_continue",
                        "reasoning": "plan-A", "reasoning_content": "think-A",
                        "reasoning_details": [{"type": "thought", "id": "d-a"}],
                    },
                    {
                        "role": "assistant", "content": followup_content,
                        "tool_calls": [_tool_call("call_tr_1", "sig-transition-keep")],
                        TOOL_CALL_UIDS: {"call_tr_1": call_uid},
                        "finish_reason": "tool_calls",
                        "reasoning": "plan-B", "reasoning_content": "think-B",
                        "reasoning_details": [{"type": "thought", "id": "d-b"}],
                    },
                    {
                        "role": "tool", "tool_call_id": "call_tr_1", "tool_name": "drama_agent_document",
                        TOOL_CALL_UID: call_uid, "content": '{"ok":true}',
                    },
                    {"role": "assistant", "content": "已保存第1集细纲。", "finish_reason": "stop"},
                ],
            )
            if mark_meta:
                stored_rows = db.get_messages(sid)
                tool_row = next(r for r in stored_rows if r.get("role") == "assistant" and r.get("finish_reason") == "tool_calls")
                assert db.merge_message_display_metadata(int(tool_row["id"]), {VERIFY_FOLLOWUP_PRESERVE_PRIOR_KEY: True}) is True

            model_history, display_history = db.get_resume_conversations(sid)
            if mark_meta:
                assert any("好的，现在为您保存第1集细纲。" in str(m.get("content") or "") for m in display_history)
            assert any("林晚在灵堂拒签转让协议" in str(m.get("content") or "") for m in display_history)

            assistants = [m for m in model_history if m.get("role") == "assistant"]
            tools = [m for m in model_history if m.get("role") == "tool"]
            assert len(assistants) == 2 and len(tools) == 1
            merged = assistants[0]
            assert merged["content"] == full_outline
            assert merged["finish_reason"] == "tool_calls"
            assert merged["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-transition-keep"
            assert "think-A" in merged["reasoning_content"] and "think-B" in merged["reasoning_content"]
            assert [d["id"] for d in merged["reasoning_details"]] == ["d-a", "d-b"]
            # 阻断9：调用侧 TOOL_CALL_UIDS 必须完整保留且与 tool 结果侧 TOOL_CALL_UID 严格一致。
            assert merged.get(TOOL_CALL_UIDS) == {"call_tr_1": call_uid}, merged
            assert tools[0].get(TOOL_CALL_UID) == call_uid, tools[0]

            # 发往模型的清理副本中不含 display_metadata / 内部 UID 且角色顺序合法。
            wire_messages = normalize_chat_turn_order([dict(without_persistence_fields(m)) for m in model_history])
            assert all("display_metadata" not in m and TOOL_CALL_UIDS not in m for m in wire_messages)
            assert wire_messages[1]["role"] == "assistant" and wire_messages[1]["content"] == full_outline
            assert wire_messages[2]["role"] == "tool" and wire_messages[2]["tool_call_id"] == "call_tr_1"
    finally:
        db.close()
