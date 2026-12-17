"""小说 Agent V1.0 走真实注册与加载链路：规则和参考模块完整加载，宿主剧本工作流让路，
仍能用稿件卡交付章节、用设定库和提问卡协作；Vee 与其他 Agent 不受影响。"""

from contextlib import contextmanager
from copy import deepcopy
import importlib
import json
from pathlib import Path
import shutil

import pytest


SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"
SKILL = "jubao-agent-novel-1-0"
KEPT = {"drama_agent_document", "drama_story_bible", "clarify", "todo_list"}
CHAPTER = ("第一章 雨夜来信\n\n　　雨下了一整夜。许舟推开旧站的铁门，左肩的伤口又渗出血来。\n\n"
           "　　“别开灯。”黑暗里有人说。\n\n" + "　　站台尽头的钟停在十一点五十九分，玻璃上贴着一封没有寄件人的信。\n\n" * 12)


@contextmanager
def profile_scope(home):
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

    home = tmp_path / "studio-novel"
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    previous = is_multiplex_active()
    _reset_plugin_managers_for_tests()
    set_multiplex_active(True)
    try:
        shutil.copytree(SOURCE, home / "plugins" / "jubao-drama",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (home / "workspace").mkdir()
        (home / "attachments").mkdir()
        (home / "config.yaml").write_text(
            "plugins:\n  enabled: [jubao-drama]\nstudio_security:\n"
            "  restricted: true\n  require_agent_invocation: true\n", encoding="utf-8")
        with profile_scope(home):
            manager = get_plugin_manager()
            manager.discover_and_load()
            loaded = manager._plugins["jubao-drama"]
            assert loaded.error is None
            yield home, loaded.module
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(previous)


def user_prompt(agent, body):
    return ("【本轮语言偏好】\n简体中文\n【本轮创作能力】\n"
            + json.dumps({"agent": agent, "skills": []}, ensure_ascii=False)
            + "\n【本轮能力操作】\n" + json.dumps([{"id": agent, "action": "enable"}], ensure_ascii=False)
            + "\n\n【用户本轮消息】\n" + body)


def select(agent, session_id, body="写一本都市悬疑长篇，主角许舟，每集1000—1200字。"):
    from hermes_cli.lifecycle import invoke_hook
    text = user_prompt(agent, body)
    # 不提供 turn_id，避免触发与本回归无关的付费要求提取。
    invoke_hook("pre_llm_call", session_id=session_id, user_message=text)
    return text


def visible_tools(session_id):
    from hermes_cli.middleware import apply_llm_request_middleware
    names = (*KEPT, "delegate_task", "drama_requirements", "drama_material_import", "skill_view")
    request = {"messages": [{"role": "system", "content": "会话固定前缀"}, {"role": "user", "content": "继续"}],
               "tools": [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}} for name in names]}
    result = apply_llm_request_middleware(deepcopy(request), session_id=session_id)
    return {tool["function"]["name"] for tool in result.payload["tools"]}


def reply(session_id, api_request_id, content):
    """按宿主 turn_response_intake 的方式触发 post_api_request，模拟模型在回复里写出整章。"""
    from agent.transports.types import NormalizedResponse
    from hermes_cli.lifecycle import invoke_hook

    message = NormalizedResponse(content=content, tool_calls=None, finish_reason="tool_calls", provider_data=None)
    invoke_hook("post_api_request", session_id=session_id, turn_id=api_request_id.split(":")[0],
                api_request_id=api_request_id, assistant_message=message)


def test_novel_agent_loads_its_rules_keeps_needed_host_tools_and_leaves_vee_unchanged(runtime):
    from model_tools import handle_function_call

    home, module = runtime
    plugin = home / "plugins" / "jubao-drama"
    novel_prompt = select("novel-1-0", "novel-session")
    assert module.active_agent("novel-session") == "novel-1-0"
    loaded = json.loads(handle_function_call("skill_view", {"name": "jubao-drama:" + SKILL}, session_id="novel-session"))
    assert loaded.get("success"), loaded
    entry = (plugin / "skills" / SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert entry[entry.index("\n---\n", 4) + len("\n---\n"):].strip() in loaded["content"], "入口规则必须完整加载"
    for name in ("planning", "craft", "reader-and-titles", "review", "anti-ai", "import-polish-finish"):
        part = json.loads(handle_function_call(
            "skill_view", {"name": "jubao-drama:" + SKILL, "file_path": f"references/{name}.md"}, session_id="novel-session"))
        assert part.get("success"), (name, part)
        assert (plugin / "skills" / SKILL / "references" / f"{name}.md").read_text(encoding="utf-8").strip() in part["content"]

    capsule = importlib.import_module(module.__name__ + ".capsule").CreativeCapsule(None)
    assert capsule._context(novel_prompt, "novel-session", "", []) is None, "小说 Agent 不叠加剧本创作胶囊"
    tools = visible_tools("novel-session")
    assert KEPT <= tools, "小说 Agent 需要稿件卡、设定库、提问卡与任务清单"
    assert not tools & {"delegate_task", "drama_requirements"}
    assert {"drama_material_import", "skill_view"} <= tools

    select("vee-2-1", "vee-session", "原剧大纲如下：女主身患绝症。")
    assert not visible_tools("vee-session") & {"delegate_task", "clarify", "todo_list", "drama_agent_document"}, \
        "Vee 没有登记宿主工具，仍全部隐藏"
    agent1_prompt = select("gm3-1", "agent1-session")
    assert capsule._context(agent1_prompt, "agent1-session", "", [])["context"], "其他 Agent 仍收到创作胶囊"


def test_novel_chapter_saves_as_a_card_without_script_episode_checks(runtime):
    from model_tools import handle_function_call

    home, module = runtime
    select("novel-1-0", "novel-session")
    assert json.loads(handle_function_call("skill_view", {"name": "jubao-drama:" + SKILL}, session_id="novel-session")).get("success")
    reply("novel-session", "t1:api:1", CHAPTER)
    saved = json.loads(handle_function_call(
        "drama_agent_document", {"action": "save", "kind": "novel", "name": "《雾城来信》第1章 雨夜来信", "from_reply": True},
        session_id="novel-session", turn_id="t1", api_request_id="t1:api:1"))
    assert saved.get("ok") is not False, saved
    document = saved["document"]
    # 用户原话里的“每集1000—1200字”是剧本口径；小说章节不按分集合同核验，也不进入返修。
    assert "quality_check" not in document and document.get("status") == "draft", document
    read = json.loads(handle_function_call(
        "drama_agent_document", {"action": "read", "document_id": document["id"], "max_chars": 100000}, session_id="novel-session"))
    text = read.get("content") or read["document"]["content"]
    assert text.startswith("第一章 雨夜来信") and "\n\n　　“别开灯。”" in text

    # 下载的 Word 与稿件卡一致：章标题加粗顶格，正文每段保留两个全角空格。
    from zipfile import ZipFile
    from plugins.plugin_storage import plugin_db
    from contextlib import closing
    with closing(plugin_db("jubao-drama")) as conn:
        receipt = json.loads(conn.execute("SELECT receipt FROM agent_document_delivery WHERE document_id=?",
                                          (document["id"],)).fetchone()[0])
    documents = importlib.import_module(module.__name__ + ".documents")
    with ZipFile(receipt["path"]) as archive:
        paragraphs = documents._docx_paragraphs(archive)
        xml = archive.read("word/document.xml").decode()
    assert paragraphs[0] == "第一章 雨夜来信" and all(line.startswith("　　") for line in paragraphs[1:]), paragraphs[:3]
    first = xml[:xml.index("</w:p>")]
    assert "<w:b" in first and "w:val=\"center\"" not in first, "章标题加粗且顶格"

    control = importlib.import_module(module.__name__ + ".requirement_control")
    assert control.saved_quality({"id": "x", "kind": "script", "content": "第1集\n台词"}, "agent1-session") is not None, \
        "其他 Agent 的存稿核验不变"


SUMMARY = ("我建议把这本书定为现实都市背景下的地铁悬疑长篇。\n\n暂定书名\n\n1. **《末班车没有终点》**（推荐）\n"
           "2. **《零点之后的地铁》**\n3. **《第十三节车厢》**\n\n### 作品定位\n\n"
           + "- 篇幅：番茄长篇，计划约30万字，每章约2200—2800字；主角沈既明是夜班调度员，第一章从零点十三分的监控异常写起。\n" * 30
           + "\n请选择：\n\n1. 确认，生成设定和大纲（推荐）\n2. 我要修改设定\n")


def test_turn_end_never_turns_a_novel_agent_summary_into_a_manuscript(runtime):
    """测试版实测：建项汇总没调用保存，回合收尾补存按标题把汇总切成了一份名为“3. **《第十三节车厢》**”的小说稿。"""
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call

    home, module = runtime
    # 与宿主入站一致：本轮用户原话在会话历史的最后一条 user 行里，才建立本轮来源合同。
    text = user_prompt("novel-1-0", "我想写一本番茄长篇都市悬疑，其他你帮我定，确认后先给我设定和大纲。")
    invoke_hook("pre_llm_call", session_id="novel-session", turn_id="t1", user_message=text,
                conversation_history=[{"role": "user", "content": text}])
    assert json.loads(handle_function_call("skill_view", {"name": "jubao-drama:" + SKILL}, session_id="novel-session")).get("success")
    reply("novel-session", "t1:api:1", SUMMARY)
    from hermes_cli.plugins import get_pre_verify_continue_message
    assert get_pre_verify_continue_message(session_id="novel-session", coding=False, final_response=SUMMARY) is None
    listed = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id="novel-session"))
    assert listed.get("documents") == [], listed


def test_vee_turn_end_capture_and_markdown_novel_export_stay_as_before(runtime):
    """推广小说 Agent 不改变其他 Agent：正式版员工一直在用 Vee 收尾补存的稿件卡；其他 Agent 用 Markdown 写的小说照旧转换。"""
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call

    home, module = runtime
    text = user_prompt("vee-2-1", "写第1集剧本。")
    invoke_hook("pre_llm_call", session_id="vee-session", turn_id="t1", user_message=text,
                conversation_history=[{"role": "user", "content": text}])
    assert json.loads(handle_function_call("skill_view", {"name": "jubao-drama:jubao-agent-vee-2-1"}, session_id="vee-session")).get("success")
    script = "第1集\n\n1-1场  公主府寝室  夜  内\n人物：艾洛蒂、伊莎博\n" + "△艾洛蒂推开窗，冷风灌进寝室。\n艾洛蒂：你来晚了。\n伊莎博：门外有人。\n" * 20
    reply("vee-session", "t1:api:1", script)
    invoke_hook("pre_verify", session_id="vee-session", final_response=script)
    listed = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id="vee-session"))
    assert listed.get("documents"), "Vee 的收尾补存保持正式版现状"

    documents = importlib.import_module(module.__name__ + ".documents")
    from zipfile import ZipFile
    target = home / "workspace" / "markdown-novel.docx"
    documents.export_script("## 第一章 婚车停在校门口\n\n高考结束那天，**林晚**没有等到录取通知。\n", target, document_kind="novel")
    with ZipFile(target) as archive:
        paragraphs = documents._docx_paragraphs(archive)
    assert not any("##" in line or "**" in line for line in paragraphs), paragraphs


def test_novel_v12_saves_only_chapter_body_to_card_and_word(runtime):
    from contextlib import closing
    from zipfile import ZipFile

    from model_tools import handle_function_call
    from plugins.plugin_storage import plugin_db

    _, module = runtime
    session = "novel-v12-chapter"
    select("novel-1-2", session, "按刚刚定稿的细纲写第一章。")
    loaded = json.loads(handle_function_call("skill_view", {"name": "jubao-drama:jubao-agent-novel-1-2"}, session_id=session))
    assert loaded.get("success"), loaded
    chapter_name = "第一章 以下是她已完成的遗愿"
    story = ["雨水从门缝倒灌，许舟抱住快漂走的登记簿，摸到封皮下藏着的一角便笺。",
             "他把便笺揣进衣袋。来到岸边时，值班室墙上那只停了七年的钟还在响。",
             "她翻开账本，指着末尾一页。‘以下是我已完成的约定。’"]
    raw = ("第一章 样章已写完，下面是用于保存的全文。\n\n"
           "自查发现一处表述含混，下面交付修订版。\n\n"
           f"## {chapter_name}\n\n  {story[0]}\n\n{story[1]}\n\n  {story[2]}\n\n"
           "### 自查结果\n\n本章已按要求保留两个伏笔。\n\n"
           "```studio-suggestions\n[{\"label\":\"续写\",\"prompt\":\"继续\"}]\n```")
    reply(session, "chapter:api:1", raw)
    saved = json.loads(handle_function_call(
        "drama_agent_document", {"action": "save", "kind": "novel", "name": chapter_name, "from_reply": True},
        session_id=session, turn_id="chapter", api_request_id="chapter:api:1"))
    assert saved.get("ok") is True, saved
    document_id = saved["document"]["id"]
    read = json.loads(handle_function_call(
        "drama_agent_document", {"action": "read", "document_id": document_id, "max_chars": 100000}, session_id=session))
    assert read.get("content") or read["document"].get("content"), read
    expected = [chapter_name, *("　　" + line for line in story)]
    assert (read.get("content") or read["document"]["content"]) == "\n\n".join(expected)

    with closing(plugin_db("jubao-drama")) as conn:
        receipt = json.loads(conn.execute("SELECT receipt FROM agent_document_delivery WHERE document_id=?",
                                          (document_id,)).fetchone()[0])
    documents = importlib.import_module(module.__name__ + ".documents")
    with ZipFile(receipt["path"]) as archive:
        assert documents._docx_paragraphs(archive) == expected


def test_novel_v12_rejects_reply_without_named_chapter(runtime):
    from model_tools import handle_function_call

    session = "novel-v12-without-chapter"
    select("novel-1-2", session, "按刚刚定稿的细纲写第一章。")
    loaded = json.loads(handle_function_call("skill_view", {"name": "jubao-drama:jubao-agent-novel-1-2"}, session_id=session))
    assert loaded.get("success"), loaded
    note = ("## 自查说明\n\n已完成本轮安排，以下逐项说明场景顺序和交付字数。"
            "本轮只做文本检查及修订规划，后续根据同一份细纲重新输出并保存。")
    for index, extra in enumerate(({"from_reply": True}, {"content": note}), 1):
        request = f"chapter:api:{index}"
        reply(session, request, note)
        result = json.loads(handle_function_call(
            "drama_agent_document", {"action": "save", "kind": "novel", "name": "第一章 岸边的钟", **extra},
            session_id=session, turn_id="chapter", api_request_id=request))
        assert result.get("ok") is False and "章名" in result.get("error", ""), result
    listing = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id=session))
    assert listing.get("documents") == []


def test_novel_v12_checks_ai_episode_outline_before_save_and_rechecks_streamed_revision(runtime):
    from model_tools import handle_function_call

    session = "novel-v12-episode-outline"
    select("novel-1-2", session, "生成第3集细纲，约500汉字。")

    def document(action, *, request="", **fields):
        return json.loads(handle_function_call("drama_agent_document", {"action": action, **fields},
            session_id=session, turn_id="outline", api_request_id=request))

    def outline(han):
        # 集名不计数，正文里每个汉字独立计数，包含扩展区汉字。
        return "第3集 雨夜寻人\n\n" + "线" * (han - 1) + "𠀀。ABC123？"

    flag = {"kind": "outline", "episode_outline_length": True}
    for count, valid in [(449, False), (601, False), (450, True), (520, True), (600, True)]:
        result = document("check", content=outline(count), **flag)
        assert result["han_characters"] == count and result["ok"] is valid, result
        assert result["min_han_characters"] == 450 and result["max_han_characters"] == 600
        assert result["saved"] is False
        if not valid:
            assert result["blocked_reason"] == "episode_outline_length" and result["required_user_action"]
    # 同一轮连续 3 次字数不达标时给出防空转大幅调整提醒，一旦通过则重置计数。
    for expected_streak in (1, 2, 3):
        retry_res = document("check", content=outline(430), **flag)
        assert retry_res["ok"] is False and retry_res["blocked_reason"] == "episode_outline_length"
        if expected_streak >= 3:
            assert retry_res.get("consecutive_length_failures") == expected_streak
            assert "已连续3次未达标" in retry_res["required_user_action"]
    assert document("check", content=outline(520), **flag)["ok"] is True
    after_pass = document("check", content=outline(430), **flag)
    assert "consecutive_length_failures" not in after_pass
    # 不同 turn_id 独立计数、空 turn_id 不累计，避免跨轮误触发防空转提醒。
    for turn_name in ("turn-a", "turn-a", "turn-b", "turn-b", "", "", ""):
        isolated = json.loads(handle_function_call(
            "drama_agent_document", {"action": "check", "content": outline(430), **flag},
            session_id=session, turn_id=turn_name,
        ))
        assert isolated["ok"] is False and "consecutive_length_failures" not in isolated, isolated
    # 同轮展示了合格第3集后，空回复请求保存第4集不得把第3集当第4集入库。
    reply(session, "outline:api:mismatch1", outline(500))
    reply(session, "outline:api:mismatch2", "")
    wrong_ep = document("save", request="outline:api:mismatch2", from_reply=True, name="《雾城来信》第4集细纲 V1", **flag)
    assert wrong_ep.get("ok") is False, wrong_ep

    combined = document("check", content=outline(500) + "\n\n第4集 查账\n\n她找到了线索。", **flag)
    assert combined.get("blocked_reason") == "episode_outline_scope", combined
    mismatch = document("check", content=outline(500) + "\n\n第4章 查账\n\n她找到了线索。", **flag)
    assert mismatch.get("blocked_reason") == "episode_outline_scope", mismatch
    assert document("list")["documents"] == []

    name = "《雾城来信》第3集细纲 V1"
    # 通过预检的候选不能替代时序上实际展示给作者的内容。
    reply(session, "outline:api:1", outline(601))
    refused = document("save", request="outline:api:1", from_reply=True, name=name, **flag)
    assert refused.get("ok") is False and refused["han_characters"] == 601, refused
    assert document("list")["documents"] == []
    for request in ("outline:api:2", "outline:api:3"):
        reply(session, request, outline(500))
        saved = document("save", request=request, from_reply=True, name=name, **flag)
        assert saved.get("ok") is True and saved["han_characters"] == 500, saved
    assert len(document("list")["documents"]) == 1
    value = document("read", document_id=saved["document"]["id"])
    assert (value.get("content") or value["document"].get("content")) == outline(500)


def test_episode_outline_length_is_opt_in_and_only_allows_ai_outline_saves(runtime):
    from model_tools import handle_function_call

    session = "novel-v12-episode-manual"
    select("novel-1-2", session, "照录我手改的第2集细纲，不要扩充。")

    def call(fields, *, current=session, request=""):
        return json.loads(handle_function_call("drama_agent_document", fields,
            session_id=current, turn_id="manual", api_request_id=request))

    name = "《雾城来信》第2集细纲 V2"
    source = "第2集 旧车站\n\n" + "许舟等到雨停，在末班车门前捡起旧信。他认得信封上那道缺口，决定去找失踪的发车员。"
    flagged = {"kind": "outline", "episode_outline_length": True}
    refused = call({"action": "save", "name": name, "content": source, **flagged})
    assert refused.get("blocked_reason") == "episode_outline_scope", refused
    reply(session, "manual:api:1", source)
    unflagged = call({"action": "save", "kind": "outline", "name": name, "from_reply": True}, request="manual:api:1")
    assert unflagged.get("ok") is True and "han_characters" not in unflagged, unflagged
    wrong_kind = call({"action": "check", "content": source, **flagged, "kind": "novel"})
    assert wrong_kind.get("blocked_reason") == "episode_outline_scope", wrong_kind
    select("novel-1-0", "old-novel", "生成提纲。")
    wrong_agent = call({"action": "check", "content": source, **flagged}, current="old-novel")
    assert wrong_agent.get("blocked_reason") == "episode_outline_scope", wrong_agent


@pytest.mark.parametrize("preamble,title", [
    ("好的，只修订第2集细纲，第1集稿件和版本保持不动。以下是第2集修订版全文：", "**第2集 蓝封潮图**"),
    ("保存被拦，请等我在下面单独重发这一集稿件后保存：", "第2集 蓝封潮图"),
])
def test_novel_episode_outline_revision_saves_only_displayed_manuscript(runtime, preamble, title):
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call

    session = "novel-v12-episode-display"
    select("novel-1-2", session, "只修改第2集细纲，保留其他版本。")
    fields = {"kind": "outline", "episode_outline_length": True}
    checked = "第2集 蓝封潮图\n\n" + "旧" * 492
    check = json.loads(handle_function_call("drama_agent_document", {"action": "check", "content": checked, **fields},
                                           session_id=session, turn_id="revision"))
    assert check.get("ok") is True and check["han_characters"] == 492
    shown = "新" * 492
    request = "revision:api:2"
    # Codex Responses can emit each of these three user-visible portions separately.
    invoke_hook("post_api_request", session_id=session, turn_id="revision", api_request_id=request,
                assistant_message={"content": "", "codex_message_items": [
                    {"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": text}]}
                    for text in (preamble, title + "\n\n" + shown, "字数校验通过（492个汉字），现在保存修订版：")
                ]})
    saved = json.loads(handle_function_call("drama_agent_document", {"action": "save", "from_reply": True,
        "name": "《潮图》第2集细纲 V2", **fields}, session_id=session, turn_id="revision", api_request_id=request))
    assert saved.get("ok") is True and saved["han_characters"] == 492, saved
    read = json.loads(handle_function_call("drama_agent_document", {"action": "read", "document_id": saved["document"]["id"]},
                                           session_id=session))
    assert (read.get("content") or read["document"].get("content")) == "第2集 蓝封潮图\n\n" + shown


def test_novel_episode_outline_revision_never_saves_unshown_check_or_mixed_episodes(runtime):
    from model_tools import handle_function_call

    session = "novel-v12-episode-display-guard"
    select("novel-1-2", session, "生成第2集细纲。")
    fields = {"kind": "outline", "episode_outline_length": True}
    body = "第2集 蓝封潮图\n\n" + "礁" * 492
    check = json.loads(handle_function_call("drama_agent_document", {"action": "check", "content": body, **fields},
                                           session_id=session, turn_id="revision"))
    assert check.get("ok") is True
    for index, shown in enumerate(("字数校验通过，现在保存修订版。", body + "\n\n**第3集 留字泥牌**\n\n她找到了泥牌。",
                                   "第1章 夜渡\n\n她避开潮声。\n\n" + body), 2):
        request = f"revision:api:{index}"
        reply(session, request, shown)
        refused = json.loads(handle_function_call("drama_agent_document", {"action": "save", "from_reply": True,
            "name": "《潮图》第2集细纲 V2", **fields}, session_id=session, turn_id="revision", api_request_id=request))
        assert refused.get("ok") is False and refused.get("blocked_reason") == "episode_outline_scope", refused
    listing = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id=session))
    assert listing.get("documents") == []


def test_novel_v10_v11_v12_coexist_in_selectable_catalog_and_load_cleanly(runtime):
    from contextlib import closing
    import importlib.util
    from zipfile import ZipFile
    from hermes_cli.lifecycle import invoke_hook
    from model_tools import handle_function_call
    from plugins.plugin_storage import plugin_db

    home, module = runtime
    profiles = importlib.import_module(module.__name__ + ".agent_profiles")
    novel_ids = [k for k, v in profiles.CAPABILITIES.items() if k.startswith("novel-") and not v.get("hidden")]
    assert novel_ids == ["novel-1-0", "novel-1-1", "novel-1-2"]

    # 1. 验证员工文件分发清单：排除 V1.1 的 scripts/ 本地命令与测试夹具，保留运行规则、NOTICE.md 与 LICENSE。
    spec = importlib.util.spec_from_file_location(
        "studio_server_profiles", SOURCE.parents[1] / "apps" / "drama-studio" / "server" / "profiles.py"
    )
    server_profiles = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server_profiles)
    distributed = {str(p) for p in server_profiles._plugin_files()}
    assert "skills/jubao-agent-novel-1-1/SKILL.md" in distributed
    assert "skills/jubao-agent-novel-1-1/NOTICE.md" in distributed
    assert "skills/jubao-agent-novel-1-1/vendor/human-writing/LICENSE" in distributed
    assert not any("scripts" in Path(p).parts for p in distributed)

    # 既有工作区若曾残留已撤出的 scripts/tests 测试夹具，清理逻辑会将其移除，skill_view 无法再读取。
    stale_fixture = home / "plugins" / "jubao-drama" / "skills" / "jubao-agent-novel-1-1" / "scripts" / "tests" / "test_novel.py"
    assert stale_fixture.is_file()
    server_profiles._remove_retired(home / "plugins" / "jubao-drama")
    assert not stale_fixture.exists()
    assert not (home / "plugins" / "jubao-drama" / "skills" / "jubao-agent-novel-1-1" / "vendor" / "human-writing" / "scripts").exists()

    # 2. 验证 V1.1 完整员工闭环：规则无 novel.py 命令行依赖、工具表含只读委派、设定入库、章纲与正文保存生成 Word、进度恢复与盲测委派。
    session = "novel-v11-session"
    open_msg = user_prompt("novel-1-1", "开一本番茄都市异能长篇《夜巡档案》，主角沈砚，先定开书设定、首批章纲并写第1章。")
    invoke_hook("pre_llm_call", session_id=session, turn_id="v11-t1", user_message=open_msg,
                conversation_history=[{"role": "user", "content": open_msg}])
    assert module.active_agent(session) == "novel-1-1"
    v11_tools = visible_tools(session)
    assert {"drama_agent_document", "drama_story_bible", "clarify", "todo_list", "delegate_task", "skill_view"} <= v11_tools
    assert "drama_requirements" not in v11_tools

    for sub in (None, "SPEC.md", "references/opening.md", "references/opening-gate.md", "agents/writer.md", "references/writer-rules.md"):
        params = {"name": "jubao-drama:jubao-agent-novel-1-1", **({"file_path": sub} if sub else {})}
        doc = json.loads(handle_function_call("skill_view", params, session_id=session))
        assert doc.get("success") is True, (sub, doc)
        assert "novel.py" not in doc["content"], f"{sub} 不得残留本地 CLI 脚本命令"

    # 写入设定库（文风与章节末态用 record 直接入库）并保存开书设定与章纲
    bible_res = json.loads(handle_function_call(
        "drama_story_bible",
        {"action": "record", "changes": [
            {"op": "add", "category": "style", "name": "文风契约", "content": "冷峻快节奏都市悬疑，章首对话进冲突。"},
            {"op": "add", "category": "timeline", "name": "第1章末态", "content": "入职首夜零点十分，沈砚在旧档案室发现内部反扣门锁。"},
        ]},
        session_id=session,
    ))
    assert bible_res.get("ok") is True and len(bible_res.get("recorded", [])) == 2, bible_res

    outline_body = "《夜巡档案》第1—10章章纲\n\n第1章 零点报案：沈砚值夜接到空号来电，旧档案室门锁从内部反扣。"
    reply(session, "v11-t1:api:1", outline_body)
    saved_outline = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《夜巡档案》第1—10章章纲", "from_reply": True},
        session_id=session, turn_id="v11-t1", api_request_id="v11-t1:api:1",
    ))
    assert saved_outline.get("ok") is True, saved_outline

    # 保存第1章正文并验证导出干净的 Word 文件
    ch1_body = "第1章 零点报案\n\n　　“别挂电话，看你背后的排班表。”听筒里只有电流声。\n\n" + "　　沈砚按住腰间铜哨，退到走廊灯下核对编号。\n\n" * 10
    reply(session, "v11-t1:api:2", ch1_body)
    saved_ch1 = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "novel", "name": "第1章 零点报案", "from_reply": True},
        session_id=session, turn_id="v11-t1", api_request_id="v11-t1:api:2",
    ))
    assert saved_ch1.get("ok") is True, saved_ch1
    with closing(plugin_db("jubao-drama")) as conn:
        receipt = json.loads(conn.execute("SELECT receipt FROM agent_document_delivery WHERE document_id=?",
                                          (saved_ch1["document"]["id"],)).fetchone()[0])
    documents = importlib.import_module(module.__name__ + ".documents")
    with ZipFile(receipt["path"]) as archive:
        paras = documents._docx_paragraphs(archive)
    assert paras[0] == "第1章 零点报案" and len(paras) >= 11

    # 验证同轮先独立审稿、再分两批完成三次独立盲测冷读：各批回执独立不互盖，且盲测子代理物理隔离父会话与设定库读取。
    security = importlib.import_module(module.__name__ + ".security")
    child_ro = importlib.import_module(module.__name__ + ".child_readonly")
    delegated_payloads = []

    def fake_spawn(prepared):
        idx = len(delegated_payloads) + 1
        delegated_payloads.append(prepared)
        return json.dumps({"status": "completed", "batch": idx, "findings": [f"batch-{idx}"]})

    review_res = json.loads(security.tool_execution(
        "delegate_task",
        {"action": "spawn", "tasks": [{"goal": "按 reviewer 规则独立审稿第1章", "context": ch1_body}]},
        fake_spawn, session_id=session,
    ))
    cold_batch_1 = json.loads(security.tool_execution(
        "delegate_task",
        {"action": "spawn", "tasks": [
            {"goal": "盲测冷读书名", "context": "《夜巡档案》"},
            {"goal": "盲测冷读简介", "context": "见习调查员值夜接到死人报案。"},
        ]},
        fake_spawn, session_id=session,
    ))
    cold_batch_2 = json.loads(security.tool_execution(
        "delegate_task",
        {"action": "spawn", "tasks": [{"goal": "盲测冷读第1章正文", "context": ch1_body}]},
        fake_spawn, session_id=session,
    ))
    assert (review_res["batch"], cold_batch_1["batch"], cold_batch_2["batch"]) == (1, 2, 3)
    assert len(delegated_payloads) == 3
    review_ctx = delegated_payloads[0]["tasks"][0]["context"]
    cold_title_ctx = delegated_payloads[1]["tasks"][0]["context"]
    assert child_ro.BLIND_COLDREAD_MARKER not in review_ctx
    assert child_ro.BLIND_COLDREAD_MARKER in cold_title_ctx
    assert "《夜巡档案》" in cold_title_ctx and "第1章末态" not in cold_title_ctx and "1000—1200" not in cold_title_ctx

    # 工具列表投影验证：普通审稿子代理可只读设定库，盲测冷读子代理剥离设定库、稿件与父会话历史工具。
    sample_tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
                    for n in ("skill_view", "drama_story_bible", "drama_agent_document", "session_search")]
    proj_review = child_ro.project_tools({"messages": [{"role": "user", "content": review_ctx}], "tools": sample_tools})
    proj_cold = child_ro.project_tools({"messages": [{"role": "user", "content": cold_title_ctx}], "tools": sample_tools})
    assert {t["function"]["name"] for t in proj_review["tools"]} == {"skill_view", "drama_story_bible", "drama_agent_document", "session_search"}
    assert {t["function"]["name"] for t in proj_cold["tools"]} == {"skill_view"}

    # 恢复进度：设定库与稿件目录均可跨轮回读
    assert any(item["name"] == "第1章末态" for item in json.loads(handle_function_call("drama_story_bible", {"action": "list"}, session_id=session))["entries"])
    doc_list = json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id=session))["documents"]
    assert {d["name"] for d in doc_list} >= {"《夜巡档案》第1—10章章纲", "第1章 零点报案"}

    # 3. 验证展示与执行权限边界一致：V1.1 拒绝 drama_requirements，V1.2 拒绝隐藏的 drama_story_bible 与写入动作，Vee 拒绝手动 save 但保留 list。
    blocked_v11 = json.loads(security.tool_execution("drama_requirements", {"action": "list"}, lambda a: "{}", session_id=session))
    assert blocked_v11.get("blocked_reason") == "agent_tool_not_enabled", blocked_v11

    v12_session = "novel-v12-perm-session"
    select("novel-1-2", v12_session, "按细纲写正文。")
    assert visible_tools(v12_session) == {"drama_agent_document", "drama_material_import", "skill_view"}
    for forbidden in ("drama_story_bible", "clarify", "todo_list", "delegate_task", "drama_requirements"):
        blocked_v12 = json.loads(security.tool_execution(forbidden, {"action": "list"}, lambda a: "{}", session_id=v12_session))
        assert blocked_v12.get("blocked_reason") in {"agent_tool_not_enabled", "delegation_policy_blocked"}, (forbidden, blocked_v12)

    vee_perm_session = "vee-perm-session"
    select("vee-2-1", vee_perm_session, "写第1集剧本。")
    blocked_vee_save = json.loads(security.tool_execution("drama_agent_document", {"action": "save", "name": "x", "content": "y"}, lambda a: "{}", session_id=vee_perm_session))
    assert blocked_vee_save.get("blocked_reason") == "agent_tool_not_enabled", blocked_vee_save
    allowed_vee_list = json.loads(security.tool_execution("drama_agent_document", {"action": "list"}, lambda a: '{"ok": true}', session_id=vee_perm_session))
    assert allowed_vee_list.get("ok") is True


def _docx_paragraphs(home: Path, doc_id: str, saved_payload: dict | None = None) -> list[str]:
    """按回执路径或精确文档 ID 定位真实生成的 Word .docx（绝不兜底取任意最后一个文件），返回逐段文本列表。"""
    import xml.etree.ElementTree as ET
    from zipfile import ZipFile

    target_path = None
    receipt = (saved_payload or {}).get("receipt") if isinstance(saved_payload, dict) else None
    if isinstance(receipt, dict):
        for key in ("path", "file_path", "export_path"):
            raw = receipt.get(key)
            if isinstance(raw, str) and raw.strip() and Path(raw).is_file():
                target_path = Path(raw)
                break
        if target_path is None and isinstance(receipt.get("artifact_id"), str) and receipt["artifact_id"]:
            art_hits = sorted(home.rglob(f"*{receipt['artifact_id'][:8]}*.docx"))
            if art_hits:
                target_path = art_hits[-1]
    if target_path is None:
        id_hits = sorted(home.rglob(f"*{doc_id[:8]}*.docx"))
        assert id_hits, f"未按 doc_id={doc_id} 找到对应的 Word 导出文件"
        target_path = id_hits[-1]

    with ZipFile(target_path) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    paras = []
    for p in root.iter():
        if p.tag.endswith("}p"):
            text = "".join(n.text or "" for n in p.iter() if n.tag.endswith("}t"))
            if text.strip():
                paras.append(text.strip())
    return paras


def _docx_plain_text(home: Path, session_id: str, doc_id: str, saved_payload: dict | None = None) -> str:
    return "\n".join(_docx_paragraphs(home, doc_id, saved_payload=saved_payload))


def _novel_v12_helpers():
    from hermes_cli.lifecycle import invoke_hook

    def begin_turn(session_id: str, turn_id: str, user_text: str, *, agent: str = "novel-1-2", enable: bool = False, history=None):
        ops = [{"id": agent, "action": "enable"}] if enable else []
        envelope = (
            "【本轮语言偏好】\n默认使用简体中文。\n"
            "【本轮创作能力】\n" + json.dumps({"agent": agent, "skills": []}, ensure_ascii=False) + "\n"
            "【本轮能力操作】\n" + json.dumps(ops, ensure_ascii=False) + "\n\n"
            f"【用户本轮消息】\n{user_text}"
        )
        conv = [{"role": "user", "content": envelope}] if history is None else history
        invoke_hook("pre_llm_call", user_message=envelope, conversation_history=conv,
                    session_id=session_id, turn_id=turn_id)
        return envelope

    def api_hop(session_id: str, turn_id: str, req_id: str, text: str, *, finish_reason: str = "stop"):
        invoke_hook("pre_api_request", session_id=session_id, api_request_id=req_id, turn_id=turn_id)
        invoke_hook("post_api_request", session_id=session_id, api_request_id=req_id, turn_id=turn_id,
                    finish_reason=finish_reason, assistant_message={"content": text})

    return begin_turn, api_hop


def _doc_list(session_id: str) -> list[dict]:
    from model_tools import handle_function_call
    return json.loads(handle_function_call("drama_agent_document", {"action": "list"}, session_id=session_id)).get("documents") or []


def _doc_read(session_id: str, doc_id: str) -> str:
    from model_tools import handle_function_call
    data = json.loads(handle_function_call("drama_agent_document", {"action": "read", "document_id": doc_id}, session_id=session_id))
    return (data.get("document") or {}).get("content") or ""


def test_novel_v12_denial_and_authorization_block_all_write_paths(runtime):
    """阻断1+2：整句否定/撤回先于“分别/特别”放行；拒存、只读、仅纠正与不可信来源在提醒与全部保存路径统一拦截，0 稿件 0 Word。"""
    from hermes_cli.plugins import get_pre_verify_continue_message
    from model_tools import handle_function_call

    home, module = runtime
    delivery_auth = importlib.import_module(module.__name__ + ".delivery_authorization")
    begin_turn, api_hop = _novel_v12_helpers()

    # 1) 阻断1：解析层成对验证（含顿号枚举、空格与引号撤回）
    for denied in (
        "这个别保存", "这部分别保存", "这部分别把旧稿保存",
        "不要分别保存", "取消分别保存", "撤回刚才分别保存的要求",
        "不要把第1、2集分别保存", "不要将第1、2集分别导出",
        "不要 分别保存", '撤回刚才“分别保存”的要求',
        "先别保存", "别保存这版", "请别导出 Word", "不要保存，先给我看",
    ):
        parsed = delivery_auth.parse_save_directive(denied)
        assert parsed["auto_allowed"] is False and parsed["explicit_save"] is False, (denied, parsed)
    for allowed in (
        "请写出第1集和第2集细纲，分别保存导出 Word。",
        "特别保存一下这版大纲",
        "分别把第1集和第2集保存成 Word",
        "核对字数后分别导出 Word。",
    ):
        assert delivery_auth.parse_save_directive(allowed)["auto_allowed"] is True, allowed

    # 2) 阻断1+2：拒存、只读、仅纠正均不催存，且同跳、空跳、过渡语跳、单集/大纲/document/省略 kind/content 及错轮调用全部拒绝
    session = "novel-v12-auth-guard"
    ep1 = "第1集 灵堂退婚\n\n" + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 18
    outline = "# 《寒城旧钥》改编大纲 V1\n\n## 一、一句话梗概\n" + "林晚持旧铜钥匙追查冷库旧案并联合沈砚反杀周氏地产。" * 10
    bio = "# 《雾城》人物小传\n\n## 林晚\n" + "林晚出身建材世家，性格沉稳果决，因父亲离世与三年前城南冷库火灾真相卷入商战博弈。" * 6
    ep_flag = {"kind": "outline", "episode_outline_length": True}

    blocked_cases = [
        ("t-part-deny", "写第1集细纲，这部分别保存。", ep1, True),
        ("t-enum-deny", "写第1、2集细纲，不要把第1、2集分别保存。", ep1, True),
        ("t-space-deny", "写第1集细纲，不要 分别保存。", ep1, True),
        ("t-quote-revoke", '写第1集细纲，撤回刚才“分别保存”的要求。', ep1, True),
        ("t-early-deny", "写第1集细纲，先别保存。", ep1, True),
        ("t-readonly", "只读，不要保存，给我展示第1集细纲。", ep1, True),
        ("t-outline-deny", "请写出改编大纲，不要保存。", outline, False),
        ("t-doc-deny", "请写出《雾城》人物小传，不要保存。", bio, False),
        ("t-correction", "请记录这次纠正，本轮不要改稿。第1集细纲的主角叫林晚。", ep1, True),
    ]
    for idx, (tid, req, text, is_ep) in enumerate(blocked_cases):
        begin_turn(session, tid, req, enable=(idx == 0))
        api_hop(session, tid, f"{tid}:text", text)
        assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=text) is None, req

        # 过渡语跳、空跳、同跳（含 episode_outline_length、outline、document、省略 kind 默认 document 与直接 content）全部拒绝写入
        for hop_i, (hop_text, payload) in enumerate((
            ("好的，现在为您保存。", {"action": "save", "name": "《寒城旧钥》第1集细纲 V1" if is_ep else "《雾城》人物小传", "from_reply": True, **(ep_flag if is_ep else {"kind": "document"})}),
            ("", {"action": "save", "name": "《寒城旧钥》第1集细纲 V1" if is_ep else "《雾城》人物小传", "from_reply": True, **(ep_flag if is_ep else {})}),
            (text, {"action": "save", "kind": "document", "name": "《雾城》人物小传", "content": text}),
            (text, {"action": "save", "name": "《雾城》人物小传", "content": text}),
        ), start=1):
            api_hop(session, tid, f"{tid}:save:{hop_i}", hop_text, finish_reason="tool_calls")
            res = json.loads(handle_function_call(
                "drama_agent_document", payload,
                session_id=session, turn_id=tid, api_request_id=f"{tid}:save:{hop_i}",
            ))
            assert res.get("ok") is False, (req, hop_i, res)

    # 明确拒存轮保留相同 api_request_id 但传入不符 turn_id：绝不能借请求 ID 相等绕过授权
    api_hop(session, "t-doc-deny", "t-doc-deny:mismatched", bio, finish_reason="tool_calls")
    for payload in (
        {"action": "save", "kind": "document", "name": "《雾城》人物小传", "from_reply": True},
        {"action": "save", "kind": "outline", "name": "《雾城》人物小传", "content": bio},
    ):
        res_bad_turn = json.loads(handle_function_call(
            "drama_agent_document", payload,
            session_id=session, turn_id="forged-wrong-turn", api_request_id="t-doc-deny:mismatched",
        ))
        assert res_bad_turn.get("ok") is False, res_bad_turn
    assert _doc_list(session) == []
    assert list(home.rglob("*.docx")) == []

    # 3) 来源不可信（原生 user 行标为 _compressed_summary -> untrusted_source）：关闭续跳与跨跳承接
    untrusted_env = begin_turn(
        session, "t-untrusted", "请写出第1集单集细纲并保存。",
        history=[{"role": "user", "content": "压缩摘要", "_compressed_summary": True}],
    )
    assert untrusted_env
    api_hop(session, "t-untrusted", "t-untrusted:text", ep1)
    assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=ep1) is None
    api_hop(session, "t-untrusted", "t-untrusted:save", "", finish_reason="tool_calls")
    res_ut = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "name": "《寒城旧钥》第1集细纲 V1", "from_reply": True, **ep_flag},
        session_id=session, turn_id="t-untrusted", api_request_id="t-untrusted:save",
    ))
    assert res_ut.get("ok") is False and _doc_list(session) == []


def test_novel_v12_scope_intent_and_no_downgrade_guards(runtime):
    """阻断3+4+建议3：限定 V1.2、排除问答/选方向/收尾说明；严禁单集降级普通大纲或截大纲尾部；逐章摘要支持同行并拒缺章。"""
    from hermes_cli.plugins import get_pre_verify_continue_message
    from model_tools import handle_function_call

    home, _module = runtime
    begin_turn, api_hop = _novel_v12_helpers()

    # 1) 阻断3：V1.1 比较问句不受 V1.2 续跳影响
    s_v11 = "novel-v11-no-nudge"
    begin_turn(s_v11, "t-v11", "请比较第1版和第2版大纲哪个节奏更紧凑？", agent="novel-1-1", enable=True)
    cmp_text = "## 两版大纲节奏对比\n\n" + "第一版开篇冲突集中，第二版悬念铺陈更长，建议结合读者留存取舍。" * 8
    api_hop(s_v11, "t-v11", "t-v11:1", cmp_text)
    assert get_pre_verify_continue_message(session_id=s_v11, coding=False, final_response=cmp_text) is None

    # 2) 阻断3：V1.2 问答（含“改编大纲保存后能下载吗？”）、先空调保存失败后的方向菜单、技能自带“结合全书逐章摘要提出改编方向”配粗体 **方向一**、已保存后二级标题收尾说明均不催存
    session = "novel-v12-intent-guards"
    for q_tid, q_prompt in (
        ("t-q", "请问如何保存改编大纲？"),
        ("t-q-dl", "改编大纲保存后能下载吗？"),
    ):
        begin_turn(session, q_tid, q_prompt, enable=(q_tid == "t-q"))
        q_reply = "## 保存流程说明\n\n" + "先在回复中完整写出大纲内容，随后系统会通过稿件工具保存到右侧稿件栏并生成可下载文件。" * 8
        api_hop(session, q_tid, f"{q_tid}:1", q_reply)
        assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=q_reply) is None, q_prompt

    begin_turn(session, "t-dir-after-block", "请查看番茄小说公开书目，结合全书逐章摘要提出改编方向。")
    api_hop(session, "t-dir-after-block", "t-dir:early", "", finish_reason="tool_calls")
    blocked_early = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》改编方向", "from_reply": True},
        session_id=session, turn_id="t-dir-after-block", api_request_id="t-dir:early",
    ))
    assert blocked_early["ok"] is False
    bold_dirs = (
        "### 改编方向建议\n\n"
        "**方向一**：强悬疑商战复仇线。" + "聚焦旧账本与冷库火灾追凶。" * 8 + "\n\n"
        "**方向二**：双强破镜重圆线。" + "突出沈砚与林晚的信息差博弈。" * 8
    )
    api_hop(session, "t-dir-after-block", "t-dir:text", bold_dirs)
    assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=bold_dirs) is None

    # 3) 阻断4：单集细纲混写两集 / 带冒号或 252 字短稿，绝不降级成普通 kind="outline" 催存或写入；
    #    “请生成《雾城》第1集单集细纲，写完后请按原文保存”绝不误认作者手改；确认语后逗号、顿号枚举与续章卡片全部精确识别
    ep1 = "第1集 灵堂退婚\n\n" + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 18
    ep2 = "第2集 账本缺页\n\n" + "林晚连夜核查厂内旧账发现出库单被裁并追出堂兄与赵明德线索。" * 18
    begin_turn(session, "t-mixed", "请写出第1集和第2集的单集细纲，每集约500字并分别保存。")
    mixed = ep1 + "\n\n" + ep2
    api_hop(session, "t-mixed", "t-mixed:1", mixed)
    nudge_mixed = get_pre_verify_continue_message(session_id=session, coding=False, final_response=mixed)
    assert nudge_mixed and "episode_outline_length=true" in nudge_mixed and "混写" in nudge_mixed, nudge_mixed
    # 即使模型忽略纠错强行改调普通 outline 试图绕过单集校验，写入端也必须拦截！
    api_hop(session, "t-mixed", "t-mixed:bypass", "", finish_reason="tool_calls")
    bypass_mixed = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》第1-2集细纲", "from_reply": True},
        session_id=session, turn_id="t-mixed", api_request_id="t-mixed:bypass",
    ))
    assert bypass_mixed.get("ok") is False and bypass_mixed.get("block_detail") == "episode_outline_downgrade", bypass_mixed

    begin_turn(session, "t-ai-orig", "请生成《雾城》第1集单集细纲，写完后请按原文保存。")
    short_ep1 = "第1集 灵堂退婚\n\n" + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 8
    api_hop(session, "t-ai-orig", "t-ai-orig:1", short_ep1)
    nudge_ai_orig = get_pre_verify_continue_message(session_id=session, coding=False, final_response=short_ep1)
    assert nudge_ai_orig and "episode_outline_length=true" in nudge_ai_orig and "450–600" in nudge_ai_orig, nudge_ai_orig

    # 首行带冒号且不足 450 汉字的细纲，同样绝不降级成普通 kind="outline"
    begin_turn(session, "t-colon-short", "请写出第1集单集细纲并保存。")
    colon_short = "第1集：灵堂退婚\n\n" + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 8
    api_hop(session, "t-colon-short", "t-colon-short:1", colon_short)
    nudge_colon = get_pre_verify_continue_message(session_id=session, coding=False, final_response=colon_short)
    assert nudge_colon and "episode_outline_length=true" in nudge_colon, nudge_colon

    # 同一句确认语加逗号后要求第2集细纲，合规第2集必须获得单集保存提示
    begin_turn(session, "t-confirm-comma", "我确认改编大纲定稿，请只写第2集细纲并保存。")
    api_hop(session, "t-confirm-comma", "t-confirm-comma:1", ep2)
    nudge_cc = get_pre_verify_continue_message(session_id=session, coding=False, final_response=ep2)
    assert nudge_cc and "第2集 账本缺页" in nudge_cc and "episode_outline_length=true" in nudge_cc, nudge_cc

    # 顿号枚举“请只写第2、3集细纲，分别保存。”：展示第1集必须识别为错集拒存
    begin_turn(session, "t-enum-23", "请只写第2、3集细纲，分别保存。")
    api_hop(session, "t-enum-23", "t-enum-23:1", ep1)
    nudge_enum = get_pre_verify_continue_message(session_id=session, coding=False, final_response=ep1)
    assert nudge_enum and "第2集" in nudge_enum and "请勿保存错集" in nudge_enum, nudge_enum
    api_hop(session, "t-enum-23", "t-enum-23:save", "", finish_reason="tool_calls")
    bad_enum_save = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》第1集细纲 V1", "episode_outline_length": True, "from_reply": True},
        session_id=session, turn_id="t-enum-23", api_request_id="t-enum-23:save",
    ))
    assert bad_enum_save.get("ok") is False and bad_enum_save.get("block_detail") == "target_mismatch", bad_enum_save

    # 技能第79行“继续写下一章”卡片：条件分支不得误判为单集细纲，回复完整第二章应提示按 kind="novel" 保存
    begin_turn(session, "t-next-ch", "请读回下一章对应的已定细纲，衔接上一章继续写；若该集细纲仍待审，请先展示该集细纲供我确认。")
    ch2 = "第二章 雨夜来信\n\n" + "　　暴雨砸在旧建材厂的铁皮屋顶上，林晚拆开匿名挂号信，发现里面夹着三年前冷库质检单的复印件。\n\n" * 6
    api_hop(session, "t-next-ch", "t-next-ch:1", ch2)
    nudge_ch2 = get_pre_verify_continue_message(session_id=session, coding=False, final_response=ch2)
    assert nudge_ch2 and 'kind="novel"' in nudge_ch2 and "episode_outline_length=true" not in nudge_ch2, nudge_ch2

    # 作者手改稿照存例外：省略 episode_outline_length 校验，按 kind="outline" 照存
    begin_turn(session, "t-hand-edit", "我亲手改好了第1集细纲，请直接按我改的原文保存成大纲。")
    hand_edited = "第1集 灵堂退婚（作者手改版）\n\n" + "作者手改短稿：林晚拒签补偿协议并当场亮出旧铜钥匙逼退周明远，定下反杀基调。" * 6
    api_hop(session, "t-hand-edit", "t-hand-edit:1", hand_edited)
    nudge_hand = get_pre_verify_continue_message(session_id=session, coding=False, final_response=hand_edited)
    assert nudge_hand and 'kind="outline"' in nudge_hand and "episode_outline_length=true" not in nudge_hand, nudge_hand

    begin_turn(session, "t-ep2-only", "请只写第2集单集细纲并保存。")
    api_hop(session, "t-ep2-only", "t-ep2-only:1", ep1)
    nudge_wrong = get_pre_verify_continue_message(session_id=session, coding=False, final_response=ep1)
    assert nudge_wrong and "第2集" in nudge_wrong and "请勿保存错集" in nudge_wrong, nudge_wrong

    # 4) 阻断4：全书改编大纲末段带“第1集 灵堂退婚”与“第一章”时，绝不截尾成单集或小说正文，整篇保存并比对 Word 全文
    begin_turn(session, "t-full-outline", "请直接写出《寒城旧钥》全书改编大纲 V1 并保存导出 Word。")
    full_outline = (
        "# 《寒城旧钥》改编大纲 V1\n\n"
        "## 一、一句话梗概\n"
        "开篇梗概绝不可丢失：林晚凭借旧铜钥匙追查城南冷库火灾真相并反杀周氏地产。\n\n"
        "## 二、核心阶段（参考原书第一章设定）\n"
        + "林晚与沈砚在账本与冷库取证中建立互信，逐步揭开鼎盛基金利益链条。" * 6 + "\n\n"
        "第1集 灵堂退婚\n\n"
        + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 18
    )
    api_hop(session, "t-full-outline", "t-full-outline:1", full_outline)
    nudge_full = get_pre_verify_continue_message(session_id=session, coding=False, final_response=full_outline)
    assert nudge_full and 'kind="outline"' in nudge_full and "episode_outline_length=true" not in nudge_full and 'kind="novel"' not in nudge_full, nudge_full
    api_hop(session, "t-full-outline", "t-full-outline:2", "", finish_reason="tool_calls")
    saved_full = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》改编大纲 V1", "from_reply": True},
        session_id=session, turn_id="t-full-outline", api_request_id="t-full-outline:2",
    ))
    assert saved_full.get("ok") is True and saved_full.get("document", {}).get("id"), saved_full
    doc_id_full = saved_full["document"]["id"]
    assert "开篇梗概绝不可丢失" in _doc_read(session, doc_id_full)
    assert "开篇梗概绝不可丢失" in _docx_plain_text(home, session, doc_id_full)

    # 已保存后带二级标题的收尾说明不再触发催存
    closing_h2 = "## 本轮交付说明\n\n《寒城旧钥》改编大纲 V1 已保存并导出 Word（.docx），请在右侧稿件卡下载并确认是否定稿。" + "如需调整请直接告知。" * 8
    api_hop(session, "t-full-outline", "t-full-outline:3", closing_h2)
    assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=closing_h2) is None

    # 5) 建议3：逐章摘要缺章不仅提醒指出缺章，即使工具稿名未标范围（《雾城》逐章摘要）写入端也必须拒存；完整 5 章同行摘要正常落库
    begin_turn(session, "t-sum", "请完整读取原书，交付第1至第5章逐章摘要并保存导出 Word。")
    missing_ch3 = (
        "本批范围：全书第1章至第5章。\n\n"
        "- 第1章 灵堂退婚：林振国去世，周明远带律师陈默在灵堂撕毁婚约，林晚拒签协议并拿出编号CN-07的旧铜钥匙追查冷库火灾。\n"
        "- 第2章 账本缺页：林晚查账本发现关键出库单被裁掉，老会计许伯承认曾借钥匙给林建华，夹层找到给赵明德的挂号信回执。\n"
        "- 第4章 沈砚摊牌：沈砚承认受鼎盛基金委托评估地块，主动亮出妹妹病历并与林晚结盟追查当年签字放行劣质钢筋的责任人。\n"
        "- 第5章 股东会反杀：签约仪式上林晚与沈砚公证播放冒签鉴定并冻结周氏抵押权益，鼎盛基金掌权人顾承泽冷眼现身接管牌局。"
    )
    api_hop(session, "t-sum", "t-sum:1", missing_ch3)
    nudge_inc = get_pre_verify_continue_message(session_id=session, coding=False, final_response=missing_ch3)
    assert nudge_inc and "缺少" in nudge_inc and "第3章" in nudge_inc, nudge_inc
    api_hop(session, "t-sum", "t-sum:1-save", "", finish_reason="tool_calls")
    refused_missing = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "analysis", "name": "《雾城》逐章摘要", "from_reply": True},
        session_id=session, turn_id="t-sum", api_request_id="t-sum:1-save",
    ))
    assert refused_missing.get("ok") is False and refused_missing.get("block_detail") == "incomplete_chapter_range", refused_missing

    inline_5ch = (
        "本批范围：全书第1章至第5章（共5章）。\n\n"
        "- 第1章 灵堂退婚：林振国去世，周明远带律师陈默在灵堂撕毁婚约，林晚拒签协议并拿出编号CN-07的旧铜钥匙追查冷库火灾。\n"
        "- 第2章 账本缺页：林晚查账本发现关键出库单被裁掉，老会计许伯承认曾借钥匙给林建华，夹层找到给赵明德的挂号信回执。\n"
        "- 第3章 冷库旧照：林晚赴城南冷库取证遇建筑顾问沈砚，铁门被反锁恐吓时沈砚翻墙解围，隐瞒妹妹在火灾中重伤失语往事。\n"
        "- 第4章 沈砚摊牌：沈砚承认受鼎盛基金委托评估地块，主动亮出妹妹病历并与林晚结盟追查当年签字放行劣质钢筋的责任人。\n"
        "- 第5章 股东会反杀：签约仪式上林晚与沈砚公证播放冒签鉴定并冻结周氏抵押权益，鼎盛基金掌权人顾承泽冷眼现身接管牌局。"
    )
    api_hop(session, "t-sum", "t-sum:2", inline_5ch)
    nudge_sum_ok = get_pre_verify_continue_message(session_id=session, coding=False, final_response=inline_5ch)
    assert nudge_sum_ok and 'kind="analysis"' in nudge_sum_ok and 'kind="novel"' not in nudge_sum_ok, nudge_sum_ok
    api_hop(session, "t-sum", "t-sum:3", "", finish_reason="tool_calls")
    saved_sum = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "analysis", "name": "《旧钥寒城》第1至5章逐章摘要", "from_reply": True},
        session_id=session, turn_id="t-sum", api_request_id="t-sum:3",
    ))
    assert saved_sum.get("ok") is True and saved_sum.get("document", {}).get("id"), saved_sum
    assert "股东会反杀" in _doc_read(session, saved_sum["document"]["id"])


def test_novel_v12_version_binding_book_match_and_strict_transition_notes(runtime):
    """阻断5：新展示乙稿绝不被旧核验甲稿覆盖；甲书正文不能存成乙书；有剧情实义的短句绝不误判为保存过渡语。"""
    from hermes_cli.plugins import get_pre_verify_continue_message
    from model_tools import handle_function_call

    home, _module = runtime
    begin_turn, api_hop = _novel_v12_helpers()
    session = "novel-v12-version-guard"

    # 1) 阻断5：同轮仅新增分段的新版展示稿也必须取代旧核验稿，数据库与 Word 逐段核对均为三段新版
    begin_turn(session, "t-para-ver", "请写出《寒城旧钥》改编大纲 V1 并保存导出 Word。", enable=True)
    body_line1 = "林晚持编号零七旧铜钥匙在灵堂拒签转让协议并公开质问三年前城南冷库失火真相。" * 2
    body_line2 = "老会计许伯承认曾将备份钥匙借给堂兄林建华，夹层挂号信回执直指工程师赵明德。" * 2
    body_line3 = "沈砚亮出妹妹失语病历与林晚结盟，在签约仪式上公证播放冒签鉴定反杀周氏地产。" * 2
    draft_single_para = f"# 《寒城旧钥》改编大纲 V1\n\n{body_line1}{body_line2}{body_line3}"
    draft_three_paras = f"# 《寒城旧钥》改编大纲 V1\n\n{body_line1}\n\n{body_line2}\n\n{body_line3}"
    api_hop(session, "t-para-ver", "t-para-ver:1", draft_single_para)
    chk = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "check", "kind": "outline", "name": "《寒城旧钥》改编大纲 V1", "from_reply": True},
        session_id=session, turn_id="t-para-ver", api_request_id="t-para-ver:1",
    ))
    assert chk.get("ok") is not False

    api_hop(session, "t-para-ver", "t-para-ver:2", draft_three_paras)
    assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=draft_three_paras) is not None
    api_hop(session, "t-para-ver", "t-para-ver:3", "好的，现在为您保存改编大纲 V1。", finish_reason="tool_calls")
    saved_b = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》改编大纲 V1", "from_reply": True},
        session_id=session, turn_id="t-para-ver", api_request_id="t-para-ver:3",
    ))
    assert saved_b.get("ok") is True and saved_b.get("document", {}).get("id"), saved_b
    doc_id = saved_b["document"]["id"]
    db_text = _doc_read(session, doc_id)
    assert db_text == draft_three_paras
    docx_paras = _docx_paragraphs(home, doc_id, saved_payload=saved_b)
    assert len(docx_paras) == 4 and docx_paras[1] == body_line1 and docx_paras[2] == body_line2 and docx_paras[3] == body_line3, docx_paras

    # 1b) 阻断5：用户明确指定《雾城》第1集，正文首句提及《雪山》属于剧情引用：存成《雾城》必须成功，改存《雪山》必须拒绝
    begin_turn(session, "t-wuc-ep1", "请写出《雾城》第1集单集细纲并保存导出 Word。")
    ep1_mentions_book = (
        "第1集 灵堂退婚\n\n"
        "林晚合上《雪山》，转身迎向闯入灵堂的周明远与律师陈默。"
        + "她当众拒签亏损补偿协议并亮出编号零七旧铜钥匙追问三年前冷库失火真相。" * 15
    )
    api_hop(session, "t-wuc-ep1", "t-wuc-ep1:1", ep1_mentions_book)
    api_hop(session, "t-wuc-ep1", "t-wuc-ep1:wrong", "好的，现在为您保存第1集细纲。", finish_reason="tool_calls")
    wrong_book_ep = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《雪山》第1集细纲 V1", "episode_outline_length": True, "from_reply": True},
        session_id=session, turn_id="t-wuc-ep1", api_request_id="t-wuc-ep1:wrong",
    ))
    assert wrong_book_ep.get("ok") is False and wrong_book_ep.get("block_detail") == "target_mismatch", wrong_book_ep

    api_hop(session, "t-wuc-ep1", "t-wuc-ep1:ok", "好的，现在为您保存第1集细纲。", finish_reason="tool_calls")
    right_book_ep = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《雾城》第1集细纲 V1", "episode_outline_length": True, "from_reply": True},
        session_id=session, turn_id="t-wuc-ep1", api_request_id="t-wuc-ep1:ok",
    ))
    assert right_book_ep.get("ok") is True and right_book_ep.get("document", {}).get("id"), right_book_ep
    assert "林晚合上《雪山》" in _doc_read(session, right_book_ep["document"]["id"])

    # 1c) 阻断8：纯保存过渡语配合直接传完整 content 入库时，同样自动设置 preserve_prior_verify_content 元数据标记
    from agent.message_metadata import consume_verify_followup_preserved
    begin_turn(session, "t-content-tr", "请写出《寒城旧钥》改编大纲 V2 并保存。")
    outline_v2 = "# 《寒城旧钥》改编大纲 V2\n\n" + "第二版大纲聚焦冷库火灾背后鼎盛基金的多层股权穿透与反杀布局。" * 8
    api_hop(session, "t-content-tr", "t-content-tr:1", outline_v2)
    api_hop(session, "t-content-tr", "t-content-tr:2", "好的，现在为您保存改编大纲 V2。", finish_reason="tool_calls")
    saved_c = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《寒城旧钥》改编大纲 V2", "content": outline_v2},
        session_id=session, turn_id="t-content-tr", api_request_id="t-content-tr:2",
    ))
    assert saved_c.get("ok") is True and saved_c.get("document", {}).get("id"), saved_c
    assert consume_verify_followup_preserved(session, "t-content-tr:2") is True

    # 2) 展示《雾城》后，用“好的，现在改为保存《雪山》改编大纲。”或有剧情实义短句调 save 必须全部拒绝
    begin_turn(session, "t-book", "请写出《雾城》改编大纲并保存。")
    wuc_outline = "# 《雾城》改编大纲 V1\n\n## 一、梗概\n" + "雾城旧港区的迷雾掩盖了十年前的货轮沉没事故与家族秘密。" * 8
    api_hop(session, "t-book", "t-book:1", wuc_outline)
    before_docs = len(_doc_list(session))

    api_hop(session, "t-book", "t-book:2", "好的，现在改为保存《雪山》改编大纲。", finish_reason="tool_calls")
    bad_book = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《雪山》改编大纲", "from_reply": True},
        session_id=session, turn_id="t-book", api_request_id="t-book:2",
    ))
    assert bad_book.get("ok") is False

    api_hop(session, "t-book", "t-book:3", "现在改成：她决定关闭工厂，连夜离开雾城。", finish_reason="tool_calls")
    bad_story_note = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "kind": "outline", "name": "《雾城》改编大纲 V1", "from_reply": True},
        session_id=session, turn_id="t-book", api_request_id="t-book:3",
    ))
    assert bad_story_note.get("ok") is False
    assert len(_doc_list(session)) == before_docs


def test_novel_v12_host_stop_gate_three_episodes_retry_and_ignore_cap(runtime, monkeypatch):
    """阻断6：在工作室真实配置 max_verify_nudges=2 下驱动真实 apply_stop_gates，3 集独立 Word 全部落库、失败修订可续存、忽略立即止步。"""
    from types import SimpleNamespace
    from agent.turn_stop_gates import apply_stop_gates
    from model_tools import handle_function_call

    home, _module = runtime
    begin_turn, api_hop = _novel_v12_helpers()
    monkeypatch.setattr("agent.verify_hooks.max_verify_nudges", lambda config=None: 2)

    def make_agent(sid: str):
        return SimpleNamespace(
            session_id=sid,
            platform="web",
            model="gemini-4-hydrogen",
            _resolved_is_coding=False,
            _turn_file_mutation_paths=set(),
            _verification_stop_nudges=0,
            _pre_verify_nudges=0,
            _pre_verify_total_nudges=0,
            _kanban_stop_nudges=0,
            _emit_interim_assistant_message=lambda msg: None,
            _flush_messages_to_session_db=lambda msgs, hist: None,
            _interim_content_was_streamed=lambda text: False,
            _emit_diagnostic_status=lambda text: None,
        )

    session = "novel-v12-3eps-host"
    tid = "turn-3eps"
    begin_turn(session, tid, "我确认改编大纲定稿。请写出第1至3集的单集细纲，每集约500字，核对字数后分别保存导出 Word。", enable=True)
    agent = make_agent(session)
    messages = [{"role": "user", "content": "第1至3集"}]
    ep_flag = {"kind": "outline", "episode_outline_length": True}

    episodes = [
        (1, "第1集 灵堂退婚", "林晚在灵堂拒签补偿协议并亮出编号零七的旧铜钥匙追查城南冷库失火真相。" * 16),
        (2, "第2集 账本缺页", "林晚连夜核查厂内财务账本发现出库单被裁并追出林建华与赵明德关键线索。" * 16),
        (3, "第3集 冷库旧照", "林晚赴城南冷库取证遇建筑顾问沈砚并在铁门反锁危机中脱身得知火灾往事。" * 16),
    ]
    saved_ids = []
    for num, title, body in episodes:
        text = f"{title}\n\n{body}"
        assert json.loads(handle_function_call(
            "drama_agent_document", {"action": "check", "content": text, **ep_flag},
            session_id=session, turn_id=tid,
        ))["ok"] is True
        api_hop(session, tid, f"req-ep{num}-text", text)
        verdict = apply_stop_gates(
            agent, {"role": "assistant", "content": text}, final_response=text,
            messages=messages, conversation_history=messages,
            pending_verification_response=None, pending_verification_response_previewed=False,
        )
        assert verdict.continue_turn is True, f"第{num}集应获存稿续跳"
        api_hop(session, tid, f"req-ep{num}-save", "", finish_reason="tool_calls")
        res = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "name": f"《寒城旧钥》第{num}集细纲 V1", "from_reply": True, **ep_flag},
            session_id=session, turn_id=tid, api_request_id=f"req-ep{num}-save",
        ))
        assert res.get("ok") is True and res.get("document", {}).get("id"), res
        doc_id = res["document"]["id"]
        saved_ids.append((num, title, doc_id))
        assert _doc_read(session, doc_id) == text
        assert _docx_paragraphs(home, doc_id, saved_payload=res) == [title, body]

    assert len(saved_ids) == 3 and len(_doc_list(session)) == 3

    # 阻断6回归：同一大纲与同一章在首次真实入库后，再次稍改或原样复述绝不再获额外续跳额度（只落库 1 份）
    for dup_tid, dup_req, dup_kind, dup_name, dup_v1, dup_v2 in (
        (
            "turn-same-outline",
            "请写出《寒城旧钥》改编大纲 V1 并保存导出 Word。",
            "outline",
            "《寒城旧钥》改编大纲 V1",
            "# 《寒城旧钥》改编大纲 V1\n\n" + "林晚持旧铜钥匙追查冷库失火并反杀周氏地产，揭开鼎盛基金利益链。" * 8,
            "# 《寒城旧钥》改编大纲 V1\n\n" + "林晚持旧铜钥匙追查冷库失火并反杀周氏地产，揭开鼎盛基金利益链（微调版）。" * 8,
        ),
        (
            "turn-same-ch1",
            "请写出第一章小说正文并保存导出 Word。",
            "novel",
            "《寒城旧钥》第一章",
            "第一章 灵堂退婚\n\n" + "　　林晚在灵堂拒签转让协议，拿出编号 CN-07 的旧铜钥匙质问三年前城南冷库失火真相。\n\n" * 6,
            "第一章 灵堂退婚\n\n" + "　　林晚在灵堂拒签转让协议，拿出编号 CN-07 的旧铜钥匙质问三年前城南冷库失火真相，全场震惊。\n\n" * 6,
        ),
    ):
        begin_turn(session, dup_tid, dup_req)
        agent_d = make_agent(session)
        msgs_d = [{"role": "user", "content": dup_req}]
        api_hop(session, dup_tid, f"{dup_tid}:1", dup_v1)
        assert apply_stop_gates(
            agent_d, {"role": "assistant", "content": dup_v1}, final_response=dup_v1,
            messages=msgs_d, conversation_history=msgs_d,
            pending_verification_response=None, pending_verification_response_previewed=False,
        ).continue_turn is True
        api_hop(session, dup_tid, f"{dup_tid}:save1", "", finish_reason="tool_calls")
        saved_dup1 = json.loads(handle_function_call(
            "drama_agent_document",
            {"action": "save", "kind": dup_kind, "name": dup_name, "from_reply": True},
            session_id=session, turn_id=dup_tid, api_request_id=f"{dup_tid}:save1",
        ))
        assert saved_dup1.get("ok") is True
        # 同目标再次原样展示或微调展示：均不再触发续跳
        api_hop(session, dup_tid, f"{dup_tid}:2", dup_v2)
        assert apply_stop_gates(
            agent_d, {"role": "assistant", "content": dup_v2}, final_response=dup_v2,
            messages=msgs_d, conversation_history=msgs_d,
            pending_verification_response=None, pending_verification_response_previewed=False,
        ).continue_turn is False

    # 失败后重写再保存：先写 256 字短稿保存被拒，再修至 504 字通过 check 并展示 -> 仍可获得存稿续跳并落库
    tid_retry = "turn-retry-ep"
    begin_turn(session, tid_retry, "请写出第4集单集细纲并保存导出 Word。")
    agent_r = make_agent(session)
    msgs_r = [{"role": "user", "content": "第4集"}]
    ep4_short = "第4集 沈砚摊牌\n\n" + "沈砚亮出妹妹病历与林晚结盟追查劣质钢筋签字人。" * 8
    api_hop(session, tid_retry, "req-r-1", ep4_short)
    api_hop(session, tid_retry, "req-r-fail", "", finish_reason="tool_calls")
    fail_res = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "name": "《寒城旧钥》第4集细纲 V1", "from_reply": True, **ep_flag},
        session_id=session, turn_id=tid_retry, api_request_id="req-r-fail",
    ))
    assert fail_res.get("ok") is False

    ep4_ok = "第4集 沈砚摊牌\n\n" + "沈砚承认受鼎盛基金委托评估地块并亮出妹妹病历与林晚结盟追查当年签字放行劣质钢筋的责任人。" * 12
    assert json.loads(handle_function_call(
        "drama_agent_document", {"action": "check", "content": ep4_ok, **ep_flag},
        session_id=session, turn_id=tid_retry,
    ))["ok"] is True
    api_hop(session, tid_retry, "req-r-2", ep4_ok)
    verdict_r = apply_stop_gates(
        agent_r, {"role": "assistant", "content": ep4_ok}, final_response=ep4_ok,
        messages=msgs_r, conversation_history=msgs_r,
        pending_verification_response=None, pending_verification_response_previewed=False,
    )
    assert verdict_r.continue_turn is True
    api_hop(session, tid_retry, "req-r-save", "", finish_reason="tool_calls")
    ok_res = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "name": "《寒城旧钥》第4集细纲 V1", "from_reply": True, **ep_flag},
        session_id=session, turn_id=tid_retry, api_request_id="req-r-save",
    ))
    assert ok_res.get("ok") is True and ok_res.get("document", {}).get("id")

    # 完全忽略存稿提醒直接停在纯文本 -> 第二跳立即放行不再循环
    tid_ig = "turn-ignore-host"
    begin_turn(session, tid_ig, "请写出第一章小说正文并保存。")
    agent_ig = make_agent(session)
    msgs_ig = [{"role": "user", "content": "写第一章"}]
    ch1 = "第一章 灵堂退婚\n\n" + "　　林晚站在灵堂前拒绝签署转让协议，拿出编号 CN-07 的旧铜钥匙质问三年前城南冷库失火的真相。\n\n" * 6
    api_hop(session, tid_ig, "req-ig-1", ch1)
    assert apply_stop_gates(
        agent_ig, {"role": "assistant", "content": ch1}, final_response=ch1,
        messages=msgs_ig, conversation_history=msgs_ig,
        pending_verification_response=None, pending_verification_response_previewed=False,
    ).continue_turn is True
    api_hop(session, tid_ig, "req-ig-2", ch1 + "\n补充说明。")
    assert apply_stop_gates(
        agent_ig, {"role": "assistant", "content": ch1 + "\n补充说明。"}, final_response=ch1 + "\n补充说明。",
        messages=msgs_ig, conversation_history=msgs_ig,
        pending_verification_response=None, pending_verification_response_previewed=False,
    ).continue_turn is False


def test_novel_v12_late_receipt_and_compaction_truncation_isolation(runtime):
    """阻断7：旧轮晚到保存回执绝不清除新轮待存正文与状态；压缩父子链子会话截断时绝不回查父会话旧稿催存。"""
    import threading
    from hermes_cli.plugins import get_pre_verify_continue_message
    from hermes_state import SessionDB
    from model_tools import handle_function_call

    home, module = runtime
    reply_text = importlib.import_module(module.__name__ + ".reply_text")
    control = importlib.import_module(module.__name__ + ".requirement_control")
    begin_turn, api_hop = _novel_v12_helpers()

    # 1) 线程交错：旧轮落库晚到回执释放于新轮已展示并提醒之后，新轮待存正文与保存流程必须完整存活
    session = "novel-v12-late-receipt"
    ep1 = "第1集 灵堂退婚\n\n" + "林晚拒签补偿协议并亮出旧铜钥匙追查三年前城南冷库火灾真相。" * 18
    ep2 = "第2集 账本缺页\n\n" + "林晚连夜核查厂内旧账发现出库单被裁并追出堂兄与赵明德线索。" * 18
    ep_flag = {"kind": "outline", "episode_outline_length": True}

    begin_turn(session, "t-old", "请写出第1集单集细纲并保存。", enable=True)
    api_hop(session, "t-old", "t-old:1", ep1)
    old_seq = reply_text.pending_unsaved_reply_info(session, "t-old").seq

    # 进入新轮 t-new 展示第2集并收到催存
    begin_turn(session, "t-new", "请写出第2集单集细纲并保存。")
    api_hop(session, "t-new", "t-new:1", ep2)
    assert get_pre_verify_continue_message(session_id=session, coding=False, final_response=ep2) is not None

    # 模拟旧轮晚到回执在独立线程核销
    done = threading.Event()
    def _late_worker():
        reply_text._forget_checked(
            session, {"ok": True, "document": {"id": "old-doc-1", "kind": "outline", "name": "《寒城旧钥》第1集细纲 V1"}},
            turn_id="t-old", reply_seq=old_seq, content_sha256="old-digest",
        )
        done.set()
    t = threading.Thread(target=_late_worker)
    t.start()
    assert done.wait(timeout=5)
    t.join()

    # 新轮待存正文与等待标志均不得被旧轮晚到回执清空，随后新轮保存照常成功
    assert reply_text.pending_unsaved_reply(session, "t-new") == ep2
    assert control._current(session).get("self_delivery_awaiting_save") is True
    api_hop(session, "t-new", "t-new:save", "", finish_reason="tool_calls")
    saved_new = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "name": "《寒城旧钥》第2集细纲 V1", "from_reply": True, **ep_flag},
        session_id=session, turn_id="t-new", api_request_id="t-new:save",
    ))
    assert saved_new.get("ok") is True and saved_new.get("document", {}).get("id"), saved_new

    # 1b) 阻断7：同轮晚到回执（旧稿先落库延迟核销，同轮随后展示新版并获催存）：绝不清除新版待存正文与等待状态
    same_turn_sid = "novel-v12-same-turn-late"
    begin_turn(same_turn_sid, "t-same", "请写出第1至2集单集细纲并分别保存。", enable=True)
    api_hop(same_turn_sid, "t-same", "t-same:ep1", ep1)
    ep1_seq = reply_text.pending_unsaved_reply_info(same_turn_sid, "t-same").seq
    # 同轮接着展示更新的第2集并收到催存
    api_hop(same_turn_sid, "t-same", "t-same:ep2", ep2)
    assert get_pre_verify_continue_message(session_id=same_turn_sid, coding=False, final_response=ep2) is not None
    # 旧稿（含携带旧 seq 与无 seq 两种情况）晚到回执释放于同轮新版提醒之后
    done_same = threading.Event()
    def _same_turn_late_worker():
        reply_text._forget_checked(
            same_turn_sid,
            {"ok": True, "document": {"id": "same-old-doc", "kind": "outline", "name": "《寒城旧钥》第1集细纲 V1"}},
            turn_id="t-same", reply_seq=ep1_seq, content_sha256=reply_text._text_digest(ep1),
        )
        reply_text._forget_checked(
            same_turn_sid,
            {"ok": True, "document": {"id": "same-old-doc-noseq", "kind": "outline", "name": "《寒城旧钥》第1集细纲 V1"}},
            turn_id="t-same", reply_seq=None, content_sha256=reply_text._text_digest(ep1),
        )
        done_same.set()
    t2 = threading.Thread(target=_same_turn_late_worker)
    t2.start()
    assert done_same.wait(timeout=5)
    t2.join()
    assert reply_text.pending_unsaved_reply(same_turn_sid, "t-same") == ep2
    assert control._current(same_turn_sid).get("self_delivery_awaiting_save") is True
    api_hop(same_turn_sid, "t-same", "t-same:save2", "", finish_reason="tool_calls")
    saved_same2 = json.loads(handle_function_call(
        "drama_agent_document",
        {"action": "save", "name": "《寒城旧钥》第2集细纲 V1", "from_reply": True, **ep_flag},
        session_id=same_turn_sid, turn_id="t-same", api_request_id="t-same:save2",
    ))
    assert saved_same2.get("ok") is True and _doc_read(same_turn_sid, saved_same2["document"]["id"]) == ep2

    # 2) 真实 SessionDB 压缩父子链与显式分支隔离：
    #    - 压缩父子链正常续接可承接；
    #    - 子会话同轮以 length 截断时必须沿谱系作废父会话旧证据且 pre_verify 返回 None；
    #    - 显式分支会话绝不继承父会话待存证据。
    scope_mod = importlib.import_module(module.__name__ + ".creative_scope")
    db = SessionDB(home / "state.db")
    try:
        parent_sid = "novel-v12-comp-parent"
        child_sid = "novel-v12-comp-child"
        branch_parent = "novel-v12-branch-parent"
        branch_child = "novel-v12-branch-child"
        db.create_session(parent_sid, source="studio", model="gemini-4-hydrogen")
        db.end_session(parent_sid, "compression")
        db.create_session(child_sid, source="studio", model="gemini-4-hydrogen", parent_session_id=parent_sid)
        db.create_session(branch_parent, source="studio", model="gemini-4-hydrogen")
        db.create_session(branch_child, source="studio", model="gemini-4-hydrogen", parent_session_id=branch_parent)
        assert scope_mod.lineage(child_sid) == [parent_sid, child_sid]
        assert scope_mod.lineage(branch_child) == [branch_child]
    finally:
        db.close()

    begin_turn(parent_sid, "t-comp", "请写出第1集单集细纲并保存。", enable=True)
    api_hop(parent_sid, "t-comp", "t-comp:parent:1", ep1, finish_reason="stop")
    # 压缩轮换至 child_sid，先验证正常续接可见父证据，再以 length 截断结束验证整条谱系作废
    assert reply_text.pending_unsaved_reply(child_sid, "t-comp") == ep1
    begin_turn(child_sid, "t-comp", "请写出第1集单集细纲并保存。", enable=True)
    api_hop(child_sid, "t-comp", "t-comp:child:1", ep1, finish_reason="length")
    assert get_pre_verify_continue_message(session_id=child_sid, coding=False, final_response=ep1) is None
    assert reply_text.pending_unsaved_reply(child_sid, "t-comp") == ""

    # 显式分支不继承父会话待存正文
    begin_turn(branch_parent, "t-br", "请写出第1集单集细纲并保存。", enable=True)
    api_hop(branch_parent, "t-br", "t-br:p1", ep1, finish_reason="stop")
    assert reply_text.pending_unsaved_reply(branch_child, "t-br") == ""
