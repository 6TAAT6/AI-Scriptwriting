"""2026-11-25 正式版审查清单第 25 项回归：流式工具参数按片段累积，结果与整段到达相同，且不逐片解析已收全文。"""
import json
from types import SimpleNamespace

import agent.chat_completion_tool_calls as accumulation
from agent.chat_completion_tool_calls import ToolCallAccumulator


def _delta(arguments="", *, index=0, call_id=None, name=None):
    return SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments), extra_content=None)


def _stream(arguments, size):
    acc = ToolCallAccumulator()
    acc.feed(_delta(call_id="call-1", name="drama_agent_document"))
    for start in range(0, len(arguments), size):
        acc.feed(_delta(arguments[start:start + size]))
    return acc.materialize()[0]["function"]["arguments"]


def test_small_fragments_rebuild_the_same_arguments_without_reparsing_each_fragment(monkeypatch):
    payload = json.dumps({"action": "save", "kind": "script", "name": "第01集",
                          "content": "△林岚推门而入。\n\n林岚：我们没有时间了。" * 120}, ensure_ascii=False)
    attempts = []
    original = accumulation._complete_arguments
    monkeypatch.setattr(accumulation, "_complete_arguments", lambda value: attempts.append(len(value)) or original(value))
    assert _stream(payload, 3) == payload
    # 只有可能是累计重发或新 JSON 开头的片段才需要拼接与解析，解析工作量不随片段数平方增长。
    assert sum(attempts) <= 4 * len(payload), (len(attempts), sum(attempts))
    assert _stream(payload, 4096) == payload


def test_cumulative_resend_and_interleaved_calls_keep_their_identity():
    acc = ToolCallAccumulator()
    acc.feed(_delta(call_id="a", name="first"))
    acc.feed(_delta('{"x":', call_id="a"))
    acc.feed(_delta('{"x": 1}', call_id="a"))  # 提供方重发累计全文
    acc.feed(_delta(index=1, call_id="b", name="second"))
    acc.feed(_delta('{"y": 2}', index=1, call_id="b"))
    calls = acc.materialize()
    assert [(row["function"]["name"], json.loads(row["function"]["arguments"])) for row in calls.values()] == [("first", {"x": 1}), ("second", {"y": 2})]
