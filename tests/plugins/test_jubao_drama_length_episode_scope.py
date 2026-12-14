"""2026-11-25 正式版审查清单第 03 项回归：只给第 2 集的上限是否误用于第 1 集（真实插件加载链路，临时文件，跑完删除）。"""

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

    home = tmp_path / "studio-v03"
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


def mod(runtime, name):
    return importlib.import_module(runtime + "." + name)


def plain_agent(runtime):
    profiles = mod(runtime, "agent_profiles")
    return next(key for key, row in profiles.AGENT_PROFILES.items()
                if not row.get("default_script_length") and not row.get("own_protocol"))


def select(runtime, session_id, body="写第1集正文。"):
    from hermes_cli.lifecycle import invoke_hook
    agent = plain_agent(runtime)
    text = ("【本轮语言偏好】\n简体中文\n【本轮创作能力】\n" + json.dumps({"agent": agent, "skills": []})
            + "\n【本轮能力操作】\n" + json.dumps([{"id": agent, "action": "enable"}])
            + "\n\n【用户本轮消息】\n" + body)
    invoke_hook("pre_llm_call", session_id=session_id, user_message=text)
    return text


def episode(n, han):
    return f"第{n}集\n\n{n}-1场  客厅  日  内\n\n人物：林岚\n\n△" + "林" * han + "。\n"


def batch(*pairs):
    return "\n".join(episode(n, han) for n, han in pairs)


def failures(runtime, contract, content):
    report = mod(runtime, "requirement_checks").check_draft(content, "script", contract)
    return [(i.get("episode"), i.get("code"), i.get("target")) for i in report["issues"]]


def min_words_rows(rows):
    return [(r["lifetime"], r["status"], (r["constraint"] or {}).get("episodes"), (r["constraint"] or {}).get("maximum"))
            for r in rows if (r.get("constraint") or {}).get("kind") == "min_words"]


QUOTE = "第2集剧本正文最多800个汉字。"
SCOPED_OP = {"op": "add", "quote": QUOTE, "text": "第2集剧本正文最多800个汉字", "category": "length", "lifetime": "turn",
             "constraint": {"kind": "min_words", "metric": "han_characters", "unit": "per_episode",
                            "minimum": None, "maximum": 800, "episodes": [2, 2], "target": "script"}}
TEXT_OP = {"op": "add", "quote": QUOTE, "text": "第2集剧本正文最多800个汉字", "category": "length", "lifetime": "turn",
           "constraint": None}


@pytest.mark.parametrize("label,ops", [
    ("A_empty_extraction", []),
    ("B_model_returns_scoped", [SCOPED_OP]),
    ("C_model_returns_text_only", [TEXT_OP]),
])
def test_episode2_limit_not_applied_to_episode1(runtime, label, ops):
    ledger = mod(runtime, "ledger")
    session = "s-" + label
    select(runtime, session)
    scope = mod(runtime, "creative_scope").scope_for(session)
    ledger.apply_extraction(scope, session, "t1", QUOTE, {"operations": ops})
    rows = ledger.list_requirements(scope)
    contract = ledger.check_contract(scope, session, "t1")
    content = batch((1, 1100), (2, 600))
    failed = failures(runtime, contract, content)
    print(label, "ROWS", min_words_rows(rows))
    print(label, "CONTRACT", [(r["id"], r["value"], r["scope"]) for r in contract["active_requirements"] if r["kind"] == "min_words"])
    print(label, "ISSUES", failed)
    assert not [f for f in failed if f[0] == 1], (label, failed, min_words_rows(rows))


def test_first_episode_limit_does_not_become_standing(runtime):
    """“第一集”含“一集”二字：被当作“每集”总括说法记为 standing，下一轮及以后各集仍被 800 上限核验。"""
    ledger = mod(runtime, "ledger")
    session = "s-first"
    select(runtime, session)
    scope = mod(runtime, "creative_scope").scope_for(session)
    quote = "第一集剧本正文最多800个汉字。"
    ledger.apply_extraction(scope, session, "t1", quote, {"operations": []})
    print("FIRST t1 ROWS", min_words_rows(ledger.list_requirements(scope, include_inactive=True)))
    ledger.begin_turn(scope, "t2")
    rows = ledger.list_requirements(scope, include_inactive=True)
    print("FIRST t2 ROWS", min_words_rows(rows))
    contract = ledger.check_contract(scope, session, "t2")
    failed = failures(runtime, contract, batch((3, 1100)))
    print("FIRST t2 ISSUES", failed)
    assert not [f for f in failed if f[0] == 3], (failed, min_words_rows(rows))


def test_range_limit_not_applied_outside_range(runtime):
    ledger = mod(runtime, "ledger")
    session = "s-range"
    select(runtime, session)
    scope = mod(runtime, "creative_scope").scope_for(session)
    quote = "第2至3集剧本正文最多800个汉字。"
    ledger.apply_extraction(scope, session, "t1", quote, {"operations": []})
    contract = ledger.check_contract(scope, session, "t1")
    failed = failures(runtime, contract, batch((1, 1100), (2, 600), (3, 600)))
    print("RANGE ROWS", min_words_rows(ledger.list_requirements(scope)))
    print("RANGE ISSUES", failed)
    assert not [f for f in failed if f[0] == 1], failed


def test_general_limit_control_still_applies_to_all(runtime):
    """对照：“每集最多800”是通用要求，第 1 集 1100 字应判超（修复后必须仍成立）。"""
    ledger = mod(runtime, "ledger")
    session = "s-general"
    select(runtime, session)
    scope = mod(runtime, "creative_scope").scope_for(session)
    quote = "每集剧本正文最多800个汉字。"
    ledger.apply_extraction(scope, session, "t1", quote, {"operations": []})
    contract = ledger.check_contract(scope, session, "t1")
    failed = failures(runtime, contract, batch((1, 1100), (2, 600)))
    print("GENERAL ISSUES", failed)
    assert (1, "above_maximum", 800) in failed


def test_capsule_host_contract_says_per_episode_for_episode2_limit(runtime):
    """本轮宿主篇幅合同（首稿直接按此收束）把“第2集最多800”写成“每集最多800”。"""
    capsule_module = mod(runtime, "capsule")
    session = "s-capsule"
    prompt = select(runtime, session, body="写第1—2集剧本正文。" + QUOTE)
    context = capsule_module.CreativeCapsule(None)._context(prompt, session, "", [])["context"]
    line = next(l for l in context.splitlines() if "第2集剧本正文最多800" in l and l.startswith("- "))
    print("CAPSULE LINE", line)
    assert "每集最多800" not in line, line
