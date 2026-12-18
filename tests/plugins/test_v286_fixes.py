"""V2.8.6 回归守卫：
1) 方案 A：保存大稿件立即导出 Word、不再同步调用大模型语义审稿（绝不拖满 420 秒），同时保留本地客观字数/集数核验；
2) 命名优化：过滤带结尾冒号的字段标签小标题（如“**世界观：**”），完整整理稿优先带作品名且尾部无冒号。
"""
from __future__ import annotations

from contextlib import contextmanager
import importlib
from pathlib import Path
import shutil

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"


@contextmanager
def _profile_scope(home: Path):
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
def runtime(tmp_path: Path, monkeypatch):
    from agent.secret_scope import is_multiplex_active, set_multiplex_active
    from hermes_cli.plugins import _reset_plugin_managers_for_tests, get_plugin_manager

    home = tmp_path / "studio-v286"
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
        with _profile_scope(home):
            manager = get_plugin_manager()
            manager.discover_and_load()
            loaded = manager._plugins["jubao-drama"]
            assert loaded.error is None
            yield home, loaded.module
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(previous)


def _mod(plugin, name: str):
    return importlib.import_module(f"{plugin.__name__}.{name}")


def test_save_exports_word_immediately_and_skips_sync_semantic_llm_review(runtime):
    """方案 A：即使保存 3 万字大纲且传入一调用就报错的 llm，也绝不触发大模型语义审稿并立即导出 Word。"""
    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")
    ledger = _mod(plugin, "ledger")
    creative_scope = _mod(plugin, "creative_scope")

    from hermes_cli.lifecycle import invoke_hook

    session_id = "sess-v286-plan-a"
    turn_id = "turn-plan-a-1"
    user_msg = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n将《将军赶山》完整全书大纲保存成word文档"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_msg,
        conversation_history=[{"role": "user", "content": user_msg}],
        session_id=session_id,
        turn_id=turn_id,
    )
    ledger.wait_pending(creative_scope.scope_for(session_id), timeout=5)

    class _ExplodingLLM:
        def __init__(self):
            self.calls = 0

        def complete_structured(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("方案 A 下保存链路不得再调用同步大模型语义审稿")

    boom_llm = _ExplodingLLM()
    long_outline = "# 《将军赶山》全书大纲\n\n" + ("第一卷 边关旧事：男主从边关归来守山护林追查旧账真相。\n" * 900)
    assert len(long_outline) > 25000

    res = agent_documents.document_action(
        {"action": "save", "name": "《将军赶山》全书大纲（优化版）", "kind": "outline", "content": long_outline},
        session_id,
        quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, boom_llm),
    )

    assert boom_llm.calls == 0
    assert res["ok"] is True and res["saved"] is True
    assert res["document"]["export_status"] == "ready"
    assert res["receipt"]["path"].endswith(".docx") and Path(res["receipt"]["path"]).is_file()
    assert res["quality_check"]["status"] == "pass"
    assert res["quality_check"]["semantic_review"]["status"] == "disabled"
    assert res["quality_check"]["semantic_review"]["performed"] is False


def test_objective_word_count_check_still_enforced_under_plan_a(runtime):
    """方案 A 关闭大模型语义审稿后，毫秒级本地客观字数核验（below_minimum）必须继续生效。"""
    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")

    from hermes_cli.lifecycle import invoke_hook

    session_id = "sess-v286-obj-len"
    turn_id = "turn-obj-1"
    user_msg = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"agent\":\"coauthor-2-2\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"coauthor-2-2\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n请写出第1集剧本正文，每集不少于1000汉字并保存。"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_msg,
        conversation_history=[{"role": "user", "content": user_msg}],
        session_id=session_id,
        turn_id=turn_id,
    )

    short_script = (
        "第1集\n"
        "1-1 老巷口 日 外\n"
        "△陈念端着热面走出门，高强伸手拦住。\n"
        "高强：中午十二点前必须签字！\n"
        "陈念：先把红头文件看清楚再说话。\n"
    )
    res = agent_documents.document_action(
        {"action": "save", "name": "第1集 剧本正文", "kind": "script", "content": short_script},
        session_id,
        quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
    )
    # Word 仍然立即导出成功，但本地客观核验必须准确标出字数不足。
    assert res["ok"] is True and res["document"]["export_status"] == "ready"
    assert res["quality_check"]["status"] == "fail"
    assert any(issue.get("code") == "below_minimum" for issue in res["quality_check"].get("issues", []))


def test_auto_naming_ignores_colon_field_labels_and_keeps_work_title(runtime):
    """海外短剧立项整理稿中出现 **世界观：** 等字段标签时，不拆出“世界观：”碎片名，而是整篇带作品名保存。"""
    _home, plugin = runtime
    delivery = _mod(plugin, "agent_delivery")

    reply = (
        "好的，按你确认的条件整理如下：\n\n"
        "**频道**：女频\n"
        "**总集数**：50集\n"
        "**人设**：女主是被逐出豪门的真正继承人，隐忍布局反击；男主是敌对顶级财阀掌权人，与她形成利益同盟。\n\n"
        "**世界观：**\n"
        "故事发生在北美顶级金融财阀家族体系内，核心围绕百亿家族信托控制权、百年豪门婚约与董事局暗战展开。"
        "女主在被家族除名三年后携关键信托股权证明归来，在慈善晚宴当场揭穿养女顶替身份的真相，与男主签下秘密婚约协议。\n\n"
        "**主线推进：**\n"
        "前10集完成身份反转与家族信托冻结；中段揭开母亲车祸旧案与男主家族恩怨；终局完成真相清算与商业登顶。"
    )
    user_msg = (
        "【用户本轮消息】\n"
        "1. 女频；2. 50集；3. 按《The Heir's Secret Vow》自由设计，请直接出完整整理稿并保存导出 Word。"
    )
    captured = delivery._manuscripts(reply, user_msg)
    assert len(captured) == 1
    assert captured[0]["name"] == "《The Heir's Secret Vow》立项整理稿", captured[0]["name"]
    assert not captured[0]["name"].endswith(("：", ":"))
    assert "女频" in captured[0]["content"] and "家族信托" in captured[0]["content"]

    # 正常无冒号的正式一级标题仍然照常识别。
    clean_heading = "# 《旧钟巷》世界观设定\n\n" + "民国上海旧钟巷钟表铺背后的洋行机芯走私网络与三号库房秘密。" * 4
    normal = delivery._manuscripts(clean_heading, "请整理世界观设定")
    assert len(normal) == 1 and normal[0]["name"] == "《旧钟巷》世界观设定"


def test_b1_pending_extraction_does_not_block_and_enforces_deterministic_rules(runtime, monkeypatch):
    """B1：后台提取线程阻塞时，保存立即返回不等待 25 秒；短稿按同步确定性规则判 fail，无硬违规但待提取时判 unverified。"""
    import threading
    import time

    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")
    ledger = _mod(plugin, "ledger")
    creative_scope = _mod(plugin, "creative_scope")

    from hermes_cli.lifecycle import invoke_hook

    release = threading.Event()
    started = threading.Event()

    def _blocked_extract(_llm, scope_id, session_id, turn_id, user_text):
        started.set()
        release.wait(timeout=10)
        ledger.apply_extraction(scope_id, session_id, turn_id, user_text, {"operations": []})

    monkeypatch.setattr(ledger, "_extract", _blocked_extract)

    try:
        # 1) 明确带字数要求时，短稿必须在后台提取尚未完成时即刻判 fail（且不阻塞 25 秒）。
        sid_short = "sess-v286-b1-short"
        tid_short = "turn-b1-short-1"
        user_short = (
            "【本轮语言偏好】\n默认使用简体中文。\n"
            "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
            "【本轮创作能力】\n{\"skills\":[]}\n"
            "【本轮能力操作】\n[]\n\n"
            "【用户本轮消息】\n请写出第1集大纲，单集大纲不少于500汉字并保存为 Word"
        )
        invoke_hook(
            "pre_llm_call",
            user_message=user_short,
            conversation_history=[{"role": "user", "content": user_short}],
            session_id=sid_short,
            turn_id=tid_short,
        )
        assert started.wait(timeout=3)

        t0 = time.monotonic()
        res_short = agent_documents.document_action(
            {"action": "save", "name": "第1集大纲", "kind": "outline", "content": "第1集\n开场一句极短的梗概。"},
            sid_short,
            quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"保存不应阻塞等待后台提取线程（实际耗时 {elapsed:.2f}s）"
        assert res_short["ok"] is True and res_short["document"]["export_status"] == "ready"
        assert res_short["quality_check"]["status"] == "fail"
        assert any(issue.get("code") == "below_minimum" for issue in res_short["quality_check"]["issues"])
        # A2：首次保存回执自带 quality_check_scope，与随后读取保持一致。
        assert res_short["document"].get("quality_check_scope", "").startswith("记录的用户要求版本 ")

        # 2) 无硬违规但提取线程仍未完成时，不得误判 pass，必须保持 unverified。
        long_ep1 = "第1集\n" + ("女主在雨夜旧码头翻出父亲遗留的账本与船票，当众撕开继母伪造遗嘱的真相并反手冻结家族股权。" * 25)
        res_pending = agent_documents.document_action(
            {"action": "save", "name": "第1集大纲加长版", "kind": "outline", "content": long_ep1},
            sid_short,
            quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
        )
        assert res_pending["quality_check"]["status"] == "unverified"
        assert any(issue.get("code") == "requirement_extraction_pending" for issue in res_pending["quality_check"]["issues"])

        # 3) 放行提取线程落库后，再核验合格长稿即可通过。
        release.set()
        ledger.wait_pending(creative_scope.scope_for(sid_short), timeout=5)
        rechecked = req_ctrl.document_check(
            {"action": "check", "content": long_ep1, "kind": "outline"},
            sid_short,
            None,
            document_id=res_pending["document"]["id"],
        )
        assert rechecked["quality_check"]["status"] == "pass"
    finally:
        release.set()
        ledger.wait_pending(creative_scope.scope_for("sess-v286-b1-short"), timeout=5)


def test_b2_readonly_and_correction_turns_cannot_upgrade_revision_required_doc(runtime):
    """B2：只读回合与仅记录纠正回合调用 check(document_id) 不得把既有的 revision_required 稿件改写为 checked。"""
    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")

    from hermes_cli.lifecycle import invoke_hook

    sid = "sess-v286-b2"
    # 第一轮：正常保存一份字数不足的大纲 -> 落库为 revision_required。
    t1_msg = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请写出第1集大纲，单集大纲不少于500汉字并保存。"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=t1_msg,
        conversation_history=[{"role": "user", "content": t1_msg}],
        session_id=sid,
        turn_id="turn-b2-1",
    )
    content = "第1集\n简短大纲。"
    saved = agent_documents.document_action(
        {"action": "save", "name": "第1集大纲", "kind": "outline", "content": content},
        sid,
        quality_checker=lambda doc, s: req_ctrl.saved_quality(doc, s, None),
    )
    doc_id = saved["document"]["id"]
    assert saved["document"]["status"] == "revision_required"

    # 第二轮（只读回合）和第三轮（仅记录纠正回合）按编号核验均不得把该稿升级成 checked 或覆盖原质量回执。
    for idx, prompt in enumerate(["请读取一下大纲内容。", "本轮不要改稿，只记录纠正。"], start=2):
        msg = (
            "【本轮语言偏好】\n默认使用简体中文。\n"
            "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
            "【本轮创作能力】\n{\"skills\":[]}\n"
            "【本轮能力操作】\n[]\n\n"
            f"【用户本轮消息】\n{prompt}"
        )
        invoke_hook(
            "pre_llm_call",
            user_message=msg,
            conversation_history=[{"role": "user", "content": msg}],
            session_id=sid,
            turn_id=f"turn-b2-{idx}",
        )
        checked = req_ctrl.document_check(
            {"action": "check", "content": content, "kind": "outline"},
            sid,
            None,
            document_id=doc_id,
        )
        assert checked["quality_check"]["status"] == "unverified"
        assert any(i.get("code") == "readonly_artifact_request" for i in checked["quality_check"]["issues"])
        reloaded = agent_documents.document_action({"action": "read", "document_id": doc_id}, sid)
        assert reloaded["document"]["status"] == "revision_required"
        assert reloaded["quality_check"]["status"] == "fail"


def test_b6_formal_colon_headings_and_range_headings_preserved_and_trimmed(runtime):
    """B6：正式一级冒号标题、范围冒号标题与整篇分析标题均保留识别，并统一去除尾冒号。"""
    _home, plugin = runtime
    delivery = _mod(plugin, "agent_delivery")

    body_a = "女主出身江南老茶厂，隐忍三年查清制茶配方失窃与父亲意外坠楼真相，在董事会完成绝地反击并重建家族品牌。" * 2
    body_b = "故事以百年民国茶商家族为舞台，涵盖明暗两条商战线、三家洋行垄断格局及五处核心茶山据点设定。" * 2
    two_docs_reply = f"# 人物小传：\n{body_a}\n\n# 世界观设定：\n{body_b}"
    captured_two = delivery._manuscripts(two_docs_reply, "请写人物小传和世界观设定，分别保存两份文档")
    assert [row["name"] for row in captured_two] == ["人物小传", "世界观设定"]

    range_reply = f"# 第1—10集大纲：\n第1集：女主回乡查账。\n" + ("第2至10集逐步揭开账目漏洞与幕后操盘手真相。" * 3)
    captured_range = delivery._manuscripts(range_reply, "请输出第1—10集大纲")
    assert len(captured_range) == 1 and captured_range[0]["name"] == "第1—10集大纲"

    analysis_reply = f"# 《灯塔》人物分析：\n\n## 主角弧光\n{body_a}"
    captured_analysis = delivery._manuscripts(analysis_reply, "请分析一下《灯塔》人物")
    assert len(captured_analysis) == 1 and captured_analysis[0]["name"] == "《灯塔》人物分析"


def test_b7_historical_reconcile_ignores_qa_about_zhengligao_and_saves_explicit_request(runtime):
    """B7：历史补存对账对含“整理稿”的普通问答必须零新增，对明确“出完整整理稿并保存”只生成一份。"""
    from hermes_state import SessionDB

    home, plugin = runtime
    delivery = _mod(plugin, "agent_delivery")

    sid_qa = "sess-v286-b7-qa"
    sid_req = "sess-v286-b7-req"
    db_path = home / "state.db"
    qa_answer = (
        "整理稿和定稿在短剧开发流程中承担不同职责，具体区别如下：\n\n"
        "整理稿用于前期汇总已确认的题材、集数、人物关系和核心钩子，方便团队快速对齐大方向并做删改调整。\n\n"
        "定稿则是在多轮审读和试拍评估之后冻结的版本，后续分集大纲、单集剧本和拍摄统筹都会以定稿作为唯一执行依据。"
    )
    brief_answer = (
        "已按你确认的条件生成完整整理稿如下：\n\n"
        "题材与频道：北美豪门复仇女频，总计50集，强反转快节奏，兼顾付费卡点与海外观众情绪兑现。\n\n"
        "核心人物：女主是被逐出家族信托的合法继承人，隐忍布局三年携股权证明归来；男主是敌对顶级财阀掌权人，二人由契约联手走向信任。\n\n"
        "主线推进：前10集晚宴反击夺回家族股权，中段揭开母亲车祸旧案与隐秘婚约，终局完成董事局清算、商业登顶与情感落地。"
    )

    db = SessionDB(db_path)
    try:
        for sid, q_text, a_text in [
            (sid_qa, "整理稿和定稿有什么区别？", qa_answer),
            (sid_req, "请按《The Heir's Secret Vow》出完整整理稿并保存", brief_answer),
        ]:
            db.create_session(sid, source="web", model="test-model")
            plugin.activate_agent(sid, "gm3-1")
            db.append_message(sid, role="user", content=q_text)
            db.append_message(sid, role="assistant", content=a_text, finish_reason="stop")
    finally:
        db.close()

    qa_res = delivery.reconcile_session_documents(sid_qa)
    assert qa_res["documents"] == [], f"普通问答不应自动存稿，实际保存：{qa_res}"

    req_res = delivery.reconcile_session_documents(sid_req)
    assert len(req_res["documents"]) == 1
    assert req_res["documents"][0]["name"] == "《The Heir's Secret Vow》立项整理稿"


def test_a1_and_a2_market_hints_visible_and_first_save_matches_read_scope(runtime):
    """A1/A2：北美词表命中以非阻塞 market_hints 出现在公开回执中，且首次保存与后续读取的 quality_check_scope 一致。"""
    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")
    ledger = _mod(plugin, "ledger")
    creative_scope = _mod(plugin, "creative_scope")

    from hermes_cli.lifecycle import invoke_hook

    sid = "sess-v286-a1-a2"
    user_msg = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"北美\",\"language\":\"中英双语\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请写出北美市场第1集大纲并保存。"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_msg,
        conversation_history=[{"role": "user", "content": user_msg}],
        session_id=sid,
        turn_id="turn-a1-1",
    )
    ledger.wait_pending(creative_scope.scope_for(sid), timeout=5)
    outline = "第1集\n纽约曼哈顿宗门掌门在摩天大楼顶楼渡劫飞升，并当众翻开百年族谱宣布继承权。"
    saved = agent_documents.document_action(
        {"action": "save", "name": "北美第1集大纲", "kind": "outline", "content": outline},
        sid,
        quality_checker=lambda doc, s: req_ctrl.saved_quality(doc, s, None),
    )
    assert saved["quality_check"]["status"] == "pass"
    hints = saved["quality_check"].get("market_hints") or []
    assert hints, "北美词表命中应以非阻塞 market_hints 随公开回执返回"
    assert any("宗门" in h.get("terms", []) or "渡劫" in h.get("terms", []) for h in hints)

    reloaded = agent_documents.document_action({"action": "read", "document_id": saved["document"]["id"]}, sid)
    assert saved["document"].get("quality_check_scope") == reloaded["document"].get("quality_check_scope")
    assert saved["project"]["artifacts"][0].get("quality_check_scope") == reloaded["document"].get("quality_check_scope")


def test_b1_r2_atomic_snapshot_and_empty_extraction_keeps_episode_range_and_source_read(runtime, monkeypatch):
    """B1 复审回归：
    1) 后台提取在读取清单前后交错提交时，同一快照保证短稿绝不会误判 pass；
    2) 空提取 operations=[] 落库后重检，原话中的集数范围和稿件编号来源义务仍持续生效，绝不降级成 pass。
    """
    import threading

    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")
    ledger = _mod(plugin, "ledger")
    creative_scope = _mod(plugin, "creative_scope")

    from hermes_cli.lifecycle import invoke_hook

    # 场景 1：在 _list_requirements_in_conn 返回后、同一事务查询 creative_requirement_turns 前，
    # 另一线程并发提交 apply_extraction；WAL 快照隔离必须让两者看到同一时间点，短稿必判 fail。
    sid_race = "sess-v286-b1-r2-race"
    tid_race = "turn-b1-r2-race-1"
    user_race = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请写出第1集大纲，单集大纲不少于500汉字并保存为 Word"
    )
    release_ext = threading.Event()
    ext_started = threading.Event()
    ext_done = threading.Event()

    def _controlled_extract(_llm, scope_id, session_id, turn_id, user_text):
        ext_started.set()
        release_ext.wait(timeout=10)
        ledger.apply_extraction(scope_id, session_id, turn_id, user_text, {"operations": []})
        ext_done.set()

    monkeypatch.setattr(ledger, "_extract", _controlled_extract)
    orig_list = ledger._list_requirements_in_conn
    interleaved = {"fired": False}

    def _interleave_list(conn, scope_id, *, include_inactive=False, session_id=None):
        items = orig_list(conn, scope_id, include_inactive=include_inactive, session_id=session_id)
        if scope_id == creative_scope.scope_for(sid_race) and not interleaved["fired"] and ext_started.is_set():
            interleaved["fired"] = True
            release_ext.set()
            assert ext_done.wait(timeout=5)
        return items

    try:
        invoke_hook(
            "pre_llm_call",
            user_message=user_race,
            conversation_history=[{"role": "user", "content": user_race}],
            session_id=sid_race,
            turn_id=tid_race,
        )
        assert ext_started.wait(timeout=3)
        monkeypatch.setattr(ledger, "_list_requirements_in_conn", _interleave_list)
        res_race = agent_documents.document_action(
            {"action": "save", "name": "第1集大纲", "kind": "outline", "content": "第1集\n开场一句极短的梗概。"},
            sid_race,
            quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
        )
        assert interleaved["fired"] is True
        assert res_race["quality_check"]["status"] == "fail"
        assert any(i.get("code") == "below_minimum" for i in res_race["quality_check"]["issues"])
    finally:
        release_ext.set()
        monkeypatch.setattr(ledger, "_list_requirements_in_conn", orig_list)
        ledger.wait_pending(creative_scope.scope_for(sid_race), timeout=5)

    # 场景 2：空提取 operations=[] 落库后重检，缺失第2、3集仍为 fail/missing_episodes，缺失来源读取证据仍为 unverified/source_read_not_proven。
    def _empty_extract(_llm, scope_id, session_id, turn_id, user_text):
        ledger.apply_extraction(scope_id, session_id, turn_id, user_text, {"operations": []})

    monkeypatch.setattr(ledger, "_extract", _empty_extract)

    sid_ep = "sess-v286-b1-r2-ep"
    user_ep = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请写出第1至3集大纲并保存为 Word"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_ep,
        conversation_history=[{"role": "user", "content": user_ep}],
        session_id=sid_ep,
        turn_id="turn-b1-r2-ep-1",
    )
    ledger.wait_pending(creative_scope.scope_for(sid_ep), timeout=5)
    ep1_only = "第1集\n" + ("女主在雨夜旧码头翻出父亲遗留的账本与船票，揭开家族旧案。" * 10)
    saved_ep = agent_documents.document_action(
        {"action": "save", "name": "第1至3集大纲", "kind": "outline", "content": ep1_only},
        sid_ep,
        quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
    )
    assert saved_ep["quality_check"]["status"] == "fail"
    assert any(i.get("code") == "missing_episodes" for i in saved_ep["quality_check"]["issues"])
    rechecked_ep = req_ctrl.document_check(
        {"action": "check", "content": ep1_only, "kind": "outline"},
        sid_ep,
        None,
        document_id=saved_ep["document"]["id"],
    )
    assert rechecked_ep["quality_check"]["status"] == "fail"
    assert any(i.get("code") == "missing_episodes" for i in rechecked_ep["quality_check"]["issues"])

    sid_src = "sess-v286-b1-r2-src"
    user_src = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"skills\":[]}\n"
        "【本轮能力操作】\n[]\n\n"
        "【用户本轮消息】\n请根据稿件 0123456789abcdef0123456789abcdef 创作第1集大纲并保存。"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_src,
        conversation_history=[{"role": "user", "content": user_src}],
        session_id=sid_src,
        turn_id="turn-b1-r2-src-1",
    )
    ledger.wait_pending(creative_scope.scope_for(sid_src), timeout=5)
    saved_src = agent_documents.document_action(
        {"action": "save", "name": "第1集大纲", "kind": "outline", "content": ep1_only},
        sid_src,
        quality_checker=lambda doc, sid: req_ctrl.saved_quality(doc, sid, None),
    )
    assert saved_src["quality_check"]["status"] == "unverified"
    assert any(i.get("code") == "source_read_not_proven" for i in saved_src["quality_check"]["issues"])
    rechecked_src = req_ctrl.document_check(
        {"action": "check", "content": ep1_only, "kind": "outline"},
        sid_src,
        None,
        document_id=saved_src["document"]["id"],
    )
    assert rechecked_src["quality_check"]["status"] == "unverified"
    assert any(i.get("code") == "source_read_not_proven" for i in rechecked_src["quality_check"]["issues"])


def test_b6_r2_titled_brief_exports_complete_docx_from_heading_to_tail(runtime):
    """B6 复审回归：带一级总标题“# 《旧钟巷》立项整理稿：”与下级加粗字段的整理稿，完整导出 Word 不得截断为“世界观”。"""
    import zipfile
    from hermes_cli.lifecycle import invoke_hook

    _home, plugin = runtime
    agent_documents = _mod(plugin, "agent_documents")
    req_ctrl = _mod(plugin, "requirement_control")

    sid = "sess-v286-b6-r2"
    plugin.activate_agent(sid, "gm3-1")
    user_msg = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作设置】\n{\"region\":\"中国\",\"language\":\"仅中文\"}\n"
        "【本轮创作能力】\n{\"agent\":\"gm3-1\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"gm3-1\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n请生成《旧钟巷》完整立项整理稿并保存为 Word。"
    )
    reply = (
        "# 《旧钟巷》立项整理稿：\n\n"
        "**频道**：女频\n"
        "**总集数**：50集\n"
        "**人设**：女主是百年钟表世家被逐出的合法传人，男主是掌控沪上洋行航运线的冷面掌权人。\n\n"
        "**世界观：**\n"
        "民国上海旧钟巷钟表铺背后隐藏着洋行精密机芯走私网络与三号地下金库，全剧围绕家族遗产与商战反转展开。\n\n"
        "**主线推进：**\n"
        "前10集当众揭穿假传人夺回老铺契约，中段查清父亲失踪旧案，终局完成洋行反杀与实业振兴。"
    )
    invoke_hook(
        "pre_llm_call",
        user_message=user_msg,
        conversation_history=[{"role": "user", "content": user_msg}],
        session_id=sid,
        turn_id="turn-b6-r2-1",
    )
    req_ctrl.pre_verify(session_id=sid, final_response=reply)
    listed = agent_documents.document_action({"action": "list"}, sid)
    assert len(listed["documents"]) == 1
    doc = listed["documents"][0]
    assert doc["name"] == "《旧钟巷》立项整理稿"
    loaded = agent_documents.document_action({"action": "read", "document_id": doc["id"]}, sid)
    body = loaded["document"]["content"]
    assert "女频" in body and "总集数" in body and "人设" in body and "世界观" in body and "主线推进" in body
    docx_path = loaded["receipt"]["path"]
    with zipfile.ZipFile(docx_path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    assert "女频" in xml and "50集" in xml and "主线推进" in xml


def test_b7_r2_procedural_questions_and_negation_never_save_while_explicit_write_saves(runtime):
    """B7 复审回归：流程问答、历史定语问句和否定句在历史对账与实时收尾均零存稿，“请写一份整理稿并保存。”准确存一份。"""
    from hermes_state import SessionDB
    from hermes_cli.lifecycle import invoke_hook

    home, plugin = runtime
    delivery = _mod(plugin, "agent_delivery")
    req_ctrl = _mod(plugin, "requirement_control")
    agent_documents = _mod(plugin, "agent_documents")

    process_reply = (
        "整理稿通常按以下三个阶段推进，方便编剧和制片方快速对齐核心方向：\n\n"
        "第一步先明确目标受众、频道属性、总集数规模与核心卖点，确保立项方向不跑偏。\n\n"
        "第二步补全男女主核心人设、人物关系网、主要反派与前十集爽点钩子设计。\n\n"
        "第三步形成完整文本并经过团队评审，确认无误后再进入分集大纲和正式剧本创作阶段。"
    )
    write_reply = (
        "已按要求完成立项整理稿正文如下，涵盖频道、核心人设、世界观及主线推进结构：\n\n"
        "频道与体量：女频强反转复仇短剧，共60集，每集结尾设强情绪钩子与身份反转。\n\n"
        "核心人物：女主出身非遗制茶世家却遭堂妹顶替身份，归来后步步反击夺回茶厂控股权；男主表面是冷峻投资人，实则暗中查清当年火灾真相。\n\n"
        "主线节奏：第1至10集完成认亲打脸与配方验证，中段揭开跨国收购阴谋，大结局完成家族洗冤与品牌复兴。"
    )

    db = SessionDB(home / "state.db")
    try:
        for idx, q in enumerate([
            "生成整理稿需要哪些步骤？",
            "你之前生成的整理稿有几个版本？",
            "请不要生成整理稿，只说说流程。",
        ], start=1):
            sid = f"sess-v286-b7-r2-no-{idx}"
            db.create_session(sid, source="web", model="test-model")
            plugin.activate_agent(sid, "gm3-1")
            db.append_message(sid, role="user", content=q)
            db.append_message(sid, role="assistant", content=process_reply, finish_reason="stop")
            assert delivery.reconcile_session_documents(sid)["documents"] == [], q

        sid_yes = "sess-v286-b7-r2-yes"
        db.create_session(sid_yes, source="web", model="test-model")
        plugin.activate_agent(sid_yes, "gm3-1")
        db.append_message(sid_yes, role="user", content="请写一份整理稿并保存。")
        db.append_message(sid_yes, role="assistant", content=write_reply, finish_reason="stop")
        yes_res = delivery.reconcile_session_documents(sid_yes)
        assert len(yes_res["documents"]) == 1 and "非遗制茶" in yes_res["documents"][0]["content"]
    finally:
        db.close()

    # 实时 pre_verify 入口同样拦截流程问答、放行“请写一份整理稿并保存。”。
    sid_live_no = "sess-v286-b7-r2-live-no"
    plugin.activate_agent(sid_live_no, "gm3-1")
    msg_no = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作能力】\n{\"agent\":\"gm3-1\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"gm3-1\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n生成整理稿需要哪些步骤？"
    )
    invoke_hook("pre_llm_call", user_message=msg_no, conversation_history=[{"role": "user", "content": msg_no}],
                session_id=sid_live_no, turn_id="turn-b7-live-no")
    req_ctrl.pre_verify(session_id=sid_live_no, final_response=process_reply)
    assert agent_documents.document_action({"action": "list"}, sid_live_no)["documents"] == []

    sid_live_yes = "sess-v286-b7-r2-live-yes"
    plugin.activate_agent(sid_live_yes, "gm3-1")
    msg_yes = (
        "【本轮语言偏好】\n默认使用简体中文。\n"
        "【本轮创作能力】\n{\"agent\":\"gm3-1\",\"skills\":[]}\n"
        "【本轮能力操作】\n[{\"id\":\"gm3-1\",\"action\":\"enable\"}]\n\n"
        "【用户本轮消息】\n请写一份整理稿并保存。"
    )
    invoke_hook("pre_llm_call", user_message=msg_yes, conversation_history=[{"role": "user", "content": msg_yes}],
                session_id=sid_live_yes, turn_id="turn-b7-live-yes")
    req_ctrl.pre_verify(session_id=sid_live_yes, final_response=write_reply)
    live_docs = agent_documents.document_action({"action": "list"}, sid_live_yes)["documents"]
    assert len(live_docs) == 1 and live_docs[0]["name"] == "立项整理稿"
