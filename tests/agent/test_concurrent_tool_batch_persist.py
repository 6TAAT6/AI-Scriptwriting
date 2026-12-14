"""Wave 2 并发工具结果单事务批量落库防回归守卫单测。

验证三项核心契约：
1. 并发批次内 K 个工具调用在全部完成后，通过单次 _flush_messages_to_session_db ->
   SessionDB.append_messages_batch 在单事务内落盘（减少 K-1 次 synchronous=FULL fsync）。
2. tool_complete_callback 严格在单事务 commit 完成之后、按原始 tool_calls 顺序发射；
   回调触发瞬间用独立连接读取 state.db 必须可见全部批次工具结果。
3. 批量落盘失败返回 False 时，必须设置 _incremental_persistence_failed 且 0 次触发完成回调。
"""

from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hermes_state import SessionDB
from run_agent import AIAgent


@pytest.fixture(autouse=True)
def _disable_background_titles(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *args, **kwargs: None)


def _make_agent() -> AIAgent:
    hermes_home = Path(tempfile.mkdtemp(prefix="hermes-batch-persist-"))
    (hermes_home / "logs").mkdir(parents=True, exist_ok=True)
    tool_defs = [
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "web_search tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    with (
        patch("model_tools.get_tool_definitions", return_value=tool_defs),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("run_agent._hermes_home", hermes_home),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _tool_call(call_id: str, name: str = "web_search"):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments="{}"),
    )


def _durable_tool_ids(db_path: Path, session_id: str) -> list[str]:
    reader = SessionDB(db_path=db_path, read_only=True)
    try:
        rows = reader.get_messages_as_conversation(session_id)
        return [row["tool_call_id"] for row in rows if row.get("role") == "tool"]
    finally:
        reader.close()


def test_concurrent_tool_batch_commits_in_single_transaction_before_callbacks(tmp_path):
    """3 个并发工具必须以 1 次单事务 append_messages_batch 落盘，随后才按原序触发完成回调。"""
    agent = _make_agent()
    db_path = tmp_path / "state.db"
    session_id = "concurrent-single-tx"
    db = SessionDB(db_path=db_path)
    db.create_session(session_id=session_id, source="tui", model="test/model")
    agent._session_db = db
    agent._session_db_created = True
    agent.session_id = session_id
    agent._last_flushed_db_idx = 0
    agent._flushed_db_message_ids = set()
    agent._flushed_db_message_session_id = None
    agent._persist_disabled = False

    tool_calls = [_tool_call("c1"), _tool_call("c2"), _tool_call("c3")]
    messages = [
        {"role": "user", "content": "parallel query"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": "{}"},
                }
                for tc in tool_calls
            ],
        },
    ]
    agent._flush_messages_to_session_db(messages)

    # 观测并发批落盘期间对 append_messages_batch 的调用次数与每次写入条数
    real_batch = db.append_messages_batch
    batch_call_sizes: list[int] = []

    def _spy_batch(*args, **kwargs):
        batch_msgs = kwargs.get("messages") if "messages" in kwargs else (args[1] if len(args) > 1 else [])
        batch_call_sizes.append(len(batch_msgs))
        return real_batch(*args, **kwargs)

    db.append_messages_batch = _spy_batch  # type: ignore[method-assign]

    callback_events: list[tuple[str, list[str]]] = []

    def _on_complete(tool_name, tool_preview, elapsed, is_error=False, *rest):
        # 每次发射完成回调时，用全新只读连接检查磁盘上已提交的工具结果
        callback_events.append((tool_name, _durable_tool_ids(db_path, session_id)))

    agent.tool_complete_callback = _on_complete

    assistant_message = SimpleNamespace(content="", tool_calls=tool_calls)
    try:
        with (
            patch.object(
                agent,
                "_invoke_tool",
                side_effect=lambda fn, args, tid, tool_call_id, **kw: f"ok-{tool_call_id}",
            ),
            patch(
                "agent.tool_executor.maybe_persist_tool_result",
                side_effect=lambda **kwargs: kwargs["content"],
            ),
        ):
            agent._execute_tool_calls_concurrent(assistant_message, messages, "task-batch")
    finally:
        db.close()

    # 3 条并发工具结果必须在单次批写事务中一并落盘
    assert batch_call_sizes == [3]
    # 回调在提交后才依次发射，因此首条回调触发时 3 条结果已全部持久化可见
    assert len(callback_events) == 3
    assert all(durable_ids == ["c1", "c2", "c3"] for _, durable_ids in callback_events)
    assert _durable_tool_ids(db_path, session_id) == ["c1", "c2", "c3"]
    assert [m["tool_call_id"] for m in messages if m.get("role") == "tool"] == ["c1", "c2", "c3"]


def test_concurrent_tool_batch_persist_failure_emits_zero_completion_callbacks():
    """单事务批写失败时返回 False，绝不向前端或插件发射任何 tool.completed 回调。"""
    agent = _make_agent()
    tool_calls = [_tool_call("f1"), _tool_call("f2"), _tool_call("f3")]
    assistant_message = SimpleNamespace(content="", tool_calls=tool_calls)
    messages: list = []

    flush_mock = MagicMock(return_value=False)
    agent._flush_messages_to_session_db = flush_mock
    agent.tool_complete_callback = MagicMock()

    with (
        patch.object(
            agent,
            "_invoke_tool",
            side_effect=lambda fn, args, tid, tool_call_id, **kw: f"ok-{tool_call_id}",
        ),
        patch(
            "agent.tool_executor.maybe_persist_tool_result",
            side_effect=lambda **kwargs: kwargs["content"],
        ),
    ):
        agent._execute_tool_calls_concurrent(assistant_message, messages, "task-fail")

    # 只尝试 1 次批量落盘，失败后 0 次发射完成回调并置失败标记
    assert flush_mock.call_count == 1
    agent.tool_complete_callback.assert_not_called()
    assert getattr(agent, "_incremental_persistence_failed", False) is True
