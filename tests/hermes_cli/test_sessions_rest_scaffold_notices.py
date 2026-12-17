"""REST session transcripts must not ship untyped gateway scaffold notices as user rows.

A ``[System: …]`` ``role=user`` row persisted without a ``display_kind`` is model-facing
recovery scaffolding (e.g. the stream-timeout nudge appended by the turn-truncation path).
The gateway's own history projection (``tui_gateway.session_history._history_to_messages``)
drops these rows, but this REST projection feeds the Desktop's transcript prefetch, which
addresses VISIBLE user rows by durable row id — and a scaffold row can never resolve as a
rewind/regenerate target (the gateway truncation resolver refuses it fail-closed), so
shipping it as a user row dead-ends every retry.  Typed notices (``model_switch``, …) must
keep flowing: the Desktop renders them as timeline rows.

A stored ``role=user`` ``display_kind=steer`` row must ship the user's own words as
``display_content`` (the same unwrap ``session.resume`` applies) — marker-wrapped content
never pairs with the optimistic plain-text copy, so Desktop renders the correction twice
and reorders it (#121978).
"""

from hermes_cli.web_routers.sessions import _project_for_display


def test_rest_projection_hides_untyped_gateway_notices_and_keeps_typed_ones():
    messages = [
        {"role": "user", "id": 1, "content": "hello", "timestamp": 1.0},
        {
            "role": "user",
            "id": 2,
            "content": (
                "[System: Your previous tool call (terminal) was too large and the stream "
                "timed out before it could be delivered. Do NOT retry the same tool call "
                "with the same large content.]"
            ),
            "timestamp": 2.0,
        },
        {
            "role": "user",
            "id": 3,
            "content": "[System: The active model for this chat has changed to example.]",
            "display_kind": "model_switch",
            "timestamp": 3.0,
        },
        {"role": "assistant", "id": 4, "content": "ok", "timestamp": 4.0},
    ]

    projected = _project_for_display(messages)
    by_id = {message["id"]: message for message in projected}

    # No row is dropped: offsets/counts stay stable for pagination and "Show earlier".
    assert len(projected) == len(messages)
    # The untyped scaffold notice is hidden (the Desktop collapses `hidden` rows).
    assert by_id[2]["display_kind"] == "hidden"
    # A human user row and a typed timeline notice remain untouched.
    assert by_id[1].get("display_kind") is None
    assert by_id[3].get("display_kind") == "model_switch"
    # The payload itself is preserved — only the display kind is added.
    assert by_id[2]["content"] == messages[1]["content"]
    # Input rows are not mutated in place.
    assert "display_kind" not in messages[1]


def test_rest_projection_still_projects_compaction_summaries():
    from agent.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY

    summary = {
        "role": "user",
        "id": 10,
        "content": "[CONTEXT COMPACTION — REFERENCE ONLY] earlier turns were compacted",
        "timestamp": 5.0,
        COMPRESSED_SUMMARY_METADATA_KEY: True,
    }

    projected = _project_for_display([summary])

    assert len(projected) == 1
    # A pure handoff compacts to `hidden` — the pre-existing behavior this edit sits in.
    assert projected[0]["display_kind"] == "hidden"


def test_rest_projection_unwraps_steer_rows_for_display():
    """A stored steer row displays the user's words, not the marker wrapper (#121978).

    The gateway's session.resume projection unwraps the model-facing steer markers; the
    REST projection must agree, or the persisted row ships marker-wrapped and never pairs
    with the optimistic plain-text copy Desktop already holds.
    """
    from agent.prompt_builder import STEER_MARKER_CLOSE, STEER_MARKER_OPEN

    steer_row = {
        "role": "user",
        "id": 21,
        "content": f"{STEER_MARKER_OPEN}\nfocus on the parser bug\n{STEER_MARKER_CLOSE}",
        "display_kind": "steer",
        "timestamp": 6.0,
    }
    plain_row = {"role": "user", "id": 22, "content": "unrelated text", "timestamp": 7.0}

    projected = _project_for_display([steer_row, plain_row])

    assert len(projected) == 2  # no row dropped: pagination offsets stay stable
    by_id = {message["id"]: message for message in projected}
    # The steer row ships its own words as display_content; the marker wrapper stays in
    # `content` for export/inspection consumers.
    assert by_id[21]["display_content"] == "focus on the parser bug"
    assert by_id[21]["content"] == steer_row["content"]
    assert by_id[21]["display_kind"] == "steer"
    # A plain user row is untouched — no display_content sidecar.
    assert "display_content" not in by_id[22]
    # Input rows are not mutated in place.
    assert "display_content" not in steer_row


def test_rest_projection_keeps_steer_row_without_marker_as_is():
    """A steer row whose content lost the marker wrapper (legacy persistence) falls through
    to the normal path instead of emitting an empty display_content."""
    steer_row = {"role": "user", "id": 31, "content": "plain legacy text", "display_kind": "steer",
                 "timestamp": 8.0}

    projected = _project_for_display([steer_row])

    assert len(projected) == 1
    assert "display_content" not in projected[0]
    assert projected[0]["content"] == "plain legacy text"


def test_rest_projection_unwraps_merged_model_switch_user_turn_without_hiding():
    """基于真实 _merge_consecutive_users 分段边界验证全方向混合合并、尾部引用保留、纯标记隐藏与 CRLF 兼容。"""
    from agent.agent_runtime_helpers import _merge_consecutive_users
    from hermes_state_common import _shape_preview

    switch_full = (
        "[System: The active model for this chat has changed to gemini-4-hydrogen via provider studio-model-secret. "
        "From this point forward, use this runtime metadata when answering questions about what model/provider is active.]"
    )
    switch_short = "[System: The active model for this chat has changed to gpt-6.1-sol.]"
    recovery_scaffold = (
        "[System: Your previous tool call (terminal) was too large and the stream timed out before it could be delivered.]"
    )
    studio_a = (
        "【本轮语言偏好】\n仅中文\n"
        "【本轮创作能力】\n{\"agent\":\"gm3-1\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"gm3-1\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n未获回复的第一句"
    )
    studio_b = (
        "【本轮语言偏好】\n仅中文\n"
        "【本轮创作能力】\n{\"agent\":\"novel-1-0\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"novel-1-0\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n把第41—60章章纲保存成文件。"
    )
    incomplete_b = "【本轮语言偏好】\n仅中文\n【本轮能力操作】\n[{\"id\":\"novel-1-0\",\"action\":\"enable\"}]"
    tail_quote = (
        "【本轮语言偏好】\n仅中文\n【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请帮我看末尾这行：\n\n[System: The active model for this chat has changed to quoted-tail.]"
    )

    def _merged_row(row_id: int, *rows):
        merged, _ = _merge_consecutive_users([dict(r) for r in rows])
        assert len(merged) == 1
        row = dict(merged[0])
        row["id"] = row_id
        row["timestamp"] = float(row_id)
        return row

    sw_row = {"role": "user", "display_kind": "model_switch", "content": switch_full}
    scaffold_row = {"role": "user", "content": recovery_scaffold}

    rows = [
        _merged_row(41, sw_row, {"role": "user", "content": studio_b}),
        _merged_row(42, {"role": "user", "content": studio_a}, sw_row, {"role": "user", "content": "普通补充 B"}),
        _merged_row(43, {"role": "user", "content": studio_a}, sw_row, {"role": "user", "content": incomplete_b}),
        _merged_row(44, {"role": "user", "content": "普通开场 A"}, sw_row, {"role": "user", "content": studio_b}),
        _merged_row(45, sw_row, {"role": "user", "content": tail_quote}),
        _merged_row(46, sw_row, scaffold_row, {"role": "user", "content": studio_b.replace("\n", "\r\n")}),
        _merged_row(47, {"role": "user", "content": studio_a}, sw_row),
        _merged_row(48, sw_row, scaffold_row),
        {"role": "user", "id": 49, "content": switch_full, "display_kind": "model_switch", "timestamp": 49.0},
        # 历史库尚无分段元数据的行首模型切换旧行
        {"role": "user", "id": 50, "content": f"{switch_short}\r\n\r\n{tail_quote}", "timestamp": 50.0},
        # 未合并普通单条消息引用
        {"role": "user", "id": 51, "content": tail_quote, "timestamp": 51.0},
    ]

    projected = _project_for_display(rows)
    by_id = {row["id"]: row for row in projected}

    assert len(projected) == len(rows)
    assert by_id[41].get("display_kind") is None
    assert by_id[41]["display_content"] == studio_b
    assert "display_segments" not in by_id[41]
    assert "display_metadata" not in by_id[41]
    assert "display_content" not in rows[0]

    # 混合方向均按真实分段输出 display_segments，绝不透出模型或供应商标识。
    assert by_id[42]["display_segments"] == [studio_a, "普通补充 B"]
    assert by_id[43]["display_segments"] == [studio_a, incomplete_b]
    assert by_id[44]["display_segments"] == ["普通开场 A", studio_b]
    assert by_id[45]["display_content"] == tail_quote
    assert "quoted-tail" in by_id[45]["display_content"]
    assert by_id[46]["display_content"] == studio_b.replace("\n", "\r\n")
    assert by_id[47]["display_content"] == studio_a
    assert by_id[48]["display_kind"] == "hidden"
    assert by_id[49]["display_kind"] == "model_switch"
    assert by_id[50]["display_content"] == tail_quote
    assert "display_content" not in by_id[51]

    for rid in (41, 42, 43, 44, 45, 46, 47, 50):
        assert "studio-model-secret" not in by_id[rid]["display_content"]
        assert "gemini-4-hydrogen" not in by_id[rid]["display_content"]
        assert "merged_user_segments" not in str(by_id[rid].get("display_metadata") or "")

    assert _shape_preview(switch_full[:95]) == ""
    assert _shape_preview(f"{switch_short}\n\n真实首条消息") == "真实首条消息"
