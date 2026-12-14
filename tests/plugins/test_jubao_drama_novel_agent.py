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
    invoke_hook("pre_verify", session_id="novel-session", final_response=SUMMARY)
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
