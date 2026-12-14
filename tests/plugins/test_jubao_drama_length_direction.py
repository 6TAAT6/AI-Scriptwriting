"""2026-11-25 正式版审查清单第 02 项回归：中文比较词方向。"""

from contextlib import contextmanager
import importlib
import json
from pathlib import Path
import shutil

import pytest


SOURCE = Path(__file__).resolve().parents[2] / "extensions" / "jubao-drama"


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

    home = tmp_path / "studio-direction"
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
            yield loaded.module.__name__
    finally:
        _reset_plugin_managers_for_tests()
        set_multiplex_active(previous)


def select(agent, session_id):
    from hermes_cli.lifecycle import invoke_hook
    text = ("【本轮语言偏好】\n简体中文\n【本轮创作能力】\n" + json.dumps({"agent": agent, "skills": []})
            + "\n【本轮能力操作】\n" + json.dumps([{"id": agent, "action": "enable"}])
            + "\n\n【用户本轮消息】\n写第1集正文。")
    invoke_hook("pre_llm_call", session_id=session_id, user_message=text)
    return text


def script(han):
    return "第1集\n\n1-1场  客厅  日  内\n\n人物：林岚\n\n△" + "林" * han + "。\n"


# 用户原话 -> 799/800/801 各自是否应通过（按中文字面：少于=严格小于，超过=严格大于，不少于=大于等于，不超过=小于等于）
CASES = [
    ("每集正文少于800个汉字。", {799: "pass", 800: "fail", 801: "fail"}),
    ("每集正文超过800个汉字。", {799: "fail", 800: "fail", 801: "pass"}),
    ("每集正文低于800个汉字。", {799: "pass", 800: "fail", 801: "fail"}),
    ("每集正文不少于800个汉字。", {799: "fail", 800: "pass", 801: "pass"}),
    ("每集正文不超过800个汉字。", {799: "pass", 800: "pass", 801: "fail"}),
    ("每集正文不能低于800个汉字。", {799: "fail", 800: "pass", 801: "pass"}),
    ("每集正文不要超过800个汉字。", {799: "pass", 800: "pass", 801: "fail"}),
    ("每集正文小于800个汉字。", {799: "pass", 800: "fail", 801: "fail"}),
    ("每集正文多于800个汉字。", {799: "fail", 800: "fail", 801: "pass"}),
    ("每集正文大于800个汉字。", {799: "fail", 800: "fail", 801: "pass"}),
    ("每集正文不到800个汉字。", {799: "pass", 800: "fail", 801: "fail"}),
    ("每集正文不多于800个汉字。", {799: "pass", 800: "pass", 801: "fail"}),
    ("每集正文800个汉字以下。", {799: "pass", 800: "pass", 801: "fail"}),
    ("每集正文800个汉字以上。", {799: "fail", 800: "pass", 801: "pass"}),
]


def test_parser_direction_table(runtime):
    """纯解析层：打印每个写法得到的 minimum/maximum，便于记录。"""
    rules = importlib.import_module(runtime + ".length_rules")
    rows = {}
    for quote, _ in CASES:
        found = rules.word_limits(quote)
        rows[quote] = [(r["constraint"]["minimum"], r["constraint"]["maximum"]) for r in found]
    print("PARSE_TABLE", json.dumps(rows, ensure_ascii=False))


@pytest.mark.parametrize("quote,expected", CASES, ids=[c[0] for c in CASES])
def test_real_chain_fallback_ledger_check_and_capsule(runtime, quote, expected):
    """真实 pre_llm_call（带 turn_id）→ 后台提取（无辅助模型，走确定性兜底）→ check_contract → check_draft；同时看本轮胶囊合同文字。"""
    from hermes_cli.lifecycle import invoke_hook
    package = runtime
    ledger = importlib.import_module(package + ".ledger")
    checks = importlib.import_module(package + ".requirement_checks")
    scope_for = importlib.import_module(package + ".creative_scope").scope_for
    session = "direction"
    select("gm3-1", session)
    wrapped = "【本轮语言偏好】\n简体中文\n\n【用户本轮消息】\n" + quote
    results = invoke_hook("pre_llm_call", session_id=session, turn_id="t1", user_message=wrapped,
                          conversation_history=[{"role": "user", "content": wrapped}])
    capsule_text = "\n".join(r.get("context", "") for r in results if isinstance(r, dict))
    contract_line = next((line for line in capsule_text.splitlines() if line.startswith("- " + quote)), None)
    scope = scope_for(session)
    ledger.wait_pending(scope)
    contract = ledger.check_contract(scope, session, "t1")
    row = next(r for r in contract["active_requirements"] if r["kind"] == "min_words")
    ledger_text = next((i["text"] for i in ledger.list_requirements(scope)
                        if (i.get("constraint") or {}).get("kind") == "min_words"), None)
    actual, counted = {}, {}
    for n in (799, 800, 801):
        # 夹具场头/人物行另含 9 个汉字，按实际统计校准到恰好 n 个汉字
        body = script(n - 9)
        report = checks.check_draft(body, "script", contract)
        result = next(r for r in report["checks"] if r["kind"] == "min_words")
        counted[n] = [a["actual"] for a in result["actual"]]
        actual[n] = result["status"]
    assert all(counted[n] == [n] for n in counted), counted
    print("CHAIN", json.dumps({"quote": quote, "origin": row["origin"], "value": row["value"],
                               "ledger_text": ledger_text, "capsule": contract_line, "check": actual},
                              ensure_ascii=False))
    assert actual == expected, (quote, row["origin"], row["value"], contract_line, actual)


def test_bare_model_row_takes_the_literal_direction(runtime):
    """辅助模型只记文字、未给 constraint 时，兜底把反向数字写到这一条上。"""
    package = runtime
    ledger = importlib.import_module(package + ".ledger")
    scope = "direction-bare"
    text = "每集正文少于800个汉字。"
    ledger.apply_extraction(scope, "s", "t1", text, {"operations": [
        {"op": "add", "quote": text, "text": "每集正文少于800个汉字", "category": "length", "lifetime": "standing",
         "constraint": None}]})
    items = [i for i in ledger.list_requirements(scope) if i["category"] == "length"]
    print("BARE", json.dumps([{"text": i["text"], "constraint": i["constraint"]} for i in items], ensure_ascii=False))
    assert all((i["constraint"] or {}).get("minimum") != 800 for i in items), items


def test_llm_correct_constraint_skips_fallback(runtime):
    """辅助模型已正确给出 maximum 时，兜底不覆盖（账本正确），但本轮胶囊合同仍来自 word_limits。"""
    package = runtime
    ledger = importlib.import_module(package + ".ledger")
    scope = "direction-llm"
    text = "每集正文少于800个汉字。"
    ledger.apply_extraction(scope, "s", "t1", text, {"operations": [
        {"op": "add", "quote": text, "text": "每集正文少于800个汉字", "category": "length", "lifetime": "standing",
         "constraint": {"kind": "min_words", "metric": "han_characters", "unit": "per_episode",
                        "minimum": None, "maximum": 800, "target": "script"}}]})
    items = [i for i in ledger.list_requirements(scope) if (i.get("constraint") or {}).get("kind") == "min_words"]
    print("LLM_OK", json.dumps([{"text": i["text"], "constraint": i["constraint"]} for i in items], ensure_ascii=False))
    assert len(items) == 1 and items[0]["constraint"]["maximum"] == 800
