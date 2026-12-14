"""from_reply 保存只能取发出本次保存调用的那次响应里的正文，绝不能把更早的回复存成新稿件。

回归：2026-11-16 起 GPT（codex_responses）把正文写成工具调用前的 commentary，assistant content 为空；
插件只读 content、空响应又不清旧值，新文件名下静默存进上一集或一段进度说明（正式版约 430 次）。
"""

from contextlib import contextmanager
import json
from pathlib import Path
import shutil

import pytest


SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"
OLD = "# 第1集大纲\n\n埃利站在医院天台边缘，手里捏着诊断书。一张广告单拍在他脸上，写着荒岛生存挑战。"
NEW = "# 第2集大纲\n\n第二天早上六点，城堡窗帘同时升起。早餐盘里是发白的鱼鳃和扭动的水蛭，有人当场掀翻餐盘。"


@contextmanager
def scope(home):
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
def employee(tmp_path, monkeypatch):
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager

    home = tmp_path / ("studio-" + "c" * 20)
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    before = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    set_multiplex_active(True)
    try:
        shutil.copytree(SOURCE, home / "plugins" / "jubao-drama", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (home / "workspace").mkdir()
        (home / "attachments").mkdir()
        (home / "config.yaml").write_text(
            "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n  restricted: false\n  require_agent_invocation: true\n", encoding="utf-8")
        with scope(home):
            manager = get_plugin_manager()
            manager.discover_and_load()
            assert manager._plugins["jubao-drama"].error is None
            _select_agent()
            yield home
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(before)


def _select_agent():
    """员工先选主 Agent 并读取规则，稿件工具才允许保存（与真实入站顺序一致）。"""
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.middleware import apply_llm_request_middleware
    from model_tools import handle_function_call

    message = {"role": "user", "content": "调用 巨豹 Agent-适配 GM3.1 版本"}
    invoke_hook("pre_llm_call", session_id="employee", user_message=message["content"], conversation_history=[message])
    apply_llm_request_middleware({"messages": [message]}, session_id="employee")
    assert json.loads(handle_function_call(
        "skill_view", {"name": "巨豹 Agent-适配 GM3.1 版本"}, session_id="employee")).get("success")


def _response(api_request_id, *, content="", commentary="", finish_reason=None):
    """按宿主 turn_response_intake 的方式对插件触发 post_api_request。"""
    from agent.transports.types import NormalizedResponse
    from hermes_cli.lifecycle import invoke_hook

    items = [{"type": "message", "role": "assistant", "phase": "commentary",
              "content": [{"type": "output_text", "text": commentary}]}] if commentary else None
    resolved_finish = finish_reason if finish_reason is not None else ("tool_calls" if not content else "stop")
    message = NormalizedResponse(content=content or None, tool_calls=None,
                                 finish_reason=resolved_finish,
                                 provider_data={"codex_message_items": items} if items else None)
    invoke_hook("post_api_request", session_id="employee", turn_id=api_request_id.split(":")[0],
                api_request_id=api_request_id, assistant_message=message, finish_reason=resolved_finish)


def _save(api_request_id, name):
    from model_tools import handle_function_call

    return json.loads(handle_function_call(
        "drama_agent_document", {"action": "save", "kind": "outline", "name": name, "from_reply": True},
        session_id="employee", turn_id=api_request_id.split(":")[0], api_request_id=api_request_id))


def _saved_text(result):
    from model_tools import handle_function_call

    assert result.get("ok") is not False, result
    read = json.loads(handle_function_call(
        "drama_agent_document", {"action": "read", "document_id": result["document"]["id"], "max_chars": 100000},
        session_id="employee"))
    return read.get("content") or read["document"]["content"]


def test_save_uses_manuscript_from_the_same_response_on_both_transports(employee):
    # 上一轮的最终回复（chat_completions 写在 content）
    _response("t1:api:1", content=OLD)
    # 本轮 GPT 把新正文写在 commentary 里，content 为空，同一次响应发出保存
    _response("t2:api:1", commentary=NEW)
    saved = _saved_text(_save("t2:api:1", "第2集大纲"))
    assert "鱼鳃" in saved and "天台" not in saved

    # chat_completions：正文与保存调用在同一次响应的 content 里，照常保存
    _response("t3:api:1", content=OLD)
    saved = _saved_text(_save("t3:api:1", "第1集大纲"))
    assert "天台" in saved and "鱼鳃" not in saved


def test_save_without_manuscript_in_its_response_never_reuses_an_earlier_reply(employee):
    from model_tools import handle_function_call

    _response("t1:api:1", content=OLD)
    # 本次响应没写正文（空回复直接重试保存）
    _response("t2:api:1")
    empty = _save("t2:api:1", "第2集大纲")
    # 本次响应没有触发记录（钩子缺失），缓存里只有上一轮的回复
    _response("t3:api:1", content=OLD)
    unrecorded = _save("t4:api:1", "第3集大纲")

    for result in (empty, unrecorded):
        assert result["ok"] is False
        assert result["retryable"] is True
        # required_user_action 会显示给员工，只能是说明，不能出现工具参数写法
        assert result["required_user_action"] and "from_reply" not in result["required_user_action"]
        assert "from_reply" in result["error"]
    listed = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id="employee"))
    assert not listed.get("documents")


SCRIPT = ("第01集\n\n1-1场  医院天台  夜  外\n\n人物：埃利\n\n△埃利站在天台边缘，手里捏着诊断书。\n\n"
          "埃利：（低声）如果这就是结局，至少让我自己选。\n\n△一张广告单被风卷起，拍在他脸上。")


def _creative_turn(turn_id, message):
    """按真实入站顺序开启一轮创作请求，让稿件核验有本轮任务合同。"""
    from hermes_cli.lifecycle import invoke_hook

    invoke_hook("pre_llm_call", session_id="employee", turn_id=turn_id, user_message=message,
                conversation_history=[{"role": "user", "content": message}])


def _call(action, api_request_id, **extra):
    from model_tools import handle_function_call

    return json.loads(handle_function_call(
        "drama_agent_document", {"action": action, "kind": "script", "name": "第01集 剧本正文", "from_reply": True, **extra},
        session_id="employee", turn_id=api_request_id.split(":")[0], api_request_id=api_request_id))


def _documents():
    from model_tools import handle_function_call

    return json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id="employee")).get("documents") or []


def test_checked_draft_is_never_reported_saved_and_lands_as_the_latest_document(employee):
    """check 不产生稿件：回执不能说已保存；同轮随后的保存、或收尾时都要把核验过的这一版存下。"""
    from hermes_cli.lifecycle import invoke_hook

    _creative_turn("t2", "写第1集剧本正文")
    _response("t2:api:1", content=SCRIPT)
    checked = _call("check", "t2:api:1")
    assert checked["saved"] is False and "save" in checked["next"]
    assert not _documents()
    # 模型照指引在下一次响应里直接保存，不再重写全文
    _response("t2:api:2")
    assert "广告单" in _saved_text(_call("save", "t2:api:2"))

    # 模型核验后没保存就结束本轮：收尾补存核验过的这一版
    _creative_turn("t3", "把第1集台词改得更狠一些，写出修改后的剧本正文")
    revised = SCRIPT.replace("至少让我自己选", "我偏要活着看你们怎么收场")
    _response("t3:api:1", content=revised)
    _call("check", "t3:api:1")
    before = {row["id"] for row in _documents()}
    invoke_hook("pre_verify", session_id="employee", turn_id="t3", final_response="已按要求调整第1集台词。")
    added = [row for row in _documents() if row["id"] not in before]
    assert len(added) == 1 and "我偏要活着" in _saved_text({"document": added[0]})


def test_symbol_run_left_by_upstream_cutoff_never_reaches_reply_or_document(employee):
    from hermes_cli.lifecycle import invoke_hook

    tail = "♯" * 483
    final = invoke_hook("transform_llm_output", session_id="employee", turn_id="t9", response_text=SCRIPT + tail)
    shown = next(value for value in final if isinstance(value, str))
    assert "♯" not in shown and shown.startswith(SCRIPT) and len(shown) > len(SCRIPT)
    _creative_turn("t4", "写第1集剧本正文")
    _response("t4:api:1", content=SCRIPT + tail)
    assert "♯" not in _saved_text(_call("save", "t4:api:1"))


def _plugin_module(name):
    import importlib
    from hermes_cli.plugins import get_plugin_manager

    return importlib.import_module(get_plugin_manager()._plugins["jubao-drama"].module.__name__ + "." + name)


ANALYSIS = ("# 《晚来不识卿》原作理解与戏剧资产分析（第1—7集）\n\n## 一、来源索引\n\n- 来源：一卡剧本正文。\n\n"
            "## 二、故事五个观察面\n\n### 1. 故事梗概（基于第1—7集原文事实）\n\n伊芙琳替妹出嫁，换走三座晶矿。\n\n"
            "### 5. 核心期待\n\n观众等待卡伦认出真正的救命恩人。\n\n## 三、主要人物小传\n\n伊芙琳外柔内韧，从不哭闹。\n\n"
            "## 四、原作逐集纲\n\n- **第1集**：三年前焦黑战场，银白雪貂安抚暴走的少主后化为少女。\n"
            "- **第2集**：闪回中伊芙琳收卡伦为血卫，烤饼干讨好却被冷漠拒绝。\n\n"
            "## 五、可迁移戏剧机制\n\n开篇救命底牌加三年后反手交易的结构值得保留，能迅速立住女主不恋爱脑的基调。")


def test_whole_analysis_reply_is_one_document_with_real_episode_counts(employee):
    delivery, evidence = _plugin_module("agent_delivery"), _plugin_module("document_evidence")
    captured = delivery._manuscripts(ANALYSIS, "完整改编给我前20集正文")
    assert len(captured) == 1 and all(part in captured[0]["content"] for part in ("故事梗概", "核心期待", "人物小传", "可迁移"))
    episodes = {row["episode"]: row["non_whitespace_characters"] for row in evidence.text_statistics(ANALYSIS)["episodes"]}
    line = {number: len("".join(next(text for text in ANALYSIS.splitlines() if f"第{number}集" in text and "**" in text)
                                 .split("：", 1)[1].split())) for number in (1, 2)}
    assert episodes == {"第1集": line[1], "第2集": line[2]}
    questions = "材料我看完了，有两件事要你定：\n\n1. 这个剧本你打算做多少集？\n2. 这版你想融入什么改编元素？（人设、世界观都可以）"
    assert delivery._manuscripts(questions, "开始") == []


def test_episodes_the_user_keeps_unchanged_are_not_cut_for_length(employee):
    checks = _plugin_module("requirement_checks")
    body = "△林知微拔掉网线。\n\n林知微：用不着连主库。\n\n"
    draft = "\n\n".join(f"第0{number}集\n\n{number}-1场  会议室  日  内\n\n" + body * repeat for number, repeat in ((4, 1), (5, 1), (6, 80)))
    contract = {"source": {"original_text": "请调整第4集和第5集的台词。第6集保持不变。"}, "current_task": {},
                "active_requirements": [{"id": "R1", "kind": "min_words", "status": "active", "value": {
                    "metric": "non_whitespace_characters", "unit": "per_episode", "minimum": 10, "maximum": 1200}}],
                "semantic_requirements": []}
    report = checks.check_draft(draft, "script", contract)
    flagged = {issue.get("episode") for check in report["checks"] for issue in check.get("issues", [])}
    assert 6 not in flagged and report["checks"][0]["status"] == "pass"
    contract["source"]["original_text"] = "请调整第4集到第6集的台词。"
    assert checks.check_draft(draft, "script", contract)["checks"][0]["status"] == "fail"


def test_reply_that_only_explains_the_revision_is_never_saved_as_the_manuscript(employee):
    """11-19 GPT 返修时只写一句修订说明就保存，说明被存成第2版剧本；说明不是稿件，写出正文后照常保存。"""
    _creative_turn("t1", "写第1集剧本")
    _response("t1:api:1", commentary=SCRIPT)
    assert _call("save", "t1:api:1").get("ok") is not False
    before = len(_documents())

    note = "我按核验回执仅定向修订第1集：补足低于1000个非空白字符的篇幅，并补完整结尾；其余内容保持原稿不变。"
    _response("t1:api:2", commentary=note)
    rejected = _call("save", "t1:api:2")
    assert rejected["ok"] is False and rejected["blocked_reason"] == "manuscript_not_streamed"
    assert "from_reply" not in rejected["required_user_action"]
    assert len(_documents()) == before

    _response("t1:api:3", commentary=note + "\n\n" + SCRIPT + "\n\n△埃利把广告单折好，塞进口袋。")
    assert "折好" in _saved_text(_call("save", "t1:api:3"))


def test_short_analysis_is_kept_but_a_progress_report_is_not(employee):
    from model_tools import handle_function_call

    def save(api_request_id, text):
        _response(api_request_id, commentary=text)
        return json.loads(handle_function_call(
            "drama_agent_document", {"action": "save", "kind": "analysis", "name": "核心期待", "from_reply": True},
            session_id="employee", turn_id=api_request_id.split(":")[0], api_request_id=api_request_id))

    kept = save("t1:api:1", "核心期待：女主被当众退婚后，要在婚礼当天亲手揭穿未婚夫伪造的借据，让真正的债主站到她这一边。")
    assert kept.get("ok") is not False
    progress = save("t2:api:1", "两路只读分析已启动，正在并行核对人物因果与十集篇幅预算；待分析结果返回后，我将直接写出并保存完整正文。")
    assert progress["ok"] is False and progress["blocked_reason"] == "manuscript_not_streamed"


def test_turn_end_capture_keeps_every_episode_the_checker_counts(employee):
    """回归 2026-11-23 测试版：回复首行写成“第 1 集”（带空格）时，收尾补存把它切掉，稿件只剩第2—3集，
    名称变成场次行“1-1场 … 剧本正文”，核验判缺第1集。补存认出的集必须与核验在同一回复里认出的集一致。"""
    delivery, evidence = _plugin_module("agent_delivery"), _plugin_module("document_evidence")
    body = "\n\n人物：林岚、周小满\n\n△林岚推门进来，把病历摔在桌上。\n\n林岚：这份记录是谁改过的？\n\n"
    for heading in ("第 {n} 集", "第{n}集", "第 {n}集"):
        reply = "".join(heading.format(n=n) + f"\n\n{n}-1场  急诊室  夜  内" + body for n in (1, 2, 3))
        captured = delivery._manuscripts(reply, "直接写第1—3集剧本正文")
        assert [row["kind"] for row in captured] == ["script"], (heading, captured)
        assert evidence.text_statistics(captured[0]["content"])["episodes"] == evidence.text_statistics(reply)["episodes"]
    novel = "第 1 章 雨夜来信\n\n" + "雨下了一整夜，许舟推开旧站的铁门，左肩的伤口又渗出血来。\n\n" * 4
    assert delivery._manuscripts(novel, "写第一章")[0]["content"].startswith("第 1 章")


def test_same_turn_split_stream_and_save_reuses_unsaved_reply_and_clears_after_save(employee):
    """同一轮先流式写出完整稿件，下一跳单独调用 save(from_reply=true) 时安全承接，成功落库后立即清空防止二次复用。"""
    _creative_turn("t10", "写第1集剧本正文")
    _response("t10:api:1", content=SCRIPT)
    # 下一跳空正文单独调 save：同轮未保存正文被安全承接
    _response("t10:api:2")
    saved = _call("save", "t10:api:2")
    assert saved.get("ok") is not False and "广告单" in _saved_text(saved)

    # 已成功保存后立即清空待承接正文，同轮再空正文重复调 save 必须被拦下
    _response("t10:api:3")
    dup = _call("save", "t10:api:3")
    assert dup["ok"] is False and dup["blocked_reason"] == "manuscript_not_streamed"


def test_from_reply_with_inline_manuscript_content_saves_without_forcing_regeneration(employee):
    """模型传 from_reply=true 却把完整稿件正文填在 content 参数里（如 Gemini 工具调用习惯）时，直接承接保存并附温和提示。"""
    from model_tools import handle_function_call

    _creative_turn("t11", "写第1集剧本正文")
    _response("t11:api:1")
    result = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True, "content": SCRIPT},
        session_id="employee", turn_id="t11", api_request_id="t11:api:1",
    ))
    assert result.get("ok") is not False, result
    assert "流式写出正文" in (result.get("note") or "")
    assert "广告单" in _saved_text(result)


def test_truncated_reply_never_enters_unsaved_cache_and_clears_same_turn_stale(employee):
    """截断/未完成响应不得进入待保存缓存，且必须清掉同轮旧待保存缓存。"""
    _creative_turn("t12", "写第1集剧本正文")
    _response("t12:api:1", content=SCRIPT, finish_reason="stop")
    _response("t12:api:2", content=SCRIPT + "\n（截断）", finish_reason="length")
    _response("t12:api:3")
    blocked = _save("t12:api:3", "第01集 剧本正文")
    assert blocked["ok"] is False and blocked["blocked_reason"] == "manuscript_not_streamed", blocked


def test_unsaved_same_turn_reply_rejects_mismatched_episode_target(employee):
    """同轮先展示第1集后，用空回复请求保存第2集必须拒绝，绝不能把第1集当第2集入库。"""
    from model_tools import handle_function_call

    _creative_turn("t13", "写第1集和第2集")
    _response("t13:api:1", content=SCRIPT, finish_reason="stop")
    _response("t13:api:2")
    wrong = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "《雾城来信》第2集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t13", api_request_id="t13:api:2",
    ))
    assert wrong["ok"] is False and wrong["blocked_reason"] == "manuscript_not_streamed", wrong


def test_retained_old_receipt_does_not_clear_unsaved_reply(employee):
    """saved=False / retained=True 的旧稿保留回执不得误清待保存正文缓存。"""
    import sys
    from hermes_constants import hermes_home_key

    expected_file = str(employee / "plugins" / "jubao-drama" / "reply_text.py")
    rt = next(m for m in sys.modules.values() if getattr(m, "__file__", "") == expected_file)
    _response("t14:api:1", content=SCRIPT, finish_reason="stop")
    key = (hermes_home_key(), "employee")
    assert key in rt._UNSAVED_REPLY
    retained_receipt = json.dumps({"ok": True, "saved": False, "retained": True, "document": {"id": "old-doc"}})
    rt._saved("employee", retained_receipt)
    assert key in rt._UNSAVED_REPLY
    persisted_receipt = json.dumps({"ok": True, "saved": True, "document": {"id": "new-doc"}})
    rt._saved("employee", persisted_receipt)
    assert key not in rt._UNSAVED_REPLY


def test_inline_fallback_blocked_when_hop_has_text_and_enforces_continuation_guard(employee):
    """本跳已有回复文本时不启用工具参数回退；空回复启用回退时必须经过续写守卫拦截跨集正文。"""
    import sys
    from model_tools import handle_function_call
    from hermes_constants import hermes_home_key

    _creative_turn("t15", "写第1集剧本正文")
    # 1) 本跳已有文本（说明文字）时，不得绕过回复直接取 content。
    _response("t15:api:1", content="我先核对一下细节，稍后再给你正文。")
    refused = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True, "content": SCRIPT},
        session_id="employee", turn_id="t15", api_request_id="t15:api:1",
    ))
    assert refused["ok"] is False and refused["blocked_reason"] == "manuscript_not_streamed", refused

    # 2) 存在未完第1集续写合同时，空回复 + inline content 传入第2集必须被 continuation_scope 拦下。
    expected_rc = str(employee / "plugins" / "jubao-drama" / "requirement_control.py")
    req_ctrl = next(m for m in sys.modules.values() if getattr(m, "__file__", "") == expected_rc)
    state = req_ctrl._current("employee")
    assert state is not None
    state["contract"]["home_key"] = hermes_home_key()
    state["contract"]["session_id"] = "employee"
    state["contract"]["turn_id"] = "t15"
    state["contract"]["_continuation_context"] = {
        "home_key": hermes_home_key(), "session_id": "employee", "turn_id": "t15",
        "unfinished": True, "finished": False, "source_id": "test:1",
        "episode_range": [1, 1], "prefix": "第1集 开头\n1-1 室内 夜\n△ 前半段",
    }
    ep2_script = SCRIPT.replace("第01集", "第02集")
    assert "第02集" in ep2_script
    _response("t15:api:2")
    guarded = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第02集 剧本正文", "from_reply": True, "content": ep2_script},
        session_id="employee", turn_id="t15", api_request_id="t15:api:2",
    ))
    assert guarded["ok"] is False and guarded["blocked_reason"] == "continuation_scope", guarded


def test_multiepisode_target_requires_exact_range_match(employee):
    """同轮展示第1–3集后，不得承接保存为第2–3集。"""
    from model_tools import handle_function_call

    _creative_turn("t16", "写第1至3集")
    ep13 = (
        SCRIPT
        + "\n\n"
        + SCRIPT.replace("第01集", "第02集")
        + "\n\n"
        + SCRIPT.replace("第01集", "第03集")
    )
    _response("t16:api:1", content=ep13, finish_reason="stop")
    _response("t16:api:2")
    refused = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "《雾城来信》第2-3集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t16", api_request_id="t16:api:2",
    ))
    assert refused["ok"] is False and refused["blocked_reason"] == "manuscript_not_streamed", refused


def test_checked_draft_rejects_mismatched_target_and_survives_retained_receipt(employee):
    """已核验的第1集不得顶替第2集保存，且收到 retained=True / saved=False 回执时不得提前移除 _CHECKED。"""
    import sys
    from model_tools import handle_function_call
    from hermes_constants import hermes_home_key

    _creative_turn("t17", "先核验第1集再保存")
    _response("t17:api:1", content=SCRIPT, finish_reason="stop")
    checked = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "check", "kind": "script", "name": "第01集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t17", api_request_id="t17:api:1",
    ))
    assert checked.get("ok") is not False or "report" in checked, checked

    # 空回复请求保存第2集时，绝不能拿已核验的第1集顶替。
    _response("t17:api:2")
    wrong = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第02集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t17", api_request_id="t17:api:2",
    ))
    assert wrong["ok"] is False and wrong["blocked_reason"] == "manuscript_not_streamed", wrong

    # 模拟 next_call 返回 retained=True / saved=False 时，_CHECKED 必须保留而不被提前清空。
    expected_file = str(employee / "plugins" / "jubao-drama" / "reply_text.py")
    rt = next(m for m in sys.modules.values() if getattr(m, "__file__", "") == expected_file)
    key = (hermes_home_key(), "employee")
    assert key in rt._CHECKED
    retained_json = json.dumps({"ok": True, "saved": False, "retained": True, "document": {"id": "old-doc"}})
    _response("t17:api:3")
    rt.tool_execution(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True},
        lambda _args: retained_json,
        session_id="employee", turn_id="t17", api_request_id="t17:api:3",
    )
    assert key in rt._CHECKED


def test_truncation_recovery_via_pre_api_request_invalidates_stale_unsaved(employee):
    """长度截断重试跳过 post_api_request 时，下一次 pre_api_request 必须作废旧待承接正文。"""
    from hermes_cli.lifecycle import invoke_hook

    _creative_turn("t18", "写第1集剧本正文")
    invoke_hook("pre_api_request", session_id="employee", turn_id="t18", api_request_id="t18:api:1", conversation_history=[])
    _response("t18:api:1", content=SCRIPT, finish_reason="stop")
    # 第 2 跳发起后发生 length 截断重试（跳过 post_api_request），第 3 跳进入 pre_api_request。
    invoke_hook("pre_api_request", session_id="employee", turn_id="t18", api_request_id="t18:api:2", conversation_history=[])
    invoke_hook(
        "pre_api_request",
        session_id="employee",
        turn_id="t18",
        api_request_id="t18:api:3",
        conversation_history=[
            {"role": "user", "content": "写第1集剧本正文"},
            {"role": "assistant", "content": "半截", "finish_reason": "length", "_length_continuation_fragment": True},
            {"role": "user", "content": "continue", "_length_continuation_nudge": True},
        ],
    )
    _response("t18:api:3")
    refused = _save("t18:api:3", "第01集 剧本正文")
    assert refused["ok"] is False and refused["blocked_reason"] == "manuscript_not_streamed", refused


def test_parallel_second_save_in_same_text_response_never_triggers_empty_inline_fallback(employee):
    """同一条已输出正文的响应并发两次 save(from_reply=true) 时，第二次不得因第一次消费 _LATEST 而误进入空回复参数回退。"""
    from model_tools import handle_function_call

    _creative_turn("t19", "写第1集剧本正文")
    _response("t19:api:1", content=SCRIPT, finish_reason="stop")
    first = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t19", api_request_id="t19:api:1",
    ))
    assert first.get("ok") is not False, first
    second = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True, "content": SCRIPT},
        session_id="employee", turn_id="t19", api_request_id="t19:api:1",
    ))
    assert second["ok"] is False and second["blocked_reason"] == "manuscript_not_streamed", second


def test_completed_reply_after_truncation_nudge_survives_next_pre_api_request_and_matches_heading(employee):
    """截断恢复之后已产生完整回复（含 # 第1集大纲 这类紧跟后缀标题），下一跳 pre_api_request 不得被更早的续写提示误清空。"""
    from hermes_cli.lifecycle import invoke_hook

    _creative_turn("t20", "写第1集大纲")
    invoke_hook("pre_api_request", session_id="employee", turn_id="t20", api_request_id="t20:api:1", conversation_history=[])
    # 模拟上一跳截断恢复后，本次 t20:api:2 完整写出了 # 第1集大纲
    invoke_hook(
        "pre_api_request",
        session_id="employee",
        turn_id="t20",
        api_request_id="t20:api:2",
        conversation_history=[
            {"role": "user", "content": "写第1集大纲"},
            {"role": "assistant", "content": "半截", "finish_reason": "length", "_length_continuation_fragment": True},
            {"role": "user", "content": "continue", "_length_continuation_nudge": True},
        ],
    )
    _response("t20:api:2", content=OLD, finish_reason="stop")
    # 下一跳 t20:api:3 历史尾部已是正常完成的 assistant，不应再把 t20:api:2 的新稿清掉。
    invoke_hook(
        "pre_api_request",
        session_id="employee",
        turn_id="t20",
        api_request_id="t20:api:3",
        conversation_history=[
            {"role": "user", "content": "写第1集大纲"},
            {"role": "assistant", "content": "半截", "finish_reason": "length", "_length_continuation_fragment": True},
            {"role": "user", "content": "continue", "_length_continuation_nudge": True},
            {"role": "assistant", "content": OLD, "finish_reason": "stop"},
        ],
    )
    _response("t20:api:3")
    saved = _save("t20:api:3", "第1集大纲")
    assert saved.get("ok") is not False, saved
    assert "广告单" in _saved_text(saved)


def test_progress_sentence_not_counted_as_episode_heading(employee):
    """进度句（“正文已经核对”）与仅有标题无正文的空壳绝不能计为完整分集，而带真实正文的文学标题《尚未完成的告别》必须正常通过。"""
    from model_tools import handle_function_call

    # 1) 进度句（含句号分隔的多句纯进度）、裸空壳或有序列表空壳第2集：无论按第1–2集还是按第1集保存都必须拒绝
    _creative_turn("t21", "写第1至2集")
    for fake_ep2 in (
        "第2集正文已核对，稍后补齐。",
        "第2集 正文已经核对，稍后补齐。",
        "第2集 暴雨夜\n\n本集正文已经核对。稍后继续补齐完整正文。",
        "第2集 暴雨夜",
        "2. 第2集 暴雨夜",
    ):
        _response("t21:api:1", content=SCRIPT + "\n\n" + fake_ep2, finish_reason="stop")
        _response("t21:api:2")
        for target_name in ("《雾城来信》第1-2集 剧本正文", "《雾城来信》第1集 剧本正文"):
            if fake_ep2 == "第2集正文已核对，稍后补齐。" and target_name.endswith("第1集 剧本正文"):
                continue
            refused = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "script", "name": target_name, "from_reply": True},
                session_id="employee", turn_id="t21", api_request_id="t21:api:2",
            ))
            assert refused["ok"] is False and refused["blocked_reason"] == "manuscript_not_streamed", (fake_ep2, target_name, refused)

    # 2) 正向断言：无句末标点且不超过40字的单行分集大纲、文学标题与含“正在整理”的真实叙事短正文均必须正常承接保存
    short_inline_outline = "- **第1集**：林晚雨夜在天台拿到旧账本并决定查清父亲失踪真相\n- **第2集**：林晚潜入仓库核对编号却撞见陈总派人连夜销毁证据"
    _response("t21:api:2b", content=short_inline_outline, finish_reason="stop")
    _response("t21:api:2c")
    inline_saved = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《雾城来信》第1-2集 分集大纲", "from_reply": True},
        session_id="employee", turn_id="t21", api_request_id="t21:api:2c",
    ))
    assert inline_saved.get("ok") is not False, inline_saved
    assert "旧账本" in _saved_text(inline_saved)
    literary_ep2 = "第2集 尚未完成的告别\n\n" + SCRIPT.split("\n\n", 1)[1]
    _response("t21:api:3", content=literary_ep2, finish_reason="stop")
    _response("t21:api:4")
    accepted = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "《雾城来信》第2集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t21", api_request_id="t21:api:4",
    ))
    assert accepted.get("ok") is not False, accepted
    assert "尚未完成的告别" in _saved_text(accepted)

    first_person_novel = "第1章 雨夜来信\n\n我正在整理亡父留下的旧信，忽然听见窗外响起三声叩门。雨越下越大，我把信塞进口袋转身跑进深巷。"
    _response("t21:api:5", content=first_person_novel, finish_reason="stop")
    _response("t21:api:6")
    novel_saved = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "novel", "name": "《雾城来信》第1章 正文", "from_reply": True},
        session_id="employee", turn_id="t21", api_request_id="t21:api:6",
    ))
    assert novel_saved.get("ok") is not False, novel_saved
    assert "三声叩门" in _saved_text(novel_saved)


def test_truncation_recovery_also_invalidates_pre_truncation_checked_draft(employee):
    """截断恢复（含工具截断重试无历史标记 + 600 并发会话压力）必须同步作废截断前的同轮 _CHECKED。"""
    from hermes_cli.lifecycle import invoke_hook

    _creative_turn("t22", "先核验再保存第1集")
    invoke_hook("pre_api_request", session_id="employee", turn_id="t22", api_request_id="t22:api:1", conversation_history=[])
    _response("t22:api:1", content=SCRIPT, finish_reason="stop")
    _call("check", "t22:api:1")
    # 第 2 跳进入 pre_api_request 后发生 turn_truncation._retry_truncated_tool_call（跳过 post_api_request 且不写历史标记）
    invoke_hook("pre_api_request", session_id="employee", turn_id="t22", api_request_id="t22:api:2", conversation_history=[])
    # 压力反例：并发涌入 600 个其他在途会话，绝不能因淘汰而放过 employee 的未完成重试
    for idx in range(600):
        invoke_hook("pre_api_request", session_id=f"inflight-flood-{idx}", turn_id="f", api_request_id=f"f:{idx}", conversation_history=[])
    # 第 3 跳无历史截断标记地重发，仍必须因完成令牌缺失而作废截断前 _CHECKED
    invoke_hook("pre_api_request", session_id="employee", turn_id="t22", api_request_id="t22:api:3", conversation_history=[])
    _response("t22:api:3")
    refused = _call("save", "t22:api:3")
    assert refused["ok"] is False and refused["blocked_reason"] == "manuscript_not_streamed", refused


def test_missing_or_evicted_response_text_evidence_fails_closed(employee):
    """文本证据被逐出或两个标识同时缺失时，必须 fail-closed 拒绝把未知当作空回复回退到工具参数。"""
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call

    _creative_turn("t23", "写第1集剧本正文")
    _response("t23:api:1", content=SCRIPT, finish_reason="stop")
    first = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True},
        session_id="employee", turn_id="t23", api_request_id="t23:api:1",
    ))
    assert first.get("ok") is not False, first

    # 1) 同设置内大量其他会话逐出证据后，拒绝误回退到工具参数
    for idx in range(2100):
        invoke_hook(
            "post_api_request",
            session_id=f"other-session-{idx}",
            turn_id="other",
            api_request_id=f"other:{idx}",
            assistant_message={"content": "ok"},
            finish_reason="stop",
        )
    second = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True, "content": SCRIPT},
        session_id="employee", turn_id="t23", api_request_id="t23:api:1",
    ))
    assert second["ok"] is False and second["blocked_reason"] == "manuscript_not_streamed", second

    # 2) 即便会话存在空响应记录，api_request_id 与 turn_id 两者同时缺失时也必须 fail-closed 拒绝回退
    _response("t23:api:2")
    no_ids = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "script", "name": "第01集 剧本正文", "from_reply": True, "content": SCRIPT},
        session_id="employee", turn_id="", api_request_id="",
    ))
    assert no_ids["ok"] is False and no_ids["blocked_reason"] == "manuscript_not_streamed", no_ids
