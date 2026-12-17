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


def _novel_user_prompt(body: str, *, enable: bool = False) -> str:
    ops = [{"id": "novel-1-0", "action": "enable"}] if enable else []
    return (
        "【本轮语言偏好】\n简体中文\n"
        "【本轮创作能力】\n" + json.dumps({"agent": "novel-1-0", "skills": []}, ensure_ascii=False) + "\n"
        "【本轮能力操作】\n" + json.dumps(ops, ensure_ascii=False) + "\n\n"
        "【用户本轮消息】\n" + body
    )


def _enter_novel_turn(db, session_id: str, turn_id: str, body: str, *, enable: bool = False):
    """按宿主真实入站顺序把用户消息写入 state.db，并保留原生 message_uid 与非空 input_hashes 触发 pre_llm_call。"""
    from hermes_cli.lifecycle import invoke_hook

    uid = f"uid-{session_id}-{turn_id}"
    full_text = _novel_user_prompt(body, enable=enable)
    row_id = db.append_message(session_id, role="user", content=full_text, message_uid=uid)
    history = db.get_messages(session_id, include_compacted=True, include_ancestors=True)
    invoke_hook(
        "pre_llm_call",
        session_id=session_id,
        turn_id=turn_id,
        user_message=full_text,
        conversation_history=history,
    )
    req_ctrl = _plugin_module("requirement_control")
    state = req_ctrl._current(session_id)
    assert state is not None
    # 验证原生 input_hashes 与 message_uid 真实落位而非被清空绕过
    delivery_input = state.get("delivery_input") or {}
    assert delivery_input.get("input_hashes"), delivery_input
    assert (delivery_input.get("row") or {}).get("message_uid") == uid or (delivery_input.get("row") or {}).get("_row_id") == row_id
    return uid


def _activate_novel_session(employee, session_id: str):
    """在真实 SessionDB 上启用 novel-1-0 并读取小说技能规则，断言归属 Agent 为 novel-1-0。"""
    from hermes_state import SessionDB
    from model_tools import handle_function_call

    db = SessionDB(employee / "state.db")
    db.create_session(session_id, source="web", model="gemini-4-hydrogen")
    _enter_novel_turn(db, session_id, "init", "开一本东方仙侠长篇小说，先准备规划。", enable=True)
    assert json.loads(handle_function_call(
        "skill_view", {"name": "jubao-drama:jubao-agent-novel-1-0"}, session_id=session_id,
    )).get("success")
    profiles = _plugin_module("agent_profiles")
    assert profiles.active_agent(session_id) == "novel-1-0"
    return db


def _response_for(session_id: str, api_request_id: str, *, content="", commentary="", finish_reason=None):
    from agent.transports.types import NormalizedResponse
    from hermes_cli.lifecycle import invoke_hook

    items = [{"type": "message", "role": "assistant", "phase": "commentary",
              "content": [{"type": "output_text", "text": commentary}]}] if commentary else None
    resolved_finish = finish_reason if finish_reason is not None else ("tool_calls" if not content else "stop")
    message = NormalizedResponse(
        content=content or None, tool_calls=None, finish_reason=resolved_finish,
        provider_data={"codex_message_items": items} if items else None,
    )
    invoke_hook(
        "post_api_request", session_id=session_id, turn_id=api_request_id.split(":")[0],
        api_request_id=api_request_id, assistant_message=message, finish_reason=resolved_finish,
    )


def _docs_for(session_id: str):
    from model_tools import handle_function_call
    return json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id=session_id))["documents"]


def _read_doc(session_id: str, doc_id: str) -> str:
    from model_tools import handle_function_call
    return json.loads(handle_function_call("drama_agent_document", {"action": "read", "document_id": doc_id}, session_id=session_id))["document"]["content"]


def _multi_chapter_outline(title: str, start: int, end: int) -> str:
    sections = [
        f"# {title}",
        "",
        "## 阶段总控",
        "",
        f"- 阶段范围：第{start}—{end}章完整章纲，含冲突升级、代价兑现与钩子轮换。",
        "",
        "---",
    ]
    for idx in range(start, end + 1):
        sections.extend([
            "",
            f"## 第{idx}章 风波起势与破局节点{idx}",
            "",
            f"- 首句对话设计：来人把账本拍在案上，质问第{idx}章的关键欠款与山门编制归属。",
            f"- 本章推进：主角承受真实阻力并拆解反派算计，在章末抛出第{idx}章新悬念。",
        ])
    return "\n".join(sections)


def test_multi_chapter_outline_title_length_and_mixed_body_splitting(employee):
    """回归阻断6：带逗号书名的31字长标题仍识别为单份 outline；大纲与独立正文/样章/剧本混排时必须保留前段大纲并独立拆出正文，不丢总控、不混入。"""
    delivery = _plugin_module("agent_delivery")

    # 1) 含逗号书名的 31+ 字长标题（《发配死峰后，我靠捡废徒成仙》第11—20章章纲（正式修订稿））必须完整保留为 1 份 outline
    long_title = "《发配死峰后，我靠捡废徒成仙》第11—20章章纲（正式修订稿）"
    assert len(long_title) > 30
    outline = _multi_chapter_outline(long_title, 11, 20)
    captured = delivery._manuscripts(outline, "继续写第11-20章的章纲")
    assert len(captured) == 1, captured
    assert captured[0]["kind"] == "outline", captured
    assert "阶段总控" in captured[0]["content"] and "第11章" in captured[0]["content"] and "第20章" in captured[0]["content"]

    # 2) 大纲下混排显式“正文”章节：必须拆成 [outline, novel]，前段总控和章纲不丢、后段正文不混入大纲
    mixed_body = (
        "# 《夜巡档案》第1—2章章纲\n\n"
        "## 阶段总控\n\n- 阶段核心任务：建立夜巡档案室的诡异案件基调并埋下旧门禁卡主线线索。\n\n"
        "## 第1章 零点报案\n\n- 首句对话设计：空号来电响起，旧档案室门锁从内部反扣，查明死者生前最后通话记录与失踪前三天行踪。\n\n"
        "## 第1章正文 零点报案\n\n"
        "雨点砸在旧档案室的铁窗上，沈砚拧开台灯，把泛黄的卷宗摊在桌面上逐页核对，忽然在夹层摸出一张沾血的门禁卡。\n\n"
        "他推门走进走廊，尽头值班室的灯正一明一灭，地上拖着半截潮湿的泥脚印。"
    )
    mixed_captured = delivery._manuscripts(mixed_body, "写出章纲和第1章正文")
    assert [row["kind"] for row in mixed_captured] == ["outline", "novel"], mixed_captured
    assert "阶段总控" in mixed_captured[0]["content"] and "沾血的门禁卡" not in mixed_captured[0]["content"]
    assert "沾血的门禁卡" in mixed_captured[1]["content"]

    # 3) 第1—10章章纲后另写超范围“## 第十一章 样章”长篇叙事且要求分别保存：必须拆成 [outline, novel]
    sample_chapter = (
        "\n\n## 第十一章 样章\n\n"
        "天刚蒙蒙亮，鬼雾坊市青石街的雾气还没散尽，牙行管事一脚踢翻沉渊峰运来的竹筐，冷笑着把主峰禁令甩在晏长辞面前。\n\n"
        "顾清霜手指按上锈迹斑斑的柴刀刀柄，却被晏长辞抬手按住。他弯腰拾起滚落的灵柴，慢条斯理拍去灰尘，眼底却已将牙行账册的破绽尽收眼底。"
    )
    outline_and_sample = _multi_chapter_outline("《发配死峰后，我靠捡废徒成仙》第1—10章章纲", 1, 10) + sample_chapter
    split_sample = delivery._manuscripts(outline_and_sample, "分别保存第1-10章章纲和第十一章样章")
    assert [row["kind"] for row in split_sample] == ["outline", "novel"], split_sample
    assert "第10章" in split_sample[0]["content"] and "鬼雾坊市青石街" not in split_sample[0]["content"]
    assert "鬼雾坊市青石街" in split_sample[1]["content"]

    # 4) 回归第2轮阻断6：原轮要求分别保存章纲与第1章正文，跨轮保存章纲时必须复用来源轮的分件条件，绝不把末尾小说正文并回章纲
    from model_tools import handle_function_call
    session_id = "novel-split-cross-turn"
    db = _activate_novel_session(employee, session_id)
    try:
        split_reply = (
            "# 《夜巡档案》第1—2章章纲\n\n"
            "## 阶段总控\n\n- 阶段范围：第1—2章开局破案章纲。\n\n"
            "## 第1章 零点报案\n\n- 首句对话设计：值班电话响起，旧档案室铁门从内部反锁。\n- 本章推进：沈砚核对值班表发现失踪记录被篡改。\n\n"
            "## 第2章 旧柜密钥\n\n- 首句对话设计：停电瞬间走廊传来拖行脚步声。\n- 本章推进：沈砚找到隐藏夹层里的旧门禁卡。\n\n"
            "## 第1章 重返天台\n\n"
            "暴雨顺着天台铁栏杆砸在积水里，沈砚撑开沾满铁锈的旧伞，盯着地面半枚尚未被冲散的鞋印久久没有移开视线。"
        )
        _enter_novel_turn(db, session_id, "sp1", "分别保存《夜巡档案》第1-2章章纲和第1章正文。")
        db.append_message(session_id, role="assistant", content=split_reply, finish_reason="stop", message_uid="a-sp1")

        _enter_novel_turn(db, session_id, "sp2", "把《夜巡档案》第1-2章章纲保存成文件。")
        _response_for(session_id, "sp2:api:1")
        saved_outline = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《夜巡档案》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="sp2", api_request_id="sp2:api:1",
        ))
        assert saved_outline.get("ok") is not False, saved_outline
        saved_text = _read_doc(session_id, saved_outline["document"]["id"])
        assert "阶段总控" in saved_text and "暴雨顺着天台铁栏杆" not in saved_text
    finally:
        db.close()


def test_single_chapter_outline_heading_and_cross_stage_continuation_kind(employee):
    """回归阻断7：单章紧连标题 # 第3章章纲、汉字章号、以及小说→章纲/章纲→单章的跨阶段任务类型判断全部一致。"""
    from model_tools import handle_function_call

    session_id = "novel-kind-check"
    db = _activate_novel_session(employee, session_id)
    try:
        # 1) 单章紧连标题（阿拉伯数字与汉字章号）均可被 from_reply 正常承接保存
        for idx, (turn_id, heading, target_name) in enumerate((
            ("k1", "# 第3章章纲", "《夜巡档案》第3章章纲"),
            ("k2", "# 第三章章纲", "《夜巡档案》第3章章纲 修订版"),
        ), start=1):
            body = f"{heading}\n\n- 首句对话设计：审讯室灯光骤暗，证人推翻昨日口供并交出一份伪造值班表。\n- 本章推进：主角反向核对指纹时间线，揪出档案室真正内鬼。"
            _enter_novel_turn(db, session_id, turn_id, f"写{target_name}")
            _response_for(session_id, f"{turn_id}:api:1", content=body, finish_reason="stop")
            _response_for(session_id, f"{turn_id}:api:2")
            saved = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": target_name, "from_reply": True},
                session_id=session_id, turn_id=turn_id, api_request_id=f"{turn_id}:api:2",
            ))
            assert saved.get("ok") is not False, (heading, saved)
            assert "伪造值班表" in _read_doc(session_id, saved["document"]["id"])

        # 2) 跨阶段续写与参考排除：上一任务为 novel/outline 时，章纲与章节正文切换必须准确
        tre = _plugin_module("task_requirement_extract")
        prev_novel = {"creative": True, "output_kind": "novel"}
        prev_outline = {"creative": True, "output_kind": "outline"}
        _, next_outline, _ = tre.extract({"original_text": "继续写下一批章纲"}, prev_novel)
        assert next_outline["creative"] is True and next_outline["output_kind"] == "outline", next_outline

        for text in ("根据章纲写第十一章", "根据章纲写第十一章正文", "继续写第十一章", "接着写下一章"):
            _, next_chapter, _ = tre.extract({"original_text": text}, prev_outline)
            assert next_chapter["creative"] is True and next_chapter["output_kind"] == "novel", (text, next_chapter)
    finally:
        db.close()


def test_historical_outline_save_binding_dedupe_and_authority(employee):
    """回归阻断1/3/5：走真实 novel-1-0 入口验证历史章纲保存的作品/批次/类型绑定、权威历史正文入库与同轮并发/重复保存防重入。"""
    from concurrent.futures import ThreadPoolExecutor
    from model_tools import handle_function_call

    session_id = "novel-hist-bind"
    db = _activate_novel_session(employee, session_id)
    try:
        book_a_1_2 = _multi_chapter_outline("《风雨归舟》第1—2章章纲", 1, 2)
        book_a_sequel_1_2 = _multi_chapter_outline("《风雨归舟续集》第1—2章章纲", 1, 2)
        book_b_1_2 = (
            "# 《迷雾》第1—2章章纲\n\n## 阶段总控\n\n"
            "- 对比《风雨归舟》的节奏，本卷开局聚焦迷雾港失踪案。\n\n"
            "## 第1章 迷雾初现\n\n- 首句对话设计：码头老船工提起十年前沉船往事。\n- 本章推进：主角潜入旧船舱找到线索。\n\n"
            "## 第2章 暗潮逼近\n\n- 首句对话设计：巡逻警哨突然响彻港口。\n- 本章推进：主角藏起账本脱身。"
        )
        book_c_1_10 = _multi_chapter_outline("《发配死峰后，我靠捡废徒成仙》第1—10章章纲", 1, 10)
        book_c_11_20 = _multi_chapter_outline("《发配死峰后，我靠捡废徒成仙》第11—20章章纲", 11, 20)

        for tid, req, resp in (
            ("h1", "写《风雨归舟》第1-2章章纲", book_a_1_2),
            ("h1s", "写《风雨归舟续集》第1-2章章纲", book_a_sequel_1_2),
            ("h2", "写《迷雾》第1-2章章纲", book_b_1_2),
            ("h3", "写《发配死峰后，我靠捡废徒成仙》第1-10章章纲", book_c_1_10),
            ("h4", "继续写《发配死峰后，我靠捡废徒成仙》第11-20章章纲", book_c_11_20),
        ):
            _enter_novel_turn(db, session_id, tid, req)
            db.append_message(session_id, role="assistant", content=resp, finish_reason="stop", message_uid=f"a-{tid}")

        rt = _plugin_module("reply_text")

        # 1) 同章异书（含子串续集《风雨归舟续集》与正文引用“对比《风雨归舟》”的《迷雾》）：点名《风雨归舟》必须精准命中《风雨归舟》本体
        _enter_novel_turn(db, session_id, "h5", "把《风雨归舟》第1—2章章纲保存成文件。")
        _response_for(session_id, "h5:api:1")
        wrong_kind = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "novel", "name": "《风雨归舟》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="h5", api_request_id="h5:api:1",
        ))
        assert wrong_kind["ok"] is False and wrong_kind["blocked_reason"] == "manuscript_not_streamed", wrong_kind

        wrong_book = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《迷雾》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="h5", api_request_id="h5:api:1",
        ))
        assert wrong_book["ok"] is False and wrong_book["blocked_reason"] == "manuscript_not_streamed", wrong_book

        saved_a = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《风雨归舟》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="h5", api_request_id="h5:api:1",
        ))
        assert saved_a.get("ok") is not False, saved_a
        body_a = _read_doc(session_id, saved_a["document"]["id"])
        assert "《风雨归舟》" in body_a and "《风雨归舟续集》" not in body_a and "《迷雾》" not in body_a

        # 1b) 回归第2轮阻断5：同一响应第一次带 turn_id 保存后，省略 turn_id 换名重存必须被已验证本轮键拦住
        dup_missing_turn = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《风雨归舟》第1—2章章纲 无轮次重存", "from_reply": True},
            session_id=session_id, turn_id="", api_request_id="h5:api:1",
        ))
        assert dup_missing_turn["ok"] is False and dup_missing_turn["blocked_reason"] == "manuscript_not_streamed", dup_missing_turn

        # 1c) 回归第2轮阻断3：同一回复含两份章纲时，用户只说“把章纲保存成文件”存在歧义，模型传书名或内联全文都不得私自挑一份；
        # 要求保存“最新版”时，传入旧版全文不得越过最新版向前翻旧稿
        two_outlines = book_a_1_2 + "\n\n" + book_a_sequel_1_2
        _enter_novel_turn(db, session_id, "h5b", "一次写出两本书的第1-2章章纲")
        db.append_message(session_id, role="assistant", content=two_outlines, finish_reason="stop", message_uid="a-h5b")
        _enter_novel_turn(db, session_id, "h5c", "把章纲保存成文件。")
        _response_for(session_id, "h5c:api:1")
        ambig_name = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《风雨归舟》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="h5c", api_request_id="h5c:api:1",
        ))
        assert ambig_name["ok"] is False and ambig_name["blocked_reason"] == "manuscript_not_streamed", ambig_name
        ambig_inline = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《风雨归舟》第1—2章章纲", "content": book_a_1_2},
            session_id=session_id, turn_id="h5c", api_request_id="h5c:api:1",
        ))
        assert ambig_inline["ok"] is False and ambig_inline["blocked_reason"] == "manuscript_not_streamed", ambig_inline

        # 写一份最新版第11-20章章纲，随后要求“保存最新章纲”，传入旧版 book_c_11_20 不得向前翻旧稿
        book_c_11_20_v2 = book_c_11_20.replace("风波起势与破局节点11", "最新修订版破局节点11")
        _enter_novel_turn(db, session_id, "h5d", "重写一版《发配死峰后，我靠捡废徒成仙》第11-20章章纲")
        db.append_message(session_id, role="assistant", content=book_c_11_20_v2, finish_reason="stop", message_uid="a-h5d")
        _enter_novel_turn(db, session_id, "h5e", "把《发配死峰后，我靠捡废徒成仙》第11-20章最新版章纲保存成文件。")
        _response_for(session_id, "h5e:api:1")
        old_ver_rejected = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第11—20章章纲", "content": book_c_11_20},
            session_id=session_id, turn_id="h5e", api_request_id="h5e:api:1",
        ))
        assert old_ver_rejected["ok"] is False and old_ver_rejected["blocked_reason"] == "manuscript_not_streamed", old_ver_rejected

        # 2) 同书异批 + 热缓存指向其他批次：用户指定第1—10章，工具错传第11—20章必拒；传第1—10章成功取回第1—10章
        _response_for(session_id, "h4:api:9", content=book_c_11_20, finish_reason="stop")  # 制造热缓存指向 11-20
        _enter_novel_turn(db, session_id, "h6", "将《发配死峰后，我靠捡废徒成仙》第1-10章的章纲保存成文件给我。")
        _response_for(session_id, "h6:api:1")
        wrong_batch = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第11—20章章纲", "from_reply": True},
            session_id=session_id, turn_id="h6", api_request_id="h6:api:1",
        ))
        assert wrong_batch["ok"] is False and wrong_batch["blocked_reason"] == "manuscript_not_streamed", wrong_batch

        # 同一轮空响应并发两次保存同一历史稿（不同名称），只允许成功 1 次、另 1 次被原子占位拒绝
        def call_save(name):
            return json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": name, "from_reply": True},
                session_id=session_id, turn_id="h6", api_request_id="h6:api:1",
            ))

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(call_save, "《发配死峰后，我靠捡废徒成仙》第1—10章章纲")
            f2 = pool.submit(call_save, "《发配死峰后，我靠捡废徒成仙》第1—10章章纲 副本")
            results = [f1.result(), f2.result()]
        succeeded = [r for r in results if r.get("ok") is not False]
        blocked = [r for r in results if r.get("ok") is False and r.get("blocked_reason") == "manuscript_not_streamed"]
        assert len(succeeded) == 1 and len(blocked) == 1, results
        c1_body = _read_doc(session_id, succeeded[0]["document"]["id"])
        assert "第1章" in c1_body and "第10章" in c1_body and "第11章" not in c1_body

        # 同轮下一跳空响应再次用 content 方式重存同一份第1—10章章纲也必须被拦截，防止生成第二个 ID
        _response_for(session_id, "h6:api:2")
        dup_same_turn = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—10章章纲 二次", "content": book_c_1_10},
            session_id=session_id, turn_id="h6", api_request_id="h6:api:2",
        ))
        assert dup_same_turn["ok"] is False and dup_same_turn["blocked_reason"] == "manuscript_not_streamed", dup_same_turn

        # 3) 新一轮明确保存“转化成文件，写进word文档。”（无明确范围仅看最近一条最新版 11-20），先走 content 成功，再同轮 from_reply 重存被拒
        rt._UNSAVED_REPLY.clear()
        _enter_novel_turn(db, session_id, "h7", "转化成文件，写进word文档。")
        _response_for(session_id, "h7:api:1")
        saved_c2 = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第11—20章章纲", "content": book_c_11_20_v2},
            session_id=session_id, turn_id="h7", api_request_id="h7:api:1",
        ))
        assert saved_c2.get("ok") is not False, saved_c2
        c2_body = _read_doc(session_id, saved_c2["document"]["id"])
        assert "最新修订版破局节点11" in c2_body and "第20章" in c2_body

        _response_for(session_id, "h7:api:2")
        dup_from_reply = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第11—20章章纲 复存", "from_reply": True},
            session_id=session_id, turn_id="h7", api_request_id="h7:api:2",
        ))
        assert dup_from_reply["ok"] is False and dup_from_reply["blocked_reason"] == "manuscript_not_streamed", dup_from_reply
    finally:
        db.close()


def test_historical_save_guards_reject_appended_tail_denial_quotes_and_truncation(employee):
    """回归阻断1/2/4：追加 ## 下一步 新剧情、from_reply+content 混合改写、多句引文/后置撤回/解释/先改后存、以及全路径截断屏障都必须 fail-closed 拦截且不新增稿件。"""
    from model_tools import handle_function_call

    session_id = "novel-hist-guards"
    db = _activate_novel_session(employee, session_id)
    try:
        outline_1_2 = _multi_chapter_outline("《发配死峰后，我靠捡废徒成仙》第1—2章章纲", 1, 2)
        _enter_novel_turn(db, session_id, "g1", "写《发配死峰后，我靠捡废徒成仙》第1-2章章纲")
        db.append_message(session_id, role="assistant", content=outline_1_2, finish_reason="stop", message_uid="a-g1")
        before_count = len(_docs_for(session_id))

        # 1) 阻断1：在已展示原稿末尾追加 “## 下一步\n未展示新剧情”，以及历史轮次 from_reply=true + content 混合传参改写稿，均必须拒绝
        _enter_novel_turn(db, session_id, "g2", "将《发配死峰后，我靠捡废徒成仙》第1-2章的章纲保存成文件给我。")
        _response_for(session_id, "g2:api:1")
        appended = outline_1_2 + "\n\n## 下一步\n\n（未展示的暗中追加新剧情：第三章反派直接陨落）"
        blocked_tail = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": appended},
            session_id=session_id, turn_id="g2", api_request_id="g2:api:1",
        ))
        assert blocked_tail["ok"] is False and blocked_tail["blocked_reason"] == "manuscript_not_streamed", blocked_tail

        _response_for(session_id, "g2:api:2")
        blocked_mixed = json.loads(handle_function_call(
            "drama_agent_document",
            {
                "action": "save", "kind": "outline",
                "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲",
                "from_reply": True, "content": appended,
            },
            session_id=session_id, turn_id="g2", api_request_id="g2:api:2",
        ))
        assert blocked_mixed["ok"] is False and blocked_mixed["blocked_reason"] == "manuscript_not_streamed", blocked_mixed
        assert len(_docs_for(session_id)) == before_count

        # 2) 阻断1/4：只读/否定/带宾语否定/后置撤回/确认疑问/跨句引文/询问保存机制/先改后存，含混合传参全部不得误授权或写入新剧情
        for idx, bad_req in enumerate((
            "只读，不要保存。",
            "把这份章纲先不要写成文件。",
            "把章纲保存成文件，算了，别保存了。",
            "把章纲保存为文件。取消保存。",
            "先保存章纲，但不要把章纲保存成文件。",
            "把章纲保存成文件吗？",
            "把台词改成“稍等。把这份章纲保存成文件。”",
            "将这份章纲的保存方式解释一下。",
            "把第1—2章章纲润色完再保存成文件。",
            "把章纲改一下再保存成文件。",
        ), start=1):
            tid = f"g4_{idx}"
            _enter_novel_turn(db, session_id, tid, bad_req)
            _response_for(session_id, f"{tid}:api:1")
            res_c = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
                session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:1",
            ))
            assert res_c["ok"] is False and res_c["blocked_reason"] == "manuscript_not_streamed", (bad_req, res_c)
            _response_for(session_id, f"{tid}:api:2")
            res_f = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
                session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:2",
            ))
            assert res_f["ok"] is False and res_f["blocked_reason"] == "manuscript_not_streamed", (bad_req, res_f)
            if bad_req in ("只读，不要保存。", "把这份章纲先不要写成文件。", "把台词改成“稍等。把这份章纲保存成文件。”", "把章纲保存成文件吗？"):
                _response_for(session_id, f"{tid}:api:3")
                res_m = json.loads(handle_function_call(
                    "drama_agent_document",
                    {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
                    session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:3",
                ))
                assert res_m["ok"] is False and res_m["blocked_reason"] == "manuscript_not_streamed", (bad_req, res_m)
        assert len(_docs_for(session_id)) == before_count

        # 3) 阻断2：上一条回复为 content=None / 含 tool_calls 的 length 截断、或同批重写截断后点名“最新章纲”，以及当跳空白/工作说明截断，全部必须拒绝
        _response_for(session_id, "g1:api:9", content=outline_1_2, finish_reason="stop")  # 刻意保留旧稿在热缓存
        _enter_novel_turn(db, session_id, "g5", "重写《发配死峰后，我靠捡废徒成仙》第1-2章章纲")
        db.append_message(
            session_id, role="assistant", content=None,
            tool_calls=[{"id": "tc-1", "type": "function", "function": {"name": "drama_agent_document", "arguments": "{}"}}],
            finish_reason="length", message_uid="a-g5",
        )

        _enter_novel_turn(db, session_id, "g6", "保存成文件")
        for api_idx, tool_args in enumerate((
            {"action": "save", "kind": "outline", "name": "当前章纲", "from_reply": True},
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
        ), start=1):
            _response_for(session_id, f"g6:api:{api_idx}")
            blocked_t = json.loads(handle_function_call(
                "drama_agent_document", tool_args,
                session_id=session_id, turn_id="g6", api_request_id=f"g6:api:{api_idx}",
            ))
            assert blocked_t["ok"] is False and blocked_t["blocked_reason"] == "manuscript_not_streamed", (tool_args, blocked_t)

        # 同批重写截断后，要求保存该书“最新章纲”绝不得回捞旧版
        _enter_novel_turn(db, session_id, "g6b", "把《发配死峰后，我靠捡废徒成仙》最新章纲保存成文件。")
        _response_for(session_id, "g6b:api:1")
        blocked_latest = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="g6b", api_request_id="g6b:api:1",
        ))
        assert blocked_latest["ok"] is False and blocked_latest["blocked_reason"] == "manuscript_not_streamed", blocked_latest

        # 当跳空白截断直接传 content，或当跳截断的是工作说明并传 from_reply，以及空白截断混合传参，全部必须拒绝
        _enter_novel_turn(db, session_id, "g7", "把《发配死峰后，我靠捡废徒成仙》第1-2章章纲保存成文件。")
        _response_for(session_id, "g7:api:1", content="", finish_reason="length")
        blocked_empty_content = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
            session_id=session_id, turn_id="g7", api_request_id="g7:api:1",
        ))
        assert blocked_empty_content["ok"] is False and blocked_empty_content["blocked_reason"] == "manuscript_not_streamed", blocked_empty_content

        _response_for(session_id, "g7:api:2", content="我先核对一下稿件，稍后保存", finish_reason="length")
        blocked_trunc_note = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="g7", api_request_id="g7:api:2",
        ))
        assert blocked_trunc_note["ok"] is False and blocked_trunc_note["blocked_reason"] == "manuscript_not_streamed", blocked_trunc_note

        _enter_novel_turn(db, session_id, "g8", "写第3章正文")
        _response_for(session_id, "g8:api:1", content="", finish_reason="length")
        blocked_empty_trunc = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": outline_1_2},
            session_id=session_id, turn_id="g8", api_request_id="g8:api:1",
        ))
        assert blocked_empty_trunc["ok"] is False and blocked_empty_trunc["blocked_reason"] == "manuscript_not_streamed", blocked_empty_trunc
        assert len(_docs_for(session_id)) == before_count
    finally:
        db.close()


def _read_doc_full(session_id: str, doc_id: str) -> str:
    """分页读全长稿件，避免默认 12,000 字符截断掩盖中间缺章。"""
    from model_tools import handle_function_call

    parts = []
    start_char = 0
    sha = None
    while True:
        req = {"action": "read", "document_id": doc_id, "start_char": start_char, "max_chars": 8000}
        if sha:
            req["content_sha256"] = sha
        payload = json.loads(handle_function_call("drama_agent_document", req, session_id=session_id))
        assert payload.get("ok") is not False, payload
        doc = payload["document"]
        parts.append(doc.get("content") or "")
        sha = payload.get("content_sha256") or sha
        next_start = payload.get("next_start_char")
        if not payload.get("has_more") or next_start is None or next_start <= start_char:
            break
        start_char = next_start
    return "".join(parts)


def _read_docx_text(path: str) -> str:
    """直接解包回读真实生成的 Word (.docx) 正文，验证导出文件未丢章或截断。"""
    import zipfile
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(path) as archive:
        xml_bytes = archive.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    return "\n".join("".join(p.itertext()) for p in root.iter() if p.tag.endswith("}p"))


def _make_long_outline(title: str, start: int, end: int) -> str:
    sections = [
        f"# {title}",
        "",
        "## 阶段总控",
        "",
        f"- 阶段范围：第{start}—{end}章完整章纲，覆盖全卷核心冲突升级、代价兑现、人物弧光推进与章末悬念钩子轮换。",
        "",
        "---",
    ]
    for idx in range(start, end + 1):
        sections.extend([
            "",
            f"## 第{idx}章 风波起势与破局节点{idx}",
            "",
            f"- 首句对话设计（带冲突与信息差）：外门执法执事在第{idx}章开场把染血账册拍在石案上，当众质问沉渊峰为何截留宗门灵炭配额，又为何私下收纳主峰退婚弃徒，言语之间步步紧逼并试图当场封禁山门灵泉。",
            f"- 本章目标：推进第{idx}章阶段核心矛盾，借真实代价与局部受挫抬高悬念，绝不让反派轻易降智送人头，同时埋下后续宗门大比预选赛、正赛与幕后长老勾结外敌的多层伏笔。",
            f"- 实质推进：晏长辞先以旧规条文与当年师尊亲笔封峰批文反制执法堂越权搜查，随即让顾清霜以柴刀残锋硬接执法弟子三记试探杀招，铁牛顶住外围铁索合围阵势并在虎口震裂的代价下抢回断碑残片，苏小药用自配清心散压制寒毒蔓延，沈知微借焦炭与残血在石阶上画出半道周天星辰微阵反震强敌，第{idx}章收束于更高层级的暗线威胁浮出水面。",
            f"- 情绪兑现：压迫试探（主峰施压、封山搜查）→ 局势吃紧（弟子相继负伤、防线出现缺口）→ 借势破局（以旧规与微阵当众立威、反打执法堂脸面）→ 章末留钩（长老暗手已动、顾家旧账浮出水面）。",
            f"- 场景调度与细节锚点：第{idx}章前段落在沉渊峰破败石阶与青灰断碑之间，寒风卷起灵炭灰屑，执法堂红漆封条在石门上猎猎作响；后段转至后山药田与废丹炉旁，火光映出柴刀新褪半寸的雪亮锋刃，节奏紧贴番茄爽文三拍推进，不插水字独白。",
            f"- 伏笔与人物记忆点：晏长辞表面懒散晒太阳实则步步算尽代价，顾清霜柴刀铁锈剥落半寸露出斩道残锋剑意，铁牛血气锻体再进半阶，第{idx}章为下一章的因果反哺与大比抽签暗算提前铺设实证。",
            f"- 章末未解问题：高台之上主峰长老盯着第{idx}章留下的剑痕与阵纹，脸色阴沉得几乎滴出水来，低声吩咐心腹立刻启封青州顾家与外门司仪两枚暗棋。",
        ])
    return "\n".join(sections)


def test_long_outline_followup_after_failure_note_and_cross_agent_recovery(employee):
    """回归阻断1/6与建议：
    1. 14,000+ 字 20 章长章纲在模型切换前缀 + 跨助手版本切回 + 插入失败说明后，连续 5 次交替 from_reply/content 催存均可成功；
    2. 分页读全比对规范化全文、校验全部 20 个章节标题，并回读真实 .docx 文件；
    3. “怎么不保存？”与“为什么不保存成文件？”不再被 read_only 误拦截。
    """
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call

    session_id = "novel-long-failure-followup"
    db = _activate_novel_session(employee, session_id)
    try:
        cap = _plugin_module("capability_selection")
        da = _plugin_module("delivery_authorization")

        # 1) 在 novel-1-2 下流式展示 14,000+ 字第 41—60 章章纲，再经“模型切换前缀”切回 novel-1-0，验证真正跨助手版本找回
        switch_to_12 = (
            "【本轮语言偏好】\n简体中文\n"
            "【本轮创作能力】\n" + json.dumps({"agent": "novel-1-2", "skills": []}, ensure_ascii=False) + "\n"
            "【本轮能力操作】\n" + json.dumps([{"id": "novel-1-2", "action": "enable"}], ensure_ascii=False) + "\n\n"
            "【用户本轮消息】\n输出第41—60章章纲。"
        )
        db.append_message(session_id, role="user", content=switch_to_12, message_uid="u-cross-12")
        invoke_hook("pre_llm_call", session_id=session_id, turn_id="cross12", user_message=switch_to_12,
                    conversation_history=db.get_messages(session_id, include_compacted=True, include_ancestors=True))

        long_outline = _make_long_outline("《发配死峰后，我靠捡废徒成仙》第41—60章章纲", 41, 60)
        assert len(long_outline) > 12500
        db.append_message(session_id, role="assistant", content=long_outline, finish_reason="stop", message_uid="a-41-60")

        model_switch_prefix = (
            "[System: The active model for this chat has changed to gemini-4-hydrogen via provider studio-model-test. "
            "From this point forward, use this runtime metadata when answering questions about what model/provider is active.]\n\n"
        )
        switch_back_10 = model_switch_prefix + (
            "【本轮语言偏好】\n简体中文\n"
            "【本轮创作能力】\n" + json.dumps({"agent": "novel-1-0", "skills": []}, ensure_ascii=False) + "\n"
            "【本轮能力操作】\n" + json.dumps([{"id": "novel-1-0", "action": "enable"}], ensure_ascii=False) + "\n\n"
            "【用户本轮消息】\n把第41—60章章纲保存成文件。"
        )
        assert cap.invocation_commands(switch_back_10) == [("调用", "novel-1-0")]
        assert cap.strip_model_switch_prefix(model_switch_prefix + "请保存成文件").startswith("[System:")

        db.append_message(session_id, role="user", content=switch_back_10, message_uid="u-cross-10")
        invoke_hook("pre_llm_call", session_id=session_id, turn_id="cross10", user_message=switch_back_10,
                    conversation_history=db.get_messages(session_id, include_compacted=True, include_ancestors=True))

        # 模拟一次失败的保存工具调用 + 助手正常结束的失败说明（此前会阻断后续所有未点名催存）
        db.append_message(
            session_id, role="assistant", content=None,
            tool_calls=[{"id": "tc-fail-1", "type": "function", "function": {"name": "drama_agent_document", "arguments": json.dumps({"action": "save"})}}],
            finish_reason="tool_calls", message_uid="a-tc-fail-1",
        )
        db.append_message(
            session_id, role="tool",
            content=json.dumps({"ok": False, "blocked_reason": "manuscript_not_streamed"}, ensure_ascii=False),
            tool_name="drama_agent_document", tool_call_id="tc-fail-1", message_uid="t-fail-1",
        )
        db.append_message(
            session_id, role="assistant",
            content="抱歉，刚才保存失败，未生成可下载文件。",
            finish_reason="stop", message_uid="a-fail-note-1",
        )

        # 2) 在失败说明之后，连续 5 次用不同自然催存/责问句交替 from_reply 与 content 保存，全部必须成功并回读验证全文与 Word
        prompts = (
            ("f1", "我没有看到你给我的文件。", "from_reply"),
            ("f2", "怎么不保存？", "content"),
            ("f3", "为什么不保存成文件？", "from_reply"),
            ("f4", "我要的是文件，你一直不保存成文件是几个意思？！", "content"),
            ("f5", "你能把前面生成的内容重新保存成文件给我吗？", "from_reply"),
        )
        expected_norm = da._format_only_normalize(long_outline)
        for idx, (tid, prompt, mode) in enumerate(prompts, start=1):
            _enter_novel_turn(db, session_id, tid, prompt)
            # 模拟当前发出的工具调用行已写入 DB（finish_reason='tool_calls'，且测试 tool_calls=[] 空数组也不当作最终成稿）
            db.append_message(
                session_id, role="assistant", content="正在保存中",
                tool_calls=None, finish_reason="tool_calls", message_uid=f"a-tc-{tid}",
            )
            _response_for(session_id, f"{tid}:api:1")
            args = (
                {"action": "save", "kind": "outline", "name": f"《发配死峰后，我靠捡废徒成仙》第41—60章章纲", "content": long_outline}
                if mode == "content"
                else {"action": "save", "kind": "outline", "name": f"《发配死峰后，我靠捡废徒成仙》第41—60章章纲", "from_reply": True}
            )
            saved = json.loads(handle_function_call(
                "drama_agent_document", args,
                session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:1",
            ))
            assert saved.get("ok") is not False, (prompt, mode, saved)
            if idx == 1:
                full_text = _read_doc_full(session_id, saved["document"]["id"])
                assert da._format_only_normalize(full_text) == expected_norm
                for ch in range(41, 61):
                    assert f"第{ch}章" in full_text
                export_path = (saved.get("receipt") or {}).get("path") or (saved["document"].get("export") or {}).get("path")
                assert export_path, saved
                docx_text = _read_docx_text(export_path)
                for ch in range(41, 61):
                    assert f"第{ch}章" in docx_text
            # 插入一条新的失败说明，验证后续几轮依然能穿透多条失败说明找到完整原稿
            db.append_message(
                session_id, role="assistant",
                content="抱歉，刚才未能同步完成文件保存，我立刻为您重试。",
                finish_reason="stop", message_uid=f"a-note-{tid}",
            )
    finally:
        db.close()


def test_denial_mixed_inline_chitchat_and_continuation_guards(employee):
    """回归阻断2/3/4：
    1. 历史定语（“之前输出过的”）不再误入 new_creative，混传未展示尾段被拒、同轮换名不得存两份；
    2. 明确撤回、否定问句与禁存词（“还是不保存了”“你能不能不保存成文件？”“请你不保存，明白吗？”“请勿保存”“不需要保存”）全部拒绝；
    3. 纯引文、普通闲聊、续写下一章与前轮禁存后的“谢谢。”不得授权保存历史旧稿；
    4. “润色完再保存”混传未展示尾段不得借 inline_fallback 落库。
    """
    from model_tools import handle_function_call

    session_id = "novel-strict-auth-guards"
    db = _activate_novel_session(employee, session_id)
    try:
        da = _plugin_module("delivery_authorization")
        delivery = _plugin_module("agent_delivery")

        outline_1_2 = _multi_chapter_outline("《发配死峰后，我靠捡废徒成仙》第1—2章章纲", 1, 2)
        _enter_novel_turn(db, session_id, "s0", "写《发配死峰后，我靠捡废徒成仙》第1-2章章纲")
        db.append_message(session_id, role="assistant", content=outline_1_2, finish_reason="stop", message_uid="a-s0")
        before_count = len(_docs_for(session_id))
        appended = outline_1_2 + "\n\n## 第3章 暗中追加\n\n未在聊天中展示的全新剧情尾段，严禁通过参数偷写入库。"

        # 1) 阻断2：“之前输出过的”混传未展示尾段必须拒绝，且同轮换名重存不得生成第 2 份；
        # 含“把之前输出过的章纲再存一份”同样不得误入 new_creative 绕过历史校验
        for tid_idx, mixed_req in enumerate((
            "你一直不保存成文件是几个意思？！帮我把之前输出过的章纲保存成文件。",
            "把之前输出过的章纲再存一份",
        ), start=1):
            tid = f"m_hist_{tid_idx}"
            _enter_novel_turn(db, session_id, tid, mixed_req)
            _response_for(session_id, f"{tid}:api:1")
            blocked_tail = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
                session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:1",
            ))
            assert blocked_tail["ok"] is False and blocked_tail["blocked_reason"] == "manuscript_not_streamed", (mixed_req, blocked_tail)
            assert len(_docs_for(session_id)) == before_count

        # 传与历史一致的正文可以成功 1 次，但同轮换名再存必须被原子占位拦截
        _response_for(session_id, "m_hist_2:api:2")
        saved_once = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": outline_1_2},
            session_id=session_id, turn_id="m_hist_2", api_request_id="m_hist_2:api:2",
        ))
        assert saved_once.get("ok") is not False, saved_once
        assert len(_docs_for(session_id)) == before_count + 1
        assert "暗中追加" not in _read_doc(session_id, saved_once["document"]["id"])

        _response_for(session_id, "m_hist_2:api:3")
        dup_rename = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲 换名副本", "from_reply": True, "content": outline_1_2},
            session_id=session_id, turn_id="m_hist_2", api_request_id="m_hist_2:api:3",
        ))
        assert dup_rename["ok"] is False and dup_rename["blocked_reason"] == "manuscript_not_streamed", dup_rename
        assert len(_docs_for(session_id)) == before_count + 1

        # 单独“润色完再保存”以及“继续写章纲，写完保存成文件”混传未展示尾段均必须拒绝且不回捞旧稿
        after_first = len(_docs_for(session_id))
        for tid_e, req_e in (
            ("m2", "把第1—2章章纲润色完再保存成文件。"),
            ("m2b", "继续写章纲，写完保存成文件"),
        ):
            _enter_novel_turn(db, session_id, tid_e, req_e)
            for api_i, payload in enumerate((
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
            ), start=1):
                _response_for(session_id, f"{tid_e}:api:{api_i}")
                res_e = json.loads(handle_function_call(
                    "drama_agent_document", payload,
                    session_id=session_id, turn_id=tid_e, api_request_id=f"{tid_e}:api:{api_i}",
                ))
                assert res_e["ok"] is False and res_e["blocked_reason"] == "manuscript_not_streamed", (req_e, payload, res_e)
        assert len(_docs_for(session_id)) == after_first

        # 1b) 数据库已有原生历史但本轮身份不符（篡改 delivery_input UID）必须 fail-closed 拒绝，不得降级为 new_creative
        req_ctrl = _plugin_module("requirement_control")
        _enter_novel_turn(db, session_id, "m_mismatch", "写第3章正文")
        st_mismatch = req_ctrl._current(session_id)
        st_mismatch["delivery_input"]["row"]["message_uid"] = "uid-forged-mismatch"
        _response_for(session_id, "m_mismatch:api:1")
        blocked_mismatch = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
            session_id=session_id, turn_id="m_mismatch", api_request_id="m_mismatch:api:1",
        ))
        assert blocked_mismatch["ok"] is False and blocked_mismatch["blocked_reason"] == "manuscript_not_streamed", blocked_mismatch
        assert len(_docs_for(session_id)) == after_first

        # 2) 阻断3：撤回、否定问句、请勿/不需要/不能/请不要帮我保存、请勿输出文件均必须拦截（自动补存 + 两种保存调用全覆盖）
        for idx, deny_req in enumerate((
            "还是不保存了。",
            "你能不能不保存成文件？",
            "请你不保存，明白吗？",
            "请勿保存。",
            "不需要保存成文件。",
            "请不要帮我保存成文件。",
            "请勿输出文件。",
            "不能保存成文件。",
            "不能帮我导出文件。",
            "你一直不保存，算了别保存了。",
        ), start=1):
            assert delivery._auto_capture_allowed(deny_req) is False, deny_req
            assert da.parse_save_directive(deny_req)["auto_allowed"] is False, deny_req
            tid = f"deny_{idx}"
            _enter_novel_turn(db, session_id, tid, deny_req)
            for api_i, payload in enumerate((
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
            ), start=1):
                _response_for(session_id, f"{tid}:api:{api_i}")
                res = json.loads(handle_function_call(
                    "drama_agent_document", payload,
                    session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:{api_i}",
                ))
                assert res["ok"] is False and res["blocked_reason"] == "manuscript_not_streamed", (deny_req, payload, res)
        assert len(_docs_for(session_id)) == after_first

        # 2b) 礼貌请求“能不能导出成 Word 发我？”与催存责问“怎么还没/还不保存？”必须正常放行且不放行未展示尾段
        plain_docs = _plugin_module("plain_documents")
        assert plain_docs._delivery_requested("能不能导出成 Word 发我？") is True
        assert plain_docs._delivery_requested("不能导出成 Word") is False
        for idx, polite_req in enumerate((
            "怎么还没保存？",
            "怎么还不保存？",
            "能不能导出成 Word 发我？",
        ), start=1):
            tid_p = f"polite_{idx}"
            _enter_novel_turn(db, session_id, tid_p, polite_req)
            _response_for(session_id, f"{tid_p}:api:1")
            blocked_tail = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True, "content": appended},
                session_id=session_id, turn_id=tid_p, api_request_id=f"{tid_p}:api:1",
            ))
            assert blocked_tail["ok"] is False and blocked_tail["blocked_reason"] == "manuscript_not_streamed", (polite_req, blocked_tail)
            _response_for(session_id, f"{tid_p}:api:2")
            ok_save = json.loads(handle_function_call(
                "drama_agent_document",
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
                session_id=session_id, turn_id=tid_p, api_request_id=f"{tid_p}:api:2",
            ))
            assert ok_save.get("ok") is not False, (polite_req, ok_save)
        after_first = len(_docs_for(session_id))

        # 3) 阻断4：纯引文、评价问句（含“你觉得这份文件怎么样”）、续写下一章、前轮禁存后的“谢谢。”一律不得授权保存历史旧稿
        _enter_novel_turn(db, session_id, "prev_no_save", "只在聊天中写出章纲，不要保存。")
        db.append_message(session_id, role="assistant", content=outline_1_2, finish_reason="stop", message_uid="a-prev-no-save")
        for idx, non_delivery_req in enumerate((
            "“把章纲保存成文件。”",
            "你觉得这个故事怎么样？",
            "你觉得这份文件怎么样？",
            "继续下一章。",
            "谢谢。",
        ), start=1):
            tid = f"non_deliv_{idx}"
            _enter_novel_turn(db, session_id, tid, non_delivery_req)
            for api_i, payload in enumerate((
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "from_reply": True},
                {"action": "save", "kind": "outline", "name": "《发配死峰后，我靠捡废徒成仙》第1—2章章纲", "content": outline_1_2},
            ), start=1):
                _response_for(session_id, f"{tid}:api:{api_i}")
                res = json.loads(handle_function_call(
                    "drama_agent_document", payload,
                    session_id=session_id, turn_id=tid, api_request_id=f"{tid}:api:{api_i}",
                ))
                assert res["ok"] is False and res["blocked_reason"] == "manuscript_not_streamed", (non_delivery_req, payload, res)
        assert len(_docs_for(session_id)) == after_first

        # 4) 阻断1复审：先展示甲再展示乙，点名保存甲失败后说“重试一下”必须继承甲的目标约束，不得误存乙；
        # 且读稿(read)失败不得被当作保存失败穿透普通回复
        book_jia = _multi_chapter_outline("《风雨归舟》第1—2章章纲", 1, 2)
        book_yi = _multi_chapter_outline("《迷雾港》第1—2章章纲", 1, 2)
        _enter_novel_turn(db, session_id, "jia_gen", "写《风雨归舟》第1-2章章纲")
        db.append_message(session_id, role="assistant", content=book_jia, finish_reason="stop", message_uid="a-jia")
        _enter_novel_turn(db, session_id, "yi_gen", "写《迷雾港》第1-2章章纲")
        db.append_message(session_id, role="assistant", content=book_yi, finish_reason="stop", message_uid="a-yi")

        _enter_novel_turn(db, session_id, "jia_save_fail", "把《风雨归舟》第1-2章章纲保存成文件。")
        db.append_message(
            session_id, role="assistant", content=None,
            tool_calls=[{"id": "tc-jia-fail", "type": "function", "function": {"name": "drama_agent_document", "arguments": json.dumps({"action": "save"})}}],
            finish_reason="tool_calls", message_uid="a-tc-jia-fail",
        )
        db.append_message(
            session_id, role="tool",
            content=json.dumps({"ok": False, "blocked_reason": "manuscript_not_streamed"}, ensure_ascii=False),
            tool_name="drama_agent_document", tool_call_id="tc-jia-fail", message_uid="t-jia-fail",
        )
        db.append_message(session_id, role="assistant", content="抱歉，刚才保存失败，未生成可下载文件。", finish_reason="stop", message_uid="a-jia-note")

        _enter_novel_turn(db, session_id, "jia_retry", "重试一下")
        _response_for(session_id, "jia_retry:api:1")
        wrong_yi = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《迷雾港》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="jia_retry", api_request_id="jia_retry:api:1",
        ))
        assert wrong_yi["ok"] is False and wrong_yi["blocked_reason"] == "manuscript_not_streamed", wrong_yi

        _response_for(session_id, "jia_retry:api:2")
        saved_jia = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": "outline", "name": "《风雨归舟》第1—2章章纲", "from_reply": True},
            session_id=session_id, turn_id="jia_retry", api_request_id="jia_retry:api:2",
        ))
        assert saved_jia.get("ok") is not False, saved_jia
        jia_text = _read_doc(session_id, saved_jia["document"]["id"])
        assert "《风雨归舟》" in jia_text and "《迷雾港》" not in jia_text
    finally:
        db.close()


def test_reconcile_respects_disable_invalid_ops_and_truncation_finish_reasons(employee):
    """回归阻断5/6：
    1. 明确停用后，带旧快照+空操作或非法操作的回合绝不得重新归属并自动补存到已停用 Agent；
    2. 自动补存对 max_tokens、incomplete 以及无 tool_calls 但 finish_reason='tool_calls' 的行一律 fail-closed 拒绝；
    3. 真正带模型切换前缀切回后的正常 stop 成稿仍可正常自动补存。
    """
    from hermes_cli.lifecycle import invoke_hook
    from hermes_state import SessionDB

    db = SessionDB(employee / "state.db")
    auto_sid = "gm31-disable-and-truncation"
    try:
        delivery = _plugin_module("agent_delivery")
        db.create_session(auto_sid, source="web", model="gemini-4-hydrogen")
        model_switch_prefix = (
            "[System: The active model for this chat has changed to gemini-4-hydrogen via provider studio-model-test. "
            "From this point forward, use this runtime metadata when answering questions about what model/provider is active.]\n\n"
        )

        def _gm_msg(body: str, *, ops_raw: str, agent_snap: str = "gm3-1", prefix: str = "") -> str:
            return (
                prefix
                + "【本轮语言偏好】\n简体中文\n"
                + "【本轮创作能力】\n" + json.dumps({"agent": agent_snap, "skills": []}, ensure_ascii=False) + "\n"
                + "【本轮能力操作】\n" + ops_raw + "\n\n"
                + "【用户本轮消息】\n" + body
            )

        # 轮1：启用 GM3.1
        m1 = _gm_msg("准备开始大纲规划。", ops_raw=json.dumps([{"id": "gm3-1", "action": "enable"}]))
        db.append_message(auto_sid, role="user", content=m1, message_uid="u-g1")
        invoke_hook("pre_llm_call", session_id=auto_sid, turn_id="g1", user_message=m1,
                    conversation_history=db.get_messages(auto_sid, include_compacted=True, include_ancestors=True))

        # 轮2：明确停用 GM3.1
        m2 = _gm_msg("先停用助手。", ops_raw=json.dumps([{"id": "gm3-1", "action": "disable"}]))
        db.append_message(auto_sid, role="user", content=m2, message_uid="u-g2")
        invoke_hook("pre_llm_call", session_id=auto_sid, turn_id="g2", user_message=m2,
                    conversation_history=db.get_messages(auto_sid, include_compacted=True, include_ancestors=True))

        # 轮3：仍带旧快照 agent=gm3-1 + 空操作 []，以及轮3b 非法操作——绝不得被补存到 gm3-1
        m3 = _gm_msg("写出《夜巡档案》第1—2章章纲。", ops_raw="[]", agent_snap="gm3-1")
        db.append_message(auto_sid, role="user", content=m3, message_uid="u-g3")
        db.append_message(auto_sid, role="assistant", content=_multi_chapter_outline("《夜巡档案》第1—2章章纲", 1, 2),
                          finish_reason="stop", message_uid="a-g3")

        m3b = _gm_msg("写出《夜巡档案》第3—4章章纲。", ops_raw='[{"id":"gm3-1","action":"bogus"}]', agent_snap="gm3-1")
        db.append_message(auto_sid, role="user", content=m3b, message_uid="u-g3b")
        db.append_message(auto_sid, role="assistant", content=_multi_chapter_outline("《夜巡档案》第3—4章章纲", 3, 4),
                          finish_reason="stop", message_uid="a-g3b")

        # 轮3c：停用后同时启用两名不同的主 Agent，实时与回放必须整组拒绝，不得选中最后一名
        m3c = _gm_msg(
            "写出《夜巡档案》第11—12章章纲。",
            ops_raw=json.dumps([{"id": "coauthor-2-2", "action": "enable"}, {"id": "gm3-1", "action": "enable"}]),
            agent_snap="gm3-1",
        )
        db.append_message(auto_sid, role="user", content=m3c, message_uid="u-g3c")
        invoke_hook("pre_llm_call", session_id=auto_sid, turn_id="g3c", user_message=m3c,
                    conversation_history=db.get_messages(auto_sid, include_compacted=True, include_ancestors=True))
        db.append_message(auto_sid, role="assistant", content=_multi_chapter_outline("《夜巡档案》第11—12章章纲", 11, 12),
                          finish_reason="stop", message_uid="a-g3c")

        # 轮4：带模型切换前缀重新启用 GM3.1，先写入 3 种截断/工具态行（max_tokens、incomplete、无 tool_calls 的 tool_calls）
        m4 = _gm_msg("写出《夜巡档案》第61—62章章纲。", ops_raw=json.dumps([{"id": "gm3-1", "action": "enable"}]),
                     prefix=model_switch_prefix)
        db.append_message(auto_sid, role="user", content=m4, message_uid="u-g4")
        invoke_hook("pre_llm_call", session_id=auto_sid, turn_id="g4", user_message=m4,
                    conversation_history=db.get_messages(auto_sid, include_compacted=True, include_ancestors=True))

        for bad_fr, ch_s, ch_e in (("max_tokens", 5, 6), ("incomplete", 7, 8), ("tool_calls", 9, 10)):
            db.append_message(
                auto_sid, role="assistant",
                content=_multi_chapter_outline(f"《夜巡档案》第{ch_s}—{ch_e}章章纲", ch_s, ch_e),
                tool_calls=None, finish_reason=bad_fr, message_uid=f"a-bad-{bad_fr}",
            )

        # 写入真正正常结束（stop）的 61—62 章章纲
        db.append_message(
            auto_sid, role="assistant",
            content=_multi_chapter_outline("《夜巡档案》第61—62章章纲", 61, 62),
            finish_reason="stop", message_uid="a-g4-ok",
        )

        reconciled = delivery.reconcile_session_documents(auto_sid)
        doc_names = [doc["name"] for doc in reconciled.get("documents", [])]
        assert len(doc_names) == 1, doc_names
        assert "61" in doc_names[0] and "62" in doc_names[0], doc_names
    finally:
        db.close()
