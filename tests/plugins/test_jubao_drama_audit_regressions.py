"""2026-11-25 正式版审查清单第 02、03、04、09、10 项：合成创作合同、临时 SQLite 与真实插件钩子的回归断言。"""
import importlib
import json
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
import threading
import pytest
from tests.plugins.test_jubao_drama_agent_default_length import runtime, select, script
from plugins.plugin_storage import plugin_db

def module(name, part):
    return importlib.import_module(name + "." + part)

@pytest.mark.parametrize("quote,body,expected", [
    ("每集正文少于800个汉字。",700,"pass"),
    ("每集正文少于800个汉字。",900,"fail"),
    ("每集正文超过800个汉字。",700,"fail"),
    ("每集正文超过800个汉字。",900,"pass"),
    ("每集正文不少于800个汉字。",900,"pass"),
    ("每集正文不超过800个汉字。",900,"fail"),
])
def test_inequality(runtime,quote,body,expected):
    from hermes_cli.lifecycle import invoke_hook
    session="normal-limits"
    select("gm3-1",session)
    wrapped="【本轮语言偏好】\n简体中文\n\n【用户本轮消息】\n"+quote
    hooks=invoke_hook("pre_llm_call",session_id=session,turn_id="normal-1",user_message=wrapped,conversation_history=[{"role":"user","content":wrapped}])
    ledger=module(runtime,"ledger")
    scope=module(runtime,"creative_scope").scope_for(session)
    ledger.wait_pending(scope)
    contract=ledger.check_contract(scope,session,"normal-1")
    row=next(r for r in contract["active_requirements"] if r["kind"]=="min_words")
    report=module(runtime,"requirement_checks").check_draft(script(body),"script",contract)
    result=next(r for r in report["checks"] if r["kind"]=="min_words")
    assert row["origin"]!="default_policy", (hooks,row)
    assert result["status"]==expected,(quote,row["value"],result["actual"])

def test_scoped_limit_does_not_replace_other_episode(runtime):
    ledger=module(runtime,"ledger")
    quote="第2集剧本正文最多800个汉字。"
    scope="chat:scoped"
    select("gm3-1","scoped")
    ledger.apply_extraction(scope,"scoped","t1",quote,{"operations":[]})
    contract=ledger.check_contract(scope,"scoped","t1")
    content=script(1100)+"\n"+script(600).replace("第1集","第2集").replace("1-1场","2-1场")
    report=module(runtime,"requirement_checks").check_draft(content,"script",contract)
    failed=[(i.get("episode"),i.get("code")) for i in report["issues"]]
    assert not [i for i in failed if i[0]==1],(failed,contract["active_requirements"])

def test_turn_requirement_survives_parallel_chat_same_project(runtime):
    ledger=module(runtime,"ledger")
    scopes=module(runtime,"creative_scope")
    a,b="author-a","author-b"
    for session in (a,b):
        select("gm3-1",session)
        scopes.bind(session,"same-work")
    scope=scopes.scope_for(a)
    assert scope==scopes.scope_for(b)
    quote="这一轮请使用第三人称。"
    data={"op":"add","text":quote,"quote":quote,"category":"style","lifetime":"turn"}
    ledger.apply_extraction(scope,a,"turn-a",quote,{"operations":[data]})
    initial=ledger.check_contract(scope,a,"turn-a")
    assert any(x.get("quote")==quote for x in initial["active_requirements"])
    from hermes_cli.lifecycle import invoke_hook
    wrapped="【本轮创作设置】\n"+json.dumps({"project_id":"same-work"})+"\n\n【用户本轮消息】\n继续创作。"
    invoke_hook("pre_llm_call",session_id=b,turn_id="turn-b",user_message=wrapped,conversation_history=[{"role":"user","content":wrapped}])
    ledger.wait_pending(scope)
    updated=ledger.check_contract(scope,a,"turn-a")
    assert any(x.get("quote")==quote for x in updated["active_requirements"]),[(r["source_session"],r["source_turn"],r["status"]) for r in ledger.list_requirements(scope,include_inactive=True)]

def test_simultaneous_same_turn_extraction_once(runtime):
    ledger=module(runtime,"ledger")
    scope="chat:repeat"
    quote="故事开场写在清晨。"
    first_started=threading.Event()
    let_first_finish=threading.Event()
    calls=[]
    class FakeModel:
        def complete_structured(self,**options):
            calls.append(options["task"])
            if len(calls)==1:
                first_started.set()
                assert let_first_finish.wait(5)
            return SimpleNamespace(parsed={"operations":[{"op":"add","category":"style","text":quote,"quote":quote,"lifetime":"standing"}]})
    model=FakeModel()
    assert ledger.schedule_extraction(model,scope,"repeat","t1",quote)
    assert first_started.wait(5)
    # 第一份正常提取已经开始；在第二次调度到达等待点时完成第一次推理。
    first=ledger._PENDING[(ledger.hermes_home_key(),scope)]
    original_join=first.join
    def joined(timeout=None):
        let_first_finish.set()
        return original_join(timeout)
    first.join=joined
    try:
        accepted_again=ledger.schedule_extraction(model,scope,"repeat","t1",quote)
    finally:
        let_first_finish.set()
    ledger.wait_pending(scope)
    items=ledger.list_requirements(scope)
    assert (accepted_again,len(calls),len(items))==(False,1,1), (accepted_again,len(calls),len(items))

def test_failed_word_export_with_quality_has_consistent_status(runtime,monkeypatch):
    from model_tools import handle_function_call
    from hermes_cli.lifecycle import invoke_hook
    from zipfile import ZipFile
    import hashlib
    agent="gm3-1"; sid="file-failure"
    select(agent,sid)
    prompt="【本轮语言偏好】\n简体中文\n\n【用户本轮消息】\n保存这一版剧本正文。"
    invoke_hook("pre_llm_call",session_id=sid,turn_id="file-t",user_message=prompt,conversation_history=[{"role":"user","content":prompt}])
    source=module(runtime,"agent_documents")
    name="雨后"
    args={"action":"save","name":name,"kind":"script","content":script(1100)}
    with monkeypatch.context() as patch:
        def no_space(*args,**kwargs):
            raise OSError("模拟导出空间不足")
        patch.setattr(source,"export_script",no_space)
        saved=source.document_action(args,sid)
    identifier=saved["document"]["id"]
    with closing(plugin_db("jubao-drama")) as conn:
        content=conn.execute("SELECT content FROM agent_documents WHERE id=?",(identifier,)).fetchone()[0]
    assert content==args["content"]
    repaired=source.document_action({"action":"export","document_id":identifier},sid)
    assert repaired["receipt"]["artifact_id"]==identifier
    with ZipFile(repaired["receipt"]["path"]) as doc:
        assert "林岚" in doc.read("word/document.xml").decode()
    assert saved.get("saved") and saved.get("export_status")=="failed" and "receipt" not in saved
    assert saved.get("ok") is False,(saved.get("ok"),saved["export_status"],bool(saved.get("quality_check")))



def test_turn_requirement_is_only_visible_to_its_own_chat(runtime):
    ledger=module(runtime,"ledger")
    scopes=module(runtime,"creative_scope")
    a,b="owner-a","owner-b"
    for session in (a,b):
        select("gm3-1",session)
        scopes.bind(session,"shared-work")
    scope=scopes.scope_for(a)
    quote="这一轮请使用第三人称。"
    ledger.apply_extraction(scope,a,"turn-a",quote,{"operations":[{"op":"add","text":quote,"quote":quote,"category":"style","lifetime":"turn"}]})
    # 同项目的另一会话既看不到 A 的“仅本轮”要求，也不会把它放进自己的核验合同。
    assert quote in ledger.render(scope,session_id=a)
    assert quote not in ledger.render(scope,session_id=b)
    assert not any(row.get("quote")==quote for row in ledger.check_contract(scope,b,"turn-b")["active_requirements"])
    # A 自己开始下一轮时才过期；长期要求不受影响。
    standing="全剧保持冷峻基调。"
    ledger.apply_extraction(scope,b,"turn-b",standing,{"operations":[{"op":"add","text":standing,"quote":standing,"category":"style","lifetime":"standing"}]})
    ledger.begin_turn(scope,"turn-a2",a)
    assert quote not in ledger.render(scope,session_id=a)
    assert standing in ledger.render(scope,session_id=a) and standing in ledger.render(scope,session_id=b)


def test_identical_requirement_operations_are_stored_once(runtime):
    ledger=module(runtime,"ledger")
    scope="chat:dedupe"
    quote="故事开场写在清晨。"
    op={"op":"add","category":"plot","text":"故事开场写在清晨","quote":quote,"lifetime":"standing"}
    ledger.apply_extraction(scope,"dedupe","t1",quote,{"operations":[op,dict(op)]})
    ledger.apply_extraction(scope,"dedupe","t2",quote,{"operations":[dict(op)]})
    other={**op,"text":"故事开场写在黄昏","quote":quote}
    ledger.apply_extraction(scope,"dedupe","t3",quote,{"operations":[other]})
    texts=[item["text"] for item in ledger.list_requirements(scope)]
    assert texts.count("故事开场写在清晨")==1 and texts.count("故事开场写在黄昏")==1, texts


def test_story_search_filters_kind_before_limit(runtime):
    store=module(runtime,"memory.sqlite_store").SqliteStoryMemory()
    record=module(runtime,"memory.base").MemoryRecord
    scope="chat:bible-search"
    for index in range(30):
        store.upsert(record(scope,f"c{index}","character",f"人物{index}","雨夜码头仓库追逐，码头仓库雨夜对峙。"))
    store.upsert(record(scope,"place","location","旧仓库","码头仓库在雨夜。"))
    # 人物条目排在前面也不能挤掉匹配的地点；不限类型时原排序不变。
    assert [hit.key for hit in store.search(scope,"雨夜码头仓库",kinds=("location",),limit=1)]==["place"]
    assert store.search(scope,"雨夜码头仓库",limit=1)[0].kind=="character"
    assert store.search(scope,"无关的话题",kinds=("location",),limit=1)==[]


def test_plugin_manifest_declares_every_registered_hook(runtime):
    from hermes_cli.plugins import get_plugin_manager
    loaded=get_plugin_manager()._plugins["jubao-drama"]
    registered=set(loaded.hooks_registered)
    declared=set(loaded.manifest.provides_hooks)
    assert registered and registered==declared, (sorted(registered-declared),sorted(declared-registered))
