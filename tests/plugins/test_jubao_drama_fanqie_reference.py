"""番茄查询仅在新小说 Agent 会话可执行，并只出站到公开书目与榜单。"""

import importlib
import json

import httpx

from test_jubao_drama_novel_agent import runtime, select


TOOL = "drama_fanqie_reference"
BOOK = "7676486220452482072"


def test_fanqie_reference_requires_the_active_novel_agent(runtime):
    from hermes_cli.middleware import apply_llm_request_middleware
    from model_tools import handle_function_call

    _home, plugin = runtime
    select("gm3-1", "other-agent")
    select("novel-1-2", "novel-session", "开始小说改编写作。")
    assert plugin.active_agent("novel-session") == "novel-1-2"
    skill = json.loads(handle_function_call("skill_view", {"name": "jubao-drama:jubao-agent-novel-1-2"},
                                            session_id="novel-session"))
    assert skill.get("success") is True, skill

    def visible(session):
        request = {"tools": [{"type": "function", "function": {"name": TOOL}}]}
        return bool(apply_llm_request_middleware(request, session_id=session).payload["tools"])

    assert not visible("other-agent") and not visible("unselected") and visible("novel-session")
    denied = json.loads(handle_function_call(TOOL, {}, session_id="other-agent"))
    assert denied["blocked_reason"] == "fanqie_novel_agent_required"
    invalid = json.loads(handle_function_call(TOOL, {"book_id": "https://example.invalid"}, session_id="novel-session"))
    assert invalid["blocked_reason"] == "invalid_fanqie_reference"


def test_fanqie_reference_uses_only_fixed_public_pages_and_projects_metadata(runtime, monkeypatch):
    _home, plugin = runtime
    fanqie = importlib.import_module(f"{plugin.__name__}.fanqie_reference")
    original_client = httpx.Client
    requests = []

    def website(request):
        requests.append(request)
        if request.url.path == "/rank/0_2_1139":
            state = {"rank": {"rankCategoryTypeList": {"female": [{"id": "1139", "name": "古风世情"}]},
                              "book_list": [{"bookId": BOOK, "bookName": "大\ue475谜", "currentPos": "1",
                                             "firstChapterItemId": "978"}]}}
        elif request.url.path == f"/page/{BOOK}":
            state = {"page": {"bookId": BOOK, "bookName": "大谜", "author": "作者甲", "abstract": "公开简介。",
                              "categoryV2": '[{"Name":"古风世情"}]', "chapterListWithVolume": ["正文内容"]}}
        else:
            return httpx.Response(302, headers={"Location": "https://example.invalid"})
        return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=(
            "<script>window.__INITIAL_STATE__=" + json.dumps(state, ensure_ascii=False) + "</script>"))

    monkeypatch.setattr(fanqie.httpx, "Client", lambda **options: original_client(
        transport=httpx.MockTransport(website), **options))
    rank = fanqie.lookup({"rank_id": "0_2_1139"})
    detail = fanqie.lookup({"book_id": BOOK})
    blocked_redirect = fanqie.lookup({})
    assert rank["books"] == [{"book_id": BOOK, "url": f"https://fanqienovel.com/page/{BOOK}", "rank": 1}]
    assert {row["rank_id"] for row in rank["rank_categories"]} == {"0_1_1139", "0_2_1139"}
    assert detail["book"]["title"] == "大谜" and detail["book"]["category"] == ["古风世情"]
    assert detail["book"]["summary"] == "公开简介。" and "正文内容" not in json.dumps(detail, ensure_ascii=False)
    assert blocked_redirect["ok"] is False
    assert [(request.url.host, request.url.path, request.method) for request in requests] == [
        ("fanqienovel.com", "/rank/0_2_1139", "GET"), ("fanqienovel.com", f"/page/{BOOK}", "GET"),
        ("fanqienovel.com", "/rank", "GET")]
    assert all(not request.url.query and "cookie" not in request.headers and "authorization" not in request.headers
               for request in requests)


def test_employee_fanqie_uses_its_scoped_broker_without_direct_fallback(runtime, monkeypatch):
    from agent import secret_scope
    from hermes_cli import config
    from model_tools import handle_function_call

    _home, plugin = runtime
    fanqie = importlib.import_module(f"{plugin.__name__}.fanqie_reference")
    select("novel-1-2", "fanqie-employee", "开始小说改编写作。")
    original_config = config.load_config_readonly
    base = "http://127.0.0.1:19010/scope/" + "a" * 32 + "/v1"
    original_client = httpx.Client
    requests = []
    monkeypatch.setattr(config, "load_config_readonly", lambda *a, **k: {
        **original_config(*a, **k), "providers": {"studio-inference": {"base_url": base}}})
    monkeypatch.setattr(secret_scope, "get_secret", lambda name, default=None: (
        "b" * 43 if name == "STUDIO_INFERENCE_TOKEN" else default))

    def website(request):
        requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=(
            '<script>window.__INITIAL_STATE__={"rank":{"book_list":[{"bookId":"' + BOOK + '"}]}}</script>'))

    monkeypatch.setattr(fanqie.httpx, "Client", lambda **options: original_client(
        transport=httpx.MockTransport(website), **options))
    result = json.loads(handle_function_call(TOOL, {}, session_id="fanqie-employee"))
    assert result["ok"] and result["source_url"] == "https://fanqienovel.com/rank"
    assert len(requests) == 1 and str(requests[0].url) == base + "/reference/fanqie/rank"
    assert requests[0].headers["Authorization"] == "Bearer " + "b" * 43
    base = "https://example.invalid/scope/" + "a" * 32 + "/v1"
    missing = json.loads(handle_function_call(TOOL, {}, session_id="fanqie-employee"))
    assert missing["blocked_reason"] == "fanqie_reference_unavailable"
    assert len(requests) == 1
